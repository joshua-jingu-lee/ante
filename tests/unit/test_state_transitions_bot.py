"""봇 상태 전이의 특성 테스트 (#2699).

``BotManager``·``Bot`` 의 공개 API로 이전 상태를 만들고, 상태를 쓰는 메서드가
지금 어떤 이전 상태를 거부하고(예외 종류와 전체 메시지), 무엇을 그대로 두고
(no-op), 어떤 다음 상태로 보내는지(메모리 값과 DB 저장값)를 잠근다.

이전 상태는 공개 API로 만든다.

- ``created``: ``create_bot``
- ``running``: ``start_bot``
- ``stopped``: ``start_bot`` 뒤 ``stop_bot``
- ``error``: 첫 스텝만 실패하는 전략과 ``auto_restart=True`` 로 ``start_bot`` 해
  재시작 대기에 둔다(쿨다운은 멈춰 있는 가짜 sleep이라 깨우기 전에는 돌지 않는다)
- ``stopping``: 스텝 안에서 취소를 삼키는 전략에 정지를 넣어 실제 정지 중에 둔다
  (붙든 스텝을 풀 때까지 정지가 끝나지 않는다)
- ``deleted``: ``delete_bot`` 뒤의 객체

관리자는 새 길이고 재시작, 리셋, 단계의 기한은 멈춰 있는 가짜 sleep을 거친다.
행 삭제의 칸만 그 테스트만 받는 옛 길의 픽스처(``old_manager``)로 돈다. 실행
루프의 대기는 ``ante.bot.bot`` 의 ``asyncio.sleep`` 을 대역으로 바꿔 실제 시간을
기다리지 않는다. 각 사례 끝에 붙든 것을 놓고 관리자를 멈춘다.

기대값은 모두 리터럴(상태 문자열, 예외 종류와 전체 메시지, 이벤트 이름과
건수)이다.

뒤쪽은 전이표가 리터럴로 적은 22쌍과 같은지, 전이 함수가 6×6=36쌍 전부에서
표대로 바꾸거나 거부하는지 본다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import polars as pl
import pytest

from ante.account.errors import AccountSuspendedError
from ante.account.models import AccountStatus
from ante.bot import BotConfig, BotManager
from ante.bot.bot import Bot, _transition_status
from ante.bot.cold_path import cold_path_remove_bot
from ante.bot.config import BOT_STATUS_TRANSITIONS, BotStatus
from ante.bot.exceptions import BotNotFoundError, BotStateConflict
from ante.bot.manager import BOT_SCHEMA, StopCleanup
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    AccountSuspendedEvent,
    BotErrorEvent,
    BotStartedEvent,
    BotStepCompletedEvent,
    BotStoppedEvent,
    OrderCancelEvent,
)
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    Signal,
    Strategy,
    StrategyContext,
    StrategyMeta,
)

BOT_ID = "bot-2699"
INTERVAL = 17
IDLE_INTERVAL = 600

_real_sleep = asyncio.sleep


class _FakeDataProvider(DataProvider):
    async def get_ohlcv(self, symbol, timeframe="1d", limit=100):  # type: ignore[override]
        return pl.DataFrame({"close": [100.0]})

    async def get_current_price(self, symbol):  # type: ignore[override]
        return 100.0

    async def get_indicator(self, symbol, indicator, params=None):  # type: ignore[override]
        return {}


class _FakePortfolio(PortfolioView):
    def get_positions(self, bot_id):  # type: ignore[override]
        return {}

    def get_balance(self, bot_id):  # type: ignore[override]
        return {"total": 1.0, "available": 1.0}


class _FakeOrders(OrderView):
    def get_open_orders(self, bot_id):  # type: ignore[override]
        return []


class _Steady(Strategy):
    meta = StrategyMeta(name="steady", version="1.0.0", description="#2699")

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self.stop_calls = 0

    async def on_step(self, context):  # type: ignore[override]
        return []

    def on_stop(self) -> None:
        self.stop_calls += 1


class _FailingStop(_Steady):
    def on_stop(self) -> None:
        self.stop_calls += 1
        raise RuntimeError("on_stop failed")


class _FailingStep(_Steady):
    async def on_step(self, context):  # type: ignore[override]
        raise RuntimeError("on_step failed")


class _NeverReturns(_Steady):
    async def on_step(self, context):  # type: ignore[override]
        await asyncio.Event().wait()
        return []


class _Holds(_Steady):
    """스텝 안에서 취소를 삼키고 풀어 줄 때까지 끝나지 않는다(실제 정지 중을 만든다)."""

    made: list[_Holds] = []

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self.release = asyncio.Event()
        self.entered = asyncio.Event()
        _Holds.made.append(self)

    async def on_step(self, context):  # type: ignore[override]
        self.entered.set()
        while True:
            try:
                await self.release.wait()
                return []
            except asyncio.CancelledError:
                continue


class _Overflow(_Steady):
    async def on_step(self, context):  # type: ignore[override]
        return [
            Signal(symbol="005930", side="buy", quantity=1.0, reason="a"),
            Signal(symbol="005930", side="buy", quantity=1.0, reason="b"),
        ]


class _OverflowFailingStop(_Overflow):
    def on_stop(self) -> None:
        self.stop_calls += 1
        raise RuntimeError("on_stop failed")


_LIFECYCLE_EVENTS = (BotStartedEvent, BotStoppedEvent, BotErrorEvent)
_LOOP_EVENTS = (*_LIFECYCLE_EVENTS, BotStepCompletedEvent)


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def interval_sleep(delay: float) -> None:
        await _real_sleep(0 if delay == INTERVAL else delay)

    monkeypatch.setattr("ante.bot.bot.asyncio.sleep", interval_sleep)


@pytest.fixture
def eventbus() -> EventBus:
    return EventBus()


def _record(eventbus: EventBus, event_types: tuple[type, ...]) -> list[str]:
    seen: list[str] = []

    async def record(event: object) -> None:
        seen.append(type(event).__name__)

    for event_type in event_types:
        eventbus.subscribe(event_type, record)
    return seen


@pytest.fixture
def events(eventbus: EventBus) -> list[str]:
    return _record(eventbus, _LIFECYCLE_EVENTS)


@pytest.fixture
def loop_events(eventbus: EventBus) -> list[str]:
    return _record(eventbus, _LOOP_EVENTS)


@pytest.fixture
def ctx() -> StrategyContext:
    return StrategyContext(
        bot_id=BOT_ID,
        data_provider=_FakeDataProvider(),
        portfolio=_FakePortfolio(),
        order_view=_FakeOrders(),
    )


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "state-2699.db"))
    await database.connect()
    yield database
    await asyncio.wait_for(database.close(), timeout=5.0)


async def _drain(bots: list[Bot], tasks: list[asyncio.Task[None]]) -> None:
    pending = [t for t in tasks if not t.done()]
    pending += [
        b._run.task for b in bots if b._run.task is not None and not b._run.task.done()
    ]
    pending += [
        t
        for t in asyncio.all_tasks()
        if t.get_name().startswith("bot_") and not t.done() and t not in pending
    ]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending, timeout=5.0)


COOLDOWN = 60  # BotConfig 기본 restart_cooldown_seconds


class _Parked:
    """멈춰 있는 가짜 sleep: 초를 적고 fire 전에는 깨지 않는다(취소를 따른다)."""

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

    def fire_all(self) -> None:
        for _, future in list(self.sleepers):
            if not future.done():
                future.set_result(None)


async def _until(
    condition: Any, what: str, seen: Any = None, seconds: float = 5.0
) -> None:
    """조건이 설 때까지 차례를 넘긴다. 기한에 걸리면 기다린 것과 관측값을 보인다."""

    async def spin() -> None:
        while not condition():
            await _real_sleep(0)

    try:
        await asyncio.wait_for(spin(), seconds)
    except TimeoutError:
        observed = "" if seen is None else f" — 관측: {seen()!r}"
        raise AssertionError(
            f"{seconds}초 안에 서지 않았다: {what}{observed}"
        ) from None


async def _status(bot: Bot, status: str) -> None:
    await _until(
        lambda: bot.status.value == status, f"표시 {status}", lambda: bot.status
    )


class _SaveGate:
    """실제 DB 앞의 관문: ``hold`` 가 있으면 삭제의 저장을 그때까지 막는다."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.hold: asyncio.Event | None = None
        self.saving = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.db, name)

    async def execute(self, sql: str, params: Any = ()) -> Any:
        if self.hold is not None and sql.lstrip().startswith("UPDATE bots SET status"):
            self.saving += 1
            await self.hold.wait()
        return await self.db.execute(sql, params)


