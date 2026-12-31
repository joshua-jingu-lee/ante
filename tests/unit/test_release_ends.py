"""끝낸 매수의 예약은 마지막 물음의 뒤에만 풀리고, 고치기 전보다 이른 칸이 없다 (#3945).

표는 ``_release_ends.py`` 다. 규칙은 스펙 18 4.7절의 「예약의 끝」이다.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.unit._release_ends import (
    BOTH,
    CELLS,
    FIRST,
    KINDS,
    MINE,
    PLAIN,
    SIGHT_CELLS,
    STOPPED,
    TRACKED,
    sights,
    table,
    unpacked,
)
from tests.unit._reservation_table import DEAD
from tests.unit._unseen_ends import SHAPES

BEFORE = Path(__file__).resolve().parents[1] / "fixtures/release_ends_before.json"
NAMELESS = "번호 없는 체결"


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("kind", KINDS)
async def test_no_reservation_is_freed_earlier_than_before(
    tmp_path: Path, kind: str, shape: str
) -> None:
    """이르게 풀린 예약, 달라진 매수의 관문, 달라진 장부가 0이다. 늦어지는 것은 끝낸
    모르는 주문뿐이고, 처음부터 추적된 주문은 때마다 같다."""
    before = unpacked(json.loads(BEFORE.read_text(encoding="utf-8"))["ends"])
    cells = [cell for cell in CELLS if cell.startswith(f"{kind} / {shape} / ")]
    now = await table(tmp_path, cells)
    later = 0
    for cell in cells:
        steps = [*zip(before[cell]["held"], now[cell]["held"], strict=True)]
        assert all(new[0] >= old[0] for old, new in steps), cell
        assert all(new[1:] == old[1:] for old, new in steps), cell
        later += any(new[0] > old[0] for old, new in steps)
    if kind == TRACKED:
        assert later == 0


def _stays(ending: str, sight: str, when: str, way: str) -> bool:
    """따로 적은 답: 끝까지 걸은 뒤에도 예약이 남는가."""
    if sight == NAMELESS and when == BOTH:
        return True
    if way == STOPPED:
        return False
    remembered = way == PLAIN or when != FIRST
    unseen = sight == NAMELESS and when == FIRST
    return ending == DEAD or (sight in MINE and remembered and not unseen)


async def test_a_buy_whose_fill_may_have_been_seen_stays_reserved(
    tmp_path: Path,
) -> None:
    """실패의 통보가 있던 매수는 두 날에 본 것이 없어야 풀리고, 없던 매수는 전과 같다.

    번호 없는 체결이 있는 날에는 끝내지 않으므로, 그것은 마지막 물음에서만 센다. 끝내기
    앞의 정지는 풀 차례라, 통보가 없던 매수도 그 뒤에는 통보가 있던 것과 같다."""
    before = unpacked(json.loads(BEFORE.read_text(encoding="utf-8"))["sights"])
    now = await sights(tmp_path, SIGHT_CELLS)
    longer = 0
    for cell in SIGHT_CELLS:
        ending, sight, when, way = cell.split(" / ")
        old, new = before[cell]["held"], now[cell]["held"]
        steps = [*zip(old, new, strict=True)]
        assert all(b[0] >= a[0] and b[1] >= a[1] for a, b in steps), cell
        owed = ending != DEAD or (sight == NAMELESS and way == STOPPED)
        if not owed:
            assert new == old, cell
        elif way != STOPPED:
            assert new[2][0] > 0, cell
        assert bool(new[-1][0]) is _stays(ending, sight, when, way), cell
        longer += new[-1][0] > old[-1][0]
    assert longer == (len(MINE) - 1) * 5 + 2
