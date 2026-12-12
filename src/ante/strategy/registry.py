"""StrategyRegistry — 검증 완료된 전략 목록 관리."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ante.core import clock
from ante.core.database import OperationalError
from ante.strategy.base import StrategyMeta
from ante.strategy.exceptions import (
    StrategyAdoptionRequiresApprovalError,
    StrategyError,
    StrategyNotFoundError,
    StrategyStatusTransitionError,
)
from ante.strategy.store import discard_copy, store_root, write_copy
from ante.strategy.validator import StrategyValidator

if TYPE_CHECKING:
    from ante.core.database import Database

logger = logging.getLogger(__name__)

STRATEGY_REGISTRY_SCHEMA = """
CREATE TABLE IF NOT EXISTS strategies (
    strategy_id          TEXT PRIMARY KEY,
    name                 TEXT NOT NULL,
    version              TEXT NOT NULL,
    filepath             TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'registered',
    registered_at        TEXT NOT NULL,
    description          TEXT DEFAULT '',
    author_name          TEXT DEFAULT 'agent',
    author_id            TEXT DEFAULT 'agent',
    validation_warnings  TEXT DEFAULT '[]',
    rationale            TEXT DEFAULT '',
    risks                TEXT DEFAULT '[]',
    source_filepath      TEXT NOT NULL DEFAULT ''
);
"""

_SOURCE_FILEPATH_COLUMN = (
    "ALTER TABLE strategies ADD COLUMN source_filepath TEXT NOT NULL DEFAULT ''"
)

STRATEGY_REGISTRY_MIGRATION_AUTHOR_SPLIT = """
-- author → author_name + author_id 분리 마이그레이션
CREATE TABLE IF NOT EXISTS strategies_new (
    strategy_id          TEXT PRIMARY KEY,
    name                 TEXT NOT NULL,
    version              TEXT NOT NULL,
    filepath             TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'registered',
    registered_at        TEXT NOT NULL,
    description          TEXT DEFAULT '',
    author_name          TEXT DEFAULT 'agent',
    author_id            TEXT DEFAULT 'agent',
    validation_warnings  TEXT DEFAULT '[]',
    rationale            TEXT DEFAULT '',
    risks                TEXT DEFAULT '[]'
);
INSERT OR IGNORE INTO strategies_new
    (strategy_id, name, version, filepath, status, registered_at,
     description, author_name, author_id, validation_warnings, rationale, risks)
SELECT
    strategy_id, name, version, filepath, status, registered_at,
    description, author, author, validation_warnings, rationale, risks
