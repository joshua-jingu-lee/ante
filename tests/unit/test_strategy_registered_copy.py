"""등록된 전략은 관리 사본에서만 로드한다 (#3277).

실제 CLI ``strategy submit`` 으로 등록한 뒤 원본 파일을 고치거나 지우고, 등록부의
경로로 로드하는 자리(IPC 봇 생성·결재 실행의 봇 생성·복원·전략 교체·봇 수정·
meta 대체 로드·``strategy info``)가 제출 때의 내용을 로드하는지 본다. 설정
디렉터리와 HOME 은 conftest 가 테스트마다 임시로 둔다 — DB·사본은 그 안에 생긴다.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from ante.approval.handlers import build_executors
from ante.bot import BotConfig
from ante.cli.main import cli, get_db_path
from ante.core import Database
from ante.strategy.registry import StrategyRegistry, StrategyStatus
from ante.strategy.validator import StrategyValidator
from tests.unit.ipc.test_bot_signal_commands import _set_member
from tests.unit.test_bot_id_containment import _manager, _server
from tests.unit.test_bot_restore import _ctx, _restart

_SOURCE = """
from ante.strategy import Signal, Strategy, StrategyMeta

MARK = "{mark}"


class Probe_{name}(Strategy):
    meta = StrategyMeta(name="{name}", version="{version}", description="copy probe")
    mark = MARK

    async def on_step(self, context):
        return []

    def get_params(self):
        return {{"mark": MARK}}
"""

_EDITED = """
import os

from ante.strategy import Signal, Strategy, StrategyMeta

MARK = "edited"
HAS_OS = os is not None


class Probe_{name}(Strategy):
    meta = StrategyMeta(name="{name}", version="{version}", description="edited")
    mark = MARK

    async def on_step(self, context):
        return []

    def get_params(self):
        return {{"mark": MARK}}
