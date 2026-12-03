from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_BACKUPS = 3
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def backup_db(src_path: Path, version: str) -> Path:
    """sqlite3.backup()으로 안전한 DB 백업.

    방금 만든 백업보다 수정 시각이 이른 백업은 최신 MAX_BACKUPS-1개만 남긴다.
    """
    if not src_path.exists():
        raise FileNotFoundError(f"원본 DB 파일이 존재하지 않습니다: {src_path}")

    dst_path = src_path.parent / f"{src_path.name}.bak.v{version}"

    src_conn = sqlite3.connect(str(src_path))
    dst_conn = sqlite3.connect(str(dst_path))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    logger.info("DB 백업 완료: %s", dst_path)
    _cleanup_old_backups(src_path, dst_path, keep=MAX_BACKUPS)
    return dst_path


def _cleanup_old_backups(src_path: Path, newest: Path, keep: int = MAX_BACKUPS) -> None:
    """newest보다 수정 시각이 엄격히 이른 백업만 최신 keep-1개를 남기고 삭제."""
    prefix = f"{src_path.name}.bak.v"
    candidates = (
        p
        for p in src_path.parent.iterdir()
        if p.name.startswith(prefix) and not p.name.endswith(_SIDECAR_SUFFIXES)
    )
    stamped = sorted(
        ((p.stat().st_mtime, p) for p in candidates),
        key=lambda item: item[0],
    )
    cutoff = newest.stat().st_mtime
    older = [p for mtime, p in stamped if mtime < cutoff]
    for old in older[: max(len(older) - (keep - 1), 0)]:
        old.unlink()
        logger.info("오래된 백업 삭제: %s", old)
