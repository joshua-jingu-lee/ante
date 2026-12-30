"""대사가 미룬 종목은 대사가 다시 판정할 때까지 매수의 관문이 열리지 않는다 (#4000).

표는 ``_rested_gate.py`` 이고, 고치기 전의 소스로 뜬 것과 칸마다 나란히 견준다.
스펙 trade/03-07 「대사가 미룬 종목의 표지」.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ante.broker.unfit_fills import FillScope
from tests.unit._fill_verdicts import (
    BOT_APART,
    EXPOSURE,
    FREQUENCY,
    LOSS,
    NONE,
    SAME,
    SELL,
    SIZE,
    SYMBOL_APART,
    UNREALIZED,
)
from tests.unit._rested_gate import (
    AGAIN,
    ASKED,
    CELLS,
    DURING,
    ENDED,
    FIXED,
    GONE,
    NOTHING,
    OPEN,
    SENDING,
    UNREAD,
    UNSOLD,
    WHYS,
    table,
)

BEFORE = Path(__file__).resolve().parents[1] / "fixtures/rested_gate_before.json"
SCOPES = {
    NONE: FillScope.NONE,
    SIZE: FillScope.SYMBOL,
    UNREALIZED: FillScope.BOT,
    LOSS: FillScope.ACCOUNT,
    EXPOSURE: FillScope.ACCOUNT,
    FREQUENCY: FillScope.ACCOUNT,
}
LEAST = {
    SAME: FillScope.SYMBOL,
    SYMBOL_APART: FillScope.BOT,
    BOT_APART: FillScope.ACCOUNT,
}
"그 봇의 그 종목의 표지가 닿는 가장 좁은 범위."


def _covered(question: str, rule: str) -> bool:
    """그 표지가 막는 매수인가. 규칙마다의 범위는 ``rule-engine/06`` 의 표다."""
    return question != SELL and SCOPES[rule] >= LEAST[question]


def _wrongly(seen: dict[str, Any]) -> list[tuple[str, str, float]]:
    """통과했는데, 대사가 장부를 고쳤으면 규칙이 거부했을 매수."""
    pairs = zip(ASKED, seen["letters"], seen["fixed"], strict=True)
    return [asked for asked, now, fixed in pairs if (now, fixed) == ("o", "x")]


async def _both(folder: Path, why: str) -> list[tuple[str, dict[str, Any], Any]]:
    """그 까닭의 칸과 때마다의 고치기 전의 것과 지금의 것."""
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    assert list(before) == CELLS
    now = await table(folder, [cell for cell in CELLS if cell.startswith(f"{why} /")])
    assert len(now) == 3
    return [
        (cell, old, new)
        for cell, seen in now.items()
        for old, new in zip(before[cell], seen, strict=True)
    ]


@pytest.mark.parametrize("why", WHYS)
async def test_only_the_buys_of_a_rested_symbol_differ_from_before(
    tmp_path: Path, why: str
) -> None:
    """표지가 선 때의 그 범위의 매수만 새로 막히고, 매도와 다른 매수는 전과 같다.

    다시 판정한 대사의 뒤는 모든 칸이 전과 같다. 마지막 이력으로 쉬는 것은 새로
    쉬는 것이라 장부가 그동안 전과 다르다."""
    blocked = 0
    for cell, old, new in await _both(tmp_path, why):
        where = (cell, new["when"])
        rested = "RESTED" in new["doubts"]
        assert rested is (new["book"] != new["held"]), where
        if new["when"] == FIXED:
            assert new == old, where
        assert _wrongly(new) == [], where
        answers = zip(ASKED, old["letters"], new["letters"], strict=True)
        for (question, rule, _), was, now in answers:
            newly = rested and _covered(question, rule) and was in "ox"
            assert now == ("M" if newly else was), (*where, question, rule)
            blocked += newly
    assert bool(blocked) is (why != NOTHING)


def test_control_the_buys_passed_before() -> None:
    """고치기 전에는 대사가 쉰 뒤 다시 판정하기 앞에 통과한 매수가 있었다."""
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    passed = {
        (cell.split(" / ")[0], seen["when"])
        for cell, walked in before.items()
        for seen in walked
        if _wrongly(seen)
    }
    shut = {UNREAD, UNSOLD, NOTHING}
    assert {why for why, when in passed if when == ENDED} == set(WHYS) - shut
    assert {(GONE, DURING), (SENDING, DURING), (OPEN, AGAIN)} <= passed
    assert not [when for _, when in passed if when == FIXED]
