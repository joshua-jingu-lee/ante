"""국내 세 타입의 판정이 ``kis-overseas`` 를 더하기 전과 같다 (#3954).

``old_refusal`` 은 고치기 전의 규칙 엔진의 유형과 종목과 가격의 여부와 수량의 검사를
옮긴 사본이고 제품의 정의를 부르지 않는다. 사본은 고치지 않는다.
"""

from __future__ import annotations

import itertools
import math
import re
from decimal import Decimal
from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.account.readiness import ALL_FLAGS, ReadinessFlag, is_flag_exempt
from ante.eventbus.events import OrderRequestEvent
from ante.rule.defaults import resolve_effective_rules
from tests.unit._account_day import ACCT, BOT, STRATEGY, Asked, account

DOMESTIC = {"kis-domestic": "KRX", "test": "TEST", "mock": "TEST"}

# ── 고치기 전의 사본 ──


def old_accepted(broker_type: str, mode: TradingMode, paper: bool) -> set[str]:
    both = {"market", "limit"}
    if mode is TradingMode.VIRTUAL or broker_type == "test":
        return both
    if broker_type == "kis-domestic" and paper:
        return both
    return both | {"stop_limit"}


def old_finite(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def old_refusal(accepted: set[str], exchange: str, event: OrderRequestEvent) -> str:
    """거부의 사유. 지나면 빈 글이다."""
    kind, symbol, price, qty = (
        event.order_type,
        event.symbol,
        event.price,
        event.quantity,
    )
    if not isinstance(kind, str):
        return f"Invalid order type: {kind!r} (accepted: {', '.join(sorted(accepted))})"
    if kind not in accepted:
        return (
            f"Order type not accepted by this account: {kind!r} "
            f"(accepted: {', '.join(sorted(accepted))})"
        )
    fits = isinstance(symbol, str) and re.fullmatch(r"[0-9]{6}", symbol)
    if exchange == "KRX" and not fits:
        return (
            f"Invalid KRX numeric symbol: {symbol!r} "
            f"(expected 6-digit numeric per current Ante "
            f"KIS-domestic contract)"
        )
    if kind in ("limit", "stop_limit") and price is None:
        return (
            f"Missing price for {kind} order: "
            f"price is required for limit and stop_limit orders"
        )
    if not old_finite(qty):
        return f"Invalid quantity: {qty!r} (quantity must be a finite number)"
    if qty < 0:
        return f"Negative quantity: {qty} (quantity must be positive)"
    if qty == 0:
        return f"Zero quantity: {qty} (quantity must be positive)"
    return ""


OLD_EXEMPT = {
    (broker_type, mode, flag): mode is TradingMode.VIRTUAL
    and flag is not ReadinessFlag.TREASURY_SYNC
    for broker_type in DOMESTIC
    for mode in TradingMode
    for flag in ALL_FLAGS
}
OLD_RULES: dict[str, list[dict[str, Any]]] = {
    "kis-domestic": [{"type": "trading_hours", "enabled": True}],
    "test": [],
    "mock": [],
}

# ── 앞뒤의 비교 ──

SYMBOLS: tuple[Any, ...] = (
    *("005930", "000001", "5930", "0059301", "00593A", "AAPL", "aapl"),
    *("BRK.B", "BRK/B", "", " 005930", "005930\n", "００５９３０", None),
)
QUANTITIES: tuple[Any, ...] = (
    *(1, 1.0, 0.5, 2.75, 10**12, 10**400, 0, 0.0, -1, -0.5),
    *(math.nan, math.inf, True, "1", None),
)
KINDS: tuple[Any, ...] = ("market", "limit", "stop_limit", "stop", "LIMIT", None)


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "real"])
@pytest.mark.parametrize("mode", list(TradingMode))
@pytest.mark.parametrize("broker_type", list(DOMESTIC))
async def test_every_refusal_reads_as_before(
    broker_type: str, mode: TradingMode, paper: bool
) -> None:
    """유형, 종목, 수량, 방향, 가격의 여부의 곱에서 사유의 글까지 같다."""
    given = account(broker_type)
    given.trading_mode, given.broker_config = mode, {"is_paper": paper}
    given.exchange = DOMESTIC[broker_type]
    made = Asked(given)
    made.engine.set_market_price_resolver(_quote)
    accepted = old_accepted(broker_type, mode, paper)
    different, refused = [], 0
    for kind, symbol, qty, side, priced in itertools.product(
        KINDS, SYMBOLS, QUANTITIES, ("buy", "sell"), (True, False)
    ):
        event = OrderRequestEvent(
            account_id=ACCT,
            bot_id=BOT,
            strategy_id=STRATEGY,
            symbol=symbol,
            side=side,
            quantity=qty,
            order_type=kind,
            price=100.0 if priced else None,
            stop_price=100.0 if kind == "stop_limit" else None,
            exchange=given.exchange,
        )
        made.passed.clear()
        made.refused.clear()
        await made.bus.publish(event)
        expected = old_refusal(accepted, given.exchange, event)
        refused += bool(expected)
        if made.refused != ([expected] if expected else []) or (
            len(made.passed) != (not expected)
        ):
            different.append((kind, symbol, qty, side, made.refused, expected))
    total = len(KINDS) * len(SYMBOLS) * len(QUANTITIES) * 4
    assert 0 < refused < total
    assert different == []


async def _quote(symbol: str) -> float:
    return 100.0


def test_the_exemptions_and_the_default_rules_are_as_before() -> None:
    assert {
        key: is_flag_exempt(key[2], broker_type=key[0], trading_mode=key[1])
        for key in OLD_EXEMPT
    } == OLD_EXEMPT
    for broker_type, rules in OLD_RULES.items():
        given = account("mock")
        given.broker_type = broker_type
        assert resolve_effective_rules(given, None) == rules


def test_the_domestic_presets_are_as_before() -> None:
    fees = (Decimal("0.00015"), Decimal("0.00195"))
    all_day = ("Asia/Seoul", "00:00", "23:59", *fees, Decimal("0"))
    assert {
        name: (
            *(preset.exchange, preset.currency, preset.timezone),
            *(preset.trading_hours_start, preset.trading_hours_end),
            *(preset.buy_commission_rate, preset.sell_commission_rate),
            preset.market_order_reserve_buffer_rate,
            *(preset.default_account_id, preset.default_name),
            tuple(preset.required_credentials),
        )
        for name, preset in BROKER_PRESETS.items()
        if name in DOMESTIC
    } == {
        "test": ("TEST", "KRW", *all_day, "test", "테스트", ("app_key", "app_secret")),
        "mock": ("TEST", "KRW", *all_day, "mock", "모의", ()),
        "kis-domestic": (
            *("KRX", "KRW", "Asia/Seoul", "09:00", "15:30", *fees, Decimal("0.005")),
            *("domestic", "국내 주식", ("app_key", "app_secret", "account_no")),
        ),
    }
