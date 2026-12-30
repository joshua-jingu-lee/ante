"""주문의 정정이 새 주문과 같은 계좌 상태의 확인을 거친다 (#3714).

실제 EventBus, RuleEngine, APIGateway, AccountService(DB), OrderTracker(DB)를
배선하고 증권사만 가짜로 둔다. 정지된 계좌와 상태를 조회할 수 없는 계좌의
정정은 규칙 엔진과 게이트웨이의 두 층에서 거부되고, 취소는 그대로 지나간다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.account import AccountService
from ante.account.gate import build_not_ready_notification
from ante.account.models import Account, AccountStatus, TradingMode
from ante.bot import BotConfig, BotManager
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    NotificationEvent,
    OrderCancelEvent,
    OrderCancelledEvent,
    OrderModifyEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
)
from ante.gateway import APIGateway
from ante.notification.base import NotificationAdapter, NotificationLevel
from ante.notification.service import NotificationService
from ante.rule import RuleEngine
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    Strategy,
    StrategyContext,
    StrategyMeta,
)
from ante.trade.order_tracker import OrderTracker
from tests.unit._async_test_utils import hooks_done

ACC = "main"
BOT = "bot-3714"
STRATEGY = "strat-3714"
ORDER = "ord-3714"
SYMBOL = "005930"
NOT_READY_TITLE = "주문 차단: account not_ready"
DEADLINE = 5.0


class _Captured:
    def __init__(self, bus: EventBus) -> None:
        self.rejected: list[OrderModifyRejectedEvent] = []
        self.executed: list[OrderModifyExecutedEvent] = []
        self.cancelled: list[OrderCancelledEvent] = []
        self.notifications: list[NotificationEvent] = []
        bus.subscribe(OrderModifyRejectedEvent, self._add(self.rejected))
        bus.subscribe(OrderModifyExecutedEvent, self._add(self.executed))
        bus.subscribe(OrderCancelledEvent, self._add(self.cancelled))
        bus.subscribe(NotificationEvent, self._add(self.notifications))

    @staticmethod
    def _add(target: list[Any]) -> Callable[[object], Any]:
        async def _handler(event: object) -> None:
            target.append(event)

        return _handler


class _CallbackRateLimiter:
    """``acquire()``의 기다림 안에서 콜백을 기다리는 호출 한도."""

    def __init__(self, on_acquire: Callable[[], Any]) -> None:
        self._on_acquire = on_acquire
        self.acquired = 0

    async def acquire(self) -> None:
        self.acquired += 1
        await self._on_acquire()


class _CancellingDb:
    """``execute``만 작업 취소로 끝내고 나머지는 실제 DB에 넘긴다."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        raise asyncio.CancelledError

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)


class _Rig:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.bus = EventBus()
        self.cap = _Captured(self.bus)
        self.broker = AsyncMock()
        self.broker.modify_order = AsyncMock(return_value="brk-2")
        self.broker.cancel_order = AsyncMock(return_value=True)
        self.svc = AccountService(db, self.bus)
        self.tracker = OrderTracker(db)
        self.engine: RuleEngine | None = None
        self.gateway: APIGateway | None = None

    async def setup(self, *, side: str = "sell") -> None:
        await self.svc.initialize()
        await self.svc.create(
            Account(
                account_id=ACC,
                name="정정 확인",
                exchange="KRX",
                currency="KRW",
                broker_type="kis-domestic",
                trading_mode=TradingMode.LIVE,
                broker_config={"is_paper": False},
                credentials={
                    "app_key": "k",
                    "app_secret": "s",
                    "account_no": "00000000-01",
                },
            )
        )
        self.svc.get_broker = AsyncMock(return_value=self.broker)  # type: ignore[method-assign]
        await self.tracker.initialize()
        await self.tracker.open(
            order_id=ORDER,
            account_id=ACC,
            bot_id=BOT,
            strategy_id=STRATEGY,
            broker_order_id="brk-3714",
            symbol=SYMBOL,
            side=side,
            order_type="limit",
            ordered_qty=10.0,
            submitted_date="2026-12-19",
            order_price=50000.0,
        )
        self.engine = RuleEngine(
            eventbus=self.bus,
            account_id=ACC,
            account_service=self.svc,
            order_tracker=self.tracker,
        )
        self.engine.start()
        self.gateway = APIGateway(
            account_service=self.svc,
            eventbus=self.bus,
            order_tracker=self.tracker,
        )
        self.gateway.start()

    def teardown(self) -> None:
        if self.gateway is not None:
            self.gateway.stop()

    async def suspend(self, *, persist: bool = True) -> None:
        if persist:
            await self.svc.suspend(ACC, reason="test", suspended_by="test")
            return
        real = self.svc._db
        self.svc._db = _CancellingDb(real)  # type: ignore[assignment]
        try:
            await self.svc.suspend(ACC, reason="test", suspended_by="test")
        except asyncio.CancelledError:
            pass
        finally:
            self.svc._db = real

    def make_status_unavailable(self) -> None:
        self.svc.get = AsyncMock(side_effect=RuntimeError("lookup down"))  # type: ignore[method-assign]

    def hold_rate_limiter(self, on_acquire: Callable[[], Any]) -> _CallbackRateLimiter:
        assert self.gateway is not None
        limiter = _CallbackRateLimiter(on_acquire)
        self.gateway._rate_limiters[ACC] = limiter  # type: ignore[assignment]
        return limiter

    def modify(self, *, price: float = 49000.0) -> OrderModifyEvent:
        return OrderModifyEvent(
            account_id=ACC,
            bot_id=BOT,
            strategy_id=STRATEGY,
            order_id=ORDER,
            quantity=0.0,
            price=price,
            reason="reprice",
        )

    def not_ready_notifications(self) -> list[NotificationEvent]:
        return [n for n in self.cap.notifications if n.title == NOT_READY_TITLE]


