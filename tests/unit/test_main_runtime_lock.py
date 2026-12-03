"""Refs #3171 — 서버 프로세스의 실행 잠금과 자기 것만 지우는 종료 정리."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ante.config import Config, ConfigError

_REFUSAL = "시스템이 이미 실행 중입니다"


def _lock_path(config: Config) -> Path:
    pid_path = config.runtime_pid_path()
    return pid_path.with_name(pid_path.name + ".lock")


@pytest.fixture
def foreign_lock() -> Iterator[Any]:
    """다른 열린 파일 기술로 잠금을 쥐는 도우미."""
    fds: list[int] = []

    def _hold(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        fds.append(fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    yield _hold
    for fd in fds:
        os.close(fd)


def _snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None)
        for p in sorted(root.rglob("*"))
    }


def test_acquire_lock_creates_missing_run_dir_and_refuses_second(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """PID 디렉터리가 없어도 잠금을 잡고, 쥔 동안의 둘째 시도는 종료 코드 1이다."""
    import ante.main as main_module

    config = Config.load(config_dir=tmp_path)
    assert not config.runtime_pid_path().parent.exists()

    fd = main_module._acquire_runtime_lock(config)
    try:
        assert _lock_path(config).is_file()
        with caplog.at_level(logging.ERROR, logger="ante.main"):
            with pytest.raises(SystemExit) as excinfo:
                main_module._acquire_runtime_lock(config)
        assert excinfo.value.code == 1
        assert _REFUSAL in caplog.text
    finally:
        main_module._release_runtime_lock(fd)

    fd2 = main_module._acquire_runtime_lock(config)
    main_module._release_runtime_lock(fd2)
    assert _lock_path(config).is_file()


def test_acquire_lock_refuses_symlink_to_file_and_keeps_target(tmp_path: Path) -> None:
    """내용 있는 파일로의 링크이면 OSError로 실패하고 대상을 그대로 둔다."""
    import ante.main as main_module

    config = Config.load(config_dir=tmp_path)
    lock_path = _lock_path(config)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"keep me\n")
    lock_path.symlink_to(victim)

    with pytest.raises(OSError) as excinfo:
        main_module._acquire_runtime_lock(config)

    assert not isinstance(excinfo.value, SystemExit)
    assert victim.read_bytes() == b"keep me\n"
    assert lock_path.is_symlink()


def test_acquire_lock_refuses_dangling_symlink_without_creating_target(
    tmp_path: Path,
) -> None:
    """없는 대상으로의 링크이면 OSError로 실패하고 대상을 만들지 않는다."""
    import ante.main as main_module

    config = Config.load(config_dir=tmp_path)
    lock_path = _lock_path(config)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "missing-target"
    lock_path.symlink_to(target)

    with pytest.raises(OSError) as excinfo:
        main_module._acquire_runtime_lock(config)

    assert not isinstance(excinfo.value, SystemExit)
    assert not os.path.lexists(target)
    assert lock_path.is_symlink()


def test_acquire_lock_follows_symlinked_run_dir(tmp_path: Path) -> None:
    """잠금 파일의 상위 디렉터리가 링크이면 지금처럼 따라가 잠금을 잡는다."""
    import ante.main as main_module

    config = Config.load(config_dir=tmp_path)
    run_dir = _lock_path(config).parent
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    real_dir = tmp_path / "real-run"
    real_dir.mkdir()
    run_dir.symlink_to(real_dir, target_is_directory=True)

    fd = main_module._acquire_runtime_lock(config)
    try:
        assert (real_dir / _lock_path(config).name).is_file()
    finally:
        main_module._release_runtime_lock(fd)


def _patch_boot_to_fail(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> None:
    import ante.main as main_module

    async def recording_init_core(s: Any) -> None:
        calls.append("init_core")
        raise RuntimeError("init_core must not run")

    monkeypatch.setattr(main_module, "_init_core", recording_init_core)


@pytest.mark.asyncio
async def test_main_refused_by_held_lock_touches_nothing_on_fresh_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, foreign_lock: Any
) -> None:
    """잠금을 남이 쥐면 main()은 종료 코드 1이고 잠금 파일 말고 아무것도 없다."""
    import ante.main as main_module

    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", tmp_path / "legacy.pid")
    config = Config.load(config_dir=tmp_path)
    foreign_lock(_lock_path(config))
    calls: list[str] = []
    _patch_boot_to_fail(monkeypatch, calls)

    with pytest.raises(SystemExit) as excinfo:
        await main_module.main()

    assert excinfo.value.code == 1
    assert calls == []
    run_dir = config.runtime_pid_path().parent
    assert sorted(p.name for p in run_dir.iterdir()) == ["ante.pid.lock"]


@pytest.mark.asyncio
async def test_main_refused_by_held_lock_keeps_existing_files_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, foreign_lock: Any
) -> None:
    """거부된 둘째는 미리 있던 PID 파일·시작 표식·소켓 파일을 바이트 그대로 둔다."""
    import ante.main as main_module

    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path))
    legacy = tmp_path / "legacy.pid"
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", legacy)
    config = Config.load(config_dir=tmp_path)
    config.runtime_pid_path().parent.mkdir(parents=True)
    config.runtime_pid_path().write_text("424242")
    main_module._starting_marker_path(config).write_text("424242")
    config.runtime_socket_path().write_bytes(b"socket-placeholder")
    legacy.write_text("424242")
    foreign_lock(_lock_path(config))
    before = _snapshot(tmp_path)
    calls: list[str] = []
    _patch_boot_to_fail(monkeypatch, calls)

    with pytest.raises(SystemExit) as excinfo:
        await main_module.main()

    assert excinfo.value.code == 1
    assert calls == []
    assert _snapshot(tmp_path) == before


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """Unix 소켓 경로 길이 제한(104바이트)을 피하는 짧은 임시 디렉터리."""
    path = Path(tempfile.mkdtemp(prefix="lk", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _config_with_socket(config_dir: Path, socket_path: Path) -> Config:
    config_dir.mkdir(exist_ok=True)
    (config_dir / "system.toml").write_text(
        f'[runtime]\nsocket_path = "{socket_path}"\n'
    )
    return Config.load(config_dir=config_dir)


async def _noop_handler(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    writer.close()


@pytest.mark.asyncio
async def test_main_refuses_when_socket_has_live_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short_dir: Path
) -> None:
    """잠금이 비어도 소켓에 듣는 서버가 있으면 아무것도 지우지 않고 종료 코드 1이다."""
    import ante.main as main_module

    config_dir = tmp_path / "config"
    socket_path = short_dir / "a.sock"
    config = _config_with_socket(config_dir, socket_path)
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", tmp_path / "legacy.pid")
    config.runtime_pid_path().parent.mkdir(parents=True)
    config.runtime_pid_path().write_text("424242")
    main_module._starting_marker_path(config).write_text("424242")
    calls: list[str] = []
    _patch_boot_to_fail(monkeypatch, calls)
    other = await asyncio.start_unix_server(_noop_handler, path=str(socket_path))
    try:
        socket_id = os.stat(socket_path).st_ino
        before = _snapshot(config_dir)

        with pytest.raises(SystemExit) as excinfo:
            await main_module.main()

        assert excinfo.value.code == 1
        assert calls == []
        after = _snapshot(config_dir)
        after.pop("run/ante.pid.lock")
        assert after == before
        assert os.stat(socket_path).st_ino == socket_id
    finally:
        other.close()
        await other.wait_closed()
    fd = main_module._acquire_runtime_lock(config)
    main_module._release_runtime_lock(fd)


@pytest.mark.asyncio
@pytest.mark.parametrize("leftover", ["stale_socket", "none", "path_too_long"])
async def test_main_passes_front_probe_without_live_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short_dir: Path, leftover: str
) -> None:
    """낡은 소켓·소켓 없음·판정 불가 경로면 앞쪽 확인을 지나 시작 표식까지 간다."""
    import ante.main as main_module

    config_dir = tmp_path / "config"
    if leftover == "path_too_long":
        socket_path = short_dir / ("s" * 200 + ".sock")
    else:
        socket_path = short_dir / "a.sock"
    config = _config_with_socket(config_dir, socket_path)
    if leftover == "stale_socket":
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(socket_path))
        sock.close()
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", tmp_path / "legacy.pid")
    calls: list[str] = []

    def recording_marker(cfg: Config) -> None:
        calls.append("write_marker")
        raise RuntimeError("stop after marker")

    monkeypatch.setattr(main_module, "_write_starting_marker", recording_marker)

    with pytest.raises(RuntimeError, match="stop after marker"):
        await main_module.main()

    assert calls == ["write_marker"]
    assert (socket_path.exists()) is (leftover == "stale_socket")
    fd = main_module._acquire_runtime_lock(config)
    main_module._release_runtime_lock(fd)


@pytest.mark.asyncio
async def test_lock_released_even_if_exit_cleanup_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """종료 정리의 DB 닫기가 취소돼도 실행 잠금은 풀린다."""
    import ante.main as main_module

    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", tmp_path / "legacy.pid")
    calls: list[str] = []
    _patch_boot_to_fail(monkeypatch, calls)

    async def cancelled_close(s: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(main_module, "_close_db_on_exit", cancelled_close)

    with pytest.raises(asyncio.CancelledError):
        await main_module.main()

    assert calls == ["init_core"]
    config = Config.load(config_dir=tmp_path)
    fd = main_module._acquire_runtime_lock(config)
    main_module._release_runtime_lock(fd)


@pytest.mark.parametrize("failing", ["open", "flock"])
def test_acquire_lock_raises_other_os_errors_and_closes_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """열거나 잠그지 못하는 그 밖의 OSError는 그대로 올라가고 fd는 닫힌다."""
    import ante.main as main_module

    config = Config.load(config_dir=tmp_path)
    opened: list[int] = []
    closed: list[int] = []
    real_open, real_close = os.open, os.close

    def spy_open(*args: Any, **kwargs: Any) -> int:
        if failing == "open":
            raise PermissionError(errno.EACCES, "권한 거부")
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def spy_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def failing_flock(fd: int, op: int) -> None:
        raise OSError(errno.ENOLCK, "잠금 없음")

    monkeypatch.setattr(main_module.os, "open", spy_open)
    monkeypatch.setattr(main_module.os, "close", spy_close)
    monkeypatch.setattr(main_module.fcntl, "flock", failing_flock)

    with pytest.raises(OSError) as excinfo:
        main_module._acquire_runtime_lock(config)

    assert not isinstance(excinfo.value, SystemExit)
    if failing == "open":
        assert excinfo.value.errno == errno.EACCES
        assert opened == []
    else:
        assert excinfo.value.errno == errno.ENOLCK
        assert opened and closed == opened


@pytest.mark.asyncio
async def test_main_takes_lock_and_probe_before_starting_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """실행 잠금과 앞쪽 접속 확인은 시작 표식을 쓰기 전에 일어난다."""
    import ante.main as main_module

    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", tmp_path / "legacy.pid")
    calls: list[str] = []
    real_acquire = main_module._acquire_runtime_lock
    real_probe = main_module._refuse_if_socket_answers

    def tracked_acquire(cfg: Config) -> int:
        calls.append("lock")
        return real_acquire(cfg)

    async def tracked_probe(cfg: Config) -> None:
        calls.append("probe")
        await real_probe(cfg)

    def tracked_marker(cfg: Config) -> None:
        calls.append("write_marker")
        raise RuntimeError("stop after marker")

    monkeypatch.setattr(main_module, "_acquire_runtime_lock", tracked_acquire)
    monkeypatch.setattr(main_module, "_refuse_if_socket_answers", tracked_probe)
    monkeypatch.setattr(main_module, "_write_starting_marker", tracked_marker)

    with pytest.raises(RuntimeError, match="stop after marker"):
        await main_module.main()

    assert calls == ["lock", "probe", "write_marker"]


def _track_boot_writes(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> None:
    import ante.main as main_module

    real_acquire = main_module._acquire_runtime_lock
    real_probe = main_module._refuse_if_socket_answers
    real_marker = main_module._write_starting_marker
    real_pid = main_module._write_pid_file

    def tracked_acquire(cfg: Config) -> int:
        calls.append("lock")
        return real_acquire(cfg)

    async def tracked_probe(cfg: Config) -> None:
        calls.append("probe")
        await real_probe(cfg)

    def tracked_marker(cfg: Config) -> None:
        calls.append("write_marker")
        real_marker(cfg)

    def tracked_pid(cfg: Config) -> None:
        calls.append("write_pid")
        real_pid(cfg)

    monkeypatch.setattr(main_module, "_acquire_runtime_lock", tracked_acquire)
    monkeypatch.setattr(main_module, "_refuse_if_socket_answers", tracked_probe)
    monkeypatch.setattr(main_module, "_write_starting_marker", tracked_marker)
    monkeypatch.setattr(main_module, "_write_pid_file", tracked_pid)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runtime_lines",
    [
        "pid_path = 5\nsocket_path = true",
        "socket_path = 7",
        "pid_path = 5",
        "pid_path = true\nsocket_path = 7",
    ],
)
async def test_main_rejects_invalid_config_before_lock_and_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime_lines: str
) -> None:
    """설정 검증이 실패하면 잠금·접속 확인·표식·PID 파일 없이 ConfigError로 끝난다."""
    import ante.main as main_module

    (tmp_path / "system.toml").write_text(f"[runtime]\n{runtime_lines}\n")
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path))
    legacy = tmp_path / "legacy.pid"
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", legacy)
    calls: list[str] = []
    _track_boot_writes(monkeypatch, calls)
    _patch_boot_to_fail(monkeypatch, calls)

    with pytest.raises(ConfigError, match="Invalid type for runtime"):
        await main_module.main()

    assert calls == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["system.toml"]


_EMPTY_PID_ERROR = "Invalid value for runtime.pid_path: expected non-empty str"


@pytest.mark.asyncio
async def test_main_rejects_empty_pid_path_before_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """빈 PID 경로이면 설정 디렉터리의 부모에 아무것도 만들지 않는다 (Refs #3216)."""
    import ante.main as main_module

    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    (config_dir / "system.toml").write_text('[runtime]\npid_path = ""\n')
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", config_dir / "legacy.pid")
    calls: list[str] = []
    _track_boot_writes(monkeypatch, calls)
    _patch_boot_to_fail(monkeypatch, calls)

    with pytest.raises(ConfigError, match="Invalid value for runtime.pid_path"):
        await main_module.main()

    assert calls == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cfg"]
    assert sorted(p.name for p in config_dir.iterdir()) == ["system.toml"]


@pytest.mark.asyncio
async def test_main_validates_config_before_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """올바른 설정이면 검증 → 잠금 → 접속 확인 → 시작 표식 순서로 간다."""
    import ante.main as main_module

    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", tmp_path / "legacy.pid")
    calls: list[str] = []
    _track_boot_writes(monkeypatch, calls)
    _patch_boot_to_fail(monkeypatch, calls)
    real_validate = Config.validate

    def tracked_validate(self: Config) -> None:
        calls.append("validate")
        real_validate(self)

    def stop_at_marker(cfg: Config) -> None:
        calls.append("write_marker")
        raise RuntimeError("stop after marker")

    monkeypatch.setattr(Config, "validate", tracked_validate)
    monkeypatch.setattr(main_module, "_write_starting_marker", stop_at_marker)

    with pytest.raises(RuntimeError, match="stop after marker"):
        await main_module.main()

    assert calls == ["validate", "lock", "probe", "write_marker"]


@pytest.mark.asyncio
async def test_bind_time_refusal_ends_through_boot_failure_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short_dir: Path
) -> None:
    """바인드 직전 확인의 실패는 기동 실패로 끝나 자기 PID 파일만 지우고 잠금을 푼다."""
    from unittest.mock import MagicMock

    import ante.db.migrations as migrations
    import ante.main as main_module
    import ante.update.checker as update_checker
    from ante.ipc.registry import CommandRegistry
    from ante.ipc.server import IPCServer

    config_dir = tmp_path / "config"
    socket_path = short_dir / "a.sock"
    config = _config_with_socket(config_dir, socket_path)
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", tmp_path / "legacy.pid")

    async def passing_probe(cfg: Config) -> None:
        return None

    async def nothing(*args: Any, **kwargs: Any) -> Any:
        return []

    async def fake_init_core(s: Any) -> None:
        s.db = MagicMock()

    async def real_ipc_start(s: Any) -> None:
        await IPCServer(str(socket_path), MagicMock(), CommandRegistry()).start()

    monkeypatch.setattr(main_module, "_refuse_if_socket_answers", passing_probe)
    monkeypatch.setattr(update_checker, "check_update_on_startup", nothing)
    monkeypatch.setattr(migrations, "run_migrations", nothing)
    monkeypatch.setattr(main_module, "_init_core", fake_init_core)
    monkeypatch.setattr(main_module, "_close_db_on_exit", nothing)
    for name in (
        "_init_notification_service",
        "_init_services",
        "_init_account",
        "_init_trading",
        "_init_gateway",
        "_restore_bots",
        "_init_feed",
        "_init_approval",
        "_init_telegram_receiver",
        "_notify_rules_unavailable",
    ):
        monkeypatch.setattr(main_module, name, nothing)
    monkeypatch.setattr(main_module, "_init_ipc", real_ipc_start)

    async def must_not_run(s: Any) -> None:
        raise AssertionError("_run must not be reached")

    monkeypatch.setattr(main_module, "_run", must_not_run)
    other = await asyncio.start_unix_server(_noop_handler, path=str(socket_path))
    try:
        socket_id = os.stat(socket_path).st_ino

        with pytest.raises(OSError) as excinfo:
            await main_module.main()

        assert excinfo.value.errno == errno.EADDRINUSE
        assert os.stat(socket_path).st_ino == socket_id
        assert not config.runtime_pid_path().exists()
        assert not main_module._starting_marker_path(config).exists()
    finally:
        other.close()
        await other.wait_closed()
    fd = main_module._acquire_runtime_lock(config)
    main_module._release_runtime_lock(fd)


