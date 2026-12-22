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
    BotStatus,
    SignalKeyManager,
)
from ante.bot.exceptions import BotStateConflict
from ante.bot.lifecycle import (
    STEP_DEADLINE_SECONDS,
    DeleteStep,
    Stage,
)
from ante.bot.manager import StopCleanup
from ante.broker.fill_scheduler import business_date_kst
from ante.core import Database, clock
from ante.eventbus import EventBus
from ante.eventbus.events import (
    AccountActivatedEvent,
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
from ante.strategy.registry import StrategyRegistry
from ante.trade.fill_applier import FillApplier
from ante.trade.order_tracker import OrderTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.treasury import Treasury
from tests.unit._bot_supervisor_fakes import ParkedClock, stop_all_waiting

ACCT = "acc-test"
ACCT2 = "acc-two"
SWEEP_TITLE = "계좌 정지 — 주문 정리 결과"
SWEEP_FAILED_TITLE = "계좌 정지 — 주문 정리 실패, 직접 확인 필요"
CLEANUP_FAILED_TITLE = "봇 정리 미완 — 직접 확인 필요"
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
            await asyncio.sleep(0)
        self.completed.append(broker_order_id)
        if isinstance(self.result, Exception):
            raise self.result
        return bool(self.result)


async def _until(
    condition: Any, what: str, seen: Any = None, seconds: float = 5.0
) -> None:
    """조건이 설 때까지 차례를 넘긴다. 기한에 걸리면 기다린 것과 관측값을 보인다."""

    async def spin() -> None:
        while not condition():
            await asyncio.sleep(0)

    try:
        await asyncio.wait_for(spin(), seconds)
    except TimeoutError:
        observed = "" if seen is None else f" — 관측: {seen()!r}"
        raise AssertionError(
            f"{seconds}초 안에 서지 않았다: {what}{observed}"
        ) from None


class Rig:
    """실제 버스, 추적기, 관문, 스탑 관리자 위의 봇 관리자(새 길, 가짜 sleep)."""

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
        self.log: list[tuple[str, Any]] = []
        self.clock = ParkedClock()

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
            sleep=self.clock.sleep,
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
        elif event.title == CLEANUP_FAILED_TITLE:
            self.log.append(("cleanup_failed", event))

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


def _release_held(rig: Rig) -> None:
    """붙든 증권사의 관문과 취소를 삼키는 전략을 놓는다."""
    if rig.broker.gate is not None:
        rig.broker.gate.set()
    release = getattr(SlowCancel, "release", None)
    if release is not None:
        release.set()


async def _shut(rig: Rig) -> None:
    """붙든 것을 놓고 계좌 정리를 기다린 뒤 「그 밖」의 잠만 깨우며 stop_all 을 받는다.

    종료의 상한과 단계의 기한은 깨우지 않는다 — 봇의 닫기를 실제로 기다린다.
    stop_all 의 예외와 정리에서 누른 실패는 끝에 다시 올린다.
    """
    _release_held(rig)
    if not hasattr(rig, "manager"):
        return
    drained: BaseException | None = None
    try:
        await _drain_cleanups(rig)
    except (AssertionError, TimeoutError) as error:
        drained = error
    await stop_all_waiting(rig.manager, rig.clock)
    if drained is not None:
        raise drained


@pytest.fixture
async def rig(db: Database, tmp_path: Path, request: pytest.FixtureRequest):
    r = Rig(db, tmp_path, getattr(request, "param", None))
    try:
        await r.setup()
        yield r
    finally:
        await _shut(r)


async def _drain_cleanups(rig: Rig) -> None:
    """계좌의 가라앉기 대기가 빈 뒤 계좌 정리 태스크가 모두 끝나기를 기다린다."""
    manager = rig.manager
    await _until(
        lambda: not manager._settling,
        "계좌의 가라앉기 대기가 빔",
        lambda: manager._settling,
    )

    async def drain() -> None:
        while tasks := list(manager._suspension_cleanups.values()):
            await asyncio.gather(*tasks)

    await asyncio.wait_for(drain(), 5)


def _sup(rig: Rig, bot_id: str = BOT) -> Any:
    return rig.manager._supervisors[bot_id]


async def _running(rig: Rig, strategy_cls: type[Strategy] = Idle, **cfg: Any):
    bot = await rig.make_bot(strategy_cls=strategy_cls, **cfg)
    await rig.manager.start_bot(BOT)
    return bot


async def _restart_wait(
    rig: Rig,
    bot_id: str = BOT,
    strategy_cls: type[Strategy] = Failing,
    account_id: str = ACCT,
) -> Any:
    """실제 실패로 재시작 대기(표시 ERROR)에 둔다(쿨다운은 멈춘 sleep에 잠든다)."""
    bot = await rig.make_bot(
        bot_id, strategy_cls, account_id=account_id, auto_restart=True
    )
    await rig.manager.start_bot(bot_id)
    cooldown = bot.config.restart_cooldown_seconds
    await _until(
        lambda: (
            _sup(rig, bot_id).state.stage is Stage.RESTART_WAIT
            and rig.clock.live(cooldown) == 1
        ),
        "재시작 대기의 쿨다운 하나",
        lambda: (_sup(rig, bot_id).state.stage, [s for s, _ in rig.clock.sleepers]),
    )
    assert bot.status == BotStatus.ERROR
    return bot


async def _errored(rig: Rig):
    return await _restart_wait(rig)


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


def _watch_revoke(rig: Rig) -> AsyncMock:
    """키 관리자의 자리: 폐기를 기록에 남긴다(봇을 만들기 전에 붙인다)."""
    keys = AsyncMock()
    keys.revoke.side_effect = lambda bot_id: rig.log.append(("revoke", bot_id))
    rig.manager._signal_key_manager = keys
    return keys


def _last(names: list[str], name: str) -> int:
    return len(names) - 1 - names[::-1].index(name)


@pytest.mark.parametrize(
    "state",
    ["running", "stopped", "error", "running-failing", "created", "created-failing"],
)
async def test_delete_bot_cancels_open_orders(rig: Rig, state: str) -> None:
    """삭제는 상태마다 열린 주문을 정리한 뒤 떼어낸다(취소의 응답이 폐기·환수 앞).

    취소가 거절되어 주문이 열린 채면 환수하지 않고 멈춘다(#3744).
    """
    treasury = await _treasury(rig)
    _watch_release(rig, treasury)
    keys = _watch_revoke(rig)
    failing = state.endswith("-failing")
    if failing:
        rig.broker.result = False
    if state == "error":
        await _errored(rig)
    elif state.startswith("created"):
        await rig.make_bot()
    else:
        await _running(rig)
    if state == "stopped":
        await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    await rig.seed("ord-1")
    rig.log.clear()

    cleanup: StopCleanup | None = None
    if failing:
        with pytest.raises(BotStateConflict, match="다시 삭제하세요"):
            await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    else:
        cleanup = await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    notes = list(rig.events("cleanup_failed"))

    names = rig.names()
    assert names.count("cancel") == (2 if state == "running-failing" else 1)
    answered = _last(names, "cancel_failed" if failing else "cancelled")
    assert answered < names.index("revoke")
    assert names.count("revoke") == 1
    assert keys.revoke.await_count == 1
    assert await rig.status("ord-1") == ("open" if failing else "cancelled")
    if failing:
        assert names.count("release") == 0
        assert BOT in rig.manager._bots
        assert treasury.get_budget(BOT) is not None
        (note,) = notes
        assert "미체결 주문 취소: 0건 (실패 1건," in note.message
        assert "삭제가 멈춤 — 다시 삭제하세요" in note.message
        return
    assert names.count("release") == 1
    assert answered < names.index("release")
    assert BOT not in rig.manager._bots
    assert treasury.get_budget(BOT) is None
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed) == (1, 0)
    assert notes == []
    with pytest.raises(BotNotFoundError):
        await rig.manager.delete_bot(BOT)


