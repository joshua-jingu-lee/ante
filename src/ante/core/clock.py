from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, tzinfo
from typing import Protocol


class Clock(Protocol):
    def now(self, tz: tzinfo | None) -> datetime: ...

    def monotonic(self) -> float: ...


class SystemClock:
    def now(self, tz: tzinfo | None) -> datetime:
        return datetime.now(tz)

    def monotonic(self) -> float:
        return time.monotonic()


_current: Clock = SystemClock()


def current_clock() -> Clock:
    return _current


def set_clock(clock: Clock) -> Clock:
    """현재 시계를 바꾸고 이전 시계를 돌려준다."""
    global _current
    previous = _current
    _current = clock
    return previous


@contextmanager
def use_clock(clock: Clock) -> Iterator[Clock]:
    """블록 안에서만 시계를 바꾼다. 예외가 나도 이전 시계로 되돌린다."""
    previous = set_clock(clock)
    try:
        yield clock
    finally:
        set_clock(previous)


def now(tz: tzinfo | None) -> datetime:
    """호출 시점의 현재 시계에 위임한다.

    ``tz``에 기본값이 없다 — naive가 필요하면 ``now(None)``.
    """
    return _current.now(tz)


def monotonic() -> float:
    return _current.monotonic()


def overdue(since: float, interval: float) -> bool:
    """그 단조 시각에서 주기의 두 배가 지났는지. 이어서 읽는 값의 기한이다."""
    return monotonic() - since > 2 * interval
