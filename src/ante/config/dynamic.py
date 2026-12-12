"""DynamicConfigService — 동적 설정 CRUD + 변경 알림."""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from ante.config.exceptions import ConfigError, ConfigValidationError

if TYPE_CHECKING:
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus

logger = logging.getLogger(__name__)


_VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}

_VALID_NOTIFICATION_MIN_LEVELS = {"critical", "error", "warning", "info"}


def _is_value_finite(value: Any) -> tuple[bool, Any]:
    """value 안의 모든 numeric `float` 를 재귀적으로 검사한다."""
    if isinstance(value, bool):
        return True, None
    if isinstance(value, float):
        if not math.isfinite(value):
            return False, value
        return True, None
    if isinstance(value, int):
        return True, None
    if isinstance(value, dict):
        for v in value.values():
            ok, bad = _is_value_finite(v)
            if not ok:
                return False, bad
        return True, None
    if isinstance(value, (list, tuple)):
        for v in value:
            ok, bad = _is_value_finite(v)
            if not ok:
                return False, bad
        return True, None
    return True, None


def validate_value(key: str, value: Any) -> None:
    """키별 값 검증 (서비스 경계에서 호출).

    대소문자 정책: `system.log_level` 은 대소문자 구분으로 거부한다. 즉
    ``_VALID_LOG_LEVELS`` 멤버(전부 대문자)와 정확 일치해야 통과하고,
    ``"debug"`` 같은 소문자 입력은 ValueError 로 거부된다.
    `notification.min_level` 도 대소문자 구분으로 거부한다. 소비자
    ``NotificationService`` 가 ``NotificationLevel(str(raw))`` 로 해석하므로
    ``_VALID_NOTIFICATION_MIN_LEVELS`` 멤버(전부 소문자)와 정확 일치해야 하고,
    ``"CRITICAL"`` 같은 대문자 입력은 거부된다.
    """
    ok, bad = _is_value_finite(value)
    if not ok:
        raise ValueError(
            "numeric config 값은 finite number 여야 합니다 "
            f"(NaN/Infinity 거부). key={key} bad={bad!r}"
        )

    if key == "system.log_level":
        if not isinstance(value, str) or value not in _VALID_LOG_LEVELS:
            raise ConfigValidationError(
                "system.log_level은 _VALID_LOG_LEVELS 멤버여야 합니다 (대소문자 구분)."
            )

    if key == "notification.min_level":
        if not isinstance(value, str) or value not in _VALID_NOTIFICATION_MIN_LEVELS:
            raise ConfigValidationError(
                "notification.min_level은 _VALID_NOTIFICATION_MIN_LEVELS "
                "멤버여야 합니다 (대소문자 구분)."
            )


def _ensure_loaded_value_finite(key: str, value: Any) -> Any:
    """DB 에서 읽은 dynamic config 값을 격리 검사한다."""
    ok, bad = _is_value_finite(value)
    if not ok:
        raise ConfigError(
            f"Dynamic config의 numeric 값이 non-finite 입니다. key={key} bad={bad!r}"
        )
    return value


DYNAMIC_CONFIG_SCHEMA = """
CREATE TABLE IF NOT EXISTS dynamic_config (
    key       TEXT PRIMARY KEY,
    value     TEXT NOT NULL,
    category  TEXT NOT NULL,
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS dynamic_config_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    key        TEXT NOT NULL,
    old_value  TEXT,
    new_value  TEXT NOT NULL,
    changed_by TEXT NOT NULL,
    changed_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_config_history_key ON dynamic_config_history(key);
CREATE INDEX IF NOT EXISTS idx_config_history_changed_at
    ON dynamic_config_history(changed_at);
"""


@dataclass(frozen=True)
class StoredValue:
    """``read``의 결과. ``state``가 ``"value"``일 때만 ``value``가 저장값이다."""

    state: Literal["absent", "value", "unreadable"]
    value: Any = None


