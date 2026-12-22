"""새 봇 ID의 형식 검사와 스냅샷 경로의 방어 (#3270).

스냅샷 기준 디렉터리는 ``tmp_path`` 의 세 단계 아래(``a/b/c/strategies``)다.
상위 경로를 가리키는 ID는 그 깊이를 넘지 않고, 절대 경로 ID는 ``tmp_path``
안만 가리킨다. 모든 테스트에서 ``shutil.rmtree`` 는 ``tmp_path`` 밖을 거부한다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import click
import pytest
from click.testing import CliRunner

import ante.cli.commands.bot as bot_cmd
from ante.account.service import AccountService
from ante.approval.handlers import build_executors, build_validators
from ante.approval.models import ApprovalStatus
from ante.approval.service import ApprovalService
from ante.bot import BotConfig, BotManager
from ante.bot.exceptions import InvalidBotIdError
from ante.bot.signal_key import SignalKeyManager
from ante.cli.main import cli
from ante.contracts.helpers import ipc_error_payload
from ante.contracts.ipc_client_errors import IPCRemoteError
from ante.core import Database
from ante.core.registry import ServiceRegistry
from ante.eventbus import EventBus
from ante.ipc.registry import CommandRegistry, register_all_handlers
from ante.ipc.server import IPCServer, IPCServerState
from ante.strategy.loader import StrategyLoader
from ante.strategy.registry import StrategyRegistry
from ante.strategy.snapshot import StrategySnapshot
from tests.unit.ipc.test_bot_signal_commands import _set_member
from tests.unit.test_bot_restore import (
    _account,
    _ContextFactory,
    _ctx,
    _register,
    _restart,
)

_REAL_RMTREE = shutil.rmtree


def _deep_root(tmp_path: Path) -> Path:
    return tmp_path / "a" / "b" / "c" / "strategies"


def _victim(tmp_path: Path) -> Path:
    return tmp_path / "a" / "b" / "c" / "victim"


def _invalid_ids(tmp_path: Path) -> list[str]:
    """새로 만들 때 거부되는 봇 ID. 경로로 쓰여도 ``tmp_path`` 안만 가리킨다."""
    ids = [
        "../x",
        "../../victim",
        str(tmp_path / "abs" / "x"),
        "a/b",
        "",
        "한글봇",
        "a.b",
        "ab",
        "a" * 31,
    ]
    running = _deep_root(tmp_path) / ".running"
    for bot_id in ids:
        assert (running / bot_id).resolve().is_relative_to(tmp_path.resolve())
    return ids


def _tree(tmp_path: Path) -> list[str]:
    return sorted(
        str(p.relative_to(tmp_path))
        for p in tmp_path.rglob("*")
        if "__pycache__" not in p.parts[len(tmp_path.parts) :][:2]
        and p.suffix not in {".db", ".db-wal", ".db-shm", ".db-journal"}
    )


@pytest.fixture(autouse=True)
def _rmtree_only_inside_tmp(tmp_path, monkeypatch):
    def guarded(path, *args, **kwargs):
        target = Path(path)
        assert target.resolve().is_relative_to(tmp_path.resolve()), target
        return _REAL_RMTREE(target, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", guarded)


@pytest.fixture
def layout(tmp_path) -> Path:
    root = _deep_root(tmp_path)
    root.mkdir(parents=True)
    victim = _victim(tmp_path)
    victim.mkdir()
    (victim / "keep.txt").write_text("keep", "utf-8")
    (tmp_path / "abs").mkdir()
    return root


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    await database.connect()
    yield database
    try:
        await asyncio.wait_for(database.close(), timeout=5.0)
    except TimeoutError:
        pass


async def _manager(db: Database, root: Path, **kw: Any) -> BotManager:
    eventbus = EventBus()
    accounts = AccountService(db=db, eventbus=eventbus)
    await accounts.initialize()
    if not await accounts.list():
        await accounts.create(_account("acc-test", "활성"))
    keys = SignalKeyManager(db)
    await keys.initialize()
    kw.setdefault("context_factory", _ContextFactory())
    manager = BotManager(
        eventbus=eventbus,
        db=db,
        account_service=accounts,
        snapshot=StrategySnapshot(root),
        signal_key_manager=keys,
        **kw,
    )
    await manager.initialize()
    return manager


async def _rows(db: Database, table: str) -> list[dict[str, Any]]:
    return [dict(r) for r in await db.fetch_all(f"SELECT * FROM {table}")]


class TestCreateRejectsInvalidId:
    async def test_each_invalid_id_is_rejected_before_any_side_effect(
        self, db, tmp_path, layout
    ):
        manager = await _manager(db, layout)
        strategy_id, source = await _register(db, tmp_path, "s1")
        strategy_cls = StrategyLoader.load(source)
        before = _tree(tmp_path)
        for bot_id in _invalid_ids(tmp_path):
            config = BotConfig(
                bot_id=bot_id, strategy_id=strategy_id, account_id="acc-test"
            )
            with pytest.raises(InvalidBotIdError) as ei:
                await manager.create_bot(
                    config, strategy_cls, _ctx(bot_id), source_path=source
                )
            assert ipc_error_payload(ei.value)["code"] == "VALIDATION_ERROR"
            assert repr(bot_id) in str(ei.value)
        assert _tree(tmp_path) == before
        assert manager.list_bots() == []
        assert await _rows(db, "bots") == []
        assert await _rows(db, "signal_keys") == []

    @pytest.mark.parametrize("bot_id", ["abc", "bot_1", "A-b_9", "a" * 30, "bot-1"])
    async def test_valid_ids_are_created_as_before(self, db, tmp_path, layout, bot_id):
        manager = await _manager(db, layout)
        strategy_id, source = await _register(db, tmp_path, "s1")
        config = BotConfig(
            bot_id=bot_id, strategy_id=strategy_id, account_id="acc-test"
        )
        bot = await manager.create_bot(
            config, StrategyLoader.load(source), _ctx(bot_id), source_path=source
        )
        assert bot.bot_id == bot_id
        assert (layout / ".running" / bot_id / "s1.py").is_file()
        assert [r["bot_id"] for r in await _rows(db, "bots")] == [bot_id]
        assert [r["bot_id"] for r in await _rows(db, "signal_keys")] == [bot_id]


def _server(manager: BotManager, registry: StrategyRegistry) -> IPCServer:
    commands = CommandRegistry()
    register_all_handlers(commands)
    audit = MagicMock()
    audit.log = AsyncMock(return_value=None)
    services = ServiceRegistry(
        account=MagicMock(),
        bot_manager=manager,
        treasury_manager=MagicMock(),
        dynamic_config=MagicMock(),
        approval=MagicMock(),
        reconciler=MagicMock(),
        eventbus=MagicMock(),
        strategy_registry=registry,
        audit_logger=audit,
    )
    server = IPCServer(str(Path("unused.sock")), services, commands)
    server._state = IPCServerState.RUNNING
    return server


class TestIpcCreate:
    @pytest.mark.parametrize("omit", [False, True])
    async def test_real_handler_rejects_with_validation_error(
        self, db, tmp_path, layout, omit
    ):
        manager = await _manager(db, layout)
        strategy_id, _ = await _register(db, tmp_path, "s1")
        registry = StrategyRegistry(db)
        await registry.initialize()
        server = _server(manager, registry)
        args = {"strategy_id": strategy_id, "account_id": "acc-test"}
        if not omit:
            args["bot_id"] = "../../victim"
        before = _tree(tmp_path)
        response = await server._dispatch(
            {"id": "r", "command": "bot.create", "args": args, "actor": "a"}
        )
        assert response["status"] == "error"
        assert response["error"]["code"] == "VALIDATION_ERROR"
        assert _tree(tmp_path) == before
        assert await _rows(db, "bots") == []

    async def test_real_handler_creates_a_valid_id(self, db, tmp_path, layout):
        manager = await _manager(db, layout)
        strategy_id, _ = await _register(db, tmp_path, "s1")
        registry = StrategyRegistry(db)
        await registry.initialize()
        args = {"strategy_id": strategy_id, "account_id": "acc-test", "bot_id": "b_1x"}
        response = await _server(manager, registry)._dispatch(
            {"id": "r", "command": "bot.create", "args": args, "actor": "a"}
        )
        assert response["status"] == "ok"
        assert response["result"]["bot_id"] == "b_1x"
        assert (layout / ".running" / "b_1x" / "s1.py").is_file()


class TestCliCreate:
    def _run(self, tmp_path: Path, extra: list[str]) -> tuple[Any, list[dict]]:
        root = _deep_root(tmp_path)
        db_path = str(tmp_path / "test.db")

        async def _setup() -> str:
            database = Database(db_path)
            await database.connect()
            try:
                await _manager(database, root)
                strategy_id, _ = await _register(database, tmp_path, "s1")
            finally:
                await database.close()
            return strategy_id

        strategy_id = asyncio.run(_setup())
        sent: list[dict] = []

        async def _send(command: str, args: Any, actor: str = "cli", **_: Any):
            wire = json.loads(json.dumps(args))
            sent.append(wire)
            database = Database(db_path)
            await database.connect()
            try:
                manager = await _manager(database, root)
                registry = StrategyRegistry(database)
                await registry.initialize()
                response = await _server(manager, registry)._dispatch(
                    {"id": "r", "command": command, "args": wire, "actor": actor}
                )
            finally:
                await database.close()
            if response["status"] == "error":
                raise IPCRemoteError(
                    response["error"]["code"], response["error"]["message"]
                )
            return response["result"]

        argv = ["--format", "json", "bot", "create", "--name", "n"]
        argv += ["--strategy", strategy_id, "--account", "acc-test", *extra]
        with (
            patch("ante.cli.main.authenticate_member", side_effect=_set_member),
            patch("ante.cli.commands.ipc_helpers.ipc_send", side_effect=_send),
            patch("ante.cli.cold_path.is_active_runtime", return_value=True),
            patch("ante.cli.commands.bot.is_active_runtime", return_value=True),
        ):
            result = CliRunner(mix_stderr=False).invoke(cli, argv)
        return result, sent

    @pytest.mark.parametrize("extra", [[], ["--id", "../../victim"], ["--id", "a/b"]])
    def test_rejected_with_validation_error(self, tmp_path, layout, extra):
        before = _tree(tmp_path)
        result, sent = self._run(tmp_path, extra)
        assert result.exit_code == 1, (result.output, result.stderr)
        line = next(x for x in result.output.splitlines() if x.startswith("{"))
        payload = json.loads(line)
        assert payload["status"] == "error"
        assert payload["code"] == "VALIDATION_ERROR"
        assert ("bot_id" in sent[0]) is bool(extra)
        after = [p for p in _tree(tmp_path) if p not in before]
        assert [p for p in after if p.startswith("a")] == []

    def test_help_does_not_promise_generation(self):
        result = CliRunner().invoke(cli, ["bot", "create", "--help"])
        assert result.exit_code == 0
        assert "자동 생성" not in result.output
        assert "VALIDATION_ERROR" in result.output


def _create_params(bot_id: str) -> dict[str, Any]:
    return {
        "config": {"bot_id": bot_id, "strategy_id": "s-1", "account_id": "acc-test"}
    }


class TestApproval:
    def _deps(self) -> SimpleNamespace:
        manager = MagicMock()
        manager.is_bot_id_taken = AsyncMock(return_value=False)
        manager.create_bot = AsyncMock()
        registry = MagicMock()
        registry.get = AsyncMock(
            return_value=SimpleNamespace(
                status="adopted", filepath="unused.py", strategy_id="s-1"
            )
        )
        return SimpleNamespace(bot_manager=manager, strategy_registry=registry)

    async def _service(self, db, deps=None) -> ApprovalService:
        service = ApprovalService(
            db=db,
            eventbus=EventBus(),
            validators=build_validators(deps) if deps else None,
        )
        await service.initialize()
        return service

    @pytest.mark.parametrize("bot_id", ["a/b", "../x", "", "한글봇", "ab"])
    async def test_request_is_rejected_and_not_stored(self, db, bot_id):
        deps = self._deps()
        service = await self._service(db, deps)
        with pytest.raises(InvalidBotIdError) as ei:
            await service.create(
                "bot_create", "agent", "t", params=_create_params(bot_id)
            )
        assert ipc_error_payload(ei.value)["code"] == "VALIDATION_ERROR"
        assert await _rows(db, "approvals") == []
        deps.bot_manager.is_bot_id_taken.assert_not_awaited()

    async def _rejected(self, db, bot_id: str) -> str:
        plain = await self._service(db)
        request = await plain.create(
            "bot_create", "agent", "t", params=_create_params(bot_id)
        )
        await plain.reject(request.id, "user", "no")
        return request.id

    async def test_reopen_with_a_path_id_is_rejected(self, db):
        request_id = await self._rejected(db, "bot-ok")
        service = await self._service(db, self._deps())
        with pytest.raises(InvalidBotIdError) as ei:
            await service.reopen(request_id, "agent", params=_create_params("a/b"))
        assert ipc_error_payload(ei.value)["code"] == "VALIDATION_ERROR"
        assert (await service.get(request_id)).status == ApprovalStatus.REJECTED

    async def test_reopen_of_a_stored_empty_id_is_rejected(self, db):
        request_id = await self._rejected(db, "")
        service = await self._service(db, self._deps())
        with pytest.raises(InvalidBotIdError) as ei:
            await service.reopen(request_id, "agent")
        assert ipc_error_payload(ei.value)["code"] == "VALIDATION_ERROR"
        assert (await service.get(request_id)).status == ApprovalStatus.REJECTED

    async def test_valid_request_still_passes(self, db):
        service = await self._service(db, self._deps())
        request = await service.create(
            "bot_create", "agent", "t", params=_create_params("bot-ok")
        )
        assert request.status == ApprovalStatus.PENDING

    async def test_approved_old_request_does_not_create(self):
        deps = self._deps()
        with pytest.raises(InvalidBotIdError):
            await build_executors(deps)["bot_create"](_create_params("../x"))
        deps.bot_manager.create_bot.assert_not_awaited()


async def _rename_bot(db: Database, old: str, new: str) -> None:
    await db.execute("UPDATE bots SET bot_id = ? WHERE bot_id = ?", (new, old))


class TestRestore:
    async def test_escaping_row_is_skipped_others_restored(
        self, db, tmp_path, layout, caplog
    ):
        before = await _manager(db, layout)
        kept = ["a.b", "봇", "ab"]
        names = ["bot-esc", "bot-dot", "bot-kor", "bot-two"]
        for i, name in enumerate(names):
            strategy_id, source = await _register(db, tmp_path, f"s{i}")
            config = BotConfig(
                bot_id=name, strategy_id=strategy_id, account_id="acc-test"
            )
            await before.create_bot(
                config, StrategyLoader.load(source), _ctx(name), source_path=source
            )
        for old, new in zip(names, ["../../victim", *kept], strict=True):
            await _rename_bot(db, old, new)
        shutil.rmtree(layout / ".running")

        with caplog.at_level(logging.WARNING, logger="ante.bot.manager"):
            after = await _restart(db, layout)

        assert sorted(i["bot_id"] for i in after.manager.list_bots()) == sorted(kept)
        for bot_id in kept:
            assert (layout / ".running" / bot_id).is_dir()
        assert sorted(p.name for p in _victim(tmp_path).iterdir()) == ["keep.txt"]
        warned = [r.getMessage() for r in caplog.records]
        assert any("봇 복원 건너뜀" in m and "../../victim" in m for m in warned)


class TestDeleteDoesNotEscape:
    async def _insert(self, db: Database, bot_id: str) -> None:
        await db.execute(
            "INSERT INTO bots (bot_id, name, strategy_id, account_id, config_json,"
            " status) VALUES (?, ?, ?, ?, ?, ?)",
            (bot_id, "n", "s", "acc-test", "{}", "stopped"),
        )

    async def _seed(self, db, tmp_path, layout, bot_id: str, manager=None) -> Path:
        target = (layout / ".running" / bot_id).resolve()
        assert target.is_relative_to(tmp_path.resolve())
        manager = manager or await _manager(db, layout)
        strategy_id, source = await _register(db, tmp_path, "s1")
        config = BotConfig(
            bot_id="bot-other", strategy_id=strategy_id, account_id="acc-test"
        )
        await manager.create_bot(
            config, StrategyLoader.load(source), _ctx("bot-other"), source_path=source
        )
        await self._insert(db, bot_id)
        keys = SignalKeyManager(db)
        await keys.initialize()
        await keys.generate(bot_id)
        return layout / ".running" / "bot-other" / "s1.py"

    def _assert_nothing_escaped(self, tmp_path: Path, other: Path) -> None:
        assert sorted(p.name for p in _victim(tmp_path).iterdir()) == ["keep.txt"]
        assert other.is_file()

    @pytest.mark.parametrize("bot_id", ["", "../../victim", "../../../c"])
    async def test_cold_path(self, db, tmp_path, layout, bot_id):
        """꺼졌을 때의 삭제는 삭제의 의도만 적는다 — 파일에 닿지 않는다(스냅샷의 정리는
        다음 기동의 삭제가 한다 — 그 길의 칸은 ``test_hot_path``)."""
        other = await self._seed(db, tmp_path, layout, bot_id)

        @asynccontextmanager
        async def open_db(ctx: object) -> AsyncIterator[Database]:
            yield db

        with patch.object(bot_cmd, "open_cli_db", open_db):
            result = await bot_cmd._run_bot_remove_cold_path(
                bot_id, ctx=click.Context(cli)
            )

        assert result["removed"] is True
        assert result["signal_key_revoked"] is False
        row = await db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (bot_id,))
        assert row == {"status": "stopped"}
        saved = await db.fetch_one(
            "SELECT desired FROM bot_desired WHERE bot_id = ?", (bot_id,)
        )
        assert saved == {"desired": "delete"}
        self._assert_nothing_escaped(tmp_path, other)

    @pytest.mark.parametrize("bot_id", ["", "../../victim"])
    async def test_hot_path(self, db, tmp_path, layout, bot_id):
        treasury = MagicMock()
        treasury.release_budget = AsyncMock(return_value=100.0)
        treasury_manager = MagicMock()
        treasury_manager.get = MagicMock(return_value=treasury)
        manager = await _manager(
            db, layout, treasury_manager=treasury_manager, context_factory=None
        )
        other = await self._seed(db, tmp_path, layout, bot_id, manager)
        strategy_id, source = await _register(db, tmp_path, "s2")
        config = BotConfig(
            bot_id=bot_id, strategy_id=strategy_id, account_id="acc-test"
        )
        manager._register_new_bot(
            config, StrategyLoader.load(source), _ctx(bot_id), None
        )

        await manager.delete_bot(bot_id)

        treasury.release_budget.assert_awaited_once_with(bot_id)
        assert manager.get_bot(bot_id) is None
        assert await manager._signal_key_manager.get_key(bot_id) is None
        row = await db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (bot_id,))
        assert row == {"status": "deleted"}
        self._assert_nothing_escaped(tmp_path, other)
