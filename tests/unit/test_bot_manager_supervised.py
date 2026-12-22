"""관리자의 새 길(감독자와 실행기)의 사례 (#3592).

운영은 이 길을 켠다(구조 테스트, #3654). 새 길의 관리자는 봇마다 감독자 하나와 실제
실행기 하나를 두고, 명령을 감독자의 의도로 넣는다. 결정의 칸(①–⑩, D1–D4, D6)마다
실제 ``EventBus``, SQLite DB, ``OrderTracker``, ``StopOrderManager``, Treasury 위에서
본다. 시간은 관리자에 주입한 가짜 시계뿐이다(감독자의 타이머와 실행기의 기다림).
"""

from __future__ import annotations

import ast
import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import polars as pl
import pytest

import ante.bot.manager as manager_module
from ante.account.models import TradingMode
from ante.approval.handlers import _exec_bot_stop_idempotent
from ante.bot import Bot, BotConfig, BotManager, BotStatus
from ante.bot.exceptions import (
    BotAlreadyExistsError,
    BotError,
    BotNotFoundError,
    BotStateConflict,
)
from ante.bot.lifecycle import (
    BOT_NOT_FOUND,
    SHUTDOWN_RUN_DEADLINE_SECONDS,
    SHUTDOWN_TOTAL_DEADLINE_SECONDS,
    STEP_DEADLINE_SECONDS,
    AccountSuspended,
    Desired,
    Event,
    Intent,
    IntentReason,
    LeaveOrdersToAccount,
    Lifecycle,
    Policy,
    Reason,
    Stage,
    StopStep,
    Tally,
    Transition,
    step,
)
from ante.bot.supervisor import EDIT_DEADLINE, BotSupervisor
from ante.broker.fill_scheduler import business_date_kst
from ante.core import Database, clock
from ante.eventbus import EventBus
from ante.eventbus.events import (
    AccountSuspendedEvent,
    BotErrorEvent,
    BotRestartExhaustedEvent,
    BotStartedEvent,
    BotStepCompletedEvent,
    BotStopEvent,
    BotStoppedEvent,
    ExternalSignalEvent,
    NotificationEvent,
    OrderCancelEvent,
    OrderFilledEvent,
    OrderRequestEvent,
    StopOrderExpiredEvent,
)
from ante.gateway.stop_order import StopOrderManager
from ante.main import _wire_bot_status_checkers
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    Signal,
    Strategy,
    StrategyContext,
    StrategyMeta,
)
from ante.strategy.registry import StrategyRegistry
from ante.trade.order_tracker import OrderTracker
from ante.treasury import Treasury
from ante.treasury.manager import TreasuryManager
from tests.unit._bot_supervisor_fakes import ParkedClock, stop_all_waiting, wait_closing

SRC = Path(__file__).resolve().parents[2] / "src" / "ante"
ACCT = "acc-test"
BOT = "bot-a"
OTHER = "bot-b"
RUN_TIMEOUT = 60.0
COOLDOWN = 13
RESET = COOLDOWN * 2
STOPPED_TITLE = "봇 중지"
CLEANUP_TITLE = "봇 정리 미완 — 직접 확인 필요"
CLOSED_TITLE = "봇 감독자 결함 — 닫힌 채 멈춤"


def _manager_calls() -> list[tuple[str, int, ast.Call]]:
    found = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else None
            if isinstance(func, ast.Attribute):
                name = func.attr
            if name == "BotManager":
                found.append((str(path.relative_to(SRC)), node.lineno, node))
    return found


def test_supervised_wired_in_production() -> None:
    """운영의 관리자를 만드는 두 자리는 길을 고르는 인자 없이 만든다(#3654, #3705)."""
    calls = _manager_calls()
    sites = sorted({path for path, _, _ in calls})
    assert sites == ["cli/commands/bot.py", "main.py"]
    for path, line, call in calls:
        given = [k.arg for k in call.keywords]
        assert "supervised" not in given, f"{path}:{line}"
        assert "trade_service" not in given, f"{path}:{line}"
        assert all(k.arg is not None for k in call.keywords), f"{path}:{line}"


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
    """전략의 콜백 횟수(테스트마다 비운다)."""

    starts = 0
    stops = 0
    steps = 0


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


class FailOnce(Idle):
    """첫 실행만 실패하고 그 뒤로는 쉰다."""

    async def on_step(self, context):
        Calls.steps += 1
        if Calls.steps == 1:
            raise RuntimeError("boom once")
        return await super().on_step(context)


class Overflow(Idle):
    """첫 스텝에 시그널 둘을 낸다(한도 하나)."""

    async def on_step(self, context):
        Calls.steps += 1
        if Calls.steps == 1:
            return [Signal(symbol="005930", side="buy", quantity=1.0)] * 2
        return await super().on_step(context)


class Buyer(Idle):
    """첫 스텝에 매수 시그널 하나를 낸다."""

    async def on_step(self, context):
        Calls.steps += 1
        if Calls.steps == 1:
            return [Signal(symbol="005930", side="buy", quantity=1.0)]
        return await super().on_step(context)


class FollowUp(Idle):
    async def on_fill(self, fill):
        return [Signal(symbol="005930", side="sell", quantity=1.0)]


Clock = ParkedClock


class GatedDb:
    """실제 DB 앞에 관문을 둔다: ``gates`` 가 있으면 삭제의 저장을 하나씩 막는다.

    ``by`` 는 접두어마다의 관문들이다(``gates`` 와 ``prefix`` 보다 먼저 본다).
    """

    def __init__(self, db: Database) -> None:
        self.db = db
        self.gates: list[asyncio.Event] = []
        self.by: dict[str, list[asyncio.Event]] = {}
        self.saving: list[str] = []
        self.prefix = "UPDATE bots SET status"
        self.stubborn = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.db, name)

    def _gate(self, sql: str) -> asyncio.Event | None:
        for prefix, gates in self.by.items():
            if gates and sql.lstrip().startswith(prefix):
                return gates.pop(0)
        if self.gates and sql.lstrip().startswith(self.prefix):
            return self.gates.pop(0)
        return None

    async def execute(self, sql: str, params: Any = ()) -> Any:
        gate = self._gate(sql)
        if gate is not None:
            self.saving.append(sql)
            while True:
                try:
                    await gate.wait()
                    break
                except asyncio.CancelledError:
                    if not self.stubborn or gate.is_set():
                        raise
        return await self.db.execute(sql, params)


class Rig:
    def __init__(self, db: Database, tmp_path: Path) -> None:
        self.db = db
        self.tmp_path = tmp_path
        self.bus = EventBus()
        self.clock = Clock()
        self.tracker = OrderTracker(db=db)
        self.stops = StopOrderManager(eventbus=self.bus)
        self.treasuries = TreasuryManager(db=db, eventbus=self.bus)
        self.gated = GatedDb(db)
        self.log: list[Any] = []
        self.cancel_gate: asyncio.Event | None = None
        self.cancel_seen: list[str] = []

    async def setup(self, **kwargs: Any) -> None:
        await self.tracker.initialize()
        self.stops.start()
        treasury = Treasury(
            db=self.db, eventbus=self.bus, account_id=ACCT, order_tracker=self.tracker
        )
        await treasury.initialize()
        await treasury.set_account_balance(10_000_000.0)
        self.treasury = treasury
        self.treasuries._treasuries[ACCT] = treasury
        self.manager = self.make(**kwargs)
        await self.manager.initialize()
        for kind in (
            BotStartedEvent,
            BotStoppedEvent,
            BotErrorEvent,
            BotRestartExhaustedEvent,
            BotStepCompletedEvent,
            NotificationEvent,
            OrderRequestEvent,
            StopOrderExpiredEvent,
            OrderCancelEvent,
        ):
            self.bus.subscribe(kind, self._record)
        self.bus.subscribe(OrderCancelEvent, self._cancel)

    def make(self, **kwargs: Any) -> BotManager:
        kwargs = {"sleep": self.clock.sleep, **kwargs}
        manager = BotManager(
            eventbus=self.bus,
            db=self.gated,  # type: ignore[arg-type]
            treasury_manager=self.treasuries,
            order_tracker=self.tracker,
            **kwargs,
        )
        manager.set_stop_order_manager(self.stops)
        return manager

    async def _record(self, event: object) -> None:
        self.log.append(event)

    async def _cancel(self, event: OrderCancelEvent) -> None:
        self.cancel_seen.append(event.order_id)
        if self.cancel_gate is not None:
            await self.cancel_gate.wait()
        await self.tracker.mark_terminal(event.order_id, "cancelled")

    def of(self, kind: type) -> list[Any]:
        return [e for e in self.log if isinstance(e, kind)]

    def notes(self, title: str) -> list[NotificationEvent]:
        return [e for e in self.of(NotificationEvent) if e.title == title]

    def sup(self, bot_id: str = BOT) -> BotSupervisor:
        return self.manager._supervisors[bot_id]

    async def create(
        self, strategy: type[Strategy] = Idle, bot_id: str = BOT, **config: Any
    ) -> Bot:
        ctx = StrategyContext(
            bot_id=bot_id,
            data_provider=FakeDataProvider(),
            portfolio=FakePortfolioView(),
            order_view=FakeOrderView(),
        )
        values = {
            "step_timeout_seconds": RUN_TIMEOUT,
            "restart_cooldown_seconds": COOLDOWN,
            "max_restart_attempts": 2,
            **config,
        }
        made = BotConfig(
            bot_id=bot_id, strategy_id=f"s-{bot_id}", account_id=ACCT, **values
        )
        return await self.manager.create_bot(made, strategy, ctx)

    async def start(self, bot_id: str = BOT) -> None:
        await asyncio.wait_for(self.manager.start_bot(bot_id), 5)
        await until(lambda: self.sup(bot_id).state.stage is Stage.RUNNING)

    async def seed(self, order_id: str, bot_id: str = BOT) -> None:
        await self.tracker.open(
            order_id=order_id,
            account_id=ACCT,
            bot_id=bot_id,
            strategy_id=f"s-{bot_id}",
            broker_order_id=f"bk-{order_id}",
            symbol="005930",
            side="buy",
            order_type="limit",
            ordered_qty=10,
            submitted_date=business_date_kst(clock.now(UTC)),
            order_price=10_000.0,
        )

    async def register_stop(self, bot_id: str = BOT) -> str:
        return await self.stops.register(
            order_id=f"req-{bot_id}",
            bot_id=bot_id,
            strategy_id=f"s-{bot_id}",
            symbol="005930",
            side="sell",
            quantity=5.0,
            order_type="stop",
            stop_price=9_000.0,
            account_id=ACCT,
        )

    async def shut(self) -> None:
        for strategy in Swallow.made:
            strategy.release.set()
        if self.cancel_gate is not None:
            self.cancel_gate.set()
        for gate in [
            *self.gated.gates,
            *(g for v in self.gated.by.values() for g in v),
        ]:
            gate.set()
        await stop_all_waiting(self.manager, self.clock)
        await turn()

    async def close(self) -> None:
        """정리하고, 정리가 실패해도 스탑 관리자와 DB를 닫는다."""
        try:
            if hasattr(self, "manager"):
                await self.shut()
        finally:
            try:
                await self.stops.stop()
            finally:
                await asyncio.wait_for(self.db.close(), 5.0)