async def test_delete_retry_after_a_rejected_stop_cancel_counts_the_order_once(
    rig: Rig,
) -> None:
    """#3681: 정지의 취소는 거절되고 삭제의 재시도가 취소하면 실패도 미완 알림도 없다"""
    await _running(rig)
    await rig.seed("ord-1")
    rig.broker.result = False
    cancel = rig.broker.cancel_order

    async def reject_once(broker_order_id: str) -> bool:
        try:
            return await cancel(broker_order_id)
        finally:
            rig.broker.result = True

    rig.broker.cancel_order = reject_once  # type: ignore[method-assign]
    rig.log.clear()

    cleanup = await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)

    assert rig.broker.completed == ["bk-ord-1", "bk-ord-1"]
    assert await rig.status("ord-1") == "cancelled"
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed) == (1, 0)
    (stopped,) = rig.events("notify")
    assert "미체결 주문 취소: 0건 (실패 1건)" in stopped.message
    assert rig.events("cleanup_failed") == []


async def test_delete_created_bot_without_orders_cleans_nothing(rig: Rig) -> None:
    await rig.make_bot()
    rig.log.clear()

    cleanup = await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)

    assert cleanup == StopCleanup()
    assert rig.events("cancel") == []
    assert rig.events("stop_expired") == []
    assert rig.events("notify") == []
    row = await rig.db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (BOT,))
    assert row is not None
    assert row["status"] == "deleted"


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
    """재시작 대기로 가는 실행의 실패는 취소도 만료도 하지 않는다."""
    await rig.seed("ord-1")
    stop_id = await rig.register_stop()

    await _restart_wait(rig)
    await asyncio.wait_for(_sup(rig).join(), 5)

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


async def test_stop_bot_result_is_not_mixed_with_earlier_stop(rig: Rig) -> None:
    """앞선 정지와 계좌 정지를 거친 봇의 정지는 자기 정리의 결과만 받는다."""
    bot = await _running(rig)
    await rig.register_stop(BOT)
    earlier = await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert earlier is not None
    assert len(earlier.stop_orders) == 1
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await rig.seed("ord-1")
    await rig.bus.publish(AccountSuspendedEvent(account_id=ACCT, reason="halt"))
    await _drain_cleanups(rig)
    assert bot.status == BotStatus.STOPPED
    assert await rig.status("ord-1") == "cancelled"
    await rig.bus.publish(AccountActivatedEvent(account_id=ACCT, activated_by="t"))

    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    cleanup = await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)

    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed, cleanup.stop_orders) == (0, 0, ())


# ── 대기 액션 ──────────────────────────────────


async def test_error_transition_keeps_pending_actions(rig: Rig) -> None:
    """재시작 대기로 가는 실패는 on_stop 앞의 대기 액션을 두고, 재개한 실행이 낸다."""
    QueueThenFail.calls = 0
    await _restart_wait(rig, strategy_cls=QueueThenFail)
    assert rig.events("cancel") == []

    await asyncio.wait_for(rig.manager.resume_bot(BOT), 5)
    await _until(lambda: rig.events("cancel") != [], "재개한 실행의 대기 액션")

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
    if state == "error":
        return await _restart_wait(rig, bot_id, account_id=account_id)
    bot = await rig.make_bot(bot_id, Idle, account_id=account_id)
    if state == "created":
        return bot
    await asyncio.wait_for(rig.manager.start_bot(bot_id), 5)
    if state == "stopped":
        await asyncio.wait_for(rig.manager.stop_bot(bot_id), 5)
    return bot


