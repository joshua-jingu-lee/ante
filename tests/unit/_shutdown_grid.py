"""종료의 시작 뒤에 증권사로 나간 새 주문과 접수 여부를 모르는 주문을 세는 틀 (#3983).

제품의 ``_shutdown`` 을 지난다. 봇마다 체결이 있고, 훅이 후속 주문을 돌려준다. 증권사의
답과 상한은 손으로 정한다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from itertools import product
from typing import Any

from ante.bot import BotConfig
from ante.bot.providers.live import LiveOrderView, LivePortfolioView
from ante.eventbus.events import (
    ExternalSignalEvent,
    NotificationEvent,
    OrderFailedEvent,
    OrderRequestEvent,
    OrderSubmittedEvent,
)
from ante.main import _shutdown
from ante.strategy import StrategyContext
from tests.unit._async_test_utils import until
from tests.unit._bot_supervisor_fakes import ParkedClock, Sleep
from tests.unit._budget_overlap_rig import count
from tests.unit._hook_line_rig import QUIET, Player
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, Desk, Hands, signal, within
from tests.unit.test_bot_stop_cancels_orders import FakeDataProvider

STATES = ["hooking", "sending"]
"종료가 시작될 때: 앞의 훅이 돌고 뒤에 둘이 밀렸다, 후속 주문이 답을 기다린다."
ANSWERS = ["at-once", "within", "beyond"]
SETTLES = ["quick", "slow"]
WITHOUT = "none"
"``settle`` 의 값: 종료하지 않는다. 증권사가 답하지 않은 채 제한을 넘긴다."
APPROVED = "approved"
"``state`` 의 값: 예약을 잡았고 증권사에 내기 전이다."
TOKEN = "token"
"``state`` 의 값: 어댑터에 넘겼고 그 안에서 토큰을 기다린다. 종료의 시작 뒤에 받는다."
SECOND = "second"
"``state`` 의 값: 첫 후속 주문은 접수됐고 둘째가 증권사의 답을 기다린다."
ACCEPTED = "accepted"
"``settle`` 의 값: 종료하지 않는다. 늦게 받는다(주문의 제한이 상한보다 길다)."
LATE_SYNC = "late-sync"
"``settle`` 의 값: 자금 동기화의 멈춤이 늦어 봇의 정지가 늦게 시작한다."
CELLS = list(product(STATES, [1, 2, 3], ANSWERS, SETTLES))


type End = tuple[tuple[str, ...], bool, bool, tuple[str, ...], int]


@dataclass(frozen=True)
class Seen:
    """종료의 시작 뒤에 나간 새 주문, 접수 여부를 모르는 주문, 그것들의 끝.

    ``flying`` 은 시작할 때 내는 중이던 주문의 수, ``ends`` 는 그 주문마다의 (실패의
    코드들, 남은 예약, 추적, 거래의 행, 알림의 수)다.
    """

    sent: int
    unknown: int
    flying: int
    ends: tuple[End, ...]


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
    hands: Hands,
    state: str,
    bots: int,
    answer: str,
    settle: str,
    cap: Callable[[ParkedClock], None] | None = None,
) -> Seen:
    """한 칸. ``hands`` 는 칸마다 새것이다.

    종료의 상한은 부르는 테스트가 ``cap`` 으로 깨운다. 답이 상한 밖이면 있어야 한다.
    """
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
    asked: list[str] = []
    desk.bus.subscribe(OrderRequestEvent, lambda e: asked.append(str(e.event_id)), 3000)
    hold = asyncio.Event()
    if state == APPROVED:
        prepare = desk.gateway._prepare_submit

        async def held(*given: Any, **more: Any) -> Any:
            going.append(1)
            await hold.wait()
            return await prepare(*given, **more)

        desk.gateway._prepare_submit = held  # type: ignore[method-assign]
    if state == TOKEN:

        async def token() -> None:
            going.append(1)
            await hold.wait()

        desk.broker._ensure_authenticated = token
        exchange.gate.set()
    if state == SECOND:
        desk.bus.subscribe(OrderSubmittedEvent, lambda _: exchange.gate.clear(), 3000)
    synced = asyncio.Event()
    if settle == LATE_SYNC:
        desk.treasury.stop_sync = synced.wait  # type: ignore[method-assign]
    await desk.publisher.start()
    desk.publisher.notify()
    if state in ("hooking", APPROVED, TOKEN):
        await until(lambda: going, "훅의 시작", seconds=5)
    elif answer == "at-once":
        await until(
            lambda: count(desk.path, "fill_outbox WHERE published = 0") == 0, seconds=5
        )
    elif state == SECOND:
        await until(
            lambda: exchange.waiting and len(asked) == 2 * bots, "둘째 제출", seconds=5
        )
    else:
        await until(lambda: exchange.waiting, "제출", seconds=5)
    await asyncio.sleep(0.03)
    if answer != "at-once":
        exchange.gate.clear()
    before, flying = len(exchange.placed), list(asked)
    if settle == WITHOUT:
        exchange.refusals = [TimeoutError] * 2 * bots
        exchange.gate.set()
        await until(
            lambda: {f.order_id for f in desk.seen[OrderFailedEvent]} >= set(flying),
            "제한을 넘긴 제출의 끝",
            seconds=10,
        )
        await asyncio.sleep(0.03)
        return _seen(desk, before, flying)
    if settle == ACCEPTED:
        exchange.gate.set()
        placed = ", ".join(f"'{o}'" for o in flying)
        await until(
            lambda: (
                count(desk.path, f"order_tracker WHERE order_id IN ({placed})")
                == len(flying)
            ),
            "늦게 받은 제출의 기록",
            seconds=10,
        )
        await asyncio.sleep(0.03)
        return _seen(desk, before, flying)
    ending = asyncio.ensure_future(_shutdown(desk.services()))
    try:
        await asyncio.sleep(0.02)
        hook.set()
        if state == TOKEN:
            hold.set()
        await asyncio.sleep(0.02 if settle != LATE_SYNC else 0.1)
        synced.set()
        if answer == "within":
            exchange.gate.set()
            await asyncio.sleep(0.02)
        step.set()
        capped = False

        def wake() -> None:
            nonlocal capped
            desk.parked.wake_others()
            due = Sleep.CAP in desk.parked.kinds.values() and loop.time() > began + 0.1
            if answer == "beyond" and not capped and due:
                assert cap is not None, "상한을 깨울 쪽이 없다"
                cap(desk.parked)
                capped = True

        loop = asyncio.get_running_loop()
        began = loop.time()
        await until(ending.done, "종료", seconds=10, each=wake)
        ending.result()
    finally:
        hook.set()
        hold.set()
        synced.set()
        step.set()
        exchange.gate.set()
        await asyncio.wait({ending}, timeout=10)
    return _seen(desk, before, flying)


def _seen(desk: Desk, before: int, flying: list[str]) -> Seen:
    failed = [f for f in desk.seen[OrderFailedEvent] if f.order_id in flying]
    held = {o for b in (BOT, "bot1", "bot2") for o in desk.treasury.get_reservations(b)}

    def end(order_id: str) -> End:
        mine = f"WHERE order_id = '{order_id}'"
        statuses = ("failed", "submitted", "filled", "rejected", "cancelled")
        return (
            tuple(f.error_code for f in failed if f.order_id == order_id),
            order_id in held,
            count(desk.path, f"order_tracker {mine}") > 0,
            tuple(
                s
                for s in statuses
                if count(desk.path, f"trades {mine} AND status='{s}'")
            ),
            sum(order_id in n.message for n in desk.seen[NotificationEvent]),
        )

    return Seen(
        sent=len(desk.exchange.placed) - before,
        unknown=sum(f.error_code == "order_outcome_unknown" for f in failed),
        flying=len(flying),
        ends=tuple(end(o) for o in flying),
    )


__all__ = ["ANSWERS", "BOT", "CELLS", "SETTLES", "STATES", "Seen", "run_cell"]
