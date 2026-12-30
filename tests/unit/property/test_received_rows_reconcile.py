"""받은 행의 대사의 속성 (#3958, 스펙 trade/03-07 「끝까지 오지 않은 보유」).

외부의 매매, 자기 주문의 제출과 체결과 취소, 폴, 대사, 날의 바뀜의 임의의 열을 실제
어댑터와 추적과 폴러와 대사에 태우고, 제품을 읽지 않는 모형과 견준다. 모형은 증권사의
실제 수량, 주문마다의 반영된 체결, 지금의 규칙의 장부, #3933의 앞의 규칙의 장부, 고치지
않은 장부를 든다. 대사의 한 회와 폴의 한 회는 겹치지 않는다.
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from ante.core import clock
from tests.unit._received_rows_table import DAY, FILLER, HELD, NEW, SIZE, Bench, bench
from tests.unit._stop_limit_rig import SYMBOL, Hands
from tests.unit._unfinished_rig import NO_KEYS

SYMBOLS = (SYMBOL, NEW)
WHOLE, CUT, FAILED = "whole", "cut", "failed"


@dataclass
class Order:
    """모형의 주문 하나. ``gone`` 은 #3933의 앞의 규칙에서 만료된 날이다."""

    number: str
    symbol: str
    side: str
    day: int
    filled: float = 0.0
    applied: float = 0.0
    status: str = "open"
    ended: int = -1
    gone: int | None = None

    @property
    def left(self) -> float:
        return SIZE - self.applied


