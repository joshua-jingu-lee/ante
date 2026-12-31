"""증권사 제출 도중에 끊긴 주문을 접수 여부 미상으로 알린다 (#2598).

실제 ``EventBus``·``OrderTracker``·``Treasury``·``APIGateway``(임시 DB) 위에서
증권사만 가짜로 두고, 끊기는 지점별로 실패 이벤트·알림·예약을 고정한다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.bot import BotStatus
from ante.broker.exceptions import APIError
from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.core import Database, clock
from ante.core import time as core_time
from ante.eventbus import EventBus, EventHistoryStore
from ante.eventbus.events import (
    NotificationEvent,
    OrderCancelEvent,
    OrderFailedEvent,
    OrderRequestEvent,
    OrderSubmittedEvent,
    OrderValidatedEvent,
)
from ante.gateway import APIGateway, RateLimitConfig
from ante.main import _subscribe_order_tracker
from ante.notification.base import NotificationAdapter, NotificationLevel
from ante.notification.service import NotificationService
from ante.strategy import Strategy, StrategyMeta
from ante.strategy.base import Signal
from ante.trade.order_tracker import OrderTracker
from ante.treasury import Treasury
from tests.conftest import ManualClock
from tests.unit._async_test_utils import until
from tests.unit._readiness_gate_helpers import make_account, ready_registry
from tests.unit.test_bot_stop_cancels_orders import ACCT, BOT, Rig
from tests.unit.test_treasury import _gate_ready_registry

TITLE = "주문 접수 여부 미상"
CANCEL_REASON = "증권사 주문 제출 도중에 처리가 취소되었습니다(봇 정지·서버 종료 등)"
NOT_SENT_REASON = "증권사로 보내기 전에 처리가 취소되었습니다(봇 정지·서버 종료 등)"
BUDGET = 1_000_000.0
PRICE = 50_000.0
QTY = 10.0


class HoldingBroker:
    """``place_order`` 에서 응답을 붙잡는 가짜 증권사."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.cancels: list[str] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def prepare_order(self, *_: Any) -> bool:
        return False

    async def place_order(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        self.entered.set()
        await self.release.wait()
        return "BRK-1"

    async def cancel_order(self, broker_order_id: str) -> bool:
        self.cancels.append(broker_order_id)
        return True


class HeldLimiter:
    """게이트웨이의 한도 대기에서 끝나지 않는 가짜 한도기."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()

    async def acquire(self) -> None:
        self.entered.set()
        await asyncio.Event().wait()


def _account_service(broker: HoldingBroker) -> MagicMock:
    svc = MagicMock()
    svc.get = AsyncMock(return_value=make_account(ACCT))
    svc.get_broker = AsyncMock(return_value=broker)
    return svc


class Collector:
    def __init__(self, bus: EventBus) -> None:
        self.failed: list[OrderFailedEvent] = []
        self.notes: list[NotificationEvent] = []
        bus.subscribe(OrderFailedEvent, self._failed, priority=100)
        bus.subscribe(NotificationEvent, self._note, priority=100)

    async def _failed(self, event: object) -> None:
        assert isinstance(event, OrderFailedEvent)
        self.failed.append(event)

    async def _note(self, event: object) -> None:
        assert isinstance(event, NotificationEvent)
        if event.title == TITLE:
            self.notes.append(event)


class Chain:
    """검증 통과 이후의 주문 사슬: 자금 예약 → 게이트웨이 제출 → 추적 기록."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.bus = EventBus()
        self.broker = HoldingBroker()
        self.tracker = OrderTracker(db=db)
        self.seen = Collector(self.bus)
        self.submitted: list[OrderSubmittedEvent] = []
        self.late: list[OrderSubmittedEvent] = []
        self.bus.use(self._capture)
        self.bus.subscribe(OrderSubmittedEvent, self._late, priority=0)

    def _capture(self, event: object) -> None:
        if isinstance(event, OrderSubmittedEvent):
            self.submitted.append(event)

    async def _late(self, event: object) -> None:
        assert isinstance(event, OrderSubmittedEvent)
        self.late.append(event)

    async def setup(self, *, with_tracker: bool = True) -> None:
        await self.tracker.initialize()
        _subscribe_order_tracker(self.bus, self.tracker)
        self.treasury = Treasury(
            db=self.db,
            eventbus=self.bus,
            account_id=ACCT,
            runtime_readiness=_gate_ready_registry(ACCT),
            order_tracker=self.tracker,
        )
        await self.treasury.initialize()
        await self.treasury.set_account_balance(10_000_000.0)
        await self.treasury.allocate(BOT, BUDGET)
        self.gateway = APIGateway(
            account_service=_account_service(self.broker),
            eventbus=self.bus,
            rate_config=RateLimitConfig(max_requests=100, window_seconds=60),
            order_tracker=self.tracker if with_tracker else None,
            runtime_readiness=ready_registry(ACCT),
        )
        self.gateway.start()

    def validated(self, order_id: str = "ord-1") -> OrderValidatedEvent:
        return OrderValidatedEvent(
            account_id=ACCT,
            order_id=order_id,
            bot_id=BOT,
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=QTY,
            price=PRICE,
            order_type="limit",
        )

    def budget(self) -> tuple[float, float]:
        b = self.treasury.get_budget(BOT)
        assert b is not None
        return b.available, b.reserved

    async def stopped(self) -> None:
        await self.treasury.reclaim_bot_reservations(BOT)


async def _until(flag: asyncio.Event) -> None:
    await asyncio.wait_for(flag.wait(), timeout=5.0)


async def _one_waiter(lock: asyncio.Lock) -> None:
    """쓰기 잠금의 대기자가 생길 때까지 기한을 두고 기다린 뒤 정확히 하나인지 본다."""
    await until(lambda: lock._waiters, "쓰기 잠금의 대기자", seconds=5.0)
    assert len(lock._waiters or ()) == 1


async def _cancelled(task: asyncio.Task[Any]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5.0)
    assert task.cancelled()


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(str(tmp_path / "submit_cancel.db"))
    await database.connect()
    yield database
    await asyncio.wait_for(database.close(), timeout=5.0)


@pytest.fixture
async def chain(db: Database):
    c = Chain(db)
    await c.setup()
    yield c
    c.broker.release.set()


# ── 제출 도중의 취소 ─────────────────────────


async def test_cancel_during_submit_reports_unknown_once(chain: Chain) -> None:
    task = asyncio.create_task(chain.bus.publish(chain.validated()))
    await _until(chain.broker.entered)
    assert chain.budget()[1] > 0

    await _cancelled(task)

    assert len(chain.broker.calls) == 1
    assert len(chain.seen.failed) == 1
    failed = chain.seen.failed[0]
    assert failed.error_code == "order_outcome_unknown"
    assert failed.error_message == CANCEL_REASON
    assert (failed.order_id, failed.bot_id, failed.account_id) == ("ord-1", BOT, ACCT)
    assert (failed.symbol, failed.side, failed.quantity) == ("005930", "buy", QTY)
    assert (failed.price, failed.order_type, failed.exchange) == (
        PRICE,
        "limit",
        "KRX",
    )
    assert len(chain.seen.notes) == 1
    note = chain.seen.notes[0]
    assert (note.level, note.category) == ("error", "trade")
    assert note.message.splitlines()[-1] == f"사유: `{CANCEL_REASON}`"
    assert "매수 `005930` 10주" in note.message
    assert await chain.tracker.get("ord-1") is None
    held = chain.budget()
    assert held[1] > 0 and sum(held) == BUDGET

    await chain.stopped()

    assert chain.budget() == held
    assert list(chain.treasury.get_reservations(BOT)) == ["ord-1"]


async def test_cancel_before_submit_call_ends_as_a_plain_failure(db: Database) -> None:
    c = Chain(db)
    await c.setup()
    limiter = HeldLimiter()
    c.gateway._rate_limiters[ACCT] = limiter  # type: ignore[assignment]
    task = asyncio.create_task(c.bus.publish(c.validated()))
    await _until(limiter.entered)
    assert c.budget()[1] > 0

    await _cancelled(task)

    assert c.broker.calls == []
    [failed] = c.seen.failed
    assert (failed.order_id, failed.error_code) == ("ord-1", "")
    assert failed.error_message == NOT_SENT_REASON
    assert c.seen.notes == []
    assert c.budget() == (BUDGET, 0.0)

    await c.stopped()

    assert c.budget() == (BUDGET, 0.0)


# ── 증권사 응답을 받은 뒤의 취소 (#3406) ─────────────────────────


def _row_values(record: Any) -> tuple[Any, ...]:
    return (
        record.order_id,
        record.account_id,
        record.bot_id,
        record.strategy_id,
        record.broker_order_id,
        record.symbol,
        record.side,
        record.order_type,
        record.ordered_qty,
        record.order_price,
        record.exchange,
        record.submitted_date,
        record.status,
        record.recorded_filled_qty,
    )


async def _tracker_rows(db: Database) -> int:
    row = await db.fetch_one("SELECT COUNT(*) AS n FROM order_tracker")
    assert row is not None
    return int(row["n"])


def _spy_open_submitted(tracker: OrderTracker) -> list[OrderSubmittedEvent]:
    seen: list[OrderSubmittedEvent] = []
    original = tracker.open_submitted

    async def _spy(event: OrderSubmittedEvent) -> None:
        seen.append(event)
        await original(event)

    tracker.open_submitted = _spy  # type: ignore[method-assign]
    return seen


@pytest.fixture
async def normal_row(tmp_path: Path) -> tuple[Any, ...]:
    """끊김 없는 정상 경로가 남기는 추적 기록의 값."""
    database = Database(str(tmp_path / "normal.db"))
    await database.connect()
    try:
        c = Chain(database)
        await c.setup()
        c.broker.release.set()
        await c.bus.publish(c.validated())
        record = await c.tracker.get("ord-1")
        assert record is not None
        assert record.submitted_at == c.submitted[0].timestamp.isoformat()
        return _row_values(record)
    finally:
        await asyncio.wait_for(database.close(), timeout=5.0)


class Cut:
    """제출 이벤트의 처리 안의 한 지점에서 멈춰 세우는 장치."""

    def __init__(self, chain: Chain, point: str) -> None:
        self.chain = chain
        self.point = point
        self.reached = asyncio.Event()
        self.lock = chain.db._write_lock
        self.holds_lock = point in ("history", "tracker")

    async def install(self) -> None:
        c = self.chain
        if self.point == "history":
            store = EventHistoryStore(db=c.db)
            await store.initialize()

            async def _record(event: object) -> None:
                if isinstance(event, OrderSubmittedEvent):
                    self.reached.set()
                await store.record(event)  # type: ignore[arg-type]

            c.bus.use(_record)
        elif self.point == "tracker":
            original = c.tracker.open

            async def _open(**kwargs: Any) -> None:
                self.reached.set()
                await original(**kwargs)

            c.tracker.open = _open  # type: ignore[method-assign]
        else:
            priority = {"before-tracker": 10, "after-tracker": 1}[self.point]

            async def _block(event: object) -> None:
                self.reached.set()
                await asyncio.Event().wait()

            c.bus.subscribe(OrderSubmittedEvent, _block, priority=priority)

    async def run_and_cut(self) -> asyncio.Task[Any]:
        c = self.chain
        task = asyncio.create_task(c.bus.publish(c.validated()))
        await _until(c.broker.entered)
        if self.holds_lock:
            await self.lock.acquire()
        c.broker.release.set()
        await _until(self.reached)
        if self.holds_lock:
            await _one_waiter(self.lock)
        task.cancel()
        if self.holds_lock:
            self.lock.release()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
        assert task.cancelled()
        return task


CUT_POINTS = ["history", "tracker", "before-tracker", "after-tracker"]


@pytest.mark.parametrize("point", CUT_POINTS)
async def test_cancel_after_response_keeps_tracked_order(
    chain: Chain, normal_row: tuple[Any, ...], point: str
) -> None:
    """응답을 받은 뒤 어느 지점에서 끊겨도 추적 기록이 한 행 남고 취소는 올라간다."""
    calls = _spy_open_submitted(chain.tracker)
    cut = Cut(chain, point)
    await cut.install()

    await cut.run_and_cut()

    assert len(chain.broker.calls) == 1
    assert chain.seen.failed == []
    assert chain.seen.notes == []
    assert chain.late == []
    assert len(chain.submitted) == 1
    event = chain.submitted[0]
    assert all(call is event for call in calls)
    subscriber_ran = point in ("tracker", "after-tracker")
    assert len(calls) == (2 if subscriber_ran else 1)
    assert await _tracker_rows(chain.db) == 1
    record = await chain.tracker.get("ord-1")
    assert record is not None
    assert _row_values(record) == normal_row
    assert record.submitted_at == event.timestamp.isoformat()
    assert [
        r.order_id for r in chain.tracker.get_open_orders_for_bot_sync(ACCT, BOT)
    ] == ["ord-1"]
    reserved = chain.budget()[1]
    assert reserved > 0

    await chain.stopped()

    assert chain.budget()[1] == reserved
    await chain.bus.publish(
        OrderCancelEvent(
            account_id=ACCT,
            order_id="ord-1",
            bot_id=BOT,
            strategy_id="s1",
            reason="bot_stopped",
        )
    )

    assert chain.broker.cancels == ["BRK-1"]
    assert chain.budget() == (BUDGET, 0.0)
    assert chain.treasury.get_reservations(BOT) == {}
    record = await chain.tracker.get("ord-1")
    assert record is not None and record.status == "cancelled"


async def test_subscriber_records_through_open_submitted(chain: Chain) -> None:
    """정상 경로의 추적 기록은 발행된 이벤트 객체로 공개 메서드를 한 번 부른다."""
    calls = _spy_open_submitted(chain.tracker)
    chain.broker.release.set()

    await chain.bus.publish(chain.validated())

    assert len(chain.submitted) == 1
    assert len(calls) == 1 and calls[0] is chain.submitted[0]
    assert len(chain.late) == 1
    assert await _tracker_rows(chain.db) == 1


@pytest.mark.parametrize("change", ["partial-fill", "terminal"])
async def test_recording_again_keeps_changed_row(chain: Chain, change: str) -> None:
    """끊긴 사이에 바뀐 추적 기록은 다시 부른 기록이 되돌리지 않는다."""
    cut = Cut(chain, "after-tracker")
    await cut.install()
    task = asyncio.create_task(chain.bus.publish(chain.validated()))
    await _until(chain.broker.entered)
    chain.broker.release.set()
    await _until(cut.reached)
    if change == "partial-fill":
        async with chain.db.transaction():
            await chain.tracker.record_fill("ord-1", 4.0, PRICE)
    else:
        await chain.tracker.mark_terminal("ord-1", "cancelled")
    before = await chain.tracker.get("ord-1")
    assert before is not None

    await _cancelled(task)

    after = await chain.tracker.get("ord-1")
    assert after is not None
    assert (after.status, after.recorded_filled_qty, after.avg_fill_price) == (
        before.status,
        before.recorded_filled_qty,
        before.avg_fill_price,
    )
    assert await _tracker_rows(chain.db) == 1
    open_ids = [
        r.order_id for r in chain.tracker.get_open_orders_for_bot_sync(ACCT, BOT)
    ]
    assert open_ids == ([] if change == "terminal" else ["ord-1"])


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_cancel_after_response_without_tracker(db: Database, side: str) -> None:
    """추적기를 받지 않은 게이트웨이는 매수를 내지 않고, 매도는 취소만 올린다."""
    c = Chain(db)
    await c.setup(with_tracker=False)
    event = dataclasses.replace(c.validated(), side=side)
    if side == "buy":
        await c.bus.publish(event)
        assert c.broker.calls == []
        assert [f.error_code for f in c.seen.failed] == ["submission_not_recorded"]
        assert c.budget() == (BUDGET, 0.0)
        return
    calls = _spy_open_submitted(c.tracker)
    cut = Cut(c, "before-tracker")
    await cut.install()
    c.validated = lambda: event  # type: ignore[method-assign, misc, assignment]

    await cut.run_and_cut()

    assert calls == []
    assert await c.tracker.get("ord-1") is None
    assert c.seen.failed == []
    assert c.seen.notes == []


async def test_second_cancel_while_recording_still_cancels(chain: Chain) -> None:
    """기록 도중에 한 번 더 취소되어도 처리는 취소로 끝나고 실패 이벤트가 없다."""
    lock = chain.db._write_lock
    recording = asyncio.Event()
    original = chain.tracker.open_submitted

    async def _open_submitted(event: OrderSubmittedEvent) -> None:
        recording.set()
        await original(event)

    chain.tracker.open_submitted = _open_submitted  # type: ignore[method-assign]
    cut = Cut(chain, "before-tracker")
    await cut.install()
    task = asyncio.create_task(chain.bus.publish(chain.validated()))
    await _until(chain.broker.entered)
    await lock.acquire()
    chain.broker.release.set()
    await _until(cut.reached)
    task.cancel()
    await _until(recording)
    await _one_waiter(lock)
    task.cancel()
    lock.release()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5.0)

    assert task.cancelled()
    assert chain.seen.failed == []
    assert chain.seen.notes == []
    record = await chain.tracker.get("ord-1")
    assert record is not None and record.broker_order_id == "BRK-1"


