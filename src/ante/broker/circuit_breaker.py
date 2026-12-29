"""Circuit Breaker — 연속 실패 시 API 호출 차단."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum
from typing import TYPE_CHECKING

from ante.broker.exceptions import CircuitOpenError
from ante.core import clock

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus

logger = logging.getLogger(__name__)
_unrecorded: ContextVar[bool] = ContextVar("unrecorded_failures", default=False)


@contextmanager
def unrecorded(when: bool = True) -> Iterator[None]:
    """``when`` 이면 이 안의 요청의 실패를 차단기에 적지 않는다. 보는 것은 그대로다."""
    token = _unrecorded.set(when)
    try:
        yield
    finally:
        _unrecorded.reset(token)


class CircuitState(StrEnum):
    """Circuit breaker 상태."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


CIRCUIT_STATE_TRANSITIONS: dict[CircuitState, set[CircuitState]] = {
    CircuitState.CLOSED: {CircuitState.OPEN},
    CircuitState.OPEN: {CircuitState.HALF_OPEN},
    CircuitState.HALF_OPEN: {CircuitState.OPEN, CircuitState.CLOSED},
}


class CircuitBreaker:
    """Circuit breaker 구현.

    Args:
        failure_threshold: OPEN 전환까지 연속 실패 횟수 (기본 5)
        recovery_timeout: OPEN → HALF_OPEN 대기 시간 초 (기본 60)
        eventbus: 상태 변경 이벤트 발행용 (선택)
        name: 식별자 (로깅/이벤트용)
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout: float = 60.0,
        eventbus: EventBus | None = None,
        name: str = "kis",
    ) -> None:
        self._failure_threshold = failure_threshold
        self._recovery_timeout = recovery_timeout
        self._eventbus = eventbus
        self._name = name

        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._last_failure_time: float = 0.0

    @property
    def state(self) -> CircuitState:
        """현재 상태 (OPEN → HALF_OPEN 자동 전환 포함)."""
        if self._state == CircuitState.OPEN:
            elapsed = clock.monotonic() - self._last_failure_time
            if elapsed >= self._recovery_timeout:
                self._transition(CircuitState.HALF_OPEN, "recovery_timeout 경과")
        return self._state

    @property
    def failure_count(self) -> int:
        return self._failure_count

    def check(self) -> None:
        """API 호출 전 상태 확인. OPEN이면 CircuitOpenError."""
        current = self.state
        if current == CircuitState.OPEN:
            raise CircuitOpenError(
                f"Circuit breaker OPEN — {self._failure_count}회 연속 실패, "
                f"{self._recovery_timeout:.0f}초 후 재시도"
            )

    def record_success(self) -> None:
        """성공 기록 → HALF_OPEN이면 CLOSED로 복귀, OPEN이면 무시."""
        if self._state == CircuitState.OPEN:
            return
        if self._state == CircuitState.HALF_OPEN:
            self._transition(CircuitState.CLOSED, "API 호출 성공")
        self._failure_count = 0

    def record_failure(self) -> None:
        """실패 기록 → threshold 도달 시 OPEN. ``unrecorded`` 안이면 적지 않는다."""
        if _unrecorded.get():
            return
        self._failure_count += 1
        self._last_failure_time = clock.monotonic()

        if self._state == CircuitState.HALF_OPEN:
            self._transition(CircuitState.OPEN, "HALF_OPEN 시험 실패")
        elif (
            self._state == CircuitState.CLOSED
            and self._failure_count >= self._failure_threshold
        ):
            self._transition(
                CircuitState.OPEN,
                f"연속 {self._failure_count}회 실패",
            )

    def _transition(self, new_state: CircuitState, reason: str) -> None:
        """상태 전환 + 이벤트 발행."""
        old_state = self._state
        if new_state not in CIRCUIT_STATE_TRANSITIONS.get(old_state, set()):
            raise ValueError(
                f"CircuitBreaker[{self._name}] {old_state.value} → "
                f"{new_state.value} 전이는 허용되지 않습니다."
            )
        self._state = new_state
        logger.warning(
            "CircuitBreaker[%s] %s → %s (%s)",
            self._name,
            old_state.value,
            new_state.value,
            reason,
        )

        if self._eventbus:
            self._publish_event(old_state, new_state, reason)

    def _publish_event(
        self,
        old_state: CircuitState,
        new_state: CircuitState,
        reason: str,
    ) -> None:
        """CircuitBreakerEvent + NotificationEvent 발행 (fire-and-forget)."""
        import asyncio

        from ante.eventbus.events import CircuitBreakerEvent, NotificationEvent

        event = CircuitBreakerEvent(
            broker=self._name,
            old_state=old_state.value,
            new_state=new_state.value,
            failure_count=self._failure_count,
            reason=reason,
        )

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._eventbus.publish(event))  # type: ignore[union-attr]

            if new_state == CircuitState.OPEN:
                notification = NotificationEvent(
                    level="error",
                    title="서킷 브레이커 차단",
                    message=(
                        f"브로커 `{self._name}`\n"
                        f"{old_state.value} → *{new_state.value}* ({reason})"
                    ),
                    category="broker",
                )
                loop.create_task(self._eventbus.publish(notification))  # type: ignore[union-attr]
            elif new_state == CircuitState.CLOSED:
                notification = NotificationEvent(
                    level="info",
                    title="서킷 브레이커 복구",
                    message=(
                        f"브로커 `{self._name}`\n"
                        f"{old_state.value} → *{new_state.value}* ({reason})"
                    ),
                    category="broker",
                )
                loop.create_task(self._eventbus.publish(notification))  # type: ignore[union-attr]
        except RuntimeError:
            pass
