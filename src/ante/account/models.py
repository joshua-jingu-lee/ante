"""Account 데이터 모델."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, TypeGuard


class AccountStatus(StrEnum):
    """계좌 상태."""

    ACTIVE = "active"
    SUSPENDED = "suspended"
    DELETED = "deleted"


ACCOUNT_STATUS_TRANSITIONS: dict[AccountStatus, set[AccountStatus]] = {
    AccountStatus.ACTIVE: {AccountStatus.SUSPENDED, AccountStatus.DELETED},
    AccountStatus.SUSPENDED: {AccountStatus.ACTIVE, AccountStatus.DELETED},
    AccountStatus.DELETED: set(),
}


class TradingMode(StrEnum):
    """거래 모드."""

    VIRTUAL = "virtual"
    LIVE = "live"


@dataclass
class Account:
    """계좌 엔티티.

    거래소, 통화, 브로커, 수수료, 인증 정보를 하나로 묶는 최상위 엔티티.
    """

    account_id: str
    """계좌의 고유 ID(영문·숫자·하이픈, 3자 이상 30자 이하). 형식과 정책은
    `ante.core.account_id`가 정한다."""
    name: str

    exchange: str
    """대상 거래소 코드. 새로 만들 때 `CANONICAL_EXCHANGES`의 값만 받는다. 실제 시장에
    붙는 증권사 타입은 프리셋의 거래소만 받는다."""
    currency: str
    """거래 통화의 ISO 4217 코드(예: `KRW`). 실제 시장에 붙는 증권사 타입은 새로 만들
    때 프리셋의 통화만 받는다."""
    timezone: str = "Asia/Seoul"
    """거래소 현지 시간대의 IANA 이름. 새로 만들 때와 고칠 때 검사한다. 실제 시장에
    붙는 증권사 타입은 프리셋의 시간대만 받는다."""
    timezone_invalid: bool = False
    """DB에서 읽을 때 저장된 시간대가 IANA 이름이 아니면 켜진다. 시간대를 유효한
    값으로 고치면(`ante account repair-timezone`) 꺼진다."""
    trading_hours_start: str = "09:00"
    """거래 시작 시각(현지 시간, `HH:MM`)."""
    trading_hours_end: str = "15:30"
    """거래 종료 시각(현지 시간, `HH:MM`)."""

    trading_mode: TradingMode = TradingMode.VIRTUAL

    broker_type: str = "test"
    """브로커 어댑터의 종류. 새로 만들 때 `BROKER_PRESETS`의 키만 받는다. 기본값
    `"test"`는 이 값을 넘기지 않고 직접 만들 때만 쓰인다."""
    credentials: dict[str, str] = field(default_factory=dict)
    """브로커 인증 정보. DB에는 암호화해 저장한다."""
    broker_config: dict[str, Any] = field(default_factory=dict)
    """브로커 동작 설정(예: KIS의 `is_paper`)."""

    buy_commission_rate: Decimal = Decimal("0")
    sell_commission_rate: Decimal = Decimal("0")
    """매도 수수료율. 세금을 포함한 율이다."""
    market_order_reserve_buffer_rate: Decimal = Decimal("0")
    """시장가 매수의 예약 금액에 더하는 여유율. Treasury가 예약의 기준을
    `quantity * quote * (1 + 이 값)`으로 잡는다. 계좌를 만드는 명령은 이 값을
    생략하면 증권사 프리셋의 값을 넣는다."""

    status: AccountStatus = AccountStatus.ACTIVE
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class BrokerPreset:
    """브로커별 기본값 프리셋.

    계좌 생성 시 브로커 선택만으로 채울 필드다. 수수료율은 계좌마다 달라 없다.
    """

    exchange: str
    currency: str
    timezone: str
    trading_hours_start: str
    trading_hours_end: str
    market_order_reserve_buffer_rate: Decimal
    default_account_id: str
    default_name: str
    required_credentials: list[str]
    default_rule_types: tuple[str, ...]


def is_usable_rate(value: object) -> TypeGuard[int | float | Decimal]:
    """불리언이 아닌 유한한 0 이상의 수인가."""
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return False
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(number) and number >= 0


def is_storable_rate(value: object) -> TypeGuard[int | float | Decimal]:
    """저장할 수 있는 수수료율인가: 유한한 0 이상 1 미만의 수."""
    return is_usable_rate(value) and float(value) < 1


def commission_rates(account: object) -> tuple[float, float] | None:
    """그 계좌의 매수와 매도의 요율. 하나라도 셈할 수 없는 값이면 ``None``."""
    buy = getattr(account, "buy_commission_rate", None)
    sell = getattr(account, "sell_commission_rate", None)
    if not (is_storable_rate(buy) and is_storable_rate(sell)):
        return None
    return float(buy), float(sell)


def is_blank_credential(value: Any) -> bool:
    """인증정보 값이 없거나 거짓 값이거나 공백만인 문자열이면 참."""
    return not value or (isinstance(value, str) and not value.strip())


def missing_required_credentials(
    required: Iterable[str], credentials: Mapping[str, Any]
) -> list[str]:
    """필수 키 가운데 값이 비어 있는 키 이름을 필수 키의 순서로 돌려준다."""
    return [key for key in required if is_blank_credential(credentials.get(key))]
