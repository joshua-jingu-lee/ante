"""겹친 행이 있는 보유의 잔고의 동기화가 매수의 판정을 느슨하게 하지 않는다 (#3958).

틀과 축은 ``_overlapped_sync_table`` 에 있다. ``raw`` 는 받은 행을 그대로 셈하던 앞의
동작이다.
"""

from __future__ import annotations

from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.trade.position import PositionHistory
from ante.treasury.treasury import Treasury
from tests.unit._overlapped_sync_table import CELLS, FREED, OUT, Cell, seen

NEAR = 1e-6


def _kind(name: str) -> list[Cell]:
    return [cell for cell in CELLS if cell[0] == name]


@pytest.mark.parametrize("kind", ["split", "stale", "repeat"])
def test_the_exposure_is_not_below_the_one_before_nor_the_real_one(kind: str) -> None:
    """216칸씩. 총 노출은 앞보다도 실제보다도 작지 않고, 총 자산은 앞보다 크지 않다."""
    under = 0
    for cell in _kind(kind):
        now, before = seen(cell), seen(cell, raw=True)
        assert now.blocked == before.blocked == ""
        assert now.exposure >= before.exposure - NEAR, cell
        assert now.exposure >= now.actual - NEAR, cell
        assert now.total == before.total
        under += before.exposure < before.actual - NEAR
    assert under == (0 if kind == "split" else 108)


@pytest.mark.parametrize("kind", ["split", "stale"])
def test_the_summary_and_the_snapshot_stay_what_they_were(kind: str) -> None:
    """값이 다른 겹친 행이면 요약과 스냅샷과 미할당이 앞과 글자까지 같다."""
    for cell in _kind(kind):
        now, before = seen(cell), seen(cell, raw=True)
        for name in ("outside", "own", "snapshot", "unallocated"):
            assert getattr(now, name) == getattr(before, name), (cell, name)


def test_a_repeated_row_is_valued_once() -> None:
    """같은 행의 되풀이는 요약과 스냅샷에서도 하나이고, 실제와 같다."""
    for cell in _kind("repeat"):
        now = seen(cell)
        freed = 4.0 * cell[3] if cell[5] else 0.0
        assert now.exposure == now.actual, cell
        assert now.own == now.snapshot == now.actual - freed, cell


def test_the_excess_is_the_doubtful_outside_holding() -> None:
    """앞보다 커지는 크기는 값이 다르게 두 번 온 외부 종목의 평가액까지다."""
    for cell in [*_kind("split"), *_kind("stale")]:
        now, before = seen(cell), seen(cell, raw=True)
        grown = now.exposure - before.exposure
        if cell[1] not in (OUT, FREED) or (cell[1] == FREED and cell[5]):
            assert grown == pytest.approx(0.0), cell
        else:
            assert 0.0 < grown <= now.outside + NEAR, cell


def test_two_spellings_with_different_values_are_doubtful_too() -> None:
    """한 목록에 두 표기로 다르게 온 외부 종목도 총 노출에서 외부로 빼지 않는다."""
    made: Any = Treasury(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        account_id="acc",
        trading_mode=TradingMode.LIVE,
    )
    ledger = PositionHistory(None)  # type: ignore[arg-type]
    made._eval_amount, made._external_eval_amount = 20_000.0, 9_000.0
    made._outside = (ledger, [("660", 5_000.0), ("000660", 3_000.0), ("X", 1_000.0)])
    assert made.get_exposure_inputs().total_exposure == 19_000.0
