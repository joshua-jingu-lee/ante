"""BotManager 전략 배정/변경/재개 메서드 단위 테스트.

Refs #444
"""

import asyncio
import json

import pytest

from ante.bot import BotConfig, BotError, BotManager, BotStatus
from ante.bot.exceptions import BotAlreadyExistsError, BotStateConflict
from ante.core import Database
from ante.eventbus import EventBus
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    Strategy,
    StrategyContext,
    StrategyMeta,
)
from ante.strategy.registry import StrategyRegistry

# ── Fake 구현체 ──────────────────────────────────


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


class SimpleStrategy(Strategy):
    meta = StrategyMeta(name="simple", version="1.0.0", description="test")

    async def on_step(self, context):
        return []


class FailingStrategy(Strategy):
    """failed 를 거짓으로 둔 뒤의 첫 스텝만 실패한다."""

    meta = StrategyMeta(name="failing", version="1.0.0", description="test")
    failed = False

    async def on_step(self, context):
        if not FailingStrategy.failed:
            FailingStrategy.failed = True
            raise RuntimeError("boom")
        return []


async def _until(condition, seconds: float = 5.0) -> None:
    """조건이 참이 될 때까지 차례를 넘긴다. 시간의 상한(초)을 넘으면 실패한다."""

    async def spin() -> None:
        while not condition():
            await asyncio.sleep(0)

    await asyncio.wait_for(spin(), seconds)


async def _restart_wait_bot(manager, ctx):
    """실제 실패로 재시작 대기(표시 ERROR)에 둔 봇."""
    config = BotConfig(
        bot_id="bot1", strategy_id="s1", interval_seconds=999, account_id="acc-test"
    )
    FailingStrategy.failed = False
    bot = await manager.create_bot(config, FailingStrategy, ctx)
    await manager.start_bot("bot1")
    await _until(lambda: bot.status == BotStatus.ERROR)
    return bot


# ── Fixtures ─────────────────────────────────────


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


@pytest.fixture(autouse=True)
async def _stop_every_manager(db, monkeypatch):
    """이 파일에서 초기화한 관리자를 DB를 닫기 전에 모두 멈춘다(단언이 실패해도)."""
    made: list[BotManager] = []
    real = BotManager.initialize

    async def initialize(self, *args, **kwargs):
        made.append(self)
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(BotManager, "initialize", initialize)
    yield
    for made_manager in made:
        await asyncio.wait_for(made_manager.stop_all(), timeout=5.0)


@pytest.fixture
async def manager(eventbus, db):
    m = BotManager(eventbus=eventbus, db=db)
    await m.initialize()
    yield m
    await asyncio.wait_for(m.stop_all(), timeout=5.0)


@pytest.fixture
async def old_manager(eventbus, db):
    """행 삭제(hard)를 시험하는 칸만 쓰는 옛 길의 관리자."""
    m = BotManager(eventbus=eventbus, db=db, supervised=False)
    await m.initialize()
    yield m
    await asyncio.wait_for(m.stop_all(), timeout=5.0)


_S2_SOURCE = """
from ante.strategy import Strategy, StrategyMeta


class S2Strategy(Strategy):
    meta = StrategyMeta(name="s2", version="1.0.0", description="test")

    async def on_step(self, context):
        return []
"""


@pytest.fixture
async def s2(db, tmp_path):
    """배정·교체 대상으로 실제 등록한 전략의 id (#2838: 준비 단계가 파일을 로드)."""
    filepath = tmp_path / "s2.py"
    filepath.write_text(_S2_SOURCE, encoding="utf-8")
    registry = StrategyRegistry(db)
    await registry.initialize()
    meta = StrategyMeta(name="s2", version="1.0.0", description="test")
    return (await registry.register(filepath, meta)).strategy_id


# ── assign_strategy ──────────────────────────────


class TestAssignStrategy:
    async def test_assign_to_stopped_bot(self, manager, ctx, s2):
        """중지 상태 봇에 전략 배정."""
        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="acc-test")
        await manager.create_bot(config, SimpleStrategy, ctx)

        await manager.assign_strategy("bot1", s2)

        bot = manager.get_bot("bot1")
        assert bot.config.strategy_id == s2

    async def test_assign_to_running_bot_restarts(self, manager, ctx, s2):
        """running 봇에 전략 배정 시 중지 후 재시작."""
        config = BotConfig(
            bot_id="bot1", strategy_id="s1", interval_seconds=999, account_id="acc-test"
        )
        await manager.create_bot(config, SimpleStrategy, ctx)
        await manager.start_bot("bot1")
        assert manager.get_bot("bot1").status == BotStatus.RUNNING

        await manager.assign_strategy("bot1", s2)

        bot = manager.get_bot("bot1")
        assert bot.config.strategy_id == s2
        assert bot.status == BotStatus.RUNNING

    async def test_assign_updates_db(self, manager, ctx, db, s2):
        """전략 배정 시 DB에 strategy_id가 갱신된다."""
        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="acc-test")
        await manager.create_bot(config, SimpleStrategy, ctx)

        await manager.assign_strategy("bot1", s2)

        row = await db.fetch_one("SELECT strategy_id FROM bots WHERE bot_id = 'bot1'")
        assert row["strategy_id"] == s2

    async def test_assign_not_found_raises(self, manager):
        """존재하지 않는 봇이면 예외."""
        with pytest.raises(BotError, match="not found"):
            await manager.assign_strategy("nonexistent", "s1")

    async def test_assign_to_created_bot(self, manager, ctx, s2):
        """created 상태 봇에 전략 배정."""
        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="acc-test")
        await manager.create_bot(config, SimpleStrategy, ctx)
        assert manager.get_bot("bot1").status == BotStatus.CREATED

        await manager.assign_strategy("bot1", s2)

        assert manager.get_bot("bot1").config.strategy_id == s2


