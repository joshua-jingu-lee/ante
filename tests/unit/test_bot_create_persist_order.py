"""봇 생성은 DB 저장 뒤에 목록에 등록한다 (#3297).

저장까지가 실패·취소되면 봇은 목록·구독에 남지 않고, 이 호출이 만든
스냅샷과 가상 실행기 등록은 정리된다. 같은 id의 생성이 진행 중이면 둘째
생성은 ``BotAlreadyExistsError`` 로 거부된다.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from ante.account.service import AccountService
from ante.approval.handlers import build_executors
from ante.approval.models import ApprovalStatus
from ante.approval.service import ApprovalService
from ante.bot import BotConfig, BotManager, BotStatus
from ante.bot.exceptions import BotAlreadyExistsError, BotNotFoundError
from ante.bot.signal_key import SignalKeyManager
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import OrderFilledEvent
from ante.strategy import StrategyContext, StrategyMeta
from ante.strategy.loader import StrategyLoader
from ante.strategy.registry import StrategyRegistry, StrategyStatus
from ante.strategy.snapshot import StrategySnapshot
from tests.unit.test_bot_restore import _account, _ctx, _restart
from tests.unit.test_strategy_snapshot import guard_rmtree

_SOURCE = """
from ante.strategy import Signal, Strategy, StrategyMeta


class {cls}(Strategy):
    meta = StrategyMeta(
        name="{name}",
        version="1.0.0",
        description="persist order probe",
        accepts_external_signals={external},
    )

    async def on_step(self, context):
        return []
