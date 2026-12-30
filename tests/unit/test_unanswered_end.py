"""모르는 주문의 끝이 바꾸는 것은 기록과 알림과 조회뿐이다 (#3945 V3, 스펙 18 4.7절).

표는 ``_unanswered_table.py`` 이고, 고치기 전의 소스로 뜬 것과 칸마다 나란히 견준다.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.unit._stop_limit_rig import COST
from tests.unit._unanswered_rig import GONE, TITLE
from tests.unit._unanswered_table import CELLS, LEDGER, table, unpacked

BEFORE = Path(__file__).resolve().parents[1] / "fixtures/unanswered_table_before.json"
FOUND = "error: 찾지 못해 끝낸 주문의 체결이 나타남 — 직접 확인 필요"
UNCLEAR = "error: 접수 여부를 모르는 주문과 맞는 주문을 가르지 못함 — 직접 확인 필요"
STUCK = {
    "그 날에 같은 종목의 번호 없는 체결",
    "그 날에 종목을 모르는 번호 없는 체결",
    "그 날에 체결을 모르는 행",
}
"스스로 끝나지 않는 모름의 전부(받아들이는 대가)."


FIXED = [name for name in LEDGER if name not in ("reserved", "budget")]
"""예약은 기록이 남은 동안 묶인다(이 표는 회수를 돌리지 않는다). 그 밖의 장부는 같다."""
OVERDUE = {"본 조회만 번호 없는 체결": {"UNREAD"}}
"""날을 넘긴 뒤의 본 조회에 번호 없는 체결이 있어 읽은 폴의 기한이 지난 길(#4000).
매수는 번호 없는 체결의 까닭이 이미 막는다."""


async def test_only_the_record_the_notices_and_the_queries_differ(
    tmp_path: Path,
) -> None:
    before = unpacked(json.loads(BEFORE.read_text(encoding="utf-8")))
    now = await table(tmp_path, CELLS)
    assert now.keys() == before.keys()
    for cell, seen in now.items():
        for old, new in zip(before[cell], seen, strict=True):
            where = (cell, old["when"])
            assert {n: old[n] for n in FIXED} == {n: new[n] for n in FIXED}, where
            bound = "매수" in cell and new["record"] and new["budget"]
            stopped = "끝남" in new["record"] and old["when"] == "정지 뒤의 폴"
            held = COST if bound and not stopped else 0.0
            extra_held = sum(new["reserved"]) - sum(old["reserved"])
            assert extra_held == pytest.approx(held), where
            extra = [a for a in new["asked"] if a not in old["asked"]]
            assert all(start == end for start, end in extra), where
            assert len(new["asked"]) <= len(old["asked"]) + 3, where
            assert len(set(new["notices"])) == len(new["notices"]) or (
                old["notices"] and TITLE in old["notices"][0]
            ), where
            assert set(old["doubts"]) <= set(new["doubts"]), where
            more = set(new["doubts"]) - set(old["doubts"])
            assert more <= {"NAMELESS", "UNANSWERED"} | OVERDUE.get(
                cell.split(" / ")[0], set()
            ), where
            assert ("UNANSWERED" in more) is ("모름" in new["record"]), where
        for at in seen if "나음" in cell else ():
            healed = [[], ["끝남"]] if at["when"] == "나은 뒤" else [["모름"]]
            assert at["record"] in healed, (cell, at["when"])
        if cell.startswith("이어서 돎"):
            bound = ["끝남"] if "매수" in cell else []
            assert seen[-1]["record"] == bound, cell
        path, order, filled = [*cell.split(" / "), "", ""][:3]
        notices = [n for at in seen for n in at["notices"]]
        ended = [n for n in notices if GONE in n or n == FOUND]
        other_side = path == "그 날에 체결을 모르는 행" and "매도" in order
        stuck = path in STUCK and not other_side
        twice = ("끝낸 뒤 나타남", "끝낸 뒤 다시 띄움")
        late = path in twice and filled in ("부분 체결", "전량 체결")
        assert any(TITLE in n for n in notices), cell
        assert ("모름" in seen[-1]["record"]) is stuck, cell
        assert len(ended) == (0 if stuck else 1 + late), (cell, ended)
        assert (UNCLEAR in notices) is (stuck and "행" in path), cell