# ── change_strategy ──────────────────────────────


class TestChangeStrategy:
    async def test_change_stopped_bot(self, manager, ctx, s2):
        """중지 상태 봇의 전략 교체."""
        config = BotConfig(
            bot_id="bot1", strategy_id="s1", interval_seconds=999, account_id="acc-test"
        )
        await manager.create_bot(config, SimpleStrategy, ctx)
        await manager.start_bot("bot1")
        await manager.stop_bot("bot1")
        assert manager.get_bot("bot1").status == BotStatus.STOPPED

        await manager.change_strategy("bot1", s2)

        assert manager.get_bot("bot1").config.strategy_id == s2

    async def test_change_running_raises(self, manager, ctx):
        """running 봇 전략 변경 시 예외."""
        config = BotConfig(
            bot_id="bot1", strategy_id="s1", interval_seconds=999, account_id="acc-test"
        )
        await manager.create_bot(config, SimpleStrategy, ctx)
        await manager.start_bot("bot1")

        with pytest.raises(BotStateConflict, match="지금 상태에서 받을 수 없는 요청"):
            await manager.change_strategy("bot1", "s2")
        assert manager.get_bot("bot1").config.strategy_id == "s1"

    async def test_change_updates_db(self, manager, ctx, db, s2):
        """전략 교체 시 DB에 strategy_id가 갱신된다."""
        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="acc-test")
        await manager.create_bot(config, SimpleStrategy, ctx)

        await manager.change_strategy("bot1", s2)

        row = await db.fetch_one("SELECT strategy_id FROM bots WHERE bot_id = 'bot1'")
        assert row["strategy_id"] == s2

    async def test_change_not_found_raises(self, manager):
        """존재하지 않는 봇이면 예외."""
        with pytest.raises(BotError, match="not found"):
            await manager.change_strategy("nonexistent", "s1")

    async def test_change_created_bot(self, manager, ctx, s2):
        """created 상태 봇의 전략 교체 가능."""
        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="acc-test")
        await manager.create_bot(config, SimpleStrategy, ctx)

        await manager.change_strategy("bot1", s2)

        assert manager.get_bot("bot1").config.strategy_id == s2

    async def test_change_in_restart_wait_raises(self, manager, ctx, s2):
        """재시작 대기(error) 봇의 전략 교체는 상태 충돌이다."""
        await _restart_wait_bot(manager, ctx)

        with pytest.raises(BotStateConflict):
            await manager.change_strategy("bot1", s2)

        assert manager.get_bot("bot1").config.strategy_id == "s1"


# ── resume_bot ───────────────────────────────────


class TestResumeBot:
    async def test_resume_stopped_bot(self, manager, ctx):
        """stopped 봇 재시작."""
        config = BotConfig(
            bot_id="bot1", strategy_id="s1", interval_seconds=999, account_id="acc-test"
        )
        await manager.create_bot(config, SimpleStrategy, ctx)
        await manager.start_bot("bot1")
        await manager.stop_bot("bot1")
        assert manager.get_bot("bot1").status == BotStatus.STOPPED

        await manager.resume_bot("bot1")

        assert manager.get_bot("bot1").status == BotStatus.RUNNING

    async def test_resume_in_restart_wait_runs_at_once_and_clears(self, manager, ctx):
        """재시작 대기(error) 봇의 재개는 바로 시작하고 오류와 횟수를 지운다."""
        bot = await _restart_wait_bot(manager, ctx)
        assert bot.error_message == "boom"
        assert manager.get_restart_count("bot1") == 1

        await manager.resume_bot("bot1")

        assert bot.status == BotStatus.RUNNING
        assert bot.error_message is None
        assert manager.get_restart_count("bot1") == 0

    async def test_resume_running_is_idempotent(self, manager, ctx):
        """running 봇 재개는 성공하고 실행을 하나만 둔다."""
        config = BotConfig(
            bot_id="bot1", strategy_id="s1", interval_seconds=999, account_id="acc-test"
        )
        await manager.create_bot(config, SimpleStrategy, ctx)
        await manager.start_bot("bot1")

        await manager.resume_bot("bot1")
        bot = manager.get_bot("bot1")
        assert bot.status == BotStatus.RUNNING
        assert bot._run.number == 1

    async def test_resume_created_starts(self, manager, ctx):
        """created 상태 봇 재개는 시작과 같다."""
        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="acc-test")
        await manager.create_bot(config, SimpleStrategy, ctx)
        assert manager.get_bot("bot1").status == BotStatus.CREATED

        await manager.resume_bot("bot1")
        assert manager.get_bot("bot1").status == BotStatus.RUNNING

    async def test_resume_not_found_raises(self, manager):
        """존재하지 않는 봇 재개 시 예외."""
        with pytest.raises(BotError, match="not found"):
            await manager.resume_bot("nonexistent")


