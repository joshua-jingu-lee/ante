"""봇 실행 간격의 범위와 그 타입 — 봇 설정·IPC 요청·결재가 함께 쓰는 정본."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

MIN_INTERVAL_SECONDS = 10
MAX_INTERVAL_SECONDS = 3600

IntervalSeconds = Annotated[
    int, Field(ge=MIN_INTERVAL_SECONDS, le=MAX_INTERVAL_SECONDS)
]


def validate_interval(interval: int) -> None:
    """실행 간격 범위 검증. 범위 밖이면 ValueError."""
    if interval < MIN_INTERVAL_SECONDS or interval > MAX_INTERVAL_SECONDS:
        raise ValueError(
            f"실행 간격은 {MIN_INTERVAL_SECONDS}초 이상 "
            f"{MAX_INTERVAL_SECONDS}초 이하여야 합니다. "
            f"(입력값: {interval}초)"
        )
