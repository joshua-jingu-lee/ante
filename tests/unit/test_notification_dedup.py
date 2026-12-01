"""알림 중복 방지 단위 테스트."""

from __future__ import annotations

import asyncio
import time as time_mod
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.eventbus.bus import EventBus
from ante.eventbus.events import NotificationEvent
from ante.notification.base import NotificationAdapter, NotificationLevel
from ante.notification.service import NotificationService


@pytest.fixture
def service():
    adapter = AsyncMock()
    adapter.send = AsyncMock(return_value=True)
    adapter.send_rich = AsyncMock(return_value=True)
    eventbus = MagicMock()
    eventbus.subscribe = MagicMock()
    return NotificationService(
        adapter=adapter,
        eventbus=eventbus,
        dedup_window=1.0,
    )


class TestDedupBasic:
    @pytest.mark.asyncio
    async def test_first_send_passes(self, service):
        """첫 발송은 정상 통과."""
        result = await service._send(
            NotificationLevel.INFO,
            "테스트 메시지",
        )
        assert result is True
        service._adapter.send.assert_called_once()

    @pytest.mark.asyncio
    async def test_duplicate_suppressed(self, service):
        """동일 메시지 재발송 억제."""
        await service._send(
            NotificationLevel.INFO,
            "테스트 메시지",
        )
        result = await service._send(
            NotificationLevel.INFO,
            "테스트 메시지",
        )
        assert result is False
        assert service._adapter.send.call_count == 1

    @pytest.mark.asyncio
    async def test_different_message_not_suppressed(self, service):
        """다른 메시지는 억제 안 함."""
        await service._send(NotificationLevel.INFO, "메시지 A")
        result = await service._send(NotificationLevel.INFO, "메시지 B")
        assert result is True
        assert service._adapter.send.call_count == 2

    @pytest.mark.asyncio
    async def test_critical_never_suppressed(self, service):
        """CRITICAL 레벨은 항상 발송."""
        await service._send(
            NotificationLevel.CRITICAL,
            "긴급 알림",
        )
        result = await service._send(
            NotificationLevel.CRITICAL,
            "긴급 알림",
        )
        assert result is True
        assert service._adapter.send.call_count == 2

    @pytest.mark.asyncio
    async def test_after_window_sends_again(self, service):
        """dedup_window 경과 후 재발송 허용."""
        service._dedup_window = 0.1

        await service._send(
            NotificationLevel.INFO,
            "테스트 메시지",
        )

        time_mod.sleep(0.15)

        result = await service._send(
            NotificationLevel.INFO,
            "테스트 메시지",
        )
        assert result is True
        assert service._adapter.send.call_count == 2


class TestDedupSuffix:
    @pytest.mark.asyncio
    async def test_suppressed_count_appended(self, service):
        """억제 후 재발송 시 억제 건수 부기."""
        service._dedup_window = 0.1

        # 첫 발송
        await service._send(NotificationLevel.INFO, "반복 알림")
        # 억제 2건
        await service._send(NotificationLevel.INFO, "반복 알림")
        await service._send(NotificationLevel.INFO, "반복 알림")

        time_mod.sleep(0.15)

        # window 후 재발송 — 억제 건수 부기
        await service._send(NotificationLevel.INFO, "반복 알림")

        assert service._adapter.send.call_count == 2
        last_call = service._adapter.send.call_args_list[-1]
        sent_message = last_call[0][1]
        assert "(2건 억제됨)" in sent_message