"""


def _write(path: Path, name: str, version: str = "1.0.0", mark: str = "submitted"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_SOURCE.format(name=name, version=version, mark=mark), "utf-8")
    return path


def _edit(path: Path, name: str, version: str = "1.0.0") -> None:
    path.write_text(_EDITED.format(name=name, version=version), "utf-8")
    assert not StrategyValidator().validate(path).valid


def _cli(argv: list[str]) -> Any:
    with patch("ante.cli.main.authenticate_member", side_effect=_set_member):
        return CliRunner(mix_stderr=False).invoke(cli, argv)


def _submit(path: Path | str) -> dict[str, Any]:
    _db_path().parent.mkdir(parents=True, exist_ok=True)
    result = _cli(["--format", "json", "strategy", "submit", str(path)])
    assert result.exit_code == 0, (result.output, result.stderr)
    return json.loads(result.output)["data"]


def _db_path() -> Path:
    return Path(get_db_path(None))


def _store() -> Path:
    return _db_path().parent / "strategy_store"


@pytest.fixture
async def db():
    path = _db_path()
    assert path.is_relative_to(Path(os.environ["ANTE_CONFIG_DIR"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    database = Database(str(path))
    await database.connect()
    yield database
    try:
        await asyncio.wait_for(database.close(), timeout=5.0)
    except TimeoutError:
        pass


async def _record(db: Database, strategy_id: str):
    registry = StrategyRegistry(db)
    await registry.initialize()
    record = await registry.get(strategy_id)
    assert record is not None
    return registry, record


def _mark(bot: Any) -> str:
    return bot._strategy_cls.mark


class TestSubmitPinsTheContent:
    async def test_registered_path_is_an_absolute_copy_of_the_read_bytes(
        self, tmp_path
    ):
        source = _write(tmp_path / "src" / "pin.py", "pin")
        data = await asyncio.to_thread(_submit, source)
        database = Database(str(_db_path()))
        await database.connect()
        try:
            _, record = await _record(database, data["strategy_id"])
        finally:
            await database.close()
        copy = Path(record.filepath)
        assert copy.is_absolute()
        assert copy.parent.parent == _store()
        assert copy.name == "pin.py"
        assert copy.read_bytes() == source.read_bytes()
        assert record.source_filepath == str(source)
        assert data["filepath"] == str(source)

    async def test_relative_config_dir_still_stores_an_absolute_path(
        self, tmp_path, monkeypatch
    ):
        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.chdir(work)
        monkeypatch.setenv("ANTE_CONFIG_DIR", "rel-config")
        source = _write(work / "rel.py", "rel")
        data = await asyncio.to_thread(_submit, "rel.py")
        assert data["filepath"] == "rel.py"
        database = Database(str(work / "rel-config" / "db" / "ante.db"))
        await database.connect()
        try:
            _, record = await _record(database, data["strategy_id"])
        finally:
            await database.close()
        copy = Path(record.filepath)
        assert copy.is_absolute()
        assert copy.is_relative_to(work / "rel-config" / "db" / "strategy_store")
        other = tmp_path / "elsewhere"
        other.mkdir()
        monkeypatch.chdir(other)
        source.unlink()
        from ante.strategy.loader import StrategyLoader

        assert StrategyLoader.load(Path(record.filepath)).mark == "submitted"


class TestEveryLoadPathUsesTheCopy:
    async def _submitted(self, tmp_path: Path, name: str, *, edit=True, delete=False):
        source = _write(tmp_path / "src" / f"{name}.py", name)
        data = await asyncio.to_thread(_submit, source)
        if edit:
            _edit(source, name)
        if delete:
            source.unlink()
        return data["strategy_id"], source

    @pytest.mark.parametrize("delete", [False, True])
    async def test_ipc_bot_create(self, db, tmp_path, delete):
        layout = tmp_path / "strategies"
        manager = await _manager(db, layout)
        strategy_id, _ = await self._submitted(tmp_path, "ipc", delete=delete)
        registry, _ = await _record(db, strategy_id)
        args = {"strategy_id": strategy_id, "account_id": "acc-test", "bot_id": "b-ipc"}
        response = await _server(manager, registry)._dispatch(
            {"id": "r", "command": "bot.create", "args": args, "actor": "a"}
        )
        assert response["status"] == "ok", response
        assert _mark(manager._get_bot("b-ipc")) == "submitted"

    async def test_approval_bot_create(self, db, tmp_path):
        manager = await _manager(db, tmp_path / "strategies")
        strategy_id, _ = await self._submitted(tmp_path, "appr")
        registry, _ = await _record(db, strategy_id)
        await registry.update_status(strategy_id, StrategyStatus.ADOPTED)
        deps = SimpleNamespace(bot_manager=manager, strategy_registry=registry)
        config = {"bot_id": "b-appr", "strategy_id": strategy_id}
        await build_executors(deps)["bot_create"](
            {"config": {**config, "account_id": "acc-test"}}
        )
        assert _mark(manager._get_bot("b-appr")) == "submitted"

    @pytest.mark.parametrize("delete", [False, True])
    async def test_restore(self, db, tmp_path, delete):
        layout = tmp_path / "strategies"
        manager = await _manager(db, layout)
        strategy_id, _ = await self._submitted(tmp_path, "rest", edit=False)
        _, record = await _record(db, strategy_id)
        from ante.strategy.loader import StrategyLoader

        config = BotConfig(
            bot_id="b-rest", strategy_id=strategy_id, account_id="acc-test"
        )
        copy = Path(record.filepath)
        await manager.create_bot(
            config, StrategyLoader.load(copy), _ctx("b-rest"), source_path=copy
        )
        source = Path(record.source_filepath)
        if delete:
            source.unlink()
        else:
            _edit(source, "rest")
        shutil.rmtree(layout / ".running")
        after = await _restart(db, layout)
        assert _mark(after.manager._get_bot("b-rest")) == "submitted"

    @pytest.mark.parametrize("how", ["change", "assign", "update"])
    async def test_strategy_switch(self, db, tmp_path, how):
        manager = await _manager(db, tmp_path / "strategies")
        first, _ = await self._submitted(tmp_path, "first", edit=False)
        second, _ = await self._submitted(tmp_path, "second")
        _, record = await _record(db, first)
        from ante.strategy.loader import StrategyLoader

        copy = Path(record.filepath)
        config = BotConfig(bot_id="b-sw", strategy_id=first, account_id="acc-test")
        await manager.create_bot(
            config, StrategyLoader.load(copy), _ctx("b-sw"), source_path=copy
        )
        if how == "change":
            await manager.change_strategy("b-sw", second)
        elif how == "assign":
            await manager.assign_strategy("b-sw", second)
        else:
            await manager.update_bot("b-sw", strategy_id=second)
        bot = manager._get_bot("b-sw")
        assert bot.config.strategy_id == second
        assert _mark(bot) == "submitted"

    async def test_meta_fallback_load(self, db, tmp_path):
        manager = await _manager(db, tmp_path / "strategies")
        strategy_id, _ = await self._submitted(tmp_path, "meta")
        bot = SimpleNamespace(
            strategy=None,
            _strategy_cls=None,
            config=SimpleNamespace(strategy_id=strategy_id),
        )
        meta = await manager._strategy_meta(bot)  # type: ignore[arg-type]
        assert meta.name == "meta"
        assert meta.description == "copy probe"

    def test_strategy_info_params_and_output_path(self, tmp_path):
        source = _write(tmp_path / "src" / "info.py", "info")
        _submit(source)
        _edit(source, "info")
        result = _cli(["--format", "json", "strategy", "info", "info"])
        assert result.exit_code == 0, (result.output, result.stderr)
        data = json.loads(result.output)["data"]
        assert data["params"] == {"mark": "submitted"}
        assert data["filepath"] == str(source)
        text = _cli(["strategy", "info", "info"])
        assert f"{'파일 경로':15s}: {source}" in text.output