@pytest.mark.parametrize("recorded", ["own", "424242", "abc", "absent", "directory"])
def test_remove_own_pid_file_only_removes_own_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: str
) -> None:
    """PID 파일은 값이 자기 PID일 때만 지우고, 그 밖에는 예외 없이 남긴다."""
    import ante.main as main_module

    legacy = tmp_path / "legacy.pid"
    legacy.write_text("424242")
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", legacy)
    config = Config.load(config_dir=tmp_path)
    pid_path = config.runtime_pid_path()
    pid_path.parent.mkdir(parents=True)
    if recorded == "own":
        pid_path.write_text(str(os.getpid()))
    elif recorded == "directory":
        pid_path.mkdir()
    elif recorded != "absent":
        pid_path.write_text(recorded)
    before = _snapshot(tmp_path)

    main_module._remove_own_pid_file(config)

    if recorded == "own":
        assert not pid_path.exists()
        assert not legacy.exists()
    else:
        assert _snapshot(tmp_path) == before


_RUNTIME_WRITERS = ["pid", "marker"]


def _runtime_write_target(config: Config, writer: str) -> tuple[Path, Any]:
    import ante.main as main_module

    if writer == "pid":
        return config.runtime_pid_path(), main_module._write_pid_file
    return main_module._starting_marker_path(config), main_module._write_starting_marker


