"""마스터가 자기 패스워드로 자기 토큰을 다시 받는다 (#3805).

실제 임시 ``Database``·``MemberService``·``AuditLogger``와 실제 CLI 진입점을 쓴다.
데몬이 떠 있는 길은 소켓 대신 같은 프로세스의 실제 ``IPCServer._dispatch``로
잇는다. 패스워드·토큰·복구 키는 테스트마다 새로 만든 일회용 값이다.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner, Result
from cryptography.fernet import Fernet

from ante.audit import AuditLogger
from ante.cli.main import cli
from ante.core.database import Database
from ante.core.registry import ServiceRegistry
from ante.eventbus.bus import EventBus
from ante.ipc.registry import CommandRegistry, register_all_handlers
from ante.ipc.server import IPCServer, IPCServerState
from ante.member.service import MemberService

MASTER = "owner"
PASSWORD_ENV = "ANTE_TEST_RECOVER_PASSWORD"
TTL = timedelta(days=90)
PATHS = pytest.mark.parametrize("live", [False, True], ids=["direct", "ipc"])


@pytest.fixture(autouse=True)
def _cheap_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ante.member.auth.HASH_ITERATIONS", 1000)


class World:
    """마스터 하나가 든 임시 인스턴스와 그 위의 CLI."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.config_dir = root / "config"
        (self.config_dir / "db").mkdir(parents=True)
        self.db_path = self.config_dir / "db" / "ante.db"
        self.password = f"pw-{secrets.token_hex(8)}"
        self.token = ""
        self.recovery_key = ""
        self.live = False
        self.events: list[Any] = []
        publish = EventBus.publish

        async def spy(bus: EventBus, event: Any) -> None:
            self.events.append(event)
            await publish(bus, event)

        monkeypatch.setattr(EventBus, "publish", spy)
        monkeypatch.setattr(
            "ante.cli.cold_path.is_active_runtime", lambda **_: self.live
        )
        monkeypatch.setattr("ante.cli.commands.ipc_helpers.IPCClient", lambda **_: self)
        monkeypatch.setenv("ANTE_DB_ENCRYPTION_KEY", Fernet.generate_key().decode())
        monkeypatch.setenv("ANTE_TOKEN_FILE", str(root / "no-token"))

    def run(self, body: Callable[[MemberService, Database], Awaitable[Any]]) -> Any:
        async def go() -> Any:
            db = Database(str(self.db_path))
            await db.connect()
            try:
                service = MemberService(db, EventBus())
                await service.initialize()
                await AuditLogger(db).initialize()
                return await body(service, db)
            finally:
                await db.close()

        return asyncio.run(go())

    def seed(self) -> None:
        async def body(service: MemberService, db: Database) -> None:
            _, self.token, self.recovery_key = await service.bootstrap_master(
                MASTER, self.password
            )

        self.run(body)
        self.events.clear()

    async def send(self, command: str, args: dict[str, Any], actor: str) -> Any:
        """CLI가 만든 요청을 JSON으로 왕복시켜 실제 서버의 분배에 넘긴다."""
        db = Database(str(self.db_path))
        await db.connect()
        try:
            service = MemberService(db, EventBus())
            await service.initialize()
            audit_logger = AuditLogger(db)
            await audit_logger.initialize()
            registry = CommandRegistry()
            register_all_handlers(registry)
            services = ServiceRegistry(
                account=MagicMock(),
                bot_manager=MagicMock(),
                treasury_manager=MagicMock(),
                dynamic_config=MagicMock(),
                approval=MagicMock(),
                reconciler=MagicMock(),
                eventbus=MagicMock(),
                audit_logger=audit_logger,
                member_service=service,
            )
            server = IPCServer("/nonexistent/ante.sock", services, registry)
            server._state = IPCServerState.RUNNING
            request = {"id": "1", "command": command, "args": args, "actor": actor}
            response = await server._dispatch(json.loads(json.dumps(request)))
            return json.loads(json.dumps(response))
        finally:
            await db.close()

    def cli(self, *args: str, token: str = "", password: str | None = None) -> Result:
        return CliRunner(mix_stderr=False).invoke(
            cli,
            ["--config-dir", str(self.config_dir), "--format", "json", *args],
            env={
                "ANTE_MEMBER_TOKEN": token,
                PASSWORD_ENV: self.password if password is None else password,
            },
        )

    def recover(self, password: str | None = None) -> Result:
        return self.cli(
            "member", "recover-token", "--password-env", PASSWORD_ENV, password=password
        )

    def register(self, member_id: str, token: str) -> Result:
        """마스터 전용 명령 하나를 그 토큰으로 부른다."""
        return self.cli(
            "member", "register", "--id", member_id, "--type", "agent", token=token
        )

    def row(self) -> dict[str, Any]:
        async def body(service: MemberService, db: Database) -> Any:
            return await db.fetch_one(
                "SELECT * FROM members WHERE member_id = ?", (MASTER,)
            )

        return dict(self.run(body))


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual_clock: Any) -> World:
    w = World(tmp_path, monkeypatch)
    w.seed()
    return w