@pytest.fixture
def parked() -> _Parked:
    return _Parked()


@pytest.fixture
def gate(db: Database) -> _SaveGate:
    return _SaveGate(db)


def _waiters(manager: BotManager) -> int:
    return len(manager._supervisors[BOT_ID].state.waiters)


async def _shut(manager: BotManager, parked: _Parked, gate: _SaveGate) -> None:
    """붙든 스텝과 저장을 놓고, 잠든 기한을 깨우고, 기한을 둔 기다림으로 멈춘다."""
    for held in _Holds.made:
        held.release.set()
    _Holds.made.clear()
    if gate.hold is not None:
        gate.hold.set()
    parked.fire_all()
    closing = asyncio.ensure_future(manager.stop_all())

    async def drive() -> None:
        while not closing.done():
            parked.fire_all()
            await _real_sleep(0)

    await asyncio.wait_for(drive(), 5)
    await closing


@pytest.fixture
async def manager(
    eventbus: EventBus, gate: _SaveGate, parked: _Parked
) -> AsyncIterator[BotManager]:
    m = BotManager(eventbus=eventbus, db=gate, sleep=parked.sleep)  # type: ignore[arg-type]
    await m.initialize()
    created: list[Bot] = []
    original = m.create_bot

    async def tracking_create(*args: Any, **kwargs: Any) -> Bot:
        bot = await original(*args, **kwargs)
        created.append(bot)
        return bot

    m.create_bot = tracking_create  # type: ignore[method-assign]
    try:
        yield m
    finally:
        try:
            await _shut(m, parked, gate)
        finally:
            await _drain(created, [])
    assert all(b._run.task is None or b._run.task.done() for b in created)


async def _create(
    manager: BotManager,
    ctx: StrategyContext,
    strategy_cls: type[Strategy] = _Steady,
    *,
    bot_id: str = BOT_ID,
    auto_restart: bool = False,
) -> Bot:
    config = BotConfig(
        bot_id=bot_id,
        strategy_id=f"strat-{bot_id}",
        account_id="acc-test",
        interval_seconds=IDLE_INTERVAL,
        auto_restart=auto_restart,
    )
    return await manager.create_bot(config, strategy_cls, ctx)


async def _wait_loop(bot: Bot) -> None:
    assert bot._run.task is not None
    await asyncio.wait_for(bot._run.task, timeout=5.0)


async def _restart_wait(
    manager: BotManager, ctx: StrategyContext, cls: Any = None
) -> Bot:
    """첫 스텝만 실패하는 전략으로 재시작 대기(표시 error)에 둔다(쿨다운은 멈춤)."""
    bot = await _create(manager, ctx, cls or _family(), auto_restart=True)
    await manager.start_bot(BOT_ID)
    sleep = manager._sleep.__self__  # type: ignore[attr-defined]
    await _until(
        lambda: sleep.live(COOLDOWN) == 1,
        "재시작 대기의 쿨다운 하나",
        lambda: [s for s, _ in sleep.sleepers],
    )
    assert bot.status.value == "error"
    return bot


