"""``BotManager.update_bot`` 의 atomic rollback 동작 검증.

Refs #1460: budget 처리 단계에서 실패가 발생하면 runtime control 변경 (memory
+ DB) 이 ``old_config`` 로 rollback 되어야 한다. TreasuryManager 미주입,
account 미등록, ``treasury.update_budget`` 내부 예외, ``asyncio.CancelledError``
(요청 취소) 모두 같은 rollback 경로를 탄다. 또한 rollback 중 DB save 가 다시
실패해도 원래 budget 예외가 보존되고, in-memory 상태는 일관되게 rollback
유지된다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import sqlite3
from functools import partial

import pytest

from ante.bot import BotConfig, BotImmutableFieldError, BotManager
from ante.bot.exceptions import (
    BOT_IMMUTABLE_FIELD_CODE,
    BotStateConflict,
)
from ante.bot.lifecycle import STEP_DEADLINE_SECONDS
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import NotificationEvent
from ante.main import _treasury_bot_status
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    Strategy,
    StrategyContext,
    StrategyMeta,
)
from ante.treasury.exceptions import BotNotStoppedError, TreasuryNotConfiguredError
from ante.treasury.treasury import Treasury
from tests.unit._bot_supervisor_fakes import ParkedClock

# ----------------------------------------------------------------------------
# Fakes / fixtures
# ----------------------------------------------------------------------------


class _FakeDataProvider(DataProvider):
    async def get_ohlcv(self, symbol, timeframe="1d", limit=100):
        import polars as pl

        return pl.DataFrame({"close": [100.0]})

    async def get_current_price(self, symbol):
        return 100.0

    async def get_indicator(self, symbol, indicator, params=None):
        return {}


class _FakePortfolioView(PortfolioView):
    def get_positions(self, bot_id):
        return {}

    def get_balance(self, bot_id):
        return {"total": 1_000_000.0, "available": 500_000.0}


class _FakeOrderView(OrderView):
    def get_open_orders(self, bot_id):
        return []


class _SimpleStrategy(Strategy):
    meta = StrategyMeta(name="simple", version="1.0.0", description="test")

    async def on_step(self, context):
        return []


class _FakeTreasuryManager:
    """경량 TreasuryManager 대체.

    ``register`` 되지 않은 account_id 에 대해 ``KeyError`` 를 raise 한다 (실제
    ``TreasuryManager.get`` 의 거동과 동일).
    """

    def __init__(self) -> None:
        self._treasuries: dict[str, Treasury] = {}

    def register(self, account_id: str, treasury: Treasury) -> None:
        self._treasuries[account_id] = treasury

    def get(self, account_id: str) -> Treasury:
        if account_id not in self._treasuries:
            raise KeyError(f"Treasury not found: account_id={account_id}")
        return self._treasuries[account_id]

    def list_all(self) -> list[Treasury]:
        return list(self._treasuries.values())


class _RaisingTreasury:
    """``update_budget`` 호출 시 명시된 예외를 raise 하는 Treasury 스텁."""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc
        self.update_budget_calls: list[tuple[str, float]] = []

    async def update_budget(self, bot_id: str, target_amount: float) -> None:
        self.update_budget_calls.append((bot_id, target_amount))
        raise self._exc


class _RaisingTreasuryManager:
    """단일 account 에 대해 ``_RaisingTreasury`` 를 돌려주는 매니저."""

    def __init__(self, account_id: str, treasury: _RaisingTreasury) -> None:
        self._account_id = account_id
        self._treasury = treasury

    def get(self, account_id: str):
        if account_id != self._account_id:
            raise KeyError(f"Treasury not found: account_id={account_id}")
        return self._treasury

    def list_all(self):
        return [self._treasury]


@pytest.fixture
def eventbus() -> EventBus:
    return EventBus()


@pytest.fixture
def ctx() -> StrategyContext:
    return StrategyContext(
        bot_id="bot1",
        data_provider=_FakeDataProvider(),
        portfolio=_FakePortfolioView(),
        order_view=_FakeOrderView(),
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


async def _make_stopped_bot(
    manager: BotManager,
    ctx: StrategyContext,
    *,
    account_id: str,
    interval_seconds: int = 60,
) -> str:
    """생성됨(쉼)의 ``bot1`` 을 만든다. 이름과 달리 시작하거나 멈춘 적이 없다."""
    config = BotConfig(
        bot_id="bot1",
        strategy_id="s1",
        account_id=account_id,
        interval_seconds=interval_seconds,
    )
    await manager.create_bot(config, _SimpleStrategy, ctx)
    return "bot1"


async def _read_db_interval(db: Database, bot_id: str) -> int:
    """DB ``config_json`` 에서 ``interval_seconds`` 를 읽는다."""
    import json

    row = await db.fetch_one("SELECT config_json FROM bots WHERE bot_id = ?", (bot_id,))
    assert row is not None
    payload = json.loads(row["config_json"])
    return int(payload["interval_seconds"])


async def _read_db_account_ids(db: Database, bot_id: str) -> tuple[str, str]:
    """DB ``bots.account_id`` 컬럼과 ``config_json.account_id`` 를 읽는다 (#2274)."""
    import json

    row = await db.fetch_one(
        "SELECT account_id, config_json FROM bots WHERE bot_id = ?", (bot_id,)
    )
    assert row is not None
    payload = json.loads(row["config_json"])
    return row["account_id"], payload["account_id"]


# ----------------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------------


class TestUpdateBotBudgetRollback:
    """Refs #1460: budget 실패 시 runtime control 변경 atomic rollback."""

    async def test_update_bot_budget_failure_rolls_back_runtime_controls_memory(
        self, eventbus, db, ctx
    ) -> None:
        """memory(in-process ``bot.config``) 가 ``old_config`` 로 rollback 된다."""
        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=None)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )
        bot = manager.get_bot(bot_id)
        assert bot is not None
        old_config = bot.config

        with pytest.raises(TreasuryNotConfiguredError):
            await manager.update_bot(bot_id, interval_seconds=120, budget=100_000.0)

        # memory 상태는 old_config 로 rollback 되어 있어야 한다 (identity 보장).
        assert bot.config is old_config
        assert bot.config.interval_seconds == 60

    async def test_update_bot_budget_failure_rolls_back_runtime_controls_db(
        self, eventbus, db, ctx
    ) -> None:
        """DB ``config_json`` 도 ``old_config`` 로 rollback 된다."""
        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=None)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )

        with pytest.raises(TreasuryNotConfiguredError):
            await manager.update_bot(bot_id, interval_seconds=120, budget=100_000.0)

        # DB 도 60 으로 복구되어 있어야 한다 (rollback save 적용).
        assert await _read_db_interval(db, bot_id) == 60

    async def test_update_bot_budget_failure_treasury_not_configured(
        self, eventbus, db, ctx
    ) -> None:
        """``TreasuryManager`` 자체가 None 인 경우에도 rollback 수행."""
        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=None)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )

        with pytest.raises(TreasuryNotConfiguredError) as exc_info:
            await manager.update_bot(bot_id, interval_seconds=120, budget=100_000.0)
        assert "treasury manager not configured" in str(exc_info.value)

        bot = manager.get_bot(bot_id)
        assert bot is not None
        assert bot.config.interval_seconds == 60
        assert await _read_db_interval(db, bot_id) == 60

    async def test_update_bot_budget_failure_treasury_account_missing(
        self, eventbus, db, ctx
    ) -> None:
        """``_treasury_manager.get(...)`` 가 KeyError → rollback + 명시적 예외."""
        tm = _FakeTreasuryManager()
        # 봇 account 'acc-test' 에는 미등록.
        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=tm)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )

        with pytest.raises(TreasuryNotConfiguredError) as exc_info:
            await manager.update_bot(bot_id, interval_seconds=120, budget=100_000.0)
        assert "acc-test" in str(exc_info.value)

        bot = manager.get_bot(bot_id)
        assert bot is not None
        assert bot.config.interval_seconds == 60
        assert await _read_db_interval(db, bot_id) == 60

    async def test_update_bot_budget_failure_inside_update_budget(
        self, eventbus, db, ctx
    ) -> None:
        """``treasury.update_budget`` 내부 raise → rollback + 같은 예외 propagate."""

        class _BoomError(RuntimeError):
            pass

        raising_treasury = _RaisingTreasury(_BoomError("boom"))
        tm = _RaisingTreasuryManager("acc-test", raising_treasury)

        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=tm)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )

        with pytest.raises(_BoomError):
            await manager.update_bot(bot_id, interval_seconds=120, budget=100_000.0)

        # update_budget 은 호출되었어야 한다 (treasury 까지 진입 후 raise).
        assert raising_treasury.update_budget_calls == [(bot_id, 100_000.0)]

        bot = manager.get_bot(bot_id)
        assert bot is not None
        assert bot.config.interval_seconds == 60
        assert await _read_db_interval(db, bot_id) == 60

    async def test_update_bot_account_id_change_rejected_before_budget(
        self, eventbus, db, ctx
    ) -> None:
        """#2282: account_id 를 다른 값으로 바꾸려는 update 는 budget 처리/
        rollback 경로에 도달하기 전에 ``BotImmutableFieldError`` 로 거부된다.

        #2274 가 account_id 변경을 실제 persist 되게 만들면서 treasury 예산·
        broker credential·포지션이 account-bound 라 재배치 안 되는 불일치가
        표면화됐고, #2282 가 ``account_id`` 를 ``update_bot`` 의 불변 필드로
        제약했다. 가드는 budget(treasury) 처리보다 먼저 평가되므로,
        ``update_budget`` 은 호출되지 않고 컬럼·config_json·memory 모두
        미변경이어야 한다.
        """

        class _BoomError(RuntimeError):
            pass

        raising_treasury = _RaisingTreasury(_BoomError("boom"))
        # account_id 가 거부되므로 treasury 는 어느 account 로도 진입하지 않는다.
        tm = _RaisingTreasuryManager("acc-new", raising_treasury)

        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=tm)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-old", interval_seconds=60
        )

        # 변경 전 컬럼·config_json 모두 옛 account_id.
        acc_col, acc_cfg = await _read_db_account_ids(db, bot_id)
        assert acc_col == "acc-old" == acc_cfg

        with pytest.raises(BotImmutableFieldError) as exc_info:
            await manager.update_bot(bot_id, account_id="acc-new", budget=100_000.0)
        assert exc_info.value.code == BOT_IMMUTABLE_FIELD_CODE

        # account_id 가 budget 처리 이전에 거부되므로 update_budget 미호출.
        assert raising_treasury.update_budget_calls == []

        bot = manager.get_bot(bot_id)
        assert bot is not None
        # memory·DB(컬럼·config_json) 모두 옛 account_id 로 미변경.
        assert bot.config.account_id == "acc-old"
        acc_col, acc_cfg = await _read_db_account_ids(db, bot_id)
        assert acc_col == "acc-old"
        assert acc_cfg == "acc-old"

    async def test_update_bot_budget_failure_cancellation(
        self, eventbus, db, ctx
    ) -> None:
        """``asyncio.CancelledError`` (요청 취소) 도 rollback 범위에 포함된다.

        CancelledError 는 ``BaseException`` 하위지만 ``Exception`` 하위가
        아니므로, ``except (Exception, asyncio.CancelledError)`` 로 명시 포착
        되어야 한다. 호출자는 rollback 뒤 편집 구간의 취소를 상태 충돌로 받는다.
        """
        raising_treasury = _RaisingTreasury(asyncio.CancelledError())
        tm = _RaisingTreasuryManager("acc-test", raising_treasury)

        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=tm)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )

        with pytest.raises(
            BotStateConflict, match="편집이 중단됨 — 반영 여부 확인 필요"
        ):
            await manager.update_bot(bot_id, interval_seconds=120, budget=100_000.0)

        bot = manager.get_bot(bot_id)
        assert bot is not None
        # memory rollback 확인.
        assert bot.config.interval_seconds == 60
        # DB rollback 확인 (CancelledError 도 rollback save 가 동작해야 함).
        assert await _read_db_interval(db, bot_id) == 60

    async def test_update_bot_budget_failure_rollback_db_save_also_fails(
        self, eventbus, db, ctx, monkeypatch, caplog
    ) -> None:
        """nested rollback failure: 원래 budget 예외 보존 + memory rollback 적용.

        ``_save_bot_config`` 를 monkeypatch 해서 첫 호출(new_config 저장) 은
        성공, 두 번째 호출(rollback save) 에서 raise 한다. 결과:

        - 원래 budget 예외(``TreasuryNotConfiguredError``) 가 propagate.
        - memory(``bot.config``) 는 ``old_config`` 로 rollback 적용.
        - ``logger.exception`` 호출 흔적이 caplog 에 남는다.
        """
        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=None)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )
        bot = manager.get_bot(bot_id)
        assert bot is not None
        old_config = bot.config

        original_save = manager._save_bot_config
        call_count = {"n": 0}

        async def flaky_save(config):
            call_count["n"] += 1
            if call_count["n"] == 1:
                # 첫 호출: new_config commit — 정상 동작.
                return await original_save(config)
            # 두 번째 호출: rollback save — 의도적으로 raise.
            raise RuntimeError("rollback save boom")

        # monkeypatch 적용 위치: 이 줄 (`manager._save_bot_config = flaky_save`
        # 를 monkeypatch.setattr 로 대체). 이후 호출되는 update_bot 안에서
        # 1) new_config save 성공, 2) budget 처리 단계에서 TreasuryNotConfigured
        # raise → except 블록 진입, 3) memory rollback (bot.config = old_config)
        # 적용, 4) rollback DB save 호출 → RuntimeError raise → logger.exception
        # 만 남기고 원래 budget 예외 propagate.
        monkeypatch.setattr(manager, "_save_bot_config", flaky_save)

        with caplog.at_level(logging.ERROR, logger="ante.bot.manager"):
            with pytest.raises(TreasuryNotConfiguredError):
                await manager.update_bot(bot_id, interval_seconds=120, budget=100_000.0)

        # _save_bot_config 가 정확히 두 번 호출되었는지 검증 (new_config + rollback).
        assert call_count["n"] == 2

        # memory rollback 보증 검증 위치: 아래 두 assertion.
        # bot.config 가 old_config 와 identity 일치해야 한다 (단순 대입 rollback).
        assert bot.config is old_config
        assert bot.config.interval_seconds == 60

        # logger.exception 흔적 확인.
        assert any(
            "rollback DB save failed" in record.message
            and record.levelno >= logging.ERROR
            for record in caplog.records
        )

    async def test_update_bot_budget_success_keeps_runtime_changes(
        self, eventbus, db, ctx
    ) -> None:
        """회귀 보호: budget 성공 경로는 runtime control 변경을 그대로 유지한다."""
        tm = _FakeTreasuryManager()
        treasury = Treasury(db=db, eventbus=eventbus, account_id="acc-test")
        await treasury.initialize()
        await treasury.set_account_balance(1_000_000)
        tm.register("acc-test", treasury)

        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=tm)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )

        bot = await manager.update_bot(bot_id, interval_seconds=120, budget=200_000.0)

        # runtime control 변경 유지.
        assert bot.config.interval_seconds == 120
        assert await _read_db_interval(db, bot_id) == 120
        # budget 도 정상 배정.
        budget = treasury.get_budget(bot_id)
        assert budget is not None
        assert budget.allocated == pytest.approx(200_000.0)

    async def test_update_bot_no_budget_keeps_runtime_changes(
        self, eventbus, db, ctx
    ) -> None:
        """회귀 보호: ``budget`` 미지정 경로는 기존과 동일하게 변경 유지."""
        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=None)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )

        bot = await manager.update_bot(bot_id, interval_seconds=180)

        assert bot.config.interval_seconds == 180
        assert await _read_db_interval(db, bot_id) == 180

    async def test_update_bot_budget_failure_skips_rollback_on_concurrent_update(
        self, eventbus, db, ctx, monkeypatch, caplog
    ) -> None:
        """Refs #1460: concurrent update race 시 rollback 스킵.

        시나리오:
        1. update_bot(A) 가 진입하여 new_config(A) 를 만들고 ``bot.config`` 에
           대입 + DB commit 까지 성공.
        2. ``treasury.update_budget`` await 진입.
        3. 같은 봇에 대해 update_bot(B) 가 끼어들어 ``bot.config`` 를
           third_config(B) 로 교체 (성공 가정).
        4. ``treasury.update_budget`` 이 raise → A 의 rollback 경로 진입.
        5. ``bot.config is new_config(A)`` 가 False (지금은 third_config(B)) →
           rollback 스킵, DB save 도 추가로 호출되지 않음.
        6. 원래 budget 예외만 propagate, ``bot.config`` 는 third_config(B) 유지.
        7. ``_save_bot_config`` 는 A 의 new_config commit 1회만 수행한다 (즉
           ``call_count == 1``) — rollback 의 두 번째 save 가 일어나지 않음을
           보증.
        """

        # _save_bot_config call count 추적: monkeypatch 로 wrapping.
        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=None)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )
        bot = manager.get_bot(bot_id)
        assert bot is not None

        # 같은 bot_id 에 대한 다른 update 가 만들어낸 ``third_config`` 시뮬레이션.
        third_config = BotConfig(
            bot_id="bot1",
            strategy_id="s1",
            account_id="acc-test",
            interval_seconds=240,
            name="concurrent-renamed",
        )

        # _save_bot_config 호출 횟수 추적.
        original_save = manager._save_bot_config
        save_call_count = {"n": 0}

        async def counting_save(config):
            save_call_count["n"] += 1
            return await original_save(config)

        monkeypatch.setattr(manager, "_save_bot_config", counting_save)

        # race 시뮬레이션: treasury.update_budget 안에서 bot.config 를
        # third_config 로 교체한 직후 raise.
        class _BoomError(RuntimeError):
            pass

        class _RaceSimulatingTreasury:
            def __init__(self, bot_ref, replacement: BotConfig) -> None:
                self._bot_ref = bot_ref
                self._replacement = replacement
                self.update_budget_calls: list[tuple[str, float]] = []

            async def update_budget(
                self, called_bot_id: str, target_amount: float
            ) -> None:
                self.update_budget_calls.append((called_bot_id, target_amount))
                # await 중 끼어든 다른 update_bot 이 bot.config 를 교체한 상황을
                # 모사 (실제 코드 경로에선 다른 task 가 했을 일이지만, 단위
                # 테스트에선 side_effect 안에서 직접 변조).
                self._bot_ref.config = self._replacement
                raise _BoomError("boom-after-race")

        race_treasury = _RaceSimulatingTreasury(bot, third_config)
        tm = _RaisingTreasuryManager("acc-test", race_treasury)  # type: ignore[arg-type]
        manager._treasury_manager = tm  # type: ignore[assignment]

        with caplog.at_level(logging.WARNING, logger="ante.bot.manager"):
            with pytest.raises(_BoomError):
                await manager.update_bot(bot_id, interval_seconds=120, budget=100_000.0)

        # update_budget 은 진입했어야 한다.
        assert race_treasury.update_budget_calls == [(bot_id, 100_000.0)]

        # 핵심 보증: _save_bot_config 가 정확히 1회만 호출됨 (new_config commit
        # 만 수행, rollback save 는 스킵). 만약 conditional rollback 이 빠지면
        # call_count == 2 가 되어야 한다.
        assert save_call_count["n"] == 1

        # bot.config 는 third_config(B) 그대로 유지되어야 한다 (덮어쓰지 않음).
        assert bot.config is third_config
        assert bot.config.name == "concurrent-renamed"
        assert bot.config.interval_seconds == 240

        # "rollback skipped" warning 흔적 확인.
        assert any(
            "rollback skipped" in record.message and record.levelno == logging.WARNING
            for record in caplog.records
        )

    @pytest.mark.deadline_fact(
        "step", "기한을 넘겨 버려진 편집이 삭제가 끝난 뒤에 실패하는 것을 시험한다"
    )
    async def test_update_bot_skips_db_rollback_on_delete_recreate_race(
        self, eventbus, db, ctx
    ) -> None:
        """Refs #1460 (attempt 3), #3748: 삭제가 끝난 행은 되돌림이 고치지 않는다.

        1. ``update_bot`` 이 새 설정을 저장한 뒤 ``treasury.update_budget`` 에서 멈춰
           편집의 기한을 넘긴다.
        2. 그 사이 실제 ``delete_bot`` 이 끝까지 간다.
        3. 예산 바꾸기가 실패해 되돌림에 닿는다. 메모리는 ``old_config`` 로 돌아가고,
           옛 설정의 저장은 삭제된 행을 고치지 않는다. 원래의 예외는 그대로 올라간다.

        삭제 직후의 행의 고친 때를 눈에 띄는 값으로 바꿔 두어 같은 값의 쓰기도 본다.
        """
        entered, gate = asyncio.Event(), asyncio.Event()

        class _BoomError(RuntimeError):
            pass

        class _HeldTreasury(_RaisingTreasury):
            async def update_budget(self, bot_id: str, target_amount: float) -> None:
                entered.set()
                await gate.wait()
                await super().update_budget(bot_id, target_amount)

            async def release_budget(self, bot_id: str) -> float:
                return 0.0

        held = _HeldTreasury(_BoomError("delete-race-boom"))
        clock = ParkedClock()
        manager = BotManager(
            eventbus=eventbus,
            db=db,
            treasury_manager=_RaisingTreasuryManager("acc-test", held),  # type: ignore[arg-type]
            sleep=clock.sleep,
        )
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )
        bot = manager.get_bot(bot_id)
        assert bot is not None
        old_config = bot.config

        async def row() -> dict:
            found = await db.fetch_one("SELECT * FROM bots WHERE bot_id = ?", (bot_id,))
            assert found is not None
            return dict(found)

        try:
            updating = asyncio.ensure_future(
                manager.update_bot(bot_id, interval_seconds=120, budget=100_000.0)
            )
            await _until(entered.is_set)
            await _until(lambda: clock.live(STEP_DEADLINE_SECONDS) == 1)
            clock.fire(STEP_DEADLINE_SECONDS)
            with pytest.raises(BotStateConflict):
                await asyncio.wait_for(updating, 5)
            [late] = manager._executors[bot_id].orphans

            await asyncio.wait_for(manager.delete_bot(bot_id), 5)
            assert manager.get_bot(bot_id) is None
            await db.execute(
                "UPDATE bots SET updated_at = '2000-01-01 00:00:00' WHERE bot_id = ?",
                (bot_id,),
            )
            deleted = await row()
            assert deleted["status"] == "deleted"
            assert await _read_db_interval(db, bot_id) == 120
            assert not late.done()
        finally:
            gate.set()
        with pytest.raises(_BoomError):
            await asyncio.wait_for(late, 5)

        assert held.update_budget_calls == [(bot_id, 100_000.0)]
        assert bot.config is old_config
        assert bot.config.interval_seconds == 60
        assert await row() == deleted

    async def test_update_bot_skips_rollback_on_inplace_mutation(
        self, eventbus, db, ctx, monkeypatch, caplog
    ) -> None:
        """Refs #1460 (attempt 4): in-place mutation race 시 rollback 스킵.

        ``update_bot`` 은 per-bot ``asyncio.Lock`` 으로 같은 ``update_bot`` 호출
        들을 직렬화한다. 그러나 같은 lock 을 쓰지 않는 다른 mutator
        (``change_strategy`` / ``assign_strategy``) 는 ``treasury.update_budget``
        await 동안 ``bot.config`` 를 in-place mutation (예:
        ``bot.config.strategy_id = "new"``) 할 수 있다. identity 가드
        (``bot.config is new_config``) 는 그대로 True 라서 rollback 이 그 변경을
        덮어쓸 위험이 있다.

        시나리오:
        1. ``update_bot(A)`` 가 진입하여 new_config(A) 를 ``bot.config`` 에 대입 +
           DB commit.
        2. ``treasury.update_budget`` 의 side_effect 안에서 ``bot.config`` 를
           **in-place mutation** (``bot.config.strategy_id = "concurrent-..."``)
           한 직후 raise.
        3. rollback 진입 — ``bot.config is new_config`` 는 True (같은 객체) 지만
           ``bot.config == new_config`` 가 False (필드가 바뀌었음) → rollback
           스킵.
        4. ``_save_bot_config`` 는 정확히 1회 (A 의 new_config commit) 만 호출.
        5. ``bot.config.strategy_id`` 가 in-place mutation 값으로 유지된다.
        6. "rollback skipped: bot.config mutated in-place" warning 흔적이 남는다.
        7. 원래 budget 예외 propagate.
        """

        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=None)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )
        bot = manager.get_bot(bot_id)
        assert bot is not None

        # _save_bot_config 호출 횟수 추적.
        original_save = manager._save_bot_config
        save_call_count = {"n": 0}

        async def counting_save(config):
            save_call_count["n"] += 1
            return await original_save(config)

        monkeypatch.setattr(manager, "_save_bot_config", counting_save)

        # race 시뮬레이션: treasury.update_budget 안에서 bot.config 를 in-place
        # mutation (다른 mutator 가 같은 lock 을 쓰지 않고 변경한 상황 모사)
        # 후 raise.
        class _BoomError(RuntimeError):
            pass

        class _InPlaceMutationTreasury:
            def __init__(self, bot_ref, mutated_strategy_id: str) -> None:
                self._bot_ref = bot_ref
                self._mutated_strategy_id = mutated_strategy_id
                self.update_budget_calls: list[tuple[str, float]] = []

            async def update_budget(
                self, called_bot_id: str, target_amount: float
            ) -> None:
                self.update_budget_calls.append((called_bot_id, target_amount))
                # 다른 mutator (예: change_strategy) 가 같은 lock 을 쓰지
                # 않은 채로 in-place mutation 한 상황을 모사.
                self._bot_ref.config.strategy_id = self._mutated_strategy_id
                raise _BoomError("boom-after-inplace-mutation")

        mutation_treasury = _InPlaceMutationTreasury(bot, "concurrent-strategy-change")
        tm = _RaisingTreasuryManager("acc-test", mutation_treasury)  # type: ignore[arg-type]
        manager._treasury_manager = tm  # type: ignore[assignment]

        with caplog.at_level(logging.WARNING, logger="ante.bot.manager"):
            with pytest.raises(_BoomError):
                await manager.update_bot(bot_id, interval_seconds=120, budget=100_000.0)

        # update_budget 진입 보증.
        assert mutation_treasury.update_budget_calls == [(bot_id, 100_000.0)]

        # 핵심 보증: _save_bot_config 가 정확히 1회만 호출됨 (new_config commit
        # 만 수행, rollback save 는 eq 가드로 스킵). eq 가드가 빠지면
        # call_count == 2 가 되어야 한다.
        assert save_call_count["n"] == 1

        # in-place mutation 값이 그대로 유지된다 (rollback 으로 덮어쓰지 않음).
        assert bot.config.strategy_id == "concurrent-strategy-change"

        # in-place mutation warning 흔적 확인.
        assert any(
            "rollback skipped" in record.message
            and "mutated in-place" in record.message
            and record.levelno == logging.WARNING
            for record in caplog.records
        )

    async def test_update_bot_concurrent_requests_serialized_by_the_supervisor(
        self, eventbus, db, ctx
    ) -> None:
        """Refs #1460, #3572: 같은 봇의 update_bot은 감독자의 편집의 줄이 줄 세운다.

        시나리오:
        1. 같은 봇에 대해 update_bot(A) 와 update_bot(B) 를 ``asyncio.gather``
           로 동시 호출한다.
        2. A 는 budget 처리에서 ``await asyncio.sleep(0.05)`` 후 raise — A 가
           먼저 진입했다면 편집의 줄을 0.05 초 이상 잡고 있는다.
        3. B 는 정상 성공 (treasury.update_budget no-op).
        4. 감독자가 편집을 하나씩 돌리므로 두 요청은 직렬화된다. 어느 쪽이 먼저
           들어와도 다른 쪽의 ``new_config`` 가 동시에 ``bot.config`` 에 노출되어
           섞이는 일은 없다. A 가 raise 한 변경은 rollback 으로 사라지고, B 의
           변경만 최종 상태에 남는다 (또는 B 가 먼저 끝나고 A 가 뒤이어 진입한
           경우엔 A 는 raise 로 변경 없음).
        5. 핵심 보증: 어느 직렬 순서든 ``bot.config.name == "bot-B"`` (B 의
           변경) 이고, A 의 변경 (``interval_seconds == 3000``) 은 절대로 남지
           않는다.
        """

        manager = BotManager(eventbus=eventbus, db=db, treasury_manager=None)
        await manager.initialize()
        bot_id = await _make_stopped_bot(
            manager, ctx, account_id="acc-test", interval_seconds=60
        )
        bot = manager.get_bot(bot_id)
        assert bot is not None

        # A 는 update_budget 안에서 sleep + raise. B 는 같은 treasury 객체를
        # 쓰면 안 되므로(둘 다 raise 되어 버림) 두 요청의 budget 처리 분기를
        # 다르게 만들기 위해 A 만 budget 을 지정한다. B 는 budget=None 으로
        # treasury 경로를 타지 않고 runtime control 변경만 수행한다.
        class _SleepThenRaiseTreasury:
            def __init__(self) -> None:
                self.update_budget_calls: list[tuple[str, float]] = []

            async def update_budget(
                self, called_bot_id: str, target_amount: float
            ) -> None:
                self.update_budget_calls.append((called_bot_id, target_amount))
                # lock 을 충분히 길게 잡고 있도록 대기 후 raise — 동시 호출된
                # B 가 끼어들 시간을 확보한다.
                await asyncio.sleep(0.05)
                raise RuntimeError("A budget boom")

        sleep_treasury = _SleepThenRaiseTreasury()
        tm = _RaisingTreasuryManager("acc-test", sleep_treasury)  # type: ignore[arg-type]
        manager._treasury_manager = tm  # type: ignore[assignment]

        # A: interval=3000 + budget 실패 → rollback 으로 변경 소실.
        # B: name="bot-B" + budget=None → 정상 성공.
        async def call_a():
            try:
                await manager.update_bot(
                    bot_id, interval_seconds=3000, budget=100_000.0
                )
            except RuntimeError:
                # 기대된 raise — 결과를 무시하고 직렬화 결과만 본다.
                return "A-raised"
            return "A-ok"

        async def call_b():
            await manager.update_bot(bot_id, name="bot-B")
            return "B-ok"

        results = await asyncio.gather(call_a(), call_b())

        # A 는 항상 raise, B 는 항상 성공.
        assert results[0] == "A-raised"
        assert results[1] == "B-ok"

        # 직렬화 결과 보증:
        # - A 의 interval_seconds=3000 변경은 어느 직렬 순서에서도 최종
        #   상태에 절대 남지 않는다 (A 가 raise → rollback 으로 소실).
        # - B 의 name="bot-B" 변경은 항상 최종 상태에 남는다.
        # - A 가 먼저 직렬화 → B 가 뒤이어 진입한 경우: A rollback 후
        #   interval_seconds=60, 그 다음 B 가 name="bot-B" 만 변경. 최종
        #   ``bot.config.interval_seconds == 60`` and ``bot.config.name ==
        #   "bot-B"``.
        # - B 가 먼저 직렬화 → A 가 뒤이어 진입한 경우: B 가 name="bot-B"
        #   로 변경. 그 다음 A 가 interval_seconds=3000 로 변경 시도 후 raise
        #   → rollback. rollback 의 old_config 는 이 시점 ``bot.config`` (B
        #   가 만든 config) 이므로 name="bot-B" 가 보존된 채 A 변경만 사라짐.
        #   최종 ``bot.config.interval_seconds == 60`` and ``bot.config.name
        #   == "bot-B"``.
        assert bot.config.interval_seconds == 60
        assert bot.config.name == "bot-B"

        # DB 도 동일하게 직렬화 결과를 반영해야 한다.
        assert await _read_db_interval(db, bot_id) == 60

        # treasury.update_budget 은 정확히 1회 (A 의 호출 1회) 만 일어났다.
        assert sleep_treasury.update_budget_calls == [(bot_id, 100_000.0)]


