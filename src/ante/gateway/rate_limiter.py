"""Rate Limiter — 슬라이딩 윈도우 기반 API 호출 제한."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from ante.core import clock
from ante.core.request_line import RequestLine


@dataclass
class RateLimitConfig:
    """Rate limit 설정."""

    max_requests: int
    window_seconds: float


class RateLimiter:
    """슬라이딩 윈도우 기반 rate limiter.

    복수 봇의 동시 요청은 ``RequestLine`` 으로 줄을 선다.
    """

    def __init__(self, config: RateLimitConfig) -> None:
        self._config = config
        self._timestamps: deque[float] = deque()
        self._line = RequestLine()

    async def acquire(self) -> None:
        """요청 슬롯 확보. 제한 초과 시 대기."""
        await self._line.take(
            self._timestamps, self._config.max_requests, self._config.window_seconds
        )

    @property
    def pending_count(self) -> int:
        """현재 윈도우 내 요청 수."""
        now = clock.monotonic()
        while (
            self._timestamps and now - self._timestamps[0] > self._config.window_seconds
        ):
            self._timestamps.popleft()
        return len(self._timestamps)
