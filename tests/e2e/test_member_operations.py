"""멤버의 조작이 그 멤버가 할 수 있는 일을 실제로 바꾼다 (#3800).

토큰의 효과는 그 토큰으로 ``treasury set-balance``를 불러 본다. 거부된 호출의 잔고가
그대로인지도 본다. 인증과 권한의 거부는 CLI에서 끝나 데몬의 로그에 없다. 기대의
근거는 스펙 member 02 「인증 체계」, 「권한 범위」, 「복구 흐름」과 06이다.
"""

from __future__ import annotations

from typing import Any

from tests.e2e.harness import DaemonHarness
from tests.e2e.test_bot_lifecycle_overlap import assert_outcome, assert_outcome_rejects

AGENT = "e2e-agent"
CLOSER = "e2e-closer"
READ = "treasury:read"
READ_AND_WRITE = "treasury:read,treasury:admin"
EMOJI = "\N{ROCKET}"
NEW_PASSWORD = "e2e-new-password-0001"
CONFLICT = "MEMBER_STATE_CONFLICT"
BAD_RECOVERY = "MEMBER_INVALID_RECOVERY_CREDENTIAL"
UPDATE_CHECKER_MODULE = "ante.update.checker"


def _set_balance(
    daemon: DaemonHarness,
    amount: int,
    token: str | None = None,
    *,
    expect_failure: bool = False,
) -> str:
    return daemon.outcome(
        "treasury",
        "set-balance",
        str(amount),
        "--account",
        "test",
        token=token,
        expect_failure=expect_failure,
    )


def _balance(daemon: DaemonHarness) -> float:
    status = daemon.cli("treasury", "status", "--account", "test")["data"]
    return float(status["account_balance"])


def _info(daemon: DaemonHarness, key: str) -> Any:
    return daemon.cli("member", "info", AGENT)["data"][key]


def _register(daemon: DaemonHarness, member_id: str, scopes: str) -> str:
    registered = daemon.cli(
        "member", "register", "--id", member_id, "--type", "agent", "--scopes", scopes
    )
    return str(registered["data"]["token"])


def _finish(daemon: DaemonHarness) -> None:
    assert daemon.stop() == 0
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []


def test_a_member_can_do_only_what_the_owner_left(daemon: DaemonHarness) -> None:
    """권한을 줄이거나 정지하거나 토큰을 돌리거나 폐기하면 그 토큰의 같은 명령이 막힌다.

    막힘마다 앞에서 같은 토큰의 같은 명령이 성공했고, 뒤에서 마스터의 같은 명령이
    성공한다. 정지의 뒤에 오는 호출도 값으로 받아 끝에서 한 번에 단언한다.
    """
    daemon.init()
    # 폐기된 멤버의 재활성화. 정상의 거부지만 서버가 오류로 남긴다.
    daemon.expect_log(
        "ante.ipc.server",
        "ERROR",
        r"IPC 커맨드 실행 오류: member\.reactivate",
        traceback=True,
        exception=f"MemberStateConflictError({CONFLICT})",
    )
    daemon.start()
    token = _register(daemon, AGENT, READ_AND_WRITE)
    seen: dict[str, Any] = {"registered": _set_balance(daemon, 1000, token)}

    seen["narrow"] = daemon.outcome("member", "update-scopes", AGENT, "--scopes", READ)
    seen["narrowed: write"] = _set_balance(daemon, 1100, token, expect_failure=True)
    seen["narrowed: read"] = daemon.outcome(
        "treasury", "status", "--account", "test", token=token
    )
    seen["narrowed: balance"] = _balance(daemon)
    seen["narrowed: owner"] = _set_balance(daemon, 1150)
    seen["widen"] = daemon.outcome(
        "member", "update-scopes", AGENT, "--scopes", READ_AND_WRITE
    )
    seen["widened"] = _set_balance(daemon, 1200, token)

    seen["suspend"] = daemon.outcome("member", "suspend", AGENT)
    seen["suspended"] = _set_balance(daemon, 1300, token, expect_failure=True)
    seen["suspended: status"] = _info(daemon, "status")
    seen["suspended: balance"] = _balance(daemon)
    seen["suspended: owner"] = _set_balance(daemon, 1350)
    seen["reactivate"] = daemon.outcome("member", "reactivate", AGENT)
    seen["reactivated"] = _set_balance(daemon, 1400, token)

    rotated = str(daemon.cli("member", "rotate-token", AGENT)["data"]["token"])
    seen["rotated: new token"] = _set_balance(daemon, 1500, rotated)
    seen["rotated: old token"] = _set_balance(daemon, 1600, token, expect_failure=True)
    seen["rotated: balance"] = _balance(daemon)

    seen["set-emoji"] = daemon.outcome("member", "set-emoji", AGENT, EMOJI)
    seen["emoji"] = _info(daemon, "emoji")

    seen["revoke"] = daemon.outcome("member", "revoke", AGENT, "--yes")
    seen["revoked"] = _set_balance(daemon, 1700, rotated, expect_failure=True)
    seen["revoked: status"] = _info(daemon, "status")
    seen["revoked: balance"] = _balance(daemon)
    seen["revoked: owner"] = _set_balance(daemon, 1750)
    seen["revoked: reactivate"] = daemon.outcome(
        "member", "reactivate", AGENT, expect_failure=True
    )

    expected = {
        "registered": "ok",
        "narrow": "ok",
        "narrowed: write": "permission_denied",
        "narrowed: read": "ok",
        "narrowed: balance": 1000,
        "narrowed: owner": "ok",
        "widen": "ok",
        "widened": "ok",
        "suspend": "ok",
        "suspended": "auth_failed",
        "suspended: status": "suspended",
        "suspended: balance": 1200,
        "suspended: owner": "ok",
        "reactivate": "ok",
        "reactivated": "ok",
        "rotated: new token": "ok",
        "rotated: old token": "auth_failed",
        "rotated: balance": 1500,
        "set-emoji": "ok",
        "emoji": EMOJI,
        "revoke": "ok",
        "revoked": "auth_failed",
        "revoked: status": "revoked",
        "revoked: balance": 1500,
        "revoked: owner": "ok",
        "revoked: reactivate": CONFLICT,
    }
    assert_outcome(seen, expected)
    assert_outcome_rejects(
        seen,
        expected,
        {
            "registered": "auth_failed",
            "narrow": CONFLICT,
            "narrowed: write": "ok",
            "narrowed: read": "permission_denied",
            "narrowed: balance": 1100,
            "narrowed: owner": "permission_denied",
            "widen": CONFLICT,
            "widened": "permission_denied",
            "suspend": CONFLICT,
            "suspended": "ok",
            "suspended: status": "active",
            "suspended: balance": 1300,
            "suspended: owner": "auth_failed",
            "reactivate": CONFLICT,
            "reactivated": "auth_failed",
            "rotated: new token": "auth_failed",
            "rotated: old token": "ok",
            "rotated: balance": 1600,
            "set-emoji": CONFLICT,
            "emoji": "",
            "revoke": CONFLICT,
            "revoked": "ok",
            "revoked: status": "active",
            "revoked: balance": 1700,
            "revoked: owner": "auth_failed",
            "revoked: reactivate": "ok",
        },
    )
    _finish(daemon)