def _code(result: Result) -> Any:
    assert result.exit_code == 1, result.output
    return json.loads(result.stdout or result.stderr)["code"]


@PATHS
def test_master_gets_a_working_token_after_expiry(
    world: World, manual_clock: Any, live: bool
) -> None:
    world.live = live
    manual_clock.advance(TTL.total_seconds() + 1)
    assert _code(world.register("before", world.token)) == "auth_failed"

    result = world.recover()

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["member_id"] == MASTER
    assert world.register("after", data["token"]).exit_code == 0
    expected = (manual_clock.now(UTC) + TTL).strftime("%Y-%m-%d %H:%M:%S")
    assert world.row()["token_expires_at"] == expected
    assert _code(world.register("old", world.token)) == "auth_failed"


@PATHS
def test_master_gets_a_working_token_after_password_reset(
    world: World, live: bool
) -> None:
    world.live = live
    old_password, world.password = world.password, f"pw-{secrets.token_hex(8)}"
    reset = world.cli(
        "member",
        "reset-password",
        "--recovery-key",
        world.recovery_key,
        "--new-password-env",
        PASSWORD_ENV,
    )
    assert reset.exit_code == 0, reset.output
    assert _code(world.register("before", world.token)) == "auth_failed"
    assert _code(world.recover(old_password)) == "MEMBER_INVALID_RECOVERY_CREDENTIAL"

    result = world.recover()

    assert result.exit_code == 0, result.output
    token = json.loads(result.stdout)["data"]["token"]
    assert world.register("after", token).exit_code == 0
    assert _code(world.register("old", world.token)) == "auth_failed"


NEW_HASH = "0" * 8 + ":" + "0" * 8
AUTH_FAILED = ["MemberAuthFailedEvent", "NotificationEvent"]
WRONG = ("MEMBER_INVALID_RECOVERY_CREDENTIAL", "현재 패스워드가 일치하지 않습니다")

_ROW_REFUSALS: dict[str, tuple[dict[str, str], str]] = {
    "suspended": ({"status": "suspended"}, "비활성 멤버: suspended"),
    "revoked": ({"status": "revoked"}, "비활성 멤버: revoked"),
    "agent": ({"type": "agent"}, "패스워드 인증은 human 멤버만 가능합니다"),
    "not_master": ({"role": "admin"}, "토큰 복구는 master만 가능합니다"),
    "unknown_role": ({"role": "zz"}, "auth principal invalid role: 'zz'"),
}
_REFUSALS: dict[str, tuple[str, str]] = {
    "wrong_password": WRONG,
    "lost_write": WRONG,
    **{name: ("EXECUTION_ERROR", text) for name, (_, text) in _ROW_REFUSALS.items()},
}


def _set_row(world: World, **columns: str) -> None:
    async def body(service: MemberService, db: Database) -> None:
        for column, value in columns.items():
            await db.execute(
                f"UPDATE members SET {column} = ? WHERE member_id = ?", (value, MASTER)
            )

    world.run(body)


def _change_password_before_token_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """토큰을 쓰기 직전에 다른 요청이 패스워드를 바꾸고 토큰을 지운 것과 같게 한다."""
    write = Database.execute_fetch_one

    async def overlapped(db: Database, sql: str, params: tuple[Any, ...] = ()) -> Any:
        if sql.startswith("UPDATE members SET token_hash"):
            await db.execute(
                "UPDATE members SET password_hash = ?, token_hash = NULL, "
                "token_expires_at = NULL WHERE member_id = ?",
                (NEW_HASH, MASTER),
            )
        return await write(db, sql, params)

    monkeypatch.setattr(Database, "execute_fetch_one", overlapped)


