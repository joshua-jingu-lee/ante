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
