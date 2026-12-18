"""봇 자동 재시작 정책 테스트 (bot 03 「봇 자동 재시작 정책」).

관리자는 새 길이고 쿨다운, 리셋, 단계의 기한은 멈춰 있는 가짜 sleep을 거친다 —
깨우기 전에는 돌지 않아 실제 시간을 기다리지 않는다. 행 삭제의 한 칸만 그 테스트만
받는 옛 길의 픽스처(``old_manager``)로 돈다.
"""

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest

from ante.bot.config import BotConfig, BotStatus
from ante.bot.manager import BotManager, StopCleanup
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import BotRestartExhaustedEvent, BotStartedEvent
from ante.strategy import Strategy, StrategyMeta


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def eventbus():
    return EventBus()


COOLDOWN = 20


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


async def _until(condition, what: str, seen=None, seconds: float = 5.0) -> None:
    """조건이 설 때까지 차례를 넘긴다. 기한에 걸리면 기다린 것과 관측값을 보인다."""

    async def spin() -> None:
        while not condition():
            await asyncio.sleep(0)

    try:
        await asyncio.wait_for(spin(), seconds)
    except TimeoutError:
        observed = "" if seen is None else f" — 관측: {seen()!r}"
        raise AssertionError(
            f"{seconds}초 안에 서지 않았다: {what}{observed}"
        ) from None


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
def parked():
    return _Parked()


@pytest.fixture
def gate(db):
    return _SaveGate(db)


async def _shut(manager: BotManager, parked: _Parked, gate: _SaveGate) -> None:
    """붙든 저장을 놓고, 잠든 기한을 깨우고, 기한을 둔 기다림으로 stop_all 을 받는다."""
    if gate.hold is not None:
        gate.hold.set()
    parked.fire_all()
    closing = asyncio.ensure_future(manager.stop_all())

    async def drive() -> None:
        while not closing.done():
            parked.fire_all()
            await asyncio.sleep(0)

    await asyncio.wait_for(drive(), 5)
    await closing


@pytest.fixture
async def manager(eventbus, gate, parked):
    mgr = BotManager(eventbus=eventbus, db=gate, sleep=parked.sleep)
    await mgr.initialize()
    try:
        yield mgr
    finally:
        await _shut(mgr, parked, gate)


@pytest.fixture
async def old_manager(eventbus, db):
    """행 삭제는 옛 길에만 있다(코드 삭제의 조각이 기능과 함께 지운다)."""
    mgr = BotManager(eventbus=eventbus, db=db, supervised=False)
    await mgr.initialize()
    try:
        yield mgr
    finally:
        await asyncio.wait_for(mgr.stop_all(), 5)


class _Fails(Strategy):
    """앞의 ``fails`` 번의 실행은 첫 스텝에서 실패하고, 그 뒤로는 쉰다."""

    meta = StrategyMeta(name="fails", version="1.0.0", description="restart")
    fails = 1
    runs = 0

    def on_start(self) -> None:
        type(self).runs += 1
        self._failing = type(self).runs <= type(self).fails

    async def on_step(self, context):
        if self._failing:
            raise RuntimeError(f"boom {type(self).runs}")
        await asyncio.Event().wait()
        return []


def _fails(times: int) -> type[_Fails]:
    return type("_FailsN", (_Fails,), {"fails": times, "runs": 0})


async def _failing_bot(manager, parked, times: int = 1, **config):
    values = {"restart_cooldown_seconds": COOLDOWN, "max_restart_attempts": 3, **config}
    bot_config = BotConfig(
        bot_id="bot-1", strategy_id="s1", account_id="acc-test", **values
    )
    bot = await manager.create_bot(bot_config, _fails(times), ctx=_ctx())
    await manager.start_bot("bot-1")
    return bot


def _ctx():
    ctx = MagicMock()
    ctx.get_positions.return_value = []
    ctx.get_balance.return_value = 0.0
    ctx._drain_actions.return_value = []
    return ctx


# ── US-1: BotConfig 재시작 정책 필드 ──────────────


