"""전략 배정·교체가 봇이 실제로 실행하는 전략 코드를 바꾸는지 (#2838).

실제 ``StrategyRegistry`` 에 등록한 전략 파일 둘(A는 ``AAA``, B는 ``BBB`` 를
산다)과 실제 ``BotManager``(스냅샷 포함)로, 전략 id를 바꾸는 세 경로
(``assign_strategy``·``change_strategy``·``update_bot``) 뒤 다음 주기의 주문이
어느 전략의 것인지, 준비·저장이 실패하면 봇이 하나도 바뀌지 않는지 본다.

공용 관리자는 새 길(감독자)과 멈춘 가짜 sleep이다. 행 삭제나 청산 삭제가 시험의
대상인 칸만 옛 길의 관리자(``old_manager``)를 받는다.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from ante.account.errors import AccountSuspendedError
from ante.account.models import Account, AccountStatus
from ante.bot import BotConfig, BotManager, BotStatus
from ante.bot.exceptions import (
    BotError,
    BotNotAcceptingSignals,
    BotNotFoundError,
    BotStateConflict,
)
from ante.bot.signal_key import SignalKeyManager
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    BotStartedEvent,
    BotStoppedEvent,
    NotificationEvent,
    OrderRequestEvent,
)
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    StrategyContext,
    StrategyMeta,
)
from ante.strategy.exceptions import (
    IncompatibleExchangeError,
    StrategyLoadError,
    StrategyNotFoundError,
)
from ante.strategy.loader import StrategyLoader
from ante.strategy.registry import StrategyRegistry
from ante.strategy.snapshot import StrategySnapshot

_SOURCE = """
from ante.strategy import Signal, Strategy, StrategyMeta


class {cls}(Strategy):
    meta = StrategyMeta(
        name="{name}",
        version="1.0.0",
        description="switch probe",
        exchange="{exchange}",
        accepts_external_signals={accepts},
    )
    starts = 0
    stops = 0

    def on_start(self):
        type(self).starts += 1

    def on_stop(self):
        type(self).stops += 1

    async def on_step(self, context):
        return [Signal(symbol="{symbol}", side="buy", quantity=1)]
"""

_TWO_CLASSES = """
from ante.strategy import Strategy, StrategyMeta


class First(Strategy):
    meta = StrategyMeta(name="first", version="1.0.0", description="x")

    async def on_step(self, context):
        return []


class Second(Strategy):
    meta = StrategyMeta(name="second", version="1.0.0", description="x")

    async def on_step(self, context):
        return []