class Raiser:
    """``raise_on`` 이 참인 사건에서 던지는 전이 함수."""

    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self.raise_on: Callable[[Event], bool] = lambda e: False

    def __call__(self, state: Lifecycle, event: Event, policy: Policy) -> Transition:
        if self.raise_on(event):
            raise RuntimeError("전이 함수의 가짜 결함")
        return step(state, event, policy)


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


def fill(bot_id: str = BOT) -> OrderFilledEvent:
    return OrderFilledEvent(
        order_id="o1",
        bot_id=bot_id,
        account_id=ACCT,
        symbol="005930",
        side="buy",
        quantity=1.0,
        price=100.0,
    )


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Calls.steps = 0
    Swallow.made = []


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    db = Database(str(tmp_path / "manager.db"))
    await db.connect()
    made = Rig(db, tmp_path)
    await made.setup()
    yield made
    await made.close()


class Counting:
    """생성 횟수를 세는 감싸개."""

    def __init__(self, real: type) -> None:
        self.real = real
        self.made = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.made += 1
        return self.real(*args, **kwargs)


async def test_supervisor_and_executor_are_made_only_on_the_new_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """인자 없이 만든 관리자는 새 길이다(감독자와 실행기를 하나씩 만든다)."""
    supervisors = Counting(manager_module.BotSupervisor)
    executors = Counting(manager_module.BotEffects)
    monkeypatch.setattr(manager_module, "BotSupervisor", supervisors)
    monkeypatch.setattr(manager_module, "BotEffects", executors)
    db = Database(str(tmp_path / "made.db"))
    await db.connect()
    made = Rig(db, tmp_path)
    try:
        await made.setup()
        bot = await made.create()
        assert (supervisors.made, executors.made) == (1, 1)
        assert "stop_reason" in bot.get_info()
    finally:
        await made.close()


async def test_1_start_while_running_succeeds_with_one_run(rig: Rig) -> None:
    bot = await rig.create()
    await rig.start()
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await asyncio.wait_for(rig.manager.resume_bot(BOT), 5)
    assert bot._run.number == 1
    assert Calls.starts == 1
    assert len(rig.of(BotStartedEvent)) == 1


async def test_1_stop_while_stopping_gets_the_same_reply(rig: Rig) -> None:
    await rig.create(Swallow)
    await rig.start()
    first = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    second = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: len(rig.sup().state.waiters) == 2)
    rig.clock.fire(RUN_TIMEOUT)
    a, b = await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert a == b
    assert a is not None and a.incomplete == 1


async def test_1_start_while_stopping_starts_after_the_stop(rig: Rig) -> None:
    bot = await rig.create(Swallow)
    await rig.start()
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    starting = asyncio.ensure_future(rig.manager.start_bot(BOT))
    await until(lambda: len(rig.sup().state.waiters) == 2)
    assert not starting.done()
    rig.clock.fire(RUN_TIMEOUT)
    await asyncio.wait_for(asyncio.gather(stopping, starting), 5)
    assert bot._run.number == 2
    assert bot.status is BotStatus.RUNNING


async def test_1_start_and_stop_after_delete_are_not_found(rig: Rig) -> None:
    await rig.create()
    await rig.start()
    supervisor = rig.sup()
    await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    with pytest.raises(BotNotFoundError):
        await rig.manager.start_bot(BOT)
    with pytest.raises(BotNotFoundError):
        await rig.manager.stop_bot(BOT)
    assert BOT not in rig.manager._supervisors
    assert BOT not in rig.manager._executors
    task = supervisor._task
    await until(lambda: task is not None and task.done(), 5)
    with pytest.raises(BotAlreadyExistsError):
        await rig.create()


async def test_1_update_while_running_is_a_state_conflict(rig: Rig) -> None:
    bot = await rig.create()
    await rig.start()
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(rig.manager.update_bot(BOT, name="새 이름"), 5)
    assert bot.config.name != "새 이름"


async def test_1_update_at_rest_runs_the_old_update_in_the_edit(rig: Rig) -> None:
    bot = await rig.create()
    updated = await asyncio.wait_for(rig.manager.update_bot(BOT, name="새 이름"), 5)
    assert updated is bot and bot.config.name == "새 이름"
    row = await rig.db.fetch_one("SELECT name FROM bots WHERE bot_id = ?", (BOT,))
    assert row is not None and row["name"] == "새 이름"


async def test_2_start_in_restart_wait_runs_at_once_and_clears(rig: Rig) -> None:
    bot = await rig.create(FailOnce)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    assert rig.sup().state.stage is Stage.RESTART_WAIT
    assert rig.manager.get_restart_count(BOT) == 1
    assert bot.error_message == "boom once"
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    assert rig.sup().state.stage is Stage.RUNNING
    assert rig.manager.get_restart_count(BOT) == 0
    assert bot.error_message is None
    assert len(rig.notes("봇 시작")) == 1
    assert rig.clock.live(COOLDOWN) == 0


async def test_2_restart_due_keeps_the_count(rig: Rig) -> None:
    await rig.create(FailOnce)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    rig.clock.fire(COOLDOWN)
    await until(lambda: rig.sup().state.stage is Stage.RUNNING)
    assert rig.manager.get_restart_count(BOT) == 1
    assert len(rig.notes("봇 시작")) == 1


async def test_3_signal_overflow_before_the_limit_is_only_a_step_event(
    rig: Rig,
) -> None:
    await rig.create(Overflow, max_signals_per_step=1)
    await rig.start()
    results = lambda: [e.result for e in rig.of(BotStepCompletedEvent)]  # noqa: E731
    await until(lambda: "signal_overflow" in results())
    assert rig.of(BotErrorEvent) == []
    assert rig.sup().state.stage is Stage.RUNNING


async def test_3_failure_goes_to_error_and_a_restart_timer(rig: Rig) -> None:
    bot = await rig.create(Failing)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    assert bot.status is BotStatus.ERROR
    assert len(rig.of(BotErrorEvent)) == 1
    assert [n.message for n in rig.notes("봇 에러")] == [f"봇 `{BOT}`\nboom"]


async def _exhaust(rig: Rig, fires: int) -> None:
    for _ in range(fires):
        await until(lambda: rig.clock.live(COOLDOWN) == 1)
        rig.clock.fire(COOLDOWN)
    await until(lambda: rig.sup().state.stage is Stage.IDLE)


def _tail(log: list[Any]) -> list[str]:
    """마지막 오류 이벤트부터의 이벤트의 종류(알림은 제목)."""
    last = max(i for i, e in enumerate(log) if isinstance(e, BotErrorEvent))
    return [
        e.title if isinstance(e, NotificationEvent) else type(e).__name__
        for e in log[last:]
        if not isinstance(e, BotStepCompletedEvent)
    ]


async def test_3_restart_exhausted_expires_and_cancels_then_stops(rig: Rig) -> None:
    bot = await rig.create(Failing)
    await rig.seed("ord-1")
    await rig.register_stop()
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await _exhaust(rig, 2)
    assert bot.status is BotStatus.STOPPED
    assert len(rig.of(BotRestartExhaustedEvent)) == 1
    assert [e.reason for e in rig.of(StopOrderExpiredEvent)] == ["bot_stopped"]
    assert rig.cancel_seen == ["ord-1"]
    assert rig.clock.live(COOLDOWN) == 0


async def test_9_auto_restart_off_failure_matches_the_exhaustion(
    rig: Rig, tmp_path: Path
) -> None:
    await rig.create(Failing, auto_restart=False)
    await rig.seed("ord-1")
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.sup().state.stage is Stage.IDLE)
    off = _tail(rig.log)
    rig.log.clear()
    await rig.create(Failing, bot_id=OTHER)
    await rig.seed("ord-2", bot_id=OTHER)
    await asyncio.wait_for(rig.manager.start_bot(OTHER), 5)
    for _ in range(2):
        await until(lambda: rig.clock.live(COOLDOWN) == 1)
        rig.clock.fire(COOLDOWN)
    await until(lambda: rig.sup(OTHER).state.stage is Stage.IDLE)
    assert off == _tail(rig.log)
    assert "BotRestartExhaustedEvent" in off and "BotStoppedEvent" in off


async def test_4_restore_bots_runs_nothing_and_shows_created(
    rig: Rig, tmp_path: Path
) -> None:
    source = tmp_path / "probe.py"
    source.write_text(
        "from ante.strategy import Strategy, StrategyMeta\n\n\n"
        "class Probe(Strategy):\n"
        "    meta = StrategyMeta(name='probe', version='1.0.0', description='p')\n\n"
        "    async def on_step(self, context):\n"
        "        return []\n",
        "utf-8",
    )
    registry = StrategyRegistry(rig.db)
    await registry.initialize()
    record = await registry.register(
        source, StrategyMeta(name="probe", version="1.0.0", description="p")
    )
    config = BotConfig(bot_id=BOT, strategy_id=record.strategy_id, account_id=ACCT)
    await rig.manager._save_bot_config(config)

    class Factory:
        _virtual_executor = None

        def create(self, config: BotConfig) -> StrategyContext:
            return StrategyContext(
                bot_id=config.bot_id,
                data_provider=FakeDataProvider(),
                portfolio=FakePortfolioView(),
                order_view=FakeOrderView(),
            )

    restored = rig.make(context_factory=Factory())
    await restored.initialize()
    assert await restored.restore_bots() == 1
    bot = restored.get_bot(BOT)
    assert bot is not None and bot.status is BotStatus.CREATED
    await turn()
    assert bot._run.number == 0 and bot._run.task is None
    assert restored._supervisors[BOT].state.stage is Stage.IDLE
    assert rig.of(BotStartedEvent) == []
    await asyncio.wait_for(restored.stop_all(), 5)


async def test_5_swallowed_cancel_moves_on_after_the_run_deadline(rig: Rig) -> None:
    bot = await rig.create(Swallow)
    await rig.start()
    run = bot._run
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    assert rig.sup().state.step is StopStep.END_RUN
    rig.clock.fire(RUN_TIMEOUT)
    await asyncio.wait_for(stopping, 5)
    assert bot.status is BotStatus.STOPPED
    assert run.task is not None and not run.task.done()
    Swallow.made[0].release.set()
    await until(run.task.done)
    assert rig.of(OrderRequestEvent) == []


async def test_6_stop_returns_the_tally_and_the_expired_stops(rig: Rig) -> None:
    await rig.create()
    await rig.start()
    await rig.seed("ord-1")
    stop = await rig.register_stop()
    cleanup = await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed, cleanup.incomplete) == (1, 0, 0)
    assert [o.stop_order_id for o in cleanup.stop_orders] == [stop]
    [note] = rig.notes(STOPPED_TITLE)
    lines = [f"봇 `{BOT}` 중지 완료", *cleanup.summary_lines()]
    assert note.message == "\n".join(lines)
    assert rig.notes(CLEANUP_TITLE) == []


