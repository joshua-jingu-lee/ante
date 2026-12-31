"""되살린 주문은 그 행이 보이기 전에는 고치기 전의 모르는 주문과 같다 (#3945).

표는 ``_unseen_ends.py`` 이고, 고치기 전의 소스로 뜬 것과 칸의 때마다 나란히 견준다.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from tests.unit._unseen_ends import (
    CELLS,
    CUT_CELLS,
    NEVER,
    NEXT_DAY,
    REVISED_CELLS,
    SAME_DAY,
    SHAPES,
    STEPS,
    cut_table,
    revised_table,
    table,
    unpacked,
)

BEFORE = Path(__file__).resolve().parents[1] / "fixtures/unseen_ends_before.json"
NOT_FOUND = "접수 여부를 모르던 주문을 내역에서 찾지 못해 끝냄"
VISIBLE = {NEVER: len(STEPS), SAME_DAY: 3, NEXT_DAY: 5}
"그 행이 처음 온 폴의 자리."


def weaker(cell: str, was: dict[str, Any], now: dict[str, Any]) -> list[str]:
    """고치기 전보다 이르게 열리거나 풀리거나 조용하거나 두 번 든 것."""
    first = VISIBLE[cell.rsplit(" / ", 1)[1]]
    real, found = now["real"], []
    old, new = Counter[str](), Counter[str]()
    due, ended = Counter[str](), False
    for i, (before, after) in enumerate(zip(was["seen"], now["seen"], strict=True)):
        at = STEPS[i]
        settled = i >= first and after["booked"] == real
        if after["booked"] > real:
            found.append(f"{at}: 두 번 든 체결")
        if not settled and not after["gone"] and not before["gone"]:
            if after["reserved"] < before["reserved"] - 1:
                found.append(f"{at}: 이르게 풀린 예약")
            if before["shut"] and not after["shut"]:
                found.append(f"{at}: 이르게 열린 관문")
            if before["rests"] and not after["rests"]:
                found.append(f"{at}: 이르게 고칠 수 있는 대사")
        new.update(after["told"])
        ended |= NOT_FOUND in after["told"]
        if ended and after["booked"]:
            found.append(f"{at}: 끝냈다고 알린 뒤 든 체결")
        if (i < first or after["booked"] != real) and due - new:
            found.append(f"{at}: 조용함")
        old.update(before["told"])
        due = Counter(old)
    ends = [side["seen"][-1]["book"] == side["broker"] for side in (was, now)]
    if ends == [True, False]:
        found.append("장부가 증권사와 어긋남")
    return found


def longer(was: dict[str, Any], now: dict[str, Any]) -> int:
    """고치기 전에는 열렸는데 막힌 때의 수."""
    pairs = zip(was["seen"], now["seen"], strict=True)
    return sum(not b["shut"] and a["shut"] and not a["gone"] for b, a in pairs)


@pytest.mark.parametrize("shape", SHAPES)
async def test_an_unseen_order_is_never_weaker_than_an_unknown_one(
    tmp_path: Path, shape: str
) -> None:
    before = unpacked(json.loads(BEFORE.read_text(encoding="utf-8")))
    cells = [cell for cell in CELLS if cell.startswith(f"{shape} / ")]
    now = await table(tmp_path, cells)
    wrong = {c: w for c in cells if (w := weaker(c, before[c], now[c]))}
    assert wrong == {}


def spent_early(was: dict[str, Any], now: dict[str, Any]) -> list[str]:
    """끊긴 목록의 체결이 그만큼보다 많이 풀거나, 거부되던 매수를 통과시킨 것."""
    found = []
    if now["bought"] and not was["bought"]:
        found.append("거부되던 매수가 통과함")
    for n, (before, after) in enumerate(zip(was["seen"], now["seen"], strict=True)):
        held, free, booked, unknown = after
        if booked > now["real"]:
            found.append(f"{n}: 두 번 든 체결")
        if free < 0:
            found.append(f"{n}: 음수가 된 가용")
        if unknown and free > before[1] + 1:
            found.append(f"{n}: 그만큼보다 많이 풀린 예약")
        if unknown and abs(held + booked * 1000.15 - before[0]) > 1:
            found.append(f"{n}: 남은 예약이 체결되지 않은 몫이 아님")
    return found


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_fill_of_a_broken_list_settles_only_itself(
    tmp_path: Path, shape: str
) -> None:
    """끝난 주문이어도 남은 예약은 행이 온전한 목록에 보인 뒤에 푼다."""
    before = json.loads(BEFORE.read_text(encoding="utf-8"))["cut"]
    cells = [cell for cell in CUT_CELLS if cell.startswith(f"{shape} / ")]
    now = await cut_table(tmp_path, cells)
    wrong = {c: w for c in cells if (w := spent_early(before[c], now[c]))}
    assert wrong == {}


async def test_a_revision_waits_until_the_row_is_shown(tmp_path: Path) -> None:
    """보이기 전에는 고치기 전과 같은 거부이고, 보인 뒤에는 추적된 주문과 같다."""
    before = json.loads(BEFORE.read_text(encoding="utf-8"))["revised"]
    now = await revised_table(tmp_path, REVISED_CELLS)
    plain = await revised_table(tmp_path, REVISED_CELLS, tracked=True)
    unseen = {c: one["unseen"] for c, one in now.items()}
    assert unseen == {c: one["unseen"] for c, one in before.items()}
    assert not any(sent for sent, _ in unseen.values())
    shown = {c: one["seen"] for c, one in now.items()}
    assert shown == {c: one["seen"] for c, one in plain.items()}
    assert any(sent for sent, _ in shown.values())
