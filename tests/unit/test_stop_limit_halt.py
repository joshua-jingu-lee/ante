"""정지의 길 다섯에서 새 주문의 길, 취소, 회수의 순서를 잠근다 (#3867).

실제 버스, 추적기, 게이트웨이의 취소, 자금, 봇 관리자 위에서 본다. 증권사만 가짜다.
추적기의 열린 주문의 유형은 지정가와 스톱지정가 둘을 모두 돈다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.account.models import AccountStatus
from ante.account.service import AccountService
from ante.bot import BotStatus
from ante.bot.lifecycle import STEP_DEADLINE_SECONDS, Stage
from ante.broker.fill_scheduler import business_date_kst
from ante.core import Database, clock
from ante.eventbus.events import AccountSuspendedEvent, OrderCancelEvent
from ante.treasury import Treasury
from tests.unit._async_test_utils import until
from tests.unit.test_account_suspend_all_blocks_first import _make_account
from tests.unit.test_bot_stop_cancels_orders import (
    ACCT,
    ACCT2,
    BOT,
    OTHER,
    Failing,
    Idle,
    Rig,
    _drain_cleanups,
    _shut,
    _sup,
)

HALTS = ("stop", "exhausted", "delete", "account", "kill")
KINDS = ("limit", "stop_limit")
ORDERS = ("ord-1", "ord-2", "ord-3")
CLOSED = "ord-closed"
AMOUNT = 100_000.0


class Broker:
    """주문마다 취소의 답을 고르고, 붙들 수 있는 증권사."""

    def __init__(self, trace: list[str]) -> None:
        self.trace = trace
        self.answers: dict[str, Any] = {}
        self.gate = asyncio.Event()
        self.gate.set()
        self.held: str | None = None

    async def cancel_order(self, broker_order_id: str, **_: Any) -> bool:
        order_id = broker_order_id.removeprefix("bk-")
        self.trace.append(f"cancel {order_id}")
        if order_id == self.held:
            await self.gate.wait()
        await asyncio.sleep(0)
        answer = self.answers.get(order_id, True)
        if isinstance(answer, Exception):
            raise answer
        return bool(answer)

    def attempts(self) -> list[str]:
        return [t.removeprefix("cancel ") for t in self.trace if t.startswith("cancel")]


class World:
    """정지할 봇 하나와 열린 주문들, 그리고 일어난 일의 차례."""

    def __init__(self, rig: Rig, kind: str) -> None:
        self.rig, self.kind = rig, kind
        self.trace: list[str] = []
        self.closed_at_lookup: list[bool] = []
        self.after_reclaim: list[dict[str, float]] = []
        self.broker = Broker(self.trace)
        rig.broker = self.broker  # type: ignore[assignment]

    async def setup(self) -> None:
        rig = self.rig
        await rig.setup()
        self.treasury = Treasury(
            db=rig.db,
            eventbus=rig.bus,
            account_id=ACCT,
            buy_commission_rate=0.0,
            sell_commission_rate=0.0,
            order_tracker=rig.tracker,
        )
        await self.treasury.initialize()
        await self.treasury.set_account_balance(1_000_000.0)
        await self.treasury.allocate(BOT, 1_000_000.0)
        rig.manager._treasury_manager = SimpleNamespace(  # type: ignore[assignment]
            get=lambda account_id: {ACCT: self.treasury}[account_id],
            list_all=lambda: [self.treasury],
        )
        self._watch()

    def _watch(self) -> None:
        lookup = self.rig.tracker.get_open_orders
        reclaim = self.treasury.reclaim_bot_reservations

        async def get_open_orders(account_id: str) -> Any:
            if account_id == ACCT:
                run = self.bot._run
                ended = run.task is None or run.task.done()
                self.closed_at_lookup.append(run.orders_closed and ended)
                self.trace.append("lookup")
            return await lookup(account_id)

        async def reclaim_bot_reservations(bot_id: str) -> None:
            self.trace.append("reclaim")
            await reclaim(bot_id)
            self.after_reclaim.append(dict(self.treasury.get_reservations(bot_id)))

        self.rig.tracker.get_open_orders = get_open_orders  # type: ignore[method-assign]
        self.treasury.reclaim_bot_reservations = (  # type: ignore[method-assign]
            reclaim_bot_reservations
        )

    async def ready(self, halt: str) -> None:
        """정지할 봇을 띄우고 열린 매수 셋과, 추적 기록이 없는 예약 하나를 둔다."""
        failing = halt == "exhausted"
        self.bot = await self.rig.make_bot(
            strategy_cls=Failing if failing else Idle,
            auto_restart=failing,
            max_restart_attempts=1,
        )
        await self.rig.manager.start_bot(BOT)
        if failing:
            cooldown = self.bot.config.restart_cooldown_seconds
            await until(
                lambda: (
                    _sup(self.rig).state.stage is Stage.RESTART_WAIT
                    and self.rig.clock.live(cooldown) == 1
                ),
                "재시작 대기",
            )
        for order_id in ORDERS:
            await self.open(order_id)
            assert await self.treasury.reserve_for_order(BOT, order_id, AMOUNT)
        assert await self.treasury.reserve_for_order(BOT, CLOSED, AMOUNT)
        self.trace.clear()
        self.closed_at_lookup.clear()

    async def open(
        self, order_id: str, bot_id: str = BOT, account_id: str = ACCT
    ) -> None:
        await self.rig.tracker.open(
            order_id=order_id,
            account_id=account_id,
            bot_id=bot_id,
            strategy_id="s1",
            broker_order_id=f"bk-{order_id}",
            symbol="005930",
            side="buy",
            order_type=self.kind,
            ordered_qty=10,
            submitted_date=business_date_kst(clock.now(UTC)),
            order_price=10_000.0,
            stop_price=9_900.0 if self.kind == "stop_limit" else None,
        )

    async def halt(self, halt: str) -> None:
        """정지를 요청하고, 그 길의 취소가 끝날 때까지 기다린다."""
        rig = self.rig
        if halt == "stop":
            await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
        elif halt == "delete":
            await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
        elif halt == "exhausted":
            rig.clock.fire(self.bot.config.restart_cooldown_seconds)
            await until(
                lambda: _sup(rig).state.stage is Stage.IDLE,
                "소진의 정리의 끝",
                seen=lambda: _sup(rig).state.stage,
            )
        else:
            if halt == "account":
                event = AccountSuspendedEvent(account_id=ACCT, reason="halt")
                await asyncio.wait_for(rig.bus.publish(event), 5)
            else:
                service = AccountService(rig.db, rig.bus)
                await service.initialize()
                await service.create(_make_account(ACCT))
                await asyncio.wait_for(
                    service.suspend_all(reason="halt", suspended_by="admin"), 5
                )
            await _drain_cleanups(rig)

    async def statuses(self) -> dict[str, str]:
        return {o: await self.rig.status(o) for o in ORDERS}


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "halt.db"))
    await database.connect()
    try:
        yield database
    finally:
        await asyncio.wait_for(database.close(), 5)


@pytest.fixture(params=KINDS)
async def world(
    db: Database, tmp_path: Path, request: pytest.FixtureRequest
) -> AsyncIterator[World]:
    rig = Rig(db, tmp_path)
    made = World(rig, request.param)
    try:
        await made.setup()
        yield made
    finally:
        await _shut(rig)


@pytest.mark.parametrize("halt", HALTS)
async def test_the_cancels_are_read_after_the_order_path_closed(
    world: World, halt: str
) -> None:
    """열린 주문을 읽는 때마다 봇의 관문이 닫혔고 실행이 끝나 있다."""
    await world.ready(halt)
    await world.halt(halt)
    assert world.closed_at_lookup
    assert all(world.closed_at_lookup)


@pytest.mark.parametrize("halt", HALTS)
async def test_every_open_order_is_cancelled_once(world: World, halt: str) -> None:
    await world.ready(halt)
    await world.halt(halt)
    assert sorted(world.broker.attempts()) == list(ORDERS)
    assert await world.statuses() == dict.fromkeys(ORDERS, "cancelled")


@pytest.mark.parametrize("halt", [h for h in HALTS if h != "delete"])
@pytest.mark.parametrize("answer", [False, RuntimeError("down")], ids=["no", "raise"])
async def test_a_failed_cancel_does_not_drop_the_next(
    world: World, halt: str, answer: Any
) -> None:
    """앞의 둘이 실패해도 셋째가 취소되고, 남은 두 주문의 예약만 그대로다."""
    await world.ready(halt)
    first, second, third = ORDERS
    world.broker.answers = {first: answer, second: answer}
    await world.halt(halt)
    assert sorted(world.broker.attempts()) == list(ORDERS)
    assert await world.statuses() == {
        first: "open",
        second: "open",
        third: "cancelled",
    }
    assert world.treasury.get_reservations(BOT) == {first: AMOUNT, second: AMOUNT}


async def test_a_failed_cancel_stops_the_delete_with_its_reservation(
    world: World,
) -> None:
    """삭제는 정지와 삭제의 단계에서 저마다 한 번 시도하고, 예산을 환수하지 않는다."""
    await world.ready("delete")
    world.broker.answers = {"ord-1": False}
    work = asyncio.ensure_future(world.rig.manager.delete_bot(BOT))
    await asyncio.wait({work}, timeout=5)
    assert work.done()
    work.exception()
    assert sorted(world.broker.attempts()) == ["ord-1", *ORDERS]
    assert _sup(world.rig).state.stage is Stage.DELETE_STALLED
    assert world.treasury.get_reservations(BOT) == {"ord-1": AMOUNT}


@pytest.mark.parametrize("halt", ["stop", "exhausted", "delete"])
async def test_the_reclaim_comes_after_the_cancels(world: World, halt: str) -> None:
    await world.ready(halt)
    await world.halt(halt)
    first = world.trace.index("reclaim")
    last = max(i for i, t in enumerate(world.trace) if t.startswith("cancel"))
    assert last < first, world.trace
    assert world.treasury.get_reservations(BOT) == {}


@pytest.mark.parametrize("halt", ["account", "kill"])
async def test_an_account_halt_reclaims_before_the_cancels(
    world: World, halt: str
) -> None:
    """회수가 앞이어도 열린 주문의 예약은 남고, 뒤이은 취소가 그것을 푼다."""
    await world.ready(halt)
    await world.halt(halt)
    assert world.trace == ["reclaim", "lookup", *(f"cancel {o}" for o in ORDERS)]
    assert world.after_reclaim == [dict.fromkeys(ORDERS, AMOUNT)]
    assert world.treasury.get_reservations(BOT) == {}


@pytest.mark.deadline_fact("step", "기한을 넘긴 취소의 단계가 뒤에서 이어진다")
async def test_a_slow_cancel_outlives_the_deadline_and_the_rest_follow(
    world: World,
) -> None:
    """기한을 넘긴 정지는 미완 하나로 답하고, 남은 취소는 뒤에서 모두 나간다."""
    await world.ready("stop")
    world.broker.held = ORDERS[0]
    world.broker.gate.clear()
    stop = asyncio.ensure_future(world.rig.manager.stop_bot(BOT))
    try:
        await until(
            lambda: (
                world.broker.attempts() == [ORDERS[0]]
                and world.rig.clock.live(STEP_DEADLINE_SECONDS) >= 1
            ),
            "첫 취소의 기다림",
        )
        world.rig.clock.fire(STEP_DEADLINE_SECONDS)
        cleanup = await asyncio.wait_for(stop, 5)
        assert cleanup is not None
        assert (cleanup.cancelled, cleanup.incomplete) == (0, 1)
        assert world.treasury.get_reservations(BOT) == dict.fromkeys(ORDERS, AMOUNT)
    finally:
        world.broker.gate.set()
    await until(lambda: not world.rig.manager._executors[BOT].orphans, "남은 취소")
    assert world.broker.attempts() == list(ORDERS)
    assert world.treasury.get_reservations(BOT) == {}
    assert await world.statuses() == dict.fromkeys(ORDERS, "cancelled")


async def test_the_kill_switch_does_not_wait_for_a_cancel(world: World) -> None:
    """앞 계좌의 취소가 답을 기다려도 전체 정지는 모든 계좌를 막고 돌아온다."""
    await world.ready("kill")
    rig = world.rig
    await world.open("ord-9", OTHER, ACCT2)
    service = AccountService(rig.db, rig.bus)
    await service.initialize()
    for account_id in (ACCT, ACCT2):
        await service.create(_make_account(account_id))
    asked: list[str] = []
    rig.bus.subscribe(OrderCancelEvent, lambda e: asked.append(e.order_id))
    world.broker.held = ORDERS[0]
    world.broker.gate.clear()
    try:
        await asyncio.wait_for(
            service.suspend_all(reason="halt", suspended_by="admin"), 5
        )
        for account_id in (ACCT, ACCT2):
            assert (await service.get(account_id)).status is AccountStatus.SUSPENDED
        await until(
            lambda: set(world.broker.attempts()) == {ORDERS[0], "ord-9"},
            "두 계좌의 첫 취소",
            seen=world.broker.attempts,
        )
        assert await rig.status(ORDERS[0]) == "open"
        assert world.bot.status is BotStatus.STOPPED
    finally:
        world.broker.gate.set()
    await _drain_cleanups(rig)
    assert sorted(world.broker.attempts()) == [*ORDERS, "ord-9"]
    assert await world.statuses() == dict.fromkeys(ORDERS, "cancelled")