@pytest.mark.parametrize("writer", _RUNTIME_WRITERS)
def test_runtime_write_refuses_symlink_to_file_and_keeps_target(
    tmp_path: Path, writer: str
) -> None:
    """내용 있는 파일로의 링크이면 OSError로 실패하고 대상의 바이트를 그대로 둔다."""
    config = Config.load(config_dir=tmp_path)
    path, write = _runtime_write_target(config, writer)
    path.parent.mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"keep\n")
    path.symlink_to(victim)

    with pytest.raises(OSError) as excinfo:
        write(config)

    assert excinfo.value.errno == errno.ELOOP
    assert victim.read_bytes() == b"keep\n"
    assert path.is_symlink()


@pytest.mark.parametrize("writer", _RUNTIME_WRITERS)
def test_runtime_write_refuses_dangling_symlink_without_creating_target(
    tmp_path: Path, writer: str
) -> None:
    """없는 대상으로의 링크이면 OSError로 실패하고 대상을 만들지 않는다."""
    config = Config.load(config_dir=tmp_path)
    path, write = _runtime_write_target(config, writer)
    path.parent.mkdir(parents=True)
    target = tmp_path / "elsewhere" / "missing-target"
    target.parent.mkdir()
    path.symlink_to(target)

    with pytest.raises(OSError) as excinfo:
        write(config)

    assert excinfo.value.errno == errno.ELOOP
    assert not os.path.lexists(target)
    assert path.is_symlink()


