"""바라는 상태의 저장: 저장소, 실행기의 저장, 기다림의 자리와 기한과 차례 (#3718).

실제 감독자와 실제 실행기(``BotEffects``), SQLite DB 위에서 본다. 표는 이 파일의
``DESIRED_TABLE_SQL`` 이 만든다(운영에는 아직 표를 만드는 문장이 없다). 저장을
붙드는 것은 실제 DB 앞의 관문(``HeldDb``)이나 실제 DB의 쓰기 잠금을 쥔 트랜잭션이다.
시간은 가짜 시계뿐이다. 관리자와 규칙 엔진을 거치는 칸은 테스트가 저장소를 관리자의
실행기의 포트에 손으로 넘긴다(운영의 배선은 넘기지 않는다).
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from ante.bot import BotStatus
from ante.bot.desired_store import DesiredStore
from ante.bot.executor import SAVE_DEADLINE_SECONDS
from ante.bot.lifecycle import (
    AccountSuspended,
    Desired,
    Intent,
    IntentReason,
    Policy,
    Reason,
    SaveDesired,
    Stage,
)
from ante.core import Database
from ante.eventbus.events import (
    AccountSuspendedEvent,
    BotRestartExhaustedEvent,
    BotStartedEvent,
    OrderRequestEvent,
    StopOrderExpiredEvent,
)
from ante.rule.base import RuleAction
from ante.rule.engine import RuleEngine
from ante.strategy import Signal
from tests.unit import test_bot_entries_supervised as entries
from tests.unit import test_bot_manager_supervised as managed
from tests.unit.test_bot_executor import (
    ACCT,
    BOT,
    Calls,
    Failing,
    Idle,
    Rig,
    Swallow,
    turn,
)

DESIRED_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS bot_desired (
    bot_id      TEXT PRIMARY KEY,
    desired     TEXT NOT NULL CHECK (desired IN ('run', 'stop', 'delete')),
    reason      TEXT NOT NULL,
    ran         INTEGER NOT NULL DEFAULT 0 CHECK (ran IN (0, 1)),
    updated_at  TEXT NOT NULL
)
"""
"테스트의 틀이 만드는 바라는 상태의 표. 표를 만드는 운영의 문장은 이것과 같아야 한다."

FAILED = "봇 삭제 기록 실패 — 직접 확인 필요"
QUICK = 5.0


class RecordingDb(Database):
    """끝난 바라는 상태의 쓰기의 인자를 끝난 차례대로 적는 실제 DB."""

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.done: list[tuple[Any, ...]] = []

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        await super().execute(sql, params)
        if "bot_desired" in sql:
            self.done.append(params)


class HeldDb:
    """실제 DB 앞에서 바라는 상태의 쓰기를 붙든다(``only`` 가 있으면 그 봇의 것만).

    ``holds`` 의 관문을 들어온 차례대로 하나씩 기다린다. ``entered`` 는 들어온 수다.
    """

    def __init__(self, db: Database, only: str | None = None) -> None:
        self.db = db
        self.only = only
        self.holds: list[asyncio.Event] = []
        self.made: list[asyncio.Event] = []
        self.entered = 0

    def hold(self, times: int = 1) -> None:
        for _ in range(times):
            event = asyncio.Event()
            self.holds.append(event)
            self.made.append(event)

    def release(self) -> None:
        for event in self.made:
            event.set()

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        if self.only is None or params[:1] == (self.only,):
            self.entered += 1
            if self.holds:
                await self.holds.pop(0).wait()
        await self.db.execute(sql, params)

    async def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        return await self.db.fetch_one(sql, params)


