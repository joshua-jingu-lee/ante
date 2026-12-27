"""가진 금액과 요청한 금액의 견줌의 표 (#3944)."""

from __future__ import annotations

import math

import pytest

from ante.core.amounts import movable, slack

SIZES = (1.0, 100_000.0, 10_000_000_000.0, 1_000_000_000_000.0)
BAD = (math.nan, math.inf, -math.inf)


def _just(size: float, *, beyond: bool) -> float:
    """``size`` 보다 허용 오차의 바로 안(밖)만큼 큰 요청."""
    want = size + slack(size)
    while want - size > slack(want, size):
        want = math.nextafter(want, 0)
    return math.nextafter(want, math.inf) if beyond else want


@pytest.mark.parametrize("size", SIZES)
def test_the_table_of_what_is_moved(size: float) -> None:
    inside, outside = _just(size, beyond=False), _just(size, beyond=True)
    assert size < inside < outside
    rows: list[tuple[float, float, float | None]] = [
        (size, 2 * size, size),
        (size, size, size),
        (math.nextafter(size, math.inf), size, size),
        (inside, size, size),
        (outside, size, None),
        (size + 1, size, None),
        (size, 0.0, None),
        (5e-7, 0.0, None),
        (size, -size, None),
        (5e-7, -5e-7, None),
        (5e-7, -0.0, None),
    ]
    for want, have, expected in rows:
        moved = movable(want, have, size)
        assert moved == expected, (want, have)
        assert moved is None or 0 < moved <= have


def test_the_amounts_behind_the_funds_widen_the_slack() -> None:
    assert movable(100_000.0 + 1e-5, 100_000.0) is None
    assert movable(100_000.0 + 1e-5, 100_000.0, 1e12) == 100_000.0


@pytest.mark.parametrize("bad", BAD)
def test_an_amount_that_is_not_finite_opens_nothing(bad: float) -> None:
    for amounts in ((bad,), (bad, 1.0), (1.0, bad), (1.0, 1e12, bad)):
        assert slack(*amounts) == 0
    near = math.nextafter(100_000.0, math.inf)
    assert movable(near, 100_000.0, bad) is None
    assert movable(100_000.0, 100_000.0, bad) == 100_000.0
    for have in (math.nan, -math.inf):
        assert movable(1.0, have) is None
    for want in (math.nan, math.inf):
        assert movable(want, 100_000.0) is None


@pytest.mark.parametrize("size", [1.0, 1_000.0, 999_999_999.0])
def test_the_slack_is_a_millionth_below_a_billion(size: float) -> None:
    assert slack(size) == slack(-size) == slack(0.0, size) == 1e-6


def test_the_slack_stays_below_a_cent_up_to_a_trillion() -> None:
    power = 1.0
    while power <= 1e12:
        assert slack(power) < 0.01
        power *= 2
    assert 1e-6 < slack(1e12) < 0.01


def test_where_the_slack_reaches_the_smallest_unit() -> None:
    """스펙의 한계: 원화는 약 560조, 달러는 약 8.8조다."""
    assert slack(560e12) < 1 == slack(563e12)
    assert slack(8.7e12) < 0.01 < slack(8.8e12)
