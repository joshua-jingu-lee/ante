"""계좌의 하루의 테스트가 함께 쓰는 틀 (#3900).

``old_*`` 는 고치기 전의 산식을 글자 그대로 옮긴 사본이다(고정된 아홉 시간의 차이).
``Books`` 는 실제 DB, 실제 자금, 실제 체결과 성과, 실제 규칙 엔진, 그리고
``main._init_daily_report_scheduler`` 가 조립한 실제 스케줄러다. 시계와 기다림만
가짜다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ante.main as main_module
from ante.account.crypto import encrypt_credentials
from ante.account.models import Account, TradingMode
from ante.account.service import AccountService
from ante.core import clock
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    DailyReportEvent,
    NotificationEvent,
    OrderModifyEvent,
    OrderModifyRejectedEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
    OrderValidatedEvent,
)
from ante.rule import RuleEngine
from ante.rule.base import Rule, RuleAction, RuleContext, RuleEvaluation, RuleResult
from ante.rule.global_rules import DailyLossLimitRule
from ante.trade.daily_report import DailyReportScheduler
from ante.trade.fill_applier import FillApplier
from ante.trade.fill_outbox import FillOutbox
from ante.trade.order_tracker import OrderTracker
from ante.trade.performance import PerformanceTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.trade.service import TradeService
from ante.treasury.treasury import Treasury
from tests.conftest import ManualClock
from tests.unit._readiness_gate_helpers import ready_registry
from tests.unit._rule_engine_helpers import StubTreasury

ACCT, BOT, STRATEGY = "acc", "bot-1", "s1"
SEOUL, NEW_YORK, SANTIAGO = "Asia/Seoul", "America/New_York", "America/Santiago"
BROKEN = "Mars/Olympus"

# ── 고치기 전의 산식 ──

OLD_KST = timezone(timedelta(hours=9))
OLD_DELAY = timedelta(minutes=30)


def old_today(moment: datetime) -> date:
    return moment.astimezone(OLD_KST).date()


def old_pnl_window(today: date) -> tuple[datetime, datetime]:
    start = datetime.combine(today, time(), tzinfo=OLD_KST)
    return start, start + timedelta(days=1)


def old_trade_window(today: date) -> tuple[datetime, datetime]:
    return (
        datetime.combine(today, time.min, tzinfo=OLD_KST),
        datetime.combine(today, time.max, tzinfo=OLD_KST),
    )


def old_next_run(moment: datetime, report_time: time) -> tuple[float, date]:
    """다음 실행까지의 초와 그때의 보고 날짜."""
    now = moment.astimezone(OLD_KST)
    target = datetime.combine(now.date(), report_time, tzinfo=OLD_KST)
    if now >= target:
        target += timedelta(days=1)
    return (target - now).total_seconds(), (target - OLD_DELAY).date()


def asked(moment: datetime) -> str:
    """질의에 넘어가는 글(``PerformanceTracker`` 와 ``TradeRecorder`` 가 쓰는 꼴)."""
    return moment.astimezone(UTC).isoformat()


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


# ── 계좌 ──


def account(
    broker_type: str = "test", zone: str = SEOUL, *, close: str = "15:30"
) -> Account:
    abroad = zone not in (SEOUL, "ROK", BROKEN)
    return Account(
        account_id=ACCT,
        name=ACCT,
        exchange="US" if abroad else "KRX",
        currency="USD" if abroad else "KRW",
        timezone=zone,
        trading_hours_start="00:00",
        trading_hours_end=close,
        trading_mode=(
            TradingMode.LIVE if broker_type == "kis-domestic" else TradingMode.VIRTUAL
        ),
        broker_type=broker_type,
        buy_commission_rate=Decimal("0"),
        sell_commission_rate=Decimal("0"),
    )


class OneAccount:
    """계좌 하나를 주는 계좌 서비스."""

    def __init__(self, given: Account) -> None:
        self.given = given

    async def get(self, account_id: str) -> Account:
        return self.given


# ── 주문 ──


def order(side: str = "buy", account_id: str = ACCT) -> OrderRequestEvent:
    return OrderRequestEvent(
        account_id=account_id,
        bot_id=BOT,
        strategy_id=STRATEGY,
        symbol="000001",
        side=side,
        quantity=1.0,
        order_type="limit",
        price=100.0,
    )


def modify(side: str = "buy", account_id: str = ACCT) -> OrderModifyEvent:
    return OrderModifyEvent(
        account_id=account_id,
        bot_id=BOT,
        strategy_id=STRATEGY,
        order_id="o-1",
        symbol="000001",
        side=side,
        quantity=1.0,
        price=90.0,
    )


ORDERS: dict[str, Callable[..., Any]] = {"new": order, "modify": modify}


# ── 엔진이 물은 날짜와 창 ──


class DateTreasury(StubTreasury):
    def __init__(self) -> None:
        super().__init__(prev_snapshot={"snapshot_date": "", "total_asset": 1e6})
        self.before: list[str] = []

    async def get_prev_day_snapshot(self, before_date: str) -> dict[str, Any] | None:
        self.before.append(before_date)
        return await super().get_prev_day_snapshot(before_date)


class WindowTrades:
    def __init__(self) -> None:
        self.windows: list[tuple[datetime, datetime]] = []

    async def get_positions(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []

    async def get_realized_pnl(
        self, *, account_id: str, start: datetime, end: datetime
    ) -> float:
        self.windows.append((start, end))
        return 0.0


class Asked:
    """가짜 조회 위의 실제 엔진. 주문마다 물은 날짜와 창을 적는다."""

    def __init__(
        self, given: Account, accounts: Any = None, bus: EventBus | None = None
    ) -> None:
        self.bus = bus or EventBus()
        self.account_id = given.account_id
        self.treasury, self.trades = DateTreasury(), WindowTrades()
        self.passed: list[Any] = []
        self.refused: list[str] = []
        engine = self.engine = RuleEngine(
            eventbus=self.bus,
            account_id=self.account_id,
            treasury=self.treasury,  # type: ignore[arg-type]
            trade_service=self.trades,  # type: ignore[arg-type]
            account=given,
            account_service=accounts or OneAccount(given),
            runtime_readiness=ready_registry(
                self.account_id,
                broker_type=given.broker_type,
                trading_mode=given.trading_mode,
            ),
        )
        engine.start()
        listen(self.bus, self.passed, self.refused)

    async def ask(self, lane: str, side: str) -> tuple[str, str, str]:
        """분모의 조회에 넘긴 날짜와 손익의 창의 양끝(질의의 글)."""
        self.treasury.before.clear()
        self.trades.windows.clear()
        event = ORDERS[lane](side, self.account_id)
        await self.bus.publish(event)
        assert self.refused == []
        [before], [(start, end)] = self.treasury.before, self.trades.windows
        return before, asked(start), asked(end)


def listen(bus: EventBus, passed: list[Any], refused: list[str]) -> None:
    bus.subscribe(OrderValidatedEvent, passed.append, priority=-1000)
    for kind in (OrderRejectedEvent, OrderModifyRejectedEvent):
        bus.subscribe(kind, lambda e: refused.append(e.reason), priority=-1000)


# ── 스케줄러의 기다림 ──


class Waits:
    """``daily_report`` 의 ``asyncio.sleep`` 만 바꿔 기다린 초와 깬 시각을 적는다."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, manual: ManualClock) -> None:
        self.manual = manual
        self.delays: list[float] = []
        self.woke: list[datetime] = []
        self.left = 0
        self.before_run: Callable[[], Awaitable[None]] | None = None
        monkeypatch.setattr(
            "ante.trade.daily_report.asyncio",
            SimpleNamespace(
                sleep=self._sleep,
                create_task=asyncio.create_task,
                CancelledError=asyncio.CancelledError,
            ),
        )

    async def _sleep(self, delay: float) -> None:
        if self.left == 0:
            raise asyncio.CancelledError
        self.left -= 1
        self.delays.append(delay)
        self.manual.advance(delay)
        self.woke.append(clock.now(UTC))
        if self.before_run is not None:
            await self.before_run()

    async def loop(self, scheduler: DailyReportScheduler, runs: int) -> None:
        """실제 ``_loop`` 를 ``runs`` 번 돌린다. 조립이 띄운 태스크는 먼저 멈춘다."""
        await scheduler.stop()
        self.left = runs
        with pytest.raises(asyncio.CancelledError):
            await scheduler._loop()
        assert self.left == 0