async def _stopping(manager: BotManager, ctx: StrategyContext) -> Bot:
    """취소를 삼키는 스텝의 봇에 정지를 넣어 실제 정지 중(실행 끝냄)에 둔다."""
    bot = await _create(manager, ctx, _Holds)
    await manager.start_bot(BOT_ID)
    strategy = bot.strategy
    assert isinstance(strategy, _Holds)
    await asyncio.wait_for(strategy.entered.wait(), 5)
    strategy.stopping = asyncio.ensure_future(manager.stop_bot(BOT_ID))  # type: ignore[attr-defined]
    await _status(bot, "stopping")
    return bot


async def _release(bot: Bot) -> Any:
    """정지 중에 붙든 스텝을 풀고 그 정지의 답을 받는다."""
    strategy = bot.strategy
    assert isinstance(strategy, _Holds)
    strategy.release.set()
    return await asyncio.wait_for(strategy.stopping, 5)  # type: ignore[attr-defined]


async def _enter(manager: BotManager, ctx: StrategyContext, prior: str) -> Bot:
    if prior == "created":
        return await _create(manager, ctx)
    if prior == "running":
        bot = await _create(manager, ctx)
        await manager.start_bot(BOT_ID)
        return bot
    if prior == "stopped":
        bot = await _create(manager, ctx)
        await manager.start_bot(BOT_ID)
        await manager.stop_bot(BOT_ID)
        return bot
    if prior == "error":
        return await _restart_wait(manager, ctx)
    if prior == "stopping":
        return await _stopping(manager, ctx)
    if prior == "deleted":
        bot = await _create(manager, ctx)
        await manager.delete_bot(BOT_ID)
        return bot
    raise AssertionError(prior)


async def _db_status(db: Database, bot_id: str = BOT_ID) -> str | None:
    row = await db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (bot_id,))
    return None if row is None else row["status"]


@pytest.mark.parametrize(
    "prior", ["created", "running", "stopping", "stopped", "error", "deleted"]
)
async def test_entering_each_prior_state(manager, ctx, prior):
    bot = await _enter(manager, ctx, prior)
    assert bot.status.value == prior


# ── 멱등한 의도와 정지 중의 시작 (#3572 표, bot 03 「명령은 멱등한 의도다」) ──


async def test_start_bot_while_running_succeeds(manager, ctx, events):
    bot = await _enter(manager, ctx, "running")
    generation = bot._run.number
    before = list(events)
    assert await manager.start_bot(BOT_ID) is None
    assert bot.status.value == "running"
    assert bot._run.number == generation
    assert events == before


@pytest.mark.parametrize(
    ("prior", "started"),
    [("running", []), ("created", ["BotStartedEvent"])],
    ids=["running", "created"],
)
async def test_resume_bot_is_the_start(manager, ctx, events, prior, started):
    bot = await _enter(manager, ctx, prior)
    generation = bot._run.number
    before = len(events)
    assert await manager.resume_bot(BOT_ID) is None
    assert bot.status.value == "running"
    assert bot._run.number == (generation if prior == "running" else 1)
    assert events[before:] == started


@pytest.mark.parametrize("method", ["start_bot", "resume_bot"])
async def test_start_while_stopping_starts_after_the_stop(manager, ctx, events, method):
    bot = await _enter(manager, ctx, "stopping")
    old = bot.strategy
    generation = bot._run.number
    before = len(events)
    starting = asyncio.ensure_future(getattr(manager, method)(BOT_ID))
    await _until(lambda: _waiters(manager) == 2, "정지와 시작의 대기자 둘")
    assert not starting.done()
    assert bot.status.value == "stopping"
    assert old.stop_calls == 0  # type: ignore[union-attr]
    assert await _release(bot) == StopCleanup()
    assert await asyncio.wait_for(starting, 5) is None
    assert bot.status.value == "running"
    assert bot._run.number == generation + 1
    assert bot.strategy is not old
    assert old.stop_calls == 1  # type: ignore[union-attr]
    assert events[before:] == ["BotStoppedEvent", "BotStartedEvent"]


@pytest.mark.parametrize("prior", ["created", "stopped"])
async def test_stop_bot_at_rest_succeeds_with_an_empty_cleanup(
    manager, ctx, events, prior
):
    bot = await _enter(manager, ctx, prior)
    before = list(events)
    assert await manager.stop_bot(BOT_ID) == StopCleanup()
    assert bot.status.value == prior
    assert events == before


async def test_stop_bot_while_stopping_gets_the_same_reply(manager, ctx, events):
    bot = await _enter(manager, ctx, "stopping")
    before = len(events)
    second = asyncio.ensure_future(manager.stop_bot(BOT_ID))
    await _until(lambda: _waiters(manager) == 2, "두 정지의 대기자 둘")
    assert not second.done()
    first = await _release(bot)
    assert await asyncio.wait_for(second, 5) == first
    assert bot.status.value == "stopped"
    assert events[before:] == ["BotStoppedEvent"]


# ── 재시작 대기 (bot 03 「봇 자동 재시작 정책」) ─────────────────


async def test_delete_in_restart_wait_cancels_the_restart(
    manager, ctx, events, parked, gate
):
    bot = await _enter(manager, ctx, "error")
    strategy = bot.strategy
    generation = bot._run.number
    before = list(events)
    gate.hold = asyncio.Event()

    deleting = asyncio.ensure_future(manager.delete_bot(BOT_ID))
    await _until(lambda: gate.saving == 1, "삭제의 저장", lambda: gate.saving)
    assert parked.live(COOLDOWN) == 0
    gate.hold.set()
    assert isinstance(await asyncio.wait_for(deleting, 5), StopCleanup)

    assert bot.status.value == "deleted"
    assert parked.live(COOLDOWN) == 0
    assert bot.strategy is strategy
    assert bot._run.number == generation
    assert events == before


