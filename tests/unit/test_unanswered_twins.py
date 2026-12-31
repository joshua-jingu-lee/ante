"""한 체결은 한 주문의 것으로만 알리고, 끝낸 주문이 조용히 지워지지 않는다 (#3945).

조건이 같은 모르는 주문 둘과, 끝낸 뒤에 온전하지 않은 꼴로 나타난 체결의 표다(18 4.7절).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from ante.core import clock
from ante.eventbus.events import NotificationEvent
from ante.trade.order_tracker import FillDoubt
from tests.unit._stop_limit_rig import ACCOUNT, BOT, KST, Hands, signal, within
from tests.unit._unanswered_rig import (
    DAY,
    GONE,
    ORDERS,
    OTHER,
    TITLE,
    World,
    gone,
    lose,
    world,
)
from tests.unit._unanswered_table import _stray

FOUND = "찾지 못해 끝낸 주문의 체결이 나타남 — 직접 확인 필요"
UNCLEAR = "접수 여부를 모르는 주문과 맞는 주문을 가르지 못함 — 직접 확인 필요"
BUY = ORDERS["지정가 매수"]


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    manual = Hands(tmp_path / "clock").clock
    with clock.use_clock(manual):
        async with world(tmp_path / "ledger.db", manual) as made:
            made.repeat()
            await made.desk.hold()
            made.told.clear()
            yield made


def ends(at: World) -> list[NotificationEvent]:
    """그동안의 끝의 알림. 읽으면 비운다."""
    seen = [n for n in at.told if n.title in (GONE, FOUND, UNCLEAR)]
    at.told.clear()
    return seen


def left(at: World) -> dict[str, bool]:
    """남은 주문마다 끝났는지."""
    found = at.desk.tracker.submissions.left(ACCOUNT)
    return {s.order_id: s.absent_at is not None for s in found}


async def _day(at: World, polls: int = 2) -> None:
    at.exchange.close()
    at.hands.clock.advance(DAY)
    for _ in range(polls):
        await at.poll()


async def twins(at: World, side: str, other: bool, facts: str) -> list[str]:
    """조건이 같은 모르는 주문 둘. ``facts`` 는 저마다 체결됐는지(예: ``10``)다."""
    made = []
    for fact in facts:
        await lose(at, "limit", side, 10.0 if fact == "1" else None)
        made.append(at.order_id)
        at.hands.clock.advance(1.0)
    if other:
        store = at.desk.tracker.submissions
        await at.desk.db.execute(
            "UPDATE order_submissions SET bot_id = 'bot-x' WHERE order_id = ?",
            (made[1],),
        )
        await store.initialize()
    at.told.clear()
    return made


@pytest.mark.parametrize("facts", ["10", "01", "00", "11"])
@pytest.mark.parametrize("other", [False, True], ids=["봇 하나", "봇 둘"])
async def test_a_fill_is_told_as_one_order_and_an_order_ends_once(
    tmp_path: Path, other: bool, facts: str
) -> None:
    """방향, 뒤에 나타남, 첫날의 발행의 실패의 곱을 나흘 동안 돈다."""
    for number, (side, late, fails) in enumerate(
        product(("buy", "sell"), (False, True), ("", FOUND, UNCLEAR, GONE))
    ):
        manual = Hands(tmp_path / "clock").clock
        with clock.use_clock(manual):
            async with world(tmp_path / f"{number}.db", manual) as at:
                at.repeat()
                at.keep_unrevived()
                await at.desk.hold(20.0)
                made = await twins(at, side, other, facts)
                filled = [n for n in list(at.exchange.orders)[1:]]
                if late:
                    at.exchange.hidden = set(filled[-1:])
                asked: Any = at.desk.poller._unanswered
                real = asked._send
                asked._send = _failing(real, fails)
                await _day(at, polls=1)
                asked._send = real
                await at.poll()
                at.exchange.hidden = set()
                for _ in range(3):
                    await _day(at)
                told = ends(at)
                cell = (side, late, fails, [(n.level, n.message) for n in told])
                rows = Counter(
                    row
                    for n in told
                    for row in filled
                    if n.title != GONE and f"`{row}`" in n.message
                )
                assert all(rows[row] == 1 for row in filled), cell
                assert sum(n.title == FOUND for n in told) <= len(filled), cell
                for order_id in made:
                    mine = [n for n in told if order_id in n.message]
                    assert 1 <= len(mine) <= 1 + late, cell
                    assert len({n.message for n in mine}) == len(mine), cell
                assert all(left(at).values()), cell
                await gone(at)


def _failing(real: Callable[..., Any], title: str) -> Callable[..., Any]:
    async def send(notice: NotificationEvent) -> None:
        if notice.title == title:
            raise RuntimeError("발행의 실패")
        await real(notice)

    return send


async def test_a_told_pair_is_kept_as_ended_until_the_last_look(at: World) -> None:
    """짝을 알린 주문도 끝으로 적혀 남고, 남은 행은 그 날의 까닭을 늘리지 않는다."""
    at.keep_unrevived()
    await lose(at, *BUY, 10.0)
    at.exchange.extra = [_stray(at, pdno=OTHER)]
    at.hands.clock.advance(DAY)
    await at.poll()
    assert [n.title for n in ends(at)] == [FOUND]
    assert left(at) == {at.order_id: True}
    assert at.desk.tracker.submissions.unknown(ACCOUNT) == []
    assert at.desk.tracker.doubts(ACCOUNT) == []
    at.exchange.asked.clear()
    at.hands.clock.advance(DAY / 3)
    await at.poll()
    assert (at.exchange.asked, at.told) == ([], [])
    await _day(at)
    assert (ends(at), left(at)) == ([], {at.order_id: True})
    await gone(at)


async def test_a_told_pair_whose_end_was_not_saved_ends_in_the_next_poll(
    at: World,
) -> None:
    at.keep_unrevived()
    await lose(at, *BUY, 10.0)
    store: Any = at.desk.tracker.submissions
    real = store.end

    async def broken(*_: Any) -> None:
        raise OSError("disk I/O error")

    store.end = broken
    await _day(at)
    store.end = real
    assert left(at) == {at.order_id: False}
    await at.poll()
    assert left(at) == {at.order_id: True}
    assert [n.title for n in ends(at)] == [FOUND]


async def test_after_a_restart_the_same_pair_may_be_told_once_more(at: World) -> None:
    at.keep_unrevived()
    made = await twins(at, "buy", False, "10")
    await _day(at, polls=1)
    assert sorted(n.title for n in ends(at)) == sorted([FOUND, GONE])
    await at.reboot()
    at.told.clear()
    await _day(at)
    [again] = ends(at)
    assert (again.title, made[0] in again.message) == (FOUND, True)
    assert left(at) == {}


def _unread(at: World, **over: Any) -> None:
    at.exchange.row_of(at.number).update(over)


SHOWN: dict[str, Callable[[World], None]] = {
    "체결 수량을 못 읽음": lambda at: _unread(at, tot_ccld_qty=""),
    "주문가를 못 읽음": lambda at: _unread(at, ord_unpr=""),
    "한 번호의 두 행": lambda at: at.exchange.extra.append(
        {**at.exchange.row_of(at.number), "tot_ccld_qty": "", "tot_ccld_amt": ""}
    ),
    "같은 종목의 번호 없는 체결": lambda at: at.exchange.extra.append(_stray(at)),
    "종목을 모르는 번호 없는 체결": lambda at: at.exchange.extra.append(
        _stray(at, pdno="")
    ),
    "끊긴 목록": lambda at: at.exchange.cut.add(at.sent_on),
    "실패한 물음": lambda at: at.exchange.broken.add(at.sent_on),
}


@pytest.mark.parametrize("shown", SHOWN)
async def test_an_ended_order_does_not_vanish_quietly(at: World, shown: str) -> None:
    """마지막 물음이 가르지 못하면 error로 알리고 지운다. 읽지 못했으면 다시 묻는다."""
    await lose(at, *BUY, 10.0)
    at.exchange.hidden = {at.number}
    at.exchange.extra = [_stray(at, odno="77", pdno=OTHER)]
    await _day(at)
    assert [(n.level, n.title) for n in ends(at)] == [("info", GONE)]
    at.exchange.hidden = set()
    SHOWN[shown](at)
    await _day(at)
    heard = ends(at)
    told = [(n.level, n.title) for n in heard]
    if shown == "체결 수량을 못 읽음":
        assert f"`{at.number}`" in heard[0].message
    if shown in ("끊긴 목록", "실패한 물음"):
        assert (told, left(at)) == ([], {at.order_id: True})
        at.exchange.cut.clear()
        at.exchange.broken.clear()
        await at.poll()
        assert [(n.level, n.title) for n in ends(at)] == [("error", FOUND)]
    elif shown == "한 번호의 두 행":
        assert told == [("error", FOUND)]
    else:
        assert told == [("error", UNCLEAR)]
    await gone(at)


UNREAD: dict[str, tuple[bool, str]] = {
    "그 날의 물음이 실패": (False, "broken"),
    "그 날의 목록이 끊김": (False, "cut"),
    "본 조회가 실패": (True, "broken"),
    "본 조회가 끊김": (True, "cut"),
}
"본 조회인지와 고장 난 꼴."


@pytest.mark.parametrize("event", ["그대로", "봇을 지움", "다시 띄움"])
@pytest.mark.parametrize("shape", UNREAD)
@pytest.mark.parametrize("paired", [False, True], ids=["못 찾음", "짝을 알림"])
async def test_a_row_that_stays_is_told_every_six_hours(
    at: World, paired: bool, shape: str, event: str
) -> None:
    """마지막 물음이 이어서 읽히지 않는 동안. 폴의 수마다 남은 행의 알림을 본다."""
    at.keep_unrevived()
    of_today, how = UNREAD[shape]
    await lose(at, *BUY, 10.0)
    at.exchange.hidden = set() if paired else {at.number}
    await _day(at)
    at.exchange.close()
    at.hands.clock.advance(DAY)
    if of_today:
        await at.desk.give(replace(signal("limit"), symbol=OTHER))
    broken = clock.now(KST).strftime("%Y%m%d") if of_today else at.sent_on
    getattr(at.exchange, how).add(broken)
    if event == "봇을 지움":
        assert at.desk.manager is not None
        await within(at.desk.manager.remove_bot(BOT))
    elif event == "다시 띄움":
        await at.reboot()
    at.told.clear()
    heard = []
    for polls in range(1, 14):
        await at.poll()
        heard += [n for n in at.told if at.order_id in n.message]
        at.told.clear()
        assert left(at) == {at.order_id: True}
        assert len(heard) == 1 + (polls - 1) // 6, (polls, "남았는데 조용하다")
        at.hands.clock.advance(DAY / 24)
    for notice in heard:
        assert (notice.level, notice.title) == ("error", TITLE)
        assert "내역을 다시 읽지 못하고 있습니다" in notice.message
        assert "bot remove" not in notice.message
    getattr(at.exchange, how).clear()
    at.exchange.hidden = set()
    await at.poll()
    known = paired and event != "다시 띄움"
    assert [n.title for n in ends(at)] == ([] if known else [FOUND])
    if event == "봇을 지움":
        assert left(at) == {}
    else:
        await gone(at)


async def test_the_last_word_is_not_lost_when_its_publish_fails(at: World) -> None:
    await lose(at, *BUY, 10.0)
    at.exchange.hidden = {at.number}
    await _day(at)
    at.told.clear()
    at.exchange.hidden = set()
    _unread(at, tot_ccld_qty="")
    asked: Any = at.desk.poller._unanswered
    real = asked._send
    asked._send = _failing(real, UNCLEAR)
    await _day(at)
    assert (ends(at), left(at)) == ([], {at.order_id: True})
    asked._send = real
    await at.poll()
    [notice] = ends(at)
    assert (notice.level, notice.title) == ("error", UNCLEAR)
    assert "끝낸 주문" in notice.message and "bot remove" not in notice.message
    await gone(at)


async def test_after_a_restart_the_doubt_waits_for_its_day_to_be_asked(
    at: World,
) -> None:
    """알려진 한계: 기억은 메모리에만 있고, 오래된 날부터 폴마다 하루씩 다시 묻는다."""
    for symbol in (OTHER, "005930"):
        await lose(at, *BUY, None)
        at.exchange.extra += [_stray(at), _stray(at, pdno=symbol)]
        at.hands.clock.advance(DAY)

    def nameless() -> bool:
        doubts = at.desk.tracker.doubts(ACCOUNT)
        return FillDoubt.NAMELESS in {doubt.kind for doubt in doubts}

    await at.poll()
    await at.poll()
    assert nameless()
    days = sorted({s.submitted_date for s in at.desk.tracker.submissions.left(ACCOUNT)})
    await at.reboot()
    assert not nameless()
    at.exchange.asked.clear()
    await at.poll()
    assert at.exchange.asked == [(days[0], days[0])]
    assert nameless()
    await at.poll()
    assert at.exchange.asked[1:] == [(days[1], days[1])]


@pytest.mark.parametrize("when", ["앞의 폴", "그 폴"])
async def test_a_refunded_order_still_contends_for_the_row(
    at: World, when: str
) -> None:
    """끝낸 주문도 다툼의 상대다. 바로 그 폴에 끝냈어도 남은 주문의 것이 아니다."""
    made = await twins(at, "buy", True, "10")
    tracker: Any = at.desk.tracker

    async def refunded(bot_id: str) -> bool:
        return bot_id == "bot-x"

    if when == "그 폴":
        at.hands.clock.advance(DAY)
    tracker._refunded = refunded
    await at.poll()
    first = ends(at)
    assert [n.title for n in first if made[1] in n.message][0] == GONE
    if when == "앞의 폴":
        await _day(at)
        first = ends(at)
    titles = {n.title for n in first if made[0] in n.message}
    assert titles == {UNCLEAR}
