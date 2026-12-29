"""총 노출의 입력의 식의 성질 (#3955).

고치기 전의 식이 거부하는 매수는 고친 뒤에도 거부된다. 고치기 전의 식은 여기에 따로
적는다. 총 자산은 0과 음수를 섞고 외부 평가액은 0 이상이다.

외부 보유의 셈이 장부의 지금 상태를 읽어도(#4000) 총 노출은 동기화가 적은 외부 평가액을
그대로 뺀 앞의 셈보다 작지 않다. 앞의 셈도 여기에 따로 적는다.
"""

from __future__ import annotations

import asyncio
import math
from contextlib import nullcontext
from datetime import UTC
from typing import Any

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from ante.account.models import TradingMode
from ante.broker.exceptions import IncompleteListError
from ante.core import clock
from ante.rule.base import RuleContext, RuleResult
from ante.rule.global_rules import TotalExposureLimitRule
from ante.trade.position import PositionHistory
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


ACCOUNT, OTHER = "acc1", "acc2"
_SYMBOLS = st.sampled_from(["A", "B", "C", "D"])
_ROWS = st.lists(
    st.tuples(
        _SYMBOLS, st.one_of(_AMOUNTS, st.sampled_from([-5.0, math.nan, math.inf]))
    ),
    max_size=6,
)
_HOLDERS = st.sets(
    st.tuples(
        st.sampled_from([ACCOUNT, OTHER]), st.sampled_from(["b1", "b2"]), _SYMBOLS
    )
)
type Rows = list[tuple[str, float]]
type Holders = set[tuple[str, str, str]]


class _Broker:
    """고른 보유와 합계를 답하는 증권사."""

    purchasable_probe_symbol = "A"

    def __init__(
        self, rows: Rows, eval_amount: float, total: float, *, cut: bool, mixed: bool
    ) -> None:
        self.rows, self.eval_amount, self.total = rows, eval_amount, total
        self.cut, self.mixed = cut, mixed

    async def get_account_balance(self) -> dict[str, float]:
        return {
            "cash_d2": 1.0,
            "total_assets": self.total,
            "eval_amount": self.eval_amount,
        }

    async def get_buyable(self, symbol: str) -> dict[str, float]:
        return {}

    async def get_positions(self) -> list[dict[str, Any]]:
        received = [
            {
                "symbol": symbol,
                "quantity": 1.0 + at * self.mixed,
                "avg_price": 1.0,
                "eval_amount": value,
            }
            for at, (symbol, value) in enumerate(self.rows)
        ]
        if self.cut:
            raise IncompleteListError("cut", query="q", received=received)
        return received


class _Bus:
    async def publish(self, event: object) -> None:
        """받고 버린다."""


def _ledger(held: Holders, quantity: float) -> PositionHistory:
    made: Any = PositionHistory(None)  # type: ignore[arg-type]

    async def stored(*, account_id: str) -> list[Any]:
        return [
            position
            for (account, _), kept in made._position_cache.items()
            if account == account_id
            for position in kept.values()
        ]

    made.get_all_positions = stored
    _hold(made, held, quantity)
    return made  # type: ignore[no-any-return]


def _hold(ledger: PositionHistory, held: Holders, quantity: float) -> None:
    ledger._position_cache.clear()
    for account, bot, symbol in held:
        ledger._update_cache(bot, symbol, quantity, 1.0, account_id=account)


async def _synced(ledger: PositionHistory, broker: Any, later: float) -> Any:
    """보유까지 받은 동기화 뒤에 합계만 ``later`` 로 바뀐 실전 계좌의 자금."""
    made: Any = Treasury(
        None,  # type: ignore[arg-type]
        _Bus(),  # type: ignore[arg-type]
        account_id=ACCOUNT,
        trading_mode=TradingMode.LIVE,
    )

    async def saved() -> None:
        """저장하지 않는다."""

    made._save_state = saved
    made._sync_interval_seconds = 300
    with pytest.raises(IncompleteListError) if broker.cut else nullcontext():
        await made._do_sync(broker, ledger)
    made._eval_amount = later
    return made