async def _wait_calls(rig: Rig, count: int = 1) -> None:
    await _until(
        lambda: len(rig.broker.calls) >= count,
        f"증권사 취소 호출 {count}건",
        lambda: rig.broker.calls,
    )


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
    """계좌 정지는 증권사를 기다리지 않고 돌아오고 스탑은 정리 전에 만료된다."""
    other = await _bot_in(rig, OTHER, "error")
    bot = await _running(rig)
    await rig.seed("ord-run")
    await rig.seed("ord-err", bot_id=OTHER)
    run_stop = await rig.register_stop(BOT)
    err_stop = await rig.register_stop(OTHER)
    rig.broker.gate = asyncio.Event()
    monkeypatch.setattr(rig.stops, "_is_in_session", lambda order, now: True)
    try:
        await asyncio.wait_for(rig.bus.publish(_suspend()), timeout=1.0)
        await _until(
            lambda: len(rig.events("stop_expired")) == 2,
            "스탑 둘의 만료",
            lambda: rig.events("stop_expired"),
        )
        expired = sorted(
            (e.stop_order_id, e.reason) for e in rig.events("stop_expired")
        )
        assert expired == sorted(
            [(run_stop, "account_suspended"), (err_stop, "account_suspended")]
        )
        assert rig.stops.active_orders == []
        await rig.stops.on_price_update("005930", 8_000.0, account_id=ACCT)
        assert rig.events("request") == []
        await _wait_calls(rig)
        assert (bot.status, other.status) == (BotStatus.STOPPED, BotStatus.STOPPED)
        assert await rig.status("ord-run") == "open"
        assert rig.broker.completed == []
    finally:
        rig.broker.gate.set()
    await _drain_cleanups(rig)

    assert _cancel_ids(rig) == ["ord-err", "ord-run"]
    assert {e.reason for e in rig.events("cancel")} == {"account_suspended"}
    assert await rig.status("ord-run") == "cancelled"
    assert await rig.status("ord-err") == "cancelled"


async def test_suspension_cleans_a_bot_whose_on_stop_fails(rig: Rig) -> None:
    """on_stop 이 실패하는 봇이 있어도 계좌 정지는 쉬는 봇까지 정리한다."""
    idle = await rig.make_bot(OTHER)
    bot = await _running(rig, FailingOnStop)
    await rig.seed("ord-1")
    await rig.seed("ord-2", bot_id=OTHER)
    mine = await rig.register_stop(BOT)
    theirs = await rig.register_stop(OTHER)

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    assert bot.status == BotStatus.STOPPED
    assert idle.status == BotStatus.CREATED
    expired = sorted((e.stop_order_id, e.reason) for e in rig.events("stop_expired"))
    assert expired == sorted(
        [(mine, "account_suspended"), (theirs, "account_suspended")]
    )
    cancels = sorted((e.order_id, e.reason) for e in rig.events("cancel"))
    assert cancels == [("ord-1", "account_suspended"), ("ord-2", "account_suspended")]
    assert await rig.status("ord-1") == "cancelled"
    assert await rig.status("ord-2") == "cancelled"


@pytest.mark.parametrize("result", [True, False])
async def test_stop_of_a_suspended_bot_during_the_sweep(rig: Rig, result: bool) -> None:
    """계좌 정지로 멈춘 봇의 정지는 계좌 정리를 기다리지 않고 빈 결과로 성공한다."""
    await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")
    rig.broker.result = result
    rig.broker.gate = asyncio.Event()
    try:
        await rig.bus.publish(_suspend())
        await _wait_calls(rig)
        cleanup = await asyncio.wait_for(rig.manager.stop_bot(BOT), timeout=1.0)
        assert rig.broker.completed == []
    finally:
        rig.broker.gate.set()
    await _drain_cleanups(rig)

    assert cleanup == StopCleanup()
    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    assert rig.broker.calls == ["bk-ord-1"]
    [sweep] = rig.events("sweep")
    if result:
        assert "미체결 주문 취소: 1건 (실패 0건)" in sweep.message
        assert sweep.level == "info"
        assert await rig.status("ord-1") == "cancelled"
    else:
        assert "미체결 주문 취소: 0건 (실패 1건)" in sweep.message
        assert sweep.level == "warning"
        assert await rig.status("ord-1") == "open"


def _use_treasury(rig: Rig, treasury: Treasury) -> None:
    rig.manager._treasury_manager = SimpleNamespace(  # type: ignore[assignment]
        get=lambda account_id: treasury, list_all=lambda: [treasury]
    )


def _spy_wait(rig: Rig, order_id: str) -> list[str]:
    """진행 중 표지의 사건을 기다리기 시작한 태스크의 이름을 적는다."""
    event = rig.manager._cancelling_order_ids[order_id]
    waiting: list[str] = []
    real = event.wait

    async def wait() -> Any:
        task = asyncio.current_task()
        waiting.append(task.get_name() if task is not None else "")
        return await real()

    event.wait = wait  # type: ignore[method-assign]
    return waiting


async def _delete_waiting_on_the_sweep(rig: Rig) -> asyncio.Future[Any]:
    """계좌 정리의 취소가 증권사에 닿은 뒤 띄운 삭제가 그 취소를 기다릴 때까지."""
    await rig.bus.publish(_suspend())
    await _wait_calls(rig)
    waiting = _spy_wait(rig, "ord-1")
    deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
    await _until(
        lambda: deleting.done() or waiting != [], "삭제가 진행 중 취소를 기다림"
    )
    assert not deleting.done()
    assert _sup(rig).state.step is DeleteStep.CANCEL_ORDERS
    return deleting


async def test_cancelled_waiting_delete_still_deletes(rig: Rig) -> None:
    """기다리던 삭제를 부른 쪽이 취소돼도 삭제는 끝난다(삭제는 되돌릴 수 없다)."""
    await _bot_in(rig, BOT, "stopped")
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    try:
        deleting = await _delete_waiting_on_the_sweep(rig)
        deleting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await deleting
    finally:
        rig.broker.gate.set()
    await _drain_cleanups(rig)
    await _until(lambda: BOT not in rig.manager._bots, "삭제의 끝")

    assert rig.manager._cancelling_order_ids == {}
    assert [e.order_id for e in rig.events("cancel")] == ["ord-1"]
    [sweep] = rig.events("sweep")
    assert "미체결 주문 취소: 1건 (실패 0건)" in sweep.message
    row = await rig.db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (BOT,))
    assert row is not None
    assert row["status"] == "deleted"