async def test_recording_error_still_reraises_cancel(
    chain: Chain, caplog: pytest.LogCaptureFixture
) -> None:
    """추적 기록이 오류로 끝나도 원래의 취소가 올라간다."""

    async def _broken(event: OrderSubmittedEvent) -> None:
        raise sqlite3.OperationalError("database is locked")

    cut = Cut(chain, "before-tracker")
    await cut.install()
    chain.tracker.open_submitted = _broken  # type: ignore[method-assign]

    with caplog.at_level(logging.ERROR, logger="ante.gateway.gateway"):
        await cut.run_and_cut()

    assert chain.seen.failed == []
    assert chain.seen.notes == []
    assert any(
        "ord-1" in r.getMessage() and r.levelno >= logging.ERROR for r in caplog.records
    )


async def test_second_cancel_while_reporting_still_cancels(chain: Chain) -> None:
    reporting = asyncio.Event()

    async def _slow(event: object) -> None:
        reporting.set()
        await asyncio.Event().wait()

    chain.bus.subscribe(OrderFailedEvent, _slow, priority=200)
    task = asyncio.create_task(chain.bus.publish(chain.validated()))
    await _until(chain.broker.entered)
    task.cancel()
    await _until(reporting)

    await _cancelled(task)

    assert chain.seen.failed == []
    assert chain.seen.notes == []

    await chain.stopped()

    assert chain.budget()[1] > 0