def _exposure_before(treasury: Any) -> float:
    """고치기 전의 셈: 동기화가 적은 외부 평가액을 그대로 뺀다."""
    whole_eval = treasury._whole_sync[3]
    external = treasury._external_eval_amount
    return float(max(treasury._eval_amount - external, whole_eval - external))


@given(
    rows=_ROWS,
    known=_HOLDERS,
    now=_HOLDERS,
    eval_amount=_AMOUNTS,
    later=_AMOUNTS,
    total=_TOTALS,
    quantity=st.sampled_from([0.5, 1.0, 7.0]),
    cut=st.booleans(),
    mixed=st.booleans(),
)
@example([("A", 4.0)], set(), {(ACCOUNT, "b1", "A")}, 7.0, 7.0, 9.0, 0.5, False, False)
@example([("A", 4.0)], set(), {(ACCOUNT, "b1", "A")}, 7.0, 7.0, 9.0, 1.0, True, False)
@example(
    [("A", 4.0), ("B", 3.0)],
    set(),
    {(ACCOUNT, "b1", "A")},
    7.0,
    7.0,
    9.0,
    1.0,
    False,
    False,
)
@example(
    [("A", 4.0), ("A", 3.0)],
    set(),
    {(ACCOUNT, "b1", "A")},
    7.0,
    9.0,
    9.0,
    1.0,
    False,
    False,
)
@example([("A", 4.0)], set(), {(OTHER, "b1", "A")}, 4.0, 4.0, 9.0, 1.0, False, False)
@example([("A", -5.0)], set(), {(ACCOUNT, "b1", "A")}, 4.0, 4.0, 9.0, 1.0, False, False)
@example([("A", 4.0), ("A", 3.0)], set(), set(), 9.0, 9.0, 9.0, 1.0, False, True)
def test_the_exposure_is_never_below_the_count_of_the_last_sync(
    rows: Rows,
    known: Holders,
    now: Holders,
    eval_amount: float,
    later: float,
    total: float,
    quantity: float,
    cut: bool,
    mixed: bool,
) -> None:
    """동기화 때의 장부가 ``known`` 이고 지금은 ``now`` 다. ``cut`` 이면 끊긴 보유다.

    수량과 평단이 같은 행이 되풀이되면 뒤의 것 하나로 센다(#3958). ``mixed`` 면 행마다
    수량이 달라, 두 번 온 외부 종목은 외부에서 빼지 않는다.
    """
    ledger = _ledger(known, quantity)
    treasury = asyncio.run(
        _synced(ledger, _Broker(rows, eval_amount, total, cut=cut, mixed=mixed), later)
    )
    shown = treasury.get_summary(), treasury._snapshot_assets("2026-12-29")
    _hold(ledger, now, quantity)
    found = treasury.get_exposure_inputs()
    before = _exposure_before(treasury)

    mine = {symbol for account, _, symbol in known if account == ACCOUNT}
    held = {symbol for account, _, symbol in now if account == ACCOUNT}
    counted = rows if mixed else list(dict(rows).items())
    outside = [(symbol, value) for symbol, value in counted if symbol not in mine]
    named = [symbol for symbol, _ in outside]
    held |= {symbol for symbol in named if named.count(symbol) > 1}
    if not all(math.isfinite(value) for _, value in outside):
        assert found.unavailable == "balance amounts are not finite"
        return
    assert found.unavailable == ""
    assert found.total_exposure >= before
    entered = [value for symbol, value in outside if symbol in held]
    if not entered:
        assert found.total_exposure == before
    grown = sum(value for value in entered if value > 0)
    assert math.isclose(found.total_exposure, before + grown, abs_tol=1.0)
    after = treasury.get_summary(), treasury._snapshot_assets("2026-12-29")
    assert repr(after) == repr(shown)
