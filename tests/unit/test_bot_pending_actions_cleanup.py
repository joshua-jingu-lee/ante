"""정리의 길마다 대기 액션(내지 않은 취소와 정정)이 버려지는가를 잠근다 (#3871).

실제 관리자, 추적기, 버스 위에서 길마다 넷을 본다.

- ``held``: 정지의 요청 앞에 넣은 취소와 정정이 버려진다.
- ``ending``: 실행이 끝나는 동안 콜백과 스텝이 넣은 것까지 버려진다.
- ``order``: 열린 주문의 취소가 나갈 때 대기 액션은 이미 비어 있다.
- ``next``: 다음 실행이 그것을 내지 않는다.

서지 않는 칸에는 까닭을 적는다. 반대의 길(서비스 종료, 재시작 대기로 가는 실패)은 버리지
않는다. 단계의 이름을 쓰지 않는다 — 단계가 바뀌어도 이 파일은 고치지 않는다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.account.service import AccountService
from ante.approval.handlers import _exec_bot_stop_idempotent
from ante.bot import Bot, BotStatus
from ante.bot.lifecycle import Intent, Stage
from ante.core import Database
from ante.eventbus.events import (
    AccountActivatedEvent,
    AccountSuspendedEvent,
    BotStepCompletedEvent,
    BotStopEvent,
    OrderCancelEvent,
    OrderModifyEvent,
)
from tests.unit._async_test_utils import hooks_done, until
from tests.unit.test_account_suspend_all_blocks_first import _make_account
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    CLOSED_TITLE,
    COOLDOWN,
    Idle,
    Raiser,
    Rig,
    fill,
    turn,
)

CLAIMS = ("held", "ending", "order", "next")
HELD = ["held-cancel", "held-modify"]
FILL = "fill-cancel"
ENDING = ["ending-cancel", "ending-modify"]
ORDER = "ord-open"
CLEANUPS = ("bot_stopped", "account_suspended")

NO_RUN = "끝낼 실행이 없다"
RUN_FAILED = "실행의 끝냄이 없다 — 실행은 실패로 이미 끝났다"
GONE = "다음 실행이 없다 — 봇이 삭제된다"
CLOSED = "다음 실행이 없다 — 감독자가 닫힌 채 멈춘다"
CANCELLING = "취소가 이미 나가는 중에 넣은 것이다"

TABLE: dict[str, dict[str, str]] = {
    "command": {},
    "approval": {},
    "telegram": {},
    "telegram_request": {},
    "rule": {},
    "command_wait": {"ending": RUN_FAILED},
    "exhausted": {"ending": RUN_FAILED},
    "account_running": {},
    "account_wait": {"ending": RUN_FAILED},
    "account_idle": {"ending": NO_RUN},
    "account_again": {"ending": NO_RUN},
    "account_stopping": {"ending": NO_RUN, "order": CANCELLING},
    "kill_running": {},
    "kill_idle": {"ending": NO_RUN},
    "delete_running": {"next": GONE},
    "delete_wait": {"ending": RUN_FAILED, "next": GONE},
    "delete_idle": {"ending": NO_RUN, "next": GONE},
    "fail_closed": {"next": CLOSED},
}
"""길마다 서지 않는 단언과 그 까닭. 적지 않은 단언은 선다."""


class Script:
    """테스트마다 새로 만드는 전략의 손잡이."""

    def __init__(self) -> None:
        self.steps = 0
        self.fails = False
        self.queued = asyncio.Event()
        self.ending = asyncio.Event()
        self.leave = asyncio.Event()


SCRIPT = Script()


class Queues(Idle):
    """첫 스텝에 둘을 넣고 멈추거나 실패한다. 취소되면 끝나기 앞에 둘을 더 넣는다."""

    async def on_step(self, context: dict[str, Any]) -> list[Any]:
        SCRIPT.steps += 1
        if SCRIPT.steps > 1:
            return []
        self._put(HELD)
        SCRIPT.queued.set()
        if SCRIPT.fails:
            raise RuntimeError("boom")
        try:
            await asyncio.Event().wait()
        finally:
            SCRIPT.ending.set()
            await SCRIPT.leave.wait()
            self._put(ENDING)
        return []

    def _put(self, ids: list[str]) -> None:
        self.ctx.cancel_order(ids[0], "전략의 취소")
        self.ctx.modify_order(ids[1], quantity=1.0, reason="전략의 정정")

    async def on_fill(self, fill: dict[str, Any]) -> list[Any]:
        self.ctx.cancel_order(FILL, "콜백의 취소")
        return []


class World:
    """정지할 봇 하나와, 정리의 취소가 나갈 때마다 본 대기 액션."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.at_cancel: list[list[str]] = []
        self.bot: Bot
        rig.bus.subscribe(OrderModifyEvent, rig._record)
        rig.bus.subscribe(OrderCancelEvent, self._watch, priority=100)

    async def _watch(self, event: object) -> None:
        if isinstance(event, OrderCancelEvent) and event.reason in CLEANUPS:
            self.at_cancel.append(self.pending())

    def pending(self) -> list[str]:
        return [a.order_id for a in self.bot._ctx._pending_actions]

    def sent(self) -> list[str]:
        """전략의 것으로 나간 취소와 정정."""
        cancels = [e for e in self.rig.of(OrderCancelEvent) if e.reason not in CLEANUPS]
        return [e.order_id for e in (*cancels, *self.rig.of(OrderModifyEvent))]

    async def running(self, *, fails: bool = False, **config: Any) -> None:
        """둘을 넣은 봇: 스텝에 멈춰 있거나, 실패해 멈추거나 재시작을 기다린다."""
        SCRIPT.fails = fails
        self.bot = await self.rig.create(Queues, **config)
        await self.rig.seed(ORDER)
        await asyncio.wait_for(self.rig.manager.start_bot(BOT), 5)
        await until(SCRIPT.queued.is_set, seconds=5)
        if not fails:
            assert self.pending() == HELD

    async def waiting(self) -> None:
        """재시작을 기다리는 봇에 콜백의 취소까지 넣는다."""
        await self.running(fails=True)
        await until(lambda: self.rig.clock.live(COOLDOWN) == 1, seconds=5)
        assert self.rig.sup().state.stage is Stage.RESTART_WAIT
        await self.fill()
        assert self.pending() == [*HELD, FILL]

    async def idle(self) -> None:
        """멈춘 봇에 콜백의 취소를 넣고 열린 주문을 하나 둔다."""
        await self.running()
        SCRIPT.leave.set()
        await asyncio.wait_for(self.rig.manager.stop_bot(BOT), 5)
        assert self.pending() == []
        self.at_cancel.clear()
        await self.rig.seed("ord-again")
        await self.fill()
        assert self.pending() == [FILL]

    async def fill(self) -> None:
        await asyncio.wait_for(self.rig.bus.publish(fill()), 5)
        await hooks_done(self.bot)

    async def end(self) -> None:
        """끝나는 중인 실행에 콜백의 취소를 넣고, 스텝이 둘을 더 넣으며 끝나게 한다."""
        await until(SCRIPT.ending.is_set, seconds=5)
        await until(lambda: self.bot._run is not None and self.bot._run.orders_closed)
        await self.fill()
        SCRIPT.leave.set()

    async def settled(self) -> None:
        """봇이 쉬고 계좌의 정리까지 끝나기를 기다린다."""
        manager = self.rig.manager
        await until(
            lambda: (
                self.rig.sup().state.stage is Stage.IDLE and not self.rig.sup().blocking
            ),
            seconds=5,
        )
        await until(
            lambda: not (manager._settling or manager._suspension_cleanups), seconds=5
        )

    async def next_run(self) -> None:
        """계좌를 열고 다음 실행의 첫 스텝을 성공으로 끝낸다."""
        opened = AccountActivatedEvent(account_id=ACCT, activated_by="test")
        await asyncio.wait_for(self.rig.bus.publish(opened), 5)
        await asyncio.wait_for(self.rig.manager.start_bot(BOT), 5)
        await self.stepped()

    async def stepped(self) -> None:
        await until(
            lambda: any(
                e.result == "success" for e in self.rig.of(BotStepCompletedEvent)
            ),
            seconds=5,
        )