async def test_restart_due_starts_the_error_bot_without_a_start_event(
    manager, ctx, events, parked
):
    bot = await _enter(manager, ctx, "error")
    generation = bot._run.number
    before = list(events)

    parked.fire(COOLDOWN)
    await _status(bot, "running")

    assert bot._run.number == generation + 1
    assert manager.get_restart_count(BOT_ID) == 1
    assert bot.error_message == "on_step failed"
    assert events == before


# ── 허용 경로: 관리자 메서드 ────────────────────────────────────


_STARTED = {"created": ["BotStartedEvent"], "stopped": ["BotStartedEvent"], "error": []}


@pytest.mark.parametrize("prior", ["created", "stopped", "error"])
async def test_start_bot_moves_to_running(manager, ctx, events, db, prior):
    bot = await _enter(manager, ctx, prior)
    before = len(events)

    assert await manager.start_bot(BOT_ID) is None

    assert bot.status.value == "running"
    assert events[before:] == _STARTED[prior]
    assert bot.error_message is None
    assert manager.get_restart_count(BOT_ID) == 0
    assert await _db_status(db) == "created"


@pytest.mark.parametrize("prior", ["stopped", "error"])
async def test_resume_bot_moves_to_running(manager, ctx, events, db, prior):
    bot = await _enter(manager, ctx, prior)
    before = len(events)

    assert await manager.resume_bot(BOT_ID) is None

    assert bot.status.value == "running"
    assert bot.error_message is None
    assert events[before:] == _STARTED[prior]
    assert manager.get_restart_count(BOT_ID) == 0
    assert await _db_status(db) == "created"


@pytest.mark.parametrize("prior", ["running", "error"])
async def test_stop_bot_moves_to_stopped(manager, ctx, events, db, parked, prior):
    bot = await _enter(manager, ctx, prior)
    before = len(events)

    assert await manager.stop_bot(BOT_ID) == StopCleanup()

    assert bot.status.value == "stopped"
    assert bot.stopped_at is not None
    assert events[before:] == ["BotStoppedEvent"]
    assert bot.strategy is not None
    assert bot.strategy.stop_calls == 1  # type: ignore[attr-defined]
    assert parked.live(COOLDOWN) == 0
    assert await _db_status(db) == "created"


_OTHER_STRATEGY_SOURCE = """
from ante.strategy import Strategy, StrategyMeta


class OtherStrategy(Strategy):
    meta = StrategyMeta(name="strat-other", version="1.0.0", description="test")

    async def on_step(self, context):
        return []
"""


async def _register_other(db: Database, tmp_path: Path) -> str:
    from ante.strategy.registry import StrategyRegistry

    filepath = tmp_path / "strat_other.py"
    filepath.write_text(_OTHER_STRATEGY_SOURCE, encoding="utf-8")
    registry = StrategyRegistry(db)
    await registry.initialize()
    meta = StrategyMeta(name="strat-other", version="1.0.0", description="test")
    return (await registry.register(filepath, meta)).strategy_id


async def test_assign_strategy_on_running_restarts(manager, ctx, events, db, tmp_path):
    other = await _register_other(db, tmp_path)
    bot = await _enter(manager, ctx, "running")
    generation = bot._run.number
    before = len(events)

    assert await manager.assign_strategy(BOT_ID, other) is None

    assert bot.status.value == "running"
    assert bot._run.number == generation + 1
    assert events[before:] == ["BotStoppedEvent", "BotStartedEvent"]
    assert await _db_status(db) == "created"


@pytest.mark.parametrize(
    "prior", ["created", "stopped", "error", "stopping", "running"]
)
async def test_delete_bot_moves_to_deleted(manager, ctx, db, prior):
    bot = await _enter(manager, ctx, prior)

    deleting = asyncio.ensure_future(manager.delete_bot(BOT_ID))
    if prior == "stopping":
        await _until(lambda: _waiters(manager) == 2, "정지와 삭제의 대기자 둘")
        await _release(bot)
    assert await asyncio.wait_for(deleting, 5) == StopCleanup()

    assert bot.status.value == "deleted"
    assert manager.get_bot(BOT_ID) is None
    assert [b["bot_id"] for b in manager.list_bots()] == []
    assert await _db_status(db) == "deleted"


@pytest.fixture
async def old_manager(eventbus: EventBus, db: Database) -> AsyncIterator[BotManager]:
    """행 삭제는 옛 길에만 있다(코드 삭제의 조각이 기능과 함께 지운다)."""
    m = BotManager(eventbus=eventbus, db=db, supervised=False)
    await m.initialize()
    yield m
    tasks = [*m._restart_tasks.values(), *m._restart_reset_tasks.values()]
    await _drain(list(m._bots.values()), tasks)


@pytest.mark.parametrize(
    "prior", ["created", "stopped", "error", "stopping", "running"]
)
async def test_hard_delete_removes_the_row(old_manager, ctx, db, prior):
    if prior == "error":
        bot = await _create(old_manager, ctx, _FailingStep)
        await old_manager.start_bot(BOT_ID)
        await _wait_loop(bot)
    elif prior == "stopping":
        bot = await _enter(old_manager, ctx, "running")
        bot.status = BotStatus.STOPPING
    else:
        bot = await _enter(old_manager, ctx, prior)
    assert bot.status.value == prior

    assert await old_manager.delete_bot(BOT_ID, hard=True) is None

    assert bot.status.value == "deleted"
    assert old_manager.get_bot(BOT_ID) is None
    assert await _db_status(db) is None


