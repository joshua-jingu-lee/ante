"""``ante.core.time`` 의 KST 영업일 ``YYYYMMDD``(#3417)와 걸린 시간의 글."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ante.core.time import business_date_kst, duration_text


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


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (-5, "1초 미만"),
        (0, "1초 미만"),
        (0.9, "1초 미만"),
        (1, "1초"),
        (42.9, "42초"),
        (59, "59초"),
        (60, "1분"),
        (65, "1분 5초"),
        (3599, "59분 59초"),
        (3600, "1시간"),
        (3605, "1시간"),
        (7380, "2시간 3분"),
        (86399, "23시간 59분"),
        (86400, "1일"),
        (100800, "1일 4시간"),
    ],
)
def test_duration_text(seconds: float, text: str) -> None:
    assert duration_text(timedelta(seconds=seconds)) == text
