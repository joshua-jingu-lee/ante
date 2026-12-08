"""Notification 모듈 단위 테스트.

NotificationService는 NotificationEvent 단일 구독으로 동작한다.
개별 도메인 이벤트 핸들러는 제거되었으며,
각 모듈이 NotificationEvent를 직접 발행하는 구조.
"""

import asyncio
import inspect
from datetime import datetime, time, timedelta, timezone

import pytest

from ante.eventbus import EventBus
from ante.eventbus.events import NotificationEvent
from ante.notification.base import NotificationAdapter, NotificationLevel
from ante.notification.service import NotificationService
from ante.notification.telegram import LEVEL_EMOJI, TelegramAdapter


def _kst(hour: int, minute: int) -> datetime:
    """그 시각을 KST aware 값으로 만든다. 무음 시간대는 KST로 판정한다(#2791)."""
    return datetime(2026, 1, 2, hour, minute, tzinfo=timezone(timedelta(hours=9)))


# ── NotificationLevel ────────────────────────────────


class TestNotificationLevel:
    def test_values(self):
        """레벨 값."""
        assert NotificationLevel.CRITICAL == "critical"
        assert NotificationLevel.ERROR == "error"
        assert NotificationLevel.WARNING == "warning"
        assert NotificationLevel.INFO == "info"

    def test_ordering(self):
        """레벨 비교 가능."""
        levels = [
            NotificationLevel.CRITICAL,
            NotificationLevel.ERROR,
            NotificationLevel.WARNING,
            NotificationLevel.INFO,
        ]
        assert len(levels) == 4


# ── NotificationAdapter ABC ──────────────────────────


class TestNotificationAdapterABC:
    def test_cannot_instantiate(self):
        """ABC 직접 인스턴스화 불가."""
        with pytest.raises(TypeError):
            NotificationAdapter()


# ── TelegramAdapter ──────────────────────────────────


class TestTelegramAdapter:
    def test_init(self):
        """초기화."""
        adapter = TelegramAdapter("token123", "chat456")
        assert adapter._bot_token == "token123"
        assert adapter._chat_id == "chat456"

    def test_level_emoji_mapping(self):
        """레벨별 이모지 매핑."""
        assert LEVEL_EMOJI[NotificationLevel.CRITICAL] is not None
        assert LEVEL_EMOJI[NotificationLevel.ERROR] is not None
        assert LEVEL_EMOJI[NotificationLevel.WARNING] is not None
        assert LEVEL_EMOJI[NotificationLevel.INFO] is not None


# ── MockAdapter ──────────────────────────────────────


class MockAdapter(NotificationAdapter):
    """테스트용 Mock 어댑터 (send_with_buttons 지원)."""

    def __init__(self) -> None:
        self.sent: list[tuple[NotificationLevel, str]] = []
        self.sent_rich: list[dict] = []
        self.sent_buttons: list[dict] = []

    async def send(self, level: NotificationLevel, message: str) -> bool:
        self.sent.append((level, message))
        return True

    async def send_rich(
        self,
        level: NotificationLevel,
        title: str,
        body: str,
        metadata: dict | None = None,
    ) -> bool:
        self.sent_rich.append(
            {
                "level": level,
                "title": title,
                "body": body,
                "metadata": metadata,
            }
        )
        return True

    async def send_with_buttons(
        self,
        level: NotificationLevel,
        message: str,
        buttons: list[list[dict]],
    ) -> bool:
        self.sent_buttons.append(
            {
                "level": level,
                "message": message,
                "buttons": buttons,
            }
        )
        return True


class BasicMockAdapter(NotificationAdapter):
    """send_with_buttons 미지원 어댑터."""

    def __init__(self) -> None:
        self.sent_rich: list[dict] = []

    async def send(self, level: NotificationLevel, message: str) -> bool:
        return True

    async def send_rich(
        self,
        level: NotificationLevel,
        title: str,
        body: str,
        metadata: dict | None = None,
    ) -> bool:
        self.sent_rich.append({"title": title, "body": body})
        return True


# ── NotificationService ──────────────────────────────


