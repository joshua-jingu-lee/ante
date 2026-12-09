"""#3417 — KST 영업일 ``YYYYMMDD`` 는 ``ante.core.time`` 한 곳에서 계산한다."""

from __future__ import annotations

from datetime import UTC, datetime, tzinfo

import pytest

from ante.core import clock
from ante.core.time import business_date_kst


class _FixedClock:
    def __init__(self, at: datetime) -> None:
        self._at = at

    def now(self, tz: tzinfo | None) -> datetime:
        return self._at.astimezone(tz)

    def monotonic(self) -> float:
        return 0.0


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (datetime(2026, 12, 9, 14, 59, 59, tzinfo=UTC), "20261209"),
        (datetime(2026, 12, 9, 15, 0, 0, tzinfo=UTC), "20261210"),
        (datetime(2026, 12, 31, 23, 30, 0, tzinfo=UTC), "20270101"),
    ],
)
def test_business_date_kst_crosses_kst_midnight(
    moment: datetime, expected: str
) -> None:
    assert business_date_kst(moment) == expected


def test_business_date_kst_without_argument_reads_clock() -> None:
    fixed = _FixedClock(datetime(2026, 12, 9, 15, 0, 0, tzinfo=UTC))
    with clock.use_clock(fixed):
        assert business_date_kst() == "20261210"
