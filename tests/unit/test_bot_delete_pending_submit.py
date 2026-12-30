"""삭제는 그 봇의 제출 중인 주문이 있으면 예산을 환수하지 않고 멈춘다 (#3755).

실제 관리자, 규칙 엔진, 자금 관리, 게이트웨이, 추적기와 SQLite DB 위에서 보고 증권사와
계좌 조회만 가짜다. 환수로 가는 길마다 전용 칸을 두고, 끝의 전수는 실제 제출의 도우미와
실제 환수의 길의 차례를 모두 돌린다. 붙든 자리는 틀의 닫기가 실패 때도 놓는다.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from collections import Counter
from collections.abc import AsyncIterator, Awaitable
from pathlib import Path
from typing import Any

import pytest

from ante.bot.exceptions import BotStateConflict
from ante.bot.lifecycle import Desired, Reason, Stage
from ante.broker.exceptions import APIError
from ante.core import Database
from ante.eventbus.events import (
    ExternalSignalEvent,
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderSubmittedEvent,
)
from ante.strategy import Signal, StrategyMeta
from tests.unit._async_test_utils import until
from tests.unit.test_bot_delete_refund_stall import (
    BALANCE,
    BUDGET,
    CLEANUP,
    STALLED_LINE,
    StallRig,
)
from tests.unit.test_bot_gateway_refusal import (
    ORDER,
    QUICK,
    WAIT,
    FakeBroker,
    GateRig,
    Hold,
    SellOnFill,
)
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    OTHER,
    Calls,
    Failing,
    Idle,
    fill,
)

AGAIN = "다시 삭제하세요"
UNKNOWN_CODE = "order_outcome_unknown"
UNKNOWN_TITLE = "주문 접수 여부 미상"
DELETE_SAVE_TITLE = "봇 삭제 기록 실패 — 직접 확인 필요"
SIDES = ["buy", "sell"]


def _signal(side: str) -> Signal:
    if side == "sell":
        return Signal(symbol="005930", side="sell", quantity=1.0)
    return Signal(
        symbol="005930", side="buy", quantity=1.0, order_type="limit", price=1_000.0
    )


def _external() -> ExternalSignalEvent:
    return ExternalSignalEvent(
        account_id=ACCT, bot_id=BOT, signal_id="x", symbol="005930", action="sell"
    )


class BuyOnFill(Idle):
    async def on_fill(self, _fill: Any) -> list[Signal]:
        return [_signal("buy")]


class FailingBuy(BuyOnFill, Failing):
    """스텝은 실패하고 체결에는 매수로 답한다."""


class FailingSell(SellOnFill, Failing):
    """스텝은 실패하고 체결에는 매도로 답한다."""


class StepBuy(Idle):
    """첫 스텝에 시그널 하나를 낸다."""

    side = "buy"

    async def on_step(self, context: Any) -> list[Signal]:
        Calls.steps += 1
        if Calls.steps == 1:
            return [_signal(self.side)]
        return await super().on_step(context)


class StepSell(StepBuy):
    side = "sell"


class Relay(Idle):
    """스텝은 바로 끝나고 외부 시그널에 매도로 답한다."""

    meta = StrategyMeta(
        name="relay", version="1.0.0", description="t", accepts_external_signals=True
    )

    async def on_step(self, context: Any) -> list[Signal]:
        return []

    async def on_data(self, data: dict[str, Any]) -> list[Signal]:
        return [_signal("sell")]


class StuckOnUpdate(SellOnFill):
    """정한 주문 상태의 통보에서 돌아오지 않는다."""

    status = "submitted"
    told = Hold()

    async def on_order_update(self, update: dict[str, Any]) -> None:
        if update["status"] == self.status:
            await self.told.pass_by()


class StuckRelay(Relay, StuckOnUpdate):
    """외부 시그널에 답하고 제출의 통보에서 돌아오지 않는다."""


class StuckOnFailure(StuckOnUpdate):
    """제출의 실패의 통보에서 돌아오지 않는다."""

    status = "failed"


FOLLOW = {"buy": BuyOnFill, "sell": SellOnFill}
FAILING = {"buy": FailingBuy, "sell": FailingSell}
IN_STEP = {"buy": StepBuy, "sell": StepSell}


class SlowBroker(FakeBroker):
    """요청을 받아 적은 뒤 응답을 붙들 수 있고, 정한 예외로 답할 수 있다."""

    def __init__(self) -> None:
        super().__init__()
        self.placing = Hold()
        self.fails: Exception | None = None

    async def place_order(self, **kw: Any) -> str:
        made = await super().place_order(**kw)
        await self.placing.pass_by()
        if self.fails is not None:
            raise self.fails
        return made


class SubmitRig(GateRig, StallRig):
    """게이트웨이의 틀에 입구와 붙들 수 있는 증권사와 환수의 기록을 잇는다."""

    broker: SlowBroker

    def __init__(self, db: Database, tmp_path: Path) -> None:
        super().__init__(db, tmp_path)
        self.broker = SlowBroker()
        self.refunds: list[tuple[list[str], list[str]]] = []
        self.holds: list[Hold] = [self.broker.placing]
        self.open_orders = self.tracker.get_open_orders

    async def setup(self, **kwargs: Any) -> None:
        broker = self.broker
        await super().setup(**kwargs)
        self.broker = broker
        self.manager.set_pending_submits(self.gateway.pending_submits)
        self.bus.subscribe(OrderFilledEvent, self._record)
        release = self.treasury.release_budget

        async def seen(bot_id: str) -> float:
            self.refunds.append((self.pending(bot_id), await self.left(bot_id)))
            return await release(bot_id)

        self.treasury.release_budget = seen  # type: ignore[method-assign]
        self.wire()

    def pending(self, bot_id: str = BOT) -> list[str]:
        return list(self.gateway.pending_submits(bot_id))

    async def left(self, bot_id: str = BOT) -> list[str]:
        records = await self.open_orders(ACCT)
        return [r.order_id for r in records if r.bot_id == bot_id]

    async def in_flight(self, work: Awaitable[Any]) -> None:
        """그 일이 낸 주문을 증권사의 응답 앞에서 붙든다."""
        self.broker.placing.close()
        self.spawn(work)
        await until(lambda: self.broker.placing.seen, seconds=WAIT)

    async def answer(self) -> None:
        """증권사가 답하고 그 주문의 일이 모두 끝난다."""
        self.broker.placing.open()
        await self.drain()

    async def refused_delete(self) -> None:
        with pytest.raises(BotStateConflict, match=AGAIN):
            await self.delete()

    async def desired(self) -> tuple[str, str]:
        row = await self.db.fetch_one(
            "SELECT desired, reason FROM bot_desired WHERE bot_id = ?", (BOT,)
        )
        assert row is not None
        return row["desired"], row["reason"]

    def assert_stalled(self) -> None:
        """환수가 불리지 않은 채 멈췄고 예산과 봇이 남았다."""
        assert self.refunds == []
        assert self.sup().state.stage is Stage.DELETE_STALLED
        assert self.manager.get_bot(BOT) is not None
        budget = self.treasury.get_budget(BOT)
        assert budget is not None and budget.allocated == pytest.approx(BUDGET)
        assert self.treasury.unallocated == pytest.approx(BALANCE - BUDGET)
        assert STALLED_LINE in self.notes(CLEANUP)[-1].message

    async def assert_deleted(self) -> None:
        """환수까지 끝났고 환수가 불린 자리마다 제출 중이거나 열린 주문이 없었다."""
        assert self.manager.get_bot(BOT) is None
        assert self.treasury.get_budget(BOT) is None
        spent = sum(e.quantity * e.price for e in self.of(OrderFilledEvent))
        assert self.treasury.unallocated == pytest.approx(BALANCE - spent, abs=0.01)
        assert self.refunds != []
        assert all(seen == ([], []) for seen in self.refunds)
        assert self.pending() == [] and await self.left() == []

    async def close(self) -> None:
        for hold in self.holds:
            hold.open()
        await super().close()


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = Calls.stops = Calls.steps = 0


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[SubmitRig]:
    db = Database(str(tmp_path / "submit.db"))
    await db.connect()
    made = SubmitRig(db, tmp_path)
    try:
        await made.setup()
        yield made
    finally:
        await made.close()


async def _finishes(rig: SubmitRig) -> None:
    """응답 뒤의 다시 삭제가 그 주문을 취소하고 끝낸다."""
    await rig.answer()
    assert rig.pending() == []
    assert len(await rig.left()) == 1
    rig.assert_stalled()
    await rig.delete()
    await rig.assert_deleted()
    assert rig.broker.cancelled[-1] == "bk-1"
    assert rig.of(OrderFailedEvent) == []


# ── 환수로 가는 길마다의 칸 ──


@pytest.mark.parametrize("side", SIDES)
async def test_path_resting(rig: SubmitRig, side: str) -> None:
    await rig.rested(FOLLOW[side])
    await rig.in_flight(rig.bus.publish(fill()))
    assert len(rig.treasury.get_reservations(BOT)) == int(side == "buy")
    await rig.refused_delete()
    rig.assert_stalled()
    await _finishes(rig)


@pytest.mark.parametrize("side", SIDES)
async def test_path_running(rig: SubmitRig, side: str) -> None:
    await rig.running(FOLLOW[side])
    await rig.in_flight(rig.bus.publish(fill()))
    held = rig.treasury.get_reservations(BOT)
    assert len(held) == int(side == "buy")
    await rig.refused_delete()
    rig.assert_stalled()
    assert rig.treasury.get_reservations(BOT) == held
    await _finishes(rig)


@pytest.mark.parametrize("side", SIDES)
async def test_path_stopping(rig: SubmitRig, side: str) -> None:
    await rig.running(FOLLOW[side])
    await rig.seed(ORDER)
    await rig.in_flight(rig.bus.publish(fill()))
    await rig.held_in_cancel(rig.manager.stop_bot(BOT), Stage.STOPPING)
    deleting = asyncio.ensure_future(rig.delete())
    try:
        await until(lambda: len(rig.sup().state.waiters) == 2, seconds=WAIT)
        assert rig.sup().state.stage is Stage.STOPPING
        rig.broker.cancelling.open()
        with pytest.raises(BotStateConflict, match=AGAIN):
            await deleting
    finally:
        rig.broker.cancelling.open()
        await asyncio.gather(deleting, return_exceptions=True)
    rig.assert_stalled()
    await _finishes(rig)


@pytest.mark.parametrize("side", SIDES)
async def test_path_restart_wait(rig: SubmitRig, side: str) -> None:
    await rig.create(FAILING[side])
    await rig.treasury.allocate(BOT, BUDGET)
    await asyncio.wait_for(rig.manager.start_bot(BOT), QUICK)
    await until(lambda: rig.sup().state.stage is Stage.RESTART_WAIT, seconds=WAIT)
    await rig.in_flight(rig.bus.publish(fill()))
    await rig.refused_delete()
    rig.assert_stalled()
    await _finishes(rig)


@pytest.mark.parametrize("side", SIDES)
async def test_path_delete_again(rig: SubmitRig, side: str) -> None:
    await rig.rested(FOLLOW[side])
    await rig.in_flight(rig.bus.publish(fill()))
    await rig.refused_delete()
    await rig.refused_delete()
    rig.assert_stalled()
    assert len(rig.notes(CLEANUP)) == 2
    await _finishes(rig)


async def test_path_external_signal(rig: SubmitRig) -> None:
    await rig.running(Relay)
    await rig.in_flight(rig.bus.publish(_external()))
    await rig.refused_delete()
    rig.assert_stalled()
    await _finishes(rig)


async def test_the_ipc_and_the_approval_answer_the_state_conflict(
    rig: SubmitRig,
) -> None:
    await rig.rested(SellOnFill)
    await rig.in_flight(rig.bus.publish(fill()))
    reply = await rig.send("bot.remove", bot_id=BOT)
    assert rig.code(reply) == "BOT_STATE_CONFLICT"
    assert AGAIN in reply["error"]["message"]
    with pytest.raises(BotStateConflict, match=AGAIN):
        await rig.exec("bot_delete", bot_id=BOT)
    rig.assert_stalled()
    await rig.answer()
    assert (await rig.send("bot.remove", bot_id=BOT))["status"] == "ok"
    await rig.assert_deleted()


async def test_the_order_id_is_in_the_log_only(
    rig: SubmitRig, caplog: pytest.LogCaptureFixture
) -> None:
    await rig.rested()
    await rig.in_flight(rig.ask())
    (order_id,) = rig.pending()
    with pytest.raises(BotStateConflict) as caught:
        await rig.delete()
    causes = [str(r.exc_info[1]) for r in caplog.records if r.exc_info]
    assert any(order_id in cause for cause in causes)
    assert order_id not in str(caught.value)
    assert order_id not in rig.notes(CLEANUP)[0].message


async def test_the_submit_of_another_bot_does_not_stall(rig: SubmitRig) -> None:
    await rig.rested()
    await rig.create(bot_id=OTHER)
    await rig.in_flight(rig.ask(OTHER))
    await rig.delete()
    await rig.assert_deleted()
    assert len(rig.pending(OTHER)) == 1


async def test_without_a_tracker_the_submit_still_stalls(rig: SubmitRig) -> None:
    rig.manager._order_tracker = None
    await rig.rested()
    await rig.in_flight(rig.ask())
    await rig.refused_delete()
    rig.assert_stalled()


async def test_a_reader_wired_after_the_registration_is_used(rig: SubmitRig) -> None:
    rig.manager.set_pending_submits(lambda _bot_id: ())
    await rig.rested()
    rig.manager.set_pending_submits(rig.gateway.pending_submits)
    await rig.in_flight(rig.ask())
    await rig.refused_delete()
    rig.assert_stalled()


# ── 장부를 막지 않는 것 ──


async def test_a_stale_reservation_does_not_stall(rig: SubmitRig) -> None:
    await rig.rested()
    assert await rig.treasury.reserve_for_order(BOT, "stale", 1_000.0)
    await rig.delete()
    await rig.assert_deleted()
    assert rig.notes(CLEANUP) == []


@pytest.mark.parametrize("side", SIDES)
async def test_a_submit_ended_by_the_stop_as_unknown_does_not_stall(
    rig: SubmitRig, side: str
) -> None:
    await rig.create(IN_STEP[side])
    await rig.treasury.allocate(BOT, BUDGET)
    rig.broker.placing.close()
    await rig.start()
    await until(lambda: rig.broker.placing.seen, seconds=WAIT)
    await rig.delete()
    (failed,) = rig.of(OrderFailedEvent)
    assert (failed.error_code, failed.side) == (UNKNOWN_CODE, side)
    assert len(rig.notes(UNKNOWN_TITLE)) == 1
    assert len(rig.broker.placed) == 1 and rig.broker.cancelled == []
    await rig.assert_deleted()


# ── 장부의 항목 ──


@pytest.mark.parametrize("end", ["accepted", "refused", "error", "cancelled"])
async def test_the_ledger_is_empty_after_each_end(rig: SubmitRig, end: str) -> None:
    await rig.rested()
    await rig.in_flight(rig.ask(side="buy"))
    (order_id,) = rig.pending()
    assert list(rig.treasury.get_reservations(BOT)) == [order_id]
    (task,) = rig.tasks
    if end == "refused":
        rig.broker.fails = APIError("거절", error_code="refused")
    elif end == "error":
        rig.broker.fails = RuntimeError("결함")
    if end == "cancelled":
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, QUICK)
        rig.tasks.clear()
    else:
        await rig.answer()
    assert rig.pending() == []
    assert await rig.left() == ([order_id] if end == "accepted" else [])
    assert len(rig.of(OrderFailedEvent)) == int(end != "accepted")
    await rig.delete()
    await rig.assert_deleted()


@pytest.mark.parametrize("cancelled", [False, True])
async def test_the_entry_stays_until_the_order_is_tracked(
    rig: SubmitRig, cancelled: bool
) -> None:
    await rig.rested()
    recording = Hold()
    rig.holds.append(recording)
    recording.close()
    original = rig.tracker.open_submitted

    async def slow(event: OrderSubmittedEvent) -> None:
        await recording.pass_by()
        await original(event)

    rig.tracker.open_submitted = slow  # type: ignore[method-assign]
    rig.spawn(rig.ask())
    await until(lambda: recording.seen == 1, seconds=WAIT)
    (order_id,) = rig.pending()
    assert await rig.left() == []
    (task,) = rig.tasks
    if cancelled:
        task.cancel()
        await until(lambda: recording.seen == 2, seconds=WAIT)
        assert rig.pending() == [order_id]
    await rig.refused_delete()
    rig.assert_stalled()
    recording.open()
    await asyncio.wait({task}, timeout=QUICK)
    assert task.cancelled() is cancelled
    rig.tasks.clear()
    assert rig.pending() == [] and await rig.left() == [order_id]
    await rig.delete()
    await rig.assert_deleted()


@pytest.mark.parametrize("refused", [False, True], ids=["failed", "refused"])
async def test_the_entry_covers_the_failure_but_not_a_refusal(
    rig: SubmitRig, refused: bool
) -> None:
    await rig.rested()
    failing = Hold()
    rig.holds.append(failing)
    failing.close()
    rig.bus.subscribe(OrderFailedEvent, lambda _event: failing.pass_by(), priority=100)
    rig.broker.fails = RuntimeError("결함")
    if refused:
        await rig.in_flight(rig.ask())
        await rig.refused_delete()
        rig.spawn(rig.ask())
        await until(lambda: failing.seen, seconds=WAIT)
        assert len(rig.broker.placed) == 1
        assert len(rig.pending()) == 1
        return
    rig.spawn(rig.ask())
    await until(lambda: failing.seen, seconds=WAIT)
    assert len(rig.pending()) == 1
    await rig.refused_delete()
    failing.open()
    await rig.drain()
    assert rig.pending() == []
    await rig.delete()
    await rig.assert_deleted()


def _sell(order_id: str) -> OrderApprovedEvent:
    """규칙과 자금을 거치지 않고 만든 매도의 승인."""
    return OrderApprovedEvent(
        account_id=ACCT,
        bot_id=BOT,
        strategy_id="s",
        order_id=order_id,
        symbol="005930",
        side="sell",
        quantity=1.0,
        order_type="market",
    )


async def test_an_approval_alone_has_an_entry_with_its_order_id(
    rig: SubmitRig,
) -> None:
    await rig.rested()
    await rig.in_flight(rig.gateway._on_order_approved(_sell("alone")))
    assert rig.pending() == ["alone"]
    await rig.refused_delete()
    rig.assert_stalled()
    await rig.answer()
    assert rig.pending() == []
    await rig.delete()
    await rig.assert_deleted()


async def test_an_approval_alone_that_fails_leaves_no_entry(rig: SubmitRig) -> None:
    await rig.rested()
    rig.broker.fails = RuntimeError("결함")
    await rig.gateway._on_order_approved(_sell("alone"))
    assert [f.error_message for f in rig.of(OrderFailedEvent)] == ["결함"]
    assert rig.pending() == []
    await rig.delete()
    await rig.assert_deleted()


async def test_two_submits_of_one_order_id_have_two_entries(rig: SubmitRig) -> None:
    await rig.rested()
    first, second = Hold(), Hold()
    rig.holds.extend((first, second))
    first.close()
    second.close()
    calls = [first, second]

    async def place_order(**_kw: Any) -> str:
        await calls.pop(0).pass_by()
        return "bk"

    rig.broker.place_order = place_order  # type: ignore[method-assign]
    event = _sell("same")
    rig.spawn(rig.gateway._on_order_approved(event))
    await until(lambda: first.seen, seconds=WAIT)
    rig.spawn(rig.gateway._on_order_approved(dataclasses.replace(event)))
    await until(lambda: second.seen, seconds=WAIT)
    assert rig.pending() == ["same", "same"]
    first.open()
    await asyncio.wait_for(rig.tasks[0], QUICK)
    assert rig.pending() == ["same"]
    await rig.refused_delete()
    second.open()
    await rig.drain()
    assert rig.pending() == []


@pytest.fixture
def told(rig: SubmitRig) -> Hold:
    """전략의 통보를 붙드는 자리. 틀의 닫기가 놓는다."""
    hold = StuckOnUpdate.told = Hold()
    hold.close()
    rig.holds.append(hold)
    return hold


@pytest.mark.parametrize("path", ["follow_up", "external"])
async def test_a_strategy_stuck_on_the_submit_notice_can_be_deleted(
    rig: SubmitRig, told: Hold, path: str
) -> None:
    if path == "follow_up":
        await rig.rested(StuckOnUpdate)
        rig.spawn(rig.bus.publish(fill()))
    else:
        await rig.running(StuckRelay)
        rig.spawn(rig.bus.publish(_external()))
    await until(lambda: told.seen, seconds=WAIT)
    bot = rig.manager._bots[BOT]
    assert len(await rig.left()) == 1
    await rig.delete()
    await rig.assert_deleted()
    assert rig.broker.cancelled == ["bk-1"]
    assert not rig.tasks[0].done() if path == "external" else bot._fill_line._works


async def test_a_strategy_stuck_on_the_failure_notice_can_be_deleted(
    rig: SubmitRig, told: Hold
) -> None:
    await rig.rested(StuckOnFailure)
    rig.broker.fails = RuntimeError("결함")
    rig.spawn(rig.bus.publish(fill()))
    await until(lambda: told.seen, seconds=WAIT)
    bot = rig.manager._bots[BOT]
    await rig.delete()
    await rig.assert_deleted()
    assert rig.broker.cancelled == []
    assert bot._fill_line._works


async def test_a_notice_from_another_publisher_leaves_the_entry(
    rig: SubmitRig,
) -> None:
    await rig.rested()
    await rig.in_flight(rig.ask())
    (order_id,) = rig.pending()
    values = {"account_id": ACCT, "bot_id": BOT, "order_id": order_id, "side": "sell"}
    await rig.bus.publish(OrderFailedEvent(**values))
    await rig.bus.publish(OrderSubmittedEvent(**values))
    assert rig.pending() == [order_id]
    await rig.refused_delete()
    rig.assert_stalled()


async def test_the_reservation_is_freed_before_the_entry_ends(rig: SubmitRig) -> None:
    await rig.rested()
    freeing = Hold()
    rig.holds.append(freeing)
    freeing.close()
    rig.bus.subscribe(OrderFailedEvent, lambda _event: freeing.pass_by(), priority=2)
    rig.broker.fails = APIError("거절", error_code="refused")
    rig.spawn(rig.ask(side="buy"))
    await until(lambda: freeing.seen, seconds=WAIT)
    assert rig.treasury.get_reservations(BOT) == {}
    assert len(rig.pending()) == 1
    freeing.open()
    await rig.drain()
    assert rig.pending() == []


# ── 다시 삭제의 저장 ──


@pytest.mark.parametrize("fails", [1, 2])
async def test_delete_again_saves_the_intent_again(rig: SubmitRig, fails: int) -> None:
    await rig.rested()
    await rig.seed(ORDER)
    rig.broker.accepts = False
    store, asked = rig.manager._desired, []
    save = store.save

    async def broken(bot_id: str, desired: Desired, reason: Reason, **kw: Any) -> None:
        asked.append((desired, reason))
        if len(asked) <= fails:
            raise RuntimeError("저장 실패")
        await save(bot_id, desired, reason, **kw)

    store.save = broken  # type: ignore[method-assign]
    await rig.refused_delete()
    assert await rig.desired() == ("stop", "command")
    assert len(rig.notes(DELETE_SAVE_TITLE)) == 1
    await rig.refused_delete()
    assert asked == [(Desired.DELETE, Reason.COMMAND)] * 2
    assert len(rig.notes(DELETE_SAVE_TITLE)) == fails
    assert (await rig.desired())[0] == ("delete" if fails == 1 else "stop")
    rig.assert_stalled()


# ── 불변식의 전수 ──


class Turns:
    """두 일(제출과 삭제)을 정한 자리마다 세우고 한 번에 하나만 다음 자리까지 보낸다."""

    def __init__(self) -> None:
        self.at: dict[str, asyncio.Event] = {}
        self.tasks: dict[str, asyncio.Future[Any]] = {}
        self.places: Counter[str] = Counter()
        self.free = True

    async def park(self, side: str, place: str) -> None:
        if self.free:
            return
        self.places[f"{side}.{place}"] += 1
        gate = self.at[side] = asyncio.Event()
        await gate.wait()

    def waiting(self) -> list[str]:
        return [s for s in ("submit", "delete") if s in self.at]

    async def go(self, side: str) -> None:
        self.at.pop(side).set()
        await self.settled(side)

    async def settled(self, side: str) -> None:
        await until(lambda: side in self.at or self.tasks[side].done(), seconds=WAIT)

    def release(self) -> None:
        self.free = True
        for gate in self.at.values():
            gate.set()
        self.at.clear()

    def submitting(self) -> bool:
        return asyncio.current_task() is self.tasks.get("submit")


class EveryOrder:
    """실제 제출과 실제 삭제에 세울 자리를 넣고 한 차례를 돌린다."""

    def __init__(self, rig: SubmitRig, side: str) -> None:
        self.rig, self.side, self.turns = rig, side, Turns()
        self.bots = 0
        self.ends: Counter[str] = Counter()
        turns, tracker, broker = self.turns, rig.tracker, rig.broker
        record, read = tracker.open_submitted, tracker.get_open_orders
        connect, place = rig._broker, broker.place_order
        release = rig.treasury.release_budget

        async def slow_connect(account_id: str) -> Any:
            if turns.submitting():
                await turns.park("submit", "gate")
            return await connect(account_id)

        async def slow_place(**kw: Any) -> str:
            made = await place(**kw)
            await turns.park("submit", "response")
            return made

        async def slow_record(event: OrderSubmittedEvent) -> None:
            await turns.park("submit", "record")
            await record(event)
            await turns.park("submit", "recorded")

        async def slow_read(account_id: str) -> Any:
            await turns.park("delete", "read")
            found = await read(account_id)
            await turns.park("delete", "found")
            return found

        async def slow_release(bot_id: str) -> float:
            await turns.park("delete", "refund")
            return await release(bot_id)

        service: Any = rig.gateway._account_service
        service.get_broker = slow_connect
        broker.place_order = slow_place  # type: ignore[method-assign]
        tracker.open_submitted = slow_record  # type: ignore[method-assign]
        tracker.get_open_orders = slow_read  # type: ignore[method-assign]
        rig.treasury.release_budget = slow_release  # type: ignore[method-assign]
        rig.bus.subscribe(
            OrderSubmittedEvent,
            lambda _event: turns.park("submit", "tail"),
            priority=-1,
        )

    async def run(self, prefix: tuple[str, ...]) -> list[tuple[str, list[str]]]:
        """차례의 앞을 따르고 뒤는 앞의 일부터 보낸다. (고른 것, 고를 수 있던 것)."""
        rig, turns = self.rig, self.turns
        self.bots += 1
        bot_id = f"bot-{self.bots}"
        await rig.create(bot_id=bot_id)
        await rig.treasury.allocate(bot_id, 10_000.0)
        self._park_refund(rig.manager._executors[bot_id])
        placed, cancelled = len(rig.broker.placed), len(rig.broker.cancelled)
        rig.refunds.clear()
        turns.free = False
        turns.tasks["submit"] = asyncio.ensure_future(rig.ask(bot_id, self.side))
        turns.tasks["delete"] = asyncio.ensure_future(self._delete(bot_id))
        try:
            for side in turns.tasks:
                await turns.settled(side)
            trace: list[tuple[str, list[str]]] = []
            while options := turns.waiting():
                at = len(trace)
                chosen = prefix[at] if at < len(prefix) else options[0]
                assert chosen in options, "같은 앞이 다른 자리에 닿았다"
                trace.append((chosen, options))
                await turns.go(chosen)
        finally:
            turns.release()
            ended = await asyncio.wait_for(
                asyncio.gather(*turns.tasks.values(), return_exceptions=True), WAIT
            )
        order = " ".join(side for side, _ in trace)
        assert ended[0] is None, order
        sent = len(rig.broker.placed) - placed
        if ended[1] is None:
            self.ends["deleted" if sent else "deleted, refused"] += 1
        else:
            assert isinstance(ended[1], BotStateConflict), order
            assert rig.refunds == [] and sent == 1, order
            self.ends["stalled"] += 1
            await asyncio.wait_for(rig.manager.delete_bot(bot_id), QUICK)
        live = sent - (len(rig.broker.cancelled) - cancelled)
        records = [r for r in await rig.open_orders(ACCT) if r.bot_id == bot_id]
        assert (live, records) == (0, []), f"환수된 봇의 주문이 남았다: {order}"
        assert all(seen == ([], []) for seen in rig.refunds), order
        assert rig.manager.get_bot(bot_id) is None
        assert rig.treasury.get_budget(bot_id) is None
        assert rig.treasury.unallocated == pytest.approx(BALANCE), order
        return trace

    def _park_refund(self, executor: Any) -> None:
        """장부를 읽기 바로 앞에 세울 자리를 둔다."""
        refund = executor._refund

        async def slow() -> None:
            await self.turns.park("delete", "ledger")
            await refund()

        executor._refund = slow

    async def _delete(self, bot_id: str) -> None:
        await self.turns.park("delete", "start")
        await self.rig.manager.delete_bot(bot_id)

    async def all(self) -> int:
        """갈라지는 자리마다 다른 쪽도 돌린다. 돌린 차례의 수를 낸다."""
        left: list[tuple[str, ...]] = [()]
        ran = 0
        while left:
            prefix = left.pop()
            trace = await self.run(prefix)
            ran += 1
            for at in range(len(prefix), len(trace)):
                chosen, options = trace[at]
                before = tuple(side for side, _ in trace[:at])
                left += [(*before, o) for o in options if o != chosen]
        return ran


@pytest.mark.parametrize("side", SIDES)
async def test_no_order_of_a_refunded_bot_opens_in_any_order(
    rig: SubmitRig, side: str
) -> None:
    logging.getLogger("ante").setLevel(logging.CRITICAL)
    try:
        every = EveryOrder(rig, side)
        ran = await every.all()
    finally:
        logging.getLogger("ante").setLevel(logging.NOTSET)
    assert every.ends == {"deleted": 62, "deleted, refused": 7, "stalled": 58}
    assert ran == 127
    assert set(every.turns.places) == {
        *(f"submit.{p}" for p in ("gate", "response", "record", "recorded", "tail")),
        *(f"delete.{p}" for p in ("start", "read", "found", "ledger", "refund")),
    }
