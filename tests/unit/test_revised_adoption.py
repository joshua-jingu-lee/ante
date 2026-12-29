"""증권사의 앱에서 정정한 우리 주문의 체결을 원주문번호로 붙인다 (#3946)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from ante.core import clock
from ante.eventbus.events import OrderCancelledEvent
from ante.trade.order_tracker import NumberedOrder
from tests.unit._fill_reports import apply_fill
from tests.unit._revised_rig import Applied, Revised, fresh, lost, revised
from tests.unit._stop_limit_rig import (
    LIMIT,
    LOT,
    SYMBOL,
    Hands,
    Placed,
    _Answer,
    hands,
    stop_limit,
)
from tests.unit.test_kis_order_outcome_unknown import _status

__all__ = ["hands"]

OVERLAP = "정정한 주문의 체결이 겹쳐 보임 — 직접 확인 필요"


async def _attached(at: Revised, *numbers: str, filled: float) -> None:
    """그 번호들이 붙었고, 살아 있는 번호는 처음의 것인 채 모름이다."""
    rows = [r["broker_order_id"] for r in await at.numbers()]
    first = next(iter(at.exchange.orders))
    assert rows == [first, *numbers, None]
    record = await at.record()
    assert (record.number_unknown, record.broker_order_id) == (True, first)
    assert at.desk.tracker.current(record).number_unknown
    assert record.recorded_filled_qty == filled == at.filled == await at.traded()


async def test_a_fill_of_an_order_revised_in_the_app(hands: Hands) -> None:
    at = await revised(hands)
    first = await at.submit()
    number = at.exchange.revise(first)
    assert number is not None
    await at.poll()
    assert await at.numbers() == []
    at.exchange.fill(4.0, odno=number)
    await at.poll()
    await _attached(at, number, filled=4.0)
    # 다음 폴이 증권사에 물어 살아 있는 번호를 안다
    await at.poll()
    record = await at.record()
    assert (record.number_unknown, record.broker_order_id) == (False, number)
    await at.cancel()
    assert at.exchange.cancelled_numbers == [number]
    assert len(at.of(OrderCancelledEvent)) == 1


async def test_two_numbers_that_live_together_are_not_a_cancel(hands: Hands) -> None:
    at = await revised(hands)
    first = await at.submit()
    number = at.exchange.revise(first, part=4.0)
    assert number is not None
    at.exchange.fill(1.0, odno=number)
    await at.poll()
    await _attached(at, number, filled=1.0)
    await at.cancel()
    assert (await at.record()).status == "partially_filled"
    assert at.of(OrderCancelledEvent) == []
    assert at.exchange.orders[number].open


async def test_a_middle_number_without_a_fill_is_attached_too(hands: Hands) -> None:
    at = await revised(hands)
    middle = at.exchange.revise(await at.submit())
    assert middle is not None
    last = at.exchange.revise(middle)
    assert last is not None
    at.exchange.fill(LOT, odno=last)
    await at.poll()
    rows = await at.numbers()
    assert [r["broker_order_id"] for r in rows][1:3] == [middle, last]
    assert (await at.record()).status == "filled"
    assert at.filled == LOT


type Bend = Callable[[Revised, str], Awaitable[None]]


async def _other_symbol(at: Revised, number: str) -> None:
    at.exchange.orders[number].row["pdno"] = "000660"


async def _other_side(at: Revised, number: str) -> None:
    at.exchange.orders[number].row["sll_buy_dvsn_cd"] = "01"


async def _other_day(at: Revised, number: str) -> None:
    at.exchange.orders[number].row["ord_dt"] = "20261228"


async def _no_original(at: Revised, number: str) -> None:
    at.exchange.orders[number].row["orgn_odno"] = ""


async def _a_stranger(at: Revised, number: str) -> None:
    at.exchange.orders[number].row["orgn_odno"] = "777"


BENDS: tuple[Bend, ...] = (
    _other_symbol,
    _other_side,
    _other_day,
    _no_original,
    _a_stranger,
)


async def test_a_row_that_differs_is_not_attached(tmp_path: Path, hands: Hands) -> None:
    for bend in BENDS:
        async with fresh(tmp_path / f"{bend.__name__}.db", hands) as at:
            # 시계가 칸마다 가지 않으므로 날짜는 모두 12월 29일이다
            number = at.exchange.revise(await at.submit())
            assert number is not None
            at.exchange.fill(4.0, odno=number)
            await bend(at, number)
            await at.poll()
            assert await at.numbers() == [], bend.__name__
            assert (await at.record()).recorded_filled_qty == 0.0, bend.__name__


async def test_a_cancel_row_and_a_stop_limit_are_not_attached(hands: Hands) -> None:
    at = await revised(hands)
    first = await at.submit()
    at.exchange.orders["8"] = Placed(
        {**at.exchange.orders[first].row, "odno": "8", "orgn_odno": first}, 0.0, False
    )
    await at.poll()
    assert await at.numbers() == []

    (at.order_id,) = await at.desk.give(stop_limit("buy", LOT))
    stop = next(reversed(at.exchange.orders))
    number = at.exchange.revise(stop)
    assert number is not None
    at.exchange.fill(4.0, odno=number)
    await at.poll()
    assert await at.numbers() == []
    assert (await at.record()).recorded_filled_qty == 0.0
    assert "스톱지정가와 맞아떨어지는" in " ".join(at.desk.titles())


async def test_a_number_of_another_order_is_not_attached(hands: Hands) -> None:
    """사슬의 가운데가 다른 주문의 것이면 그 주문의 체결로 본다."""
    at = await revised(hands)
    first = await at.submit()
    applied = await apply_fill(
        at.desk.applier,
        account_id="acc",
        broker_order_id=first,
        observed_cumulative=2.0,
        avg_price=LIMIT,
        submitted_date="20261229",
        quantity=LOT,
        symbol=SYMBOL,
        side="buy",
        chain=(first, "없는 번호"),
    )
    assert applied == 2.0
    assert await at.numbers() == []


async def test_a_number_taken_in_between_is_not_attached(hands: Hands) -> None:
    """찾은 뒤에 다른 주문이 쓰기 시작한 번호의 체결은 이 주문의 것이 아니다."""
    at = await revised(hands)
    await at.submit()
    mine = at.order_id
    other = await at.submit()
    at.order_id = mine
    applier: Any = at.desk.applier

    async def traced(*_: Any) -> Any:
        found = NumberedOrder(await at.record(), "20261229", True)
        return found, [other]

    applier.trace = traced
    applied = await apply_fill(
        applier,
        account_id="acc",
        broker_order_id="아직 모르는 번호",
        observed_cumulative=2.0,
        avg_price=LIMIT,
        submitted_date="20261229",
        quantity=LOT,
        symbol=SYMBOL,
        side="buy",
        chain=("아직 모르는 번호",),
    )
    record = await at.record()
    assert (applied, record.recorded_filled_qty) == (0.0, 0.0)
    assert await at.numbers() == []
    assert not at.desk.tracker.current(record).number_unknown


async def test_attaching_and_the_fill_are_one_transaction(hands: Hands) -> None:
    at = await revised(hands)
    number = at.exchange.revise(await at.submit())
    assert number is not None
    at.exchange.fill(4.0, odno=number)
    await at.desk.db.execute(
        "CREATE TRIGGER stop BEFORE INSERT ON trades"
        " BEGIN SELECT RAISE(ABORT, 'full'); END"
    )
    failed = False
    try:
        await at.poll()
    except Exception as error:
        failed = "full" in str(error)
    assert failed
    assert await at.numbers() == []
    assert not at.desk.tracker.current(await at.record()).number_unknown
    await at.desk.db.execute("DROP TRIGGER stop")
    await at.poll()
    await _attached(at, number, filled=4.0)


async def test_two_app_revisions_that_point_at_the_first_number(
    tmp_path: Path, hands: Hands
) -> None:
    """사이마다 체결이 있고 원주문번호가 모두 처음의 것이면 적게 셀 수 있다(한계).

    2주, 3주, 5주가 차례로 체결된 주문이다. 새 행부터 오면 셋째가 둘째보다 먼저 붙는다.
    처음의 번호의 체결(2)보다 적게 세지 않고, 원래의 수량을 넘지 않고, 알린다.
    """
    counted: dict[bool, float] = {}
    for backwards in (False, True):
        async with fresh(tmp_path / f"{backwards}.db", hands) as at:
            exchange = at.exchange
            numbers = [await at.submit()]
            for filled in (2.0, 3.0):
                exchange.fill(filled, odno=numbers[-1])
                moved = exchange.revise(numbers[-1])
                assert moved is not None
                exchange.orders[moved].row["orgn_odno"] = numbers[0]
                numbers.append(moved)
            exchange.fill(1.0, odno=numbers[-1])
            get = exchange.get

            def answered(
                url: str,
                headers: Mapping[str, str],
                params: Any = None,
                at: Revised = at,
                get: Any = get,
                turned: bool = backwards,
            ) -> Any:
                if not url.endswith("inquire-daily-ccld"):
                    return get(url, headers, params)
                rows = [o.row for o in at.exchange.orders.values()]
                body = {"rt_cd": "0", "output1": rows[::-1] if turned else rows}
                return _Answer(at.exchange, _status(200, json.dumps(body)))

            exchange.get = answered  # type: ignore[method-assign]
            for _ in range(3):
                await at.poll()
            record = await at.record()
            counted[backwards] = record.recorded_filled_qty
            assert at.filled == await at.traded() == record.recorded_filled_qty
            assert at.desk.titles().count(OVERLAP) == backwards
    assert counted[False] == 6.0
    assert 2.0 <= counted[True] < 6.0


async def test_a_found_number_comes_after_the_attached_ones(hands: Hands) -> None:
    """붙은 번호들 뒤에 찾은 번호는 정정의 차례대로 맨 뒤에 센다. 가격도 접는다."""
    at = await revised(hands)
    first = await at.submit()
    at.exchange.revisions = [Applied(lost)]
    await at.modify()
    second = next(reversed(at.exchange.orders))
    at.exchange.fill(2.0, 990.0, second)
    third = at.exchange.revise(second)
    assert third is not None
    at.exchange.fill(3.0, 980.0, third)
    at.exchange.asks = [_status(500, "")]
    await at.poll()
    last = at.exchange.revise(third)
    assert last is not None
    at.exchange.fill(1.0, 970.0, last)
    await at.poll()
    rows = [r["broker_order_id"] for r in await at.numbers()]
    assert rows == [first, second, third, last]
    record = await at.record()
    assert record.recorded_filled_qty == at.filled == 6.0
    assert record.avg_fill_price == pytest.approx((1980 + 2940 + 970) / 6)
    assert OVERLAP not in at.desk.titles()


# ── 날을 넘는 번호의 재사용 ──

DAY = 24 * 60 * 60.0
TODAY, NEXT = "20261229", "20261230"


def _placed(at: Revised, number: str, original: str, day: str, filled: float) -> Placed:
    row = next(iter(at.exchange.orders.values())).row
    return Placed(
        {
            **row,
            "odno": number,
            "orgn_odno": original,
            "ord_dt": day,
            "tot_ccld_qty": f"{filled:g}",
            "tot_ccld_amt": f"{filled * LIMIT:g}",
        },
        0.0,
        False,
    )


async def test_the_originals_of_another_day_are_not_followed(
    tmp_path: Path, hands: Hands
) -> None:
    """이틀의 이력에 같은 번호가 있다. 원주문번호는 그날의 것만 따라간다."""
    cells = {"우리 것": (True, 4.0), "남의 것": (False, 0.0)}
    for name, (ours, expected) in cells.items():
        for backwards in (False, True):
            made = Hands(tmp_path / f"{ours}-{backwards}.db")
            with clock.use_clock(made.clock):
                try:
                    at = await revised(made)
                    first = await at.submit()
                    today = _placed(at, "0000000055", first if ours else "", TODAY, 4.0)
                    later = _placed(at, "0000000055", "" if ours else first, NEXT, 3.0)
                    rows = [("a", today), ("b", later)]
                    at.exchange.orders.update(rows[::-1] if backwards else rows)
                    made.clock.advance(DAY)
                    await at.poll()
                    await at.poll()
                    record = await at.record()
                    seen = (record.recorded_filled_qty, record.status)
                    assert seen == (expected, "expired"), (name, backwards)
                finally:
                    for desk in reversed(made.opened):
                        await desk.shut()