# ── 시간 초과 때의 실패와 알림 ─────────────────────────


async def test_timeout_failure_and_note_text(chain: Chain) -> None:
    reason = "주문 접수 여부 미상 — 다시 보내지 않음: TimeoutError"

    async def _timeout(**kwargs: Any) -> str:
        raise APIError(reason, status_code=0, error_code="order_outcome_unknown")

    chain.broker.place_order = _timeout  # type: ignore[method-assign]

    await chain.bus.publish(chain.validated())

    assert len(chain.seen.failed) == 1
    failed = chain.seen.failed[0]
    assert (failed.error_code, failed.error_message) == (
        "order_outcome_unknown",
        reason,
    )
    assert len(chain.seen.notes) == 1
    note = chain.seen.notes[0]
    assert (note.level, note.category, note.title) == ("error", "trade", TITLE)
    assert note.message == (
        f"계좌 `{ACCT}` · 봇 `{BOT}` · 주문 `ord-1`\n"
        "매수 `005930` 10주\n"
        "증권사 응답으로 접수 여부를 확인하지 못해 다시 보내지 않았습니다. "
        "증권사의 미체결·당일 주문 내역에서 접수 여부를 확인하세요.\n"
        "이 주문의 예약은 끝이 정해질 때까지 묶입니다.\n"
        f"사유: `{reason}`"
    )
    assert chain.budget()[1] > 0


