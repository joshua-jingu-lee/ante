"""#2628 서버·CLI의 데이터·전략·로그 디렉터리가 config_dir 기준인지 잠근다.

스펙: ``docs/specs/config/03-design-decisions.md`` §Ante instance/path contract.
"""

from __future__ import annotations

import ast
import contextlib
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import click
import pytest

import ante
import ante.core.log as core_log_mod
import ante.main as main_module
from ante.config import Config

_SRC = Path(ante.__file__).resolve().parent
_CONFIG_PY = _SRC / "config" / "config.py"


@pytest.fixture
def dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """서로 다른 config_dir 과 작업 디렉터리를 만들고 작업 디렉터리로 옮긴다."""
    cfg = tmp_path / "cfg"
    cwd = tmp_path / "cwd"
    cfg.mkdir()
    cwd.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(cfg))
    monkeypatch.chdir(cwd)
    return cfg, cwd


@pytest.fixture
def _restore_root_logger() -> Any:
    root = logging.getLogger()
    saved_level = root.level
    saved = list(root.handlers)
    yield
    for h in list(root.handlers):
        root.removeHandler(h)
        with contextlib.suppress(Exception):
            h.close()
    for h in saved:
        root.addHandler(h)
    root.setLevel(saved_level)


# ── 접근자 ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("same_cwd", [False, True])
def test_accessors_resolve_under_config_dir(
    dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, same_cwd: bool
) -> None:
    cfg, _ = dirs
    if same_cwd:
        monkeypatch.chdir(cfg)
    config = Config.load(config_dir=cfg)

    assert config.data_root() == cfg / "data"
    assert config.strategy_dir() == cfg / "strategies"
    assert config.log_dir() == cfg / "logs"


def test_accessors_respect_relative_settings(dirs: tuple[Path, Path]) -> None:
    cfg, _ = dirs
    (cfg / "system.toml").write_text(
        '[data]\npath = "d/x"\n[strategy]\ndir = "s/y"\n[logging]\ndirectory = "l/z"\n'
    )
    config = Config.load(config_dir=cfg)

    assert config.data_root() == cfg / "d" / "x"
    assert config.strategy_dir() == cfg / "s" / "y"
    assert config.log_dir() == cfg / "l" / "z"


def test_accessors_keep_absolute_settings(
    dirs: tuple[Path, Path], tmp_path: Path
) -> None:
    cfg, _ = dirs
    elsewhere = tmp_path / "abs"
    (cfg / "system.toml").write_text(
        f'[data]\npath = "{elsewhere / "data"}"\n'
        f'[strategy]\ndir = "{elsewhere / "strategies"}"\n'
        f'[logging]\ndirectory = "{elsewhere / "logs"}"\n'
    )
    config = Config.load(config_dir=cfg)

    assert config.data_root() == elsewhere / "data"
    assert config.strategy_dir() == elsewhere / "strategies"
    assert config.log_dir() == elsewhere / "logs"


# ── CLI 자리 ─────────────────────────────────────────────────────────────


def test_update_data_path_matches_cli_data_root(dirs: tuple[Path, Path]) -> None:
    from ante.cli._data_path import resolve_data_path
    from ante.cli.main import cli, get_data_path

    cfg, _ = dirs
    ctx = click.Context(cli, obj={"config_dir": cfg})

    assert get_data_path(ctx) == str((cfg / "data").resolve())
    assert get_data_path(ctx) == resolve_data_path(ctx, None)


