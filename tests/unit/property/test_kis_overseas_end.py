"""살아 있는 해외의 주문은 임의의 일의 열에서 취소로 읽히지 않는다 (#3965).

가짜 증권사는 실제의 상태와 목록이 보여 주는 상태를 따로 갖는다. 목록의 행마다 늦음이
다르고 빠진 행도 있다. 살아 있는 주문의 남은 수량을 0으로 보일 수도 있다. 취소의 행의
「완료」만은 이루어진 뒤에 적는다(그 앞에 적는 것은 스펙의 대가의 첫째다). 주문은 현지의
하루를 넘겨 살지 않고, 넘겨 사는 세계는 따로 본다. 행은 실제의 읽는 함수를 지난다.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from ante.broker.exceptions import IncompleteListError
from ante.broker.kis_overseas_end import cancel_ended
from ante.broker.kis_response import KISOverseasOrderRow
from ante.core import clock
from ante.core.fill_report import order_number_key
from tests.conftest import ManualClock
from tests.unit.kis_overseas_orders import CUTS, Orders, cut, fill_row

DAYS = ("20261228", "20261229", "20261230", "20261231")
SIZE = 10
DONE, SENT, REFUSED = "완료", "전송", "거부"

Cells = dict[str, Any]


@dataclass
class Book:
    """증권사의 장부. ``shown`` 은 번호와 날짜마다 그동안 적힌 행의 모든 꼴이다."""

    alive: dict[tuple[str, str], int] = field(default_factory=dict)
    filled: dict[tuple[str, str], int] = field(default_factory=dict)
    shown: dict[tuple[str, str], list[Cells]] = field(default_factory=dict)
    waiting: list[tuple[tuple[str, str], tuple[str, str]]] = field(default_factory=list)
    overnight: bool = False
    day: int = 0
    issued: int = 0
    cancelled: set[tuple[str, str]] = field(default_factory=set)
    ended_by: dict[tuple[str, str], str] = field(default_factory=dict)

    def key(self) -> tuple[str, str]:
        """새 번호. 날마다 1부터 다시 쓴다."""
        self.issued += 1
        return f"{self.issued:010d}", DAYS[self.day]

    def write(self, key: tuple[str, str], left: int, filled: int, **more: Any) -> None:
        number, day = key
        base = self.shown.get(key, [{}])[-1]
        given = {"orgn_odno": "", "rjct_rson": "", "prcs_stat_name": SENT, **base}
        cells = fill_row(number, SIZE, filled, left)
        kept = {
            name: given[name] for name in given if name not in cells or name in KEPT
        }
        self.shown.setdefault(key, []).append(
            {**cells, **kept, "ord_dt": day, **more},
        )

    def place(self) -> None:
        key = self.key()
        self.alive[key], self.filled[key] = SIZE, 0
        self.write(key, SIZE, 0)
        self.write(key, SIZE, 0, prcs_stat_name=DONE)

    def fill(self, key: tuple[str, str], count: int) -> None:
        count = min(count, self.alive[key])
        self.alive[key] -= count
        self.filled[key] += count
        self.write(key, self.alive[key], self.filled[key], prcs_stat_name=DONE)
        if not self.alive[key]:
            del self.alive[key]

    def ask_cancel(self, key: tuple[str, str]) -> None:
        sent = self.key()
        self.write(sent, 0, 0, rvse_cncl_dvsn="02", orgn_odno=key[0])
        self.waiting.append((sent, key))

    def settle(self, accept: bool) -> None:
        """앞서 보낸 취소 하나를 끝낸다. 죽은 주문의 취소는 거부다."""
        if not self.waiting:
            return
        sent, key = self.waiting.pop(0)
        if accept and key in self.alive:
            del self.alive[key]
            self.cancelled.add(key)
            self.ended_by[key] = sent[0]
            self.write(key, 0, self.filled[key], prcs_stat_name=DONE)
            self.write(sent, 0, 0, prcs_stat_name=DONE)
        else:
            self.write(sent, 0, 0, prcs_stat_name=REFUSED, rjct_rson="주문 없음")

    def change(self, key: tuple[str, str], old_left: int) -> None:
        """앱의 정정. 새 번호로 살고 옛 번호의 행의 모습은 모른다."""
        left = self.alive.pop(key)
        new = self.key()
        self.alive[new], self.filled[new] = left, SIZE - left
        self.write(key, old_left, self.filled[key], prcs_stat_name=DONE)
        self.write(new, left, SIZE - left, rvse_cncl_dvsn="01", orgn_odno=key[0])
        self.write(new, left, SIZE - left, prcs_stat_name=DONE)

    def blur(self, key: tuple[str, str]) -> None:
        """살아 있는 주문의 남은 수량을 0으로 적는다."""
        self.write(key, 0, self.filled[key], prcs_stat_name=DONE)

    def sleep(self) -> None:
        """현지의 하루가 바뀐다. 번호는 다시 1부터다."""
        self.day, self.issued = self.day + 1, 0
        if not self.overnight:
            self.alive.clear()

    def refuse(self, key: tuple[str, str]) -> None:
        del self.alive[key]
        self.write(
            key, 0, self.filled[key], prcs_stat_name=REFUSED, rjct_rson="잔고 부족"
        )


KEPT = {"rvse_cncl_dvsn", "orgn_odno", "prcs_stat_name", "rjct_rson"}
STEPS = (
    "place",
    "blur",
    "fill",
    "cancel",
    "accept",
    "deny",
    "change",
    "refuse",
    "night",
)


def played(draw: Any, overnight: bool = False) -> Book:
    book = Book(overnight=overnight)
    book.place()
    if overnight:
        book.sleep()
        book.place()
    for step in draw(st.lists(st.sampled_from(STEPS), max_size=14)):
        living = sorted(book.alive)
        if step == "place":
            book.place()
        elif step in ("accept", "deny"):
            book.settle(step == "accept")
        elif step == "night" and book.day < len(DAYS) - 1:
            book.sleep()
        elif living and step != "night":
            key = draw(st.sampled_from(living))
            if step == "fill":
                book.fill(key, draw(st.integers(1, SIZE)))
            elif step == "blur":
                if not overnight or key[1] == DAYS[0]:
                    book.blur(key)
            elif step == "cancel":
                book.ask_cancel(key)
            elif step == "change":
                book.change(key, draw(st.sampled_from((0, SIZE))))
            else:
                book.refuse(key)
    return book


def read(cells: Cells) -> KISOverseasOrderRow:
    found = KISOverseasOrderRow.from_row(cells)
    assert found is not None
    return found


@st.composite
def markets(
    draw: Any, overnight: bool = False
) -> tuple[Book, list[KISOverseasOrderRow]]:
    """장부와, 행마다 다른 때의 꼴로 보인 목록. 밤을 넘기는 세계에는 빠진 행이 없다."""
    book = played(draw, overnight)
    rows = []
    for versions in book.shown.values():
        late = draw(st.integers(0, len(versions) - overnight))
        if late < len(versions):
            rows.append(read(versions[-1 - late]))
    return book, draw(st.permutations(rows))


@given(markets())
def test_a_living_order_is_never_read_as_cancelled(
    market: tuple[Book, list[KISOverseasOrderRow]],
) -> None:
    book, rows = market
    for order in rows:
        if (order.order_id, order.order_date) in book.alive:
            assert not cancel_ended(order, rows)


@settings(max_examples=600)
@given(markets())
def test_only_an_order_that_was_cancelled_is_read_as_cancelled(
    market: tuple[Book, list[KISOverseasOrderRow]],
) -> None:
    """주문이 하루를 넘겨 살지 않는 세계다. 체결됐거나 정정됐거나 만료된 것도 아니다."""
    book, rows = market
    for order in rows:
        if by := cancel_ended(order, rows):
            key = (order.order_id, order.order_date)
            assert key in book.cancelled
            assert by == {order_number_key(book.ended_by[key])}


@settings(max_examples=600)
@given(markets(overnight=True))
def test_an_order_that_lives_over_the_night_is_not_read_as_cancelled(
    market: tuple[Book, list[KISOverseasOrderRow]],
) -> None:
    """주문이 하루를 넘겨 살고 번호가 날마다 다시 쓰이는 세계.

    남은 수량을 앞서 0으로 보이는 것은 첫날의 주문뿐이다. 뒷날의 주문까지 그러면 스펙의
    전제(주문은 현지의 하루를 넘겨 살지 않는다)가 틀리는 때이고, 그 칸은
    ``test_an_order_that_outlives_its_day_lends_its_cancel_to_todays`` 가
    잠근다.
    """
    book, rows = market
    for order in rows:
        if (order.order_id, order.order_date) in book.alive:
            assert not cancel_ended(order, rows)


@given(st.integers(0, SIZE - 1), st.booleans())
def test_a_settled_cancel_is_read(filled: int, overnight: bool) -> None:
    """늦지 않은 목록에서는 같은 날의 취소를 읽는다. 위의 속성의 닻이다.

    밤을 넘긴 취소는 이루어졌어도 읽지 않는다."""
    book = Book()
    book.place()
    [key] = book.alive
    if filled:
        book.fill(key, filled)
    if overnight:
        book.day, book.issued = 1, 5
    book.ask_cancel(key)
    before = [read(versions[-1]) for versions in book.shown.values()]
    assert not cancel_ended(before[0], before)
    book.settle(True)
    after = [read(versions[-1]) for versions in book.shown.values()]
    sent = order_number_key(after[1].order_id)
    first = set() if overnight else {sent}
    assert [cancel_ended(row, after) for row in after] == [first, set()]


UNKNOWN = {
    "prcs_stat_name": st.none() | st.text().filter(lambda t: t.strip() != DONE),
    "rjct_rson": st.none() | st.text().filter(lambda t: t.strip() != ""),
    "orgn_odno": st.none(),
    "rvse_cncl_dvsn": st.none(),
}


@given(st.data())
def test_an_unknown_cell_is_never_a_cancel(data: st.DataObject) -> None:
    """원주문의 행이나 취소의 행에서 판정이 읽는 칸 하나라도 모르면 취소가 아니다."""
    known = {
        "orgn_odno": "",
        "prcs_stat_name": DONE,
        "rjct_rson": "",
        "ord_dt": DAYS[0],
    }
    first = {**fill_row("0000000001", SIZE, 0, 0), **known}
    second = {
        **fill_row("0000000008", SIZE, 0, 0),
        **known,
        "rvse_cncl_dvsn": "02",
        "orgn_odno": "0000000001",
    }
    order, sent = read(first), read(second)
    assert cancel_ended(order, [order, sent]) == {"8"}
    target = data.draw(st.sampled_from((first, second)))
    name = data.draw(st.sampled_from(sorted(UNKNOWN)))
    value = data.draw(UNKNOWN[name])
    if value is None:
        del target[name]
    else:
        target[name] = value
    order, sent = read(first), read(second)
    assert not cancel_ended(order, [order, sent])


@pytest.mark.parametrize("shape", CUTS)
@given(book=st.composite(played)(), at=st.integers(0, 20))
def test_a_list_cut_short_never_answers(shape: str, book: Book, at: int) -> None:
    rows = [versions[-1] for versions in book.shown.values()]
    lots = [rows[:at], rows[at:]] if 0 < at < len(rows) else [rows]
    with clock.use_clock(ManualClock(datetime(2026, 12, 29, 1, 0, tzinfo=UTC))):
        orders = Orders(cut(shape, 20, *lots))
        with pytest.raises(IncompleteListError):
            asyncio.run(orders.adapter.cancel_ends(DAYS[0]))