@pytest.fixture
async def db(tmp_path: Any) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "modify_gate.db"))
    await database.connect()
    try:
        yield database
    finally:
        await asyncio.wait_for(database.close(), timeout=DEADLINE)


@pytest.fixture
async def rig(db: Database) -> AsyncIterator[_Rig]:
    r = _Rig(db)
    try:
        await r.setup()
        yield r
    finally:
        r.teardown()


def _assert_single_rejection(rig: _Rig, reason: str, *, side: str = "sell") -> None:
    assert [e.reason for e in rig.cap.rejected] == [reason]
    rejected = rig.cap.rejected[0]
    assert (rejected.order_id, rejected.symbol, rejected.side) == (ORDER, SYMBOL, side)
    assert rig.cap.executed == []
    rig.broker.modify_order.assert_not_called()
    notes = rig.not_ready_notifications()
    assert len(notes) == 1
    expected = build_not_ready_notification(account_id=ACC, reason=reason, side=side)
    assert (notes[0].level, notes[0].category) == ("error", "system")
    assert notes[0].message == expected.message


class TestRuleEngineLayer:
    @pytest.mark.parametrize("persist", [True, False])
    async def test_suspended_account_modify_rejected_by_rule_engine(
        self, rig: _Rig, persist: bool
    ) -> None:
        """정지된 계좌의 정정은 규칙 엔진이 거부하고 증권사에 닿지 않는다."""
        await rig.suspend(persist=persist)
        assert (await rig.svc.get(ACC)).status == AccountStatus.SUSPENDED
        event = rig.modify()

        await rig.bus.publish(event)

        _assert_single_rejection(rig, "account_suspended")
        assert getattr(event, "_consumed", False) is True
        rig.svc.get_broker.assert_not_called()  # type: ignore[attr-defined]

    async def test_status_unavailable_modify_rejected_by_rule_engine(
        self, rig: _Rig
    ) -> None:
        """계좌 상태를 조회할 수 없으면 규칙 엔진이 정정을 거부한다."""
        rig.make_status_unavailable()
        event = rig.modify()

        await rig.bus.publish(event)

        _assert_single_rejection(rig, "account_status_unavailable")
        assert getattr(event, "_consumed", False) is True
        rig.svc.get_broker.assert_not_called()  # type: ignore[attr-defined]


