"""계좌의 하루의 시간대와 timezone IANA 검증 헬퍼."""

from __future__ import annotations

from datetime import tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ante.account.models import Account
from ante.account.presets import BROKER_PRESETS, is_real_market
from ante.core.time import account_zone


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


__all__ = ["day_zone", "day_zone_of", "validate_iana_timezone"]
