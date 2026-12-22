"""봇 감독자의 실제 실행기(``ante.bot.executor.BotEffects``)의 사례 (#3592).

실제 감독자, ``EventBus``, SQLite DB, ``OrderTracker``, ``StopOrderManager``, Treasury,
``SignalKeyManager``, ``StrategySnapshot`` 위에서 효과마다 부르는 것과 실패의 결과를
본다. 열린 주문의 취소는 관리자의 몫이라 주입한 가짜가 대신한다. 시간은 가짜 시계뿐이다
(감독자의 타이머와 실행기의 기다림에 따로 주입한다).
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator, Callable
from datetime import UTC
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from ante.bot import Bot, BotConfig, BotStatus
from ante.bot.executor import BotEffects, BotPorts
from ante.bot.lifecycle import (
    BOT_STATE_CONFLICT,
    SHUTDOWN_TOTAL_DEADLINE_SECONDS,
    STEP_DEADLINE_SECONDS,
    AccountSuspended,
    CancelRun,
    DeleteStep,
    Desired,
    Event,
    Intent,
    IntentReason,
    Lifecycle,
    Policy,
    Reason,
    RunEnd,
    RunEnded,
    Saved,
    SetTimer,
    Shutdown,
    Stage,
    StopStep,
    Tally,
    TimerKind,
    Transition,
    step,
    step_deadline,
)
from ante.bot.manager import BOT_SCHEMA
from ante.bot.run import BotRun
from ante.bot.signal_key import SignalKeyManager
from ante.bot.supervisor import BotSupervisor
from ante.broker.fill_scheduler import business_date_kst
from ante.core import Database, clock
from ante.eventbus import EventBus
from ante.eventbus.events import (
    BotErrorEvent,
    BotRestartExhaustedEvent,
    BotStartedEvent,
    BotStepCompletedEvent,
    BotStoppedEvent,
    NotificationEvent,
    OrderCancelEvent,
    OrderFilledEvent,
    OrderRequestEvent,
    StopOrderExpiredEvent,
)
from ante.gateway.stop_order import StopOrder, StopOrderManager
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    Signal,
    Strategy,
    StrategyContext,
    StrategyMeta,
)
from ante.strategy.snapshot import StrategySnapshot
from ante.trade.order_tracker import OrderTracker, OrderTrackerRecord
from ante.treasury import Treasury
from ante.treasury.manager import TreasuryManager

ACCT = "acc-test"
BOT = "bot-a"
RUN_TIMEOUT = 6.0
RESTART_SECONDS = 7.0
RESET_SECONDS = 1000.0


class FakeDataProvider(DataProvider):
    async def get_ohlcv(self, symbol, timeframe="1d", limit=100):
        return pl.DataFrame({"close": [100.0]})

    async def get_current_price(self, symbol):
        return 100.0

    async def get_indicator(self, symbol, indicator, params=None):
        return {}


class FakePortfolioView(PortfolioView):
    def get_positions(self, bot_id):
        return {}

    def get_balance(self, bot_id):
        return {"total": 1000000.0, "available": 500000.0}


class FakeOrderView(OrderView):
    def get_open_orders(self, bot_id):
        return []


class Calls:
    """전략의 콜백 횟수(클래스마다 테스트가 비운다)."""

    starts = 0
    stops = 0


class Idle(Strategy):
    meta = StrategyMeta(name="idle", version="1.0.0", description="test")

    def on_start(self) -> None:
        Calls.starts += 1

    def on_stop(self) -> None:
        Calls.stops += 1

    async def on_step(self, context):
        await asyncio.Event().wait()
        return []


class Swallow(Idle):
    """취소를 삼키고 풀어 줄 때까지 끝나지 않는다. 풀리면 매수 시그널 하나를 낸다."""

    made: list[Swallow] = []

    def on_start(self) -> None:
        super().on_start()
        self.release = asyncio.Event()
        Swallow.made.append(self)

    async def on_step(self, context):
        while True:
            try:
                await self.release.wait()
                return [Signal(symbol="005930", side="buy", quantity=1.0)]
            except asyncio.CancelledError:
                continue


class Failing(Idle):
    async def on_step(self, context):
        raise RuntimeError("boom")


class FailingStart(Idle):
    def on_start(self) -> None:
        raise RuntimeError("start boom")


class FailingThenFailingStart(Failing):
    """첫 실행은 스텝에서 실패하고, 다시 시작한 실행은 ``on_start`` 에서 실패한다."""

    def on_start(self) -> None:
        super().on_start()
        if Calls.starts > 1:
            raise RuntimeError("start boom")


class FollowUp(Idle):
    async def on_fill(self, fill):
        return [Signal(symbol="005930", side="sell", quantity=1.0)]


class Clock:
    """가짜 시계: 잠든 쪽을 초의 값으로 깨운다. 취소를 따른다."""

    def __init__(self) -> None:
        self.sleepers: list[tuple[float, asyncio.Future[None]]] = []

    async def sleep(self, seconds: float) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (seconds, future)
        self.sleepers.append(entry)
        try:
            await future
        finally:
            self.sleepers.remove(entry)

    def live(self, seconds: float) -> int:
        return sum(1 for s, f in self.sleepers if s == seconds and not f.done())

    def fire(self, seconds: float) -> None:
        fired = [f for s, f in self.sleepers if s == seconds and not f.done()]
        assert fired, f"{seconds}초에 잠든 것이 없다"
        for future in fired:
            future.set_result(None)


def delay(effect: SetTimer) -> float:
    match effect.kind:
        case TimerKind.RESTART:
            return RESTART_SECONDS
        case TimerKind.RESET:
            return RESET_SECONDS
        case TimerKind.DEADLINE:
            assert effect.step is not None
            return step_deadline(effect.step, RUN_TIMEOUT)


class Raiser:
    """``raise_on`` 이 참인 사건에서 던지는 전이 함수."""

    def __init__(self) -> None:
        self.raise_on: Callable[[Event], bool] = lambda e: False

    def __call__(self, state: Lifecycle, event: Event, policy: Policy) -> Transition:
        if self.raise_on(event):
            raise RuntimeError("전이 함수의 가짜 결함")
        return step(state, event, policy)


class GatedDb:
    """실제 DB 앞에 관문을 둔다: ``gates`` 에 든 순서대로 쓰기 하나씩 막는다."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.gates: list[asyncio.Event] = []

    async def execute(self, sql: str, params: Any = ()) -> Any:
        if self.gates:
            await self.gates.pop(0).wait()
        return await self.db.execute(sql, params)