# ── 실제 봇의 정지·서버 종료 ─────────────────────────


class BuyOnce(Strategy):
    meta = StrategyMeta(name="buy-once", version="1.0.0", description="test")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.sent = False

    async def on_step(self, context):
        if self.sent:
            return []
        self.sent = True
        return [
            Signal(
                symbol="005930",
                side="buy",
                quantity=QTY,
                order_type="limit",
                price=PRICE,
            )
        ]


class FakeAdapter(NotificationAdapter):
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


class BotChain:
    """봇 관리자·봇까지 붙인 사슬. 규칙 검증은 그대로 통과시키는 대역이다."""

    def __init__(self, db: Database, tmp_path: Path) -> None:
        self.rig = Rig(db, tmp_path)
        self.broker = HoldingBroker()

    async def setup(self) -> None:
        r = self.rig
        await r.setup()
        r.gateway._account_service = _account_service(self.broker)
        r.gateway._runtime_readiness = ready_registry(ACCT)
        self.seen = Collector(r.bus)
        self.treasury = Treasury(
            db=r.db,
            eventbus=r.bus,
            account_id=ACCT,
            runtime_readiness=_gate_ready_registry(ACCT),
            order_tracker=r.tracker,
        )
        await self.treasury.initialize()
        await self.treasury.set_account_balance(10_000_000.0)
        await self.treasury.allocate(BOT, BUDGET)
        r.bus.subscribe(OrderRequestEvent, self._validate, priority=50)

    async def _validate(self, event: object) -> None:
        assert isinstance(event, OrderRequestEvent)
        await self.rig.bus.publish(
            OrderValidatedEvent(
                account_id=event.account_id,
                order_id=str(event.event_id),
                bot_id=event.bot_id,
                strategy_id=event.strategy_id,
                symbol=event.symbol,
                side=event.side,
                quantity=event.quantity,
                price=event.price,
                order_type=event.order_type,
            )
        )

    async def running(self) -> Any:
        bot = await self.rig.make_bot(strategy_cls=BuyOnce)
        await self.rig.manager.start_bot(BOT)
        await _until(self.broker.entered)
        return bot

    def budget(self) -> tuple[float, float]:
        b = self.treasury.get_budget(BOT)
        assert b is not None
        return b.available, b.reserved