@pytest.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    global SCRIPT
    SCRIPT = Script()
    db = Database(str(tmp_path / "pending.db"))
    await db.connect()
    made = Rig(db, tmp_path)
    try:
        await made.setup()
        yield World(made)
    finally:
        SCRIPT.leave.set()
        await made.close()


async def _kill(world: World) -> None:
    service = AccountService(world.rig.db, world.rig.bus)
    await service.initialize()
    await service.create(_make_account(ACCT))
    await asyncio.wait_for(service.suspend_all(reason="halt", suspended_by="admin"), 5)


async def _suspend(world: World) -> None:
    event = AccountSuspendedEvent(account_id=ACCT, reason="halt", suspended_by="t")
    await asyncio.wait_for(world.rig.bus.publish(event), 5)


def _stop(world: World, how: str) -> Awaitable[Any]:
    manager = world.rig.manager
    if how == "approval":
        deps: Any = SimpleNamespace(bot_manager=manager)
        return _exec_bot_stop_idempotent(deps, {"bot_id": BOT})
    if how == "telegram":
        return manager.stop_bot(BOT, suppress_notification=True)
    if how == "rule":
        event = BotStopEvent(account_id=ACCT, bot_id=BOT, reason="rule")
        return world.rig.bus.publish(event)
    if how == "delete":
        return manager.delete_bot(BOT)
    assert how == "command"
    return manager.stop_bot(BOT)