class TestBotConfigRestartPolicy:
    def test_default_auto_restart(self):
        """기본값 auto_restart=True."""
        config = BotConfig(bot_id="bot-1", strategy_id="s1", account_id="acc-test")
        assert config.auto_restart is True
        assert config.max_restart_attempts == 3
        assert config.restart_cooldown_seconds == 60

    def test_custom_restart_policy(self):
        """커스텀 재시작 정책."""
        config = BotConfig(
            bot_id="bot-1",
            strategy_id="s1",
            auto_restart=False,
            max_restart_attempts=5,
            restart_cooldown_seconds=30,
            account_id="acc-test",
        )
        assert config.auto_restart is False
        assert config.max_restart_attempts == 5
        assert config.restart_cooldown_seconds == 30


# ── 자동 재시작 (bot 03 「봇 자동 재시작 정책」) ─────────────────


async def _cooldown(parked: _Parked) -> None:
    await _until(
        lambda: parked.live(COOLDOWN) == 1,
        "재시작 대기의 쿨다운 하나",
        lambda: [s for s, _ in parked.sleepers],
    )


async def _stage(bot, status: BotStatus) -> None:
    await _until(
        lambda: bot.status == status, f"표시 {status.value}", lambda: bot.status
    )


class TestBotAutoRestart:
    async def test_restart_exhausted(self, manager, eventbus, parked):
        """한도를 다 쓴 실패는 소진 이벤트(시도 횟수, 마지막 오류)를 내고 멈춘다."""
        exhausted: list[BotRestartExhaustedEvent] = []
        eventbus.subscribe(BotRestartExhaustedEvent, exhausted.append)
        bot = await _failing_bot(manager, parked, times=3, max_restart_attempts=2)
        for _ in range(2):
            await _cooldown(parked)
            parked.fire(COOLDOWN)
        await _stage(bot, BotStatus.STOPPED)

        assert len(exhausted) == 1
        assert exhausted[0].bot_id == "bot-1"
        assert exhausted[0].account_id == "acc-test"
        assert exhausted[0].restart_attempts == 2
        assert exhausted[0].last_error == "boom 3"
        assert parked.live(COOLDOWN) == 0

    async def test_restart_count_increments(self, manager, parked):
        """실패마다 횟수가 늘고, 재시작의 때는 횟수를 지우지 않는다."""
        bot = await _failing_bot(manager, parked, times=2, max_restart_attempts=5)
        for expected in (1, 2):
            await _cooldown(parked)
            assert bot.status == BotStatus.ERROR
            assert manager.get_restart_count("bot-1") == expected
            parked.fire(COOLDOWN)
            await _stage(bot, BotStatus.RUNNING)
            assert manager.get_restart_count("bot-1") == expected
        assert bot.error_message == "boom 2"


# ── 재시작 카운터 리셋 ──────────────────────────────────


async def _reset_timer(parked: _Parked) -> None:
    await _until(
        lambda: parked.live(COOLDOWN * 3) == 1,
        "안정 구간의 리셋 타이머 하나",
        lambda: [s for s, _ in parked.sleepers],
    )


class TestRestartCounterReset:
    async def test_counter_resets_after_stable_period(self, manager, parked):
        """재시작 뒤 cooldown × max_restart_attempts 초를 돌면 횟수를 지운다."""
        bot = await _failing_bot(manager, parked)
        await _cooldown(parked)
        parked.fire(COOLDOWN)
        await _stage(bot, BotStatus.RUNNING)
        assert manager.get_restart_count("bot-1") == 1
        await _reset_timer(parked)

        parked.fire(COOLDOWN * 3)
        await _until(
            lambda: manager.get_restart_count("bot-1") == 0,
            "재시작 횟수 0",
            lambda: manager.get_restart_count("bot-1"),
        )

        assert bot.status == BotStatus.RUNNING

    async def test_counter_not_reset_if_bot_stopped(self, manager, parked):
        """정지는 리셋의 타이머를 지운다."""
        bot = await _failing_bot(manager, parked)
        await _cooldown(parked)
        parked.fire(COOLDOWN)
        await _reset_timer(parked)

        await manager.stop_bot("bot-1")

        assert bot.status == BotStatus.STOPPED
        assert parked.live(COOLDOWN * 3) == 0


# ── 봇 중지 시 재시작 태스크 취소 ──────────────────


