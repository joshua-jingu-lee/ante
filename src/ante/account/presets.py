"""브로커 프리셋 정의."""

from decimal import Decimal
from typing import NamedTuple, TypeGuard

from ante.account.models import Account, BrokerPreset

DOMESTIC_BUY_COMMISSION_RATE = Decimal("0.00015")
DOMESTIC_SELL_COMMISSION_RATE = Decimal("0.00195")
"""국내 매도의 수수료율. 세금을 포함한다. 가짜 증권사의 프리셋도 이 두 율을 쓴다."""

OVERSEAS_BUY_COMMISSION_RATE = Decimal("0.0025")
OVERSEAS_SELL_COMMISSION_RATE = Decimal("0.0025206")
"""미국 주식의 수수료율. 매도는 매수의 율에 제비용 0.00206%를 더한 값이다.

2026-12-27에 읽은 증권사의 수수료 안내의 온라인 요율이다. 계좌의 우대는 담지 않는다."""

BROKER_PRESETS: dict[str, BrokerPreset] = {
    "test": BrokerPreset(
        exchange="TEST",
        currency="KRW",
        timezone="Asia/Seoul",
        trading_hours_start="00:00",
        trading_hours_end="23:59",
        buy_commission_rate=DOMESTIC_BUY_COMMISSION_RATE,
        sell_commission_rate=DOMESTIC_SELL_COMMISSION_RATE,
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
        buy_commission_rate=DOMESTIC_BUY_COMMISSION_RATE,
        sell_commission_rate=DOMESTIC_SELL_COMMISSION_RATE,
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
        buy_commission_rate=DOMESTIC_BUY_COMMISSION_RATE,
        sell_commission_rate=DOMESTIC_SELL_COMMISSION_RATE,
        market_order_reserve_buffer_rate=Decimal("0"),
        default_account_id="mock",
        default_name="모의",
        required_credentials=[],
        default_rule_types=(),
    ),
    "kis-overseas": BrokerPreset(
        exchange="US",
        currency="USD",
        timezone="America/New_York",
        trading_hours_start="04:00",
        trading_hours_end="18:00",
        buy_commission_rate=OVERSEAS_BUY_COMMISSION_RATE,
        sell_commission_rate=OVERSEAS_SELL_COMMISSION_RATE,
        market_order_reserve_buffer_rate=Decimal("0.005"),
        default_account_id="us-stock",
        default_name="미국 주식",
        required_credentials=["app_key", "app_secret", "account_no"],
        default_rule_types=("trading_hours",),
    ),
}


def is_real_market(preset: BrokerPreset | None) -> TypeGuard[BrokerPreset]:
    """실제 시장에 붙는 증권사 타입의 프리셋인가. 모르는 타입(``None``)은 아니다."""
    return preset is not None and preset.exchange != "TEST"


class Market(NamedTuple):
    """계좌의 시장. 거래소와 그 금액의 통화다."""

    exchange: str
    currency: str


UNKNOWN_MARKET = Market("XXXX", "XXX")
"""읽지 못한 시장. ISO 10383의 시장 없음과 ISO 4217의 통화를 정할 수 없음이다."""


def account_market(account: Account | None) -> Market:
    """계좌의 시장. 거래의 행에 적는 통화와 거래소는 여기서 온다.

    실제 시장의 증권사 타입이면 프리셋의 값, 그 밖(가짜 증권사, 프리셋에 없는 옛
    타입)이면 계좌에 저장된 값이다. 계좌를 읽지 못했으면(``None``) ``KRX`` 와
    ``KRW`` 다.
    """
    if account is None:
        return Market("KRX", "KRW")
    return market_of(account.broker_type, account.exchange, account.currency)


def market_of(broker_type: str, exchange: str, currency: str) -> Market:
    """증권사 타입과 저장된 두 값이 정하는 시장. ``account_market`` 의 몸이다."""
    preset = BROKER_PRESETS.get(broker_type)
    if is_real_market(preset):
        return Market(preset.exchange, preset.currency)
    return Market(exchange, currency)


VIRTUAL_ONLY_BROKER_TYPES: frozenset[str] = frozenset({"mock", "test", "kis-overseas"})
"""가상 모드로만 만들고 여는 타입. ``kis-overseas`` 는 실제 계좌의 점검의 앞이다."""
