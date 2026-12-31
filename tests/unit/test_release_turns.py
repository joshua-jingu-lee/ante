"""모르는 매수의 예약이 전보다 일찍 풀리는 것은 풀 차례의 실패뿐이다 (#3945 V4).

표는 ``_release_turns.py`` 이고, 고치기 전의 소스로 뜬 것과 칸마다 나란히 견준다. 자금이
예약을 푸는 길을 부르는 자리가 그 차례들뿐인 것은
``contracts/test_treasury_in_submission.py`` 가 잠근다.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.unit._release_turns import (
    BEFORE,
    CELLS,
    CUT,
    DEAD,
    DELETE,
    DIES,
    FILLS,
    NOTHING,
    SAVE,
    STAYS,
    STOP,
    SUBMIT,
    SUSPEND,
    TRACKED,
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
EARLY = {
    *((e, SUBMIT, f, s) for e in TOLD for f in (SAVE, FILLS) for s in (STAYS, DIES)),
    *(
        (e, turn, f, STAYS)
        for e in UNTOLD
        for turn in (STOP, SUSPEND)
        for f in (SAVE, TRACKED, FILLS)
    ),
    *((e, DELETE, f, STAYS) for e in UNTOLD for f in (SAVE, FILLS)),
}
"""(제출의 끝, 차례, 실패한 것, 그 뒤의 서버). 고치기 전에는 풀지 못한 예약이 봇의 다음
정지까지 남았고, 지금은 끝낸 뒤 풀린다. 삭제의 것은 환수 앞의 정지의 회수에서 실패해
멈춘 삭제다. 실패의 처리는 추적 기록을 읽지 않고 체결만 읽는다."""


async def test_only_a_failed_turn_frees_earlier_than_before(tmp_path: Path) -> None:
    before = unpacked(json.loads(BEFORE_CHANGE.read_text(encoding="utf-8")))
    now = await table(tmp_path, CELLS, unrevived=(*TOLD, *UNTOLD))
    assert now.keys() == before.keys()
    early = set()
    for cell, seen in now.items():
        ending, turn, when, fault, after = cell.split(" / ")
        for was, at in zip(before[cell], seen, strict=True):
            assert at["when"] == was["when"]
            if at["record"] == ["모름"] and turn != DELETE:
                assert at["reserved"] > 0, (cell, at["when"])
            if at["reserved"] < was["reserved"]:
                assert at["record"] != ["모름"], (cell, at["when"])
                assert when == BEFORE and fault != NOTHING, cell
                early.add((ending, turn, fault, after))
    assert early == EARLY