class TestNotificationService:
    @pytest.fixture
    def adapter(self):
        return MockAdapter()

    @pytest.fixture
    def eventbus(self):
        return EventBus()

    @pytest.fixture
    def service(self, adapter, eventbus):
        svc = NotificationService(
            adapter=adapter,
            eventbus=eventbus,
        )
        svc.subscribe()
        return svc

    async def test_notification_event(self, service, eventbus, adapter):
        """NotificationEvent → send_rich 호출."""
        await eventbus.publish(
            NotificationEvent(
                level="info",
                title="테스트 알림",
                message="상세 내용",
            )
        )
        await _drained(service)
        assert len(adapter.sent_rich) == 1
        assert adapter.sent_rich[0]["title"] == "테스트 알림"
        assert adapter.sent_rich[0]["body"] == "상세 내용"

    async def test_notification_with_category(self, service, eventbus, adapter):
        """category 포함 알림."""
        await eventbus.publish(
            NotificationEvent(
                level="warning",
                title="대사 불일치",
                message="3건 보정",
                category="broker",
            )
        )
        await _drained(service)
        assert len(adapter.sent_rich) == 1
        assert adapter.sent_rich[0]["title"] == "대사 불일치"
        assert adapter.sent_rich[0]["body"] == "3건 보정"

    async def test_notification_with_buttons(self, service, eventbus, adapter):
        """buttons 포함 알림 → send_with_buttons 호출."""
        buttons = [
            [
                {"text": "승인", "callback_data": "approve:1"},
                {"text": "거절", "callback_data": "reject:1"},
            ]
        ]
        await eventbus.publish(
            NotificationEvent(
                level="info",
                title="결재 요청",
                message="봇 등록 결재",
                category="approval",
                buttons=buttons,
            )
        )
        await _drained(service)
        assert len(adapter.sent_buttons) == 1
        assert adapter.sent_buttons[0]["buttons"] == buttons
        assert "결재 요청" in adapter.sent_buttons[0]["message"]
        # send_rich는 호출되지 않음
        await _drained(service)
        assert len(adapter.sent_rich) == 0

    async def test_notification_buttons_fallback_to_send_rich(self, eventbus):
        """send_with_buttons 미지원 어댑터 → send_rich fallback."""
        adapter = BasicMockAdapter()
        svc = NotificationService(adapter=adapter, eventbus=eventbus)
        svc.subscribe()

        buttons = [[{"text": "OK", "callback_data": "ok"}]]
        await eventbus.publish(
            NotificationEvent(
                level="info",
                title="테스트",
                message="본문",
                buttons=buttons,
            )
        )
        # send_with_buttons 없으므로 send_rich fallback
        await _drained(svc)
        assert len(adapter.sent_rich) == 1
        assert adapter.sent_rich[0]["title"] == "테스트"

    async def test_error_level_notification(self, service, eventbus, adapter):
        """ERROR 레벨 NotificationEvent 발송."""
        await eventbus.publish(
            NotificationEvent(
                level="error",
                title="봇 에러",
                message="Connection timeout",
                category="bot",
            )
        )
        await _drained(service)
        assert len(adapter.sent_rich) == 1
        assert adapter.sent_rich[0]["level"] == NotificationLevel.ERROR
        assert adapter.sent_rich[0]["title"] == "봇 에러"

    async def test_critical_level_notification(self, service, eventbus, adapter):
        """CRITICAL 레벨 NotificationEvent 발송."""
        await eventbus.publish(
            NotificationEvent(
                level="critical",
                title="거래 상태 변경",
                message="active → halted (일일 손실 한도 초과)",
                category="system",
            )
        )
        await _drained(service)
        assert len(adapter.sent_rich) == 1
        assert adapter.sent_rich[0]["level"] == NotificationLevel.CRITICAL

    async def test_min_level_filter(self, adapter, eventbus):
        """min_level 이하만 발송."""
        svc = NotificationService(
            adapter=adapter,
            eventbus=eventbus,
            min_level=NotificationLevel.ERROR,
        )
        svc.subscribe()

        # INFO 레벨 알림 — 필터됨
        await eventbus.publish(
            NotificationEvent(
                level="info",
                title="필터 테스트",
            )
        )
        await _drained(svc)
        assert len(adapter.sent_rich) == 0

        # ERROR 레벨 알림 — 발송됨
        await eventbus.publish(
            NotificationEvent(
                level="error",
                title="에러 알림",
            )
        )
        await _drained(svc)
        assert len(adapter.sent_rich) == 1

    async def test_critical_always_sent(self, adapter, eventbus):
        """CRITICAL은 min_level 무시하고 항상 발송."""
        svc = NotificationService(
            adapter=adapter,
            eventbus=eventbus,
            min_level=NotificationLevel.ERROR,
        )
        svc.subscribe()

        await eventbus.publish(
            NotificationEvent(
                level="critical",
                title="긴급",
            )
        )
        await _drained(svc)
        assert len(adapter.sent_rich) == 1

    @pytest.mark.parametrize("manual_clock", [_kst(12, 0)], indirect=True)
    async def test_quiet_hours_blocks(self, adapter, eventbus, manual_clock):
        """quiet_hours 동안 비긴급 알림 차단."""
        svc = NotificationService(
            adapter=adapter,
            eventbus=eventbus,
            quiet_start=time(0, 0),
            quiet_end=time(23, 59),
        )
        svc.subscribe()

        await eventbus.publish(
            NotificationEvent(
                level="info",
                title="조용한 시간",
            )
        )
        await _drained(svc)
        assert len(adapter.sent_rich) == 0

    @pytest.mark.parametrize("manual_clock", [_kst(12, 0)], indirect=True)
    async def test_quiet_hours_allows_critical(self, adapter, eventbus, manual_clock):
        """quiet_hours 중에도 CRITICAL은 발송."""
        svc = NotificationService(
            adapter=adapter,
            eventbus=eventbus,
            quiet_start=time(0, 0),
            quiet_end=time(23, 59),
        )
        svc.subscribe()

        await eventbus.publish(
            NotificationEvent(
                level="critical",
                title="긴급 알림",
            )
        )
        await _drained(svc)
        assert len(adapter.sent_rich) == 1

    @pytest.mark.parametrize(
        ("manual_clock", "quiet_start", "quiet_end", "expected_sent"),
        [
            (_kst(12, 0), time(0, 0), time(23, 59), 0),
            (_kst(20, 0), time(9, 0), time(18, 0), 1),
            (_kst(23, 30), time(22, 0), time(7, 0), 0),
            (_kst(3, 0), time(22, 0), time(7, 0), 0),
            (_kst(12, 0), time(22, 0), time(7, 0), 1),
        ],
        indirect=["manual_clock"],
        ids=[
            "day-window-inside",
            "day-window-outside",
            "overnight-before-midnight",
            "overnight-after-midnight",
            "overnight-outside",
        ],
    )
    async def test_quiet_hours_window(
        self, adapter, eventbus, manual_clock, quiet_start, quiet_end, expected_sent
    ):
        """무음 창 안의 INFO는 막히고 창 밖은 나간다(자정을 넘는 창 포함)."""
        svc = NotificationService(
            adapter=adapter,
            eventbus=eventbus,
            quiet_start=quiet_start,
            quiet_end=quiet_end,
        )
        svc.subscribe()

        await eventbus.publish(NotificationEvent(level="info", title="무음 판정"))
        await _drained(svc)
        assert len(adapter.sent_rich) == expected_sent

    async def test_subscribe_registers_events(self, adapter, eventbus):
        """subscribe()는 NotificationEvent + ConfigChangedEvent를 구독한다."""
        from ante.eventbus.events import ConfigChangedEvent

        svc = NotificationService(adapter=adapter, eventbus=eventbus)
        svc.subscribe()

        handlers = eventbus._handlers
        assert NotificationEvent in handlers
        assert ConfigChangedEvent in handlers
        assert len(handlers) == 2

    async def test_no_instrument_service_dependency(self):
        """생성자에 instrument_service 파라미터가 없다."""
        sig = inspect.signature(NotificationService.__init__)
        param_names = list(sig.parameters.keys())
        assert "instrument_service" not in param_names

    async def test_telegram_disabled_blocks_non_critical(self, adapter, eventbus):
        """telegram_enabled=False이면 비긴급 알림을 발송하지 않는다 (Refs #997)."""
        svc = NotificationService(
            adapter=adapter,
            eventbus=eventbus,
            telegram_enabled=False,
        )
        svc.subscribe()

        await eventbus.publish(
            NotificationEvent(
                level="info",
                title="테스트 알림",
                message="발송되지 않아야 함",
            )
        )
        await _drained(svc)
        assert len(adapter.sent_rich) == 0

    async def test_telegram_disabled_allows_critical(self, adapter, eventbus):
        """telegram_enabled=False여도 CRITICAL은 발송된다 (Refs #997)."""
        svc = NotificationService(
            adapter=adapter,
            eventbus=eventbus,
            telegram_enabled=False,
        )
        svc.subscribe()

        await eventbus.publish(
            NotificationEvent(
                level="critical",
                title="긴급 알림",
                message="이것은 발송되어야 함",
            )
        )
        await _drained(svc)
        assert len(adapter.sent_rich) == 1

    async def test_telegram_enabled_config_change(self, adapter, eventbus):
        """ConfigChangedEvent로 telegram_enabled 동적 변경 (Refs #997)."""
        from ante.eventbus.events import ConfigChangedEvent

        svc = NotificationService(
            adapter=adapter,
            eventbus=eventbus,
            telegram_enabled=True,
        )
        svc.subscribe()

        # telegram_enabled=false로 변경
        await eventbus.publish(
            ConfigChangedEvent(
                category="notification",
                key="notification.telegram_enabled",
                old_value='"true"',
                new_value='"false"',
                changed_by="test",
            )
        )
        assert svc._telegram_enabled is False

        # INFO 알림 발송 시도 — 차단됨
        await eventbus.publish(
            NotificationEvent(
                level="info",
                title="차단될 알림",
            )
        )
        await _drained(svc)
        assert len(adapter.sent_rich) == 0

        # 다시 true로 변경
        await eventbus.publish(
            ConfigChangedEvent(
                category="notification",
                key="notification.telegram_enabled",
                old_value='"false"',
                new_value='"true"',
                changed_by="test",
            )
        )
        assert svc._telegram_enabled is True

        # 이제 발송됨
        await eventbus.publish(
            NotificationEvent(
                level="info",
                title="발송될 알림",
            )
        )
        await _drained(svc)
        assert len(adapter.sent_rich) == 1

    async def test_min_level_config_change(self, adapter, eventbus):
        """ConfigChangedEvent로 notification.min_level을 동적 변경."""
        from ante.eventbus.events import ConfigChangedEvent

        svc = NotificationService(
            adapter=adapter,
            eventbus=eventbus,
            min_level=NotificationLevel.INFO,
        )
        svc.subscribe()

        await eventbus.publish(
            ConfigChangedEvent(
                category="notification",
                key="notification.min_level",
                old_value='"info"',
                new_value='"error"',
                changed_by="test",
            )
        )
        assert svc._min_level == NotificationLevel.ERROR

        await eventbus.publish(NotificationEvent(level="warning", title="차단"))
        await _drained(svc)
        assert len(adapter.sent_rich) == 0

        await eventbus.publish(NotificationEvent(level="error", title="발송"))
        await _drained(svc)
        assert len(adapter.sent_rich) == 1

    async def test_invalid_min_level_config_change_ignored(self, adapter, eventbus):
        """유효하지 않은 notification.min_level 변경은 기존 값을 유지."""
        from ante.eventbus.events import ConfigChangedEvent

        svc = NotificationService(
            adapter=adapter,
            eventbus=eventbus,
            min_level=NotificationLevel.INFO,
        )
        svc.subscribe()

        await eventbus.publish(
            ConfigChangedEvent(
                category="notification",
                key="notification.min_level",
                old_value='"info"',
                new_value='"important"',
                changed_by="test",
            )
        )
        assert svc._min_level == NotificationLevel.INFO


