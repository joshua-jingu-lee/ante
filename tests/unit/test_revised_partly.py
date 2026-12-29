"""증권사의 앱에서 정정했고 체결이 없는 주문 (#3946, 스펙 18 6.5절).

국내의 이력의 명세에는 그 행이 정정인지 취소인지 밝히는 칸이 없다. 그래서 체결이 없는
행으로는 아무것도 하지 않고, 고치기 전과 같다.
공개 자료로 확인하지 못한 가정: 일부를 정정하면 원주문의 잔량이 그만큼 줄어 함께 산다.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tests.unit._leftover_rig import rounds
from tests.unit._revised_rig import Revised, fresh
from tests.unit._stop_limit_rig import LIMIT, Hands, Placed, hands

__all__ = ["hands"]

PARTS: dict[str, tuple[tuple[int, float], ...]] = {
    "1": ((0, 1.0),),
    "4": ((0, 4.0),),
    "9": ((0, 9.0),),
    "전부": ((0, 0.0),),
    "4 뒤에 원주문의 2": ((0, 4.0), (0, 2.0)),
    "4 뒤에 새 주문의 1": ((0, 4.0), (1, 1.0)),
    "4 뒤에 새 주문의 전부": ((0, 4.0), (1, 0.0)),
}
"정정마다 (옮기는 번호의 차례, 옮기는 수량. 0이면 전부)."


async def _parted(at: Revised, parts: tuple[tuple[int, float], ...]) -> list[str]:
    numbers = [await at.submit()]
    for index, part in parts:
        moved = at.exchange.revise(numbers[index], part=part)
        assert moved is not None
        numbers.append(moved)
    return numbers


def _left(at: Revised) -> float:
    return sum(o.left for o in at.exchange.orders.values() if o.open)


def _paper(at: Revised, *, paper: bool) -> None:
    at.desk.broker.is_paper = paper
    at.desk.broker.get_positions = AsyncMock(return_value=[])


@pytest.mark.parametrize("paper", [False, True])
async def test_an_app_revision_without_a_fill_ends_as_before(
    tmp_path: Path, hands: Hands, paper: bool
) -> None:
    """한계: 일부만 정정한 주문은 옮긴 몫이 살아 있어도 취소로 적힌다."""
    for name, parts in PARTS.items():
        async with fresh(tmp_path / f"{len(name)}{parts}.db", hands) as at:
            _paper(at, paper=paper)
            await _parted(at, parts)
            alive = _left(at) - at.exchange.orders["0000000001"].left
            await at.poll()
            assert await at.numbers() == [], name
            await at.desk.stop()
            await rounds(at.desk, hands, 5)
            status = "open" if name == "전부" else "cancelled"
            assert ((await at.record()).status, _left(at)) == (status, alive), name


@pytest.mark.parametrize("paper", [False, True])
async def test_a_fill_attaches_the_number_and_ends_the_false_cancel(
    tmp_path: Path, hands: Hands, paper: bool
) -> None:
    """체결이 있는 행이 오면 붙인다. 그 뒤로는 산 것이 있는데 취소로 적지 않는다."""
    for name, parts in PARTS.items():
        async with fresh(tmp_path / f"{len(name)}{parts}.db", hands) as at:
            _paper(at, paper=paper)
            numbers = await _parted(at, parts)
            at.exchange.fill(1.0, LIMIT, numbers[-1])
            for _ in range(2):
                await at.poll()
                assert at.filled == await at.traded() == 1.0, name
            await at.desk.stop()
            await rounds(at.desk, hands, 5)
            status = (await at.record()).status
            assert status != "cancelled" or _left(at) == 0, name


async def test_a_row_without_a_fill_changes_nothing(
    tmp_path: Path, hands: Hands
) -> None:
    """취소, 거부, 표시가 없거나 모르는 행. 주문가가 달라도 정정으로 짐작하지 않는다."""
    bends = {
        "취소": {"cncl_yn": "Y"},
        "취소인지 모름": {"cncl_yn": "", "cncl_cfrm_qty": ""},
        "표시 없음": {"cncl_yn": "N"},
        "표시도 없고 주문가가 다름": {"cncl_yn": "N", "ord_unpr": "990"},
        "거부": {"rjct_qty": "4"},
    }
    for number, (name, bend) in enumerate(bends.items()):
        async with fresh(tmp_path / f"{number}.db", hands) as at:
            first = await at.submit()
            row = {**at.exchange.orders[first].row, "odno": "8", "orgn_odno": first}
            at.exchange.orders["8"] = Placed({**row, **bend}, 0.0, False)
            await at.poll()
            assert await at.numbers() == [], name
            assert not (await at.record()).number_unknown, name