class TestDedupRichSend:
    @pytest.mark.asyncio
    async def test_rich_send_dedup(self, service):
        """send_rich도 중복 방지 동작."""
        await service._send_rich(
            NotificationLevel.WARNING,
            "제목",
            "본문 내용",
        )
        result = await service._send_rich(
            NotificationLevel.WARNING,
            "제목",
            "본문 내용",
        )
        assert result is False
        assert service._adapter.send_rich.call_count == 1

    @pytest.mark.asyncio
    async def test_rich_critical_not_suppressed(self, service):
        """send_rich에서도 CRITICAL은 억제 안 함."""
        await service._send_rich(
            NotificationLevel.CRITICAL,
            "긴급",
            "긴급 상세",
        )
        result = await service._send_rich(
            NotificationLevel.CRITICAL,
            "긴급",
            "긴급 상세",
        )
        assert result is True
        assert service._adapter.send_rich.call_count == 2


class ScriptedAdapter(NotificationAdapter):
    """호출 순서대로 ``script``의 결과를 낸다. 게이트가 있으면 열릴 때까지 막힌다."""

    def __init__(self, script: list[tuple[object, asyncio.Event | None]]) -> None:
        self.script = list(script)
        self.calls: list[tuple[str, str, str]] = []
        self.started = 0

    async def _run(self, method: str, title: str, body: str) -> bool:
        self.started += 1
        result, gate = self.script.pop(0) if self.script else (True, None)
        if gate is not None:
            await gate.wait()
        self.calls.append((method, title, body))
        if isinstance(result, BaseException):
            raise result
        return bool(result)

    async def send(self, level: NotificationLevel, message: str) -> bool:
        return await self._run("send", "", message)

    async def send_rich(
        self,
        level: NotificationLevel,
        title: str,
        body: str,
        metadata: dict | None = None,
    ) -> bool:
        return await self._run("send_rich", title, body)

    async def send_with_buttons(
        self, level: NotificationLevel, message: str, buttons: list
    ) -> bool:
        return await self._run("send_with_buttons", "", message)


TITLE = "봇 오류"
BODY = "bot-1 주문 실패"


def _alert(level: str = "error", **kwargs) -> NotificationEvent:
    return NotificationEvent(level=level, title=TITLE, message=BODY, **kwargs)


async def _until(predicate, *, guard: float = 5.0) -> None:
    async def _poll() -> None:
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(_poll(), timeout=guard)


async def _drained(svc: NotificationService) -> None:
    await _until(
        lambda: (
            not svc._critical
            and not svc._queue
            and (svc._drain_task is None or svc._drain_task.done())
        )
    )


def _live(adapter: NotificationAdapter, *, defer: bool = False):
    bus = EventBus()
    svc = NotificationService(adapter=adapter, eventbus=bus, dedup_window=60.0)
    svc.subscribe(defer=defer)
    return svc, bus


async def _publish(svc: NotificationService, bus: EventBus, event) -> None:
    await asyncio.wait_for(bus.publish(event), timeout=1.0)
    await _drained(svc)