async def _until(condition, seconds: float = 5.0) -> None:
    """조건이 참이 될 때까지 차례를 넘긴다. 시간의 상한(초)을 넘으면 실패한다."""

    async def spin() -> None:
        while not condition():
            await asyncio.sleep(0)

    await asyncio.wait_for(spin(), seconds)


async def _manager_with_treasury(eventbus, db, ctx):
    treasury = Treasury(db=db, eventbus=eventbus, account_id="acc-test")
    await treasury.initialize()
    await treasury.set_account_balance(1_000_000)
    tm = _FakeTreasuryManager()
    tm.register("acc-test", treasury)
    manager = BotManager(eventbus=eventbus, db=db, treasury_manager=tm)
    await manager.initialize()
    await _make_stopped_bot(manager, ctx, account_id="acc-test")
    return manager, treasury


class TestUpdateBotSaveFailure:
    """전략을 바꾸지 않는 수정의 저장이 끝나지 못하면 설정이 되돌아간다 (#3757)."""

    @pytest.mark.parametrize("budget", [{}, {"budget": 100_000.0}])
    @pytest.mark.parametrize(
        ("error", "answer"),
        [
            (sqlite3.OperationalError("disk I/O error"), sqlite3.OperationalError),
            (asyncio.CancelledError(), BotStateConflict),
        ],
        ids=["fail", "cancel"],
    )
    async def test_failed_save_restores_the_config_and_the_retry_saves(
        self, eventbus, db, ctx, monkeypatch, error, answer, budget
    ) -> None:
        manager, treasury = await _manager_with_treasury(eventbus, db, ctx)
        bot = manager.get_bot("bot1")
        assert bot is not None
        old_config = bot.config
        strategy_cls = bot._strategy_cls

        async def broken_save(config):
            raise error

        with monkeypatch.context() as patch:
            patch.setattr(manager, "_save_bot_config", broken_save)
            with pytest.raises(answer):
                await manager.update_bot("bot1", interval_seconds=120, **budget)
        assert bot.config is old_config
        assert bot.config.interval_seconds == 60
        assert bot._strategy_cls is strategy_cls
        assert await _read_db_interval(db, "bot1") == 60
        assert treasury.get_budget("bot1") is None

        await manager.update_bot("bot1", interval_seconds=120, **budget)
        assert bot.config.interval_seconds == 120
        assert await _read_db_interval(db, "bot1") == 120

    @pytest.mark.parametrize("stage", ["save", "budget"])
    @pytest.mark.deadline_fact(
        "step", "기한을 넘겨 버려진 편집이 늦게 실패하는 것을 시험한다"
    )
    async def test_late_failure_restores_the_config_of_a_restarted_bot(
        self, eventbus, db, ctx, monkeypatch, stage
    ) -> None:
        treasury = Treasury(db=db, eventbus=eventbus, account_id="acc-test")
        await treasury.initialize()
        await treasury.set_account_balance(1_000_000)
        treasuries = _FakeTreasuryManager()
        treasuries.register("acc-test", treasury)
        clock = ParkedClock()
        manager = BotManager(
            eventbus=eventbus, db=db, treasury_manager=treasuries, sleep=clock.sleep
        )
        await manager.initialize()
        await _make_stopped_bot(manager, ctx, account_id="acc-test")
        bot = manager.get_bot("bot1")
        assert bot is not None
        old_config = bot.config
        entered, gate = asyncio.Event(), asyncio.Event()

        async def late_failure(*args):
            entered.set()
            await gate.wait()
            raise sqlite3.OperationalError("disk I/O error")

        try:
            with monkeypatch.context() as patch:
                if stage == "save":
                    patch.setattr(manager, "_save_bot_config", late_failure)
                else:
                    patch.setattr(treasury, "update_budget", late_failure)
                updating = asyncio.ensure_future(
                    manager.update_bot("bot1", interval_seconds=120, budget=1_000.0)
                )
                await _until(entered.is_set)
                await _until(lambda: clock.live(STEP_DEADLINE_SECONDS) == 1)
                clock.fire(STEP_DEADLINE_SECONDS)
                with pytest.raises(BotStateConflict):
                    await asyncio.wait_for(updating, 5)
                [late] = manager._executors["bot1"].orphans
            await asyncio.wait_for(manager.start_bot("bot1"), 5)
            assert bot.config.interval_seconds == 120
            assert not late.done()
        finally:
            gate.set()
        with pytest.raises(sqlite3.OperationalError):
            await asyncio.wait_for(late, 5)
        assert bot.config is old_config
        assert await _read_db_interval(db, "bot1") == 60

    @pytest.mark.deadline_fact(
        "step", "기한을 넘겨 버려진 편집이 늦게 실패하는 것을 시험한다"
    )
    async def test_late_failure_keeps_the_config_another_update_left(
        self, eventbus, db, ctx, monkeypatch
    ) -> None:
        """늦게 실패한 수정은 그 사이에 바뀐 설정을 옛 설정으로 덮지 않는다."""
        clock = ParkedClock()
        manager = BotManager(eventbus=eventbus, db=db, sleep=clock.sleep)
        await manager.initialize()
        await _make_stopped_bot(manager, ctx, account_id="acc-test")
        bot = manager.get_bot("bot1")
        assert bot is not None
        entered, gate = asyncio.Event(), asyncio.Event()

        async def late_failure(config):
            entered.set()
            await gate.wait()
            raise sqlite3.OperationalError("disk I/O error")

        try:
            with monkeypatch.context() as patch:
                patch.setattr(manager, "_save_bot_config", late_failure)
                updating = asyncio.ensure_future(
                    manager.update_bot("bot1", interval_seconds=120)
                )
                await _until(entered.is_set)
                await _until(lambda: clock.live(STEP_DEADLINE_SECONDS) == 1)
                clock.fire(STEP_DEADLINE_SECONDS)
                with pytest.raises(BotStateConflict):
                    await asyncio.wait_for(updating, 5)
                [late] = manager._executors["bot1"].orphans
            # 감독자는 늦은 편집이 도는 동안 다음 편집을 거부한다. 끼어든 수정은
            # 설정을 직접 바꿔 흉내 낸다.
            with pytest.raises(BotStateConflict):
                await asyncio.wait_for(
                    manager.update_bot("bot1", interval_seconds=240), 5
                )
            other = dataclasses.replace(bot.config, interval_seconds=240)
            bot.config = other
            assert not late.done()
        finally:
            gate.set()
        with pytest.raises(sqlite3.OperationalError):
            await asyncio.wait_for(late, 5)
        assert bot.config is other