class Rig:
    def __init__(self, db: Database, tmp_path: Path) -> None:
        self.db = db
        self.tmp_path = tmp_path
        self.bus = EventBus()
        self.tracker = OrderTracker(db=db)
        self.stops = StopOrderManager(eventbus=self.bus)
        self.treasuries = TreasuryManager(db=db, eventbus=EventBus())
        self.keys = SignalKeyManager(db)
        self.snapshot = StrategySnapshot(tmp_path / "strategies")
        self.gated = GatedDb(db)
        self.sup_clock = Clock()
        self.exec_clock = Clock()
        self.transition = Raiser()
        self.log: list[Any] = []
        self.cancels: list[tuple[str, bool]] = []
        self.outcomes: dict[str, str] = {}
        self.cancel_gate: asyncio.Event | None = None
        self.unsubscribed = 0
        self.released: list[str] = []
        self.forgotten = 0
        self.left: list[tuple[str, list[StopOrder]]] = []

    async def setup(self) -> None:
        await self.db.execute_script(BOT_SCHEMA)
        await self.tracker.initialize()
        await self.keys.initialize()
        self.stops.start()
        treasury = Treasury(db=self.db, eventbus=EventBus(), account_id=ACCT)
        await treasury.initialize()
        await treasury.set_account_balance(10_000_000.0)
        await treasury.allocate(BOT, 1_000_000.0)
        self.treasury = treasury
        self.treasuries._treasuries[ACCT] = treasury
        for kind in (
            BotStartedEvent,
            BotStoppedEvent,
            BotErrorEvent,
            BotRestartExhaustedEvent,
            NotificationEvent,
            OrderRequestEvent,
            StopOrderExpiredEvent,
        ):
            self.bus.subscribe(kind, self._record)

    async def _record(self, event: object) -> None:
        self.log.append(event)

    def of(self, kind: type) -> list[Any]:
        return [e for e in self.log if isinstance(e, kind)]

    def notes(self, title: str) -> list[NotificationEvent]:
        return [e for e in self.of(NotificationEvent) if e.title == title]

    async def cancel(
        self,
        record: OrderTrackerRecord,
        wait: bool,
        stale: Callable[[], bool] | None = None,
    ) -> str:
        self.cancels.append((record.order_id, wait))
        if self.cancel_gate is not None:
            await self.cancel_gate.wait()
        outcome = self.outcomes.get(record.order_id, "cancelled")
        if outcome == "cancelled":
            await self.tracker.mark_terminal(record.order_id, "cancelled")
        return outcome

    def build(
        self,
        strategy: type[Strategy] = Idle,
        policy: Policy = Policy(2, True),
        saved: Saved | None = None,
        blocked: bool = True,
    ) -> None:
        ctx = StrategyContext(
            bot_id=BOT,
            data_provider=FakeDataProvider(),
            portfolio=FakePortfolioView(),
            order_view=FakeOrderView(),
        )
        config = BotConfig(
            bot_id=BOT,
            strategy_id="s1",
            account_id=ACCT,
            step_timeout_seconds=RUN_TIMEOUT,
        )
        self.bot = Bot(
            config,
            strategy,
            ctx,
            self.bus,
            blocked=(lambda: self.sup.blocking) if blocked else None,
        )
        ports = BotPorts(
            eventbus=self.bus,
            db=self.gated,  # type: ignore[arg-type]
            stop_orders=self.stops,
            tracker=self.tracker,
            cancel_order=self.cancel,
            treasury=self.treasuries,
            signal_keys=self.keys,
            snapshot=self.snapshot,
            virtual=self,
            unsubscribe=self._unsubscribe,
            forget=self._forget,
            leave_orders=lambda a, s: self.left.append((a, list(s))),
            stop_lines=lambda t, s: [f"lines {t.cancelled} {len(s)}"],
        )
        self.executor = BotEffects(self.bot, ports, sleep=self.exec_clock.sleep)
        self.sup = BotSupervisor(
            BOT,
            saved or Saved(Desired.STOP, Reason.COMMAND, never_ran=True),
            policy,
            self.executor,
            sleep=self.sup_clock.sleep,
            delay=delay,
            transition=self.transition,
        )
        self.executor.attach(self.sup)
        self.sup.start()

    def unregister_bot(self, bot_id: str) -> None:
        self.released.append(bot_id)

    def _unsubscribe(self) -> None:
        self.unsubscribed += 1

    def _forget(self) -> None:
        self.forgotten += 1

    async def seed(self, order_id: str) -> None:
        await self.seed_into(self.tracker, order_id)

    async def seed_into(self, tracker: OrderTracker, order_id: str) -> None:
        await tracker.open(
            order_id=order_id,
            account_id=ACCT,
            bot_id=BOT,
            strategy_id="s1",
            broker_order_id=f"bk-{order_id}",
            symbol="005930",
            side="buy",
            order_type="limit",
            ordered_qty=10,
            submitted_date=business_date_kst(clock.now(UTC)),
            order_price=10_000.0,
        )

    async def register_stop(self) -> str:
        return await self.stops.register(
            order_id=f"req-{BOT}",
            bot_id=BOT,
            strategy_id="s1",
            symbol="005930",
            side="sell",
            quantity=5.0,
            order_type="stop",
            stop_price=9_000.0,
            account_id=ACCT,
        )

    def intent(self, desired: Desired, reason: IntentReason = IntentReason.COMMAND):
        return asyncio.ensure_future(self.sup.ask(desired, reason))

    async def running(self) -> None:
        reply = await asyncio.wait_for(
            self.sup.ask(Desired.RUN, IntentReason.COMMAND), 2
        )
        assert reply is not None and reply.ok
        await until(lambda: self.sup.state.stage is Stage.RUNNING)


async def turn(times: int = 3) -> None:
    """차례를 정해진 만큼 넘긴다. 일어나지 않음을 볼 때만 쓴다."""
    for _ in range(times):
        for _ in range(30):
            await asyncio.sleep(0)


async def until(condition: Callable[[], object], seconds: float = 30.0) -> None:
    """조건이 참이 될 때까지 차례를 넘긴다. 실제 시간의 넉넉한 상한을 넘으면 실패."""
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


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    db = Database(str(tmp_path / "exec.db"))
    await db.connect()
    made = Rig(db, tmp_path)
    try:
        await made.setup()
        yield made
        for strategy in Swallow.made:
            strategy.release.set()
        if made.cancel_gate is not None:
            made.cancel_gate.set()
        for gate in made.gated.gates:
            gate.set()
        if hasattr(made, "sup"):
            await until(lambda: made.sup._step is None, 5.0)
            await made.sup.close()
            closing = asyncio.ensure_future(made.executor.close(0.0))
            await until(lambda: closing.done() or made.exec_clock.live(0.0) > 0)
            if not closing.done():
                made.exec_clock.fire(0.0)
            await closing
            await turn()
    finally:
        await asyncio.wait_for(db.close(), 5.0)