class LockHolder:
    """실제 DB의 쓰기 잠금을 트랜잭션으로 쥔다. ``release`` 로 놓는다."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.held = asyncio.Event()
        self.freed = asyncio.Event()
        self.task: asyncio.Task[None] | None = None

    async def take(self) -> None:
        self.task = asyncio.ensure_future(self._hold())
        await asyncio.wait_for(self.held.wait(), QUICK)

    async def _hold(self) -> None:
        async with self.db.transaction():
            self.held.set()
            await self.freed.wait()

    async def release(self) -> None:
        self.freed.set()
        if self.task is not None:
            await asyncio.wait_for(self.task, QUICK)


class StoreRig(Rig):
    """실행기의 틀에 바라는 상태의 저장소를 더한다."""

    held: HeldDb | None = None
    locks: list[LockHolder]

    def with_store(self, db: Any = None) -> DesiredStore:
        store = DesiredStore(db if db is not None else self.db)
        self.executor._ports = dataclasses.replace(self.executor._ports, desired=store)
        return store

    def with_held(self) -> HeldDb:
        self.held = HeldDb(self.db)
        self.with_store(self.held)
        return self.held

    async def row(self) -> tuple[str, str, int] | None:
        found = await self.db.fetch_one(
            "SELECT desired, reason, ran FROM bot_desired WHERE bot_id = ?", (BOT,)
        )
        return (
            None if found is None else (found["desired"], found["reason"], found["ran"])
        )


async def until(condition: Callable[[], object], seconds: float = QUICK) -> None:
    """조건이 참이 될 때까지 차례를 넘긴다. 실제 시간의 상한을 넘으면 실패."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not condition():
        if loop.time() > end:
            raise AssertionError(f"{seconds}초 안에 조건이 서지 않았다")
        await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Swallow.made = []


def _settled(made: StoreRig) -> bool:
    """진행 중의 단계가 없고 정지나 삭제를 떠났고 쥔 쓰기가 모두 끝났다."""
    sup = made.sup
    busy = sup._step is not None or sup.state.stage in (Stage.STOPPING, Stage.DELETING)
    return not busy and all(task.done() for task in made.executor._orphans)


async def _close_rig(made: StoreRig) -> None:
    """붙든 것을 모두 놓고 감독자와 실행기를 닫는다."""
    if made.held is not None:
        made.held.release()
    for holder in made.locks:
        await holder.release()
    for strategy in Swallow.made:
        strategy.release.set()
    if hasattr(made, "sup"):
        await until(lambda: _settled(made))
        await made.sup.close()
        closing = asyncio.ensure_future(made.executor.close(0.0))
        await until(lambda: closing.done() or made.exec_clock.live(0.0) > 0)
        if not closing.done():
            made.exec_clock.fire(0.0)
        await asyncio.wait_for(closing, QUICK)
        await turn()


async def _open_rig(tmp_path: Path, table: bool) -> AsyncIterator[StoreRig]:
    db = RecordingDb(str(tmp_path / "desired.db"))
    await db.connect()
    try:
        made = StoreRig(db, tmp_path)
        made.locks = []
        try:
            await made.setup()
            if table:
                await db.execute_script(DESIRED_TABLE_SQL)
            yield made
        finally:
            await _close_rig(made)
    finally:
        await asyncio.wait_for(db.close(), QUICK)


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[StoreRig]:
    async for made in _open_rig(tmp_path, table=True):
        yield made


@pytest.fixture
async def bare(tmp_path: Path) -> AsyncIterator[StoreRig]:
    """바라는 상태의 표가 없는 DB — 저장이 실패한다."""
    async for made in _open_rig(tmp_path, table=False):
        yield made


async def _insert_bot(rig: StoreRig) -> None:
    await rig.db.execute(
        "INSERT INTO bots (bot_id, name, strategy_id, account_id, config_json)"
        " VALUES (?, '', 's1', ?, '{}')",
        (BOT, ACCT),
    )


async def _ask(rig: StoreRig, desired: Desired, reason: IntentReason) -> Any:
    return await asyncio.wait_for(rig.sup.ask(desired, reason), QUICK)


async def test_store_keeps_the_larger_ran_and_stamps_the_time(rig: StoreRig) -> None:
    store = DesiredStore(rig.db)
    assert await store.load(BOT) is None
    await store.save(BOT, Desired.RUN, Reason.COMMAND, ran=True)
    await store.save(BOT, Desired.STOP, Reason.RULE_ENGINE, ran=False)
    await store.save("bot-new", Desired.DELETE, Reason.APPROVAL, ran=False)
    row = await store.load(BOT)
    assert row is not None
    assert (row.bot_id, row.desired, row.reason, row.ran) == (
        BOT,
        Desired.STOP,
        Reason.RULE_ENGINE,
        True,
    )
    assert row.updated_at
    fresh = await store.load("bot-new")
    assert fresh is not None
    assert (fresh.desired, fresh.reason, fresh.ran) == (
        Desired.DELETE,
        Reason.APPROVAL,
        False,
    )


async def test_first_start_saves_run_with_ran_from_the_state_after(
    rig: StoreRig,
) -> None:
    rig.build()
    rig.with_store()
    await rig.running()
    await until(lambda: len(rig.db.done) == 1)
    assert await rig.row() == ("run", "command", 1)


