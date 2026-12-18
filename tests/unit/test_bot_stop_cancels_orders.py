"""봇 정지가 그 봇의 미체결 주문을 취소하고 스탑 주문을 만료시킨다 (#3049).

실제 ``EventBus``·``OrderTracker``(DB)·``APIGateway``(취소 경로)·``StopOrderManager``
위에서 정지 종류별로 취소 여부를 고정한다. 브로커만 가짜다.
"""

from __future__ import annotations

import asyncio
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.bot import (
    BotConfig,
    BotManager,
    BotNotFoundError,
    BotStateConflict,
    BotStatus,
    SignalKeyManager,
)
from ante.bot.manager import StopCleanup
from ante.broker.fill_scheduler import business_date_kst
from ante.core import Database, clock
from ante.eventbus import EventBus
from ante.eventbus.events import (
    AccountSuspendedEvent,
    BotStartedEvent,
    BotStopEvent,
    BotStoppedEvent,
    NotificationEvent,
    OrderCancelEvent,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
    OrderRequestEvent,
    StopOrderExpiredEvent,
)
from ante.gateway import APIGateway, RateLimitConfig
from ante.gateway.stop_order import StopOrderManager
from ante.ipc.registry import _handle_bot_start, _handle_bot_stop
from ante.ipc.requests import BotStartRequest, BotStopRequest
from ante.main import _subscribe_order_tracker
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    Strategy,
    StrategyContext,
    StrategyMeta,
)
from ante.strategy.base import Signal
from ante.strategy.registry import StrategyRegistry
from ante.trade.fill_applier import FillApplier
from ante.trade.order_tracker import OrderTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.treasury import Treasury

ACCT = "acc-test"
ACCT2 = "acc-two"
SWEEP_TITLE = "계좌 정지 — 주문 정리 결과"
SWEEP_FAILED_TITLE = "계좌 정지 — 주문 정리 실패, 직접 확인 필요"
BOT = "bot-a"
OTHER = "bot-b"


class FakeDataProvider(DataProvider):
    async def get_ohlcv(self, symbol, timeframe="1d", limit=100):
        import polars as pl

        return pl.DataFrame({"close": [100.0]})

    async def get_current_price(self, symbol):
        return 100.0

    async def get_indicator(self, symbol, indicator, params=None):
        return {}


class FakePortfolioView(PortfolioView):
    def get_positions(self, bot_id):
        return {}

    def get_balance(self, bot_id):
        return {"total": 1000000.0, "available": 500000.0}


class FakeOrderView(OrderView):
    def get_open_orders(self, bot_id):
        return []


class Idle(Strategy):
    meta = StrategyMeta(name="idle", version="1.0.0", description="test")

    async def on_step(self, context):
        return []


class Failing(Strategy):
    meta = StrategyMeta(name="failing", version="1.0.0", description="test")

    async def on_step(self, context):
        raise RuntimeError("boom")


class Overflowing(Strategy):
    meta = StrategyMeta(name="overflow", version="1.0.0", description="test")

    async def on_step(self, context):
        return [Signal(symbol="005930", side="buy", quantity=1.0)] * 2


class QueueThenBlock(Strategy):
    """첫 스텝에서 취소 액션을 쌓고 끝나지 않는다. 다음 세대의 스텝은 빈 목록."""

    meta = StrategyMeta(name="queue", version="1.0.0", description="test")
    calls = 0

    async def on_step(self, context):
        type(self).calls += 1
        if type(self).calls == 1:
            self.ctx.cancel_order("ord-strategy", reason="strategy-action")
            await asyncio.Event().wait()
        return []


class QueueThenFail(Strategy):
    """첫 스텝에서 취소 액션을 쌓고 예외로 ERROR 전이. 다음 세대는 빈 목록."""

    meta = StrategyMeta(name="queue-fail", version="1.0.0", description="test")
    calls = 0

    async def on_step(self, context):
        type(self).calls += 1
        if type(self).calls == 1:
            self.ctx.cancel_order("ord-strategy", reason="strategy-action")
            raise RuntimeError("boom")
        return []


class FakeBroker:
    """취소 결과를 고를 수 있는 가짜 브로커. 응답 전에 여러 번 await 한다."""

    def __init__(self) -> None:
        self.result: Any = True
        self.calls: list[str] = []
        self.completed: list[str] = []
        self.gate: asyncio.Event | None = None

    async def cancel_order(self, broker_order_id: str) -> bool:
        self.calls.append(broker_order_id)
        if self.gate is not None:
            await self.gate.wait()
        for _ in range(3):
            await asyncio.sleep(0.001)
        self.completed.append(broker_order_id)
        if isinstance(self.result, Exception):
            raise self.result
        return bool(self.result)


class Rig:
    def __init__(
        self,
        db: Database,
        tmp_path: Path,
        rate_config: RateLimitConfig | None = None,
    ) -> None:
        self.db = db
        self.tmp_path = tmp_path
        self.rate_config = rate_config
        self.bus = EventBus()
        self.tracker = OrderTracker(db=db)
        self.broker = FakeBroker()
        self.trade_service = SimpleNamespace(get_positions=AsyncMock(return_value=[]))
        self.log: list[tuple[str, Any]] = []

    async def setup(self) -> None:
        await self.tracker.initialize()
        _subscribe_order_tracker(self.bus, self.tracker)
        account_service = SimpleNamespace(
            get_broker=AsyncMock(return_value=self.broker)
        )
        self.gateway = APIGateway(
            account_service=account_service,  # type: ignore[arg-type]
            eventbus=self.bus,
            rate_config=self.rate_config,
            order_tracker=self.tracker,
        )
        self.gateway.start()
        self.stops = StopOrderManager(eventbus=self.bus)
        self.stops.start()
        self.manager = BotManager(
            eventbus=self.bus,
            db=self.db,
            order_tracker=self.tracker,
            trade_service=self.trade_service,  # type: ignore[arg-type],
            supervised=False,
        )
        await self.manager.initialize()
        self.manager.set_stop_order_manager(self.stops)
        for event_type, name in (
            (OrderCancelEvent, "cancel"),
            (OrderCancelledEvent, "cancelled"),
            (OrderCancelFailedEvent, "cancel_failed"),
            (StopOrderExpiredEvent, "stop_expired"),
            (OrderRequestEvent, "request"),
            (BotStartedEvent, "started"),
        ):
            self.bus.subscribe(event_type, self._recorder(name), priority=100)
        self.bus.subscribe(NotificationEvent, self._on_notification)

    def _recorder(self, name: str):
        async def _record(event: object) -> None:
            self.log.append((name, event))

        return _record

    async def _on_notification(self, event: object) -> None:
        assert isinstance(event, NotificationEvent)
        if event.title == "봇 중지":
            self.log.append(("notify", event))
        elif event.title == SWEEP_TITLE:
            self.log.append(("sweep", event))
        elif event.title == SWEEP_FAILED_TITLE:
            self.log.append(("sweep_failed", event))

    def events(self, name: str) -> list[Any]:
        return [e for n, e in self.log if n == name]

    def names(self) -> list[str]:
        return [n for n, _ in self.log]

    async def make_bot(
        self,
        bot_id: str = BOT,
        strategy_cls: type[Strategy] = Idle,
        account_id: str = ACCT,
        **cfg: Any,
    ):
        ctx = StrategyContext(
            bot_id=bot_id,
            data_provider=FakeDataProvider(),
            portfolio=FakePortfolioView(),
            order_view=FakeOrderView(),
        )
        cfg.setdefault("auto_restart", False)
        config = BotConfig(
            bot_id=bot_id, strategy_id="s1", account_id=account_id, **cfg
        )
        return await self.manager.create_bot(config, strategy_cls, ctx)

    async def seed(
        self,
        order_id: str,
        bot_id: str = BOT,
        *,
        side: str = "buy",
        qty: float = 10,
        account_id: str = ACCT,
    ) -> None:
        await self.tracker.open(
            order_id=order_id,
            account_id=account_id,
            bot_id=bot_id,
            strategy_id="s1",
            broker_order_id=f"bk-{order_id}",
            symbol="005930",
            side=side,
            order_type="limit",
            ordered_qty=qty,
            submitted_date=business_date_kst(clock.now(UTC)),
            order_price=10_000.0,
        )

    async def status(self, order_id: str) -> str:
        record = await self.tracker.get(order_id)
        assert record is not None
        return record.status

    async def register_stop(
        self, bot_id: str = BOT, *, stop_price: float = 9_000.0, account_id: str = ACCT
    ):
        return await self.stops.register(
            order_id=f"req-{bot_id}",
            bot_id=bot_id,
            strategy_id="s1",
            symbol="005930",
            side="sell",
            quantity=5.0,
            order_type="stop",
            stop_price=stop_price,
            account_id=account_id,
        )


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(str(tmp_path / "stop.db"))
    await database.connect()
    yield database
    try:
        await asyncio.wait_for(database.close(), timeout=5.0)
    except TimeoutError:
        pass


@pytest.fixture
async def rig(db: Database, tmp_path: Path, request: pytest.FixtureRequest):
    r = Rig(db, tmp_path, getattr(request, "param", None))
    await r.setup()
    yield r
    if r.broker.gate is not None:
        r.broker.gate.set()
    await _drain_cleanups(r)
    for bot in list(r.manager._bots.values()):
        if bot._run.task and not bot._run.task.done():
            bot._run.task.cancel()
    try:
        await asyncio.wait_for(r.manager.stop_all(), timeout=5.0)
    except TimeoutError:
        pass


async def _drain_cleanups(rig: Rig) -> None:
    for _ in range(10):
        tasks = list(rig.manager._suspension_cleanups.values())
        if not tasks:
            return
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5.0)
        assert all(t.exception() is None for t in tasks)
    raise AssertionError("계좌 정지 정리 태스크가 끝나지 않았다")


async def _wait_status(bot: Any, status: BotStatus) -> None:
    for _ in range(500):
        if bot.status == status:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"봇 상태가 {status}가 되지 않았다: {bot.status}")


async def _running(rig: Rig, strategy_cls: type[Strategy] = Idle, **cfg: Any):
    bot = await rig.make_bot(strategy_cls=strategy_cls, **cfg)
    await rig.manager.start_bot(BOT)
    return bot


async def _errored(rig: Rig):
    bot = await _running(rig, Failing)
    await _wait_status(bot, BotStatus.ERROR)
    return bot


# ── 정지 종류별 취소 여부 ─────────────────────────


async def test_stop_bot_cancels_open_order(rig: Rig) -> None:
    await _running(rig)
    await rig.seed("ord-1")

    cleanup = await rig.manager.stop_bot(BOT)

    cancels = rig.events("cancel")
    assert [(e.order_id, e.reason, e.bot_id) for e in cancels] == [
        ("ord-1", "bot_stopped", BOT)
    ]
    assert rig.broker.completed == ["bk-ord-1"]
    assert await rig.status("ord-1") == "cancelled"
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed) == (1, 0)


async def test_stop_bot_from_error_cancels(rig: Rig) -> None:
    await _errored(rig)
    await rig.seed("ord-1")

    await rig.manager.stop_bot(BOT)

    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    assert await rig.status("ord-1") == "cancelled"


async def test_rule_bot_stop_event_cancels(rig: Rig) -> None:
    bot = await _running(rig)
    await rig.seed("ord-1")

    await rig.bus.publish(BotStopEvent(account_id=ACCT, bot_id=BOT, reason="rule"))

    assert bot.status == BotStatus.STOPPED
    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]


async def _register_s2(rig: Rig) -> str:
    source = (
        "from ante.strategy import Strategy, StrategyMeta\n\n\n"
        "class S2(Strategy):\n"
        '    meta = StrategyMeta(name="s2", version="1.0.0", description="t")\n\n'
        "    async def on_step(self, context):\n"
        "        return []\n"
    )
    path = rig.tmp_path / "s2.py"
    path.write_text(source, encoding="utf-8")
    registry = StrategyRegistry(rig.db)
    await registry.initialize()
    meta = StrategyMeta(name="s2", version="1.0.0", description="t")
    return (await registry.register(path, meta)).strategy_id


async def test_assign_strategy_cancels_before_restart(rig: Rig) -> None:
    s2 = await _register_s2(rig)
    bot = await _running(rig)
    await rig.seed("ord-1")
    rig.log.clear()

    await rig.manager.assign_strategy(BOT, s2)

    assert bot.status == BotStatus.RUNNING
    names = rig.names()
    assert names.count("cancel") == 1
    assert names.index("cancelled") < names.index("started")
    assert await rig.status("ord-1") == "cancelled"