async def test_start_run_begins_the_loop_and_announces(rig: Rig) -> None:
    rig.build()
    await rig.running()
    assert rig.bot.status is BotStatus.RUNNING
    assert Calls.starts == 1
    assert rig.bot._run.number == 1
    assert rig.bot._run.task is not None and not rig.bot._run.task.done()
    assert len(rig.of(BotStartedEvent)) == 1
    assert [n.message for n in rig.notes("봇 시작")] == [f"봇 `{BOT}` 실행 시작"]


async def test_cancel_run_requests_without_waiting(rig: Rig) -> None:
    rig.build(Swallow)
    await rig.running()
    task = rig.bot._run.task
    assert task is not None
    await rig.executor.apply(CancelRun(1))
    await turn()
    assert not task.done()


async def test_stop_runs_every_step_on_real_components(rig: Rig) -> None:
    rig.build()
    await rig.running()
    stop = await rig.register_stop()
    await rig.seed("ord-1")
    await rig.treasury.reserve_for_order(BOT, "ord-closed", 50_000.0)
    reply = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    assert reply is not None and reply.ok
    assert reply.tally == Tally(cancelled=1)
    assert [o.stop_order_id for o in reply.details] == [stop]
    assert rig.cancels == [("ord-1", False)]
    assert rig.bot.status is BotStatus.STOPPED
    assert rig.bot.stopped_at is not None
    assert Calls.stops == 1
    assert rig.treasury.get_reservations(BOT) == {}
    assert [e.reason for e in rig.of(StopOrderExpiredEvent)] == ["bot_stopped"]
    assert len(rig.of(BotStoppedEvent)) == 1
    (note,) = rig.notes("봇 중지")
    assert note.message == f"봇 `{BOT}` 중지 완료\nlines 1 1"


async def test_telegram_stop_sends_no_stop_notification(rig: Rig) -> None:
    rig.build()
    await rig.running()
    reply = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.TELEGRAM), 2)
    assert reply is not None and reply.ok
    assert rig.notes("봇 중지") == []
    assert len(rig.of(BotStoppedEvent)) == 1


async def test_delete_from_idle_detaches_saves_and_forgets(rig: Rig) -> None:
    rig.build()
    await rig.db.execute(
        "INSERT INTO bots (bot_id, name, strategy_id, account_id, config_json)"
        " VALUES (?, '', 's1', ?, '{}')",
        (BOT, ACCT),
    )
    await rig.keys.generate(BOT)
    await rig.seed("ord-1")
    reply = await asyncio.wait_for(rig.sup.ask(Desired.DELETE, IntentReason.COMMAND), 2)
    assert reply is not None and reply.ok
    assert reply.tally == Tally(cancelled=1)
    assert rig.cancels == [("ord-1", True)]
    assert (rig.unsubscribed, rig.released, rig.forgotten) == (1, [BOT], 1)
    assert await rig.keys.get_key(BOT) is None
    assert rig.treasury.get_budget(BOT) is None
    row = await rig.db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (BOT,))
    assert row is not None and row["status"] == "deleted"
    assert rig.bot.status is BotStatus.DELETED
    assert rig.sup.state.stage is Stage.DELETED


async def test_step_failure_is_counted_and_notified_once(rig: Rig) -> None:
    rig.build()
    await rig.running()

    async def broken(bot_id: str, reason: str) -> list[StopOrder]:
        raise RuntimeError("expire boom")

    rig.stops.expire_for_bot = broken  # type: ignore[method-assign]
    reply = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    assert reply is not None and reply.ok
    assert reply.tally == Tally(steps_failed=1)
    (note,) = rig.notes("봇 정리 미완 — 직접 확인 필요")
    assert note.level == "warning"
    assert note.message.endswith(
        "미체결 주문 취소: 0건 (실패 0건, 조회 실패 0건, 미완 0건)\n정리 단계 실패: 1건"
    )


async def test_open_order_lookup_failure_counts(rig: Rig) -> None:
    rig.build()
    await rig.running()

    async def broken(account_id: str) -> list[OrderTrackerRecord]:
        raise RuntimeError("lookup boom")

    rig.tracker.get_open_orders = broken  # type: ignore[method-assign]
    reply = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    assert reply is not None and reply.tally == Tally(lookup_failed=1)


@pytest.mark.deadline_fact("step", "기한이 지난 단계를 버리는 것을 시험한다")
async def test_d2_abandoned_step_is_kept_not_cancelled(rig: Rig) -> None:
    rig.build()
    await rig.running()
    await rig.seed("ord-1")
    rig.cancel_gate = asyncio.Event()
    stop = rig.intent(Desired.STOP)
    await until(
        lambda: rig.cancels != [] and rig.sup_clock.live(STEP_DEADLINE_SECONDS) == 1
    )
    assert rig.sup.state.step is StopStep.CANCEL_ORDERS
    rig.sup_clock.fire(STEP_DEADLINE_SECONDS)
    await until(lambda: rig.sup.state.stage is Stage.IDLE)
    assert rig.sup.state.tally == Tally(incomplete=1)
    (task,) = rig.executor.orphans
    assert not task.done()
    state = rig.sup.state
    rig.cancel_gate.set()
    await until(lambda: rig.executor.orphans == frozenset() and stop.done())
    assert task.done() and not task.cancelled()
    assert rig.executor.orphans == frozenset()
    assert rig.sup.state == state
    reply = stop.result()
    assert reply is not None and reply.tally == Tally(incomplete=1)


@pytest.mark.deadline_fact("step", "기한을 넘겨 버린 단계가 늦게 끝나는 것을 시험한다")
async def test_d2_late_save_of_an_old_entry_is_ignored(rig: Rig) -> None:
    rig.build()
    first, second = asyncio.Event(), asyncio.Event()
    rig.gated.gates = [first, second]
    delete = rig.intent(Desired.DELETE)
    await until(
        lambda: (
            len(rig.gated.gates) == 1 and rig.sup_clock.live(STEP_DEADLINE_SECONDS) == 1
        )
    )
    assert rig.sup.state.step is DeleteStep.SAVE
    rig.sup_clock.fire(STEP_DEADLINE_SECONDS)
    await until(delete.done)
    assert rig.sup.state.stage is Stage.DELETE_STALLED
    assert delete.result() is not None and not delete.result().ok
    retry = rig.intent(Desired.DELETE)
    await until(lambda: rig.gated.gates == [])
    assert rig.sup.state.step is DeleteStep.SAVE
    assert len(rig.executor.orphans) == 1
    first.set()
    await until(lambda: rig.forgotten == 1 and rig.executor.orphans == frozenset())
    await rig.sup.join()
    assert rig.sup.state.stage is Stage.DELETING
    assert not retry.done()
    second.set()
    await until(retry.done)
    assert rig.sup.state.stage is Stage.DELETED
    assert retry.result() is not None and retry.result().ok


