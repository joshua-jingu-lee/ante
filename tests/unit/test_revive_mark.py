"""정지의 표지가 선 봇의 주문은 그 표지에 ID가 있을 때만 되살린다 (#3945 W3).

칸과 걷는 법은 ``_halt_mark_table.py`` 의 것이고, 추적에 뒤에 적는 것은 폴의 되살리기다.
표지에 없는 주문의 칸은 되살리기가 없는 소스로 뜬 표의 「추적되지 않음」과 견준다.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ante.bot.desired_store import DesiredStore
from ante.bot.lifecycle import Desired, Reason
from ante.core.database import Database
from tests.unit import _halt_mark_table as marks
from tests.unit._halt_mark_table import (
    CELLS,
    EARLY,
    ENDED,
    LATE,
    NEVER,
    NEW,
    OTHERS,
    REBOOT,
    SUBJECT,
    UNKNOWN,
    UNSAVED,
    UNSAVED_UNKNOWN,
    UNSENT,
    UNTRACKED,
    Cell,
    Parked,
    ask,
    named,
    submitted,
    table,
)
from tests.unit._leftover_rig import relisted, rounds
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    Desk,
    Hands,
    desk,
    hands,
    signal,
    within,
)
from tests.unit.test_halt_mark import before, expected

__all__ = ["desk", "hands"]

UNWRITTEN = "제출을 적기 앞"
REVIVED = [c for c in CELLS if c[1] == UNTRACKED and c[2] != NEVER]
"추적에 실패한 주문을 뒤의 폴이 보는 칸."


async def look(desk: Desk) -> None:
    """폴의 앞에서 모르는 주문을 보는 일. 증권사에 묻지 않는다."""
    asked = desk.exchange.queries
    await within(desk.poller._unanswered.look())
    assert desk.exchange.queries == asked


@pytest.fixture
def polled(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """추적에 뒤에 적는 자리에서 폴이 본다. 되살린 주문의 ID를 준다."""
    revived: list[str] = []

    async def adopt(desk: Desk, order_id: str, _: str) -> None:
        await look(desk)
        if await desk.tracker.get(order_id) is not None:
            revived.append(order_id)

    @contextlib.contextmanager
    def parking(desk: Desk, parked: Parked) -> Iterator[None]:
        """저장하지 못한 다시 실행의 주문도 번호를 받고 추적에 실패한 것으로 한다."""
        if (parked.at, parked.end) == (ENDED, UNKNOWN):
            parked.end = UNTRACKED
        with real(desk, parked):
            yield

    real = marks.parking
    monkeypatch.setattr(marks, "parking", parking)
    monkeypatch.setattr(marks, "adopt", adopt)
    return revived


async def test_no_other_left_order_is_dropped_by_a_revival(
    tmp_path: Path, polled: list[str]
) -> None:
    """표지에 있는 주문은 되살려 다시 취소하고, 없는 주문은 고치기 전 그대로다.

    그때 추적에 주문이 없었고 적은 ID도 없으면 다시 취소할 것이 없는 표지라 되살린다.
    """
    old = before()
    unmarked = 0
    for i, cell in enumerate(REVIVED):
        when, end, _, others, path = cell
        polled.clear()
        (tmp_path / str(i)).mkdir()
        [seen] = (await table(tmp_path / str(i), [cell])).values()
        assert NEW not in seen, named(cell)
        saved_run = path not in (REBOOT, UNSAVED, UNSAVED_UNKNOWN, marks.STAY)
        if when != UNSENT or saved_run or not others:
            assert len(polled) == 1 + (when == UNSENT and path == UNSAVED_UNKNOWN)
            assert set(seen) == expected(cell), named(cell)
            continue
        unmarked += 1
        assert polled == [], named(cell)
        if path != UNSAVED_UNKNOWN:
            assert set(seen) == old[named((when, end, NEVER, others, path))], cell
        else:
            assert set(seen) == set(OTHERS[:others]), cell
    assert unmarked == 14


@contextlib.contextmanager
def _before_the_record(desk: Desk, hands: Hands) -> Iterator[Parked]:
    """제출을 적기 앞에서 붙들고, 놓을 때 시계가 간다. 추적에는 실패한다."""
    gateway: Any = desk.gateway
    real, parked = gateway._record_submission, Parked(UNWRITTEN, UNTRACKED)

    async def record(event: Any) -> bool:
        await parked.wait(UNWRITTEN)
        hands.clock.advance(1.0)
        return bool(await real(event))

    gateway._record_submission = record
    try:
        with marks.parking(desk, parked):
            yield parked
    finally:
        gateway._record_submission = real


@pytest.mark.parametrize("late", [EARLY, LATE])
@pytest.mark.parametrize("others", [1, 2])
async def test_a_submit_that_was_not_yet_written_keeps_the_others(
    hands: Hands, others: int, late: str
) -> None:
    """정지의 뒤에 적히고 보내진 매도는 되살리지 않는다. 다시 띄우기를 두 번 한다."""
    desk = await hands.boot()
    left = await desk.give(*[signal("limit", "sell")] * others)
    exchange: Any = desk.exchange
    accept, exchange._cancel = exchange._cancel, lambda _: marks.NO
    with _before_the_record(desk, hands) as parked:
        sending, order_id = await ask(desk)
        try:
            await within(parked.entered.wait())
            await desk.stop()
        finally:
            parked.go.set()
        await within(sending)
    if late == EARLY:
        await look(desk)
    again = await relisted(hands)
    await look(again)
    again = await relisted(hands)
    assert [o.order_id for o in again.tracker.submissions.unknown(ACCOUNT)] == [
        order_id
    ]
    exchange._cancel = accept
    await rounds(again, hands, 2)
    assert [await again.status(o) for o in left] == ["cancelled"] * others
    assert await again.tracker.get(order_id) is None


async def test_the_order_of_a_running_bot_is_revived(desk: Desk) -> None:
    order_id = await _untracked(desk)
    await look(desk)
    assert await desk.status(order_id) == "open"
    assert desk.tracker.submissions.unseen(order_id)


async def _untracked(desk: Desk) -> str:
    with marks.parking(desk, Parked(ENDED, UNTRACKED)):
        sending, order_id = await ask(desk)
        await within(sending)
    return order_id


@pytest.mark.parametrize(
    ("text", "may"),
    [
        ("2026-12-29T01:02:03+00:00|", True),
        ("2026-12-29 01:02:03", True),
        ("2026-12-29T01:02:03+00:00|last", False),
        ("2026-12-29T01:02:03+00:00,other|last", False),
        ("2026-12-29T01:02:03+00:00,other|", False),
        ("2026-12-29T01:02:03+00:00,mine|last", True),
        ("2026-12-29T01:02:03+00:00,mine,other|", True),
    ],
)
async def test_the_mark_decides_which_orders_may_be_revived(
    desk: Desk, text: str, may: bool
) -> None:
    """마지막 주문도 ID도 없는 표지는 다시 취소할 것이 없어 막지 않는다."""
    store = DesiredStore(desk.db)
    await store.save(BOT, Desired.STOP, Reason.COMMAND, ran=True, at=text)
    assert await store.may_revive(BOT, "mine") is may
    assert await store.may_revive("없는 봇", "mine")


async def test_a_saved_deletion_refuses_a_revival(desk: Desk) -> None:
    order_id = await _untracked(desk)
    store = DesiredStore(desk.db)
    text = "2026-12-29T01:02:03+00:00"
    await store.save(BOT, Desired.DELETE, Reason.COMMAND, ran=True, at=text)
    await look(desk)
    assert await desk.tracker.get(order_id) is None


async def test_the_stop_reads_nothing_for_a_revived_order(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """되살린 주문이 있어도 표지는 메모리에서 난다."""
    order_id = await _untracked(desk)
    await look(desk)
    executor = desk.manager._executors[BOT]  # type: ignore[union-attr]
    asked, reads = desk.exchange.queries, []

    async def read(*given: Any, **_: Any) -> Any:
        reads.append(given)

    for name in ("fetch_all", "fetch_one"):
        monkeypatch.setattr(Database, name, read)
    assert executor._orders_now().sent == {order_id}
    assert (reads, desk.exchange.queries) == ([], asked)


async def test_the_unmarked_order_ends_like_before(hands: Hands) -> None:
    """되살리지 않은 주문은 이어서 알리고, 그 날이 지난 뒤의 폴이 끝낸다."""
    desk = await hands.boot()
    await desk.give(signal("limit", "sell"))
    order_id = await submitted(desk, UNSENT, UNTRACKED)
    for _ in range(2):
        hands.clock.advance(6 * 3600.0)
        desk.forget()
        await desk.poll()
        assert desk.titles() == ["주문 접수 여부 미상"]
    hands.clock.advance(24 * 3600.0)
    await desk.poll()
    [row] = desk.tracker.submissions.left(ACCOUNT)
    assert (row.order_id, row.absent_at is not None) == (order_id, True)
    assert await desk.tracker.get(order_id) is None


def test_the_cells_cover_every_time_and_path() -> None:
    def kinds(at: int, cells: list[Cell]) -> set[Any]:
        return {cell[at] for cell in cells}

    assert len(REVIVED) == 120
    assert SUBJECT and all(
        kinds(at, REVIVED) == kinds(at, CELLS) - {NEVER} - _other_ends(at)
        for at in range(5)
    )


def _other_ends(at: int) -> set[str]:
    return {c[1] for c in CELLS} - {UNTRACKED} if at == 1 else set()