@pytest.mark.parametrize("writer", _RUNTIME_WRITERS)
def test_runtime_write_refuses_symlink_to_directory(
    tmp_path: Path, writer: str
) -> None:
    """디렉터리로의 링크이면 OSError로 실패하고 디렉터리에 아무것도 만들지 않는다."""
    config = Config.load(config_dir=tmp_path)
    path, write = _runtime_write_target(config, writer)
    path.parent.mkdir(parents=True)
    target_dir = tmp_path / "target-dir"
    target_dir.mkdir()
    path.symlink_to(target_dir, target_is_directory=True)

    with pytest.raises(OSError):
        write(config)

    assert list(target_dir.iterdir()) == []
    assert path.is_symlink()


@pytest.mark.parametrize("writer", _RUNTIME_WRITERS)
def test_runtime_write_truncates_stale_regular_file(
    tmp_path: Path, writer: str
) -> None:
    """정규 파일에 낡은 긴 값이 있으면 자기 PID로 정확히 바꾼다."""
    config = Config.load(config_dir=tmp_path)
    path, write = _runtime_write_target(config, writer)
    path.parent.mkdir(parents=True)
    path.write_text("12345678901234")

    write(config)

    assert not path.is_symlink()
    assert path.read_text() == str(os.getpid())


@pytest.mark.parametrize("writer", _RUNTIME_WRITERS)
def test_runtime_write_creates_missing_file_with_umask_mode(
    tmp_path: Path, writer: str
) -> None:
    """없으면 새로 만들고 권한은 umask를 적용한 0o666이다."""
    config = Config.load(config_dir=tmp_path)
    path, write = _runtime_write_target(config, writer)
    old_umask = os.umask(0o002)
    try:
        write(config)
    finally:
        os.umask(old_umask)

    assert path.read_text() == str(os.getpid())
    assert path.stat().st_mode & 0o777 == 0o664