def _arrange(world: World, monkeypatch: pytest.MonkeyPatch, refusal: str) -> str:
    """거부 하나를 만들고 명령에 줄 패스워드를 돌려준다."""
    if refusal == "wrong_password":
        return f"wrong-{secrets.token_hex(8)}"
    if refusal == "lost_write":
        _change_password_before_token_write(monkeypatch)
        return world.password
    _set_row(world, **_ROW_REFUSALS[refusal][0])
    if refusal in ("not_master", "unknown_role"):

        async def found(service: MemberService) -> Any:
            return await service.get(MASTER)

        monkeypatch.setattr(MemberService, "get_master", found)
    return world.password


def _names(world: World) -> list[str]:
    return [type(event).__name__ for event in world.events]


def _audit(world: World) -> list[dict[str, Any]]:
    async def body(service: MemberService, db: Database) -> Any:
        return await db.fetch_all(
            "SELECT member_id, action, resource, detail, ip FROM audit_log"
        )

    return [dict(row) for row in world.run(body)]


def _audit_row(detail: str) -> dict[str, str]:
    return {
        "member_id": "system:recovery",
        "action": "member.recover_token",
        "resource": f"member:{MASTER}",
        "detail": detail,
        "ip": "",
    }


def _assert_secret_free(secret_values: list[str], *texts: str) -> None:
    for secret in secret_values:
        assert secret
        for text in texts:
            assert secret not in text


def _credential_state(row: dict[str, Any]) -> tuple[Any, ...]:
    return row["token_hash"], row["token_expires_at"], row["password_hash"]


@PATHS
@pytest.mark.parametrize("refusal", _REFUSALS)
def test_refusal_writes_nothing_and_is_reported_once(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    live: bool,
    refusal: str,
) -> None:
    """어느 거부든 토큰을 쓰지 않고 이벤트·알림·감사를 하나씩 남긴다. 두 길이 같다."""
    world.live = live
    password = _arrange(world, monkeypatch, refusal)
    before = world.row()
    world.events.clear()

    with caplog.at_level("DEBUG"):
        result = world.recover(password)

    code, message = _REFUSALS[refusal]
    assert result.exit_code == 1
    assert json.loads(result.stdout or result.stderr) == {
        "status": "error",
        "code": code,
        "message": message,
    }
    assert _names(world) == AUTH_FAILED
    event, notice = world.events
    assert event.member_id == MASTER
    assert (notice.title, notice.category) == ("인증 실패", "member")
    assert _audit(world) == [_audit_row("token recovery denied")]
    after = _credential_state(world.row())
    if refusal == "lost_write":
        assert after == (None, None, NEW_HASH)
    else:
        assert after == _credential_state(before)
    _assert_secret_free(
        [password, world.token, world.recovery_key],
        result.stdout,
        result.stderr,
        caplog.text,
        repr(world.events),
        repr(_audit(world)),
    )
    _assert_secret_free(
        [before["password_hash"]],
        result.stdout,
        result.stderr,
        "\n".join(r.getMessage() for r in caplog.records if r.name[:5] == "ante."),
        repr(world.events),
        repr(_audit(world)),
    )


@PATHS
def test_success_replaces_a_valid_token_and_is_reported(
    world: World, caplog: pytest.LogCaptureFixture, live: bool
) -> None:
    """유효한 토큰이 있어도 바꾸고, 새 토큰은 출력에만 한 번 나온다."""
    world.live = live
    assert world.register("before", world.token).exit_code == 0

    async def clear(service: MemberService, db: Database) -> None:
        await db.execute("DELETE FROM audit_log")

    world.run(clear)
    world.events.clear()

    with caplog.at_level("DEBUG"):
        result = world.recover()

    assert result.exit_code == 0, result.output
    token = json.loads(result.stdout)["data"]["token"]
    assert json.loads(result.stdout) == {
        "status": "ok",
        "message": "",
        "data": {"member_id": MASTER, "token": token},
    }
    assert result.stdout.count(token) == 1
    assert _names(world) == ["MemberTokenRotatedEvent", "NotificationEvent"]
    rotated, notice = world.events
    assert (rotated.member_id, rotated.rotated_by) == (MASTER, MASTER)
    assert (notice.level, notice.title, notice.category, notice.message) == (
        "warning",
        "토큰 복구",
        "security",
        f"멤버 `{MASTER}`의 토큰이 패스워드 확인으로 재발급되었습니다.\n"
        "기존 토큰은 무효화되었습니다.\n"
        "본인이 아닌 경우 즉시 recovery key로 패스워드를 재설정하세요.",
    )
    assert _audit(world) == [_audit_row("token recovered via password")]
    _assert_secret_free(
        [world.password, world.token, token],
        result.stderr,
        caplog.text,
        repr(world.events),
        repr(_audit(world)),
    )
    assert _code(world.register("old", world.token)) == "auth_failed"
    assert world.register("after", token).exit_code == 0