async def test_abandoned_run_is_kept_before_the_next_run_replaces_it(
    rig: Rig,
) -> None:
    rig.build(Swallow)
    await rig.running()
    old = rig.bot._run
    (first,) = Swallow.made
    assert old.task is not None
    rig.intent(Desired.STOP)
    await until(lambda: rig.sup_clock.live(RUN_TIMEOUT) == 1)
    assert rig.sup.state.step is StopStep.END_RUN
    rig.sup_clock.fire(RUN_TIMEOUT)
    await until(lambda: rig.sup.state.stage is Stage.IDLE)
    assert old.task in rig.executor.orphans
    assert Calls.stops == 1
    seen: list[bool] = []
    begin = rig.bot.begin_run

    def spy(number: int):
        seen.append(old.task in rig.executor.orphans)
        return begin(number)

    rig.bot.begin_run = spy  # type: ignore[method-assign]
    await rig.running()
    assert seen == [True]
    first.release.set()
    await until(old.task.done)
    assert rig.of(OrderRequestEvent) == []
    assert rig.sup.state.stage is Stage.RUNNING and rig.sup.state.run == 2


async def test_on_stop_once_per_run_on_error(rig: Rig) -> None:
    rig.build(Failing, Policy(0, True))
    reply = await asyncio.wait_for(rig.sup.ask(Desired.RUN, IntentReason.COMMAND), 2)
    assert reply is not None and reply.ok
    await until(lambda: rig.sup.state.stage is Stage.IDLE)
    assert Calls.stops == 1
    (error,) = rig.of(BotErrorEvent)
    assert error.error_message == "boom"
    (exhausted,) = rig.of(BotRestartExhaustedEvent)
    assert (exhausted.restart_attempts, exhausted.last_error) == (0, "boom")
    assert [n.message for n in rig.notes("봇 에러")] == [f"봇 `{BOT}`\nboom"]
    assert rig.sup.state.stage is Stage.IDLE
    assert rig.bot.status is BotStatus.STOPPED


async def test_on_start_failure_becomes_the_end_of_the_run(rig: Rig) -> None:
    rig.build(FailingStart, Policy(0, True))
    await asyncio.wait_for(rig.sup.ask(Desired.RUN, IntentReason.COMMAND), 2)
    await until(lambda: rig.of(BotErrorEvent) != [])
    assert rig.bot.error_message == "start boom"
    assert len(rig.of(BotErrorEvent)) == 1
    assert rig.sup.state.has_error


async def test_fail_closed_after_a_failed_restart_stops_the_failed_instance(
    rig: Rig,
) -> None:
    """재시작의 ``on_start`` 가 실패한 뒤의 닫힌 채 멈춤은 그 인스턴스를 멈춘다."""
    rig.build(FailingThenFailingStart, Policy(2, True))
    await asyncio.wait_for(rig.sup.ask(Desired.RUN, IntentReason.COMMAND), 2)
    await until(lambda: rig.sup_clock.live(RESTART_SECONDS) == 1)
    assert Calls.stops == 1
    rig.transition.raise_on = lambda e: isinstance(e, RunEnded) and e.run == 2
    rig.sup_clock.fire(RESTART_SECONDS)
    await until(
        lambda: (
            rig.notes("봇 감독자 결함 — 닫힌 채 멈춤") != []
            and rig.executor.orphans == frozenset()
        )
    )
    assert Calls.starts == 2
    assert Calls.stops == 2


async def test_call_on_stop_is_once_per_run(rig: Rig) -> None:
    rig.build()
    run = rig.bot._run
    rig.bot.strategy = Idle(ctx=rig.bot._ctx)
    rig.bot.call_on_stop(run)
    rig.bot.call_on_stop(run)
    assert Calls.stops == 1


async def test_d1_fail_closed_cleans_once_and_refuses_after(rig: Rig) -> None:
    rig.build()
    await rig.running()
    run = rig.bot._run
    stop = await rig.register_stop()
    await rig.seed("ord-1")
    rig.transition.raise_on = lambda e: isinstance(e, Intent)
    reply = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    assert reply is not None and reply.code == BOT_STATE_CONFLICT
    assert run.orders_closed
    assert rig.bot.status is BotStatus.ERROR
    await until(
        lambda: (
            rig.notes("봇 감독자 결함 — 닫힌 채 멈춤") != []
            and rig.executor.orphans == frozenset()
        )
    )
    assert Calls.stops == 1
    assert rig.cancels == [("ord-1", False)]
    assert [o.stop_order_id for o in rig.stops.active_orders] == []
    assert [e.stop_order_id for e in rig.of(StopOrderExpiredEvent)] == [stop]
    (note,) = rig.notes("봇 감독자 결함 — 닫힌 채 멈춤")
    assert note.level == "error"
    assert rig.sup.state.stage is Stage.RUNNING
    assert rig.sup_clock.live(RESTART_SECONDS) == 0
    for desired in Desired:
        later = await rig.sup.ask(desired, IntentReason.COMMAND)
        assert later is not None and later.code == BOT_STATE_CONFLICT

    async def edit() -> None:
        raise AssertionError("닫힌 감독자가 편집을 돌렸다")

    assert await rig.sup.edit(edit) == BOT_STATE_CONFLICT
    rig.bot.call_on_stop(run)
    assert Calls.stops == 1
    assert rig.executor.orphans == frozenset()


async def test_d1_cleanup_failure_sends_the_failure_notice(rig: Rig) -> None:
    rig.build()
    await rig.running()

    async def broken(bot_id: str, reason: str) -> list[StopOrder]:
        raise RuntimeError("expire boom")

    rig.stops.expire_for_bot = broken  # type: ignore[method-assign]
    rig.transition.raise_on = lambda e: isinstance(e, Intent)
    await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    await until(lambda: rig.notes("봇 감독자 결함 — 정리 실패, 직접 확인 필요") != [])
    (note,) = rig.notes("봇 감독자 결함 — 정리 실패, 직접 확인 필요")
    assert note.level == "error"