"""


class FakeDataProvider(DataProvider):
    async def get_ohlcv(self, symbol, timeframe="1d", limit=100):
        import polars as pl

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


@pytest.fixture
def eventbus():
    return EventBus()


@pytest.fixture
def ctx():
    return StrategyContext(
        bot_id="bot1",
        data_provider=FakeDataProvider(),
        portfolio=FakePortfolioView(),
        order_view=FakeOrderView(),
    )


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    await database.connect()
    yield database
    try:
        await asyncio.wait_for(database.close(), timeout=5.0)
    except TimeoutError:
        pass


@pytest.fixture
async def account_service(db, eventbus):
    from ante.account.service import AccountService

    svc = AccountService(db=db, eventbus=eventbus)
    await svc.initialize()
    await svc.create(
        Account(
            account_id="acc-test",
            name="활성계좌",
            exchange="KRX",
            currency="KRW",
            broker_type="test",
            status=AccountStatus.ACTIVE,
            credentials={"app_key": "test", "app_secret": "test"},
        )
    )
    return svc


@pytest.fixture
async def signal_keys(db):
    keys = SignalKeyManager(db)
    await keys.initialize()
    return keys


@pytest.fixture
def snapshot_root(tmp_path):
    return tmp_path / "strategies"


class _Clock:
    """멈춰 있는 가짜 sleep: 잠든 쪽을 초의 값으로 센다. 깨우지 않는다."""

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


async def _until(condition, what: str, seconds: float = 5.0) -> None:
    """조건이 참이 될 때까지 차례를 넘긴다. 기한(초)을 넘기면 기다린 것을 적는다."""

    async def spin() -> None:
        while not condition():
            await asyncio.sleep(0)

    try:
        await asyncio.wait_for(spin(), seconds)
    except TimeoutError:
        pytest.fail(f"{seconds:g}초 안에 오지 않음: {what}")


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
async def manager(eventbus, db, account_service, signal_keys, snapshot_root, clock):
    m = BotManager(
        eventbus=eventbus,
        db=db,
        account_service=account_service,
        snapshot=StrategySnapshot(snapshot_root),
        signal_key_manager=signal_keys,
        sleep=clock.sleep,
    )
    await m.initialize()
    yield m
    try:
        await asyncio.wait_for(m.stop_all(), timeout=5.0)
    except TimeoutError:
        pass


@pytest.fixture
async def held(manager):
    """테스트가 붙든 사건들. 단언이 실패해도 관리자의 정리 전에 모두 놓는다."""
    events: list[asyncio.Event] = []
    yield events
    for event in events:
        event.set()


@pytest.fixture
async def old_manager(eventbus, db, account_service, signal_keys, snapshot_root):
    """청산 삭제와 행 삭제가 시험의 대상인 칸만 쓰는 옛 길의 관리자."""
    m = BotManager(
        eventbus=eventbus,
        db=db,
        account_service=account_service,
        snapshot=StrategySnapshot(snapshot_root),
        signal_key_manager=signal_keys,
        supervised=False,
    )
    await m.initialize()
    yield m
    for bot in list(m._bots.values()):
        if bot._run.task and not bot._run.task.done():
            bot._run.task.cancel()
    try:
        await asyncio.wait_for(m.stop_all(), timeout=5.0)
    except TimeoutError:
        pass


@pytest.fixture
def orders(eventbus):
    seen: list[OrderRequestEvent] = []
    eventbus.subscribe(OrderRequestEvent, seen.append, priority=1000)
    return seen


async def _register(db, tmp_path, source: str, name: str) -> str:
    src_dir = tmp_path / "src"
    src_dir.mkdir(exist_ok=True)
    filepath = src_dir / f"{name}.py"
    filepath.write_text(source, encoding="utf-8")
    registry = StrategyRegistry(db)
    await registry.initialize()
    record = await registry.register(
        filepath, StrategyMeta(name=name, version="1.0.0", description="probe")
    )
    return record.strategy_id


def _probe_source(
    cls: str, name: str, symbol: str, *, exchange="KRX", accepts=False
) -> str:
    return _SOURCE.format(
        cls=cls, name=name, symbol=symbol, exchange=exchange, accepts=accepts
    )


@pytest.fixture
async def strategies(db, tmp_path):
    a = await _register(db, tmp_path, _probe_source("ProbeA", "strat_a", "AAA"), "a")
    b = await _register(db, tmp_path, _probe_source("ProbeB", "strat_b", "BBB"), "b")
    return a, b


async def _create(manager, ctx, db, strategy_id: str):
    record = await StrategyRegistry(db).get(strategy_id)
    source = Path(record.filepath)
    config = BotConfig(
        bot_id="bot1",
        strategy_id=strategy_id,
        account_id="acc-test",
        interval_seconds=999,
    )
    return await manager.create_bot(
        config, StrategyLoader.load(source), ctx, source_path=source
    )


async def _next_order(orders: list, count: int) -> OrderRequestEvent:
    await _until(lambda: len(orders) > count, f"주문 요청 {count + 1}번째")
    return orders[count]


async def _db_strategy_ids(db) -> tuple[str, str]:
    row = await db.fetch_one(
        "SELECT strategy_id, config_json FROM bots WHERE bot_id = 'bot1'"
    )
    return row["strategy_id"], json.loads(row["config_json"])["strategy_id"]


def _snapshot_files(snapshot_root: Path) -> list[str]:
    return sorted(p.name for p in (snapshot_root / ".running" / "bot1").glob("*.py"))


async def _running_on_a(manager, ctx, db, orders, strategy_id: str):
    bot = await _create(manager, ctx, db, strategy_id)
    await manager.start_bot("bot1")
    assert (await _next_order(orders, 0)).symbol == "AAA"
    return bot


class TestSwitchRunsNewStrategy:
    async def test_assign_running_bot_runs_new_strategy(
        self, manager, ctx, db, orders, strategies
    ):
        a, b = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)
        old = bot.strategy

        await manager.assign_strategy("bot1", b)

        order = await _next_order(orders, 1)
        assert order.symbol == "BBB"
        assert order.strategy_id == b
        assert bot.status == BotStatus.RUNNING
        assert type(bot.strategy).meta.name == "strat_b"
        assert type(old).stops == 1
        assert type(bot.strategy).starts == 1
        assert await _db_strategy_ids(db) == (b, b)

    async def test_assign_stopped_bot_then_start_runs_new_strategy(
        self, manager, ctx, db, orders, strategies
    ):
        a, b = strategies
        await _running_on_a(manager, ctx, db, orders, a)
        await manager.stop_bot("bot1")

        await manager.assign_strategy("bot1", b)
        await manager.start_bot("bot1")

        assert (await _next_order(orders, 1)).symbol == "BBB"

    async def test_assign_created_bot_then_start_runs_new_strategy(
        self, manager, ctx, db, orders, strategies
    ):
        a, b = strategies
        await _create(manager, ctx, db, a)

        await manager.assign_strategy("bot1", b)
        await manager.start_bot("bot1")

        assert (await _next_order(orders, 0)).symbol == "BBB"

    @pytest.mark.parametrize("restart", ["start_bot", "resume_bot"])
    async def test_change_strategy_then_restart_runs_new_strategy(
        self, manager, ctx, db, orders, strategies, restart
    ):
        a, b = strategies
        await _running_on_a(manager, ctx, db, orders, a)
        await manager.stop_bot("bot1")

        await manager.change_strategy("bot1", b)
        await getattr(manager, restart)("bot1")

        assert (await _next_order(orders, 1)).symbol == "BBB"

    async def test_update_bot_strategy_then_start_runs_new_strategy(
        self, manager, ctx, db, orders, strategies
    ):
        a, b = strategies
        await _running_on_a(manager, ctx, db, orders, a)
        await manager.stop_bot("bot1")

        await manager.update_bot("bot1", strategy_id=b)
        await manager.start_bot("bot1")

        assert (await _next_order(orders, 1)).symbol == "BBB"
        assert await _db_strategy_ids(db) == (b, b)

    async def test_rotate_after_stopped_switch_judges_new_strategy(
        self, manager, ctx, db, orders, tmp_path, strategies
    ):
        accepts = await _register(
            db,
            tmp_path,
            _probe_source("ProbeS", "strat_s", "SSS", accepts=True),
            "s",
        )
        a, b = strategies
        bot = await _create(manager, ctx, db, accepts)
        await manager.start_bot("bot1")
        await _next_order(orders, 0)
        await manager.stop_bot("bot1")
        assert bot.strategy is not None

        await manager.change_strategy("bot1", b)

        with pytest.raises(BotNotAcceptingSignals):
            await manager.rotate_signal_key("bot1")


class TestSwitchIgnoresBytecodeCache:
    """이름·크기·수정 시각(초)이 같은 전략으로 바꿔도 새 코드가 묶인다 (#3269)."""

    _BASE_NS = 1_700_000_000 * 1_000_000_000

    @pytest.mark.parametrize("delta_ns", [0, 500_000_000])
    async def test_change_strategy_same_name_size_second_binds_new_code(
        self, manager, ctx, db, tmp_path, monkeypatch, delta_ns
    ):
        monkeypatch.setattr(sys, "dont_write_bytecode", False)
        monkeypatch.setattr(sys, "pycache_prefix", None)
        registry = StrategyRegistry(db)
        await registry.initialize()
        ids = []
        for folder, (cls, name, symbol), delta in (
            ("d1", ("ProbeA", "strat_a", "AAA"), 0),
            ("d2", ("ProbeB", "strat_b", "BBB"), delta_ns),
        ):
            path = tmp_path / folder / "s.py"
            path.parent.mkdir()
            path.write_text(_probe_source(cls, name, symbol), encoding="utf-8")
            os.utime(path, ns=(self._BASE_NS + delta, self._BASE_NS + delta))
            record = await registry.register(
                path, StrategyMeta(name=name, version="1.0.0", description="probe")
            )
            ids.append(record.strategy_id)
        first, second = (tmp_path / d / "s.py" for d in ("d1", "d2"))
        assert first.stat().st_size == second.stat().st_size

        bot = await _create(manager, ctx, db, ids[0])
        await manager.change_strategy("bot1", ids[1])

        assert bot.config.strategy_id == ids[1]
        assert bot._strategy_cls.meta.name == "strat_b"


class TestBotStartRefusesUnboundStrategy:
    async def test_config_only_change_refuses_start(
        self, manager, ctx, db, eventbus, strategies
    ):
        a, b = strategies
        bot = await _create(manager, ctx, db, a)
        started: list[BotStartedEvent] = []
        eventbus.subscribe(BotStartedEvent, started.append)
        bot.config.strategy_id = b

        with pytest.raises(BotError):
            await bot.start()

        assert bot.status == BotStatus.CREATED
        assert bot.strategy is None
        assert started == []

    async def test_rebind_refused_while_running(
        self, manager, ctx, db, orders, strategies
    ):
        a, b = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)
        cls_b = StrategyLoader.load(Path((await StrategyRegistry(db).get(b)).filepath))

        with pytest.raises(BotError):
            bot.rebind_strategy(b, cls_b)

        assert type(bot.strategy).meta.name == "strat_a"
        assert bot.status == BotStatus.RUNNING


async def _unregistered(db, tmp_path) -> str:
    return "nope_v1.0.0"


async def _missing_file(db, tmp_path) -> str:
    sid = await _register(db, tmp_path, _probe_source("ProbeM", "m", "MMM"), "m")
    (tmp_path / "src" / "m.py").unlink()
    return sid


async def _syntax_error(db, tmp_path) -> str:
    return await _register(db, tmp_path, "def broken(:\n", "broken")


async def _two_classes(db, tmp_path) -> str:
    return await _register(db, tmp_path, _TWO_CLASSES, "two")


async def _wrong_exchange(db, tmp_path) -> str:
    source = _probe_source("ProbeN", "n", "NNN", exchange="NASDAQ")
    return await _register(db, tmp_path, source, "nasdaq")