@pytest.fixture
async def bot_chain(db: Database, tmp_path: Path):
    c = BotChain(db, tmp_path)
    await c.setup()
    yield c
    c.broker.release.set()
    try:
        await asyncio.wait_for(c.rig.manager.stop_all(), timeout=5.0)
    except TimeoutError:
        pass


async def test_bot_stop_during_submit_reports_and_finishes(bot_chain: BotChain) -> None:
    bot = await bot_chain.running()
    assert bot_chain.budget()[1] > 0
    task = bot._run.task

    await asyncio.wait_for(bot_chain.rig.manager.stop_bot(BOT), timeout=5.0)

    assert bot.status == BotStatus.STOPPED
    assert task is not None and task.cancelled()
    assert len(bot_chain.broker.calls) == 1
    assert len(bot_chain.seen.failed) == 1
    assert bot_chain.seen.failed[0].error_code == "order_outcome_unknown"
    assert bot_chain.seen.failed[0].error_message == CANCEL_REASON
    assert len(bot_chain.seen.notes) == 1
    assert bot_chain.budget()[1] > 0
    assert len(bot_chain.treasury.get_reservations(BOT)) == 1


async def test_shutdown_during_submit_sends_directly(bot_chain: BotChain) -> None:
    adapter = FakeAdapter()
    service = NotificationService(adapter=adapter, eventbus=bot_chain.rig.bus)
    service.subscribe()
    bot = await bot_chain.running()
    task = bot._run.task

    await asyncio.wait_for(service.stop(), timeout=5.0)
    await asyncio.wait_for(bot_chain.rig.manager.stop_all(), timeout=5.0)

    assert task is not None and task.cancelled()
    sent = [body for title, body in adapter.rich if title == TITLE]
    assert len(sent) == 1
    assert sent[0].splitlines()[-1] == f"사유: `{CANCEL_REASON}`"
    assert len(bot_chain.seen.failed) == 1
    assert bot_chain.budget()[1] > 0