async def test_cancelled_owner_still_wakes_waiting_delete(rig: Rig) -> None:
    await _bot_in(rig, BOT, "stopped")
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    try:
        deleting = await _delete_waiting_on_the_sweep(rig)
        sweep = rig.manager._suspension_cleanups[ACCT]
        sweep.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sweep
        await _wait_calls(rig, 2)
    finally:
        rig.broker.gate.set()
    await asyncio.wait_for(deleting, timeout=5.0)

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


async def test_suspend_with_nothing_to_clean_sends_no_result(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _bot_in(rig, BOT, "created")
    await rig.seed("ord-far", account_id=ACCT2)
    rounds: list[str] = []
    real = rig.manager._sweep_round

    async def counted(account_id: str, expired: Any) -> None:
        rounds.append(account_id)
        await real(account_id, expired)

    monkeypatch.setattr(rig.manager, "_sweep_round", counted)

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    assert rounds == [ACCT]
    assert rig.events("cancel") == []
    assert rig.events("sweep") == []


async def test_second_suspension_reports_only_its_own_stop_orders(rig: Rig) -> None:
    """계좌 정리의 결과는 그 정지가 만료한 스탑만 적는다(on_stop 이 실패하는 봇도).

    첫 정리가 끝난 뒤에 계좌를 재개한다 — 정리를 기다리는 동안의 재개가 남기는 낡은
    스탑은 스펙 bot 03의 알려진 한계라 여기서 만들지 않는다.
    """
    bot = await _running(rig, FailingOnStop)
    await _register_stop_symbol(rig, "req-1", "111111")
    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)
    [first] = rig.events("sweep")
    assert "111111" in first.message
    await rig.bus.publish(AccountActivatedEvent(account_id=ACCT, activated_by="t"))
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await _register_stop_symbol(rig, "req-2", "222222")

    await rig.bus.publish(_suspend())
    await _drain_cleanups(rig)

    assert bot.status == BotStatus.STOPPED
    _, second = rig.events("sweep")
    assert "스탑 주문 만료: 1건" in second.message.split("\n")
    assert "222222" in second.message
    assert "111111" not in second.message


async def test_stop_all_cancels_and_awaits_cleanup(rig: Rig) -> None:
    """서버 종료는 진행 중인 계좌 정리를 취소하고 기다린다."""
    await _bot_in(rig, BOT, "error")
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    try:
        await rig.bus.publish(_suspend())
        await _wait_calls(rig)
        [task] = rig.manager._suspension_cleanups.values()

        await asyncio.wait_for(rig.manager.stop_all(), timeout=5.0)

        assert task.cancelled()
        assert rig.manager._suspension_cleanups == {}
        assert rig.broker.completed == []
    finally:
        rig.broker.gate.set()


# ── 겹친 삭제: 둘째는 같은 완료 (#3290) ─────────


@pytest.mark.parametrize("state", ["running", "stopped", "created", "error"])
async def test_second_delete_gets_the_same_completion(rig: Rig, state: str) -> None:
    """취소 중인 삭제의 둘째 삭제는 같은 완료를 받고, 취소와 떼어내기는 한 번이다."""
    treasury = await _treasury(rig)
    _use_treasury(rig, treasury)
    keys = AsyncMock()
    snapshot = MagicMock()
    rig.manager._signal_key_manager = keys
    rig.manager._snapshot = snapshot
    await _bot_in(rig, BOT, state)
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    try:
        first = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        await _wait_calls(rig)
        second = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        await _until(
            lambda: len(_sup(rig).state.waiters) == 2,
            "두 삭제의 대기",
            lambda: _sup(rig).state.waiters,
        )
        with pytest.raises(BotNotFoundError):
            await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
        assert not first.done()
    finally:
        rig.broker.gate.set()
    a, b = await asyncio.wait_for(asyncio.gather(first, second), 5)

    assert a is not None
    assert a == b
    assert rig.broker.calls == ["bk-ord-1"]
    assert await rig.status("ord-1") == "cancelled"
    assert keys.revoke.await_count == 1
    assert snapshot.cleanup.call_count == 1
    assert treasury.get_budget(BOT) is None
    assert BOT not in rig.manager._bots
    row = await rig.db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (BOT,))
    assert row is not None
    assert row["status"] == "deleted"


async def test_revoke_failure_still_finishes_the_delete(rig: Rig) -> None:
    """키 폐기가 실패해도 삭제는 끝나고, 실패로 세며 정리 미완을 한 번 알린다."""
    keys = AsyncMock()
    keys.revoke.side_effect = RuntimeError("revoke down")
    rig.manager._signal_key_manager = keys
    await rig.make_bot()

    cleanup = await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)

    assert BOT not in rig.manager._bots
    assert keys.revoke.await_count == 1
    assert cleanup is not None
    assert cleanup.failed == 1
    (note,) = rig.events("cleanup_failed")
    assert "미체결 주문 취소: 0건 (실패 0건," in note.message
    assert "\n정리 단계 실패: 1건" in note.message
    row = await rig.db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (BOT,))
    assert row is not None
    assert row["status"] == "deleted"


# ── 삭제 중의 재발급 (#2921) ─────────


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


async def _hold_delete(rig: Rig) -> asyncio.Task[StopCleanup | None]:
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
    try:
        deleting = await _hold_delete(rig)
        with pytest.raises(BotNotFoundError):
            await asyncio.wait_for(rig.manager.rotate_signal_key(BOT), timeout=5.0)
        assert keys.rotations == []
    finally:
        _release_held(rig)
    await asyncio.wait_for(deleting, timeout=5.0)
    assert BOT not in rig.manager._bots
    assert await keys.get_key(BOT) is None