async def test_d1_fail_closed_answers_before_the_cleanup_ends(rig: Rig) -> None:
    rig.build()
    await rig.running()
    await rig.seed("ord-1")
    rig.cancel_gate = asyncio.Event()
    rig.transition.raise_on = lambda e: isinstance(e, Intent)
    reply = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    assert reply is not None and reply.code == BOT_STATE_CONFLICT
    await until(lambda: rig.cancels != [])
    assert len(rig.executor.orphans) == 1
    assert rig.notes("봇 감독자 결함 — 닫힌 채 멈춤") == []
    rig.cancel_gate.set()
    await until(lambda: rig.notes("봇 감독자 결함 — 닫힌 채 멈춤") != [])
    assert len(rig.notes("봇 감독자 결함 — 닫힌 채 멈춤")) == 1


@pytest.mark.deadline_fact(
    "cap", "취소를 삼킨 태스크가 실행기 닫기의 상한에 닿는 것을 시험한다"
)
async def test_d6_close_within_ten_seconds_of_the_outer_thirty_even_if_cancel_is_swallowed(  # noqa: E501
    rig: Rig,
) -> None:
    rig.build(Swallow)
    await rig.running()
    rig.intent(Desired.STOP)
    await until(lambda: rig.sup_clock.live(RUN_TIMEOUT) == 1)
    assert rig.sup.state.step is StopStep.END_RUN
    rig.sup_clock.fire(RUN_TIMEOUT)
    await until(lambda: rig.sup.state.stage is Stage.IDLE)
    assert len(rig.executor.orphans) == 1
    closing = asyncio.ensure_future(rig.executor.close(SHUTDOWN_TOTAL_DEADLINE_SECONDS))
    await turn()
    assert not closing.done()
    rig.exec_clock.fire(SHUTDOWN_TOTAL_DEADLINE_SECONDS)
    await until(closing.done)
    assert closing.result() == 1


async def test_close_returns_at_once_when_tasks_end(rig: Rig) -> None:
    rig.build()
    await rig.running()
    closing = asyncio.ensure_future(rig.executor.close(SHUTDOWN_TOTAL_DEADLINE_SECONDS))
    await until(closing.done)
    assert closing.result() == 0


async def test_account_suspended_leaves_expired_stops_to_the_account(
    rig: Rig,
) -> None:
    rig.build()
    await rig.running()
    stop = await rig.register_stop()
    rig.sup.put(AccountSuspended())
    await until(lambda: rig.left != [])
    assert [(a, [o.stop_order_id for o in s]) for a, s in rig.left] == [(ACCT, [stop])]
    assert [e.reason for e in rig.of(StopOrderExpiredEvent)] == ["account_suspended"]


@pytest.mark.deadline_fact("step", "스탑 주문 만료가 기한을 넘기는 것을 시험한다")
async def test_account_suspended_expiry_past_its_deadline_is_kept(rig: Rig) -> None:
    rig.build()
    await rig.running()
    gate = asyncio.Event()

    async def slow(bot_id: str, reason: str) -> list[StopOrder]:
        await gate.wait()
        return []

    rig.stops.expire_for_bot = slow  # type: ignore[method-assign]
    rig.sup.put(AccountSuspended())
    await until(lambda: rig.exec_clock.live(STEP_DEADLINE_SECONDS) == 1)
    assert rig.left == []
    rig.exec_clock.fire(STEP_DEADLINE_SECONDS)
    await until(lambda: rig.left != [])
    assert rig.left == [(ACCT, [])]
    assert len(rig.executor.orphans) == 1
    gate.set()
    await until(lambda: rig.executor.orphans == frozenset())
    assert rig.executor.orphans == frozenset()


@pytest.mark.parametrize("blocked", [True, False], ids=["blocked", "open"])
async def test_follow_up_orders_check_the_blocking_count(
    rig: Rig, blocked: bool
) -> None:
    rig.build(FollowUp, blocked=False)
    rig.bot.strategy = FollowUp(ctx=rig.bot._ctx)
    rig.bot._blocked = lambda: blocked
    await rig.bot.on_order_filled(
        OrderFilledEvent(
            order_id="o1",
            bot_id=BOT,
            account_id=ACCT,
            symbol="005930",
            side="buy",
            quantity=1.0,
            price=100.0,
        )
    )
    assert len(rig.of(OrderRequestEvent)) == (0 if blocked else 1)


@pytest.mark.parametrize("blocked", [True, False], ids=["blocked", "open"])
async def test_run_orders_check_the_blocking_count(rig: Rig, blocked: bool) -> None:
    rig.build(Idle, blocked=False)
    rig.bot._blocked = lambda: blocked
    signals = [Signal(symbol="005930", side="buy", quantity=1.0)]
    await rig.bot._publish_signals(signals, run=rig.bot._run)
    assert len(rig.of(OrderRequestEvent)) == (0 if blocked else 1)


class Hang(Idle):
    """스텝에 들어서면 막힘을 켜고 시간 초과로 끝난다."""

    def on_start(self) -> None:
        super().on_start()
        self.blocked = False

    async def on_step(self, context):
        self.blocked = True
        raise TimeoutError


class Late(Idle):
    """스텝이 시간 초과로 끝난다."""

    async def on_step(self, context):
        raise TimeoutError


def _halt_when(rig: Rig, kind: type) -> list[str]:
    """``kind`` 의 이벤트가 나가는 도중에 막힘을 켠다. 나간 스텝 결과를 돌려준다."""
    halted: list[bool] = []
    results: list[str] = []
    rig.bot._blocked = lambda: halted != []

    async def halt(event: Any) -> None:
        if isinstance(event, BotStepCompletedEvent):
            results.append(event.result)
        if isinstance(event, kind) and not halted:
            halted.append(True)

    rig.bus.subscribe(BotStepCompletedEvent, halt)
    if kind is not BotStepCompletedEvent:
        rig.bus.subscribe(kind, halt)
    return results


def _overflowing(rig: Rig) -> list[Signal]:
    count = rig.bot.config.max_signals_per_step + 1
    return [Signal(symbol="005930", side="buy", quantity=1.0)] * count


async def test_timeout_while_blocked_is_not_counted(rig: Rig) -> None:
    rig.build(Hang, blocked=False)
    strategy = Hang(ctx=rig.bot._ctx)
    strategy.on_start()
    rig.bot.strategy = strategy
    results = _halt_when(rig, BotStepCompletedEvent)
    rig.bot._blocked = lambda: strategy.blocked
    run = rig.bot._run
    assert await rig.bot._supervised_step(run, []) is False
    assert run.consecutive_failures == 0
    assert results == []


