"""지난 날의 접수 여부를 모르는 주문을 끝내는 물음의 규칙과 대가 (#3945, 18 4.7절)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from ante.broker.circuit_breaker import CircuitState
from ante.core import clock
from ante.eventbus.events import NotificationEvent
from ante.trade.order_tracker import FillDoubt
from tests.unit._async_test_utils import until
from tests.unit._stop_limit_rig import ACCOUNT, BOT, KST, Hands, signal, within
from tests.unit._submission_rounds import Writes
from tests.unit._unanswered_rig import (
    DAY,
    GONE,
    ORDERS,
    OTHER,
    KilledError,
    World,
    gone,
    kill,
    lose,
    world,
)
from tests.unit._unanswered_table import _stray

FOUND = "찾지 못해 끝낸 주문의 체결이 나타남 — 직접 확인 필요"
UNCLEAR = "접수 여부를 모르는 주문과 맞는 주문을 가르지 못함 — 직접 확인 필요"
ENDS = {GONE, FOUND, UNCLEAR}
HOUR = 60 * 60.0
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


def told(at: World) -> list[NotificationEvent]:
    """그동안의 끝과 가름의 알림. 읽으면 비운다."""
    seen = [n for n in at.told if n.title in ENDS]
    at.told.clear()
    return seen


def said(at: World) -> list[tuple[str, str]]:
    return [(n.level, n.title) for n in told(at)]


def left(at: World) -> list[tuple[str, bool]]:
    """남은 주문의 ID와 끝났는지."""
    found = at.desk.tracker.submissions.left(ACCOUNT)
    return [(s.order_id, s.absent_at is not None) for s in found]


async def _next_day(at: World, polls: int = 1) -> None:
    at.exchange.close()
    at.hands.clock.advance(DAY)
    for _ in range(polls):
        await at.poll()


# ── 끝의 알림의 수위와 글 ──


async def test_nothing_of_the_order_in_a_day_with_other_rows_is_information(
    at: World,
) -> None:
    await lose(at, *BUY, None)
    at.exchange.extra = [_stray(at, odno="77", pdno=OTHER)]
    await _next_day(at)
    [notice] = told(at)
    assert (notice.level, notice.title) == ("info", GONE)
    assert at.order_id in notice.message


@pytest.mark.parametrize(
    ("over", "level"),
    [
        ({"ord_qty": "7", "tot_ccld_qty": "3"}, "error"),
        ({"ord_qty": "10", "tot_ccld_qty": "0", "rjct_qty": "10"}, "error"),
        ({"orgn_odno": "55"}, "error"),
        ({"orgn_odno": "0000000001", "ord_qty": "7"}, "info"),
        ({"sll_buy_dvsn_cd": "01"}, "info"),
    ],
    ids=["다른 수량", "전량 거부", "모르는 원주문", "아는 원주문", "다른 방향"],
)
async def test_an_unknown_row_left_makes_it_an_error_with_its_number(
    at: World, over: dict[str, str], level: str
) -> None:
    """보유를 만든 첫 매수의 번호는 추적이 안다. 그 정정의 행은 까닭이 아니다."""
    await lose(at, *BUY, None)
    at.exchange.extra = [_stray(at, odno="77", **over)]
    await _next_day(at)
    [notice] = told(at)
    assert (notice.level, notice.title) == (level, GONE)
    assert ("`77`" in notice.message) is (level == "error")


async def test_an_empty_day_is_an_error(at: World) -> None:
    await lose(at, *BUY, None)
    at.exchange.hidden = set(at.exchange.orders)
    await _next_day(at)
    [notice] = told(at)
    assert (notice.level, notice.title) == ("error", GONE)
    assert "내역에 행이 없습니다" in notice.message


@pytest.mark.parametrize("taken", [True, False])
async def test_an_order_with_a_number_ends_with_an_error(
    at: World, taken: bool
) -> None:
    """증권사가 같은 날 같은 번호를 두 주문에 줬다. 뒤의 주문은 error로 끝난다.

    ``taken`` 이 아니면 추적의 저장에 실패했고 되살리지 않는 주문이다.
    """
    at.keep_unrevived()
    await at.desk.give(replace(signal("limit"), symbol=OTHER))
    number = list(at.exchange.orders)[-1]
    kept = at.exchange.orders[number]
    if taken:
        del at.exchange.orders[number]
    db: Any = at.desk.db
    real = db.execute_fetch_one

    async def broken(sql: str, params: Any = ()) -> Any:
        if "INSERT INTO order_tracker" in sql and not taken:
            raise OSError("disk I/O error")
        return await real(sql, params)

    db.execute_fetch_one = broken
    [order_id] = await at.desk.give(signal("limit"))
    db.execute_fetch_one = real
    at.exchange.hidden = {list(at.exchange.orders)[-1]}
    at.exchange.extra = [kept.row] if taken else []
    assert left(at) == [(order_id, False)]
    at.sent_on = "20261229"
    await _next_day(at)
    [notice] = [n for n in told(at) if order_id in n.message]
    assert (notice.level, notice.title) == ("error", GONE)
    assert "주문번호 모름" not in notice.message


@pytest.mark.parametrize("order", ORDERS)
async def test_a_lost_order_whose_number_belongs_to_another_ends_with_an_error(
    at: World, order: str
) -> None:
    """응답을 잃은 주문이 앞 주문의 번호를 받고 체결됐다. 종목과 방향과 수량이 모두
    같으면 앞 주문의 행과 가를 수 없다(알려진 한계)."""
    await lose(at, *ORDERS[order], 10.0)
    first = next(iter(at.exchange.orders))
    at.exchange.extra = [{**at.exchange.row_of(at.number), "odno": first}]
    at.exchange.hidden = {at.number}
    await _next_day(at)
    [notice] = told(at)
    same = ORDERS[order][1] == "buy"
    assert (notice.level, notice.title) == ("info" if same else "error", GONE)
    if not same:
        assert f"`{first}`" in notice.message
        assert "다른 주문이 쓰는 번호" in notice.message


async def test_a_lost_order_folded_under_a_larger_fill_ends_as_information(
    at: World,
) -> None:
    """알려진 한계: 같은 번호의 행은 체결이 많은 하나로 접혀, 종목이 달라도 모른다."""
    await at.desk.give(replace(signal("limit", quantity=20.0), symbol=OTHER))
    first = list(at.exchange.orders)[-1]
    at.exchange.fill(20.0)
    await at.poll()
    await lose(at, *BUY, 10.0)
    at.exchange.extra = [{**at.exchange.row_of(at.number), "odno": first}]
    at.exchange.hidden = {at.number}
    await _next_day(at)
    assert said(at) == [("info", GONE)]
    assert left(at) == [(at.order_id, True)]


async def test_a_row_without_a_date_keeps_the_day_open(at: World) -> None:
    """받아들이는 대가: 날짜를 읽지 못한 행이 있는 날의 주문은 끝나지 않는다."""
    await lose(at, *BUY, None)
    at.exchange.extra = [_stray(at, odno="77", pdno=OTHER, ord_dt="")]
    await _next_day(at, polls=3)
    assert (said(at), left(at)) == ([], [(at.order_id, False)])
    at.exchange.extra[0]["ord_dt"] = at.sent_on
    await at.poll()
    assert left(at) == [(at.order_id, True)]


@pytest.mark.parametrize("late", [False, True])
async def test_a_found_fill_is_told_as_it_is_and_not_booked(
    at: World, late: bool
) -> None:
    """붙일 수 없는 주문을 끝낼 때 보인 체결도 같은 제목이다. 글은 사실대로다."""
    at.keep_unrevived()
    await lose(at, *BUY, 4.0)
    if late:
        at.exchange.hidden = {at.number}
        await _next_day(at)
        assert said(at) == [("info", GONE)]
        assert left(at) == [(at.order_id, True)]
        at.exchange.hidden = set()
    await _next_day(at)
    [notice] = told(at)
    assert (notice.level, notice.title) == ("error", FOUND)
    body = notice.message
    assert at.order_id in body and f"`{at.number}`" in body
    assert "내역에서 체결을 찾았습니다" in body
    assert "거래와 예산에 반영하지 않았습니다" in body
    assert "찾지 못" not in body
    assert left(at) == [(at.order_id, True)]
    trades = await at.desk.db.fetch_all(
        "SELECT 1 FROM trades WHERE order_id = ? AND status = 'filled'", (at.order_id,)
    )
    assert trades == []
    at.hands.clock.advance(DAY)
    await at.poll()
    assert said(at) == []
    await gone(at)


async def test_more_rows_than_orders_are_told_once_and_ended(at: World) -> None:
    await lose(at, *BUY, 4.0)
    row = at.exchange.row_of(at.number)
    at.exchange.extra = [{**row, "odno": "88", "tot_ccld_qty": "2"}]
    await _next_day(at, polls=2)
    [notice] = told(at)
    assert (notice.level, notice.title) == ("error", UNCLEAR)
    assert "`88`" in notice.message and f"`{at.number}`" in notice.message
    assert "반영하지 않았습니다" in notice.message
    assert left(at) == [(at.order_id, True)]


async def test_a_row_that_cannot_be_told_apart_is_told_every_six_hours(
    at: World,
) -> None:
    """받아들이는 대가: 스스로 끝나지 않고, 봇을 지우면 다음 폴이 끝낸다."""
    await lose(at, *BUY, 4.0)
    at.exchange.row_of(at.number)["tot_ccld_qty"] = ""
    await _next_day(at)
    [notice] = told(at)
    assert (notice.level, notice.title) == ("error", UNCLEAR)
    assert f"bot remove {BOT}" in notice.message and at.number in notice.message
    assert "스스로 풀립니다" not in notice.message
    assert "가를 수 없으면 끝내지 않습니다" in notice.message
    at.hands.clock.advance(6 * HOUR - 1)
    await at.poll()
    assert said(at) == []
    at.hands.clock.advance(1)
    await at.poll()
    assert said(at) == [("error", UNCLEAR)]
    assert left(at) == [(at.order_id, False)]
    assert at.desk.manager is not None
    await within(at.desk.manager.remove_bot(BOT))
    await at.poll()
    assert said(at) == [("error", GONE)]
    assert left(at) == [(at.order_id, True)]


# ── 묻는 때 ──


async def test_the_days_take_turns(at: World) -> None:
    days = []
    for _ in range(3):
        await lose(at, *BUY, 4.0)
        at.exchange.row_of(at.number)["tot_ccld_qty"] = ""
        days.append(at.sent_on)
        at.hands.clock.advance(DAY)
    at.exchange.asked.clear()
    for _ in range(4):
        await at.poll()
    assert at.exchange.asked == [(day, day) for day in [*days, days[0]]]


@pytest.mark.parametrize("beside", [False, True], ids=["본 조회 없음", "본 조회"])
async def test_an_order_of_today_costs_one_query_a_poll(
    at: World, beside: bool
) -> None:
    """본 조회가 있으면 그 답을 쓴다. 모르는 주문이 없으면 따로 묻지 않는다."""
    today = clock.now(KST).strftime("%Y%m%d")
    if beside:
        await at.desk.give(replace(signal("limit"), symbol=OTHER))
    at.exchange.asked.clear()
    await at.poll()
    assert at.exchange.asked == [(today, today)] * beside
    await lose(at, *BUY, None)
    at.exchange.asked.clear()
    for _ in range(3):
        await at.poll()
    assert at.exchange.asked == [(today, today)] * 3
    assert left(at) == [(at.order_id, False)]


@pytest.mark.parametrize("how", ["broken", "cut"])
async def test_a_poll_whose_own_list_was_not_read_asks_no_day(
    at: World, how: str
) -> None:
    await lose(at, *BUY, 4.0)
    at.hands.clock.advance(DAY)
    await at.desk.give(replace(signal("limit"), symbol=OTHER))
    getattr(at.exchange, how).add("20261230")
    at.exchange.asked.clear()
    await at.poll()
    assert set(at.exchange.asked) == {("20261230", "20261230")}
    assert left(at) == [(at.order_id, False)]


async def test_the_same_order_being_sent_over_midnight_is_waited_for(
    at: World,
) -> None:
    """같은 조건의 주문이 보내는 중이면 그 날의 행이 누구의 것인지 모른다."""
    at.keep_unrevived()
    await lose(at, *BUY, 4.0)
    desk = at.desk
    desk.exchange.gate.clear()
    desk.script.signals = [signal("limit")]
    desk.script.step.set()
    await until(lambda: desk.exchange.waiting, "증권사의 답을 기다림")
    at.hands.clock.advance(DAY)
    poll = asyncio.ensure_future(desk.poller._poll_and_apply())
    await until(lambda: desk.exchange.waiting == 2, "그 날의 물음")
    sent = desk.tracker.submissions.sending(ACCOUNT)
    real = desk.tracker.submissions.sending
    desk.tracker.submissions.sending = lambda _: sent  # type: ignore[method-assign]
    desk.exchange.gate.set()
    await within(poll)
    assert (at.order_id, False) in left(at)
    desk.tracker.submissions.sending = real  # type: ignore[method-assign]
    await until(lambda: not real(ACCOUNT), "보내기의 끝")
    await at.poll()
    assert (at.order_id, True) in left(at)


async def test_the_second_look_waits_for_an_answer(at: World) -> None:
    """그 물음이 실패하면 남기고 다음 폴이 다시 묻는다."""
    await lose(at, *BUY, 4.0)
    at.exchange.hidden = {at.number}
    await _next_day(at)
    assert said(at) == [("info", GONE)]
    at.exchange.hidden, at.exchange.broken = set(), {at.sent_on}
    await _next_day(at)
    assert (said(at), left(at)) == ([], [(at.order_id, True)])
    at.exchange.broken = set()
    await at.poll()
    assert (said(at), left(at)) == ([("error", FOUND)], [(at.order_id, True)])
    await gone(at)


async def test_a_failed_publish_keeps_the_order_until_it_is_told(at: World) -> None:
    at.keep_unrevived()
    await lose(at, *BUY, 4.0)
    asked: Any = at.desk.poller._unanswered
    real = asked._send

    async def refuses(_: NotificationEvent) -> None:
        raise RuntimeError("발행의 실패")

    asked._send = refuses
    await _next_day(at)
    assert (said(at), left(at)) == ([], [(at.order_id, False)])
    asked._send = real
    await at.poll()
    assert (said(at), left(at)) == ([("error", FOUND)], [(at.order_id, True)])


# ── 끝과 알림의 사이에서 서버가 멈춤 ──

ENDINGS = ("찾지 못함", "체결이 보임", "뒤에 나타남", "여럿")
POINTS = [
    f"{side} {what}" for what in ("notice", "end", "drop") for side in ("앞", "뒤")
] + ["뒤 close"]
"뒤에 나타난 체결은 예약을 남겨, 그 폴이 끝을 적지도 행을 지우지도 않는다."


async def _until_the_end(at: World, ending: str) -> str:
    """그 끝을 낼 폴의 바로 앞까지 간다. 나야 하는 알림의 제목을 준다."""
    at.keep_unrevived()
    await lose(at, *BUY, None if ending == "찾지 못함" else 4.0)
    if ending == "찾지 못함":
        at.exchange.hidden = set(at.exchange.orders)
    elif ending == "여럿":
        at.exchange.extra = [{**at.exchange.row_of(), "odno": "88"}]
    elif ending == "뒤에 나타남":
        at.exchange.hidden = {at.number}
        await _next_day(at)
        at.exchange.hidden = set()
    at.hands.clock.advance(DAY)
    at.told.clear()
    return {"찾지 못함": GONE, "여럿": UNCLEAR}.get(ending, FOUND)


@pytest.mark.parametrize(
    ("ending", "where"),
    [
        (ending, where)
        for ending, where in product(ENDINGS, POINTS)
        if ending != "뒤에 나타남" or where.split(" ")[1] not in ("end", "drop")
    ],
)
async def test_a_death_anywhere_around_the_end_never_loses_its_error(
    at: World, ending: str, where: str
) -> None:
    title = await _until_the_end(at, ending)
    died = kill(at, where, title)
    with pytest.raises(KilledError):
        await at.poll()
    assert died == [where]
    heard = said(at)
    await at.reboot()
    heard += said(at)
    for _ in range(2):
        await at.poll()
        heard += said(at)
    await _next_day(at, polls=2)
    heard += said(at)
    assert 1 <= heard.count(("error", title)) <= 2, heard
    await gone(at)


# ── 번호 없는 체결의 기억 ──


def _nameless(at: World) -> set[str]:
    return {
        name
        for doubt in at.desk.tracker.doubts(ACCOUNT)
        if doubt.kind is FillDoubt.NAMELESS
        for name in doubt.symbols
    }


@pytest.mark.parametrize("main", ["본 조회 없음", "온전함", "번호 없는 체결"])
async def test_the_doubt_of_the_day_lives_while_an_unknown_order_of_it_is_left(
    at: World, main: str
) -> None:
    await lose(at, *BUY, None)
    at.exchange.extra = [_stray(at)]
    at.hands.clock.advance(DAY)
    if main != "본 조회 없음":
        await at.desk.give(replace(signal("limit"), symbol="000270"))
    if main == "번호 없는 체결":
        at.exchange.fill(1.0, 995.0)
        at.exchange.row_of()["odno"] = ""
    own = {"000270"} if main == "번호 없는 체결" else set()
    for _ in range(2):
        await at.poll()
        assert _nameless(at) == own | {"005930"}
        assert at.desk.tracker.known_doubt(ACCOUNT, "005930") is FillDoubt.NAMELESS
    at.exchange.extra = [_stray(at, pdno=OTHER)]
    await at.poll()
    assert left(at) == [(at.order_id, True)]
    assert _nameless(at) == own


async def test_a_cut_list_adds_to_what_the_day_showed(at: World) -> None:
    await lose(at, *BUY, None)
    at.exchange.extra = [_stray(at), _stray(at, pdno=OTHER)]
    await _next_day(at)
    assert _nameless(at) == {"005930", OTHER}
    at.exchange.extra, at.exchange.cut = [_stray(at)], {at.sent_on}
    await at.poll()
    assert _nameless(at) == {"005930", OTHER}
    at.exchange.broken = {at.sent_on}
    await at.poll()
    assert _nameless(at) == {"005930", OTHER}


# ── 이웃: 차단기, 만료, 쓰기 잠금 ──


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_the_failures_of_the_day_are_not_counted_and_orders_leave(
    at: World, side: str
) -> None:
    await lose(at, *BUY, 4.0)
    at.exchange.broken = {at.sent_on}
    at.hands.clock.advance(DAY)
    breaker = at.desk.broker.circuit_breaker
    breaker.record_success()
    for _ in range(5):
        await at.poll()
        assert (breaker.state, breaker.failure_count) == (CircuitState.CLOSED, 0)
        at.hands.clock.advance(60.0)
    placed = len(at.exchange.placed)
    await at.desk.give(signal("market", side=side))
    assert len(at.exchange.placed) == placed + 1


async def test_a_day_beside_an_ordinary_order_leaves_its_count_as_it_was(
    at: World,
) -> None:
    """모르는 주문은 까닭이 아니다. 보통의 주문의 본 조회의 실패는 전처럼 센다."""
    await lose(at, *BUY, 4.0)
    await at.desk.give(replace(signal("limit"), symbol=OTHER))
    at.hands.clock.advance(DAY)
    at.exchange.broken = {at.sent_on}
    at.desk.broker.circuit_breaker.record_success()
    await at.poll()
    assert at.desk.broker.circuit_breaker.failure_count == 3


async def test_a_failure_of_the_day_keeps_the_poll_read_and_expiring(
    at: World,
) -> None:
    """이 물음만 실패한 폴은 본 조회가 읽은 폴이다."""
    await lose(at, *BUY, 4.0)
    at.hands.clock.advance(DAY)
    await at.desk.give(replace(signal("limit"), symbol=OTHER))
    at.exchange.broken = {at.sent_on}
    tracker: Any = at.desk.tracker
    done: list[str] = []
    real = tracker.expiry_done
    tracker.expiry_done = lambda account, *read: (
        done.append(account),
        real(account, *read),
    )
    await at.poll()
    assert done == [ACCOUNT]
    assert ACCOUNT in tracker._history_whole
    assert said(at) == []


async def test_a_broken_match_keeps_the_poll(
    at: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await lose(at, *BUY, 4.0)
    at.hands.clock.advance(DAY)
    [order_id] = await at.desk.give(replace(signal("limit"), symbol=OTHER))
    at.exchange.fill(10.0)

    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("대조의 결함")

    monkeypatch.setattr("ante.broker.unanswered_orders.match_submissions", broken)
    await within(at.desk.poller._poll_and_apply())
    assert await at.desk.status(order_id) == "filled"
    assert left(at) == [(at.order_id, False)]


@pytest.mark.parametrize(
    ("filled", "turns"), [(4.0, 1), (None, 1), ("unread", 0)], ids=str
)
async def test_the_day_takes_the_write_lock_once_and_only_to_end(
    at: World, filled: Any, turns: int
) -> None:
    """만료는 폴마다 한 번 잡는다. 이 물음은 끝낼 것이 있는 폴에만 한 번이다."""
    at.keep_unrevived()
    await lose(at, *BUY, 4.0 if filled == "unread" else filled)
    if filled == "unread":
        at.exchange.row_of(at.number)["tot_ccld_qty"] = ""
    at.hands.clock.advance(DAY)
    await at.desk.give(replace(signal("limit"), symbol=OTHER))
    writes = Writes(at.desk)
    await within(at.desk.poller._poll_and_apply())
    first = writes.rounds
    await within(at.desk.poller._poll_and_apply())
    assert (first, writes.rounds - first) == (1 + turns, 1)


async def test_the_numbers_of_a_day_are_read_in_one_query(at: World) -> None:
    """재료를 읽을 때와, 붙이거나 끝내기 앞에 한 번씩이다. 행의 수와 무관하다."""
    await lose(at, *BUY, 4.0)
    at.exchange.extra = [_stray(at, odno=str(n), pdno=OTHER) for n in range(100, 140)]
    at.hands.clock.advance(DAY)
    db: Any = at.desk.db
    real, asked = db.fetch_all, []

    async def counted(sql: str, params: Any = ()) -> Any:
        asked.append(sql)
        return await real(sql, params)

    db.fetch_all = counted
    await within(at.desk.poller._poll_and_apply())
    assert sum("CAST(ordered_qty AS INT) AS of" in sql for sql in asked) == 2
    assert len(asked) < 24


async def test_the_numbers_of_a_revised_order_are_known_on_their_own_day(
    at: World,
) -> None:
    tracker = at.desk.tracker
    [order_id] = await at.desk.give(replace(signal("limit"), symbol=OTHER))
    assert set(await tracker.numbers_on(ACCOUNT, "20261229")) == {"1", "2"}
    at.hands.clock.advance(DAY)
    assert await tracker.begin_modify(order_id) is not None
    tracker.end_modify(order_id)
    assert await tracker.finish_modify(order_id, "0000000031")
    assert set(await tracker.numbers_on(ACCOUNT, "20261229")) == {"1", "2"}
    assert set(await tracker.numbers_on(ACCOUNT, "20261230")) == {"31"}
    assert await tracker.numbers_on("other", "20261229") == {}