async def test_rotate_signal_key_rejects_delete_started_during_meta_load(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = await _signal_keys(rig, monkeypatch)
    await rig.make_bot(strategy_cls=ExternalIdle)
    assert await keys.get_key(BOT) is not None
    started: list[asyncio.Task[StopCleanup | None]] = []

    async def meta_while_delete_starts(bot: Any) -> Any:
        started.append(await _hold_delete(rig))
        return ExternalIdle.meta

    monkeypatch.setattr(rig.manager, "_strategy_meta", meta_while_delete_starts)

    try:
        with pytest.raises(BotNotFoundError):
            await asyncio.wait_for(rig.manager.rotate_signal_key(BOT), timeout=5.0)
        assert len(started) == 1
        assert keys.rotations == []
    finally:
        _release_held(rig)
    await asyncio.wait_for(started[0], timeout=5.0)
    assert BOT not in rig.manager._bots
    assert await keys.get_key(BOT) is None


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
) -> tuple[asyncio.Task[Any], asyncio.Task[StopCleanup | None]]:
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
    rig: Rig, scene: str, orders: int
) -> None:
    """정지 중인 봇의 삭제는 정지의 정리 뒤 삭제의 단계로 잇고 주문을 다 취소한다."""
    treasury = await _treasury(rig)
    _slow_cancel_events()
    channels = _channels(rig)
    _watch_release(rig, treasury)
    if scene == "slow":
        bot = await _running(rig, SlowCancel, step_timeout_seconds=120)
    else:
        bot = await _running(rig)
        await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
        await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    ids = [f"ord-{i}" for i in range(1, orders + 1)]
    for order_id in ids:
        await rig.seed(order_id)
    stop_id = await rig.register_stop(BOT)
    called = None
    if orders > 1:
        rig.broker.gate = asyncio.Event()
        called = _first_call_event(rig)
    rig.log.clear()

    try:
        stop, delete = await _stop_then_delete(rig, channels, scene, called)
        cleanup = await asyncio.wait_for(stop, timeout=5.0)
        await asyncio.wait_for(delete, timeout=5.0)
    finally:
        _release_held(rig)

    assert ("deleted", BotStatus.STOPPING) in channels.closed
    assert sorted(rig.broker.calls) == sorted(f"bk-{i}" for i in ids)
    for order_id in ids:
        assert await rig.status(order_id) == "cancelled"
    assert [e.stop_order_id for e in rig.events("stop_expired")] == [stop_id]
    _assert_released_after_cancels(rig, treasury)
    assert BOT not in rig.manager._bots
    assert bot.status == BotStatus.DELETED
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed, cleanup.skipped) == (orders, 0, 0)
    assert [o.stop_order_id for o in cleanup.stop_orders] == [stop_id]
    [note] = rig.events("notify")
    assert f"미체결 주문 취소: {orders}건 (실패 0건)" in note.message
    assert "스탑 주문 만료: 1건" in note.message


async def test_delete_proceeds_after_the_stop_run_deadline(rig: Rig) -> None:
    """끝나지 않는 실행의 정지는 실행 끝냄의 기한 뒤 정리를 잇고 삭제가 뒤따른다."""
    treasury = await _treasury(rig)
    _slow_cancel_events()
    _watch_release(rig, treasury)
    bot = await _running(rig, SlowCancel, step_timeout_seconds=120)
    await rig.seed("ord-1")
    stop_id = await rig.register_stop(BOT)
    rig.log.clear()
    try:
        stop = asyncio.ensure_future(rig.manager.stop_bot(BOT))
        await asyncio.wait_for(SlowCancel.cancelling.wait(), timeout=5.0)
        delete = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        await _until(
            lambda: rig.clock.live(120) == 1 and len(_sup(rig).state.waiters) == 2,
            "실행 끝냄의 기한과 정지와 삭제의 대기",
            lambda: ([s for s, _ in rig.clock.sleepers], _sup(rig).state.waiters),
        )
        assert not stop.done()
        rig.clock.fire(120)
        cleanup = await asyncio.wait_for(stop, timeout=5.0)
        await asyncio.wait_for(delete, timeout=5.0)
        run_task = bot._run.task
        assert run_task is not None
        assert not run_task.done()
    finally:
        _release_held(rig)

    assert cleanup is not None
    assert cleanup.incomplete == 1
    assert [(e.order_id, e.reason) for e in rig.events("cancel")] == [
        ("ord-1", "bot_stopped")
    ]
    assert await rig.status("ord-1") == "cancelled"
    assert [e.stop_order_id for e in rig.events("stop_expired")] == [stop_id]
    _assert_released_after_cancels(rig, treasury)
    assert BOT not in rig.manager._bots
    await _until(lambda: run_task.done(), "놓은 실행의 끝")
    assert rig.broker.calls == ["bk-ord-1"]


@pytest.mark.deadline_fact("step", "기한을 넘겨 버린 단계가 늦게 끝나는 것을 시험한다")
async def test_late_stop_cancel_overlapping_the_sweep_runs_to_the_end(rig: Rig) -> None:
    """기한을 넘겨 남은 정지의 취소는 끝까지 돌고, 계좌 정리는 그 주문을 건너뛴다."""
    bot = await _running(rig, step_timeout_seconds=120)
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    try:
        stop = asyncio.ensure_future(rig.manager.stop_bot(BOT))
        await _wait_calls(rig)
        await _until(
            lambda: rig.clock.live(STEP_DEADLINE_SECONDS) == 1,
            "취소 단계의 기한",
            lambda: [s for s, _ in rig.clock.sleepers],
        )
        rig.clock.fire(STEP_DEADLINE_SECONDS)
        cleanup = await asyncio.wait_for(stop, timeout=5.0)
        assert bot.status == BotStatus.STOPPED
        assert cleanup is not None
        assert (cleanup.cancelled, cleanup.incomplete) == (0, 1)
        await rig.bus.publish(_suspend())
        await _until(lambda: rig.events("sweep") != [], "계좌 정리의 결과")
        [sweep] = rig.events("sweep")
        assert "취소하지 않고 남긴 열린 주문: 1건" in sweep.message
        assert sweep.level == "warning"
        assert rig.broker.completed == []
        assert await rig.status("ord-1") == "open"
    finally:
        _release_held(rig)
    await _until(lambda: rig.manager._cancelling_order_ids == {}, "늦은 취소의 끝")

    assert rig.broker.completed == ["bk-ord-1"]
    assert [(e.order_id, e.reason) for e in rig.events("cancel")] == [
        ("ord-1", "bot_stopped")
    ]
    assert await rig.status("ord-1") == "cancelled"


