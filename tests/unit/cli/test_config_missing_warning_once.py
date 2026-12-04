"""설정 파일이 없을 때 CLI 명령 하나가 「파일 없음」 경고를 경로마다 한 번 낸다."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_FAKE_KEY = base64.urlsafe_b64encode(b"TEST" + b"0" * 24 + b"FAKE").decode()


def test_bot_list_warns_each_missing_file_once(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config_dir = tmp_path / "config"
    home.mkdir()
    config_dir.mkdir()
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "PYTHONPATH": str(_REPO_ROOT / "src"),
        "ANTE_CONFIG_DIR": str(config_dir),
        "ANTE_TOKEN_FILE": str(tmp_path / "absent.token"),
        "ANTE_DB_ENCRYPTION_KEY": _FAKE_KEY,
        "ANTE_MEMBER_TOKEN": "ante_ak_TESTFAKE",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "ante", "--format", "json", "bot", "list"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        cwd=home,
        timeout=60,
    )
    toml_line = f"TOML 설정 파일 없음: {config_dir / 'system.toml'} — 기본값 사용"
    env_line = f".env 파일 없음: {config_dir / 'secrets.env'}"
    lines = proc.stderr.splitlines()
    assert (lines.count(toml_line), lines.count(env_line)) == (1, 1), proc.stderr
    assert isinstance(json.loads(proc.stdout), dict)
    assert proc.returncode == 1
