"""알림의 무음 시간대는 호스트 시간대와 무관하게 KST로 판정한다 (#2791).

스펙: `docs/specs/notification/notification.md` 설정 표의 `notification.quiet_hours`.
고정 시계(KST aware)를 두고 호스트 시간대(``TZ``)를 바꿔 돌려도 판정이 같은지 본다.
"""

from __future__ import annotations

import os
import time as _time
from collections.abc import Iterator
from datetime import datetime, time, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from ante.notification.base import NotificationLevel
from ante.notification.service import NotificationService

KST = timezone(timedelta(hours=9))


def _kst(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 1, 2, hour, minute, tzinfo=KST)


@pytest.fixture(params=["UTC", "America/New_York", "Asia/Seoul"])
def host_tz(request: pytest.FixtureRequest) -> Iterator[str]:
    saved = os.environ.get("TZ")
    os.environ["TZ"] = request.param
    _time.tzset()
    try:
        yield request.param
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        _time.tzset()


def _service(start: time, end: time) -> NotificationService:
    return NotificationService(
        adapter=MagicMock(),
        eventbus=MagicMock(),
        quiet_start=start,
        quiet_end=end,
    )


@pytest.mark.parametrize(
    ("manual_clock", "start", "end", "level", "expected"),
    [
        (_kst(23), time(22, 0), time(7, 0), NotificationLevel.INFO, False),
        (_kst(3), time(22, 0), time(7, 0), NotificationLevel.INFO, False),
        (_kst(12), time(22, 0), time(7, 0), NotificationLevel.INFO, True),
        (_kst(23), time(22, 0), time(7, 0), NotificationLevel.CRITICAL, True),
        (_kst(13), time(12, 0), time(14, 0), NotificationLevel.WARNING, False),
        (_kst(15), time(12, 0), time(14, 0), NotificationLevel.WARNING, True),
    ],
    indirect=["manual_clock"],
    ids=[
        "overnight-before-midnight",
        "overnight-after-midnight",
        "overnight-outside",
        "critical-inside",
        "day-window-inside",
        "day-window-outside",
    ],
)
def test_quiet_hours_judged_in_kst(
    host_tz: str,
    manual_clock: object,
    start: time,
    end: time,
    level: NotificationLevel,
    expected: bool,
) -> None:
    assert _service(start, end)._should_send(level) is expected