async def test_stop_saves_stop_with_its_reason(rig: StoreRig) -> None:
    rig.build()
    rig.with_store()
    await rig.running()
    reply = await _ask(rig, Desired.STOP, IntentReason.RULE_ENGINE)
    assert reply is not None and reply.ok
    assert await rig.row() == ("stop", "rule_engine", 1)


async def test_delete_of_a_bot_that_never_ran_saves_delete(rig: StoreRig) -> None:
    rig.build()
    rig.with_store()
    await _insert_bot(rig)
    reply = await _ask(rig, Desired.DELETE, IntentReason.APPROVAL)
    assert reply is not None and reply.ok
    assert await rig.row() == ("delete", "approval", 0)


async def test_without_a_store_nothing_is_written(bare: StoreRig) -> None:
    bare.build()
    await bare.running()
    reply = await _ask(bare, Desired.STOP, IntentReason.COMMAND)
    assert reply is not None and reply.ok
    assert bare.db.done == []
    assert bare.notes(FAILED) == []


async def test_stop_save_failure_is_logged_and_the_stop_goes_on(
    bare: StoreRig, caplog: pytest.LogCaptureFixture
) -> None:
    bare.build()
    bare.with_store()
    await bare.running()
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="ante.bot.executor"):
        reply = await _ask(bare, Desired.STOP, IntentReason.COMMAND)
    assert reply is not None and reply.ok
    assert bare.bot.status is BotStatus.STOPPED
    assert [r.levelno for r in caplog.records if "저장 실패" in r.message] == [
        logging.ERROR
    ]
    assert bare.notes(FAILED) == []


async def test_delete_save_failure_alerts_and_the_delete_goes_on(
    bare: StoreRig,
) -> None:
    bare.build()
    bare.with_store()
    await _insert_bot(bare)
    reply = await _ask(bare, Desired.DELETE, IntentReason.COMMAND)
    assert reply is not None and reply.ok
    assert bare.sup.state.stage is Stage.DELETED
    (note,) = bare.notes(FAILED)
    assert (note.level, note.message, note.category) == (
        "warning",
        f"봇 `{BOT}`",
        "bot",
    )


async def test_executor_swallows_a_failed_save_after_the_alert(bare: StoreRig) -> None:
    """실행기의 저장의 실패는 실행기에서 끝난다 — 감독자를 거치지 않고 부른다."""
    bare.build()
    bare.with_store()
    await bare.executor.apply(SaveDesired(Desired.DELETE, Reason.COMMAND))
    assert len(bare.notes(FAILED)) == 1


async def test_executor_swallows_a_save_past_the_deadline(rig: StoreRig) -> None:
    """실행기의 저장의 기한은 실행기에서 끝난다 — 감독자를 거치지 않고 부른다."""
    rig.build()
    held = rig.with_held()
    held.hold()
    applying = asyncio.ensure_future(
        rig.executor.apply(SaveDesired(Desired.DELETE, Reason.COMMAND))
    )
    await until(lambda: rig.exec_clock.live(SAVE_DEADLINE_SECONDS) == 1)
    rig.exec_clock.fire(SAVE_DEADLINE_SECONDS)
    await asyncio.wait_for(applying, QUICK)
    assert len(rig.notes(FAILED)) == 1