@pytest.mark.parametrize(
    "state",
    ["running", "stopped", "error", "running-failing", "created", "created-failing"],
)
async def test_delete_bot_cancels_before_liquidation(rig: Rig, state: str) -> None:
    if state.endswith("-failing"):
        rig.broker.result = False
    if state == "error":
        await _errored(rig)
    elif state.startswith("created"):
        await rig.make_bot()
    else:
        await _running(rig)
    if state == "stopped":
        await rig.manager.stop_bot(BOT)
    await rig.seed("ord-1")
    rig.trade_service.get_positions.return_value = [
        SimpleNamespace(symbol="005930", quantity=3.0, account_id=ACCT, exchange="KRX")
    ]
    rig.log.clear()

    await rig.manager.delete_bot(BOT, handle_positions="liquidate")

    names = rig.names()
    assert names.count("cancel") == 1
    if state.endswith("-failing"):
        assert names.index("cancel_failed") < names.index("request")
        assert await rig.status("ord-1") == "open"
    else:
        assert names.index("cancelled") < names.index("request")
        assert await rig.status("ord-1") == "cancelled"
    assert BOT not in rig.manager._bots
    with pytest.raises(BotNotFoundError):
        await rig.manager.delete_bot(BOT)


async def test_delete_created_bot_without_orders_cleans_nothing(rig: Rig) -> None:
    await rig.make_bot()
    rig.log.clear()

    await rig.manager.delete_bot(BOT)

    assert rig.events("cancel") == []
    assert rig.events("stop_expired") == []
    assert rig.events("notify") == []
    assert rig.manager._last_cleanup == {}
    row = await rig.db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (BOT,))
    assert row is not None
    assert row["status"] == "deleted"


async def test_self_stop_completes_broker_cancel(rig: Rig) -> None:
    bot = await rig.make_bot(strategy_cls=Overflowing, max_signals_per_step=1)
    bot._max_consecutive_failures = 1
    await rig.seed("ord-1")
    await rig.register_stop()

    await rig.manager.start_bot(BOT)
    task = bot._run.task
    assert task is not None
    await asyncio.wait_for(asyncio.shield(task), timeout=5.0)

    assert not task.cancelled()
    assert bot.status == BotStatus.STOPPED
    assert rig.broker.completed == ["bk-ord-1"]
    assert await rig.status("ord-1") == "cancelled"
    assert [e.reason for e in rig.events("stop_expired")] == ["bot_stopped"]
    assert len(rig.events("notify")) == 1


async def test_account_suspension_of_running_bot_cancels(rig: Rig) -> None:
    bot = await _running(rig)
    await rig.seed("ord-1")

    await rig.bus.publish(AccountSuspendedEvent(account_id=ACCT, reason="halt"))
    await _drain_cleanups(rig)

    assert bot.status == BotStatus.STOPPED
    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]


async def test_stop_all_does_not_cancel(rig: Rig) -> None:
    bot = await _running(rig)
    await rig.seed("ord-1")
    stop_id = await rig.register_stop()

    await rig.manager.stop_all()

    assert bot.status == BotStatus.STOPPED
    assert rig.events("cancel") == []
    assert rig.events("stop_expired") == []
    assert rig.stops.get_order(stop_id) in rig.stops.active_orders
    assert await rig.status("ord-1") == "open"
    assert len(rig.events("notify")) == 1


async def test_error_transition_does_not_cancel(rig: Rig) -> None:
    await rig.make_bot(strategy_cls=Failing)
    await rig.seed("ord-1")
    stop_id = await rig.register_stop()

    bot = rig.manager.get_bot(BOT)
    assert bot is not None
    await rig.manager.start_bot(BOT)
    await _wait_status(bot, BotStatus.ERROR)
    await asyncio.sleep(0.05)

    assert rig.events("cancel") == []
    assert rig.events("stop_expired") == []
    assert rig.stops.get_order(stop_id) in rig.stops.active_orders
    assert await rig.status("ord-1") == "open"


# ── 대상 범위 ──────────────────────────────────


async def test_targets_only_own_open_orders_from_db(rig: Rig) -> None:
    await rig.make_bot(OTHER)
    await _running(rig)
    await rig.seed("ord-mine")
    await rig.seed("ord-other", bot_id=OTHER)
    await rig.seed("ord-done")
    await rig.tracker.mark_terminal("ord-done", "rejected")
    rig.tracker._open_cache.clear()

    await rig.manager.stop_bot(BOT)

    assert [e.order_id for e in rig.events("cancel")] == ["ord-mine"]
    assert await rig.status("ord-other") == "open"
    assert await rig.status("ord-done") == "rejected"


async def test_stop_orders_expire_once_and_do_not_trigger(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await rig.make_bot(OTHER)
    await _running(rig)
    mine = await rig.register_stop(BOT)
    other = await rig.register_stop(OTHER)

    cleanup = await rig.manager.stop_bot(BOT)

    expired = rig.events("stop_expired")
    assert [(e.stop_order_id, e.reason) for e in expired] == [(mine, "bot_stopped")]
    assert cleanup is not None
    assert [o.stop_order_id for o in cleanup.stop_orders] == [mine]
    assert [o.stop_order_id for o in rig.stops.active_orders] == [other]

    monkeypatch.setattr(rig.stops, "_is_in_session", lambda order, now: True)
    rig.log.clear()
    await rig.stops.on_price_update("005930", 8_000.0, account_id=ACCT)

    assert [e.bot_id for e in rig.events("request")] == [OTHER]


# ── 실패·알림 ──────────────────────────────────


@pytest.mark.parametrize("result", [False, RuntimeError("broker down")])
async def test_cancel_failure_does_not_fail_stop(rig: Rig, result: Any) -> None:
    bot = await _running(rig)
    await rig.seed("ord-1")
    rig.broker.result = result

    cleanup = await rig.manager.stop_bot(BOT)

    assert bot.status == BotStatus.STOPPED
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed) == (0, 1)
    assert await rig.status("ord-1") == "open"
    assert len(rig.events("cancel_failed")) == 1
    [note] = rig.events("notify")
    assert "실패 1건" in note.message


async def test_notification_after_cleanup_with_counts(rig: Rig) -> None:
    await _running(rig)
    await rig.seed("ord-1")
    await rig.seed("ord-2")
    await rig.seed("ord-3")
    await rig.register_stop(stop_price=68_000.0)

    async def _fail_third(broker_order_id: str) -> bool:
        rig.broker.calls.append(broker_order_id)
        await asyncio.sleep(0)
        return broker_order_id != "bk-ord-3"

    rig.broker.cancel_order = _fail_third  # type: ignore[method-assign]

    await rig.manager.stop_bot(BOT)

    names = rig.names()
    assert names.count("notify") == 1
    notify_at = names.index("notify")
    assert all(
        i < notify_at
        for i, n in enumerate(names)
        if n in ("cancel", "cancelled", "cancel_failed", "stop_expired")
    )
    [note] = rig.events("notify")
    assert f"`{BOT}`" in note.message
    assert "미체결 주문 취소: 2건 (실패 1건)" in note.message
    assert "스탑 주문 만료: 1건" in note.message
    assert "005930 sell stop 68,000" in note.message


async def test_suppressed_notification_still_cancels(rig: Rig) -> None:
    await _running(rig)
    await rig.seed("ord-1")

    cleanup = await rig.manager.stop_bot(BOT, suppress_notification=True)

    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    assert rig.events("notify") == []
    assert cleanup is not None
    assert cleanup.cancelled == 1


@pytest.mark.parametrize("restart_before_cleanup", [False, True])
async def test_stop_bot_result_is_not_mixed_with_earlier_stop(
    rig: Rig, restart_before_cleanup: bool
) -> None:
    bot = await _running(rig)
    await rig.seed("ord-1")
    await rig.bus.publish(AccountSuspendedEvent(account_id=ACCT, reason="halt"))
    await _drain_cleanups(rig)
    assert bot.status == BotStatus.STOPPED
    assert await rig.status("ord-1") == "cancelled"

    await rig.manager.start_bot(BOT)
    if restart_before_cleanup:

        async def _restart(event: object) -> None:
            if isinstance(event, BotStoppedEvent) and bot.status == BotStatus.STOPPED:
                await bot.start()

        rig.bus.subscribe(BotStoppedEvent, _restart, priority=90)
    cleanup = await rig.manager.stop_bot(BOT)

    if restart_before_cleanup:
        assert cleanup is None
    else:
        assert cleanup is not None
        assert (cleanup.cancelled, cleanup.failed, cleanup.stop_orders) == (0, 0, ())


async def test_restarted_before_cleanup_skips(rig: Rig) -> None:
    bot = await _running(rig)
    await rig.seed("ord-1")

    async def _restart(event: object) -> None:
        if isinstance(event, BotStoppedEvent) and bot.status == BotStatus.STOPPED:
            await bot.start()

    rig.bus.subscribe(BotStoppedEvent, _restart, priority=90)

    cleanup = await rig.manager.stop_bot(BOT)

    assert bot.status == BotStatus.RUNNING
    assert cleanup is None
    assert rig.events("cancel") == []
    assert await rig.status("ord-1") == "open"


# ── 대기 액션 ──────────────────────────────────


async def test_cancelling_stop_drops_pending_actions(rig: Rig) -> None:
    QueueThenBlock.calls = 0
    bot = await _running(rig, QueueThenBlock)
    for _ in range(100):
        if bot._ctx._pending_actions:
            break
        await asyncio.sleep(0.01)
    assert bot._ctx._pending_actions

    await rig.manager.stop_bot(BOT)
    await rig.manager.start_bot(BOT)
    for _ in range(100):
        if QueueThenBlock.calls >= 2:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)

    assert QueueThenBlock.calls >= 2
    assert [e.reason for e in rig.events("cancel")] == []


async def test_error_transition_keeps_pending_actions(rig: Rig) -> None:
    QueueThenFail.calls = 0
    bot = await _running(rig, QueueThenFail)
    await _wait_status(bot, BotStatus.ERROR)

    await rig.manager.resume_bot(BOT)
    for _ in range(100):
        if rig.events("cancel"):
            break
        await asyncio.sleep(0.01)

    assert [e.reason for e in rig.events("cancel")] == ["strategy-action"]


# ── 예약과 늦은 체결 ────────────────────────────


async def _treasury(rig: Rig) -> Treasury:
    treasury = Treasury(
        db=rig.db,
        eventbus=rig.bus,
        account_id=ACCT,
        buy_commission_rate=0.0,
        sell_commission_rate=0.0,
        order_tracker=rig.tracker,
    )
    await treasury.initialize()
    await treasury.set_account_balance(1_000_000.0)
    await treasury.allocate(BOT, 1_000_000.0)
    assert await treasury.reserve_for_order(BOT, "ord-1", 100_000.0)
    return treasury


@pytest.mark.parametrize(
    ("result", "reservations"),
    [(True, {}), (False, {"ord-1": 100_000.0})],
)
async def test_reservation_follows_cancel_result(
    rig: Rig, result: bool, reservations: dict[str, float]
) -> None:
    treasury = await _treasury(rig)
    await _running(rig)
    await rig.seed("ord-1")
    rig.broker.result = result

    await rig.manager.stop_bot(BOT)

    assert treasury.get_reservations(BOT) == reservations
    budget = treasury.get_budget(BOT)
    assert budget is not None
    assert budget.reserved == sum(reservations.values())


async def test_late_fill_after_stop_cancel_is_applied(rig: Rig) -> None:
    treasury = await _treasury(rig)
    ph = PositionHistory(rig.db)
    await ph.initialize()
    await TradeRecorder(rig.db, ph).initialize()
    applier = FillApplier(
        db=rig.db, order_tracker=rig.tracker, position_history=ph, eventbus=rig.bus
    )
    await _running(rig)
    await rig.seed("ord-1")

    await rig.manager.stop_bot(BOT)
    assert await rig.status("ord-1") == "cancelled"

    delta = await applier.apply_cumulative(
        account_id=ACCT,
        broker_order_id="bk-ord-1",
        observed_cumulative=4.0,
        avg_price=10_000.0,
        submitted_date=business_date_kst(clock.now(UTC)),
    )

    assert delta == 4.0
    assert await rig.status("ord-1") == "cancelled"
    position = await ph.get_current(BOT, "005930", account_id=ACCT)
    assert position["quantity"] == 4.0
    budget = treasury.get_budget(BOT)
    assert budget is not None
    assert budget.spent == 40_000.0


# ── 리뷰 후속: 순서·재시작·조회 실패·서식·finally ──────