class TestFailedSendDoesNotCountAsSent:
    """#3125: 어댑터가 성공을 돌려준 전송만 억제의 기준이 된다."""

    @pytest.mark.parametrize("first", [False, TimeoutError("느림")])
    async def test_republish_within_window_retries_after_failure(
        self, manual_clock, first
    ):
        adapter = ScriptedAdapter([(first, None)])
        svc, bus = _live(adapter)

        await _publish(svc, bus, _alert())
        manual_clock.advance(10)
        await _publish(svc, bus, _alert())

        assert len(adapter.calls) == 2
        assert "억제됨" not in adapter.calls[1][2]

    async def test_button_alert_retries_after_failure(self, manual_clock):
        adapter = ScriptedAdapter([(False, None)])
        svc, bus = _live(adapter)
        buttons = [[{"text": "승인", "callback_data": "x"}]]

        await _publish(svc, bus, _alert(buttons=buttons))
        manual_clock.advance(10)
        await _publish(svc, bus, _alert(buttons=buttons))

        assert [c[0] for c in adapter.calls] == ["send_with_buttons"] * 2

    async def test_deferred_failure_leaves_no_record(self, manual_clock):
        adapter = ScriptedAdapter([(False, None)])
        svc, bus = _live(adapter, defer=True)

        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)
        assert adapter.calls == []
        svc.release()
        await _drained(svc)
        manual_clock.advance(10)
        await _publish(svc, bus, _alert())

        assert len(adapter.calls) == 2

    async def test_send_cancelled_at_stop_grace_is_retried_in_place(self, manual_clock):
        gate = asyncio.Event()
        adapter = ScriptedAdapter([(True, gate)])
        svc, bus = _live(adapter)

        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)
        await _until(lambda: adapter.started == 1)
        task = svc._drain_task
        await svc.stop(grace=0.05)
        assert task is not None and task.cancelled()

        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)

        assert adapter.started == 2
        assert len(adapter.calls) == 1

    async def test_suppressed_while_failing_send_waits_is_carried(self, manual_clock):
        gate = asyncio.Event()
        adapter = ScriptedAdapter([(False, gate)])
        svc, bus = _live(adapter)
        await svc.stop()

        first = asyncio.create_task(bus.publish(_alert()))
        await _until(lambda: adapter.started == 1)
        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)
        assert adapter.started == 1

        gate.set()
        await asyncio.wait_for(first, timeout=1.0)
        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)

        assert len(adapter.calls) == 2
        assert adapter.calls[1][2].endswith(" (1건 억제됨)")

    async def test_suppressed_while_failing_resend_after_success_is_carried(
        self, manual_clock
    ):
        gate = asyncio.Event()
        adapter = ScriptedAdapter([(True, None), (False, gate)])
        svc, bus = _live(adapter)
        await svc.stop()

        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)
        manual_clock.advance(61)
        resend = asyncio.create_task(bus.publish(_alert()))
        await _until(lambda: adapter.started == 2)
        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)
        assert adapter.started == 2

        gate.set()
        await asyncio.wait_for(resend, timeout=1.0)
        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)

        assert len(adapter.calls) == 3
        assert adapter.calls[2][2] == BODY + " (1건 억제됨)"

    async def test_failure_restores_prior_suppressed_count(self, manual_clock):
        adapter = ScriptedAdapter([(True, None), (False, None)])
        svc, bus = _live(adapter)

        await _publish(svc, bus, _alert())
        manual_clock.advance(10)
        await _publish(svc, bus, _alert())
        manual_clock.advance(55)
        await _publish(svc, bus, _alert())
        manual_clock.advance(1)
        await _publish(svc, bus, _alert())

        assert len(adapter.calls) == 3
        assert adapter.calls[1][2].endswith(" (1건 억제됨)")
        assert adapter.calls[2][2].endswith(" (1건 억제됨)")

    async def test_later_record_is_not_undone_by_earlier_failure(self, manual_clock):
        gate = asyncio.Event()
        adapter = ScriptedAdapter([(False, gate), (True, None)])
        svc, bus = _live(adapter)
        await svc.stop()

        first = asyncio.create_task(bus.publish(_alert()))
        await _until(lambda: adapter.started == 1)
        manual_clock.advance(61)
        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)
        gate.set()
        await asyncio.wait_for(first, timeout=1.0)
        manual_clock.advance(10)
        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)

        assert adapter.started == 2

    async def test_failure_of_one_key_keeps_other_key_suppressed(self, manual_clock):
        adapter = ScriptedAdapter([(False, None), (True, None)])
        svc, bus = _live(adapter)
        other = NotificationEvent(level="error", title=TITLE, message="다른 본문")

        await _publish(svc, bus, _alert())
        await _publish(svc, bus, other)
        manual_clock.advance(10)
        await _publish(svc, bus, other)
        await _publish(svc, bus, _alert())

        assert [c[2] for c in adapter.calls] == [BODY, "다른 본문", BODY]

    async def test_publishers_do_not_wait_on_failing_sends(self, manual_clock):
        gate = asyncio.Event()
        adapter = ScriptedAdapter([(False, gate)] * 4)
        svc, bus = _live(adapter)

        for _ in range(3):
            await asyncio.wait_for(bus.publish(_alert()), timeout=0.5)
            manual_clock.advance(10)
        await _until(lambda: adapter.started == 1)
        assert len(svc._queue) == 3

        gate.set()
        await _drained(svc)
        assert adapter.started == 3


