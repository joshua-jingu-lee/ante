"""체결의 통보는 그 번호의 날짜와 같은 날의 주문에만 붙는다 (#3903, 스펙 18 4.1절, V4).

종목과 방향과 수량까지 모두 같은 남의 주문의 행도 붙지 않는다. 국내의 가짜 응답을
실제의 길로 태운다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ante.core.uncancelled import run_to_end
from tests.unit._revised_rig import Revised, fresh, lost, revised
from tests.unit._stop_limit_rig import ACCOUNT, Hands, Placed, hands
from tests.unit._unfit_rig import DAY, PRICE, STATES, place, polled, put, seen, shift

__all__ = ["hands"]

OTHER = {"종목": put(pdno="000660"), "수량": put(ord_qty="9"), "모두 같음": put()}
UNKNOWN = {"종목 모름": put(pdno=""), "방향 모름": put(sll_buy_dvsn_cd="")}


async def _row_of_another_day(
    at: Revised, hands: Hands, state: str, days: int, change: Any, own: bool
) -> dict[str, Any]:
    """그 주문의 행은 체결이 없고(``own``) 같은 번호의 다른 날의 행에 체결이 있다."""
    row = await place(at, "limit")
    await STATES[state](at, hands)
    stranger = {**row, "tot_ccld_qty": "4", "tot_ccld_amt": f"{4 * PRICE:g}"}
    shift(stranger, days)
    change(stranger)
    at.exchange.orders["다른 날"] = Placed(stranger, 0.0, False)
    if not own:
        del at.exchange.orders[row["odno"]]
    assert await polled(at) == ""
    return {
        **await seen(at),
        "held": len(at.desk.tracker.held_fills(ACCOUNT)),
    }


async def test_a_row_of_another_day_is_never_attached(
    tmp_path: Path, hands: Hands
) -> None:
    """상태, 날짜, 내용, 제 행의 유무의 모든 조합. 보류는 열린 주문의 한 꼴뿐이다."""
    attached, held, cells = [], set(), 0
    for state in ("열림", "취소됨", "만료됨", "지난 날"):
        for days in (-1, 1, 2):
            for name, change in {**OTHER, **UNKNOWN}.items():
                for own in (True, False):
                    async with fresh(tmp_path / f"{cells}.db", hands) as at:
                        cells += 1
                        got = await _row_of_another_day(
                            at, hands, state, days, change, own
                        )
                    if got["trades"]:
                        attached.append((state, days, name, own))
                    if got["held"]:
                        held.add((state, days, name, own))
    assert cells == 4 * 3 * 5 * 2
    assert attached == []
    assert held == {
        (state, days, "모두 같음", False)
        for state in ("열림", "지난 날")
        for days in (1, 2)
    }


async def test_a_row_of_the_day_frees_the_hold_of_a_later_day(hands: Hands) -> None:
    """번호의 날짜의 행이 오면 체결이 0이어도 풀리고, 지난 날의 주문은 만료된다."""
    at = await revised(hands)
    row = await place(at, "limit")
    hands.clock.advance(DAY)
    later = {**row, "tot_ccld_qty": "4", "tot_ccld_amt": "3980"}
    shift(later, 1)
    at.exchange.orders["뒤의 날"] = Placed(later, 0.0, False)
    own = at.exchange.orders.pop(row["odno"])
    await at.poll()
    assert len(at.desk.tracker.held_fills(ACCOUNT)) == 1
    at.exchange.orders[row["odno"]] = own
    await at.poll()
    assert at.desk.tracker.held_fills(ACCOUNT) == []
    await at.poll()
    assert (await at.record()).status == "expired"


@pytest.mark.parametrize("quantity", [10.0, 10.5])
async def test_the_values_are_compared_as_they_were_sent(
    hands: Hands, quantity: float
) -> None:
    """소수의 수량은 자른 값으로 나갔고, 종목코드의 앞의 0이 빠진 행은 같은 종목이다."""
    at = await revised(hands)
    await at.submit(quantity=quantity)
    row = list(at.exchange.orders.values())[-1].row
    at.exchange.fill(4.0, PRICE)
    row["pdno"] = row["pdno"].lstrip("0")
    at.desk.forget()
    await at.poll()
    assert (await seen(at))["trades"] == [[4.0, PRICE]]
    assert at.desk.titles() == ["체결 완료 (매수)"]


# ── 정정으로 난 번호의 날짜 ──


@pytest.mark.parametrize(
    "way", ["정정의 응답", "뒤의 폴이 채움", "앱에서 정정", "이행"]
)
async def test_a_revised_number_has_the_day_of_the_revision(
    hands: Hands, way: str
) -> None:
    """네 길의 번호의 날짜가 모두 정정한 날이고, 다른 날의 행은 붙지 않는다."""
    at = await revised(hands)
    first = await at.submit()
    day = (await at.record()).submitted_date
    if way == "정정의 응답":
        await at.modify()
    elif way == "뒤의 폴이 채움":
        from tests.unit._revised_rig import Applied

        at.exchange.revisions = [Applied(lost)]
        await at.modify()
        await at.poll()
    elif way == "앱에서 정정":
        at.exchange.revise(first)
    number = list(at.exchange.orders)[-1]
    row = at.exchange.orders[number].row
    if way == "이행":
        record = await at.record()

        async def write() -> None:
            async with at.desk.db.transaction():
                await at.desk.tracker._add_numbers(record, [None], day)

        await run_to_end(write())
    row["ord_dt"] = str(int(day) - 1)
    at.exchange.fill(4.0, 990.0)
    await at.poll()
    assert await at.traded() == 0.0
    row["ord_dt"] = day
    await at.poll()
    assert await at.traded() == 4.0
    assert {r["number_date"] for r in await at.numbers()} == {day}
