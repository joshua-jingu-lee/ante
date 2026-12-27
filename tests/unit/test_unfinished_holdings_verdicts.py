"""보유가 끝까지 오지 않는 동안의 규칙의 판정이 고치기 전과 같다 (#3933).

규칙 셋(미실현 손실, 총 노출, 포지션 크기)의 격자를 실제 룰 엔진과 자금과 국내 어댑터로
태워 고치기 전의 소스에서 뜬 표(``unfinished_holdings_before``)와 글자까지 견준다.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from ante.core import clock
from tests.conftest import ManualClock
from tests.unit._holdings_verdicts import CELLS, PERIODS, RULES, WHOLE, table
from tests.unit._stop_limit_rig import TEN
from tests.unit._unfinished_rig import (
    NEXT_KEY_NOT_TEXT,
    NO_KEYS,
    SHAPES,
    UNSAID,
)
from tests.unit.unfinished_holdings_before import BEFORE


@pytest.fixture
def hand() -> Iterator[ManualClock]:
    made = ManualClock(TEN)
    with clock.use_clock(made):
        yield made


@pytest.mark.parametrize("rule", RULES)
@pytest.mark.parametrize("shape", [WHOLE, *SHAPES, *UNSAID, NEXT_KEY_NOT_TEXT])
async def test_no_verdict_changed(
    tmp_path: Path, hand: ManualClock, rule: str, shape: str
) -> None:
    """매수의 판정이 칸마다 같고 매도는 모든 칸에서 나간다.

    응답이 온전하지 않다고 밝히지 않는 꼴(#3939)을 고치기 전의 소스(``b6718a10``)에서
    뜬 표는 연속 키가 없는 꼴의 표와 글자까지 같았다.
    """
    before = NO_KEYS if shape in (*UNSAID, NEXT_KEY_NOT_TEXT) else shape
    row, every_sell_left = await table(rule, shape, tmp_path, hand)
    assert every_sell_left
    different = [
        (cell, was, after)
        for cell, was, after in zip(
            CELLS, BEFORE[rule, before].split(), row.split(), strict=True
        )
        if was != after
    ]
    assert different == []


def test_the_table_before_is_whole_and_can_show_both_changes() -> None:
    assert set(BEFORE) == {(r, s) for r in RULES for s in (WHOLE, *SHAPES)}
    for (rule, _), row in BEFORE.items():
        cells = row.split()
        assert len(cells) == len(CELLS)
        assert {len(cell) for cell in cells} == {len(PERIODS)}
        assert ("x" in row, "o" in row) == (rule != "size_wide", rule != "size")