async def test_save_past_the_deadline_moves_on_and_the_write_still_lands(
    rig: StoreRig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.build()
    held = rig.with_held()
    await rig.running()
    held.hold()
    with caplog.at_level(logging.ERROR, logger="ante.bot.executor"):
        asking = asyncio.ensure_future(rig.sup.ask(Desired.STOP, IntentReason.COMMAND))
        await until(lambda: held.entered == 2)
        await until(lambda: rig.exec_clock.live(SAVE_DEADLINE_SECONDS) == 1)
        assert rig.bot.status is BotStatus.STOPPING
        rig.exec_clock.fire(SAVE_DEADLINE_SECONDS)
        reply = await asyncio.wait_for(asking, QUICK)
    assert reply is not None and reply.ok
    assert rig.bot.status is BotStatus.STOPPED
    assert any("기한" in r.message for r in caplog.records)
    assert rig.notes(FAILED) == []
    assert await rig.row() == ("run", "command", 1)
    held.release()
    await until(lambda: len(rig.db.done) == 2)
    assert await rig.row() == ("stop", "command", 1)


async def test_delete_save_past_the_deadline_alerts(rig: StoreRig) -> None:
    rig.build()
    held = rig.with_held()
    await _insert_bot(rig)
    held.hold()
    asking = asyncio.ensure_future(rig.sup.ask(Desired.DELETE, IntentReason.COMMAND))
    await until(lambda: rig.exec_clock.live(SAVE_DEADLINE_SECONDS) == 1)
    assert rig.notes(FAILED) == []
    rig.exec_clock.fire(SAVE_DEADLINE_SECONDS)
    reply = await asyncio.wait_for(asking, QUICK)
    assert reply is not None and reply.ok
    assert len(rig.notes(FAILED)) == 1


async def test_stop_put_closes_the_gate_before_the_held_save(rig: StoreRig) -> None:
    """(가) 정지를 넣은 직후 주문이 막히고, 붙든 저장 동안 관문이 닫혀 있다.

    관문 닫기가 저장보다 앞이다 — 막는 수만으로 막히는 것이 아니다.
    """
    rig.build()
    held = rig.with_held()
    await rig.running()
    run = rig.bot._run
    held.hold()
    rig.sup.put(Intent(Desired.STOP, IntentReason.COMMAND, None))
    signals = [Signal(symbol="005930", side="buy", quantity=1.0)]
    await rig.bot._publish_signals(signals, run=run)
    assert rig.of(OrderRequestEvent) == []
    await until(lambda: held.entered == 2)
    assert run.orders_closed
    assert rig.sup.blocking
    await rig.bot._publish_signals(signals, run=run)
    assert rig.of(OrderRequestEvent) == []
    rig.exec_clock.fire(SAVE_DEADLINE_SECONDS)


async def test_a_write_left_at_the_deadline_lands_before_the_later_write(
    rig: StoreRig,
) -> None:
    """(마) 기한에 버린 쓰기는 끊기지 않고 제 차례에 끝나며 나중의 저장이 마지막이다.

    쓰기의 잠금을 트랜잭션으로 쥔 채 두 저장을 기한에 버리고, 놓은 뒤 끝난 차례를 본다.
    """
    rig.build()
    rig.with_store()
    await rig.running()
    await until(lambda: len(rig.db.done) == 1)
    holder = LockHolder(rig.db)
    rig.locks.append(holder)
    await holder.take()
    stopping = asyncio.ensure_future(rig.sup.ask(Desired.STOP, IntentReason.COMMAND))
    await until(lambda: rig.exec_clock.live(SAVE_DEADLINE_SECONDS) == 1)
    rig.exec_clock.fire(SAVE_DEADLINE_SECONDS)
    await until(lambda: rig.exec_clock.live(SAVE_DEADLINE_SECONDS) == 0)
    starting = asyncio.ensure_future(rig.sup.ask(Desired.RUN, IntentReason.APPROVAL))
    await until(lambda: rig.exec_clock.live(SAVE_DEADLINE_SECONDS) == 1)
    rig.exec_clock.fire(SAVE_DEADLINE_SECONDS)
    assert [p[1] for p in rig.db.done] == ["run"]
    await holder.release()
    await asyncio.wait_for(asyncio.gather(stopping, starting), QUICK)
    await until(lambda: len(rig.db.done) == 3)
    assert [p[1:3] for p in rig.db.done] == [
        ("run", "command"),
        ("stop", "command"),
        ("run", "approval"),
    ]
    assert await rig.row() == ("run", "approval", 1)


class FailOnRelease(Idle):
    """``gate`` 가 설 때까지 스텝을 기다리다가 실패한다."""

    gate = asyncio.Event()

    async def on_step(self, context):
        await FailOnRelease.gate.wait()
        raise RuntimeError("boom")


class SeesStatus(Idle):
    """``on_stop`` 에서 본 봇의 보이는 상태를 적는다."""

    rig: StoreRig | None = None
    seen: list[BotStatus] = []

    def on_stop(self) -> None:
        super().on_stop()
        if SeesStatus.rig is not None:
            SeesStatus.seen.append(SeesStatus.rig.bot.status)


@pytest.mark.parametrize("cause", ["stop", "delete", "account"])
async def test_running_bot_shows_stopping_while_its_save_is_held(
    rig: StoreRig, cause: str
) -> None:
    """실행 중의 봇의 정지와 삭제와 계좌 정지: 붙든 저장 동안 정지 중으로 보인다."""
    rig.build()
    held = rig.with_held()
    await rig.running()
    await until(lambda: held.entered == 1)
    await _insert_bot(rig)
    held.hold()
    events = {
        "stop": Intent(Desired.STOP, IntentReason.COMMAND, None),
        "delete": Intent(Desired.DELETE, IntentReason.COMMAND, None),
        "account": AccountSuspended(),
    }
    rig.sup.put(events[cause])
    await until(lambda: held.entered == 2)
    assert rig.bot.status is BotStatus.STOPPING
    held.release()
    await until(lambda: rig.sup.state.stage in (Stage.IDLE, Stage.DELETED))


async def test_start_runs_and_announces_while_its_save_is_held(rig: StoreRig) -> None:
    """첫 시작: 붙든 저장 동안 전략이 시작하고 실행 중이 보이고 「봇 시작」이 나간다."""
    rig.build()
    held = rig.with_held()
    held.hold()
    asking = rig.intent(Desired.RUN)
    await until(lambda: held.entered == 1)
    await until(
        lambda: (
            Calls.starts == 1
            and rig.bot.status is BotStatus.RUNNING
            and len(rig.of(BotStartedEvent)) == 1
            and len(rig.notes("봇 시작")) == 1
        )
    )
    assert not asking.done()
    held.release()
    reply = await asyncio.wait_for(asking, QUICK)
    assert reply is not None and reply.ok


async def test_stop_from_restart_wait_expires_stops_while_its_save_is_held(
    rig: StoreRig,
) -> None:
    """재시작 대기의 정지: 붙든 저장 동안 정지 중으로 보이고 스탑 주문이 만료된다."""
    rig.build(Failing, Policy(2, True))
    held = rig.with_held()
    reply = await _ask(rig, Desired.RUN, IntentReason.COMMAND)
    assert reply is not None and reply.ok
    await until(lambda: rig.sup.state.stage is Stage.RESTART_WAIT)
    await rig.register_stop()
    held.hold()
    asking = rig.intent(Desired.STOP)
    await until(lambda: held.entered == 2)
    await until(lambda: len(rig.of(StopOrderExpiredEvent)) == 1)
    assert rig.bot.status is BotStatus.STOPPING
    assert not asking.done()
    held.release()
    reply = await asyncio.wait_for(asking, QUICK)
    assert reply is not None and reply.ok


async def test_restart_exhausted_expires_stops_while_its_save_is_held(
    rig: StoreRig,
) -> None:
    """한도 소진: 붙든 저장 동안 정지 중으로 보이고 소진의 발행과 스탑 만료가 나간다."""
    FailOnRelease.gate = asyncio.Event()
    try:
        rig.build(FailOnRelease, Policy(0, True))
        held = rig.with_held()
        await rig.running()
        await until(lambda: held.entered == 1)
        await rig.register_stop()
        held.hold()
        FailOnRelease.gate.set()
        await until(lambda: held.entered == 2)
        await until(
            lambda: (
                len(rig.of(StopOrderExpiredEvent)) == 1
                and len(rig.of(BotRestartExhaustedEvent)) == 1
            )
        )
        assert rig.bot.status is BotStatus.STOPPING
        held.release()
        await until(lambda: rig.sup.state.stage is Stage.IDLE)
    finally:
        FailOnRelease.gate.set()


async def test_idle_delete_runs_its_first_step_while_its_save_is_held(
    rig: StoreRig,
) -> None:
    """쉬는 봇의 삭제: 붙든 저장 동안 첫 단계(스탑 만료)가 돈다."""
    rig.build()
    held = rig.with_held()
    await _insert_bot(rig)
    await rig.register_stop()
    held.hold()
    asking = rig.intent(Desired.DELETE)
    await until(lambda: held.entered == 1)
    await until(lambda: len(rig.of(StopOrderExpiredEvent)) == 1)
    assert not asking.done()
    held.release()
    reply = await asyncio.wait_for(asking, QUICK)
    assert reply is not None and reply.ok


@pytest.mark.parametrize("end", ["release", "deadline"])
async def test_the_reply_comes_after_the_held_save(rig: StoreRig, end: str) -> None:
    """답은 저장 뒤다: 붙든 동안 돌아오지 않고, 풀거나 기한이 지나면 돌아온다."""
    rig.build()
    held = rig.with_held()
    held.hold()
    asking = rig.intent(Desired.RUN)
    await until(
        lambda: held.entered == 1 and rig.exec_clock.live(SAVE_DEADLINE_SECONDS) == 1
    )
    await turn()
    assert not asking.done()
    if end == "release":
        held.release()
    else:
        rig.exec_clock.fire(SAVE_DEADLINE_SECONDS)
    reply = await asyncio.wait_for(asking, QUICK)
    assert reply is not None and reply.ok


async def test_on_stop_sees_stopping_under_a_held_save(rig: StoreRig) -> None:
    """붙든 저장 아래의 정지: 전략이 ``on_stop`` 에서 본 봇은 정지 중이다."""
    SeesStatus.rig = rig
    SeesStatus.seen = []
    try:
        rig.build(SeesStatus)
        held = rig.with_held()
        await rig.running()
        await until(lambda: held.entered == 1)
        held.hold()
        asking = rig.intent(Desired.STOP)
        await until(lambda: held.entered == 2)
        held.release()
        reply = await asyncio.wait_for(asking, QUICK)
        assert reply is not None and reply.ok
        assert SeesStatus.seen == [BotStatus.STOPPING]
    finally:
        SeesStatus.rig = None
        SeesStatus.seen = []


class FakeAccounts:
    """규칙 엔진의 계좌 정지를 받아 적는다."""

    def __init__(self) -> None:
        self.suspended: list[str] = []

    async def suspend(self, account_id: str, **_: Any) -> None:
        self.suspended.append(account_id)


def _wire_store_until_pr2(manager: Any, store: DesiredStore) -> None:
    """관리자의 ``_ports`` 를 인스턴스에서 바꿔 끼운다(둘째 PR의 배선이 대신한다)."""
    ports = manager._ports
    manager._ports = lambda bot: dataclasses.replace(ports(bot), desired=store)


@pytest.fixture
async def mrig(tmp_path: Path) -> AsyncIterator[managed.Rig]:
    """관리자의 틀: 관리자의 실행기의 포트에 바라는 상태의 저장소를 손으로 넘긴다.

    임시: 둘째 PR(#3718)이 운영의 배선을 넣으면 ``_wire_store_until_pr2`` 의 끼움을
    지우고 관리자의 배선으로 세운다.
    """
    db = Database(str(tmp_path / "manager.db"))
    await db.connect()
    made = managed.Rig(db, tmp_path)
    held = HeldDb(db, only=managed.BOT)
    made.held = held  # type: ignore[attr-defined]
    try:
        await made.setup()
        await db.execute_script(DESIRED_TABLE_SQL)
        _wire_store_until_pr2(made.manager, DesiredStore(held))  # type: ignore[arg-type]
        yield made
    finally:
        held.release()
        await made.close()


async def _two_running(mrig: managed.Rig) -> HeldDb:
    managed.Calls.starts = managed.Calls.stops = managed.Calls.steps = 0
    managed.Swallow.made = []
    held: HeldDb = mrig.held  # type: ignore[attr-defined]
    for bot_id in (managed.BOT, managed.OTHER):
        await mrig.create(managed.Idle, bot_id=bot_id)
        await mrig.start(bot_id)
    return held


async def test_other_bot_stop_does_not_wait_for_a_held_save(
    mrig: managed.Rig,
) -> None:
    """(나) 같은 계좌의 다른 봇의 정지는 붙든 저장을 기다리지 않는다."""
    held = await _two_running(mrig)
    entered = held.entered
    held.hold()
    stopping = asyncio.ensure_future(mrig.manager.stop_bot(managed.BOT))
    await until(lambda: held.entered == entered + 1)
    await asyncio.wait_for(mrig.manager.stop_bot(managed.OTHER), QUICK)
    assert mrig.sup(managed.OTHER).state.stage is Stage.IDLE
    assert not stopping.done()
    held.release()
    await asyncio.wait_for(stopping, QUICK)


async def test_account_suspension_does_not_wait_for_a_held_save(
    mrig: managed.Rig,
) -> None:
    """(나) 계좌 정지의 구독자는 넣기만 하고, 다른 봇은 붙든 저장과 따로 멈춘다."""
    held = await _two_running(mrig)
    entered = held.entered
    held.hold()
    event = AccountSuspendedEvent(account_id=managed.ACCT, reason="t", suspended_by="t")
    await asyncio.wait_for(mrig.bus.publish(event), QUICK)
    await until(lambda: held.entered == entered + 1)
    await until(lambda: mrig.sup(managed.OTHER).state.stage is Stage.IDLE)
    assert mrig.sup(managed.BOT).state.stage is Stage.STOPPING
    held.release()
    await until(lambda: mrig.sup(managed.BOT).state.stage is Stage.IDLE)


async def test_rule_halt_after_a_rule_stop_waits_at_most_one_save_deadline(
    mrig: managed.Rig,
) -> None:
    """(다) 규칙의 봇 정지 뒤의 계좌 정지가 붙든 저장에 늦는 상한은 저장의 기한 하나다.

    저장의 기한 하나만 깨운다(단계의 기한과 그 밖의 잠은 깨우지 않는다) — 그 뒤의
    정리는 실제 구성요소에서 스스로 끝난다.
    """
    held = await _two_running(mrig)
    entered = held.entered
    held.hold()
    accounts = FakeAccounts()
    engine = RuleEngine(
        eventbus=mrig.bus,
        account_id=managed.ACCT,
        account_service=accounts,  # type: ignore[arg-type]
    )
    order = OrderRequestEvent(
        account_id=managed.ACCT,
        bot_id=managed.BOT,
        strategy_id=f"s-{managed.BOT}",
        symbol="005930",
        side="buy",
        quantity=1.0,
        order_type="market",
        price=100.0,
    )
    actions = [RuleAction.STOP_BOT, RuleAction.HALT_ACCOUNT]
    acting = asyncio.ensure_future(engine._execute_actions(actions, order))
    await until(lambda: held.entered == entered + 1)
    await until(lambda: mrig.clock.live(SAVE_DEADLINE_SECONDS) == 1)
    await turn()
    assert accounts.suspended == []
    assert not acting.done()
    mrig.clock.fire(SAVE_DEADLINE_SECONDS)
    await asyncio.wait_for(acting, QUICK)
    assert accounts.suspended == [managed.ACCT]
    assert mrig.sup(managed.BOT).state.stage is Stage.IDLE
    assert mrig.clock.live(SAVE_DEADLINE_SECONDS) == 0
    assert all(kind != "step" for _, kind in mrig.clock.describe()), (
        mrig.clock.describe()
    )


@pytest.fixture
async def erig(tmp_path: Path) -> AsyncIterator[entries.EntryRig]:
    """입구의 틀: 관리자의 실행기의 포트에 그 봇의 쓰기를 붙드는 저장소를 넘긴다."""
    db = Database(str(tmp_path / "entries.db"))
    await db.connect()
    made = entries.EntryRig(db, tmp_path)
    held = HeldDb(db, only=entries.BOT)
    made.held = held  # type: ignore[attr-defined]
    try:
        await made.setup()
        made.wire()
        await db.execute_script(DESIRED_TABLE_SQL)
        _wire_store_until_pr2(made.manager, DesiredStore(held))  # type: ignore[arg-type]
        yield made
    finally:
        held.release()
        await made.close()


async def test_telegram_stop_while_stopping_under_a_held_save(
    erig: entries.EntryRig,
) -> None:
    """붙든 저장 동안 정지 중인 봇의 텔레그램 정지는 「중지 중에서 중지됨」이다."""
    managed.Swallow.made = []
    held: HeldDb = erig.held  # type: ignore[attr-defined]
    await erig.create(managed.Swallow)
    await erig.start()
    entered = held.entered
    held.hold()
    stopping = asyncio.ensure_future(erig.send("bot.stop", bot_id=entries.BOT))
    await until(lambda: held.entered == entered + 1)
    await until(lambda: erig.clock.live(entries.RUN_TIMEOUT) == 1)
    assert await erig.telegram._execute("stop", [entries.BOT], 1, None) == (
        entries.CONFIRM
    )
    telegram = asyncio.ensure_future(erig.telegram._cmd_stop([entries.BOT]))
    await until(lambda: erig.sup()._blocking == 2)
    held.release()
    await until(lambda: len(erig.sup().state.waiters) == 2)
    erig.clock.fire(entries.RUN_TIMEOUT)
    reply = await asyncio.wait_for(telegram, QUICK)
    await asyncio.wait_for(stopping, QUICK)
    assert reply.startswith(
        f"ℹ️ *봇 중지*\n\n봇: {entries.BOT} ({entries.BOT})\n상태: 중지 중 → 중지됨\n\n"
    )