class TestGatewayLayer:
    async def test_suspension_during_rate_limit_wait_blocks_modify(
        self, rig: _Rig
    ) -> None:
        """규칙 엔진을 지난 정정은 게이트웨이의 기다림 뒤 계좌 상태로 거부된다."""
        limiter = rig.hold_rate_limiter(rig.suspend)

        await rig.bus.publish(rig.modify())

        assert limiter.acquired == 1
        rig.svc.get_broker.assert_awaited_once_with(ACC)  # type: ignore[attr-defined]
        _assert_single_rejection(rig, "account_suspended")

    async def test_suspension_during_broker_wait_blocks_modify(self, rig: _Rig) -> None:
        """증권사 객체를 기다리는 사이의 정지도 게이트웨이가 거부한다."""

        async def _get_broker(account_id: str) -> Any:
            await rig.suspend()
            return rig.broker

        rig.svc.get_broker = AsyncMock(side_effect=_get_broker)  # type: ignore[method-assign]

        await rig.bus.publish(rig.modify())

        rig.svc.get_broker.assert_awaited_once_with(ACC)
        _assert_single_rejection(rig, "account_suspended")

    async def test_status_unavailable_during_wait_blocks_modify(
        self, rig: _Rig
    ) -> None:
        """규칙 엔진을 지난 뒤 상태를 조회할 수 없게 되면 게이트웨이가 거부한다."""

        async def _break() -> None:
            rig.make_status_unavailable()

        limiter = rig.hold_rate_limiter(_break)

        await rig.bus.publish(rig.modify())

        assert limiter.acquired == 1
        rig.svc.get_broker.assert_awaited_once_with(ACC)  # type: ignore[attr-defined]
        _assert_single_rejection(rig, "account_status_unavailable")


class TestStateCombinations:
    async def test_gateway_rejects_modify_when_suspended_in_memory_only(
        self, rig: _Rig
    ) -> None:
        """계좌의 상태가 메모리에서만 정지인 때 게이트웨이가 정정을 거부한다."""

        async def _suspend() -> None:
            await rig.suspend(persist=False)

        limiter = rig.hold_rate_limiter(_suspend)

        await rig.bus.publish(rig.modify())

        assert limiter.acquired == 1
        rig.svc.get_broker.assert_awaited_once_with(ACC)  # type: ignore[attr-defined]
        _assert_single_rejection(rig, "account_suspended")

    async def test_gateway_rejects_modify_when_account_lookup_is_missing(
        self, rig: _Rig
    ) -> None:
        """계좌 서비스에 조회의 길이 없을 때 게이트웨이가 정정을 거부한다."""

        async def _drop_lookup() -> None:
            rig.svc.get = None  # type: ignore[assignment,method-assign]

        limiter = rig.hold_rate_limiter(_drop_lookup)

        await rig.bus.publish(rig.modify())

        assert limiter.acquired == 1
        rig.svc.get_broker.assert_awaited_once_with(ACC)  # type: ignore[attr-defined]
        _assert_single_rejection(rig, "account_status_unavailable")

    async def test_rule_engine_rejects_modify_when_rules_unavailable_and_suspended(
        self, rig: _Rig
    ) -> None:
        """규칙을 쓸 수 없고 계좌도 정지인 때 규칙 엔진이 정정을 거부한다."""
        assert rig.engine is not None
        rig.engine.mark_rules_unavailable("test")
        await rig.suspend()
        event = rig.modify()

        await rig.bus.publish(event)

        assert [e.reason for e in rig.cap.rejected] == [
            "account_not_ready: rules_unavailable"
        ]
        assert getattr(event, "_consumed", False) is True
        assert rig.cap.executed == []
        rig.broker.modify_order.assert_not_called()
        rig.svc.get_broker.assert_not_called()  # type: ignore[attr-defined]


class TestPassThrough:
    async def test_active_account_modify_reaches_broker(self, rig: _Rig) -> None:
        """활성 계좌의 정정은 그대로 증권사에 닿는다."""
        await rig.bus.publish(rig.modify())

        rig.broker.modify_order.assert_awaited_once_with(
            "brk-3714", quantity=10.0, price=49000.0, order_type="limit"
        )
        assert [e.order_id for e in rig.cap.executed] == [ORDER]
        assert rig.cap.rejected == []
        assert rig.not_ready_notifications() == []

    @pytest.mark.parametrize("state", ["suspended", "unavailable"])
    async def test_cancel_reaches_broker_regardless_of_account_status(
        self, rig: _Rig, state: str
    ) -> None:
        """정지되거나 상태를 조회할 수 없는 계좌에서도 취소는 증권사에 닿는다."""
        if state == "suspended":
            await rig.suspend()
        else:
            rig.make_status_unavailable()

        await rig.bus.publish(
            OrderCancelEvent(
                account_id=ACC,
                bot_id=BOT,
                strategy_id=STRATEGY,
                order_id=ORDER,
                reason="cleanup",
            )
        )

        rig.broker.cancel_order.assert_awaited_once()
        assert [e.order_id for e in rig.cap.cancelled] == [ORDER]
        assert rig.not_ready_notifications() == []


