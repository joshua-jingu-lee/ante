"""체결을 반영하지 않아 가용이 고치기 전보다 커지는 칸은 닫힌 목록이다 (#3903, V9).

표(``tests/fixtures/unfit_fills_table.json``)는 고치기 전의 코드로 떴다. 여는 칸은
예약이 이미 풀린 매수와, 실제 비용이 예약보다 큰 열린 시장가의 매수뿐이다.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.unit._revised_rig import fresh
from tests.unit._stop_limit_rig import Hands, hands
from tests.unit._unfit_rig import CELLS, KINDS, STATES, place, put, seen, shown

__all__ = ["hands"]

TABLE = Path(__file__).parents[1] / "fixtures" / "unfit_fills_table.json"
FREED = ("취소됨", "만료됨")
"예약이 이미 풀린 상태."
ANY_KIND = (
    "체결이 행의 주문 수량보다 큼",
    "체결이 추적의 수량보다 큼",
    "종목이 다름",
    "방향이 다름",
    "주문 수량이 추적보다 큼",
)
MARKET_ONLY = ("체결가가 빈 글", "체결가가 null", "체결가가 0", "체결가가 음수")
LOOSER = {f"{s}/{k}/{name}" for s in FREED for k in KINDS for name in ANY_KIND} | {
    f"{s}/market/{name}" for s in FREED for name in MARKET_ONLY
}


async def test_the_cells_with_more_available_are_a_closed_list(
    tmp_path: Path, hands: Hands
) -> None:
    before = json.loads(TABLE.read_text())
    looser, cells = set(), 0
    for state in STATES:
        for kind in KINDS:
            for name, change in CELLS.items():
                async with fresh(tmp_path / f"{cells}.db", hands) as at:
                    cell = await shown(at, hands, state, kind, "buy", change)
                key = f"{state}/{kind}/{name}"
                if cell["available"] > before[key]["available"] + 1e-6:
                    looser.add(key)
                cells += 1
    assert cells == len(before)
    assert looser == LOOSER


@pytest.mark.parametrize(
    ("kind", "price", "more"),
    [
        ("market", 1200.0, 1998.5),
        ("market", 1000.0, 0.0),
        ("limit", 1000.0, 0.0),
        ("stop_limit", 1000.0, 0.0),
    ],
)
async def test_an_open_market_buy_that_costs_more_than_its_reservation(
    tmp_path: Path, hands: Hands, kind: str, price: float, more: float
) -> None:
    """열린 매수에서 여는 것은 시장가의 비용과 예약의 차액뿐이다. 온전한 행과 견준다."""
    found = []
    for name, change in (("whole", put()), ("held", put(pdno="000660"))):
        async with fresh(tmp_path / f"{name}.db", hands) as at:
            row = await place(at, kind)
            at.exchange.fill(10.0, price)
            change(row)
            await at.poll()
            cell = await seen(at)
            found.append(cell["available"])
            assert cell["reserved"] == (0.0 if name == "whole" else 10_001.5)
    # 온전한 쪽은 전량이라 남은 예약의 끝전(수수료의 몫)이 가용으로 돌아온다.
    assert max(found[1] - found[0], 0.0) == pytest.approx(more)