# ── parse_quiet_hours ─────────────────────────────


class TestParseQuietHours:
    def test_valid_format(self):
        """정상 형식 파싱."""
        from ante.notification.service import parse_quiet_hours

        result = parse_quiet_hours("23:00-07:00")
        assert result == (time(23, 0), time(7, 0))

    def test_with_spaces(self):
        """공백 포함 형식 파싱."""
        from ante.notification.service import parse_quiet_hours

        result = parse_quiet_hours("23:00 - 07:00")
        assert result == (time(23, 0), time(7, 0))

    def test_invalid_format_returns_none(self):
        """잘못된 형식은 None 반환."""
        from ante.notification.service import parse_quiet_hours

        assert parse_quiet_hours("invalid") is None
        assert parse_quiet_hours("") is None
        assert parse_quiet_hours("25:00-07:00") is None

    def test_midnight_range(self):
        """자정 포함 범위."""
        from ante.notification.service import parse_quiet_hours

        result = parse_quiet_hours("00:00-06:00")
        assert result == (time(0, 0), time(6, 0))


# ── ConfigChangedEvent → quiet_hours 갱신 ─────────


class TestQuietHoursConfigChange:
    @pytest.fixture
    def adapter(self):
        return MockAdapter()

    @pytest.fixture
    def eventbus(self):
        return EventBus()

    @pytest.fixture
    def service(self, adapter, eventbus):
        svc = NotificationService(adapter=adapter, eventbus=eventbus)
        svc.subscribe()
        return svc

    async def test_config_change_updates_quiet_hours(self, service, eventbus):
        """ConfigChangedEvent로 quiet_hours 갱신."""
        from ante.eventbus.events import ConfigChangedEvent

        await eventbus.publish(
            ConfigChangedEvent(
                category="notification",
                key="notification.quiet_hours",
                old_value="",
                new_value='"23:00-07:00"',
                changed_by="test",
            )
        )
        assert service._quiet_start == time(23, 0)
        assert service._quiet_end == time(7, 0)

    async def test_config_change_clears_quiet_hours(self, service, eventbus):
        """빈 값으로 quiet_hours 비활성화."""
        from ante.eventbus.events import ConfigChangedEvent

        # 먼저 설정
        service._quiet_start = time(23, 0)
        service._quiet_end = time(7, 0)

        await eventbus.publish(
            ConfigChangedEvent(
                category="notification",
                key="notification.quiet_hours",
                old_value='"23:00-07:00"',
                new_value='""',
                changed_by="test",
            )
        )
        assert service._quiet_start is None
        assert service._quiet_end is None

    async def test_config_change_ignores_other_keys(self, service, eventbus):
        """다른 키 변경은 무시."""
        from ante.eventbus.events import ConfigChangedEvent

        service._quiet_start = time(23, 0)
        service._quiet_end = time(7, 0)

        await eventbus.publish(
            ConfigChangedEvent(
                category="system",
                key="system.log_level",
                old_value='"INFO"',
                new_value='"DEBUG"',
                changed_by="test",
            )
        )
        # 변경 없음
        assert service._quiet_start == time(23, 0)
        assert service._quiet_end == time(7, 0)

    async def test_config_change_invalid_format(self, service, eventbus):
        """잘못된 형식이면 quiet_hours 비활성화."""
        from ante.eventbus.events import ConfigChangedEvent

        service._quiet_start = time(23, 0)
        service._quiet_end = time(7, 0)

        await eventbus.publish(
            ConfigChangedEvent(
                category="notification",
                key="notification.quiet_hours",
                old_value='"23:00-07:00"',
                new_value='"invalid"',
                changed_by="test",
            )
        )
        assert service._quiet_start is None
        assert service._quiet_end is None


