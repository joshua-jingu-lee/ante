"""알림 작업자가 어댑터의 속도 제한 대기 시각을 따르는지 잠근다 (#3168).

실제로 자지 않는다. ``ante.notification.service`` 의 ``asyncio.sleep`` 을
가짜로 바꿔 대기를 기록하고 ``manual_clock`` 을 움직인다.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

import ante.notification.service as service_mod
from ante.eventbus.bus import EventBus
from ante.eventbus.events import NotificationEvent
from ante.notification.base import NotificationAdapter, NotificationLevel
from ante.notification.service import NotificationService
from ante.notification.telegram import TelegramAdapter

_REAL_SLEEP = asyncio.sleep
_GUARD = 5.0


class _ScriptedAdapter(NotificationAdapter):
    """정해 둔 호출 차례에 429를 흉내 내 ``resume_at`` 을 세우고 False를 돌려준다."""

    def __init__(
        self,
        clock_ref: Any,
        rate_limited: dict[int, float],
        elapsed_after_429: float = 0.0,
    ) -> None:
        self._clock = clock_ref
        self._rate_limited = rate_limited
        self._elapsed_after_429 = elapsed_after_429
        self.resume_at: float | None = None
        self.calls: list[tuple[float, str, str]] = []
        self.delivered: list[tuple[str, str]] = []

    async def send(self, level: NotificationLevel, message: str) -> bool:
        return True

    async def send_rich(
        self,
        level: NotificationLevel,
        title: str,
        body: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        now = self._clock.monotonic()
        assert self.resume_at is None or now >= self.resume_at, (title, now)
        index = len(self.calls)
        self.calls.append((now, title, body))
        wait = self._rate_limited.get(index)
        if wait is not None:
            self.resume_at = now + wait
            self._clock.advance(self._elapsed_after_429)
            return False
        self.delivered.append((title, body))
        return True


@pytest.fixture
def sleeps(monkeypatch, manual_clock):
    recorded: list[float] = []

    async def fake_sleep(delay: float, *args: Any) -> None:
        if delay > 0:
            recorded.append(delay)
            manual_clock.advance(delay)
        await _REAL_SLEEP(0)

    monkeypatch.setattr(service_mod.asyncio, "sleep", fake_sleep)
    return recorded


def _event(title: str, level: NotificationLevel, body: str = "") -> NotificationEvent:
    return NotificationEvent(level=level, title=title, message=body or title)


def _service(adapter: NotificationAdapter, **kwargs: Any) -> NotificationService:
    bus = EventBus()
    service = NotificationService(adapter=adapter, eventbus=bus, **kwargs)
    service.subscribe(defer=True)
    return service


async def _publish(service: NotificationService, event: NotificationEvent) -> None:
    await service._eventbus.publish(event)


async def _until(predicate) -> None:
    while not predicate():
        await _REAL_SLEEP(0)


async def _drained(service: NotificationService) -> None:
    task = service._drain_task
    assert task is not None
    await asyncio.wait_for(asyncio.shield(task), _GUARD)


# ── S1: 429를 받은 알림은 줄에 남고, 대기 뒤 CRITICAL → 그 알림 → 나머지 ──


async def test_rate_limited_alert_stays_and_critical_goes_first(manual_clock, sleeps):
    adapter = _ScriptedAdapter(manual_clock, {0: 30.0})
    service = _service(adapter)
    await _publish(service, _event("W0", NotificationLevel.WARNING))
    service.release()
    await asyncio.wait_for(_until(lambda: adapter.resume_at is not None), _GUARD)

    await _publish(service, _event("W1", NotificationLevel.WARNING))
    await _publish(service, _event("W2", NotificationLevel.WARNING))
    await _publish(service, _event("C1", NotificationLevel.CRITICAL))
    await _drained(service)

    assert sleeps == [30.0]
    first_call_at = adapter.calls[0][0]
    assert [c[0] for c in adapter.calls[1:]] == [first_call_at + 30] * 4
    assert [t for t, _ in adapter.delivered] == ["C1", "W0", "W1", "W2"]
    assert not service._critical and not service._queue


# ── S2: 작업자가 자는 동안 발행은 곧 돌아온다 ─────────────────


async def test_publish_returns_while_worker_sleeps(monkeypatch, manual_clock):
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def blocked_sleep(delay: float, *args: Any) -> None:
        if delay > 0:
            entered.set()
            await gate.wait()
            manual_clock.advance(delay)
        await _REAL_SLEEP(0)

    monkeypatch.setattr(service_mod.asyncio, "sleep", blocked_sleep)
    adapter = _ScriptedAdapter(manual_clock, {0: 30.0})
    service = _service(adapter)
    await _publish(service, _event("W0", NotificationLevel.WARNING))
    service.release()
    await asyncio.wait_for(entered.wait(), _GUARD)

    await asyncio.wait_for(
        _publish(service, _event("C1", NotificationLevel.CRITICAL)), 1.0
    )
    assert [c[1] for c in adapter.calls] == ["W0"]

    gate.set()
    await _drained(service)
    assert [t for t, _ in adapter.delivered] == ["C1", "W0"]


# ── S3: 429가 두 번 오면 두 번 자고, 그 알림은 한 번만 성공한다 ──────


async def test_repeated_rate_limit_sleeps_twice(manual_clock, sleeps):
    adapter = _ScriptedAdapter(manual_clock, {0: 30.0, 1: 10.0})
    service = _service(adapter)
    await _publish(service, _event("W0", NotificationLevel.WARNING))
    service.release()
    await _drained(service)

    assert sleeps == [30.0, 10.0]
    assert [c[1] for c in adapter.calls] == ["W0", "W0", "W0"]
    assert adapter.delivered == [("W0", "W0")]


# ── 전송이 끝나기 전에 재개 시각이 이미 지나도 429를 받은 알림은 남는다 ──


async def test_rate_limited_alert_stays_when_resume_passed_during_send(
    manual_clock, sleeps
):
    adapter = _ScriptedAdapter(manual_clock, {0: 1e-6}, elapsed_after_429=1.0)
    service = _service(adapter)
    await _publish(service, _event("W0", NotificationLevel.WARNING))
    await _publish(service, _event("W1", NotificationLevel.WARNING))
    service.release()
    await _drained(service)

    assert sleeps == []
    assert [c[1] for c in adapter.calls] == ["W0", "W0", "W1"]
    assert [t for t, _ in adapter.delivered] == ["W0", "W1"]
    assert not service._queue


# ── S4: 대기 중에 쌓인 같은 알림은 재전송 뒤 억제되고 그 수가 병기된다 ──


async def test_duplicates_during_wait_are_suppressed_and_counted(manual_clock, sleeps):
    adapter = _ScriptedAdapter(manual_clock, {0: 30.0})
    service = _service(adapter, dedup_window=60.0)
    for _ in range(3):
        await _publish(service, _event("같은 알림", NotificationLevel.WARNING))
    service.release()
    await _drained(service)

    assert adapter.delivered == [("같은 알림", "같은 알림")]

    manual_clock.advance(61)
    await _publish(service, _event("같은 알림", NotificationLevel.WARNING))
    service.release()
    await _drained(service)

    assert adapter.delivered[-1] == ("같은 알림", "같은 알림 (2건 억제됨)")


# ── 일찍 깬 경우에도 억제 수가 두 번 세어지지 않는다 ───────────────


async def test_early_wake_does_not_double_count_suppression(monkeypatch, manual_clock):
    wakes: list[float] = []

    async def early_sleep(delay: float, *args: Any) -> None:
        if delay > 0:
            step = delay - 0.5 if delay > 1 else delay
            wakes.append(step)
            manual_clock.advance(step)
        await _REAL_SLEEP(0)

    monkeypatch.setattr(service_mod.asyncio, "sleep", early_sleep)
    adapter = _ScriptedAdapter(manual_clock, {})
    service = _service(adapter, dedup_window=60.0)
    await _publish(service, _event("같은 알림", NotificationLevel.WARNING))
    service.release()
    await _drained(service)

    adapter.resume_at = manual_clock.monotonic() + 30
    await _publish(service, _event("같은 알림", NotificationLevel.WARNING))
    service.release()
    await _drained(service)

    assert wakes == [29.5, 0.5]
    assert len(adapter.calls) == 1

    manual_clock.advance(61)
    await _publish(service, _event("같은 알림", NotificationLevel.WARNING))
    service.release()
    await _drained(service)

    assert adapter.delivered[-1] == ("같은 알림", "같은 알림 (1건 억제됨)")


# ── 보내지 않기로 한 알림은 줄에 남아 되풀이되지 않는다 ─────────────


async def test_filtered_alert_is_popped_after_wait(monkeypatch, manual_clock, sleeps):
    adapter = _ScriptedAdapter(manual_clock, {})
    service = _service(adapter, min_level=NotificationLevel.WARNING)
    dispatched: list[str] = []
    original = service._dispatch

    async def counting_dispatch(event: NotificationEvent) -> None:
        dispatched.append(event.title)
        await original(event)

    monkeypatch.setattr(service, "_dispatch", counting_dispatch)
    adapter.resume_at = manual_clock.monotonic() + 30
    await _publish(service, _event("I1", NotificationLevel.INFO))
    await _publish(service, _event("W2", NotificationLevel.WARNING))
    service.release()
    await _drained(service)

    assert sleeps == [30]
    assert dispatched == ["I1", "W2"]
    assert [t for t, _ in adapter.delivered] == ["W2"]
    assert not service._queue


# ── S5: 대기 중 stop은 유예 뒤 작업자를 취소하고 남은 건수를 남긴다 ──────


async def test_stop_during_wait_cancels_worker_and_drops(
    monkeypatch, manual_clock, caplog
):
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def blocked_sleep(delay: float, *args: Any) -> None:
        if delay > 0:
            entered.set()
            await gate.wait()
        await _REAL_SLEEP(0)

    monkeypatch.setattr(service_mod.asyncio, "sleep", blocked_sleep)
    adapter = _ScriptedAdapter(manual_clock, {0: 30.0})
    service = _service(adapter)
    await _publish(service, _event("W0", NotificationLevel.WARNING))
    await _publish(service, _event("C1", NotificationLevel.CRITICAL))
    service.release()
    await asyncio.wait_for(entered.wait(), _GUARD)

    monkeypatch.setattr(service_mod.asyncio, "sleep", _REAL_SLEEP)
    with caplog.at_level(logging.WARNING, logger="ante.notification.service"):
        await asyncio.wait_for(service.stop(grace=0.05), _GUARD)

    assert service._drain_task is not None and service._drain_task.done()
    assert any("2건" in r.getMessage() for r in caplog.records), caplog.records
    assert not service._critical and not service._queue
    assert adapter.delivered == []


# ── S6: 종료 뒤 그 자리 전송은 대기 중이면 요청 없이 곧 돌아온다 ──────


async def test_immediate_send_after_stop_does_not_wait(manual_clock, sleeps):
    created: list[int] = []

    def factory(*args: Any, **kwargs: Any) -> Any:
        created.append(1)
        raise AssertionError("세션을 만들면 안 된다")

    adapter = TelegramAdapter("123456:TESTFAKE", "-100111")
    adapter._resume_at = manual_clock.monotonic() + 30
    service = _service(adapter)
    service.release()
    await service.stop(grace=0.05)

    with patch("aiohttp.ClientSession", side_effect=factory):
        await asyncio.wait_for(
            _publish(service, _event("시스템 종료", NotificationLevel.CRITICAL)), 1.0
        )

    assert created == []
    assert sleeps == []


# ── S7: resume_at이 float이 아닌 어댑터는 지금과 같다 ───────────────


async def test_async_mock_adapter_is_unaffected(manual_clock, sleeps):
    adapter = AsyncMock()
    adapter.send_rich = AsyncMock(return_value=False)
    service = _service(adapter)
    await _publish(service, _event("W0", NotificationLevel.WARNING))
    await _publish(service, _event("W1", NotificationLevel.WARNING))
    service.release()
    await _drained(service)

    assert adapter.send_rich.await_count == 2
    assert sleeps == []
    assert not service._queue