@dataclass
class Model:
    """제품을 읽지 않는 장부 셋과 주문."""

    actual: dict[str, float] = field(default_factory=lambda: {SYMBOL: HELD, NEW: 0.0})
    book: dict[str, float] = field(default_factory=lambda: {SYMBOL: HELD, NEW: 0.0})
    old: dict[str, float] = field(default_factory=dict)
    untouched: dict[str, float] = field(default_factory=dict)
    orders: list[Order] = field(default_factory=list)
    today: int = 0
    since: int = -1
    whole: bool = True
    cut: bool = False
    last_whole_day: int = -1
    last_answered_day: int = -1
    read_day: int = 0
    asked_day: int = -1
    unread: list[Order] = field(default_factory=list)
    rested: set[str] = field(default_factory=set)
    late: set[str] = field(default_factory=set)
    guarded: set[str] = field(default_factory=set)

    # ── 폴 ──

    def _asked(self, order: Order, ended: int, last: int) -> bool:
        """폴이 그 주문을 열린 것이나 늦은 체결의 감시 대상으로 읽는지."""
        if ended < 0:
            return order.status == "open"
        recent = ended == self.today or (ended == self.today - 1 and last != self.today)
        return order.status != "filled" and order.left > 0 and recent

    def _lapsed(self) -> None:
        """읽은 날부터 끝났고 읽지 못한 채 감시의 창을 지난 주문을 보류한다."""

        def start(day: int) -> int:
            return day if self.last_whole_day == day else day - 1

        self.unread += [
            o
            for o in self.orders
            if o.status in ("cancelled", "expired")
            and o.left > 0
            and start(self.read_day) <= o.ended < start(self.today)
            and o not in self.unread
        ]

    def _ask_apart(self) -> None:
        """온전한 폴의 끝에 못 읽은 날 하나를 돌아가며 따로 묻는다."""
        days = sorted({o.day for o in self.unread})
        if not days:
            return
        later = [day for day in days if day > self.asked_day]
        self.asked_day = (later or days)[0]
        for order in self.orders:
            if order.day >= self.asked_day and order.filled > order.applied:
                self._apply(order, order.filled - order.applied, late=False)
        self.unread = [o for o in self.unread if o.day != self.asked_day]

    def _old_since(self) -> int:
        """#3933의 앞의 규칙에서 이 폴이 묻는 시작일."""
        return min(
            o.day
            for o in self.orders
            if self._asked(
                o, o.ended if o.gone is None else o.gone, self.last_answered_day
            )
        )

    def poll(self, kind: str, hidden: set[str]) -> None:
        self._lapsed()
        self.since, self.whole = (
            min(
                o.day
                for o in self.orders
                if self._asked(o, o.ended, self.last_whole_day) and o not in self.unread
            ),
            False,
        )
        if kind == FAILED:
            return
        old_since = self._old_since()
        moved = set()
        for order in self.orders:
            if order.number in hidden or order.day < self.since:
                continue
            if order.filled > order.applied:
                self._apply(
                    order, order.filled - order.applied, late=order.day < old_since
                )
                moved.add(order.number)
        past = [
            o
            for o in self.orders
            if o.status == "open" and o.day < self.today and o.number not in moved
        ]
        for order in past:
            order.gone = self.today if order.gone is None else order.gone
        self.last_answered_day = self.today
        if kind == CUT:
            self.cut = True
            return
        self.whole, self.cut = True, False
        self.last_whole_day = self.read_day = self.today
        for order in past:
            order.status, order.ended = "expired", self.today
        self._ask_apart()

    def _apply(self, order: Order, quantity: float, *, late: bool) -> None:
        """체결을 장부에 든다. ``late`` 는 #3933의 앞이면 닿지 않았을 체결이다."""
        sign = -1.0 if order.side == "sell" else 1.0
        order.applied += quantity
        for book in (self.book, self.old, self.untouched):
            if order.symbol in book and not (late and book is self.old):
                moved = max(0.0, book[order.symbol] + sign * quantity)
                book[order.symbol] = moved
        if order.left == 0 and order.status == "open":
            order.status, order.ended = "filled", self.today
        if late:
            self.late.add(order.symbol)

    # ── 대사 ──

    def _open(self, symbol: str, side: str, *, old: bool = False) -> list[Order]:
        found = [
            o
            for o in self.orders
            if (o.symbol, o.side, o.status) == (symbol, side, "open")
        ]
        if old:
            return [o for o in found if o.gone is None]
        past = self.cut and side == "buy"
        return [o for o in found if not (past and o.day < self.today)]

    def _judged(self, symbol: str, *, old: bool, received: bool) -> float:
        """대사 뒤의 장부."""
        held, actual = self.book[symbol], self.actual[symbol]
        side = "sell" if actual < held else "buy"
        orders = self._open(symbol, side, old=old)
        if orders and abs(actual - held) <= sum(o.left for o in orders):
            return held
        if side == "sell" and received and not old and self.waits(symbol, "sell"):
            return held
        late = any(o.symbol == symbol for o in self.unread) or self.waits(symbol, "")
        if not old and late:
            self.rested.add(symbol)
            return held
        if side == "buy" and held == 0 and not orders:
            return held
        return actual

    def waits(self, symbol: str, side: str) -> bool:
        """체결이 더 올 수 있는 그 방향의(빈 글이면 모든) 주문이 있고 마지막 이력이
        온전하지 않다."""
        return not self.whole and any(
            o.symbol == symbol
            and side in ("", o.side)
            and o.left > 0
            and o.day >= self.since
            for o in self.orders
        )

    def reconcile(self, kind: str, received: set[str]) -> None:
        for symbol in SYMBOLS if kind == WHOLE else sorted(received):
            self.rested.discard(symbol)
            self.untouched[symbol] = self.book[symbol]
            self.old[symbol] = self._judged(symbol, old=True, received=False)
            now = self._judged(symbol, old=False, received=kind == CUT)
            if kind == CUT and self.waits(symbol, "sell"):
                assert now >= self.book[symbol]
            self.book[symbol] = now
            self.late.discard(symbol)
            self.guarded.discard(symbol)
            if kind == CUT and not self.whole:
                self.guarded.add(symbol)

    def check(self) -> bool:
        """적게 센 종목은 늦게 든 체결의 것뿐이고, 고치지 않은 것보다 적지 않다.

        이력을 다 반영하지 못해 쉰 종목은 고친 것이 없어 두 번 센 것도 없다. 밖의
        거래가 다음 대사까지 늦을 뿐이다."""
        short = False
        for symbol, old in self.old.items():
            held, actual = self.book[symbol], self.actual[symbol]
            if symbol in self.rested:
                continue
            if held < min(old, actual):
                assert symbol in self.late, (symbol, held, old, actual)
                short = True
            coming = any(
                o.symbol == symbol and o.filled > o.applied for o in self.orders
            )
            if symbol in self.guarded and held < actual and not coming:
                assert held >= self.untouched[symbol], symbol
        return short