_FAILURES = {
    "unregistered": (_unregistered, StrategyNotFoundError),
    "missing_file": (_missing_file, StrategyLoadError),
    "syntax_error": (_syntax_error, StrategyLoadError),
    "two_classes": (_two_classes, StrategyLoadError),
    "wrong_exchange": (_wrong_exchange, IncompatibleExchangeError),
}


class TestFailedPreparationChangesNothing:
    @pytest.mark.parametrize("case", sorted(_FAILURES))
    async def test_assign_running_bot_keeps_old_strategy(
        self, manager, ctx, db, orders, tmp_path, snapshot_root, strategies, case
    ):
        a, b = strategies
        make, error = _FAILURES[case]
        target = await make(db, tmp_path)
        bot = await _running_on_a(manager, ctx, db, orders, a)
        generation = bot._run.number
        before = _snapshot_files(snapshot_root)

        with pytest.raises(error):
            await manager.assign_strategy("bot1", target)

        assert bot.status == BotStatus.RUNNING
        assert bot._run.number == generation
        assert bot.config.strategy_id == a
        assert await _db_strategy_ids(db) == (a, a)
        assert _snapshot_files(snapshot_root) == before
        await manager.stop_bot("bot1")
        await manager.start_bot("bot1")
        assert (await _next_order(orders, 1)).symbol == "AAA"

    @pytest.mark.parametrize("path", ["change_strategy", "update_bot"])
    async def test_stopped_paths_keep_old_strategy(
        self, manager, ctx, db, orders, tmp_path, strategies, path
    ):
        a, b = strategies
        target = await _wrong_exchange(db, tmp_path)
        await _running_on_a(manager, ctx, db, orders, a)
        await manager.stop_bot("bot1")

        with pytest.raises(IncompatibleExchangeError):
            if path == "change_strategy":
                await manager.change_strategy("bot1", target)
            else:
                await manager.update_bot("bot1", strategy_id=target)

        assert manager.get_bot("bot1").config.strategy_id == a
        assert await _db_strategy_ids(db) == (a, a)
        await manager.start_bot("bot1")
        assert (await _next_order(orders, 1)).symbol == "AAA"


class TestFailureAfterStopRollsBack:
    async def test_assign_save_failure_restores_old_strategy_and_stays_stopped(
        self, manager, ctx, db, orders, strategies, monkeypatch
    ):
        a, b = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)

        async def _fail(config):
            raise RuntimeError("db down")

        monkeypatch.setattr(manager, "_save_bot_config", _fail)
        with pytest.raises(RuntimeError, match="db down"):
            await manager.assign_strategy("bot1", b)
        monkeypatch.undo()

        assert bot.status == BotStatus.STOPPED
        assert bot.config.strategy_id == a
        assert await _db_strategy_ids(db) == (a, a)
        await manager.start_bot("bot1")
        assert (await _next_order(orders, 1)).symbol == "AAA"

    async def test_update_bot_budget_failure_restores_old_strategy(
        self, manager, ctx, db, orders, strategies
    ):
        a, b = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)
        await manager.stop_bot("bot1")

        with pytest.raises(Exception, match="treasury"):
            await manager.update_bot("bot1", strategy_id=b, budget=1000)

        assert bot.config.strategy_id == a
        assert await _db_strategy_ids(db) == (a, a)
        await manager.start_bot("bot1")
        assert (await _next_order(orders, 1)).symbol == "AAA"

    async def test_update_bot_save_failure_restores_old_strategy(
        self, manager, ctx, db, orders, strategies, monkeypatch
    ):
        a, b = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)
        await manager.stop_bot("bot1")

        async def _fail(config):
            raise RuntimeError("db down")

        monkeypatch.setattr(manager, "_save_bot_config", _fail)
        with pytest.raises(RuntimeError, match="db down"):
            await manager.update_bot("bot1", strategy_id=b)
        monkeypatch.undo()

        assert bot.config.strategy_id == a
        assert await _db_strategy_ids(db) == (a, a)
        await manager.start_bot("bot1")
        assert (await _next_order(orders, 1)).symbol == "AAA"


def _assert_bound(bot, strategy_id: str, name: str) -> None:
    assert bot.config.strategy_id == strategy_id
    assert bot._bound_strategy_id == strategy_id
    assert type(bot.strategy).meta.name == name


class TestRollbackRacingStart:
    """저장 안에서 부른 시작은 편집 뒤에 줄 서, 되돌린 옛 전략으로 돈다."""

    @pytest.mark.parametrize("kind", ["assign", "update", "budget"])
    async def test_start_asked_inside_runs_after_the_rollback(
        self, manager, ctx, db, orders, eventbus, strategies, monkeypatch, kind
    ):
        a, b = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)
        if kind != "assign":
            await manager.stop_bot("bot1")
        started = _started_events(eventbus)
        asked: list[str] = []

        async def _start_then_fail(bot_id):
            await manager.start_bot(bot_id)
            asked.append(bot_id)
            raise RuntimeError("down")

        class _StartingTreasury:
            def get(self, account_id):
                return self

            async def update_budget(self, bot_id, amount):
                await _start_then_fail(bot_id)

        async def _save(config):
            await _start_then_fail(config.bot_id)

        if kind == "budget":
            monkeypatch.setattr(manager, "_treasury_manager", _StartingTreasury())
        else:
            monkeypatch.setattr(manager, "_save_bot_config", _save)
        with pytest.raises(RuntimeError, match="down"):
            if kind == "assign":
                await manager.assign_strategy("bot1", b)
            elif kind == "update":
                await manager.update_bot("bot1", strategy_id=b)
            else:
                await manager.update_bot("bot1", strategy_id=b, budget=1000)
        monkeypatch.undo()
        await _until(lambda: bot.status == BotStatus.RUNNING, "편집 뒤에 줄 선 시작")

        assert asked == ["bot1"]
        assert len(started) == 1
        _assert_bound(bot, a, "strat_a")
        assert await _db_strategy_ids(db) == (a, a)
        assert (await _next_order(orders, 1)).symbol == "AAA"


_HOLD_SOURCE = """
import asyncio

from ante.strategy import Strategy, StrategyMeta


class ProbeH(Strategy):
    meta = StrategyMeta(name="strat_h", version="1.0.0", description="hold")
    release = asyncio.Event()
    swallowed = 0

    async def on_step(self, context):
        try:
            await asyncio.get_running_loop().create_future()
        except asyncio.CancelledError:
            type(self).swallowed += 1
            await type(self).release.wait()
        return []
"""


class TestStoppingRefusesSwitch:
    """정지 중(실행 끝냄이 정지의 취소를 삼킨 실행을 기다림)인 봇의 교체는 거부된다."""

    @pytest.mark.parametrize("path", ["assign_strategy", "change_strategy"])
    async def test_stopping_bot_refuses_switch(
        self, manager, held, ctx, db, tmp_path, strategies, path
    ):
        _, b = strategies
        h = await _register(db, tmp_path, _HOLD_SOURCE, "h")
        bot = await _create(manager, ctx, db, h)
        probe = bot._strategy_cls
        held.append(probe.release)
        await manager.start_bot("bot1")
        stopping = asyncio.create_task(manager.stop_bot("bot1"))
        try:
            await _until(
                lambda: probe.swallowed == 1 and bot.status == BotStatus.STOPPING,
                "정지의 취소를 삼킨 실행과 정지 중",
            )
            with pytest.raises(BotStateConflict):
                await asyncio.wait_for(getattr(manager, path)("bot1", b), 5.0)
        finally:
            probe.release.set()
            await asyncio.wait_for(stopping, 5.0)

        assert bot.status == BotStatus.STOPPED
        assert bot.config.strategy_id == h
        assert bot._bound_strategy_id == h
        assert bot._strategy_cls.meta.name == "strat_h"
        assert await _db_strategy_ids(db) == (h, h)