async def test_stop_order_expires_before_cancel_wait(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _running(rig)
    await rig.seed("ord-1")
    await rig.register_stop(BOT, stop_price=9_000.0)
    monkeypatch.setattr(rig.stops, "_is_in_session", lambda order, now: True)
    original = rig.broker.cancel_order

    async def _tick_then_cancel(broker_order_id: str) -> bool:
        await rig.stops.on_price_update("005930", 8_000.0, account_id=ACCT)
        return await original(broker_order_id)

    rig.broker.cancel_order = _tick_then_cancel  # type: ignore[method-assign]

    await rig.manager.stop_bot(BOT)

    assert rig.events("request") == []
    assert [e.reason for e in rig.events("stop_expired")] == ["bot_stopped"]
    assert await rig.status("ord-1") == "cancelled"


async def test_restart_during_cleanup_leaves_new_generation(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("WARNING", logger="ante.bot.manager")
    await _running(rig)
    await rig.seed("ord-1")
    await rig.seed("ord-2")
    old_stop = await rig.register_stop(BOT)
    original = rig.broker.cancel_order
    new_stop: list[str] = []

    async def _restart_then_cancel(broker_order_id: str) -> bool:
        if not new_stop:
            await rig.manager.start_bot(BOT)
            await rig.seed("ord-new")
            new_stop.append(await rig.register_stop(BOT))
        return await original(broker_order_id)

    rig.broker.cancel_order = _restart_then_cancel  # type: ignore[method-assign]

    cleanup = await rig.manager.stop_bot(BOT)

    bot = rig.manager.get_bot(BOT)
    assert bot is not None and bot.status == BotStatus.RUNNING
    assert [e.stop_order_id for e in rig.events("stop_expired")] == [old_stop]
    assert rig.stops.get_order(new_stop[0]) in rig.stops.active_orders
    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    assert await rig.status("ord-2") == "open"
    assert await rig.status("ord-new") == "open"
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed) == (1, 0)
    [interrupted] = [
        w for w in _manager_warnings(caplog) if "봇 정지 주문 정리 중단" in w
    ]
    assert BOT in interrupted
    assert "(상태 stopped → running, 세대 1 → 2)" in interrupted
    assert "재시작" not in interrupted


async def test_restop_during_cleanup_logs_start_and_current_generation(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("WARNING", logger="ante.bot.manager")
    await _running(rig)
    await rig.seed("ord-1")
    await rig.seed("ord-2")
    original = rig.broker.cancel_order
    inner: list[StopCleanup | None] = []

    async def _restart_stop_then_cancel(broker_order_id: str) -> bool:
        if not inner:
            inner.append(None)
            await rig.manager.start_bot(BOT)
            inner.append(await rig.manager.stop_bot(BOT))
        return await original(broker_order_id)

    rig.broker.cancel_order = _restart_stop_then_cancel  # type: ignore[method-assign]

    cleanup = await rig.manager.stop_bot(BOT)

    bot = rig.manager.get_bot(BOT)
    assert bot is not None and bot.status == BotStatus.STOPPED
    assert inner[1] == StopCleanup(cancelled=1, skipped=1)
    assert cleanup == StopCleanup(cancelled=1)
    assert sorted(e.order_id for e in rig.events("cancel")) == ["ord-1", "ord-2"]
    assert await rig.status("ord-2") == "cancelled"
    [interrupted] = [
        w for w in _manager_warnings(caplog) if "봇 정지 주문 정리 중단" in w
    ]
    assert BOT in interrupted
    assert "(상태 stopped → stopped, 세대 1 → 2)" in interrupted


async def test_open_order_lookup_failure_is_reported(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _running(rig)

    async def _boom(account_id: str) -> list[Any]:
        raise RuntimeError("db down")

    monkeypatch.setattr(rig.tracker, "get_open_orders", _boom)

    cleanup = await rig.manager.stop_bot(BOT)

    assert cleanup is not None and cleanup.lookup_failed
    [note] = rig.events("notify")
    assert "열린 주문 조회 실패 — 직접 확인 필요" in note.message


def test_summary_price_format_has_no_exponent() -> None:
    orders = (
        SimpleNamespace(symbol="005930", side="sell", stop_price=1_050_000.0),
        SimpleNamespace(symbol="AAPL", side="buy", stop_price=12.35),
    )
    lines = StopCleanup(stop_orders=orders).summary_lines()  # type: ignore[arg-type]

    assert "- 005930 sell stop 1,050,000" in lines
    assert "- AAPL buy stop 12.35" in lines


async def test_cleanup_error_still_closes_channel_and_clears_suppression(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[tuple[str, str]] = []
    rig.manager._signal_channel_registry = SimpleNamespace(  # type: ignore[assignment]
        close_bot=lambda bot_id, reason: closed.append((bot_id, reason))
    )
    await _running(rig)

    async def _boom(bot_id: str, reason: str) -> list[Any]:
        raise RuntimeError("expire failed")

    monkeypatch.setattr(rig.stops, "expire_for_bot", _boom)

    await rig.manager.stop_bot(BOT, suppress_notification=True)

    assert closed == [(BOT, "bot_stopped")]
    assert rig.events("notify") == []
    monkeypatch.undo()
    await rig.manager.start_bot(BOT)
    cleanup = await rig.manager.stop_bot(BOT)
    assert _notes(rig) == [_stop_message(BOT, cleanup)]


# ── 계좌 정지: 백그라운드 정리 (#3050) ──────────────


def _suspend(account_id: str = ACCT) -> AccountSuspendedEvent:
    return AccountSuspendedEvent(account_id=account_id, reason="halt")


async def _bot_in(rig: Rig, bot_id: str, state: str, account_id: str = ACCT) -> Any:
    strategy_cls = Failing if state == "error" else Idle
    bot = await rig.make_bot(bot_id, strategy_cls, account_id=account_id)
    if state == "created":
        return bot
    await rig.manager.start_bot(bot_id)
    if state == "error":
        await _wait_status(bot, BotStatus.ERROR)
    elif state == "stopped":
        await rig.manager.stop_bot(bot_id)
    return bot


async def _wait_calls(rig: Rig, count: int = 1) -> None:
    for _ in range(500):
        if len(rig.broker.calls) >= count:
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"브로커 취소 호출이 {count}건이 되지 않았다")


def _cancel_ids(rig: Rig) -> list[str]:
    return sorted(e.order_id for e in rig.events("cancel"))


def test_open_order_statuses_match_tracker_definition() -> None:
    from ante.bot.manager import _OPEN_ORDER_STATUSES
    from ante.trade.order_tracker import OPEN_STATUSES

    assert _OPEN_ORDER_STATUSES == {str(s) for s in OPEN_STATUSES}


def _cancel_event_owners(source: str) -> list[str]:
    import ast

    owners: list[str] = []

    def _visit(node: ast.AST, owner: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = owner
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                name = child.name
            if isinstance(child, ast.Call):
                func = child.func
                called = (
                    func.id
                    if isinstance(func, ast.Name)
                    else func.attr
                    if isinstance(func, ast.Attribute)
                    else None
                )
                if called == "OrderCancelEvent":
                    owners.append(name)
            _visit(child, name)

    _visit(ast.parse(source), "<module>")
    return owners


def test_cancel_event_owner_scan_sees_name_and_attribute_calls() -> None:
    source = (
        "def a():\n    OrderCancelEvent(order_id='x')\n"
        "async def b():\n    events.OrderCancelEvent(order_id='y')\n"
    )

    assert _cancel_event_owners(source) == ["a", "b"]


def test_order_cancel_event_is_built_only_in_request_cancel() -> None:
    import ante.bot.manager as manager_module

    source = Path(manager_module.__file__).read_text(encoding="utf-8")

    assert _cancel_event_owners(source) == ["_request_cancel"]


async def test_suspend_returns_before_broker_and_expires_stops_at_once(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _bot_in(rig, OTHER, "error")
    bot = await _running(rig)
    await rig.seed("ord-run")
    await rig.seed("ord-err", bot_id=OTHER)
    run_stop = await rig.register_stop(BOT)
    err_stop = await rig.register_stop(OTHER)
    rig.broker.gate = asyncio.Event()
    monkeypatch.setattr(rig.stops, "_is_in_session", lambda order, now: True)

    await asyncio.wait_for(rig.bus.publish(_suspend()), timeout=1.0)

    assert bot.status == BotStatus.STOPPED
    expired = sorted((e.stop_order_id, e.reason) for e in rig.events("stop_expired"))
    assert expired == sorted(
        [(run_stop, "account_suspended"), (err_stop, "account_suspended")]
    )
    assert rig.stops.active_orders == []
    await rig.stops.on_price_update("005930", 8_000.0, account_id=ACCT)
    assert rig.events("request") == []
    assert await rig.status("ord-run") == "open"

    await _wait_calls(rig)
    rig.broker.gate.set()
    await _drain_cleanups(rig)

    assert _cancel_ids(rig) == ["ord-err", "ord-run"]
    assert {e.reason for e in rig.events("cancel")} == {"account_suspended"}
    assert await rig.status("ord-run") == "cancelled"
    assert await rig.status("ord-err") == "cancelled"


@pytest.mark.parametrize(
    "rig", [RateLimitConfig(max_requests=100, window_seconds=60)], indirect=True
)
async def test_suspend_cleans_every_bot_state_and_orphans_only_in_account(
    rig: Rig,
) -> None:
    await _bot_in(rig, "bot-err", "error")
    await _bot_in(rig, "bot-stp", "stopped")
    await _bot_in(rig, "bot-new", "created")
    await _bot_in(rig, "bot-far", "error", account_id=ACCT2)
    await _bot_in(rig, "bot-run", "running")
    stops = {}
    for bot_id in ("bot-run", "bot-err", "bot-stp", "bot-new"):
        await rig.seed(f"ord-{bot_id}", bot_id=bot_id)
        stops[bot_id] = await rig.register_stop(bot_id)
    await rig.seed("ord-ghost", bot_id="ghost")
    await rig.seed("ord-far", bot_id="bot-far", account_id=ACCT2)
    far_stop = await rig.register_stop("bot-far", account_id=ACCT2)
    rig.log.clear()

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    assert _cancel_ids(rig) == sorted(
        ["ord-bot-run", "ord-bot-err", "ord-bot-stp", "ord-bot-new", "ord-ghost"]
    )
    assert sorted(e.stop_order_id for e in rig.events("stop_expired")) == sorted(
        stops.values()
    )
    assert {e.reason for e in rig.events("stop_expired")} == {"account_suspended"}
    assert await rig.status("ord-far") == "open"
    assert [o.stop_order_id for o in rig.stops.active_orders] == [far_stop]
    far = rig.manager.get_bot("bot-far")
    assert far is not None and far.status == BotStatus.ERROR
    [sweep] = rig.events("sweep")
    assert sweep.level == "info"
    assert sweep.category == "system"
    assert f"`{ACCT}`" in sweep.message
    assert "미체결 주문 취소: 5건 (실패 0건)" in sweep.message
    assert "스탑 주문 만료: 4건" in sweep.message
    assert "취소하지 않고 남긴" not in sweep.message


@pytest.mark.parametrize("stays_running", [False, True])
async def test_bot_whose_stop_raises_is_still_cleaned(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, stays_running: bool
) -> None:
    from ante.bot.bot import _transition_status

    bot = await _running(rig)
    await rig.seed("ord-1")
    stop_id = await rig.register_stop(BOT)
    real_stop = bot.stop

    async def _broken_stop() -> None:
        if not stays_running:
            _transition_status(bot, BotStatus.STOPPING)
        raise RuntimeError("stop broke")

    monkeypatch.setattr(bot, "stop", _broken_stop)

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    assert rig.manager._suspending_bot_ids == set()
    if not stays_running:
        assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
        assert [e.stop_order_id for e in rig.events("stop_expired")] == [stop_id]
        return
    assert rig.events("cancel") == []
    monkeypatch.setattr(bot, "stop", real_stop)
    cleanup = await rig.manager.stop_bot(BOT)
    assert cleanup is not None and cleanup.cancelled == 1
    assert [e.reason for e in rig.events("cancel")] == ["bot_stopped"]


@pytest.mark.parametrize(
    ("broken", "error"),
    [
        ("_expire_bot_orders", RuntimeError("subscriber broke")),
        ("_suspend_bot", RuntimeError("subscriber broke")),
        ("_suspend_bot", asyncio.CancelledError()),
    ],
)
async def test_subscriber_failure_still_starts_cleanup(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, broken: str, error: BaseException
) -> None:
    await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")

    async def _boom(*args: Any) -> Any:
        raise error

    monkeypatch.setattr(rig.manager, broken, _boom)

    if isinstance(error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await rig.bus.publish(_suspend())
    else:
        await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    assert await rig.status("ord-1") == "cancelled"


@pytest.mark.parametrize("result", [True, False])
async def test_manual_stop_during_suspend_cleanup_skips_in_flight_order(
    rig: Rig, result: bool
) -> None:
    await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")
    rig.broker.result = result
    rig.broker.gate = asyncio.Event()
    await rig.bus.publish(_suspend())
    await _wait_calls(rig)

    cleanup = await asyncio.wait_for(rig.manager.stop_bot(BOT), timeout=1.0)
    rig.broker.gate.set()
    await _drain_cleanups(rig)

    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed, cleanup.skipped) == (0, 0, 1)
    [note] = rig.events("notify")
    assert "취소하지 않고 남긴 열린 주문: 1건" in note.message
    [sweep] = rig.events("sweep")
    if result:
        assert "미체결 주문 취소: 1건 (실패 0건)" in sweep.message
    else:
        assert "미체결 주문 취소: 0건 (실패 1건)" in sweep.message
        assert sweep.level == "warning"
        assert await rig.status("ord-1") == "open"


async def test_suspend_during_manual_stop_cancel_skips_in_flight_order(
    rig: Rig,
) -> None:
    await _running(rig)
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    manual = asyncio.create_task(rig.manager.stop_bot(BOT))
    await _wait_calls(rig)

    await asyncio.wait_for(rig.bus.publish(_suspend()), timeout=1.0)
    await _drain_cleanups(rig)
    rig.broker.gate.set()
    cleanup = await asyncio.wait_for(manual, timeout=5.0)

    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    assert cleanup is not None and cleanup.cancelled == 1
    [sweep] = rig.events("sweep")
    assert "취소하지 않고 남긴 열린 주문: 1건" in sweep.message
    assert sweep.level == "warning"


def _use_treasury(rig: Rig, treasury: Treasury) -> None:
    rig.manager._treasury_manager = SimpleNamespace(  # type: ignore[assignment]
        get=lambda account_id: treasury, list_all=lambda: [treasury]
    )


async def _still_pending(task: asyncio.Task[Any]) -> bool:
    done, _ = await asyncio.wait({task}, timeout=0.5)
    return not done


def _assert_second_cancel(rig: Rig, result: bool) -> None:
    cancels = rig.events("cancel")
    if result:
        assert [e.order_id for e in cancels] == ["ord-1"]
        return
    assert [e.order_id for e in cancels] == ["ord-1", "ord-1"]
    assert cancels[1].reason == "bot_stopped"


@pytest.mark.parametrize("handle", ["keep", "liquidate"])
@pytest.mark.parametrize("result", [True, False])
@pytest.mark.parametrize("state", ["stopped", "created"])
async def test_delete_waits_for_in_flight_suspend_cancel(
    rig: Rig, state: str, result: bool, handle: str
) -> None:
    treasury = await _treasury(rig)
    await _bot_in(rig, BOT, state)
    _use_treasury(rig, treasury)
    await rig.seed("ord-1")
    rig.trade_service.get_positions.return_value = [
        SimpleNamespace(symbol="005930", quantity=3.0, account_id=ACCT, exchange="KRX")
    ]
    rig.broker.result = result
    rig.broker.gate = asyncio.Event()
    rig.log.clear()
    await rig.bus.publish(_suspend())
    await _wait_calls(rig)

    task = asyncio.create_task(rig.manager.delete_bot(BOT, handle_positions=handle))

    assert await _still_pending(task)
    assert treasury.get_budget(BOT) is not None
    assert rig.events("request") == []
    assert await rig.status("ord-1") == "open"
    rig.broker.gate.set()
    await asyncio.wait_for(task, timeout=5.0)
    await _drain_cleanups(rig)

    names = rig.names()
    first = names.index("cancelled" if result else "cancel_failed")
    if handle == "liquidate":
        assert first < names.index("request")
    else:
        assert rig.events("request") == []
    _assert_second_cancel(rig, result)
    assert await rig.status("ord-1") == ("cancelled" if result else "open")
    assert treasury.get_budget(BOT) is None
    assert BOT not in rig.manager._bots
    assert rig.manager._cancelling_order_ids == {}


@pytest.mark.parametrize("result", [True, False])
async def test_running_bot_delete_waits_in_stop_cleanup(rig: Rig, result: bool) -> None:
    treasury = await _treasury(rig)
    bot = await _running(rig)
    _use_treasury(rig, treasury)
    await rig.seed("ord-1")
    rig.broker.result = result
    rig.broker.gate = asyncio.Event()
    rig.log.clear()
    manual = asyncio.create_task(rig.manager.stop_bot(BOT))
    await _wait_calls(rig)
    await rig.manager.start_bot(BOT)
    assert bot.status == BotStatus.RUNNING
    stop_id = await rig.register_stop(BOT)

    task = asyncio.create_task(rig.manager.delete_bot(BOT))

    assert await _still_pending(task)
    assert [(e.stop_order_id, e.reason) for e in rig.events("stop_expired")] == [
        (stop_id, "bot_stopped")
    ]
    assert bot.status == BotStatus.STOPPED
    assert treasury.get_budget(BOT) is not None
    rig.broker.gate.set()
    await asyncio.wait_for(task, timeout=5.0)
    await asyncio.wait_for(manual, timeout=5.0)

    _assert_second_cancel(rig, result)
    [note] = [e for e in rig.events("notify") if "스탑 주문 만료: 1건" in e.message]
    assert f"미체결 주문 취소: 0건 (실패 {0 if result else 1}건)" in note.message
    assert "취소하지 않고 남긴" not in note.message
    assert treasury.get_budget(BOT) is None
    assert BOT not in rig.manager._bots


async def test_cancelled_waiting_delete_leaves_no_entry(rig: Rig) -> None:
    await _bot_in(rig, BOT, "stopped")
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    await rig.bus.publish(_suspend())
    await _wait_calls(rig)
    task = asyncio.create_task(rig.manager.delete_bot(BOT))
    assert await _still_pending(task)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    rig.broker.gate.set()
    await _drain_cleanups(rig)

    assert rig.manager._cancelling_order_ids == {}
    assert rig.manager._deleting_bots == set()
    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    [sweep] = rig.events("sweep")
    assert "미체결 주문 취소: 1건 (실패 0건)" in sweep.message
    assert BOT in rig.manager._bots


async def test_cancelled_owner_still_wakes_waiting_delete(rig: Rig) -> None:
    await _bot_in(rig, BOT, "stopped")
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    await rig.bus.publish(_suspend())
    await _wait_calls(rig)
    task = asyncio.create_task(rig.manager.delete_bot(BOT))
    assert await _still_pending(task)

    sweep = rig.manager._suspension_cleanups[ACCT]
    sweep.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sweep
    await _wait_calls(rig, 2)
    rig.broker.gate.set()
    await asyncio.wait_for(task, timeout=5.0)

    cancels = rig.events("cancel")
    assert [(e.order_id, e.reason) for e in cancels] == [
        ("ord-1", "account_suspended"),
        ("ord-1", "bot_stopped"),
    ]
    assert await rig.status("ord-1") == "cancelled"
    assert rig.manager._cancelling_order_ids == {}
    assert BOT not in rig.manager._bots


async def test_suspended_bot_notification_has_no_cleanup_lines(rig: Rig) -> None:
    await _running(rig)
    await rig.seed("ord-1")
    await rig.register_stop(BOT)

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    [note] = rig.events("notify")
    assert note.message == f"봇 `{BOT}` 중지 완료"
    [sweep] = rig.events("sweep")
    assert "미체결 주문 취소: 1건 (실패 0건)" in sweep.message
    assert "스탑 주문 만료: 1건" in sweep.message


async def test_suspend_with_nothing_to_clean_sends_no_result(rig: Rig) -> None:
    await _bot_in(rig, BOT, "created")
    await rig.seed("ord-far", account_id=ACCT2)

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    assert rig.events("cancel") == []
    assert rig.events("sweep") == []


async def test_running_and_deleting_rows_are_skipped_and_reported(rig: Rig) -> None:
    deleting = await _bot_in(rig, "bot-del", "error")
    await _bot_in(rig, "bot-err", "error")
    later = await _bot_in(rig, "bot-later", "stopped")
    await rig.seed("ord-err", bot_id="bot-err")
    await rig.seed("ord-del", bot_id="bot-del")
    await rig.seed("ord-later", bot_id="bot-later")
    rig.manager._deleting_bots.add(deleting)
    original = rig.broker.cancel_order

    async def _restart_then_cancel(broker_order_id: str) -> bool:
        if later.status != BotStatus.RUNNING:
            await rig.manager.start_bot("bot-later")
        return await original(broker_order_id)

    rig.broker.cancel_order = _restart_then_cancel  # type: ignore[method-assign]

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)
    rig.manager._deleting_bots.discard(deleting)

    assert [e.order_id for e in rig.events("cancel")] == ["ord-err"]
    assert await rig.status("ord-del") == "open"
    assert await rig.status("ord-later") == "open"
    [sweep] = rig.events("sweep")
    assert sweep.level == "warning"
    skipped_line = (
        "취소하지 않고 남긴 열린 주문: 2건 "
        "(다른 정리가 취소 중이거나 실행·삭제 중인 봇)"
    )
    assert skipped_line in sweep.message.splitlines()


async def test_skipped_only_still_sends_result(rig: Rig) -> None:
    deleting = await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")
    rig.manager._deleting_bots.add(deleting)

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)
    rig.manager._deleting_bots.discard(deleting)

    assert rig.events("cancel") == []
    [sweep] = rig.events("sweep")
    assert "취소하지 않고 남긴 열린 주문: 1건" in sweep.message


async def test_overlapping_suspend_reruns_once_in_the_same_task(rig: Rig) -> None:
    await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")
    gate = asyncio.Event()
    results = [False, True]

    async def _fail_then_cancel(broker_order_id: str) -> bool:
        rig.broker.calls.append(broker_order_id)
        await gate.wait()
        return results.pop(0)

    rig.broker.cancel_order = _fail_then_cancel  # type: ignore[method-assign]
    await rig.bus.publish(_suspend())
    [task] = rig.manager._suspension_cleanups.values()
    await _wait_calls(rig)

    await rig.bus.publish(_suspend())
    await rig.bus.publish(_suspend())

    assert list(rig.manager._suspension_cleanups.values()) == [task]
    gate.set()
    await _drain_cleanups(rig)

    assert [e.order_id for e in rig.events("cancel")] == ["ord-1", "ord-1"]
    assert await rig.status("ord-1") == "cancelled"
    assert len(rig.events("sweep")) == 2
    assert rig.manager._suspension_rerun == {}


async def test_cleanup_exception_sends_critical_alert_and_logs(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _bot_in(rig, BOT, "error")

    async def _boom(*args: Any) -> Any:
        raise RuntimeError("sweep broke")

    monkeypatch.setattr(rig.manager, "_sweep_account", _boom)

    with caplog.at_level("ERROR", logger="ante.bot.manager"):
        await rig.bus.publish(_suspend())
        await _drain_cleanups(rig)

    [alert] = rig.events("sweep_failed")
    assert alert.level == "critical"
    assert alert.category == "system"
    assert f"`{ACCT}`" in alert.message
    assert any(
        r.exc_info and "sweep broke" in str(r.exc_info[1]) for r in caplog.records
    )
    assert rig.manager._suspension_cleanups == {}


async def test_failed_alert_publish_is_only_logged(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _bot_in(rig, BOT, "error")

    async def _boom(*args: Any) -> Any:
        raise RuntimeError("sweep broke")

    monkeypatch.setattr(rig.manager, "_sweep_account", _boom)
    real_publish = rig.bus.publish

    async def _publish(event: Any) -> None:
        if isinstance(event, NotificationEvent) and event.title == SWEEP_FAILED_TITLE:
            raise RuntimeError("alert broke")
        await real_publish(event)

    monkeypatch.setattr(rig.bus, "publish", _publish)

    with caplog.at_level("ERROR", logger="ante.bot.manager"):
        await rig.bus.publish(_suspend())
        await _drain_cleanups(rig)

    messages = {str(r.exc_info[1]) for r in caplog.records if r.exc_info}
    assert {"sweep broke", "alert broke"} <= messages


async def test_publish_failure_releases_in_flight_order(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")
    real_publish = rig.bus.publish
    failures = [RuntimeError("publish broke")]

    async def _publish(event: Any) -> None:
        if isinstance(event, OrderCancelEvent) and failures:
            raise failures.pop()
        await real_publish(event)

    monkeypatch.setattr(rig.bus, "publish", _publish)

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    assert rig.manager._cancelling_order_ids == {}
    assert len(rig.events("sweep_failed")) == 1
    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    assert await rig.status("ord-1") == "cancelled"


async def test_result_lookup_failure_releases_in_flight_order(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")
    real_get = rig.tracker.get
    seen: list[str] = []

    async def _get(order_id: str) -> Any:
        seen.append(order_id)
        if len(seen) == 3:
            raise RuntimeError("lookup broke")
        return await real_get(order_id)

    monkeypatch.setattr(rig.tracker, "get", _get)
    rig.broker.result = False

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    assert rig.manager._cancelling_order_ids == {}
    [sweep] = rig.events("sweep")
    assert "실패 1건" in sweep.message
    rig.broker.result = True
    cleanup = await rig.manager.stop_bot(BOT)

    assert cleanup is not None and cleanup.cancelled == 1
    assert [e.order_id for e in rig.events("cancel")] == ["ord-1", "ord-1"]


async def test_rerun_booked_during_failed_round_still_runs(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")
    gate = asyncio.Event()
    runs: list[int] = []
    real_sweep = rig.manager._sweep_account

    async def _sweep(*args: Any) -> Any:
        runs.append(1)
        if len(runs) == 1:
            await gate.wait()
            raise RuntimeError("sweep broke")
        return await real_sweep(*args)

    monkeypatch.setattr(rig.manager, "_sweep_account", _sweep)
    await rig.bus.publish(_suspend())
    await asyncio.sleep(0)
    await rig.bus.publish(_suspend())
    assert ACCT in rig.manager._suspension_rerun
    gate.set()
    await _drain_cleanups(rig)

    assert len(runs) == 2
    assert len(rig.events("sweep_failed")) == 1
    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    assert await rig.status("ord-1") == "cancelled"
    [sweep] = rig.events("sweep")
    assert "미체결 주문 취소: 1건 (실패 0건)" in sweep.message
    assert rig.manager._suspension_rerun == {}
    assert rig.manager._suspension_cleanups == {}


@pytest.mark.parametrize("booked", [0, 1])
async def test_failed_rounds_run_only_what_suspensions_booked(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, booked: int
) -> None:
    await _bot_in(rig, BOT, "error")
    gate = asyncio.Event()
    runs: list[int] = []

    async def _sweep(*args: Any) -> Any:
        runs.append(1)
        await gate.wait()
        raise RuntimeError("sweep broke")

    monkeypatch.setattr(rig.manager, "_sweep_account", _sweep)
    await rig.bus.publish(_suspend())
    await asyncio.sleep(0)
    for _ in range(booked):
        await rig.bus.publish(_suspend())
    gate.set()
    await _drain_cleanups(rig)
    await asyncio.sleep(0.05)

    assert len(runs) == 1 + booked
    assert len(rig.events("sweep_failed")) == 1 + booked
    assert rig.manager._suspension_cleanups == {}


async def test_restart_during_recheck_skips_the_order(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = await _bot_in(rig, BOT, "stopped")
    await rig.seed("ord-1")
    real_get = rig.tracker.get

    async def _restart_then_get(order_id: str) -> Any:
        if bot.status != BotStatus.RUNNING:
            await rig.manager.start_bot(BOT)
        return await real_get(order_id)

    monkeypatch.setattr(rig.tracker, "get", _restart_then_get)

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    assert bot.status == BotStatus.RUNNING
    assert rig.events("cancel") == []
    assert await rig.status("ord-1") == "open"
    [sweep] = rig.events("sweep")
    assert "취소하지 않고 남긴 열린 주문: 1건" in sweep.message


async def test_failed_stop_does_not_report_stale_expirations(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ante.bot.bot import _transition_status

    bot = await _running(rig)
    await rig.register_stop(BOT)
    stale = SimpleNamespace(symbol="000660", side="sell", stop_price=1.0)
    rig.manager._last_cleanup[(BOT, bot._run.number)] = StopCleanup(
        stop_orders=(stale,)  # type: ignore[arg-type]
    )

    async def _broken_stop() -> None:
        _transition_status(bot, BotStatus.STOPPING)
        raise RuntimeError("stop broke")

    monkeypatch.setattr(bot, "stop", _broken_stop)

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    [sweep] = rig.events("sweep")
    assert "스탑 주문 만료: 1건" in sweep.message
    assert "000660" not in sweep.message


@pytest.mark.parametrize("outcome", ["success", "failure", "cancelled"])
async def test_cleanup_registry_is_empty_after_any_end(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")
    rig.broker.result = False
    if outcome == "failure":
        monkeypatch.setattr(
            rig.manager, "_notify_sweep", AsyncMock(side_effect=RuntimeError("x"))
        )
    if outcome == "cancelled":
        rig.broker.gate = asyncio.Event()
    await rig.bus.publish(_suspend())
    [first] = rig.manager._suspension_cleanups.values()
    if outcome == "cancelled":
        await _wait_calls(rig)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        rig.broker.gate.set()
    else:
        await _drain_cleanups(rig)

    assert rig.manager._suspension_cleanups == {}
    assert rig.manager._suspension_rerun == {}
    assert rig.manager._cancelling_order_ids == {}
    monkeypatch.undo()
    rig.broker.result = True
    await rig.bus.publish(_suspend())
    [second] = rig.manager._suspension_cleanups.values()
    assert second is not first
    await _drain_cleanups(rig)
    assert await rig.status("ord-1") == "cancelled"


async def test_stop_all_cancels_and_awaits_cleanup(rig: Rig) -> None:
    await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    await rig.bus.publish(_suspend())
    [task] = rig.manager._suspension_cleanups.values()
    await _wait_calls(rig)

    await asyncio.wait_for(rig.manager.stop_all(), timeout=1.0)

    assert task.cancelled()
    assert rig.manager._suspension_cleanups == {}
    rig.broker.gate.set()


# ── 계좌 정지: AccountService 경유 ─────────────────


async def _accounts(rig: Rig, *account_ids: str) -> Any:
    from ante.account.models import Account
    from ante.account.service import AccountService

    service = AccountService(rig.db, rig.bus)
    await service.initialize()
    for account_id in account_ids:
        await service.create(
            Account(
                account_id=account_id,
                name="테스트",
                exchange="TEST",
                currency="KRW",
                broker_type="test",
                credentials={"app_key": "test", "app_secret": "test"},
            )
        )
    return service


def _fail_status_write(
    monkeypatch: pytest.MonkeyPatch, service: Any, account_id: str
) -> None:
    real_execute = service._db.execute

    async def execute(sql: str, params: tuple[Any, ...] = ()) -> None:
        if "SET status" in " ".join(sql.split()) and params[-1] == account_id:
            raise RuntimeError("디스크 오류")
        await real_execute(sql, params)

    monkeypatch.setattr(service._db, "execute", execute)


async def test_unpersisted_suspend_cancels_and_resend_retries(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ante.account.errors import AccountSuspendNotPersistedError

    service = await _accounts(rig, ACCT)
    await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")
    rig.broker.result = False

    with monkeypatch.context() as m:
        _fail_status_write(m, service, ACCT)
        with pytest.raises(AccountSuspendNotPersistedError):
            await service.suspend(ACCT, reason="킬 스위치", suspended_by="admin")
    await _drain_cleanups(rig)

    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    assert await rig.status("ord-1") == "open"
    rig.broker.result = True
    await service.suspend(ACCT, reason="킬 스위치", suspended_by="admin")
    await _drain_cleanups(rig)

    assert [e.order_id for e in rig.events("cancel")] == ["ord-1", "ord-1"]
    assert await rig.status("ord-1") == "cancelled"


async def test_system_halt_failure_on_one_account_does_not_block_other(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ante.account.errors import AccountSuspendAllFailedError

    service = await _accounts(rig, ACCT, ACCT2)
    await _bot_in(rig, BOT, "error")
    await _bot_in(rig, OTHER, "error", account_id=ACCT2)
    await rig.seed("ord-1")
    await rig.seed("ord-2", bot_id=OTHER, account_id=ACCT2)
    _fail_status_write(monkeypatch, service, ACCT)

    with pytest.raises(AccountSuspendAllFailedError):
        await service.suspend_all(reason="킬 스위치", suspended_by="admin")
    await _drain_cleanups(rig)

    assert _cancel_ids(rig) == ["ord-1", "ord-2"]
    assert await rig.status("ord-1") == "cancelled"
    assert await rig.status("ord-2") == "cancelled"


async def test_system_halt_resend_retries_unpersisted_account_cancel(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ante.account.errors import AccountSuspendAllFailedError

    service = await _accounts(rig, ACCT, ACCT2)
    await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")
    rig.broker.result = False

    with monkeypatch.context() as m:
        _fail_status_write(m, service, ACCT)
        with pytest.raises(AccountSuspendAllFailedError):
            await service.suspend_all(reason="킬 스위치", suspended_by="admin")
    await _drain_cleanups(rig)

    assert await rig.status("ord-1") == "open"
    rig.broker.result = True
    await service.suspend_all(reason="킬 스위치", suspended_by="admin")
    await _drain_cleanups(rig)

    assert [e.order_id for e in rig.events("cancel")] == ["ord-1", "ord-1"]
    assert {e.reason for e in rig.events("cancel")} == {"account_suspended"}
    assert await rig.status("ord-1") == "cancelled"


# ── 겹친 삭제: 둘째는 BOT_NOT_FOUND (#3290) ─────────


class HoldsStop(Strategy):
    """스텝이 끝나지 않고, 취소를 받으면 ``release``까지 기다렸다가 다시 올린다."""

    meta = StrategyMeta(name="holds-stop", version="1.0.0", description="test")
    entered: asyncio.Event
    release: asyncio.Event

    async def on_step(self, context):
        type(self).entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await type(self).release.wait()
            raise
        return []


async def _assert_rejected(coro: Any) -> None:
    task = asyncio.create_task(coro)
    done, _ = await asyncio.wait({task}, timeout=0.5)
    if not done:
        task.cancel()
        raise AssertionError("겹친 둘째 삭제가 거부되지 않고 첫째와 나란히 돌고 있다")
    assert isinstance(task.exception(), BotNotFoundError), task.exception()


def _with_positions(rig: Rig) -> None:
    rig.trade_service.get_positions.return_value = [
        SimpleNamespace(symbol="005930", quantity=3.0, account_id=ACCT, exchange="KRX")
    ]


async def test_second_delete_during_stopping_is_rejected(rig: Rig) -> None:
    HoldsStop.entered = asyncio.Event()
    HoldsStop.release = asyncio.Event()
    bot = await _running(rig, HoldsStop, step_timeout_seconds=120)
    await asyncio.wait_for(HoldsStop.entered.wait(), timeout=5.0)
    await rig.seed("ord-1")
    _with_positions(rig)
    rig.log.clear()

    first = asyncio.create_task(
        rig.manager.delete_bot(BOT, handle_positions="liquidate")
    )
    await _wait_status(bot, BotStatus.STOPPING)

    await _assert_rejected(rig.manager.delete_bot(BOT))
    assert bot.status == BotStatus.STOPPING
    assert rig.manager._bots.get(BOT) is bot
    with pytest.raises(BotNotFoundError):
        await rig.manager.start_bot(BOT)
    assert not first.done()
    HoldsStop.release.set()
    assert await asyncio.wait_for(first, timeout=5.0) is None

    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    assert rig.broker.completed == ["bk-ord-1"]
    assert await rig.status("ord-1") == "cancelled"
    assert len(rig.events("request")) == 1
    assert BOT not in rig.manager._bots
    assert rig.manager._deleting_bots == set()


@pytest.mark.parametrize("state", ["running", "stopped", "created", "error"])
async def test_second_delete_during_broker_cancel_is_rejected(
    rig: Rig, state: str
) -> None:
    treasury = await _treasury(rig)
    await _bot_in(rig, BOT, state)
    _use_treasury(rig, treasury)
    keys = AsyncMock()
    snapshot = MagicMock()
    rig.manager._signal_key_manager = keys
    rig.manager._snapshot = snapshot
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    rig.log.clear()

    first = asyncio.create_task(rig.manager.delete_bot(BOT))
    await _wait_calls(rig)

    await _assert_rejected(rig.manager.delete_bot(BOT))
    with pytest.raises(BotNotFoundError):
        await rig.manager.start_bot(BOT)
    assert not first.done()
    rig.broker.gate.set()
    assert await asyncio.wait_for(first, timeout=5.0) is None

    assert rig.broker.calls == ["bk-ord-1"]
    assert await rig.status("ord-1") == "cancelled"
    assert keys.revoke.await_count == 1
    assert snapshot.cleanup.call_count == 1
    assert treasury.get_budget(BOT) is None
    assert BOT not in rig.manager._bots
    assert rig.manager._deleting_bots == set()
    row = await rig.db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (BOT,))
    assert row is not None
    assert row["status"] == "deleted"


async def test_delete_after_failed_delete_succeeds(rig: Rig) -> None:
    await rig.make_bot()
    keys = AsyncMock()
    keys.revoke.side_effect = [RuntimeError("revoke down"), None]
    rig.manager._signal_key_manager = keys

    with pytest.raises(RuntimeError, match="revoke down"):
        await rig.manager.delete_bot(BOT)
    assert BOT in rig.manager._bots
    assert rig.manager._deleting_bots == set()

    await rig.manager.delete_bot(BOT)

    assert BOT not in rig.manager._bots
    assert keys.revoke.await_count == 2


# ── 정지 중의 시작·삭제 중의 재발급 (#2921) ─────────


@pytest.mark.parametrize("path", ["manager", "bot"])
async def test_start_while_stopping_is_rejected(rig: Rig, path: str) -> None:
    HoldsStop.entered = asyncio.Event()
    HoldsStop.release = asyncio.Event()
    bot = await _running(rig, HoldsStop, step_timeout_seconds=120)
    await asyncio.wait_for(HoldsStop.entered.wait(), timeout=5.0)
    strategy = bot.strategy
    generation = bot._run.number
    task = bot._run.task
    started = len(rig.events("started"))

    stopping = asyncio.create_task(rig.manager.stop_bot(BOT))
    await _wait_status(bot, BotStatus.STOPPING)

    start = rig.manager.start_bot(BOT) if path == "manager" else bot.start()
    with pytest.raises(BotStateConflict) as exc:
        await asyncio.wait_for(start, timeout=5.0)
    assert type(exc.value) is BotStateConflict
    assert exc.value.code == "BOT_STATE_CONFLICT"
    assert str(exc.value) == "봇 상태를 바꿀 수 없습니다: bot-a (stopping → running)"
    assert bot.status == BotStatus.STOPPING
    assert bot.strategy is strategy
    assert bot._run.number == generation
    assert bot._run.orders_closed is True
    assert bot._run.task is task
    assert len(rig.events("started")) == started
    assert not stopping.done()

    HoldsStop.release.set()
    await asyncio.wait_for(stopping, timeout=5.0)
    assert bot.status == BotStatus.STOPPED
    assert bot._run.task is not None and bot._run.task.done()
    assert bot._run.orders_closed is True
    assert rig.events("request") == []

    HoldsStop.entered = asyncio.Event()
    await asyncio.wait_for(rig.manager.start_bot(BOT), timeout=5.0)
    assert bot.status == BotStatus.RUNNING
    assert bot._run.number == generation + 1
    assert bot._run.orders_closed is False
    assert len(rig.events("started")) == started + 1
    await asyncio.wait_for(HoldsStop.entered.wait(), timeout=5.0)


class ExternalIdle(Strategy):
    meta = StrategyMeta(
        name="external-idle",
        version="1.0.0",
        description="test",
        accepts_external_signals=True,
    )

    async def on_step(self, context):
        return []


async def _signal_keys(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Any:
    keys = SignalKeyManager(rig.db)
    await keys.initialize()
    rig.manager._signal_key_manager = keys
    rotate = keys.rotate
    keys.rotations = []

    async def counting_rotate(bot_id: str) -> str:
        keys.rotations.append(bot_id)
        return await rotate(bot_id)

    monkeypatch.setattr(keys, "rotate", counting_rotate)
    return keys


async def _hold_delete(rig: Rig) -> asyncio.Task[None]:
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    deleting = asyncio.create_task(rig.manager.delete_bot(BOT))
    await _wait_calls(rig)
    assert not deleting.done()
    return deleting


@pytest.mark.parametrize("strategy_cls", [ExternalIdle, Idle])
async def test_rotate_signal_key_during_delete_is_rejected(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, strategy_cls: type[Strategy]
) -> None:
    keys = await _signal_keys(rig, monkeypatch)
    await rig.make_bot(strategy_cls=strategy_cls)
    deleting = await _hold_delete(rig)

    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(rig.manager.rotate_signal_key(BOT), timeout=5.0)
    assert keys.rotations == []

    rig.broker.gate.set()
    assert await asyncio.wait_for(deleting, timeout=5.0) is None
    assert BOT not in rig.manager._bots
    assert await keys.get_key(BOT) is None


async def test_rotate_signal_key_rejects_delete_started_during_meta_load(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = await _signal_keys(rig, monkeypatch)
    await rig.make_bot(strategy_cls=ExternalIdle)
    assert await keys.get_key(BOT) is not None
    started: list[asyncio.Task[None]] = []

    async def meta_while_delete_starts(bot: Any) -> Any:
        started.append(await _hold_delete(rig))
        return ExternalIdle.meta

    monkeypatch.setattr(rig.manager, "_strategy_meta", meta_while_delete_starts)

    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(rig.manager.rotate_signal_key(BOT), timeout=5.0)
    assert len(started) == 1
    assert keys.rotations == []

    rig.broker.gate.set()
    assert await asyncio.wait_for(started[0], timeout=5.0) is None
    assert BOT not in rig.manager._bots
    assert await keys.get_key(BOT) is None


async def test_rotate_signal_key_after_failed_delete_is_accepted(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = await _signal_keys(rig, monkeypatch)
    await rig.make_bot(strategy_cls=ExternalIdle)
    old = await keys.get_key(BOT)
    assert old is not None
    monkeypatch.setattr(keys, "revoke", AsyncMock(side_effect=RuntimeError("down")))

    with pytest.raises(RuntimeError, match="down"):
        await rig.manager.delete_bot(BOT)
    assert rig.manager._deleting_bots == set()

    new = await asyncio.wait_for(rig.manager.rotate_signal_key(BOT), timeout=5.0)
    assert new != old
    assert keys.rotations == [BOT]
    assert await keys.get_key(BOT) == new


# ── 정지 중인 봇의 삭제 (#2599) ──────────────────


class SlowCancel(Strategy):
    """스텝이 끝나지 않고, 취소를 받으면 신호를 세우고 ``release``까지 멈춘다."""

    meta = StrategyMeta(name="slow-cancel", version="1.0.0", description="test")
    cancelling: asyncio.Event
    release: asyncio.Event

    async def on_step(self, context):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            type(self).cancelling.set()
            await type(self).release.wait()
            raise
        return []


class FailingOnStop(Strategy):
    meta = StrategyMeta(name="fail-on-stop", version="1.0.0", description="test")

    async def on_step(self, context):
        return []

    def on_stop(self) -> None:
        raise RuntimeError("on_stop broke")


class _Channels:
    """시그널 채널 등록부의 자리. 채널을 닫는 순간의 봇 상태를 남긴다."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.closed: list[tuple[str, BotStatus | None]] = []
        self.delete_entered = asyncio.Event()

    def close_bot(self, bot_id: str, reason: str) -> None:
        bot = self.rig.manager._bots.get(bot_id)
        self.closed.append((reason, None if bot is None else bot.status))
        if reason == "deleted":
            self.delete_entered.set()


def _channels(rig: Rig) -> _Channels:
    channels = _Channels(rig)
    rig.manager._signal_channel_registry = channels  # type: ignore[assignment]
    return channels


def _watch_release(rig: Rig, treasury: Treasury) -> None:
    real_release = treasury.release_budget

    async def release_budget(bot_id: str) -> float:
        rig.log.append(("release", bot_id))
        return await real_release(bot_id)

    treasury.release_budget = release_budget  # type: ignore[method-assign]
    _use_treasury(rig, treasury)


def _assert_released_after_cancels(rig: Rig, treasury: Treasury) -> None:
    names = rig.names()
    assert names.count("release") == 1
    last_cancelled = len(names) - 1 - names[::-1].index("cancelled")
    assert last_cancelled < names.index("release")
    assert treasury.get_budget(BOT) is None
    assert treasury.get_reservations(BOT) == {}
    assert treasury.unallocated == 1_000_000.0


def _manager_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "ante.bot.manager" and r.levelname == "WARNING"
    ]


def _slow_cancel_events() -> None:
    SlowCancel.cancelling = asyncio.Event()
    SlowCancel.release = asyncio.Event()


def _first_call_event(rig: Rig) -> asyncio.Event:
    called = asyncio.Event()
    real_cancel = rig.broker.cancel_order

    async def cancel_order(broker_order_id: str) -> bool:
        called.set()
        return await real_cancel(broker_order_id)

    rig.broker.cancel_order = cancel_order  # type: ignore[method-assign]
    return called


async def _stop_then_delete(
    rig: Rig, channels: _Channels, scene: str, called: asyncio.Event | None
) -> tuple[asyncio.Task[Any], asyncio.Task[None]]:
    if scene == "slow":
        stop = asyncio.create_task(rig.manager.stop_bot(BOT))
        await asyncio.wait_for(SlowCancel.cancelling.wait(), timeout=5.0)
        delete = asyncio.create_task(rig.manager.delete_bot(BOT))
        await asyncio.wait_for(channels.delete_entered.wait(), timeout=5.0)
        SlowCancel.release.set()
        return stop, delete
    stop = asyncio.create_task(rig.manager.stop_bot(BOT))
    delete = asyncio.create_task(rig.manager.delete_bot(BOT))
    if called is not None:
        assert rig.broker.gate is not None
        await asyncio.wait_for(called.wait(), timeout=5.0)
        rig.broker.gate.set()
    return stop, delete


@pytest.mark.parametrize(("scene", "orders"), [("slow", 1), ("coop", 1), ("coop", 3)])
async def test_delete_during_stop_cancels_every_open_order(
    rig: Rig, caplog: pytest.LogCaptureFixture, scene: str, orders: int
) -> None:
    """정지 중인 봇의 삭제도 열린 주문 전부를 취소하고 스탑 주문을 만료시킨다."""
    caplog.set_level("WARNING", logger="ante.bot.manager")
    treasury = await _treasury(rig)
    _slow_cancel_events()
    if scene == "slow":
        bot = await _running(rig, SlowCancel, step_timeout_seconds=120)
    else:
        bot = await _running(rig)
        await rig.manager.stop_bot(BOT)
        await rig.manager.start_bot(BOT)
    channels = _channels(rig)
    _watch_release(rig, treasury)
    ids = [f"ord-{i}" for i in range(1, orders + 1)]
    for order_id in ids:
        await rig.seed(order_id)
    stop_id = await rig.register_stop(BOT)
    called = None
    if orders > 1:
        rig.broker.gate = asyncio.Event()
        called = _first_call_event(rig)
    rig.log.clear()

    stop, delete = await _stop_then_delete(rig, channels, scene, called)
    cleanup = await asyncio.wait_for(stop, timeout=5.0)
    await asyncio.wait_for(delete, timeout=5.0)

    assert ("deleted", BotStatus.STOPPING) in channels.closed
    assert sorted(rig.broker.calls) == sorted(f"bk-{i}" for i in ids)
    for order_id in ids:
        assert await rig.status(order_id) == "cancelled"
    assert [e.stop_order_id for e in rig.events("stop_expired")] == [stop_id]
    _assert_released_after_cancels(rig, treasury)
    assert BOT not in rig.manager._bots
    assert bot.status == BotStatus.DELETED
    assert _manager_warnings(caplog) == []
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed, cleanup.skipped) == (orders, 0, 0)
    assert [o.stop_order_id for o in cleanup.stop_orders] == [stop_id]
    [note] = rig.events("notify")
    assert f"미체결 주문 취소: {orders}건 (실패 0건)" in note.message
    assert "스탑 주문 만료: 1건" in note.message


async def test_delete_proceeds_after_stop_wait_limit(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """정지가 끝나지 않는 봇도 제한 시간 뒤에 직접 정리하고 지워진다."""
    import ante.bot.manager as manager_module

    monkeypatch.setattr(manager_module, "_STOP_WAIT_SECONDS", 0.05)
    caplog.set_level("WARNING", logger="ante.bot.manager")
    treasury = await _treasury(rig)
    _slow_cancel_events()
    bot = await _running(rig, SlowCancel, step_timeout_seconds=120)
    _watch_release(rig, treasury)
    await rig.seed("ord-1")
    stop_id = await rig.register_stop(BOT)
    rig.log.clear()
    stop = asyncio.create_task(rig.manager.stop_bot(BOT))
    await asyncio.wait_for(SlowCancel.cancelling.wait(), timeout=5.0)

    await asyncio.wait_for(rig.manager.delete_bot(BOT), timeout=5.0)

    assert [(e.order_id, e.reason) for e in rig.events("cancel")] == [
        ("ord-1", "bot_stopped")
    ]
    assert await rig.status("ord-1") == "cancelled"
    assert [e.stop_order_id for e in rig.events("stop_expired")] == [stop_id]
    _assert_released_after_cancels(rig, treasury)
    assert BOT not in rig.manager._bots
    assert not stop.done()
    warnings = _manager_warnings(caplog)
    assert len(warnings) == 1
    assert BOT in warnings[0]
    assert "0.05" in warnings[0]
    SlowCancel.release.set()
    await asyncio.wait_for(stop, timeout=5.0)
    assert bot._run.task is not None and bot._run.task.done()
    assert rig.broker.calls == ["bk-ord-1"]


async def test_delete_does_not_wait_when_stop_raises(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """정지가 예외로 끝나도 삭제는 제한 시간을 쓰지 않고 정리한다."""
    caplog.set_level("WARNING", logger="ante.bot.manager")
    await _running(rig, FailingOnStop)
    channels = _channels(rig)
    await rig.seed("ord-1")
    rig.log.clear()

    stop = asyncio.create_task(rig.manager.stop_bot(BOT))
    delete = asyncio.create_task(rig.manager.delete_bot(BOT))
    with pytest.raises(RuntimeError, match="on_stop broke"):
        await asyncio.wait_for(stop, timeout=5.0)
    await asyncio.wait_for(delete, timeout=5.0)

    assert ("deleted", BotStatus.STOPPING) in channels.closed
    assert await rig.status("ord-1") == "cancelled"
    assert rig.broker.calls == ["bk-ord-1"]
    assert BOT not in rig.manager._bots
    assert _manager_warnings(caplog) == []


async def test_delete_does_not_wait_when_stop_caller_is_cancelled(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """정지를 부른 쪽이 취소돼도 신호가 서므로 삭제는 기다리지 않고 정리한다."""
    caplog.set_level("WARNING", logger="ante.bot.manager")
    treasury = await _treasury(rig)
    await _running(rig)
    channels = _channels(rig)
    _watch_release(rig, treasury)
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    called = _first_call_event(rig)
    rig.log.clear()

    stop = asyncio.create_task(rig.manager.stop_bot(BOT))
    delete = asyncio.create_task(rig.manager.delete_bot(BOT))
    await asyncio.wait_for(called.wait(), timeout=5.0)
    stop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stop
    rig.broker.gate.set()
    await asyncio.wait_for(delete, timeout=5.0)

    assert ("deleted", BotStatus.STOPPING) in channels.closed
    assert await rig.status("ord-1") == "cancelled"
    assert [e.reason for e in rig.events("cancel")] == ["bot_stopped", "bot_stopped"]
    _assert_released_after_cancels(rig, treasury)
    assert BOT not in rig.manager._bots
    assert _manager_warnings(caplog) == []


async def test_cancelled_delete_lets_stop_finish(rig: Rig) -> None:
    """기다리던 삭제가 취소돼도 정지는 끝까지 가서 자기 정리를 마친다."""
    _slow_cancel_events()
    bot = await _running(rig, SlowCancel, step_timeout_seconds=120)
    channels = _channels(rig)
    await rig.seed("ord-1")
    rig.log.clear()
    stop = asyncio.create_task(rig.manager.stop_bot(BOT))
    await asyncio.wait_for(SlowCancel.cancelling.wait(), timeout=5.0)
    delete = asyncio.create_task(rig.manager.delete_bot(BOT))
    await asyncio.wait_for(channels.delete_entered.wait(), timeout=5.0)

    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(rig.manager.start_bot(BOT), timeout=5.0)
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(rig.manager.resume_bot(BOT), timeout=5.0)
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(rig.manager.delete_bot(BOT), timeout=5.0)
    delete.cancel()
    with pytest.raises(asyncio.CancelledError):
        await delete
    SlowCancel.release.set()
    cleanup = await asyncio.wait_for(stop, timeout=5.0)

    assert cleanup is not None and cleanup.cancelled == 1
    assert await rig.status("ord-1") == "cancelled"
    assert bot.status == BotStatus.STOPPED
    assert rig.manager._bots.get(BOT) is bot
    assert rig.manager._deleting_bots == set()


async def test_delete_during_suspension_stop_cancels_every_open_order(
    rig: Rig,
) -> None:
    """계좌 정지로 시작된 정지와 삭제가 겹쳐도 열린 주문 전부가 한 번씩 취소된다."""
    _slow_cancel_events()
    await _running(rig, SlowCancel, step_timeout_seconds=120)
    channels = _channels(rig)
    ids = ["ord-1", "ord-2", "ord-3"]
    for order_id in ids:
        await rig.seed(order_id)
    stop_id = await rig.register_stop(BOT)
    rig.log.clear()

    suspend = asyncio.create_task(rig.bus.publish(_suspend()))
    await asyncio.wait_for(SlowCancel.cancelling.wait(), timeout=5.0)
    delete = asyncio.create_task(rig.manager.delete_bot(BOT))
    await asyncio.wait_for(channels.delete_entered.wait(), timeout=5.0)
    SlowCancel.release.set()
    await asyncio.wait_for(suspend, timeout=5.0)
    await asyncio.wait_for(delete, timeout=5.0)
    await _drain_cleanups(rig)

    assert ("deleted", BotStatus.STOPPING) in channels.closed
    assert sorted(rig.broker.calls) == [f"bk-{i}" for i in ids]
    assert [e.reason for e in rig.events("cancel")] == ["bot_stopped"] * 3
    for order_id in ids:
        assert await rig.status(order_id) == "cancelled"
    assert [e.stop_order_id for e in rig.events("stop_expired")] == [stop_id]
    assert BOT not in rig.manager._bots


# ── 겹친 정지의 정리 결과 (#3475) ──────────────────

WAIT = 5.0
LATER_POPS_AFTER_EARLIER_WRITES = "later_pops_after_earlier_writes"
EARLIER_FINISHES_FIRST = "earlier_finishes_first"
ORDERS = [LATER_POPS_AFTER_EARLIER_WRITES, EARLIER_FINISHES_FIRST]


class Overlap:
    """앞선 정지의 첫 취소를 붙잡고, 뒤 정지의 「봇 중지」 발행에서 정한 순서로 푼다."""

    def __init__(self, rig: Rig, monkeypatch: pytest.MonkeyPatch, order: str):
        self.rig = rig
        self.order = order
        self.entered = asyncio.Event()
        self.earlier_written = asyncio.Event()
        self.armed = False
        self.later_seen = False
        self.earlier: asyncio.Task[Any] | None = None
        self.later: asyncio.Task[Any] | None = None
        self.timeouts: list[str] = []
        rig.broker.gate = asyncio.Event()
        real = rig.broker.cancel_order

        async def _cancel(broker_order_id: str) -> bool:
            self.entered.set()
            return await real(broker_order_id)

        monkeypatch.setattr(rig.broker, "cancel_order", _cancel)
        rig.bus.use(self._middleware)

    async def _wait_task(self, task: asyncio.Task[Any] | None, name: str) -> None:
        assert task is not None
        done, _ = await asyncio.wait({task}, timeout=WAIT)
        if task not in done:
            self.timeouts.append(name)

    async def _middleware(self, event: object) -> None:
        if not self.armed:
            return
        if not isinstance(event, NotificationEvent) or event.title != "봇 중지":
            return
        if not self.later_seen:
            self.later_seen = True
            assert self.rig.broker.gate is not None
            self.rig.broker.gate.set()
            if self.order == LATER_POPS_AFTER_EARLIER_WRITES:
                try:
                    await asyncio.wait_for(self.earlier_written.wait(), timeout=WAIT)
                except TimeoutError:
                    self.timeouts.append("earlier_written")
            else:
                await self._wait_task(self.earlier, "earlier")
            return
        self.earlier_written.set()
        if self.order == LATER_POPS_AFTER_EARLIER_WRITES:
            await self._wait_task(self.later, "later")

    async def start_earlier(self) -> Any:
        """앞선 정지를 띄우고 그 취소가 브로커에 닿을 때까지 기다린 뒤 다시 시작한다."""
        self.earlier = asyncio.create_task(self.rig.manager.stop_bot(BOT))
        await asyncio.wait_for(self.entered.wait(), timeout=WAIT)
        await self.rig.manager.start_bot(BOT)
        assert not self.earlier.done()
        assert self.rig.broker.calls == ["bk-ord-1"]
        self.armed = True

    async def finish(self) -> tuple[Any, Any]:
        """두 정지의 (앞선 결과, 뒤 결과). 겹침이 실제로 일어났는지도 본다."""
        assert self.earlier is not None and self.later is not None
        later = await asyncio.wait_for(self.later, timeout=WAIT)
        earlier = await asyncio.wait_for(self.earlier, timeout=WAIT)
        assert self.timeouts == []
        assert self.later_seen
        assert self.earlier_written.is_set()
        return earlier, later


@pytest.mark.parametrize("order", ORDERS)
async def test_overlapping_stops_each_get_own_result(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    bot = await _running(rig)
    await rig.seed("ord-1")
    rig.broker.result = False
    overlap = Overlap(rig, monkeypatch, order)
    await overlap.start_earlier()

    overlap.later = asyncio.create_task(rig.manager.stop_bot(BOT))
    earlier, later = await overlap.finish()

    assert earlier is not None
    assert (earlier.cancelled, earlier.failed, earlier.skipped) == (0, 1, 0)
    assert later is not None
    assert (later.cancelled, later.failed, later.skipped) == (0, 0, 1)
    assert bot.status == BotStatus.STOPPED
    assert rig.manager._last_cleanup == {}


async def test_restart_during_earlier_notification_keeps_its_result(
    rig: Rig,
) -> None:
    bot = await _running(rig)
    await rig.seed("ord-1")
    seen: dict[str, Any] = {}

    async def _middleware(event: object) -> None:
        if not isinstance(event, NotificationEvent) or event.title != "봇 중지":
            return
        if "later" in seen or "entered" in seen:
            return
        seen["entered"] = True
        seen["earlier_pending"] = earlier is not None and not earlier.done()
        await rig.manager.start_bot(BOT)
        seen["later"] = await rig.manager.stop_bot(BOT)

    rig.bus.use(_middleware)
    earlier: asyncio.Task[Any] | None = None
    earlier = asyncio.create_task(rig.manager.stop_bot(BOT))
    result = await asyncio.wait_for(earlier, timeout=WAIT)

    assert seen["earlier_pending"] is True
    assert result is not None
    assert (result.cancelled, result.failed, result.skipped) == (1, 0, 0)
    later = seen["later"]
    assert later is not None
    assert (later.cancelled, later.failed, later.skipped, later.stop_orders) == (
        0,
        0,
        0,
        (),
    )
    assert bot.status == BotStatus.STOPPED
    assert rig.manager._last_cleanup == {}


async def _register_stop_symbol(rig: Rig, order_id: str, symbol: str) -> str:
    return await rig.stops.register(
        order_id=order_id,
        bot_id=BOT,
        strategy_id="s1",
        symbol=symbol,
        side="sell",
        quantity=5.0,
        order_type="stop",
        stop_price=9_000.0,
        account_id=ACCT,
    )


@pytest.mark.parametrize("order", ORDERS)
async def test_account_suspension_reports_its_own_stop_orders(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    bot = await _running(rig)
    await _register_stop_symbol(rig, "req-1", "111111")
    await rig.seed("ord-1")
    overlap = Overlap(rig, monkeypatch, order)
    await overlap.start_earlier()
    await _register_stop_symbol(rig, "req-2", "222222")

    overlap.later = asyncio.create_task(rig.bus.publish(_suspend()))
    earlier, _ = await overlap.finish()
    await _drain_cleanups(rig)

    assert earlier is not None
    assert [o.symbol for o in earlier.stop_orders] == ["111111"]
    [sweep] = rig.events("sweep")
    assert "222222" in sweep.message
    assert "111111" not in sweep.message
    assert bot.status == BotStatus.STOPPED
    assert rig.manager._last_cleanup == {}


@pytest.mark.parametrize("scene", ["assign_strategy", "delete", "on_stop_raises"])
async def test_cleanup_slots_empty_after_every_stop(rig: Rig, scene: str) -> None:
    if scene == "on_stop_raises":
        bot = await _running(rig, FailingOnStop)
    else:
        bot = await _running(rig)
    await rig.seed("ord-1")

    if scene == "assign_strategy":
        await rig.manager.assign_strategy(BOT, await _register_s2(rig))
        assert bot.status == BotStatus.RUNNING
    elif scene == "delete":
        await rig.manager.delete_bot(BOT)
        assert BOT not in rig.manager._bots
    else:
        with pytest.raises(RuntimeError, match="on_stop broke"):
            await rig.manager.stop_bot(BOT)
        assert bot.status == BotStatus.STOPPED

    assert await rig.status("ord-1") == "cancelled"
    assert rig.manager._last_cleanup == {}


# ── 정지마다의 알림 억제 (#3488) ──────────────────

TELEGRAM = "telegram"
NORMAL = "normal"
HEADER = f"봇 `{BOT}` 중지 완료"
EARLIER = "earlier"
LATER = "later"


def _stop_message(bot_id: str, cleanup: StopCleanup | None) -> str:
    lines = [f"봇 `{bot_id}` 중지 완료"]
    if cleanup is not None:
        lines.extend(cleanup.summary_lines())
    return "\n".join(lines)


def _notes(rig: Rig) -> list[str]:
    return [n.message for n in rig.events("notify")]


async def _cancel_left(*tasks: asyncio.Task[Any]) -> None:
    """끝나지 않은 태스크를 취소하고 끝날 때까지 기다린다."""
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


class HeldCancels:
    """주문별 취소를 붙잡는다. ``let_go``까지 브로커가 응답하지 않는다."""

    def __init__(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch, *order_ids: str
    ) -> None:
        self.entered = {f"bk-{o}": asyncio.Event() for o in order_ids}
        self.release = {f"bk-{o}": asyncio.Event() for o in order_ids}
        real = rig.broker.cancel_order

        async def _cancel(broker_order_id: str) -> bool:
            self.entered[broker_order_id].set()
            await self.release[broker_order_id].wait()
            return await real(broker_order_id)

        monkeypatch.setattr(rig.broker, "cancel_order", _cancel)

    async def reached(self, order_id: str) -> None:
        await asyncio.wait_for(self.entered[f"bk-{order_id}"].wait(), timeout=WAIT)

    def let_go(self, order_id: str) -> None:
        self.release[f"bk-{order_id}"].set()

    def let_go_all(self) -> None:
        for event in self.release.values():
            event.set()


@pytest.mark.parametrize(
    ("first", "second", "finishes_first", "notified"),
    [
        (TELEGRAM, NORMAL, LATER, LATER),
        (NORMAL, TELEGRAM, EARLIER, EARLIER),
        (NORMAL, TELEGRAM, LATER, EARLIER),
        (TELEGRAM, TELEGRAM, LATER, None),
    ],
)
async def test_overlapping_stops_suppress_only_the_requesting_stop(
    rig: Rig,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    second: str,
    finishes_first: str,
    notified: str | None,
) -> None:
    bot = await _running(rig)
    await rig.seed("ord-1")
    held = HeldCancels(rig, monkeypatch, "ord-1", "ord-2")
    owned = {EARLIER: "ord-1", LATER: "ord-2"}
    order = [LATER, EARLIER] if finishes_first == LATER else [EARLIER, LATER]
    stops: dict[str, asyncio.Task[Any]] = {}
    results: dict[str, Any] = {}
    try:
        stops[EARLIER] = asyncio.create_task(
            rig.manager.stop_bot(BOT, suppress_notification=first == TELEGRAM)
        )
        await held.reached("ord-1")
        await rig.manager.start_bot(BOT)
        await rig.seed("ord-2")
        stops[LATER] = asyncio.create_task(
            rig.manager.stop_bot(BOT, suppress_notification=second == TELEGRAM)
        )
        await held.reached("ord-2")
        assert not stops[EARLIER].done()
        held.let_go(owned[order[0]])
        results[order[0]] = await asyncio.wait_for(stops[order[0]], timeout=WAIT)
        assert not stops[order[1]].done()
        held.let_go(owned[order[1]])
        results[order[1]] = await asyncio.wait_for(stops[order[1]], timeout=WAIT)
    finally:
        held.let_go_all()
        await _cancel_left(*stops.values())

    assert results[EARLIER] == StopCleanup(cancelled=1)
    assert results[LATER] == StopCleanup(cancelled=1, skipped=1)
    if notified is None:
        assert _notes(rig) == []
    else:
        assert _notes(rig) == [_stop_message(BOT, results[notified])]
    assert bot.status == BotStatus.STOPPED


async def test_restart_during_treasury_wait_keeps_telegram_stop_silent(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    treasury = await _treasury(rig)
    _use_treasury(rig, treasury)
    bot = await _running(rig)
    entered = asyncio.Event()
    release = asyncio.Event()
    real = treasury._order_still_open

    async def _held(order_id: str) -> bool:
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await real(order_id)

    monkeypatch.setattr(treasury, "_order_still_open", _held)
    stop = asyncio.create_task(rig.manager.stop_bot(BOT, suppress_notification=True))
    try:
        await asyncio.wait_for(entered.wait(), timeout=WAIT)
        await rig.manager.start_bot(BOT)
        assert not stop.done()
        assert bot.status == BotStatus.RUNNING
        release.set()
        await asyncio.wait_for(stop, timeout=WAIT)
    finally:
        release.set()
        await _cancel_left(stop)

    assert _notes(rig) == []
    cleanup = await rig.manager.stop_bot(BOT)
    assert _notes(rig) == [_stop_message(BOT, cleanup)]


@pytest.mark.parametrize(("kind", "count"), [(TELEGRAM, 0), (NORMAL, 1)])
async def test_stop_finishing_after_delete_notifies_unless_telegram(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, kind: str, count: int
) -> None:
    import ante.bot.manager as manager_module

    monkeypatch.setattr(manager_module, "_STOP_WAIT_SECONDS", 0.05)
    _slow_cancel_events()
    await _running(rig, SlowCancel, step_timeout_seconds=120)
    stop = asyncio.create_task(
        rig.manager.stop_bot(BOT, suppress_notification=kind == TELEGRAM)
    )
    try:
        await asyncio.wait_for(SlowCancel.cancelling.wait(), timeout=WAIT)
        await asyncio.wait_for(rig.manager.delete_bot(BOT), timeout=WAIT)
        assert BOT not in rig.manager._bots
        assert not stop.done()
        SlowCancel.release.set()
        await asyncio.wait_for(stop, timeout=WAIT)
    finally:
        SlowCancel.release.set()
        await _cancel_left(stop)

    assert _notes(rig) == [HEADER] * count


@pytest.mark.parametrize("follow_up", ["stop_bot", "suspend"])
async def test_raising_telegram_stop_leaves_no_suppression(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, follow_up: str
) -> None:
    bot = await _running(rig)
    real_stop = bot.stop

    async def _broken_stop() -> None:
        raise RuntimeError("stop broke")

    monkeypatch.setattr(bot, "stop", _broken_stop)
    with pytest.raises(RuntimeError, match="stop broke"):
        await rig.manager.stop_bot(BOT, suppress_notification=True)
    monkeypatch.setattr(bot, "stop", real_stop)
    assert bot.status == BotStatus.RUNNING

    if follow_up == "stop_bot":
        cleanup = await rig.manager.stop_bot(BOT)
        expected = _stop_message(BOT, cleanup)
    else:
        await rig.bus.publish(_suspend())
        await _drain_cleanups(rig)
        expected = HEADER
    assert bot.status == BotStatus.STOPPED
    assert _notes(rig) == [expected]


@pytest.mark.parametrize("path", ["stop_bot", "delete_bot"])
async def test_other_bot_stopped_inside_suppressed_stop_still_notifies(
    rig: Rig, path: str
) -> None:
    other = await rig.make_bot(OTHER)
    await _running(rig)
    await rig.manager.start_bot(OTHER)
    nested: list[Any] = []

    async def _stop_other(event: object) -> None:
        if not isinstance(event, BotStoppedEvent) or event.bot_id != BOT or nested:
            return
        nested.append(asyncio.current_task())
        if path == "stop_bot":
            nested.append(await rig.manager.stop_bot(OTHER))
        else:
            await rig.manager.delete_bot(OTHER)

    rig.bus.subscribe(BotStoppedEvent, _stop_other, priority=50)

    await rig.manager.stop_bot(BOT, suppress_notification=True)

    assert nested[0] is asyncio.current_task()
    assert other.status in (BotStatus.STOPPED, BotStatus.DELETED)
    [note] = _notes(rig)
    assert note.startswith(f"봇 `{OTHER}` 중지 완료")
    if path == "stop_bot":
        assert note == _stop_message(OTHER, nested[1])


async def test_sequential_stops_keep_notification_and_result(rig: Rig) -> None:
    await _running(rig)
    results = []
    for index, suppress in enumerate([False, True, False]):
        await rig.seed(f"ord-{index}")
        results.append(await rig.manager.stop_bot(BOT, suppress_notification=suppress))
        if index < 2:
            await rig.manager.start_bot(BOT)

    assert results == [StopCleanup(cancelled=1)] * 3
    expected = "\n".join(
        [HEADER, "미체결 주문 취소: 1건 (실패 0건)", "스탑 주문 만료: 0건"]
    )
    assert _notes(rig) == [expected, expected]


# ── 정지의 회수: 차례와 횟수와 자리 (#3656) ─────────────


async def _reclaim_rows(rig: Rig) -> list[tuple[str, float]]:
    rows = await rig.db.fetch_all(
        "SELECT bot_id, amount FROM treasury_transactions"
        " WHERE transaction_type = 'bot_stopped_release'"
    )
    return [(row["bot_id"], row["amount"]) for row in rows]


async def test_stop_reclaims_closed_reservation_before_manager_cancel(
    rig: Rig,
) -> None:
    treasury = await _treasury(rig)
    assert await treasury.reserve_for_order(BOT, "ord-2", 50_000.0)
    _use_treasury(rig, treasury)
    await _running(rig)
    await rig.seed("ord-1")
    at_cancel: list[dict[str, float]] = []

    async def _snapshot(event: object) -> None:
        at_cancel.append(dict(treasury.get_reservations(BOT)))

    rig.bus.subscribe(OrderCancelEvent, _snapshot, priority=100)

    await rig.manager.stop_bot(BOT)

    assert at_cancel == [{"ord-1": 100_000.0}]
    assert treasury.get_reservations(BOT) == {}
    assert await _reclaim_rows(rig) == [(BOT, 50_000.0)]


async def test_stop_all_still_reclaims_once(rig: Rig) -> None:
    treasury = await _treasury(rig)
    assert await treasury.reserve_for_order(BOT, "ord-2", 50_000.0)
    _use_treasury(rig, treasury)
    await _running(rig)
    await rig.seed("ord-1")

    await rig.manager.stop_all()

    assert rig.events("cancel") == []
    assert treasury.get_reservations(BOT) == {"ord-1": 100_000.0}
    assert await _reclaim_rows(rig) == [(BOT, 50_000.0)]


async def test_stop_reclaims_only_in_the_event_account(rig: Rig) -> None:
    treasury = await _treasury(rig)
    other = Treasury(db=rig.db, eventbus=rig.bus, account_id=ACCT2)
    await other.initialize()
    await other.set_account_balance(1_000_000.0)
    await other.allocate(BOT, 1_000_000.0)
    assert await other.reserve_for_order(BOT, "ord-9", 70_000.0)
    by_account = {ACCT: treasury, ACCT2: other}
    rig.manager._treasury_manager = SimpleNamespace(  # type: ignore[assignment]
        get=lambda account_id: by_account[account_id],
        list_all=lambda: list(by_account.values()),
    )
    await _running(rig)

    await rig.manager.stop_bot(BOT)

    assert treasury.get_reservations(BOT) == {}
    assert other.get_reservations(BOT) == {"ord-9": 70_000.0}
    assert await _reclaim_rows(rig) == [(BOT, 100_000.0)]


@pytest.mark.parametrize("wiring", ["none", "missing_account"])
async def test_stop_without_treasury_skips_reclaim_and_still_cleans(
    rig: Rig, wiring: str
) -> None:
    if wiring == "missing_account":

        def _missing(account_id: str) -> Treasury:
            raise KeyError(account_id)

        rig.manager._treasury_manager = SimpleNamespace(  # type: ignore[assignment]
            get=_missing, list_all=lambda: []
        )
    await _running(rig)
    await rig.seed("ord-1")

    assert await rig.manager.stop_bot(BOT) == StopCleanup(cancelled=1)
    assert await rig.status("ord-1") == "cancelled"
    assert len(rig.events("notify")) == 1


# ── IPC의 시작과 정지가 내는 코드: 삭제 중이거나 없는 봇 (#3656) ─────


def _ipc_svc(rig: Rig, on_account: Any = None) -> SimpleNamespace:
    async def _get(account_id: str) -> SimpleNamespace:
        if on_account is not None:
            on_account()
        return SimpleNamespace(broker_type="mock", credentials={})

    return SimpleNamespace(bot_manager=rig.manager, account=SimpleNamespace(get=_get))


async def _ipc_code(call: Any) -> str:
    try:
        await call
    except Exception as exc:
        return str(getattr(exc, "code", type(exc).__name__))
    return "ok"


async def test_ipc_start_of_deleting_bot_is_not_found(rig: Rig) -> None:
    bot = await rig.make_bot()
    before = bot.status
    rig.manager._deleting_bots.add(bot)
    request = BotStartRequest(bot_id=BOT)

    code = await _ipc_code(_handle_bot_start(_ipc_svc(rig), request, "cli"))  # type: ignore[arg-type]

    rig.manager._deleting_bots.discard(bot)
    assert code == "BOT_NOT_FOUND"
    assert bot.status == before


async def test_ipc_start_after_delete_finished_mid_call_is_not_found(
    rig: Rig,
) -> None:
    await rig.make_bot()
    svc = _ipc_svc(rig, on_account=lambda: rig.manager._bots.pop(BOT))
    request = BotStartRequest(bot_id=BOT)

    assert await _ipc_code(_handle_bot_start(svc, request, "cli")) == "BOT_NOT_FOUND"  # type: ignore[arg-type]


@pytest.mark.parametrize("state", ["stopped", "error"])
async def test_ipc_stop_of_deleting_bot_is_unchanged(rig: Rig, state: str) -> None:
    bot = await (_errored(rig) if state == "error" else rig.make_bot())
    rig.manager._deleting_bots.add(bot)
    request = BotStopRequest(bot_id=BOT)

    code = await _ipc_code(_handle_bot_stop(_ipc_svc(rig), request, "cli"))  # type: ignore[arg-type]

    rig.manager._deleting_bots.discard(bot)
    assert code == ("ok" if state == "error" else "BOT_STATE_CONFLICT")


@pytest.mark.parametrize("handler", ["start", "stop"])
async def test_ipc_missing_bot_is_not_found(rig: Rig, handler: str) -> None:
    svc = _ipc_svc(rig)
    call = (
        _handle_bot_start(svc, BotStartRequest(bot_id="nope"), "cli")  # type: ignore[arg-type]
        if handler == "start"
        else _handle_bot_stop(svc, BotStopRequest(bot_id="nope"), "cli")  # type: ignore[arg-type]
    )

    assert await _ipc_code(call) == "BOT_NOT_FOUND"
