"""접수 여부를 모르는 주문의 거울과 이어지는 알림, 환수한 봇의 끝 (#3945)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from ante.core import clock
from ante.eventbus.events import NotificationEvent
from tests.unit._stop_limit_rig import ACCOUNT, BOT, NO, Hands, signal, within
from tests.unit._unanswered_rig import (
    GONE,
    ORDERS,
    OTHER,
    TITLE,
    KilledError,
    World,
    kill,
    lose,
    undropped,
    world,
)

HOUR = 60 * 60.0


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    manual = Hands(tmp_path / "clock").clock
    with clock.use_clock(manual):
        async with world(tmp_path / "ledger.db", manual) as made:
            made.repeat()
            await made.desk.hold()
            made.told.clear()
            yield made


async def _lost(at: World, order: str = "지정가 매수") -> None:
    await lose(at, *ORDERS[order], None)


def _titles(at: World) -> list[str]:
    """그동안의 알림의 수위와 제목. 읽으면 비운다."""
    told = [f"{n.level}: {n.title}" for n in at.told if n.title in (TITLE, GONE)]
    at.told.clear()
    return told


async def _rows(at: World) -> dict[str, dict[str, Any]]:
    rows = await at.desk.db.fetch_all("SELECT * FROM order_submissions")
    return {row["order_id"]: row for row in rows}


async def _remove(at: World) -> None:
    assert at.desk.manager is not None
    await within(at.desk.manager.remove_bot(BOT))


LEFT, ENDED = f"error: {TITLE}", f"error: {GONE}"


async def test_an_order_told_in_this_run_is_told_again_after_six_hours(
    at: World,
) -> None:
    await _lost(at)
    assert _titles(at) == [LEFT]
    for passed, told in ((0, []), (6 * HOUR - 1, []), (1, [LEFT]), (1, [])):
        at.hands.clock.advance(passed)
        await at.poll()
        assert _titles(at) == told, passed
    at.hands.clock.advance(6 * HOUR)
    await at.poll()
    assert _titles(at) == [LEFT]


@pytest.mark.parametrize("order", ORDERS)
async def test_a_new_run_tells_in_its_first_poll_and_then_every_six_hours(
    at: World, order: str
) -> None:
    await _lost(at, order)
    await at.reboot()
    _titles(at)
    await at.poll()
    [notice] = [n for n in at.told if n.title == TITLE]
    assert at.order_id in notice.message and f"bot remove {BOT}" in notice.message
    assert _titles(at) == [LEFT]
    await at.poll()
    assert _titles(at) == []
    at.hands.clock.advance(6 * HOUR)
    await at.poll()
    assert _titles(at) == [LEFT]


async def test_it_is_told_while_every_query_fails(at: World) -> None:
    await _lost(at)
    await at.desk.give(signal("limit"))
    at.exchange.broken = {at.sent_on}
    await at.reboot()
    _titles(at)
    for _ in range(3):
        await at.poll()
    assert _titles(at) == [LEFT]
    assert at.exchange.asked


async def test_a_failed_publish_is_told_in_the_next_poll(at: World) -> None:
    await _lost(at)
    await at.reboot()
    _titles(at)
    asked: Any = at.desk.poller._unanswered
    real, asked._send = asked._send, _refuses
    await at.poll()
    assert _titles(at) == []
    asked._send = real
    await at.poll()
    assert _titles(at) == [LEFT]


async def _refuses(_: NotificationEvent) -> None:
    raise RuntimeError("발행의 실패")


@pytest.mark.parametrize("failing", [False, True])
async def test_the_order_of_a_refunded_bot_ends_without_a_list(
    at: World, failing: bool
) -> None:
    await _lost(at)
    if failing:
        at.exchange.broken = {at.sent_on}
    await _remove(at)
    _titles(at)
    asked = len(at.exchange.asked)
    await at.poll()
    assert (_titles(at), len(at.exchange.asked)) == ([ENDED], asked)
    assert (await _rows(at))[at.order_id]["absent_at"] is not None
    assert at.desk.tracker.submissions.unknown(ACCOUNT) == []
    await at.poll()
    assert _titles(at) == []


async def test_an_end_that_is_not_saved_is_tried_again_and_told_once(
    at: World,
) -> None:
    await _lost(at)
    await _remove(at)
    _titles(at)
    db: Any = at.desk.db
    real = db.execute

    async def broken(sql: str, params: Any = ()) -> Any:
        if "SET absent_at" in sql:
            raise OSError("disk I/O error")
        return await real(sql, params)

    db.execute = broken
    await at.poll()
    db.execute = real
    submissions = at.desk.tracker.submissions
    assert [s.order_id for s in submissions.unknown(ACCOUNT)] == [at.order_id]
    await at.poll()
    assert submissions.unknown(ACCOUNT) == []
    assert _titles(at) == [ENDED]


@pytest.mark.parametrize("where", ["앞 notice", "뒤 notice", "앞 end", "뒤 end"])
async def test_a_death_around_the_end_never_loses_its_notice(
    at: World, where: str
) -> None:
    await _lost(at)
    await _remove(at)
    _titles(at)
    died = kill(at, where, GONE)
    with pytest.raises(KilledError):
        await at.poll()
    assert died == [where]
    told = _titles(at)
    await at.reboot(bot=False)
    for _ in range(2):
        await at.poll()
    told += [t for t in _titles(at) if t == ENDED]
    assert 1 <= told.count(ENDED) <= 2
    assert at.desk.tracker.submissions.unknown(ACCOUNT) == []


async def test_a_refusal_whose_row_was_not_dropped_is_unknown_after_a_restart(
    at: World,
) -> None:
    """받아들이는 대가: 분명히 거부됐는데 모르는 주문으로 되살아난다."""
    await undropped(at)
    [left] = at.desk.tracker.submissions.unknown(ACCOUNT)
    assert left.order_id == at.order_id
    _titles(at)
    await at.poll()
    assert _titles(at) == [LEFT]


async def test_the_mirror_is_the_table(at: World) -> None:
    """보냄, 접수, 거부, 다시 띄움의 뒤마다 거울이 남은 행과 같다."""
    seen = []
    for step in (_lost, _accepted, _lost, _refused, _again):
        await step(at)
        left = at.desk.tracker.submissions.left(ACCOUNT)
        rows = await _rows(at)
        assert {s.order_id for s in left} == rows.keys()
        assert all(s.absent_at is rows[s.order_id]["absent_at"] for s in left)
        assert [s.submitted_at for s in left] == sorted(s.submitted_at for s in left)
        seen.append(len(left))
        at.hands.clock.advance(1.0)
    assert seen == [1, 1, 2, 2, 2]
    assert at.desk.tracker.submissions.left(OTHER) == []


async def _accepted(at: World) -> None:
    await at.desk.give(signal("limit"))


async def _refused(at: World) -> None:
    at.exchange.refusals = [NO]
    await at.desk.give(signal("limit"))


async def _again(at: World) -> None:
    await at.reboot()


async def test_a_sell_saved_nowhere_is_known_until_the_restart(at: World) -> None:
    """받아들이는 대가: 두 번의 저장이 모두 실패한 매도는 다시 띄우면 기록이 없다."""
    db: Any = at.desk.db
    real = db.execute

    async def broken(sql: str, params: Any = ()) -> Any:
        if "INSERT INTO order_submissions" in sql:
            raise OSError("disk I/O error")
        return await real(sql, params)

    db.execute = broken
    await _lost(at, "지정가 매도")
    db.execute = real
    assert await _rows(at) == {}
    assert len(at.desk.tracker.submissions.unknown(ACCOUNT)) == 1
    await at.reboot()
    assert at.desk.tracker.submissions.unknown(ACCOUNT) == []