FROM strategies;
DROP TABLE strategies;
ALTER TABLE strategies_new RENAME TO strategies;
"""


class StrategyStatus(StrEnum):
    """전략 상태."""

    REGISTERED = "registered"
    ADOPTED = "adopted"
    ARCHIVED = "archived"


_ALLOWED_TRANSITIONS: dict[StrategyStatus, set[StrategyStatus]] = {
    StrategyStatus.REGISTERED: {StrategyStatus.ADOPTED, StrategyStatus.ARCHIVED},
    StrategyStatus.ADOPTED: {StrategyStatus.ARCHIVED},
    StrategyStatus.ARCHIVED: set(),
}


@dataclass
class StrategyRecord:
    """Registry에 저장되는 전략 레코드."""

    strategy_id: str
    """`{name}_v{version}` 꼴의 고유 ID. 등록 때 메타데이터의 이름과 버전으로
    만든다."""
    name: str
    version: str
    filepath: str
    """로드하는 전략 파일의 경로. 등록 때 만든 관리 사본의 경로이고, 이행 전의
    행은 원본 경로다."""
    status: StrategyStatus
    registered_at: datetime
    description: str = ""
    author_name: str = "agent"
    author_id: str = "agent"
    validation_warnings: list[str] = field(default_factory=list)
    rationale: str = ""
    """투자 논거. 전략을 등록할 때 받는다."""
    risks: list[str] = field(default_factory=list)
    """주요 리스크의 목록. 전략을 등록할 때 받고, DB에는 JSON 배열의 문자열로
    저장한다."""
    source_filepath: str = ""
    """제출 때 받은 원본 경로. 이행 전의 행은 `""`."""


class StrategyRegistry:
    """검증 완료된 전략 목록 관리. SQLite에 영속화."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def initialize(self) -> None:
        """스키마 생성 및 마이그레이션."""
        if await self._needs_author_migration():
            logger.info(
                "strategies 테이블 author → author_name/author_id 마이그레이션 실행"
            )
            await self._db.execute_script(STRATEGY_REGISTRY_MIGRATION_AUTHOR_SPLIT)
        else:
            await self._db.execute_script(STRATEGY_REGISTRY_SCHEMA)
        await self._ensure_source_filepath_column()

    async def _ensure_source_filepath_column(self) -> None:
        """``source_filepath`` 열이 없으면 더한다 — 동시 초기화의 중복 추가는 삼킨다."""
        rows = await self._db.fetch_all("PRAGMA table_info(strategies)")
        if any(row.get("name") == "source_filepath" for row in rows):
            return
        try:
            await self._db.execute(_SOURCE_FILEPATH_COLUMN)
        except OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise

    async def _needs_author_migration(self) -> bool:
        """기존 strategies 테이블에 author 컬럼이 있는지 확인."""
        try:
            row = await self._db.fetch_one(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='strategies'"
            )
        except Exception:
            return False
        if row is None:
            return False
        ddl = row.get("sql", "") or ""
        return "author" in ddl and "author_name" not in ddl

    async def register(
        self,
        filepath: Path,
        meta: StrategyMeta,
        warnings: list[str] | None = None,
        *,
        rationale: str = "",
        risks: list[str] | None = None,
        source_filepath: str = "",
    ) -> StrategyRecord:
        """전략 등록. ``filepath`` 는 관리 사본, ``source_filepath`` 는 원본 경로."""
        strategy_id = f"{meta.name}_v{meta.version}"

        if await self.exists(strategy_id):
            raise StrategyError(f"Strategy already registered: {strategy_id}")

        now = clock.now(UTC)
        record = StrategyRecord(
            strategy_id=strategy_id,
            name=meta.name,
            version=meta.version,
            filepath=str(filepath),
            status=StrategyStatus.REGISTERED,
            registered_at=now,
            description=meta.description,
            author_name=meta.author_name,
            author_id=meta.author_id,
            validation_warnings=warnings or [],
            rationale=rationale,
            risks=risks or [],
            source_filepath=source_filepath,
        )

        await self._db.execute(
            """INSERT INTO strategies
               (strategy_id, name, version, filepath, status,
                registered_at, description, author_name, author_id,
                validation_warnings, rationale, risks, source_filepath)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                record.strategy_id,
                record.name,
                record.version,
                record.filepath,
                record.status.value,
                record.registered_at.isoformat(),
                record.description,
                record.author_name,
                record.author_id,
                json.dumps(record.validation_warnings),
                record.rationale,
                json.dumps(record.risks),
                record.source_filepath,
            ),
        )
        logger.info("전략 등록: %s", strategy_id)
        return record

    async def pin_legacy_records(self, db_path: str | Path) -> None:
        """관리 사본 이전의 등록을 지금 원본의 사본으로 고정한다 — 서버 기동 전용.

        행마다 best-effort 이고 예외를 올리지 않는다(취소·인터럽트는 올린다). 원본을
        읽지 못한 행은 그대로 두어 다음 기동에 다시 시도한다. 전략 모듈은 실행하지
        않고 정적 검증만 한다.
        """
        try:
            rows = await self._db.fetch_all(
                "SELECT strategy_id, filepath FROM strategies "
                "WHERE source_filepath = '' ORDER BY strategy_id"
            )
            root = store_root(db_path)
            pinned: dict[str, list[str]] = {}
            invalid: list[str] = []
            unreadable: list[str] = []
            for row in rows:
                strategy_id, old = row["strategy_id"], row["filepath"]
                try:
                    outcome = await self._pin_one(root, strategy_id, old)
                except Exception as exc:
                    logger.warning(
                        "전략 관리 사본 이행 실패: %s: %r",
                        strategy_id,
                        exc,
                        exc_info=True,
                    )
                    continue
                if outcome is None:
                    unreadable.append(strategy_id)
                    continue
                if not outcome[0]:
                    continue
                pinned.setdefault(outcome[0], []).append(strategy_id)
                if not outcome[1]:
                    invalid.append(strategy_id)
            _log_pin_result(pinned, invalid, unreadable)
        except Exception as exc:
            logger.warning("전략 관리 사본 이행을 건너뛴다: %r", exc, exc_info=True)

    async def _pin_one(
        self, root: Path, strategy_id: str, old: str
    ) -> tuple[str, bool] | None:
        """행 하나를 고정해 (원본 키, 검증 통과)를 돌려준다. 못 읽으면 None."""
        copied = await asyncio.to_thread(_copy_and_validate, root, old)
        if copied is None:
            return None
        copy, valid, key = copied
        try:
            row = await self._db.execute_fetch_one(
                "UPDATE strategies SET filepath = ?, source_filepath = ? "
                "WHERE strategy_id = ? AND source_filepath = '' RETURNING strategy_id",
                (str(copy), old, strategy_id),
            )
        except Exception:
            await asyncio.to_thread(discard_copy, copy)
            raise
        if row is None:
            await asyncio.to_thread(discard_copy, copy)
            return "", valid
        return key, valid

    async def get(self, strategy_id: str) -> StrategyRecord | None:
        """전략 레코드 조회."""
        row = await self._db.fetch_one(
            "SELECT * FROM strategies WHERE strategy_id = ?",
            (strategy_id,),
        )
        if row is None:
            return None
        return self._row_to_record(row)

    async def list_strategies(
        self,
        status: StrategyStatus | None = None,
    ) -> list[StrategyRecord]:
        """전략 목록 조회."""
        if status:
            rows = await self._db.fetch_all(
                "SELECT * FROM strategies WHERE status = ? ORDER BY registered_at DESC",
                (status.value,),
            )
        else:
            rows = await self._db.fetch_all(
                "SELECT * FROM strategies ORDER BY registered_at DESC"
            )
        return [self._row_to_record(row) for row in rows]

    async def update_status(
        self,
        strategy_id: str,
        status: StrategyStatus,
    ) -> None:
        """전략 상태 변경. 허용된 전환만 수행하고 채택으로의 변경은 거부한다.

        Missing strategy 는 ``StrategyNotFoundError`` (code=
        ``"STRATEGY_NOT_FOUND"``) 로 먼저 raise 한다. 목표가 ``ADOPTED`` 면
        ``StrategyAdoptionRequiresApprovalError`` 로 거부한다 — 채택은
        ``adopt_via_approval`` 로만 한다.
        전이표가 허용하지 않는 전환은 ``StrategyStatusTransitionError`` 로 거부한다.
        """
        record = await self._require(strategy_id)
        if status == StrategyStatus.ADOPTED:
            raise StrategyAdoptionRequiresApprovalError(
                f"전략 채택은 strategy_adopt 결재로만 할 수 있습니다: {strategy_id} "
                f"({record.status.value})"
            )
        await self._transition(record, status)

    async def adopt_via_approval(self, strategy_id: str) -> None:
        """``strategy_adopt`` 결재의 실행 전용 채택. 전이표 검사는 그대로 한다."""
        record = await self._require(strategy_id)
        await self._transition(record, StrategyStatus.ADOPTED)

    async def _require(self, strategy_id: str) -> StrategyRecord:
        """전략 레코드를 돌려준다. 없으면 ``StrategyNotFoundError``."""
        record = await self.get(strategy_id)
        if record is None:
            raise StrategyNotFoundError(f"Strategy not found: {strategy_id}")
        return record

    async def _transition(self, record: StrategyRecord, status: StrategyStatus) -> None:
        """읽은 상태를 조건으로 바꾸고, 지면 다시 읽어 전이표로 다시 판정한다."""
        current = record
        while True:
            _check_transition(current.status, status)
            row = await self._db.execute_fetch_one(
                "UPDATE strategies SET status = ? "
                "WHERE strategy_id = ? AND status = ? RETURNING strategy_id",
                (status.value, current.strategy_id, current.status.value),
            )
            if row is not None:
                return
            current = await self._require(record.strategy_id)

    async def get_by_name(self, name: str) -> list[StrategyRecord]:
        """이름으로 전략 레코드 조회 (동일 이름 여러 버전 가능)."""
        rows = await self._db.fetch_all(
            "SELECT * FROM strategies WHERE name = ? ORDER BY registered_at DESC",
            (name,),
        )
        return [self._row_to_record(row) for row in rows]

    async def exists(self, strategy_id: str) -> bool:
        """전략 존재 여부 확인."""
        row = await self._db.fetch_one(
            "SELECT 1 FROM strategies WHERE strategy_id = ?",
            (strategy_id,),
        )
        return row is not None

    @staticmethod
    def _row_to_record(row: dict[str, Any]) -> StrategyRecord:
        return StrategyRecord(
            strategy_id=row["strategy_id"],
            name=row["name"],
            version=row["version"],
            filepath=row["filepath"],
            status=StrategyStatus(row["status"]),
            registered_at=datetime.fromisoformat(row["registered_at"]),
            description=row["description"],
            author_name=row.get("author_name", row.get("author", "agent")),
            author_id=row.get("author_id", row.get("author", "agent")),
            validation_warnings=json.loads(row["validation_warnings"]),
            rationale=row.get("rationale", ""),
            risks=json.loads(row["risks"]) if row.get("risks") else [],
            source_filepath=row.get("source_filepath") or "",
        )


def _check_transition(current: StrategyStatus, status: StrategyStatus) -> None:
    """전이표가 허용하지 않으면 ``StrategyStatusTransitionError``."""
    allowed = _ALLOWED_TRANSITIONS.get(current, set())
    if status not in allowed:
        raise StrategyStatusTransitionError(
            f"전환 불가: {current.value} → {status.value} "
            f"(허용: {', '.join(s.value for s in sorted(allowed))})"
        )


def _copy_and_validate(root: Path, old: str) -> tuple[Path, bool, str] | None:
    """원본을 한 번 읽어 사본을 쓰고 사본을 정적 검증한다. 못 읽으면 None."""
    source = Path(old)
    try:
        data = source.read_bytes()
    except OSError:
        return None
    copy = write_copy(root, source.name, data)
    try:
        valid = StrategyValidator().validate(copy).valid
    except BaseException:
        discard_copy(copy)
        raise
    return copy, valid, str(source.absolute())


def _log_pin_result(
    pinned: dict[str, list[str]], invalid: list[str], unreadable: list[str]
) -> None:
    """이행 결과를 경고로 남긴다 — 전략 ID 만, 경로 없이."""
    count = sum(len(ids) for ids in pinned.values())
    if count:
        logger.info("기존 전략 등록 %d건을 관리 사본으로 고정했다", count)
    shared = sorted(i for ids in pinned.values() if len(ids) > 1 for i in ids)
    if shared:
        logger.warning("같은 원본 파일을 지금의 내용으로 함께 고정한 전략: %s", shared)
    if invalid:
        logger.warning("정적 검증에 실패한 채 고정한 전략: %s", sorted(invalid))
    if unreadable:
        logger.warning(
            "원본을 읽지 못해 고정하지 못한 전략(다음 기동에 다시 시도): %s",
            sorted(unreadable),
        )