"""

_INSERT_BOTS = "INSERT INTO bots"


class _VirtualExecutor:
    def __init__(self) -> None:
        self._bot_ids: set[str] = set()

    def register_bot(self, bot_id: str) -> None:
        self._bot_ids.add(bot_id)

    def unregister_bot(self, bot_id: str) -> None:
        self._bot_ids.discard(bot_id)


class _Factory:
    """컨텍스트 팩토리 대역. ``virtual`` 이면 가상 실행기에 등록한다."""

    def __init__(self, *, virtual: bool, fail: bool = False) -> None:
        self._virtual_executor = _VirtualExecutor() if virtual else None
        self.fail = fail

    def create(self, config: BotConfig) -> StrategyContext:
        if self._virtual_executor is not None:
            self._virtual_executor.register_bot(config.bot_id)
        if self.fail:
            raise ValueError("context 생성 실패")
        return _ctx(config.bot_id)


@pytest.fixture(autouse=True)
def _rmtree_only_inside_tmp(tmp_path, monkeypatch):
    guard_rmtree(monkeypatch, tmp_path, set())


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    await database.connect()
    yield database
    try:
        await asyncio.wait_for(database.close(), timeout=5.0)
    except TimeoutError:
        pass


async def _manager(db, tmp_path: Path, factory: Any = None) -> BotManager:
    eventbus = EventBus()
    accounts = AccountService(db=db, eventbus=eventbus)
    await accounts.initialize()
    await accounts.create(_account("acc-test", "활성"))
    keys = SignalKeyManager(db)
    await keys.initialize()
    manager = BotManager(
        eventbus=eventbus,
        db=db,
        context_factory=factory,
        account_service=accounts,
        snapshot=StrategySnapshot(tmp_path / "strategies"),
        signal_key_manager=keys,
    )
    await manager.initialize()
    return manager


async def _register(
    db, tmp_path: Path, name: str, *, external: bool = True
) -> tuple[str, Path]:
    src_dir = tmp_path / "src"
    src_dir.mkdir(exist_ok=True)
    filepath = src_dir / f"{name}.py"
    filepath.write_text(
        _SOURCE.format(cls=f"Probe_{name}", name=name, external=external), "utf-8"
    )
    registry = StrategyRegistry(db)
    await registry.initialize()
    record = await registry.register(
        filepath, StrategyMeta(name=name, version="1.0.0", description="probe")
    )
    return record.strategy_id, filepath


async def _create(
    manager: BotManager,
    bot_id: str,
    strategy: tuple[str, Path],
    *,
    inject_ctx: bool = True,
    name: str | None = None,
):
    strategy_id, source = strategy
    config = BotConfig(
        bot_id=bot_id,
        strategy_id=strategy_id,
        account_id="acc-test",
        name=name or f"이름-{bot_id}",
    )
    return await manager.create_bot(
        config,
        StrategyLoader.load(source),
        _ctx(bot_id) if inject_ctx else None,
        source_path=source,
    )


def _fail_insert_bots(db, monkeypatch, exc: BaseException, *, commit: bool = False):
    """``INSERT INTO bots`` 만 ``exc`` 로 실패시킨다. ``commit`` 이면 쓴 뒤 실패."""
    real = db.execute
    state = {"on": True}

    async def execute(sql: str, params: tuple[Any, ...] = ()) -> None:
        if state["on"] and sql.lstrip().startswith(_INSERT_BOTS):
            if commit:
                await real(sql, params)
            raise exc
        await real(sql, params)

    monkeypatch.setattr(db, "execute", execute)
    return state


def _filled_handlers(manager: BotManager) -> list[Any]:
    return [
        h
        for _, h in manager._eventbus._handlers.get(OrderFilledEvent, [])
        if getattr(h, "__name__", "") == "on_order_filled"
    ]


def _snapshot_dir(tmp_path: Path, bot_id: str) -> Path:
    return tmp_path / "strategies" / ".running" / bot_id


async def _row(db, bot_id: str) -> dict[str, Any] | None:
    return await db.fetch_one("SELECT * FROM bots WHERE bot_id = ?", (bot_id,))


def _assert_absent(manager: BotManager, tmp_path: Path, bot_id: str) -> None:
    assert manager.get_bot(bot_id) is None
    assert [b["bot_id"] for b in manager.list_bots()] == []
    assert _filled_handlers(manager) == []
    assert not _snapshot_dir(tmp_path, bot_id).exists()


class TestSaveFailure:
    async def test_insert_failure_leaves_no_bot(self, db, tmp_path, monkeypatch):
        manager = await _manager(db, tmp_path)
        strategy = await _register(db, tmp_path, "s1")
        state = _fail_insert_bots(db, monkeypatch, OSError("disk full"))

        with pytest.raises(OSError, match="disk full"):
            await _create(manager, "bot-1", strategy)

        _assert_absent(manager, tmp_path, "bot-1")
        assert await _row(db, "bot-1") is None
        assert await manager._signal_key_manager.get_key("bot-1") is None
        with pytest.raises(BotNotFoundError):
            await manager.start_bot("bot-1")

        state["on"] = False
        bot = await _create(manager, "bot-1", strategy)
        assert manager.get_bot("bot-1") is bot
        assert await _row(db, "bot-1") is not None

    async def test_insert_failure_unregisters_virtual_executor(
        self, db, tmp_path, monkeypatch
    ):
        factory = _Factory(virtual=True)
        manager = await _manager(db, tmp_path, factory)
        strategy = await _register(db, tmp_path, "s1")
        _fail_insert_bots(db, monkeypatch, OSError("disk full"))

        with pytest.raises(OSError):
            await _create(manager, "bot-1", strategy, inject_ctx=False)

        _assert_absent(manager, tmp_path, "bot-1")
        assert factory._virtual_executor._bot_ids == set()

    async def test_cancel_during_insert_leaves_no_bot(self, db, tmp_path, monkeypatch):
        factory = _Factory(virtual=True)
        manager = await _manager(db, tmp_path, factory)
        strategy = await _register(db, tmp_path, "s1")
        real = db.execute
        reached = asyncio.Event()
        hold = {"on": True}

        async def execute(sql: str, params: tuple[Any, ...] = ()) -> None:
            if hold["on"] and sql.lstrip().startswith(_INSERT_BOTS):
                reached.set()
                await asyncio.Event().wait()
            await real(sql, params)

        monkeypatch.setattr(db, "execute", execute)
        task = asyncio.create_task(
            _create(manager, "bot-1", strategy, inject_ctx=False)
        )
        await asyncio.wait_for(reached.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        _assert_absent(manager, tmp_path, "bot-1")
        assert factory._virtual_executor._bot_ids == set()
        hold["on"] = False
        await _create(manager, "bot-1", strategy, inject_ctx=False)
        assert manager.get_bot("bot-1") is not None

    async def test_injected_ctx_keeps_virtual_registration(
        self, db, tmp_path, monkeypatch
    ):
        factory = _Factory(virtual=True)
        factory._virtual_executor.register_bot("bot-1")
        manager = await _manager(db, tmp_path, factory)
        strategy = await _register(db, tmp_path, "s1")
        _fail_insert_bots(db, monkeypatch, OSError("disk full"))

        with pytest.raises(OSError):
            await _create(manager, "bot-1", strategy, inject_ctx=True)

        _assert_absent(manager, tmp_path, "bot-1")
        assert factory._virtual_executor._bot_ids == {"bot-1"}

    async def test_context_failure_cleans_snapshot_and_registration(self, db, tmp_path):
        factory = _Factory(virtual=True, fail=True)
        manager = await _manager(db, tmp_path, factory)
        strategy = await _register(db, tmp_path, "s1")

        with pytest.raises(ValueError, match="context 생성 실패"):
            await _create(manager, "bot-1", strategy, inject_ctx=False)

        _assert_absent(manager, tmp_path, "bot-1")
        assert factory._virtual_executor._bot_ids == set()
        assert await _row(db, "bot-1") is None


class TestAfterSave:
    async def test_signal_key_failure_keeps_bot(self, db, tmp_path, monkeypatch):
        manager = await _manager(db, tmp_path)
        strategy = await _register(db, tmp_path, "s1")

        async def boom(bot_id: str) -> str:
            raise OSError("key store down")

        monkeypatch.setattr(manager._signal_key_manager, "generate", boom)

        with pytest.raises(OSError, match="key store down"):
            await _create(manager, "bot-1", strategy)

        assert manager.get_bot("bot-1") is not None
        assert await _row(db, "bot-1") is not None
        assert await manager._signal_key_manager.get_key("bot-1") is None
        assert len(_filled_handlers(manager)) == 1

    async def test_db_only_row_is_restored_or_overwritten(
        self, db, tmp_path, monkeypatch
    ):
        manager = await _manager(db, tmp_path)
        strategy = await _register(db, tmp_path, "s1")
        state = _fail_insert_bots(db, monkeypatch, OSError("ack lost"), commit=True)

        with pytest.raises(OSError):
            await _create(manager, "bot-1", strategy)

        assert manager.get_bot("bot-1") is None
        assert await _row(db, "bot-1") is not None
        state["on"] = False

        after = await _restart(db, tmp_path / "strategies")
        assert after.manager.get_bot("bot-1").status == BotStatus.CREATED

        await _create(manager, "bot-1", strategy, name="다시")
        assert (await _row(db, "bot-1"))["name"] == "다시"


class TestConcurrentCreate:
    @pytest.mark.parametrize("external", [True, False])
    async def test_same_id_twice_registers_one(self, db, tmp_path, external):
        factory = _Factory(virtual=True)
        manager = await _manager(db, tmp_path, factory)
        strategy = await _register(db, tmp_path, "s1", external=external)

        results = await asyncio.gather(
            _create(manager, "bot-1", strategy, inject_ctx=False, name="첫째"),
            _create(manager, "bot-1", strategy, inject_ctx=False, name="둘째"),
            return_exceptions=True,
        )

        bots = [r for r in results if not isinstance(r, BaseException)]
        errors = [r for r in results if isinstance(r, BaseException)]
        assert len(bots) == 1 and len(errors) == 1, results
        assert isinstance(errors[0], BotAlreadyExistsError)
        assert manager.get_bot("bot-1") is bots[0]
        assert len(_filled_handlers(manager)) == 1
        row = await _row(db, "bot-1")
        assert row["name"] == bots[0].config.name
        assert _snapshot_dir(tmp_path, "bot-1").exists()
        assert factory._virtual_executor._bot_ids == {"bot-1"}
        assert manager._creating_bot_ids == set()


class TestApproval:
    async def test_approval_save_failure_is_execution_failed(
        self, db, tmp_path, monkeypatch
    ):
        manager = await _manager(db, tmp_path, _Factory(virtual=True))
        strategy_id, source = await _register(db, tmp_path, "s1")
        registry = MagicMock()

        async def get(sid: str) -> Any:
            return SimpleNamespace(
                strategy_id=sid, filepath=str(source), status=StrategyStatus.ADOPTED
            )

        registry.get = get
        deps = SimpleNamespace(
            report_store=MagicMock(),
            strategy_registry=registry,
            bot_manager=manager,
            treasury_manager=MagicMock(),
            rule_engine_manager=MagicMock(),
            position_history=MagicMock(),
            eventbus=manager._eventbus,
        )
        service = ApprovalService(
            db, manager._eventbus, executors=build_executors(deps)
        )
        await service.initialize()
        params = {
            "config": {
                "bot_id": "bot-1",
                "strategy_id": strategy_id,
                "account_id": "acc-test",
            }
        }
        await db.execute(
            """INSERT INTO approvals
               (id, type, status, requester, title, body, params,
                reviews, history, reference_id, expires_at, created_at,
                resolved_at, resolved_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "req-1",
                "bot_create",
                ApprovalStatus.PENDING,
                "agent-1",
                "bot create",
                "",
                json.dumps(params),
                "[]",
                "[]",
                "",
                "",
                "2026-01-01T00:00:00+00:00",
                None,
                None,
            ),
        )
        _fail_insert_bots(db, monkeypatch, OSError("disk full"))

        result = await service.approve("req-1", resolved_by="owner")

        assert result.status == ApprovalStatus.EXECUTION_FAILED
        _assert_absent(manager, tmp_path, "bot-1")


class TestNormalCreate:
    @pytest.mark.parametrize("virtual", [True, False])
    async def test_normal_create_unchanged(self, db, tmp_path, virtual):
        factory = _Factory(virtual=virtual)
        manager = await _manager(db, tmp_path, factory)
        strategy = await _register(db, tmp_path, "s1")

        bot = await _create(manager, "bot-1", strategy, inject_ctx=False)

        assert manager.get_bot("bot-1") is bot
        assert bot.status == BotStatus.CREATED
        assert [b["bot_id"] for b in manager.list_bots()] == ["bot-1"]
        assert (await _row(db, "bot-1"))["name"] == "이름-bot-1"
        assert await manager._signal_key_manager.get_key("bot-1") is not None
        assert _snapshot_dir(tmp_path, "bot-1").exists()
        assert len(_filled_handlers(manager)) == 1
        if virtual:
            assert factory._virtual_executor._bot_ids == {"bot-1"}
        else:
            assert factory._virtual_executor is None