@pytest.mark.deadline_fact("step", "기한이 지난 단계를 버리는 것을 시험한다")
async def test_d2_d4_step_deadline_counts_incomplete_and_ignores_the_late_end(
    rig: Rig,
) -> None:
    await rig.create()
    await rig.start()
    await rig.seed("ord-1")
    rig.cancel_gate = asyncio.Event()
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(
        lambda: rig.cancel_seen != [] and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
    )
    assert rig.sup().state.step is StopStep.CANCEL_ORDERS
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    cleanup = await asyncio.wait_for(stopping, 5)
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.incomplete) == (0, 1)
    assert len(rig.notes(CLEANUP_TITLE)) == 1
    executor = rig.manager._executors[BOT]
    assert len(executor.orphans) == 1
    rig.cancel_gate.set()
    await until(lambda: executor.orphans == frozenset())
    assert rig.sup().state.tally.incomplete == 1
    assert rig.sup().state.stage is Stage.IDLE


async def test_d3_delete_returns_the_same_shape_of_tally(rig: Rig) -> None:
    await rig.create()
    await rig.start()
    await rig.seed("ord-1")
    stop = await rig.register_stop()
    cleanup = await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed, cleanup.incomplete) == (1, 0, 0)
    assert [o.stop_order_id for o in cleanup.stop_orders] == [stop]
    assert rig.manager.get_bot(BOT) is None
    row = await rig.db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (BOT,))
    assert row is not None and row["status"] == "deleted"


async def test_7_on_stop_once_per_run_on_each_ending(rig: Rig) -> None:
    await rig.create()
    await rig.start()
    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert Calls.stops == 1
    await rig.start()
    await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    assert Calls.stops == 2
    await rig.create(Failing, bot_id=OTHER, auto_restart=False)
    await asyncio.wait_for(rig.manager.start_bot(OTHER), 5)
    await until(lambda: rig.sup(OTHER).state.stage is Stage.IDLE)
    assert Calls.stops == 3


async def test_7_on_stop_once_when_the_run_is_given_up(rig: Rig) -> None:
    bot = await rig.create(Swallow)
    await rig.start()
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    rig.clock.fire(RUN_TIMEOUT)
    await asyncio.wait_for(stopping, 5)
    assert Calls.stops == 1
    Swallow.made[0].release.set()
    assert bot._run.task is not None
    await until(bot._run.task.done)
    assert Calls.stops == 1


async def test_10_stop_after_start_while_stopping_refuses_the_start(
    rig: Rig,
) -> None:
    await rig.create(Swallow)
    await rig.start()
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    starting = asyncio.ensure_future(rig.manager.start_bot(BOT))
    await until(lambda: len(rig.sup().state.waiters) == 2)
    again = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(starting, 5)
    rig.clock.fire(RUN_TIMEOUT)
    await asyncio.wait_for(asyncio.gather(stopping, again), 5)
    assert rig.sup().state.stage is Stage.IDLE


async def test_10_delete_after_start_while_stopping_is_not_found(rig: Rig) -> None:
    await rig.create(Swallow)
    await rig.start()
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    starting = asyncio.ensure_future(rig.manager.start_bot(BOT))
    await until(lambda: len(rig.sup().state.waiters) == 2)
    deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(starting, 5)
    rig.clock.fire(RUN_TIMEOUT)
    await asyncio.wait_for(asyncio.gather(stopping, deleting), 5)
    assert rig.manager.get_bot(BOT) is None


async def test_d1_transition_failure_closes_once_and_refuses_after(rig: Rig) -> None:
    bot = await rig.create()
    await rig.start()
    run = bot._run
    raiser = Raiser(bot)
    raiser.raise_on = lambda e: isinstance(e, Intent) and e.desired is Desired.STOP
    rig.sup()._transition = raiser
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    await until(lambda: rig.notes(CLOSED_TITLE) != [])
    assert run.orders_closed
    assert Calls.stops == 1
    assert len(rig.notes(CLOSED_TITLE)) == 1
    assert bot.status is BotStatus.ERROR
    assert rig.sup().state.stage is Stage.RUNNING
    assert rig.clock.live(COOLDOWN) == 0
    for call in (
        rig.manager.start_bot(BOT),
        rig.manager.stop_bot(BOT),
        rig.manager.delete_bot(BOT),
        rig.manager.update_bot(BOT, name="x"),
        rig.manager.change_strategy(BOT, "s-x"),
    ):
        with pytest.raises(BotStateConflict):
            await asyncio.wait_for(call, 5)


async def test_follow_up_order_is_dropped_while_a_stop_is_pending(rig: Rig) -> None:
    bot = await rig.create(FollowUp)
    await rig.start()
    await bot.on_order_filled(fill())
    assert len(rig.of(OrderRequestEvent)) == 1
    rig.sup().put(Intent(Desired.STOP, IntentReason.COMMAND, None))
    await bot.on_order_filled(
        OrderFilledEvent(
            order_id="o2",
            bot_id=BOT,
            account_id=ACCT,
            symbol="005930",
            side="buy",
            quantity=1.0,
            price=100.0,
        )
    )
    assert len(rig.of(OrderRequestEvent)) == 1


async def test_bot_a_run_asks_bot_b_to_stop_without_waiting(rig: Rig) -> None:
    await rig.create(Swallow, bot_id=OTHER)
    await rig.start(OTHER)
    returned: list[str] = []

    async def rule(event: OrderRequestEvent) -> None:
        if event.bot_id != BOT:
            return
        await rig.bus.publish(BotStopEvent(account_id=ACCT, bot_id=OTHER))
        returned.append(event.bot_id)

    rig.bus.subscribe(OrderRequestEvent, rule)
    await rig.create(Buyer)
    await rig.start()
    await until(lambda: returned == [BOT], seconds=5.0)
    await until(lambda: rig.sup(OTHER).state.stage is Stage.STOPPING)
    assert rig.sup(OTHER).state.step is StopStep.END_RUN


async def test_rule_stop_outside_a_supervisor_waits_for_the_stop(rig: Rig) -> None:
    await rig.create()
    await rig.start()
    await asyncio.wait_for(
        rig.bus.publish(BotStopEvent(account_id=ACCT, bot_id=BOT)), 5
    )
    assert rig.sup().state.stage is Stage.IDLE
    assert rig.sup().state.reason.value == "rule_engine"


async def test_reclaim_runs_once_and_returns_the_budget_once(rig: Rig) -> None:
    await rig.treasury.allocate(BOT, 1_000_000.0)
    await rig.treasury.reserve_for_order(BOT, "ord-closed", 50_000.0)
    budget = rig.treasury.get_budget(BOT)
    assert budget is not None
    before = budget.available
    reclaimed: list[str] = []
    reclaim = rig.treasury.reclaim_bot_reservations

    async def _counted(bot_id: str) -> None:
        reclaimed.append(bot_id)
        await reclaim(bot_id)

    rig.treasury.reclaim_bot_reservations = _counted  # type: ignore[method-assign]
    await rig.create()
    await rig.start()
    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert reclaimed == [BOT]
    budget = rig.treasury.get_budget(BOT)
    assert budget is not None
    assert (budget.available, budget.reserved) == (before + 50_000.0, 0.0)
    rows = await rig.db.fetch_all(
        "SELECT amount FROM treasury_transactions"
        " WHERE transaction_type = 'bot_stopped_release'"
    )
    assert [r["amount"] for r in rows] == [50_000.0]
    assert len(rig.of(BotStoppedEvent)) == 1


async def test_new_path_subscribes_the_stop_request_and_account_events_only(
    rig: Rig,
) -> None:
    await rig.create()
    await rig.start()
    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert len(rig.notes(STOPPED_TITLE)) == 1
    assert len(rig.notes("봇 시작")) == 1
    subscribed = {
        kind.__name__
        for kind, handlers in rig.bus._handlers.items()
        if any(getattr(h, "__self__", None) is rig.manager for _, h in handlers)
    }
    assert subscribed == {
        "BotStopEvent",
        "AccountSuspendedEvent",
        "AccountActivatedEvent",
    }


@pytest.mark.deadline_fact(
    "cap", "종료의 상한이 끝나지 않는 실행을 두고 돌아오는 것을 시험한다"
)
async def test_d6_shutdown_gives_up_the_run_and_returns_within_the_total(
    rig: Rig,
) -> None:
    """종료: 실행 끝냄 5초, 전체 10초 — 바깥 30초 가운데 봇들의 몫."""
    bot = await rig.create(Swallow)
    await rig.start()
    await rig.seed("ord-1")
    run = bot._run
    closing = asyncio.ensure_future(rig.manager.stop_all())
    await until(lambda: rig.clock.live(SHUTDOWN_RUN_DEADLINE_SECONDS) == 1)
    rig.clock.fire(SHUTDOWN_RUN_DEADLINE_SECONDS)
    await until(lambda: rig.clock.live(SHUTDOWN_TOTAL_DEADLINE_SECONDS) == 2)
    assert not closing.done()
    assert run.task is not None and not run.task.done()
    rig.clock.fire(SHUTDOWN_TOTAL_DEADLINE_SECONDS)
    await asyncio.wait_for(closing, 5)
    assert rig.cancel_seen == []
    assert Calls.stops == 1


@pytest.mark.deadline_fact("cap", "종료의 상한이 매달린 정리를 끊는 것을 시험한다")
@pytest.mark.deadline_fact("step", "상한이 끊은 정리에 남은 단계나 편집이 버려진다")
async def test_d6_total_deadline_cuts_a_hanging_step_of_the_shutdown(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """종료의 정리 단계(30초 기한)가 매달려도 전체 10초에서 끊고 돌아온다."""
    gate = asyncio.Event()
    hanging: list[str] = []

    async def hang(bot_id: str) -> None:
        hanging.append(bot_id)
        await gate.wait()

    monkeypatch.setattr(rig.treasury, "reclaim_bot_reservations", hang)
    await rig.create()
    await rig.start()
    closing = asyncio.ensure_future(rig.manager.stop_all())
    await until(lambda: hanging != [] and rig.clock.live(STEP_DEADLINE_SECONDS) == 1)
    assert rig.sup().state.step is StopStep.RECLAIM
    rig.clock.fire(SHUTDOWN_TOTAL_DEADLINE_SECONDS)
    executor = rig.manager._executors[BOT]
    await asyncio.wait_for(closing, 5)
    await until(lambda: executor.orphans == frozenset())


@pytest.mark.deadline_fact("step", "기한이 지난 단계를 버리는 것을 시험한다")
async def test_d6_abandoned_db_task_ends_before_stop_all_returns(rig: Rig) -> None:
    await rig.create()
    rig.gated.gates.append(asyncio.Event())
    with pytest.raises(BotStateConflict):
        deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        await until(
            lambda: (
                rig.gated.saving != [] and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
            )
        )
        rig.clock.fire(STEP_DEADLINE_SECONDS)
        await asyncio.wait_for(deleting, 5)
    executor = rig.manager._executors[BOT]
    [orphan] = executor.orphans
    assert rig.sup().state.stage is Stage.DELETE_STALLED
    await asyncio.wait_for(rig.manager.stop_all(), 5)
    assert orphan.done()
    assert executor.orphans == frozenset()


async def test_d6_stop_all_with_no_bots_returns_at_once(rig: Rig) -> None:
    await asyncio.wait_for(rig.manager.stop_all(), 5)


async def test_edit_in_restart_wait_is_refused(rig: Rig) -> None:
    """결정: 재시작 대기(표시 ERROR)의 설정 수정은 거부된다(옛 길은 받는다)."""
    await rig.create(FailOnce)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(rig.manager.update_bot(BOT, name="x"), 5)


async def _abandon_lookup(rig: Rig) -> asyncio.Event:
    """열린 주문 조회를 막은 정지의 취소 단계를 기한으로 버리고 그 관문을 낸다."""
    gate = asyncio.Event()
    waiting: list[str] = []
    lookup = rig.tracker.get_open_orders

    async def slow(account_id: str) -> list[Any]:
        waiting.append(account_id)
        await gate.wait()
        return await lookup(account_id)

    rig.tracker.get_open_orders = slow  # type: ignore[method-assign]
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: waiting != [] and rig.clock.live(STEP_DEADLINE_SECONDS) == 1)
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    await asyncio.wait_for(stopping, 5)
    rig.tracker.get_open_orders = lookup  # type: ignore[method-assign]
    return gate


