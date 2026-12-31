"""답을 잃은 주문을 내역에서 찾아 붙이는 동안 무엇이 끼어도 장부가 맞는다 (#3945 W2).

틀은 ``_attach_table.py`` 다. 끝의 돈과 보유는 처음부터 답을 받은 같은 주문과 견준다.
"""

from __future__ import annotations

from collections.abc import Iterable
from itertools import combinations
from pathlib import Path
from typing import Any

import pytest

from tests.unit._attach_table import (
    ACTS,
    ASKED,
    CELLS,
    PAST,
    SPOTS,
    AttachTurn,
    arrive,
    place_lost,
)
from tests.unit._revive_table import (
    BLIND,
    DELETE,
    HIDDEN,
    HIDDEN_STOP,
    STOP,
    UNSAVED,
    filled,
    happened,
    ledger,
    settle,
    wrong,
)
from tests.unit._stop_limit_rig import ACCOUNT
from tests.unit._unanswered_rig import GONE
from tests.unit.test_attach_orders import heard, titles

STRIDE = 7
"전수는 넷째 자리까지의 716칸에 일 열을 곱한 7,160칸이고, 여기서는 일곱에 하나를 돈다."


def _picked(act: str) -> list[Any]:
    """그 일을 끼울 칸. 일마다 한 칸씩 어긋난다."""
    return CELLS[ACTS.index(act) % STRIDE :: STRIDE]


def _pairs(cells: Iterable[tuple[Any, ...]]) -> set[Any]:
    return {pair for cell in cells for pair in combinations(enumerate(cell), 2)}


async def _answered(folder: Path, cells: list[Any]) -> dict[tuple[Any, ...], Any]:
    """처음부터 답을 받은 주문의 끝의 돈과 보유."""
    found = {}
    for i, (lane, order, fact) in enumerate(dict.fromkeys(c[:3] for c in cells)):
        async with ledger(folder, f"answered-{i}") as at:
            await place_lost(at, lane, *order, answered=True)
            arrive(at, lane, fact)
            await at.poll()
            found[lane, order, fact] = await settle(at)
    return found


def test_the_picked_cells_hold_every_pair_of_values() -> None:
    """축의 값마다, 두 축의 값의 짝마다 한 칸 이상을 돈다."""
    whole = [(*cell, act) for act in ACTS for cell in CELLS]
    picked = [(*cell, act) for act in ACTS for cell in _picked(act)]
    assert len(whole) == 7160
    assert {c[3] for c in CELLS} == set(SPOTS)
    assert _pairs(picked) == _pairs(whole)


@pytest.mark.parametrize("act", ACTS)
async def test_the_books_are_right_whatever_comes_during_an_attachment(
    tmp_path: Path, act: str
) -> None:
    """끼우는 일마다 기다림의 일곱에 하나를 돈다.

    지난 날의 온전한 목록에 행이 없으면 고치기 전처럼 찾지 못해 끝낸다. 환수가 도는 동안
    열린 것으로 적힌 주문은 증권사에 살아 있지 않다."""
    cells = _picked(act)
    normal = await _answered(tmp_path, cells)
    found: list[Any] = []
    for i, cell in enumerate(cells):
        lane, order, fact, spot = cell
        async with ledger(tmp_path, str(i)) as at:
            await place_lost(at, lane, *order)
            arrive(at, lane, fact)
            turn = AttachTurn(at, spot, act)
            await turn.run()
            assert turn.fired, cell
            late = {w for w in turn.seen if w.endswith("환수된 봇의 열린 주문")}
            alive = at.exchange.orders[at.number].open
            found += [(cell, w) for w in turn.seen if w not in late]
            found += [(cell, w) for w in late if alive or act not in (DELETE, UNSAVED)]
            if act in (HIDDEN, HIDDEN_STOP) and (lane, spot) == (PAST, ASKED[0]):
                assert await at.desk.tracker.get(at.order_id) is None, cell
                assert GONE in titles(at), cell
                continue
            found += [(cell, w) for w in wrong(at)]
            end = await settle(at)
            found += [(cell, w) for w in wrong(at)]
            told = heard(at)
            if told.count("submitted") > 1 or told[1:] == ["failed"]:
                found.append((cell, told))
            if act in (DELETE, UNSAVED):
                continue
            if await at.desk.tracker.get(at.order_id) is None:
                found.append((cell, "붙지 않은 주문"))
            if await filled(at) != happened(at):
                found.append((cell, "장부에 들지 않은 체결"))
            if at.desk.tracker.doubts(ACCOUNT):
                found.append((cell, "풀리지 않은 까닭"))
            stopped = act in (STOP, BLIND, HIDDEN_STOP)
            if not stopped and end != normal[lane, order, fact]:
                found.append((cell, end, normal[lane, order, fact]))
    assert found == []