# ── 기동 중 쌓기 · 해제 뒤 전송 · 정지 (#3109) ─────────


class GatedAdapter(NotificationAdapter):
    """보낸 제목을 기록한다. ``blocked`` 의 제목은 ``gate`` 가 열릴 때까지 막힌다."""

    def __init__(self, blocked: set[str] | None = None) -> None:
        self.blocked = blocked or set()
        self.gate = asyncio.Event()
        self.started: list[str] = []
        self.delivered: list[str] = []

    async def send(self, level: NotificationLevel, message: str) -> bool:
        return True

    async def send_rich(
        self,
        level: NotificationLevel,
        title: str,
        body: str,
        metadata: dict | None = None,
    ) -> bool:
        self.started.append(title)
        if title in self.blocked:
            await self.gate.wait()
        self.delivered.append(title)
        return True


def _event(title: str, level: str = "info") -> NotificationEvent:
    return NotificationEvent(level=level, title=title, message=f"{title} 본문")


async def _until(predicate, *, guard: float = 5.0) -> None:
    async def _poll() -> None:
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(_poll(), timeout=guard)


async def _drained(svc: NotificationService) -> None:
    """두 줄이 비고 작업자가 끝날 때까지 기다린다."""
    await _until(
        lambda: (
            not svc._critical
            and not svc._queue
            and (svc._drain_task is None or svc._drain_task.done())
        )
    )


