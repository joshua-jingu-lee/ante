"""번호마다의 누적을 주문의 누적으로 접는 셈의 속성 (#3946, 스펙 18 5.3절)."""

from __future__ import annotations

import random

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ante.broker.models import LivingOrder, traced_numbers
from ante.trade.order_numbers import NumberRow, fold_fills, living_number

amounts = st.integers(0, 20)
rows = st.lists(st.tuples(amounts, amounts), min_size=1, max_size=5)


def made(pairs: list[tuple[int, int]]) -> list[NumberRow]:
    """(행의 주문 수량, 체결)의 목록. 가격은 번호마다 다르다."""
    return [
        NumberRow(seq, f"n{seq}", float(quantity), float(filled), filled * (10.0 + seq))
        for seq, (quantity, filled) in enumerate(pairs)
    ]


@given(pairs=rows, ordered=st.integers(1, 20), seed=st.integers(0, 99))
def test_the_count_stays_between_the_largest_and_the_ordered(
    pairs: list[tuple[int, int]], ordered: int, seed: int
) -> None:
    given_rows = made(pairs)
    folded = fold_fills(given_rows, float(ordered))
    largest = max(filled for _, filled in pairs)
    assert largest <= folded.quantity <= max(ordered, largest)
    shuffled = list(given_rows)
    random.Random(seed).shuffle(shuffled)
    assert fold_fills(shuffled, float(ordered)) == folded
    if folded.quantity:
        prices = [10.0 + r.seq for r in given_rows if r.filled_qty]
        assert min(prices) - 1e-9 <= folded.average <= max(prices) + 1e-9


@given(
    ordered=st.integers(1, 30),
    shares=st.lists(st.floats(0, 1), min_size=1, max_size=5),
)
def test_split_fills_are_added_exactly(ordered: int, shares: list[float]) -> None:
    """정정마다 남은 수량만 새 번호로 옮긴 주문."""
    left, pairs = ordered, []
    for share in shares:
        filled = int(left * share)
        pairs.append((left, filled))
        left -= filled
    folded = fold_fills(made(pairs), float(ordered))
    assert folded.quantity == sum(filled for _, filled in pairs)
    assert not folded.overlapping


@pytest.mark.parametrize(
    ("pairs", "expected"),
    [
        ([(10, 3), (0, 4)], (4, True)),
        ([(10, 3), (2, 4)], (4, True)),
        ([(10, 3), (10, 2)], (3, True)),
        ([(10, 3), (7, 0)], (3, False)),
        ([(10, 2), (8, 3), (10, 4)], (5, True)),
        # 잔량만 적은 행이 앞의 체결까지 담는 꼴: 가를 표지가 없어 두 번 센다
        ([(10, 3), (7, 5)], (8, False)),
        ([(10, 3), (7, 7)], (10, False)),
        ([(10, 3), (7, 8)], (8, True)),
    ],
)
def test_named_cells(pairs: list[tuple[int, int]], expected: tuple[int, bool]) -> None:
    folded = fold_fills(made(pairs), 10.0)
    assert (folded.quantity, folded.overlapping) == expected


def test_the_living_number_is_the_only_row_of_ours() -> None:
    old, new = LivingOrder("a", "", 5.0), LivingOrder("b", "a", 5.0)
    other, gone = LivingOrder("x", "y", 5.0), LivingOrder("a", "", 0.0)
    ours = {"a"}
    assert living_number([old, other], ours) == "a"
    assert living_number([gone, new, other], ours) == "b"
    assert living_number([old, new], ours) is None
    assert living_number([other, gone], ours) is None
    assert living_number([], ours) is None


def test_a_trail_of_originals_ends_even_in_a_ring() -> None:
    assert traced_numbers("c", {"c": "b", "b": "a", "a": ""}) == ["c", "b", "a"]
    assert traced_numbers("b", {"a": "b", "b": "a"}) == ["b", "a"]
    assert traced_numbers("x", {}) == ["x"]