async def _db_row(db):
    return await db.fetch_one("SELECT status FROM bots WHERE bot_id = 'bot1'")


def _started_events(eventbus) -> list[BotStartedEvent]:
    seen: list[BotStartedEvent] = []
    eventbus.subscribe(BotStartedEvent, seen.append)
    return seen


CLEANUP = "봇 정리 미완 — 직접 확인 필요"
STALLED_LINE = "삭제가 멈춤 — 다시 삭제하세요"


def _notifications(eventbus) -> list[NotificationEvent]:
    seen: list[NotificationEvent] = []
    eventbus.subscribe(NotificationEvent, seen.append)
    return seen


def _hold_delete_save(db, monkeypatch, held) -> tuple[asyncio.Event, asyncio.Event]:
    """삭제의 저장(행을 deleted로 쓰기)을 관문에 붙잡는다. (닿음, 관문)."""
    entered, gate = asyncio.Event(), asyncio.Event()
    held.append(gate)
    original = db.execute

    async def _execute(sql, params=()):
        text = " ".join(sql.split()).upper()
        if text.startswith("UPDATE BOTS SET STATUS") and "deleted" in params:
            entered.set()
            await gate.wait()
        return await original(sql, params)

    monkeypatch.setattr(db, "execute", _execute)
    return entered, gate


class TestSwitchRacingDelete:
    """교체·배정·수정이 기다리는 사이에 삭제가 끼면 삭제된 봇에 쓰지 않는다 (#2698)."""

    async def test_assign_does_not_restart_bot_deleted_during_save(
        self, manager, ctx, db, orders, eventbus, strategies, monkeypatch
    ):
        a, b = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)
        started = _started_events(eventbus)
        original_save = manager._save_bot_config
        saved: list[str] = []

        async def _save_then_delete(config):
            await original_save(config)
            saved.append(config.strategy_id)
            await manager.delete_bot("bot1")

        generation = bot._run.number
        monkeypatch.setattr(manager, "_save_bot_config", _save_then_delete)
        await asyncio.gather(manager.assign_strategy("bot1", b), return_exceptions=True)
        await _until(lambda: bot.status == BotStatus.DELETED, "편집 뒤에 줄 선 삭제")

        assert saved == [b]
        assert started == []
        assert bot._run.number == generation
        assert bot._run.task is None or bot._run.task.done()
        assert manager.get_bot("bot1") is None
        assert (await _db_row(db))["status"] == "deleted"

    async def test_assign_does_not_restart_bot_hard_deleted_during_save(
        self, old_manager, ctx, db, orders, eventbus, strategies, monkeypatch
    ):
        manager = old_manager
        a, b = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)
        started = _started_events(eventbus)
        original_save = manager._save_bot_config

        async def _save_then_delete(config):
            await original_save(config)
            await manager.delete_bot("bot1", hard=True)

        generation = bot._run.number
        monkeypatch.setattr(manager, "_save_bot_config", _save_then_delete)
        with pytest.raises(Exception) as exc_info:
            await manager.assign_strategy("bot1", b)

        assert type(exc_info.value) is BotNotFoundError
        assert bot.status == BotStatus.DELETED
        assert started == []
        assert bot._run.number == generation
        assert bot._run.task is None or bot._run.task.done()
        assert await _db_row(db) is None

    @pytest.mark.parametrize("path", ["assign_strategy", "change_strategy"])
    async def test_switch_does_not_recreate_row_hard_deleted_during_prepare(
        self, old_manager, ctx, db, orders, strategies, monkeypatch, path
    ):
        manager = old_manager
        a, b = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)
        if path == "change_strategy":
            await manager.stop_bot("bot1")
        original_prepare = manager._prepare_strategy

        async def _prepare_then_delete(*args, **kwargs):
            cls = await original_prepare(*args, **kwargs)
            await manager.delete_bot("bot1", hard=True)
            return cls

        monkeypatch.setattr(manager, "_prepare_strategy", _prepare_then_delete)
        with pytest.raises(Exception) as exc_info:
            await getattr(manager, path)("bot1", b)

        assert type(exc_info.value) is BotNotFoundError
        assert await _db_row(db) is None
        assert bot._bound_strategy_id == a
        assert bot.status == BotStatus.DELETED

    async def test_update_strategy_does_not_recreate_row_hard_deleted_during_prepare(
        self, old_manager, ctx, db, orders, strategies, monkeypatch
    ):
        manager = old_manager
        a, b = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)
        await manager.stop_bot("bot1")
        original_prepare = manager._prepare_strategy

        async def _prepare_then_delete(*args, **kwargs):
            cls = await original_prepare(*args, **kwargs)
            await manager.delete_bot("bot1", hard=True)
            return cls

        monkeypatch.setattr(manager, "_prepare_strategy", _prepare_then_delete)
        with pytest.raises(Exception) as exc_info:
            await manager.update_bot("bot1", strategy_id=b)

        assert type(exc_info.value) is BotNotFoundError
        assert await _db_row(db) is None
        assert bot._bound_strategy_id == a

    async def test_bot_recreated_after_delete_accepts_switch_and_update(
        self, old_manager, ctx, db, orders, strategies
    ):
        manager = old_manager
        a, b = strategies
        await _running_on_a(manager, ctx, db, orders, a)
        await manager.delete_bot("bot1", hard=True)
        recreated = await _create(manager, ctx, db, a)

        await manager.assign_strategy("bot1", b)
        await manager.update_bot("bot1", interval_seconds=60)

        assert recreated.config.strategy_id == b
        assert recreated._bound_strategy_id == b
        assert recreated.config.interval_seconds == 60
        assert await _db_strategy_ids(db) == (b, b)


_FAIL_SOURCE = _probe_source("ProbeF", "strat_f", "FFF").replace(
    '        return [Signal(symbol="FFF", side="buy", quantity=1)]',
    '        raise RuntimeError("boom")',
)


