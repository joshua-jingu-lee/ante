"""e2e 하위 프로세스의 시계를 정한 초만큼 옮긴다 (#3826).

``sitecustomize``가 하네스의 환경 변수를 볼 때만 이 모듈을 싣는다. 옮기는 것은
``ante.core.clock``의 ``now``뿐이다. ``monotonic``과 SQL의 시각과 로그의 시각은 실제
값이다. 차이는 프로세스가 뜰 때 정해지고 도는 동안 바뀌지 않는다. 설치를 마친 뒤에만
표지에 pid와 차이를 남긴다.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

SHIFT_ENV = "ANTE_E2E_CLOCK_SHIFT_SECONDS"
MARKER_ENV = "ANTE_E2E_CLOCK_SHIFT_MARKER"


class ShiftedClock:
    """``now``만 정한 초만큼 옮긴 시계. ``ante.core.clock.Clock``의 두 메서드를 낸다."""

    def __init__(self, shift_seconds: float) -> None:
        self._shift = timedelta(seconds=shift_seconds)

    def now(self, tz: tzinfo | None) -> datetime:
        moved = datetime.now(UTC) + self._shift
        if tz is None:
            return moved.astimezone().replace(tzinfo=None)
        return moved.astimezone(tz)

    def monotonic(self) -> float:
        return time.monotonic()


def install(
    shift_seconds: float, marker: Path, *, set_clock: Callable[[Any], object]
) -> None:
    """옮긴 시계를 ``set_clock``에 넘긴다. 그 뒤에만 ``marker``에 한 줄을 남긴다."""
    set_clock(ShiftedClock(shift_seconds))
    with open(marker, "a", encoding="utf-8") as fh:
        fh.write(f"{os.getpid()} {shift_seconds!r}\n")


if os.environ.get(SHIFT_ENV):
    from ante.core import clock

    install(
        float(os.environ[SHIFT_ENV]),
        Path(os.environ[MARKER_ENV]),
        set_clock=clock.set_clock,
    )