async def _from_running(world: World, how: str) -> None:
    """실행 중의 정지: 요청하고, 실행이 끝나는 동안 더 넣고, 끝까지 받는다."""
    await world.running()
    closing = asyncio.ensure_future(_stop(world, how))
    try:
        await world.end()
        await asyncio.wait_for(asyncio.shield(closing), 5)
    finally:
        SCRIPT.leave.set()
        await asyncio.wait({closing}, timeout=5)


async def _telegram_request(world: World) -> None:
    await world.running()
    world.rig.manager.request_stop(BOT)
    await world.end()


async def _exhausted(world: World) -> None:
    await world.running(fails=True, auto_restart=False)


async def _from_wait(world: World, how: str) -> None:
    await world.waiting()
    await asyncio.wait_for(_stop(world, how), 5)


async def _halt_running(world: World, halt: Callable[[World], Awaitable[None]]) -> None:
    """계좌의 정지는 실행이 끝나기를 기다리지 않고 그때까지의 것을 곧바로 버린다."""
    await world.running()
    await halt(world)
    await until(lambda: world.pending() == [], seconds=5)
    assert not SCRIPT.leave.is_set()
    await world.end()


async def _halt_wait(world: World) -> None:
    await world.waiting()
    await _suspend(world)


async def _halt_idle(world: World, halt: Callable[[World], Awaitable[None]]) -> None:
    await world.idle()
    await halt(world)


async def _halt_again(world: World) -> None:
    """이미 정지된 계좌에 정지가 다시 온다: 첫 정지 뒤 콜백이 둔 것도 버린다."""
    await world.idle()
    await _suspend(world)
    await world.settled()
    assert world.pending() == [] and world.rig.sup().state.account_suspended
    world.at_cancel.clear()
    await world.rig.seed("ord-third")
    await world.fill()
    assert world.pending() == [FILL]
    await _suspend(world)


async def _in_the_cancels(world: World) -> asyncio.Future[Any]:
    """열린 주문의 취소가 답을 기다리는 동안 콜백이 취소를 넣은 정지."""
    await world.running()
    world.rig.cancel_gate = asyncio.Event()
    stopping = asyncio.ensure_future(world.rig.manager.stop_bot(BOT))
    SCRIPT.leave.set()
    await until(lambda: world.rig.cancel_seen == [ORDER], seconds=5)
    assert world.pending() == []
    await world.fill()
    assert world.pending() == [FILL]
    return stopping


async def _halt_stopping(world: World) -> None:
    stopping = await _in_the_cancels(world)
    gate = world.rig.cancel_gate
    assert gate is not None
    try:
        await _suspend(world)
        await until(lambda: world.pending() == [], seconds=5)
        assert not stopping.done()
    finally:
        gate.set()
        await asyncio.wait({stopping}, timeout=5)