async def test_halt_during_the_timeout_event_is_not_counted(rig: Rig) -> None:
    rig.build(Late, blocked=False)
    rig.bot.strategy = Late(ctx=rig.bot._ctx)
    rig.bot._max_consecutive_failures = 1
    results = _halt_when(rig, BotStepCompletedEvent)
    run = rig.bot._run
    assert await rig.bot._supervised_step(run, []) is False
    assert results == ["timeout"]
    assert run.consecutive_failures == 0
    assert run.end is None


async def test_halt_during_overflow_cancels_is_not_counted(rig: Rig) -> None:
    rig.build(Idle, blocked=False)
    rig.bot._ctx.cancel_order("ord-x", reason="t")
    results = _halt_when(rig, OrderCancelEvent)
    run = rig.bot._run
    assert await rig.bot._supervised_signals(run, _overflowing(rig), 0) is False
    assert results == []
    assert run.consecutive_failures == 0
    assert run.end is None


async def test_halt_during_the_overflow_event_is_not_counted(rig: Rig) -> None:
    rig.build(Idle, blocked=False)
    rig.bot._max_consecutive_failures = 1
    results = _halt_when(rig, BotStepCompletedEvent)
    run = rig.bot._run
    assert await rig.bot._supervised_signals(run, _overflowing(rig), 0) is False
    assert results == ["signal_overflow"]
    assert run.consecutive_failures == 0
    assert run.end is None


async def test_halt_during_the_success_event_ends_the_loop(rig: Rig) -> None:
    rig.build(Idle, blocked=False)
    results = _halt_when(rig, BotStepCompletedEvent)
    run = rig.bot._run
    assert await rig.bot._supervised_signals(run, [], 0) is False
    assert results == ["success"]


class Counted(Idle):
    """스텝마다 센다."""

    def on_start(self) -> None:
        super().on_start()
        self.steps = 0

    async def on_step(self, context):
        self.steps += 1
        return []


def _counted(rig: Rig) -> Counted:
    rig.build(Counted, blocked=False)
    strategy = Counted(ctx=rig.bot._ctx)
    strategy.on_start()
    rig.bot.strategy = strategy
    return strategy


async def test_halt_while_waiting_for_the_lock_skips_the_step(rig: Rig) -> None:
    strategy = _counted(rig)
    halted: list[bool] = []
    rig.bot._blocked = lambda: halted != []
    rig.bus.subscribe(BotStepCompletedEvent, rig._record)
    run = rig.bot._run
    await rig.bot._signal_lock.acquire()
    try:
        task = asyncio.ensure_future(rig.bot._supervised_step(run, []))
        await until(lambda: rig.bot._signal_lock._waiters)
        halted.append(True)
    finally:
        rig.bot._signal_lock.release()
    assert await asyncio.wait_for(task, 5) is False
    assert strategy.steps == 0
    assert rig.of(BotStepCompletedEvent) == []


async def test_new_run_while_waiting_for_the_lock_skips_the_step(rig: Rig) -> None:
    """잠금을 기다리는 사이 ``begin_run`` 이 새 실행을 띄우면 옛 실행은 스텝을 돌지
    않고, 새 실행만 스텝을 돈다(옛 실행의 관문은 열린 채다)."""
    old = _counted(rig)
    rig.bot.config.interval_seconds = 3600
    rig.bus.subscribe(BotStepCompletedEvent, rig._record)
    run = rig.bot._run
    new: BotRun | None = None
    await rig.bot._signal_lock.acquire()
    try:
        task = asyncio.ensure_future(rig.bot._supervised_step(run, []))
        await until(lambda: rig.bot._signal_lock._waiters, 5)
        new = rig.bot.begin_run(run.number + 1)
    finally:
        rig.bot._signal_lock.release()
    try:
        assert await asyncio.wait_for(task, 5) is False
        fresh = rig.bot.strategy
        assert isinstance(fresh, Counted) and fresh is not old
        await until(lambda: fresh.steps == 1, 5)
        assert not run.orders_closed
        assert old.steps == 0
        assert [e.result for e in rig.of(BotStepCompletedEvent)] == ["success"]
    finally:
        if new is not None:
            await asyncio.wait_for(new.cancel(), 5)


async def test_halt_during_the_interval_ends_the_loop(rig: Rig) -> None:
    strategy = _counted(rig)
    rig.bot.config.interval_seconds = 0
    halted: list[bool] = []
    rig.bot._blocked = lambda: halted != []
    loop = asyncio.get_running_loop()

    async def later(event: BotStepCompletedEvent) -> None:
        loop.call_soon(halted.append, True)

    rig.bus.subscribe(BotStepCompletedEvent, later)
    await asyncio.wait_for(rig.bot._supervised_loop(rig.bot._run), 5)
    assert strategy.steps == 1


async def test_restart_run_end_is_reported_with_its_kind(rig: Rig) -> None:
    rig.build(Failing, Policy(1, True))
    await asyncio.wait_for(rig.sup.ask(Desired.RUN, IntentReason.COMMAND), 2)
    await until(lambda: rig.sup_clock.live(RESTART_SECONDS) == 1)
    assert rig.sup.state.stage is Stage.RESTART_WAIT
    assert rig.bot.status is BotStatus.ERROR
    assert rig.sup_clock.live(RESTART_SECONDS) == 1
    rig.sup.put(RunEnded(1, RunEnd.EXCEPTION))
    await rig.sup.join()
    assert rig.sup.state.stage is Stage.RESTART_WAIT


async def _reserved_treasury(db: Database, tracker: OrderTracker) -> Treasury:
    treasury = Treasury(
        db=db, eventbus=EventBus(), account_id=ACCT, order_tracker=tracker
    )
    await treasury.initialize()
    await treasury.set_account_balance(10_000_000.0)
    await treasury.allocate(BOT, 1_000_000.0)
    await treasury.reserve_for_order(BOT, "ord-1", 100_000.0)
    await treasury.reserve_for_order(BOT, "ord-closed", 200_000.0)
    return treasury


async def test_shutdown_during_a_command_stop_still_cancels_orders(
    rig: Rig,
) -> None:
    """결정: 명령의 정지 중에 종료를 만나도 남은 단계(주문 취소)를 밟는다.

    옛 길은 종료 중에 정리를 건너뛴다.
    """
    rig.build()
    await rig.running()
    await rig.seed("ord-1")
    rig.cancel_gate = asyncio.Event()
    stop = rig.intent(Desired.STOP)
    await until(
        lambda: rig.cancels != [] and rig.sup_clock.live(STEP_DEADLINE_SECONDS) == 1
    )
    assert rig.sup.state.step is StopStep.CANCEL_ORDERS
    rig.sup.put(Shutdown())
    rig.cancel_gate.set()
    await until(stop.done)
    assert rig.cancels == [("ord-1", False)]
    assert rig.sup.state.shutting_down and rig.sup.state.stage is Stage.IDLE
    reply = stop.result()
    assert reply is not None and reply.tally == Tally(cancelled=1)


