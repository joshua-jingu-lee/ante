"""예산의 저장과 정지의 겹침을 세우는 틀 (#3781).

실제 서비스를 임시 DB 파일에 올린다(가상의 배선과 실전의 배선). 가짜는 증권사와
주문을 검증하는 규칙뿐이다. ``Watch`` 는 쓰기 연결의 문장을 보고 COMMIT 하나를
붙들 수 있고, ``Probe`` 는 코루틴이 기다리는 자리를 세어 그 자리마다 취소하거나
DB 파일의 사본을 뜬다. 등식은 e2e의 공통 판정(``tests.e2e.judges``)과 같은 것이다.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import sqlite3
import threading
import types
from collections.abc import Awaitable, Callable, Coroutine, Generator
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from ante.account.models import TradingMode, commission_rates
from ante.bot import BotConfig, BotManager
from ante.bot.desired_store import DesiredStore
from ante.bot.providers.virtual import VirtualExecutor
from ante.broker.fill_scheduler import business_date_kst
from ante.core import Database, clock
from ante.eventbus import EventBus
from ante.eventbus.events import OrderRequestEvent, OrderValidatedEvent
from ante.gateway import APIGateway
from ante.main import (
    Services,
    _account_fees,
    _is_refunded,
    _subscribe_order_tracker,
)
from ante.strategy import Signal, Strategy, StrategyContext, StrategyMeta
from ante.trade.fill_applier import FillApplier
from ante.trade.fill_outbox import FillOutbox, FillOutboxPublisher
from ante.trade.order_tracker import OrderTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.treasury.manager import TreasuryManager
from tests.e2e.judges import read_gaps
from tests.unit._fill_reports import apply_fill
from tests.unit._readiness_gate_helpers import make_account, ready_registry
from tests.unit.test_bot_stop_cancels_orders import (
    FakeDataProvider,
    FakeOrderView,
    FakePortfolioView,
)

ACCOUNT = "acc"
BOT = "bot-a"
SYMBOL = "005930"
VIRTUAL = "virtual"
LIVE = "live"
ALLOCATED = 1_000_000.0
BUY_RATE, SELL_RATE = 0.00015, 0.00245
"계좌의 두 요율. 가상의 체결도 증권사를 거친 체결도 이 율로 셈한다."
WAIT_SECONDS = 10.0


RESERVING = frozenset({"bot_budgets", "treasury_reservations"})
RECORDING = frozenset({"trades", "positions"})
SETTLING = frozenset({"bot_budgets", "treasury_transactions"})

_WRITTEN = re.compile(r"\b(?:INTO|UPDATE|DELETE FROM)\s+(\w+)", re.I)
_FIELDS = ("allocated", "available", "reserved", "spent", "returned")


async def within[T](awaitable: Awaitable[T]) -> T:
    """기한 안에 받는다."""
    return await asyncio.wait_for(awaitable, WAIT_SECONDS)


@dataclass
class Held:
    """붙든 COMMIT 하나. DB 스레드가 ``release`` 까지 그 앞에서 기다린다."""

    tables: frozenset[str]
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    gate: threading.Event = field(default_factory=threading.Event)
    used: bool = False

    def release(self) -> None:
        self.gate.set()


class Watch:
    """쓰기 연결의 지금의 문장과, 지금의 트랜잭션이 쓴 표."""

    def __init__(self, db: Database) -> None:
        self._conn: Any = db._get_writer()
        self._execute = self._conn.execute
        self.pending = ""
        self.tables: frozenset[str] = frozenset()
        self.holds: list[Held] = []
        self._conn.execute = self._watched
        self._hand = self._conn._execute
        self._conn._execute = self._handed

    def hold(self, tables: frozenset[str]) -> Held:
        """``tables`` 를 모두 쓴 다음 트랜잭션의 COMMIT을 붙든다."""
        held = Held(tables)
        self.holds.append(held)
        return held

    def release_all(self) -> None:
        for held in self.holds:
            held.release()

    def _handed(self, work: Any, *args: Any, **kwargs: Any) -> Any:
        """행을 돌려받는 쓰기는 ``execute`` 를 거치지 않고 (연결, SQL, …)로 맡긴다."""
        if len(args) > 1 and isinstance(args[1], str):
            self._wrote(args[1])
        return self._hand(work, *args, **kwargs)

    def _wrote(self, sql: str) -> None:
        self.tables |= {name.lower() for name in _WRITTEN.findall(sql)}

    def _watched(self, sql: str, params: Any = ()) -> Any:
        if sql in ("COMMIT", "BEGIN", "ROLLBACK"):
            if sql == "BEGIN":
                self.tables = frozenset()
            return self._run(sql)
        self._wrote(sql)
        return self._execute(sql, params)

    async def _run(self, sql: str) -> Any:
        if sql == "COMMIT":
            for held in self.holds:
                if not held.used and held.tables <= self.tables:
                    held.used = True
                    asyncio.ensure_future(
                        self._conn._execute(held.gate.wait, WAIT_SECONDS)
                    )
                    await asyncio.sleep(0)
                    held.entered.set()
                    break
        self.pending = sql
        try:
            return await self._execute(sql)
        finally:
            self.pending = ""


@dataclass(frozen=True)
class Site:
    """기다리는 자리 하나: COMMIT을 기다리는가, 그 트랜잭션이 쓴 표."""

    commit: bool
    tables: frozenset[str]


class Probe:
    """코루틴이 기다리는 자리를 센다. 그것이 만든 태스크 안의 자리도 센다.

    ``cut_at`` 번째 자리에서 바깥의 태스크를 취소한다. ``at_site`` 는 자리마다 불린다.
    """

    def __init__(
        self,
        watch: Watch,
        cut_at: int = 0,
        at_site: Callable[[int], None] | None = None,
    ) -> None:
        self._watch = watch
        self._cut_at = cut_at
        self._at_site = at_site
        self._root: asyncio.Task[Any] | None = None
        self.sites: list[Site] = []

    @types.coroutine
    def _drive(self, coro: Any) -> Generator[Any, Any, Any]:
        step, value = coro.send, None
        while True:
            try:
                waited = step(value)
            except StopIteration as done:
                return done.value
            self._reached()
            try:
                value = yield waited
                step = coro.send
            except BaseException as error:
                value, step = error, coro.throw

    def _reached(self) -> None:
        watch = self._watch
        self.sites.append(Site(watch.pending == "COMMIT", watch.tables))
        count = len(self.sites)
        if self._at_site is not None:
            self._at_site(count)
        if count == self._cut_at:
            assert self._root is not None
            asyncio.get_running_loop().call_soon(self._root.cancel)

    def _task(self, loop: Any, coro: Any, **options: Any) -> asyncio.Task[Any]:
        async def driven() -> Any:
            return await self._drive(coro)

        return asyncio.Task(driven(), loop=loop, **options)

    async def run(self, coro: Coroutine[Any, Any, Any]) -> None:
        """끝까지 돌린다. 취소하지 않는 실행의 예외는 그대로 올린다."""
        loop = asyncio.get_running_loop()
        loop.set_task_factory(self._task)
        try:
            self._root = loop.create_task(coro)
            await asyncio.wait({self._root}, timeout=WAIT_SECONDS)
        finally:
            loop.set_task_factory(None)
        assert self._root.done(), "기한 안에 끝나지 않았다"
        if not self._cut_at:
            self._root.result()
        elif not self._root.cancelled():
            self._root.exception()


class FakeBroker:
    """주문을 받아 번호를 주는 증권사. ``cancels`` 의 답을 차례로 준다(없으면 참).

    ``cancelled`` 는 취소를 받아들인 주문의 번호다.
    """

    def __init__(self) -> None:
        self.placed: list[str] = []
        self.cancels: list[bool] = []
        self.cancelled: list[str] = []

    async def prepare_order(self, *_: Any) -> bool:
        return False

    async def place_order(self, **_: Any) -> str:
        self.placed.append(f"BK{len(self.placed) + 1}-{clock.now(UTC).timestamp()}")
        return self.placed[-1]

    async def cancel_order(self, order_id: str, **_: Any) -> bool:
        accepted = self.cancels.pop(0) if self.cancels else True
        if accepted:
            self.cancelled.append(order_id)
        return accepted

    async def disconnect(self) -> None:
        return None


@dataclass
class Desk:
    """전략이 다음 스텝에 낼 것과 받은 체결. ``gate`` 를 열면 한 번 낸다."""

    gate: asyncio.Event = field(default_factory=asyncio.Event)
    signals: list[Signal] = field(default_factory=list)
    follow_ups: list[Signal] = field(default_factory=list)
    cancel: str = ""
    fills: list[tuple[str, str]] = field(default_factory=list)

    def strategy(self) -> type[Strategy]:
        desk = self

        class Scripted(Strategy):
            meta = StrategyMeta(name="scripted", version="1.0.0", description="test")

            async def on_step(self, context: Any) -> list[Signal]:
                await desk.gate.wait()
                desk.gate.clear()
                if desk.cancel:
                    self.ctx.cancel_order(desk.cancel, reason="test")
                    desk.cancel = ""
                signals, desk.signals = desk.signals, []
                return signals

            async def on_fill(self, fill: dict[str, Any]) -> list[Signal]:
                task = asyncio.current_task()
                assert task is not None
                desk.fills.append((fill["fill_dedup_key"], task.get_name()))
                signals, desk.follow_ups = desk.follow_ups, []
                return signals

        return Scripted


def signal(side: str, price: float, quantity: float = 1.0) -> Signal:
    return Signal(
        symbol=SYMBOL,
        side=side,
        quantity=quantity,
        order_type="limit",
        price=price,
        reason="test",
    )


class Stack:
    """한 번의 기동: 같은 DB 파일에 새 서비스들을 올린다.

    ``fees`` 가 거짓이면 증권사를 거친 체결의 수수료가 0이다.
    """

    def __init__(self, path: Path, mode: str, *, fees: bool = True) -> None:
        self.path = path
        self.fees = fees
        self.mode = mode
        self.kind = "limit"
        self.desk = Desk()
        self.broker = FakeBroker()
        self.manager: BotManager | None = None

    async def open(self, *, fund: bool = False, drain_interval: float = 1.0) -> Stack:
        self.db = db = Database(str(self.path))
        await db.connect()
        try:
            await self._assemble(fund, drain_interval)
        except BaseException:
            await db.close()
            raise
        return self

    async def _assemble(self, fund: bool, drain_interval: float) -> None:
        db, live = self.db, self.mode == LIVE
        kind = {
            "broker_type": "kis-domestic" if live else "test",
            "trading_mode": TradingMode.LIVE if live else TradingMode.VIRTUAL,
        }
        account = replace(
            make_account(ACCOUNT, **kind),
            buy_commission_rate=Decimal(str(BUY_RATE)),
            sell_commission_rate=Decimal(str(SELL_RATE)),
        )
        ready = ready_registry(ACCOUNT, **kind)
        self.bus = EventBus()
        accounts: Any = SimpleNamespace(
            get=AsyncMock(return_value=account),
            list=AsyncMock(return_value=[account]),
            get_broker=AsyncMock(return_value=self.broker),
            get_cached_broker=AsyncMock(return_value=self.broker),
            get_sync=lambda _: account,
            peek_status=lambda _: account.status,
            commission_rates=lambda _: commission_rates(account),
        )
        self.positions = PositionHistory(db)
        await self.positions.initialize()
        self.recorder = TradeRecorder(db, self.positions)
        await self.recorder.initialize()
        self.recorder.subscribe(self.bus)
        self.outbox = FillOutbox(db)
        self.tracker = OrderTracker(
            db, outbox=self.outbox, refunded=lambda bot_id: _is_refunded(self, bot_id)
        )
        if hasattr(DesiredStore, "may_revive"):
            self.tracker._may_revive = self._may_revive
        await self.tracker.initialize()
        await self.outbox.initialize()
        self.publisher = FillOutboxPublisher(
            outbox=self.outbox, eventbus=self.bus, drain_interval=drain_interval
        )
        self.applier = FillApplier(
            db=db,
            order_tracker=self.tracker,
            position_history=self.positions,
            eventbus=self.bus,
            outbox=self.outbox,
            publisher=self.publisher,
            fees=partial(_account_fees, accounts) if self.fees else None,
        )
        _subscribe_order_tracker(self.bus, self.tracker)
        self.treasuries = TreasuryManager(
            db, self.bus, order_tracker=self.tracker, runtime_readiness=ready
        )
        await self.treasuries.initialize_all([account])
        self.treasury = self.treasuries.get(ACCOUNT)
        assert self.treasury._is_live() is live
        if fund:
            await self.treasury.set_account_balance(10_000_000.0)
            await self.treasury.allocate(BOT, ALLOCATED)
        self.virtual = VirtualExecutor(
            self.bus,
            runtime_readiness=ready,
            account_service=accounts,
            fill_applier=self.applier,
        )
        self.virtual.subscribe()
        if not live:
            self.virtual.register_bot(BOT)
        self.gateway = APIGateway(
            account_service=accounts,
            eventbus=self.bus,
            order_tracker=self.tracker,
            runtime_readiness=ready,
        )
        self.gateway.start()
        self.accounts = accounts
        self.bus.subscribe(OrderRequestEvent, self._validate)
        self.watch = Watch(db)

    async def _may_revive(self, bot_id: str, order_id: str) -> bool:
        """``main.py`` 처럼 봇 관리자에 묻는다. 관리자가 없는 틀은 저장된 것만 본다."""
        asked = getattr(self, "manager", None) or DesiredStore(self.db)
        return bool(await asked.may_revive(bot_id, order_id))

    async def _validate(self, event: Any) -> None:
        await self.bus.publish(
            self.validated(str(event.event_id), event.side, event.price, event.quantity)
        )

    async def close(self) -> None:
        self.watch.release_all()
        await within(self.publisher.stop())
        await self.db.close()

    def validated(
        self, order_id: str, side: str, price: float, quantity: float = 1.0
    ) -> OrderValidatedEvent:
        return OrderValidatedEvent(
            account_id=ACCOUNT,
            order_id=order_id,
            bot_id=BOT,
            strategy_id="s1",
            symbol=SYMBOL,
            side=side,
            quantity=quantity,
            price=price,
            order_type=self.kind,
            stop_price=price if self.kind == "stop_limit" else None,
            exchange="KRX",
        )

    @property
    def treasury_manager(self) -> TreasuryManager:
        """``Services`` 의 이름."""
        return self.treasuries

    # ── 실전의 체결 ──

    async def fill(self, broker_order_id: str, cumulative: float, price: float) -> None:
        await apply_fill(
            self.applier,
            account_id=ACCOUNT,
            broker_order_id=broker_order_id,
            observed_cumulative=cumulative,
            avg_price=price,
            submitted_date=business_date_kst(clock.now(UTC)),
        )

    async def fill_open(self) -> None:
        """열린 주문을 주문의 가격으로 모두 체결시킨다."""
        for order in await self.tracker.get_open_orders(ACCOUNT):
            await self.fill(
                order.broker_order_id, order.ordered_qty, order.order_price or 0.0
            )

    async def order(self, side: str, price: float, quantity: float = 1.0) -> str:
        """봇의 주문 요청 하나를 내고 (실전이면) 증권사의 주문 번호를 준다."""
        count = len(self.broker.placed)
        await self.bus.publish(
            OrderRequestEvent(
                bot_id=BOT,
                account_id=ACCOUNT,
                strategy_id="s1",
                symbol=SYMBOL,
                side=side,
                quantity=quantity,
                order_type="limit",
                price=price,
                reason="test",
                exchange="KRX",
            )
        )
        if self.mode == VIRTUAL:
            return ""
        assert len(self.broker.placed) == count + 1, "증권사에 나가지 않았다"
        return self.broker.placed[-1]

    # ── 봇 ──

    async def manage(self, **options: Any) -> BotManager:
        """봇 관리자를 올리고 봇 하나를 만들어 시작한다."""
        manager = BotManager(
            self.bus,
            self.db,
            treasury_manager=self.treasuries,
            order_tracker=self.tracker,
            context_factory=SimpleNamespace(  # type: ignore[arg-type]
                _virtual_executor=self.virtual
            ),
            **options,
        )
        self.manager = manager
        await manager.initialize()
        await manager.create_bot(
            BotConfig(
                bot_id=BOT,
                strategy_id="s1",
                account_id=ACCOUNT,
                auto_restart=False,
                interval_seconds=10,
            ),
            self.desk.strategy(),
            StrategyContext(
                bot_id=BOT,
                data_provider=FakeDataProvider(),
                portfolio=FakePortfolioView(),
                order_view=FakeOrderView(),
            ),
        )
        await manager.start_bot(BOT)
        return manager

    def run_task(self) -> asyncio.Task[None]:
        """지금의 실행의 태스크."""
        assert self.manager is not None
        bot = self.manager.get_bot(BOT)
        assert bot is not None and bot._run.task is not None
        return bot._run.task

    def services(self) -> Services:
        """``ante.main._shutdown`` 에 넘길 것."""
        return Services(
            db=self.db,
            eventbus=self.bus,
            account_service=self.accounts,
            treasury_manager=self.treasuries,
            fill_outbox_publisher=self.publisher,
            bot_manager=self.manager,
            api_gateway=self.gateway,
        )

    # ── 판정 ──

    def problems(self) -> list[str]:
        """서지 않는 등식과, 메모리와 DB가 다른 예산과 예약(가상은 보유도)."""
        found = ledger_problems(self.path)
        budgets, reservations = _saved(self.path)
        held = {b.bot_id: b for b in self.treasury.list_budgets()}
        memory = {
            bot: tuple(round(getattr(b, name), 4) for name in _FIELDS)
            for bot, b in held.items()
        }
        if memory != budgets:
            found.append(f"예산: 메모리 {memory} != DB {budgets}")
        reserved = {
            order: round(amount, 4)
            for order, amount in self.treasury.get_reservations(BOT).items()
        }
        if reserved != reservations:
            found.append(f"예약: 메모리 {reserved} != DB {reservations}")
        if self.mode == VIRTUAL:
            found += self._holding_problems()
        return found

    def _holding_problems(self) -> list[str]:
        """전략이 보는 보유(캐시)와 DB가 다른 것."""
        cached = sum(
            p.quantity for p in self.positions.get_positions_sync(BOT) if p.quantity
        )
        uri = f"{self.path.as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            [saved] = conn.execute(
                "SELECT COALESCE(SUM(quantity), 0) FROM positions"
            ).fetchone()
        return [] if cached == saved else [f"보유: 메모리 {cached} != DB {saved}"]


def _saved(path: Path) -> tuple[dict[str, tuple[float, ...]], dict[str, float]]:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        budgets = {
            str(row[0]): tuple(round(value, 4) for value in row[1:])
            for row in conn.execute(
                f"SELECT bot_id, {', '.join(_FIELDS)} FROM bot_budgets"
            )
        }
        reservations = {
            str(order): round(amount, 4)
            for order, amount in conn.execute(
                "SELECT order_id, remaining FROM treasury_reservations"
            )
        }
    return budgets, reservations


def ledger_problems(path: Path, *, unpublished: int = 0) -> list[str]:
    """e2e의 공통 판정의 등식 가운데 서지 않는 것과, 기대와 다른 미발행 행의 수."""
    gaps, broken = read_gaps(path)
    found = [f"{g.rule} {g.key}: {g.left} != {g.right}" for g in gaps]
    found += [f"{b.rule} 판정 불가: {b.detail}" for b in broken]
    left = count(path, "fill_outbox WHERE published = 0")
    if left != unpublished:
        found.append(f"미발행 {left}")
    return found


def count(path: Path, source: str) -> int:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {source}").fetchone()[0])


def copy_files(path: Path, into: Path) -> Path:
    """DB 파일과 WAL의 사본. 강제 종료가 디스크에 남기는 것과 같다."""
    into.mkdir()
    for name in (path.name, f"{path.name}-wal"):
        if (path.parent / name).exists():
            shutil.copy(path.parent / name, into / name)
    return into / path.name
