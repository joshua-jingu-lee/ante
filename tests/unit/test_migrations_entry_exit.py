"""Refs #3162 — 마이그레이션 진입점이 실패 때도 DB를 닫고 스스로 끝난다."""

from __future__ import annotations

import asyncio
import logging
import os
import runpy
import signal
import sqlite3
import subprocess
import sys
import warnings
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

import ante
from ante.core.database import Database

_TIMEOUT = 60
_UNREACHABLE_PROXY = "http://127.0.0.1:9"


def _broken_schema_version(db_file: Path) -> None:
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE schema_version (x INTEGER)")


def _v005_fails(db_file: Path) -> None:
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "CREATE TABLE schema_version ("
            "seq INTEGER PRIMARY KEY, version TEXT NOT NULL, "
            "applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
        )
        conn.executemany(
            "INSERT INTO schema_version (seq, version) VALUES (?, ?)",
            [(1, "0.7.0"), (2, "0.7.0"), (3, "0.8.0"), (4, "0.8.0")],
        )
        conn.execute("CREATE TABLE trades (trade_id TEXT PRIMARY KEY)")


_BROKEN_DBS = {
    "schema_version_without_seq": (_broken_schema_version, "no such column: seq"),
    "v005_without_timestamp": (_v005_fails, "no such column: timestamp"),
}


def _env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    src_dir = str(Path(ante.__file__).resolve().parent.parent)
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "PYTHONPATH": src_dir,
        "HTTPS_PROXY": _UNREACHABLE_PROXY,
        "https_proxy": _UNREACHABLE_PROXY,
        "HTTP_PROXY": _UNREACHABLE_PROXY,
        "http_proxy": _UNREACHABLE_PROXY,
    }


def _run(args: list[str], tmp_path: Path, env: dict[str, str]) -> tuple[int, str, str]:
    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, *args],
        cwd=workdir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        try:
            stdout, stderr = proc.communicate(timeout=_TIMEOUT)
        except subprocess.TimeoutExpired:
            pytest.fail(f"{_TIMEOUT}초 안에 프로세스가 끝나지 않았다")
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
    return proc.returncode, stdout, stderr


def _entry_args(db_file: Path, tmp_path: Path) -> list[str]:
    return [
        "-m",
        "ante.db.migrations",
        "--db-path",
        str(db_file),
        "--data-path",
        str(tmp_path / "data"),
    ]


@pytest.mark.parametrize("case", sorted(_BROKEN_DBS))
def test_entry_exits_nonzero_when_migration_fails(tmp_path: Path, case: str) -> None:
    """마이그레이션이 실패하면 진입점이 트레이스백과 종료 코드 1로 스스로 끝난다."""
    make_db, expected = _BROKEN_DBS[case]
    db_file = tmp_path / "ante.db"
    make_db(db_file)

    code, _, stderr = _run(_entry_args(db_file, tmp_path), tmp_path, _env(tmp_path))

    assert code == 1, stderr
    assert "Traceback" in stderr
    assert expected in stderr


def test_post_update_migrations_returns_false_on_failed_migration(
    tmp_path: Path,
) -> None:
    """업데이트의 기다림 함수가 실패한 마이그레이션에서 False를 돌려주며 돌아온다."""
    db_file = tmp_path / "ante.db"
    _broken_schema_version(db_file)
    script = (
        "import sys\n"
        "from ante.update.executor import run_post_update_migrations\n"
        "ok = run_post_update_migrations(sys.argv[1], data_path=sys.argv[2])\n"
        "print('RESULT', ok)\n"
    )

    code, stdout, stderr = _run(
        ["-c", script, str(db_file), str(tmp_path / "data")],
        tmp_path,
        _env(tmp_path),
    )

    assert code == 0, stderr
    assert "RESULT False" in stdout


def test_entry_exits_zero_on_healthy_db(tmp_path: Path) -> None:
    """정상 DB는 지금처럼 종료 코드 0으로 적용 목록을, 재실행은 없음을 알린다."""
    db_file = tmp_path / "ante.db"
    env = _env(tmp_path)

    code, stdout, stderr = _run(_entry_args(db_file, tmp_path), tmp_path, env)
    assert code == 0, stderr
    assert "마이그레이션 적용: " in stdout

    code, stdout, stderr = _run(_entry_args(db_file, tmp_path), tmp_path, env)
    assert code == 0, stderr
    assert "적용할 마이그레이션이 없습니다" in stdout


class _Captured:
    def __init__(self) -> None:
        self.dbs: list[Database] = []
        self.close_calls = 0


@pytest.fixture()
def captured(tmp_path: Path) -> Iterator[_Captured]:
    """진입점이 연 Database를 붙잡아 두고 정리에서 닫는다."""
    cap = _Captured()
    original_connect = Database.connect
    original_close = Database.close

    async def _connect(self: Database) -> None:
        cap.dbs.append(self)
        await original_connect(self)

    db_file = tmp_path / "ante.db"
    _broken_schema_version(db_file)
    argv = ["ante.db.migrations", "--db-path", str(db_file)]
    argv += ["--data-path", str(tmp_path / "data")]
    with (
        patch.object(Database, "connect", _connect),
        patch.object(sys, "argv", argv),
    ):
        try:
            yield cap
        finally:
            for db in cap.dbs:
                asyncio.run(original_close(db))


def _run_entry_in_process() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        runpy.run_module("ante.db.migrations", run_name="__main__")


def test_entry_closes_db_when_migration_fails(captured: _Captured) -> None:
    """마이그레이션이 실패해도 DB를 닫고, 원래 예외가 그대로 올라온다."""
    original_close = Database.close

    async def _close(self: Database) -> None:
        captured.close_calls += 1
        await original_close(self)

    with (
        patch.object(Database, "close", _close),
        pytest.raises(sqlite3.OperationalError, match="no such column: seq"),
    ):
        _run_entry_in_process()

    assert len(captured.dbs) == 1
    assert captured.close_calls == 1


def test_close_failure_keeps_original_exception(
    captured: _Captured, caplog: pytest.LogCaptureFixture
) -> None:
    """닫기가 실패해도 원래 예외가 올라오고 닫기 실패는 경고로 남는다."""

    async def _close(self: Database) -> None:
        captured.close_calls += 1
        raise RuntimeError("close boom")

    with (
        caplog.at_level(logging.WARNING),
        patch.object(Database, "close", _close),
        pytest.raises(sqlite3.OperationalError, match="no such column: seq"),
    ):
        _run_entry_in_process()

    assert captured.close_calls == 1
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1
    assert warned[0].exc_info is not None
    assert isinstance(warned[0].exc_info[1], RuntimeError)
