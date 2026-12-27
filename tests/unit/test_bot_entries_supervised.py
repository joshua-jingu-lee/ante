"""운영의 입구(IPC, 결재, 텔레그램)가 새 길의 관리자 위에서 내는 답 (#3654).

#3572의 표 「출력 계약이 바뀌는 칸」과 2026-12-17의 결정의 칸마다 하나다. 관리자는
실제 ``BotManager`` (새 길)이고 틀은 ``test_bot_manager_supervised`` 의
``Rig`` 다(실제 EventBus·SQLite·OrderTracker·Treasury, 가짜 시계). IPC는 실제
``IPCServer._dispatch`` 를 거친다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.account.errors import AccountSuspendedError
from ante.approval.handlers import build_executors, build_validators
from ante.bot import BotStatus
from ante.bot.exceptions import BotNotFoundError, BotStateConflict
from ante.bot.lifecycle import (
    STEP_DEADLINE_SECONDS,
    Desired,
    Intent,
    IntentReason,
    Shutdown,
    Stage,
)
from ante.core import Database
from ante.core.registry import ServiceRegistry
from ante.eventbus.events import (
    AccountSuspendedEvent,
    BotErrorEvent,
    BotStartedEvent,
    NotificationEvent,
)
from ante.ipc.registry import CommandRegistry, register_all_handlers
from ante.ipc.server import IPCServer, IPCServerState
from ante.notification.telegram_receiver import TelegramCommandReceiver
from ante.strategy import Strategy
from ante.strategy.registry import StrategyStatus
from ante.trade.order_tracker import OrderTrackerRecord
from tests.unit._async_test_utils import until
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    COOLDOWN,
    RUN_TIMEOUT,
    Calls,
    Failing,
    FailOnce,
    Idle,
    Rig,
    Swallow,
)

ZERO = {
    "cancelled": 0,
    "failed": 0,
    "lookup_failed": False,
    "incomplete": 0,
    "steps_failed": 0,
}
CONFIRM = f"봇을 중지합니다: {BOT}. 확인하려면 /confirm 을 입력해 주세요."
ALREADY = f"ℹ️ *봇 중지*\n\n봇: {BOT} ({BOT})\n상태: 이미 중지됨"


class Raises(Idle):
    """``on_stop`` 이 예외를 낸다."""

    def on_stop(self) -> None:
        Calls.stops += 1
        raise RuntimeError("on_stop boom")


class Next(Idle):
    """배정의 새 전략."""


class StartFails(Idle):
    """``on_start`` 가 예외를 낸다."""

    def on_start(self) -> None:
        super().on_start()
        raise RuntimeError("on_start boom")


class EntryRig(Rig):
    """입구 셋(IPC 서버, 결재의 검증과 실행, 텔레그램 수신기)을 관리자에 잇는다."""

    server: IPCServer
    approval: Any
    telegram: TelegramCommandReceiver

    def wire(self) -> None:
        account = SimpleNamespace(
            broker_type="test", credentials={"app_key": "k", "app_secret": "s"}
        )
        accounts = MagicMock()
        accounts.get = AsyncMock(return_value=account)
        audit = MagicMock()
        audit.log = AsyncMock(return_value=None)
        registry = CommandRegistry()
        register_all_handlers(registry)
        services = ServiceRegistry(
            account=accounts,
            bot_manager=self.manager,
            treasury_manager=self.treasuries,
            dynamic_config=MagicMock(),
            approval=MagicMock(),
            reconciler=MagicMock(),
            eventbus=self.bus,
            audit_logger=audit,
        )
        self.server = IPCServer(str(self.tmp_path / "unused.sock"), services, registry)
        self.server._state = IPCServerState.RUNNING
        self.approval = SimpleNamespace(bot_manager=self.manager)
        self.telegram = TelegramCommandReceiver(
            MagicMock(), allowed_user_ids=[1], bot_manager=self.manager
        )

    async def send(self, command: str, **args: Any) -> dict[str, Any]:
        request = {"id": "r", "command": command, "args": args, "actor": "t"}
        reply: dict[str, Any] = await asyncio.wait_for(
            self.server._dispatch(request), 5
        )
        return reply

    def code(self, reply: dict[str, Any]) -> str | None:
        return reply["error"]["code"] if reply["status"] == "error" else None

    async def resume_check(self) -> list[Any]:
        validate = build_validators(self.approval)["bot_resume"]
        return list(validate({"bot_id": BOT}))

    async def exec(self, approval_type: str, **params: Any) -> None:
        run = build_executors(self.approval)[approval_type]
        await asyncio.wait_for(run(params), 5)


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Calls.steps = 0
    Swallow.made = []


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[EntryRig]:
    db = Database(str(tmp_path / "entries.db"))
    await db.connect()
    made = EntryRig(db, tmp_path)
    try:
        await made.setup()
        made.wire()
        yield made
    finally:
        await made.close()


async def _stopping(rig: EntryRig) -> asyncio.Task[dict[str, Any]]:
    """취소를 삼키는 봇의 정지를 띄우고 실행 끝냄의 기한에 잠들 때까지 기다린다."""
    await rig.create(Swallow)
    await rig.start()
    stopping = asyncio.ensure_future(rig.send("bot.stop", bot_id=BOT))
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    return stopping


async def _restart_wait(rig: EntryRig) -> None:
    await rig.create(FailOnce)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    assert rig.sup().state.stage is Stage.RESTART_WAIT


async def _held_delete(rig: EntryRig) -> tuple[asyncio.Event, asyncio.Task[Any]]:
    """삭제를 저장의 단계에서 붙잡는다."""
    await rig.create()
    gate = asyncio.Event()
    rig.gated.gates.append(gate)
    deleting = asyncio.ensure_future(rig.send("bot.remove", bot_id=BOT))
    await until(
        lambda: rig.gated.saving != [] and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
    )
    return gate, deleting


# ── 시작과 정지의 멱등 ──


async def test_ipc_start_of_a_running_bot_succeeds(rig: EntryRig) -> None:
    bot = await rig.create()
    await rig.start()
    reply = await rig.send("bot.start", bot_id=BOT)
    assert reply["status"] == "ok"
    assert reply["result"]["bot"]["status"] == "running"
    assert bot._run.number == 1 and Calls.starts == 1


@pytest.mark.parametrize("ran", [False, True], ids=["created", "stopped"])
async def test_ipc_stop_of_a_resting_bot_succeeds_with_zero_cleanup(
    rig: EntryRig, ran: bool
) -> None:
    await rig.create()
    if ran:
        await rig.start()
        await rig.send("bot.stop", bot_id=BOT)
    reply = await rig.send("bot.stop", bot_id=BOT)
    assert reply["status"] == "ok"
    assert reply["result"]["cleanup"] == ZERO
    assert reply["result"]["bot"]["status"] == ("stopped" if ran else "created")


async def test_ipc_stop_of_a_running_bot_returns_the_cleanup(rig: EntryRig) -> None:
    await rig.create()
    await rig.start()
    await rig.seed("ord-1")
    reply = await rig.send("bot.stop", bot_id=BOT)
    assert reply["status"] == "ok"
    assert reply["result"]["cleanup"] == {**ZERO, "cancelled": 1}
    assert reply["result"]["bot"]["status"] == "stopped"
    assert reply["result"]["bot"]["stop_reason"] == "command"


async def test_ipc_stop_while_stopping_gets_the_same_reply(rig: EntryRig) -> None:
    first = await _stopping(rig)
    second = asyncio.ensure_future(rig.send("bot.stop", bot_id=BOT))
    await until(lambda: len(rig.sup().state.waiters) == 2)
    rig.clock.fire(RUN_TIMEOUT)
    a, b = await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert a["status"] == b["status"] == "ok"
    assert a["result"]["cleanup"] == b["result"]["cleanup"] == {**ZERO, "incomplete": 1}


async def test_ipc_start_while_stopping_starts_after_the_stop(rig: EntryRig) -> None:
    stopping = await _stopping(rig)
    starting = asyncio.ensure_future(rig.send("bot.start", bot_id=BOT))
    await until(lambda: len(rig.sup().state.waiters) == 2)
    assert not starting.done()
    rig.clock.fire(RUN_TIMEOUT)
    stopped, started = await asyncio.wait_for(asyncio.gather(stopping, starting), 5)
    assert stopped["status"] == started["status"] == "ok"
    assert rig.sup().state.stage is Stage.RUNNING
    assert rig.manager.get_bot(BOT)._run.number == 2  # type: ignore[union-attr]


async def test_ipc_start_in_restart_wait_runs_at_once_without_an_alert(
    rig: EntryRig,
) -> None:
    await _restart_wait(rig)
    reply = await rig.send("bot.start", bot_id=BOT)
    assert reply["status"] == "ok"
    assert rig.sup().state.stage is Stage.RUNNING
    assert rig.manager.get_restart_count(BOT) == 0
    assert len(rig.notes("봇 시작")) == 1
    assert len(rig.of(BotStartedEvent)) == 1


async def test_ipc_start_during_shutdown_is_a_state_conflict(rig: EntryRig) -> None:
    await rig.create()
    rig.sup().put(Shutdown())
    await until(lambda: rig.sup().state.shutting_down)
    reply = await rig.send("bot.start", bot_id=BOT)
    assert rig.code(reply) == "BOT_STATE_CONFLICT"
    assert reply["error"]["message"] == f"서비스가 종료 중입니다: {BOT}"


# ── 전략의 on_start 가 실패하는 시작, 재개, 배정의 재시작은 성공으로 답한다 ──


def _errors(rig: EntryRig) -> list[str]:
    return [n.message for n in rig.notes("봇 에러")]


@pytest.mark.parametrize("auto_restart", [True, False], ids=["on", "off"])
async def test_ipc_start_with_a_failing_on_start_is_ok_then_a_bot_error(
    rig: EntryRig, auto_restart: bool
) -> None:
    await rig.create(StartFails, auto_restart=auto_restart)
    reply = await rig.send("bot.start", bot_id=BOT)
    assert reply["status"] == "ok"
    if auto_restart:
        await until(lambda: rig.clock.live(COOLDOWN) == 1)
        assert rig.sup().state.stage is Stage.RESTART_WAIT
    else:
        await until(lambda: rig.sup().state.stage is Stage.IDLE)
        status = await rig.send("bot.status", bot_id=BOT)
        assert status["result"]["bot"]["status"] == "stopped"
        assert status["result"]["bot"]["stop_reason"] == "restart_exhausted"
    assert _errors(rig) == [f"봇 `{BOT}`\non_start boom"]


async def test_approval_resume_with_a_failing_on_start_succeeds(rig: EntryRig) -> None:
    await rig.create(StartFails, auto_restart=False)
    await rig.exec("bot_resume", bot_id=BOT)
    await until(lambda: rig.sup().state.stage is Stage.IDLE and _errors(rig) != [])
    assert _errors(rig) == [f"봇 `{BOT}`\non_start boom"]


async def test_approval_assign_to_a_failing_on_start_succeeds(
    rig: EntryRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = await rig.create(auto_restart=False)
    await rig.start()

    async def prepare(bot_id: str, **kwargs: Any) -> type[Strategy]:
        return StartFails

    adopted = SimpleNamespace(status=StrategyStatus.ADOPTED)
    rig.approval.strategy_registry = SimpleNamespace(
        get=AsyncMock(return_value=adopted)
    )
    monkeypatch.setattr(rig.manager, "_prepare_strategy", prepare)
    await rig.exec("bot_assign_strategy", bot_id=BOT, strategy_id="s-next")
    await until(lambda: rig.sup().state.stage is Stage.IDLE and _errors(rig) != [])
    assert bot.config.strategy_id == "s-next"
    assert _errors(rig) == [f"봇 `{BOT}`\non_start boom"]


# ── 전략의 on_stop 이 예외를 낼 때(판정 대기 — 권고대로 새 길 그대로) ──


async def test_on_stop_failure_ipc_stop_succeeds_and_logs(
    rig: EntryRig, caplog: pytest.LogCaptureFixture
) -> None:
    bot = await rig.create(Raises)
    await rig.start()
    caplog.set_level(logging.WARNING)
    reply = await rig.send("bot.stop", bot_id=BOT)
    assert reply["status"] == "ok"
    assert reply["result"]["cleanup"] == ZERO
    assert bot.status is BotStatus.STOPPED and Calls.stops == 1
    assert f"on_stop 실패 — 정지는 마친다: {BOT}" in caplog.messages


async def test_on_stop_failure_assign_restarts_with_the_new_strategy(
    rig: EntryRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = await rig.create(Raises)
    await rig.start()

    async def prepare(bot_id: str, **kwargs: Any) -> type[Strategy]:
        return Next

    monkeypatch.setattr(rig.manager, "_prepare_strategy", prepare)
    await asyncio.wait_for(rig.manager.assign_strategy(BOT, "s-next"), 5)
    await until(lambda: rig.sup().state.stage is Stage.RUNNING)
    assert bot.config.strategy_id == "s-next"
    assert isinstance(bot.strategy, Next)
    assert bot._run.number == 2 and Calls.stops == 1


# ── 삭제 ──


async def test_ipc_start_and_stop_while_deleting_are_not_found(rig: EntryRig) -> None:
    gate, deleting = await _held_delete(rig)
    assert rig.code(await rig.send("bot.start", bot_id=BOT)) == "BOT_NOT_FOUND"
    assert rig.code(await rig.send("bot.stop", bot_id=BOT)) == "BOT_NOT_FOUND"
    gate.set()
    assert (await asyncio.wait_for(deleting, 5))["status"] == "ok"


async def test_ipc_remove_while_deleting_gets_the_same_completion(
    rig: EntryRig,
) -> None:
    gate, first = await _held_delete(rig)
    second = asyncio.ensure_future(rig.send("bot.remove", bot_id=BOT))
    await until(lambda: len(rig.sup().state.waiters) == 2)
    gate.set()
    a, b = await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert (
        a["result"]
        == b["result"]
        == {
            "bot_id": BOT,
            "removed": True,
            "cleanup": ZERO,
        }
    )
    assert rig.manager.get_bot(BOT) is None


async def test_ipc_remove_returns_the_cleanup(rig: EntryRig) -> None:
    await rig.create()
    await rig.start()
    await rig.seed("ord-1")
    reply = await rig.send("bot.remove", bot_id=BOT)
    assert reply["status"] == "ok"
    assert reply["result"]["cleanup"] == {**ZERO, "cancelled": 1}


@pytest.mark.deadline_fact(
    "step", "멈춘 삭제의 단계가 기한을 넘겨 버려지는 것을 시험한다"
)
async def test_ipc_start_after_a_stalled_delete_is_not_found(rig: EntryRig) -> None:
    gate, deleting = await _held_delete(rig)
    executor = rig.manager._executors[BOT]
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    stalled = await asyncio.wait_for(deleting, 5)
    assert rig.code(stalled) == "BOT_STATE_CONFLICT"
    assert rig.sup().state.stage is Stage.DELETE_STALLED
    assert rig.code(await rig.send("bot.start", bot_id=BOT)) == "BOT_NOT_FOUND"
    status = await rig.send("bot.status", bot_id=BOT)
    assert status["result"]["bot"]["stop_reason"] is None
    gate.set()
    await until(lambda: executor.orphans == frozenset())
    await until(lambda: BOT not in rig.manager._supervisors, seconds=5)
    assert executor in rig.manager._retired


async def test_ipc_create_of_a_deleted_id_is_refused_and_status_is_not_found(
    rig: EntryRig,
) -> None:
    await rig.create()
    await rig.start()
    assert (await rig.send("bot.remove", bot_id=BOT))["status"] == "ok"
    with pytest.raises(Exception, match=BOT):
        await rig.create()
    assert rig.code(await rig.send("bot.status", bot_id=BOT)) == "BOT_NOT_FOUND"
    assert rig.manager.get_bot(BOT) is None and BOT not in rig.manager._supervisors


# ── 설정 수정 ──


async def _update(rig: EntryRig) -> dict[str, Any]:
    return await rig.send("bot.update", bot_id=BOT, updates={"name": "새 이름"})


async def test_ipc_update_while_running_is_a_state_conflict(rig: EntryRig) -> None:
    await rig.create()
    await rig.start()
    assert rig.code(await _update(rig)) == "BOT_STATE_CONFLICT"


async def test_ipc_update_while_stopping_is_a_state_conflict(rig: EntryRig) -> None:
    stopping = await _stopping(rig)
    assert rig.code(await _update(rig)) == "BOT_STATE_CONFLICT"
    rig.clock.fire(RUN_TIMEOUT)
    await asyncio.wait_for(stopping, 5)


async def test_ipc_update_in_restart_wait_is_a_state_conflict(rig: EntryRig) -> None:
    await _restart_wait(rig)
    assert rig.code(await _update(rig)) == "BOT_STATE_CONFLICT"
    assert rig.manager.get_bot(BOT).config.name != "새 이름"  # type: ignore[union-attr]


@pytest.mark.deadline_fact(
    "step", "멈춘 편집이 기한을 넘겨 실행기에 넘겨지는 것을 시험한다"
)
async def test_ipc_update_past_the_edit_deadline_is_a_state_conflict(
    rig: EntryRig,
) -> None:
    await rig.create()
    gate = asyncio.Event()
    rig.gated.by["INSERT INTO bots"] = [gate]
    try:
        updating = asyncio.ensure_future(_update(rig))
        await until(
            lambda: (
                rig.gated.saving != [] and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
            )
        )
        rig.clock.fire(STEP_DEADLINE_SECONDS)
        reply = await asyncio.wait_for(updating, 5)
    finally:
        gate.set()
    assert rig.code(reply) == "BOT_STATE_CONFLICT"
    assert reply["error"]["message"].startswith("편집이 기한 30초를 넘김")
    await until(lambda: rig.sup()._late_edit is None or rig.sup()._late_edit.done())


@pytest.mark.deadline_fact(
    "step", "기한을 넘겨 실행기에 넘겨진 편집이 삭제 중에 실패하는 것을 시험한다"
)
async def test_late_update_failing_during_a_delete_rolls_back_memory_and_row(
    rig: EntryRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """기한을 넘긴 편집이 삭제 중에 실패하면 메모리와 행이 함께 옛 설정으로 돌아간다.

    편집의 예산 바꾸기를 붙들고 기한을 넘긴 뒤 삭제를 넣어 그 저장의 단계에서
    붙든다. 그 사이 예산 바꾸기가 실패하면 되돌림에 닿는다 — 봇은 목록에 있으나
    삭제 중이고 행은 아직 삭제되지 않았다. 삭제는 그 뒤 끝까지 가고, 끝난 행은 편집
    전의 행에서 상태만 삭제됨이다.
    """
    bot = await rig.create()

    async def row() -> dict[str, Any]:
        found = await rig.db.fetch_one("SELECT * FROM bots WHERE bot_id = ?", (BOT,))
        assert found is not None
        return {k: v for k, v in dict(found).items() if k != "updated_at"}

    original, old_config = await row(), bot.config
    entered, budget_gate = asyncio.Event(), asyncio.Event()

    async def held_budget(bot_id: str, amount: float) -> None:
        entered.set()
        await budget_gate.wait()
        raise RuntimeError("budget down")

    monkeypatch.setattr(rig.treasury, "update_budget", held_budget)
    delete_gate = asyncio.Event()
    deleting: asyncio.Future[Any] | None = None
    try:
        updating = asyncio.ensure_future(
            rig.manager.update_bot(BOT, name="renamed", budget=1.0)
        )
        await until(entered.is_set)
        await until(lambda: rig.clock.live(STEP_DEADLINE_SECONDS) == 1)
        rig.clock.fire(STEP_DEADLINE_SECONDS)
        with pytest.raises(BotStateConflict):
            await asyncio.wait_for(updating, 5)
        assert (await row())["name"] == "renamed"
        rig.gated.gates.append(delete_gate)
        deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        await until(lambda: rig.gated.saving != [])
        assert rig.manager.get_bot(BOT) is bot
        assert rig.manager.is_bot_deleting(BOT)
        budget_gate.set()
        late = rig.sup()._late_edit
        assert late is not None
        [error] = await asyncio.wait_for(
            asyncio.gather(late, return_exceptions=True), 5
        )
        assert str(error) == "budget down"
        assert bot.config is old_config
        assert await row() == original
    finally:
        budget_gate.set()
        delete_gate.set()
    await asyncio.wait_for(deleting, 5)
    assert rig.manager.get_bot(BOT) is None
    assert bot.status is BotStatus.DELETED
    assert await row() == {**original, "status": BotStatus.DELETED.value}


async def test_ipc_update_cancelled_inside_is_a_state_conflict(
    rig: EntryRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await rig.create()

    async def cancelled(config: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(rig.manager, "_save_bot_config", cancelled)
    reply = await _update(rig)
    assert rig.code(reply) == "BOT_STATE_CONFLICT"
    assert reply["error"]["message"].startswith("편집이 중단됨")


# ── 멈춘 사유 ──


async def test_ipc_status_info_and_list_carry_the_stop_reason(rig: EntryRig) -> None:
    await rig.create()
    await rig.start()
    await rig.send("bot.stop", bot_id=BOT)
    status = await rig.send("bot.status", bot_id=BOT)
    info = await rig.send("bot.info", bot_id=BOT)
    listed = await rig.send("bot.list")
    assert status["result"]["bot"]["stop_reason"] == "command"
    assert info["result"]["bot"]["stop_reason"] == "command"
    [row] = listed["result"]["bots"]
    assert list(row) == [
        "bot_id",
        "name",
        "strategy_id",
        "account_id",
        "status",
        "created_at",
        "stop_reason",
    ]
    assert row["stop_reason"] == "command"


async def test_ipc_status_in_restart_wait_has_no_stop_reason(rig: EntryRig) -> None:
    await _restart_wait(rig)
    status = await rig.send("bot.status", bot_id=BOT)
    assert status["result"]["bot"]["status"] == "error"
    assert status["result"]["bot"]["stop_reason"] is None


async def test_ipc_status_after_the_exhaustion_is_restart_exhausted(
    rig: EntryRig,
) -> None:
    await rig.create(Failing)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    for _ in range(2):
        await until(lambda: rig.clock.live(COOLDOWN) == 1)
        rig.clock.fire(COOLDOWN)
    await until(lambda: rig.sup().state.stage is Stage.IDLE)
    status = await rig.send("bot.status", bot_id=BOT)
    assert status["result"]["bot"]["status"] == "stopped"
    assert status["result"]["bot"]["stop_reason"] == "restart_exhausted"


# ── 결재 ──


async def test_approval_stop_of_a_running_bot_keeps_the_approval_reason(
    rig: EntryRig,
) -> None:
    await rig.create()
    await rig.start()
    await rig.exec("bot_stop", bot_id=BOT)
    status = await rig.send("bot.status", bot_id=BOT)
    assert status["result"]["bot"]["stop_reason"] == "approval"


async def test_approval_stop_of_a_stopped_bot_succeeds(rig: EntryRig) -> None:
    await rig.create()
    await rig.exec("bot_stop", bot_id=BOT)
    assert rig.sup().state.stage is Stage.IDLE


async def test_approval_stop_refused_by_a_closed_supervisor_fails(
    rig: EntryRig,
) -> None:
    await rig.create()
    await rig.sup().close("BOT_STATE_CONFLICT")
    with pytest.raises(Exception, match="지금 상태에서 받을 수 없는 요청입니다"):
        await rig.exec("bot_stop", bot_id=BOT)


@pytest.mark.parametrize("ran", [False, True], ids=["created", "running"])
async def test_approval_resume_check_passes_for_a_created_or_running_bot(
    rig: EntryRig, ran: bool
) -> None:
    await rig.create()
    if ran:
        await rig.start()
    [result] = await rig.resume_check()
    assert result.grade == "pass"
    await rig.exec("bot_resume", bot_id=BOT)
    assert rig.sup().state.stage is Stage.RUNNING


async def test_approval_resume_of_a_deleting_bot_passes_the_check_then_fails(
    rig: EntryRig,
) -> None:
    gate, deleting = await _held_delete(rig)
    [result] = await rig.resume_check()
    assert result.grade == "pass"
    with pytest.raises(BotNotFoundError):
        await rig.exec("bot_resume", bot_id=BOT)
    gate.set()
    await asyncio.wait_for(deleting, 5)


async def test_approval_resume_after_an_account_suspension_is_refused(
    rig: EntryRig,
) -> None:
    await rig.create()
    suspended = AccountSuspendedEvent(
        account_id=ACCT, reason="테스트", suspended_by="test"
    )
    await asyncio.wait_for(rig.bus.publish(suspended), 5)
    await until(lambda: rig.sup().state.account_suspended)
    with pytest.raises(AccountSuspendedError):
        await rig.exec("bot_resume", bot_id=BOT)
    assert rig.sup().state.stage is Stage.IDLE
    assert rig.of(BotStartedEvent) == []


# ── 텔레그램 /stop ──


@pytest.mark.parametrize("ran", [False, True], ids=["created", "stopped"])
async def test_telegram_stop_of_a_resting_bot_answers_without_confirm(
    rig: EntryRig, ran: bool
) -> None:
    await rig.create()
    if ran:
        await rig.start()
        await rig.send("bot.stop", bot_id=BOT)
    handled = rig.sup().handled
    state = rig.sup().state
    seen = len(rig.log)
    reply = await rig.telegram._execute("stop", [BOT], 1, None)
    assert reply == ALREADY
    assert rig.telegram._pending_confirm == {}
    await asyncio.wait_for(rig.sup().join(), 5)
    assert rig.sup().handled == handled + 1
    assert rig.sup().state == state
    assert rig.log[seen:] == []


async def test_telegram_stop_during_the_assign_edit_is_not_overridden_by_the_restart(
    rig: EntryRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """배정의 편집 중(봇은 쉰다)에 든 텔레그램의 정지가 다시 시작에 덮이지 않는다.

    실행 중인 봇의 배정은 정지, 편집, 실행의 차례다. 편집의 저장을 붙든 동안 봇은
    쉬는 봇으로 보이고, 그때의 ``/stop`` 은 확인 없이 「이미 중지됨」으로 답한다. 그
    정지가 감독자의 줄에 들지 않으면 편집 뒤의 실행이 봇을 다시 돌린다.
    """
    bot = await rig.create()
    await rig.start()

    async def prepare(bot_id: str, **kwargs: Any) -> type[Strategy]:
        return Next

    monkeypatch.setattr(rig.manager, "_prepare_strategy", prepare)
    gate = asyncio.Event()
    rig.gated.by["INSERT INTO bots"] = [gate]
    assign = asyncio.ensure_future(rig.manager.assign_strategy(BOT, "s-next"))
    try:
        await until(lambda: rig.gated.saving != [])
        assert bot.status is BotStatus.STOPPED
        reply = await rig.telegram._execute("stop", [BOT], 1, None)
        assert reply == ALREADY
        assert rig.telegram._pending_confirm == {}
    finally:
        gate.set()
    started = len(rig.of(BotStartedEvent))
    await asyncio.wait_for(assign, 5)
    await asyncio.wait_for(rig.sup().join(), 5)

    assert bot.config.strategy_id == "s-next"
    assert rig.sup().state.stage is Stage.IDLE
    assert bot.status is BotStatus.STOPPED
    assert bot._run.number == 1
    assert len(rig.of(BotStartedEvent)) == started


async def test_telegram_stop_in_restart_wait_stops_after_confirm(
    rig: EntryRig,
) -> None:
    await _restart_wait(rig)
    await rig.seed("ord-1")
    assert await rig.telegram._execute("stop", [BOT], 1, None) == CONFIRM
    reply = await asyncio.wait_for(rig.telegram._cmd_stop([BOT]), 5)
    assert reply.startswith(
        f"ℹ️ *봇 중지*\n\n봇: {BOT} ({BOT})\n상태: 에러 → 중지됨\n\n"
        "미체결 주문 취소: 1건 (실패 0건)"
    )
    assert rig.sup().state.stage is Stage.IDLE
    assert rig.notes("봇 중지") == []


async def test_telegram_stop_while_stopping_waits_for_the_same_stop(
    rig: EntryRig,
) -> None:
    stopping = await _stopping(rig)
    assert await rig.telegram._execute("stop", [BOT], 1, None) == CONFIRM
    telegram = asyncio.ensure_future(rig.telegram._cmd_stop([BOT]))
    await until(lambda: len(rig.sup().state.waiters) == 2)
    rig.clock.fire(RUN_TIMEOUT)
    reply = await asyncio.wait_for(telegram, 5)
    await asyncio.wait_for(stopping, 5)
    assert reply.startswith(
        f"ℹ️ *봇 중지*\n\n봇: {BOT} ({BOT})\n상태: 중지 중 → 중지됨\n\n"
    )


async def test_telegram_stop_lists_the_skipped_order(rig: EntryRig) -> None:
    await rig.create()
    await rig.start()
    await rig.seed("ord-1")
    executor = rig.manager._executors[BOT]

    async def skipping(
        record: OrderTrackerRecord, wait: bool, stale: Callable[[], bool]
    ) -> str:
        return "skipped"

    executor._ports = dataclasses.replace(executor._ports, cancel_order=skipping)
    reply = await asyncio.wait_for(rig.telegram._cmd_stop([BOT]), 5)
    assert "취소하지 않고 남긴 열린 주문: 1건" in reply
    assert rig.notes("봇 중지") == []


# ── 「봇 시작」을 내는 시작의 실행이 실패해도 「봇 시작」이 「봇 에러」보다 앞선다 ──


class CtorFails(Idle):
    """생성자가 예외를 낸다."""

    def __init__(self, ctx: object) -> None:
        raise RuntimeError("ctor boom")


def _bot_titles(rig: EntryRig) -> list[str]:
    return [n.title for n in rig.of(NotificationEvent) if n.category == "bot"]


def _order(rig: EntryRig) -> list[str]:
    kinds = (BotStartedEvent, BotErrorEvent)
    return [type(e).__name__ for e in rig.log if isinstance(e, kinds)]


@pytest.mark.parametrize("failure", ["on_start", "ctor", "mismatch"])
async def test_ipc_start_of_a_resting_bot_announces_the_start_before_the_error(
    rig: EntryRig, failure: str
) -> None:
    strategy = {"on_start": StartFails, "ctor": CtorFails, "mismatch": Idle}[failure]
    bot = await rig.create(strategy, auto_restart=False)
    if failure == "mismatch":
        bot.config.strategy_id = "s-other"
    reply = await rig.send("bot.start", bot_id=BOT)
    assert reply["status"] == "ok"
    await until(
        lambda: "봇 중지" in _bot_titles(rig) and rig.sup().state.stage is Stage.IDLE
    )
    assert _bot_titles(rig) == ["봇 시작", "봇 에러", "봇 재시작 한도 소진", "봇 중지"]
    assert _order(rig) == ["BotStartedEvent", "BotErrorEvent"]


async def test_ipc_start_in_restart_wait_with_a_failing_on_start_has_no_start_alert(
    rig: EntryRig,
) -> None:
    await rig.create(StartFails)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    assert _bot_titles(rig) == ["봇 시작", "봇 에러"]
    reply = await rig.send("bot.start", bot_id=BOT)
    assert reply["status"] == "ok"
    await until(lambda: len(rig.notes("봇 에러")) == 2)
    assert _bot_titles(rig) == ["봇 시작", "봇 에러", "봇 에러"]
    assert _order(rig) == ["BotStartedEvent", "BotErrorEvent", "BotErrorEvent"]


async def test_failed_start_taken_by_a_queued_stop_announces_the_start_without_an_error(
    rig: EntryRig,
) -> None:
    await rig.create(StartFails, auto_restart=False)
    rig.sup().put(Intent(Desired.RUN, IntentReason.COMMAND, None))
    rig.sup().put(Intent(Desired.STOP, IntentReason.COMMAND, None))
    await until(
        lambda: "봇 중지" in _bot_titles(rig) and rig.sup().state.stage is Stage.IDLE
    )
    assert Calls.starts == 1
    assert _bot_titles(rig) == ["봇 시작", "봇 중지"]
    assert _order(rig) == ["BotStartedEvent"]