# ── 리뷰 1회차: 닫힌 채 멈춤의 단계, 주문마다의 실패, 정리의 목록, 루프의 로그 ──


async def test_d1_cleanup_cancels_orders_even_if_expiry_raises(rig: Rig) -> None:
    rig.build()
    await rig.running()
    await rig.seed("ord-1")

    async def broken(bot_id: str, reason: str) -> list[StopOrder]:
        raise RuntimeError("expire boom")

    rig.stops.expire_for_bot = broken  # type: ignore[method-assign]
    rig.transition.raise_on = lambda e: isinstance(e, Intent)
    await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    await until(lambda: rig.notes("봇 감독자 결함 — 정리 실패, 직접 확인 필요") != [])
    assert rig.cancels == [("ord-1", False)]
    assert Calls.stops == 1
    (note,) = rig.of(NotificationEvent)[-1:]
    assert "스탑 주문 만료: 실패" in note.message


async def test_d1_cleanup_calls_on_stop_even_if_cancel_raises(rig: Rig) -> None:
    rig.build()
    await rig.running()

    async def broken(wait: bool, run: int) -> Tally:
        raise RuntimeError("cancel boom")

    rig.executor._cancel_orders = broken  # type: ignore[method-assign]
    rig.transition.raise_on = lambda e: isinstance(e, Intent)
    await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    await until(lambda: rig.notes("봇 감독자 결함 — 정리 실패, 직접 확인 필요") != [])
    assert Calls.stops == 1
    (note,) = rig.notes("봇 감독자 결함 — 정리 실패, 직접 확인 필요")
    assert "미체결 주문 취소: 실패" in note.message
    assert "스탑 주문 만료: 0건" in note.message


async def test_cancel_orders_continue_after_one_order_raises(rig: Rig) -> None:
    rig.build()
    await rig.running()
    await rig.seed("ord-1")
    await rig.seed("ord-2")
    cancel = rig.cancel
    seen: list[str] = []

    async def flaky(
        record: OrderTrackerRecord, wait: bool, stale: Callable[[], bool]
    ) -> str:
        seen.append(record.order_id)
        if len(seen) == 1:
            raise RuntimeError("cancel boom")
        return await cancel(record, wait, stale)

    rig.executor._ports = dataclasses.replace(rig.executor._ports, cancel_order=flaky)
    reply = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    assert len(seen) == 2
    assert reply is not None and reply.tally == Tally(cancelled=1, failed=1)


async def test_cancel_orders_count_the_skipped_order_as_no_failure(rig: Rig) -> None:
    """#3658: 다른 정리가 취소 중이라 건너뛴 주문을 세고, 실패로 보지 않는다."""
    rig.build()
    await rig.running()
    await rig.seed("ord-1")
    await rig.seed("ord-2")
    cancel = rig.cancel

    async def skipping(
        record: OrderTrackerRecord, wait: bool, stale: Callable[[], bool]
    ) -> str:
        if record.order_id == "ord-1":
            return "skipped"
        return await cancel(record, wait, stale)

    rig.executor._ports = dataclasses.replace(
        rig.executor._ports, cancel_order=skipping
    )
    reply = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    assert reply is not None and reply.tally == Tally(cancelled=1, skipped=1)
    assert rig.notes("봇 정리 미완 — 직접 확인 필요") == []


async def test_cleanup_alert_line_counts_the_skipped_order(rig: Rig) -> None:
    """#3654: 정리 미완 알림의 줄은 건너뛴 주문이 있을 때만 그 수를 덧붙인다."""
    rig.build()
    await rig.running()
    await rig.seed("ord-1")
    await rig.seed("ord-2")

    async def outcome(
        record: OrderTrackerRecord, wait: bool, stale: Callable[[], bool]
    ) -> str:
        return "skipped" if record.order_id == "ord-1" else "failed"

    rig.executor._ports = dataclasses.replace(rig.executor._ports, cancel_order=outcome)
    reply = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    assert reply is not None and reply.tally == Tally(failed=1, skipped=1)
    (note,) = rig.notes("봇 정리 미완 — 직접 확인 필요")
    assert note.message == (
        f"봇 `{BOT}`\n"
        "미체결 주문 취소: 0건 (실패 1건, 조회 실패 0건, 미완 0건, 건너뜀 1건)"
    )


async def test_cleanup_alert_line_without_skips_has_no_skip_count(rig: Rig) -> None:
    rig.build()
    await rig.running()
    await rig.seed("ord-1")

    async def failing(
        record: OrderTrackerRecord, wait: bool, stale: Callable[[], bool]
    ) -> str:
        return "failed"

    rig.executor._ports = dataclasses.replace(rig.executor._ports, cancel_order=failing)
    await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    (note,) = rig.notes("봇 정리 미완 — 직접 확인 필요")
    assert note.message == (
        f"봇 `{BOT}`\n미체결 주문 취소: 0건 (실패 1건, 조회 실패 0건, 미완 0건)"
    )


async def test_d3_idle_stop_reply_carries_no_earlier_cleanup(rig: Rig) -> None:
    rig.build()
    await rig.running()
    stop = await rig.register_stop()
    first = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    assert first is not None
    assert [o.stop_order_id for o in first.details] == [stop]
    idle = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    assert idle is not None and idle.ok and idle.details == ()


async def test_d3_two_cleanups_in_a_row_do_not_mix(rig: Rig) -> None:
    rig.build()
    await rig.running()
    one = await rig.register_stop()
    first = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    await rig.running()
    two = await rig.stops.register(
        order_id="req-two",
        bot_id=BOT,
        strategy_id="s1",
        symbol="000660",
        side="sell",
        quantity=1.0,
        order_type="stop",
        stop_price=8_000.0,
        account_id=ACCT,
    )
    second = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    assert first is not None and second is not None
    assert [o.stop_order_id for o in first.details] == [one]
    assert [o.stop_order_id for o in second.details] == [two]


async def _abandon_cancel_step(rig: Rig) -> asyncio.Event:
    """열린 주문 조회를 막은 정지의 취소 단계를 기한으로 버리고 그 관문을 낸다."""
    gate = asyncio.Event()
    waiting: list[str] = []
    lookup = rig.tracker.get_open_orders

    async def slow(account_id: str) -> list[OrderTrackerRecord]:
        waiting.append(account_id)
        await gate.wait()
        return await lookup(account_id)

    rig.tracker.get_open_orders = slow  # type: ignore[method-assign]
    rig.intent(Desired.STOP)
    await until(
        lambda: waiting != [] and rig.sup_clock.live(STEP_DEADLINE_SECONDS) == 1
    )
    assert rig.sup.state.step is StopStep.CANCEL_ORDERS
    rig.sup_clock.fire(STEP_DEADLINE_SECONDS)
    await until(lambda: rig.sup.state.stage is Stage.IDLE)
    rig.tracker.get_open_orders = lookup  # type: ignore[method-assign]
    return gate