def _deferred(adapter: NotificationAdapter, **kwargs) -> tuple:
    bus = EventBus()
    svc = NotificationService(adapter=adapter, eventbus=bus, **kwargs)
    svc.subscribe(defer=True)
    return svc, bus


class TestDeferredDelivery:
    async def test_events_wait_until_release_then_critical_goes_first(self):
        """쌓는 중의 알림은 해제 뒤 CRITICAL이 먼저, 나머지는 발행 순서대로 나간다."""
        adapter = GatedAdapter()
        svc, bus = _deferred(adapter)

        await bus.publish(_event("A"))
        await bus.publish(_event("K", level="critical"))
        await bus.publish(_event("B", level="error"))
        assert adapter.started == []

        svc.release()
        await _until(lambda: len(adapter.delivered) == 3)

        assert adapter.delivered == ["K", "A", "B"]

    async def test_non_critical_published_during_drain_goes_after_queue(self):
        """해제 뒤 큐를 비우는 중에 낸 CRITICAL이 아닌 알림은 큐 뒤에 붙는다."""
        adapter = GatedAdapter(blocked={"A"})
        svc, bus = _deferred(adapter)
        await bus.publish(_event("A"))
        await bus.publish(_event("B"))

        svc.release()
        await _until(lambda: adapter.started == ["A"])
        await bus.publish(_event("C", level="error"))
        assert adapter.started == ["A"]

        adapter.gate.set()
        await _until(lambda: len(adapter.delivered) == 3)
        assert adapter.delivered == ["A", "B", "C"]

    async def test_published_while_last_item_sending_goes_after_it(self):
        """마지막 건을 보내는 중에 낸 알림은 그 뒤에 닿는다(보낸 뒤 꺼내기)."""
        adapter = GatedAdapter(blocked={"A"})
        svc, bus = _deferred(adapter)
        await bus.publish(_event("A"))

        svc.release()
        await _until(lambda: adapter.started == ["A"])
        await bus.publish(_event("C"))
        assert adapter.started == ["A"]

        adapter.gate.set()
        await _until(lambda: len(adapter.delivered) == 2)
        assert adapter.delivered == ["A", "C"]

    async def test_critical_during_drain_goes_after_sending_item_before_queue(self):
        """큐를 비우는 중에 낸 CRITICAL은 보내는 중인 건 다음, 남은 큐 앞에 나간다."""
        adapter = GatedAdapter(blocked={"A"})
        svc, bus = _deferred(adapter)
        await bus.publish(_event("A"))
        await bus.publish(_event("B"))

        svc.release()
        await _until(lambda: adapter.started == ["A"])
        await bus.publish(_event("K", level="critical"))
        assert adapter.started == ["A"]

        adapter.gate.set()
        await _until(lambda: len(adapter.delivered) == 3)
        assert adapter.delivered == ["A", "K", "B"]

    async def test_after_drain_next_event_is_sent(self):
        """큐가 빈 뒤 낸 알림은 작업자가 다시 떠서 보낸다."""
        adapter = GatedAdapter()
        svc, bus = _deferred(adapter)
        await bus.publish(_event("A"))
        svc.release()
        await _until(lambda: adapter.delivered == ["A"])

        await bus.publish(_event("B"))
        await _drained(svc)

        assert adapter.delivered == ["A", "B"]

    async def test_filters_and_dedup_apply_at_send_time(self):
        """최소 레벨·중복 억제는 쌓을 때가 아니라 보낼 때 평소의 경로로 판정한다."""
        from ante.eventbus.events import ConfigChangedEvent

        adapter = GatedAdapter()
        svc, bus = _deferred(adapter, min_level=NotificationLevel.ERROR)
        await bus.publish(_event("I"))
        await bus.publish(_event("W", level="warning"))
        await bus.publish(_event("D", level="error"))
        await bus.publish(_event("D", level="error"))
        await bus.publish(
            ConfigChangedEvent(
                category="notification",
                key="notification.min_level",
                old_value='"error"',
                new_value='"warning"',
                changed_by="test",
            )
        )

        svc.release()
        await _until(lambda: svc._drain_task is not None and svc._drain_task.done())

        assert adapter.delivered == ["W", "D"]

    async def test_one_failing_item_does_not_drop_the_rest(self, caplog):
        """한 건의 처리 실패가 나머지 큐를 버리지 않고, 실패는 로그로 남는다."""
        import logging

        adapter = GatedAdapter()
        svc, bus = _deferred(adapter)
        await bus.publish(_event("bad", level="bogus"))
        await bus.publish(_event("A"))

        with caplog.at_level(logging.ERROR, logger="ante.notification.service"):
            svc.release()
            await _until(lambda: svc._drain_task.done())

        assert adapter.delivered == ["A"]
        assert any("알림 전송 실패" in r.message for r in caplog.records)

    async def test_stop_waits_for_drain(self):
        """정지는 큐를 다 비울 때까지 기다린다."""
        adapter = GatedAdapter(blocked={"A"})
        svc, bus = _deferred(adapter)
        await bus.publish(_event("A"))
        await bus.publish(_event("B"))
        svc.release()
        await _until(lambda: adapter.started == ["A"])

        asyncio.get_running_loop().call_later(0.05, adapter.gate.set)
        await svc.stop(grace=5.0)

        assert adapter.delivered == ["A", "B"]

    async def test_stop_returns_after_timeout_with_blocked_adapter(self, caplog):
        """막힌 어댑터에서 정지는 제한 시간 뒤 작업자를 취소하고 남은 건수를 남긴다."""
        import logging

        adapter = GatedAdapter(blocked={"A"})
        svc, bus = _deferred(adapter)
        await bus.publish(_event("A"))
        await bus.publish(_event("B"))
        svc.release()
        await _until(lambda: adapter.started == ["A"])

        loop = asyncio.get_running_loop()
        started = loop.time()
        with caplog.at_level(logging.WARNING, logger="ante.notification.service"):
            await asyncio.wait_for(svc.stop(grace=0.05), timeout=2.0)
        elapsed = loop.time() - started

        assert 0.05 <= elapsed < 2.0
        assert svc._drain_task.cancelled()
        assert adapter.delivered == []
        assert any("2건" in r.message for r in caplog.records)

    def test_stop_timeout_defaults_to_five_seconds(self):
        """정지의 기본 제한 시간은 5초다."""
        param = inspect.signature(NotificationService.stop).parameters["grace"]
        assert param.default == 5.0

    def test_adapter_property_returns_same_instance(self):
        """``adapter`` 는 서비스가 보내는 데 쓰는 바로 그 인스턴스다."""
        adapter = GatedAdapter()
        svc = NotificationService(adapter=adapter, eventbus=EventBus())
        assert svc.adapter is adapter