# ── 실제 조립 ──


class Recorded(Rule):
    """평가의 문맥을 적고 통과시킨다."""

    def __init__(self) -> None:
        super().__init__("recorded", {"priority": -100})
        self.contexts: list[RuleContext] = []

    def evaluate(self, context: RuleContext) -> RuleEvaluation:
        self.contexts.append(context)
        return RuleEvaluation(
            rule_id=self.rule_id,
            rule_name=self.name,
            result=RuleResult.PASS,
            action=RuleAction.LOG,
            message="recorded",
        )


class Books:
    def __init__(self, db: Database, accounts: AccountService, given: Account) -> None:
        self.db, self.accounts, self.account = db, accounts, given
        self.bus = EventBus()
        self.positions = PositionHistory(db)
        self.recorder = TradeRecorder(db, self.positions)
        self.tracker, self.outbox = OrderTracker(db), FillOutbox(db)
        self.applier = FillApplier(
            db=db,
            order_tracker=self.tracker,
            position_history=self.positions,
            eventbus=self.bus,
            outbox=self.outbox,
        )
        ready = ready_registry(
            ACCT, broker_type=given.broker_type, trading_mode=given.trading_mode
        )
        self.treasury = Treasury(
            db,
            self.bus,
            account_id=ACCT,
            currency=given.currency,
            runtime_readiness=ready,
            broker_type=given.broker_type,
            trading_mode=given.trading_mode,
        )
        self.performance = PerformanceTracker(db)
        self.trades = TradeService(self.recorder, self.positions, self.performance)
        self.engine = RuleEngine(
            eventbus=self.bus,
            account_id=ACCT,
            treasury=self.treasury,
            trade_service=self.trades,
            account=given,
            account_service=accounts,
            runtime_readiness=ready,
        )
        self.seen = Recorded()
        self.passed: list[Any] = []
        self.refused: list[str] = []
        self.reports: list[DailyReportEvent] = []
        self.notices: list[NotificationEvent] = []
        self.services = main_module.Services()
        self.count = 0

    async def open(self) -> None:
        for part in (self.positions, self.recorder, self.tracker, self.outbox):
            await part.initialize()
        await self.treasury.initialize()
        if self.treasury.get_budget(BOT) is None:
            await self.treasury.set_account_balance(1_000_000.0)
            await self.treasury.allocate(BOT, 1_000_000.0)
        self.engine.add_account_rule(self.seen)
        self.engine.add_account_rule(
            DailyLossLimitRule("limit", {"max_daily_loss_percent": 0.05})
        )
        self.engine.start()
        listen(self.bus, self.passed, self.refused)
        self.bus.subscribe(DailyReportEvent, self.reports.append, priority=-1000)
        self.bus.subscribe(NotificationEvent, self.notices.append, priority=-1000)
        self.services = main_module.Services(
            eventbus=self.bus,
            account_service=self.accounts,
            treasury_manager=SimpleNamespace(get=lambda _: self.treasury),
            performance_tracker=self.performance,
            trade_recorder=self.recorder,
            position_history=self.positions,
        )
        await main_module._init_daily_report_scheduler(self.services)

    async def close(self) -> None:
        for scheduler in self.services.daily_report_schedulers.values():
            await scheduler.stop()

    @property
    def scheduler(self) -> DailyReportScheduler:
        return self.services.daily_report_schedulers[ACCT]

    async def fill(self, side: str, at: datetime, price: float, qty: float) -> None:
        self.count += 1
        await self.applier.apply_direct_fill(
            account_id=ACCT,
            order_id=f"fill-{self.count}",
            bot_id=BOT,
            strategy_id=STRATEGY,
            symbol="000001",
            side=side,
            quantity=qty,
            price=price,
            commission=0.0,
            order_type="limit",
            exchange=self.account.exchange,
            timestamp=at,
        )

    async def lose(self, amount: float, at: datetime) -> None:
        """한 시간 앞에 산 것을 ``at`` 에 팔아 ``amount`` 를 잃는다."""
        await self.fill("buy", at - timedelta(hours=1), 100_000.0, 1.0)
        await self.fill("sell", at, 100_000.0 - amount, 1.0)

    async def snapshot(self, day: str, total_asset: float) -> None:
        await self.db.execute(
            "INSERT INTO treasury_daily_snapshots "
            "(account_id, snapshot_date, total_asset) VALUES (?, ?, ?)",
            (ACCT, day, total_asset),
        )

    async def judge(self, lane: str, side: str = "buy") -> RuleContext:
        """주문 하나를 내고 룰이 받은 문맥을 준다. 결과는 ``refused`` 에 남는다."""
        self.refused.clear()
        self.passed.clear()
        event = ORDERS[lane](side)
        await self.bus.publish(event)
        return self.seen.contexts[-1]

    async def rows(self) -> list[dict[str, Any]]:
        return await self.treasury.get_snapshots("2000-01-01", "2099-12-31")


