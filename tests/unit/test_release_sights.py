"""끝낸 매수의 것일 수 있는 체결을 무엇으로 정하고 언제 잊는가 (#3945, 스펙 18 4.7절).

목록에 보이는 것마다의 표는 ``test_release_ends.py`` 다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest

from ante.broker.exceptions import IncompleteListError
from ante.broker.unfinished_lists import NAMELESS_FILLS
from ante.core import clock
from tests.conftest import ManualClock
from tests.unit._reservation_table import _copied, buy
from tests.unit._stop_limit_rig import ACCOUNT, BOT, TEN, Hands
from tests.unit._submission_match_rig import DAY, NEXT
from tests.unit._unanswered_rig import DAY as A_DAY
from tests.unit._unanswered_rig import TITLE, World, world
from tests.unit.test_attach_pairs import Book, opened


@pytest.fixture
async def book(tmp_path: Path) -> AsyncIterator[Book]:
    """그 날에 찾지 못해 끝낸 매수 ``u0`` 과, 하루가 지난 때."""

    async def bound(orders: object) -> set[str]:
        return {"u0"} & set(orders)  # type: ignore[call-overload]

    manual = ManualClock(TEN)
    with clock.use_clock(manual):
        made = await opened(tmp_path / "sights.db", True)
        store = made.tracker.submissions
        store.reserved = bound  # type: ignore[method-assign]
        await made.lose("u0", "a", 0)
        await store.end(["u0"], clock.now(TEN.tzinfo).isoformat())
        try:
            yield made
        finally:
            await made.db.close()


async def _last_look(book: Book) -> bool:
    """마지막 물음을 하고, 예약을 계속 묶는지 준다."""
    with clock.use_clock(ManualClock(TEN.replace(day=TEN.day + 1))):
        await book.ends.settle(DAY, NEXT, (book.rows, None))
    return book.tracker.submissions.keeps("u0")


@pytest.mark.parametrize(
    ("quantity", "stays"), [(10.0, True), (7.0, False)], ids=["맞음", "다름"]
)
async def test_a_fill_on_the_number_of_another_order_counts_when_it_fits(
    book: Book, quantity: float, stays: bool
) -> None:
    """추적된 7주의 주문의 번호로 온 10주의 체결은 그 주문의 것이 아니다."""
    await book.track("other", "0000000031")
    await book.db.execute("UPDATE order_tracker SET ordered_qty = 7")
    book.show("0000000031", "?", 4.0, quantity=quantity)
    assert await _last_look(book) is stays


async def test_a_fill_that_turns_out_to_be_of_another_order_is_forgotten(
    book: Book,
) -> None:
    """앞의 물음에 모르던 번호가 다른 주문의 것으로 추적되면 예약을 묶지 않는다."""
    book.show("0000000050", "s0", 3.0, quantity=7.0)
    await book.ends.settle(DAY, DAY, (book.rows, None))
    await book.track("s0", "0000000050")
    await book.db.execute("UPDATE order_tracker SET ordered_qty = 7")
    assert not await _last_look(book)


async def test_a_fill_seen_once_is_remembered_when_the_row_is_gone(book: Book) -> None:
    book.show("0000000050", "?", 3.0, quantity=7.0)
    await book.ends.settle(DAY, DAY, (book.rows, None))
    book.rows.clear()
    assert await _last_look(book)


async def test_a_number_received_by_another_unknown_order_is_not_counted(
    book: Book,
) -> None:
    """번호를 받은 다른 모르는 주문의 행은 그 주문의 것이다."""
    store = book.tracker.submissions
    own = replace(
        book.submission("n0", "a", 5), quantity=7.0, broker_order_id="0000000020"
    )
    await store.save(own)
    store._left["n0"] = own
    book.show("0000000020", "n0", 4.0, quantity=7.0)
    assert not await _last_look(book)


@pytest.mark.parametrize("shown", ["끊긴 목록", "종목을 모르는 번호 없는 체결"])
async def test_a_last_look_that_cannot_tell_keeps_the_reservation(
    book: Book, shown: str
) -> None:
    if shown == "끊긴 목록":
        error = IncompleteListError("끊김", query="history", received=[])
    else:
        error = IncompleteListError("없음", query=NAMELESS_FILLS, received=[])
        error.nameless = frozenset({None})
    with clock.use_clock(ManualClock(TEN.replace(day=TEN.day + 1))):
        await book.ends.settle(DAY, NEXT, (book.rows, error))
    assert book.tracker.submissions.keeps("u0")


async def test_another_order_left_that_day_does_not_hold_the_reservation(
    book: Book,
) -> None:
    """그 날의 가를 수 없는 주문이 남아 행은 남아도, 본 체결이 없으면 예약은 풀린다."""
    store = book.tracker.submissions
    for i, kind in enumerate(("limit", "market"), 1):
        given = replace(book.submission(f"u{i}", "b", i), symbol="000660")
        price = 100.0 if kind == "limit" else None
        await store.record(replace(given, order_type=kind, price=price))
        await store.close(f"u{i}", alive=True, number=None)
        store.finish(f"u{i}", alive=True, number=None, told=True)
    book.show("0000000010", "u1", 4.0, symbol="000660")
    assert not await _last_look(book)
    assert {o.order_id for o in store.left("acc")} == {"u0", "u1", "u2"}


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    manual = Hands(tmp_path / "clock").clock
    with clock.use_clock(manual):
        async with world(tmp_path / "ledger.db", manual) as made:
            made.keep_unrevived()
            yield made


async def test_a_reservation_that_is_about_to_be_freed_is_not_told(at: World) -> None:
    """마지막 물음과 회수의 사이에는 알리지 않는다. 회수가 이어서 못 풀면 알린다."""
    await buy(at, "limit", "답 없음", "접수되지 않음")
    at.reclaims = False
    for _ in range(2):
        at.exchange.close()
        at.hands.clock.advance(A_DAY)
        at.told.clear()
        await at.poll()
    assert [n for n in at.told if n.title == TITLE] == []
    at.hands.clock.advance(A_DAY / 3)
    await at.poll()
    assert [n.title for n in at.told] == [TITLE]
    await at.desk.treasury._release_expired_reservations()
    assert at.desk.treasury.get_reservations(BOT) == {}
    await at.poll()
    assert at.desk.tracker.submissions.left(ACCOUNT) == []


async def test_the_treasury_asks_the_memory_before_the_record_is_read(
    at: World,
) -> None:
    """추적 기록을 읽는 기다림의 사이에 풀어도 되게 된 예약은 다음 회차가 푼다."""
    await buy(at, "limit", "답 없음", "접수되지 않음")
    at.reclaims = False
    at.exchange.close()
    at.hands.clock.advance(A_DAY)
    await at.poll()
    store = at.desk.tracker.submissions
    [order] = store.left(ACCOUNT)
    real = at.desk.tracker.get

    async def get(order_id: str) -> object:
        found = await real(order_id)
        store.clear([order_id])
        return found

    at.desk.tracker.get = get  # type: ignore[method-assign, assignment]
    await at.desk.treasury._release_expired_reservations()
    assert order.order_id in at.desk.treasury.get_reservations(BOT)
    await at.desk.treasury._release_expired_reservations()
    assert at.desk.treasury.get_reservations(BOT) == {}


@pytest.mark.parametrize("status", ["failed", "filled"])
async def test_only_a_told_failure_makes_the_treasury_owe_after_a_restart(
    at: World, status: str
) -> None:
    """다시 띄운 자금은 통보가 있던 주문만 끝난 뒤 푼다. 체결의 행은 통보가 아니다."""
    await buy(at, "limit", "답 없음", "접수되지 않음")
    [order] = at.desk.tracker.submissions.left(ACCOUNT)
    await at.desk.db.execute(
        "UPDATE trades SET status = ? WHERE order_id = ?", (status, order.order_id)
    )
    at.hands.path = _copied(at)
    await at.reboot()
    assert at.desk.treasury.owes(order.order_id) is (status == "failed")


async def test_a_row_whose_fill_is_unread_keeps_the_reservation(book: Book) -> None:
    """체결 수량을 읽지 못한 남은 행은 체결이 있을 수 있어, 예약을 묶는다."""
    book.show("0000000010", "", 0.0, quantity=7.0, unread=("filled_quantity",))
    assert await _last_look(book)


async def test_a_row_attached_by_the_same_look_is_not_counted(book: Book) -> None:
    """같은 물음이 다른 주문에 붙인 행의 체결은 끝낸 매수의 것이 아니다."""
    store = book.tracker.submissions
    await store.record(replace(book.submission("u1", "a", 1), quantity=7.0))
    await store.close("u1", alive=True, number=None)
    store.finish("u1", alive=True, number=None, told=True)
    book.show("0000000010", "u1", 4.0, quantity=7.0)
    assert not await _last_look(book)
    assert await book.tracker.get("u1") is not None


@pytest.mark.parametrize(
    ("told_on", "level"), [(DAY, "info"), (NEXT, "error")], ids=["그 날", "다른 날"]
)
async def test_only_a_number_told_for_that_day_is_left_out(
    book: Book, told_on: str, level: str
) -> None:
    """주문번호는 날마다 다시 쓰인다. 그 날의 것으로 알린 번호만 다시 싣지 않는다."""
    await book.lose("u1", "a", 1)
    book.ends._found = {("77", told_on)}
    book.show("0000000077", "", 3.0, quantity=7.0)
    await _last_look(book)
    [told] = [n for n in book.heard if "u1" in n.message]
    assert told.level == level
    assert ("77`" in told.message) is (level == "error")


async def test_a_kept_reservation_is_told_while_another_order_is_left(
    book: Book,
) -> None:
    """그 날의 가를 수 없는 주문이 남아도, 체결을 보아 묶은 예약은 알린다."""
    store = book.tracker.submissions
    for i, kind in enumerate(("limit", "market"), 1):
        given = replace(book.submission(f"u{i}", "b", i), symbol="000660")
        price = 100.0 if kind == "limit" else None
        await store.record(replace(given, order_type=kind, price=price))
        await store.close(f"u{i}", alive=True, number=None)
        store.finish(f"u{i}", alive=True, number=None, told=True)
    book.show("0000000010", "u1", 4.0, symbol="000660")
    book.show("0000000011", "", 3.0, quantity=7.0)
    assert await _last_look(book)
    assert {o.order_id for o in store.left("acc")} == {"u0", "u1", "u2"}
    [told] = [n for n in book.heard if "`u0`" in n.message]
    assert told.title == TITLE and "예약을 풀지 않았습니다" in told.message.replace(
        "\n", ""
    )