@pytest.mark.deadline_fact("step", "기한을 넘겨 버린 단계가 늦게 끝나는 것을 시험한다")
async def test_late_abandoned_cancel_cancels_nothing_after_the_next_run_starts(
    rig: Rig,
) -> None:
    """결정: 버린 취소 단계가 늦게 끝나도 다음 실행이 시작됐으면 취소하지 않는다."""
    rig.build()
    await rig.running()
    gate = await _abandon_cancel_step(rig)
    await rig.running()
    await rig.seed("ord-next")
    [orphan] = rig.executor.orphans
    gate.set()
    await until(orphan.done)
    assert rig.cancels == []
    assert rig.sup.state.stage is Stage.RUNNING


@pytest.mark.deadline_fact("step", "기한을 넘겨 버린 단계가 늦게 끝나는 것을 시험한다")
async def test_late_abandoned_cancel_stops_before_the_next_order_of_the_list(
    rig: Rig,
) -> None:
    """첫 요청이 멈춘 채 버려진 뒤 다음 실행이 시작되면 둘째 주문을 요청하지 않는다."""
    rig.build()
    await rig.running()
    await rig.seed("ord-1")
    await rig.seed("ord-2")
    rig.cancel_gate = asyncio.Event()
    rig.intent(Desired.STOP)
    await until(
        lambda: rig.cancels != [] and rig.sup_clock.live(STEP_DEADLINE_SECONDS) == 1
    )
    rig.sup_clock.fire(STEP_DEADLINE_SECONDS)
    await until(lambda: rig.sup.state.stage is Stage.IDLE)
    await rig.running()
    [orphan] = rig.executor.orphans
    rig.cancel_gate.set()
    await until(orphan.done)
    assert len(rig.cancels) == 1


class BrokenPortfolio(FakePortfolioView):
    def get_positions(self, bot_id):
        raise RuntimeError("positions boom")


class TimingOut(Idle):
    async def on_step(self, context):
        raise TimeoutError


class Overflow(Idle):
    async def on_step(self, context):
        return [Signal(symbol="005930", side="buy", quantity=1.0)] * 60


async def test_loop_error_outside_on_step_keeps_the_message_and_logs(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.build(Idle, Policy(0, True))
    rig.bot._ctx._portfolio = BrokenPortfolio()
    await asyncio.wait_for(rig.sup.ask(Desired.RUN, IntentReason.COMMAND), 2)
    await until(lambda: rig.of(BotErrorEvent) != [])
    assert rig.bot.error_message == "positions boom"
    assert any(
        r.getMessage() == f"봇 오류: {BOT}" and r.exc_info for r in caplog.records
    )
    (error,) = rig.of(BotErrorEvent)
    assert error.error_message == "positions boom"


async def test_loop_restores_the_timeout_logs(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.build(TimingOut, Policy(0, True))
    rig.bot.config.interval_seconds = 0
    await asyncio.wait_for(rig.sup.ask(Desired.RUN, IntentReason.COMMAND), 2)
    await until(lambda: rig.of(BotErrorEvent) != [])
    messages = [r.getMessage() for r in caplog.records]
    assert f"on_step 타임아웃: {BOT} (1/3)" in messages
    assert f"연속 타임아웃 한도 초과 — 봇 ERROR 전이: {BOT}" in messages


async def test_loop_restores_the_signal_overflow_logs(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.build(Overflow, Policy(0, True))
    rig.bot.config.interval_seconds = 0
    rig.bot._ctx.modify_order("ord-x", quantity=2.0)
    await asyncio.wait_for(rig.sup.ask(Desired.RUN, IntentReason.COMMAND), 2)
    await until(lambda: rig.of(BotErrorEvent) != [])
    messages = [r.getMessage() for r in caplog.records]
    limit = rig.bot.config.max_signals_per_step
    assert f"Signal 수 초과: {BOT} (60 > {limit}, 연속 1/3)" in messages
    assert f"Signal 수 초과 — 정정 액션 1건 버림: {BOT}" in messages


async def _broken_expire(bot_id: str, reason: str) -> list[StopOrder]:
    raise RuntimeError("expire boom")


@pytest.mark.parametrize("order_failed", [False, True])
async def test_cleanup_alert_puts_the_step_failures_on_the_next_line(
    rig: Rig, order_failed: bool
) -> None:
    """#3713: 정리 미완의 줄의 실패는 주문의 실패만, 단계의 실패는 다음 줄."""
    rig.build()
    await rig.running()
    await rig.seed("ord-1")
    if order_failed:
        rig.outcomes["ord-1"] = "failed"
    rig.stops.expire_for_bot = _broken_expire  # type: ignore[method-assign]
    reply = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    orders = int(order_failed)
    assert reply is not None
    assert reply.tally == Tally(cancelled=1 - orders, failed=orders, steps_failed=1)
    (note,) = rig.notes("봇 정리 미완 — 직접 확인 필요")
    assert note.message == (
        f"봇 `{BOT}`\n"
        f"미체결 주문 취소: {1 - orders}건 "
        f"(실패 {orders}건, 조회 실패 0건, 미완 0건)\n"
        "정리 단계 실패: 1건"
    )


async def test_stalled_delete_alert_puts_the_step_line_before_the_stall_line(
    rig: Rig,
) -> None:
    """#3713: 멈춘 삭제의 알림은 단계의 실패의 줄 뒤에 멈춤의 줄을 적는다."""
    rig.build()

    async def broken(bot_id: str) -> float:
        raise RuntimeError("release boom")

    rig.treasury.release_budget = broken  # type: ignore[method-assign]
    reply = await asyncio.wait_for(rig.sup.ask(Desired.DELETE, IntentReason.COMMAND), 2)
    assert reply is not None and not reply.ok
    assert rig.sup.state.stage is Stage.DELETE_STALLED
    (note,) = rig.notes("봇 정리 미완 — 직접 확인 필요")
    assert note.message == (
        f"봇 `{BOT}`\n"
        "미체결 주문 취소: 0건 (실패 0건, 조회 실패 0건, 미완 0건)\n"
        "정리 단계 실패: 1건\n"
        "삭제가 멈춤 — 다시 삭제하세요"
    )