def _orphan(rig: Rig) -> asyncio.Task[Any]:
    [orphan] = rig.manager._executors[BOT].orphans
    return orphan


@pytest.mark.deadline_fact("step", "기한을 넘겨 버린 단계가 늦게 끝나는 것을 시험한다")
async def test_late_abandoned_cancel_cancels_nothing_after_the_next_run_starts(
    rig: Rig,
) -> None:
    """결정: 버린 취소 단계가 늦게 끝나도 다음 실행이 시작됐으면 취소하지 않는다."""
    await rig.create()
    await rig.start()
    gate = await _abandon_lookup(rig)
    await rig.start()
    await rig.seed("ord-next")
    orphan = _orphan(rig)
    gate.set()
    await until(orphan.done)
    assert rig.cancel_seen == []
    assert rig.sup().state.stage is Stage.RUNNING


@pytest.mark.deadline_fact("step", "기한을 넘겨 버린 단계가 늦게 끝나는 것을 시험한다")
async def test_late_abandoned_cancel_runs_to_the_end_while_the_bot_stays_stopped(
    rig: Rig,
) -> None:
    await rig.create()
    await rig.start()
    await rig.seed("ord-1")
    gate = await _abandon_lookup(rig)
    orphan = _orphan(rig)
    gate.set()
    await until(orphan.done)
    assert rig.cancel_seen == ["ord-1"]
    assert rig.sup().state.stage is Stage.IDLE


@pytest.mark.deadline_fact("step", "기한을 넘겨 버린 단계가 늦게 끝나는 것을 시험한다")
async def test_late_cancel_stuck_at_a_request_asks_no_more_after_the_next_run(
    rig: Rig,
) -> None:
    """첫 요청이 발행에서 멈춘 채 버려진 뒤 다시 시작하면 둘째 주문을 내지 않는다."""
    await rig.create()
    await rig.start()
    await rig.seed("ord-1")
    await rig.seed("ord-2")
    rig.cancel_gate = asyncio.Event()
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(
        lambda: rig.cancel_seen != [] and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
    )
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    await asyncio.wait_for(stopping, 5)
    await rig.start()
    orphan = _orphan(rig)
    rig.cancel_gate.set()
    await until(orphan.done)
    assert len(rig.cancel_seen) == 1


@pytest.mark.deadline_fact("step", "기한을 넘겨 버린 단계가 늦게 끝나는 것을 시험한다")
async def test_late_cancel_stuck_at_the_recheck_sends_nothing_after_the_next_run(
    rig: Rig,
) -> None:
    """재확인 조회가 멈춘 채 버려진 뒤 다시 시작하면 취소 요청을 내지 않는다."""
    await rig.create()
    await rig.start()
    await rig.seed("ord-1")
    gate = asyncio.Event()
    held: list[str] = []
    get = rig.tracker.get

    async def slow(order_id: str) -> Any:
        if not held:
            held.append(order_id)
            await gate.wait()
        return await get(order_id)

    rig.tracker.get = slow  # type: ignore[method-assign]
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: held != [] and rig.clock.live(STEP_DEADLINE_SECONDS) == 1)
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    await asyncio.wait_for(stopping, 5)
    await rig.start()
    orphan = _orphan(rig)
    gate.set()
    await until(orphan.done)
    assert rig.cancel_seen == []
    assert rig.of(OrderCancelEvent) == []


@pytest.mark.deadline_fact("cap", "취소를 삼키는 전략이라 종료의 상한이 사실이다")
async def test_shutdown_during_a_command_stop_still_cancels(
    rig: Rig,
) -> None:
    """결정: 명령의 정지 중에 종료를 만나도 남은 단계(주문 취소)를 밟는다."""
    await rig.create(Swallow)
    await rig.start()
    await rig.seed("ord-1")
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    closing = asyncio.ensure_future(rig.manager.stop_all())
    await until(lambda: rig.sup().state.shutting_down)
    rig.clock.fire(RUN_TIMEOUT)
    await asyncio.wait_for(stopping, 5)
    assert rig.cancel_seen == ["ord-1"]
    await until(lambda: rig.clock.live(SHUTDOWN_TOTAL_DEADLINE_SECONDS) == 2)
    rig.clock.fire_cap()
    await wait_closing(closing, rig.clock)


async def _stuck_edit(rig: Rig) -> tuple[asyncio.Future[Any], asyncio.Event]:
    """설정 수정의 저장이 멈추고 취소를 삼키는 편집 구간을 띄운다."""
    rig.gated.prefix = "INSERT INTO bots"
    rig.gated.stubborn = True
    gate = asyncio.Event()
    rig.gated.gates.append(gate)
    editing = asyncio.ensure_future(rig.manager.update_bot(BOT, name="x"))
    await until(lambda: rig.gated.saving != [])
    return editing, gate


@pytest.mark.deadline_fact("cap", "종료의 상한이 매달린 정리를 끊는 것을 시험한다")
@pytest.mark.deadline_fact("step", "상한이 끊은 정리에 남은 단계나 편집이 버려진다")
async def test_d6_stop_all_returns_within_the_total_even_if_an_edit_is_stuck(
    rig: Rig,
) -> None:
    """편집의 저장이 멈춰 취소를 삼켜도 전체 상한 안에 닫힌 코드로 답하고 돌아온다."""
    await rig.create()
    editing, gate = await _stuck_edit(rig)
    closing = asyncio.ensure_future(rig.manager.stop_all())
    await until(lambda: rig.clock.live(SHUTDOWN_TOTAL_DEADLINE_SECONDS) == 1)
    rig.clock.fire(SHUTDOWN_TOTAL_DEADLINE_SECONDS)
    await asyncio.wait_for(closing, 5)
    await until(editing.done)
    with pytest.raises(BotError, match="서비스가 종료 중"):
        editing.result()
    orphan = _orphan(rig)
    assert not orphan.done()
    gate.set()
    await until(orphan.done)


def _deadline_note(bot_id: str = BOT) -> str:
    return f"편집이 기한 30초를 넘김 — 반영 여부 확인 필요: {bot_id}"


async def _gated_edit(rig: Rig) -> tuple[asyncio.Future[Any], asyncio.Event]:
    """설정 수정의 저장을 관문으로 막은 편집 구간을 띄운다."""
    rig.gated.prefix = "INSERT INTO bots"
    gate = asyncio.Event()
    rig.gated.gates.append(gate)
    editing = asyncio.ensure_future(rig.manager.update_bot(BOT, name="x"))
    await until(lambda: rig.gated.saving != [])
    return editing, gate


@pytest.mark.deadline_fact(
    "step", "멈춘 편집이 기한을 넘겨 실행기에 넘겨지는 것을 시험한다"
)
async def test_stuck_edit_times_out_and_the_stop_proceeds(rig: Rig) -> None:
    """결정: 편집이 30초를 넘기면 기한의 실패로 답하고 뒤의 정지가 진행된다."""
    await rig.create()
    editing, gate = await _gated_edit(rig)
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: rig.clock.live(STEP_DEADLINE_SECONDS) == 1)
    assert not stopping.done()
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    with pytest.raises(BotStateConflict) as refused:
        await asyncio.wait_for(editing, 5)
    assert str(refused.value) == _deadline_note()
    await asyncio.wait_for(stopping, 5)
    assert not gate.is_set()
    with pytest.raises(BotStateConflict) as again:
        await asyncio.wait_for(rig.manager.update_bot(BOT, name="y"), 5)
    assert str(again.value) != _deadline_note()
    executor = rig.manager._executors[BOT]
    assert len(executor.orphans) == 1
    gate.set()
    await until(lambda: executor.orphans == frozenset())


@pytest.mark.deadline_fact(
    "step", "멈춘 편집이 기한을 넘겨 실행기에 넘겨지는 것을 시험한다"
)
async def test_stuck_edit_does_not_hold_the_start(rig: Rig) -> None:
    await rig.create()
    editing, gate = await _gated_edit(rig)
    await until(lambda: rig.clock.live(STEP_DEADLINE_SECONDS) == 1)
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(editing, 5)
    await rig.start()
    orphan = _orphan(rig)
    gate.set()
    await until(orphan.done)


class Keys:
    """시그널 키 관리자의 가짜: 폐기와 재발급을 기록한다."""

    def __init__(self) -> None:
        self.revoked: list[str] = []
        self.rotated: list[str] = []

    async def generate(self, bot_id: str) -> str:
        return f"key-{bot_id}"

    async def revoke(self, bot_id: str) -> bool:
        self.revoked.append(bot_id)
        return True

    async def rotate(self, bot_id: str) -> str:
        self.rotated.append(bot_id)
        return f"key-{bot_id}-2"


class Receiving(Swallow):
    meta = StrategyMeta(
        name="receiving",
        version="1.0.0",
        description="test",
        accepts_external_signals=True,
    )


@pytest.mark.deadline_fact(
    "step", "멈춘 편집이 기한을 넘겨 실행기에 넘겨지는 것을 시험한다"
)
async def test_late_budget_edit_after_the_delete_refund_writes_no_budget(
    rig: Rig,
) -> None:
    """기한으로 버린 예산 편집이 삭제의 환수 뒤에 깨어나도 예산을 다시 만들지 않는다.

    막는 것은 자금 관리의 거부다 — 운영의 조립과 같은 상태 확인 콜백을 잇는다.
    """
    _wire_bot_status_checkers(rig.treasuries, rig.manager)
    await rig.create()
    saving = asyncio.Event()
    rig.gated.by["INSERT INTO bots"] = [saving]
    editing = asyncio.ensure_future(
        rig.manager.update_bot(BOT, name="x", budget=500_000.0)
    )
    await until(lambda: rig.gated.saving != [])
    await until(lambda: rig.clock.live(STEP_DEADLINE_SECONDS) == 1)
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(editing, 5)
    orphan = _orphan(rig)
    deleted = asyncio.Event()
    rig.gated.by["UPDATE bots SET status"] = [deleted]
    deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
    await until(lambda: len(rig.gated.saving) == 2)
    assert rig.sup().state.stage is Stage.DELETING
    saving.set()
    await until(orphan.done)
    assert BOT not in rig.treasury._budgets
    rows = await rig.db.fetch_all(
        "SELECT bot_id FROM bot_budgets WHERE bot_id = ?", (BOT,)
    )
    assert rows == []
    deleted.set()
    await asyncio.wait_for(deleting, 5)


