"""봇이 스스로 낸 주문의 이벤트와 훅과 스텝의 끝의 차례를 글로 뜨는 틀 (#3983).

``tests/fixtures/own_task_hooks_before.json`` 은 훅의 줄이 들기 전의 코드에서 뜬 것이다.
스텝이나 ``on_data`` 하나와 그 뒤의 빈 스텝 하나를 돌린다. 훅의 줄에는 그것이 스텝이나
``on_data`` 의 태스크에서 돌았는지를 적는다.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from pathlib import Path
from typing import Any

from ante.eventbus.events import (
    BotErrorEvent,
    BotStepCompletedEvent,
    ExternalSignalEvent,
)
from ante.strategy import Signal, Strategy, StrategyMeta
from tests.unit._async_test_utils import until
from tests.unit._stop_limit_rig import ACCOUNT, BOT, LIMIT, SYMBOL, Hands, signal

PINNED = Path(__file__).parents[1] / "fixtures" / "own_task_hooks_before.json"
ENTRIES = ["step", "data"]
MODES = ["live", "virtual"]
ACTS = ["none", "cancel", "modify", "raises", "cut", "slow", "spawned"]
"훅이 한 번 하는 것. ``spawned`` 는 훅이 띄운 태스크에서 취소를 넣는다."
_IDS = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class Tape:
    """본 것을 차례로 적는다. 주문의 번호는 나온 차례의 이름으로 바꾼다."""

    def __init__(self, act: str) -> None:
        self.act = act
        self.lines: list[str] = []
        self.names: dict[str, str] = {}
        self.signals: list[Signal] = []
        self.follow: list[Signal] = []
        self.gate = asyncio.Event()
        self.task: asyncio.Task[Any] | None = None
        self.acted = False
        self.paced = False
        self.ends = 0

    def write(self, line: str) -> None:
        self.lines.append(
            _IDS.sub(
                lambda m: self.names.setdefault(m[0], f"o{len(self.names) + 1}"), line
            )
        )

    def see(self, event: Any) -> None:
        """버스의 미들웨어: 발행된 차례."""
        told = [type(event).__name__]
        for name in ("order_id", "side", "result", "message", "title"):
            value = getattr(event, name, "")
            if name == "message" and not isinstance(event, BotStepCompletedEvent):
                continue
            if value:
                told.append(f"{name}={value}")
        self.write(" ".join(told))
        if isinstance(event, BotStepCompletedEvent | BotErrorEvent):
            self.ends += 1

    async def hook(self, name: str, ctx: Any, order_id: str, *, acts: bool) -> None:
        where = "제자리" if asyncio.current_task() is self.task else "다른 태스크"
        self.write(f"{name}> {order_id} {where}")
        ended = "예외"
        try:
            if acts and not self.acted:
                self.acted = True
                await self._do(ctx, order_id)
            ended = "끝"
        finally:
            self.write(f"{name}< {ended}")

    async def _do(self, ctx: Any, order_id: str) -> None:
        if self.act == "slow":
            await asyncio.sleep(0.01)
        if self.act in ("cancel", "slow"):
            ctx.cancel_order(order_id, reason="hook")
        elif self.act == "modify":
            ctx.modify_order(order_id, price=LIMIT - 10)
        elif self.act == "raises":
            raise RuntimeError("전략의 가짜 실패")
        elif self.act == "cut":
            child = asyncio.ensure_future(asyncio.sleep(3600))
            child.cancel()
            await child
        elif self.act == "spawned":

            async def put() -> None:
                ctx.cancel_order(order_id, reason="spawned")

            await asyncio.ensure_future(put())

    def strategy(self) -> type[Strategy]:
        tape = self

        class Taped(Strategy):
            meta = StrategyMeta(
                name="taped",
                version="1.0.0",
                description="test",
                accepts_external_signals=True,
            )

            async def on_step(self, context: Any) -> list[Signal]:
                if not tape.paced:
                    await tape.gate.wait()
                    tape.gate.clear()
                tape.task = asyncio.current_task()
                tape.write("on_step")
                signals, tape.signals = tape.signals, []
                return signals

            async def on_data(self, data: dict[str, Any]) -> list[Signal]:
                tape.task = asyncio.current_task()
                tape.write("on_data")
                signals, tape.signals = tape.signals, []
                return signals

            async def on_fill(self, fill: dict[str, Any]) -> list[Signal]:
                follow, tape.follow = tape.follow, []
                await tape.hook("on_fill", self.ctx, fill["order_id"], acts=True)
                return follow

            async def on_order_update(self, update: dict[str, Any]) -> None:
                name = f"on_order_update[{update['status']}]"
                acts = update["status"] == "submitted"
                await tape.hook(name, self.ctx, update["order_id"], acts=acts)

        return Taped


async def record(hands: Hands, boot: Any, mode: str, entry: str, act: str) -> list[str]:
    """한 칸을 돌려 뜬 글."""
    tape = Tape(act)
    if mode == "live":
        held: Any = await hands.boot(tape.strategy())
        held.script.step.set()
        bot = held.bot
    else:
        held = await boot(fund=True)
        held.desk.strategy = tape.strategy
        await held.manage()
        bot = held.manager.get_bot(BOT)
        tape.follow = [signal("limit", "sell", 1.0)]
    bot.config.interval_seconds = 0
    stepping = bot._supervised_step
    if mode == "live":
        stepping = type(bot)._supervised_step.__get__(bot)

    async def paced(run: Any, started: list[float]) -> bool:
        await tape.gate.wait()
        tape.gate.clear()
        return await stepping(run, started)  # type: ignore[no-any-return]

    bot._supervised_step = paced
    held.bus.use(tape.see)

    async def step() -> None:
        ends = tape.ends
        tape.gate.set()
        await until(lambda: tape.ends > ends, "스텝의 끝", seconds=10)

    await step()
    tape.paced = True
    tape.lines.clear()
    tape.signals = [signal("limit", quantity=1.0), signal("limit", quantity=2.0)]
    if entry == "step":
        await step()
    else:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.ensure_future(
                held.bus.publish(
                    ExternalSignalEvent(
                        account_id=ACCOUNT, bot_id=BOT, signal_id="s", symbol=SYMBOL
                    )
                )
            )
    if bot._run.task.done() or bot._run.orders_closed:
        await until(bot._run.task.done, "실행의 끝", seconds=10)
        await until(lambda: held.manager._supervisors[BOT].state.stage.name == "IDLE")
    else:
        await step()
    await asyncio.sleep(0.01)
    tape.gate.clear()
    return tape.lines
