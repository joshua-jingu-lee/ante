"""Circuit Breaker — 연속 실패 시 API 호출 차단."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum
from typing import TYPE_CHECKING

from ante.broker.exceptions import CircuitOpenError
from ante.core import clock
from ante.core.notice_interval import NoticeInterval
from ante.core.uncancelled import cancel_requested
from ante.eventbus.events import CircuitBreakerEvent, NotificationEvent

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus

logger = logging.getLogger(__name__)
_unrecorded: ContextVar[bool] = ContextVar("unrecorded_failures", default=False)
_untouched: ContextVar[bool] = ContextVar("unrecorded_answers", default=False)


@contextmanager
def unrecorded(when: bool = True, *, answers: bool = False) -> Iterator[None]:
    """``when`` 이면 이 안의 요청의 실패를 차단기에 적지 않는다. 보는 것은 그대로다.
    ``answers`` 면 성공도 실패도 적지 않는다."""
    token, other = _unrecorded.set(when or answers), _untouched.set(answers)
    try:
        yield
    finally:
        _unrecorded.reset(token)
        _untouched.reset(other)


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
        self._order_failed_at: float | None = None
        self._account_id = ""
        self._interval = NoticeInterval()
        self._told = False
        self._untold: deque[CircuitBreakerEvent] = deque()
        self._teller: asyncio.Task[None] | None = None

    def bind(self, account_id: str, eventbus: EventBus) -> None:
        """알림에 적을 계좌와 알림을 낼 버스를 묶는다."""
        self._account_id, self._eventbus = account_id, eventbus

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

    def opened_by_queries(self) -> bool:
        """열려 있고, 주문의 길이 회복의 시간 안에 실패하지 않았는지."""
        if self.state != CircuitState.OPEN:
            return False
        failed_at = self._order_failed_at
        return (
            failed_at is None or clock.monotonic() - failed_at >= self._recovery_timeout
        )

    def record_order_failure(self) -> None:
        """주문의 길이 실패한 때를 적는다. 상태와 횟수는 그대로다."""
        self._order_failed_at = clock.monotonic()

    def forget_order_failure(self) -> None:
        """주문의 길이 성공해 실패한 때를 지운다."""
        self._order_failed_at = None

    def record_success(self) -> None:
        """성공 기록 → HALF_OPEN이면 CLOSED로 복귀. OPEN이거나 적지 않을 것이면 무시."""
        if self._state == CircuitState.OPEN or _untouched.get():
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
        """이벤트와 알림을 온 차례로 내는 태스크에 맡긴다. 부른 쪽은 기다리지 않는다."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        event = CircuitBreakerEvent(
            broker=self._name,
            old_state=old_state.value,
            new_state=new_state.value,
            failure_count=self._failure_count,
            reason=reason,
        )
        self._untold.append(event)
        if self._teller is None or self._teller.done():
            self._teller = loop.create_task(self._tell(), name="circuit-breaker")

    async def _tell(self) -> None:
        """맡은 것을 차례로 낸다. 발행의 실패는 로그만 남기고 다음으로 간다."""
        while self._untold:
            event = self._untold.popleft()
            for publish in (self._eventbus.publish, self._notify):  # type: ignore[union-attr]
                try:
                    await publish(event)
                except (Exception, asyncio.CancelledError):
                    if cancel_requested():
                        raise
                    logger.exception("차단기의 알림 발행 실패: %s", self._account_id)

    async def _notify(self, event: CircuitBreakerEvent) -> None:
        """열림은 간격을 두고, 닫힘은 알린 열림에만 한 번 알린다."""
        account = f"계좌 `{self._account_id}` · " if self._account_id else ""
        said = (
            f"{account}브로커 `{event.broker}`\n"
            f"{event.old_state} → *{event.new_state}* ({event.reason})"
        )
        if event.new_state == CircuitState.OPEN:
            opened = NotificationEvent(
                level="error",
                title="서킷 브레이커 차단",
                message=said,
                category="broker",
            )
            with self._interval.claim((self._name,)) as due:
                if due:
                    await self._eventbus.publish(opened)  # type: ignore[union-attr]
                    self._told = True
        elif event.new_state == CircuitState.CLOSED and self._told:
            self._interval, self._told = NoticeInterval(), False
            closed = NotificationEvent(
                level="info",
                title="서킷 브레이커 복구",
                message=said,
                category="broker",
            )
            await self._eventbus.publish(closed)  # type: ignore[union-attr]