class TestOnlyRecordingCallsAreUndone:
    """억제로 끝난 호출과 CRITICAL은 기록을 남기지 않았으므로 되돌리지 않는다."""

    async def test_suppressed_call_keeps_the_success_record(self, manual_clock):
        adapter = ScriptedAdapter([])
        svc, bus = _live(adapter)

        await _publish(svc, bus, _alert())
        manual_clock.advance(10)
        await _publish(svc, bus, _alert())
        manual_clock.advance(10)
        await _publish(svc, bus, _alert())
        manual_clock.advance(41)
        await _publish(svc, bus, _alert())

        assert len(adapter.calls) == 2
        assert adapter.calls[1][2].endswith(" (2건 억제됨)")

    async def test_suppressed_during_successful_send_is_counted(self, manual_clock):
        gate = asyncio.Event()
        adapter = ScriptedAdapter([(True, gate)])
        svc, bus = _live(adapter)
        await svc.stop()

        first = asyncio.create_task(bus.publish(_alert()))
        await _until(lambda: adapter.started == 1)
        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)
        gate.set()
        await asyncio.wait_for(first, timeout=1.0)
        manual_clock.advance(10)
        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)
        manual_clock.advance(51)
        await asyncio.wait_for(bus.publish(_alert()), timeout=1.0)

        assert len(adapter.calls) == 2
        assert adapter.calls[1][2].endswith(" (2건 억제됨)")

    async def test_critical_failure_leaves_cache_untouched(self, manual_clock):
        adapter = ScriptedAdapter([(True, None), (False, None)])
        svc, bus = _live(adapter)

        await _publish(svc, bus, _alert())
        before = dict(svc._dedup_cache)
        await _publish(svc, bus, _alert("critical"))
        manual_clock.advance(10)
        await _publish(svc, bus, _alert("critical"))

        assert svc._dedup_cache == before
        assert len(adapter.calls) == 3


class TestSuccessfulSendUnchanged:
    """성공한 전송·CRITICAL·창이 끝난 뒤는 지금과 같다(회귀 고정)."""

    async def test_success_suppresses_then_reports_count(self, manual_clock):
        adapter = ScriptedAdapter([])
        svc, bus = _live(adapter)

        await _publish(svc, bus, _alert())
        manual_clock.advance(10)
        await _publish(svc, bus, _alert())
        manual_clock.advance(55)
        await _publish(svc, bus, _alert())

        assert len(adapter.calls) == 2
        assert adapter.calls[1][2] == BODY + " (1건 억제됨)"

    async def test_success_then_republish_within_window_is_suppressed(
        self, manual_clock
    ):
        adapter = ScriptedAdapter([])
        svc, bus = _live(adapter)

        await _publish(svc, bus, _alert())
        manual_clock.advance(10)
        await _publish(svc, bus, _alert())

        assert len(adapter.calls) == 1

    async def test_critical_failure_then_republish_is_sent(self, manual_clock):
        adapter = ScriptedAdapter([(False, None)])
        svc, bus = _live(adapter)

        await _publish(svc, bus, _alert("critical"))
        manual_clock.advance(10)
        await _publish(svc, bus, _alert("critical"))

        assert len(adapter.calls) == 2

    async def test_failure_then_republish_after_window_is_sent(self, manual_clock):
        adapter = ScriptedAdapter([(False, None)])
        svc, bus = _live(adapter)

        await _publish(svc, bus, _alert())
        manual_clock.advance(61)
        await _publish(svc, bus, _alert())

        assert len(adapter.calls) == 2
        assert "억제됨" not in adapter.calls[1][2]
