"""열린 차단기가 매도와 취소를 막는 것은 주문의 길이 방금 실패했을 때뿐이다 (#4010).

스펙 broker-adapter 10의 「매도와 취소의 입구」의 짝이다. 표는 ``_breaker_entry.py``
이고 고치기 전의 소스에서 뜬 것과 나란히 견준다.
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from tests.unit._breaker_entry import (
    BEFORE,
    BUSY,
    GONE,
    LIMITED,
    NEXT,
    ONCE,
    OPENED,
    PASSING,
    PRIORS,
    RECOVERY,
    SELL_STOP,
    TOKEN,
    TOKEN_LATER,
    Cell,
    Told,
    table,
    unpack,
)


def _before_the_cell(cell: Cell) -> Told:
    told = Told()
    for step in PRIORS[cell.prior]:
        if isinstance(step, float):
            told.now += step
        else:
            told.see(*step, passed=False)
    told.now += cell.wait
    return told


def _sends(kind: str, answer: str) -> int:
    """지나간 요청이 나가는 수. 답이 없으면 한 번이고, 다시 보낼 거부는 상한까지다."""
    if answer in (TOKEN, TOKEN_LATER):
        return 0
    again = answer in (BUSY, LIMITED) or (answer == GONE and kind != SELL_STOP)
    return 4 if again and kind != ONCE else 1


async def test_only_the_sells_and_cancels_that_pass_differ_from_before() -> None:
    """앞의 실패와 때와 요청과 답의 곱에서, 표가 지나가게 한 칸만 고치기 전과 다르다."""
    logging.disable(logging.CRITICAL)
    try:
        now = await table()
    finally:
        logging.disable(logging.NOTSET)
    before = unpack(BEFORE.read_text(encoding="utf-8"))
    assert now.keys() == before.keys()
    passed: Counter[str] = Counter()
    kept: Counter[str] = Counter()
    for cell, (ends, turns) in now.items():
        was_ends, was_turns = before[cell]
        assert turns == was_turns, cell
        told = _before_the_cell(cell)
        for kind, was, after in zip((cell.kind, *NEXT), was_ends, ends, strict=True):
            shown = f"{cell} {kind}: {was} → {after}"
            assert after[4:] == was[4:], shown
            shut = was[3].startswith(OPENED)
            passes = shut and kind in PASSING and not told.lately
            if passes:
                closed = before[Cell("없음", 0.0, kind, cell.answer)][0][0]
                assert after[:4] == [_sends(kind, cell.answer), *closed[1:4]], shown
                passed[kind] += 1
            else:
                assert after == was, shown
                if shut and kind in PASSING:
                    kept[kind] += 1
            if not shut or passes:
                told.see(kind, cell.answer, passed=passes)
    assert set(passed) == set(kept) == set(PASSING)
    alone = [c for c in now if c.prior == "조회만" and c.kind in PASSING]
    shut = [c for c in alone if c.wait < RECOVERY]
    assert [_kept(before[c]) for c in shut] == [True] * len(shut)
    assert not any(_kept(now[c]) for c in alone), "조회만 실패해 막힌 매도와 취소"


def _kept(found: list[Any]) -> bool:
    return bool(found[0][0][3].startswith(OPENED))
