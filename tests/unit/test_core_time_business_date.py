"""#3417 — KST 영업일 ``YYYYMMDD`` 는 ``ante.core.time`` 한 곳에서 계산한다."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ante.core.time import business_date_kst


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


@pytest.mark.parametrize(
    "manual_clock", [datetime(2026, 12, 9, 15, 0, 0, tzinfo=UTC)], indirect=True
)
def test_business_date_kst_without_argument_reads_clock(manual_clock: object) -> None:
    assert business_date_kst() == "20261210"
