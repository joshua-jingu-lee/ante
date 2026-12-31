"""답을 잃은 주문에 붙는 행을 증권사의 사실과 견준 표 (#3945 W1, 스펙 18 4.6절과 4.7절).

추적기와 제출 기록과 DB가 실제이고 이력의 행만 짓는다. 행마다 누가 낸 주문인지를 따로
들고, 재료를 읽는 자리마다 같은 조건의 다른 주문의 접수와 모름과 끝을 끼운다.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, timedelta
from itertools import product
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from ante.broker.exceptions import IncompleteListError
from ante.broker.fill_rows import SeenRow
from ante.broker.unanswered_orders import UnansweredOrders
from ante.broker.unfinished_lists import NAMELESS_FILLS
from ante.core import clock
from ante.core.database import Database
from ante.eventbus.events import NotificationEvent, OrderSubmittedEvent
from ante.trade.order_submissions import Submission, _Sending
from ante.trade.order_tracker import OrderTracker
from tests.conftest import ManualClock
from tests.unit._stop_limit_rig import KST, TEN
from tests.unit._submission_match_rig import DAY, NEXT, row

HUMAN, CHANGE, RIVAL, TRACKED = (
    "사람",
    "우리의 취소",
    "보내는 중이던 주문",
    "추적된 주문",
)
OURS = ("u0", "u1")

LONE = (("a", "1"), ("a", "0"))
TWINS = tuple((b, f) for b in ("aa", "ab") for f in ("11", "10", "01", "00"))
"봇의 이름을 이은 글과, 주문마다 증권사에 있는지."
FILLED = (0.0, 4.0, 10.0)
BESIDE = (
    "없음",
    "사람의 같은 주문",
    "수량이 다름",
    "가격이 다름",
    "번호 없는 체결",
    "추적된 주문의 행",
    "앱의 정정",
)
TOUCHED = ("없음", "손대지 않은 열린 주문", "취소한 주문", "정정한 주문", "체결된 주문")
"""그 날의 같은 조건의 추적된 주문. 취소하거나 정정했으면 표시가 빈 그 행도 온다."""
SPOTS = ("번호를 읽은 뒤", "손댄 주문을 읽은 뒤", "번호를 다시 본 뒤", "쓰기의 앞")
TURNS = ("접수됨", "모르게 됨", "거부됨")


class Cell(NamedTuple):
    bots: str
    accepted: str
    filled: float
    beside: str = BESIDE[0]
    touched: str = TOUCHED[0]
    today: str = NEXT
    dated: bool = True
    spot: str = ""
    turn: str = ""


@dataclass
class Book:
    """칸 하나의 추적기와 이력."""

    db: Database
    tracker: OrderTracker
    ends: UnansweredOrders
    rows: list[SeenRow] = field(default_factory=list)
    owner: dict[str, str] = field(default_factory=dict)
    heard: list[Any] = field(default_factory=list)

    def submission(self, order_id: str, bot: str, sent: int = 0) -> Submission:
        at = (TEN + timedelta(seconds=sent)).isoformat()
        given = (order_id, "acc", bot, "s", "005930", "buy", "limit", 10.0, 100.0)
        return Submission(*given, None, "KRX", at, DAY)

    def show(self, number: str, owner: str, filled: float, **over: Any) -> None:
        self.owner[number] = owner
        self.rows.append(row(number, filled_quantity=filled, **over))

    async def lose(self, order_id: str, bot: str, sent: int) -> None:
        """답을 잃고 실패의 통보까지 마친 주문."""
        store = self.tracker.submissions
        await store.record(self.submission(order_id, bot, sent))
        await store.close(order_id, alive=True, number=None)
        store.finish(order_id, alive=True, number=None, told=True)

    async def track(self, order_id: str, number: str, bot: str = "a") -> None:
        given = self.submission(order_id, bot)
        await self.tracker.open(
            order_id=order_id, account_id="acc", bot_id=bot, strategy_id="s",
            broker_order_id=number, symbol=given.symbol, side="buy",
            order_type="limit", ordered_qty=10.0, submitted_date=DAY,
            submitted_at=given.submitted_at, order_price=100.0,
        )  # fmt: skip

    async def turn(self, how: str) -> None:
        """보내는 중이던 주문이 그 사이에 끝난다."""
        store = self.tracker.submissions
        if how == "접수됨":
            await self.track(RIVAL, "0000000050", "b")
        elif how == "모르게 됨":
            store.finish(RIVAL, alive=True, number=None)
        else:
            store.finish(RIVAL, alive=False, number=None)


async def _yes(*_: str) -> bool:
    return True


async def opened(path: Path, dated: bool) -> Book:
    db = Database(str(path))
    await db.connect()
    tracker = OrderTracker(db, day_zone=lambda _: KST, may_revive=_yes)
    await tracker.initialize()
    ends = UnansweredOrders(
        "acc", tracker, None, lambda symbol, _: symbol, None, lambda: dated
    )
    book = Book(db, tracker, ends)

    async def send(told: Any) -> None:
        book.heard.append(told)

    ends._send = send
    return book


async def arranged(book: Book, cell: Cell) -> frozenset[str] | None:
    """칸의 주문과 행. 번호 없는 체결의 종목을 준다."""
    tracker = book.tracker
    if cell.beside == "추적된 주문의 행":
        await book.track("known", "0000000031")
        book.show("0000000031", TRACKED, 4.0)
    elif cell.beside == "사람의 같은 주문":
        book.show("0000000005", HUMAN, cell.filled)
    elif cell.beside == "수량이 다름":
        book.show("0000000005", HUMAN, 4.0, quantity=9.0)
    elif cell.beside == "가격이 다름":
        book.show("0000000005", HUMAN, 4.0, order_price=99.0)
    elif cell.beside == "앱의 정정":
        book.show("0000000005", HUMAN, 4.0, original_order_id="0000000077")
    if cell.touched != TOUCHED[0]:
        await book.track("touched", "0000000040")
        book.show("0000000040", TRACKED, 0.0)
    if cell.touched == "취소한 주문":
        await tracker.mark_terminal("touched", "cancelled")
        book.show("0000000041", CHANGE, 0.0)
    elif cell.touched == "정정한 주문":
        assert await tracker.begin_modify("touched")
        tracker.end_modify("touched")
        book.show("0000000041", CHANGE, 0.0)
    elif cell.touched == "체결된 주문":
        await book.db.execute(
            "UPDATE order_tracker SET status = 'filled' WHERE order_id = 'touched'"
        )
    for at, (bot, fact) in enumerate(zip(cell.bots, cell.accepted)):
        await book.lose(f"u{at}", bot, at)
        if fact == "1":
            filled = 10.0 - cell.filled if at and cell.filled % 10 else cell.filled
            book.show(f"000000001{at}", f"u{at}", filled)
    if cell.spot:
        store = tracker.submissions
        sent = book.submission(RIVAL, "b", 9)
        await store.save(sent)
        store._sending[RIVAL] = _Sending(sent, _Done())  # type: ignore[arg-type]
        refused = cell.turn == "거부됨"
        over = {"rejected_quantity": 10.0} if refused else {}
        book.show("0000000050", RIVAL, 0.0 if refused else cell.filled, **over)
    return frozenset({"005930"}) if cell.beside == "번호 없는 체결" else None


class _Done:
    """마친 적기."""

    def done(self) -> bool:
        return True

    def cancelled(self) -> bool:
        return False

    def result(self) -> bool:
        return True


def interleave(book: Book, cell: Cell) -> list[str]:
    """그 자리에 처음 닿으면 보내는 중이던 주문이 끝난다. 닿은 자리를 준다."""
    tracker: Any = book.tracker
    fired: list[str] = []
    spots = {"numbers_on": [SPOTS[0], SPOTS[2]], "sent_on": [SPOTS[1]]}
    spots["_revivable"] = [SPOTS[3]]

    def around(name: str) -> Any:
        real = getattr(tracker, name)

        async def asked(*given: Any) -> Any:
            answer = await real(*given)
            here = spots[name].pop(0) if spots[name] else ""
            if here and here == cell.spot:
                fired.append(here)
                await book.turn(cell.turn)
            return answer

        return asked

    for name in spots:
        setattr(tracker, name, around(name))
    return fired


class Seen(NamedTuple):
    pairs: dict[str, str]
    "붙은 주문마다 그 번호의 실제 주인."
    ended: set[str]
    titles: list[str]


async def walked(path: Path, cell: Cell) -> Seen:
    """그 날의 답 하나를 본 뒤의 상태. 어디서나 지켜야 할 것도 여기서 본다."""
    book = await opened(path, cell.dated)
    try:
        nameless = await arranged(book, cell)
        error = None
        if nameless:
            error = IncompleteListError("없음", query=NAMELESS_FILLS, received=[])
            error.nameless = nameless
        fired = interleave(book, cell) if cell.spot else []
        rows = [replace(r) for r in book.rows]
        attached = await book.ends.settle(DAY, cell.today, (rows, error))
        reached = cell.spot in ("", *SPOTS[:2]) or bool(fired)
        assert reached or not attached, cell
        records = await book.db.fetch_all("SELECT * FROM order_tracker")
        kept = await book.db.fetch_all("SELECT * FROM order_submissions")
        numbers = {r["order_id"]: r["broker_order_id"] for r in records}
        pairs = {i: book.owner[numbers[i]] for i in OURS if i in numbers}
        assert set(pairs) == set(attached), cell
        assert len(set(numbers.values())) == len(numbers), (cell, "한 행이 둘에")
        for left in kept:
            own = numbers.get(left["order_id"])
            assert left["broker_order_id"] == own, (cell, "남의 번호")
        submitted = [e for e in book.heard if isinstance(e, OrderSubmittedEvent)]
        assert [e.order_id for e in submitted] == list(attached), cell
        assert all(e.broker_order_id == numbers[e.order_id] for e in submitted)
        titles = [n.title for n in book.heard if isinstance(n, NotificationEvent)]
        ended = {left["order_id"] for left in kept if left["absent_at"]}
        return Seen(pairs, ended, titles)
    finally:
        await book.db.close()


def attaches(cell: Cell) -> int:
    """따로 적은 답: 붙어야 하는 주문의 수."""
    over = cell.today != DAY
    fills = [
        10.0 - cell.filled if at and cell.filled % 10 else cell.filled
        for at, fact in enumerate(cell.accepted)
        if fact == "1"
    ]
    if cell.beside == "사람의 같은 주문":
        fills.append(cell.filled)
    if cell.touched in ("취소한 주문", "정정한 주문"):
        fills.append(0.0)
    counted = [f for f in fills if f or not over]
    touched = cell.touched != TOUCHED[0] or cell.beside == "추적된 주문의 행"
    if not cell.dated or cell.beside == "번호 없는 체결":
        return 0
    if touched and 0.0 in counted:
        return 0
    one_bot = len(set(cell.bots)) == 1
    return len(counted) if one_bot and len(counted) <= len(cell.bots) else 0


async def _table(folder: Path, cells: list[Cell]) -> dict[Cell, Seen]:
    manual = ManualClock(TEN)
    found = {}
    with clock.use_clock(manual):
        for at, cell in enumerate(cells):
            found[cell] = await walked(folder / f"{at}.db", cell)
    return found


PLAIN = [
    Cell(*group, filled, beside, touched, today, dated)
    for group, filled, beside, touched, today, dated in product(
        (*LONE, *TWINS), FILLED, BESIDE, TOUCHED, (DAY, NEXT), (True, False)
    )
]


@pytest.mark.parametrize("touched", TOUCHED)
async def test_a_row_goes_to_its_own_order_or_to_none(
    tmp_path: Path, touched: str
) -> None:
    """남의 체결이 붙는 칸은 사람의 같은 조건의 주문뿐이다(받아들이는 대가)."""
    cells = [cell for cell in PLAIN if cell.touched == touched]
    found = await _table(tmp_path, cells)
    wrong: Counter[tuple[str, str]] = Counter()
    for cell, seen in found.items():
        assert len(seen.pairs) == attaches(cell), cell
        if cell.today == DAY or not cell.dated:
            assert not seen.ended, cell
        for order_id, owner in seen.pairs.items():
            if owner != order_id and owner not in OURS:
                wrong[owner, cell.beside] += 1
    assert set(wrong) <= {(HUMAN, "사람의 같은 주문")}


async def test_the_ends_of_before_that_now_attach_are_a_closed_list(
    tmp_path: Path,
) -> None:
    """지난 날에 끝내던 주문이 붙는 것은 조건이 모두 선 칸에서만이다."""
    cells = [c for c in PLAIN if c.today == NEXT]
    found = await _table(tmp_path, cells)
    attached = {cell for cell, seen in found.items() if seen.pairs}
    for cell in attached:
        assert cell.dated and cell.filled and len(set(cell.bots)) == 1
        assert cell.beside != "번호 없는 체결"
        assert "1" in cell.accepted or cell.beside == "사람의 같은 주문"
    human = [c for c in attached if HUMAN in found[c].pairs.values()]
    assert {cell.beside for cell in human} == {"사람의 같은 주문"}
    assert (len(cells), len(attached), len(human)) == (2100, 240, 40)


MOVED = [
    Cell(*group, filled, today=today, spot=spot, turn=turn)
    for group, filled, today, spot, turn in product(
        (*LONE, ("aa", "11"), ("aa", "10")), FILLED, (DAY, NEXT), SPOTS, TURNS
    )
]


async def test_an_order_that_moves_between_the_reads_loses_no_row(
    tmp_path: Path,
) -> None:
    """보내는 중이던 주문의 행은 그것이 어느 사이에 끝나도 다른 주문에 붙지 않는다."""
    found = await _table(tmp_path, MOVED)
    for cell, seen in found.items():
        assert RIVAL not in seen.pairs.values(), cell
        assert not seen.pairs or cell.turn == "거부됨", cell
        assert not seen.ended or cell.turn == "거부됨", cell
        if cell.turn == "접수됨":
            assert not any("가르지 못함" in t for t in seen.titles), cell


def test_the_clock_is_the_one_of_the_day() -> None:
    assert (TEN + timedelta(days=1)).astimezone(KST).strftime("%Y%m%d") == NEXT
    assert TEN.astimezone(KST).strftime("%Y%m%d") == DAY
    assert TEN.tzinfo is UTC


async def test_a_number_that_cannot_be_written_is_not_left_on_the_record(
    tmp_path: Path,
) -> None:
    """다음 날 정정으로 난 번호가 그 날의 행과 같다. 추적에 적히지 않고 끝난다."""
    manual = ManualClock(TEN)
    with clock.use_clock(manual):
        book = await opened(tmp_path / "taken.db", True)
        try:
            await book.lose("u0", "a", 0)
            await book.track("other", "0000000040")
            manual.advance(24 * 3600.0)
            assert await book.tracker.begin_modify("other")
            book.tracker.end_modify("other")
            assert await book.tracker.finish_modify("other", "0000000010")
            book.show("0000000010", "u0", 4.0)
            assert await book.ends.settle(DAY, NEXT, (book.rows, None)) == []
            [left] = await book.db.fetch_all("SELECT * FROM order_submissions")
            assert (left["broker_order_id"], bool(left["absent_at"])) == (None, True)
            assert await book.tracker.get("u0") is None
        finally:
            await book.db.close()


@pytest.mark.parametrize("today", [DAY, NEXT], ids=["그 날", "다음 날"])
@pytest.mark.parametrize("bots", ["aa", "ab"])
async def test_numbered_orders_are_not_weighed_against_each_other_on_their_day(
    tmp_path: Path, bots: str, today: str
) -> None:
    """번호를 받은 모르는 주문은 그 날에는 그 번호의 행이 저의 것이라 가를 것이 없다.

    번호 없는 주문은 남은 행 하나에 붙는다. 지난 날의 알림은 고치기 전과 같다."""
    manual = ManualClock(TEN)
    with clock.use_clock(manual):
        book = await opened(tmp_path / "numbered.db", True)
        store = book.tracker.submissions
        try:
            for i, bot in enumerate(bots):
                sent = replace(
                    book.submission(f"n{i}", bot, i), broker_order_id=f"000000002{i}"
                )
                await store.save(sent)
                store._left[f"n{i}"] = sent
                book.show(f"000000002{i}", f"n{i}", 4.0)
            answer = (book.rows, None)
            assert await book.ends.settle(DAY, today, answer) == []
            titles = [n.title for n in book.heard]
            assert (titles == []) is (today == DAY)
            if today == DAY:
                await book.lose("u0", "a", 5)
                book.show("0000000010", "u0", 4.0)
                answer = (book.rows, None)
                assert await book.ends.settle(DAY, today, answer) == ["u0"]
        finally:
            await book.db.close()
