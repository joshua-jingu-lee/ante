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
    수정 시각을 읽지 못하거나 지우지 못한 오래된 백업은 경고를 남기고 그대로 둔다.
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
    cutoff = newest.stat().st_mtime
    prefix = f"{src_path.name}.bak.v"
    candidates = [
        p
        for p in src_path.parent.iterdir()
        if p.name.startswith(prefix)
        and not p.name.endswith(_SIDECAR_SUFFIXES)
        and p != newest
    ]
    stamped: list[tuple[float, Path]] = []
    for p in candidates:
        mtime = _mtime_or_none(p)
        if mtime is not None:
            stamped.append((mtime, p))
    stamped.sort(key=lambda item: item[0])
    older = [p for mtime, p in stamped if mtime < cutoff]
    for old in older[: max(len(older) - (keep - 1), 0)]:
        if _try_unlink(old):
            logger.info("오래된 백업 삭제: %s", old)


def _mtime_or_none(path: Path) -> float | None:
    """수정 시각을 돌려주고, 운영체제 오류면 경고 한 줄을 남기고 None을 돌려준다."""
    try:
        return path.stat().st_mtime
    except OSError as exc:
        logger.warning("오래된 백업 수정 시각 읽기 실패: %s: %s", path, exc)
        logger.debug("오래된 백업 수정 시각 읽기 실패 원인", exc_info=True)
        return None


def _try_unlink(path: Path) -> bool:
    """파일을 지우고, 운영체제 오류면 경고 한 줄을 남기고 False를 돌려준다."""
    try:
        path.unlink()
    except OSError as exc:
        logger.warning("오래된 백업 삭제 실패: %s: %s", path, exc)
        logger.debug("오래된 백업 삭제 실패 원인", exc_info=True)
        return False
    return True