async def test_bot_remove_cold_path_uses_config_dir_strategies(
    dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import ante.bot.cold_path as cold_path_mod
    import ante.cli.commands.bot as bot_cmd
    from ante.cli.main import cli

    cfg, _ = dirs
    seen: list[Path] = []

    @contextlib.asynccontextmanager
    async def fake_open_cli_db(ctx: object) -> AsyncIterator[None]:
        yield None

    async def fake_remove(db: object, bot_id: str, *, strategies_dir: Path) -> dict:
        seen.append(strategies_dir)
        return {}

    monkeypatch.setattr(bot_cmd, "open_cli_db", fake_open_cli_db)
    monkeypatch.setattr(cold_path_mod, "cold_path_remove_bot", fake_remove)

    await bot_cmd._run_bot_remove_cold_path(
        "b1", ctx=click.Context(cli, obj={"config_dir": cfg})
    )

    assert seen == [cfg / "strategies"]


# ── 로그 설정 ────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("_restore_root_logger")
@pytest.mark.parametrize("absolute", [False, True])
def test_jsonl_log_dir_follows_logging_directory(
    dirs: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    absolute: bool,
) -> None:
    from ante.core.log import DateNamedTimedRotatingFileHandler, setup_logging

    cfg, cwd = dirs
    expected = cfg / "logs"
    if absolute:
        expected = tmp_path / "abs-logs"
        (cfg / "system.toml").write_text(f'[logging]\ndirectory = "{expected}"\n')
    monkeypatch.setenv("ANTE_LOG_JSONL", "1")

    setup_logging(Config.load(config_dir=cfg))

    handlers = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h, DateNamedTimedRotatingFileHandler)
    ]
    assert len(handlers) == 1
    assert Path(handlers[0].baseFilename).parent == expected
    assert not (cwd / "logs").exists()


# ── 서버 자리 ────────────────────────────────────────────────────────────


