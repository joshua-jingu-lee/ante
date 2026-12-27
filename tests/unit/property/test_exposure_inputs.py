"""총 노출의 입력의 식의 성질 (#3955).

고치기 전의 식이 거부하는 매수는 고친 뒤에도 거부된다. 고치기 전의 식은 여기에 따로
적는다. 총 자산은 0과 음수를 섞고 외부 평가액은 0 이상이다.
"""

from __future__ import annotations

import math
from datetime import UTC
from typing import Any

from hypothesis import example, given
from hypothesis import strategies as st

from ante.account.models import TradingMode
from ante.core import clock
from ante.rule.base import RuleContext, RuleResult
from ante.rule.global_rules import TotalExposureLimitRule
from ante.treasury.treasury import Treasury

_AMOUNTS = st.floats(0.0, 1e13, allow_subnormal=False)
_TOTALS = st.one_of(
    st.sampled_from([0.0, -1.0, 1.0]),
    st.floats(-1e13, 1e13, allow_subnormal=False),
)
_PERCENTS = st.floats(0.0, 1.0, allow_subnormal=False)
_CAPS = st.one_of(st.just(math.inf), _AMOUNTS)
_ORDERS = st.floats(1e-3, 1e12, allow_subnormal=False)


def _treasury(eval_amount: float, total: float, external: float, pair: Any) -> Treasury:
    made: Any = Treasury(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        account_id="acc1",
        trading_mode=TradingMode.LIVE,
    )
    made._sync_interval_seconds = 300
    made._eval_amount, made._total_evaluation = eval_amount, total
    made._external_eval_amount = external
    made._whole_sync = (clock.monotonic(), clock.now(UTC), pair[1], pair[0], 0.0, None)
    return made  # type: ignore[no-any-return]


def _refused_before(
    exposure: float, total: float, order: float, percent: float, cap: float
) -> bool:
    """고치기 전의 판정: 총 자산이 양수일 때만 견준다."""
    return total > 0 and exposure + order > min(cap, total * percent)


@given(
    eval_amount=_AMOUNTS,
    total=_TOTALS,
    external=_AMOUNTS,
    pair_eval=_AMOUNTS,
    pair_total=_TOTALS,
    order=_ORDERS,
    percent=_PERCENTS,
    cap=_CAPS,
)
@example(9.0, 100.0, 0.0, 1.0, 0.0, 9.0, 0.1, math.inf)
@example(9.0, 100.0, 0.0, 1.0, -5.0, 9.0, 0.1, math.inf)
@example(1.0, 100.0, 5.0, 9.0, 200.0, 10.0, 0.1, math.inf)
def test_a_refusal_before_is_a_refusal_now(
    eval_amount: float,
    total: float,
    external: float,
    pair_eval: float,
    pair_total: float,
    order: float,
    percent: float,
    cap: float,
) -> None:
    treasury = _treasury(eval_amount, total, external, (pair_eval, pair_total))
    found = treasury.get_exposure_inputs()
    assert found.unavailable == ""
    assert found.total_exposure >= eval_amount - external
    assert found.total_exposure >= pair_eval - external
    assert (found.total_asset > 0) is (total > 0 or pair_total > 0)
    if total > 0:
        assert 0 < found.total_asset <= total
    rule = TotalExposureLimitRule(
        "exposure",
        {
            "type": "total_exposure_limit",
            "max_exposure_percent": percent,
            "max_exposure_amount": cap,
        },
    )
    now = rule.evaluate(
        RuleContext(
            account_id="acc1",
            side="buy",
            quantity=1.0,
            current_price=order,
            total_exposure=found.total_exposure,
            total_asset=found.total_asset,
            exposure_unavailable=found.unavailable,
        )
    )
    if _refused_before(eval_amount - external, total, order, percent, cap):
        assert now.result is RuleResult.REJECT