# ── stop_bot suppress_notification ──────────────


class TestStopBotSuppressNotification:
    async def test_suppress_false_publishes_notification(self, manager, eventbus, ctx):
        """suppress_notification=False(기본값)이면 NotificationEvent가 발행된다."""
        from ante.eventbus.events import NotificationEvent

        notifications: list[NotificationEvent] = []
        eventbus.subscribe(NotificationEvent, lambda e: notifications.append(e))

        config = BotConfig(
            bot_id="bot1", strategy_id="s1", interval_seconds=999, account_id="acc-test"
        )
        await manager.create_bot(config, SimpleStrategy, ctx)
        await manager.start_bot("bot1")
        await manager.stop_bot("bot1")

        stop_notifs = [n for n in notifications if n.title == "봇 중지"]
        assert len(stop_notifs) == 1

    async def test_suppress_true_skips_notification(self, manager, eventbus, ctx):
        """suppress_notification=True이면 NotificationEvent가 발행되지 않는다."""
        from ante.eventbus.events import NotificationEvent

        notifications: list[NotificationEvent] = []
        eventbus.subscribe(NotificationEvent, lambda e: notifications.append(e))

        config = BotConfig(
            bot_id="bot1", strategy_id="s1", interval_seconds=999, account_id="acc-test"
        )
        await manager.create_bot(config, SimpleStrategy, ctx)
        await manager.start_bot("bot1")
        await manager.stop_bot("bot1", suppress_notification=True)

        stop_notifs = [n for n in notifications if n.title == "봇 중지"]
        assert len(stop_notifs) == 0

    async def test_suppress_is_one_shot(self, manager, eventbus, ctx):
        """suppress는 1회성이다. 두 번째 stop에서는 알림이 발행된다."""
        from ante.eventbus.events import NotificationEvent

        notifications: list[NotificationEvent] = []
        eventbus.subscribe(NotificationEvent, lambda e: notifications.append(e))

        config = BotConfig(
            bot_id="bot1", strategy_id="s1", interval_seconds=999, account_id="acc-test"
        )
        await manager.create_bot(config, SimpleStrategy, ctx)

        # 1회차: suppress
        await manager.start_bot("bot1")
        await manager.stop_bot("bot1", suppress_notification=True)
        stop_notifs_1 = [n for n in notifications if n.title == "봇 중지"]
        assert len(stop_notifs_1) == 0

        # 2회차: 기본값 (알림 발행)
        await manager.start_bot("bot1")
        await manager.stop_bot("bot1")
        stop_notifs_2 = [n for n in notifications if n.title == "봇 중지"]
        assert len(stop_notifs_2) == 1

    async def test_suppress_preserves_bot_stopped_event(self, manager, eventbus, ctx):
        """suppress_notification=True여도 BotStoppedEvent는 정상 발행된다."""
        from ante.eventbus.events import BotStoppedEvent

        stopped_events: list[BotStoppedEvent] = []
        eventbus.subscribe(BotStoppedEvent, lambda e: stopped_events.append(e))

        config = BotConfig(
            bot_id="bot1", strategy_id="s1", interval_seconds=999, account_id="acc-test"
        )
        await manager.create_bot(config, SimpleStrategy, ctx)
        await manager.start_bot("bot1")
        await manager.stop_bot("bot1", suppress_notification=True)

        assert len(stopped_events) == 1
        assert stopped_events[0].bot_id == "bot1"


# ── update_bot ──────────────────────────────────


