"""멈춘 봇의 주문이 취소하기로 한 것인지의 정의와 정지의 때 (#3957).

정의는 수명주기의 전수 탐색이 닿는 상태 전부에서 따로 적은 표와 견준다. 회차와 알림과
재기동의 조립은 ``test_leftover_orders_live.py`` 에 있다.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from ante.bot.desired_store import DesiredRow, StopMark, mark_of, stamp, stamped
from ante.bot.lifecycle import (
    DELETE_PLAN,
    STOP_PLAN,
    DeleteStep,
    Desired,
    Leftover,
    Lifecycle,
    Policy,
    Reason,
    Saved,
    Stage,
    StopStep,
    leftover_scope,
    restore,
    step,
    unlisted,
)
from ante.trade.order_tracker import OrderTrackerRecord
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


def record(at: str | None, order_id: str = "o") -> OrderTrackerRecord:
    row: dict[str, Any] = dict.fromkeys(
        ("strategy_id", "broker_order_id", "symbol", "side"), "x"
    )
    row |= {"order_id": order_id, "account_id": "acc", "bot_id": "b"}
    row |= {"status": "open", "submitted_at": at, "submitted_date": "20261229"}
    return OrderTrackerRecord.from_row(row)


def reachable(policy: Policy) -> list[Lifecycle]:
    """기동의 출발점에서 모든 사건으로 닿는 상태(전수 탐색과 같은 출발점과 사건)."""
    seen = dict.fromkeys(normalize(restore(saved)[0]) for saved in BOOT_SAVED)
    queue = list(seen)
    while queue:
        state = queue.pop()
        for event in alphabet(state):
            after = normalize(step(state, event, policy)[0])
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
def test_a_moment_is_read_back_to_the_letter(at: datetime) -> None:
    assert stamped(stamp(at)) == at
    assert stamp(stamped(stamp(at))) == stamp(at)


@pytest.mark.parametrize(
    "text",
    [
        "",
        " ",
        "어제",
        "2026-12-29 01:02:03",
        "2026-12-29T01:02:03+00:00",
        "2026-12-29T01:02:03.400000",
        None,
        3,
    ],
)
def test_a_moment_of_another_shape_is_unknown(text: Any) -> None:
    assert stamped(text) is None
    row = DesiredRow("b", Desired.STOP, Reason.COMMAND, True, text)
    assert mark_of(row) == StopMark(None, restored=True)
    assert not mark_of(row).covers(record(stamp(T)))


@pytest.mark.parametrize(
    ("at", "covered"),
    [
        (stamp(T - timedelta(microseconds=1)), True),
        ((T - timedelta(seconds=1)).isoformat(), True),
        (stamp((T - timedelta(1)).astimezone(timezone(timedelta(hours=9)))), True),
        (stamp(T), False),
        (stamp(T + timedelta(microseconds=1)), False),
        (None, False),
        ("", False),
        ("2026-12-28T01:02:03", False),
    ],
)
def test_only_an_order_known_to_be_earlier_is_covered(
    at: str | None, covered: bool
) -> None:
    mark = StopMark(T)
    assert mark.covers(record(at)) is covered
    assert replace(mark, in_flight=frozenset({"o"})).covers(record(at))
