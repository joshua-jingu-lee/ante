"""StrategySnapshot — 전략 파일 스냅샷 생성/정리."""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

_RUNNING_DIR_NAME = ".running"
_NOT_A_NAME = frozenset({"", ".", ".."})
_SEPARATORS = tuple(sep for sep in (os.sep, os.altsep) if sep)


def _warn_cleanup_failed(bot_dir: Path, exc: OSError) -> None:
    """정리 실패를 트레이스백 없는 경고 한 줄과 debug 원인으로 남긴다."""
    logger.warning("전략 스냅샷 정리 실패: %s: %s", bot_dir, exc)
    logger.debug("전략 스냅샷 정리 실패 원인", exc_info=True)


class StrategySnapshot:
    """전략 파일 스냅샷 관리.

    봇 시작 시 원본 전략 파일을 .running/{bot_id}/ 디렉토리에 복사하고,
    봇 종료 시 정리한다. 원본 파일 수정으로부터 실행 중 코드를 보호한다.
    """

    def __init__(self, strategies_dir: Path) -> None:
        self._strategies_dir = strategies_dir
        self._running_dir = strategies_dir / _RUNNING_DIR_NAME

    def _bot_dir(self, bot_id: str) -> Path | None:
        """봇 ID가 ``.running`` 바로 아래의 이름이면 그 경로, 아니면 None."""
        if bot_id in _NOT_A_NAME or any(sep in bot_id for sep in _SEPARATORS):
            return None
        return self._running_dir / bot_id

    def create(self, bot_id: str, source_path: Path) -> Path:
        """전략 파일을 스냅샷 디렉토리에 복사.

        Args:
            bot_id: 봇 식별자 — ``.running`` 바로 아래가 아니면 ValueError
            source_path: 원본 전략 파일 경로

        Returns:
            스냅샷 파일 경로
        """
        bot_dir = self._bot_dir(bot_id)
        if bot_dir is None:
            raise ValueError(
                f"스냅샷 경로가 기준 디렉터리 바로 아래가 아닌 봇 ID: {bot_id!r}"
            )
        bot_dir.mkdir(parents=True, exist_ok=True)

        snapshot_path = bot_dir / source_path.name
        shutil.copy2(source_path, snapshot_path)

        logger.info("전략 스냅샷 생성: %s → %s", source_path, snapshot_path)
        return snapshot_path

    def cleanup(self, bot_id: str) -> None:
        """봇의 스냅샷 디렉토리 삭제. OSError·경로 방어는 경고 뒤 반환."""
        bot_dir = self._bot_dir(bot_id)
        if bot_dir is None:
            logger.warning(
                "전략 스냅샷 정리 건너뜀 — 기준 디렉터리 바로 아래가 아닌 봇 ID: %r",
                bot_id,
            )
            return
        try:
            if bot_dir.exists():
                shutil.rmtree(bot_dir)
                logger.info("전략 스냅샷 정리: %s", bot_dir)
        except OSError as exc:
            _warn_cleanup_failed(bot_dir, exc)

    def cleanup_all(self) -> int:
        """잔존 스냅샷 전체 정리. 시스템 시작 시 호출.

        봇 디렉토리마다 따로 정리하며, 한 디렉토리의 검사·삭제에서 난
        OSError는 경고 뒤 다음 디렉토리로 넘어간다. 기준 디렉토리의
        존재 검사·나열에서 난 오류는 그대로 올라간다.

        Returns:
            삭제에 성공한 봇 디렉토리 수
        """
        if not self._running_dir.exists():
            return 0

        count = 0
        for bot_dir in self._running_dir.iterdir():
            try:
                if bot_dir.is_dir():
                    shutil.rmtree(bot_dir)
                    logger.info("잔존 스냅샷 정리: %s", bot_dir)
                    count += 1
            except OSError as exc:
                _warn_cleanup_failed(bot_dir, exc)

        return count

    def get_snapshot_path(self, bot_id: str) -> Path | None:
        """봇의 스냅샷 파일 경로 반환. 없거나 경로 방어에 걸리면 None."""
        bot_dir = self._bot_dir(bot_id)
        if bot_dir is None or not bot_dir.exists():
            return None

        py_files = list(bot_dir.glob("*.py"))
        return py_files[0] if py_files else None