class TestUpdateBot:
    async def test_update_name(self, manager, ctx):
        """중지 상태 봇의 이름 변경."""
        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="acc-test")
        await manager.create_bot(config, SimpleStrategy, ctx)

        bot = await manager.update_bot("bot1", name="new-name")

        assert bot.config.name == "new-name"

    async def test_update_interval(self, manager, ctx):
        """실행 간격 변경."""
        config = BotConfig(
            bot_id="bot1", strategy_id="s1", interval_seconds=60, account_id="acc-test"
        )
        await manager.create_bot(config, SimpleStrategy, ctx)

        bot = await manager.update_bot("bot1", interval_seconds=120)

        assert bot.config.interval_seconds == 120

    async def test_update_multiple_fields(self, manager, ctx):
        """여러 필드 동시 변경."""
        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="acc-test")
        await manager.create_bot(config, SimpleStrategy, ctx)

        bot = await manager.update_bot(
            "bot1",
            name="updated",
            interval_seconds=300,
            auto_restart=False,
            max_restart_attempts=5,
        )

        assert bot.config.name == "updated"
        assert bot.config.interval_seconds == 300
        assert bot.config.auto_restart is False
        assert bot.config.max_restart_attempts == 5

    async def test_update_preserves_unchanged_fields(self, manager, ctx):
        """변경하지 않은 필드는 기존 값 유지."""
        config = BotConfig(
            bot_id="bot1",
            strategy_id="s1",
            name="original",
            interval_seconds=60,
            auto_restart=True,
            account_id="acc-test",
        )
        await manager.create_bot(config, SimpleStrategy, ctx)

        await manager.update_bot("bot1", name="updated")

        bot = manager.get_bot("bot1")
        assert bot.config.name == "updated"
        assert bot.config.interval_seconds == 60
        assert bot.config.auto_restart is True
        assert bot.config.strategy_id == "s1"

    async def test_update_running_raises(self, manager, ctx):
        """running 상태에서 수정 시 예외."""
        config = BotConfig(
            bot_id="bot1", strategy_id="s1", interval_seconds=999, account_id="acc-test"
        )
        await manager.create_bot(config, SimpleStrategy, ctx)
        await manager.start_bot("bot1")

        with pytest.raises(BotStateConflict, match="지금 상태에서 받을 수 없는 요청"):
            await manager.update_bot("bot1", name="x")
        assert manager.get_bot("bot1").config.name != "x"

    async def test_update_created_allowed(self, manager, ctx):
        """created 상태에서 수정 허용."""
        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="acc-test")
        await manager.create_bot(config, SimpleStrategy, ctx)
        assert manager.get_bot("bot1").status == BotStatus.CREATED

        bot = await manager.update_bot("bot1", name="updated")
        assert bot.config.name == "updated"

    async def test_update_in_restart_wait_raises(self, manager, ctx):
        """재시작 대기(error)에서 수정은 상태 충돌이다."""
        await _restart_wait_bot(manager, ctx)

        with pytest.raises(BotStateConflict):
            await manager.update_bot("bot1", name="fixed")

        assert manager.get_bot("bot1").config.name != "fixed"

    async def test_update_saves_to_db(self, manager, ctx, db):
        """수정 결과가 DB에 반영된다."""
        config = BotConfig(
            bot_id="bot1", strategy_id="s1", name="old", account_id="acc-test"
        )
        await manager.create_bot(config, SimpleStrategy, ctx)

        await manager.update_bot("bot1", name="new")

        row = await db.fetch_one("SELECT config_json FROM bots WHERE bot_id = 'bot1'")
        import json

        saved = json.loads(row["config_json"])
        assert saved["name"] == "new"

    async def test_update_not_found_raises(self, manager):
        """존재하지 않는 봇 수정 시 예외."""
        with pytest.raises(BotError, match="not found"):
            await manager.update_bot("nonexistent", name="x")

    async def test_update_no_changes_returns_bot(self, manager, ctx):
        """변경 사항 없으면 그대로 반환."""
        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="acc-test")
        await manager.create_bot(config, SimpleStrategy, ctx)

        bot = await manager.update_bot("bot1")
        assert bot.config.bot_id == "bot1"


# ── Refs #1457: BotConfig DB 라운드트립 보존 ──────────────────────────────


def _bot_config_default(name: str):
    """``BotConfig`` dataclass field default 를 직접 조회한다 (테스트 SSOT).

    Refs #1457 task 7: 테스트도 default 값을 하드코딩하지 않고 dataclass
    field default 에서 가져온다. manager helper 와 동일한 SSOT 를 사용해
    SSOT 불일치 회귀를 방지한다.
    """

    import dataclasses

    for field in dataclasses.fields(BotConfig):
        if field.name == name:
            if field.default is not dataclasses.MISSING:
                return field.default
            raise KeyError(f"BotConfig field {name!r} has no default")
    raise KeyError(f"BotConfig has no field {name!r}")


