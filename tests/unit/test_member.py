"""Member 모듈 단위 테스트."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    MemberAuthFailedEvent,
    MemberRegisteredEvent,
    MemberRevokedEvent,
    MemberSuspendedEvent,
    NotificationEvent,
)
from ante.member.auth import (
    generate_recovery_key,
    generate_token,
    get_token_type,
    hash_password,
    hash_token,
    verify_password,
    verify_recovery_key,
    verify_token,
)
from ante.member.models import Member, MemberRole, MemberStatus, MemberType
from ante.member.service import ANIMAL_EMOJI_POOL, MemberService

# ── Fixtures ─────────────────────────────────────────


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


# ── Models ───────────────────────────────────────────


class TestModels:
    def test_member_type_values(self):
        assert MemberType.HUMAN == "human"
        assert MemberType.AGENT == "agent"

    def test_member_role_values(self):
        assert MemberRole.MASTER == "master"
        assert MemberRole.ADMIN == "admin"
        assert MemberRole.DEFAULT == "default"

    def test_member_status_values(self):
        assert MemberStatus.ACTIVE == "active"
        assert MemberStatus.SUSPENDED == "suspended"
        assert MemberStatus.REVOKED == "revoked"

    def test_member_dataclass(self):
        m = Member(
            member_id="test-01",
            type=MemberType.AGENT,
            role=MemberRole.DEFAULT,
        )
        assert m.member_id == "test-01"
        assert m.org == "default"
        assert m.scopes == []
        assert m.status == MemberStatus.ACTIVE


# ── Auth Utilities ───────────────────────────────────


class TestAuth:
    def test_generate_token_human(self):
        token = generate_token(MemberType.HUMAN)
        assert token.startswith("ante_hk_")

    def test_generate_token_agent(self):
        token = generate_token(MemberType.AGENT)
        assert token.startswith("ante_ak_")

    def test_generate_token_invalid_type(self):
        with pytest.raises(ValueError, match="지원하지 않는 멤버 타입"):
            generate_token("unknown")

    def test_hash_and_verify_token(self):
        token = generate_token(MemberType.HUMAN)
        h = hash_token(token)
        assert verify_token(token, h)
        assert not verify_token("wrong_token", h)

    def test_get_token_type(self):
        assert get_token_type("ante_hk_abc") == MemberType.HUMAN
        assert get_token_type("ante_ak_abc") == MemberType.AGENT
        assert get_token_type("unknown_abc") is None

    def test_hash_and_verify_password(self):
        stored = hash_password("secret123")
        assert verify_password("secret123", stored)
        assert not verify_password("wrong", stored)

    def test_recovery_key_format(self):
        key = generate_recovery_key()
        assert key.startswith("ANTE-RK-")
        parts = key.replace("ANTE-RK-", "").split("-")
        assert len(parts) == 6
        assert all(len(p) == 4 for p in parts)

    def test_recovery_key_verify(self):
        from ante.member.auth import hash_recovery_key

        key = generate_recovery_key()
        h = hash_recovery_key(key)
        assert verify_recovery_key(key, h)
        assert not verify_recovery_key("ANTE-RK-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX", h)


# ── MemberService ────────────────────────────────────


class TestMemberBootstrapCommandRemoved:
    """회귀 방지: ante member bootstrap 커맨드는 제거되었다 (issue #1125)."""

    def test_bootstrap_subcommand_is_removed(self) -> None:
        """`ante member bootstrap` → exit code != 0 + "No such command" 포함.

        master 생성은 `ante init`으로 통합됨. `MemberService.bootstrap_master()`
        서비스 API는 유지되며 `ante init`이 내부 호출한다.
        """
        from ante.cli.main import cli

        runner = CliRunner()
        with patch("ante.cli.main.authenticate_member"):
            result = runner.invoke(cli, ["member", "bootstrap", "--help"])

        assert result.exit_code != 0, (
            f"bootstrap 커맨드가 여전히 존재합니다 (exit={result.exit_code})"
        )
        combined = result.output
        if result.stderr_bytes:
            combined += result.stderr
        assert "No such command" in combined or "bootstrap" in combined.lower()


class TestBootstrapMaster:
    async def test_bootstrap_creates_master(self, service):
        member, token, recovery_key = await service.bootstrap_master(
            member_id="owner", password="pass123", name="대표"
        )
        assert member.member_id == "owner"
        assert member.type == MemberType.HUMAN
        assert member.role == MemberRole.MASTER
        assert member.name == "대표"
        assert token.startswith("ante_hk_")
        assert recovery_key.startswith("ANTE-RK-")

    async def test_bootstrap_twice_fails(self, service):
        await service.bootstrap_master("owner", "pass123")
        with pytest.raises(ValueError, match="master가 이미 존재합니다"):
            await service.bootstrap_master("owner2", "pass456")

    async def test_bootstrap_publishes_event(self, service, eventbus):
        events = []
        eventbus.subscribe(MemberRegisteredEvent, events.append)
        await service.bootstrap_master("owner", "pass123")
        assert len(events) == 1
        assert events[0].member_id == "owner"
        assert events[0].role == "master"


class TestRegister:
    async def test_register_agent(self, service):
        await service.bootstrap_master("owner", "pass123")
        member, token = await service.register(
            member_id="agent-01",
            member_type=MemberType.AGENT,
            org="strategy-lab",
            name="전략봇 1호",
            scopes=["strategy:write", "data:read"],
            registered_by="owner",
        )
        assert member.member_id == "agent-01"
        assert member.type == MemberType.AGENT
        assert member.role == MemberRole.DEFAULT
        assert member.org == "strategy-lab"
        assert token.startswith("ante_ak_")
        assert member.scopes == ["strategy:write", "data:read"]

    async def test_register_duplicate_fails(self, service):
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        with pytest.raises(ValueError, match="이미 존재하는"):
            await service.register("agent-01", MemberType.AGENT, registered_by="owner")

    async def test_register_agent_as_master_fails(self, service):
        await service.bootstrap_master("owner", "pass123")
        with pytest.raises(PermissionError, match="agent 타입은 master"):
            await service.register(
                "bad-agent",
                MemberType.AGENT,
                role=MemberRole.MASTER,
                registered_by="owner",
            )

    async def test_register_agent_as_admin_fails(self, service):
        await service.bootstrap_master("owner", "pass123")
        with pytest.raises(PermissionError, match="agent 타입은 master 또는 admin"):
            await service.register(
                "bad-agent",
                MemberType.AGENT,
                role=MemberRole.ADMIN,
                registered_by="owner",
            )

    @pytest.mark.parametrize("role", [MemberRole.MASTER, "master"])
    async def test_register_master_role_rejected_without_side_effects(
        self, service, db, eventbus, role
    ):
        """등록 서비스가 master 역할을 거부하고 행·토큰·이벤트를 남기지 않는다."""
        await service.bootstrap_master("owner", "pass123")
        events: list[MemberRegisteredEvent] = []
        eventbus.subscribe(MemberRegisteredEvent, events.append)

        with pytest.raises(PermissionError, match="master 역할은 등록으로"):
            await service.register(
                "second-human",
                MemberType.HUMAN,
                role=role,
                registered_by="owner",
            )

        masters = await db.fetch_all(
            "SELECT member_id FROM members WHERE role = ?", ("master",)
        )
        assert [row["member_id"] for row in masters] == ["owner"]
        assert (
            await db.fetch_one(
                "SELECT member_id FROM members WHERE member_id = ?",
                ("second-human",),
            )
            is None
        )
        assert events == []

    async def test_register_human_as_admin_succeeds(self, service):
        """등록 서비스의 master 거부는 admin 역할의 등록에 닿지 않는다."""
        await service.bootstrap_master("owner", "pass123")
        member, token = await service.register(
            "ops-human",
            MemberType.HUMAN,
            role=MemberRole.ADMIN,
            registered_by="owner",
        )
        assert member.role == MemberRole.ADMIN
        assert token.startswith("ante_hk_")


class TestAuthenticate:
    async def test_authenticate_token(self, service):
        await service.bootstrap_master("owner", "pass123")
        _, token = await service.register(
            "agent-01", MemberType.AGENT, registered_by="owner"
        )
        member = await service.authenticate(token)
        assert member.member_id == "agent-01"

    async def test_authenticate_invalid_prefix(self, service):
        with pytest.raises(PermissionError, match="유효하지 않은 토큰 형식"):
            await service.authenticate("invalid_token_xyz")

    async def test_authenticate_wrong_token(self, service):
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        with pytest.raises(PermissionError) as caught:
            await service.authenticate("ante_ak_nonexistent_token")
        assert str(caught.value) == (
            "토큰이 유효하지 않습니다. 재발급이나 패스워드 재설정으로 무효가 됐을 수 "
            "있습니다. master는 'ante member recover-token'으로 다시 받고, 그 밖의 "
            "멤버는 master에게 재발급을 요청하세요."
        )

    async def test_authenticate_suspended_member(self, service):
        await service.bootstrap_master("owner", "pass123")
        _, token = await service.register(
            "agent-01", MemberType.AGENT, registered_by="owner"
        )
        await service.suspend("agent-01", suspended_by="owner")
        with pytest.raises(PermissionError, match="비활성 멤버"):
            await service.authenticate(token)

    async def test_authenticate_type_mismatch(self, service, db):
        """agent 토큰으로 human 멤버를 인증할 수 없다."""
        await service.bootstrap_master("owner", "pass123")
        _, token = await service.register(
            "human-01", MemberType.HUMAN, registered_by="owner"
        )
        # 토큰은 ante_hk_ 이지만, DB를 직접 조작하여 type을 agent로 변경
        await db.execute(
            "UPDATE members SET type = ? WHERE member_id = ?",
            (MemberType.AGENT, "human-01"),
        )
        with pytest.raises(PermissionError, match="인증 불가"):
            await service.authenticate(token)


class TestAuthenticatePassword:
    async def test_password_auth(self, service):
        await service.bootstrap_master("owner", "pass123")
        member = await service.authenticate_password("owner", "pass123")
        assert member.member_id == "owner"

    async def test_wrong_password(self, service):
        await service.bootstrap_master("owner", "pass123")
        with pytest.raises(
            PermissionError, match="^현재 패스워드가 일치하지 않습니다$"
        ) as caught:
            await service.authenticate_password("owner", "wrong")
        assert getattr(caught.value, "code", None) == (
            "MEMBER_INVALID_RECOVERY_CREDENTIAL"
        )

    async def test_agent_cannot_password_auth(self, service):
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        with pytest.raises(PermissionError, match="human 멤버만"):
            await service.authenticate_password("agent-01", "anything")

    async def test_nonexistent_member(self, service):
        with pytest.raises(PermissionError, match="인증 실패"):
            await service.authenticate_password("ghost", "pass")


class TestSuspendReactivateRevoke:
    async def test_suspend_and_reactivate(self, service):
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        m = await service.suspend("agent-01", suspended_by="owner")
        assert m.status == MemberStatus.SUSPENDED

        m = await service.reactivate("agent-01", reactivated_by="owner")
        assert m.status == MemberStatus.ACTIVE

    async def test_suspend_master_fails(self, service):
        await service.bootstrap_master("owner", "pass123")
        with pytest.raises(PermissionError, match="master는 suspend"):
            await service.suspend("owner", suspended_by="owner")

    async def test_revoke(self, service):
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        m = await service.revoke("agent-01", revoked_by="owner")
        assert m.status == MemberStatus.REVOKED
        assert m.token_hash == ""

    async def test_revoke_suspended_member(self, service):
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        await service.suspend("agent-01", suspended_by="owner")
        m = await service.revoke("agent-01", revoked_by="owner")
        assert m.status == MemberStatus.REVOKED
        assert m.token_hash == ""

    async def test_revoke_already_revoked_fails(self, service):
        from ante.member.errors import MemberStateConflictError

        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        await service.revoke("agent-01", revoked_by="owner")
        with pytest.raises(MemberStateConflictError) as excinfo:
            await service.revoke("agent-01", revoked_by="owner")
        assert type(excinfo.value) is MemberStateConflictError
        assert excinfo.value.code == "MEMBER_STATE_CONFLICT"
        assert excinfo.value.current_status == "revoked"
        assert excinfo.value.requested_action == "revoke"

    async def test_revoke_master_fails(self, service):
        await service.bootstrap_master("owner", "pass123")
        with pytest.raises(PermissionError, match="master는 revoke"):
            await service.revoke("owner", revoked_by="owner")

    async def test_reactivate_active_fails(self, service):
        # #1814 Group Q sweep: state-conflict 는 ``MemberStateConflictError``
        # (``MemberError`` + ``ValueError`` 다중상속) 로 raise 된다. 이전
        # 동작은 ``PermissionError, match="suspended 상태에서만"`` 였다 —
        # state 위반 의미가 권한 부족과 모호하게 섞여 있어 typed 로 좁힘.
        # ``ValueError`` 다중상속이라 기존 ``except (ValueError, PermissionError)``
        # caller (CLI generic fallback) 회귀는 없다.
        from ante.member.errors import MemberStateConflictError

        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        with pytest.raises(MemberStateConflictError) as excinfo:
            await service.reactivate("agent-01", reactivated_by="owner")
        assert excinfo.value.code == "MEMBER_STATE_CONFLICT"
        assert excinfo.value.member_id == "agent-01"
        assert excinfo.value.requested_action == "reactivate"
        # ``ValueError`` 회귀 보호: 다중상속이 유지되어 기존 caller 가
        # ``except ValueError`` 로도 잡을 수 있어야 한다.
        assert isinstance(excinfo.value, ValueError)

    async def test_suspend_publishes_event(self, service, eventbus):
        # 회귀 (#2150 task d): suspend 는 도메인 이벤트와 보안 알림을 모두 발행.
        domain_events: list = []
        notifications: list = []
        eventbus.subscribe(MemberSuspendedEvent, domain_events.append)
        eventbus.subscribe(NotificationEvent, notifications.append)
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        await service.suspend("agent-01", suspended_by="owner")
        assert len(domain_events) == 1
        assert domain_events[0].member_id == "agent-01"
        # 도메인 이벤트 직후 보안 알림도 발행되어야 한다 (regression lock).
        suspend_notifs = [n for n in notifications if n.title == "멤버 정지"]
        assert len(suspend_notifs) == 1

    async def test_suspend_publishes_notification(self, service, eventbus):
        """#2150 (a)/(c): suspend 후 ``title=="멤버 정지"`` NotificationEvent 1건.

        title 기준 필터로 카운트한다 (category/type 만으로 세지 않음 — 향후
        register/reactivate 알림 추가에 견고, 순서 비의존).
        """
        notifications: list = []
        eventbus.subscribe(NotificationEvent, notifications.append)
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        await service.suspend("agent-01", suspended_by="owner")

        suspend_notifs = [n for n in notifications if n.title == "멤버 정지"]
        assert len(suspend_notifs) == 1
        notif = suspend_notifs[0]
        assert notif.category == "member"
        assert notif.level == "warning"
        # (c) message 에 member_id 와 실행자(suspended_by) 포함.
        assert "agent-01" in notif.message
        assert "owner" in notif.message

    async def test_suspend_failure_no_notification(self, service, eventbus):
        """#2150 (e): suspend 실패 시 알림·도메인 이벤트 모두 미발행.

        이미 SUSPENDED 인 멤버를 다시 suspend → ``MemberStateConflictError``
        raise 경로에서는 ``title=="멤버 정지"`` 알림도, 도메인 이벤트도 나가지
        않는다.
        """
        from ante.member.errors import MemberStateConflictError

        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        await service.suspend("agent-01", suspended_by="owner")

        # 첫 suspend 의 발행물을 배제하기 위해 두 번째 suspend 직전부터 수집.
        domain_events: list = []
        notifications: list = []
        eventbus.subscribe(MemberSuspendedEvent, domain_events.append)
        eventbus.subscribe(NotificationEvent, notifications.append)
        with pytest.raises(MemberStateConflictError):
            await service.suspend("agent-01", suspended_by="owner")

        assert [n for n in notifications if n.title == "멤버 정지"] == []
        assert domain_events == []

    async def test_reactivate_publishes_event(self, service, eventbus):
        from ante.eventbus.events import MemberReactivatedEvent

        events: list = []
        eventbus.subscribe(MemberReactivatedEvent, events.append)
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        await service.suspend("agent-01", suspended_by="owner")
        await service.reactivate("agent-01", reactivated_by="owner")
        assert len(events) == 1
        assert events[0].member_id == "agent-01"
        assert events[0].reactivated_by == "owner"

    async def test_revoke_publishes_event(self, service, eventbus):
        # 회귀 (#2150 task d): revoke 는 도메인 이벤트와 보안 알림을 모두 발행.
        domain_events: list = []
        notifications: list = []
        eventbus.subscribe(MemberRevokedEvent, domain_events.append)
        eventbus.subscribe(NotificationEvent, notifications.append)
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        await service.revoke("agent-01", revoked_by="owner")
        assert len(domain_events) == 1
        revoke_notifs = [n for n in notifications if n.title == "멤버 폐기"]
        assert len(revoke_notifs) == 1

    async def test_revoke_publishes_notification(self, service, eventbus):
        """#2150 (b)/(c): revoke 후 ``title=="멤버 폐기"`` NotificationEvent 1건.

        suspend 알림 테스트와 1:1 미러. title 기준 필터로 카운트한다.
        """
        notifications: list = []
        eventbus.subscribe(NotificationEvent, notifications.append)
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        await service.revoke("agent-01", revoked_by="owner")

        revoke_notifs = [n for n in notifications if n.title == "멤버 폐기"]
        assert len(revoke_notifs) == 1
        notif = revoke_notifs[0]
        assert notif.category == "member"
        assert notif.level == "warning"
        # (c) message 에 member_id 와 실행자(revoked_by) 포함.
        assert "agent-01" in notif.message
        assert "owner" in notif.message


class TestRotateToken:
    async def test_rotate_token(self, service):
        await service.bootstrap_master("owner", "pass123")
        _, old_token = await service.register(
            "agent-01", MemberType.AGENT, registered_by="owner"
        )
        _, new_token = await service.rotate_token("agent-01", rotated_by="owner")
        assert old_token != new_token
        # 새 토큰으로 인증 성공
        m = await service.authenticate(new_token)
        assert m.member_id == "agent-01"
        # 기존 토큰으로 인증 실패
        with pytest.raises(PermissionError):
            await service.authenticate(old_token)


class TestPasswordManagement:
    async def test_change_password(self, service):
        await service.bootstrap_master("owner", "pass123")
        await service.change_password("owner", "pass123", "newpass")
        m = await service.authenticate_password("owner", "newpass")
        assert m.member_id == "owner"

    async def test_change_password_wrong_old(self, service):
        await service.bootstrap_master("owner", "pass123")
        with pytest.raises(PermissionError, match="패스워드가 일치하지"):
            await service.change_password("owner", "wrong", "newpass")

    async def test_reset_password_with_recovery_key(self, service):
        _, _, recovery_key = await service.bootstrap_master("owner", "pass123")
        await service.reset_password("owner", recovery_key, "resetpass")
        m = await service.authenticate_password("owner", "resetpass")
        assert m.member_id == "owner"

    async def test_reset_password_wrong_key(self, service):
        await service.bootstrap_master("owner", "pass123")
        with pytest.raises(PermissionError, match="유효하지 않은 recovery key"):
            await service.reset_password(
                "owner", "ANTE-RK-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX", "newpass"
            )

    async def test_regenerate_recovery_key(self, service):
        _, _, old_key = await service.bootstrap_master("owner", "pass123")
        new_key = await service.regenerate_recovery_key("owner", "pass123")
        assert new_key != old_key
        assert new_key.startswith("ANTE-RK-")
        # 새 키로 패스워드 리셋 가능
        await service.reset_password("owner", new_key, "resetpass2")
        # 기존 키로 리셋 불가
        with pytest.raises(PermissionError):
            await service.reset_password("owner", old_key, "hack")


class TestScopes:
    async def test_update_scopes(self, service):
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        m = await service.update_scopes(
            "agent-01", ["strategy:write", "data:read"], updated_by="owner"
        )
        assert m.scopes == ["strategy:write", "data:read"]
        # DB에 반영 확인
        fetched = await service.get("agent-01")
        assert fetched.scopes == ["strategy:write", "data:read"]


class TestInactiveMemberStateConflict:
    """#2877 — 비활성 멤버의 권한 변경·토큰 회전은 상태 충돌이다."""

    @pytest.mark.parametrize("target", ["suspended", "revoked"])
    async def test_update_scopes_inactive_raises_state_conflict(self, service, target):
        from ante.member.errors import MemberStateConflictError

        await service.bootstrap_master("owner", "pass123")
        await service.register(
            "agent-01",
            MemberType.AGENT,
            registered_by="owner",
            scopes=["data:read"],
        )
        if target == "suspended":
            await service.suspend("agent-01", suspended_by="owner")
        else:
            await service.revoke("agent-01", revoked_by="owner")

        with pytest.raises(MemberStateConflictError) as exc_info:
            await service.update_scopes(
                "agent-01", ["strategy:write"], updated_by="owner"
            )
        exc = exc_info.value
        assert type(exc) is MemberStateConflictError
        assert exc.code == "MEMBER_STATE_CONFLICT"
        assert exc.current_status == target
        assert exc.requested_action == "update_scopes"
        fetched = await service.get("agent-01")
        assert fetched.scopes == ["data:read"]

    @pytest.mark.parametrize("target", ["suspended", "revoked"])
    async def test_rotate_token_inactive_raises_state_conflict(
        self, service, db, target
    ):
        from ante.member.errors import MemberStateConflictError

        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        if target == "suspended":
            await service.suspend("agent-01", suspended_by="owner")
        else:
            await service.revoke("agent-01", revoked_by="owner")
        before = await db.fetch_one(
            "SELECT token_hash, token_expires_at FROM members WHERE member_id = ?",
            ("agent-01",),
        )

        with pytest.raises(MemberStateConflictError) as exc_info:
            await service.rotate_token("agent-01", rotated_by="owner")
        exc = exc_info.value
        assert type(exc) is MemberStateConflictError
        assert exc.code == "MEMBER_STATE_CONFLICT"
        assert exc.current_status == target
        assert exc.requested_action == "rotate_token"
        after = await db.fetch_one(
            "SELECT token_hash, token_expires_at FROM members WHERE member_id = ?",
            ("agent-01",),
        )
        assert dict(after) == dict(before)


class TestMasterPermissionCheck:
    """register/update_scopes에서 master 권한 검증 테스트."""

    async def test_register_by_agent_fails(self, service):
        """agent 역할의 멤버가 register 호출 시 PermissionDeniedError."""
        from ante.member.errors import PermissionDeniedError

        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-caller", MemberType.AGENT, registered_by="owner")
        with pytest.raises(PermissionDeniedError, match="master만"):
            await service.register(
                "new-agent", MemberType.AGENT, registered_by="agent-caller"
            )

    async def test_register_by_default_human_fails(self, service):
        """default 역할의 human이 register 호출 시 PermissionDeniedError."""
        from ante.member.errors import PermissionDeniedError

        await service.bootstrap_master("owner", "pass123")
        await service.register(
            "human-default",
            MemberType.HUMAN,
            role=MemberRole.DEFAULT,
            registered_by="owner",
        )
        with pytest.raises(PermissionDeniedError, match="master만"):
            await service.register(
                "new-agent", MemberType.AGENT, registered_by="human-default"
            )

    async def test_register_by_master_succeeds(self, service):
        """master 역할이면 register 정상 수행."""
        await service.bootstrap_master("owner", "pass123")
        member, token = await service.register(
            "agent-01", MemberType.AGENT, registered_by="owner"
        )
        assert member.member_id == "agent-01"

    async def test_register_by_nonexistent_caller_fails(self, service):
        """존재하지 않는 호출자로 register 호출 시 PermissionDeniedError."""
        from ante.member.errors import PermissionDeniedError

        with pytest.raises(PermissionDeniedError, match="master만"):
            await service.register("new-agent", MemberType.AGENT, registered_by="ghost")

    async def test_register_without_caller_fails(self, service):
        """``registered_by``가 빈 문자열(빈 actor)이면 PermissionDeniedError (#2294).

        과거에는 빈 caller가 master 검증을 우회했으나(``if registered_by:``
        가드), #2294 (#2113 메타리뷰 후속)가 이 분기를 제거하고 형제 mutation
        과 동일하게 무조건 master 검증을 강제한다. ``registered_by=""`` (빈
        actor) 는 ``_assert_master("")`` → ``get("")`` 가 ``None`` 을 반환해
        거부된다 (의도된 defense-in-depth).

        빈-actor 경로를 정확히 검증한다: master(``owner``) 가 *존재하는*
        상태에서 호출해 — caller 부재가 master 존재 여부와 무관하게 빈 actor
        자체로 거부됨을 잠근다 (unknown-caller 케이스는 별도
        ``test_register_with_unknown_caller_fails`` 가 검증).
        """
        from ante.member.errors import PermissionDeniedError

        await service.bootstrap_master("owner", "pass123")
        # 빈 문자열 명시.
        with pytest.raises(PermissionDeniedError, match="master만"):
            await service.register("agent-01", MemberType.AGENT, registered_by="")
        # ``registered_by`` 생략(기본값 "") 도 동일하게 거부된다.
        with pytest.raises(PermissionDeniedError, match="master만"):
            await service.register("agent-02", MemberType.AGENT)

    async def test_register_with_unknown_caller_fails(self, service):
        """존재하지 않는 caller("owner" 부트스트랩 전) 도 거부된다.

        빈-actor 케이스(``test_register_without_caller_fails``) 와 별개로
        unknown-caller(존재하지 않는 member_id) 경로를 잠근다. master 미존재
        상태에서 ``_assert_master("owner")`` → ``get("owner")`` 가 ``None`` 을
        반환해 동일하게 거부된다 (``test_register_by_nonexistent_caller_fails``
        의 "ghost" 와 동형).
        """
        from ante.member.errors import PermissionDeniedError

        with pytest.raises(PermissionDeniedError, match="master만"):
            await service.register("agent-01", MemberType.AGENT, registered_by="owner")

    async def test_update_scopes_by_agent_fails(self, service):
        """agent 역할의 멤버가 update_scopes 호출 시 PermissionDeniedError."""
        from ante.member.errors import PermissionDeniedError

        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        await service.register("agent-caller", MemberType.AGENT, registered_by="owner")
        with pytest.raises(PermissionDeniedError, match="master만"):
            await service.update_scopes(
                "agent-01", ["strategy:write"], updated_by="agent-caller"
            )

    async def test_update_scopes_by_master_succeeds(self, service):
        """master 역할이면 update_scopes 정상 수행."""
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        m = await service.update_scopes(
            "agent-01", ["strategy:write"], updated_by="owner"
        )
        assert m.scopes == ["strategy:write"]

    async def test_update_scopes_without_caller_fails(self, service):
        """``updated_by``가 빈 문자열이면 PermissionDeniedError (#1351 회귀 잠금).

        과거에는 빈 caller가 master 검증을 우회했으나(``if updated_by:`` 가드),
        #1351에 따라 빈 caller도 거부된다. 내부 호출에서도
        반드시 master 권한 caller를 명시해야 한다.
        """
        from ante.member.errors import PermissionDeniedError

        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        with pytest.raises(PermissionDeniedError, match="master만"):
            await service.update_scopes("agent-01", ["data:read"])


class TestList:
    async def test_list_all(self, service):
        # #2294: register 는 무조건 master actor 를 요구한다. master(human) +
        # agent 2 명 → 전체 3 명.
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        await service.register(
            "agent-02", MemberType.AGENT, org="risk", registered_by="owner"
        )
        members = await service.list_members()
        assert len(members) == 3
        agents = [m for m in members if m.type == MemberType.AGENT]
        assert len(agents) == 2

    async def test_list_by_type(self, service):
        await service.bootstrap_master("owner", "pass123")
        await service.register("agent-01", MemberType.AGENT, registered_by="owner")
        humans = await service.list_members(member_type=MemberType.HUMAN)
        assert len(humans) == 1
        assert humans[0].type == MemberType.HUMAN

    async def test_list_by_org(self, service):
        # #2294: master(org=default) + agent a1(strategy-lab)/a2(risk).
        await service.bootstrap_master("owner", "pass123")
        await service.register(
            "a1", MemberType.AGENT, org="strategy-lab", registered_by="owner"
        )
        await service.register(
            "a2", MemberType.AGENT, org="risk", registered_by="owner"
        )
        result = await service.list_members(org="risk")
        assert len(result) == 1
        assert result[0].member_id == "a2"


class TestAuthFailedEvent:
    async def test_auth_failed_publishes_event(self, service, eventbus):
        events = []
        eventbus.subscribe(MemberAuthFailedEvent, events.append)
        with pytest.raises(PermissionError):
            await service.authenticate("invalid_token")
        assert len(events) == 1
        assert events[0].reason == "유효하지 않은 토큰 형식"


# ── Emoji ───────────────────────────────────────────


class TestEmojiField:
    async def test_member_has_emoji_field(self):
        m = Member(member_id="t", type=MemberType.AGENT, role=MemberRole.DEFAULT)
        assert m.emoji == ""

    async def test_register_auto_assigns_emoji(self, service):
        # #2294: register 는 무조건 master actor 를 요구한다. master 는 non-pool
        # emoji(👑) 로 부트스트랩해 pool 자동 배정/유일성 검증에 간섭하지 않는다.
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        member, _ = await service.register(
            "a1", MemberType.AGENT, registered_by="owner"
        )
        assert member.emoji != ""
        assert member.emoji in ANIMAL_EMOJI_POOL

    async def test_register_with_explicit_emoji(self, service):
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        member, _ = await service.register(
            "a1", MemberType.AGENT, emoji="🎸", registered_by="owner"
        )
        assert member.emoji == "🎸"

    async def test_bootstrap_auto_assigns_emoji(self, service):
        member, _, _ = await service.bootstrap_master("owner", "pass123")
        assert member.emoji != ""
        assert member.emoji in ANIMAL_EMOJI_POOL

    async def test_bootstrap_with_explicit_emoji(self, service):
        member, _, _ = await service.bootstrap_master("owner", "pass123", emoji="👑")
        assert member.emoji == "👑"

    async def test_emoji_persisted_in_db(self, service):
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        await service.register(
            "a1", MemberType.AGENT, emoji="🐶", registered_by="owner"
        )
        fetched = await service.get("a1")
        assert fetched.emoji == "🐶"


class TestUpdateEmoji:
    async def test_update_emoji(self, service):
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        await service.register(
            "a1", MemberType.AGENT, emoji="🐶", registered_by="owner"
        )
        m = await service.update_emoji("a1", "🐱", updated_by="owner")
        assert m.emoji == "🐱"
        fetched = await service.get("a1")
        assert fetched.emoji == "🐱"

    async def test_update_emoji_to_empty(self, service):
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        await service.register(
            "a1", MemberType.AGENT, emoji="🐶", registered_by="owner"
        )
        m = await service.update_emoji("a1", "", updated_by="owner")
        assert m.emoji == ""

    async def test_update_emoji_nonexistent_member(self, service):
        with pytest.raises(ValueError, match="존재하지 않는 멤버"):
            await service.update_emoji("ghost", "🐶")


class TestEmojiValidation:
    async def test_invalid_emoji_text(self, service):
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        with pytest.raises(ValueError, match="단일 이모지만"):
            await service.register(
                "a1", MemberType.AGENT, emoji="abc", registered_by="owner"
            )

    async def test_invalid_emoji_multiple(self, service):
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        with pytest.raises(ValueError, match="단일 이모지만"):
            await service.register(
                "a1", MemberType.AGENT, emoji="🐶🐱", registered_by="owner"
            )

    async def test_duplicate_emoji_fails(self, service):
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        await service.register(
            "a1", MemberType.AGENT, emoji="🐶", registered_by="owner"
        )
        with pytest.raises(ValueError, match="이미.*사용 중"):
            await service.register(
                "a2", MemberType.AGENT, emoji="🐶", registered_by="owner"
            )

    async def test_duplicate_emoji_message_includes_owner(self, service):
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        await service.register(
            "a1", MemberType.AGENT, emoji="🐶", registered_by="owner"
        )
        with pytest.raises(ValueError, match="a1"):
            await service.register(
                "a2", MemberType.AGENT, emoji="🐶", registered_by="owner"
            )

    async def test_empty_emoji_allows_duplicates(self, service):
        # emoji=""는 빈 문자열 명시 (자동 배정 안 함)
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        m1, _ = await service.register(
            "a1", MemberType.AGENT, emoji="", registered_by="owner"
        )
        m2, _ = await service.register(
            "a2", MemberType.AGENT, emoji="", registered_by="owner"
        )
        assert m1.emoji == ""
        assert m2.emoji == ""

    async def test_update_emoji_duplicate_fails(self, service):
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        await service.register(
            "a1", MemberType.AGENT, emoji="🐶", registered_by="owner"
        )
        await service.register(
            "a2", MemberType.AGENT, emoji="🐱", registered_by="owner"
        )
        with pytest.raises(ValueError, match="이미.*사용 중"):
            await service.update_emoji("a2", "🐶")

    async def test_update_emoji_same_value_ok(self, service):
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        await service.register(
            "a1", MemberType.AGENT, emoji="🐶", registered_by="owner"
        )
        m = await service.update_emoji("a1", "🐶")
        assert m.emoji == "🐶"


class TestAutoAssignEmoji:
    async def test_auto_assign_unique(self, service):
        # #2294: master 는 non-pool emoji(👑) 로 부트스트랩해 pool 자동 배정에
        # 간섭하지 않는다.
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        m1, _ = await service.register("a1", MemberType.AGENT, registered_by="owner")
        m2, _ = await service.register("a2", MemberType.AGENT, registered_by="owner")
        assert m1.emoji != m2.emoji

    async def test_auto_assign_exhausted_pool(self, service):
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        for i in range(len(ANIMAL_EMOJI_POOL)):
            await service.register(
                f"a{i}",
                MemberType.AGENT,
                emoji=ANIMAL_EMOJI_POOL[i],
                registered_by="owner",
            )
        # 풀 소진 후 등록 — 에러 없이 빈 문자열
        member, _ = await service.register(
            "overflow", MemberType.AGENT, registered_by="owner"
        )
        assert member.emoji == ""

    async def test_auto_assigned_can_be_changed(self, service):
        await service.bootstrap_master("owner", "pass123", emoji="👑")
        member, _ = await service.register(
            "a1", MemberType.AGENT, registered_by="owner"
        )
        original = member.emoji
        m = await service.update_emoji("a1", "🎸")
        assert m.emoji == "🎸"
        assert m.emoji != original
