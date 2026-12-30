"""다른 봇의 주문이 창을 쉬지 않고 채우는 동안 시세를 읽고 손절을 내는 봇의 끝 (#4010).

실행의 루프와 스텝의 기한과 감독자의 재시작이 실제이고 가상의 시계로 돈다. 고치기 전의
소스에서도 돌아서 새 이름을 쓰지 않는다. ``tests/fixtures/starved_before.json`` 을 다시
뜨려면 고치기 전의 ``src`` 를 앞에 둔 ``PYTHONPATH`` 로
``python -m tests.unit._starved_rig <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
import types
from collections.abc import Awaitable
from dataclasses import asdict, dataclass, replace
from itertools import product
from pathlib import Path
from typing import Any

from ante.bot import BotConfig
from ante.bot import bot as bot_module
from ante.bot.providers.live import LiveOrderView, LivePortfolioView
from ante.core import clock
from ante.eventbus.events import BotErrorEvent, BotStepCompletedEvent
from ante.strategy import Signal, Strategy, StrategyContext, StrategyMeta
from tests.conftest import ManualClock
from tests.unit._halt_lanes import OK
from tests.unit._request_line_rig import CROWD, CROWD_LOT, LineCell
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    SYMBOL,
    TEN,
    Desk,
    Hands,
    signal,
    within,
)
from tests.unit.test_bot_stop_cancels_orders import FakeDataProvider

STARVED = "bot-starved"
QUOTES, LANES, SPANS, LIMITS = (3, 6, 12), (1, 3, 6), (60, 240), (1, 3)
"""스텝이 읽는 시세의 수, 앞의 답 뒤에 곧바로 다음 주문을 내는 줄의 수, 주문이 이어지는
초, 어댑터의 창의 한도(모의와 실전)."""
SETTLED, END = 10.0, 420.0
"손절을 정하기 시작하는 때와 보기를 멈추는 때."


@dataclass
class Starved:
    """그 봇의 끝. 때는 초이고 없으면 그런 일이 없었다."""

    sold: float | None
    "증권사가 손절을 받은 때."
    errors: int
    "봇이 오류로 끝난 수."
    timeouts: int
    status: str


class _Asyncio(types.ModuleType):
    """``wait_for`` 만 가상의 시계로 세는 ``asyncio``."""

    def __init__(self, sleeps: Any) -> None:
        super().__init__("asyncio")
        self._sleeps = sleeps

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    async def wait_for(self, work: Awaitable[Any], timeout: float | None) -> Any:
        task = asyncio.ensure_future(work)
        try:
            await self._sleeps.wait({task}, timeout=timeout)
            if not task.done():
                raise TimeoutError
            return task.result()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class _Run:
    def __init__(self, desk: Desk, manual: ManualClock) -> None:
        self.desk = desk
        orders = [("L", OK, 0), ("L", OK, 1)]
        self.cell = LineCell(desk, manual, "stop", orders, CROWD)  # type: ignore[arg-type]
        self.sold: float | None = None
        self.errors = self.timeouts = 0
        self.status = ""

    def _strategy(self, quotes: int) -> type[Strategy]:
        desk, cell = self.desk, self.cell
        decided: list[bool] = []

        class Stops(Strategy):
            """시세를 모두 읽으면 손절을 한 번 낸다."""

            meta = StrategyMeta(name="stops", version="1.0.0", description="test")

            async def on_step(self, context: Any) -> list[Signal]:
                for number in range(quotes):
                    await desk.gateway.get_current_price(
                        f"{number:06d}", account_id=ACCOUNT
                    )
                if decided or cell.now() < SETTLED:
                    return []
                decided.append(True)
                return [Signal(SYMBOL, "sell", 1.0, order_type="market")]

        return Stops

    async def arrange(self, quotes: int, limit: int, restart: bool) -> None:
        desk, cell = self.desk, self.cell
        await cell.ready(limit)
        manager: Any = desk.manager
        await desk.treasury.allocate(STARVED, 100_000.0)
        # 거래 모드의 확인은 이 표의 물음이 아니다
        service, manager._account_service = manager._account_service, None
        await manager.create_bot(
            BotConfig(
                bot_id=STARVED,
                strategy_id="stops",
                account_id=ACCOUNT,
                auto_restart=restart,
                interval_seconds=10,
            ),
            self._strategy(quotes),
            StrategyContext(
                bot_id=STARVED,
                data_provider=FakeDataProvider(),
                portfolio=LivePortfolioView(desk.treasury, desk.positions, ACCOUNT),
                order_view=LiveOrderView(desk.tracker, ACCOUNT),
            ),
        )
        manager._account_service = service
        await desk.db.execute("UPDATE positions SET bot_id = ?", (STARVED,))
        await desk.positions.initialize()
        cell.timed += [*manager._executors.values(), *manager._supervisors.values()]
        desk.bus.subscribe(BotErrorEvent, self._failed, priority=1000)
        desk.bus.subscribe(BotStepCompletedEvent, self._stepped, priority=1000)

    def _failed(self, event: Any) -> None:
        self.errors += event.bot_id == STARVED

    def _stepped(self, event: Any) -> None:
        self.timeouts += event.bot_id == STARVED and event.result == "timeout"

    async def _lane(self, number: int, span: float) -> None:
        """다른 봇이 앞의 답 뒤에 곧바로 다음 매수를 낸다."""
        bot, asked = self.cell.crowd, number
        while self.cell.now() < span:
            asked += 7
            buying = replace(
                signal("limit", quantity=CROWD_LOT), symbol=f"{700 + asked % 77:06d}"
            )
            await bot._publish_signals([buying], run=bot._run)

    async def _polls(self) -> None:
        while True:
            await self.desk.poller._poll_and_apply()
            await self.cell.sleeps.sleep(60.0)

    async def go(self, lanes: int, span: float) -> None:
        cell, manager = self.cell, self.desk.manager
        assert manager is not None
        cell.loads = lambda: []  # type: ignore[method-assign]
        cell.seen.done = [0.0, 0.0]

        async def act() -> None:
            works = [self._lane(number, span) for number in range(lanes)]
            tasks = [asyncio.ensure_future(w) for w in (*works, self._polls())]
            try:
                await cell.sleeps.sleep(3.0)
                await manager.start_bot(STARVED)
                while cell.now() < END:
                    await cell.sleeps.sleep(1.0)
                self.status = str(manager._bots[STARVED].status.value)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        real, bot_module.asyncio = bot_module.asyncio, _Asyncio(cell.sleeps)
        try:
            await cell.drive(act)
        finally:
            bot_module.asyncio = real
        self.sold = next((at for at, side in cell.placed if side == "sell"), None)


async def starved(
    path: Path, quotes: int, lanes: int, span: int, limit: int, restart: bool
) -> Starved:
    """칸 하나를 새 DB로 돌린다."""
    hands = Hands(path)
    manual = hands.clock = ManualClock(TEN)
    with clock.use_clock(manual):
        desk = await hands.boot()
        try:
            await desk.hold()
            run = _Run(desk, manual)
            await run.arrange(quotes, limit, restart)
            await run.go(lanes, span)
            return Starved(run.sold, run.errors, run.timeouts, run.status)
        finally:
            await within(desk.shut())


def cells() -> list[tuple[int, int, int, int, bool]]:
    return list(product(QUOTES, LANES, SPANS, LIMITS, (True, False)))


def name(cell: tuple[Any, ...]) -> str:
    quotes, lanes, span, limit, restart = cell
    again = "재시작" if restart else "재시작 없음"
    return f"시세 {quotes}/줄 {lanes}/{span}초/한도 {limit}/{again}"


async def measure(path: Path, chosen: list[Any]) -> dict[str, dict[str, Any]]:
    seen = {}
    for number, cell in enumerate(chosen):
        seen[name(cell)] = asdict(await starved(path / f"{number}.db", *cell))
        for made in path.glob(f"{number}.db*"):
            made.unlink()
    return seen


async def _write(target: Path) -> None:
    with tempfile.TemporaryDirectory() as made:
        seen = await measure(Path(made), cells())
    rows = [
        f"{json.dumps(key, ensure_ascii=False)}: {json.dumps(value)}"
        for key, value in seen.items()
    ]
    target.write_text("{\n" + ",\n".join(rows) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(_write(Path(sys.argv[1])))
