"""브로커 프리셋 정의."""

from decimal import Decimal
from typing import TypeGuard

from ante.account.models import BrokerPreset

BROKER_PRESETS: dict[str, BrokerPreset] = {
    "test": BrokerPreset(
        exchange="TEST",
        currency="KRW",
        timezone="Asia/Seoul",
        trading_hours_start="00:00",
        trading_hours_end="23:59",
        buy_commission_rate=Decimal("0"),
        sell_commission_rate=Decimal("0"),
        market_order_reserve_buffer_rate=Decimal("0"),
        default_account_id="test",
        default_name="테스트",
        required_credentials=["app_key", "app_secret"],
        default_rule_types=(),
    ),
    "kis-domestic": BrokerPreset(
        exchange="KRX",
        currency="KRW",
        timezone="Asia/Seoul",
        trading_hours_start="09:00",
        trading_hours_end="15:30",
        buy_commission_rate=Decimal("0.00015"),
        sell_commission_rate=Decimal("0.00195"),
        market_order_reserve_buffer_rate=Decimal("0.005"),
        default_account_id="domestic",
        default_name="국내 주식",
        required_credentials=["app_key", "app_secret", "account_no"],
        default_rule_types=("trading_hours",),
    ),
    "mock": BrokerPreset(
        exchange="TEST",
        currency="KRW",
        timezone="Asia/Seoul",
        trading_hours_start="00:00",
        trading_hours_end="23:59",
        buy_commission_rate=Decimal("0"),
        sell_commission_rate=Decimal("0"),
        market_order_reserve_buffer_rate=Decimal("0"),
        default_account_id="mock",
        default_name="모의",
        required_credentials=[],
        default_rule_types=(),
    ),
}


def is_real_market(preset: BrokerPreset | None) -> TypeGuard[BrokerPreset]:
    """실제 시장에 붙는 증권사 타입의 프리셋인가. 모르는 타입(``None``)은 아니다."""
    return preset is not None and preset.exchange != "TEST"


VIRTUAL_ONLY_BROKER_TYPES: frozenset[str] = frozenset({"mock", "test"})
