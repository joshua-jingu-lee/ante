"""관리 사본의 저장·제출의 원자성·등록부의 열·기존 등록의 이행 (#3277).

DB·사본·원본은 모두 ``tmp_path`` 또는 conftest 가 주는 임시 설정 디렉터리 안에만
생긴다. 이행은 전략 모듈을 실행하지 않으므로 로더 호출을 금지한 채 돈다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from ante.cli.main import cli
from ante.core import Database
from ante.strategy.base import StrategyMeta
from ante.strategy.loader import StrategyLoader
from ante.strategy.registry import STRATEGY_REGISTRY_SCHEMA, StrategyRegistry
from ante.strategy.store import discard_copy, store_root, write_copy
from ante.strategy.validator import StrategyValidator
from tests.unit.ipc.test_bot_signal_commands import _set_member
from tests.unit.test_bot_id_containment import _manager
from tests.unit.test_bot_restore import _ctx, _restart
from tests.unit.test_strategy_registered_copy import (
    _EDITED,
    _SOURCE,
    _cli,
    _db_path,
    _edit,
    _store,
    _submit,
    _write,
)

_NEW_COLUMN = ",\n    source_filepath      TEXT NOT NULL DEFAULT ''"
assert STRATEGY_REGISTRY_SCHEMA.count(_NEW_COLUMN) == 1
_OLD_DDL = STRATEGY_REGISTRY_SCHEMA.replace(_NEW_COLUMN, "")

_AUTHOR_DDL = """
CREATE TABLE strategies (
    strategy_id TEXT PRIMARY KEY, name TEXT NOT NULL, version TEXT NOT NULL,
    filepath TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'registered',
    registered_at TEXT NOT NULL, description TEXT DEFAULT '',
    author TEXT DEFAULT 'agent', validation_warnings TEXT DEFAULT '[]',
    rationale TEXT DEFAULT '', risks TEXT DEFAULT '[]'
);
"""

_OLD_INSERT = (
    "INSERT INTO strategies (strategy_id, name, version, filepath, status, "
    "registered_at, description, author_name, author_id, validation_warnings, "
    "rationale, risks) VALUES (?, ?, ?, ?, 'registered', "
    "'2026-01-01T00:00:00+00:00', '', 'agent', 'agent', '[]', '', '[]')"
)


@pytest.fixture
async def tdb(tmp_path):
    database = Database(str(tmp_path / "db" / "ante.db"))
    (tmp_path / "db").mkdir()
    await database.connect()
    yield database
    try:
        await asyncio.wait_for(database.close(), timeout=5.0)
    except TimeoutError:
        pass


def _dirs(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


def _no_load(*_: Any, **__: Any) -> Any:
    raise AssertionError("이행이 전략 모듈을 실행했다")


async def _legacy(db: Database, rows: list[tuple[str, str]]) -> StrategyRegistry:
    await db.execute_script(_OLD_DDL)
    for strategy_id, path in rows:
        await db.execute(_OLD_INSERT, (strategy_id, strategy_id, "1.0.0", path))
    registry = StrategyRegistry(db)
    await registry.initialize()
    return registry


async def _row(db: Database, strategy_id: str) -> dict[str, Any]:
    row = await db.fetch_one(
        "SELECT filepath, source_filepath FROM strategies WHERE strategy_id = ?",
        (strategy_id,),
    )
    assert row is not None
    return dict(row)


async def _pin(registry: StrategyRegistry, db_path: Path) -> None:
    with patch.object(StrategyLoader, "load", side_effect=_no_load):
        await registry.pin_legacy_records(db_path)


class TestStore:
    def test_write_and_discard(self, tmp_path):
        root = store_root(tmp_path / "db" / "ante.db")
        assert root == tmp_path / "db" / "strategy_store"
        copy = write_copy(root, "a.py", b"x = 1\n")
        assert copy.parent.parent == root and copy.read_bytes() == b"x = 1\n"
        other = write_copy(root, "a.py", b"y")
        assert other.parent != copy.parent
        discard_copy(copy)
        assert _dirs(root) == [other.parent.name]

    @pytest.mark.parametrize("name", ["", ".", "..", "a/b.py", "../x.py"])
    def test_rejects_path_names(self, tmp_path, name):
        with pytest.raises(ValueError):
            write_copy(tmp_path / "strategy_store", name, b"x")
        assert _dirs(tmp_path / "strategy_store") == []

    def test_discard_refuses_paths_outside_a_store(self, tmp_path):
        victim = tmp_path / "keep" / "x.py"
        victim.parent.mkdir()
        victim.write_text("keep", "utf-8")
        discard_copy(victim)
        assert victim.read_text("utf-8") == "keep"

    def test_relative_db_path_gives_an_absolute_root(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert store_root("rel/db/ante.db") == tmp_path / "rel/db/strategy_store"


def _submit_fail(path: Path | str) -> dict[str, Any]:
    _db_path().parent.mkdir(parents=True, exist_ok=True)
    result = _cli(["--format", "json", "strategy", "submit", str(path)])
    assert result.exit_code != 0, result.output
    return json.loads(result.output.splitlines()[-1])


async def _rows_in_cli_db() -> list[dict[str, Any]]:
    database = Database(str(_db_path()))
    await database.connect()
    try:
        registry = StrategyRegistry(database)
        await registry.initialize()
        rows = await database.fetch_all("SELECT * FROM strategies")
        return [dict(r) for r in rows]
    finally:
        await database.close()


class TestSubmitAtomicity:
    def test_validation_failure_leaves_no_copy(self, tmp_path):
        bad = tmp_path / "bad.py"
        bad.write_text("x = 1\n", "utf-8")
        payload = _submit_fail(bad)
        assert payload["details"]["stage"] == "validate"
        assert payload["message"] == f"Validation failed: {bad}"
        assert _dirs(_store()) == []

    def test_unreadable_original_is_the_same_validation_failure(self, tmp_path):
        folder = tmp_path / "folder.py"
        folder.mkdir()
        payload = _submit_fail(folder)
        assert payload["details"]["stage"] == "validate"
        assert payload["details"]["errors"] == ["전략 파일에 접근할 수 없습니다."]
        assert payload["message"] == f"Validation failed: {folder}"
        assert not _store().exists()

    def test_load_failure_message_names_the_original(self, tmp_path):
        source = _write(tmp_path / "load.py", "load")
        text = source.read_text("utf-8")
        source.write_text("import missing_module_3277\n" + text, "utf-8")
        payload = _submit_fail(source)
        assert payload["details"]["stage"] == "load"
        assert payload["message"].startswith(
            f"Load test failed: Failed to execute module {source}: "
        )
        assert "strategy_store" not in payload["message"]
        assert _dirs(_store()) == []

    def test_meta_failure_leaves_no_copy(self, tmp_path):
        source = _write(tmp_path / "meta.py", "meta")
        fake = type("Fake", (), {"meta": {"name": "x"}})
        with patch.object(StrategyLoader, "load", return_value=fake):
            payload = _submit_fail(source)
        assert payload["details"]["stage"] == "meta_validation"
        assert _dirs(_store()) == []

    async def test_duplicate_id_keeps_only_the_first_copy(self, tmp_path):
        source = _write(tmp_path / "dup.py", "dup")
        await asyncio.to_thread(_submit, source)
        first = _dirs(_store())
        payload = await asyncio.to_thread(_submit_fail, source)
        assert payload["details"]["stage"] == "register"
        assert _dirs(_store()) == first
        rows = await _rows_in_cli_db()
        assert [Path(r["filepath"]).parent.name for r in rows] == first

    def test_db_error_leaves_no_copy(self, tmp_path):
        source = _write(tmp_path / "dberr.py", "dberr")
        with patch.object(StrategyRegistry, "register", side_effect=RuntimeError("x")):
            _submit_fail(source)
        assert _dirs(_store()) == []

    def test_interrupt_before_register_leaves_no_copy(self, tmp_path):
        source = _write(tmp_path / "intr.py", "intr")
        with patch.object(
            StrategyValidator, "validate", side_effect=KeyboardInterrupt()
        ):
            _db_path().parent.mkdir(parents=True, exist_ok=True)
            result = _cli(["--format", "json", "strategy", "submit", str(source)])
        assert result.exit_code != 0
        assert _dirs(_store()) == []

    def test_interrupt_while_writing_the_row_keeps_the_copy(self, tmp_path):
        source = _write(tmp_path / "keep.py", "keep")
        _db_path().parent.mkdir(parents=True, exist_ok=True)
        argv = ["strategy", "submit", str(source)]
        with (
            patch.object(StrategyRegistry, "register", side_effect=KeyboardInterrupt()),
            patch("ante.cli.main.authenticate_member", side_effect=_set_member),
        ):
            result = CliRunner(mix_stderr=False).invoke(
                cli, argv, standalone_mode=False
            )
        assert isinstance(result.exception, click.exceptions.Abort)
        assert isinstance(result.exception.__cause__, KeyboardInterrupt)
        copies = _dirs(_store())
        assert len(copies) == 1
        assert (_store() / copies[0] / "keep.py").read_bytes() == source.read_bytes()

    async def test_validator_and_loader_see_the_registered_bytes(self, tmp_path):
        source = _write(tmp_path / "once.py", "once")
        submitted = source.read_bytes()
        seen: list[Path] = []
        real_validate = StrategyValidator.validate
        real_load = StrategyLoader.load

        def validate(self: StrategyValidator, path: Path) -> Any:
            seen.append(path)
            source.write_text(_EDITED.format(name="once", version="1.0.0"), "utf-8")
            return real_validate(self, path)

        def load(path: Path) -> Any:
            seen.append(path)
            return real_load(path)

        with (
            patch.object(StrategyValidator, "validate", validate),
            patch.object(StrategyLoader, "load", staticmethod(load)),
        ):
            data = await asyncio.to_thread(_submit, source)
        rows = await _rows_in_cli_db()
        assert data["filepath"] == str(source)
        assert [r["filepath"] for r in rows] == [str(seen[0])] * 1
        assert seen == [seen[0], seen[0]]
        assert seen[0].read_bytes() == submitted
        assert StrategyLoader.load(seen[0]).mark == "submitted"

    async def test_path_characters_in_the_name_stay_inside_the_store(self, tmp_path):
        source = tmp_path / "evil.py"
        source.write_text(
            _SOURCE.format(name="evil", version="1.0.0", mark="submitted").replace(
                'name="evil"', 'name="../../evil"'
            ),
            "utf-8",
        )
        before = sorted(p for p in _db_path().parent.parent.rglob("*"))
        data = await asyncio.to_thread(_submit, source)
        assert data["strategy_id"] == "../../evil_v1.0.0"
        rows = await _rows_in_cli_db()
        copy = Path(rows[0]["filepath"])
        assert copy.parent.parent == _store()
        assert copy.name == "evil.py"
        after = sorted(p for p in _db_path().parent.parent.rglob("*"))
        new = [p for p in after if p not in before]
        assert all(p.is_relative_to(_db_path().parent) for p in new), new


class TestColumn:
    async def test_old_db_gets_the_column_and_old_inserts_still_work(self, tdb):
        registry = await _legacy(tdb, [("a", "/x/a.py")])
        record = await registry.get("a")
        assert record is not None and record.source_filepath == ""
        await tdb.execute(_OLD_INSERT, ("b", "b", "1.0.0", "/x/b.py"))
        assert (await _row(tdb, "b"))["source_filepath"] == ""

    async def test_author_split_db_gets_the_column(self, tdb):
        await tdb.execute_script(_AUTHOR_DDL)
        registry = StrategyRegistry(tdb)
        await registry.initialize()
        names = [
            r["name"] for r in await tdb.fetch_all("PRAGMA table_info(strategies)")
        ]
        assert "author_name" in names and "source_filepath" in names

    async def test_concurrent_initialize_swallows_the_duplicate_column(self, tdb):
        await tdb.execute_script(_OLD_DDL)
        await asyncio.gather(
            StrategyRegistry(tdb).initialize(), StrategyRegistry(tdb).initialize()
        )
        names = [
            r["name"] for r in await tdb.fetch_all("PRAGMA table_info(strategies)")
        ]
        assert names.count("source_filepath") == 1

    async def test_initialize_does_not_pin(self, tdb, tmp_path):
        source = _write(tmp_path / "src" / "p.py", "p")
        await _legacy(tdb, [("p", str(source))])
        assert (await _row(tdb, "p")) == {
            "filepath": str(source),
            "source_filepath": "",
        }


class TestPinLegacyRecords:
    async def test_pins_the_current_content(self, tdb, tmp_path):
        source = _write(tmp_path / "src" / "p.py", "p")
        registry = await _legacy(tdb, [("p", str(source))])
        await _pin(registry, tmp_path / "db" / "ante.db")
        row = await _row(tdb, "p")
        copy = Path(row["filepath"])
        assert row["source_filepath"] == str(source)
        assert copy.is_absolute()
        assert copy.parent.parent == tmp_path / "db" / "strategy_store"
        assert copy.read_bytes() == source.read_bytes()
        _edit(source, "p")
        assert StrategyLoader.load(copy).mark == "submitted"

    async def test_missing_original_is_left_and_retried(self, tdb, tmp_path, caplog):
        source = tmp_path / "src" / "gone.py"
        registry = await _legacy(tdb, [("gone", str(source))])
        with caplog.at_level(logging.WARNING, logger="ante.strategy.registry"):
            await _pin(registry, tmp_path / "db" / "ante.db")
        assert await _row(tdb, "gone") == {
            "filepath": str(source),
            "source_filepath": "",
        }
        assert any("gone" in r.getMessage() for r in caplog.records)
        assert _dirs(tmp_path / "db" / "strategy_store") == []
        _write(source, "gone")
        await _pin(registry, tmp_path / "db" / "ante.db")
        assert (await _row(tdb, "gone"))["source_filepath"] == str(source)

    async def test_invalid_content_is_pinned_and_warned(self, tdb, tmp_path, caplog):
        source = _write(tmp_path / "src" / "bad.py", "bad")
        _edit(source, "bad")
        registry = await _legacy(tdb, [("bad_v1", str(source))])
        with caplog.at_level(logging.WARNING, logger="ante.strategy.registry"):
            await _pin(registry, tmp_path / "db" / "ante.db")
        row = await _row(tdb, "bad_v1")
        assert row["source_filepath"] == str(source)
        assert Path(row["filepath"]).read_bytes() == source.read_bytes()
        warned = [r.getMessage() for r in caplog.records if "bad_v1" in r.getMessage()]
        assert warned and all(str(tmp_path) not in m for m in warned)

    async def test_module_is_not_executed(self, tdb, tmp_path):
        source = tmp_path / "src" / "boom.py"
        source.parent.mkdir()
        source.write_text("raise SystemExit('executed')\n", "utf-8")
        registry = await _legacy(tdb, [("boom", str(source))])
        await _pin(registry, tmp_path / "db" / "ante.db")
        assert (await _row(tdb, "boom"))["source_filepath"] == str(source)

    async def test_relative_path_reads_from_the_working_dir(
        self, tdb, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        _write(tmp_path / "rel" / "r.py", "r")
        registry = await _legacy(tdb, [("r", "rel/r.py")])
        await _pin(registry, Path("db/ante.db"))
        row = await _row(tdb, "r")
        assert row["source_filepath"] == "rel/r.py"
        assert Path(row["filepath"]).is_absolute()
        assert Path(row["filepath"]).parent.parent == tmp_path / "db/strategy_store"

    async def test_shared_original_pins_every_row(self, tdb, tmp_path, caplog):
        source = _write(tmp_path / "src" / "s.py", "s")
        registry = await _legacy(tdb, [("s_v1", str(source)), ("s_v2", str(source))])
        with caplog.at_level(logging.WARNING, logger="ante.strategy.registry"):
            await _pin(registry, tmp_path / "db" / "ante.db")
        rows = [await _row(tdb, i) for i in ("s_v1", "s_v2")]
        assert all(r["source_filepath"] == str(source) for r in rows)
        assert rows[0]["filepath"] != rows[1]["filepath"]
        assert any(
            "s_v1" in r.getMessage() and "s_v2" in r.getMessage()
            for r in caplog.records
        )

    async def test_second_run_changes_nothing(self, tdb, tmp_path):
        source = _write(tmp_path / "src" / "t.py", "t")
        registry = await _legacy(tdb, [("t", str(source))])
        await _pin(registry, tmp_path / "db" / "ante.db")
        first = (await _row(tdb, "t"), _dirs(tmp_path / "db" / "strategy_store"))
        await _pin(registry, tmp_path / "db" / "ante.db")
        assert (
            await _row(tdb, "t"),
            _dirs(tmp_path / "db" / "strategy_store"),
        ) == first

    @pytest.mark.parametrize("fail", ["none", "raise"])
    async def test_update_without_a_row_discards_the_copy(self, tdb, tmp_path, fail):
        source = _write(tmp_path / "src" / "u.py", "u")
        other = _write(tmp_path / "src" / "v.py", "v")
        registry = await _legacy(tdb, [("u", str(source)), ("v", str(other))])
        real = tdb.execute_fetch_one

        async def update(sql: str, params: tuple = ()) -> Any:
            if params and params[-1] == "u":
                if fail == "raise":
                    raise RuntimeError("db")
                return None
            return await real(sql, params)

        with patch.object(tdb, "execute_fetch_one", side_effect=update):
            await _pin(registry, tmp_path / "db" / "ante.db")
        assert await _row(tdb, "u") == {"filepath": str(source), "source_filepath": ""}
        assert (await _row(tdb, "v"))["source_filepath"] == str(other)
        assert _dirs(tmp_path / "db" / "strategy_store") == [
            Path((await _row(tdb, "v"))["filepath"]).parent.name
        ]

    async def test_query_failure_does_not_raise(self, tdb, tmp_path):
        registry = StrategyRegistry(tdb)
        with patch.object(tdb, "fetch_all", side_effect=RuntimeError("db")):
            await registry.pin_legacy_records(tmp_path / "db" / "ante.db")

    async def test_restore_after_pin_loads_the_pinned_content(self, tdb, tmp_path):
        layout = tmp_path / "strategies"
        manager = await _manager(tdb, layout)
        source = _write(tmp_path / "src" / "w.py", "w")
        registry = StrategyRegistry(tdb)
        await registry.initialize()
        record = await registry.register(
            source, StrategyMeta(name="w", version="1.0.0", description="d")
        )
        await manager.create_bot(
            _config("b-w", record.strategy_id),
            StrategyLoader.load(source),
            _ctx("b-w"),
            source_path=source,
        )
        await registry.pin_legacy_records(tmp_path / "db" / "ante.db")
        _edit(source, "w")
        shutil.rmtree(layout / ".running")
        after = await _restart(tdb, layout)
        assert after.manager._get_bot("b-w")._strategy_cls.mark == "submitted"


def _config(bot_id: str, strategy_id: str) -> Any:
    from ante.bot import BotConfig

    return BotConfig(bot_id=bot_id, strategy_id=strategy_id, account_id="acc-test")


class _StopError(Exception):
    pass


async def test_init_trading_pins_after_initialize(tmp_path, monkeypatch):
    from ante import main as main_module
    from ante.config import Config

    calls: list[Any] = []

    class _Registry:
        def __init__(self, db: Any) -> None:
            calls.append("new")

        async def initialize(self) -> None:
            calls.append("initialize")

        async def pin_legacy_records(self, db_path: Any) -> None:
            calls.append(("pin", Path(db_path)))

    def _stop(*_: Any, **__: Any) -> Any:
        raise _StopError

    monkeypatch.setattr("ante.strategy.StrategyRegistry", _Registry)
    monkeypatch.setattr("ante.trade.PositionHistory", _stop)
    config = Config.load(config_dir=tmp_path)
    services = main_module.Services(db=object(), eventbus=object(), config=config)
    with pytest.raises(_StopError):
        await main_module._init_trading(services)  # type: ignore[arg-type]
    expected = config.resolve_path("db.path", "db/ante.db")
    assert calls == ["new", "initialize", ("pin", expected)]