class TestStartRacingDelete:
    """삭제가 진행되는 사이에 시작·재개가 봇을 다시 띄우지 않는다 (#2883)."""

    @pytest.mark.parametrize("initial", ["running", "restart_wait"])
    @pytest.mark.parametrize("path", ["start_bot", "resume_bot"])
    async def test_start_path_rejects_bot_being_deleted(
        self,
        manager,
        clock,
        held,
        ctx,
        db,
        orders,
        eventbus,
        strategies,
        tmp_path,
        monkeypatch,
        path,
        initial,
    ):
        a, _ = strategies
        if initial == "running":
            bot = await _running_on_a(manager, ctx, db, orders, a)
        else:
            f = await _register(db, tmp_path, _FAIL_SOURCE, "f")
            bot = await _create(manager, ctx, db, f)
            await manager.start_bot("bot1")
            await _until(lambda: clock.live(60) == 1, "실패 뒤의 재시작 대기")
            assert bot.status == BotStatus.ERROR
        count = manager.get_restart_count("bot1")
        started = _started_events(eventbus)
        generation = bot._run.number
        entered, gate = _hold_delete_save(db, monkeypatch, held)
        deleting = asyncio.create_task(manager.delete_bot("bot1"))
        try:
            await _until(entered.is_set, "삭제의 저장이 관문에 닿음")
            with pytest.raises(BotNotFoundError):
                await asyncio.wait_for(getattr(manager, path)("bot1"), 5.0)
            assert manager.get_restart_count("bot1") == count
        finally:
            gate.set()
            await asyncio.wait_for(deleting, 5.0)

        assert count == (0 if initial == "running" else 1)
        assert started == []
        assert bot._run.number == generation
        assert bot._run.task is None or bot._run.task.done()
        assert bot.status == BotStatus.DELETED
        assert manager.get_bot("bot1") is None
        assert (await _db_row(db))["status"] == "deleted"

    @pytest.mark.parametrize(
        ("path", "initial"),
        [
            ("start_bot", BotStatus.RUNNING),
            ("start_bot", BotStatus.ERROR),
            ("resume_bot", BotStatus.RUNNING),
            ("resume_bot", BotStatus.ERROR),
        ],
    )
    async def test_start_path_rejects_bot_being_hard_deleted(
        self,
        old_manager,
        ctx,
        db,
        orders,
        eventbus,
        strategies,
        monkeypatch,
        path,
        initial,
    ):
        manager = old_manager
        a, _ = strategies
        if initial == BotStatus.RUNNING:
            bot = await _running_on_a(manager, ctx, db, orders, a)
        else:
            bot = await _create(manager, ctx, db, a)
            bot.status = BotStatus.ERROR
        manager._restart_counts["bot1"] = 2
        started = _started_events(eventbus)
        seen_status: list[BotStatus] = []
        raised: list[BaseException] = []

        counts_after_call: list[int | None] = []

        async def _start_during_delete(target):
            seen_status.append(target.status)
            try:
                await getattr(manager, path)("bot1")
            except Exception as exc:
                raised.append(exc)
            counts_after_call.append(manager._restart_counts.get("bot1"))

        monkeypatch.setattr(manager, "_liquidate_positions", _start_during_delete)
        generation = bot._run.number
        await manager.delete_bot("bot1", handle_positions="liquidate", hard=True)

        expected_seen = (
            BotStatus.STOPPED if initial == BotStatus.RUNNING else BotStatus.ERROR
        )
        assert seen_status == [expected_seen]
        assert [type(e) for e in raised] == [BotNotFoundError]
        assert started == []
        assert bot._run.number == generation
        assert bot._run.task is None or bot._run.task.done()
        assert bot.status == BotStatus.DELETED
        assert manager.get_bot("bot1") is None
        assert counts_after_call == [2]
        assert manager._restart_counts.get("bot1") is None
        assert await _db_row(db) is None


def _fail_bot_row_write(db, monkeypatch) -> list[str]:
    """행을 deleted로 쓰거나 지우는 쓰기를 실패시킨다. 실패시킨 쓰기를 적는다."""
    failed: list[str] = []
    original = db.execute

    async def _execute(sql, params=()):
        text = " ".join(sql.split()).upper()
        if text.startswith("DELETE FROM BOTS") or (
            text.startswith("UPDATE BOTS SET STATUS") and "deleted" in params
        ):
            failed.append(text)
            raise RuntimeError("db write down")
        return await original(sql, params)

    monkeypatch.setattr(db, "execute", _execute)
    return failed