class _FakeAdapter(NotificationAdapter):
    def __init__(self) -> None:
        self.rich: list[tuple[str, str]] = []

    async def send(self, level: NotificationLevel, message: str) -> bool:
        return True

    async def send_rich(
        self,
        level: NotificationLevel,
        title: str,
        body: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        self.rich.append((title, body))
        return True


async def _drained(service: NotificationService) -> None:
    while True:
        task = service._drain_task
        idle = not service._queue and not service._critical
        if idle and (task is None or task.done()):
            return
        await asyncio.sleep(0.01)


class _FakeDataProvider(DataProvider):
    async def get_ohlcv(self, symbol, timeframe="1d", limit=100):  # type: ignore[override]
        import polars as pl

        return pl.DataFrame({"close": [100.0]})

    async def get_current_price(self, symbol):  # type: ignore[override]
        return 100.0

    async def get_indicator(self, symbol, indicator, params=None):  # type: ignore[override]
        return {}


class _FakePortfolio(PortfolioView):
    def get_positions(self, bot_id):  # type: ignore[override]
        return {}

    def get_balance(self, bot_id):  # type: ignore[override]
        return {"total": 1.0, "available": 1.0}


class _FakeOrders(OrderView):
    def get_open_orders(self, bot_id):  # type: ignore[override]
        return []


class _CapturingStrategy(Strategy):
    meta = StrategyMeta(name="capture3714", version="1.0.0", description="test")

    def __init__(self, ctx: StrategyContext) -> None:
        super().__init__(ctx=ctx)
        self.updates: list[dict[str, Any]] = []

    async def on_step(self, context):  # type: ignore[override]
        return []

    async def on_order_update(self, update):  # type: ignore[override]
        self.updates.append(update)


class TestOperatorAndStrategy:
    async def test_repeated_modify_rejections_send_one_notification(
        self, rig: _Rig
    ) -> None:
        """같은 계좌의 정정 거부의 알림은 되풀이가 억제되어 한 번 나간다."""
        adapter = _FakeAdapter()
        service = NotificationService(adapter=adapter, eventbus=rig.bus)
        service.subscribe()
        try:
            await rig.suspend()
            await rig.bus.publish(rig.modify(price=49000.0))
            await rig.bus.publish(rig.modify(price=48000.0))
            await asyncio.wait_for(_drained(service), timeout=DEADLINE)

            assert [e.reason for e in rig.cap.rejected] == ["account_suspended"] * 2
            assert len(rig.not_ready_notifications()) == 2
            sent = [r for r in adapter.rich if r[0] == NOT_READY_TITLE]
            assert len(sent) == 1
        finally:
            await asyncio.wait_for(service.stop(grace=1.0), timeout=DEADLINE)

    async def test_strategy_receives_modify_rejected_with_account_reason(
        self, rig: _Rig, db: Database
    ) -> None:
        """전략은 정정의 거부를 계좌 상태의 사유와 함께 주문 갱신으로 받는다."""
        ctx = StrategyContext(
            bot_id=BOT,
            data_provider=_FakeDataProvider(),
            portfolio=_FakePortfolio(),
            order_view=_FakeOrders(),
        )
        manager = BotManager(eventbus=rig.bus, db=db)
        await manager.initialize()
        try:
            bot = await manager.create_bot(
                BotConfig(bot_id=BOT, strategy_id=STRATEGY, account_id=ACC),
                _CapturingStrategy,
                ctx,
            )
            strategy = _CapturingStrategy(ctx=ctx)
            bot.strategy = strategy
            await rig.suspend(persist=False)

            await rig.bus.publish(rig.modify())
            await hooks_done(bot)

            assert len(strategy.updates) == 1
            update = strategy.updates[0]
            assert update["status"] == "modify_rejected"
            assert update["reason"] == "account_suspended"
            assert (update["order_id"], update["symbol"], update["side"]) == (
                ORDER,
                SYMBOL,
                "sell",
            )
            rig.broker.modify_order.assert_not_called()
        finally:
            await asyncio.wait_for(manager.stop_all(), timeout=DEADLINE)