async def test_server_init_core_and_feed_use_config_dir_data_root(
    dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, cwd = dirs
    monkeypatch.setattr(core_log_mod, "setup_logging", lambda config: None)
    s = main_module.Services(config=Config.load(config_dir=cfg))
    try:
        await main_module._init_core(s)
        assert s.parquet_store is not None
        assert s.parquet_store.base_path == cfg / "data"

        await main_module._init_feed(s)
        assert s.backtest_service is not None
        assert Path(s.backtest_service._data_path) == cfg / "data"
        assert (cfg / "data").is_dir()
        assert not (cwd / "data").exists()
    finally:
        if s.db is not None:
            await s.db.close()


class _StopError(Exception):
    pass


async def test_server_init_trading_uses_config_dir_strategies(
    dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import ante.strategy.snapshot as snapshot_mod

    cfg, _ = dirs
    seen: list[Path] = []

    def fake_snapshot(strategies_dir: Path) -> None:
        seen.append(strategies_dir)
        raise _StopError

    monkeypatch.setattr(core_log_mod, "setup_logging", lambda config: None)
    monkeypatch.setattr(snapshot_mod, "StrategySnapshot", fake_snapshot)
    s = main_module.Services(config=Config.load(config_dir=cfg))
    try:
        await main_module._init_core(s)
        await main_module._init_services(s)
        await main_module._init_account(s)
        with pytest.raises(_StopError):
            await main_module._init_trading(s)
    finally:
        if s.db is not None:
            await s.db.close()

    assert seen == [cfg / "strategies"]


async def test_server_startup_migration_uses_config_dir_data_root(
    dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import ante.db.migrations as migrations_mod
    import ante.update.checker as checker_mod

    cfg, _ = dirs
    seen: list[Path] = []

    class _Db:
        async def close(self) -> None:
            return None

    async def fake_init_core(s: main_module.Services) -> None:
        s.db = _Db()  # type: ignore[assignment]

    async def fake_check() -> None:
        return None

    async def fake_run_migrations(db: object, data_path: Path) -> list[str]:
        seen.append(data_path)
        raise _StopError

    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", cfg / "legacy.pid")
    monkeypatch.setattr(main_module, "_init_core", fake_init_core)
    monkeypatch.setattr(checker_mod, "check_update_on_startup", fake_check)
    monkeypatch.setattr(migrations_mod, "run_migrations", fake_run_migrations)

    with pytest.raises(_StopError):
        await main_module.main()

    assert seen == [cfg / "data"]


# ── 기동 경고 ────────────────────────────────────────────────────────────

_WARN = "데이터 루트가 설정 디렉터리 기준으로 바뀌었다"


def _fill(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "item").write_text("x")


async def _run_core_warning(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> list[str]:
    monkeypatch.setattr(core_log_mod, "setup_logging", lambda config: None)
    s = main_module.Services(config=Config.load(config_dir=cfg))
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ante.main"):
        try:
            await main_module._init_core(s)
        finally:
            if s.db is not None:
                await s.db.close()
    return [r.getMessage() for r in caplog.records if _WARN in r.getMessage()]


async def test_startup_warns_when_old_cwd_data_exists_and_new_is_missing(
    dirs: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg, cwd = dirs
    _fill(cwd / "data")

    messages = await _run_core_warning(cfg, monkeypatch, caplog)

    assert len(messages) == 1
    assert str((cfg / "data").resolve()) in messages[0]
    assert str((cwd / "data").resolve()) in messages[0]
    assert "[data] path" in messages[0]


async def test_startup_warns_when_new_data_root_is_empty_dir(
    dirs: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg, cwd = dirs
    _fill(cwd / "data")
    (cfg / "data").mkdir()

    assert len(await _run_core_warning(cfg, monkeypatch, caplog)) == 1


@pytest.mark.parametrize(
    "case",
    [
        "absolute_setting",
        "same_path",
        "old_missing",
        "old_empty",
        "old_is_file",
        "new_has_entries",
        "new_is_file",
    ],
)
async def test_startup_does_not_warn(
    dirs: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    case: str,
) -> None:
    cfg, cwd = dirs
    if case != "old_missing" and case not in ("old_empty", "old_is_file"):
        _fill(cwd / "data")
    if case == "old_empty":
        (cwd / "data").mkdir()
    if case == "old_is_file":
        (cwd / "data").write_text("x")
    if case == "absolute_setting":
        (cfg / "system.toml").write_text(f'[data]\npath = "{tmp_path / "abs-data"}"\n')
    if case == "same_path":
        _fill(cfg / "data")
        monkeypatch.chdir(cfg)
    if case == "new_has_entries":
        _fill(cfg / "data")
    if case == "new_is_file":
        (cfg / "data").write_text("x")

    if case == "new_is_file":
        assert Config.load(config_dir=cfg).legacy_data_root() is None
        return
    assert await _run_core_warning(cfg, monkeypatch, caplog) == []


def test_legacy_check_swallows_unreadable_old_dir(
    dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, cwd = dirs
    _fill(cwd / "data")
    original = Path.iterdir

    def broken_iterdir(self: Path) -> Any:
        if self == (cwd / "data").resolve():
            raise PermissionError("simulated")
        return original(self)

    monkeypatch.setattr(Path, "iterdir", broken_iterdir)

    assert Config.load(config_dir=cfg).legacy_data_root() is None


def test_legacy_check_returns_both_paths(dirs: tuple[Path, Path]) -> None:
    cfg, cwd = dirs
    _fill(cwd / "data")

    assert Config.load(config_dir=cfg).legacy_data_root() == (
        (cfg / "data").resolve(),
        (cwd / "data").resolve(),
    )


# ── AST 불변식: 경로 키는 접근자로만 읽는다 ─────────────────────────────


def _key_calls() -> list[tuple[Path, str, str]]:
    found: list[tuple[Path, str, str]] = []
    for path in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("get", "resolve_path")
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                continue
            found.append((path, node.func.attr, node.args[0].value))
    return found


def test_path_keys_are_read_only_through_config() -> None:
    from ante.config.config import _PATH_KEYS

    calls = _key_calls()
    assert len(calls) > 100
    assert {"db.path", "data.path", "strategy.dir", "logging.directory"} <= _PATH_KEYS

    outside_get = [
        (str(p.relative_to(_SRC)), key)
        for p, attr, key in calls
        if attr == "get" and key in _PATH_KEYS and p != _CONFIG_PY
    ]
    assert outside_get == []

    unknown_resolve = sorted(
        {key for _, attr, key in calls if attr == "resolve_path"} - _PATH_KEYS
    )
    assert unknown_resolve == []

    read = {key for _, _, key in calls if key in _PATH_KEYS}
    assert read == _PATH_KEYS


def test_log_setup_has_no_relative_logs_literal() -> None:
    tree = ast.parse((_SRC / "core" / "log" / "setup.py").read_text(encoding="utf-8"))
    literals = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert "logs" not in literals
    assert any(
        isinstance(node, ast.Attribute) and node.attr == "log_dir"
        for node in ast.walk(tree)
    )