async def test_cancelled_stop_caller_still_lets_the_delete_finish(rig: Rig) -> None:
    """정지를 부른 쪽이 취소돼도 삭제가 끝나고, 닫힌 주문은 다시 내지 않는다."""
    treasury = await _treasury(rig)
    channels = _channels(rig)
    _watch_release(rig, treasury)
    await _running(rig)
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    called = _first_call_event(rig)
    rig.log.clear()
    try:
        stop = asyncio.ensure_future(rig.manager.stop_bot(BOT))
        delete = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        await asyncio.wait_for(called.wait(), timeout=5.0)
        stop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stop
    finally:
        _release_held(rig)
    await asyncio.wait_for(delete, timeout=5.0)

    assert ("deleted", BotStatus.STOPPING) in channels.closed
    assert await rig.status("ord-1") == "cancelled"
    assert [e.reason for e in rig.events("cancel")] == ["bot_stopped"]
    assert rig.broker.calls == ["bk-ord-1"]
    _assert_released_after_cancels(rig, treasury)
    assert BOT not in rig.manager._bots


async def test_cancelled_delete_caller_still_deletes(rig: Rig) -> None:
    """정지 중에 기다리던 삭제를 부른 쪽이 취소돼도 정지는 끝나고 삭제가 잇는다."""
    _slow_cancel_events()
    channels = _channels(rig)
    bot = await _running(rig, SlowCancel, step_timeout_seconds=120)
    await rig.seed("ord-1")
    rig.log.clear()
    try:
        stop = asyncio.ensure_future(rig.manager.stop_bot(BOT))
        await asyncio.wait_for(SlowCancel.cancelling.wait(), timeout=5.0)
        delete = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        await asyncio.wait_for(channels.delete_entered.wait(), timeout=5.0)
        with pytest.raises(BotNotFoundError):
            await asyncio.wait_for(rig.manager.start_bot(BOT), timeout=5.0)
        with pytest.raises(BotNotFoundError):
            await asyncio.wait_for(rig.manager.resume_bot(BOT), timeout=5.0)
        delete.cancel()
        with pytest.raises(asyncio.CancelledError):
            await delete
    finally:
        _release_held(rig)
    cleanup = await asyncio.wait_for(stop, timeout=5.0)
    await _until(lambda: BOT not in rig.manager._bots, "삭제의 끝")

    assert cleanup is not None
    assert cleanup.cancelled == 1
    assert await rig.status("ord-1") == "cancelled"
    assert bot.status == BotStatus.DELETED


class _MetInFlight(dict[str, asyncio.Event]):
    """진행 중 표지의 자리: 이미 진행 중인 주문을 만난 조회를 적는다."""

    def __init__(self) -> None:
        super().__init__()
        self.met: list[str] = []

    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        found = super().get(key, default)
        if found is not None:
            self.met.append(key)
        return found


async def test_delete_during_suspension_stop_cancels_every_open_order(
    rig: Rig,
) -> None:
    """계좌 정지의 정지와 삭제가 겹쳐 같은 주문에서 만나도 주문마다 취소는 한 번이다."""
    _slow_cancel_events()
    channels = _channels(rig)
    await _running(rig, SlowCancel, step_timeout_seconds=120)
    ids = ["ord-1", "ord-2", "ord-3"]
    for order_id in ids:
        await rig.seed(order_id)
    stop_id = await rig.register_stop(BOT)
    in_flight = _MetInFlight()
    rig.manager._cancelling_order_ids = in_flight
    rig.broker.gate = asyncio.Event()
    rig.log.clear()

    try:
        await asyncio.wait_for(rig.bus.publish(_suspend()), timeout=5.0)
        await asyncio.wait_for(SlowCancel.cancelling.wait(), timeout=5.0)
        delete = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        await asyncio.wait_for(channels.delete_entered.wait(), timeout=5.0)
        SlowCancel.release.set()
        await _until(
            lambda: in_flight.met != [],
            "계좌 정리와 삭제가 진행 중인 취소에서 만남",
            lambda: (rig.broker.calls, _sup(rig).state.step),
        )
    finally:
        _release_held(rig)
    await asyncio.wait_for(delete, timeout=5.0)
    await _drain_cleanups(rig)

    assert ("deleted", BotStatus.STOPPING) in channels.closed
    assert sorted(rig.broker.calls) == [f"bk-{i}" for i in ids]
    assert sorted(e.order_id for e in rig.events("cancel")) == ids
    for order_id in ids:
        assert await rig.status(order_id) == "cancelled"
    assert [e.stop_order_id for e in rig.events("stop_expired")] == [stop_id]
    assert BOT not in rig.manager._bots


# ── 정지와 계좌 정지의 스탑 목록, on_stop 의 실패 (#3475) ──────────────────

WAIT = 5.0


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


@pytest.mark.parametrize("overlap", [False, True])
async def test_account_suspension_reports_its_own_stop_orders(
    rig: Rig, overlap: bool
) -> None:
    """정지의 답과 계좌 정리의 결과는 저마다 만료한 스탑만 적는다(겹쳐도)."""
    bot = await _running(rig)
    await _register_stop_symbol(rig, "req-1", "111111")
    await rig.seed("ord-1")
    rig.broker.gate = asyncio.Event()
    try:
        stop = asyncio.ensure_future(rig.manager.stop_bot(BOT))
        await _wait_calls(rig)
        if not overlap:
            rig.broker.gate.set()
            await asyncio.wait_for(stop, WAIT)
            await asyncio.wait_for(rig.manager.start_bot(BOT), WAIT)
        await _register_stop_symbol(rig, "req-2", "222222")
        await rig.bus.publish(_suspend())
        await _until(
            lambda: len(rig.events("stop_expired")) == 2,
            "두 스탑의 만료",
            lambda: rig.events("stop_expired"),
        )
        assert stop.done() is not overlap
    finally:
        _release_held(rig)
    cleanup = await asyncio.wait_for(stop, WAIT)
    await _drain_cleanups(rig)

    assert cleanup is not None
    assert [o.symbol for o in cleanup.stop_orders] == ["111111"]
    [sweep] = rig.events("sweep")
    assert "222222" in sweep.message
    assert "111111" not in sweep.message
    assert bot.status == BotStatus.STOPPED


