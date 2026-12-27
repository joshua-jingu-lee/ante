"""「삭제로 가는가」의 답을 봇의 때마다 센다 (#3748).

묻는 자리는 셋이고 답은 하나다: 봇 자신(나가는 것의 표의 「삭제로 감」), 관리자의
``is_bot_deleting`` (자금 관리의 거부), 재발급의 앞의 ``_require_registered``. 봇의 답은
목록과 감독자의 등록에서 빠진 뒤에도 남는다. 이름으로 묻는 ``is_bot_deleting`` 은
목록에 없는 봇에 거짓이다. 기동이 잇는 삭제의 칸은 ``test_bot_boot_reconcile`` 에 있다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from ante.bot import Bot
from ante.bot.exceptions import BotNotFoundError, BotStateConflict
from ante.bot.lifecycle import (
    STEP_DEADLINE_SECONDS,
    Desired,
    Intent,
    Stage,
    StepEnded,
    StopStep,
)
from ante.bot.outbound import Phase
from ante.core import Database
from ante.eventbus.events import AccountSuspendedEvent
from tests.unit._async_test_utils import until
from tests.unit._bot_supervisor_fakes import wait_closing
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    COOLDOWN,
    RUN_TIMEOUT,
    Calls,
    FailOnce,
    Idle,
    Raiser,
    Rig,
    Swallow,
)

ORDER = "ord-1"


class AskRig(Rig):
    """띄운 명령과 붙든 관문을 쥐고 정리에서 놓는 틀."""

    def __init__(self, db: Database, tmp_path: Path) -> None:
        super().__init__(db, tmp_path)
        self.calls: list[asyncio.Future[Any]] = []
        self.held: list[asyncio.Event] = []

    def spawn(self, call: Awaitable[Any]) -> asyncio.Future[Any]:
        task = asyncio.ensure_future(call)
        self.calls.append(task)
        return task

    def hold_save(self) -> asyncio.Event:
        gate = asyncio.Event()
        self.held.append(gate)
        self.gated.gates.append(gate)
        return gate

    async def shut(self) -> None:
        for gate in self.held:
            gate.set()
        if self.cancel_gate is not None:
            self.cancel_gate.set()
        for strategy in Swallow.made:
            strategy.release.set()
        try:
            if self.calls:
                await asyncio.wait(self.calls, timeout=5)
            await super().shut()
        finally:
            for task in self.calls:
                task.cancel()
            await asyncio.gather(*self.calls, return_exceptions=True)


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = Calls.stops = Calls.steps = 0
    Swallow.made = []


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[AskRig]:
    db = Database(str(tmp_path / "deleting.db"))
    await db.connect()
    made = AskRig(db, tmp_path)
    try:
        await made.setup()
        yield made
    finally:
        await made.close()


async def _running(rig: AskRig) -> Bot:
    bot = await rig.create()
    await rig.start()
    return bot


async def _ending_the_run(rig: AskRig, command: str) -> Bot:
    """취소를 삼키는 실행의 끝냄에서 멈춘 정지나 삭제."""
    bot = await rig.create(Swallow)
    await rig.start()
    rig.spawn(getattr(rig.manager, command)(BOT))
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    assert rig.sup().state.step is StopStep.END_RUN
    return bot


async def _stopped(rig: AskRig) -> Bot:
    bot = await _running(rig)
    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    return bot


async def _restart_wait(rig: AskRig) -> Bot:
    bot = await rig.create(FailOnce)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    assert rig.sup().state.stage is Stage.RESTART_WAIT
    return bot


async def _suspended(rig: AskRig) -> Bot:
    bot = await _running(rig)
    event = AccountSuspendedEvent(account_id=ACCT, reason="t", suspended_by="t")
    await asyncio.wait_for(rig.bus.publish(event), 5)
    await until(lambda: rig.sup().state.stage is Stage.IDLE)
    return bot


def _break(rig: AskRig, bot: Bot, when: Callable[[Any], bool]) -> None:
    raiser = Raiser(bot)
    raiser.raise_on = when
    rig.sup()._transition = raiser


async def _closed(rig: AskRig) -> Bot:
    """정지의 의도에서 감독자가 결함으로 닫힌 봇."""
    bot = await _running(rig)
    _break(rig, bot, lambda e: isinstance(e, Intent) and e.desired is Desired.STOP)
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert rig.sup()._closed
    return bot


async def _closed_in_a_delete(rig: AskRig) -> Bot:
    """삭제의 첫 단계의 끝에서 감독자가 결함으로 닫힌 봇."""
    bot = await rig.create()
    _break(rig, bot, lambda e: isinstance(e, StepEnded))
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    assert rig.sup()._closed
    return bot


async def _before_the_detach(rig: AskRig) -> Bot:
    bot = await rig.create()
    await rig.seed(ORDER)
    rig.cancel_gate = asyncio.Event()
    rig.spawn(rig.manager.delete_bot(BOT))
    await until(lambda: rig.cancel_seen == [ORDER])
    return bot


async def _cut_by_the_shutdown(rig: AskRig) -> Bot:
    bot = await _before_the_detach(rig)
    await wait_closing(rig.spawn(rig.manager.stop_all()), rig.clock)
    assert rig.sup().state.stage is Stage.DELETING
    return bot


async def _before_the_save(rig: AskRig) -> Bot:
    bot = await rig.create()
    rig.hold_save()
    rig.spawn(rig.manager.delete_bot(BOT))
    await until(
        lambda: rig.gated.saving != [] and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
    )
    return bot


async def _stalled(rig: AskRig) -> Bot:
    bot = await _before_the_save(rig)
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(rig.calls[-1], 5)
    assert rig.sup().state.stage is Stage.DELETE_STALLED
    return bot


async def _again(rig: AskRig) -> Bot:
    """멈춘 뒤의 다시 삭제가 새 저장에서 멈춰 있다."""
    bot = await _stalled(rig)
    rig.hold_save()
    rig.spawn(rig.manager.delete_bot(BOT))
    await until(lambda: len(rig.gated.saving) == 2)
    assert rig.sup().state.stage is Stage.DELETING
    return bot


async def _gone(rig: AskRig) -> None:
    await until(lambda: BOT not in rig.manager._supervisors)
    assert rig.manager.get_bot(BOT) is None


async def _saved_late(rig: AskRig) -> Bot:
    """멈춘 뒤 옛 저장이 늦게 성공해 삭제가 끝났다."""
    bot = await _stalled(rig)
    rig.held[0].set()
    await _gone(rig)
    return bot


async def _deleted(rig: AskRig) -> Bot:
    bot = await _running(rig)
    await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    await _gone(rig)
    return bot


ALIVE: dict[str, Callable[[AskRig], Awaitable[Bot]]] = {
    "created": lambda rig: rig.create(),
    "running": _running,
    "stopping": lambda rig: _ending_the_run(rig, "stop_bot"),
    "stopped": _stopped,
    "restart_wait": _restart_wait,
    "suspended": _suspended,
    "closed": _closed,
}
DELETING: dict[str, Callable[[AskRig], Awaitable[Bot]]] = {
    "ending_the_run": lambda rig: _ending_the_run(rig, "delete_bot"),
    "before_the_detach": _before_the_detach,
    "before_the_save": _before_the_save,
    "stalled": _stalled,
    "again": _again,
    "closed_in_a_delete": _closed_in_a_delete,
    "cut_by_the_shutdown": _cut_by_the_shutdown,
}
GONE: dict[str, Callable[[AskRig], Awaitable[Bot]]] = {
    "saved_late": _saved_late,
    "deleted": _deleted,
}
CELLS = {**ALIVE, **DELETING, **GONE}
_STALL = pytest.mark.deadline_fact("step", "저장의 기한을 넘겨 삭제를 멈추는 칸이다")
_CUT = pytest.mark.deadline_fact("step", "삭제의 단계를 종료가 버리는 칸이다")
_MARKS = {
    "stalled": _STALL,
    "again": _STALL,
    "saved_late": _STALL,
    "cut_by_the_shutdown": _CUT,
}


@pytest.mark.parametrize(
    "cell",
    [pytest.param(c, marks=_MARKS[c]) if c in _MARKS else c for c in CELLS],
)
async def test_every_asker_gets_the_same_answer(rig: AskRig, cell: str) -> None:
    bot = await CELLS[cell](rig)
    going = cell not in ALIVE
    assert bot.deleting is going
    assert rig.manager.is_bot_deleting(BOT) is (cell in DELETING)
    assert (rig.manager.get_bot(BOT) is bot) is (cell not in GONE)
    blocked = rig.manager._blocking(BOT)
    assert (bot._phase(bot._run) is Phase.DELETING) is (going and not blocked)
    if going:
        with pytest.raises(BotNotFoundError):
            rig.manager._require_registered(bot)
    else:
        rig.manager._require_registered(bot)


async def test_the_bot_leaves_the_list_already_deleting(
    rig: AskRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """목록에서 빠지는 그때(감독자는 아직 등록에 있다)의 앞과 뒤의 답이 참이다."""
    bot = await rig.create()
    forget = rig.manager._forget
    seen: list[tuple[bool, bool, bool]] = []

    def look() -> None:
        listed = rig.manager.get_bot(BOT) is bot
        seen.append((listed, BOT in rig.manager._supervisors, bot.deleting))

    def watched(gone: Bot) -> None:
        look()
        forget(gone)
        look()

    monkeypatch.setattr(rig.manager, "_forget", watched)
    await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    assert seen == [(True, True, True), (False, True, True)]


async def test_a_deleted_bot_does_not_answer_for_the_others(rig: AskRig) -> None:
    gone = await _deleted(rig)
    other = await rig.create(Idle, "bot-b")
    assert gone.deleting and not other.deleting
    assert not rig.manager.is_bot_deleting("bot-b")
    assert not rig.manager.is_bot_deleting("missing")


async def test_a_bot_without_a_supervisor_is_not_deleting(rig: AskRig) -> None:
    """관리자 없이 만든 봇은 물을 감독자가 없어 거짓이다."""
    made = await rig.create()
    alone = Bot(config=made.config, strategy_cls=Idle, ctx=made._ctx, eventbus=rig.bus)
    assert alone.deleting is False
