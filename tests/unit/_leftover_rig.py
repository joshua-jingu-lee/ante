"""멈춘 봇의 남은 주문을 다시 취소하는 회차를 손으로 돌리는 틀 (#3957).

``_stop_limit_rig`` 의 실전의 길 위에서 회차를 하나씩 띄우고 끝까지 기다린다. 회차마다
시계가 60초 간다. ``restored`` 는 재기동의 복원처럼 저장된 바라는 상태의 행으로 봇을
세운다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.bot import BotConfig, BotManager
from ante.bot.leftover_orders import INTERVAL_SECONDS, LeftoverOrders
from ante.bot.providers.live import LiveOrderView, LivePortfolioView
from ante.core import clock
from ante.eventbus.events import OrderCancelEvent
from ante.strategy import StrategyContext
from tests.unit._async_test_utils import hooks_done
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    NO,
    Desk,
    Hands,
    stop_limit,
    within,
)
from tests.unit.test_bot_stop_cancels_orders import FakeDataProvider

PAST = datetime(2026, 1, 6, 1, 0, tzinfo=UTC)
"실제의 지금보다 앞선 때 — SQLite의 ``datetime('now')`` 는 이보다 뒤다."


def leftovers(desk: Desk) -> LeftoverOrders:
    """그 관리자의 다시 취소하는 작업(되풀이는 띄우지 않는다)."""
    manager = desk.manager
    assert manager is not None
    if manager._leftovers is None:
        manager._account_service = desk.accounts
        manager._leftovers = LeftoverOrders(
            manager, desk.tracker, desk.bus, desk.accounts, desk.parked.sleep
        )
    return manager._leftovers


async def launch(desk: Desk) -> list[asyncio.Task[None]]:
    """회차를 띄우기만 한다."""
    made = leftovers(desk)
    await made.launch()
    return [t for t in made._tasks.values() if not t.done()]


async def rounds(desk: Desk, hands: Hands, times: int = 1) -> None:
    """60초마다 한 회차씩 끝까지 돌린다."""
    for _ in range(times):
        hands.clock.advance(INTERVAL_SECONDS)
        for task in await launch(desk):
            await within(task)
        await hooks_done(desk.manager)


def retries(desk: Desk) -> list[OrderCancelEvent]:
    """그 뒤로 이 작업이 낸 취소의 이벤트를 적는다."""
    seen: list[OrderCancelEvent] = []

    def see(event: Any) -> None:
        if event.retry:
            seen.append(event)

    desk.bus.subscribe(OrderCancelEvent, see, priority=1000)
    return seen


async def restored(hands: Hands) -> Desk:
    """서버를 끄고 다시 띄운다. 봇은 저장된 행으로 선다."""
    if hands.opened and hands.opened[-1].db._writer is not None:
        await hands.opened[-1].shut()
    desk = Desk(hands.path, hands.exchange, hands.broker)
    await desk.open(fund=False)
    hands.opened.append(desk)
    desk.manager = manager = BotManager(
        desk.bus,
        desk.db,
        treasury_manager=desk.treasuries,
        order_tracker=desk.tracker,
        context_factory=SimpleNamespace(  # type: ignore[arg-type]
            _virtual_executor=desk.virtual
        ),
        sleep=desk.parked.sleep,
    )
    manager.set_pending_submits(desk.gateway.pending_submits)
    desk.gateway._bot_gate = manager
    await manager.initialize()
    return desk


async def relisted(hands: Hands) -> Desk:
    """``restored`` 에 봇까지 저장된 행으로 올린다."""
    return await listed(await restored(hands))


async def listed(desk: Desk) -> Desk:
    """저장된 행으로 봇을 올리고 그 감독자가 가라앉기를 기다린다."""
    manager = desk.manager
    assert manager is not None
    row = await manager._desired.load(BOT)
    desk.bot = manager._register_new_bot(
        BotConfig(bot_id=BOT, strategy_id="s1", account_id=ACCOUNT, auto_restart=False),
        desk.script.strategy(),
        StrategyContext(
            bot_id=BOT,
            data_provider=FakeDataProvider(),
            portfolio=LivePortfolioView(desk.treasury, desk.positions, ACCOUNT),
            order_view=LiveOrderView(desk.tracker, ACCOUNT),
        ),
        desk.account,
        row,
        await manager._saved_mark(BOT, ACCOUNT, row),
    )
    desk._pace()
    await within(manager._supervisors[BOT].join())
    desk.forget()
    return desk


async def refused_stop(desk: Desk, hands: Hands, *signals: Any) -> list[str]:
    """주문을 걸고, 취소가 거부되는 정지를 한다. 뒤의 취소는 받는다."""
    asked = await desk.give(*(signals or (stop_limit("sell"),)))
    hands.clock.advance(1.5)
    broker = desk.exchange
    answer = broker._cancel
    broker._cancel = lambda _: NO  # type: ignore[method-assign]
    try:
        await desk.stop()
    finally:
        broker._cancel = answer  # type: ignore[method-assign]
    return asked


@pytest.fixture
async def past(tmp_path: Path) -> AsyncIterator[Hands]:
    """시계가 실제의 지금보다 앞선 한 벌."""
    made = Hands(tmp_path / "ledger.db", PAST)
    with clock.use_clock(made.clock):
        try:
            yield made
        finally:
            for desk in reversed(made.opened):
                if desk.db._writer is not None:
                    await desk.shut()