async def test_stop_with_a_failing_on_stop_still_cancels(rig: Rig) -> None:
    """on_stop 이 실패해도 정지는 성공으로 답하고 열린 주문을 취소한다."""
    bot = await _running(rig, FailingOnStop)
    await rig.seed("ord-1")

    cleanup = await asyncio.wait_for(rig.manager.stop_bot(BOT), WAIT)

    assert cleanup is not None
    assert cleanup.cancelled == 1
    assert bot.status == BotStatus.STOPPED
    assert await rig.status("ord-1") == "cancelled"


# ── 정지마다의 알림 억제 (#3488) ──────────────────

HEADER = f"봇 `{BOT}` 중지 완료"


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


@pytest.mark.parametrize("suppress", [False, True], ids=["normal", "telegram"])
async def test_stop_finishing_before_the_delete_notifies(
    rig: Rig, suppress: bool
) -> None:
    """정지 중의 삭제는 정리 뒤에 잇고, 텔레그램의 정지여도 「봇 중지」를 한 번 낸다."""
    _slow_cancel_events()
    await _running(rig, SlowCancel, step_timeout_seconds=120)
    stop = asyncio.ensure_future(
        rig.manager.stop_bot(BOT, suppress_notification=suppress)
    )
    tasks: list[asyncio.Future[Any]] = [stop]
    try:
        await asyncio.wait_for(SlowCancel.cancelling.wait(), timeout=WAIT)
        delete = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        tasks.append(delete)
        await _until(
            lambda: len(_sup(rig).state.waiters) == 2,
            "정지와 삭제의 대기",
            lambda: _sup(rig).state.waiters,
        )
        assert not stop.done()
        assert not delete.done()
        _release_held(rig)
        cleanup = await asyncio.wait_for(stop, timeout=WAIT)
        await asyncio.wait_for(delete, timeout=WAIT)
    finally:
        _release_held(rig)
        await asyncio.wait_for(_cancel_left(*tasks), timeout=WAIT)

    assert BOT not in rig.manager._bots
    assert cleanup is not None
    assert _notes(rig) == [_stop_message(BOT, cleanup)]


@pytest.mark.parametrize("path", ["stop_bot", "delete_bot"])
async def test_other_bot_stopped_inside_suppressed_stop_still_notifies(
    rig: Rig, path: str
) -> None:
    """억제된 정지 안에서 멈춘 다른 봇은 알린다(문맥 안의 명령은 기다리지 않는다)."""
    other = await rig.make_bot(OTHER)
    await _running(rig)
    await asyncio.wait_for(rig.manager.start_bot(OTHER), WAIT)
    nested: list[str] = []

    async def _stop_other(event: object) -> None:
        if not isinstance(event, BotStoppedEvent) or event.bot_id != BOT or nested:
            return
        nested.append(path)
        if path == "stop_bot":
            await rig.manager.stop_bot(OTHER)
        else:
            await rig.manager.delete_bot(OTHER)

    rig.bus.subscribe(BotStoppedEvent, _stop_other, priority=50)

    await asyncio.wait_for(rig.manager.stop_bot(BOT, suppress_notification=True), WAIT)
    await _until(lambda: _notes(rig) != [], "다른 봇의 「봇 중지」")
    await _until(
        lambda: other.status in (BotStatus.STOPPED, BotStatus.DELETED),
        "다른 봇의 멈춤",
        lambda: other.status,
    )
    if path == "delete_bot":
        await _until(lambda: OTHER not in rig.manager._bots, "다른 봇의 삭제의 끝")
    await asyncio.wait_for(_sup(rig).join(), WAIT)

    assert nested == [path]
    [note] = _notes(rig)
    assert note.startswith(f"봇 `{OTHER}` 중지 완료")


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


async def test_stop_reclaims_after_the_cancel(rig: Rig) -> None:
    """정지의 회수는 취소의 뒤다: 취소 때 닫힌 주문의 예약이 아직 있고 끝에 회수된다."""
    treasury = await _treasury(rig)
    assert await treasury.reserve_for_order(BOT, "ord-2", 50_000.0)
    _use_treasury(rig, treasury)
    await _running(rig)
    await rig.seed("ord-1")
    at_cancel: list[dict[str, float]] = []

    async def _snapshot(event: object) -> None:
        at_cancel.append(dict(treasury.get_reservations(BOT)))

    rig.bus.subscribe(OrderCancelEvent, _snapshot, priority=100)

    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)

    assert at_cancel == [{"ord-1": 100_000.0, "ord-2": 50_000.0}]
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


async def test_ipc_start_after_delete_finished_mid_call_is_not_found(
    rig: Rig,
) -> None:
    await rig.make_bot()
    svc = _ipc_svc(rig, on_account=lambda: rig.manager._bots.pop(BOT))
    request = BotStartRequest(bot_id=BOT)

    assert await _ipc_code(_handle_bot_start(svc, request, "cli")) == "BOT_NOT_FOUND"  # type: ignore[arg-type]


@pytest.mark.parametrize("handler", ["start", "stop"])
async def test_ipc_missing_bot_is_not_found(rig: Rig, handler: str) -> None:
    svc = _ipc_svc(rig)
    call = (
        _handle_bot_start(svc, BotStartRequest(bot_id="nope"), "cli")  # type: ignore[arg-type]
        if handler == "start"
        else _handle_bot_stop(svc, BotStopRequest(bot_id="nope"), "cli")  # type: ignore[arg-type]
    )

    assert await _ipc_code(call) == "BOT_NOT_FOUND"


# ── 주문의 취소 실패와 정리 단계의 실패 (#3713) ─────────────

SPLIT_CASES = [(1, 0), (0, 1), (1, 1), (0, 0)]


