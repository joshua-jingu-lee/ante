"""규칙의 한도의 속성 테스트 (#3765).

한도를 줄이면 통과하는 매수의 집합이 늘지 않고(0을 포함한다), 한도 0은 크기가 있는
매수를 모두 거부하며, 매도는 어떤 한도에서도 통과한다.
"""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from ante.eventbus import EventBus
from ante.rule.base import RuleContext, RuleResult
from ante.rule.engine import RuleEngine

LIMITS = {
    "position_size": ("max_position_percent", "max_position_amount", 0.10),
    "total_exposure_limit": ("max_exposure_percent", "max_exposure_amount", 0.20),
}
"""유형마다 비율의 키, 금액의 키, 적지 않은 비율의 값."""

_ZEROS = st.sampled_from([0, 0.0, -0.0])
_PERCENTS = st.one_of(
    st.none(), _ZEROS, st.floats(1e-9, 1.0, allow_subnormal=False), st.just(1)
)
_AMOUNTS = st.one_of(
    st.none(), _ZEROS, st.floats(1e-6, 1e12, allow_subnormal=False), st.just(1)
)
_PAIRS = st.tuples(_PERCENTS, _AMOUNTS)
_SIZES = st.floats(1e-3, 1e6, allow_subnormal=False)
_HELD = st.one_of(st.just(0.0), _SIZES)
_BASES = st.floats(1.0, 1e12, allow_subnormal=False)
_KINDS = pytest.mark.parametrize("kind", LIMITS)

Pair = tuple[float | None, float | None]


def _passes(kind: str, limits: Pair, side: str = "buy", **kw: float) -> bool:
    percent_key, amount_key, _ = LIMITS[kind]
    config: dict[str, Any] = {"type": kind}
    for key, value in zip((percent_key, amount_key), limits, strict=True):
        if value is not None:
            config[key] = value
    engine = RuleEngine(EventBus(), account_id="acc1")
    engine.load_rules_from_config([config])
    base = kw["base"]
    context = RuleContext(
        bot_id="bot1",
        account_id="acc1",
        strategy_id="s1",
        symbol="005930",
        side=side,
        quantity=kw["quantity"],
        current_price=kw["price"],
        current_position=kw["held"],
        total_exposure=kw["held"] * kw["price"],
        bot_allocated_budget=base,
        total_asset=base,
    )
    return engine.evaluate(context).overall_result is RuleResult.PASS


def _effective(kind: str, limits: Pair) -> tuple[float, float]:
    percent, amount = limits
    return (
        LIMITS[kind][2] if percent is None else percent,
        float("inf") if amount is None else amount,
    )


@_KINDS
@given(
    first=_PAIRS, second=_PAIRS, quantity=_SIZES, price=_SIZES, held=_HELD, base=_BASES
)
@example(
    first=(0, None), second=(0.5, None), quantity=1.0, price=1e3, held=0.0, base=1e3
)
def test_a_smaller_limit_never_passes_more(
    kind: str,
    first: Pair,
    second: Pair,
    quantity: float,
    price: float,
    held: float,
    base: float,
) -> None:
    """두 꼴의 한도마다 작은 쪽을 골라 만든 꼴이 통과시키면 두 꼴 모두 통과시킨다."""
    lower = tuple(
        min(a, b)
        for a, b in zip(_effective(kind, first), _effective(kind, second), strict=True)
    )
    smaller: Pair = (lower[0], None if lower[1] == float("inf") else lower[1])
    order = {"quantity": quantity, "price": price, "held": held, "base": base}
    if _passes(kind, smaller, **order):
        assert _passes(kind, first, **order)
        assert _passes(kind, second, **order)


@_KINDS
@given(
    zero=_ZEROS,
    percent=_PERCENTS,
    amount=_AMOUNTS,
    on_percent=st.booleans(),
    quantity=_SIZES,
    price=_SIZES,
    held=_HELD,
    base=_BASES,
)
def test_a_zero_limit_rejects_every_buy_with_a_size(
    kind: str,
    zero: float,
    percent: float | None,
    amount: float | None,
    on_percent: bool,
    quantity: float,
    price: float,
    held: float,
    base: float,
) -> None:
    limits = (zero, amount) if on_percent else (percent, zero)
    order = {"quantity": quantity, "price": price, "held": held, "base": base}
    assert not _passes(kind, limits, **order)


@_KINDS
@given(limits=_PAIRS, quantity=_SIZES, price=_SIZES, held=_HELD, base=_BASES)
def test_a_sell_passes_under_any_limit(
    kind: str, limits: Pair, quantity: float, price: float, held: float, base: float
) -> None:
    order = {"quantity": quantity, "price": price, "held": held, "base": base}
    assert _passes(kind, limits, "sell", **order)