def test_a_recovery_key_replaces_the_password_and_the_token(
    daemon: DaemonHarness,
) -> None:
    """복구 키를 다시 받으면 옛 키는 거부된다. 새 키로 패스워드를 바꾸면 마스터의 토큰이
    무효가 되고 새 패스워드가 통한다. 마스터는 토큰 없이 새 패스워드로 새 토큰을 받는다.
    옛 토큰은 그 뒤에도 무효다. 끝의 정지는 등록해 둔 에이전트의 토큰으로 한다."""
    issued = daemon.init()
    old_key, owner = str(issued["recovery_key"]), str(issued["token"])
    current = daemon.root / "current-password"
    current.write_text(str(issued["password"]), encoding="utf-8")
    new = daemon.root / "new-password"
    new.write_text(NEW_PASSWORD, encoding="utf-8")
    # 틀린 복구 키. 정상의 거부지만 서버가 오류로 남긴다.
    daemon.expect_log(
        "ante.ipc.server",
        "ERROR",
        r"IPC 커맨드 실행 오류: member\.reset_password",
        traceback=True,
        exception=f"MemberInvalidRecoveryCredentialError({BAD_RECOVERY})",
    )
    # 재설정의 앞의 패스워드로 부른 토큰 복구. 위와 같다.
    daemon.expect_log(
        "ante.ipc.server",
        "ERROR",
        r"IPC 커맨드 실행 오류: member\.recover_token",
        traceback=True,
        exception=f"MemberInvalidRecoveryCredentialError({BAD_RECOVERY})",
    )
    daemon.start()
    closer = _register(daemon, CLOSER, "system:admin")

    reissued = daemon.cli(
        "member", "regenerate-recovery-key", "--password-file", str(current)
    )
    new_key = str(reissued["data"]["recovery_key"])
    reset = ("member", "reset-password", "--new-password-file", str(new))
    seen: dict[str, Any] = {
        "old key": daemon.outcome(
            *reset, "--recovery-key", old_key, expect_failure=True
        ),
        "owner before": _set_balance(daemon, 1000, owner),
        "new key": daemon.outcome(*reset, "--recovery-key", new_key),
        "owner after": _set_balance(daemon, 1100, owner, expect_failure=True),
    }
    daemon.token = closer
    seen["new password"] = daemon.outcome(
        "member", "regenerate-recovery-key", "--password-file", str(new)
    )

    # 빈 토큰은 토큰이 없는 것과 같다.
    recover = ("member", "recover-token", "--password-file")
    seen["recover: old password"] = daemon.outcome(
        *recover, str(current), token="", expect_failure=True
    )
    recovered = str(daemon.cli(*recover, str(new), token="")["data"]["token"])
    seen["recovered: new token"] = daemon.outcome(
        "member", "update-scopes", CLOSER, "--scopes", "system:admin", token=recovered
    )
    seen["recovered: old token"] = _set_balance(
        daemon, 1200, owner, expect_failure=True
    )

    expected = {
        "old key": BAD_RECOVERY,
        "owner before": "ok",
        "new key": "ok",
        "owner after": "auth_failed",
        "new password": "ok",
        "recover: old password": BAD_RECOVERY,
        "recovered: new token": "ok",
        "recovered: old token": "auth_failed",
    }
    assert_outcome(seen, expected)
    assert_outcome_rejects(
        seen,
        expected,
        {
            "old key": "ok",
            "owner before": "auth_failed",
            "new key": BAD_RECOVERY,
            "owner after": "ok",
            "new password": BAD_RECOVERY,
            "recover: old password": "ok",
            "recovered: new token": "auth_failed",
            "recovered: old token": "ok",
        },
    )
    _finish(daemon)
