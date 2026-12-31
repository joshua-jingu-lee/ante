"""붙기 전과 붙었으나 못 본 주문은 끊긴 목록의 체결을 그만큼만 정산한다 (#3945).

표는 ``_attach_money.py`` 이고, 정정과 취소의 칸은 ``test_attach_money.py`` 다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit._attach_money import CUT_CELLS, STATES, cut_table
from tests.unit.test_attach_money import before
from tests.unit.test_unseen_ends import spent_early


@pytest.mark.parametrize("state", STATES)
async def test_a_fill_of_a_broken_list_settles_only_itself(
    tmp_path: Path, state: str
) -> None:
    """끊긴 목록의 체결이 먼저 와도 그만큼만 정산하고, 거부되던 매수는 거부된다."""
    was = before(state, "cut")
    now = await cut_table(tmp_path, CUT_CELLS, state)
    assert {c: w for c in now if (w := spent_early(was[c], now[c]))} == {}