async def test_delete_bot_on_running_publishes_stop(manager, ctx, events):
    await _enter(manager, ctx, "running")
    before = len(events)

    await manager.delete_bot(BOT_ID)

    assert events[before:] == ["BotStoppedEvent"]


# ── 허용 경로: 실행 루프 ────────────────────────────────────────


def _bot(eventbus: EventBus, ctx: StrategyContext, strategy_cls, **overrides) -> Bot:
    values: dict[str, Any] = {
        "bot_id": BOT_ID,
        "strategy_id": "strat-loop",
        "account_id": "acc-test",
        "interval_seconds": INTERVAL,
    }
    values.update(overrides)
    return Bot(
        config=BotConfig(**values),
        strategy_cls=strategy_cls,
        ctx=ctx,
        eventbus=eventbus,
    )


async def test_on_step_failure_moves_to_error(eventbus, ctx, loop_events):
    bot = _bot(eventbus, ctx, _FailingStep)
    await bot.start()
    await _wait_loop(bot)

    assert bot.status.value == "error"
    assert bot.error_message == "on_step failed"
    assert loop_events == ["BotStartedEvent", "BotStepCompletedEvent", "BotErrorEvent"]


async def test_consecutive_timeouts_move_to_error(eventbus, ctx, loop_events):
    bot = _bot(eventbus, ctx, _NeverReturns)
    bot.config.step_timeout_seconds = 0
    await bot.start()
    await _wait_loop(bot)

    assert bot.status.value == "error"
    assert bot.error_message == "연속 타임아웃 한도 초과 (3/3)"
    assert loop_events == [
        "BotStartedEvent",
        "BotStepCompletedEvent",
        "BotStepCompletedEvent",
        "BotStepCompletedEvent",
        "BotErrorEvent",
    ]


async def test_consecutive_signal_overflow_moves_to_stopped(eventbus, ctx, loop_events):
    bot = _bot(eventbus, ctx, _Overflow, max_signals_per_step=1)
    await bot.start()
    assert bot._run.task is not None
    await asyncio.wait({bot._run.task}, timeout=5.0)

    assert bot._run.task.done()
    assert bot.status.value == "stopped"
    assert bot.strategy is not None
    assert bot.strategy.stop_calls == 1  # type: ignore[attr-defined]
    assert loop_events == [
        "BotStartedEvent",
        "BotStepCompletedEvent",
        "BotErrorEvent",
        "BotStepCompletedEvent",
        "BotErrorEvent",
        "BotStepCompletedEvent",
        "BotErrorEvent",
        "BotStoppedEvent",
    ]


async def test_failing_self_stop_moves_to_stopped(eventbus, ctx, loop_events, caplog):
    bot = _bot(eventbus, ctx, _OverflowFailingStop, max_signals_per_step=1)
    seen: list[str] = []

    async def record_status(event: object) -> None:
        seen.append(bot.status.value)

    eventbus.subscribe(BotErrorEvent, record_status)
    with caplog.at_level(logging.WARNING, logger="ante.bot.bot"):
        await bot.start()
        assert bot._run.task is not None
        await asyncio.wait({bot._run.task}, timeout=5.0)

    assert bot._run.task.done()
    assert bot.status.value == "stopped"
    assert bot.stopped_at is not None
    assert bot.error_message is None
    assert bot.strategy is not None
    assert bot.strategy.stop_calls == 1  # type: ignore[attr-defined]
    assert seen == ["running", "running", "running"]
    assert loop_events == [
        "BotStartedEvent",
        "BotStepCompletedEvent",
        "BotErrorEvent",
        "BotStepCompletedEvent",
        "BotErrorEvent",
        "BotStepCompletedEvent",
        "BotErrorEvent",
        "BotStoppedEvent",
    ]
    logged = [(r.levelname, r.getMessage()) for r in caplog.records]
    assert ("ERROR", "on_stop 실패 — 정지는 마친다: bot-2699") in logged
    assert (
        "WARNING",
        "루프 예외 무시: 봇 bot-2699 상태 stopped (정지 완료) — on_stop failed",
    ) in logged
    assert all(m != "봇 오류: bot-2699" for _, m in logged)


async def test_restart_after_timeout_error_counts_failures_from_zero(
    eventbus, ctx, loop_events
):
    bot = _bot(eventbus, ctx, _NeverReturns)
    bot.config.step_timeout_seconds = 0
    await bot.start()
    await _wait_loop(bot)
    assert bot.status.value == "error"

    await bot.start()
    await _wait_loop(bot)

    second_run = loop_events[
        len(loop_events) - loop_events[::-1].index("BotStartedEvent") :
    ]
    assert bot.status.value == "error"
    assert bot.error_message == "연속 타임아웃 한도 초과 (3/3)"
    assert second_run == [
        "BotStepCompletedEvent",
        "BotStepCompletedEvent",
        "BotStepCompletedEvent",
        "BotErrorEvent",
    ]


async def test_restart_after_signal_overflow_stop_counts_failures_from_zero(
    eventbus, ctx, loop_events
):
    bot = _bot(eventbus, ctx, _Overflow, max_signals_per_step=1)
    await bot.start()
    await _wait_loop(bot)
    assert bot.status.value == "stopped"

    await bot.start()
    await _wait_loop(bot)

    second_run = loop_events[
        len(loop_events) - loop_events[::-1].index("BotStartedEvent") :
    ]
    assert loop_events.count("BotStartedEvent") == 2
    assert bot.status.value == "stopped"
    assert second_run == [
        *["BotStepCompletedEvent", "BotErrorEvent"] * 3,
        "BotStoppedEvent",
    ]


# ── 정지의 on_stop 실패 (#2697) ─────────────────────────────────


