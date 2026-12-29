"""종료의 시작 뒤에 증권사로 나간 새 주문과 접수 여부를 모르는 주문을 세는 틀 (#3983).

제품의 ``_shutdown`` 을 지난다. 봇마다 체결이 있고, 훅이 후속 주문을 돌려준다. 증권사의
답과 상한은 손으로 정한다.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from itertools import product
from typing import Any

from ante.bot import BotConfig
from ante.bot.providers.live import LiveOrderView, LivePortfolioView
from ante.eventbus.events import ExternalSignalEvent, OrderFailedEvent
from ante.main import _shutdown
from ante.strategy import StrategyContext
from tests.unit._async_test_utils import until
from tests.unit._bot_supervisor_fakes import Sleep
from tests.unit._budget_overlap_rig import count
from tests.unit._hook_line_rig import QUIET, Player
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, Desk, Hands, signal, within
from tests.unit.test_bot_stop_cancels_orders import FakeDataProvider

STATES = ["hooking", "sending"]
"종료가 시작될 때: 앞의 훅이 돌고 뒤에 둘이 밀렸다, 후속 주문이 답을 기다린다."
ANSWERS = ["at-once", "within", "beyond"]
SETTLES = ["quick", "slow"]
CELLS = list(product(STATES, [1, 2, 3], ANSWERS, SETTLES))


@dataclass(frozen=True)
class Seen:
    """종료의 시작 뒤에 나간 새 주문, 접수 여부를 모르는 주문, 증권사에만 있는 주문."""

    sent: int
    unknown: int
    untracked: int


async def _add(desk: Desk, bot_id: str, player: Player) -> Any:
    manager = desk.manager
    assert manager is not None
    await desk.treasury.allocate(bot_id, 500_000.0)
    bot = await manager.create_bot(
        BotConfig(
            bot_id=bot_id,
            strategy_id=f"s-{bot_id}",
            account_id=ACCOUNT,
            auto_restart=False,
            interval_seconds=3600,
        ),
        player.strategy(),
        StrategyContext(
            bot_id=bot_id,
            data_provider=FakeDataProvider(),
            portfolio=LivePortfolioView(desk.treasury, desk.positions, ACCOUNT),
            order_view=LiveOrderView(desk.tracker, ACCOUNT),
        ),
    )
    await manager.start_bot(bot_id)
    return bot


async def _slow_bot(desk: Desk) -> asyncio.Event:
    """체결이 없는 봇 하나. 끊긴 스텝이 놓아 줄 때까지 끝나지 않는다."""
    entered, go = asyncio.Event(), asyncio.Event()

    async def on_step(_: Any, __: Any) -> list[Any]:
        entered.set()
        while not go.is_set():
            try:
                await go.wait()
            except asyncio.CancelledError:
                continue
        return []

    player = Player()
    kind = player.strategy()
    kind.on_step = on_step  # type: ignore[method-assign]
    player.strategy = lambda: kind  # type: ignore[method-assign]
    await _add(desk, "slow", player)
    await within(entered.wait())
    return go


async def run_cell(
    hands: Hands, state: str, bots: int, answer: str, settle: str
) -> Seen:
    """한 칸. ``hands`` 는 칸마다 새것이다."""
    desk = await hands.boot()
    exchange, manager = desk.exchange, desk.manager
    assert manager is not None
    desk.publisher._drain_interval = QUIET
    hook, players = asyncio.Event(), [Player() for _ in range(bots)]
    going: list[int] = []

    async def on_fill() -> None:
        going.append(1)
        await hook.wait()

    step = await _slow_bot(desk) if settle == "slow" else asyncio.Event()
    orders: list[str] = []
    for number, player in enumerate(players):
        player.every = [signal("limit", "buy", 1.0), signal("limit", "buy", 1.0)]
        if state == "hooking":
            player.on_fill = on_fill
        order = signal("limit", quantity=3.0)
        if number == 0:
            player.put_on(desk.bot)
            orders += await desk.give(order)
            continue
        bot = await _add(desk, f"bot{number}", player)
        player.gives = [order]
        await bot.on_external_signal(
            ExternalSignalEvent(
                account_id=ACCOUNT, bot_id=bot.bot_id, signal_id="s", symbol=SYMBOL
            )
        )
        [record] = [r for r in await desk.open_orders() if r.bot_id == bot.bot_id]
        orders.append(record.order_id)
    for _ in range(3 if state == "hooking" else 1):
        for order_id in orders:
            record = await desk.tracker.get(order_id)
            assert record is not None
            exchange.fill(1.0, odno=record.broker_order_id)
        await within(desk.poller._poll_and_apply())
    if state == "sending" and answer != "at-once":
        exchange.gate.clear()
    await desk.publisher.start()
    desk.publisher.notify()
    if state == "hooking":
        await until(lambda: going, "훅의 시작", seconds=5)
    elif answer == "at-once":
        await until(
            lambda: count(desk.path, "fill_outbox WHERE published = 0") == 0, seconds=5
        )
    else:
        await until(lambda: exchange.waiting, "제출", seconds=5)
    await asyncio.sleep(0.03)
    if answer != "at-once":
        exchange.gate.clear()
    before = len(exchange.placed)
    ending = asyncio.ensure_future(_shutdown(desk.services()))
    try:
        await asyncio.sleep(0.02)
        hook.set()
        await asyncio.sleep(0.02)
        if answer == "within":
            exchange.gate.set()
            await asyncio.sleep(0.02)
        step.set()
        capped = False

        def wake() -> None:
            nonlocal capped
            desk.parked.wake_others()
            if answer == "beyond" and not capped and loop.time() > began + 0.1:
                capped = bool(desk.parked._wake({Sleep.CAP}))

        loop = asyncio.get_running_loop()
        began = loop.time()
        await until(ending.done, "종료", seconds=10, each=wake)
        ending.result()
    finally:
        hook.set()
        step.set()
        exchange.gate.set()
        await asyncio.wait({ending}, timeout=10)
    return Seen(
        sent=len(exchange.placed) - before,
        unknown=sum(
            f.error_code == "order_outcome_unknown" for f in desk.seen[OrderFailedEvent]
        ),
        untracked=len(exchange.orders) - count(desk.path, "order_tracker"),
    )


__all__ = ["ANSWERS", "BOT", "CELLS", "SETTLES", "STATES", "Seen", "run_cell"]