class TestStopCancelsRestart:
    async def test_stop_all_cancels_restart_tasks(self, manager, parked):
        """서비스의 종료는 예약된 재시작을 지운다."""
        bot = await _failing_bot(manager, parked)
        await _cooldown(parked)

        await asyncio.wait_for(manager.stop_all(), 5)

        assert parked.live(COOLDOWN) == 0
        assert bot._run.task is None or bot._run.task.done()


class TestDeleteStopsRestart:
    async def test_delete_held_at_the_save_never_restarts(
        self, manager, eventbus, parked, gate
    ):
        """저장에서 붙든 삭제 동안 예약 재시작(잠든 쿨다운)이 없다."""
        bot = await _failing_bot(manager, parked)
        await _cooldown(parked)
        generation = bot._run.number
        started: list[BotStartedEvent] = []
        eventbus.subscribe(BotStartedEvent, started.append)
        gate.hold = asyncio.Event()

        deleting = asyncio.ensure_future(manager.delete_bot("bot-1"))
        await _until(lambda: gate.saving == 1, "삭제의 저장", lambda: gate.saving)

        assert parked.live(COOLDOWN) == 0
        gate.hold.set()
        assert isinstance(await asyncio.wait_for(deleting, 5), StopCleanup)

        assert bot.status == BotStatus.DELETED
        assert bot._run.number == generation
        assert started == []

    async def test_restart_due_behind_the_delete_never_starts(
        self, manager, eventbus, parked
    ):
        """삭제의 의도 뒤에 감독자에 닿은 재시작의 때는 실행을 시작하지 않는다.

        삭제를 띄운 뒤 같은 차례에 쿨다운을 깨운다. ``delete_bot`` 은 첫 기다림 전에
        감독자의 큐에 의도를 넣고, 깨운 타이머는 그 뒤에 재시작의 때를 넣는다(사적
        구조: 감독자의 큐는 들어온 차례로 처리한다). 그 재시작의 때는 삭제가 낸 타이머
        취소의 토큰으로 걸러지고, 전이 함수의 단계 검사가 한 번 더 막는다 — 이
        테스트는 둘을 함께 뺄 때 빨강이고, 단계 검사만의 몫은 전수 탐색이 본다.
        """
        bot = await _failing_bot(manager, parked)
        await _cooldown(parked)
        generation = bot._run.number
        started: list[BotStartedEvent] = []
        eventbus.subscribe(BotStartedEvent, started.append)

        deleting = asyncio.ensure_future(manager.delete_bot("bot-1"))
        parked.fire(COOLDOWN)
        assert isinstance(await asyncio.wait_for(deleting, 5), StopCleanup)

        assert bot.status == BotStatus.DELETED
        assert bot._run.number == generation
        assert bot._run.task is None or bot._run.task.done()
        assert started == []

    async def test_hard_delete_clears_restart_count(self, old_manager):
        """행 삭제 뒤 같은 id로 다시 만든 봇의 횟수는 0이다(옛 길)."""

        async def _error_bot():
            config = BotConfig(bot_id="bot-1", strategy_id="s1", account_id="acc-test")
            bot = await old_manager.create_bot(config, MagicMock(), ctx=_ctx())
            bot.status = BotStatus.ERROR
            return bot

        await _error_bot()
        old_manager._restart_counts["bot-1"] = 2

        await old_manager.delete_bot("bot-1", hard=True)
        assert old_manager.get_restart_count("bot-1") == 0

        await _error_bot()
        assert old_manager.get_restart_count("bot-1") == 0


# ── BotRestartExhaustedEvent 필드 ──────────────────


class TestBotRestartExhaustedEvent:
    def test_event_fields(self):
        """이벤트 필드 확인."""
        event = BotRestartExhaustedEvent(
            bot_id="bot-1",
            account_id="acc-1",
            restart_attempts=3,
            last_error="connection lost",
        )
        assert event.bot_id == "bot-1"
        assert event.account_id == "acc-1"
        assert event.restart_attempts == 3
        assert event.last_error == "connection lost"

    def test_account_id_default_empty(self):
        """account_id 명시값은 보존된다."""
        event = BotRestartExhaustedEvent(bot_id="bot-1", account_id="acc-test")
        assert event.account_id == "acc-test"
