"""풀 차례가 실패한 모르는 매수의 예약도 전보다 일찍 풀리지 않는다 (#3945 V4).

표는 ``_release_turns.py`` 이고, 고치기 전의 소스로 뜬 것과 칸마다 나란히 견준다. 자금이
예약을 푸는 길을 부르는 자리가 그 차례들뿐인 것은
``contracts/test_treasury_in_submission.py`` 가 잠근다.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.unit._release_turns import (
    CELLS,
    CUT,
    DEAD,
    DELETE,
    UNTRACKED,
    table,
)
from tests.unit._reservation_table import unpacked

BEFORE_CHANGE = (
    Path(__file__).resolve().parents[1] / "fixtures/release_turns_before.json"
)
TOLD = ("답 없음", CUT)
"실패의 통보가 있던 제출의 끝. 풀 차례는 실패의 처리다."
UNTOLD = (UNTRACKED, DEAD)
"실패의 통보 없이 모르게 된 제출의 끝. 풀 차례는 봇 정지의 회수다."


async def test_a_failed_turn_frees_no_buy_whose_fill_was_seen(tmp_path: Path) -> None:
    """체결된 주문이다. 풀 차례가 실패해도 정지나 삭제의 앞에는 풀리지 않는다."""
    before = unpacked(json.loads(BEFORE_CHANGE.read_text(encoding="utf-8")))
    now = await table(tmp_path, CELLS, unrevived=(*TOLD, *UNTOLD))
    assert now.keys() == before.keys()
    for cell, seen in now.items():
        ending, turn, when, fault, after = cell.split(" / ")
        for was, at in zip(before[cell], seen, strict=True):
            assert at["when"] == was["when"]
            if at["record"] == ["모름"] and turn != DELETE:
                assert at["reserved"] > 0, (cell, at["when"])
            assert at["reserved"] >= was["reserved"], (cell, at["when"])