async def test_stop_bot_finishes_stop_when_on_stop_fails(
    manager, ctx, events, db, caplog
):
    bot = await _create(manager, ctx, _FailingStop)
    await manager.start_bot(BOT_ID)
    before = len(events)

    with caplog.at_level(logging.WARNING, logger="ante.bot.bot"):
        assert await manager.stop_bot(BOT_ID) == StopCleanup()

    assert bot.status.value == "stopped"
    assert bot.stopped_at is not None
    assert bot.error_message is None
    assert bot.strategy is not None
    assert bot.strategy.stop_calls == 1  # type: ignore[attr-defined]
    assert events[before:] == ["BotStoppedEvent"]
    assert await _db_status(db) == "created"
    logged = [(r.levelname, r.getMessage()) for r in caplog.records]
    assert ("ERROR", "on_stop 실패 — 정지는 마친다: bot-2699") in logged

    assert await manager.stop_bot(BOT_ID) == StopCleanup()

    assert await manager.resume_bot(BOT_ID) is None
    assert bot.status.value == "running"


async def test_account_suspension_stops_every_bot_when_one_on_stop_fails(
    manager, ctx, eventbus, events
):
    failing = await _create(manager, ctx, _FailingStop, bot_id="bot-a")
    steady = await _create(manager, ctx, _Steady, bot_id="bot-b")
    await manager.start_bot("bot-a")
    await manager.start_bot("bot-b")
    before = len(events)

    await eventbus.publish(AccountSuspendedEvent(account_id="acc-test"))
    await _until(
        lambda: failing.status.value == "stopped" and steady.status.value == "stopped",
        "두 봇의 정지",
        lambda: (failing.status, steady.status),
    )

    assert failing.strategy.stop_calls == 1  # type: ignore[union-attr]
    assert events[before:] == ["BotStoppedEvent", "BotStoppedEvent"]


# ── 버려지는 전략 인스턴스의 on_stop (#2596) ──────────────────────


def _family(
    *, fail_first: bool = True, stop_raises: bool = False, stop_cancels: bool = False
) -> Any:
    instances: list[Any] = []

    class _Family(_Steady):
        ctor_fails = False
        start_fails = False

        def __init__(self, ctx: Any) -> None:
            if type(self).ctor_fails:
                raise RuntimeError("ctor failed")
            super().__init__(ctx)
            instances.append(self)

        def on_start(self) -> None:
            if type(self).start_fails:
                raise RuntimeError("on_start failed")

        async def on_step(self, context):  # type: ignore[override]
            if fail_first and self is instances[0]:
                self.ctx.cancel_order("ord-before", reason="before")
                raise RuntimeError("on_step failed")
            return []

        def on_stop(self) -> None:
            self.stop_calls += 1
            if stop_cancels:
                self.ctx.cancel_order("ord-on-stop", reason="on_stop")
            if stop_raises:
                raise RuntimeError("on_stop failed")

    _Family.instances = instances  # type: ignore[attr-defined]
    return _Family


async def _error_bot(manager: BotManager, ctx: StrategyContext, cls: Any) -> Bot:
    return await _restart_wait(manager, ctx, cls)


async def _discard(
    manager: BotManager, db: Database, tmp_path: Path, path: str, parked: _Parked
):
    if path == "resume":
        await manager.resume_bot(BOT_ID)
    elif path == "auto_restart":
        parked.fire(COOLDOWN)
        bot = manager.get_bot(BOT_ID)
        assert bot is not None
        await _status(bot, "running")
    elif path == "change_strategy":
        await manager.change_strategy(BOT_ID, await _register_other(db, tmp_path))
    elif path == "assign_strategy":
        await manager.assign_strategy(BOT_ID, await _register_other(db, tmp_path))
    else:
        raise AssertionError(path)


_RESTARTS = ["resume", "auto_restart"]
_EDITS = ["change_strategy", "assign_strategy"]


@pytest.mark.parametrize("path", _RESTARTS)
async def test_discarding_error_instance_calls_on_stop_once(
    manager, ctx, db, tmp_path, parked, path
):
    cls = _family()
    bot = await _error_bot(manager, ctx, cls)
    old = cls.instances[0]
    assert old.stop_calls == 1

    await _discard(manager, db, tmp_path, path, parked)

    assert old.stop_calls == 1
    assert bot.status.value == "running"
    assert bot.strategy is cls.instances[1]
    await manager.stop_bot(BOT_ID)
    assert [i.stop_calls for i in cls.instances] == [1, 1]


@pytest.mark.parametrize("path", _EDITS)
async def test_edit_of_a_restart_wait_bot_is_refused_without_on_stop(
    manager, ctx, db, tmp_path, parked, path
):
    cls = _family()
    bot = await _error_bot(manager, ctx, cls)
    old = cls.instances[0]

    with pytest.raises(BotStateConflict):
        await _discard(manager, db, tmp_path, path, parked)

    assert bot.status.value == "error"
    assert bot.strategy is old
    assert bot.config.strategy_id == f"strat-{BOT_ID}"
    assert old.stop_calls == 1
    await manager.stop_bot(BOT_ID)
    assert old.stop_calls == 1


@pytest.mark.parametrize("path", _RESTARTS)
async def test_failing_on_stop_at_the_failure_does_not_block_the_next_run(
    manager, ctx, db, tmp_path, caplog, parked, path
):
    cls = _family(stop_raises=True)
    with caplog.at_level(logging.WARNING, logger="ante.bot.bot"):
        bot = await _error_bot(manager, ctx, cls)
        await _discard(manager, db, tmp_path, path, parked)
    old = cls.instances[0]

    assert old.stop_calls == 1
    assert bot.status.value == "running"
    failed = [r for r in caplog.records if r.getMessage().startswith("on_stop 실패")]
    assert len(failed) == 1
    assert failed[0].levelname == "ERROR"
    assert failed[0].exc_info is not None


