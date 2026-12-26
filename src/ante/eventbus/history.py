"""EventBus 이벤트 히스토리 — SQLite 영속화."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from ante.core import clock
from ante.eventbus.events import Event

if TYPE_CHECKING:
    from ante.core.database import Database

RETAINED_EVENT_TYPES = frozenset({"OrderRequestEvent", "ExternalSignalEvent"})
_CLEANUP_BATCH_SIZE = 500

EVENT_LOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    timestamp   TEXT NOT NULL,
    payload     TEXT NOT NULL,
    created_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_event_log_type
    ON event_log(event_type);
CREATE INDEX IF NOT EXISTS idx_event_log_timestamp
    ON event_log(timestamp);
"""


def _event_to_dict(event: Event) -> dict[str, Any]:
    """이벤트를 직렬화 가능한 dict로 변환."""
    from dataclasses import fields

    result: dict[str, Any] = {}
    for f in fields(event):
        val = getattr(event, f.name)
        if isinstance(val, datetime):
            val = val.isoformat()
        elif hasattr(val, "hex"):
            val = str(val)
        result[f.name] = val
    return result


class EventHistoryStore:
    """이벤트를 SQLite에 영속화하는 저장소.

    EventBus에 미들웨어로 연결하여 모든 발행 이벤트를 기록한다.
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    async def initialize(self) -> None:
        """스키마 생성."""
        await self._db.execute_script(EVENT_LOG_SCHEMA)

    async def record(self, event: Event) -> None:
        """이벤트를 event_log 테이블에 기록."""
        payload = _event_to_dict(event)
        await self._db.execute(
            """INSERT INTO event_log
               (event_id, event_type, timestamp, payload)
               VALUES (?, ?, ?, ?)""",
            (
                str(event.event_id),
                type(event).__name__,
                event.timestamp.isoformat(),
                json.dumps(payload, default=str),
            ),
        )

    async def query(
        self,
        event_type: str | None = None,
        since: datetime | None = None,
        limit: int = 100,
        *,
        until: datetime | None = None,
        offset: int = 0,
        payload_filter: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """이벤트 로그를 최신순(``ORDER BY id DESC``)으로 조회.

        Args:
            payload_filter: payload JSON 내부 필드 일치 필터.
                ``{"bot_id": "X"}`` →
                ``WHERE json_extract(payload, '$.bot_id') = 'X'``.
        """
        sql = "SELECT * FROM event_log WHERE 1=1"
        params: list[str] = []

        if event_type:
            sql += " AND event_type = ?"
            params.append(event_type)
        if since:
            sql += " AND timestamp >= ?"
            params.append(since.isoformat())
        if until:
            sql += " AND timestamp <= ?"
            params.append(until.isoformat())
        if payload_filter:
            for key, value in payload_filter.items():
                sql += " AND json_extract(payload, ?) = ?"
                params.append(f"$.{key}")
                params.append(value)

        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.append(str(limit))
        params.append(str(offset))

        rows = await self._db.fetch_all(sql, tuple(params))
        result = []
        for row in rows:
            entry = dict(row)
            entry["payload"] = json.loads(entry["payload"])
            result.append(entry)
        return result

    async def count(
        self,
        event_type: str | None = None,
        since: datetime | None = None,
        *,
        until: datetime | None = None,
        payload_filter: dict[str, str] | None = None,
    ) -> int:
        """이벤트 로그 매칭 건수 (페이지네이션 전 total).

        ``query``와 동일한 SQL filter(``event_type``/``since``/``until``/
        ``payload_filter``)를 지원한다.

        Returns:
            매칭 row 수. 필터가 모두 ``None``이면 전체 ``event_log`` row 수.
        """
        sql = "SELECT COUNT(*) AS cnt FROM event_log WHERE 1=1"
        params: list[str] = []

        if event_type:
            sql += " AND event_type = ?"
            params.append(event_type)
        if since:
            sql += " AND timestamp >= ?"
            params.append(since.isoformat())
        if until:
            sql += " AND timestamp <= ?"
            params.append(until.isoformat())
        if payload_filter:
            for key, value in payload_filter.items():
                sql += " AND json_extract(payload, ?) = ?"
                params.append(f"$.{key}")
                params.append(value)

        row = await self._db.fetch_one(sql, tuple(params))
        return int(row["cnt"]) if row else 0

    async def cleanup(self, retention_days: int) -> int:
        """보존 기간이 지난 이벤트를 ``RETAINED_EVENT_TYPES``만 빼고 삭제한다.

        한 묶음씩 읽고 지우며 묶음마다 커밋한다. 0 이하면 지우지 않는다.
        삭제 건수를 반환한다.
        """
        if retention_days <= 0:
            return 0
        cutoff = (clock.now(UTC) - timedelta(days=retention_days)).isoformat()
        after = ("", 0)
        deleted = 0
        while rows := await self._db.fetch_all(
            """SELECT id, event_type, timestamp FROM event_log
               WHERE timestamp < ? AND (timestamp, id) > (?, ?)
               ORDER BY timestamp, id LIMIT ?""",
            (cutoff, *after, _CLEANUP_BATCH_SIZE),
        ):
            expired = [
                row["id"]
                for row in rows
                if row["event_type"] not in RETAINED_EVENT_TYPES
            ]
            if expired:
                await self._db.execute(
                    "DELETE FROM event_log WHERE id IN"
                    " (SELECT value FROM json_each(?))",
                    (json.dumps(expired),),
                )
                deleted += len(expired)
            after = (rows[-1]["timestamp"], rows[-1]["id"])
        return deleted
