"""보류된 날의 조회가 정지의 취소를 늦추는 크기 (#3903, 스펙 18 5.4절의 한계).

취소와 조회는 요청의 한도를 나눠 쓴다. 보류가 있는 폴은 조회 하나를 더 내므로 겹친
정지의 취소가 창 하나만큼 더 늦을 수 있다. 시계는 가상이다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.unit._cancel_times import (
    HALT,
    NEVER,
    SLOT,
    STOP,
    SUSPEND,
    Sleeps,
    _halt,
    _orders,
    _watch,
)
from tests.unit._revised_rig import Revised, fresh
from tests.unit._stop_limit_rig import ACCOUNT, BOT, Hands, _Answer, hands
from tests.unit._unfit_rig import DAY, place
from tests.unit.test_kis_order_outcome_unknown import _status

__all__ = ["hands"]

type Arrange = Callable[[Revised, Hands, int], Awaitable[None]]

ORDERS = 6
LAST = 2 * SLOT
"여섯 건이 폴과 겹칠 때 가장 늦은 취소. 고치기 전과 같다."


async def _held_days(at: Revised, hands: Hands, days: int) -> None:
    """보류된 주문이 하나씩 있는 지난 날들."""
    for symbol in ("000660", "000270", "035720")[:days]:
        row = await place(at, "limit", symbol=symbol)
        row.update(pdno="000100", tot_ccld_qty="4", tot_ccld_amt="3980")
        await at.poll()
        hands.clock.advance(DAY)
    assert len(at.desk.tracker.held_fills(ACCOUNT)) == days


async def _times(
    path: Path,
    hands: Hands,
    how: str,
    days: int,
    wait: float,
    *,
    fail: bool,
    arrange: Arrange = _held_days,
) -> tuple[list[float], int]:
    """폴이 시작하고 ``wait`` 초 뒤의 정지에서 취소마다 나간 때와, 이력의 요청의 수."""
    async with fresh(path, hands) as at:
        desk = at.desk
        await arrange(at, hands, days)
        _, ours = await _orders(at, 0, ORDERS, "ok", last=False)
        numbers = []
        for order_id in ours:
            record = await desk.tracker.get(order_id)
            assert record is not None
            numbers.append(record.broker_order_id)
        hands.clock.advance(120.0)
        sleeps = Sleeps(hands.clock)
        sent, asked = _watch(at, sleeps, "ok"), list[str]()
        get = at.exchange.get

        def counted(url: str, headers: Mapping[str, str], params: Any = None) -> Any:
            if url.endswith("inquire-daily-ccld"):
                asked.append(params["INQR_END_DT"])
                if fail and params["INQR_END_DT"] != asked[0]:
                    return _Answer(at.exchange, _status(500, ""))
            return get(url, headers, params)

        at.exchange.get = counted  # type: ignore[method-assign]
        for connection in (desk.db._writer, desk.db._reader):
            sleeps.count(connection)

        async def stopped() -> None:
            await sleeps.sleep(wait)
            if how == STOP:
                assert desk.manager is not None
                await desk.manager.stop_bot(BOT)
            elif how == SUSPEND:
                await desk.suspend()
            else:
                await _halt(at)

        real, asyncio.sleep = asyncio.sleep, sleeps.sleep  # type: ignore[assignment]
        try:
            await sleeps.drive(desk.poller._poll_and_apply(), stopped())
        finally:
            asyncio.sleep = real  # type: ignore[assignment]
        return [round(sent.get(n, NEVER) - wait, 2) for n in numbers], len(asked)


@pytest.mark.parametrize("how", [STOP, SUSPEND, HALT])
async def test_a_held_day_delays_a_cancel_by_one_window(
    tmp_path: Path, hands: Hands, how: str
) -> None:
    """보류된 날이 셋이어도 폴마다 조회 하나라 늦음은 창 하나를 넘지 않는다."""
    worst = 0.0
    for wait in (0.0, 0.5, 1.0):
        plain, one = await _times(
            tmp_path / f"{wait}-plain.db", hands, how, 0, wait, fail=False
        )
        assert one == 1
        for days in (1, 3):
            for fail in (False, True):
                cell = (how, wait, days, fail)
                times, asked = await _times(
                    tmp_path / f"{wait}-{days}-{fail}.db",
                    hands,
                    how,
                    days,
                    wait,
                    fail=fail,
                )
                assert asked == (4 if fail else 2), cell
                late = max(t - p for t, p in zip(times, plain, strict=True))
                assert late <= SLOT + 0.01, (cell, plain, times)
                assert max(times) <= LAST + 0.01, (cell, times)
                worst = max(worst, late)
    assert worst > SLOT - 0.01