type Step = tuple[Any, ...]
symbols = st.sampled_from((SYMBOL, SYMBOL, SYMBOL, NEW))
picks = st.integers(0, 2)
STEPS: st.SearchStrategy[Step] = st.one_of(
    st.tuples(
        st.just("outside"), symbols, st.sampled_from((-7.0, -7.0, -2.0, 2.0, 7.0))
    ),
    st.tuples(st.just("submit"), symbols, st.sampled_from(("sell", "sell", "buy"))),
    st.tuples(st.just("fill"), picks, st.sampled_from((1.0, 4.0, 5.0))),
    st.tuples(st.just("cancel"), picks),
    st.tuples(
        st.just("poll"),
        st.sampled_from((CUT, CUT, FAILED, WHOLE)),
        st.sampled_from(({0, 1, 2}, {0}, set())),
    ),
    st.tuples(
        st.just("reconcile"),
        st.sampled_from((CUT, CUT, WHOLE)),
        st.sampled_from(({SYMBOL}, {SYMBOL, NEW}, {NEW})),
    ),
    st.tuples(st.just("day")),
)
FIRST = st.tuples(st.just("submit"), st.just(SYMBOL), st.sampled_from(("sell", "buy")))
"주문과 종목이 겹치도록 좁게 뽑는다. 되돌리는 변형을 이 수의 예가 잡는 것을 확인했다."


class Run:
    """한 열을 제품과 모형에 나란히 태운다."""

    def __init__(self, ready: Bench, made: Hands) -> None:
        self.ready, self.made, self.model = ready, made, Model()
        exchange = ready.exchange
        original, rows = exchange.get, exchange._rows
        since = [""]

        def get(url: str, headers: Any, params: Any = None) -> Any:
            since[0] = params.get("INQR_STRT_DT", "")
            return original(url, headers, params)

        exchange.get = get  # type: ignore[method-assign]
        exchange._rows = lambda name: [  # type: ignore[method-assign]
            row for row in rows(name) if row.get("ord_dt", "9") >= since[0]
        ]

    async def submit(self, symbol: str, side: str) -> None:
        number = await self.ready.order(side, symbol=symbol)
        self.model.orders.append(Order(number, symbol, side, self.model.today))

    def _picked(self, at: int) -> Order | None:
        own = [o for o in self.model.orders if o.symbol != FILLER]
        return own[at] if at < len(own) else None

    async def step(self, step: Step) -> None:
        model, ready = self.model, self.ready
        match step:
            case ("outside", symbol, delta):
                model.actual[symbol] = max(0.0, model.actual[symbol] + delta)
                model.guarded.discard(symbol)
            case ("submit", symbol, side):
                await self.submit(symbol, side)
            case ("fill", at, quantity):
                order = self._picked(at)
                if order is None or order.filled + quantity > SIZE:
                    return
                sign = -1.0 if order.side == "sell" else 1.0
                if model.actual[order.symbol] + sign * quantity < 0:
                    return
                model.actual[order.symbol] += sign * quantity
                order.filled += quantity
                ready.exchange.fill(quantity, odno=order.number)
            case ("cancel", at):
                order = self._picked(at)
                if order is not None and order.status == "open":
                    order.status, order.ended = "cancelled", model.today
                    await ready.desk.tracker.mark_terminal(order.number, "cancelled")
            case ("poll", kind, picks):
                """실패의 뒤에는 차단기가 다시 묻게 될 때까지 시계를 옮긴다."""
                hidden = {o.number for at in picks if (o := self._picked(at))}
                hidden = hidden if kind == CUT else set()
                ready.exchange.hidden = set(hidden)
                await ready.poll(
                    cut=NO_KEYS if kind == CUT else "", failed=kind == FAILED
                )
                if kind == FAILED:
                    self.made.clock.advance(61)
                model.poll(kind, hidden)
            case ("reconcile", kind, received):
                ready.exchange.positions = dict(model.actual)
                ready.exchange.hidden = set(SYMBOLS) - received
                before = dict(model.book)
                told = await ready.reconcile(kind if kind == WHOLE else NO_KEYS)
                model.reconcile(kind, received)
                if kind == CUT:
                    left = set(SYMBOLS) - received
                    assert not [s for s in left if s in str(told)]
                    assert all(model.book[s] == before[s] for s in left)
            case ("day",):
                self.made.clock.advance(DAY)
                model.today += 1
                await self.submit(FILLER, "buy")

    async def books(self) -> dict[str, float]:
        return {symbol: (await self.ready.book(symbol))[0] for symbol in SYMBOLS}

    async def settle(self) -> None:
        """온전한 폴(미발행의 체결이 미룬 만료까지 두 번)과 온전한 대사로 끝낸다."""
        for step in (("poll", WHOLE, set()),) * 2 + (("reconcile", WHOLE, set()),):
            await self.step(step)
        book = await self.books()
        assert book == self.model.book
        for symbol, held in book.items():
            gap = self.model.actual[symbol] - held
            side = "buy" if gap > 0 else "sell"
            left = sum(o.left for o in self.model._open(symbol, side))
            assert gap == 0 or abs(gap) <= left or (held == 0 and gap > 0)


