"""붙기 전과 붙었으나 못 본 주문의 정산, 취소, 회수, 정정은 고치기 전과 같다 (#3945).

표는 ``_attach_money.py`` 이고, 고치기 전의 소스로 뜬 것과 칸마다 나란히 견준다. 보인
뒤에는 처음부터 추적된 주문과 같다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit import _unseen_ends as ends
from tests.unit._attach_ends import dressed
from tests.unit._attach_money import (
    CLOSING_CELLS,
    REVISED_CELLS,
    SHAPES,
    SHOWN,
    STATES,
    UNSEEN,
    USUAL,
    closing_table,
    placing,
    revised_table,
)
from tests.unit._revive_table import ledger

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/attach_money_before.json"
UNPROVED = ("해외 실전, 근거 없음", "해외 모의")
"날짜의 근거가 없어 붙지 않는 꼴."


def before(state: str, name: str) -> dict[str, Any]:
    found: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))[state]
    return dict(found[name])


async def test_the_states_are_what_they_say(tmp_path: Path) -> None:
    """근거가 없는 꼴은 붙지 않아 두 상태가 같다."""
    for shape in SHAPES:
        for state in STATES:
            async with ledger(tmp_path, f"{shape}-{state}") as at:
                with dressed():
                    ends._dress(at, shape)
                    await placing(state)(at, "limit", "buy")
                tracked = await at.desk.tracker.get(at.order_id) is not None
                assert tracked is (state == UNSEEN and shape not in UNPROVED)
                assert at.desk.tracker.submissions.unseen(at.order_id) is tracked


@pytest.mark.parametrize("office", [True, False], ids=["번호를 앎", "번호를 모름"])
@pytest.mark.parametrize("state", STATES)
async def test_a_revision_leaves_only_after_the_row_is_shown(
    tmp_path: Path, state: str, office: bool
) -> None:
    """붙은 주문은 조직번호를 받지 못했다. 국내의 정정은 다시 띄운 뒤의 추적된 주문처럼
    거부된다(받아들이는 대가)."""
    was = before(state, "revised")
    now = await revised_table(tmp_path, REVISED_CELLS, state, office)
    (tmp_path / "usual").mkdir()
    usual = await revised_table(tmp_path / "usual", REVISED_CELLS, USUAL, office)
    for cell, one in now.items():
        assert one["unseen"] == was[cell]["unseen"], cell
        assert one["unseen"][0] == 0, cell
        proved = not cell.startswith(UNPROVED)
        assert one["seen"] == (usual if proved else was)[cell]["seen"], cell
    assert any(one["seen"][0] for one in now.values()) is office


@pytest.mark.parametrize("state", STATES)
async def test_a_cancel_and_a_reclaim_free_nothing_before_the_row_is_shown(
    tmp_path: Path, state: str
) -> None:
    """실패를 듣지 못한 주문도, 정정을 거부당한 주문도 이르게 풀리지 않는다. 끝낸
    주문의 예약은 마지막 물음까지 묶여 늦을 수만 있다."""
    was = before(state, "closing")
    now = await closing_table(tmp_path, CLOSING_CELLS, state)
    later = 0
    for cell, one in now.items():
        assert one["revised"] == was[cell]["revised"], cell
        for old, new in zip(was[cell]["seen"], one["seen"], strict=True):
            assert new[2:] == old[2:] and new[0] >= old[0], cell
            assert abs(sum(new[:2]) - sum(old[:2])) <= 1, cell
            later += new[0] > old[0]
    assert later > 0


@pytest.mark.parametrize("office", [True, False], ids=["번호를 앎", "번호를 모름"])
async def test_after_the_row_is_shown_a_revised_order_is_cancelled_like_any(
    tmp_path: Path, office: bool
) -> None:
    made = {}
    for state in (SHOWN, USUAL):
        (tmp_path / state).mkdir()
        made[state] = await closing_table(
            tmp_path / state, CLOSING_CELLS, state, office
        )
    assert made[SHOWN] == made[USUAL]
    assert any(one["revised"] for one in made[SHOWN].values()) is office