class TestBotConfigDBRoundtrip:
    """``_save_bot_config`` 와 ``load_from_db`` 의 runtime control 라운드트립.

    Refs #1457 — Implementation Plan v2 의 case A/B1/B2/C1/C2/C3/D 를 커버한다.
    """

    @pytest.mark.parametrize("auto_restart", [True, False])
    async def test_full_roundtrip_runtime_controls(
        self, manager, eventbus, ctx, db, auto_restart
    ):
        """case A: 5필드 + auto_restart 가 라운드트립 후 보존된다.

        ``auto_restart`` 는 True/False 모두 보존되어야 한다.
        """
        config = BotConfig(
            bot_id="bot-roundtrip",
            strategy_id="s1",
            account_id="acc-test",
            interval_seconds=120,
            auto_restart=auto_restart,
            max_restart_attempts=5,
            restart_cooldown_seconds=180,
            step_timeout_seconds=45,
            max_signals_per_step=80,
        )
        await manager.create_bot(config, SimpleStrategy, ctx)

        # 새 매니저로 DB 에서 다시 로드 — 프로세스 재시작 시뮬레이션
        manager2 = BotManager(eventbus=eventbus, db=db)
        await manager2.initialize()
        count = await manager2.load_from_db()
        assert count == 1

        loaded = manager2.get_bot("bot-roundtrip")
        assert loaded is not None
        assert loaded.config.interval_seconds == 120
        assert loaded.config.auto_restart is auto_restart
        assert loaded.config.max_restart_attempts == 5
        assert loaded.config.restart_cooldown_seconds == 180
        assert loaded.config.step_timeout_seconds == 45
        assert loaded.config.max_signals_per_step == 80

    async def test_recreate_after_hard_delete_moves_account_column(
        self, old_manager, ctx, db
    ):
        """hard delete 뒤 같은 bot_id 를 다른 계좌로 만들면 컬럼도 새 계좌로 바뀐다."""
        manager = old_manager
        await manager.create_bot(
            BotConfig(bot_id="bot-move", strategy_id="s1", account_id="acc-a"),
            SimpleStrategy,
            ctx,
        )
        await manager.delete_bot("bot-move", hard=True)
        await manager.create_bot(
            BotConfig(bot_id="bot-move", strategy_id="s2", account_id="acc-b"),
            SimpleStrategy,
            ctx,
        )

        row = await db.fetch_one(
            "SELECT strategy_id, account_id, config_json FROM bots WHERE bot_id = ?",
            ("bot-move",),
        )
        stored = json.loads(row["config_json"])
        assert (row["strategy_id"], row["account_id"]) == ("s2", "acc-b")
        assert (stored["strategy_id"], stored["account_id"]) == ("s2", "acc-b")

    async def test_save_persists_all_runtime_control_keys(self, manager, ctx, db):
        """``_save_bot_config`` 가 5 runtime control 키를 ``config_json`` 에 직렬화한다.

        Refs #1457: 누락 시 ``load_from_db`` 가 default 로 복원해버려 silent
        값 회귀가 발생한다.
        """
        import json as _json

        config = BotConfig(
            bot_id="bot-save",
            strategy_id="s1",
            account_id="acc-test",
            interval_seconds=90,
            auto_restart=False,
            max_restart_attempts=4,
            restart_cooldown_seconds=120,
            step_timeout_seconds=60,
            max_signals_per_step=42,
        )
        await manager.create_bot(config, SimpleStrategy, ctx)

        row = await db.fetch_one(
            "SELECT config_json FROM bots WHERE bot_id = 'bot-save'"
        )
        saved = _json.loads(row["config_json"])

        assert saved["interval_seconds"] == 90
        assert saved["auto_restart"] is False
        assert saved["max_restart_attempts"] == 4
        assert saved["restart_cooldown_seconds"] == 120
        assert saved["step_timeout_seconds"] == 60
        assert saved["max_signals_per_step"] == 42

    async def test_missing_legacy_row_restores_dataclass_defaults(
        self, manager, eventbus, db
    ):
        """case B1: 5필드가 모두 누락된 legacy row 는 dataclass default 로 복원된다."""
        import json as _json

        legacy_config = _json.dumps({"interval_seconds": 60})
        await db.execute(
            """INSERT INTO bots
               (bot_id, name, strategy_id, account_id, config_json, status)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("legacy-bot", "legacy", "s1", "acc-test", legacy_config, "created"),
        )

        manager2 = BotManager(eventbus=eventbus, db=db)
        await manager2.initialize()
        count = await manager2.load_from_db()
        assert count == 1

        bot = manager2.get_bot("legacy-bot")
        assert bot is not None
        # SSOT: BotConfig dataclass field default
        assert bot.config.interval_seconds == 60
        assert bot.config.auto_restart == _bot_config_default("auto_restart")
        assert bot.config.max_restart_attempts == _bot_config_default(
            "max_restart_attempts"
        )
        assert bot.config.restart_cooldown_seconds == _bot_config_default(
            "restart_cooldown_seconds"
        )
        assert bot.config.step_timeout_seconds == _bot_config_default(
            "step_timeout_seconds"
        )
        assert bot.config.max_signals_per_step == _bot_config_default(
            "max_signals_per_step"
        )

    async def test_partial_legacy_row_preserves_present_fields(
        self, manager, eventbus, db
    ):
        """case B2: 일부 필드만 있는 partial row — 있는 값 보존 + 나머지 default."""
        import json as _json

        partial = _json.dumps(
            {
                "interval_seconds": 60,
                "auto_restart": False,
                "max_restart_attempts": 5,
            }
        )
        await db.execute(
            """INSERT INTO bots
               (bot_id, name, strategy_id, account_id, config_json, status)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("partial-bot", "partial", "s1", "acc-test", partial, "created"),
        )

        manager2 = BotManager(eventbus=eventbus, db=db)
        await manager2.initialize()
        count = await manager2.load_from_db()
        assert count == 1

        bot = manager2.get_bot("partial-bot")
        assert bot is not None
        # present fields are preserved
        assert bot.config.interval_seconds == 60
        assert bot.config.auto_restart is False
        assert bot.config.max_restart_attempts == 5
        # missing fields fall back to dataclass default
        assert bot.config.restart_cooldown_seconds == _bot_config_default(
            "restart_cooldown_seconds"
        )
        assert bot.config.step_timeout_seconds == _bot_config_default(
            "step_timeout_seconds"
        )
        assert bot.config.max_signals_per_step == _bot_config_default(
            "max_signals_per_step"
        )

    async def test_invalid_runtime_control_row_is_skipped_with_warning(
        self, manager, eventbus, db, caplog
    ):
        """case C1: ``validate_runtime_controls`` 위반 row 는 skip + warning."""
        import json as _json
        import logging

        # valid row 1건
        valid_config = _json.dumps({"interval_seconds": 60})
        await db.execute(
            """INSERT INTO bots
               (bot_id, name, strategy_id, account_id, config_json, status)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("good-bot", "good", "s1", "acc-test", valid_config, "created"),
        )
        # invalid: restart_cooldown_seconds=0 (MIN_RESTART_COOLDOWN_SECONDS=10)
        invalid_config = _json.dumps(
            {
                "interval_seconds": 60,
                "restart_cooldown_seconds": 0,
            }
        )
        await db.execute(
            """INSERT INTO bots
               (bot_id, name, strategy_id, account_id, config_json, status)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("bad-cooldown", "bad", "s1", "acc-test", invalid_config, "created"),
        )

        manager2 = BotManager(eventbus=eventbus, db=db)
        await manager2.initialize()
        with caplog.at_level(logging.WARNING):
            count = await manager2.load_from_db()

        # invalid row 만 skip — valid row 는 정상 load
        assert count == 1
        assert manager2.get_bot("good-bot") is not None
        assert manager2.get_bot("bad-cooldown") is None
        warn_messages = [r.message for r in caplog.records if r.levelno >= 30]
        assert any(
            "bad-cooldown" in m and "invalid bot config row skip" in m
            for m in warn_messages
        )

    async def test_explicit_null_auto_restart_row_is_skipped_with_warning(
        self, manager, eventbus, db, caplog
    ):
        """case C2 (auto_restart=null): explicit null row 는 skip + warning."""
        import json as _json
        import logging

        valid_config = _json.dumps({"interval_seconds": 60})
        await db.execute(
            """INSERT INTO bots
               (bot_id, name, strategy_id, account_id, config_json, status)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("good-bot", "good", "s1", "acc-test", valid_config, "created"),
        )
        null_config = _json.dumps({"interval_seconds": 60, "auto_restart": None})
        await db.execute(
            """INSERT INTO bots
               (bot_id, name, strategy_id, account_id, config_json, status)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("null-auto", "null", "s1", "acc-test", null_config, "created"),
        )

        manager2 = BotManager(eventbus=eventbus, db=db)
        await manager2.initialize()
        with caplog.at_level(logging.WARNING):
            count = await manager2.load_from_db()

        # null row 만 skip — 다른 정상 row 는 계속 load
        assert count == 1
        assert manager2.get_bot("good-bot") is not None
        assert manager2.get_bot("null-auto") is None
        warn_messages = [r.message for r in caplog.records if r.levelno >= 30]
        assert any(
            "null-auto" in m and "invalid bot config row skip" in m
            for m in warn_messages
        )

    async def test_explicit_null_numeric_field_row_is_skipped_with_warning(
        self, manager, eventbus, db, caplog
    ):
        """case C2 (max_restart_attempts=null): 숫자 필드 explicit null 도 skip."""
        import json as _json
        import logging

        null_config = _json.dumps(
            {"interval_seconds": 60, "max_restart_attempts": None}
        )
        await db.execute(
            """INSERT INTO bots
               (bot_id, name, strategy_id, account_id, config_json, status)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("null-num", "null", "s1", "acc-test", null_config, "created"),
        )

        manager2 = BotManager(eventbus=eventbus, db=db)
        await manager2.initialize()
        with caplog.at_level(logging.WARNING):
            count = await manager2.load_from_db()

        assert count == 0
        assert manager2.get_bot("null-num") is None
        warn_messages = [r.message for r in caplog.records if r.levelno >= 30]
        assert any(
            "null-num" in m and "invalid bot config row skip" in m
            for m in warn_messages
        )

    async def test_invalid_interval_seconds_row_is_skipped_with_warning(
        self, manager, eventbus, db, caplog
    ):
        """case C3: invalid ``interval_seconds`` 도 새 except 분기로 skip."""
        import json as _json
        import logging

        invalid_config = _json.dumps({"interval_seconds": -1})
        await db.execute(
            """INSERT INTO bots
               (bot_id, name, strategy_id, account_id, config_json, status)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("bad-interval", "bad", "s1", "acc-test", invalid_config, "created"),
        )

        manager2 = BotManager(eventbus=eventbus, db=db)
        await manager2.initialize()
        with caplog.at_level(logging.WARNING):
            count = await manager2.load_from_db()

        assert count == 0
        assert manager2.get_bot("bad-interval") is None
        warn_messages = [r.message for r in caplog.records if r.levelno >= 30]
        assert any(
            "bad-interval" in m and "invalid bot config row skip" in m
            for m in warn_messages
        )

    async def test_invalid_account_id_row_not_absorbed_by_value_error_branch(
        self, manager, eventbus, db, caplog
    ):
        """case D: InvalidAccountIdError 회귀 — 새 ValueError 분기로 흡수되지 않는다.

        Refs #1241 SPLIT-2 의 기존 skip 분기는 그대로 동작해야 하고, log
        message 는 invalid runtime control 분기와 구분되어야 한다.
        """
        import json as _json
        import logging

        valid_config = _json.dumps({"interval_seconds": 60})
        # account_id="" 는 ``require_account_id`` 가 InvalidAccountIdError raise
        await db.execute(
            """INSERT INTO bots
               (bot_id, name, strategy_id, account_id, config_json, status)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("blank-acc", "blank", "s1", "", valid_config, "created"),
        )

        manager2 = BotManager(eventbus=eventbus, db=db)
        await manager2.initialize()
        with caplog.at_level(logging.WARNING):
            count = await manager2.load_from_db()

        assert count == 0
        assert manager2.get_bot("blank-acc") is None
        warn_messages = [r.message for r in caplog.records if r.levelno >= 30]
        # 기존 SPLIT-2 분기의 메시지 형식이 유지된다 (별도 분기로 라우팅).
        assert any(
            "blank-acc" in m and "invalid account_id row skip" in m
            for m in warn_messages
        )
        # 새 ValueError 분기 메시지로 잘못 흡수되지 않는다.
        assert not any(
            "blank-acc" in m and "invalid bot config row skip" in m
            for m in warn_messages
        )


# ── create_bot service boundary defense-in-depth (#1459) ─────────


class TestCreateBotServiceBoundary:
    """``BotManager.create_bot`` 진입부 3종 guard 회귀 (#1459).

    ``BotConfig.__post_init__`` 의 invariant 를 service boundary 에서 mirror.
    attribute mutation 으로 invariant 를 우회한 객체가 들어와도
    ``require_account_id`` → ``validate_interval`` → ``validate_runtime_controls``
    순으로 차단된다. Bot 인스턴스 생성과 DB 저장(``_save_bot_config``) 모두
    수행되어서는 안 된다.
    """

    @staticmethod
    def _install_save_counter(manager, monkeypatch):
        """``_save_bot_config`` 호출 횟수를 추적하는 counter 를 설치한다.

        Returns counter dict; ``counter["count"]`` 로 호출 횟수 확인.
        Guard 가 정상 동작하면 ``_save_bot_config`` 는 한 번도 호출되지 않는다
        (의미상 ``assert_not_called()``).
        """
        counter = {"count": 0}
        original_save = manager._save_bot_config

        async def counting_save(config):
            counter["count"] += 1
            return await original_save(config)

        monkeypatch.setattr(manager, "_save_bot_config", counting_save)
        return counter

    async def test_create_bot_normal_config_succeeds(self, manager, ctx, monkeypatch):
        """정상 BotConfig 는 guard 를 통과해 create_bot 이 성공한다 (happy path)."""
        counter = self._install_save_counter(manager, monkeypatch)

        config = BotConfig(bot_id="bot-ok", strategy_id="s1", account_id="acc-test")
        bot = await manager.create_bot(config, SimpleStrategy, ctx)

        assert bot.bot_id == "bot-ok"
        assert manager.get_bot("bot-ok") is bot
        # 정상 경로는 _save_bot_config 가 호출된다.
        assert counter["count"] == 1

    async def test_create_bot_mutated_max_restart_attempts_rejected(
        self, manager, ctx, monkeypatch
    ):
        """mutation 으로 ``max_restart_attempts`` invariant 를 우회해도 service
        boundary 에서 ValueError 로 거부된다.
        """
        counter = self._install_save_counter(manager, monkeypatch)

        config = BotConfig(bot_id="bot-mra", strategy_id="s1", account_id="acc-test")
        # __post_init__ 통과 후 mutation 으로 invariant 위반.
        config.max_restart_attempts = 0

        with pytest.raises(ValueError, match="max_restart_attempts"):
            await manager.create_bot(config, SimpleStrategy, ctx)

        assert counter["count"] == 0
        assert manager.get_bot("bot-mra") is None

    async def test_create_bot_mutated_restart_cooldown_seconds_rejected(
        self, manager, ctx, monkeypatch
    ):
        """``restart_cooldown_seconds`` mutation → ValueError."""
        counter = self._install_save_counter(manager, monkeypatch)

        config = BotConfig(bot_id="bot-rcs", strategy_id="s1", account_id="acc-test")
        config.restart_cooldown_seconds = 0

        with pytest.raises(ValueError, match="restart_cooldown_seconds"):
            await manager.create_bot(config, SimpleStrategy, ctx)

        assert counter["count"] == 0
        assert manager.get_bot("bot-rcs") is None

    async def test_create_bot_mutated_step_timeout_seconds_rejected(
        self, manager, ctx, monkeypatch
    ):
        """``step_timeout_seconds`` mutation → ValueError."""
        counter = self._install_save_counter(manager, monkeypatch)

        config = BotConfig(bot_id="bot-sts", strategy_id="s1", account_id="acc-test")
        config.step_timeout_seconds = 0

        with pytest.raises(ValueError, match="step_timeout_seconds"):
            await manager.create_bot(config, SimpleStrategy, ctx)

        assert counter["count"] == 0
        assert manager.get_bot("bot-sts") is None

    async def test_create_bot_mutated_max_signals_per_step_rejected(
        self, manager, ctx, monkeypatch
    ):
        """``max_signals_per_step`` mutation → ValueError."""
        counter = self._install_save_counter(manager, monkeypatch)

        config = BotConfig(bot_id="bot-msp", strategy_id="s1", account_id="acc-test")
        config.max_signals_per_step = 0

        with pytest.raises(ValueError, match="max_signals_per_step"):
            await manager.create_bot(config, SimpleStrategy, ctx)

        assert counter["count"] == 0
        assert manager.get_bot("bot-msp") is None

    async def test_create_bot_mutated_interval_seconds_rejected(
        self, manager, ctx, monkeypatch
    ):
        """``interval_seconds`` mutation → ValueError. 메시지 contract 보존."""
        counter = self._install_save_counter(manager, monkeypatch)

        config = BotConfig(bot_id="bot-int", strategy_id="s1", account_id="acc-test")
        config.interval_seconds = -1

        with pytest.raises(ValueError) as excinfo:
            await manager.create_bot(config, SimpleStrategy, ctx)

        # 메시지에 interval 관련 표식이 들어가야 한다 (validate_interval SSOT).
        message = str(excinfo.value)
        assert "실행 간격" in message or "interval_seconds" in message

        assert counter["count"] == 0
        assert manager.get_bot("bot-int") is None

    async def test_create_bot_mutated_account_id_rejected(
        self, manager, ctx, monkeypatch
    ):
        """``account_id`` mutation → ``InvalidAccountIdError`` (ValueError 미상속).

        ``InvalidAccountIdError`` 는 ``AccountError(Exception)`` 의 subclass 이며
        ``ValueError`` 를 상속하지 않는다. 즉 호출자는 별도 분기로 다뤄야 한다.
        """
        from ante.account.errors import AccountError, InvalidAccountIdError

        counter = self._install_save_counter(manager, monkeypatch)

        config = BotConfig(bot_id="bot-acc", strategy_id="s1", account_id="acc-test")
        config.account_id = ""

        with pytest.raises(InvalidAccountIdError) as excinfo:
            await manager.create_bot(config, SimpleStrategy, ctx)

        # ValueError 와 분리된 계층임을 명시적으로 회귀 보호.
        assert isinstance(excinfo.value, AccountError)
        assert not isinstance(excinfo.value, ValueError)

        assert counter["count"] == 0
        assert manager.get_bot("bot-acc") is None


# ── 삭제한 bot_id 의 재사용 거부 (#2700) ─────────


class TestDeletedBotIdReuse:
    """soft delete 한 bot_id 로는 다시 만들 수 없다 (#2700)."""

    async def test_soft_deleted_id_does_not_vanish_after_reboot(
        self, manager, eventbus, ctx, db
    ):
        """삭제 → 같은 id 로 생성 → 재부팅: 메모리에 있는 봇은 재부팅 뒤에도 있다."""
        await manager.create_bot(
            BotConfig(bot_id="bot-re", strategy_id="s1", account_id="acc-a"),
            SimpleStrategy,
            ctx,
        )
        await manager.delete_bot("bot-re")
        try:
            await manager.create_bot(
                BotConfig(bot_id="bot-re", strategy_id="s2", account_id="acc-b"),
                SimpleStrategy,
                ctx,
            )
        except BotAlreadyExistsError:
            pass

        manager2 = BotManager(eventbus=eventbus, db=db)
        await manager2.initialize()
        await manager2.load_from_db()
        in_memory = manager.get_bot("bot-re") is not None
        after_reboot = manager2.get_bot("bot-re") is not None
        assert in_memory == after_reboot

    async def test_create_rejects_soft_deleted_id_and_keeps_row(self, manager, ctx, db):
        """거부는 DB 쓰기보다 앞이라 행은 옛 값과 ``deleted`` 를 그대로 둔다."""
        await manager.create_bot(
            BotConfig(bot_id="bot-del", strategy_id="s1", account_id="acc-a"),
            SimpleStrategy,
            ctx,
        )
        await manager.delete_bot("bot-del")

        with pytest.raises(BotAlreadyExistsError, match=r"\(deleted\): bot-del"):
            await manager.create_bot(
                BotConfig(bot_id="bot-del", strategy_id="s2", account_id="acc-b"),
                SimpleStrategy,
                ctx,
            )

        row = await db.fetch_one(
            "SELECT strategy_id, account_id, status FROM bots WHERE bot_id = ?",
            ("bot-del",),
        )
        assert (row["strategy_id"], row["account_id"], row["status"]) == (
            "s1",
            "acc-a",
            "deleted",
        )
        assert manager.get_bot("bot-del") is None

    async def test_is_bot_id_taken(self, manager, ctx):
        """메모리·``deleted`` 행이면 참, 없는 id 면 거짓."""
        for bot_id in ("bot-live", "bot-soft"):
            await manager.create_bot(
                BotConfig(bot_id=bot_id, strategy_id="s1", account_id="acc-a"),
                SimpleStrategy,
                ctx,
            )
        await manager.delete_bot("bot-soft")

        assert await manager.is_bot_id_taken("bot-live") is True
        assert await manager.is_bot_id_taken("bot-soft") is True
        assert await manager.is_bot_id_taken("bot-none") is False

    async def test_is_bot_id_taken_after_hard_delete(self, old_manager, ctx):
        """hard delete 뒤의 id 는 거짓(행 삭제의 갈래)."""
        await old_manager.create_bot(
            BotConfig(bot_id="bot-hard", strategy_id="s1", account_id="acc-a"),
            SimpleStrategy,
            ctx,
        )
        await old_manager.delete_bot("bot-hard", hard=True)

        assert await old_manager.is_bot_id_taken("bot-hard") is False

    async def test_non_deleted_orphan_row_can_be_recreated(
        self, manager, eventbus, ctx, db
    ):
        """``deleted`` 가 아닌데 메모리에 없는 행의 id 는 거부하지 않는다."""
        await manager.create_bot(
            BotConfig(bot_id="bot-orphan", strategy_id="s1", account_id="acc-a"),
            SimpleStrategy,
            ctx,
        )
        manager2 = BotManager(eventbus=eventbus, db=db)
        await manager2.initialize()

        assert await manager2.is_bot_id_taken("bot-orphan") is False
        bot = await manager2.create_bot(
            BotConfig(bot_id="bot-orphan", strategy_id="s2", account_id="acc-b"),
            SimpleStrategy,
            ctx,
        )
        assert manager2.get_bot("bot-orphan") is bot