class _RefundDownOnce:
    """예산 환수가 처음 한 번만 실패하는 Treasury들. 환수의 호출을 적는다."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def get(self, account_id):
        return self

    def list_all(self):
        return []

    async def reclaim_bot_reservations(self, bot_id):
        return None

    async def release_budget(self, bot_id):
        if not self.calls:
            self.calls.append("down")
            raise RuntimeError("release_budget down")
        self.calls.append("released")
        return 1000.0


def _fail_detach(manager, signal_keys, monkeypatch, stage) -> list[str]:
    """삭제의 떼어내기 효과 하나를 실패시킨다. 실패시킨 효과를 적는다."""
    calls: list[str] = []

    async def _fail_async(*args, **kwargs):
        calls.append(stage)
        raise RuntimeError(f"{stage} down")

    def _fail_sync(*args, **kwargs):
        calls.append(stage)
        raise RuntimeError(f"{stage} down")

    if stage == "unregister_events":
        monkeypatch.setattr(manager, "_unregister_bot_events", _fail_sync)
    elif stage == "revoke":
        monkeypatch.setattr(signal_keys, "revoke", _fail_async)
    else:
        monkeypatch.setattr(manager._snapshot, "cleanup", _fail_sync)
    return calls


class TestUnfinishedDeleteAcceptsOnlyDelete:
    """삭제가 멈춘 봇은 목록에 남아 시작을 거부하고, 다시 삭제가 끝낸다 (#2701)."""

    @pytest.mark.parametrize("running", [False, True])
    async def test_stalled_delete_refuses_start_and_redelete_completes(
        self, manager, ctx, db, orders, eventbus, strategies, monkeypatch, running
    ):
        a, _ = strategies
        if running:
            bot = await _running_on_a(manager, ctx, db, orders, a)
        else:
            bot = await _create(manager, ctx, db, a)
        failed = _fail_bot_row_write(db, monkeypatch)
        with pytest.raises(BotStateConflict, match="다시 삭제"):
            await asyncio.wait_for(manager.delete_bot("bot1"), 5.0)
        monkeypatch.undo()
        started = _started_events(eventbus)

        assert len(failed) == 1
        assert manager.get_bot("bot1") is bot
        assert bot.status == (BotStatus.STOPPED if running else BotStatus.CREATED)
        row = await _db_row(db)
        assert row is not None
        assert row["status"] != "deleted"
        paths = ["start_bot", "resume_bot"] if running else ["start_bot"]
        for path in paths:
            with pytest.raises(BotNotFoundError):
                await getattr(manager, path)("bot1")
        assert started == []

        await asyncio.wait_for(manager.delete_bot("bot1"), 5.0)

        assert bot.status == BotStatus.DELETED
        assert manager.get_bot("bot1") is None
        assert (await _db_row(db))["status"] == "deleted"

    @pytest.mark.parametrize("running", [False, True])
    async def test_redelete_after_hard_delete_failure_completes(
        self, old_manager, ctx, db, orders, strategies, monkeypatch, running
    ):
        manager = old_manager
        a, _ = strategies
        if running:
            bot = await _running_on_a(manager, ctx, db, orders, a)
        else:
            bot = await _create(manager, ctx, db, a)
        _fail_bot_row_write(db, monkeypatch)
        with pytest.raises(RuntimeError, match="db write down"):
            await manager.delete_bot("bot1", hard=True)
        monkeypatch.undo()

        await manager.delete_bot("bot1", hard=True)

        assert bot.status == BotStatus.DELETED
        assert manager.get_bot("bot1") is None
        assert await _db_row(db) is None
        assert manager._unfinished_deletes == set()
        assert manager._deleting_bots == set()

    @pytest.mark.parametrize("running", [False, True])
    async def test_hard_delete_failure_leaves_bot_listed_and_refuses_start(
        self,
        old_manager,
        ctx,
        db,
        orders,
        eventbus,
        strategies,
        monkeypatch,
        running,
    ):
        manager = old_manager
        a, _ = strategies
        if running:
            bot = await _running_on_a(manager, ctx, db, orders, a)
        else:
            bot = await _create(manager, ctx, db, a)
        _fail_bot_row_write(db, monkeypatch)
        with pytest.raises(RuntimeError, match="db write down"):
            await manager.delete_bot("bot1", hard=True)
        monkeypatch.undo()
        started = _started_events(eventbus)

        assert manager.get_bot("bot1") is bot
        assert bot.status == (BotStatus.STOPPED if running else BotStatus.CREATED)
        row = await _db_row(db)
        assert row is not None
        assert row["status"] != "deleted"
        paths = ["start_bot", "resume_bot"] if running else ["start_bot"]
        for path in paths:
            with pytest.raises(BotStateConflict):
                await getattr(manager, path)("bot1")
        assert started == []

    @pytest.mark.parametrize("stage", ["unregister_events", "revoke", "snapshot"])
    async def test_detach_failure_still_finishes_the_delete_and_alerts(
        self,
        manager,
        ctx,
        db,
        orders,
        eventbus,
        strategies,
        monkeypatch,
        signal_keys,
        stage,
    ):
        a, _ = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)
        notes = _notifications(eventbus)
        calls = _fail_detach(manager, signal_keys, monkeypatch, stage)

        await asyncio.wait_for(manager.delete_bot("bot1"), 5.0)

        assert calls == [stage]
        assert bot.status == BotStatus.DELETED
        assert manager.get_bot("bot1") is None
        assert (await _db_row(db))["status"] == "deleted"
        cleanup = [n for n in notes if n.title == CLEANUP]
        assert len(cleanup) == 1
        assert STALLED_LINE not in cleanup[0].message

    async def test_refund_failure_stalls_the_delete_until_redelete(
        self, manager, ctx, db, orders, eventbus, strategies, monkeypatch
    ):
        a, _ = strategies
        treasuries = _RefundDownOnce()
        monkeypatch.setattr(manager, "_treasury_manager", treasuries)
        bot = await _running_on_a(manager, ctx, db, orders, a)
        notes = _notifications(eventbus)

        with pytest.raises(BotStateConflict, match="다시 삭제"):
            await asyncio.wait_for(manager.delete_bot("bot1"), 5.0)
        started = _started_events(eventbus)

        assert treasuries.calls == ["down"]
        assert manager.get_bot("bot1") is bot
        assert bot.status == BotStatus.STOPPED
        assert (await _db_row(db))["status"] != "deleted"
        cleanup = [n for n in notes if n.title == CLEANUP]
        assert len(cleanup) == 1
        assert STALLED_LINE in cleanup[0].message
        for path in ("start_bot", "resume_bot"):
            with pytest.raises(BotNotFoundError):
                await getattr(manager, path)("bot1")
        assert started == []

        await asyncio.wait_for(manager.delete_bot("bot1"), 5.0)

        assert treasuries.calls == ["down", "released"]
        assert bot.status == BotStatus.DELETED
        assert manager.get_bot("bot1") is None
        assert (await _db_row(db))["status"] == "deleted"

    async def test_assign_does_not_restart_bot_whose_delete_stalled_during_save(
        self, manager, ctx, db, orders, eventbus, strategies, monkeypatch
    ):
        a, b = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)
        started = _started_events(eventbus)
        notes = _notifications(eventbus)
        failed = _fail_bot_row_write(db, monkeypatch)
        original_save = manager._save_bot_config
        saved: list[str] = []

        async def _save_then_delete(config):
            await original_save(config)
            saved.append(config.strategy_id)
            await manager.delete_bot("bot1")

        monkeypatch.setattr(manager, "_save_bot_config", _save_then_delete)
        await asyncio.gather(manager.assign_strategy("bot1", b), return_exceptions=True)
        await _until(
            lambda: any(STALLED_LINE in n.message for n in notes),
            "편집 뒤에 줄 선 삭제의 멈춤",
        )
        monkeypatch.undo()

        assert saved == [b]
        assert len(failed) == 1
        assert started == []
        assert bot.status == BotStatus.STOPPED
        assert bot._run.task is None or bot._run.task.done()
        assert manager.get_bot("bot1") is bot
        with pytest.raises(BotNotFoundError):
            await manager.start_bot("bot1")
        assert started == []


class TestAssignRacingAccountSuspend:
    """배정의 정지 도중 계좌가 정지되면 배정은 봇을 다시 시작하지 않는다 (#3369)."""

    async def test_assign_does_not_restart_on_suspended_account(
        self, manager, ctx, db, orders, eventbus, strategies, account_service
    ):
        a, b = strategies
        bot = await _running_on_a(manager, ctx, db, orders, a)
        stopped = asyncio.Event()
        release = asyncio.Event()

        async def _hold_stop(event):
            stopped.set()
            await release.wait()

        eventbus.subscribe(BotStoppedEvent, _hold_stop)
        assign = asyncio.create_task(manager.assign_strategy("bot1", b))
        await asyncio.wait_for(stopped.wait(), timeout=5.0)

        await account_service.suspend("acc-test", reason="test", suspended_by="test")
        started = _started_events(eventbus)
        release.set()
        done, _ = await asyncio.wait([assign], timeout=5.0)

        assert assign in done
        assert isinstance(assign.exception(), AccountSuspendedError)
        assert bot.status == BotStatus.STOPPED
        assert bot.config.strategy_id == b
        assert bot._bound_strategy_id == b
        assert bot._strategy_cls.meta.name == "strat_b"
        assert bot.strategy is None
        assert await _db_strategy_ids(db) == (b, b)
        assert started == []


_PATHS = ["change", "assign_stopped", "assign_running", "update"]


@pytest.fixture
async def receivers(db, tmp_path):
    s = await _register(
        db, tmp_path, _probe_source("ProbeS", "strat_s", "SSS", accepts=True), "s"
    )
    t = await _register(
        db, tmp_path, _probe_source("ProbeT", "strat_t", "TTT", accepts=True), "t"
    )
    return s, t


async def _bot_for(manager, ctx, db, path: str, strategy_id: str):
    bot = await _create(manager, ctx, db, strategy_id)
    if path == "assign_running":
        await manager.start_bot("bot1")
    return bot


async def _switch(manager, path: str, strategy_id: str) -> None:
    if path == "change":
        await manager.change_strategy("bot1", strategy_id)
    elif path == "update":
        await manager.update_bot("bot1", strategy_id=strategy_id)
    else:
        await manager.assign_strategy("bot1", strategy_id)


async def _key_rows(db) -> int:
    row = await db.fetch_one("SELECT COUNT(*) AS n FROM signal_keys")
    return row["n"]


async def _fail_revoke(bot_id):
    raise RuntimeError("revoke down")


