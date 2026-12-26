"""주문 요청부터 체결·제출·추적까지를 실제로 이은 틀 (#3853, #3867).

규칙 엔진, 자금, 가상 실행기, 게이트웨이, 추적기, 스탑 관리자와 SQLite DB가 실제이고,
증권사와 계좌 조회와 시세만 가짜다.
"""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace
from typing import Any

from ante.account.models import Account, TradingMode
from ante.bot.providers.virtual import VirtualExecutor
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import (
    Event,
    NotificationEvent,
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
    OrderValidatedEvent,
    StopOrderRegisteredEvent,
)
from ante.gateway.gateway import APIGateway
from ante.gateway.rate_limiter import RateLimitConfig
from ante.gateway.stop_order import StopOrderManager
from ante.main import _subscribe_order_tracker
from ante.rule.engine import RuleEngine
from ante.trade.order_tracker import OrderTracker
from ante.treasury.treasury import Treasury
from tests.unit._readiness_gate_helpers import ready_registry

ACCT = "acct1"
BOT = "bot1"
SYMBOL = "005930"
PRICE = 1000.0

RECORDED: tuple[type[Event], ...] = (
    OrderValidatedEvent,
    OrderRejectedEvent,
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    StopOrderRegisteredEvent,
    NotificationEvent,
)


class FakeBroker:
    """접수한 주문만 적는 증권사."""

    def __init__(self) -> None:
        self.placed: list[dict[str, Any]] = []

    async def place_order(self, **kw: Any) -> str:
        self.placed.append(kw)
        return f"bk-{len(self.placed)}"


class Chain:
    """한 계좌의 주문의 길 전부."""

    def __init__(self, db: Database, account: Account) -> None:
        self.account = account
        self.bus = EventBus()
        self.broker: Any = FakeBroker()
        self.reserved: list[str] = []
        self.seen: dict[type[Event], list[Any]] = {kind: [] for kind in RECORDED}
        live = account.trading_mode == TradingMode.LIVE
        ready = ready_registry(
            ACCT, broker_type=account.broker_type, trading_mode=account.trading_mode
        )
        service: Any = SimpleNamespace(get=self._get, get_broker=self._get_broker)
        self.treasury = Treasury(
            db,
            self.bus,
            account_id=ACCT,
            order_reserve_price_resolver=self._price,
            runtime_readiness=ready,
            broker_type=account.broker_type,
            trading_mode=account.trading_mode,
        )
        self.engine = RuleEngine(
            self.bus,
            account_id=ACCT,
            account_service=service,
            treasury=self.treasury,
            account=account,
            runtime_readiness=ready,
        )
        self.engine.set_market_price_resolver(self._price)
        self.stops = StopOrderManager(self.bus)
        self.tracker = OrderTracker(db)
        _subscribe_order_tracker(self.bus, self.tracker)
        self.gateway = APIGateway(
            account_service=service,
            eventbus=self.bus,
            rate_config=RateLimitConfig(max_requests=1000, window_seconds=60),
            order_tracker=self.tracker,
            runtime_readiness=ready,
        )
        quotes: Any = SimpleNamespace(get_current_price=self._price)
        self.executor = VirtualExecutor(
            self.bus,
            gateway=quotes,
            runtime_readiness=ready,
            account_service=service,
        )
        if not live:
            self.executor.register_bot(BOT)

    async def start(self) -> None:
        await self.tracker.initialize()
        await self.treasury.initialize()
        await self.treasury.set_account_balance(10_000_000.0)
        await self.treasury.allocate(BOT, 10_000_000.0)
        reserve = self.treasury.reserve_for_order

        async def counted(bot_id: str, order_id: str, amount: float) -> bool:
            self.reserved.append(order_id)
            return await reserve(bot_id, order_id, amount)

        self.treasury.reserve_for_order = counted  # type: ignore[method-assign]
        self.engine.start()
        self.executor.subscribe()
        self.stops.start()
        self.gateway.start()
        for kind in RECORDED:
            self.bus.subscribe(kind, self._record)

    async def ask(self, kind: Any, side: str = "sell", **over: Any) -> None:
        """주문 하나를 낸다. 가격 둘은 어느 유형에서나 유효한 값이다."""
        priced = kind not in ("market", "stop")
        await self.bus.publish(
            OrderRequestEvent(
                **{
                    "account_id": ACCT,
                    "bot_id": BOT,
                    "strategy_id": "st1",
                    "symbol": SYMBOL,
                    "side": side,
                    "quantity": 1.0,
                    "order_type": kind,
                    "price": PRICE if priced else None,
                    "stop_price": PRICE,
                    **over,
                }
            )
        )

    def counts(self) -> Counter[str]:
        """이 계좌에서 일어난 일의 수. 0인 것은 담지 않는다."""
        return +Counter(
            {
                "검증": len(self.seen[OrderValidatedEvent]),
                "거부": len(self.seen[OrderRejectedEvent]),
                "실패": len(self.seen[OrderFailedEvent]),
                "예약": len(self.reserved),
                "체결": len(self.seen[OrderFilledEvent]),
                "제출": len(self.broker.placed),
                "등록": len(self.stops.active_orders),
                "등록 통보": len(self.seen[StopOrderRegisteredEvent]),
                "알림": len(self.seen[NotificationEvent]),
            }
        )

    def _record(self, event: Event) -> None:
        self.seen[type(event)].append(event)

    async def _get(self, account_id: str) -> Account:
        return self.account

    async def _get_broker(self, account_id: str) -> Any:
        return self.broker

    async def _price(self, symbol: str, **_: Any) -> float:
        return PRICE
