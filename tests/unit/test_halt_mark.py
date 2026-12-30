"""정지는 그때 보내는 중이거나 접수 여부를 모르던 주문도 취소하기로 한다 (#3945 W3).

표는 ``_halt_mark_table.py`` 이고, 고치기 전의 소스로 뜬 것과 칸마다 나란히 견준다.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.unit._halt_mark_table import (
    ANSWERED,
    CELLS,
    CUT,
    ENDED,
    LATE,
    NEVER,
    NEW,
    OK,
    OTHERS,
    REBOOT,
    RERUNS,
    STAY,
    STAYS,
    SUBJECT,
    UNSAVED_UNKNOWN,
    UNSENT,
    Cell,
    named,
    table,
)

BEFORE = Path(__file__).resolve().parents[1] / "fixtures/halt_mark_before.json"


def before() -> dict[str, set[str]]:
    """고치기 전의 소스가 다시 취소한 주문."""
    packed = json.loads(BEFORE.read_text(encoding="utf-8"))
    return {
        cell: set(labels.split(" + ")) - {""}
        for labels, cells in packed.items()
        for cell in cells
    }


def tracked(cell: Cell) -> bool:
    """그 주문이 회차의 앞에 추적에 드는가."""
    when, end, late, _, _ = cell
    return end == OK or late != NEVER or (when, end) == (ANSWERED, CUT)


def expected(cell: Cell) -> set[str]:
    """그 칸에서 다시 취소할 주문."""
    when, _, late, others, path = cell
    if path in RERUNS - {UNSAVED_UNKNOWN}:
        return set()
    left = set(OTHERS[:others])
    if when != UNSENT:
        return left | ({SUBJECT} if tracked(cell) else set())
    after = tracked(cell) and late != LATE and path not in STAYS
    return set() if after else left


def gains(cell: Cell) -> bool:
    """고치기 전보다 다시 취소하는 주문이 늘 수 있는 칸인가."""
    when, _, _, _, path = cell
    if when == UNSENT or not tracked(cell):
        return False
    return path in (REBOOT, UNSAVED_UNKNOWN) or (when, path) == (ENDED, STAY)


async def test_an_order_sent_before_the_stop_is_owed_wherever_it_is_tracked(
    tmp_path: Path,
) -> None:
    """준 칸이 없고, 늘어난 것은 정지의 앞에 보낸 주문뿐이다."""
    old, now = before(), await table(tmp_path, CELLS)
    assert now.keys() == old.keys()
    wrong, grown = [], 0
    for cell in CELLS:
        name = named(cell)
        seen, was = set(now[name]), old[name]
        assert was <= seen, name
        assert NEW not in seen, name
        if seen != expected(cell):
            wrong.append((name, seen))
        if seen != was:
            grown += 1
            assert gains(cell), name
    assert wrong == []
    assert grown == 111


async def test_a_mark_without_the_ids_answers_as_before(tmp_path: Path) -> None:
    """ID가 적히지 않은 표지로 다시 띄우면 고치기 전과 같다."""
    old = before()
    cells = [cell for cell in CELLS if cell[4] not in STAYS]
    now = await table(tmp_path, cells, old=True)
    assert {name: set(seen) for name, seen in now.items()} == {
        named(cell): old[named(cell)] for cell in cells
    }