async def _delete_idle(world: World) -> None:
    await world.idle()
    await asyncio.wait_for(_stop(world, "delete"), 5)


async def _fail_closed(world: World) -> None:
    await world.running()
    raiser = Raiser(world.bot)
    raiser.raise_on = lambda event: isinstance(event, Intent)
    world.rig.sup()._transition = raiser
    world.rig.manager.request_stop(BOT)
    await world.end()
    executor = world.rig.manager._executors[BOT]
    await until(
        lambda: world.rig.notes(CLOSED_TITLE) != [] and not executor.orphans, seconds=5
    )


PATHS: dict[str, Callable[[World], Awaitable[None]]] = {
    "command": lambda w: _from_running(w, "command"),
    "approval": lambda w: _from_running(w, "approval"),
    "telegram": lambda w: _from_running(w, "telegram"),
    "telegram_request": _telegram_request,
    "rule": lambda w: _from_running(w, "rule"),
    "command_wait": lambda w: _from_wait(w, "command"),
    "exhausted": _exhausted,
    "account_running": lambda w: _halt_running(w, _suspend),
    "account_wait": _halt_wait,
    "account_idle": lambda w: _halt_idle(w, _suspend),
    "account_again": _halt_again,
    "account_stopping": _halt_stopping,
    "kill_running": lambda w: _halt_running(w, _kill),
    "kill_idle": lambda w: _halt_idle(w, _kill),
    "delete_running": lambda w: _from_running(w, "delete"),
    "delete_wait": lambda w: _from_wait(w, "delete"),
    "delete_idle": _delete_idle,
    "fail_closed": _fail_closed,
}


def test_every_path_has_a_case_and_every_gap_has_a_reason() -> None:
    assert sorted(TABLE) == sorted(PATHS)
    gaps = [(claim, why) for row in TABLE.values() for claim, why in row.items()]
    assert all(claim in CLAIMS and why for claim, why in gaps)
    assert all("held" not in row for row in TABLE.values())


@pytest.mark.parametrize("path", TABLE)
async def test_the_cleanup_drops_the_pending_actions(world: World, path: str) -> None:
    """표의 길 하나: 정리가 끝나면 대기 액션이 비고, 아무것도 나가지 않는다."""
    skipped = TABLE[path]
    await PATHS[path](world)
    if not path.startswith(("delete", "fail")):
        await world.settled()

    assert world.pending() == []
    assert SCRIPT.ending.is_set() or "ending" in skipped
    if "order" not in skipped:
        assert world.at_cancel != []
        assert world.at_cancel == [[]] * len(world.at_cancel)
    if "next" not in skipped:
        await world.next_run()
    assert world.sent() == []


async def test_a_cancel_put_during_the_cancels_goes_out_without_a_halt(
    world: World,
) -> None:
    """대조: 계좌 정지가 이어지지 않으면 취소 중에 넣은 취소는 다음 실행이 낸다."""
    stopping = await _in_the_cancels(world)
    assert world.rig.cancel_gate is not None
    world.rig.cancel_gate.set()
    await asyncio.wait_for(stopping, 5)
    await world.settled()
    assert world.pending() == [FILL]
    await world.next_run()
    assert world.sent() == [FILL]


async def test_a_shutdown_keeps_the_pending_actions(world: World) -> None:
    """서비스 종료는 버리지도 내지도 않는다."""
    await world.running()
    SCRIPT.leave.set()
    await world.rig.shut()
    assert world.bot.status is BotStatus.STOPPED
    assert world.pending() == [*HELD, *ENDING]
    assert world.at_cancel == [] and world.sent() == []


async def test_a_failure_into_the_restart_wait_keeps_the_pending_actions(
    world: World,
) -> None:
    """재시작을 기다리는 봇의 것은 남고, 다시 시작한 실행이 낸다."""
    await world.waiting()
    await turn()
    assert world.pending() == [*HELD, FILL] and world.sent() == []
    world.rig.clock.fire(COOLDOWN)
    await world.stepped()
    assert sorted(world.sent()) == sorted([*HELD, FILL])
    assert world.at_cancel == []
