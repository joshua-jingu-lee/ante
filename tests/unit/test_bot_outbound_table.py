"""봇에서 나가는 것의 표: 봇의 때마다 다섯 종류가 나가는가 (#3715).

칸마다 실제 관리자, 실제 이벤트 버스, SQLite DB 위에서 봇을 그 때에 두고 체결의
콜백과 붙잡힌 ``on_data`` 를 풀어 새 주문, 후속 주문, 콜백의 취소와 정정,
``on_stop`` 의 취소와 정정이 나가는가를 본다. 기대는 아래 ``TABLE`` 에서 읽는다.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from ante.bot.exceptions import BotStateConflict
from ante.bot.lifecycle import (
    STEP_DEADLINE_SECONDS,
    DeleteStep,
    Desired,
    Intent,
    IntentReason,
    Shutdown,
    Stage,
    StopStep,
)
from ante.bot.outbound import OUTBOUND, PRIORITY, Answer, Kind, Phase, admit
from ante.bot.run import BotRun
from ante.core import Database
from ante.eventbus.events import (
    AccountActivatedEvent,
    AccountSuspendedEvent,
    BotStepCompletedEvent,
    ExternalSignalEvent,
    OrderCancelEvent,
    OrderModifyEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
)
from ante.strategy import Signal, Strategy, StrategyMeta
from tests.unit._async_test_utils import hooks_done, until
from tests.unit._bot_supervisor_fakes import hold_drop, wait_closing
from tests.unit.test_bot_manager_supervised import ACCT, BOT, COOLDOWN, Keys, Rig, fill

SENT, NEXT, NONE = "낸다", "다음 스텝", "없음"
KINDS = ("새 주문", "후속 주문", "콜백의 취소", "콜백의 정정", "on_stop의 것")
CANCEL_ID, MODIFY_ID = "c-cb", "m-cb"
ON_STOP_IDS = ("s-c", "s-m")
_ALL_NONE = (NONE, NONE, NONE, NONE, NONE)
_CLOSED = (NONE, SENT, NEXT, NONE, NONE)

TABLE: dict[str, tuple[str, str, str, str, str]] = {
    "running": (SENT, SENT, NEXT, NEXT, NONE),
    "blocked_running": _ALL_NONE,
    "blocked_stopped": (NONE, NONE, NEXT, NONE, NONE),
    "blocked_deleting": _ALL_NONE,
    "blocked_shutdown": _ALL_NONE,
    "end_run_command": (NONE, SENT, NONE, NONE, NONE),
    "end_run_suspension": (NONE, SENT, NONE, NONE, NONE),
    "end_run_shutdown": (NONE, SENT, NONE, NONE, NONE),
    "end_run_deleting": _ALL_NONE,
    "drop_command": _CLOSED,
    "drop_suspension": _CLOSED,
    "drop_exhausted": _CLOSED,
    "drop_wait_stop": _CLOSED,
    "drop_deleting": _ALL_NONE,
    "cancel_command": _CLOSED,
    "cancel_exhausted": _CLOSED,
    "cancel_wait_stop": _CLOSED,
    "cancel_deleting": _ALL_NONE,
    "reclaim_command": _CLOSED,
    "reclaim_suspension": _CLOSED,
    "reclaim_exhausted": _CLOSED,
    "reclaim_wait_stop": _CLOSED,
    "reclaim_deleting": _ALL_NONE,
    "reclaim_shutdown": (NONE, SENT, NONE, NONE, NONE),
    "stopped": _CLOSED,
    "restart_wait": _CLOSED,
    "start_failed": _CLOSED,
    "delete_drop": _ALL_NONE,
    "delete_cancel": _ALL_NONE,
    "delete_detach": _ALL_NONE,
    "delete_save": _ALL_NONE,
    "delete_stalled": _ALL_NONE,
    "deleted": _ALL_NONE,
    "deleted_unsubscribe_failed": _ALL_NONE,
}
"""칸의 이름은 「때」 또는 「때_사유」다. 값은 ``KINDS`` 의 차례로 나가는 것."""

ROWS: dict[str, tuple[str, ...]] = {
    "실행 중": ("running",),
    "정지를 처리하는 중": (
        "blocked_running",
        "blocked_stopped",
        "blocked_deleting",
        "blocked_shutdown",
    ),
    "정지 정리: 실행의 끝냄": (
        "end_run_command",
        "end_run_suspension",
        "end_run_shutdown",
        "end_run_deleting",
    ),
    "정지 정리: 액션 버림": (
        "drop_command",
        "drop_suspension",
        "drop_exhausted",
        "drop_wait_stop",
        "drop_deleting",
    ),
    "정지 정리: 열린 주문 취소": (
        "cancel_command",
        "cancel_exhausted",
        "cancel_wait_stop",
        "cancel_deleting",
    ),
    "정지 정리: 예약 회수": (
        "reclaim_command",
        "reclaim_suspension",
        "reclaim_exhausted",
        "reclaim_wait_stop",
        "reclaim_deleting",
        "reclaim_shutdown",
    ),
    "정지 뒤(쉼)": ("stopped",),
    "재시작 대기": ("restart_wait",),
    "시작에 실패해 쉼": ("start_failed",),
    "삭제 정리: 액션 버림": ("delete_drop",),
    "삭제 정리: 열린 주문 취소": ("delete_cancel",),
    "삭제 정리: 떼어내기": ("delete_detach",),
    "삭제 정리: 저장과 환수": ("delete_save",),
    "삭제가 멈춤": ("delete_stalled",),
    "삭제 뒤": ("deleted", "deleted_unsubscribe_failed"),
}
"""표의 열다섯 행과 그 행을 사유마다 세운 칸들."""


class Script:
    """테스트마다 새로 만드는 전략의 손잡이: 스텝의 큐, 콜백의 관문, 갈림."""

    def __init__(self) -> None:
        self.steps: asyncio.Queue[list[Signal] | BaseException] = asyncio.Queue()
        self.swallow = False
        self.start_fails = False
        self.fill_gate = asyncio.Event()
        self.data_gate = asyncio.Event()
        self.hold = asyncio.Event()
        self.held = asyncio.Event()
        self.fill_entered = asyncio.Event()
        self.data_entered = asyncio.Event()
        self.in_step = asyncio.Event()
        self.hook: Callable[[], None] = lambda: None
        self.tasks: list[asyncio.Future[Any]] = []

    def release_all(self) -> None:
        self.swallow = False
        self.start_fails = False
        self.hook = lambda: None
        for gate in (self.fill_gate, self.data_gate, self.hold):
            gate.set()


SCRIPT = Script()


class Probe(Strategy):
    """스텝은 큐에서, 체결과 외부 시그널의 콜백은 관문을 지나 다섯 종류를 낸다."""

    meta = StrategyMeta(
        name="probe",
        version="1.0.0",
        description="test",
        accepts_external_signals=True,
    )

    def on_start(self) -> None:
        if SCRIPT.start_fails:
            raise RuntimeError("start boom")

    def on_stop(self) -> None:
        self.ctx.cancel_order(ON_STOP_IDS[0], "on_stop의 취소")
        self.ctx.modify_order(ON_STOP_IDS[1], price=1.0, reason="on_stop의 정정")

    async def on_step(self, context: dict[str, Any]) -> list[Signal]:
        SCRIPT.in_step.set()
        while True:
            try:
                item = await SCRIPT.steps.get()
                break
            except asyncio.CancelledError:
                if not SCRIPT.swallow:
                    raise
        if isinstance(item, BaseException):
            raise item
        return item

    async def on_fill(self, fill: dict[str, Any]) -> list[Signal]:
        SCRIPT.fill_entered.set()
        while not SCRIPT.fill_gate.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await SCRIPT.fill_gate.wait()
        SCRIPT.hook()
        self.ctx.cancel_order(CANCEL_ID, "콜백의 취소")
        self.ctx.modify_order(MODIFY_ID, price=1.0, reason="콜백의 정정")
        return [Signal(symbol="005930", side="sell", quantity=1.0, reason="follow")]

    async def on_data(self, data: dict[str, Any]) -> list[Signal]:
        SCRIPT.data_entered.set()
        await SCRIPT.data_gate.wait()
        SCRIPT.hook()
        return [Signal(symbol="005930", side="buy", quantity=1.0, reason="new")]


class HeldKeys(Keys):
    """폐기를 ``SCRIPT.hold`` 로 붙들 수 있는 시그널 키의 가짜."""

    holding = False

    async def revoke(self, bot_id: str) -> bool:
        if self.holding:
            SCRIPT.held.set()
            await SCRIPT.hold.wait()
        return await super().revoke(bot_id)


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    global SCRIPT
    SCRIPT = Script()
    db = Database(str(tmp_path / "outbound.db"))
    await db.connect()
    made = Rig(db, tmp_path)
    try:
        made.keys = HeldKeys()  # type: ignore[attr-defined]
        await made.setup(signal_key_manager=made.keys)  # type: ignore[attr-defined]
        made.bus.subscribe(OrderModifyEvent, made._record)
        yield made
    finally:
        SCRIPT.release_all()
        if made.cancel_gate is not None:
            made.cancel_gate.set()
        for gate in made.gated.gates:
            gate.set()
        try:
            if SCRIPT.tasks:
                await asyncio.wait(SCRIPT.tasks, timeout=5.0)
            for task in SCRIPT.tasks:
                task.cancel()
        finally:
            await made.close()


def _requests(rig: Rig, reason: str) -> list[OrderRequestEvent]:
    return [e for e in rig.of(OrderRequestEvent) if e.reason == reason]


def _cancels(rig: Rig) -> list[str]:
    return [e.order_id for e in rig.of(OrderCancelEvent)]


def _modifies(rig: Rig) -> list[str]:
    return [e.order_id for e in rig.of(OrderModifyEvent)]


def _successes(rig: Rig) -> int:
    return sum(e.result == "success" for e in rig.of(BotStepCompletedEvent))


def _signal(signal_id: str = "sig-1") -> ExternalSignalEvent:
    return ExternalSignalEvent(
        account_id=ACCT,
        bot_id=BOT,
        signal_id=signal_id,
        symbol="005930",
        action="buy",
    )


def _suspension() -> AccountSuspendedEvent:
    return AccountSuspendedEvent(account_id=ACCT, reason="테스트", suspended_by="test")


class Drive:
    """한 칸의 봇을 그 때에 두고 풀고, 나간 것을 적는다."""

    def __init__(self, rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rig = rig
        self.monkeypatch = monkeypatch
        self.at_release: tuple[list[str], list[str]] = ([], [])
        self.closing: asyncio.Future[Any] | None = None
        self.shutting = False

    def spawn(self, call: Awaitable[Any]) -> asyncio.Future[Any]:
        task = asyncio.ensure_future(call)
        SCRIPT.tasks.append(task)
        return task

    async def create(self, **config: Any) -> None:
        await self.rig.create(Probe, **config)

    async def step(self, signals: list[Signal] | None = None) -> None:
        """한 스텝을 성공으로 끝내고 그 이벤트를 기다린다."""
        done = _successes(self.rig)
        SCRIPT.steps.put_nowait(signals or [])
        await until(lambda: _successes(self.rig) > done, seconds=10.0)

    async def arm_fill(self) -> asyncio.Future[Any]:
        task = self.spawn(self.rig.bus.publish(fill()))
        await until(SCRIPT.fill_entered.is_set, seconds=10.0)
        return task

    async def arm_data(self) -> asyncio.Future[Any]:
        task = self.spawn(self.rig.bus.publish(_signal()))
        await until(SCRIPT.data_entered.is_set, seconds=10.0)
        return task

    async def release(self, *armed: asyncio.Future[Any]) -> None:
        """붙잡힌 콜백을 풀고 그 발행이 끝나기를 기다린 뒤 나간 액션을 적는다."""
        SCRIPT.fill_gate.set()
        SCRIPT.data_gate.set()
        await asyncio.wait_for(asyncio.gather(*armed), 5.0)
        await hooks_done(self.rig.manager)
        self.at_release = (_cancels(self.rig), _modifies(self.rig))

    async def fresh_data(self) -> None:
        """그 때에 새로 온 외부 시그널."""
        SCRIPT.data_gate.set()
        await asyncio.wait_for(self.rig.bus.publish(_signal("sig-fresh")), 5.0)

    def hold_drop(self, step: StopStep | DeleteStep) -> None:
        async def held() -> None:
            supervisor = self.rig.manager._supervisors.get(BOT)
            if supervisor is not None and supervisor.state.step is step:
                SCRIPT.held.set()
                await SCRIPT.hold.wait()

        hold_drop(self.rig.manager._executors[BOT], held)

    def hold_reclaim(self) -> None:
        real = self.rig.treasury.reclaim_bot_reservations

        async def held(bot_id: str) -> None:
            SCRIPT.held.set()
            await SCRIPT.hold.wait()
            await real(bot_id)

        self.monkeypatch.setattr(self.rig.treasury, "reclaim_bot_reservations", held)

    async def hold_cancel(self) -> None:
        await self.rig.seed("ord-1")
        self.rig.cancel_gate = asyncio.Event()

    async def wait_held(self, step: StopStep | DeleteStep) -> None:
        if step in (StopStep.CANCEL_ORDERS, DeleteStep.CANCEL_ORDERS):
            await until(lambda: "ord-1" in self.rig.cancel_seen, seconds=10.0)
        else:
            await until(SCRIPT.held.is_set, seconds=10.0)
        await until(self._handled, seconds=10.0)
        assert self.rig.sup().state.step is step

    def _handled(self) -> bool:
        return not self.rig.sup().blocking

    def unhold(self) -> None:
        SCRIPT.hold.set()
        if self.rig.cancel_gate is not None:
            self.rig.cancel_gate.set()

    def stop(self) -> None:
        self.closing = self.spawn(
            asyncio.wait_for(self.rig.manager.stop_bot(BOT), 10.0)
        )

    def delete(self) -> None:
        self.closing = self.spawn(
            asyncio.wait_for(self.rig.manager.delete_bot(BOT), 10.0)
        )

    async def close_by(self, how: str) -> None:
        """실행 중인 봇을 그 사유로 닫기 시작한다(기다리지 않는다)."""
        if how == "command":
            self.stop()
        elif how == "deleting":
            self.delete()
        elif how == "suspension":
            await asyncio.wait_for(self.rig.bus.publish(_suspension()), 5.0)
        elif how == "shutdown":
            self.shutting = True
            self.closing = self.spawn(self.rig.manager.stop_all())
        else:
            raise AssertionError(how)

    async def finish(self) -> None:
        """닫기를 끝까지 받는다."""
        if self.shutting and self.closing is not None:
            await wait_closing(self.closing, self.rig.clock, 10.0)
            return
        if self.closing is not None:
            await asyncio.wait_for(asyncio.shield(self.closing), 10.0)
        await until(self._settled, seconds=10.0)

    def _settled(self) -> bool:
        supervisor = self.rig.manager._supervisors.get(BOT)
        if supervisor is None:
            return True
        busy = (Stage.STOPPING, Stage.DELETING)
        return supervisor.state.stage not in busy and not supervisor.blocking

    async def next_run(self, how: str = "start") -> None:
        """다음 실행의 첫 스텝을 성공으로 끝낸다."""
        if how == "resume_account":
            event = AccountActivatedEvent(account_id=ACCT, activated_by="test")
            await asyncio.wait_for(self.rig.bus.publish(event), 5.0)
            await until(
                lambda: not self.rig.sup().state.account_suspended, seconds=10.0
            )
        if how == "restart":
            self.rig.clock.fire(COOLDOWN)
            await until(
                lambda: self.rig.sup().state.stage is Stage.RUNNING, seconds=10.0
            )
        else:
            await self.rig.start()
        await self.step()

    async def fail_run(self, wait: bool) -> None:
        """지금의 실행을 스텝의 예외로 끝낸다(재시작 대기 또는 한도 소진)."""
        SCRIPT.steps.put_nowait(RuntimeError("boom"))
        if wait:
            await until(lambda: self.rig.clock.live(COOLDOWN) == 1, seconds=10.0)
            assert self.rig.sup().state.stage is Stage.RESTART_WAIT

    def outcomes(self) -> tuple[str, ...]:
        rig = self.rig
        sent_cancels, sent_modifies = self.at_release
        cancels, modifies = _cancels(rig), _modifies(rig)

        def action(order_id: str, sent: list[str], final: list[str]) -> str:
            if order_id in sent:
                return SENT
            return NEXT if order_id in final else NONE

        on_stop = [i for i in (*cancels, *modifies) if i in ON_STOP_IDS]
        return (
            SENT if _requests(rig, "new") else NONE,
            SENT if _requests(rig, "follow") else NONE,
            action(CANCEL_ID, sent_cancels, cancels),
            action(MODIFY_ID, sent_modifies, modifies),
            SENT if on_stop else NONE,
        )


async def _running(d: Drive) -> None:
    await d.create()
    await d.rig.start()
    filled = await d.arm_fill()
    await d.release(filled)
    await d.step([Signal(symbol="005930", side="buy", quantity=1.0, reason="new")])


def _blocking_hook(d: Drive, how: str = "stop") -> Callable[[], None]:
    def put() -> None:
        if how == "shutdown":
            d.rig.sup().put(Shutdown())
            return
        desired = Desired.DELETE if how == "deleting" else Desired.STOP
        d.rig.sup().put(Intent(desired, IntentReason.COMMAND, None))

    return put


async def _blocked(d: Drive, how: str) -> None:
    """요청을 넣은 그 걸음 안에서(감독자가 처리하기 전) 콜백이 넣고 낸다."""
    await d.create()
    await d.rig.start()
    await d.step()
    data, filled = await d.arm_data(), await d.arm_fill()
    if how == "stopped":
        d.stop()
        await d.finish()
    SCRIPT.hook = _blocking_hook(d, how)
    await d.release(data, filled)
    SCRIPT.hook = lambda: None
    await d.finish()
    if how in ("stop", "stopped"):
        await d.next_run()


async def _end_run(d: Drive, how: str) -> None:
    await d.create()
    await d.rig.start()
    SCRIPT.swallow = True
    await until(SCRIPT.in_step.is_set, seconds=10.0)
    filled = await d.arm_fill()
    await d.close_by(how)
    await until(lambda: d.rig.sup().state.step is StopStep.END_RUN, seconds=10.0)
    await until(d._handled, seconds=10.0)
    await d.release(filled)
    SCRIPT.steps.put_nowait(
        [Signal(symbol="005930", side="buy", quantity=1.0, reason="new")]
    )
    SCRIPT.swallow = False
    await d.finish()
    if how in ("command", "suspension"):
        await d.next_run("resume_account" if how == "suspension" else "start")


async def _in_stop_step(d: Drive, step: StopStep, how: str) -> None:
    """정지의 그 단계에서 콜백을 푼다(실행 중의 닫기, 한도 소진, 재시작 대기의 정지)."""
    failing = how in ("exhausted", "wait_stop")
    await d.create(auto_restart=how != "exhausted")
    await d.rig.start()
    armed: list[asyncio.Future[Any]] = []
    if not failing:
        await d.step()
        armed.append(await d.arm_data())
    armed.append(await d.arm_fill())
    if step is StopStep.DROP_ACTIONS:
        d.hold_drop(step)
    elif step is StopStep.CANCEL_ORDERS:
        await d.hold_cancel()
    else:
        d.hold_reclaim()
    if how == "exhausted":
        await d.fail_run(wait=False)
    elif how == "wait_stop":
        await d.fail_run(wait=True)
        d.stop()
    else:
        await d.close_by(how)
    await d.wait_held(step)
    await d.release(*armed)
    if failing:
        await d.fresh_data()
    d.unhold()
    await d.finish()
    if how not in ("deleting", "shutdown"):
        await d.next_run("resume_account" if how == "suspension" else "start")


async def _stopped(d: Drive) -> None:
    await d.create()
    await d.rig.start()
    await d.step()
    data, filled = await d.arm_data(), await d.arm_fill()
    d.stop()
    await d.finish()
    await d.release(data, filled)
    await d.next_run()


async def _restart_wait(d: Drive) -> None:
    await d.create()
    await d.rig.start()
    filled = await d.arm_fill()
    await d.fail_run(wait=True)
    await d.release(filled)
    await d.fresh_data()
    await d.next_run("restart")


async def _start_failed(d: Drive) -> None:
    await d.create(auto_restart=False)
    await d.rig.start()
    await d.step()
    data, filled = await d.arm_data(), await d.arm_fill()
    d.stop()
    await d.finish()
    SCRIPT.start_fails = True
    await asyncio.wait_for(d.rig.manager.start_bot(BOT), 5.0)
    await until(lambda: d.rig.sup().state.stage is Stage.IDLE, seconds=10.0)
    await d.finish()
    await d.release(data, filled)
    SCRIPT.start_fails = False
    await d.next_run()


async def _stopped_and_armed(d: Drive) -> list[asyncio.Future[Any]]:
    await d.create()
    await d.rig.start()
    await d.step()
    armed = [await d.arm_data(), await d.arm_fill()]
    d.stop()
    await d.finish()
    return armed


async def _in_delete_step(d: Drive, step: DeleteStep) -> None:
    armed = await _stopped_and_armed(d)
    if step is DeleteStep.DROP_ACTIONS:
        d.hold_drop(step)
    elif step is DeleteStep.CANCEL_ORDERS:
        await d.hold_cancel()
    elif step is DeleteStep.DETACH:
        d.rig.keys.holding = True  # type: ignore[attr-defined]
    else:
        d.rig.gated.gates.append(SCRIPT.hold)
    d.delete()
    if step is DeleteStep.SAVE:
        await until(lambda: d.rig.gated.saving != [], seconds=10.0)
        assert d.rig.sup().state.step is step
    else:
        await d.wait_held(step)
    await d.release(*armed)
    d.unhold()
    await d.finish()


async def _delete_stalled(d: Drive) -> None:
    armed = await _stopped_and_armed(d)
    d.rig.gated.gates.append(SCRIPT.hold)
    d.delete()
    await until(
        lambda: (
            d.rig.gated.saving != [] and d.rig.clock.live(STEP_DEADLINE_SECONDS) == 1
        ),
        seconds=10.0,
    )
    d.rig.clock.fire(STEP_DEADLINE_SECONDS)
    assert d.closing is not None
    [refused] = await asyncio.wait_for(
        asyncio.gather(d.closing, return_exceptions=True), 10.0
    )
    assert isinstance(refused, BotStateConflict)
    assert d.rig.sup().state.stage is Stage.DELETE_STALLED
    await d.release(*armed)
    d.unhold()
    await until(lambda: BOT not in d.rig.manager._supervisors, seconds=10.0)


async def _deleted(d: Drive) -> None:
    armed = await _stopped_and_armed(d)
    d.delete()
    await d.finish()
    await until(lambda: BOT not in d.rig.manager._supervisors, seconds=10.0)
    await d.release(*armed)


async def _deleted_unsubscribe_failed(d: Drive) -> None:
    def broken(bot: Any) -> None:
        raise RuntimeError("구독 해제의 가짜 결함")

    d.monkeypatch.setattr(d.rig.manager, "_unregister_bot_events", broken)
    await d.create()
    await d.rig.start()
    await d.step()
    d.stop()
    await d.finish()
    d.delete()
    await d.finish()
    await until(lambda: BOT not in d.rig.manager._supervisors, seconds=10.0)
    filled = d.spawn(d.rig.bus.publish(fill()))
    await until(SCRIPT.fill_entered.is_set, seconds=10.0)
    await d.release(filled)
    await d.fresh_data()


CASES: dict[str, Callable[[Drive], Awaitable[None]]] = {
    "running": _running,
    "blocked_running": lambda d: _blocked(d, "stop"),
    "blocked_stopped": lambda d: _blocked(d, "stopped"),
    "blocked_deleting": lambda d: _blocked(d, "deleting"),
    "blocked_shutdown": lambda d: _blocked(d, "shutdown"),
    "stopped": _stopped,
    "restart_wait": _restart_wait,
    "start_failed": _start_failed,
    "delete_drop": lambda d: _in_delete_step(d, DeleteStep.DROP_ACTIONS),
    "delete_cancel": lambda d: _in_delete_step(d, DeleteStep.CANCEL_ORDERS),
    "delete_detach": lambda d: _in_delete_step(d, DeleteStep.DETACH),
    "delete_save": lambda d: _in_delete_step(d, DeleteStep.SAVE),
    "delete_stalled": _delete_stalled,
    "deleted": _deleted,
    "deleted_unsubscribe_failed": _deleted_unsubscribe_failed,
}
for _how in ("command", "suspension", "shutdown", "deleting"):
    CASES[f"end_run_{_how}"] = lambda d, how=_how: _end_run(d, how)
_STEPS = {
    "drop": StopStep.DROP_ACTIONS,
    "cancel": StopStep.CANCEL_ORDERS,
    "reclaim": StopStep.RECLAIM,
}
for _name, _step in _STEPS.items():
    for _how in (
        "command",
        "suspension",
        "exhausted",
        "wait_stop",
        "deleting",
        "shutdown",
    ):
        if f"{_name}_{_how}" in TABLE:
            CASES[f"{_name}_{_how}"] = lambda d, s=_step, how=_how: _in_stop_step(
                d, s, how
            )


def test_table_has_the_fifteen_rows_and_every_cell_has_a_case() -> None:
    assert len(ROWS) == 15
    cells = [cell for row in ROWS.values() for cell in row]
    assert sorted(cells) == sorted(TABLE) == sorted(CASES)
    assert len(ROWS) * len(KINDS) == 75


_STALL = pytest.mark.deadline_fact("step", "저장의 기한을 넘겨 삭제를 멈추는 칸이다")


@pytest.mark.parametrize(
    "cell",
    [pytest.param(c, marks=_STALL) if c == "delete_stalled" else c for c in TABLE],
)
async def test_outbound_cell(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, cell: str
) -> None:
    """그 때에 둔 봇에서 다섯 종류가 나가는가가 표의 칸과 같다."""
    drive = Drive(rig, monkeypatch)
    await CASES[cell](drive)
    assert dict(zip(KINDS, drive.outcomes(), strict=True)) == dict(
        zip(KINDS, TABLE[cell], strict=True)
    )


class Racing(Probe):
    """열린 동안 정정 하나를 넣고, 관문 뒤에 정정 하나를 더 넣는다."""

    async def on_fill(self, fill: dict[str, Any]) -> list[Signal]:
        self.ctx.modify_order("m-open", price=1.0, reason="열린 동안")
        SCRIPT.fill_entered.set()
        await SCRIPT.fill_gate.wait()
        self.ctx.modify_order("m-late", price=1.0, reason="닫힌 뒤")
        return []


async def test_a_callback_open_then_closed_keeps_only_the_action_put_while_open(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """판정은 넣는 그때: 열린 동안 넣은 정정은 다음 실행에서, 닫힌 뒤의 것은 버린다."""
    drive = Drive(rig, monkeypatch)
    await rig.create(Racing)
    await rig.start()
    filled = await drive.arm_fill()
    await drive.fail_run(wait=True)
    await drive.release(filled)
    await drive.next_run("restart")
    assert _modifies(rig) == ["m-open"]


class StartActs(Probe):
    """두 번째 ``on_start`` 와 스텝이 정정을 하나씩 넣는다."""

    starts = 0

    def on_start(self) -> None:
        StartActs.starts += 1
        if StartActs.starts == 2:
            self.ctx.modify_order("m-start", price=1.0, reason="on_start")

    async def on_step(self, context: dict[str, Any]) -> list[Signal]:
        if StartActs.starts == 2:
            self.ctx.modify_order("m-step", price=1.0, reason="on_step")
        return await super().on_step(context)


async def test_actions_put_by_on_start_and_on_step_are_kept(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """콜백의 범위 밖(``on_start``, ``on_step``)이 넣은 정정은 둔다."""
    StartActs.starts = 0
    drive = Drive(rig, monkeypatch)
    await rig.create(StartActs)
    await rig.start()
    drive.stop()
    await drive.finish()
    await drive.next_run()
    assert _modifies(rig) == ["m-start", "m-step"]


class Spawning(Probe):
    """콜백이 띄운 태스크가 관문 뒤에 정정을 넣는다."""

    async def on_fill(self, fill: dict[str, Any]) -> list[Signal]:
        async def later() -> None:
            await SCRIPT.fill_gate.wait()
            self.ctx.modify_order("m-task", price=1.0, reason="띄운 태스크")

        SCRIPT.tasks.append(asyncio.ensure_future(later()))
        SCRIPT.fill_entered.set()
        return []


async def test_an_action_put_by_a_task_the_callback_spawned_is_kept(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """콜백이 띄운 태스크는 범위 밖이라 닫힌 뒤에 넣은 정정도 둔다."""
    drive = Drive(rig, monkeypatch)
    await rig.create(Spawning)
    await rig.start()
    filled = await drive.arm_fill()
    await drive.fail_run(wait=True)
    await drive.release(filled, *SCRIPT.tasks[1:])
    await drive.next_run("restart")
    assert _modifies(rig) == ["m-task"]


async def test_a_follow_up_with_a_pending_stop_during_a_delete_logs_the_stop(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """막힘이 삭제로 감보다 앞선다: 버린 후속 주문의 경고는 정지를 처리하는 중이다."""
    caplog.set_level(logging.WARNING, logger="ante.bot.bot")
    drive = Drive(rig, monkeypatch)
    armed = await _stopped_and_armed(drive)
    drive.hold_drop(DeleteStep.DROP_ACTIONS)
    drive.delete()
    await drive.wait_held(DeleteStep.DROP_ACTIONS)
    SCRIPT.hook = _blocking_hook(drive)
    await drive.release(*armed)
    SCRIPT.hook = lambda: None
    drive.unhold()
    await drive.finish()
    assert _requests(rig, "follow") == []
    dropped = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("후속 주문 요청 버림")
    ]
    assert len(dropped) == 1 and "정지를 처리하는 중" in dropped[0]


async def test_deleting_answers_for_the_bot_object_not_the_name(rig: Rig) -> None:
    """「삭제로 가는가」는 봇 객체로 답한다: 그 이름이 목록에도 등록에도 없어도 참."""
    bot = await rig.create(Probe)
    assert bot.deleting is False
    await asyncio.wait_for(rig.manager.delete_bot(BOT), 5.0)
    await until(lambda: BOT not in rig.manager._supervisors, seconds=10.0)
    assert rig.manager.get_bot(BOT) is None
    assert bot.deleting is True
    assert bot._phase(bot._run) is Phase.DELETING


ANSWERS = {
    Kind.NEW_ORDER: {"열림": "낸다"},
    Kind.FOLLOW_UP: {"열림": "낸다", "닫힘": "낸다"},
    Kind.CANCEL: {"열림": "둔다", "닫힘": "둔다", "막힘": "둔다"},
    Kind.MODIFY: {"열림": "둔다"},
    Kind.ON_STOP: {},
    Kind.DRAWN_CANCEL: {
        "열림": "낸다",
        "닫힘": "낸다",
        "삭제로 감": "낸다",
        "막힘": "낸다",
    },
    Kind.DRAWN_MODIFY: {"열림": "낸다"},
}
"""판정의 표의 보조 대조: 적지 않은 때는 「버린다」."""
_PHASES = {
    "막힘": Phase.BLOCKED,
    "삭제로 감": Phase.DELETING,
    "닫힘": Phase.CLOSED,
    "열림": Phase.OPEN,
}
_ANSWER_NAMES = {Answer.SEND: "낸다", Answer.KEEP: "둔다", Answer.DROP: "버린다"}


def test_the_judgement_table_matches_the_answers_and_the_priority() -> None:
    """판정의 표는 종류와 때의 짝마다 하나이고 때는 막힘, 삭제로 감, 닫힘, 열림 순."""
    found = {
        (kind, name): _ANSWER_NAMES[admit(kind, phase)]
        for kind in Kind
        for name, phase in _PHASES.items()
    }
    wanted = {
        (kind, name): ANSWERS[kind].get(name, "버린다")
        for kind in Kind
        for name in _PHASES
    }
    assert found == wanted
    assert len(OUTBOUND) == len(Kind) * len(Phase)
    assert list(PRIORITY) == list(_PHASES.values())


async def test_dropped_actions_and_follow_up_of_a_deleted_bot_leave_one_warning_each(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """삭제 뒤의 콜백: 버린 취소와 정정은 주문 번호와 함께, 후속 주문은 삭제 중으로."""
    caplog.set_level(logging.WARNING, logger="ante.bot.bot")
    await _deleted(Drive(rig, monkeypatch))
    messages = [r.getMessage() for r in caplog.records if r.name == "ante.bot.bot"]
    assert f"주문 닫힘 — on_fill 대기 액션 2건 버림: {BOT} (c-cb, m-cb)" in messages
    assert f"후속 주문 요청 버림: 봇 {BOT} 시그널 1건 (삭제 중)" in messages


class Paths(Probe):
    """체결의 콜백이 스레드, 루프의 콜백, 띄운 태스크를 거쳐 취소와 정정을 넣는다."""

    path = "thread"

    async def on_fill(self, fill: dict[str, Any]) -> list[Signal]:
        def put() -> None:
            self.ctx.cancel_order(f"c-{Paths.path}", "길")
            self.ctx.modify_order(f"m-{Paths.path}", price=1.0, reason="길")

        if Paths.path == "thread":
            await asyncio.to_thread(put)
        else:
            done = asyncio.Event()
            loop = asyncio.get_running_loop()
            loop.call_soon(lambda: (put(), done.set()))
            await asyncio.wait_for(done.wait(), 5.0)
        return [Signal(symbol="005930", side="sell", quantity=1.0, reason="follow")]


@pytest.mark.parametrize("path", ["thread", "soon"])
async def test_actions_put_off_the_callback_task_raise_nothing_and_are_kept(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """스레드나 루프의 콜백이 넣은 액션은 범위 밖: 예외 없이 쌓이고 후속이 나간다."""
    Paths.path = path
    drive = Drive(rig, monkeypatch)
    await rig.create(Paths)
    await rig.start()
    await asyncio.wait_for(rig.bus.publish(fill()), 5.0)
    await hooks_done(rig.manager)
    assert [e.reason for e in rig.of(OrderRequestEvent)] == ["follow"]
    await drive.step()
    assert _cancels(rig) == [f"c-{path}"]
    assert _modifies(rig) == [f"m-{path}"]


class Updates(Probe):
    """주문 갱신의 콜백이 취소와 정정을 넣는다."""

    async def on_order_update(self, update: dict[str, Any]) -> None:
        tag = str(update["status"])
        self.ctx.cancel_order(f"c-{tag}", "갱신")
        self.ctx.modify_order(f"m-{tag}", price=1.0, reason="갱신")


def _rejected(order_id: str = "o-r") -> OrderRejectedEvent:
    return OrderRejectedEvent(
        account_id=ACCT, order_id=order_id, bot_id=BOT, symbol="005930", side="buy"
    )


async def test_on_order_update_after_the_close_keeps_the_cancel_and_drops_the_modify(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """재시작 대기의 ``on_order_update``: 취소는 다음 실행에서 나가고 정정은 버린다."""
    drive = Drive(rig, monkeypatch)
    await rig.create(Updates)
    await rig.start()
    await drive.fail_run(wait=True)
    await asyncio.wait_for(rig.bus.publish(_rejected()), 5.0)
    await hooks_done(rig.manager)
    await drive.next_run("restart")
    assert _cancels(rig) == ["c-rejected"]
    assert _modifies(rig) == []


async def test_a_callback_called_again_inside_a_follow_up_publish_is_judged_alone(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """후속 주문의 발행 안에서 다시 불린 콜백: 예외 없이 그 범위가 판정한다."""

    class Both(Updates):
        async def on_fill(self, fill: dict[str, Any]) -> list[Signal]:
            return [Signal(symbol="005930", side="sell", quantity=1.0, reason="follow")]

    async def reject(event: OrderRequestEvent) -> None:
        await rig.bus.publish(_rejected("o-inner"))

    rig.bus.subscribe(OrderRequestEvent, reject)
    drive = Drive(rig, monkeypatch)
    await rig.create(Both)
    await rig.start()
    await asyncio.wait_for(rig.bus.publish(fill()), 5.0)
    await hooks_done(rig.manager)
    await drive.step()
    assert _cancels(rig) == ["c-rejected"]
    assert _modifies(rig) == ["m-rejected"]


class Batch(Probe):
    """첫 스텝이 취소, 정정, 취소를 넣고 빈 시그널을 돌려준다."""

    async def on_step(self, context: dict[str, Any]) -> list[Signal]:
        if not SCRIPT.in_step.is_set():
            SCRIPT.in_step.set()
            self.ctx.cancel_order("c-1", "묶음")
            self.ctx.modify_order("m-1", price=1.0, reason="묶음")
            self.ctx.cancel_order("c-2", "묶음")
            return []
        return await super().on_step(context)


def _batch(rig: Rig, kind: type) -> list[str]:
    return [e.order_id for e in rig.of(kind) if e.reason == "묶음"]


@pytest.mark.parametrize("how", ["command", "suspension", "deleting", "shutdown"])
async def test_an_entrance_in_the_middle_of_the_batch_sends_every_drawn_cancel(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """묶음의 도중에 막는 입구가 들어와도 꺼낸 취소는 모두 나가고 정정은 버린다.

    첫 취소의 구독자 안에서 정지, 계좌 정지, 삭제, 종료 가운데 하나가 들어온다.
    감독자의 실행의 취소는 붙잡아 둔다 — 붙잡지 않으면 그 취소가 묶음을 자르는
    자리가 차례에 따라 달라진다. 구독자는 막는 수가 오르자마자 돌아오므로 뒤의
    정정과 취소는 막힘에서 판정된다(감독자가 의도를 처리하기 전). 막는 수가 내려간
    뒤의 때(닫힘, 삭제로 감)는 아래 칸이 본다.
    """
    held: list[BotRun] = []
    monkeypatch.setattr(BotRun, "request_cancel", lambda run: held.append(run))
    drive = Drive(rig, monkeypatch)
    fired: list[bool] = []
    judged: list[Phase] = []

    async def enter(event: OrderCancelEvent) -> None:
        if event.order_id != "c-1" or fired:
            return
        fired.append(True)
        await drive.close_by(how)
        supervisor = rig.sup()
        # 막힘은 감독자가 의도를 처리하기 전의 잠깐이다 — 쉬면 지나치므로 차례만 넘긴다.
        async with asyncio.timeout(10.0):
            while not (
                supervisor.blocking or supervisor.state.stage is not Stage.RUNNING
            ):
                await asyncio.sleep(0)
        judged.append(bot._phase(bot._run))

    rig.bus.subscribe(OrderCancelEvent, enter)
    try:
        bot = await rig.create(Batch)
        await asyncio.wait_for(rig.manager.start_bot(BOT), 5.0)
        await until(lambda: "c-2" in _batch(rig, OrderCancelEvent), seconds=10.0)
        await until(
            lambda: bot._run.task is not None and bot._run.task.done(), seconds=10.0
        )
        assert fired == [True]
        assert judged == [Phase.BLOCKED]
        assert _batch(rig, OrderCancelEvent) == ["c-1", "c-2"]
        assert _batch(rig, OrderModifyEvent) == []
        await drive.finish()
    finally:
        for run in held:
            if run.task is not None and not run.task.done():
                run.task.cancel()


@pytest.mark.parametrize(
    ("how", "phase"),
    [
        ("command", Phase.CLOSED),
        ("suspension", Phase.CLOSED),
        ("deleting", Phase.DELETING),
    ],
)
async def test_a_run_still_alive_after_the_intent_is_handled_sends_the_drawn_cancel(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, how: str, phase: Phase
) -> None:
    """감독자가 의도를 처리한 뒤에도 아직 도는 실행이 꺼낸 취소는 나가고 정정은 버린다.

    실행의 취소를 붙잡아 두어, 실행의 취소를 삼킨 전략처럼 의도가 처리된 뒤에도
    묶음이 이어진다. 첫 취소의 구독자는 막는 수가 내려가 봇의 때가 닫힘(정지와
    계좌 정지) 또는 삭제로 감(삭제)이 될 때까지 기다린다 — 뒤의 정정과 취소는 그
    때에 판정된다. 표의 꺼낸 취소의 그 칸을 버림으로 바꾸면 이 칸이 빨강이다.
    """
    held: list[BotRun] = []
    monkeypatch.setattr(BotRun, "request_cancel", lambda run: held.append(run))
    drive = Drive(rig, monkeypatch)
    seen: list[Phase] = []

    async def enter(event: OrderCancelEvent) -> None:
        if event.order_id != "c-1" or seen:
            return
        await drive.close_by(how)
        supervisor = rig.sup()
        await until(
            lambda: not supervisor.blocking and bot._phase(bot._run) is phase,
            seconds=10.0,
        )
        seen.append(bot._phase(bot._run))

    rig.bus.subscribe(OrderCancelEvent, enter)
    try:
        bot = await rig.create(Batch)
        await asyncio.wait_for(rig.manager.start_bot(BOT), 5.0)
        await until(lambda: "c-2" in _batch(rig, OrderCancelEvent), seconds=10.0)
        await until(
            lambda: bot._run.task is not None and bot._run.task.done(), seconds=10.0
        )
        assert seen == [phase]
        assert _batch(rig, OrderCancelEvent) == ["c-1", "c-2"]
        assert _batch(rig, OrderModifyEvent) == []
        await drive.finish()
    finally:
        for run in held:
            if run.task is not None and not run.task.done():
                run.task.cancel()