class TestUpdateBotRacingDelete:
    """수정이 기다리는 사이에 삭제가 끼면 환수된 봇에 예산을 주지 않는다 (#2698)."""

    async def test_delete_asked_during_the_save_runs_after_the_edit_and_refunds(
        self, eventbus, db, ctx, monkeypatch
    ) -> None:
        manager, treasury = await _manager_with_treasury(eventbus, db, ctx)
        original_save = manager._save_bot_config

        async def _save_then_delete(config):
            await original_save(config)
            await manager.delete_bot("bot1")

        monkeypatch.setattr(manager, "_save_bot_config", _save_then_delete)
        await asyncio.wait_for(manager.update_bot("bot1", budget=200_000.0), 5)
        await _until(lambda: manager.get_bot("bot1") is None)
        assert treasury.get_budget("bot1") is None
        assert treasury.unallocated == pytest.approx(1_000_000.0)

    async def test_budget_not_allocated_while_delete_is_releasing(
        self, eventbus, db, ctx, monkeypatch
    ) -> None:
        manager, treasury = await _manager_with_treasury(eventbus, db, ctx)
        await manager.update_bot("bot1", budget=100_000.0)
        entered = asyncio.Event()
        gate = asyncio.Event()
        original_release = treasury.release_budget

        async def _paused_release(bot_id):
            released = await original_release(bot_id)
            entered.set()
            await gate.wait()
            return released

        monkeypatch.setattr(treasury, "release_budget", _paused_release)
        deleting = asyncio.ensure_future(manager.delete_bot("bot1"))
        await asyncio.wait_for(entered.wait(), 5)
        try:
            with pytest.raises(BotStateConflict):
                await asyncio.wait_for(manager.update_bot("bot1", budget=200_000.0), 5)
        finally:
            gate.set()
            await asyncio.wait_for(deleting, timeout=5.0)

        assert treasury.get_budget("bot1") is None
        assert treasury.unallocated == pytest.approx(1_000_000.0)
        assert manager.get_bot("bot1") is None

    async def test_delete_whose_refund_fails_stalls_until_deleted_again(
        self, eventbus, db, ctx, monkeypatch
    ) -> None:
        """환수가 실패한 삭제는 멈추고 알린다. 예산은 남고, 다시 삭제가 환수한다."""
        manager, treasury = await _manager_with_treasury(eventbus, db, ctx)
        treasury.set_bot_status_checker(
            partial(_treasury_bot_status, manager, treasury.account_id)
        )
        await manager.update_bot("bot1", budget=200_000.0)
        notes: list[NotificationEvent] = []
        eventbus.subscribe(NotificationEvent, notes.append)
        original_release = treasury.release_budget

        async def _fail_release(bot_id):
            raise RuntimeError("release down")

        monkeypatch.setattr(treasury, "release_budget", _fail_release)
        with pytest.raises(BotStateConflict):
            await asyncio.wait_for(manager.delete_bot("bot1"), 5)

        assert manager.get_bot("bot1") is not None
        stalled = [n for n in notes if n.title == "봇 정리 미완 — 직접 확인 필요"]
        assert len(stalled) == 1
        assert "삭제가 멈춤 — 다시 삭제하세요" in stalled[0].message
        budget = treasury.get_budget("bot1")
        assert budget is not None
        assert budget.allocated == pytest.approx(200_000.0)
        with pytest.raises(BotStateConflict):
            await asyncio.wait_for(manager.update_bot("bot1", budget=300_000.0), 5)
        with pytest.raises(BotNotStoppedError):
            await asyncio.wait_for(treasury.allocate("bot1", 1.0), 5)

        monkeypatch.setattr(treasury, "release_budget", original_release)
        await asyncio.wait_for(manager.delete_bot("bot1"), 5)
        assert manager.get_bot("bot1") is None
        assert treasury.get_budget("bot1") is None
        assert treasury.unallocated == pytest.approx(1_000_000.0)
