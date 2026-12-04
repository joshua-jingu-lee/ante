"""전략 관리 사본 — 등록된 전략 파일의 사본을 DB 디렉터리 아래에 둔다."""

from __future__ import annotations

import logging
import os
import shutil
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

STORE_DIRNAME = "strategy_store"


def store_root(db_path: str | Path) -> Path:
    """DB 파일 경로에서 관리 사본 디렉터리의 절대 경로를 구한다."""
    return Path(os.path.abspath(Path(db_path).parent / STORE_DIRNAME))


def write_copy(root: Path, filename: str, data: bytes) -> Path:
    """새 무작위 디렉터리에 사본을 쓰고 디스크에 내려쓴 뒤 그 절대 경로를 돌려준다.

    디렉터리 이름은 사용자 입력에서 만들지 않는다. 쓰는 중에 실패하면 그 디렉터리를
    지우고 예외를 그대로 올린다.

    Raises:
        ValueError: ``filename`` 이 경로 구분자를 담거나 빈 이름·``.``·``..`` 일 때.
        OSError: 디렉터리·파일을 만들거나 쓰지 못했을 때.
    """
    if filename in ("", ".", "..") or Path(filename).name != filename:
        raise ValueError(f"invalid strategy file name: {filename!r}")
    root = Path(os.path.abspath(root))
    root.mkdir(parents=True, exist_ok=True)
    copy_dir = root / uuid.uuid4().hex
    copy_dir.mkdir()
    path = copy_dir / filename
    try:
        with path.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _fsync_dir(copy_dir)
        _fsync_dir(root)
    except BaseException:
        discard_copy(path)
        raise
    return path


def discard_copy(path: Path) -> None:
    """``write_copy`` 가 만든 사본 디렉터리를 지운다 — 실패는 경고만 남긴다."""
    if path.parent.parent.name != STORE_DIRNAME:
        logger.warning("관리 사본이 아닌 경로는 지우지 않는다: %s", path)
        return
    try:
        shutil.rmtree(path.parent)
    except FileNotFoundError:
        return
    except OSError as e:
        logger.warning("전략 관리 사본 정리 실패: %s: %r", path.parent, e)


def _fsync_dir(path: Path) -> None:
    """디렉터리 항목을 디스크에 내려쓴다."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