async def test_rotate_signal_key_while_a_running_bot_is_deleted_is_not_found(
    rig: Rig,
) -> None:
    keys = Keys()
    rig.manager._signal_key_manager = keys  # type: ignore[assignment]
    await rig.create(Receiving)
    await rig.start()
    deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    state = rig.sup().state
    assert (state.stage, state.desired) == (Stage.STOPPING, Desired.DELETE)
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(rig.manager.rotate_signal_key(BOT), 5)
    assert keys.rotated == []
    rig.clock.fire(RUN_TIMEOUT)
    await asyncio.wait_for(deleting, 5)


@pytest.mark.deadline_fact("cap", "종료의 상한이 매달린 정리를 끊는 것을 시험한다")
@pytest.mark.deadline_fact("step", "상한이 끊은 정리에 남은 단계나 편집이 버려진다")
async def test_close_cancels_the_step_even_if_the_supervisor_swallows_the_cancel(
    rig: Rig,
) -> None:
    """종료는 감독자의 닫기를 기다리지 않고 실행기를 닫는다(버린 단계가 취소된다)."""
    await rig.create()
    await rig.start()
    await rig.seed("ord-1")
    rig.cancel_gate = asyncio.Event()
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: rig.cancel_seen != [])
    supervisor = rig.sup()
    assert supervisor._step is not None
    step_task = supervisor._step[2]
    executor = rig.manager._executors[BOT]
    real = executor.apply
    hold = asyncio.Event()
    entered: list[object] = []

    async def apply(effect: Any) -> None:
        if isinstance(effect, LeaveOrdersToAccount):
            entered.append(effect)
            try:
                await hold.wait()
            except asyncio.CancelledError:
                await hold.wait()
        await real(effect)

    executor.apply = apply  # type: ignore[method-assign]
    supervisor.put(AccountSuspended())
    await until(lambda: entered != [])
    closing = asyncio.ensure_future(rig.manager.stop_all())
    await until(lambda: rig.clock.live(SHUTDOWN_TOTAL_DEADLINE_SECONDS) == 1)
    rig.clock.fire(SHUTDOWN_TOTAL_DEADLINE_SECONDS)
    await asyncio.wait_for(closing, 5)
    await until(step_task.done)
    assert step_task.cancelled()
    hold.set()
    assert supervisor._task is not None
    supervisor._task.cancel()
    await until(stopping.done)
    with pytest.raises(BotError):
        stopping.result()


async def test_assign_strategy_inside_a_supervisor_is_refused_without_effect(
    rig: Rig, tmp_path: Path
) -> None:
    """결정: 감독자의 문맥 안의 전략 배정은 정지도 키의 폐기도 없이 충돌로 답한다."""
    keys = Keys()
    rig.manager._signal_key_manager = keys  # type: ignore[assignment]
    source = tmp_path / "next.py"
    source.write_text(
        "from ante.strategy import Strategy, StrategyMeta\n\n\n"
        "class Next(Strategy):\n"
        "    meta = StrategyMeta(\n"
        "        name='next', version='1.0.0', description='n',\n"
        "        accepts_external_signals=True,\n"
        "    )\n\n"
        "    async def on_step(self, context):\n"
        "        return []\n",
        "utf-8",
    )
    registry = StrategyRegistry(rig.db)
    await registry.initialize()
    record = await registry.register(
        source,
        StrategyMeta(
            name="next",
            version="1.0.0",
            description="n",
            accepts_external_signals=True,
        ),
    )
    outcome: list[BaseException | None] = []

    async def rule(event: OrderRequestEvent) -> None:
        try:
            await rig.manager.assign_strategy(BOT, record.strategy_id)
        except BaseException as e:
            outcome.append(e)
            raise
        outcome.append(None)

    rig.bus.subscribe(OrderRequestEvent, rule)
    bot = await rig.create(Buyer)
    await rig.start()
    await until(lambda: outcome != [])
    assert isinstance(outcome[0], BotStateConflict)
    await asyncio.wait_for(rig.sup().join(), 5)
    assert rig.sup().state.stage is Stage.RUNNING
    assert rig.sup().handled == 1
    assert bot.config.strategy_id == f"s-{BOT}"
    assert keys.revoked == []