# ── 항상 큐 · CRITICAL 줄 · 작업자 수명 · 정지 (#3112) ─────────


def _released(adapter: NotificationAdapter, **kwargs) -> tuple:
    bus = EventBus()
    svc = NotificationService(adapter=adapter, eventbus=bus, **kwargs)
    svc.subscribe()
    return svc, bus


class TestAlwaysQueue:
    async def test_publish_returns_while_send_is_blocked(self):
        """해제된 서비스에서 발행은 막힌 전송을 기다리지 않고 돌아온다."""
        adapter = GatedAdapter(blocked={"A"})
        svc, bus = _released(adapter)

        await asyncio.wait_for(bus.publish(_event("A")), timeout=1.0)
        await _until(lambda: adapter.started == ["A"])
        await asyncio.wait_for(bus.publish(_event("K", level="critical")), timeout=1.0)
        assert adapter.delivered == []

        adapter.gate.set()
        await _drained(svc)
        assert adapter.delivered == ["A", "K"]

    async def test_criticals_jump_queue_in_order_after_sending_item(self):
        """CRITICAL은 앞선 CRITICAL 뒤·나머지 앞에, 보내는 중인 건은 앞지르지 않는다."""
        adapter = GatedAdapter(blocked={"A"})
        svc, bus = _released(adapter)

        await bus.publish(_event("A"))
        await _until(lambda: adapter.started == ["A"])
        await bus.publish(_event("B"))
        await bus.publish(_event("K1", level="critical"))
        await bus.publish(_event("C", level="warning"))
        await bus.publish(_event("K2", level="critical"))
        assert adapter.started == ["A"]

        adapter.gate.set()
        await _drained(svc)
        assert adapter.delivered == ["A", "K1", "K2", "B", "C"]

    async def test_critical_arriving_mid_send_is_not_lost_nor_resends_item(self):
        """보내는 중에 CRITICAL이 오면 보낸 건은 한 번만, CRITICAL은 그다음에 나간다."""
        adapter = GatedAdapter(blocked={"A"})
        svc, bus = _released(adapter)

        await bus.publish(_event("A"))
        await _until(lambda: adapter.started == ["A"])
        await bus.publish(_event("K", level="critical"))

        adapter.gate.set()
        await _drained(svc)
        assert adapter.started == ["A", "K"]
        assert adapter.delivered == ["A", "K"]

    async def test_release_with_only_critical_queued_sends_it(self):
        """쌓는 중에 CRITICAL만 넣고 해제해도 나간다."""
        adapter = GatedAdapter()
        svc, bus = _deferred(adapter)
        await bus.publish(_event("K", level="critical"))
        assert adapter.started == []

        svc.release()
        await _drained(svc)
        assert adapter.delivered == ["K"]

    async def test_worker_cancelled_from_outside_is_restarted_by_next_event(self):
        """작업자가 밖에서 취소돼 끝나도 다음 알림이 작업자를 다시 띄운다."""
        adapter = GatedAdapter()
        svc, bus = _released(adapter)
        await bus.publish(_event("A"))
        await _drained(svc)
        dead = asyncio.create_task(asyncio.sleep(3600))
        dead.cancel()
        await asyncio.gather(dead, return_exceptions=True)
        svc._drain_task = dead

        await bus.publish(_event("B"))
        await _drained(svc)
        assert adapter.delivered == ["A", "B"]

    async def test_failing_item_does_not_stop_next_one_after_release(self, caplog):
        """해제 뒤에도 한 건의 처리 예외가 다음 건의 전송을 막지 않는다."""
        import logging

        adapter = GatedAdapter()
        svc, bus = _released(adapter)
        with caplog.at_level(logging.ERROR, logger="ante.notification.service"):
            await bus.publish(_event("bad", level="bogus"))
            await bus.publish(_event("A"))
            await _drained(svc)

        assert adapter.delivered == ["A"]
        assert any("알림 전송 실패" in r.message for r in caplog.records)

    async def test_stop_counts_and_drops_both_lanes(self, caplog):
        """정지의 유예가 지나면 두 줄에 남은 건수를 함께 남기고 버린다."""
        import logging

        adapter = GatedAdapter(blocked={"A"})
        svc, bus = _released(adapter)
        await bus.publish(_event("A"))
        await _until(lambda: adapter.started == ["A"])
        await bus.publish(_event("B"))
        await bus.publish(_event("K", level="critical"))

        with caplog.at_level(logging.WARNING, logger="ante.notification.service"):
            await asyncio.wait_for(svc.stop(grace=0.05), timeout=2.0)

        assert adapter.delivered == []
        assert any("3건" in r.message for r in caplog.records)
        assert not svc._critical and not svc._queue

    async def test_event_after_stop_is_sent_in_place(self):
        """정지 뒤의 알림은 큐에 넣지 않고 그 자리에서 보낸다."""
        adapter = GatedAdapter()
        svc, bus = _released(adapter)
        await svc.stop()

        await bus.publish(_event("A"))

        assert adapter.delivered == ["A"]
        assert svc._drain_task is None or svc._drain_task.done()

    async def test_event_racing_stop_wait_is_sent_not_dropped(self, caplog):
        """정지가 작업자를 기다리는 틈에 낸 알림이 정지 모르게 버려지지 않는다."""
        import logging

        bus = EventBus()

        class _RaceAdapter(GatedAdapter):
            async def send_rich(self, level, title, body, metadata=None):
                sent = await super().send_rich(level, title, body, metadata)
                if title == "A":
                    asyncio.get_running_loop().call_soon(
                        lambda: asyncio.ensure_future(bus.publish(_event("B")))
                    )
                return sent

        adapter = _RaceAdapter(blocked={"A"})
        svc = NotificationService(adapter=adapter, eventbus=bus)
        svc.subscribe()
        await bus.publish(_event("A"))
        await _until(lambda: adapter.started == ["A"])

        with caplog.at_level(logging.WARNING, logger="ante.notification.service"):
            stopping = asyncio.create_task(svc.stop(grace=5.0))
            await asyncio.sleep(0)
            adapter.gate.set()
            await stopping
            await _until(lambda: "B" in adapter.delivered)

        assert adapter.delivered == ["A", "B"]
        assert not any("버림" in r.message for r in caplog.records)

    async def test_event_during_stop_grace_keeps_queue_order(self):
        """정지의 유예 동안 낸 알림은 살아 있는 작업자의 줄 뒤에 붙어 순서대로 나간다.

        줄에 붙이는 것과 핸들러의 반환 사이에 기다림이 없으므로, 작업자는 그
        알림을 붙인 뒤에야 반복 조건을 다시 본다 — 붙인 알림을 두고 끝나는 틈은 없다.
        """
        adapter = GatedAdapter(blocked={"A"})
        svc, bus = _released(adapter)
        await bus.publish(_event("A"))
        await _until(lambda: adapter.started == ["A"])
        await bus.publish(_event("B"))

        stopping = asyncio.create_task(svc.stop(grace=5.0))
        await asyncio.sleep(0)
        await asyncio.wait_for(bus.publish(_event("C")), timeout=1.0)
        await asyncio.wait_for(bus.publish(_event("K", level="critical")), timeout=1.0)
        assert adapter.started == ["A"]

        adapter.gate.set()
        await stopping
        assert adapter.delivered == ["A", "K", "B", "C"]

        await bus.publish(_event("D"))
        assert adapter.delivered == ["A", "K", "B", "C", "D"]

    async def test_event_during_stop_grace_counts_as_dropped(self, caplog):
        """유예가 지나면 유예 동안 붙은 알림도 버린 건수에 들어간다."""
        import logging

        adapter = GatedAdapter(blocked={"A"})
        svc, bus = _released(adapter)
        await bus.publish(_event("A"))
        await _until(lambda: adapter.started == ["A"])
        await bus.publish(_event("B"))

        with caplog.at_level(logging.WARNING, logger="ante.notification.service"):
            stopping = asyncio.create_task(svc.stop(grace=0.05))
            await asyncio.sleep(0)
            await asyncio.wait_for(bus.publish(_event("C")), timeout=1.0)
            await asyncio.wait_for(stopping, timeout=2.0)

        assert adapter.delivered == []
        assert any("3건" in r.message for r in caplog.records)
        assert not svc._critical and not svc._queue
