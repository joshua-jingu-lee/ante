"""체결을 반영하지 않아 가용이 고치기 전보다 커지는 칸은 닫힌 목록이다 (#3903, V9).

표(``tests/fixtures/unfit_fills_table.json``)는 고치기 전의 코드로 떴다. 여는 칸은
예약이 이미 풀린 매수와, 실제 비용이 예약보다 큰 열린 시장가의 매수뿐이다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit._revised_rig import fresh
from tests.unit._stop_limit_rig import Hands, hands
from tests.unit._unfit_rig import (
    CELLS,
    KINDS,
    ORDERED,
    PRICE,
    STATES,
    place,
    put,
    seen,
    settle,
    shift,
    shown,
    shown_revised,
)

__all__ = ["hands"]


@pytest.fixture(autouse=True)
def _no_fees(hands: Hands) -> None:
    """견주는 두 표가 수수료를 적기 전의 코드로 뜬 것이다(#3962)."""
    hands.fees = False


TABLE = Path(__file__).parents[1] / "fixtures" / "unfit_fills_table.json"
END_TABLE = TABLE.with_name("unfit_fills_end_table.json")
"만료와 회수의 뒤까지 돈 끝의 가용. 역시 고치기 전의 코드로 떴다."
ALIVE = ("열림", "부분 체결", "지난 날")
CASH = 1_000_000.0
STRAY = ("날짜가 뒤의 날이고 수량이 다름", "날짜가 뒤의 날이고 종목을 모름")
"""다른 날의 행은 다시 쓰인 번호의 다른 주문의 것일 수 있어 붙이지 않는다. 고치기
전에는 열린 주문에 붙여 그 체결의 돈을 우리 지출로 적었다."""
NEWLY_READ = (
    "금액이 유한하지 않고 평균가를 앎",
    "날짜가 null",
    "종목이 null",
    "방향이 null",
    "주문 수량이 유한하지 않음",
)
NO_PRICE = "체결가가 유한하지 않음"
"고치기 전에는 폴이 해석 오류로 실패하던 행들."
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


def _spent(state: str, name: str) -> float:
    """반영한 4주의 값. 부분 체결의 앞의 2주는 체결가로 적혀 있다."""
    late = ORDERED if name == NO_PRICE else PRICE
    return 2 * PRICE + 2 * late if state == "부분 체결" else 4 * late


def _later_and_blank(row: dict[str, Any]) -> None:
    shift(row, 1)
    row["pdno"] = ""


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


async def test_the_cells_with_more_available_at_the_end_are_a_closed_list(
    tmp_path: Path, hands: Hands
) -> None:
    """만료와 회수의 뒤까지 돈 끝의 가용을 견준다. 늘어난 까닭은 셋뿐이다.

    위의 목록, 다른 날의 행을 무시한 뒤 만료된 것, 그리고 고치기 전에는 폴이 해석
    오류로 실패해 그 날의 주문이 끝나지 못하던 것이다. 끝의 것은 체결이 반영되고
    남은 예약이 풀린 값이라 처음부터 온전했던 때와 같다.
    """
    before = json.loads(END_TABLE.read_text())
    looser, cells = {}, 0
    names = {**CELLS, STRAY[1]: _later_and_blank}
    for state in (*STATES, "정정"):
        for kind in KINDS if state != "정정" else ("limit",):
            for name, change in names.items():
                async with fresh(tmp_path / f"{cells}.db", hands) as at:
                    if state == "정정":
                        await shown_revised(at, change)
                    else:
                        await shown(at, hands, state, kind, "buy", change)
                    await settle(at, hands)
                    cell = await seen(at)
                key, cells = f"{state}/{kind}/{name}", cells + 1
                if cell["available"] > before[key]["available"] + 1e-6:
                    looser[key] = round(cell["available"], 6)
    assert cells == len(before)
    alive = [(s, k) for s in ALIVE for k in KINDS] + [("정정", "limit")]
    strays = {f"{s}/{k}/{name}" for s, k in alive for name in STRAY}
    assert len(strays) == 20
    readable = {
        f"{s}/{k}/{name}": CASH - _spent(s, name)
        for s, k in alive
        for name in (*NEWLY_READ, NO_PRICE)
        if not (name == NO_PRICE and k == "market")
    }
    assert looser.keys() == LOOSER | strays | readable.keys()
    assert {k: looser[k] for k in readable} == readable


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
