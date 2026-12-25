"""RecoveryKeyManager 인증 실패 시 NotificationEvent 발행 테스트 (#807)."""

from __future__ import annotations

import pytest

from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import MemberAuthFailedEvent, NotificationEvent
from ante.member.errors import MemberInvalidRecoveryCredentialError
from ante.member.service import MemberService


@pytest.fixture
async def db(tmp_path):
    """테스트용 SQLite DB."""
    db = Database(str(tmp_path / "test.db"))
    await db.connect()
    yield db
    await db.close()


@pytest.fixture
def eventbus():
    return EventBus()


@pytest.fixture
async def service(db, eventbus):
    svc = MemberService(db, eventbus)
    await svc.initialize()
    return svc


class TestRecoveryAuthFailedNotification:
    """RecoveryKeyManager._publish_auth_failed 시 NotificationEvent 발행 검증."""

    async def test_notification_on_invalid_recovery_key(self, service, eventbus):
        """잘못된 recovery key로 리셋 시도 시 NotificationEvent 발행."""
        notifications: list[NotificationEvent] = []
        auth_failed: list[MemberAuthFailedEvent] = []
        eventbus.subscribe(NotificationEvent, lambda e: notifications.append(e))
        eventbus.subscribe(MemberAuthFailedEvent, lambda e: auth_failed.append(e))

        _, _token, _ = await service.bootstrap_master("owner", "pass123")

        with pytest.raises(PermissionError):
            await service.reset_password("owner", "wrong-key", "newpass")

        # MemberAuthFailedEvent 발행 확인
        assert len(auth_failed) == 1
        assert auth_failed[0].member_id == "owner"
        assert "recovery key" in auth_failed[0].reason

        # NotificationEvent 발행 확인
        member_notifications = [e for e in notifications if e.category == "member"]
        assert len(member_notifications) == 1
        evt = member_notifications[0]
        assert evt.level == "warning"
        assert evt.title == "인증 실패"
        assert "`owner`" in evt.message
        assert "recovery key" in evt.message

    async def test_notification_on_wrong_password_for_recovery_key(
        self, service, eventbus
    ):
        """복구 키 재발급의 틀린 패스워드도 이벤트 하나와 알림 하나를 낸다."""
        seen: list[object] = []
        eventbus.subscribe(NotificationEvent, seen.append)
        eventbus.subscribe(MemberAuthFailedEvent, seen.append)
        await service.bootstrap_master("owner", "pass123")

        with pytest.raises(
            MemberInvalidRecoveryCredentialError,
            match="^현재 패스워드가 일치하지 않습니다$",
        ):
            await service.regenerate_recovery_key("owner", "wrong")

        event, notice = seen
        assert isinstance(event, MemberAuthFailedEvent)
        assert (event.member_id, event.reason) == ("owner", "패스워드 불일치")
        assert isinstance(notice, NotificationEvent)
        assert (notice.level, notice.title, notice.category) == (
            "warning",
            "인증 실패",
            "member",
        )
        assert notice.message == "멤버 `owner`\n사유: 패스워드 불일치"

    async def test_no_auth_failed_notification_on_valid_recovery_key(
        self, service, eventbus
    ):
        """올바른 recovery key로 리셋 시 인증 실패 알림이 발행되지 않아야 한다."""
        notifications: list[NotificationEvent] = []
        eventbus.subscribe(NotificationEvent, lambda e: notifications.append(e))

        _, _token, recovery_key = await service.bootstrap_master("owner", "pass123")
        await service.reset_password("owner", recovery_key, "newpass")

        auth_fail_notifications = [
            e
            for e in notifications
            if e.category == "member" and "인증 실패" in e.title
        ]
        assert len(auth_fail_notifications) == 0
