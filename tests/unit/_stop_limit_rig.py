"""실전의 스톱지정가의 길 전부를 잇는 틀 (#3867).

봇, 규칙 엔진, 자금, 게이트웨이, 추적기, 체결 반영과 발행, 폴러, 국내 어댑터와 SQLite
DB가 실제이고 증권사의 HTTP와 시계만 가짜다.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.account.models import AccountStatus
from ante.bot import BotConfig, BotManager
from ante.bot.manager import StopCleanup
from ante.bot.providers.live import LiveOrderView, LivePortfolioView
from ante.broker.fill_scheduler import FillReconcileScheduler, business_date_kst
from ante.core import clock
from ante.eventbus.events import (
    AccountSuspendedEvent,
    Event,
    ExternalSignalEvent,
    NotificationEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
    OrderSubmittedEvent,
)
from ante.gateway.rate_limiter import RateLimitConfig
from ante.rule.engine import RuleEngine
from ante.strategy import Signal, Strategy, StrategyContext, StrategyMeta
from ante.trade.order_tracker import OrderTrackerRecord
from ante.trade.performance import PerformanceTracker
from ante.trade.service import TradeService
from tests.conftest import ManualClock
from tests.unit._async_test_utils import hooks_done, until
from tests.unit._bot_supervisor_fakes import ParkedClock, stop_all_waiting
from tests.unit._budget_overlap_rig import ACCOUNT, BOT, LIVE, SYMBOL, Stack, within
from tests.unit._kis_wire import adapter, refused
from tests.unit.test_bot_stop_cancels_orders import FakeDataProvider
from tests.unit.test_kis_order_outcome_unknown import _Resp, _status

KST = timezone(timedelta(hours=9))
TEN = datetime(2026, 12, 29, 1, 0, tzinfo=UTC)
"한국 시각으로 12월 29일(화) 10시."
LIMIT, STOP, LOT = 1000.0, 990.0, 10.0
COST = LIMIT * LOT + LIMIT * LOT * 0.00015
"수수료까지 더한 매수의 예약."

LOST = "스톱지정가를 내지 못함 — 직접 확인 필요"
UNTRACKED = "주문의 추적 기록이 없음 — 직접 확인 필요"
BLOCKED = "주문 차단: account not_ready"
DELETED = "삭제 중이거나 삭제된 봇의 주문을 내지 않음"
UNKNOWN = "주문 접수 여부 미상"
UNACCEPTED = "받지 않는 주문 유형 — 주문을 내지 않음"

NO = refused("APBK0919")
GONE = refused("APBK0344")
type Raw = dict[str, Any]


def ok(**output: Any) -> Any:
    return _status(200, json.dumps({"rt_cd": "0", "output": output}))


class _Answer:
    """관문이 열려 있을 때만 답하는 응답의 문맥."""

    def __init__(self, exchange: Exchange, answer: Any) -> None:
        self._exchange, self._answer = exchange, answer

    async def __aenter__(self) -> _Resp:
        exchange = self._exchange
        exchange.waiting += 1
        try:
            await exchange.gate.wait()
        finally:
            exchange.waiting -= 1
        made = self._answer()
        if isinstance(made, BaseException):
            raise made
        return made  # type: ignore[no-any-return]

    async def __aexit__(self, *_: object) -> None:
        return None


@dataclass
class Placed:
    """증권사에 걸린 주문 하나."""

    row: Raw
    left: float
    open: bool = True


class Exchange:
    """주문, 취소, 주문 내역에 HTTP로 답하는 가짜 증권사.

    ``refusals`` 는 새 주문의, ``cancels`` 는 취소 요청의 답을 차례로 갈아 끼운다.
    ``holding`` 을 주면 걸린 매도의 수량을 뺀 만큼만 새 매도를 받는다. ``hours`` 가
    참이면 한국 시각 08:30에서 15:30 밖의 주문을 거부한다.
    """

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.gate.set()
        self.waiting = 0
        self.sent: list[tuple[str, Raw]] = []
        self.orders: dict[str, Placed] = {}
        self.refusals: list[Any] = []
        self.cancels: list[Any] = []
        self.holding: float | None = None
        self.hours = False
        self.queries = 0

    @property
    def placed(self) -> list[Raw]:
        """새 주문의 바디."""
        return [body for _, body in self.sent if "PDNO" in body]

    @property
    def cancel_bodies(self) -> list[Raw]:
        return [body for _, body in self.sent if "ORGN_ODNO" in body]

    def post(
        self, url: str, headers: Mapping[str, str], json: Raw, **_: Any
    ) -> _Answer:
        self.sent.append((headers["tr_id"], dict(json)))
        cancel = "ORGN_ODNO" in json
        return _Answer(self, lambda: self._answer(json, cancel=cancel)())

    def _answer(self, body: Raw, *, cancel: bool) -> Any:
        script = self.cancels if cancel else self.refusals
        if script and (given := script.pop(0)) is not None:
            return given
        return self._cancel(body) if cancel else self._place(body)

    def _place(self, body: Raw) -> Any:
        at = clock.now(KST).strftime("%H%M")
        if self.hours and not "0830" <= at < "1530":
            return NO
        selling = self.sent[-1][0].endswith("11U")
        quantity = float(body["ORD_QTY"])
        if selling and self.holding is not None:
            locked = sum(
                o.left
                for o in self.orders.values()
                if o.open and o.row["sll_buy_dvsn_cd"] == "01"
            )
            if quantity > self.holding - locked:
                return NO
        odno = f"{len(self.orders) + 1:010d}"
        self.orders[odno] = Placed(
            {
                "ord_dt": business_date_kst(clock.now(UTC)),
                "odno": odno,
                "orgn_odno": "",
                "pdno": body["PDNO"],
                "sll_buy_dvsn_cd": "01" if selling else "02",
                "ord_qty": body["ORD_QTY"],
                "tot_ccld_qty": "0",
                "tot_ccld_amt": "0",
                "ord_unpr": body["ORD_UNPR"],
                "stpm_cndt_pric": body.get("CNDT_PRIC", "0"),
                "rjct_qty": "0",
                "cncl_yn": "",
                "cncl_cfrm_qty": "0",
            },
            quantity,
        )
        return ok(ODNO=odno, KRX_FWDG_ORD_ORGNO="00950")

    def _cancel(self, body: Raw) -> Any:
        order = self.orders.get(body["ORGN_ODNO"])
        if order is None or not order.open:
            return GONE
        if body["RVSE_CNCL_DVSN_CD"] == "01":
            return ok(ODNO=body["ORGN_ODNO"], KRX_FWDG_ORD_ORGNO="00950")
        order.open = False
        order.row["cncl_yn"] = "Y"
        return ok(ODNO="9999999999")

    def fill(self, quantity: float, price: float = LIMIT, odno: str = "") -> None:
        """주문의 누적 체결을 ``quantity`` 만큼 늘린다(기본은 마지막 주문)."""
        order = self.orders[odno or list(self.orders)[-1]]
        row = order.row
        row["tot_ccld_qty"] = f"{float(row['tot_ccld_qty']) + quantity:g}"
        row["tot_ccld_amt"] = f"{float(row['tot_ccld_amt']) + quantity * price:g}"
        order.left -= quantity
        order.open = order.open and order.left > 0

    def close(self) -> None:
        """장의 끝: 열린 주문이 모두 사라진다."""
        for order in self.orders.values():
            order.open = False

    def get(self, url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        assert url.endswith("inquire-daily-ccld"), url
        self.queries += 1
        rows = [o.row for o in self.orders.values()]
        answer = _status(200, json.dumps({"rt_cd": "0", "output1": rows}))
        return _Answer(self, answer)


@dataclass
class Script:
    """전략이 낼 것과 받은 것. ``step`` 을 열면 스텝 하나가 돈다."""

    step: asyncio.Event = field(default_factory=asyncio.Event)
    signals: list[Signal] = field(default_factory=list)
    cancels: list[str] = field(default_factory=list)
    modifies: list[tuple[str, float]] = field(default_factory=list)
    cancel_on: str = ""
    boom: bool = False
    stuck: asyncio.Event | None = None
    updates: list[dict[str, Any]] = field(default_factory=list)
    steps: int = 0

    def act(self, ctx: StrategyContext) -> list[Signal]:
        for order_id in self.cancels:
            ctx.cancel_order(order_id, reason="test")
        for order_id, price in self.modifies:
            ctx.modify_order(order_id, price=price)
        self.cancels, self.modifies = [], []
        signals, self.signals = self.signals, []
        return signals

    def strategy(self) -> type[Strategy]:
        script = self

        class Scripted(Strategy):
            meta = StrategyMeta(
                name="scripted",
                version="1.0.0",
                description="test",
                accepts_external_signals=True,
            )

            async def on_step(self, context: Any) -> list[Signal]:
                if script.boom:
                    raise RuntimeError("전략의 가짜 실패")
                while script.stuck is not None and not script.stuck.is_set():
                    try:
                        await script.stuck.wait()
                    except asyncio.CancelledError:
                        continue
                return script.act(self.ctx)

            async def on_fill(self, fill: dict[str, Any]) -> list[Signal]:
                return script.act(self.ctx)

            async def on_data(self, data: dict[str, Any]) -> list[Signal]:
                return script.act(self.ctx)

            async def on_order_update(self, update: dict[str, Any]) -> None:
                script.updates.append(update)
                if update["status"] == script.cancel_on:
                    script.act(self.ctx)

        return Scripted

    def statuses(self) -> list[str]:
        return [u["status"] for u in self.updates]


def stop_limit(side: str = "buy", quantity: float = LOT, **over: Any) -> Signal:
    given: dict[str, Any] = {"price": LIMIT, "stop_price": STOP, **over}
    return Signal(SYMBOL, side, quantity, order_type="stop_limit", **given)


def signal(kind: Any, side: str = "buy", quantity: float = LOT, **over: Any) -> Signal:
    priced = {} if kind == "market" else {"price": LIMIT}
    return Signal(SYMBOL, side, quantity, order_type=kind, **{**priced, **over})


POLLER_TAKES = inspect.signature(FillReconcileScheduler).parameters
"고치기 전의 소스로 표를 뜰 때는 자금을 받지 않는다."

WATCHED: tuple[type[Event], ...] = (
    OrderRequestEvent,
    OrderSubmittedEvent,
    OrderFailedEvent,
    OrderRejectedEvent,
    NotificationEvent,
)


class Desk(Stack):
    """실전투자 계좌의 봇 하나와 그 주문의 길 전부."""

    def __init__(
        self,
        path: Path,
        exchange: Exchange,
        broker: Any = None,
        *,
        fees: bool = True,
    ) -> None:
        super().__init__(path, LIVE, fees=fees)
        self.exchange = exchange
        self.broker: Any = broker or adapter(exchange)  # type: ignore[arg-type]
        self.script = Script()
        self.parked = ParkedClock()
        self.seen: dict[type[Event], list[Any]] = {kind: [] for kind in WATCHED}

    async def _assemble(self, fund: bool, drain_interval: float) -> None:
        await super()._assemble(fund, drain_interval)
        self.account = self.accounts.get_sync(ACCOUNT)
        self.account.broker_config["is_paper"] = False
        self.gateway._default_rate_config = RateLimitConfig(10_000, 60)
        self.trades = TradeService(
            self.recorder, self.positions, PerformanceTracker(self.db)
        )
        ready = self.gateway._runtime_readiness
        self.engine = RuleEngine(
            self.bus,
            account_id=ACCOUNT,
            account_service=self.accounts,
            treasury=self.treasury,
            trade_service=self.trades,
            account=self.account,
            order_tracker=self.tracker,
            runtime_readiness=ready,
        )
        self.engine.set_market_price_resolver(self._price)
        self.treasury._order_reserve_price_resolver = self._price
        self.engine.start()
        self.poller = FillReconcileScheduler(
            broker=self.broker,
            order_tracker=self.tracker,
            fill_applier=self.applier,
            account_id=ACCOUNT,
            trade_service=self.trades,
            eventbus=self.bus,
            sync_interval=300.0,
            **{k: self.treasury for k in ("treasury",) if k in POLLER_TAKES},
        )
        for kind in WATCHED:
            self.bus.subscribe(kind, self._record, priority=0)

    async def _price(self, symbol: str) -> float:
        return LIMIT

    async def _validate(self, event: Any) -> None:
        """검증은 실제 규칙 엔진이 한다."""

    def _record(self, event: Event) -> None:
        self.seen[type(event)].append(event)

    # ── 봇 ──

    async def manage(
        self, strategy: type[Strategy] | None = None, *, start: bool = True, **_: Any
    ) -> BotManager:
        self.manager = manager = BotManager(
            self.bus,
            self.db,
            treasury_manager=self.treasuries,
            order_tracker=self.tracker,
            context_factory=SimpleNamespace(  # type: ignore[arg-type]
                _virtual_executor=self.virtual
            ),
            sleep=self.parked.sleep,
        )
        manager.set_pending_submits(self.gateway.pending_submits)
        self.gateway._bot_gate = manager
        await manager.initialize()
        self.bot = await manager.create_bot(
            BotConfig(
                bot_id=BOT,
                strategy_id="s1",
                account_id=ACCOUNT,
                auto_restart=False,
                interval_seconds=10,
            ),
            strategy or self.script.strategy(),
            StrategyContext(
                bot_id=BOT,
                data_provider=FakeDataProvider(),
                portfolio=LivePortfolioView(self.treasury, self.positions, ACCOUNT),
                order_view=LiveOrderView(self.tracker, ACCOUNT),
            ),
        )
        self._pace()
        if start:
            await manager.start_bot(BOT)
        self.forget()
        return manager

    def _pace(self) -> None:
        """실행의 루프가 간격 대신 ``script.step`` 을 기다려 스텝을 돌게 한다."""
        script, step = self.script, self.bot._supervised_step
        self.bot.config.interval_seconds = 0

        async def paced(run: Any, started: list[float]) -> bool:
            await script.step.wait()
            script.step.clear()
            try:
                return await step(run, started)
            finally:
                script.steps += 1

        self.bot._supervised_step = paced  # type: ignore[method-assign]

    async def step(self) -> None:
        """실행의 루프에서 스텝 하나를 끝까지 돌린다."""
        done = self.script.steps
        self.script.step.set()
        await until(lambda: self.script.steps > done, "스텝의 끝")

    async def enter(self, entry: str, *signals: Signal) -> None:
        """시그널과 취소를 스텝, 체결, 외부 시그널(취소는 주문 갱신도)로 낸다."""
        self.script.signals = list(signals)
        if entry == "step":
            await self.step()
        elif entry == "fill":
            await within(self.bot.on_order_filled(self.a_fill()))
            await hooks_done(self.bot)
        elif entry == "update":
            await within(self.bot.on_order_update(an_update()))
            await hooks_done(self.bot)
        else:
            await within(self.bot.on_external_signal(an_external_signal()))

    def a_fill(self) -> OrderFilledEvent:
        """전략의 체결 콜백을 부르기만 하는 체결."""
        return OrderFilledEvent(
            account_id=ACCOUNT, bot_id=BOT, symbol=SYMBOL, side="buy", quantity=1.0
        )

    async def give(self, *signals: Signal) -> list[str]:
        """스텝 하나로(마흔을 넘으면 나누어) 내고, 그 요청들의 주문 ID를 준다."""
        before = len(self.seen[OrderRequestEvent])
        for start in range(0, max(1, len(signals)), 40):
            await self.enter("step", *signals[start : start + 40])
        asked = self.seen[OrderRequestEvent][before:]
        return [str(event.event_id) for event in asked]

    async def suspend(self) -> None:
        """계좌를 정지하고 봇들의 처리와 계좌의 정리까지 기다린다."""
        self.account.status = AccountStatus.SUSPENDED
        event = AccountSuspendedEvent(account_id=ACCOUNT, reason="t", suspended_by="t")
        await within(self.bus.publish(event))
        await self.swept()

    async def swept(self) -> None:
        manager = self.manager
        assert manager is not None
        await until(
            lambda: not manager._settling and manager._suspension_cleanups == {},
            "계좌의 정리",
        )

    # ── 체결 ──

    async def poll(self) -> None:
        """폴러의 한 사이클과 체결의 발행."""
        await within(self.poller._poll_and_apply())
        await within(self.publisher.catch_up_once())
        if hasattr(self, "bot"):
            await hooks_done(self.bot)

    async def hold(self, quantity: float = LOT) -> None:
        """지정가 매수의 체결로 보유를 만든다. 뒤에 남는 이벤트는 지운다."""
        await self.give(signal("limit", quantity=quantity))
        self.exchange.fill(quantity)
        await self.poll()
        self.exchange.holding = quantity
        self.exchange.sent.clear()
        self.forget()

    # ── 관측 ──

    def forget(self) -> None:
        """지금까지 본 이벤트와 전략이 받은 상태를 지운다."""
        self.script.updates.clear()
        for events in self.seen.values():
            events.clear()

    def titles(self) -> list[str]:
        return [n.title for n in self.seen[NotificationEvent]]

    def codes(self) -> list[str]:
        return [f.error_code for f in self.seen[OrderFailedEvent]]

    async def open_orders(self) -> list[OrderTrackerRecord]:
        return await self.tracker.get_open_orders(ACCOUNT)

    async def status(self, order_id: str) -> str:
        record = await self.tracker.get(order_id)
        assert record is not None
        return record.status

    def reserved(self) -> dict[str, float]:
        return self.treasury.get_reservations(BOT)

    def available(self) -> float:
        return self.treasury.get_available(BOT)

    async def stop(self) -> StopCleanup:
        assert self.manager is not None
        cleanup = await within(self.manager.stop_bot(BOT))
        assert cleanup is not None
        return cleanup

    async def shut(self) -> None:
        """붙든 것을 놓고 봇과 서비스를 닫는다."""
        self.exchange.gate.set()
        if self.script.stuck is not None:
            self.script.stuck.set()
        try:
            if self.manager is not None:
                await stop_all_waiting(self.manager, self.parked)
        finally:
            await self.close()


def an_external_signal() -> ExternalSignalEvent:
    return ExternalSignalEvent(
        account_id=ACCOUNT, bot_id=BOT, signal_id="sig", symbol=SYMBOL
    )


def an_update() -> OrderSubmittedEvent:
    return OrderSubmittedEvent(
        account_id=ACCOUNT, bot_id=BOT, order_id="other", symbol=SYMBOL, side="buy"
    )


class Hands:
    """기동을 여러 번 할 수 있는 한 벌: 시계, 증권사, DB 파일.

    ``fees`` 를 끄는 것은 수수료를 적기 전의 코드로 뜬 표와 견주는 테스트뿐이다(#3962).
    """

    def __init__(self, path: Path, at: datetime = TEN) -> None:
        self.path = path
        self.clock = ManualClock(at)
        self.exchange = Exchange()
        self.broker: Any = None
        self.fees = True
        self.opened: list[Desk] = []

    async def boot(
        self, strategy: type[Strategy] | None = None, *, start: bool = True
    ) -> Desk:
        """새 서비스들을 같은 DB 파일과 증권사 위에 올린다."""
        fresh = not self.opened
        desk = Desk(self.path, self.exchange, self.broker, fees=self.fees)
        await desk.open(fund=fresh)
        self.opened.append(desk)
        await desk.manage(strategy, start=start)
        return desk

    async def reboot(self, *, start: bool = False) -> Desk:
        """서버를 끄고 다시 띄운다. 봇은 시작하지 않는다."""
        await self.opened[-1].shut()
        return await self.boot(start=start)


@pytest.fixture
async def hands(tmp_path: Path) -> AsyncIterator[Hands]:
    made = Hands(tmp_path / "ledger.db")
    with clock.use_clock(made.clock):
        try:
            yield made
        finally:
            for desk in reversed(made.opened):
                if desk.db._writer is not None:
                    await desk.shut()


@pytest.fixture
async def desk(hands: Hands) -> Desk:
    return await hands.boot()


__all__ = [
    "ACCOUNT",
    "BOT",
    "SYMBOL",
    "Desk",
    "Exchange",
    "Hands",
    "desk",
    "hands",
    "within",
]