async def test_bot_stop_after_response_cancels_tracked_order(
    bot_chain: BotChain,
) -> None:
    """응답을 받은 뒤 정지된 주문은 정지의 정리가 찾아 증권사에 취소를 요청한다."""
    held = asyncio.Event()

    async def _block(event: object) -> None:
        held.set()
        await asyncio.Event().wait()

    bot_chain.rig.bus.subscribe(OrderSubmittedEvent, _block, priority=10)
    bot = await bot_chain.running()
    bot_chain.broker.release.set()
    await _until(held)
    task = bot._run.task

    cleanup = await asyncio.wait_for(bot_chain.rig.manager.stop_bot(BOT), timeout=5.0)

    assert bot.status == BotStatus.STOPPED
    assert task is not None and task.cancelled()
    assert len(bot_chain.broker.calls) == 1
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed) == (1, 0)
    assert bot_chain.broker.cancels == ["BRK-1"]
    assert bot_chain.seen.failed == []
    assert bot_chain.seen.notes == []
    assert bot_chain.budget() == (BUDGET, 0.0)
    assert bot_chain.treasury.get_reservations(BOT) == {}
    orders = await bot_chain.rig.tracker.get_open_orders(ACCT)
    assert orders == []


@pytest.mark.parametrize(
    ("zone", "day"), [("Asia/Seoul", "20260115"), ("America/New_York", "20260114")]
)
async def test_the_submitted_date_is_the_day_the_scheduler_asks_for(
    tmp_path: Path, zone: str, day: str
) -> None:
    """추적기가 적은 제출일과 스케줄러가 증권사에 물은 오늘이 같다."""
    broker = MagicMock(is_paper=False, history_proofs=None)
    broker.get_order_history = AsyncMock(return_value=[])
    db = Database(str(tmp_path / "day.db"))
    await db.connect()
    try:
        tracker = OrderTracker(db, day_zone=lambda _: core_time.account_zone(zone))
        await tracker.initialize()
        with clock.use_clock(ManualClock(datetime(2026, 1, 14, 15, 1, tzinfo=UTC))):
            await tracker.open_submitted(
                OrderSubmittedEvent(
                    account_id=ACCT, order_id="o-1", bot_id=BOT, broker_order_id="1"
                )
            )
            await FillReconcileScheduler(
                broker=broker,
                order_tracker=tracker,
                fill_applier=AsyncMock(),
                account_id=ACCT,
            ).catch_up_once()
        record = await tracker.get("o-1")
        assert record is not None and record.submitted_date == day
        broker.get_order_history.assert_awaited_once_with(from_date=day, to_date=day)
    finally:
        await db.close()