async def test_retire_answers_an_intent_left_in_the_queue_as_not_found(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = await rig.create()
    supervisor = rig.sup()
    left: list[Any] = []
    retire = rig.manager._retire

    def ask_then_retire(bot_id: str, held: BotSupervisor) -> None:
        left.append(supervisor.put(Intent(Desired.RUN, IntentReason.COMMAND, "left")))
        retire(bot_id, held)

    monkeypatch.setattr(rig.manager, "_retire", ask_then_retire)
    assert await asyncio.wait_for(rig.manager.delete_bot(BOT), 5) is not None
    assert BOT not in rig.manager._supervisors
    [future] = left
    assert future is not None
    await asyncio.wait_for(future, 5)
    with pytest.raises(BotNotFoundError):
        rig.manager._answered(bot, future.result())
    await asyncio.wait_for(asyncio.shield(rig.manager._closes[supervisor]), 5)
    closed = supervisor.put(Intent(Desired.STOP, IntentReason.COMMAND, "closed"))
    assert closed is not None and closed.done()
    assert closed.result().code == BOT_NOT_FOUND
    with pytest.raises(BotNotFoundError):
        rig.manager._answered(bot, closed.result())


# ── #3658: 전환 전 준비 — 예산 갱신이 저장을 기다리는 동안의 삭제 ──


class Recorder:
    """같은 DB의 ``execute`` 와 ``transaction`` 에 들어온 차례대로 SQL을 적는다."""

    def __init__(self, db: Database) -> None:
        self.sql: list[str] = []
        execute, transaction = db.execute, db.transaction

        async def recorded(sql: str, params: Any = ()) -> None:
            self.sql.append(" ".join(sql.split()))
            await execute(sql, params)

        def entered() -> Any:
            self.sql.append("TRANSACTION")
            return transaction()

        db.execute = recorded  # type: ignore[method-assign]
        db.transaction = entered  # type: ignore[method-assign]

    def first(self, prefix: str) -> int:
        return next(i for i, s in enumerate(self.sql) if s.startswith(prefix))


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("target", [800_000.0, 100_000.0])
@pytest.mark.deadline_fact(
    "step", "멈춘 삭제의 단계가 기한을 넘겨 버려지는 것을 시험한다"
)
async def test_budget_update_waiting_for_the_write_then_delete_keeps_the_money(
    rig: Rig, live: bool, target: float
) -> None:
    """확인: 예산 갱신의 저장이 쓰기 잠금의 줄에 선 동안 삭제돼도 돈이 맞다."""
    if live:
        treasury = Treasury(
            db=rig.db,
            eventbus=rig.bus,
            account_id=ACCT,
            order_tracker=rig.tracker,
            trading_mode=TradingMode.LIVE,
        )
        await treasury.initialize()
        await treasury.set_account_balance(10_000_000.0)
        rig.treasury = treasury
        rig.treasuries._treasuries[ACCT] = treasury
    treasury = rig.treasury
    await rig.create()
    await asyncio.wait_for(rig.manager.update_bot(BOT, budget=300_000.0), 5)
    before = treasury.unallocated + treasury._budgets[BOT].allocated
    recorder = Recorder(rig.db)
    lock = rig.db._write_lock
    real = rig.manager._save_bot_config
    held: list[bool] = []

    async def save(config: BotConfig) -> None:
        await real(config)
        if not held:
            held.append(True)
            await lock.acquire()

    rig.manager._save_bot_config = save  # type: ignore[method-assign]
    releasing: list[str] = []
    release = treasury.release_budget

    async def counted_release(bot_id: str) -> float:
        releasing.append(bot_id)
        return await release(bot_id)

    treasury.release_budget = counted_release  # type: ignore[method-assign]
    try:
        editing = asyncio.ensure_future(rig.manager.update_bot(BOT, budget=target))
        await until(
            lambda: (
                held != []
                and any(s.startswith("INSERT INTO bot_budgets") for s in recorder.sql)
                and BOT in treasury._budgets
                and treasury._budgets[BOT].allocated == target
            )
        )
        budget = treasury._budgets[BOT]
        credit = budget.available + budget.reserved if live else budget.allocated
        expected = treasury.unallocated + credit
        await until(lambda: rig.clock.live(STEP_DEADLINE_SECONDS) == 1)
        rig.clock.fire(STEP_DEADLINE_SECONDS)
        with pytest.raises(BotStateConflict):
            await asyncio.wait_for(editing, 5)
        orphan = _orphan(rig)
        mark = len(recorder.sql)
        deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        await until(lambda: len(recorder.sql) > mark or releasing != [])
    finally:
        if lock.locked():
            lock.release()
    await asyncio.wait_for(deleting, 5)
    await until(orphan.done)
    assert recorder.first("INSERT INTO bot_budgets") < recorder.first(
        "DELETE FROM bot_budgets"
    )
    rows = await rig.db.fetch_all(
        "SELECT bot_id FROM bot_budgets WHERE bot_id = ?", (BOT,)
    )
    assert rows == []
    assert BOT not in treasury._budgets
    assert treasury.unallocated == expected == before
    state = await rig.db.fetch_one(
        "SELECT account_balance, purchasable_amount, total_evaluation "
        "FROM treasury_state WHERE account_id = ?",
        (ACCT,),
    )
    assert state == {
        "account_balance": treasury.account_balance,
        "purchasable_amount": treasury._purchasable_amount,
        "total_evaluation": treasury._total_evaluation,
    }


# ── #3658: 정리 결과의 꼴, 편집 취소의 답, 멈춘 사유, 결재의 정지의 사유 ──


def _suspension() -> AccountSuspendedEvent:
    return AccountSuspendedEvent(account_id=ACCT, reason="테스트", suspended_by="test")


def test_stop_cleanup_payload_has_the_five_keys_without_skipped() -> None:
    cleanup = manager_module.StopCleanup(
        cancelled=2,
        failed=1,
        lookup_failed=True,
        skipped=4,
        incomplete=3,
        steps_failed=1,
    )
    payload = cleanup.payload()
    assert payload == {
        "cancelled": 2,
        "failed": 1,
        "lookup_failed": True,
        "incomplete": 3,
        "steps_failed": 1,
    }
    assert type(payload["lookup_failed"]) is bool
    assert manager_module.StopCleanup().payload() == {
        "cancelled": 0,
        "failed": 0,
        "lookup_failed": False,
        "incomplete": 0,
        "steps_failed": 0,
    }


async def test_edit_cancelled_inside_is_a_state_conflict(rig: Rig) -> None:
    await rig.create()

    async def cancelled(config: BotConfig) -> None:
        raise asyncio.CancelledError

    rig.manager._save_bot_config = cancelled  # type: ignore[method-assign]
    with pytest.raises(BotStateConflict, match="편집이 중단됨 — 반영 여부 확인 필요"):
        await asyncio.wait_for(rig.manager.update_bot(BOT, name="x"), 5)
    assert rig.sup().state.stage is Stage.IDLE


@pytest.mark.deadline_fact(
    "step", "닫히는 감독자가 진행 중의 편집을 버리는 것을 시험한다"
)
async def test_edit_when_the_supervisor_closes_answers_the_closed_code(
    rig: Rig,
) -> None:
    await rig.create()
    gate = asyncio.Event()
    rig.gated.by["INSERT INTO bots"] = [gate]
    editing = asyncio.ensure_future(rig.manager.update_bot(BOT, name="x"))
    await until(lambda: rig.gated.saving != [])
    await asyncio.wait_for(rig.sup().close(), 5)
    with pytest.raises(BotError, match="서비스가 종료 중입니다") as caught:
        await asyncio.wait_for(editing, 5)
    assert not isinstance(caught.value, BotStateConflict)
    gate.set()


async def test_edit_cancelled_by_the_caller_stays_cancelled(rig: Rig) -> None:
    await rig.create()
    gate = asyncio.Event()
    rig.gated.by["INSERT INTO bots"] = [gate]
    editing = asyncio.ensure_future(rig.manager.update_bot(BOT, name="x"))
    await until(lambda: rig.gated.saving != [])
    editing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await editing
    gate.set()
    await until(lambda: not rig.sup().blocking and rig.sup()._editing is None)


async def test_edit_under_an_outer_timeout_raises_the_timeout(rig: Rig) -> None:
    await rig.create()
    gate = asyncio.Event()
    rig.gated.by["INSERT INTO bots"] = [gate]
    scopes: list[asyncio.Timeout] = []

    async def bounded() -> None:
        async with asyncio.timeout(None) as scope:
            scopes.append(scope)
            await rig.manager.update_bot(BOT, name="x")

    editing = asyncio.ensure_future(bounded())
    await until(lambda: rig.gated.saving != [] and scopes != [])
    scopes[0].reschedule(asyncio.get_running_loop().time())
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(editing, 5)
    gate.set()
    await until(lambda: rig.sup()._editing is None)


def _prepared(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """전략 배정의 준비를 레지스트리 없이 ``Idle`` 로 끝낸다."""

    async def prepare(bot_id: str, **kwargs: Any) -> type[Strategy]:
        return Idle

    monkeypatch.setattr(rig.manager, "_prepare_strategy", prepare)


async def test_assign_edit_cancelled_inside_is_a_state_conflict(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """배정의 편집이 안에서 취소로 끝나면 충돌이고, 정지를 거친 봇은 멈춘 채 남는다."""
    bot = await rig.create()
    await rig.start()
    _prepared(rig, monkeypatch)

    async def cancelled(config: BotConfig) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(rig.manager, "_save_bot_config", cancelled)
    with pytest.raises(BotStateConflict, match="편집이 중단됨 — 반영 여부 확인 필요"):
        await asyncio.wait_for(rig.manager.assign_strategy(BOT, "s-next"), 5)
    await asyncio.wait_for(rig.sup().join(), 5)
    assert rig.sup().state.stage is Stage.IDLE
    assert rig.sup().state.desired is Desired.STOP
    assert rig.sup().state.reason is Reason.COMMAND
    assert bot.status is BotStatus.STOPPED
    assert bot.config.strategy_id == f"s-{BOT}"
    assert bot.get_info()["stop_reason"] == "command"
    assert bot._run.number == 1


async def test_assign_cancelled_by_the_caller_stays_cancelled(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await rig.create()
    _prepared(rig, monkeypatch)
    gate = asyncio.Event()
    rig.gated.by["INSERT INTO bots"] = [gate]
    try:
        assigning = asyncio.ensure_future(rig.manager.assign_strategy(BOT, "s-next"))
        await until(lambda: rig.gated.saving != [])
        assigning.cancel()
        with pytest.raises(asyncio.CancelledError):
            await assigning
    finally:
        gate.set()
    await until(lambda: not rig.sup().blocking and rig.sup()._editing is None)


def test_edit_deadline_message_moves_with_the_constant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = Bot(
        config=BotConfig(bot_id=BOT, strategy_id="s", account_id=ACCT),
        strategy_cls=Idle,
        ctx=StrategyContext(
            bot_id=BOT,
            data_provider=FakeDataProvider(),
            portfolio=FakePortfolioView(),
            order_view=FakeOrderView(),
        ),
        eventbus=EventBus(),
    )
    manager = BotManager(eventbus=EventBus(), db=None)  # type: ignore[arg-type]
    assert "기한 30초를 넘김" in str(manager._refused(bot, EDIT_DEADLINE))
    monkeypatch.setattr(manager_module, "STEP_DEADLINE_SECONDS", 45.0)
    message = str(manager._refused(bot, EDIT_DEADLINE))
    assert message == f"편집이 기한 45초를 넘김 — 반영 여부 확인 필요: {BOT}"


async def test_new_path_info_carries_the_stop_reason(rig: Rig) -> None:
    bot = await rig.create()
    info = bot.get_info()
    assert "stop_reason" in info and info["stop_reason"] is None
    await rig.start()
    assert bot.get_info()["stop_reason"] is None
    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert bot.get_info()["stop_reason"] == "command"


async def test_new_path_info_after_the_exhaustion_is_restart_exhausted(
    rig: Rig,
) -> None:
    bot = await rig.create(Failing)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await _exhaust(rig, 2)
    assert bot.get_info()["stop_reason"] == "restart_exhausted"


async def test_new_path_info_after_the_account_suspension(rig: Rig) -> None:
    bot = await rig.create()
    await rig.start()
    await asyncio.wait_for(rig.bus.publish(_suspension()), 5)
    await until(
        lambda: (
            rig.sup().state.stage is Stage.IDLE and rig.sup().state.account_suspended
        )
    )
    assert bot.get_info()["stop_reason"] == "account_suspended"


async def test_approval_stop_on_the_new_path_keeps_the_reason(rig: Rig) -> None:
    bot = await rig.create()
    await rig.start()
    deps = SimpleNamespace(bot_manager=rig.manager)
    await asyncio.wait_for(
        _exec_bot_stop_idempotent(deps, {"bot_id": BOT}),  # type: ignore[arg-type]
        5,
    )
    assert rig.sup().state.reason is Reason.APPROVAL
    assert bot.get_info()["stop_reason"] == "approval"


# ── #3658: #3572의 표에서 관리자 수준의 테스트가 없던 칸 ──


async def test_table_stop_at_rest_succeeds_with_an_empty_tally(rig: Rig) -> None:
    bot = await rig.create()
    cleanup = await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert cleanup == manager_module.StopCleanup()
    assert rig.of(BotStoppedEvent) == []
    assert rig.notes(STOPPED_TITLE) == []
    assert bot.status is BotStatus.CREATED


async def test_table_resume_of_a_created_bot_is_the_start(rig: Rig) -> None:
    bot = await rig.create()
    await asyncio.wait_for(rig.manager.resume_bot(BOT), 5)
    await until(lambda: rig.sup().state.stage is Stage.RUNNING)
    assert bot._run.number == 1
    assert Calls.starts == 1
    assert len(rig.of(BotStartedEvent)) == 1
    assert len(rig.notes("봇 시작")) == 1


async def test_table_start_and_stop_while_deleting_are_not_found(rig: Rig) -> None:
    await rig.create()
    gate = asyncio.Event()
    rig.gated.gates.append(gate)
    deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
    await until(lambda: rig.gated.saving != [])
    assert rig.sup().state.stage is Stage.DELETING
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert not deleting.done()
    gate.set()
    await asyncio.wait_for(deleting, 5)
    assert rig.of(BotStartedEvent) == []


async def test_table_delete_while_deleting_gets_the_same_completion(rig: Rig) -> None:
    await rig.create()
    gate = asyncio.Event()
    rig.gated.gates.append(gate)
    first = asyncio.ensure_future(rig.manager.delete_bot(BOT))
    await until(lambda: rig.gated.saving != [])
    second = asyncio.ensure_future(rig.manager.delete_bot(BOT))
    await until(lambda: len(rig.sup().state.waiters) == 2)
    gate.set()
    a, b = await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert a is not None and a == b
    assert rig.manager.get_bot(BOT) is None


@pytest.mark.deadline_fact(
    "step", "멈춘 삭제의 단계가 기한을 넘겨 버려지는 것을 시험한다"
)
async def test_table_start_after_a_stalled_delete_is_not_found(rig: Rig) -> None:
    await rig.create()
    gate = asyncio.Event()
    rig.gated.gates.append(gate)
    deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
    await until(
        lambda: rig.gated.saving != [] and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
    )
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    with pytest.raises(BotStateConflict, match="삭제가 끝나지 않은 봇입니다"):
        await asyncio.wait_for(deleting, 5)
    assert rig.sup().state.stage is Stage.DELETE_STALLED
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    assert rig.of(BotStartedEvent) == []
    executor = rig.manager._executors[BOT]
    gate.set()
    await until(lambda: executor.orphans == frozenset())
    await until(lambda: BOT not in rig.manager._supervisors, 5)
    assert BOT not in rig.manager._executors
    assert executor in rig.manager._retired


# ── #3683: 삭제의 끝의 등록부 — 부른 쪽의 취소, 늦게 끝난 저장, 서버 종료 ──


async def _drive(rig: Rig, closing: asyncio.Future[Any]) -> None:
    """취소를 삼키는 실행을 놓고 상한과 기한 밖의 잠만 깨우며 종료를 받는다."""
    for strategy in Swallow.made:
        strategy.release.set()
    await wait_closing(closing, rig.clock)


async def _stall_the_save(rig: Rig, gate: asyncio.Event) -> None:
    """저장을 관문으로 붙든 채 기한을 넘겨 삭제를 멈춘다."""
    rig.gated.gates.append(gate)
    deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
    await until(
        lambda: rig.gated.saving != [] and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
    )
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    with pytest.raises(BotStateConflict, match="삭제가 끝나지 않은 봇입니다"):
        await asyncio.wait_for(deleting, 5)
    assert rig.sup().state.stage is Stage.DELETE_STALLED


@pytest.mark.deadline_fact(
    "step", "멈춘 삭제의 단계가 기한을 넘겨 버려지는 것을 시험한다"
)
async def test_3683_late_save_after_a_stall_ends_the_delete_with_one_alert(
    rig: Rig,
) -> None:
    """저장의 기한, 멈춤, 관문을 엶: 삭제됨, 등록에서 빠짐, 「봇 정리 미완」은 하나."""
    bot = await rig.create()
    supervisor, executor = rig.sup(), rig.manager._executors[BOT]
    gate = asyncio.Event()
    try:
        await _stall_the_save(rig, gate)
        assert len(rig.notes(CLEANUP_TITLE)) == 1
        gate.set()
        await until(lambda: BOT not in rig.manager._supervisors, 5)
        assert supervisor.state.stage is Stage.DELETED
        assert bot.status is BotStatus.DELETED
        assert len(rig.notes(CLEANUP_TITLE)) == 1
        await until(lambda: executor.orphans == frozenset())
        assert BOT not in rig.manager._executors
        assert executor in rig.manager._retired
        assert rig.manager.get_bot(BOT) is None
        with pytest.raises(BotNotFoundError):
            await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    finally:
        gate.set()


async def test_3683_cancelled_delete_caller_still_retires_the_bot(rig: Rig) -> None:
    """삭제를 부른 쪽이 기다리다 취소돼도 삭제가 끝나면 등록부에서 빠지고 닫힌다."""
    bot = await rig.create()
    supervisor, executor = rig.sup(), rig.manager._executors[BOT]
    gate = asyncio.Event()
    rig.gated.gates.append(gate)
    try:
        deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        await until(lambda: rig.gated.saving != [])
        deleting.cancel()
        await until(deleting.done, 5)
        assert deleting.cancelled()
        gate.set()
        await until(lambda: BOT not in rig.manager._supervisors, 5)
        assert BOT not in rig.manager._executors
        assert executor in rig.manager._retired
        task = supervisor._task
        await until(lambda: task is not None and task.done(), 5)
        assert supervisor.blocking
        assert supervisor.state.stage is Stage.DELETED
        assert bot.status is BotStatus.DELETED
        assert rig.manager.get_bot(BOT) is None
    finally:
        gate.set()


async def test_3683_request_holding_the_supervisor_after_the_hook_is_not_found(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """훅이 등록부에서 뺀 직후에 감독자를 쥔 요청이 오면 봇이 없다. 삭제는 성공이다."""
    bot = await rig.create()
    held = rig.sup()
    late: list[Any] = []
    retire = rig.manager._retire

    def retire_then_ask(bot_id: str, supervisor: BotSupervisor) -> None:
        retire(bot_id, supervisor)
        late.append(held.put(Intent(Desired.STOP, IntentReason.COMMAND, "late")))

    monkeypatch.setattr(rig.manager, "_retire", retire_then_ask)
    cleanup = await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    assert cleanup is not None
    await until(lambda: late != [] and late[0] is not None and late[0].done(), 5)
    with pytest.raises(BotNotFoundError):
        rig.manager._answered(bot, late[0].result())


@pytest.mark.deadline_fact(
    "step", "멈춘 삭제의 단계가 기한을 넘겨 버려지는 것을 시험한다"
)
async def test_3683_late_save_during_the_shutdown_closes_the_bot_once(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """서버 종료 중에 늦은 저장이 성공해도 같은 감독자와 실행기는 한 번만 닫힌다."""
    await rig.create()
    await rig.create(Swallow, bot_id=OTHER)
    await rig.start(OTHER)
    supervisor, executor = rig.sup(), rig.manager._executors[BOT]
    closes = {"supervisor": 0, "executor": 0}
    close_supervisor, close_executor = supervisor.close, executor.close

    async def count_supervisor(*args: Any) -> None:
        closes["supervisor"] += 1
        await close_supervisor(*args)

    async def count_executor(*args: Any) -> int:
        closes["executor"] += 1
        return await close_executor(*args)

    monkeypatch.setattr(supervisor, "close", count_supervisor)
    monkeypatch.setattr(executor, "close", count_executor)
    gate = asyncio.Event()
    closing: asyncio.Future[Any] | None = None
    try:
        await _stall_the_save(rig, gate)
        closing = asyncio.ensure_future(rig.manager.stop_all())
        await until(lambda: rig.clock.live(SHUTDOWN_RUN_DEADLINE_SECONDS) == 1, 5)
        assert not closing.done()
        gate.set()
        await until(lambda: BOT not in rig.manager._supervisors, 5)
        await _drive(rig, closing)
        assert closes == {"supervisor": 1, "executor": 1}
        assert supervisor.state.stage is Stage.DELETED
    finally:
        gate.set()
        if closing is not None:
            await _drive(rig, closing)


async def test_table_update_while_stopping_is_a_state_conflict(rig: Rig) -> None:
    bot = await rig.create(Swallow)
    await rig.start()
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    assert rig.sup().state.stage is Stage.STOPPING
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(rig.manager.update_bot(BOT, name="새 이름"), 5)
    assert bot.config.name != "새 이름"
    rig.clock.fire(RUN_TIMEOUT)
    await asyncio.wait_for(stopping, 5)


async def test_table_signal_overflow_at_the_limit_fails_the_run(rig: Rig) -> None:
    bot = await rig.create(Overflow, max_signals_per_step=1)
    bot._max_consecutive_failures = 1
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    assert rig.sup().state.stage is Stage.RESTART_WAIT
    assert bot.status is BotStatus.ERROR
    assert len(rig.of(BotErrorEvent)) == 1
    assert [e.result for e in rig.of(BotStepCompletedEvent)] == ["signal_overflow"]
    assert rig.of(OrderRequestEvent) == []


async def test_table_cleanup_failure_alert_once_at_the_manager(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await rig.create()
    await rig.start()

    async def broken(account_id: str) -> list[Any]:
        raise RuntimeError("조회의 가짜 결함")

    monkeypatch.setattr(rig.tracker, "get_open_orders", broken)
    cleanup = await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert cleanup is not None and cleanup.lookup_failed
    [note] = rig.notes(CLEANUP_TITLE)
    assert note.level == "warning"
    assert len(rig.notes(STOPPED_TITLE)) == 1


async def test_table_telegram_stop_sends_no_stop_alert(rig: Rig) -> None:
    await rig.create()
    await rig.start()
    cleanup = await asyncio.wait_for(
        rig.manager.stop_bot(BOT, suppress_notification=True), 5
    )
    assert cleanup is not None
    assert rig.sup().state.reason is Reason.TELEGRAM
    assert len(rig.of(BotStoppedEvent)) == 1
    assert rig.notes(STOPPED_TITLE) == []


async def test_table_p3_start_from_the_started_event_does_not_wait(
    rig: Rig,
) -> None:
    bot = await rig.create()
    seen: list[tuple[int, int]] = []

    async def again(event: BotStartedEvent) -> None:
        mark = rig.sup().handled
        await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
        seen.append((mark, rig.sup().handled))

    rig.bus.subscribe(BotStartedEvent, again)
    await rig.start()
    await until(lambda: seen != [])
    await asyncio.wait_for(rig.sup().join(), 5)
    [(mark, after)] = seen
    assert after == mark
    assert rig.sup().handled == mark + 2
    assert bot._run.number == 1 and Calls.starts == 1
    assert len(rig.of(BotStartedEvent)) == 1


async def test_table_p4_start_from_the_step_event_does_not_wait(rig: Rig) -> None:
    bot = await rig.create(Buyer)
    seen: list[tuple[int, int]] = []

    async def again(event: BotStepCompletedEvent) -> None:
        if seen:
            return
        mark = rig.sup().handled
        await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
        seen.append((mark, rig.sup().handled))

    rig.bus.subscribe(BotStepCompletedEvent, again)
    await rig.start()
    await until(lambda: seen != [])
    await asyncio.wait_for(rig.sup().join(), 5)
    [(mark, after)] = seen
    assert after == mark
    assert rig.sup().handled == 2
    assert bot._run.number == 1 and Calls.starts == 1
    assert rig.sup().state.stage is Stage.RUNNING


# ── #3662: 옛 길의 테스트로만 잡히던 손실 통제의 칸 — 관리자의 칸 ──

FAR = "acc-two"


async def seed_in(rig: Rig, order_id: str, bot_id: str, account_id: str) -> None:
    """그 계좌에 봇의 열린 주문 하나를 심는다."""
    await rig.tracker.open(
        order_id=order_id,
        account_id=account_id,
        bot_id=bot_id,
        strategy_id=f"s-{bot_id}",
        broker_order_id=f"bk-{order_id}",
        symbol="005930",
        side="buy",
        order_type="limit",
        ordered_qty=10,
        submitted_date=business_date_kst(clock.now(UTC)),
        order_price=10_000.0,
    )


class Pending(Idle):
    """첫 스텝에 취소 액션 하나를 쌓고 멈춘다. 그 뒤의 스텝은 시그널 없이 끝난다."""

    async def on_step(self, context):
        Calls.steps += 1
        if Calls.steps == 1:
            self.ctx.cancel_order("ord-1", "전략의 취소")
            await asyncio.Event().wait()
        return []


class PendingThenFail(Idle):
    """첫 스텝에 취소 액션 하나를 쌓고 실패한다. 그 뒤의 스텝은 시그널 없이 끝난다."""

    async def on_step(self, context):
        Calls.steps += 1
        if Calls.steps == 1:
            self.ctx.cancel_order("ord-1", "전략의 취소")
            raise RuntimeError("boom once")
        return []


class Held(Idle):
    """스텝은 곧 끝나고 ``on_data`` 는 풀어 줄 때까지 붙잡은 뒤 매수 둘을 낸다."""

    meta = StrategyMeta(
        name="held",
        version="1.0.0",
        description="test",
        accepts_external_signals=True,
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def on_step(self, context):
        return []

    async def on_data(self, data):
        Held.entered.set()
        await Held.release.wait()
        return [Signal(symbol="005930", side="buy", quantity=1.0)] * 2


def _results(rig: Rig) -> list[str]:
    return [e.result for e in rig.of(BotStepCompletedEvent)]


async def test_stop_reclaims_only_in_the_bot_account(rig: Rig) -> None:
    """칸 2: 정지의 회수는 봇의 계좌에서만 한다(다른 계좌의 닫힌 예약은 둔다)."""
    far = Treasury(
        db=rig.db, eventbus=rig.bus, account_id=FAR, order_tracker=rig.tracker
    )
    await far.initialize()
    await far.set_account_balance(10_000_000.0)
    rig.treasuries._treasuries[FAR] = far
    for treasury, order_id in ((rig.treasury, "ord-own"), (far, "ord-far")):
        await treasury.allocate(BOT, 1_000_000.0)
        await seed_in(rig, order_id, BOT, treasury.account_id)
        await treasury.reserve_for_order(BOT, order_id, 50_000.0)
        await rig.tracker.mark_terminal(order_id, "cancelled")
    await rig.create()
    await rig.start()
    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert rig.treasury.get_reservations(BOT) == {}
    assert far.get_reservations(BOT) == {"ord-far": 50_000.0}
    assert rig.cancel_seen == []


async def test_stop_targets_only_its_own_open_orders(rig: Rig) -> None:
    """칸 7: 정지는 그 봇의 열린 주문만 취소한다(다른 봇의 것과 끝난 것은 둔다)."""
    await rig.create()
    await rig.start()
    await rig.seed("ord-own")
    await rig.seed("ord-other", bot_id=OTHER)
    await rig.seed("ord-done")
    await rig.tracker.mark_terminal("ord-done", "rejected")
    cleanup = await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed, cleanup.skipped) == (1, 0, 0)
    assert rig.cancel_seen == ["ord-own"]
    still = [r.order_id for r in await rig.tracker.get_open_orders(ACCT)]
    assert still == ["ord-other"]


async def test_stop_drops_the_pending_actions(rig: Rig) -> None:
    """칸 8: 정지는 대기 액션을 버린다(다시 시작한 첫 스텝도 그 취소를 내지 않는다)."""
    bot = await rig.create(Pending)
    await rig.start()
    await until(lambda: bot._ctx._pending_actions != [])
    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert bot._ctx._pending_actions == []
    await rig.start()
    await until(lambda: _results(rig) == ["success"])
    assert rig.of(OrderCancelEvent) == []


async def test_failure_into_restart_wait_keeps_the_pending_actions(rig: Rig) -> None:
    """칸 20: 재시작 대기로 가는 실패는 대기 액션을 둔다(스펙 bot 03 정지 문단)."""
    bot = await rig.create(PendingThenFail)
    await rig.seed("ord-1")
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    assert rig.sup().state.stage is Stage.RESTART_WAIT
    assert [a.order_id for a in bot._ctx._pending_actions] == ["ord-1"]
    assert rig.cancel_seen == []
    rig.clock.fire(COOLDOWN)
    await until(lambda: "success" in _results(rig))
    assert [e.order_id for e in rig.of(OrderCancelEvent)] == ["ord-1"]
    assert rig.cancel_seen == ["ord-1"]
    assert bot._ctx._pending_actions == []


async def _close_by_stop(rig: Rig) -> None:
    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)


async def _close_by_delete(rig: Rig) -> None:
    await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)


async def _close_by_suspension(rig: Rig) -> None:
    await asyncio.wait_for(rig.bus.publish(_suspension()), 5)
    await until(lambda: rig.sup().state.stage is Stage.IDLE)


async def _close_by_stop_then_start(rig: Rig) -> None:
    await _close_by_stop(rig)
    await rig.start()


@pytest.mark.parametrize(
    "close",
    [_close_by_stop, _close_by_delete, _close_by_suspension, _close_by_stop_then_start],
)
async def test_held_on_data_signals_are_dropped_after_the_gate_closes(
    rig: Rig,
    caplog: pytest.LogCaptureFixture,
    close: Callable[[Rig], Any],
) -> None:
    """칸 17: 붙잡힌 on_data의 시그널은 관문이 닫히거나 실행이 바뀐 뒤 버린다."""
    Held.entered, Held.release = asyncio.Event(), asyncio.Event()
    caplog.set_level(logging.WARNING, logger="ante.bot.bot")
    bot = await rig.create(Held)
    await rig.start()
    await until(
        lambda: _results(rig) == ["success"] and bot.status is BotStatus.RUNNING
    )
    signal = ExternalSignalEvent(
        account_id=ACCT,
        bot_id=BOT,
        signal_id="sig-1",
        symbol="005930",
        action="buy",
    )
    publishing = asyncio.ensure_future(rig.bus.publish(signal))
    try:
        await until(Held.entered.is_set)
        await close(rig)
    finally:
        Held.release.set()
    await asyncio.wait_for(publishing, 5)
    assert rig.of(OrderRequestEvent) == []
    dropped = [
        r.getMessage()
        for r in caplog.records
        if r.name == "ante.bot.bot" and r.getMessage().startswith("주문 요청 버림")
    ]
    assert len(dropped) == 1 and "시그널 2건" in dropped[0]


@pytest.mark.parametrize("order", ["telegram-then-start", "start-then-telegram"])
async def test_overlap_with_telegram_stop_sets_the_stop_alert(
    rig: Rig, order: str
) -> None:
    """겹침의 표 4행과 8행: 바라는 상태를 바꾼 요청의 사유로 「봇 중지」를 낸다."""
    bot = await rig.create(Swallow)
    await rig.start()
    telegram_first = order == "telegram-then-start"
    first = asyncio.ensure_future(
        rig.manager.stop_bot(BOT, suppress_notification=telegram_first)
    )
    tasks = [first]
    try:
        await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1, 5)
        starting = asyncio.ensure_future(rig.manager.start_bot(BOT))
        tasks.append(starting)
        await until(lambda: len(rig.sup().state.waiters) == 2, 5)
        stops = [first]
        if not telegram_first:
            second = asyncio.ensure_future(
                rig.manager.stop_bot(BOT, suppress_notification=True)
            )
            tasks.append(second)
            stops.append(second)
            await until(starting.done, 5)
        assert not first.done()
        rig.clock.fire(RUN_TIMEOUT)
        cleanups = await asyncio.wait_for(asyncio.gather(*stops), 5)
        if telegram_first:
            await asyncio.wait_for(starting, 5)
        else:
            with pytest.raises(BotStateConflict):
                await starting
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)

    assert len(rig.of(BotStoppedEvent)) == 1
    cleanup = cleanups[0]
    assert cleanup is not None
    if telegram_first:
        [note] = rig.notes(STOPPED_TITLE)
        lines = [f"봇 `{BOT}` 중지 완료", *cleanup.summary_lines()]
        assert note.message == "\n".join(lines)
        assert bot.status is BotStatus.RUNNING
    else:
        assert cleanups[1] == cleanup
        assert rig.sup().state.reason is Reason.TELEGRAM
        assert rig.notes(STOPPED_TITLE) == []
        assert bot.status is BotStatus.STOPPED


STALL = 0.05


class Slow(Idle):
    """``hang`` 번째까지의 스텝은 놓지 않는 사건을 기다리며 멈추고, 다음 하나는
    곧바로 끝나고 그 뒤는 쉰다."""

    hang = 3

    async def on_step(self, context):
        Calls.steps += 1
        if Calls.steps <= Slow.hang:
            await asyncio.Event().wait()
        if Calls.steps == Slow.hang + 1:
            return []
        return await super().on_step(context)


@pytest.mark.parametrize("case", ["limit", "below"])
async def test_consecutive_timeouts_end_the_run(rig: Rig, case: str) -> None:
    """멈춘 스텝이 시간 제한을 넘기면 시간 초과로 세고, 한도에 닿으면 실행이 끝난다.

    설정의 검증을 통과한 뒤 스텝의 시간 제한을 실제 시간 ``STALL`` 초로 바꿔 끼운다.
    """
    Slow.hang = 3 if case == "limit" else 2
    bot = await rig.create(Slow)
    bot.config.interval_seconds = 0
    bot.config.step_timeout_seconds = STALL  # type: ignore[assignment]
    try:
        await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
        if case == "limit":
            await until(lambda: rig.clock.live(COOLDOWN) == 1, 5)
        else:
            await until(lambda: Calls.steps >= Slow.hang + 2, 5)
    finally:
        Slow.hang = 3
    steps = [
        (e.result, e.message) for e in rig.log if isinstance(e, BotStepCompletedEvent)
    ]
    kinds = [
        e.result if isinstance(e, BotStepCompletedEvent) else type(e).__name__
        for e in rig.log
        if isinstance(e, BotStepCompletedEvent | BotErrorEvent)
    ]
    timeouts = [("timeout", f"on_step timeout ({n}/3)") for n in (1, 2, 3)]
    if case == "limit":
        message = "연속 타임아웃 한도 초과 (3/3)"
        assert steps == timeouts
        assert kinds == ["timeout", "timeout", "timeout", "BotErrorEvent"]
        assert bot._run.consecutive_failures == 3
        assert bot.status is BotStatus.ERROR
        assert bot.error_message == message
        assert rig.sup().state.stage is Stage.RESTART_WAIT
        [error] = rig.of(BotErrorEvent)
        assert (error.bot_id, error.account_id) == (BOT, ACCT)
        assert error.error_message == message
        return
    assert steps[:3] == [*timeouts[:2], ("success", "signals=0")]
    assert rig.of(BotErrorEvent) == []
    assert rig.sup().state.stage is Stage.RUNNING
    assert bot._run.consecutive_failures == 0
    assert bot._run.end is None


class Swapped(Idle):
    """늦은 편집이 묶는 새 전략."""


@pytest.mark.deadline_fact(
    "step", "멈춘 편집이 기한을 넘겨 실행기에 넘겨지는 것을 시험한다"
)
async def test_late_edit_does_not_restore_after_a_start(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """기한을 넘긴 교체의 저장이 시작 뒤에 실패하면 되돌리지 않고 새 전략으로 돈다."""
    caplog.set_level(logging.WARNING, logger="ante.bot.manager")
    bot = await rig.create()

    async def prepare(bot_id: str, **kwargs: Any) -> type[Strategy]:
        return Swapped

    gate = asyncio.Event()
    saving: list[str] = []

    async def failing_save(config: BotConfig) -> None:
        saving.append(config.strategy_id)
        await gate.wait()
        raise RuntimeError("save failed")

    monkeypatch.setattr(rig.manager, "_prepare_strategy", prepare)
    monkeypatch.setattr(rig.manager, "_save_bot_config", failing_save)
    executor = rig.manager._executors[BOT]
    try:
        editing = asyncio.ensure_future(rig.manager.change_strategy(BOT, "s-next"))
        await until(lambda: saving == ["s-next"], 5)
        await until(lambda: rig.clock.live(STEP_DEADLINE_SECONDS) == 1, 5)
        rig.clock.fire(STEP_DEADLINE_SECONDS)
        with pytest.raises(BotStateConflict) as refused:
            await asyncio.wait_for(editing, 5)
        assert str(refused.value) == _deadline_note()
        await rig.start()
        [late] = executor.orphans
    finally:
        gate.set()
    await until(lambda: executor.orphans == frozenset(), 5)
    error = late.exception()
    assert isinstance(error, RuntimeError) and str(error) == "save failed"
    assert bot.status is BotStatus.RUNNING
    assert bot.config.strategy_id == "s-next"
    assert isinstance(bot.strategy, Swapped)
    skipped = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("전략 되돌림 생략")
    ]
    assert len(skipped) == 1
    assert BOT in skipped[0]


@pytest.mark.parametrize(("orders", "steps"), [(1, 0), (0, 1), (1, 1), (0, 0)])
def test_cleanup_splits_the_order_failures_from_the_step_failures(
    orders: int, steps: int
) -> None:
    """#3713: 알림의 줄은 주문의 실패만, 단계의 실패는 다음 줄, JSON은 둘을 가른다."""
    cleanup = manager_module._cleanup_of(Tally(failed=orders, steps_failed=steps), ())
    payload = cleanup.payload()
    assert (payload["failed"], payload["steps_failed"]) == (orders + steps, steps)
    expected = [f"미체결 주문 취소: 0건 (실패 {orders}건)"]
    if steps:
        expected.append(f"정리 단계 실패: {steps}건")
    expected.append("스탑 주문 만료: 0건")
    assert cleanup.summary_lines() == expected


@pytest.mark.parametrize(("orders", "steps"), [(1, 0), (0, 1), (1, 1), (0, 0)])
def test_cleanup_failed_key_keeps_the_sum_of_both_failures(
    orders: int, steps: int
) -> None:
    """#3713: 기존 키 ``failed``는 주문의 실패와 단계의 실패의 합 그대로다."""
    cleanup = manager_module._cleanup_of(Tally(failed=orders, steps_failed=steps), ())
    assert cleanup.failed == orders + steps
    assert cleanup.payload()["failed"] == orders + steps
