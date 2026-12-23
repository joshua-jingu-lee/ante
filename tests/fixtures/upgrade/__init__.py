"""옛 판이 만든 설정 디렉터리를 되살린다 (#3770)."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

FIXTURE_DIR = Path(__file__).resolve().parent / "v0_12_0"
MANIFEST: dict[str, Any] = json.loads(
    (FIXTURE_DIR / "manifest.json").read_text(encoding="utf-8")
)


def restore(root: Path) -> str:
    """``root/config``에 v0.12.0의 설정 디렉터리를 만들고 그 멤버의 토큰을 돌려준다.

    덤프의 토큰은 만든 날에서 90일 뒤에 만료된다. 실제 시계로 도는 e2e가 그날부터
    저절로 실패하지 않게 만료 칸만 비운다. 나머지는 옛 판의 출력 그대로다.
    """
    config = root / "config"
    (config / "db").mkdir(parents=True)
    shutil.copy(FIXTURE_DIR / "system.toml", config / "system.toml")
    shutil.copy(FIXTURE_DIR / "probe.py", root / "probe.py")
    secrets = config / "secrets.env"
    secrets.write_text(f"ANTE_DB_ENCRYPTION_KEY={MANIFEST['encryption_key']}\n")
    secrets.chmod(0o600)
    dump = (FIXTURE_DIR / "ante.sql").read_text(encoding="utf-8")
    with closing(sqlite3.connect(config / "db" / "ante.db")) as conn:
        conn.executescript(dump.replace("@ROOT@", str(root)))
        conn.execute("UPDATE members SET token_expires_at = ''")
        conn.commit()
    return str(MANIFEST["token"])
