"""SignalKeyManager — 봇별 시그널 키 발급/관리."""

from __future__ import annotations

import logging
import secrets
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ante.core.database import Database

logger = logging.getLogger(__name__)

SIGNAL_KEY_SCHEMA = """
CREATE TABLE IF NOT EXISTS signal_keys (
    key_id       TEXT PRIMARY KEY,
    bot_id       TEXT NOT NULL UNIQUE,
    created_at   TEXT DEFAULT (datetime('now'))
);
"""

_KEY_PREFIX = "sk_"
_KEY_BYTES = 16


class SignalKeyManager:
    """봇별 시그널 키 발급/조회/재발급/폐기."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def initialize(self) -> None:
        """signal_keys 테이블 생성."""
        await self._db.execute_script(SIGNAL_KEY_SCHEMA)

    async def generate(self, bot_id: str) -> str:
        """시그널 키 발급. 이미 존재하면 기존 키 반환."""
        key = _KEY_PREFIX + secrets.token_hex(_KEY_BYTES)
        row = await self._db.execute_fetch_one(
            "INSERT INTO signal_keys (key_id, bot_id) VALUES (?, ?)"
            " ON CONFLICT(bot_id) DO UPDATE SET bot_id = excluded.bot_id"
            " RETURNING key_id",
            (key, bot_id),
        )
        assert row is not None
        if row["key_id"] == key:
            logger.info("시그널 키 발급: bot=%s", bot_id)
        return str(row["key_id"])

    async def get_key(self, bot_id: str) -> str | None:
        """봇의 시그널 키 조회."""
        row = await self._db.fetch_one(
            "SELECT key_id FROM signal_keys WHERE bot_id = ?",
            (bot_id,),
        )
        return row["key_id"] if row else None

    async def rotate(self, bot_id: str) -> str:
        """기존 키 폐기 + 새 키 발급.

        DELETE 와 INSERT 를 단일 트랜잭션으로 묶어 부분 실패(예: INSERT
        UNIQUE 위반, 연결 단절) 시 기존 키가 영구 폐기되어 자격 증명이
        사라지는 상태(orphan revoke)를 차단한다. 트랜잭션 내부 예외는
        ``Database.transaction()`` 컨텍스트 매니저가 자동 ROLLBACK 후 재전파
        한다.
        """
        new_key = _KEY_PREFIX + secrets.token_hex(_KEY_BYTES)
        async with self._db.transaction():
            await self._db.execute(
                "DELETE FROM signal_keys WHERE bot_id = ?",
                (bot_id,),
            )
            await self._db.execute(
                "INSERT INTO signal_keys (key_id, bot_id) VALUES (?, ?)",
                (new_key, bot_id),
            )
        logger.info("시그널 키 재발급: bot=%s", bot_id)
        return new_key

    async def revoke(self, bot_id: str) -> bool:
        """시그널 키 폐기. 폐기한 키가 있었으면 참이다."""
        row = await self._db.execute_fetch_one(
            "DELETE FROM signal_keys WHERE bot_id = ? RETURNING key_id",
            (bot_id,),
        )
        if row is None:
            return False
        logger.info("시그널 키 폐기: bot=%s", bot_id)
        return True

    async def validate_key(self, key: str) -> str | None:
        """키 유효성 검증. 유효하면 bot_id 반환."""
        row = await self._db.execute_fetch_one(
            "SELECT bot_id FROM signal_keys WHERE key_id = ?",
            (key,),
        )
        return row["bot_id"] if row else None
