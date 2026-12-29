"""느린 DB에서 정지가 아는 주문을 취소하기까지 기다리는 쓰기 잠금의 수 (#2998).

다른 태스크가 쓰기 잠금을 이어서 쥔다. 새 주문의 길의 한 자리에서 정지가 오고, 그때부터
취소마다 그 앞에 지나간 쥠의 수를 센다. 고치기 전의 코드에서도 돌리므로 제출 기록의
이름을 쓰지 않는다.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from ante.eventbus.events import (
    OrderFailedEvent,
    OrderRequestEvent,
    OrderSubmittedEvent,
)
from tests.unit._async_test_utils import until
from tests.unit._cancel_times import OTHER, _second_bot
from tests.unit._stop_limit_rig import ACCOUNT, BOT, LIMIT, NO, SYMBOL, Desk, signal

STAGES = ("idle", "prepare", "gate", "sent", "refused", "tracking")
STOPS = ("stop", "suspend")
KNOWN = 3
JOIN = 0.02
"쥠마다 줄을 설 것이 다 서기를 기다리는 실제 시간(초)."
WRITE = 0.01
"``SlowLock`` 의 쓰기 하나의 시간(초)."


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

    def queued(self) -> bool:
        """누가 잠금을 기다린다."""
        return bool(self.lock._waiters)

    async def stop(self) -> None:
        self.over = True
        if self.task is not None:
            await self.task


class SlowLock(asyncio.Lock):
    """쓰기마다 느린 DB. 쓰기 잠금을 얻을 때마다 잠시 쉬고 얻은 수를 센다."""

    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    async def acquire(self) -> Any:
        await super().acquire()
        try:
            await asyncio.sleep(WRITE)
        except BaseException:
            self.release()
            raise
        self.count += 1
        return True


class Writes:
    """쓰기를 하나씩 센다. ``Holder`` 와 달리 한 번에 하나만 지나간다."""

    def __init__(self, desk: Desk) -> None:
        self.lock: Any = SlowLock()
        desk.db._write_lock = self.lock

    @property
    def rounds(self) -> int:
        return int(self.lock.count)

    async def grab(self, *_: Any) -> None:
        return None

    def queued(self) -> bool:
        """쓰기 하나가 돌고 있다."""
        return bool(self.lock.locked())

    async def stop(self) -> None:
        return None


async def _reach(desk: Desk, holder: Holder | Writes, stage: str, side: str) -> None:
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
    recording = stage == "prepare" and hasattr(desk.tracker, "submissions")
    if stage in ("tracking", "refused") or recording:
        await until(holder.queued, "저장이 줄을 섬")


async def _known(desk: Desk) -> set[str]:
    """아는 주문 셋을 내고 그 번호를 준다."""
    numbers = set()
    for _ in range(KNOWN):
        [order_id] = await desk.give(signal("limit", quantity=1.0))
        record = await desk.tracker.get(order_id)
        assert record is not None
        numbers.add(record.broker_order_id)
    return numbers


async def rounds(
    desk: Desk, how: str, stage: str, side: str, *, writes: bool = False
) -> list[int]:
    """아는 주문의 취소마다 그것이 나갈 때까지 지나간 쥠(``writes`` 면 쓰기)의 수."""
    if side == "sell":
        await desk.hold()
    numbers = await _known(desk)
    holder: Holder | Writes = Writes(desk) if writes else Holder(desk)
    seen, post = list[int](), desk.exchange.post
    began = 0

    def logged(url: str, headers: Any, json: Any, **more: Any) -> Any:
        desk.exchange.gate.set()
        if json.get("ORGN_ODNO") in numbers:
            seen.append(holder.rounds - began)
        return post(url, headers, json, **more)

    try:
        await _reach(desk, holder, stage, side)
        desk.exchange.post = logged  # type: ignore[method-assign]
        began = holder.rounds
        await asyncio.wait_for(getattr(desk, how)(), 60.0)
    finally:
        desk.exchange.gate.set()
        await holder.stop()
    return seen


async def crowded(desk: Desk, how: str, bots: tuple[str, ...]) -> list[int]:
    """그 봇들의 새 매수가 함께 적기에 있을 때 정지가 오면 취소마다 앞에 지나간 쓰기.

    ``bots`` 의 주문은 실행 밖에서 낸 것이라(훅과 외부 시그널처럼) 정지가 끊지 않는다.
    스텝의 주문 하나는 늘 있다.
    """
    numbers = await _known(desk)
    for bot in set(bots) - {BOT}:
        await _second_bot(SimpleNamespace(desk=desk), [])  # type: ignore[arg-type]
        assert bot == OTHER
    gateway: Any = desk.gateway
    lock = Writes(desk).lock
    arrived, real, seen = [], gateway._get_broker, list[int]()
    together = asyncio.Event()

    async def broker(account_id: str) -> Any:
        arrived.append(account_id)
        if len(arrived) == len(bots) + 1:
            together.set()
        await together.wait()
        return await real(account_id)

    gateway._get_broker = broker
    asked = [
        asyncio.ensure_future(
            desk.bus.publish(
                OrderRequestEvent(
                    account_id=ACCOUNT,
                    bot_id=bot,
                    strategy_id="s",
                    symbol=SYMBOL,
                    side="buy",
                    quantity=1.0,
                    order_type="limit",
                    price=LIMIT,
                )
            )
        )
        for bot in bots
    ]
    desk.script.signals = [signal("limit", quantity=1.0)]
    desk.script.step.set()
    await until(together.is_set, "모두 적기의 앞에 닿음")
    if hasattr(desk.tracker, "submissions"):
        await until(lambda: len(lock._waiters or ()) == len(bots), "적기가 줄을 섬")
    gateway._get_broker, began, post = real, lock.count, desk.exchange.post

    def logged(url: str, headers: Any, json: Any, **more: Any) -> Any:
        if json.get("ORGN_ODNO") in numbers:
            seen.append(lock.count - began)
        return post(url, headers, json, **more)

    desk.exchange.post = logged  # type: ignore[method-assign]
    await asyncio.wait_for(getattr(desk, how)(), 60.0)
    await asyncio.wait_for(asyncio.gather(*asked), 60.0)
    return seen
