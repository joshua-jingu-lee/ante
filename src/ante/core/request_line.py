"""요청의 한도 앞의 줄. 자리가 난 순간에 고르고 주문이 조회보다 먼저다."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from ante.core import clock

logger = logging.getLogger(__name__)

YIELDS = 10

_ORDER: ContextVar[bool] = ContextVar("order_place", default=False)


@contextmanager
def order_place(wanted: bool = True) -> Iterator[None]:
    """이 안에서 줄에 서는 요청은 주문의 자리에 선다. 밖의 표지는 지우지 않는다."""
    token = _ORDER.set(wanted or _ORDER.get())
    try:
        yield
    finally:
        _ORDER.reset(token)


class _Waiter:
    """줄에 선 요청 하나. ``yielded`` 는 맨 앞에서 뒤의 주문에 자리를 내준 수다."""

    def __init__(self) -> None:
        self.order = _ORDER.get()
        self.yielded = 0
        self.called = asyncio.Event()


class RequestLine:
    """미끄러지는 창 하나의 줄. 깨어 있는 요청 하나만 자리를 기다리며 잔다."""

    def __init__(self) -> None:
        self._line: list[_Waiter] = []
        self._awake: _Waiter | None = None

    async def take(
        self,
        times: deque[float],
        limit: int,
        window: float,
        ready: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """차례와 자리를 기다려 ``ready`` 를 마친 뒤의 시각을 ``times`` 에 적는다.

        ``ready`` 를 기다리는 사이에 먼저 나갈 요청이 오면 자리를 내준다.
        """
        mine = _Waiter()
        self._line.append(mine)
        try:
            if self._awake is None:
                self._wake()
            while True:
                await mine.called.wait()
                if left := _until_room(times, limit, window):
                    logger.debug("요청의 줄에서 대기: %.1f초", left)
                    await asyncio.sleep(left)
                    continue
                if ready is not None and self._next() is mine:
                    await ready()
                if self._next() is mine:
                    break
                self._wake()
            times.append(clock.monotonic())
            self._line[0].yielded += 1
        finally:
            self._line.remove(mine)
            if self._awake is mine:
                self._wake()

    def _next(self) -> _Waiter:
        """지금 자리가 나면 나갈 요청."""
        head = self._line[0]
        if head.yielded >= YIELDS:
            return head
        return next((waiter for waiter in self._line if waiter.order), head)

    def _wake(self) -> None:
        """깨어 있을 요청을 나갈 요청으로 바꾼다."""
        if self._awake is not None:
            self._awake.called.clear()
        self._awake = self._next() if self._line else None
        if self._awake is not None:
            self._awake.called.set()


def _until_room(times: deque[float], limit: int, window: float) -> float:
    """창에 자리가 날 때까지의 초. 창을 벗어난 시각은 지운다."""
    cutoff = clock.monotonic() - window
    while times and times[0] <= cutoff:
        times.popleft()
    return times[0] - cutoff if len(times) >= limit else 0.0
