"""느린 DB에서 정지가 아는 주문을 취소하기까지 기다리는 쓰기 잠금의 수 (#2998).

다른 태스크가 쓰기 잠금을 이어서 쥔다. 새 주문의 길의 한 자리에서 정지가 오고, 그때부터
취소마다 그 앞에 지나간 쥠의 수를 센다. 고치기 전의 코드에서도 돌리므로 제출 기록의
이름을 쓰지 않는다.
"""

from __future__ import annotations

import asyncio
from typing import Any

from ante.eventbus.events import OrderFailedEvent, OrderSubmittedEvent
from tests.unit._async_test_utils import until
from tests.unit._stop_limit_rig import NO, Desk, signal

STAGES = ("idle", "prepare", "gate", "sent", "refused", "tracking")
STOPS = ("stop", "suspend")
KNOWN = 3
JOIN = 0.02
"쥠마다 줄을 설 것이 다 서기를 기다리는 실제 시간(초)."


class Holder:
    """쓰기 잠금을 이어서 쥔다. 누가 줄을 서면 잠시 뒤 놓고 다시 줄을 선다."""

    def __init__(self, desk: Desk) -> None:
        self.lock = desk.db._write_lock
        self.rounds = 0
        self.over = False
        self.task: asyncio.Task[None] | None = None

    async def grab(self, *_: Any) -> None:
        """지금 쥐고, 이어서 쥐는 태스크를 띄운다."""
        await self.lock.acquire()
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            await until(lambda: self.over or self.lock._waiters, "줄", seconds=60.0)
            if not self.over:
                await asyncio.sleep(JOIN)
            self.rounds += 1
            self.lock.release()
            if self.over:
                return
            await asyncio.sleep(0)
            await self.lock.acquire()

    async def stop(self) -> None:
        self.over = True
        if self.task is not None:
            await self.task


async def _reach(desk: Desk, holder: Holder, stage: str, side: str) -> None:
    """새 주문 하나를 그 자리에 세우고 잠금을 쥔다."""
    gateway: Any = desk.gateway
    reached = asyncio.Event()

    async def forever(*_: Any, **__: Any) -> Any:
        reached.set()
        await asyncio.Event().wait()

    if stage == "idle":
        await holder.grab()
        return
    real = gateway._get_broker
    if stage == "prepare":

        async def broker(account_id: str) -> Any:
            found = await real(account_id)
            await holder.grab()
            reached.set()
            if not hasattr(desk.tracker, "submissions"):
                await asyncio.Event().wait()
            return found

        gateway._get_broker = broker
    elif stage == "gate":
        gateway._readiness_gate = forever
    elif stage == "sent":
        desk.exchange.gate.clear()
    else:
        kind = OrderSubmittedEvent if stage == "tracking" else OrderFailedEvent
        if stage == "refused":
            desk.exchange.refusals = [NO]

        async def told(_: object) -> None:
            await holder.grab()
            reached.set()

        desk.bus.subscribe(kind, told, 6 if stage == "tracking" else 200)
    desk.script.signals = [signal("limit", side, quantity=1.0)]
    desk.script.step.set()
    if stage == "sent":
        await until(lambda: desk.exchange.waiting, "증권사의 답을 기다림")
    else:
        await until(reached.is_set, stage)
    if stage in ("gate", "sent"):
        await holder.grab()
    gateway._get_broker = real
    if stage in ("tracking", "refused"):
        await until(lambda: holder.lock._waiters, "저장이 줄을 섬")


async def rounds(desk: Desk, how: str, stage: str, side: str) -> list[int]:
    """아는 주문의 취소마다 정지에서 그것이 나갈 때까지 지나간 쥠의 수."""
    if side == "sell":
        await desk.hold()
    numbers = set()
    for _ in range(KNOWN):
        [order_id] = await desk.give(signal("limit", quantity=1.0))
        record = await desk.tracker.get(order_id)
        assert record is not None
        numbers.add(record.broker_order_id)
    holder, seen, post = Holder(desk), list[int](), desk.exchange.post
    began = 0

    def logged(url: str, headers: Any, json: Any) -> Any:
        desk.exchange.gate.set()
        if json.get("ORGN_ODNO") in numbers:
            seen.append(holder.rounds - began)
        return post(url, headers, json)

    try:
        await _reach(desk, holder, stage, side)
        desk.exchange.post = logged  # type: ignore[method-assign]
        began = holder.rounds
        await asyncio.wait_for(getattr(desk, how)(), 60.0)
    finally:
        desk.exchange.gate.set()
        await holder.stop()
    return seen