@PATHS
def test_recovery_needs_no_encryption_key(
    world: World, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    world.live = live
    monkeypatch.delenv("ANTE_DB_ENCRYPTION_KEY")
    assert world.recover().exit_code == 0


@pytest.mark.parametrize("broken", ["initialize", "log"])
@pytest.mark.parametrize("refused", [False, True], ids=["ok", "refused"])
def test_direct_audit_failure_keeps_the_original_outcome(
    world: World, monkeypatch: pytest.MonkeyPatch, broken: str, refused: bool
) -> None:
    """감사의 초기화나 기록이 실패해도 토큰의 출력과 원래 오류는 그대로다."""
    calls: list[str] = []

    async def fail(*args: Any, **kwargs: Any) -> None:
        calls.append(broken)
        raise RuntimeError("audit store unavailable")

    with monkeypatch.context() as patched:
        patched.setattr(AuditLogger, broken, fail)
        result = world.recover("wrong" if refused else None)

    assert calls == [broken]
    if refused:
        assert _code(result) == WRONG[0]
        return
    assert result.exit_code == 0, result.output
    token = json.loads(result.stdout)["data"]["token"]
    assert world.register("after", token).exit_code == 0


@pytest.mark.parametrize("refused", [False, True], ids=["ok", "refused"])
def test_daemon_audit_failure_keeps_the_original_outcome(
    world: World, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    world.live = True
    calls: list[str] = []

    async def fail(*args: Any, **kwargs: Any) -> None:
        calls.append(kwargs["action"])
        raise RuntimeError("audit store unavailable")

    with monkeypatch.context() as patched:
        patched.setattr(AuditLogger, "log", fail)
        result = world.recover("wrong" if refused else None)

    assert calls == ["member.recover_token"]
    if refused:
        assert _code(result) == WRONG[0]
    else:
        assert json.loads(result.stdout)["data"]["token"]


@PATHS
@pytest.mark.parametrize("failure", ["no_master", "lookup_permission_error"])
def test_failure_before_the_credential_check_is_not_audited(
    world: World, monkeypatch: pytest.MonkeyPatch, live: bool, failure: str
) -> None:
    """대상을 찾기 전의 실패는 자격의 거부가 아니므로 거부로 기록하지 않는다."""
    world.live = live
    if failure == "no_master":
        _set_row(world, role="admin")
        message = "master 멤버가 존재하지 않습니다"
    else:
        message = "storage not permitted"

        async def denied(service: MemberService) -> Any:
            raise PermissionError(message)

        monkeypatch.setattr(MemberService, "get_master", denied)
    world.events.clear()

    result = world.recover()

    assert json.loads(result.stdout or result.stderr) == {
        "status": "error",
        "code": "EXECUTION_ERROR",
        "message": message,
    }
    assert _names(world) == []
    assert _audit(world) == []


@pytest.mark.parametrize("refusal", _REFUSALS)
def test_service_itself_refuses(
    world: World, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """확인은 서비스 안에 있다 — CLI와 IPC 없이 불러도 거부한다."""
    password = _arrange(world, monkeypatch, refusal)
    before = world.row()

    async def body(service: MemberService, db: Database) -> None:
        with pytest.raises(PermissionError) as caught:
            await service.recover_token(MASTER, password)
        assert str(caught.value) == _REFUSALS[refusal][1]

    world.run(body)
    if refusal != "lost_write":
        assert _credential_state(world.row()) == _credential_state(before)


def test_service_refuses_an_unknown_member(world: World) -> None:
    async def body(service: MemberService, db: Database) -> None:
        with pytest.raises(PermissionError, match="^인증 실패$"):
            await service.recover_token("nobody", world.password)

    world.run(body)
    assert _names(world) == AUTH_FAILED


def test_real_reset_wins_over_an_overlapping_recovery(world: World) -> None:
    """확인한 뒤 쓰기 전에 끝난 재설정의 토큰 무효화를 덮지 않는다."""

    async def body(service: MemberService, db: Database) -> Any:
        write = db.execute_fetch_one

        async def overlapped(sql: str, params: tuple[Any, ...] = ()) -> Any:
            assert sql.startswith("UPDATE members SET token_hash")
            await service.reset_password(MASTER, world.recovery_key, "next-password")
            return await write(sql, params)

        db.execute_fetch_one = overlapped  # type: ignore[method-assign]
        with pytest.raises(PermissionError, match=WRONG[1]):
            await service.recover_token(MASTER, world.password)
        db.execute_fetch_one = write  # type: ignore[method-assign]
        lost = await service.get(MASTER)
        assert lost is not None and lost.token_hash is None
        _, token = await service.recover_token(MASTER, "next-password")
        return await service.authenticate(token)

    assert world.run(body).member_id == MASTER


def test_get_master_returns_the_latest_row_the_siblings_use(world: World) -> None:
    async def body(service: MemberService, db: Database) -> None:
        for member_id, created_at in (("old", "2000-01-01"), ("new", "2100-01-01")):
            await db.execute(
                "INSERT INTO members (member_id, type, role, created_at) "
                "VALUES (?, 'human', 'master', ?)",
                (member_id, created_at),
            )
        siblings = [
            m
            for m in await service.list_members(member_type="human")
            if m.role == "master"
        ]
        assert (await service.get_master()).member_id == "new"
        assert siblings[0].member_id == "new"

    world.run(body)


RESET_MESSAGE = (
    "패스워드가 변경되었습니다. 기존 토큰은 무효화되었습니다. "
    "'ante member recover-token'으로 새 토큰을 받으세요."
)
SHORT_WARNING = "새 패스워드가 8자 미만입니다. 8자 이상으로 다시 바꾸기를 권합니다."


def _reset(world: World, password: str, recovery_key: str | None = None) -> Result:
    return world.cli(
        "member",
        "reset-password",
        "--recovery-key",
        world.recovery_key if recovery_key is None else recovery_key,
        "--new-password-env",
        PASSWORD_ENV,
        password=password,
    )


def _assert_reset(result: Result, warnings: list[str]) -> None:
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "status": "ok",
        "message": RESET_MESSAGE,
        "data": {"warnings": warnings},
    }


@PATHS
@pytest.mark.parametrize(
    ("password", "warnings"),
    [
        ("abcdefg", [SHORT_WARNING]),
        ("abcdefgh", []),
        ("  abcdefg  ", [SHORT_WARNING]),
        ("가나다라마바사", [SHORT_WARNING]),
    ],
    ids=["seven", "eight", "seven_padded", "seven_hangul"],
)
def test_reset_warns_below_eight_characters(
    world: World, live: bool, password: str, warnings: list[str]
) -> None:
    """공백을 뗀 글자 수가 8 미만일 때만 경고한다. 두 길이 같다."""
    world.live = live
    _assert_reset(_reset(world, password), warnings)


@PATHS
def test_reset_warns_for_a_short_password_from_a_file(
    world: World, tmp_path: Path, live: bool
) -> None:
    world.live = live
    source = tmp_path / "new-password"
    source.write_text("abcdefg\n", encoding="utf-8")
    result = world.cli(
        "member",
        "reset-password",
        "--recovery-key",
        world.recovery_key,
        "--new-password-file",
        str(source),
    )
    _assert_reset(result, [SHORT_WARNING])


@PATHS
def test_a_short_password_is_accepted_and_never_shown(
    world: World, caplog: pytest.LogCaptureFixture, live: bool
) -> None:
    """막지 않는다 — 그 패스워드로 토큰을 받는다. 값은 어디에도 나오지 않는다."""
    world.live = live
    password = f"~{secrets.token_hex(3)}"
    assert len(password) == 7

    with caplog.at_level("DEBUG"):
        reset = _reset(world, password)

    assert reset.exit_code == 0, reset.output
    _assert_secret_free(
        [password],
        reset.stdout,
        reset.stderr,
        caplog.text,
        repr(world.events),
        repr(_audit(world)),
    )
    recovered = world.recover(password)
    assert recovered.exit_code == 0, recovered.output
    token = json.loads(recovered.stdout)["data"]["token"]
    assert world.register("after", token).exit_code == 0


@PATHS
def test_a_refused_reset_does_not_warn(world: World, live: bool) -> None:
    world.live = live
    result = _reset(world, "abcdefg", recovery_key="ANTE-RK-WRONG")
    assert _code(result) == "MEMBER_INVALID_RECOVERY_CREDENTIAL"
    assert SHORT_WARNING not in result.stdout + result.stderr
