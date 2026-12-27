"""전결의 예산 한도는 원화의 금액이다: 임의의 통화와 금액에서 본다 (#3924).

기동이 주입하는 할당의 읽기와 평가기를 그대로 쓰고 자금만 가짜로 둔다. 전결이면 통화는
글자 그대로 ``KRW`` 이고, 통화가 ``KRW`` 이면 판정은 고치기 전의 판정의 사본과 같다.
"""

from __future__ import annotations

import asyncio
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from hypothesis import event, given
from hypothesis import strategies as st

from ante.approval.auto_approve import AutoApproveEvaluator
from tests.unit import test_auto_approve_currency as fixed

_NEAR = ["KRW", "krw", "Krw", "KRW ", " KRW", "KRW\n", "KRW\x00", "KRWT", "USD", ""]
_other = st.sampled_from(_NEAR) | st.text(max_size=5) | st.none()
_currencies = st.booleans().flatmap(lambda krw: st.just("KRW") if krw else _other)
_amounts = st.integers(min_value=0, max_value=10**9) | st.floats(
    min_value=0, max_value=1e9
)
_deltas = st.sampled_from([0, 1, -1, fixed.LIMIT, -fixed.LIMIT, fixed.LIMIT + 1])
_near = (_deltas | st.integers(-fixed.LIMIT, fixed.LIMIT)).map(lambda d: ("near", d))

Wired = tuple[AutoApproveEvaluator, fixed.FakeTreasuries]


@pytest.fixture(scope="module")
def wired() -> Wired:
    treasuries = fixed.FakeTreasuries()
    with tempfile.TemporaryDirectory() as tmp:
        evaluator = asyncio.run(
            fixed.wired_evaluator(Path(tmp), treasuries, True, fixed.LIMIT)
        )
    return evaluator, treasuries


@given(
    currency=_currencies,
    allocated=st.none() | _amounts,
    asked=_near | _near | _amounts,
    enabled=st.sampled_from([True, True, True, False]),
    limit=st.sampled_from([fixed.LIMIT, fixed.LIMIT, 10**12, 1, 0]),
)
def test_auto_approval_implies_krw(
    wired: Wired,
    currency: str | None,
    allocated: float | None,
    asked: Any,
    enabled: bool,
    limit: int,
) -> None:
    """전결이면 통화는 정확히 ``KRW`` 이고, 원화의 판정은 고치기 전과 같다."""
    evaluator, treasuries = wired
    amount = (allocated or 0) + asked[1] if isinstance(asked, tuple) else asked
    treasuries.currency = currency
    treasuries.allocated = allocated
    config = replace(evaluator.config, enabled=enabled, budget_change_max=limit)
    verdict = asyncio.run(
        replace(evaluator, config=config).should_auto_approve(
            "budget_change",
            {"account_id": fixed.ACCOUNT, "bot_id": fixed.BOT, "amount": amount},
        )
    )
    event(f"krw={currency == 'KRW'} verdict={verdict}")
    old = fixed.old_verdict(enabled, limit, allocated, amount)
    assert verdict is (old and currency == "KRW")