@pytest.mark.parametrize("writer", _RUNTIME_WRITERS)
def test_runtime_write_follows_symlinked_run_dir(tmp_path: Path, writer: str) -> None:
    """상위 디렉터리가 링크이면 지금처럼 따라가 그 너머에 쓴다."""
    config = Config.load(config_dir=tmp_path)
    path, write = _runtime_write_target(config, writer)
    path.parent.parent.mkdir(parents=True, exist_ok=True)
    real_dir = tmp_path / "real-run"
    real_dir.mkdir()
    path.parent.symlink_to(real_dir, target_is_directory=True)

    write(config)

    assert (real_dir / path.name).read_text() == str(os.getpid())


def _assert_runtime_lock_free(config: Config) -> None:
    fd = os.open(_lock_path(config), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


@pytest.mark.asyncio
async def test_main_refuses_symlinked_marker_and_keeps_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """시작 표식이 링크이면 기동하지 않고 링크·대상을 그대로 두며 잠금을 푼다."""
    import ante.main as main_module

    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", tmp_path / "legacy.pid")
    config = Config.load(config_dir=tmp_path)
    marker = main_module._starting_marker_path(config)
    marker.parent.mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"keep\n")
    marker.symlink_to(victim)
    calls: list[str] = []
    _patch_boot_to_fail(monkeypatch, calls)

    with pytest.raises(OSError) as excinfo:
        await main_module.main()

    assert excinfo.value.errno == errno.ELOOP
    assert calls == []
    assert marker.is_symlink()
    assert victim.read_bytes() == b"keep\n"
    assert not os.path.lexists(config.runtime_pid_path())
    _assert_runtime_lock_free(config)


