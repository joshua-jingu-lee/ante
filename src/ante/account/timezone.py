"""계좌의 하루의 시간대와 timezone IANA 검증 헬퍼."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import tzinfo
from typing import TYPE_CHECKING, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ante.account.models import Account
from ante.account.presets import BROKER_PRESETS, is_real_market
from ante.core.database import OperationalError, is_missing_table
from ante.core.time import account_zone

if TYPE_CHECKING:
    from ante.core.database import Database

logger = logging.getLogger(__name__)


def day_zone(account: Account | None) -> tzinfo:
    """계좌의 하루를 세는 시간대. 하루의 시간대는 모두 여기서 온다.

    실제 시장의 증권사 타입이면 프리셋의 시간대, 그 밖(가짜 증권사, 프리셋에 없는
    옛 타입)이면 계좌에 저장된 시간대다. 계좌를 읽지 못했으면(``None``) 한국 시각이다.
    """
    if account is None:
        return account_zone("Asia/Seoul")
    return day_zone_of(account.broker_type, account.timezone)


def day_zone_of(broker_type: str, stored: str) -> tzinfo:
    """증권사 타입과 저장된 시간대가 정하는 하루의 시간대. ``day_zone`` 의 몸이다."""
    preset = BROKER_PRESETS.get(broker_type)
    if is_real_market(preset):
        return account_zone(preset.timezone)
    return account_zone(stored)


class StoredDayZones:
    """저장된 계좌마다의 하루의 시간대. 삭제한 계좌도 담는다."""

    def __init__(self, zones: Mapping[str, tzinfo]) -> None:
        self._zones = zones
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
        return cls(
            {
                row["account_id"]: day_zone_of(row["broker_type"], row["timezone"])
                for row in rows
            }
        )

    @property
    def known(self) -> list[str]:
        """행이 있는 계좌의 ID."""
        return sorted(self._zones)

    def of(self, account_id: str) -> tzinfo:
        """그 계좌의 하루의 시간대. 행이 없으면 그 ID를 모으고 한국 시각을 준다."""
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
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"invalid IANA timezone: {value!r}") from exc
    return value


__all__ = ["StoredDayZones", "day_zone", "day_zone_of", "validate_iana_timezone"]
