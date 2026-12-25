"""member admin CLI IPC-first 라우팅 + 서버 정지 fallback 검증 (#2113).

``member.update_scopes`` 동형으로, member admin mutation 8개 CLI 명령이

(a) is_active_runtime True → ``ipc_send("member.X", ...)`` 위임,
(b) is_active_runtime False → cold-path (직접 MemberService) fallback,
(c) ServerNotRunning(ClickException) → stable code envelope surface,
(d) 출력 shape parity (register/rotate_token fields+token, regen recovery_key),
(e) secret 비노출: token/recovery_key/new_password/password 가 CLI
    ClickException surface / JSON 출력 (사용자 표시 result 제외) 어디에도
    의도치 않게 새지 않는다,

를 만족함을 lock 한다. CLI 명령은 함수 본문에서 ``ipc_send`` /
``is_active_runtime`` 을 import 하므로 원본 모듈을 patch 한다.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from ante.cli.main import cli
from ante.contracts.ipc_client_errors import IPCServerNotRunningError
from ante.member.models import Member, MemberRole, MemberStatus, MemberType

SECRET_TOKEN = "SECRET-TOKEN-eeeeeeeeeeeeeeeeeeee"
SECRET_RECOVERY_KEY = "SECRET-RECOVERY-ffffffffffffffff"


def _master() -> Member:
    return Member(
        member_id="master",
        type=MemberType.HUMAN,
        role=MemberRole.MASTER,
        org="default",
        name="master",
        status=MemberStatus.ACTIVE,
        scopes=[],
    )


def _invoke(args: list[str]):  # noqa: ANN202
    runner = CliRunner()
    member = _master()

    def _mock_auth(ctx) -> None:  # noqa: ANN001
        ctx.obj["member"] = member

    with patch("ante.cli.main.authenticate_member", side_effect=_mock_auth):
        return runner.invoke(
            cli,
            args,
            obj={"member": member},
            env={"ANTE_MEMBER_TOKEN": "any"},
            catch_exceptions=False,
        )


def _server_not_running_exc() -> IPCServerNotRunningError:
    return IPCServerNotRunningError(
        "서버가 실행 중이 아닙니다. 'ante system start'로 시작하세요."
    )


# (cli_args, ipc_command, ipc_return) — authenticated 6 commands.
_ROUTED = [
    pytest.param(
        ["--format", "json", "member", "suspend", "target"],
        "member.suspend",
        {"member_id": "target", "status": "suspended"},
        id="suspend",
    ),
    pytest.param(
        ["--format", "json", "member", "reactivate", "target"],
        "member.reactivate",
        {"member_id": "target", "status": "active"},
        id="reactivate",
    ),
    pytest.param(
        ["--format", "json", "member", "revoke", "target", "--yes"],
        "member.revoke",
        {"member_id": "target", "status": "revoked"},
        id="revoke",
    ),
    pytest.param(
        ["--format", "json", "member", "set-emoji", "target", "🤖"],
        "member.set_emoji",
        {"member_id": "target", "emoji": "🤖"},
        id="set-emoji",
    ),
]


# ── (a) IPC-first 위임 ─────────────────────────────────────────────────────


class TestIpcFirstRouting:
    @pytest.mark.parametrize("cli_args,ipc_command,ipc_return", _ROUTED)
    def test_active_runtime_delegates_to_ipc(
        self, cli_args: list[str], ipc_command: str, ipc_return: dict
    ) -> None:
        ipc_send = AsyncMock(return_value=ipc_return)
        with (
            patch("ante.cli.cold_path.is_active_runtime", return_value=True),
            patch("ante.cli.commands.ipc_helpers.ipc_send", new=ipc_send),
        ):
            result = _invoke(cli_args)
        assert result.exit_code == 0, result.output
        ipc_send.assert_awaited_once()
        call = ipc_send.await_args
        assert call.args[0] == ipc_command
        # actor 는 master member_id (get_member_id).
        assert call.kwargs.get("actor") == "master"

    def test_register_ipc_shape_parity_token_in_output(self) -> None:
        """(d) register IPC 경로가 {fields, token} shape 으로 출력한다."""
        ipc_send = AsyncMock(
            return_value={
                "member_id": "new-agent",
                "type": "agent",
                "role": "default",
                "org": "default",
                "name": "new",
                "token": SECRET_TOKEN,
            }
        )
        with (
            patch("ante.cli.cold_path.is_active_runtime", return_value=True),
            patch("ante.cli.commands.ipc_helpers.ipc_send", new=ipc_send),
        ):
            result = _invoke(
                [
                    "--format",
                    "json",
                    "member",
                    "register",
                    "--id",
                    "new-agent",
                    "--type",
                    "agent",
                ]
            )
        assert result.exit_code == 0, result.output
        ipc_send.assert_awaited_once()
        assert ipc_send.await_args.args[0] == "member.register"
        payload = json.loads(result.output)["data"]
        assert payload["member_id"] == "new-agent"
        # 발급 토큰은 사용자 표시용 result 에만 surface.
        assert payload["token"] == SECRET_TOKEN

    def test_rotate_token_ipc_shape_parity(self) -> None:
        """(d) rotate-token IPC 경로가 {member_id, token} shape 으로 출력."""
        ipc_send = AsyncMock(
            return_value={"member_id": "target", "token": SECRET_TOKEN}
        )
        with (
            patch("ante.cli.cold_path.is_active_runtime", return_value=True),
            patch("ante.cli.commands.ipc_helpers.ipc_send", new=ipc_send),
        ):
            result = _invoke(["member", "rotate-token", "target"])
        assert result.exit_code == 0, result.output
        assert ipc_send.await_args.args[0] == "member.rotate_token"
        assert SECRET_TOKEN in result.output

    def test_regen_ipc_shape_parity_recovery_key(self) -> None:
        """(d) regenerate-recovery-key IPC 경로가 {recovery_key} 출력 +
        auth-exempt 라 actor 미전달(secret 만 args 에)."""
        ipc_send = AsyncMock(return_value={"recovery_key": SECRET_RECOVERY_KEY})
        with (
            patch("ante.cli.cold_path.is_active_runtime", return_value=True),
            patch("ante.cli.commands.ipc_helpers.ipc_send", new=ipc_send),
            patch.dict("os.environ", {"ANTE_REGEN_PW": "current-pw-value"}),
        ):
            result = _invoke(
                [
                    "--format",
                    "json",
                    "member",
                    "regenerate-recovery-key",
                    "--password-env",
                    "ANTE_REGEN_PW",
                ]
            )
        assert result.exit_code == 0, result.output
        assert ipc_send.await_args.args[0] == "member.regenerate_recovery_key"
        # auth-exempt: args 에 password(secret) 만, actor override 없음.
        sent_args = ipc_send.await_args.args[1]
        assert sent_args == {"password": "current-pw-value"}
        payload = json.loads(result.output)["data"]
        assert payload["recovery_key"] == SECRET_RECOVERY_KEY

    def test_recover_token_ipc_sends_the_password_only(self) -> None:
        """recover-token은 패스워드만 보내고 대상은 서버가 정한다."""
        ipc_send = AsyncMock(
            return_value={"member_id": "master", "token": SECRET_TOKEN}
        )
        with (
            patch("ante.cli.cold_path.is_active_runtime", return_value=True),
            patch("ante.cli.commands.ipc_helpers.ipc_send", new=ipc_send),
            patch.dict("os.environ", {"ANTE_REGEN_PW": "current-pw-value"}),
        ):
            result = _invoke(
                ["member", "recover-token", "--password-env", "ANTE_REGEN_PW"]
            )
        assert result.exit_code == 0, result.output
        assert ipc_send.await_args.args == (
            "member.recover_token",
            {"password": "current-pw-value"},
        )
        assert "actor" not in ipc_send.await_args.kwargs

    def test_reset_password_ipc_sends_secret_only(self) -> None:
        """(a) reset-password IPC 경로가 secret 만 보내고 master-lookup 은
        서버가 수행(client member_id 미전송)."""
        ipc_send = AsyncMock(return_value={})
        with (
            patch("ante.cli.cold_path.is_active_runtime", return_value=True),
            patch("ante.cli.commands.ipc_helpers.ipc_send", new=ipc_send),
            patch.dict("os.environ", {"ANTE_NEW_PW": "new-pw-value"}),
        ):
            result = _invoke(
                [
                    "member",
                    "reset-password",
                    "--recovery-key",
                    "rk-value",
                    "--new-password-env",
                    "ANTE_NEW_PW",
                ]
            )
        assert result.exit_code == 0, result.output
        assert ipc_send.await_args.args[0] == "member.reset_password"
        sent_args = ipc_send.await_args.args[1]
        assert set(sent_args.keys()) == {"recovery_key", "new_password"}
        assert "member_id" not in sent_args


# ── (c) ServerNotRunning → ClickException surface (secret 비노출) ───────────

# format_option 을 보유한 명령만 JSON envelope code 검증에 쓴다
# (suspend/reactivate/revoke). set-emoji 는 success-only 출력이라 별도.
_JSON_SURFACE = [p for p in _ROUTED if getattr(p, "id", None) != "set-emoji"]


class TestServerNotRunningSurface:
    @pytest.mark.parametrize("cli_args,ipc_command,ipc_return", _JSON_SURFACE)
    def test_server_not_running_surfaces_stable_code(
        self, cli_args: list[str], ipc_command: str, ipc_return: dict
    ) -> None:
        ipc_send = AsyncMock(side_effect=_server_not_running_exc())
        with (
            patch("ante.cli.cold_path.is_active_runtime", return_value=True),
            patch("ante.cli.commands.ipc_helpers.ipc_send", new=ipc_send),
        ):
            result = _invoke(cli_args)
        assert result.exit_code == 1
        # JSON envelope 에 stable code surface
        # (formatter.error shape: {status, code, message}).
        payload = json.loads(result.output)
        assert payload["code"] == "IPC_SERVER_NOT_RUNNING"
        # secret 류 토큰이 surface 에 없음(general).
        assert SECRET_TOKEN not in result.output
        assert SECRET_RECOVERY_KEY not in result.output

    def test_reset_password_server_not_running_no_secret_in_surface(self) -> None:
        """(c)+(e) reset-password ServerNotRunning surface 에 secret 없음."""
        ipc_send = AsyncMock(side_effect=_server_not_running_exc())
        with (
            patch("ante.cli.cold_path.is_active_runtime", return_value=True),
            patch("ante.cli.commands.ipc_helpers.ipc_send", new=ipc_send),
            patch.dict("os.environ", {"ANTE_NEW_PW": "SECRET-IN-PW-gggggg"}),
        ):
            result = _invoke(
                [
                    "member",
                    "reset-password",
                    "--recovery-key",
                    "SECRET-IN-RK-hhhhhh",
                    "--new-password-env",
                    "ANTE_NEW_PW",
                ]
            )
        assert result.exit_code == 1
        assert "SECRET-IN-PW-gggggg" not in result.output
        assert "SECRET-IN-RK-hhhhhh" not in result.output


# ── (b) 서버 정지 → cold-path fallback ─────────────────────────────────────


class TestColdPathFallback:
    def test_inactive_runtime_uses_cold_path(self) -> None:
        """(b) is_active_runtime False → ipc_send 미호출 + 직접 MemberService."""
        ipc_send = AsyncMock()
        suspend = AsyncMock(
            return_value=Member(
                member_id="target",
                type=MemberType.AGENT,
                role=MemberRole.DEFAULT,
                org="default",
                name="target",
                status=MemberStatus.SUSPENDED,
                scopes=[],
            )
        )
        service = AsyncMock()
        service.suspend = suspend

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _fake_factory(ctx=None):  # noqa: ANN001, ANN202
            yield service

        with (
            patch("ante.cli.cold_path.is_active_runtime", return_value=False),
            patch("ante.cli.commands.ipc_helpers.ipc_send", new=ipc_send),
            patch("ante.cli.commands.member._create_service", new=_fake_factory),
        ):
            result = _invoke(["member", "suspend", "target"])
        assert result.exit_code == 0, result.output
        ipc_send.assert_not_awaited()
        suspend.assert_awaited_once()
        # cold-path 도 suspended_by=actor 로 master 게이트 보존.
        assert suspend.await_args.kwargs["suspended_by"] == "master"


_REGISTER_HINT = (
    "멤버 등록이 서버에서 이미 처리됐을 수 있습니다. "
    "'ante member info dup' 명령으로 확인하고, 등록돼 있으면 "
    "'ante member rotate-token dup' 명령으로 토큰을 다시 발급하세요."
)


def _register_ipc_failures():  # noqa: ANN202
    from ante.ipc.exceptions import IPCTimeoutError, ServerNotRunningError

    error_envelope = {
        "status": "error",
        "error": {"code": "MEMBER_ALREADY_EXISTS", "message": "dup exists"},
    }
    return [
        pytest.param(
            {"return_value": error_envelope},
            "MEMBER_ALREADY_EXISTS",
            "dup exists",
            id="server-side-rejection",
        ),
        pytest.param(
            {"side_effect": ServerNotRunningError("down")},
            "IPC_SERVER_NOT_RUNNING",
            "서버가 실행 중이 아닙니다. 'ante system start'로 시작하세요.",
            id="server-not-running",
        ),
        pytest.param(
            {"side_effect": IPCTimeoutError("slow")},
            "IPC_TIMEOUT",
            f"서버 응답 시간 초과 — {_REGISTER_HINT}",
            id="timeout",
        ),
    ]


class TestRegisterIpcErrorCode:
    @pytest.mark.parametrize("send_kwargs,code,message", _register_ipc_failures())
    def test_ipc_failure_surfaces_envelope_code_and_message(
        self, tmp_path, send_kwargs: dict, code: str, message: str
    ) -> None:
        """register 의 IPC 실패는 envelope 의 code·message 를 그대로 낸다."""
        from unittest.mock import MagicMock

        client = AsyncMock()
        client.send = AsyncMock(**send_kwargs)
        with (
            patch("ante.cli.cold_path.is_active_runtime", return_value=True),
            patch(
                "ante.cli.commands.ipc_helpers.IPCClient",
                MagicMock(return_value=client),
            ),
        ):
            result = _invoke(
                [
                    "--config-dir",
                    str(tmp_path),
                    "--format",
                    "json",
                    "member",
                    "register",
                    "--id",
                    "dup",
                    "--type",
                    "agent",
                ]
            )
        client.send.assert_awaited_once()
        payload = json.loads(result.output)
        assert payload["code"] == code
        assert payload["message"] == message


_MALFORMED = "IPC 응답이 계약과 다릅니다"
_TIMEOUT = "서버 응답 시간 초과"

_RECOVER_HINT = (
    "토큰 재발급이 서버에서 이미 처리됐을 수 있습니다. 기존 토큰은 무효일 수 "
    "있으니 'ante member recover-token' 명령으로 다시 받으세요."
)

_SECRET_MISSING = [
    pytest.param(
        ["member", "register", "--id", "new-agent", "--type", "agent"],
        {"member_id": "new-agent", "type": "agent", "role": "default"},
        ("토큰:",),
        "멤버 등록이 서버에서 이미 처리됐을 수 있습니다. "
        "'ante member info new-agent' 명령으로 확인하고, 등록돼 있으면 "
        "'ante member rotate-token new-agent' 명령으로 토큰을 다시 발급하세요.",
        id="register-token",
    ),
    pytest.param(
        ["member", "rotate-token", "target"],
        {"member_id": "target"},
        ("새 토큰:",),
        "토큰 재발급이 서버에서 이미 처리됐을 수 있습니다. 기존 토큰은 무효일 수 "
        "있으니 'ante member rotate-token target' 명령으로 다시 재발급하세요.",
        id="rotate-token",
    ),
    pytest.param(
        ["member", "rotate-token", "master"],
        {"member_id": "master"},
        ("새 토큰:",),
        _RECOVER_HINT,
        id="rotate-own-token",
    ),
    pytest.param(
        ["member", "recover-token", "--password-env", "ANTE_REGEN_PW"],
        {"member_id": "master"},
        ("새 토큰:",),
        _RECOVER_HINT,
        id="recover-token",
    ),
    pytest.param(
        ["member", "regenerate-recovery-key", "--password-env", "ANTE_REGEN_PW"],
        {},
        ("새 복구 키", "복구 키가 폐기"),
        "복구 키 재발급이 서버에서 이미 처리됐을 수 있습니다. 기존 복구 키는 무효일 "
        "수 있으니 다시 재발급하세요.",
        id="regenerate-recovery-key",
    ),
    pytest.param(
        ["bot", "signal-key", "b1", "--rotate"],
        {"bot_id": "b1"},
        ("재발급 완료",),
        "시그널 키 재발급이 서버에서 이미 처리됐을 수 있습니다. 기존 키는 무효일 수 "
        "있으니 'ante bot signal-key b1' 명령으로 지금 키를 확인하세요.",
        id="bot-signal-key-rotate",
    ),
]


def _invoke_secret_command(tmp_path, mode: str, cli_args: list[str], send: AsyncMock):  # noqa: ANN202
    from unittest.mock import MagicMock

    client = AsyncMock()
    client.send = send
    fmt = ["--format", "json"] if mode == "json" else []
    with (
        patch("ante.cli.cold_path.is_active_runtime", return_value=True),
        patch(
            "ante.cli.commands.ipc_helpers.IPCClient",
            MagicMock(return_value=client),
        ),
        patch(
            "ante.cli.commands.ipc_helpers.get_socket_path",
            return_value="/x.sock",
        ),
        patch.dict("os.environ", {"ANTE_REGEN_PW": "current-pw-value"}),
    ):
        result = _invoke(["--config-dir", str(tmp_path), *fmt, *cli_args])
    client.send.assert_awaited_once()
    return result


def _assert_error_exit(result, mode: str, code: str, message: str) -> None:  # noqa: ANN001
    assert result.exit_code == 1, result.output
    if mode == "json":
        assert json.loads(result.output) == {
            "status": "error",
            "code": code,
            "message": message,
        }
    else:
        assert result.output == f"Error: {code}: {message}\n"


class TestSecretMissingFromResultFails:
    """비밀을 내는 명령은 응답 result 에 그 키가 없으면 UNKNOWN 으로 끝난다."""

    @pytest.mark.parametrize("mode", ["json", "text"])
    @pytest.mark.parametrize("cli_args,result_body,absent,hint", _SECRET_MISSING)
    def test_missing_secret_key_is_unknown_error(
        self,
        tmp_path,
        mode: str,
        cli_args: list[str],
        result_body: dict,
        absent: tuple[str, ...],
        hint: str,
    ) -> None:
        send = AsyncMock(
            return_value={"id": "x", "status": "ok", "result": result_body}
        )
        result = _invoke_secret_command(tmp_path, mode, cli_args, send)
        for text in absent:
            assert text not in result.output
        _assert_error_exit(result, mode, "UNKNOWN", f"{_MALFORMED} — {hint}")


class TestSecretCommandUnknownOutcomeHint:
    """결과를 모르는 실패에만 명령별 안내가 붙는다 (#2880)."""

    @pytest.mark.parametrize("mode", ["json", "text"])
    @pytest.mark.parametrize("cli_args,result_body,absent,hint", _SECRET_MISSING)
    def test_timeout_adds_hint(
        self,
        tmp_path,
        mode: str,
        cli_args: list[str],
        result_body: dict,
        absent: tuple[str, ...],
        hint: str,
    ) -> None:
        from ante.ipc.exceptions import IPCTimeoutError

        send = AsyncMock(side_effect=IPCTimeoutError("slow"))
        result = _invoke_secret_command(tmp_path, mode, cli_args, send)
        _assert_error_exit(result, mode, "IPC_TIMEOUT", f"{_TIMEOUT} — {hint}")

    @pytest.mark.parametrize("mode", ["json", "text"])
    @pytest.mark.parametrize("cli_args,result_body,absent,hint", _SECRET_MISSING)
    def test_server_rejection_has_no_hint(
        self,
        tmp_path,
        mode: str,
        cli_args: list[str],
        result_body: dict,
        absent: tuple[str, ...],
        hint: str,
    ) -> None:
        send = AsyncMock(
            return_value={
                "id": "x",
                "status": "error",
                "error": {"code": "MEMBER_NOT_FOUND", "message": "거부됨"},
            }
        )
        result = _invoke_secret_command(tmp_path, mode, cli_args, send)
        _assert_error_exit(result, mode, "MEMBER_NOT_FOUND", "거부됨")