class DynamicConfigService:
    """동적 설정 CRUD + 변경 알림.

    런타임 변경이 필요한 설정을 SQLite에 저장하고,
    변경 시 EventBus를 통해 ConfigChangedEvent를 발행한다.
    """

    def __init__(self, db: Database, eventbus: EventBus) -> None:
        self._db = db
        self._eventbus = eventbus

    async def initialize(self) -> None:
        """스키마 생성."""
        await self._db.execute_script(DYNAMIC_CONFIG_SCHEMA)

    _MISSING = object()

    async def get(self, key: str, default: Any = _MISSING) -> Any:
        """동적 설정 값 조회. JSON 역직렬화하여 반환.
        키가 없으면 ``default`` 를 주었을 때(``None`` 포함) 그 값, 아니면 ConfigError.

        Read 경계에서 ``_ensure_loaded_value_finite`` 가 legacy non-finite
        numeric row 를 ConfigError 로 격리한다.
        """
        row = await self._db.fetch_one(
            "SELECT value FROM dynamic_config WHERE key = ?", (key,)
        )
        if row is None:
            if default is not self._MISSING:
                return default
            raise ConfigError(f"Dynamic config not found: {key}")
        return _ensure_loaded_value_finite(key, json.loads(row["value"]))

    async def read(self, key: str) -> StoredValue:
        """저장값을 없음·값·해석 불가로 읽는다. 조회 자체의 오류는 그대로 낸다."""
        row = await self._db.fetch_one(
            "SELECT value FROM dynamic_config WHERE key = ?", (key,)
        )
        if row is None:
            return StoredValue("absent")
        try:
            value = _ensure_loaded_value_finite(key, json.loads(row["value"]))
        except (ConfigError, json.JSONDecodeError):
            return StoredValue("unreadable")
        return StoredValue("value", value)

    async def set(
        self, key: str, value: Any, category: str, changed_by: str = "system"
    ) -> None:
        """동적 설정 값 변경 + 이력 기록 + EventBus 알림.

        키별 invariant 가 정의된 경우 ``validate_value`` 가 ValueError 를
        발생시킨다(서비스 경계 검증, IPC/CLI 우회 차단).

        이전 값을 해석하지 못하는 키를 정상 값으로 덮어쓰는 경로(self-healing)는
        막지 않는다 — 이전 값 읽기가 ``ConfigError``·``json.JSONDecodeError`` 를
        raise 하면 ``old_value`` 를 ``None`` 으로 두고 새 값을 그대로 저장한다.
        """
        from ante.eventbus.events import ConfigChangedEvent

        validate_value(key, value)

        old_value = None
        if await self.exists(key):
            try:
                old_value = await self.get(key)
            except (ConfigError, json.JSONDecodeError):
                old_value = None

        json_value = json.dumps(value)
        old_json = json.dumps(old_value) if old_value is not None else None
        await self._db.execute(
            """INSERT INTO dynamic_config (key, value, category, updated_at)
               VALUES (?, ?, ?, datetime('now'))
               ON CONFLICT(key) DO UPDATE SET
                 value = excluded.value,
                 category = excluded.category,
                 updated_at = excluded.updated_at""",
            (key, json_value, category),
        )
        await self._db.execute(
            """INSERT INTO dynamic_config_history
               (key, old_value, new_value, changed_by, changed_at)
               VALUES (?, ?, ?, ?, datetime('now'))""",
            (key, old_json, json_value, changed_by),
        )
        await self._eventbus.publish(
            ConfigChangedEvent(
                category=category,
                key=key,
                old_value=old_json if old_json is not None else "",
                new_value=json_value,
            )
        )
        logger.info(
            "동적 설정 변경: %s = %s (category=%s, by=%s)",
            key,
            value,
            category,
            changed_by,
        )

    async def delete(self, key: str) -> bool:
        """동적 설정 삭제. 삭제 성공 시 True, 키가 없으면 False 반환."""
        row = await self._db.fetch_one(
            "SELECT 1 FROM dynamic_config WHERE key = ?", (key,)
        )
        if row is None:
            return False
        await self._db.execute("DELETE FROM dynamic_config WHERE key = ?", (key,))
        return True

    async def get_all(self) -> list[dict[str, Any]]:
        """전체 동적 설정 조회. 항목은 key·value·category·updated_at의 dict, key 순.

        Read 경계에서 ``_ensure_loaded_value_finite`` 가 legacy non-finite
        numeric row 를 ConfigError 로 격리한다.
        """
        rows = await self._db.fetch_all(
            "SELECT key, value, category, updated_at FROM dynamic_config ORDER BY key"
        )
        return [
            {
                "key": row["key"],
                "value": _ensure_loaded_value_finite(
                    row["key"], json.loads(row["value"])
                ),
                "category": row["category"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    async def get_by_category(self, category: str) -> dict[str, Any]:
        """카테고리별 모든 설정 조회.

        Read 경계에서 ``_ensure_loaded_value_finite`` 가 legacy non-finite
        numeric row 를 ConfigError 로 격리한다.
        """
        rows = await self._db.fetch_all(
            "SELECT key, value FROM dynamic_config WHERE category = ?",
            (category,),
        )
        return {
            row["key"]: _ensure_loaded_value_finite(
                row["key"], json.loads(row["value"])
            )
            for row in rows
        }

    async def register_default(self, key: str, value: Any, category: str) -> None:
        """기본값 등록. 이미 값이 존재하면 무시한다.

        ``set`` 과 마찬가지로 ``validate_value`` 를 통과시켜 startup default
        경로가 finite invariant 를 우회하지 못하도록 보장한다 (P2-A).
        그렇지 않으면 ``register_default(key, float('nan'), ...)`` 같은 값이
        그대로 저장되고 이후 ``get`` 의 read guard 가 ``ConfigError`` 로 깨진다.
        """
        validate_value(key, value)
        if not await self.exists(key):
            json_value = json.dumps(value)
            await self._db.execute(
                "INSERT OR IGNORE INTO dynamic_config"
                " (key, value, category, updated_at)"
                " VALUES (?, ?, ?, datetime('now'))",
                (key, json_value, category),
            )
            logger.info("동적 설정 기본값 등록: %s = %s", key, value)

    async def exists(self, key: str) -> bool:
        """설정 존재 여부 확인."""
        row = await self._db.fetch_one(
            "SELECT 1 FROM dynamic_config WHERE key = ?", (key,)
        )
        return row is not None

    async def get_history(self, key: str, limit: int = 50) -> list[dict[str, Any]]:
        """설정 변경 이력 조회. 최신순 반환."""
        rows = await self._db.fetch_all(
            """SELECT id, key, old_value, new_value, changed_by, changed_at
               FROM dynamic_config_history
               WHERE key = ?
               ORDER BY changed_at DESC, id DESC
               LIMIT ?""",
            (key, limit),
        )
        return list(rows)

    async def cleanup_history(self, retention_days: int = 90) -> int:
        """retention_days보다 오래된 이력 삭제. 삭제 건수 반환."""
        rows = await self._db.fetch_all(
            """SELECT id FROM dynamic_config_history
               WHERE changed_at < datetime('now', ?)""",
            (f"-{retention_days} days",),
        )
        count = len(rows)
        if count > 0:
            await self._db.execute(
                """DELETE FROM dynamic_config_history
                   WHERE changed_at < datetime('now', ?)""",
                (f"-{retention_days} days",),
            )
            logger.info(
                "설정 이력 정리: %d건 삭제 (retention=%d일)", count, retention_days
            )
        return count


def _on_log_level_changed(event: Any) -> None:
    """system.log_level 변경 시 루트 로거 레벨을 동적으로 갱신한다."""
    if event.key != "system.log_level":
        return

    new_level = json.loads(event.new_value).upper()
    if new_level not in _VALID_LOG_LEVELS:
        logger.warning("유효하지 않은 log_level: %s — 무시", new_level)
        return

    logging.getLogger().setLevel(getattr(logging, new_level))
    logger.info("루트 로거 레벨 변경: %s", new_level)