@pytest.mark.asyncio
async def test_main_refuses_symlinked_pid_file_and_removes_own_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PID 파일이 링크이면 기동하지 않고 자기 표식은 지우며 링크·대상을 그대로 둔다."""
    import ante.main as main_module

    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", tmp_path / "legacy.pid")
    config = Config.load(config_dir=tmp_path)
    pid_path = config.runtime_pid_path()
    pid_path.parent.mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"keep\n")
    pid_path.symlink_to(victim)
    calls: list[str] = []
    _patch_boot_to_fail(monkeypatch, calls)

    with pytest.raises(OSError) as excinfo:
        await main_module.main()

    assert excinfo.value.errno == errno.ELOOP
    assert calls == []
    assert not os.path.lexists(main_module._starting_marker_path(config))
    assert pid_path.is_symlink()
    assert victim.read_bytes() == b"keep\n"
    _assert_runtime_lock_free(config)


_READY = "Ante 준비 완료"
_SUBPROCESS_TIMEOUT = 60
_UNREACHABLE_PROXY = "http://127.0.0.1:9"


def _daemon_env(config_dir: Path, home: Path) -> dict[str, str]:
    import ante

    src_dir = str(Path(ante.__file__).resolve().parent.parent)
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "ANTE_CONFIG_DIR": str(config_dir),
        "PYTHONPATH": src_dir,
        "HTTPS_PROXY": _UNREACHABLE_PROXY,
        "https_proxy": _UNREACHABLE_PROXY,
        "HTTP_PROXY": _UNREACHABLE_PROXY,
        "http_proxy": _UNREACHABLE_PROXY,
    }


def _wait_for_output(proc: subprocess.Popen[bytes], log: Path, needle: str) -> None:
    for _ in range(_SUBPROCESS_TIMEOUT * 10):
        if needle in log.read_text(errors="replace"):
            return
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    pytest.fail(f"{needle!r}을 기다리지 못했다:\n{log.read_text(errors='replace')}")


def test_second_daemon_is_refused_and_takes_over_after_first_dies(
    tmp_path: Path, short_dir: Path
) -> None:
    """둘째 데몬은 첫째의 파일을 건드리지 않고 끝나고, 첫째가 죽은 뒤엔 기동한다."""
    from cryptography.fernet import Fernet

    from ante.ipc.client import IPCClient

    config_dir = tmp_path / "config"
    socket_path = short_dir / "d.sock"
    config = _config_with_socket(config_dir, socket_path)
    key = Fernet.generate_key().decode()
    (config_dir / "secrets.env").write_text(f"ANTE_DB_ENCRYPTION_KEY={key}\n")
    assert not config.runtime_pid_path().parent.exists()
    home = tmp_path / "home"
    home.mkdir()
    workdir = tmp_path / "work"
    workdir.mkdir()
    env = _daemon_env(config_dir, home)
    procs: list[subprocess.Popen[bytes]] = []

    def spawn(name: str) -> tuple[subprocess.Popen[bytes], Path]:
        log = tmp_path / f"{name}.log"
        with log.open("wb") as out:
            proc = subprocess.Popen(
                [sys.executable, "-m", "ante.main"],
                cwd=workdir,
                env=env,
                stdout=out,
                stderr=subprocess.STDOUT,
            )
        procs.append(proc)
        return proc, log

    try:
        first, first_log = spawn("a")
        _wait_for_output(first, first_log, _READY)
        pid_bytes = config.runtime_pid_path().read_bytes()
        assert pid_bytes == str(first.pid).encode()
        socket_ino = os.stat(socket_path).st_ino

        second, second_log = spawn("b")
        assert second.wait(timeout=_SUBPROCESS_TIMEOUT) == 1
        second_output = second_log.read_text(errors="replace")
        assert _REFUSAL in second_output
        assert "Traceback" not in second_output
        assert config.runtime_pid_path().read_bytes() == pid_bytes
        assert os.stat(socket_path).st_ino == socket_ino
        client = IPCClient(str(socket_path), timeout=5.0)
        response = asyncio.run(client.send("bot.list"))
        assert response.get("status") == "ok", response
        assert first.poll() is None

        first.kill()
        first.wait(timeout=_SUBPROCESS_TIMEOUT)

        third, third_log = spawn("c")
        _wait_for_output(third, third_log, _READY)
        assert config.runtime_pid_path().read_bytes() == str(third.pid).encode()

        third.terminate()
        assert third.wait(timeout=_SUBPROCESS_TIMEOUT) == 0
        assert not config.runtime_pid_path().exists()
        assert not socket_path.exists()
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def test_daemon_with_empty_pid_path_exits_with_config_error(tmp_path: Path) -> None:
    """빈 PID 경로의 데몬은 설정 오류로 1을 내고 부모에 잠금을 남기지 않는다."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "system.toml").write_text('[runtime]\npid_path = ""\n')
    home = tmp_path / "home"
    home.mkdir()
    workdir = tmp_path / "work"
    workdir.mkdir()
    log = tmp_path / "daemon.log"
    with log.open("wb") as out:
        proc = subprocess.Popen(
            [sys.executable, "-m", "ante.main"],
            cwd=workdir,
            env=_daemon_env(config_dir, home),
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    try:
        code = proc.wait(timeout=_SUBPROCESS_TIMEOUT)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()

    output = log.read_text(errors="replace")
    assert code == 1, output
    assert "ConfigError" in output
    assert _EMPTY_PID_ERROR in output
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "config",
        "daemon.log",
        "home",
        "work",
    ]
    assert sorted(p.name for p in config_dir.iterdir()) == ["system.toml"]
