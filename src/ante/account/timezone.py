"""계좌의 하루의 시간대와 timezone IANA 검증 헬퍼."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import tzinfo
from typing import TYPE_CHECKING, Self

from ante.account.models import Account
from ante.account.presets import BROKER_PRESETS, is_real_market
from ante.core.database import OperationalError, is_missing_table
from ante.core.time import (
    UnreadableTimezoneError,
    account_zone,
    market_zone,
    read_zone,
)

if TYPE_CHECKING:
    from ante.core.database import Database

logger = logging.getLogger(__name__)


def day_zone(account: Account | None) -> tzinfo:
    """계좌의 하루를 세는 시간대. 하루의 시간대는 모두 여기서 온다.

    실제 시장의 증권사 타입이면 프리셋의 시간대, 그 밖(가짜 증권사, 프리셋에 없는
    옛 타입)이면 계좌에 저장된 시간대다. 계좌가 없으면(``None``) 한국 시각이다. 실제
    시장의 시간대의 자료를 읽지 못하면 ``UnreadableTimezoneError`` 다.
    """
    if account is None:
        return account_zone("Asia/Seoul")
    return day_zone_of(account.broker_type, account.timezone)


def day_zone_of(broker_type: str, stored: str) -> tzinfo:
    """증권사 타입과 저장된 시간대가 정하는 하루의 시간대. ``day_zone`` 의 몸이다."""
    preset = BROKER_PRESETS.get(broker_type)
    if is_real_market(preset):
        return market_zone(preset.timezone)
    return account_zone(stored)


class StoredDayZones:
    """저장된 계좌마다의 하루의 시간대. 삭제한 계좌도 담는다."""

    def __init__(
        self, zones: Mapping[str, tzinfo], unreadable: frozenset[str] = frozenset()
    ) -> None:
        self._zones = zones
        self._unreadable = unreadable
        self._missing: set[str] = set()

    @classmethod
    async def read(cls, db: Database) -> Self:
        """``accounts`` 의 모든 행을 읽어 정의로 푼다. 표가 없으면 빈 것이다.

        표가 있는지를 먼저 물어, 표가 없는 DB에서도 조회 하나는 성공한다. 그래야 그
        뒤의 조회가 함수를 뗄 수 있다(``Database.fetch_all``).
        """
        try:
            rows = await db.fetch_all(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'accounts'"
            )
            if rows:
                rows = await db.fetch_all(
                    "SELECT account_id, broker_type, timezone FROM accounts"
                )
        except OperationalError as exc:
            if not is_missing_table(exc):
                raise
            rows = []
        zones: dict[str, tzinfo] = {}
        unreadable = set()
        for row in rows:
            try:
                zone = day_zone_of(row["broker_type"], row["timezone"])
            except UnreadableTimezoneError:
                unreadable.add(row["account_id"])
            else:
                zones[row["account_id"]] = zone
        return cls(zones, frozenset(unreadable))

    @property
    def known(self) -> list[str]:
        """행이 있고 시간대를 읽은 계좌의 ID."""
        return sorted(self._zones)

    async def require(
        self,
        db: Database,
        *,
        account_id: str | None = None,
        bot_id: str | None = None,
        strategy_id: str | None = None,
        symbol: str | None = None,
        status: str | None = None,
        side: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> None:
        """그 조건의 거래에 드는 계좌의 시간대를 읽지 못했으면 예외다.

        빈 조건은 거르지 않는다. 읽지 못한 계좌가 없으면 묻지 않는다.
        """
        if not self._unreadable:
            return
        asked = (account_id, bot_id, strategy_id, symbol, status, side, start, end)
        found = await db.fetch_all(
            """SELECT DISTINCT account_id FROM trades
               WHERE (?1 IS NULL OR account_id = ?1) AND (?2 IS NULL OR bot_id = ?2)
                 AND (?3 IS NULL OR strategy_id = ?3) AND (?4 IS NULL OR symbol = ?4)
                 AND (?5 IS NULL OR status = ?5) AND (?6 IS NULL OR side = ?6)
                 AND (?7 IS NULL OR timestamp >= ?7)
                 AND (?8 IS NULL OR timestamp <= ?8)""",
            tuple(value or None for value in asked),
        )
        lost = self._unreadable & {row["account_id"] for row in found}
        if lost:
            raise self._error(*sorted(lost))

    @staticmethod
    def _error(*account_ids: str) -> UnreadableTimezoneError:
        """계좌의 이름을 적은 예외."""
        return UnreadableTimezoneError(
            "계좌의 시간대의 자료를 읽지 못해 하루를 셀 수 없습니다: "
            + ", ".join(account_ids)
        )

    def of(self, account_id: str) -> tzinfo:
        """그 계좌의 하루의 시간대. 읽지 못했으면 예외다.

        행이 없으면 그 ID를 모으고 한국 시각을 준다.
        """
        if account_id in self._unreadable:
            raise self._error(account_id)
        if account_id not in self._zones:
            self._missing.add(repr(account_id))
            return day_zone(None)
        return self._zones[account_id]

    def warn_missing(self) -> None:
        """``of`` 가 찾지 못한 계좌가 있으면 경고를 한 줄 남긴다."""
        if self._missing:
            logger.warning(
                "ACCOUNT_ROW_MISSING_FOR_DAY: 계좌의 행이 없는 거래를 한국 시각의 "
                "하루로 센다: account_id=%s",
                ", ".join(sorted(self._missing)),
            )


def validate_iana_timezone(value: str) -> str:
    """``value`` 가 유효한 IANA timezone key 이면 그대로 반환, 아니면 ValueError.

    :class:`zoneinfo.ZoneInfo` 인스턴스화로 IANA timezone database 등록 여부를
    검증한다. 빈 문자열/None 처리는 caller 가 책임진다 — 본 헬퍼는 caller 의
    default 의미 보존을 가로채지 않기 위해 ``ZoneInfo`` 위임 결과를 그대로
    수용한다 (``""`` 는 ZoneInfo 내부의 path normalization 검사에서 ValueError
    로 거부된다).
    """
    try:
        read_zone(value)
    except UnreadableTimezoneError as exc:
        raise ValueError(f"invalid IANA timezone: {value!r}") from exc
    return value


__all__ = ["StoredDayZones", "day_zone", "day_zone_of", "validate_iana_timezone"]