async def _run(steps: Sequence[Step]) -> bool:
    short = False
    with tempfile.TemporaryDirectory() as path:
        made = Hands(Path(path) / "ledger.db")
        with clock.use_clock(made.clock):
            try:
                run = Run(await bench(made), made)
                await run.submit(FILLER, "buy")
                for step in steps:
                    await run.step(step)
                    assert await run.books() == run.model.book, step
                    short |= run.model.check()
                await run.settle()
            finally:
                for desk in made.opened:
                    await desk.shut()
    return short


@settings(max_examples=400)
@given(st.tuples(FIRST, *[STEPS] * 11))
def test_the_reconcile_of_received_rows_follows_the_model(
    steps: Sequence[Step],
) -> None:
    asyncio.run(_run(steps))


def test_an_order_not_read_past_the_watch_is_not_counted_twice() -> None:
    """이력이 하루 넘게 끊긴 뒤 늦게 든 매도. 대사가 쉬었으므로 적게 세지 않는다."""
    steps: list[Step] = [
        ("submit", SYMBOL, "sell"),
        ("cancel", 0),
        ("fill", 0, 4.0),
        ("poll", CUT, {0}),
        ("day",),
        ("poll", CUT, {0}),
        ("day",),
        ("poll", CUT, {0}),
        ("day",),
        ("outside", SYMBOL, 7.0),
        ("reconcile", CUT, {SYMBOL}),
        ("poll", CUT, set()),
    ]
    assert asyncio.run(_run(steps)) is False


def test_the_model_sees_the_named_exception() -> None:
    """끊겼던 날을 읽은 뒤에 난 매도의 체결은 적게 센다. 모형이 가려 센다."""
    steps: list[Step] = [
        ("submit", SYMBOL, "sell"),
        ("cancel", 0),
        ("day",),
        ("poll", CUT, set()),
        ("day",),
        ("poll", CUT, set()),
        ("day",),
        ("poll", WHOLE, set()),
        ("fill", 0, 4.0),
        ("outside", SYMBOL, 7.0),
        ("reconcile", CUT, {SYMBOL}),
        ("poll", WHOLE, set()),
    ]
    assert asyncio.run(_run(steps)) is True
