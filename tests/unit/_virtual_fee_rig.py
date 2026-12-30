"""계좌 하나의 예약, 가상 체결, 정산, 손익을 실제 DB로 잇는 틀 (#3918).

``TreasuryManager`` 가 만든 자금 관리와 가상 실행기와 체결 반영에 같은 계좌를 준다.
시세와 계좌의 조회만 가짜다.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from types import SimpleNamespace
from typing import Any

from ante.account.models import Account, TradingMode, commission_rates
from ante.account.presets import BROKER_PRESETS
from ante.account.readiness import (
    ALL_FLAGS,
    RuntimeReadinessRegistry,
    is_flag_exempt,
)
from ante.bot.providers.virtual import VirtualExecutor
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
    OrderValidatedEvent,
)
from ante.main import _account_fees
from ante.trade.fill_applier import FillApplier
from ante.trade.fill_outbox import FillOutbox, FillOutboxPublisher
from ante.trade.order_tracker import OrderTracker
from ante.trade.performance import PerformanceTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.treasury.manager import TreasuryManager
from ante.treasury.treasury import Treasury
from tests.unit._fill_reports import apply_fill

SYMBOL = "005930"
QUOTE = 70_000.0
DAY = "20261227"
RATED_TYPES = ("test", "mock", "kis-domestic")
BUY_RATE, SELL_RATE = "0.00015", "0.00195"
"``rated_account`` 의 두 율."
WATCHED = (OrderApprovedEvent, OrderFilledEvent, OrderFailedEvent, OrderRejectedEvent)


def account(
    name: str,
    broker_type: str,
    buy: str | Decimal,
    sell: str | Decimal,
    *,
    mode: TradingMode = TradingMode.VIRTUAL,
    currency: str = "KRW",
    is_paper: bool = True,
) -> Account:
    preset = BROKER_PRESETS[broker_type]
    return Account(
        account_id=name,
        name=name,
        exchange=preset.exchange,
        currency=currency,
        trading_mode=mode,
        broker_type=broker_type,
        broker_config={"is_paper": is_paper} if broker_type == "kis-domestic" else {},
        buy_commission_rate=Decimal(buy),
        sell_commission_rate=Decimal(sell),
        market_order_reserve_buffer_rate=preset.market_order_reserve_buffer_rate,
    )


def rated_account(broker_type: str) -> Account:
    """국내의 율을 넣은 가상 계좌."""
    return account(f"virtual-{broker_type}", broker_type, BUY_RATE, SELL_RATE)


def ready(*accounts: Account) -> RuntimeReadinessRegistry:
    registry = RuntimeReadinessRegistry()
    for acct in accounts:
        for flag in ALL_FLAGS:
            if not is_flag_exempt(
                flag, broker_type=acct.broker_type, trading_mode=acct.trading_mode
            ):
                registry.mark_ready(acct.account_id, flag)
    return registry


class Accounts:
    """계좌의 ID로 그 계좌를 돌려주는 조회."""

    def __init__(self, *accounts: Account) -> None:
        self._known = {acct.account_id: acct for acct in accounts}

    def store(self, name: str, acct: Any) -> None:
        """뒤의 조회가 돌려줄 계좌를 바꾼다."""
        self._known[name] = acct

    async def get(self, account_id: str) -> Account:
        return self._known[account_id]

    def commission_rates(self, account_id: str) -> tuple[float, float] | None:
        return commission_rates(self._known[account_id])

    def get_sync(self, account_id: str) -> Account:
        return self._known[account_id]


async def quote(symbol: str, *, account_id: str = "") -> float:
    return QUOTE


def executor(bus: EventBus, *accounts: Account, **over: Any) -> VirtualExecutor:
    """계좌마다 봇 ``bot-<계좌>`` 를 등록하고 구독한 실행기."""
    made = VirtualExecutor(
        eventbus=bus,
        gateway=SimpleNamespace(get_current_price=quote),  # type: ignore[arg-type]
        runtime_readiness=ready(*accounts),
        account_service=Accounts(*accounts),  # type: ignore[arg-type]
        **over,
    )
    for acct in accounts:
        made.register_bot(bot_of(acct))
    made.subscribe()
    return made


def bot_of(acct: Account) -> str:
    return f"bot-{acct.account_id}"


def order(
    kind: type[Any], acct: Account, side: str, quantity: float, price: float | None
) -> Any:
    """``price`` 가 없으면 시장가인 주문 이벤트."""
    name = "market" if price is None else "limit"
    return kind(
        account_id=acct.account_id,
        order_id=f"{acct.account_id}-{side}-{name}-{quantity:g}-{price or 0:g}",
        bot_id=bot_of(acct),
        strategy_id="s1",
        symbol=SYMBOL,
        side=side,
        quantity=quantity,
        price=price,
        order_type=name,
        exchange=acct.exchange,
    )


class Book:
    """계좌 하나의 자금과 원장."""

    def __init__(self, db: Database, acct: Account) -> None:
        self.db, self.account, self.bot = db, acct, bot_of(acct)
        self.bus = EventBus()
        self.positions = PositionHistory(db)
        self.recorder = TradeRecorder(db, self.positions)
        self.tracker = OrderTracker(db)
        self.outbox = FillOutbox(db)
        self.applier = FillApplier(
            db=db,
            order_tracker=self.tracker,
            position_history=self.positions,
            eventbus=self.bus,
            outbox=self.outbox,
            fees=partial(_account_fees, Accounts(acct)),
        )
        self.publisher = FillOutboxPublisher(outbox=self.outbox, eventbus=self.bus)
        self.performance = PerformanceTracker(db)
        self.seen: list[Any] = []
        self.treasury: Treasury

    async def open(self, available: float) -> Book:
        for part in (self.positions, self.recorder, self.tracker, self.outbox):
            await part.initialize()
        self.recorder.subscribe(self.bus)
        manager = TreasuryManager(
            self.db,
            self.bus,
            order_tracker=self.tracker,
            runtime_readiness=ready(self.account),
        )
        self.treasury = await manager.create_treasury(self.account)
        manager.set_order_reserve_price_resolver(self.account.account_id, quote)
        await self.treasury.set_account_balance(1e9)
        await self.treasury.allocate(self.bot, available)
        self.executor = executor(self.bus, self.account, fill_applier=self.applier)
        for kind in WATCHED:
            self.bus.subscribe(kind, self.seen.append, priority=-1000)
        return self

    def store(self, acct: Any) -> None:
        """실행기가 다음 주문부터 읽을 계좌를 바꾼다. 자금 관리는 그대로다."""
        self.executor._account_service.store(self.account.account_id, acct)  # type: ignore[union-attr]

    async def send(self, side: str, quantity: float, price: float | None) -> str:
        """규칙을 지난 주문을 낸다. 그 주문의 ID를 준다."""
        event = order(OrderValidatedEvent, self.account, side, quantity, price)
        await self.bus.publish(event)
        return str(event.order_id)

    async def broker_fill(self, side: str, quantity: float, price: float) -> None:
        """증권사를 거친 체결 하나: 추적, 누적 체결의 반영, 발행."""
        order_id = await self.send(side, quantity, price)
        await self.tracker.open(
            order_id=order_id,
            account_id=self.account.account_id,
            bot_id=self.bot,
            strategy_id="s1",
            broker_order_id=f"odno-{order_id}",
            symbol=SYMBOL,
            side=side,
            order_type="limit",
            ordered_qty=quantity,
            order_price=price,
            exchange=self.account.exchange,
            submitted_date=DAY,
        )
        applied = await apply_fill(
            self.applier,
            account_id=self.account.account_id,
            broker_order_id=f"odno-{order_id}",
            observed_cumulative=quantity,
            avg_price=price,
            submitted_date=DAY,
        )
        assert applied == quantity
        assert await self.publisher.catch_up_once() == 1

    def of(self, kind: type[Any]) -> list[Any]:
        return [event for event in self.seen if isinstance(event, kind)]

    @property
    def funds(self) -> dict[str, float]:
        budget = self.treasury.get_budget(self.bot)
        assert budget is not None
        names = ("available", "reserved", "spent", "returned")
        return {name: getattr(budget, name) for name in names}

    async def realized(self) -> float:
        return await self.performance.get_realized_pnl(
            account_id=self.account.account_id,
            start=datetime(2000, 1, 1, tzinfo=UTC),
            end=datetime(2100, 1, 1, tzinfo=UTC),
        )

    async def commissions(self) -> list[float]:
        rows = await self.db.fetch_all("SELECT commission FROM trades ORDER BY rowid")
        return [float(row["commission"]) for row in rows]


def rejects_buy(daily_pnl: float, prev_total_asset: float = 1_000_000.0) -> bool:
    """기본 한도(5%)의 일일 손실 규칙이 새 매수를 거부하는가."""
    from ante.rule.base import RuleContext, RuleResult
    from ante.rule.global_rules import DailyLossLimitRule

    context = RuleContext(
        account_id="acc-rule",
        bot_id="b",
        strategy_id="s1",
        symbol=SYMBOL,
        side="buy",
        quantity=1.0,
        daily_pnl=daily_pnl,
        prev_day_total_asset=prev_total_asset,
    )
    verdict = DailyLossLimitRule("dl", {"max_daily_loss_percent": 0.05})
    return verdict.evaluate(context).result is RuleResult.REJECT
