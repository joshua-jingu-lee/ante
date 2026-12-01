"""Refs #3148 — 기동이 DB 연결 뒤에서 실패하면 데몬 프로세스가 종료 코드 1로 끝난다."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

import ante

_TIMEOUT = 60
_UNREACHABLE_PROXY = "http://127.0.0.1:9"


def _write_config(config_dir: Path, case: str) -> None:
    config_dir.mkdir()
    if case == "encryption_key_missing":
        (config_dir / "system.toml").write_text("")
        (config_dir / "secrets.env").write_text("")
        return
    socket_path = config_dir.parent / ("s" * 200 + ".sock")
    assert len(str(socket_path).encode()) > 200
    (config_dir / "system.toml").write_text(
        f'[runtime]\nsocket_path = "{socket_path}"\n'
    )
    key = Fernet.generate_key().decode()
    (config_dir / "secrets.env").write_text(f"ANTE_DB_ENCRYPTION_KEY={key}\n")


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("encryption_key_missing", "EncryptionKeyMissingError"),
        ("socket_path_too_long", "OSError"),
    ],
)
def test_daemon_exits_with_code_1_when_boot_fails_after_db_connect(
    tmp_path: Path, case: str, expected: str
) -> None:
    """DB 연결 뒤의 기동 단계가 실패하면 프로세스가 트레이스백과 함께 스스로 끝난다."""
    config_dir = tmp_path / "config"
    _write_config(config_dir, case)
    home = tmp_path / "home"
    home.mkdir()
    workdir = tmp_path / "work"
    workdir.mkdir()
    src_dir = str(Path(ante.__file__).resolve().parent.parent)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "ANTE_CONFIG_DIR": str(config_dir),
        "PYTHONPATH": src_dir,
        "HTTPS_PROXY": _UNREACHABLE_PROXY,
        "https_proxy": _UNREACHABLE_PROXY,
        "HTTP_PROXY": _UNREACHABLE_PROXY,
        "http_proxy": _UNREACHABLE_PROXY,
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "ante.main"],
        cwd=workdir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        try:
            _, stderr = proc.communicate(timeout=_TIMEOUT)
        except subprocess.TimeoutExpired:
            pytest.fail(f"기동 실패 뒤 {_TIMEOUT}초 안에 프로세스가 끝나지 않았다")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()

    assert proc.returncode == 1, stderr
    assert "Traceback" in stderr
    assert expected in stderr
    assert list(workdir.iterdir()) == []