async def store(db: Database, given: Account) -> None:
    """검사를 지나지 않고 계좌의 행을 넣는다(옛 버전이 남긴 행을 흉내 낸다)."""
    await db.execute(
        "INSERT INTO accounts (account_id, name, exchange, currency, timezone, "
        "trading_hours_start, trading_hours_end, trading_mode, broker_type, "
        "credentials, broker_config, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)",
        (
            given.account_id,
            given.account_id,
            given.exchange,
            given.currency,
            given.timezone,
            given.trading_hours_start,
            given.trading_hours_end,
            given.trading_mode.value,
            given.broker_type,
            encrypt_credentials({}),
            json.dumps(given.broker_config),
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
        ),
    )


async def load(db: Database) -> AccountService:
    accounts = AccountService(db=db, eventbus=EventBus())
    await accounts.initialize()
    return accounts


@asynccontextmanager
async def books(path: Path, given: Account | None) -> AsyncIterator[Books]:
    """계좌를 저장하고 다시 읽어 조립한다. ``None`` 이면 있는 DB 를 다시 연다."""
    db = Database(str(path))
    await db.connect()
    try:
        await load(db)
        if given is not None:
            await store(db, given)
        accounts = await load(db)
        made = Books(db, accounts, await accounts.get(ACCT))
        try:
            await made.open()
            yield made
        finally:
            await made.close()
    finally:
        await db.close()
