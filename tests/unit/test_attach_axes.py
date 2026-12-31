"""붙이는 조건의 남은 축과, 끝낸 주문이 다른 주문을 붙들지 않음 (#3945).

스펙 18 4.7절.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest

from ante.core import clock
from tests.conftest import ManualClock
from tests.unit._stop_limit_rig import TEN
from tests.unit._submission_match_rig import DAY, NEXT
from tests.unit.test_attach_pairs import Book, opened

ONE_DAY = 24 * 3600.0
APPEARED = "찾지 못해 끝낸 주문의 체결이 나타남 — 직접 확인 필요"


async def _none(_: object) -> set[str]:
    """이 틀에는 자금의 표가 없다. 남은 예약이 없는 것으로 둔다."""
    return set()


@pytest.fixture
async def book(tmp_path: Path) -> AsyncIterator[Book]:
    manual = ManualClock(TEN)
    with clock.use_clock(manual):
        made = await opened(tmp_path / "axes.db", True)
        made.manual = manual  # type: ignore[attr-defined]
        made.tracker.submissions.reserved = _none  # type: ignore[method-assign]
        try:
            yield made
        finally:
            await made.db.close()


async def test_an_order_revised_today_contends_for_an_empty_row_of_today(
    book: Book,
) -> None:
    """어제 내고 오늘 정정한 주문의 것일 수 있는 체결 없는 행에 붙지 않는다."""
    await book.track("other", "0000000040")
    book.manual.advance(ONE_DAY)  # type: ignore[attr-defined]
    assert await book.tracker.begin_modify("other")
    book.tracker.end_modify("other")
    assert await book.tracker.finish_modify("other", "0000000041")
    store = book.tracker.submissions
    sent = replace(book.submission("u0", "a"), submitted_date=NEXT)
    await store.record(sent)
    await store.close("u0", alive=True, number=None)
    store.finish("u0", alive=True, number=None, told=True)
    book.show("0000000041", "other", 0.0, date=NEXT)
    book.show("0000000042", "other", 0.0, date=NEXT)
    assert await book.ends.settle(NEXT, NEXT, (book.rows, None)) == []
    assert await book.tracker.get("u0") is None


async def test_a_number_received_by_an_unrevived_order_is_never_attached(
    book: Book,
) -> None:
    """되살리지 못한 주문이 받은 번호는 지난 날에도 다른 주문에 가지 않는다."""

    async def only_u0(_: str, order_id: str) -> bool:
        return order_id == "u0"

    book.tracker._may_revive = only_u0
    store = book.tracker.submissions
    await book.lose("u0", "a", 0)
    own = replace(book.submission("n0", "a", 5), broker_order_id="0000000020")
    await store.save(own)
    store._left["n0"] = own
    book.show("0000000020", "n0", 4.0)
    book.manual.advance(ONE_DAY)  # type: ignore[attr-defined]
    assert await book.ends.settle(DAY, NEXT, (book.rows, None)) == []
    assert await book.tracker.get("u0") is None


async def test_the_last_look_waits_for_an_order_that_is_still_being_sent(
    book: Book,
) -> None:
    """그 날의 보내는 중인 주문이 남은 동안에도 끝낸 주문의 행을 지우지 않는다."""
    store = book.tracker.submissions
    await book.lose("u0", "a", 0)
    await store.end(["u0"], clock.now(TEN.tzinfo).isoformat(), ())
    await store.record(book.submission("s0", "a", 5))
    book.manual.advance(ONE_DAY)  # type: ignore[attr-defined]
    await book.ends.settle(DAY, NEXT, ([], None))
    assert [o.order_id for o in store.left("acc")] == ["u0"]
    store.finish("s0", alive=False, number=None)
    await book.ends.settle(DAY, NEXT, ([], None))
    assert store.left("acc") == []


async def test_a_fill_of_an_ended_order_is_told_on_the_same_day(book: Book) -> None:
    """그 날에 끝낸 주문의 체결은 날이 지나기를 기다리지 않고 알린다."""
    store = book.tracker.submissions
    await book.lose("u0", "a", 0)
    await store.end(["u0"], clock.now(TEN.tzinfo).isoformat(), ())
    book.show("0000000010", "u0", 4.0)
    assert await book.ends.settle(DAY, DAY, (book.rows, None)) == []
    assert [n.title for n in book.heard] == [APPEARED]


@pytest.mark.parametrize("ended", ["market", "limit"])
async def test_an_ended_order_does_not_hold_another_unknown_order_forever(
    book: Book, ended: str
) -> None:
    """끝낸 주문 때문에만 가를 수 없는 주문은, 날이 지나면 붙지 않고 알리며 끝난다."""
    store = book.tracker.submissions
    kinds = {"market": None, "limit": 100.0}
    for i, kind in enumerate([ended, *(kinds.keys() - {ended})]):
        given = book.submission(f"u{i}", "ab"[i], i)
        await store.record(replace(given, order_type=kind, price=kinds[kind]))
        await store.close(f"u{i}", alive=True, number=None)
        store.finish(f"u{i}", alive=True, number=None, told=True)
    await store.end(["u0"], clock.now(TEN.tzinfo).isoformat(), ())
    price = {} if ended == "market" else {"order_price": 0.0}
    book.show("0000000010", "u1", 4.0, **price)
    book.manual.advance(ONE_DAY)  # type: ignore[attr-defined]
    for _ in range(4):
        assert await book.ends.settle(DAY, NEXT, (book.rows, None)) == []
    assert store.unknown("acc") == []
    assert APPEARED in [n.title for n in book.heard]


async def test_without_a_dated_proof_the_other_order_is_not_ended(book: Book) -> None:
    """날짜의 기준의 근거가 없으면 이력으로 끝내지 않는다. 끝낸 주문을 빼도 같다."""
    book.ends._dated = lambda: False
    store = book.tracker.submissions
    for i, kind in enumerate(("market", "limit")):
        given = book.submission(f"u{i}", "ab"[i], i)
        price = 100.0 if i else None
        await store.record(replace(given, order_type=kind, price=price))
        await store.close(f"u{i}", alive=True, number=None)
        store.finish(f"u{i}", alive=True, number=None, told=True)
    await store.end(["u0"], clock.now(TEN.tzinfo).isoformat(), ())
    book.show("0000000010", "u1", 4.0)
    book.manual.advance(ONE_DAY)  # type: ignore[attr-defined]
    await book.ends.settle(DAY, NEXT, (book.rows, None))
    assert [o.order_id for o in store.unknown("acc")] == ["u1"]


async def test_several_bots_behind_an_ended_order_end_as_before(book: Book) -> None:
    """끝낸 주문을 빼도 봇이 여럿이면 붙이지 않고 알리며 끝낸다."""
    store = book.tracker.submissions
    for i, bot in enumerate("abc"):
        given = book.submission(f"u{i}", bot, i)
        kind = {"order_type": "limit" if i else "market"}
        await store.record(replace(given, price=100.0 if i else None, **kind))
        await store.close(f"u{i}", alive=True, number=None)
        store.finish(f"u{i}", alive=True, number=None, told=True)
    await store.end(["u0"], clock.now(TEN.tzinfo).isoformat(), ())
    book.show("0000000010", "u1", 4.0)
    book.manual.advance(ONE_DAY)  # type: ignore[attr-defined]
    for _ in range(3):
        assert await book.ends.settle(DAY, NEXT, (book.rows, None)) == []
    assert store.unknown("acc") == []


async def test_an_ended_order_with_a_reservation_waits_silently_for_the_others(
    book: Book,
) -> None:
    """가를 수 없는 주문이 남은 동안 예약이 남은 끝낸 주문은 알리지 않는다."""
    store = book.tracker.submissions

    async def bound(orders: object) -> set[str]:
        return {"u0"} & set(orders)  # type: ignore[call-overload]

    store.reserved = bound  # type: ignore[method-assign]
    for i, kind in enumerate(("limit", "market", "limit")):
        given = book.submission(f"u{i}", "abb"[i], i)
        price = 100.0 if kind == "limit" else None
        symbol = given.symbol if i else "000660"
        await store.record(replace(given, symbol=symbol, order_type=kind, price=price))
        await store.close(f"u{i}", alive=True, number=None)
        store.finish(f"u{i}", alive=True, number=None, told=True)
    await store.end(["u0"], clock.now(TEN.tzinfo).isoformat(), ())
    book.show("0000000010", "u1", 4.0)
    book.manual.advance(ONE_DAY)  # type: ignore[attr-defined]
    for _ in range(8):
        await book.ends.settle(DAY, NEXT, (book.rows, None))
        book.manual.advance(7 * 3600.0)  # type: ignore[attr-defined]
    assert {o.order_id for o in store.unknown("acc")} == {"u1", "u2"}
    assert not any("u0" in n.message for n in book.heard)
    await store.end(["u1", "u2"], clock.now(TEN.tzinfo).isoformat(), ())
    await book.ends.settle(DAY, NEXT, (book.rows, None))
    assert any("u0" in n.message for n in book.heard)


async def test_an_empty_row_of_an_ended_order_is_not_told_as_a_fill(book: Book) -> None:
    """그 날에 끝낸 주문의 행이 체결 없이 먼저 보여도, 알림은 체결이 생긴 때 난다."""
    store = book.tracker.submissions
    await book.lose("u0", "a", 0)
    await store.end(["u0"], clock.now(TEN.tzinfo).isoformat(), ())
    book.show("0000000010", "u0", 0.0)
    assert await book.ends.settle(DAY, DAY, (book.rows, None)) == []
    assert book.heard == []
    book.rows.clear()
    book.show("0000000010", "u0", 4.0)
    assert await book.ends.settle(DAY, DAY, (book.rows, None)) == []
    assert [n.title for n in book.heard] == [APPEARED]


@pytest.mark.parametrize("beside", [False, True], ids=["홀로", "끝낸 주문의 곁"])
async def test_an_order_that_cannot_attach_ends_on_the_first_look(
    book: Book, beside: bool
) -> None:
    """끝낸 주문이 곁에 있어도, 붙일 수 없는 체결된 주문은 첫 폴에 알리고 끝난다."""

    async def refunded(*_: str) -> bool:
        return False

    book.tracker._may_revive = refunded
    store = book.tracker.submissions
    await book.lose("u1", "b", 1)
    if beside:
        given = replace(book.submission("u0", "a"), order_type="market", price=None)
        await store.record(given)
        await store.close("u0", alive=True, number=None)
        store.finish("u0", alive=True, number=None, told=True)
        await store.end(["u0"], clock.now(TEN.tzinfo).isoformat(), ())
    book.show("0000000010", "u1", 4.0)
    book.manual.advance(ONE_DAY)  # type: ignore[attr-defined]
    assert await book.ends.settle(DAY, NEXT, (book.rows, None)) == []
    assert store.unknown("acc") == []
    assert APPEARED in [n.title for n in book.heard]