class TestSwitchRevokesSignalKey:
    """받지 않는 전략으로 바꾸면 봇의 시그널 키를 폐기한다 (#2873)."""

    @pytest.mark.parametrize("path", _PATHS)
    async def test_switch_to_non_receiver_revokes_and_old_key_stays_dead(
        self, manager, ctx, db, signal_keys, strategies, receivers, path
    ):
        a, _ = strategies
        s, t = receivers
        await _bot_for(manager, ctx, db, path, s)
        old_key = await signal_keys.get_key("bot1")
        assert old_key is not None

        await _switch(manager, path, a)

        assert await signal_keys.get_key("bot1") is None

        await _switch(manager, path, t)

        assert await manager.validate_signal_key(old_key) is None
        assert await manager.get_signal_key("bot1") is None
        assert await _key_rows(db) == 0
        assert await _db_strategy_ids(db) == (t, t)

    @pytest.mark.parametrize("path", _PATHS)
    async def test_switch_between_receivers_keeps_key(
        self, manager, ctx, db, signal_keys, receivers, path
    ):
        s, t = receivers
        await _bot_for(manager, ctx, db, path, s)
        key = await signal_keys.get_key("bot1")

        await _switch(manager, path, t)

        assert await manager.get_signal_key("bot1") == key
        assert await manager.validate_signal_key(key) == "bot1"

    @pytest.mark.parametrize("path", _PATHS)
    async def test_switch_between_non_receivers_issues_nothing(
        self, manager, ctx, db, strategies, path
    ):
        a, b = strategies
        await _bot_for(manager, ctx, db, path, a)

        await _switch(manager, path, b)

        assert await _key_rows(db) == 0
        assert await _db_strategy_ids(db) == (b, b)

    @pytest.mark.parametrize("path", _PATHS)
    async def test_rolled_back_save_keeps_key(
        self, manager, ctx, db, signal_keys, strategies, receivers, monkeypatch, path
    ):
        a, _ = strategies
        s, _ = receivers
        await _bot_for(manager, ctx, db, path, s)
        key = await signal_keys.get_key("bot1")

        async def _fail(config):
            raise RuntimeError("db down")

        monkeypatch.setattr(manager, "_save_bot_config", _fail)
        with pytest.raises(RuntimeError, match="db down"):
            await _switch(manager, path, a)
        monkeypatch.undo()

        assert await signal_keys.get_key("bot1") == key
        assert await _db_strategy_ids(db) == (s, s)

    async def test_rolled_back_update_budget_keeps_key(
        self, manager, ctx, db, signal_keys, strategies, receivers
    ):
        a, _ = strategies
        s, _ = receivers
        await _create(manager, ctx, db, s)
        key = await signal_keys.get_key("bot1")

        with pytest.raises(Exception, match="treasury"):
            await manager.update_bot("bot1", strategy_id=a, budget=1000)

        assert await signal_keys.get_key("bot1") == key
        assert await _db_strategy_ids(db) == (s, s)

    async def test_running_assign_restarts_even_when_revoke_fails(
        self,
        manager,
        ctx,
        db,
        eventbus,
        signal_keys,
        strategies,
        receivers,
        monkeypatch,
    ):
        a, _ = strategies
        s, _ = receivers
        bot = await _bot_for(manager, ctx, db, "assign_running", s)
        key = await signal_keys.get_key("bot1")
        started = _started_events(eventbus)
        monkeypatch.setattr(signal_keys, "revoke", _fail_revoke)

        with pytest.raises(RuntimeError, match="revoke down"):
            await manager.assign_strategy("bot1", a)
        monkeypatch.undo()

        assert len(started) == 1
        assert bot.status == BotStatus.RUNNING
        assert await signal_keys.get_key("bot1") == key
        assert await _db_strategy_ids(db) == (a, a)

    @pytest.mark.parametrize("path", ["change", "assign_stopped", "update"])
    async def test_stopped_switch_raises_when_revoke_fails(
        self,
        manager,
        ctx,
        db,
        signal_keys,
        strategies,
        receivers,
        monkeypatch,
        path,
    ):
        a, _ = strategies
        s, _ = receivers
        await _bot_for(manager, ctx, db, path, s)
        key = await signal_keys.get_key("bot1")
        monkeypatch.setattr(signal_keys, "revoke", _fail_revoke)

        with pytest.raises(RuntimeError, match="revoke down"):
            await _switch(manager, path, a)
        monkeypatch.undo()

        assert await signal_keys.get_key("bot1") == key
        assert await _db_strategy_ids(db) == (a, a)

    @pytest.mark.parametrize("revoke_fails", [False, True])
    async def test_refused_restart_still_revokes_and_its_error_wins(
        self,
        manager,
        ctx,
        db,
        eventbus,
        signal_keys,
        strategies,
        receivers,
        account_service,
        monkeypatch,
        caplog,
        revoke_fails,
    ):
        a, _ = strategies
        s, _ = receivers
        bot = await _bot_for(manager, ctx, db, "assign_running", s)
        key = await signal_keys.get_key("bot1")
        if revoke_fails:
            monkeypatch.setattr(signal_keys, "revoke", _fail_revoke)
        stopped = asyncio.Event()
        release = asyncio.Event()

        async def _hold_stop(event):
            stopped.set()
            await release.wait()

        eventbus.subscribe(BotStoppedEvent, _hold_stop)
        assign = asyncio.create_task(manager.assign_strategy("bot1", a))
        await asyncio.wait_for(stopped.wait(), timeout=5.0)
        await account_service.suspend("acc-test", reason="test", suspended_by="test")
        caplog.set_level("WARNING", logger="ante.bot.manager")
        release.set()
        done, _ = await asyncio.wait([assign], timeout=5.0)
        monkeypatch.undo()

        assert assign in done
        assert isinstance(assign.exception(), AccountSuspendedError)
        assert bot.status == BotStatus.STOPPED
        assert await _db_strategy_ids(db) == (a, a)
        warned = [
            r
            for r in caplog.records
            if r.name == "ante.bot.manager"
            and r.exc_info is not None
            and isinstance(r.exc_info[1], RuntimeError)
        ]
        if revoke_fails:
            assert await signal_keys.get_key("bot1") == key
            assert len(warned) == 1
            assert key not in caplog.text
        else:
            assert await signal_keys.get_key("bot1") is None
            assert warned == []

    async def test_cancelled_restart_still_revokes_and_stays_cancelled(
        self, manager, ctx, db, signal_keys, strategies, receivers, monkeypatch
    ):
        a, _ = strategies
        s, _ = receivers
        await _bot_for(manager, ctx, db, "assign_running", s)
        entered = asyncio.Event()

        async def _hang(bot):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(manager, "_refuse_suspended_account", _hang)
        assign = asyncio.create_task(manager.assign_strategy("bot1", a))
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        assign.cancel()
        done, _ = await asyncio.wait([assign], timeout=5.0)

        assert assign in done
        assert assign.cancelled()
        assert await signal_keys.get_key("bot1") is None


def test_every_public_switch_revokes_signal_key():
    import ast
    import inspect

    import ante.bot.manager as module

    tree = ast.parse(inspect.getsource(module))
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BotManager"
    )
    rebinding = {"rebind_strategy", "_rebind_and_save"}
    targets = []
    for fn in cls.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if fn.name.startswith("_"):
            continue
        called = {
            n.func.attr
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        }
        if called & rebinding:
            targets.append(fn.name)
            assert "_revoke_key_unless_receiving" in called, fn.name

    assert len(targets) >= 3, targets


async def _bot_with_stale_key(manager, ctx, db, signal_keys, path, strategy_id):
    bot = await _bot_for(manager, ctx, db, path, strategy_id)
    stale = await signal_keys.generate("bot1")
    return bot, stale


