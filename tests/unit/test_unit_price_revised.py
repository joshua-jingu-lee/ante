"""정정으로 번호가 여럿인 주문의 적힌 금액 (#3989, V3).

칸은 증권사의 두 번호의 체결을 폴마다 놓고, 거래마다의 수량과 단가를 손으로 셈한 것과
견준다. 정정이 난 뒤의 지정가는 990이고 처음의 지정가는 1000이다.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.unit._revised_rig import Revised, fresh
from tests.unit._stop_limit_rig import Hands, hands
from tests.unit._unfit_rig import TOLD, seen
from tests.unit.test_revised_fills import OVERLAP

__all__ = ["hands"]

type Row = dict[str, Any]
OLD, NEW = 0, 1


class Two:
    """번호 둘의 주문 하나. ``show`` 가 번호의 누적을 놓는다."""

    def __init__(self, at: Revised) -> None:
        self.at = at

    @property
    def rows(self) -> list[Row]:
        return [order.row for order in self.at.exchange.orders.values()]

    def show(self, which: int, filled: float, amount: float | None, **row: Any) -> None:
        self.rows[which].update(
            tot_ccld_qty=f"{filled:g}",
            tot_ccld_amt="" if amount is None else f"{amount:g}",
            **row,
        )

    async def modify(self, moved: float) -> None:
        """정정한다. 새 번호는 옛 번호의 끝의 체결을 뺀 ``moved`` 주를 받는다."""
        await self.at.modify()
        self.rows[NEW]["ord_qty"] = f"{moved:g}"

    async def poll(self) -> None:
        await self.at.poll()

    async def fills(self) -> list[tuple[float, float]]:
        cell = await seen(self.at)
        assert [[e.quantity, e.price] for e in self._events()] == cell["trades"]
        return [(quantity, round(price, 6)) for quantity, price in cell["trades"]]

    def _events(self) -> list[Any]:
        from ante.eventbus.events import OrderFilledEvent

        return self.at.of(OrderFilledEvent)

    async def average(self) -> float:
        return round((await self.at.record()).avg_fill_price, 6)

    @property
    def held(self) -> int:
        return len(self.at.desk.tracker.held_fills("acc"))

    def told(self, title: str) -> int:
        return self.at.desk.titles().count(title)


@pytest.fixture
def two(tmp_path: Path, hands: Hands) -> Callable[[], Any]:
    return lambda: fresh(tmp_path / "two.db", hands)


async def test_two_numbers_at_different_prices(two: Any) -> None:
    """900, 1000, 1100이 정정의 앞과 뒤와 늦게 온 옛 번호로 나뉘어도 3,000이다."""
    async with two() as at:
        await at.submit()
        order = Two(at)
        order.show(OLD, 1, 900)
        await order.modify(8)
        await order.poll()
        order.show(NEW, 1, 1000)
        await order.poll()
        order.show(NEW, 1, 1000)
        await order.poll()
        order.show(OLD, 2, 2000)
        await order.poll()
        assert await order.fills() == [(1.0, 900.0), (1.0, 1000.0), (1.0, 1100.0)]
        assert await order.average() == 1000.0
        assert at.desk.treasury.get_budget("bot-a").spent == 3000.45


async def test_both_numbers_seen_in_one_poll(two: Any) -> None:
    async with two() as at:
        await at.submit()
        order = Two(at)
        await order.modify(7)
        order.show(OLD, 2, 1900)
        order.show(NEW, 3, 2940)
        await order.poll()
        order.show(OLD, 3, 2880)
        order.show(NEW, 4, 3900)
        await order.poll()
        assert await order.fills() == [
            (2.0, 950.0),
            (3.0, 980.0),
            (1.0, 980.0),
            (1.0, 960.0),
        ]


async def test_an_overlap_that_did_not_grow_is_not_held(two: Any) -> None:
    """D. 두 행이 모두 온전해 더 온전한 행이 오지 않는다. 뒤의 체결분이 메운다."""
    async with two() as at:
        await at.submit()
        order = Two(at)
        await order.modify(5)
        order.show(OLD, 5, 5000)
        await order.poll()
        order.show(NEW, 6, 4800, ord_qty="")
        await order.poll()
        assert (await order.fills(), order.held) == ([(5.0, 1000.0), (1.0, 800.0)], 0)
        assert await order.average() == round(5800 / 6, 6)
        assert order.told(OVERLAP) == 1
        order.show(NEW, 8, 6400, ord_qty="")
        await order.poll()
        assert (await order.fills())[-1] == (2.0, 300.0)
        assert await order.average() == 800.0


async def test_an_overlap_that_did_not_grow_stays_off_at_the_end(two: Any) -> None:
    async with two() as at:
        await at.submit()
        order = Two(at)
        await order.modify(1)
        order.show(OLD, 9, 900)
        await order.poll()
        order.show(NEW, 10, 900, ord_qty="10")
        await order.poll()
        assert (await order.fills(), order.held) == ([(9.0, 100.0), (1.0, 90.0)], 0)
        record = await at.record()
        assert (record.status, record.avg_fill_price) == ("filled", 99.0)


async def test_the_number_is_judged_by_its_own_amount(two: Any) -> None:
    """접은 금액이 늘어도, 제 금액이 늘지 않은 번호의 관측은 체결가를 모른다."""
    async with two() as at:
        await at.submit()
        order = Two(at)
        await order.modify(8)
        order.show(OLD, 1, 900)
        order.show(NEW, 1, 980)
        await order.poll()
        assert order.told(TOLD) == 0
        order.show(OLD, 2, 1890)
        order.show(NEW, 2, 980)
        await order.poll()
        assert (await order.fills())[2:] == [(1.0, 990.0), (1.0, 990.0)]
        assert order.told(TOLD) == 1
        order.show(NEW, 3, 2900)
        await order.poll()
        assert (await order.fills())[-1] == (1.0, 930.0)
        assert await order.average() == round((1890 + 2900) / 5, 6)


async def test_an_ordered_part_adds_only_what_grew(two: Any) -> None:
    """B. 번호의 금액에는 늘어난 몫에만 주문가를 곱해 더한다."""
    async with two() as at:
        await at.submit()
        order = Two(at)
        await order.modify(8)
        order.show(OLD, 1, 950)
        order.show(NEW, 2, 1900)
        await order.poll()
        order.show(NEW, 4, None)
        await order.poll()
        assert (await order.fills())[-1] == (2.0, 990.0)
        assert (await at.numbers())[1]["filled_amount"] == 1900 + 2 * 990
        order.show(OLD, 2, 1910)
        await order.poll()
        assert (await order.fills())[-1] == (1.0, 960.0)
        order.show(NEW, 5, 4750)
        await order.poll()
        assert (await order.fills())[-1] == (1.0, 4750.0 - 3880.0)
        assert at.desk.treasury.get_budget("bot-a").spent == pytest.approx(6660.999)


@pytest.mark.parametrize("grows", [True, False])
async def test_an_ordered_part_before_the_revision(two: Any, grows: bool) -> None:
    """B. 정정 앞에 주문가로 적은 몫은 옛 번호가 더 늘어야 메워진다."""
    async with two() as at:
        await at.submit()
        order = Two(at)
        order.show(OLD, 2, None)
        await order.modify(7)
        await order.poll()
        order.show(NEW, 1, 980)
        await order.poll()
        assert await order.fills() == [(2.0, 1000.0), (1.0, 980.0)]
        if grows:
            order.show(OLD, 3, 2700)
        else:
            order.show(OLD, 2, 1800)
        await order.poll()
        booked = sum(q * p for q, p in await order.fills())
        assert booked == (2700 + 980 if grows else 2000 + 980)


async def test_a_number_not_attached_yet_has_nothing_before(two: Any) -> None:
    """앱에서 정정한 번호의 첫 관측은 옛 번호의 금액과 견주지 않는다."""
    async with two() as at:
        await at.submit()
        order = Two(at)
        at.exchange.fill(2.0, 1000.0)
        await order.poll()
        at.exchange.revise(next(iter(at.exchange.orders)))
        order.show(NEW, 3, 1800)
        await order.poll()
        assert await order.fills() == [(2.0, 1000.0), (3.0, 600.0)]
        assert (order.told(TOLD), order.held) == (0, 0)


@pytest.mark.parametrize("came", [1900.0, 980.0])
async def test_a_changed_amount_waits_for_its_own_number(two: Any, came: float) -> None:
    """E와 G. 옛 번호의 금액만 뒤에 1960이 된 것은 새 번호의 체결분에 들지 않는다."""
    async with two() as at:
        await at.submit()
        order = Two(at)
        await order.modify(8)
        order.show(OLD, 2, came)
        await order.poll()
        order.show(OLD, 2, 1960)
        order.show(NEW, 1, 980)
        await order.poll()
        order.show(NEW, 8, 7840)
        await order.poll()
        fills = await order.fills()
        assert fills == [(2.0, came / 2), (1.0, 980.0), (7.0, 980.0)]
        assert (await at.record()).status == "filled"
        assert sum(q * p for q, p in fills) == came + 7840


async def test_a_part_at_the_average_of_the_order_keeps_that_price(two: Any) -> None:
    """체결분의 단가가 접은 평균과 같아도 그 번호의 평균(925)으로 적지 않는다."""
    async with two() as at:
        await at.submit()
        order = Two(at)
        await order.modify(9)
        order.show(OLD, 1, 1000)
        await order.poll()
        order.show(NEW, 1, 900)
        await order.poll()
        order.show(NEW, 2, 1850)
        await order.poll()
        assert await order.fills() == [(1.0, 1000.0), (1.0, 900.0), (1.0, 950.0)]