async def test_stopped_instance_is_not_stopped_again(manager, ctx, db, tmp_path):
    cls = _family(fail_first=False)
    bot = await _create(manager, ctx, cls)
    await manager.start_bot(BOT_ID)
    await manager.stop_bot(BOT_ID)
    await manager.start_bot(BOT_ID)
    await manager.stop_bot(BOT_ID)
    assert [i.stop_calls for i in cls.instances] == [1, 1]

    await manager.change_strategy(BOT_ID, await _register_other(db, tmp_path))

    assert [i.stop_calls for i in cls.instances] == [1, 1]
    assert bot.strategy is None


def _stop_reason(bot: Bot) -> Any:
    return bot.get_info()["stop_reason"]


async def _exhausted(bot: Bot) -> None:
    await _until(
        lambda: (
            bot.status.value == "stopped" and _stop_reason(bot) == "restart_exhausted"
        ),
        "한도 소진의 중지",
        lambda: (bot.status, _stop_reason(bot)),
    )


async def test_resume_in_restart_wait_with_a_failing_constructor_replies_ok(
    manager, ctx, parked, events
):
    cls = _family()
    bot = await _error_bot(manager, ctx, cls)
    old = cls.instances[0]
    cls.ctor_fails = True

    await manager.resume_bot(BOT_ID)

    await _until(
        lambda: events.count("BotErrorEvent") == 2 and parked.live(COOLDOWN) == 1,
        "생성자의 실패 뒤 재시작 대기",
        lambda: (events, [s for s, _ in parked.sleepers]),
    )
    assert bot.error_message == "ctor failed"
    assert bot.strategy is old
    assert old.stop_calls == 1

    await manager.stop_bot(BOT_ID)

    assert bot.status.value == "stopped"
    assert old.stop_calls == 1


async def test_start_of_a_stopped_bot_with_a_failing_constructor_replies_ok(
    manager, ctx, events
):
    cls = _family(fail_first=False)
    bot = await _create(manager, ctx, cls)
    await manager.start_bot(BOT_ID)
    await manager.stop_bot(BOT_ID)
    old = cls.instances[0]
    cls.ctor_fails = True

    await manager.start_bot(BOT_ID)

    await _exhausted(bot)
    assert events.count("BotErrorEvent") == 1
    assert bot.error_message == "ctor failed"
    assert bot.strategy is old
    assert old.stop_calls == 1


async def test_resume_after_failed_auto_restart_keeps_single_on_stop(
    manager, ctx, parked
):
    cls = _family()
    bot = await _error_bot(manager, ctx, cls)
    old = cls.instances[0]
    cls.ctor_fails = True

    parked.fire(COOLDOWN)
    await _until(
        lambda: bot.error_message == "ctor failed" and parked.live(COOLDOWN) == 1,
        "생성자의 실패 뒤 재시작 대기",
        lambda: (bot.error_message, [s for s, _ in parked.sleepers]),
    )
    assert bot.strategy is old
    assert old.stop_calls == 1

    cls.ctor_fails = False
    await manager.resume_bot(BOT_ID)

    assert bot.status.value == "running"
    assert bot.strategy is cls.instances[1]
    assert old.stop_calls == 1


@pytest.mark.parametrize(
    "auto_restart", [True, False], ids=["auto_restart", "start_again"]
)
async def test_start_with_a_failing_on_start_replies_ok_and_the_next_run_discards_it(
    manager, ctx, parked, events, auto_restart
):
    cls = _family(fail_first=False)
    bot = await _create(manager, ctx, cls, auto_restart=auto_restart)
    cls.start_fails = True

    await manager.start_bot(BOT_ID)

    await _until(
        lambda: events.count("BotErrorEvent") == 1,
        "on_start의 실패의 BotErrorEvent",
        lambda: events,
    )
    assert bot.error_message == "on_start failed"
    assert bot.strategy is cls.instances[0]

    cls.start_fails = False
    if auto_restart:
        await _until(
            lambda: parked.live(COOLDOWN) == 1,
            "재시작 대기의 쿨다운 하나",
            lambda: [s for s, _ in parked.sleepers],
        )
        parked.fire(COOLDOWN)
        await _status(bot, "running")
    else:
        await _exhausted(bot)
        await manager.start_bot(BOT_ID)

    assert bot.status.value == "running"
    assert [i.stop_calls for i in cls.instances] == [1, 0]
    assert events.count("BotErrorEvent") == 1


async def test_start_of_a_config_only_change_replies_ok_without_an_instance(
    manager, ctx, events
):
    bot = await _create(manager, ctx)
    bot.config.strategy_id = "strat-other"

    await manager.start_bot(BOT_ID)

    await _exhausted(bot)
    assert events.count("BotErrorEvent") == 1
    assert bot.strategy is None
    assert bot.error_message is not None
    assert bot.error_message.startswith("봇에 묶인 전략과 설정의 전략이 다릅니다")


@pytest.mark.parametrize("method", ["start_bot", "resume_bot"])
async def test_rejected_start_on_suspended_account_does_not_call_on_stop_again(
    manager, ctx, method
):
    cls = _family()
    bot = await _error_bot(manager, ctx, cls)
    account = type("_Account", (), {"status": AccountStatus.SUSPENDED})()
    manager._account_service = type(
        "_Accounts", (), {"get": AsyncMock(return_value=account)}
    )()

    with pytest.raises(AccountSuspendedError):
        await getattr(manager, method)(BOT_ID)

    assert bot.status.value == "error"
    assert bot.strategy is cls.instances[0]
    assert cls.instances[0].stop_calls == 1
    assert len(cls.instances) == 1


