"""체결분의 단가의 셈과 체결가를 모르는 관측의 분류의 속성 테스트 (#3989, V1).

기대는 분수로 따로 센다. 허용 오차는 제품의 ``slack`` 을 체결분마다 더한 것이다.
"""

from __future__ import annotations

from fractions import Fraction

from hypothesis import given
from hypothesis import strategies as st

from ante.broker.fill_rows import SeenRow, read_fill
from ante.core.amounts import slack
from ante.core.fill_report import FillReport, PriceBasis, UnfitFill
from ante.trade.order_tracker import NumberedOrder, OrderTrackerRecord, priced_fill

DAY, ORDERED = "20261229", 1_000_001.0
KRW = st.integers(1, 1_000_000).map(Fraction)
USD = st.integers(1, 1_000_000).map(lambda cents: Fraction(cents, 100))
LOTS = st.sampled_from([KRW, USD]).flatmap(
    lambda price: st.lists(
        st.tuples(st.integers(1, 1_000_000), price), min_size=1, max_size=8
    )
)
"체결마다의 수량과 가격. 원화의 정수이거나 달러의 센트다."
type Lot = tuple[int, Fraction]


def _grouped(lots: list[Lot], cuts: list[bool]) -> list[list[Lot]]:
    """체결을 관측마다의 묶음으로 나눈다."""
    groups: list[list[Lot]] = [[]]
    for lot, cut in zip(lots, cuts, strict=False):
        groups[-1].append(lot)
        if cut:
            groups.append([])
    return [group for group in groups if group]


CUTS = st.lists(st.booleans(), min_size=8, max_size=8)


@given(lots=LOTS, cuts=CUTS)
def test_the_booked_amount_is_the_amount_of_the_broker(
    lots: list[Lot], cuts: list[bool]
) -> None:
    counted, average = 0.0, 0.0
    booked = amount = allowed = Fraction(0)
    for group in _grouped(lots, cuts):
        delta = sum(quantity for quantity, _ in group)
        amount += sum((quantity * price for quantity, price in group), Fraction(0))
        cumulative = counted + delta
        seen = float(amount) / cumulative
        unit, average = priced_fill(
            counted, average, cumulative, seen, seen, PriceBasis.FILLED
        )
        booked += delta * Fraction(unit)
        width = Fraction(slack(float(amount)))
        allowed += width
        assert average == seen and unit > 0
        assert abs(booked - amount) <= allowed
        low, high = min(p for _, p in group), max(p for _, p in group)
        assert low - 2 * width / delta <= Fraction(unit) <= high + 2 * width / delta
        counted = cumulative


@given(
    price=st.one_of(KRW, USD),
    quantities=st.lists(st.integers(1, 1_000_000), min_size=1, max_size=8),
)
def test_one_price_is_kept_to_the_bit(price: Fraction, quantities: list[int]) -> None:
    counted, average = 0.0, 0.0
    for delta in quantities:
        cumulative = counted + delta
        seen = float(price * int(cumulative)) / cumulative
        unit, average = priced_fill(
            counted, average, cumulative, seen, seen, PriceBasis.FILLED
        )
        assert (unit, average) == (seen, seen)
        counted = cumulative


KNOWN, BLANK, STALE, PART = "온전", "빔", "그대로", "일부"


def _order(kind: str, total: float, counted: float, average: float) -> NumberedOrder:
    record = OrderTrackerRecord(
        "o", "acc", "b", "s", "1", "005930", "buy", kind, total, counted, average,
        "open", None, DAY,
    )  # fmt: skip
    return NumberedOrder(record, DAY, False, counted, counted * average)


@given(
    lots=LOTS,
    seen=st.lists(st.sampled_from([KNOWN, BLANK, STALE, PART]), min_size=8, max_size=8),
    kind=st.sampled_from(["limit", "stop_limit", "market"]),
)
def test_broken_amounts_are_ordered_or_held_and_made_up_later(
    lots: list[Lot], seen: list[str], kind: str
) -> None:
    """관측마다 체결 하나. 체결가로 반영한 관측마다 합이 온 금액과 같다."""
    total = float(sum(quantity for quantity, _ in lots))
    counted = average = 0.0
    true = given_ = booked = allowed = Fraction(0)
    cumulative = 0
    for at, ((quantity, price), how) in enumerate(zip(lots, seen, strict=False)):
        cumulative += quantity
        true += quantity * price
        if how == KNOWN:
            given_ = true
        elif how == PART:
            given_ += (true - given_) / 2
        cell = None if how == BLANK or not given_ else float(given_) / cumulative
        row = SeenRow(
            {"price": cell, "order_price": ORDERED}, "1", DAY, float(cumulative)
        )
        answer = read_fill(row, _order(kind, total, counted, average))
        width = slack(float(given_), counted * average)
        stuck = counted > 0 and float(given_) - counted * average <= width / 2
        whole = all(shown == KNOWN for shown in seen[: at + 1])
        if isinstance(answer, UnfitFill):
            assert not whole
            assert kind == "market" and answer.filled
            assert how != KNOWN or abs(true - booked) <= allowed + Fraction(width) * 2
            continue
        assert isinstance(answer, FillReport)
        unknown = answer.basis is PriceBasis.ORDERED
        assert not (unknown and (kind == "market" or whole))
        assert unknown or not (cell is None or stuck)
        delta = cumulative - counted
        unit, average = priced_fill(
            counted,
            average,
            float(cumulative),
            answer.price,
            answer.price,
            answer.basis,
        )
        booked += Fraction(delta) * Fraction(unit)
        counted = float(cumulative)
        allowed += Fraction(max(width, slack(float(booked))))
        assert unit > 0
        assert abs(booked - Fraction(counted) * Fraction(average)) <= allowed
        if unknown:
            assert unit == ORDERED
        else:
            assert abs(booked - given_) <= allowed
