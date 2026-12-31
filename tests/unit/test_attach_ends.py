"""답을 잃은 주문은 그 행으로 붙기 전에는 고치기 전의 모르는 주문과 같다 (#3945).

표는 ``_attach_ends.py`` 이고, 고치기 전의 소스로 뜬 것과 칸의 때마다 나란히 견준다.
다른 것은 붙은 뒤이고, 붙은 칸은 행이 보인 칸뿐이다.
"""

from __future__ import annotations

import json
from collections import Counter
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from tests.unit._attach_ends import (
    ALONE,
    CELLS,
    FAKES,
    TRACKED,
    TWIN,
    table,
    unpacked,
)
from tests.unit._unseen_ends import (
    ENDS,
    NEVER,
    NEXT_DAY,
    SAME_DAY,
    SHAPES,
    STEPS,
    WHENS,
)

BEFORE = Path(__file__).resolve().parents[1] / "fixtures/attach_ends_before.json"
COST = 10001.5
ENDED = "접수 여부를 모르던 주문을 내역에서 찾지 못해 끝냄"
ATTACHED = "접수 여부를 모르던 주문을 내역에서 찾아 붙임"
VISIBLE = {NEVER: len(STEPS), SAME_DAY: 3, NEXT_DAY: 5}
"그 주문의 행이 처음 온 폴의 자리."


def weaker(cell: str, was: dict[str, Any], now: dict[str, Any]) -> list[str]:
    """고치기 전보다 이르게 열리거나 풀리거나 조용하거나 두 번 든 것."""
    beside, *_, when = cell.split(" / ")
    first = 0 if beside == TWIN else VISIBLE[when]
    found: list[str] = []
    old, new, due = Counter[str](), Counter[str](), Counter[str]()
    attached = False
    for i, (before, after) in enumerate(zip(was["seen"], now["seen"], strict=True)):
        at = STEPS[i]
        attached |= ATTACHED in after["told"]
        new.update(after["told"])
        if attached and i < first:
            found.append(f"{at}: 보이지 않는 행에 붙음")
        if attached and ENDED in after["told"] and beside != TWIN:
            found.append(f"{at}: 붙은 뒤의 끝")
        if after["booked"] and not attached:
            found.append(f"{at}: 붙기 앞의 체결")
        if after["booked"] > (max(now["real"], 4.0) if beside == TWIN else now["real"]):
            found.append(f"{at}: 두 번 든 체결")
        if not attached and not after["gone"]:
            if after["held"] < before["held"] - 1:
                found.append(f"{at}: 이르게 풀린 예약")
            if before["shut"] and not after["shut"]:
                found.append(f"{at}: 이르게 열린 관문")
            if before["rests"] and not after["rests"]:
                found.append(f"{at}: 이르게 고칠 수 있는 대사")
            if due - new:
                found.append(f"{at}: 조용함")
        if beside == TWIN and not after["gone"]:
            if after["whole"] > now["real"] + 4.0:
                found.append(f"{at}: 두 주문의 체결보다 많이 든 체결")
            if after["held"] < before["held"] - COST * after["orders"] - 1:
                found.append(f"{at}: 다른 주문의 이르게 풀린 예약")
            if i < VISIBLE[when] and before["shut"] and not after["shut"]:
                found.append(f"{at}: 다른 주문이 남았는데 열린 관문")
        old.update(before["told"])
        due = Counter(old)
    ends = [side["seen"][-1]["book"] == side["broker"] for side in (was, now)]
    if ends == [True, False]:
        found.append("장부가 증권사와 어긋남")
    return found


def attached(now: dict[str, Any]) -> bool:
    return any(ATTACHED in at["told"] for at in now["seen"])


FOUND = {
    *product(("일부 체결", "전부 체결"), {*ENDS} - {"봇의 삭제"}, (SAME_DAY,)),
    *product(("열림",), {*ENDS} - {"봇의 삭제", "사람의 취소"}, (SAME_DAY,)),
}
PATHS: dict[str, set[tuple[str, ...]]] = {
    "": FOUND,
    "해외 실전, 근거 없음": set(),
    "해외 모의": set(),
    TRACKED: {path for path in FOUND if path[0] == "일부 체결"},
    TWIN: {*product(("없는 주문", "열림", "일부 체결"), ENDS, WHENS)},
}
"""고치기 전에는 끝내던 주문이 붙는 (사실, 끝의 길, 보인 때)의 전부. 조건이 같은 추적된
주문이 있으면 체결 없는 행에는 붙지 않는다. 같은 봇의 답을 잃은 둘은 행 하나를 먼저 보낸
주문이 갖는다."""


@pytest.mark.parametrize("shape", [*SHAPES, *FAKES, TRACKED, TWIN])
async def test_an_unattached_order_is_never_weaker_than_an_unknown_one(
    tmp_path: Path, shape: str
) -> None:
    before = unpacked(json.loads(BEFORE.read_text(encoding="utf-8")))
    start = f"{shape} / " if shape in (TRACKED, TWIN) else f"{ALONE} / {shape} / "
    cells = [cell for cell in CELLS if cell.startswith(start)]
    now = await table(tmp_path, cells)
    wrong = {c: w for c in cells if (w := weaker(c, before[c], now[c]))}
    assert wrong == {}
    paths = {tuple(c.split(" / ")[-3:]) for c in cells if attached(now[c])}
    assert paths == PATHS[shape if shape in PATHS else ""]
