"""새 주문이 보내기 앞의 한 자리에서 기다리는 사이에 정지가 온 칸 (#2998).

부르는 쪽, 자리, 방향, 유형, 멈추는 법의 곱이다. 칸마다 그 주문이 정지 뒤에 증권사로
나갔는지와, 나간 것이 열린 채 남았는지를 적는다. 고치기 전의 코드에서도 돌리고 그 답은
``fixtures/stop_windows_before.json`` 에 있다. ``record`` 와 ``late``
(기한을 넘김)는 고치기 전에 없는 자리라 빈 글이다.
"""

from __future__ import annotations

import asyncio
from itertools import product
from pathlib import Path
from typing import Any

from ante.core import clock
from tests.unit._async_test_utils import hooks_done, until
from tests.unit._ending_rig import BOT, STOP
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    Desk,
    Hands,
    an_external_signal,
    signal,
)

ENTRIES = ("step", "fill", "external")
PLACES = ("reserve", "limit", "broker", "record", "late", "account")
HOWS = ("stop", "suspend", "delete")
WAITING = ("limit", "broker", "record", "late", "account")
"게이트웨이가 주문을 받은 뒤 보내기 앞에서 기다리는 자리."


class Held:
    """한 자리에 온 새 주문을 붙든다."""

    def __init__(self) -> None:
        self.reached, self.gate = asyncio.Event(), asyncio.Event()

    def before(self, real: Any) -> Any:
        async def held(*args: Any, **given: Any) -> Any:
            self.reached.set()
            await self.gate.wait()
            return await real(*args, **given)

        return held


def _hold(desk: Desk, place: str, held: Held) -> None:
    gateway: Any = desk.gateway
    if place == "reserve":
        treasury: Any = desk.treasury
        treasury.reserve_for_order = held.before(treasury.reserve_for_order)
    elif place == "limit":
        limiter = gateway._get_rate_limiter(desk.account.account_id)
        limiter.acquire = held.before(limiter.acquire)
    elif place == "broker":
        gateway._get_broker = held.before(gateway._get_broker)
    elif place == "account":
        gateway._readiness_gate = held.before(gateway._readiness_gate)
    else:
        submissions: Any = getattr(desk.tracker, "submissions")  # noqa: B009
        submissions._save = held.before(submissions._save)


def cells() -> list[str]:
    """칸의 이름 전부. 매도에는 예약의 자리가 없다."""
    return [
        "/".join(cell)
        for cell in product(
            HOWS, ENTRIES, PLACES, ("buy", "sell"), ("limit", "stop_limit")
        )
        if cell[2:4] != ("reserve", "sell")
    ]


async def window(desk: Desk, cell: str) -> str:
    """칸 하나: 나가지 않음, 취소됨, 열린 채 남음. 없는 자리면 빈 글이다.

    붙든 주문은 정지가 끝난 뒤에 놓아, 기계의 빠르기와 상관없이 차례가 하나다.
    """
    how, entry, place, side, kind = cell.split("/")
    earlier = asyncio.all_tasks()
    submissions: Any = getattr(desk.tracker, "submissions", None)
    if place in ("record", "late") and submissions is None:
        return ""
    if side == "sell":
        await desk.hold()
    expired = asyncio.Event()
    held, before = Held(), len(desk.exchange.orders)
    _hold(desk, place, held)
    if place == "late":

        async def limit(_: float) -> None:
            try:
                await until(lambda: stopping is not None and stopping.done(), "정지")
            finally:
                expired.set()

        submissions._sleep = limit
    over = {"stop_price": STOP} if kind == "stop_limit" else {}
    desk.script.signals = [signal(kind, side, 1.0, **over)]
    asked: asyncio.Future[Any] | None = None
    stopping: asyncio.Future[Any] | None = None
    if entry == "step":
        desk.script.step.set()
    elif entry == "fill":
        asked = asyncio.ensure_future(desk.bot.on_order_filled(desk.a_fill()))
    else:
        asked = asyncio.ensure_future(desk.bot.on_external_signal(an_external_signal()))
    manager: Any = desk.manager

    def left() -> bool:
        """적기를 붙든 자리에서, 그 제출이 적기를 더 기다리지 않는다."""
        return place in ("record", "late") and not submissions.sending(ACCOUNT)

    try:
        await until(held.reached.is_set, f"{place}에 닿음")
        if how == "stop":
            stopping = asyncio.ensure_future(manager.stop_bot(BOT))
        elif how == "suspend":
            stopping = asyncio.ensure_future(desk.suspend())
        else:
            stopping = asyncio.ensure_future(manager.delete_bot(BOT))
        await until(lambda: desk.bot._run.orders_closed, "정지가 관문을 닫음")
        # 스텝의 정지는 끊긴 제출의 적기를 기다려, 놓기 앞에는 끝나지 않는다.
        ended = stopping.done
        await until(lambda: ended() or (entry == "step" and left()), "정지의 끝")
        if place == "late":
            await until(lambda: expired.is_set() and left(), "기한이 지남")
    finally:
        held.gate.set()
    going = [task for task in (asked, stopping) if task is not None]
    await asyncio.wait_for(asyncio.gather(*going, return_exceptions=True), 30.0)
    await hooks_done(desk.bot)
    # 끊긴 제출이 남긴 일이 뒤늦게 내는 주문도 센다.
    await until(lambda: not asyncio.all_tasks() - earlier, "창이 띄운 일의 끝")
    made = list(desk.exchange.orders.values())[before:]
    if not made:
        return "나가지 않음"
    return "열린 채 남음" if any(order.open for order in made) else "취소됨"


async def windows(folder: Path, chosen: list[str]) -> dict[str, str]:
    """칸마다 새 DB와 새 서비스에서 돌린다."""
    found = {}
    for number, cell in enumerate(chosen):
        hands = Hands(folder / f"{number}.db")
        with clock.use_clock(hands.clock):
            desk = await hands.boot()
            try:
                found[cell] = await window(desk, cell)
            finally:
                await desk.shut()
    return found
