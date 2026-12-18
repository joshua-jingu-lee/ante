"""Bot 생성 시 Account 상태(active/suspended/deleted) 검증 테스트.

Refs #736
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from ante.account.errors import AccountDeletedException, AccountSuspendedError
from ante.account.models import Account, AccountStatus
from ante.bot import BotConfig, BotManager, BotStatus
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import BotStartedEvent
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    Strategy,
    StrategyContext,
    StrategyMeta,
)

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


class NoMetaStrategy(Strategy):
    """meta 속성이 없는 전략 (exchange 검증 불가, 상태 검증은 여전히 필요)."""

    async def on_step(self, context):
        return []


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


@pytest.fixture
async def account_service(db, eventbus):
    from ante.account.service import AccountService

    svc = AccountService(db=db, eventbus=eventbus)
    await svc.initialize()
    return svc


@pytest.fixture
async def manager(eventbus, db, account_service):
    m = BotManager(eventbus=eventbus, db=db, account_service=account_service)
    await m.initialize()
    yield m
    await asyncio.wait_for(m.stop_all(), timeout=5.0)


# ── 테스트 ───────────────────────────────────────


class TestBotAccountStatusValidation:
    """Bot 생성 시 Account 상태 검증."""

    async def test_active_account_allowed(self, manager, account_service, ctx):
        """ACTIVE 계좌에 봇 생성 허용."""
        account = Account(
            account_id="active-acct",
            name="활성계좌",
            exchange="KRX",
            currency="KRW",
            broker_type="test",
            status=AccountStatus.ACTIVE,
            credentials={"app_key": "test", "app_secret": "test"},
        )
        await account_service.create(account)
        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="active-acct")
        bot = await manager.create_bot(config, SimpleStrategy, ctx)
        assert bot.status == BotStatus.CREATED

    async def test_suspended_account_rejected(self, manager, account_service, ctx):
        """SUSPENDED 계좌에 봇 생성 시 AccountSuspendedError."""
        account = Account(
            account_id="suspended-acct",
            name="정지계좌",
            exchange="KRX",
            currency="KRW",
            broker_type="test",
            status=AccountStatus.ACTIVE,
            credentials={"app_key": "test", "app_secret": "test"},
        )
        await account_service.create(account)
        await account_service.suspend(
            "suspended-acct", reason="test", suspended_by="test"
        )

        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="suspended-acct")
        with pytest.raises(AccountSuspendedError, match="정지된 계좌"):
            await manager.create_bot(config, SimpleStrategy, ctx)

    async def test_deleted_account_rejected(self, manager, account_service, ctx):
        """DELETED 계좌에 봇 생성 시 AccountDeletedException."""
        account = Account(
            account_id="deleted-acct",
            name="삭제계좌",
            exchange="KRX",
            currency="KRW",
            broker_type="test",
            status=AccountStatus.ACTIVE,
            credentials={"app_key": "test", "app_secret": "test"},
        )
        await account_service.create(account)
        await account_service.suspend(
            "deleted-acct", reason="test", suspended_by="test"
        )
        await account_service.delete("deleted-acct", deleted_by="test")

        config = BotConfig(bot_id="bot1", strategy_id="s1", account_id="deleted-acct")
        with pytest.raises(AccountDeletedException, match="삭제된 계좌"):
            await manager.create_bot(config, SimpleStrategy, ctx)

    async def test_no_meta_strategy_still_validates_status(
        self, manager, account_service, ctx
    ):
        """meta 속성이 없는 전략이라도 계좌 상태 검증은 수행되어야 한다."""
        account = Account(
            account_id="suspended-acct2",
            name="정지계좌2",
            exchange="KRX",
            currency="KRW",
            broker_type="test",
            status=AccountStatus.ACTIVE,
            credentials={"app_key": "test", "app_secret": "test"},
        )
        await account_service.create(account)
        await account_service.suspend(
            "suspended-acct2", reason="test", suspended_by="test"
        )

        config = BotConfig(
            bot_id="bot-no-meta", strategy_id="s1", account_id="suspended-acct2"
        )
        with pytest.raises(AccountSuspendedError, match="정지된 계좌"):
            await manager.create_bot(config, NoMetaStrategy, ctx)


class FailWhileFlagged(Strategy):
    """``failing`` 이 참인 동안 스텝이 실패한다."""

    meta = StrategyMeta(name="fail-flagged", version="1.0.0", description="test")
    failing = True

    async def on_step(self, context):
        if FailWhileFlagged.failing:
            raise RuntimeError("boom")
        return []


class _Clock:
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
        for s, future in self.sleepers:
            if s == seconds and not future.done():
                future.set_result(None)


async def _until(condition, seconds: float = 5.0) -> None:
    """조건이 참이 될 때까지 차례를 넘긴다. 시간의 상한(초)을 넘으면 실패한다."""

    async def spin() -> None:
        while not condition():
            await asyncio.sleep(0)

    await asyncio.wait_for(spin(), seconds)


async def _active_account(account_service, account_id: str) -> None:
    await account_service.create(
        Account(
            account_id=account_id,
            name=account_id,
            exchange="KRX",
            currency="KRW",
            broker_type="test",
            status=AccountStatus.ACTIVE,
            credentials={"app_key": "test", "app_secret": "test"},
        )
    )


async def test_suspension_keeps_the_restart_wait_of_another_account(
    eventbus, db, account_service
):
    """한 계좌의 정지는 다른 계좌 봇의 재시작 대기를 두고, 그 때가 오면 돈다."""
    cooldown = 10.0
    clock = _Clock()
    manager = BotManager(
        eventbus=eventbus, db=db, account_service=account_service, sleep=clock.sleep
    )
    await manager.initialize()
    FailWhileFlagged.failing = True
    try:
        bots = {}
        for bot_id, account_id in (("bot-1", "acc-a"), ("bot-2", "acc-b")):
            await _active_account(account_service, account_id)
            config = BotConfig(
                bot_id=bot_id,
                strategy_id="s1",
                account_id=account_id,
                interval_seconds=999,
                restart_cooldown_seconds=cooldown,
                max_restart_attempts=3,
            )
            bots[bot_id] = await manager.create_bot(
                config, FailWhileFlagged, ctx=_mock_ctx()
            )
            await manager.start_bot(bot_id)
        await _until(lambda: clock.live(cooldown) == 2)

        await account_service.suspend("acc-a", reason="test", suspended_by="test")
        await _until(lambda: bots["bot-1"].status == BotStatus.STOPPED)

        assert clock.live(cooldown) == 1
        assert bots["bot-2"].status == BotStatus.ERROR

        FailWhileFlagged.failing = False
        clock.fire(cooldown)
        await _until(lambda: bots["bot-2"].status == BotStatus.RUNNING)

        assert manager.get_restart_count("bot-2") == 1
        assert bots["bot-1"].status == BotStatus.STOPPED
        assert clock.live(cooldown) == 0
    finally:
        await asyncio.wait_for(manager.stop_all(), timeout=5.0)


def _mock_ctx() -> MagicMock:
    ctx = MagicMock()
    ctx.get_positions.return_value = []
    ctx.get_balance.return_value = 0.0
    ctx._drain_actions.return_value = []
    return ctx


def _config() -> BotConfig:
    return BotConfig(
        bot_id="bot-1", strategy_id="s1", account_id="acc-a", interval_seconds=999
    )


class TestSuspendedAccountRefusesStart:
    """정지된 계좌의 봇은 시작·재개되지 않는다 (#3369)."""

    @staticmethod
    async def _bot(manager, account_service, status: BotStatus):
        await account_service.create(
            Account(
                account_id="acc-a",
                name="acc-a",
                exchange="KRX",
                currency="KRW",
                broker_type="test",
                status=AccountStatus.ACTIVE,
                credentials={"app_key": "test", "app_secret": "test"},
            )
        )
        bot = await manager.create_bot(_config(), SimpleStrategy, ctx=_mock_ctx())
        if status == BotStatus.STOPPED:
            await manager.start_bot("bot-1")
            await manager.stop_bot("bot-1")
        assert bot.status == status
        return bot

    @staticmethod
    def _started(eventbus) -> list[BotStartedEvent]:
        seen: list[BotStartedEvent] = []
        eventbus.subscribe(BotStartedEvent, seen.append)
        return seen

    @pytest.mark.parametrize(
        ("action", "status"),
        [
            ("start", BotStatus.CREATED),
            ("start", BotStatus.STOPPED),
            ("resume", BotStatus.STOPPED),
        ],
    )
    async def test_suspended_account_refuses_then_activate_starts(
        self, manager, account_service, eventbus, action, status
    ):
        bot = await self._bot(manager, account_service, status)
        await account_service.suspend("acc-a", reason="test", suspended_by="test")
        error_before = bot.error_message
        count_before = manager.get_restart_count("bot-1")
        started = self._started(eventbus)
        call = manager.start_bot if action == "start" else manager.resume_bot

        with pytest.raises(AccountSuspendedError) as exc:
            await call("bot-1")

        assert exc.value.code == "ACCOUNT_SUSPENDED"
        assert str(exc.value) == "정지된 계좌 'acc-a'의 봇은 시작할 수 없습니다: bot-1"
        assert bot.status == status
        assert bot.error_message == error_before
        assert manager.get_restart_count("bot-1") == count_before
        assert started == []

        await account_service.activate("acc-a", activated_by="test")
        await call("bot-1")

        assert bot.status == BotStatus.RUNNING
        assert [e.bot_id for e in started] == ["bot-1"]

    @pytest.mark.parametrize(
        ("action", "status"),
        [("start", BotStatus.CREATED), ("resume", BotStatus.STOPPED)],
    )
    async def test_active_account_starts(
        self, manager, account_service, eventbus, action, status
    ):
        bot = await self._bot(manager, account_service, status)
        started = self._started(eventbus)
        call = manager.start_bot if action == "start" else manager.resume_bot

        await call("bot-1")

        assert bot.status == BotStatus.RUNNING
        assert [e.bot_id for e in started] == ["bot-1"]
        if action == "resume":
            assert bot.error_message is None
            assert manager.get_restart_count("bot-1") == 0

    async def test_no_account_service_does_not_look_up(self, eventbus, db):
        manager = BotManager(eventbus=eventbus, db=db)
        await manager.initialize()
        bot = await manager.create_bot(_config(), SimpleStrategy, ctx=_mock_ctx())
        try:
            await manager.start_bot("bot-1")
            assert bot.status == BotStatus.RUNNING
        finally:
            await asyncio.wait_for(manager.stop_all(), timeout=5.0)
