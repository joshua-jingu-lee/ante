"""되살리거나 붙인 주문의 체결은 잠정 보유에 한 번만 든다 (#3945 W2, trade/03-07).

같은 일을 처음부터 추적된 주문으로 걸은 것과 전략이 보는 보유와 장부를 나란히 견준다.
"""

from __future__ import annotations

from itertools import product
from pathlib import Path

import pytest

from ante.core import clock
from tests.unit._provisional_table import view
from tests.unit._revive_table import OPEN, PART, WHOLE, happen, ledger, place
from tests.unit._stop_limit_rig import ACCOUNT, KST, SYMBOL
from tests.unit._unanswered_rig import DAY, World
from tests.unit.test_unanswered_books import book, reconcile

SENT = ("표지의 앞에 보냄", "표지의 뒤에 보냄")
BESIDE = ("없음", "번호 없는 체결", "읽지 못한 이력")
"함께 선 까닭. 뒤의 둘은 주인을 모른다."
OUTSIDE = (0, -3, 3)
CELLS = list(product(("sell", "buy"), (OPEN, PART, WHOLE), SENT, BESIDE, OUTSIDE))
type Cell = tuple[str, str, str, str, int]
type Seen = list[tuple[float, float, float]]


def _doubt(at: World, beside: str) -> None:
    tracker, day = at.desk.tracker, clock.now(KST).strftime("%Y%m%d")
    if beside == "번호 없는 체결":
        tracker.saw_nameless(ACCOUNT, day, frozenset({SYMBOL}))
    elif beside == "읽지 못한 이력":
        tracker.asking_history(ACCOUNT, day)


def _outside(at: World, change: int) -> None:
    """사람이 앱에서 한 매매."""
    if change:
        first = next(iter(at.exchange.orders.values())).row
        quantity = str(abs(change))
        at.exchange.extra = [
            {
                **first,
                "odno": "0000000777",
                "ord_dt": clock.now(KST).strftime("%Y%m%d"),
                "sll_buy_dvsn_cd": "01" if change < 0 else "02",
                "ord_qty": quantity,
                "tot_ccld_qty": quantity,
                "tot_ccld_amt": str(abs(change) * 1000),
            }
        ]


TRACKED, REVIVED, ATTACHED = "처음부터 추적됨", "되살림", "내역에서 붙임"


async def _placed(at: World, side: str, how: str) -> None:
    """주문 하나. 붙일 것은 답을 잃는다."""
    at.exchange.losing = how == ATTACHED
    await place(at, "limit", side, tracked=how != REVIVED)
    at.exchange.losing = False


async def _walked(at: World, cell: Cell, how: str) -> Seen:
    """반영한 뒤와 그 뒤의 대사 뒤의, 전략이 보는 보유와 증권사와 장부의 보유."""
    side, fact, sent, beside, outside = cell
    at.hands.clock.advance(DAY)
    if sent == SENT[1]:
        _doubt(at, beside)
        _outside(at, outside)
        await reconcile(at)
    await _placed(at, side, how)
    if sent == SENT[0]:
        _doubt(at, beside)
        _outside(at, outside)
    happen(at, fact)
    await reconcile(at)
    await reconcile(at)
    await at.poll()
    assert await at.desk.status(at.order_id) in ("open", "partially_filled", "filled")
    seen: Seen = []
    for _ in range(2):
        held, _cost = at.exchange.holdings().get(SYMBOL, (0.0, 0.0))  # type: ignore[attr-defined]
        seen.append((view(at).get("quantity", 0.0), held, await book(at)))
        await at.poll()
        await reconcile(at)
    return seen


@pytest.mark.parametrize("how", [REVIVED, ATTACHED])
async def test_a_late_tracked_fill_moves_the_provisional_holding_like_a_tracked_one(
    tmp_path: Path, how: str
) -> None:
    """사람의 매매가 없으면 때마다 같고, 있으면 다음 대사의 뒤의 장부가 같다.

    그 앞에 보통의 주문과 다른 칸에서는 장부와 증권사 가운데 적은 쪽을 본다.
    """
    closer = set()
    for i, cell in enumerate(CELLS):
        found = []
        for path in (how, TRACKED):
            async with ledger(tmp_path, f"{i}-{path == how}") as at:
                found.append(await _walked(at, cell, path))
        (mine, last), (usual, end) = found
        right = max(min(mine[1:]), 0.0)
        assert last[2] == end[2], cell
        if not cell[-1]:
            assert found[0] == found[1] and mine[0] == right, cell
        elif mine != usual:
            closer.add((cell[0], cell[-1]))
            assert mine[0] == right, cell
    assert len(CELLS) == 108
    assert closer == set(product(("sell", "buy"), (-3, 3)))