def _stopped_events(eventbus) -> list[BotStoppedEvent]:
    seen: list[BotStoppedEvent] = []
    eventbus.subscribe(BotStoppedEvent, seen.append)
    return seen


class TestSwitchToReceiverRevokesStaleKey:
    """받지 않는 전략의 봇에 남은 키는 받는 전략으로 바꿀 때 폐기된다 (#3384)."""

    @pytest.mark.parametrize("path", _PATHS)
    async def test_switch_to_receiver_revokes_stale_key(
        self, manager, ctx, db, signal_keys, strategies, receivers, path
    ):
        a, _ = strategies
        s, _ = receivers
        await _bot_with_stale_key(manager, ctx, db, signal_keys, path, a)

        await _switch(manager, path, s)

        assert await _key_rows(db) == 0
        assert await manager.get_signal_key("bot1") is None
        assert await _db_strategy_ids(db) == (s, s)

    @pytest.mark.parametrize("path", _PATHS)
    async def test_stale_key_fails_validation_after_switch(
        self, manager, ctx, db, signal_keys, strategies, receivers, path
    ):
        a, _ = strategies
        s, _ = receivers
        _, stale = await _bot_with_stale_key(manager, ctx, db, signal_keys, path, a)

        await _switch(manager, path, s)

        assert await manager.validate_signal_key(stale) is None

    @pytest.mark.parametrize("path", _PATHS)
    async def test_switch_between_receivers_never_revokes(
        self, manager, ctx, db, signal_keys, receivers, monkeypatch, path
    ):
        s, t = receivers
        await _bot_for(manager, ctx, db, path, s)
        key = await signal_keys.get_key("bot1")
        calls: list[str] = []
        original_revoke = signal_keys.revoke

        async def _spy(bot_id):
            calls.append(bot_id)
            return await original_revoke(bot_id)

        monkeypatch.setattr(signal_keys, "revoke", _spy)

        await _switch(manager, path, t)

        assert calls == []
        assert await signal_keys.get_key("bot1") == key
        assert await manager.validate_signal_key(key) == "bot1"

    @pytest.mark.parametrize("path", _PATHS)
    async def test_rolled_back_save_still_revokes_stale_key(
        self, manager, ctx, db, signal_keys, strategies, receivers, monkeypatch, path
    ):
        a, _ = strategies
        s, _ = receivers
        bot, _ = await _bot_with_stale_key(manager, ctx, db, signal_keys, path, a)

        async def _fail(config):
            raise RuntimeError("db down")

        monkeypatch.setattr(manager, "_save_bot_config", _fail)
        with pytest.raises(RuntimeError, match="db down"):
            await _switch(manager, path, s)
        monkeypatch.undo()

        assert await _key_rows(db) == 0
        assert await _db_strategy_ids(db) == (a, a)
        assert bot.config.strategy_id == a
        assert bot._strategy_cls.meta.name == "strat_a"

    @pytest.mark.parametrize("path", _PATHS)
    async def test_revoke_failure_does_not_start_switch(
        self,
        manager,
        ctx,
        db,
        eventbus,
        signal_keys,
        strategies,
        receivers,
        monkeypatch,
        path,
    ):
        a, _ = strategies
        s, _ = receivers
        bot, _ = await _bot_with_stale_key(manager, ctx, db, signal_keys, path, a)
        status = bot.status
        started = _started_events(eventbus)
        stopped = _stopped_events(eventbus)
        monkeypatch.setattr(signal_keys, "revoke", _fail_revoke)

        with pytest.raises(RuntimeError, match="revoke down"):
            await _switch(manager, path, s)
        monkeypatch.undo()

        assert bot.status == status
        assert started == []
        assert stopped == []
        assert bot.config.strategy_id == a
        assert bot._strategy_cls.meta.name == "strat_a"
        assert await _db_strategy_ids(db) == (a, a)
        assert await _key_rows(db) == 1
        assert await manager.get_signal_key("bot1") is None

    async def test_running_assign_revoke_failure_keeps_bot_running(
        self,
        manager,
        ctx,
        db,
        signal_keys,
        strategies,
        receivers,
        monkeypatch,
    ):
        a, _ = strategies
        s, _ = receivers
        bot, _ = await _bot_with_stale_key(
            manager, ctx, db, signal_keys, "assign_running", a
        )
        monkeypatch.setattr(signal_keys, "revoke", _fail_revoke)

        with pytest.raises(RuntimeError, match="revoke down"):
            await manager.assign_strategy("bot1", s)
        monkeypatch.undo()

        assert bot.status == BotStatus.RUNNING
        assert type(bot.strategy).meta.name == "strat_a"

    @pytest.mark.parametrize("path", ["change", "assign_running"])
    async def test_deleting_bot_skips_stale_revoke(
        self,
        manager,
        held,
        ctx,
        db,
        signal_keys,
        strategies,
        receivers,
        monkeypatch,
        path,
    ):
        a, _ = strategies
        s, _ = receivers
        bot, _ = await _bot_with_stale_key(manager, ctx, db, signal_keys, path, a)
        calls: list[str] = []
        entered, gate = asyncio.Event(), asyncio.Event()
        held.append(gate)
        original_revoke = signal_keys.revoke

        async def _paused_revoke(bot_id):
            calls.append(bot_id)
            if len(calls) == 1:
                entered.set()
                await gate.wait()
            return await original_revoke(bot_id)

        monkeypatch.setattr(signal_keys, "revoke", _paused_revoke)
        deleting = asyncio.create_task(manager.delete_bot("bot1"))
        try:
            await _until(entered.is_set, "삭제의 키 폐기가 관문에 닿음")
            with pytest.raises(BotStateConflict):
                await asyncio.wait_for(_switch(manager, path, s), 5.0)
            assert calls == ["bot1"]
            assert await _key_rows(db) == 1
            assert bot.config.strategy_id == a
        finally:
            gate.set()
            await asyncio.wait_for(deleting, 5.0)

        assert calls == ["bot1"]
        assert await _key_rows(db) == 0
        assert manager.get_bot("bot1") is None

    @pytest.mark.parametrize("failure", sorted(_FAILURES))
    @pytest.mark.parametrize("path", _PATHS)
    async def test_failed_preparation_keeps_stale_key(
        self, manager, ctx, db, tmp_path, signal_keys, strategies, path, failure
    ):
        a, _ = strategies
        make, error = _FAILURES[failure]
        await _bot_with_stale_key(manager, ctx, db, signal_keys, path, a)
        target = await make(db, tmp_path)

        with pytest.raises(error):
            await _switch(manager, path, target)

        assert await _key_rows(db) == 1


def test_every_public_switch_revokes_stale_key_before_rebinding():
    import ast
    import inspect

    import ante.bot.manager as module

    tree = ast.parse(inspect.getsource(module))
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BotManager"
    )
    rebinding = {"rebind_strategy", "_rebind_and_save"}
    targets = []
    for fn in cls.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if fn.name.startswith("_"):
            continue
        calls = [
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        ]
        if not {c.func.attr for c in calls} & rebinding:
            continue
        targets.append(fn.name)
        revokes = [
            c.lineno
            for c in calls
            if c.func.attr == "_revoke_stale_key_before_receiving"
        ]
        assert revokes, fn.name
        later = [c.lineno for c in calls if c.func.attr in rebinding | {"stop"}]
        assert min(revokes) < min(later), fn.name

    assert len(targets) >= 3, targets
