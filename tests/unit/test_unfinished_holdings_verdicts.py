"""보유가 끝까지 오지 않는 동안의 규칙의 판정이 고치기 전과 같다 (#3933, #3955).

규칙 셋(미실현 손실, 총 노출, 포지션 크기)의 격자를 실제 룰 엔진과 자금과 국내 어댑터로
태워 고치기 전의 소스에서 뜬 표(``unfinished_holdings_before``)와 글자까지 견준다.
총 노출만 온전한 동기화의 짝과 기한을 따라 새로 거부되는 때가 있다(``newly_blocked``).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from ante.core import clock
from tests.conftest import ManualClock
from tests.unit._holdings_verdicts import CELLS, PERIODS, RULES, WHOLE, Cell, table
from tests.unit._stop_limit_rig import TEN
from tests.unit._unfinished_rig import (
    KEY_NOT_TEXT,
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


NO_PAIR_YET = "직전의 온전한 동기화가 없고 첫 동기화가 오기 전"
NEVER_A_PAIR = "직전의 온전한 동기화가 없고, 요청의 실패와 같은 꼴이 이어짐"
PAST_THE_DEADLINE = "요청의 실패와 같은 꼴이 이어져 두 주기를 넘음"
NEWLY_BLOCKED = {
    NO_PAIR_YET: {0},
    NEVER_A_PAIR: set(PERIODS),
    PAST_THE_DEADLINE: {3, 5},
}
"총 노출의 매수가 새로 거부되는 칸의 이름과 때 (#3955)."


def newly_blocked(rule: str, shape: str, cell: Cell) -> set[int]:
    """그 칸에서 새로 거부되는 때. 총 노출의 룰만이다."""
    if rule != "exposure":
        return set()
    prior = cell[0]
    if shape == KEY_NOT_TEXT:
        return NEWLY_BLOCKED[PAST_THE_DEADLINE if prior else NEVER_A_PAIR]
    return set() if prior else NEWLY_BLOCKED[NO_PAIR_YET]


def expected(rule: str, shape: str, cell: Cell, was: str) -> str:
    blocked = newly_blocked(rule, shape, cell)
    return "".join(
        "x" if period in blocked else letter
        for period, letter in zip(PERIODS, was, strict=True)
    )


@pytest.mark.parametrize("rule", RULES)
@pytest.mark.parametrize("shape", [WHOLE, *SHAPES, *UNSAID, NEXT_KEY_NOT_TEXT])
async def test_no_verdict_changed(
    tmp_path: Path, hand: ManualClock, rule: str, shape: str
) -> None:
    """매수의 판정이 이름 있는 칸을 빼고 같고 매도는 모든 칸에서 나간다.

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
        if expected(rule, shape, cell, was) != after
    ]
    assert different == []


def test_the_table_before_is_whole_and_can_show_both_changes() -> None:
    assert set(BEFORE) == {(r, s) for r in RULES for s in (WHOLE, *SHAPES)}
    for (rule, _), row in BEFORE.items():
        cells = row.split()
        assert len(cells) == len(CELLS)
        assert {len(cell) for cell in cells} == {len(PERIODS)}
        assert ("x" in row, "o" in row) == (rule != "size_wide", rule != "size")