async def test_rebind_while_stopping_does_not_call_on_stop(manager, ctx):
    bot = await _enter(manager, ctx, "stopping")
    strategy = bot.strategy

    with pytest.raises(BotStateConflict):
        bot.rebind_strategy("strat-other", _Steady)

    assert bot.strategy is strategy
    assert strategy.stop_calls == 0  # type: ignore[union-attr]


async def test_on_stop_actions_are_dropped_and_earlier_actions_kept(
    manager, ctx, eventbus, caplog
):
    cancelled: list[str] = []
    results: list[str] = []

    async def record(event: OrderCancelEvent) -> None:
        cancelled.append(event.order_id)

    async def step(event: BotStepCompletedEvent) -> None:
        results.append(event.result)

    eventbus.subscribe(OrderCancelEvent, record)
    eventbus.subscribe(BotStepCompletedEvent, step)
    cls = _family(stop_cancels=True)
    with caplog.at_level(logging.WARNING, logger="ante.bot.bot"):
        bot = await _restart_wait(manager, ctx, cls)
        assert [a.order_id for a in ctx._pending_actions] == ["ord-before"]
        await manager.resume_bot(BOT_ID)
        await _until(
            lambda: "success" in results, "새 실행의 성공한 스텝", lambda: results
        )

    assert bot.status.value == "running"
    assert cls.instances[0].stop_calls == 1
    assert cancelled == ["ord-before"]
    assert ctx._pending_actions == []
    logged = [(r.levelname, r.getMessage()) for r in caplog.records]
    assert (
        "WARNING",
        "옛 전략 인스턴스 버림 — on_stop 대기 액션 1건 버림: bot-2699",
    ) in logged


# ── 복원과 cold-path ────────────────────────────────────────────


async def _insert(db: Database, bot_id: str, status: str) -> None:
    await db.execute_script(BOT_SCHEMA)
    await db.execute(
        """INSERT INTO bots
           (bot_id, name, strategy_id, account_id, config_json, status)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (bot_id, bot_id, f"strat-{bot_id}", "acc-test", "{}", status),
    )


async def test_load_from_db_restores_status(eventbus, db):
    rows = ["created", "running", "stopping", "stopped", "error", "legacy", "deleted"]
    for status in rows:
        await _insert(db, f"bot-{status}", status)
    manager = BotManager(eventbus=eventbus, db=db)
    await manager.initialize()

    assert await manager.load_from_db() == 6

    restored = {b.bot_id: b.status.value for b in manager._bots.values()}
    assert restored == {
        "bot-created": "created",
        "bot-running": "running",
        "bot-stopping": "stopping",
        "bot-stopped": "stopped",
        "bot-error": "error",
        "bot-legacy": "created",
    }


@pytest.mark.parametrize("status", ["created", "running", "legacy"])
async def test_cold_path_remove_marks_deleted(db, tmp_path, status):
    await _insert(db, BOT_ID, status)

    result = await cold_path_remove_bot(db, BOT_ID, strategies_dir=tmp_path / "s")

    assert result["previous_status"] == status
    assert result["removed"] is True
    assert await _db_status(db) == "deleted"


async def test_cold_path_remove_rejects_deleted_row(db, tmp_path):
    await _insert(db, BOT_ID, "deleted")

    with pytest.raises(BotNotFoundError):
        await cold_path_remove_bot(db, BOT_ID, strategies_dir=tmp_path / "s")

    assert await _db_status(db) == "deleted"


# ── 전이표와 전이 함수 ────────────────────────────────────────────

BOT_STATUSES = ("created", "running", "stopping", "stopped", "error", "deleted")

BOT_ALLOWED_PAIRS = {
    ("created", "running"),
    ("created", "deleted"),
    ("running", "running"),
    ("running", "stopping"),
    ("running", "stopped"),
    ("running", "error"),
    ("running", "deleted"),
    ("stopping", "stopped"),
    ("stopping", "error"),
    ("stopping", "deleted"),
    ("stopped", "running"),
    ("stopped", "stopped"),
    ("stopped", "error"),
    ("stopped", "deleted"),
    ("error", "running"),
    ("error", "stopping"),
    ("error", "stopped"),
    ("error", "error"),
    ("error", "deleted"),
    ("deleted", "stopped"),
    ("deleted", "error"),
    ("deleted", "deleted"),
}

BOT_ALL_PAIRS = [(c, t) for c in BOT_STATUSES for t in BOT_STATUSES]


def test_bot_transition_table_equals_the_22_literal_pairs():
    assert sorted(str(k) for k in BOT_STATUS_TRANSITIONS) == sorted(BOT_STATUSES)
    assert all(type(v) is set for v in BOT_STATUS_TRANSITIONS.values())
    pairs = {
        (str(current), str(target))
        for current, targets in BOT_STATUS_TRANSITIONS.items()
        for target in targets
    }
    assert pairs == BOT_ALLOWED_PAIRS
    assert len(BOT_ALLOWED_PAIRS) == 22
    assert len(BOT_ALL_PAIRS) == 36


@pytest.mark.parametrize(("current", "target"), BOT_ALL_PAIRS)
def test_bot_transition_status_over_all_36_pairs(eventbus, ctx, current, target):
    bot = _bot(eventbus, ctx, _Steady)
    bot.status = BotStatus(current)
    if (current, target) in BOT_ALLOWED_PAIRS:
        returned = _transition_status(bot, BotStatus(target))
        assert returned == target
        assert type(returned) is BotStatus
        assert bot.status == target
        return
    with pytest.raises(Exception) as exc_info:
        _transition_status(bot, BotStatus(target))
    assert type(exc_info.value) is BotStateConflict
    assert str(exc_info.value) == (
        f"봇 상태를 바꿀 수 없습니다: bot-2699 ({current} → {target})"
    )
    assert exc_info.value.code == "BOT_STATE_CONFLICT"
    assert bot.status == current
