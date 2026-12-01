"""Refs #3171 — 서버 프로세스의 실행 잠금과 자기 것만 지우는 종료 정리."""

from __future__ import annotations

import fcntl
import logging
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ante.config import Config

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
