"""멈춘 봇의 주문이 취소하기로 한 것인지의 정의와 정지의 때 (#3957).

정의는 수명주기의 전수 탐색이 닿는 상태 전부에서 따로 적은 표와 견준다. 회차와 알림과
재기동의 조립은 ``test_leftover_orders_live.py`` 에 있다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ante.bot.desired_store import DesiredRow, StopMark, last_order, stamp
from ante.bot.lifecycle import (
    DELETE_PLAN,
    STOP_PLAN,
    DeleteStep,
    Desired,
    Effect,
    Leftover,
    Lifecycle,
    Policy,
    Reason,
    Saved,
    SaveDesired,
    Stage,
    StopStep,
    leftover_scope,
    restore,
    step,
    unlisted,
)
from ante.core import Database
from ante.trade.order_tracker import OrderTracker
from tests.unit._bot_lifecycle_helpers import BOOT_SAVED, alphabet, normalize

T = datetime(2026, 12, 29, 1, 2, 3, 400_000, tzinfo=UTC)
ASKED = {
    Reason.COMMAND,
    Reason.APPROVAL,
    Reason.TELEGRAM,
    Reason.RULE_ENGINE,
    Reason.RESTART_EXHAUSTED,
    Reason.ACCOUNT_SUSPENDED,
}


def expected(state: Lifecycle) -> Leftover:
    """계획의 표를 그대로 옮긴 답."""
    if state.stage is Stage.DELETE_STALLED:
        return Leftover.ALL
    if state.stage is not Stage.IDLE:
        return Leftover.NONE
    if state.account_suspended:
        return Leftover.ALL
    if state.never_ran or state.desired is not Desired.STOP:
        return Leftover.NONE
    return Leftover.BEFORE_STOP if state.reason in ASKED else Leftover.NONE


def _marks_a_new_cleanup(
    before: Lifecycle, after: Lifecycle, effects: tuple[Effect, ...]
) -> bool:
    """정리에 새로 드는 걸음은 정지나 삭제의 의도를 저장한다(종료의 정지만 아니다)."""
    if before.stage in _CLEANING or after.stage not in _CLEANING:
        return True
    saved = [e for e in effects if isinstance(e, SaveDesired)]
    return after.shutting_down or [e.desired is not Desired.RUN for e in saved] == [
        True
    ]


_CLEANING = (Stage.STOPPING, Stage.DELETING)


def reachable(policy: Policy) -> list[Lifecycle]:
    """기동의 출발점에서 모든 사건으로 닿는 상태(전수 탐색과 같은 출발점과 사건).

    정리 중에는 실행의 번호가 바뀌지 않고, 정리에 새로 들 때마다 의도가 저장되는지도
    본다. 정지의 목록을 실행의 번호로 가르는 것이 이 둘에 기댄다.
    """
    seen = dict.fromkeys(normalize(restore(saved)[0]) for saved in BOOT_SAVED)
    queue = list(seen)
    while queue:
        state = queue.pop()
        for event in alphabet(state):
            raw, effects = step(state, event, policy)
            assert _marks_a_new_cleanup(state, raw, effects), (state, event)
            if raw.stage in _CLEANING:
                assert raw.run == state.run
            after = normalize(raw)
            if after not in seen:
                seen[after] = None
                queue.append(after)
    return list(seen)


def test_the_definition_answers_every_reachable_state() -> None:
    states = reachable(Policy(1, auto_restart=True))
    wrong = [s for s in states if leftover_scope(s) is not expected(s)]
    assert wrong == []
    answers = {leftover_scope(s) for s in states}
    assert answers == set(Leftover)
    owed = [s for s in states if leftover_scope(s) is not Leftover.NONE]
    assert {s.stage for s in owed} == {Stage.IDLE, Stage.DELETE_STALLED}
    assert DeleteStep.CANCEL_ORDERS in DELETE_PLAN
    for state in owed:
        if leftover_scope(state) is Leftover.BEFORE_STOP:
            assert (
                StopStep.CANCEL_ORDERS in STOP_PLAN[state.reason]
                or state.reason is Reason.ACCOUNT_SUSPENDED
            )
    waited = [
        s
        for s in states
        if s.stage is Stage.IDLE and s.desired is Desired.RUN and s.shutting_down
    ]
    assert waited
    assert {leftover_scope(s) for s in waited if not s.account_suspended} == {
        Leftover.NONE
    }
    ended = [s for s in states if s.shutting_down and s.stage is Stage.IDLE]
    assert any(s.desired is Desired.STOP for s in ended)
    assert {leftover_scope(s, closed=True) for s in states} == {Leftover.ALL}


@pytest.mark.parametrize("suspended", [False, True])
@pytest.mark.parametrize("never_ran", [False, True])
@pytest.mark.parametrize("reason", list(Reason))
@pytest.mark.parametrize("desired", list(Desired))
def test_an_unlisted_bot_is_read_from_its_saved_row(
    desired: Desired, reason: Reason, never_ran: bool, suspended: bool
) -> None:
    state = unlisted(Saved(desired, reason, never_ran), account_suspended=suspended)
    if desired is Desired.DELETE or suspended:
        answer = Leftover.ALL
    elif desired is Desired.STOP and not never_ran and reason in ASKED:
        answer = Leftover.BEFORE_STOP
    else:
        answer = Leftover.NONE
    assert leftover_scope(state) is answer


@pytest.mark.parametrize("at", [T, T.replace(microsecond=0)])
@pytest.mark.parametrize("last", ["", "ord-1", "a|b"])
def test_the_last_order_is_read_back_to_the_letter(at: datetime, last: str) -> None:
    text = stamp(at, last)
    assert text.startswith(at.isoformat())
    assert last_order(row(text)) == last


@pytest.mark.parametrize(
    "text", ["", " ", "어제", "2026-12-29 01:02:03", "2026-12-29T01:02:03+00:00"]
)
def test_a_row_without_a_last_order_is_unknown(text: str) -> None:
    assert last_order(row(text)) == ""
    assert last_order(None) == ""


def row(text: str) -> DesiredRow:
    return DesiredRow("b", Desired.STOP, Reason.COMMAND, True, text)


def test_marks_are_told_apart_by_the_stop_and_not_by_the_orders() -> None:
    assert StopMark("t1", frozenset({"o"})) == StopMark("t1")
    assert StopMark("t1") != StopMark("t2")


@pytest.fixture
async def tracker(tmp_path: Path) -> AsyncIterator[OrderTracker]:
    db = Database(str(tmp_path / "orders.db"))
    await db.connect()
    try:
        made = OrderTracker(db)
        await made.initialize()
        yield made
    finally:
        await db.close()


async def _placed(tracker: OrderTracker, order_id: str, bot_id: str = "b") -> None:
    await tracker.open(
        order_id=order_id,
        account_id="acc",
        bot_id=bot_id,
        strategy_id="s",
        broker_order_id=f"bk-{order_id}",
        symbol="005930",
        side="buy",
        order_type="limit",
        ordered_qty=1.0,
        submitted_date="20261229",
        submitted_at="1999-01-01",
    )


async def test_the_written_order_decides_and_not_the_clock(
    tracker: OrderTracker,
) -> None:
    """적힌 차례로만 가르고, 뒤에 적힌 그 봇의 주문이 있거나 모르면 없다."""
    assert tracker.last_order_id == ""
    for order_id in ("z", "y"):
        await _placed(tracker, order_id)
    await tracker.mark_terminal("z", "cancelled")
    assert tracker.last_order_id == "y"
    assert await tracker.open_through("acc", "b", "y") == {"y"}
    assert await tracker.open_through("acc", "b", "") == frozenset()
    assert await tracker.open_through("acc", "b", "?") == frozenset()
    await _placed(tracker, "other", bot_id="c")
    assert await tracker.open_through("acc", "b", "y") == {"y"}
    await _placed(tracker, "a")
    await tracker.mark_terminal("a", "filled")
    assert await tracker.open_through("acc", "b", "y") == frozenset()
    assert await tracker.open_through("acc", "b", "a") == {"y"}
    await _placed(tracker, "y")
    assert tracker.last_order_id == "a"

    fresh = OrderTracker(tracker._db)
    await fresh.initialize()
    assert fresh.last_order_id == "a"


async def test_a_record_that_returns_late_does_not_turn_the_last_order_back(
    tracker: OrderTracker,
) -> None:
    """먼저 적힌 주문의 기록이 나중에 돌아와도 마지막 주문은 뒤로 가지 않는다."""
    tracker._last = (1_000, "written-after")
    await _placed(tracker, "written-before")
    assert tracker.last_order_id == "written-after"