async def _split_running(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, orders: int, steps: int
) -> Any:
    """주문 하나를 둔 실행 중인 봇. 주문의 취소와 스탑 만료의 실패를 고른다."""

    async def broken_expire(bot_id: str, reason: str) -> list[Any]:
        raise RuntimeError("expire boom")

    bot = await _running(rig)
    await rig.seed("ord-1")
    if orders:
        rig.broker.result = False
    if steps:
        monkeypatch.setattr(rig.stops, "expire_for_bot", broken_expire)
    return bot


def _cancel_line(orders: int) -> str:
    return f"미체결 주문 취소: {1 - orders}건 (실패 {orders}건)"


def _split_lines(orders: int, steps: int) -> list[str]:
    lines = [_cancel_line(orders)]
    if steps:
        lines.append(f"정리 단계 실패: {steps}건")
    return [*lines, "스탑 주문 만료: 0건"]


@pytest.mark.parametrize(("orders", "steps"), SPLIT_CASES)
async def test_stop_splits_order_and_step_failures_in_alerts_and_ipc(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, orders: int, steps: int
) -> None:
    """#3713: 알림의 줄은 주문의 실패만, 단계의 실패는 다음 줄, IPC는 키를 더한다."""
    await _split_running(rig, monkeypatch, orders, steps)

    response = await asyncio.wait_for(
        _handle_bot_stop(_ipc_svc(rig), BotStopRequest(bot_id=BOT), "cli"),  # type: ignore[arg-type]
        WAIT,
    )

    assert response["cleanup"] == {
        "cancelled": 1 - orders,
        "failed": orders + steps,
        "lookup_failed": False,
        "incomplete": 0,
        "steps_failed": steps,
    }
    assert _notes(rig) == ["\n".join([HEADER, *_split_lines(orders, steps)])]
    alerts = [n.message for n in rig.events("cleanup_failed")]
    if not orders and not steps:
        assert alerts == []
        return
    line = f"{_cancel_line(orders)[:-1]}, 조회 실패 0건, 미완 0건)"
    step_line = [f"정리 단계 실패: {steps}건"] if steps else []
    assert alerts == ["\n".join([f"봇 `{BOT}`", line, *step_line])]


@pytest.mark.parametrize(("orders", "steps"), SPLIT_CASES)
async def test_stop_failed_key_keeps_the_sum_of_order_and_step_failures(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, orders: int, steps: int
) -> None:
    """#3713: IPC의 기존 키 ``failed``는 주문의 실패와 단계의 실패의 합 그대로다."""
    await _split_running(rig, monkeypatch, orders, steps)

    response = await asyncio.wait_for(
        _handle_bot_stop(_ipc_svc(rig), BotStopRequest(bot_id=BOT), "cli"),  # type: ignore[arg-type]
        WAIT,
    )

    cleanup = response["cleanup"]
    assert (cleanup["cancelled"], cleanup["failed"]) == (1 - orders, orders + steps)


@pytest.mark.parametrize(("orders", "steps"), SPLIT_CASES)
async def test_telegram_stop_reply_splits_order_and_step_failures(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, orders: int, steps: int
) -> None:
    """#3713: 텔레그램 /stop의 응답은 「봇 중지」 알림과 같은 줄을 적는다."""
    from ante.notification.telegram_receiver import TelegramCommandReceiver

    await _split_running(rig, monkeypatch, orders, steps)
    receiver = TelegramCommandReceiver(adapter=MagicMock(), bot_manager=rig.manager)

    reply = await asyncio.wait_for(receiver._cmd_stop([BOT]), WAIT)

    assert "\n\n" + "\n".join(_split_lines(orders, steps)) in reply
    assert _notes(rig) == []


SKIPPED_LINE = (
    "취소하지 않고 남긴 열린 주문: 1건 (다른 정리가 취소 중이거나 실행·삭제 중인 봇)"
)


def _skip_every_cancel(rig: Rig) -> None:
    """봇의 실행기가 모든 열린 주문을 다른 정리가 취소 중인 것으로 건너뛰게 한다."""
    import dataclasses

    async def skipping(record: Any, wait: bool, stale: Any) -> str:
        return "skipped"

    executor = rig.manager._executors[BOT]
    executor._ports = dataclasses.replace(executor._ports, cancel_order=skipping)


@pytest.mark.parametrize("steps", [0, 1])
async def test_stop_alert_body_with_a_skipped_order_counts_no_step_failure(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, steps: int
) -> None:
    """#3713: 건너뛴 주문은 단계의 실패로 세지 않고, 단계의 줄은 건너뜀의 줄 앞이다."""
    await _split_running(rig, monkeypatch, 0, steps)
    _skip_every_cancel(rig)

    cleanup = await asyncio.wait_for(rig.manager.stop_bot(BOT), WAIT)

    assert cleanup is not None
    assert (cleanup.skipped, cleanup.steps_failed, cleanup.failed) == (1, steps, steps)
    step_line = ["정리 단계 실패: 1건"] if steps else []
    assert _notes(rig) == [
        "\n".join(
            [
                HEADER,
                "미체결 주문 취소: 0건 (실패 0건)",
                *step_line,
                SKIPPED_LINE,
                "스탑 주문 만료: 0건",
            ]
        )
    ]


async def test_stop_alert_body_puts_the_step_line_before_the_lookup_line(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3713: 단계의 줄은 열린 주문 조회 실패의 줄보다 앞이다."""
    await _split_running(rig, monkeypatch, 0, 1)

    async def broken_lookup(account_id: str) -> list[Any]:
        raise RuntimeError("lookup boom")

    monkeypatch.setattr(rig.tracker, "get_open_orders", broken_lookup)

    cleanup = await asyncio.wait_for(rig.manager.stop_bot(BOT), WAIT)

    assert cleanup is not None
    assert (cleanup.lookup_failed, cleanup.steps_failed, cleanup.failed) == (
        True,
        1,
        1,
    )
    assert _notes(rig) == [
        "\n".join(
            [
                HEADER,
                "미체결 주문 취소: 0건 (실패 0건)",
                "정리 단계 실패: 1건",
                "열린 주문 조회 실패 — 직접 확인 필요",
                "스탑 주문 만료: 0건",
            ]
        )
    ]
