"""전략의 채택 통제가 결재를 거치지 않는 경로에서도 지켜지는지 (#2839).

- 채택으로 바뀌는 길은 ``strategy_adopt`` 결재의 실행 하나뿐이다.
- 실전 계좌의 봇에 새로 묶이는 전략은 채택된 것뿐이고, 폐기된 전략은 어느
  계좌에도 새로 묶이지 않는다. 가상 계좌·결재 경로·이미 묶인 봇은 그대로다.

실제 DB 위의 ``StrategyRegistry``·``BotManager``(스냅샷 포함)를 쓰고, 계좌
서비스만 대역이다(매니저는 계좌의 ``get`` 만 부른다).
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

import ante
from ante.account.errors import AccountNotFoundError
from ante.account.models import Account, AccountStatus, TradingMode
from ante.approval.handlers import build_executors
from ante.approval.service import ApprovalService
from ante.bot import BotConfig, BotManager, BotStatus
from ante.cli.main import cli
from ante.contracts import error_spec_for_exception, ipc_error_payload
from ante.core import Database
from ante.core.registry import ServiceRegistry
from ante.eventbus import EventBus
from ante.ipc.registry import CommandRegistry, register_all_handlers
from ante.ipc.server import IPCServer, IPCServerState
from ante.member.models import Member, MemberRole, MemberType
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    StrategyContext,
    StrategyMeta,
)
from ante.strategy.exceptions import (
    StrategyAdoptionRequiresApprovalError,
    StrategyNotAdoptedError,
    StrategyNotFoundError,
)
from ante.strategy.loader import StrategyLoader
from ante.strategy.registry import StrategyRegistry, StrategyStatus
from ante.strategy.snapshot import StrategySnapshot

LIVE = "acc-live"
VIRTUAL = "acc-virtual"
NO_MODE = "acc-no-mode"
TRANSITION = "STRATEGY_INVALID_STATUS_TRANSITION"
NOT_ADOPTED = "STRATEGY_NOT_ADOPTED"

_SOURCE = """
from ante.strategy import Strategy, StrategyMeta


class {cls}(Strategy):
    meta = StrategyMeta(name="{name}", version="1.0.0", description="probe")

    async def on_step(self, context):
        return []
"""


class _Data(DataProvider):
    async def get_ohlcv(self, symbol, timeframe="1d", limit=100):
        raise AssertionError("데이터를 읽지 않는다")

    async def get_current_price(self, symbol):
        return 100.0

    async def get_indicator(self, symbol, indicator, params=None):
        return {}


class _Portfolio(PortfolioView):
    def get_positions(self, bot_id):
        return {}

    def get_balance(self, bot_id):
        return {"total": 1000000.0, "available": 500000.0}


class _Orders(OrderView):
    def get_open_orders(self, bot_id):
        return []


def _ctx(bot_id: str) -> StrategyContext:
    return StrategyContext(
        bot_id=bot_id,
        data_provider=_Data(),
        portfolio=_Portfolio(),
        order_view=_Orders(),
    )


class _Factory:
    def create(self, config: BotConfig) -> StrategyContext:
        return _ctx(config.bot_id)


def _account(account_id: str, mode: TradingMode) -> Account:
    return Account(
        account_id=account_id,
        name=account_id,
        exchange="KRX",
        currency="KRW",
        trading_mode=mode,
        status=AccountStatus.ACTIVE,
    )


class _Accounts:
    """계좌 서비스 대역 — 없는 계좌는 ``AccountNotFoundError``."""

    def __init__(self) -> None:
        self.accounts: dict[str, Any] = {
            LIVE: _account(LIVE, TradingMode.LIVE),
            VIRTUAL: _account(VIRTUAL, TradingMode.VIRTUAL),
            NO_MODE: SimpleNamespace(
                account_id=NO_MODE,
                name=NO_MODE,
                exchange="KRX",
                currency="KRW",
                status=AccountStatus.ACTIVE,
            ),
        }

    async def get(self, account_id: str) -> Any:
        if account_id not in self.accounts:
            raise AccountNotFoundError(f"계좌 없음: {account_id}")
        return self.accounts[account_id]

    async def list(self, status: AccountStatus | None = None) -> list[Any]:
        found = self.accounts.values()
        return [a for a in found if status is None or a.status == status]


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    await database.connect()
    yield database
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(database.close(), timeout=5.0)


@pytest.fixture
async def registry(db):
    reg = StrategyRegistry(db)
    await reg.initialize()
    return reg


@pytest.fixture
def snapshot_root(tmp_path) -> Path:
    return tmp_path / "strategies"


def _manager(db, snapshot_root, *, accounts: Any = "default") -> BotManager:
    return BotManager(
        eventbus=EventBus(),
        db=db,
        context_factory=_Factory(),  # type: ignore[arg-type]
        account_service=_Accounts() if accounts == "default" else accounts,
        snapshot=StrategySnapshot(snapshot_root),
    )


@pytest.fixture
async def manager(db, snapshot_root):
    m = _manager(db, snapshot_root)
    await m.initialize()
    yield m
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(m.stop_all(), timeout=5.0)


async def _register(registry, tmp_path: Path, name: str, status=None) -> str:
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    path = src / f"{name}.py"
    path.write_text(_SOURCE.format(cls=f"P_{name}", name=name), encoding="utf-8")
    record = await registry.register(
        path, StrategyMeta(name=name, version="1.0.0", description="probe")
    )
    if status == StrategyStatus.ADOPTED:
        await registry.adopt_via_approval(record.strategy_id)
    elif status == StrategyStatus.ARCHIVED:
        await registry.update_status(record.strategy_id, StrategyStatus.ARCHIVED)
    return record.strategy_id


async def _create(manager, registry, bot_id: str, strategy_id: str, account: str):
    record = await registry.get(strategy_id)
    source = Path(record.filepath)
    return await manager.create_bot(
        BotConfig(bot_id=bot_id, strategy_id=strategy_id, account_id=account),
        StrategyLoader.load(source),
        source_path=source,
    )


async def _bot_row(db, bot_id: str) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT * FROM bots WHERE bot_id = ?", (bot_id,))
    return dict(row) if row is not None else None


async def _status(registry, strategy_id: str) -> StrategyStatus:
    record = await registry.get(strategy_id)
    assert record is not None
    return record.status


# ── 상태 변경: 채택은 결재로만 ─────────────────────────────────────────────


async def test_update_status_refuses_adoption(registry, tmp_path):
    """상태 변경 함수는 등록 상태의 전략을 채택으로 바꾸지 않는다."""
    sid = await _register(registry, tmp_path, "reg")
    with pytest.raises(StrategyAdoptionRequiresApprovalError) as exc_info:
        await registry.update_status(sid, StrategyStatus.ADOPTED)
    assert isinstance(exc_info.value, ValueError)
    assert error_spec_for_exception(exc_info.value).code == TRANSITION
    assert ipc_error_payload(exc_info.value)["code"] == TRANSITION
    assert str(exc_info.value) == (
        f"전략 채택은 strategy_adopt 결재로만 할 수 있습니다: {sid} (registered)"
    )
    assert await _status(registry, sid) == StrategyStatus.REGISTERED


async def test_update_status_refuses_adoption_from_archived(registry, tmp_path):
    """보관 상태에서 채택으로의 변경도 같은 예외로 거부한다."""
    sid = await _register(registry, tmp_path, "arc", StrategyStatus.ARCHIVED)
    with pytest.raises(StrategyAdoptionRequiresApprovalError):
        await registry.update_status(sid, StrategyStatus.ADOPTED)
    assert await _status(registry, sid) == StrategyStatus.ARCHIVED


async def test_update_status_reports_missing_strategy_first(registry):
    """없는 전략은 채택 목표여도 전략 없음으로 먼저 거부한다."""
    with pytest.raises(StrategyNotFoundError):
        await registry.update_status("ghost_v1.0.0", StrategyStatus.ADOPTED)


async def test_other_transitions_are_unchanged(registry, tmp_path):
    """등록→보관, 채택→보관은 상태 변경 함수로 그대로 된다."""
    reg = await _register(registry, tmp_path, "reg")
    adopted = await _register(registry, tmp_path, "ado", StrategyStatus.ADOPTED)
    await registry.update_status(reg, StrategyStatus.ARCHIVED)
    await registry.update_status(adopted, StrategyStatus.ARCHIVED)
    assert await _status(registry, reg) == StrategyStatus.ARCHIVED
    assert await _status(registry, adopted) == StrategyStatus.ARCHIVED
    with pytest.raises(ValueError, match="전환 불가"):
        await registry.update_status(reg, StrategyStatus.ARCHIVED)


async def test_adopt_via_approval_keeps_the_transition_table(registry, tmp_path):
    """결재 전용 채택은 등록 상태만 채택으로 바꾼다."""
    sid = await _register(registry, tmp_path, "reg")
    await registry.adopt_via_approval(sid)
    assert await _status(registry, sid) == StrategyStatus.ADOPTED
    with pytest.raises(ValueError, match="전환 불가"):
        await registry.adopt_via_approval(sid)
    arc = await _register(registry, tmp_path, "arc", StrategyStatus.ARCHIVED)
    with pytest.raises(ValueError, match="전환 불가"):
        await registry.adopt_via_approval(arc)
    with pytest.raises(StrategyNotFoundError):
        await registry.adopt_via_approval("ghost_v1.0.0")


async def test_strategy_adopt_approval_still_adopts(registry, tmp_path):
    """결재의 채택 실행은 그대로 전략을 채택 상태로 바꾼다."""
    sid = await _register(registry, tmp_path, "reg")
    deps = SimpleNamespace(
        report_store=SimpleNamespace(update_status=AsyncMock()),
        strategy_registry=registry,
        eventbus=None,
    )
    executors = build_executors(deps)  # type: ignore[arg-type]
    await executors["strategy_adopt"]({"strategy_id": sid, "report_id": "r-1"})
    assert await _status(registry, sid) == StrategyStatus.ADOPTED


class _IPCHarness:
    def __init__(self, registry: StrategyRegistry) -> None:
        self.audit_logger = MagicMock()
        self.audit_logger.log = AsyncMock(return_value=None)
        commands = CommandRegistry()
        register_all_handlers(commands)
        services = ServiceRegistry(
            account=MagicMock(),
            bot_manager=MagicMock(),
            treasury_manager=MagicMock(),
            dynamic_config=MagicMock(),
            approval=MagicMock(),
            reconciler=MagicMock(),
            eventbus=MagicMock(),
            strategy_registry=registry,
            audit_logger=self.audit_logger,
        )
        self.server = IPCServer("/tmp/unused.sock", services, commands)
        self.server._state = IPCServerState.RUNNING

    async def set_status(self, strategy_id: str, status: str) -> dict:
        return await self.server._dispatch(
            {
                "id": "req-1",
                "command": "strategy.set_status",
                "args": {"strategy_id": strategy_id, "status": status},
                "actor": "master",
            }
        )


@pytest.mark.parametrize("current", [None, StrategyStatus.ARCHIVED])
async def test_ipc_set_status_refuses_adoption(registry, tmp_path, current):
    """IPC 상태 변경은 채택 목표를 상태 전이 오류 코드로 거부한다."""
    sid = await _register(registry, tmp_path, "s", current)
    response = await _IPCHarness(registry).set_status(sid, "adopted")
    assert response["status"] == "error"
    assert response["error"]["code"] == TRANSITION
    assert "strategy_adopt 결재로만" in response["error"]["message"]
    assert await _status(registry, sid) == (current or StrategyStatus.REGISTERED)


@pytest.mark.parametrize(
    ("current", "target", "message"),
    [
        (
            StrategyStatus.ARCHIVED,
            "archived",
            "전환 불가: archived → archived (허용: )",
        ),
        (
            StrategyStatus.ARCHIVED,
            "registered",
            "전환 불가: archived → registered (허용: )",
        ),
        (
            StrategyStatus.ADOPTED,
            "registered",
            "전환 불가: adopted → registered (허용: archived)",
        ),
    ],
    ids=["archived-archived", "archived-registered", "adopted-registered"],
)
async def test_ipc_set_status_rejects_other_transitions(
    registry, tmp_path, current, target, message
):
    """IPC 상태 변경은 채택이 아닌 불가 전이도 상태 전이 오류 코드로 거부한다."""
    sid = await _register(registry, tmp_path, "s", current)
    harness = _IPCHarness(registry)
    response = await harness.set_status(sid, target)
    assert response["error"] == {"code": TRANSITION, "message": message}
    assert await _status(registry, sid) == current
    harness.audit_logger.log.assert_not_awaited()


async def test_failed_adopt_approval_keeps_the_history_detail(db, registry, tmp_path):
    """전이표가 막은 결재 채택의 실행 실패 이력은 전이 문구를 그대로 남긴다."""
    sid = await _register(registry, tmp_path, "arc", StrategyStatus.ARCHIVED)
    deps = SimpleNamespace(
        report_store=SimpleNamespace(update_status=AsyncMock()),
        strategy_registry=registry,
        eventbus=None,
    )
    service = ApprovalService(
        db=db,
        eventbus=EventBus(),
        executors=build_executors(deps),  # type: ignore[arg-type]
    )
    await service.initialize()
    request = await service.create(
        type="strategy_adopt",
        requester="agent",
        title="채택",
        params={"strategy_id": sid, "report_id": "r-1"},
    )
    await service.approve(request.id)
    stored = await service.get(request.id)
    assert stored is not None
    assert stored.status == "execution_failed"
    assert stored.history[-1]["action"] == "execution_failed"
    assert stored.history[-1]["detail"] == "전환 불가: archived → adopted (허용: )"
    assert await _status(registry, sid) == StrategyStatus.ARCHIVED


async def test_ipc_set_status_still_archives(registry, tmp_path):
    """IPC 상태 변경의 보관은 그대로다."""
    sid = await _register(registry, tmp_path, "s")
    response = await _IPCHarness(registry).set_status(sid, "archived")
    assert response["status"] == "ok"
    assert await _status(registry, sid) == StrategyStatus.ARCHIVED


_MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=["strategy:read", "strategy:write"],
)


def _cli_set_status(db_path: Path, strategy_id: str, status: str):
    from ante.cli.commands import strategy as strategy_cmd

    @contextlib.asynccontextmanager
    async def _registry_on(*args, **kwargs):
        database = Database(str(db_path))
        await database.connect()
        try:
            reg = StrategyRegistry(database)
            await reg.initialize()
            yield reg, database
        finally:
            await database.close()

    def _set_member(ctx) -> None:
        ctx.obj = ctx.obj or {}
        ctx.obj["member"] = _MASTER

    with (
        patch.object(strategy_cmd, "_create_registry", new=_registry_on),
        patch("ante.cli.cold_path.is_active_runtime", return_value=False),
        patch("ante.cli.main.authenticate_member", side_effect=_set_member),
    ):
        return CliRunner().invoke(
            cli,
            ["--format", "json", "strategy", "set-status", strategy_id]
            + ["--status", status],
        )


async def _seed(tmp_path: Path, status=None) -> tuple[Path, str]:
    db_path = tmp_path / "cli.db"
    database = Database(str(db_path))
    await database.connect()
    try:
        reg = StrategyRegistry(database)
        await reg.initialize()
        sid = await _register(reg, tmp_path, "cli", status)
    finally:
        await database.close()
    return db_path, sid


async def _read_status(db_path: Path, strategy_id: str) -> StrategyStatus:
    database = Database(str(db_path))
    await database.connect()
    try:
        return await _status(StrategyRegistry(database), strategy_id)
    finally:
        await database.close()


@pytest.mark.parametrize("current", [None, StrategyStatus.ARCHIVED])
async def test_cli_offline_set_status_refuses_adoption(tmp_path, current):
    """서버가 꺼진 CLI 상태 변경도 채택 목표를 거부하고 종료 코드 1로 끝난다."""
    db_path, sid = await _seed(tmp_path, current)
    result = await asyncio.to_thread(_cli_set_status, db_path, sid, "adopted")
    assert result.exit_code == 1, result.output
    line = next(x for x in result.output.splitlines() if x.startswith("{"))
    payload = json.loads(line)
    assert payload["status"] == "error"
    assert payload["code"] == TRANSITION
    assert await _read_status(db_path, sid) == (current or StrategyStatus.REGISTERED)


async def test_cli_offline_and_ipc_agree_on_a_disallowed_transition(tmp_path):
    """보관에서 보관으로의 전이는 서버가 꺼진 CLI와 IPC가 같은 코드·문구다."""
    db_path, sid = await _seed(tmp_path, StrategyStatus.ARCHIVED)
    result = await asyncio.to_thread(_cli_set_status, db_path, sid, "archived")
    assert result.exit_code == 1, result.output
    line = next(x for x in result.output.splitlines() if x.startswith("{"))
    cli_payload = json.loads(line)
    database = Database(str(db_path))
    await database.connect()
    try:
        reg = StrategyRegistry(database)
        await reg.initialize()
        response = await _IPCHarness(reg).set_status(sid, "archived")
    finally:
        await database.close()
    assert response["error"]["code"] == cli_payload["code"] == TRANSITION
    assert response["error"]["message"] == cli_payload["message"]


async def test_cli_offline_set_status_still_archives(tmp_path):
    """서버가 꺼진 CLI 상태 변경의 보관은 그대로다."""
    db_path, sid = await _seed(tmp_path)
    result = await asyncio.to_thread(_cli_set_status, db_path, sid, "archived")
    assert result.exit_code == 0, result.output
    assert await _read_status(db_path, sid) == StrategyStatus.ARCHIVED


# ── 봇 배정: 실전 계좌는 채택된 전략만, 폐기는 어디서든 거부 ────────────────


def _assert_not_adopted(exc: BaseException, message: str) -> None:
    assert isinstance(exc, StrategyNotAdoptedError)
    assert error_spec_for_exception(exc).code == NOT_ADOPTED
    assert error_spec_for_exception(exc).category == "state_conflict"
    assert str(exc) == message


async def _assert_no_trace(manager, db, snapshot_root, bot_id: str) -> None:
    assert manager.get_bot(bot_id) is None
    assert await _bot_row(db, bot_id) is None
    assert not (snapshot_root / ".running" / bot_id).exists()


@pytest.mark.parametrize("account", [LIVE, NO_MODE])
async def test_live_create_refuses_registered_strategy(
    manager, registry, db, snapshot_root, tmp_path, account
):
    """실전 계좌(거래 모드 없음 포함)는 채택되지 않은 전략으로 봇을 만들지 않는다."""
    sid = await _register(registry, tmp_path, "reg")
    with pytest.raises(StrategyNotAdoptedError) as exc_info:
        await _create(manager, registry, "bot-a", sid, account)
    _assert_not_adopted(
        exc_info.value, f"전략이 adopted 상태가 아닙니다: {sid} (registered)"
    )
    await _assert_no_trace(manager, db, snapshot_root, "bot-a")


async def test_live_create_accepts_adopted_strategy(manager, registry, db, tmp_path):
    """실전 계좌는 채택된 전략으로 봇을 만든다."""
    sid = await _register(registry, tmp_path, "ado", StrategyStatus.ADOPTED)
    bot = await _create(manager, registry, "bot-a", sid, LIVE)
    assert bot.config.strategy_id == sid
    assert (await _bot_row(db, "bot-a"))["strategy_id"] == sid


async def test_virtual_create_accepts_registered_strategy(
    manager, registry, db, tmp_path
):
    """가상 계좌는 등록만 된 전략으로도 봇을 만든다."""
    sid = await _register(registry, tmp_path, "reg")
    bot = await _create(manager, registry, "bot-v", sid, VIRTUAL)
    assert bot.config.strategy_id == sid
    assert (await _bot_row(db, "bot-v"))["strategy_id"] == sid


@pytest.mark.parametrize("account", [LIVE, VIRTUAL])
async def test_create_refuses_archived_strategy(
    manager, registry, db, snapshot_root, tmp_path, account
):
    """폐기된 전략은 어느 계좌에서도 봇을 만들지 않는다."""
    sid = await _register(registry, tmp_path, "arc", StrategyStatus.ARCHIVED)
    with pytest.raises(StrategyNotAdoptedError) as exc_info:
        await _create(manager, registry, "bot-x", sid, account)
    _assert_not_adopted(exc_info.value, f"폐기된 전략은 봇에 배정할 수 없습니다: {sid}")
    await _assert_no_trace(manager, db, snapshot_root, "bot-x")


async def test_live_create_without_strategy_record_is_refused(
    manager, db, snapshot_root, tmp_path
):
    """실전 계좌는 레지스트리 기록이 없는 전략으로 봇을 만들지 않는다."""
    path = tmp_path / "ghost.py"
    path.write_text(_SOURCE.format(cls="Ghost", name="ghost"), encoding="utf-8")
    with pytest.raises(StrategyNotAdoptedError):
        await manager.create_bot(
            BotConfig(bot_id="bot-g", strategy_id="ghost_v1.0.0", account_id=LIVE),
            StrategyLoader.load(path),
            source_path=path,
        )
    await _assert_no_trace(manager, db, snapshot_root, "bot-g")


async def test_create_on_missing_account_is_refused(
    manager, registry, db, snapshot_root, tmp_path
):
    """계좌를 찾지 못하면 봇을 만들지 않는다."""
    sid = await _register(registry, tmp_path, "reg")
    with pytest.raises(AccountNotFoundError):
        await _create(manager, registry, "bot-m", sid, "acc-missing")
    await _assert_no_trace(manager, db, snapshot_root, "bot-m")


async def test_manager_without_account_service_is_virtual(
    db, snapshot_root, registry, tmp_path
):
    """계좌 서비스가 없는 조립은 가상으로 보고 등록만 된 전략을 받는다."""
    m = _manager(db, snapshot_root, accounts=None)
    await m.initialize()
    sid = await _register(registry, tmp_path, "reg")
    bot = await _create(m, registry, "bot-n", sid, LIVE)
    assert bot.config.strategy_id == sid


async def _snapshot_bytes(snapshot_root: Path, bot_id: str) -> dict[str, bytes]:
    root = snapshot_root / ".running" / bot_id
    return {p.name: p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


async def _assert_update_refused(
    manager, db, snapshot_root, bot_id: str, old: str, new: str, message: str
):
    before = await _snapshot_bytes(snapshot_root, bot_id)
    with pytest.raises(StrategyNotAdoptedError) as exc_info:
        await manager.update_bot(bot_id, strategy_id=new)
    _assert_not_adopted(exc_info.value, message)
    assert manager.get_bot(bot_id).config.strategy_id == old
    assert (await _bot_row(db, bot_id))["strategy_id"] == old
    assert await _snapshot_bytes(snapshot_root, bot_id) == before


async def test_live_update_refuses_registered_strategy(
    manager, registry, db, snapshot_root, tmp_path
):
    """실전 계좌의 봇은 채택되지 않은 전략으로 바꾸지 않는다."""
    old = await _register(registry, tmp_path, "ado", StrategyStatus.ADOPTED)
    new = await _register(registry, tmp_path, "reg")
    await _create(manager, registry, "bot-a", old, LIVE)
    await _assert_update_refused(
        manager,
        db,
        snapshot_root,
        "bot-a",
        old,
        new,
        f"전략이 adopted 상태가 아닙니다: {new} (registered)",
    )


@pytest.mark.parametrize("account", [LIVE, VIRTUAL])
async def test_update_refuses_archived_strategy(
    manager, registry, db, snapshot_root, tmp_path, account
):
    """폐기된 전략으로는 어느 계좌의 봇도 바꾸지 않는다."""
    old = await _register(registry, tmp_path, "ado", StrategyStatus.ADOPTED)
    new = await _register(registry, tmp_path, "arc", StrategyStatus.ARCHIVED)
    await _create(manager, registry, "bot-a", old, account)
    await _assert_update_refused(
        manager,
        db,
        snapshot_root,
        "bot-a",
        old,
        new,
        f"폐기된 전략은 봇에 배정할 수 없습니다: {new}",
    )


async def test_virtual_update_accepts_registered_strategy(
    manager, registry, db, tmp_path
):
    """가상 계좌의 봇은 등록만 된 전략으로 바꿀 수 있다."""
    old = await _register(registry, tmp_path, "old")
    new = await _register(registry, tmp_path, "new")
    await _create(manager, registry, "bot-v", old, VIRTUAL)
    bot = await manager.update_bot("bot-v", strategy_id=new)
    assert bot.config.strategy_id == new
    assert (await _bot_row(db, "bot-v"))["strategy_id"] == new


async def test_bound_bot_keeps_working_after_archive(manager, registry, db, tmp_path):
    """이미 묶인 봇은 전략이 폐기돼도 같은 전략 갱신·시작·정지가 그대로다."""
    sid = await _register(registry, tmp_path, "ado", StrategyStatus.ADOPTED)
    await _create(manager, registry, "bot-a", sid, LIVE)
    await registry.update_status(sid, StrategyStatus.ARCHIVED)
    bot = await manager.update_bot("bot-a", strategy_id=sid, interval_seconds=120)
    assert bot.config.interval_seconds == 120
    await manager.start_bot("bot-a")
    await manager.stop_bot("bot-a")
    assert manager.get_bot("bot-a").status == BotStatus.STOPPED


@pytest.mark.parametrize("status", [None, StrategyStatus.ARCHIVED])
async def test_restore_keeps_live_bot_bound_to_unadopted_strategy(
    db, registry, snapshot_root, tmp_path, status
):
    """기동 복원은 채택되지 않았거나 폐기된 전략에 묶인 실전 봇도 복원한다."""
    sid = await _register(registry, tmp_path, "reg", status)
    config = {"bot_id": "bot-r", "strategy_id": sid, "account_id": LIVE}
    m = _manager(db, snapshot_root)
    await m.initialize()
    await db.execute(
        "INSERT INTO bots (bot_id, name, strategy_id, account_id, config_json)"
        " VALUES (?, ?, ?, ?, ?)",
        ("bot-r", "bot-r", sid, LIVE, json.dumps(config)),
    )
    assert await m.restore_bots() == 1
    assert m.get_bot("bot-r").config.strategy_id == sid


# ── 결재 경로는 그대로 ────────────────────────────────────────────────────


@pytest.mark.parametrize("method", ["assign_strategy", "change_strategy"])
async def test_approval_rebinds_live_bot_to_adopted_strategy(
    manager, registry, db, tmp_path, method
):
    """결재의 배정·교체 실행은 실전 계좌의 봇에 채택된 전략을 그대로 묶는다."""
    old = await _register(registry, tmp_path, "old", StrategyStatus.ADOPTED)
    new = await _register(registry, tmp_path, "new", StrategyStatus.ADOPTED)
    await _create(manager, registry, "bot-a", old, LIVE)
    deps = SimpleNamespace(strategy_registry=registry, bot_manager=manager)
    executors = build_executors(deps)  # type: ignore[arg-type]
    await executors[f"bot_{method}"]({"bot_id": "bot-a", "strategy_id": new})
    assert manager.get_bot("bot-a").config.strategy_id == new
    assert (await _bot_row(db, "bot-a"))["strategy_id"] == new


async def test_approval_creates_live_bot_with_adopted_strategy(
    manager, registry, db, tmp_path
):
    """결재의 봇 생성 실행은 실전 계좌에 채택된 전략으로 봇을 만든다."""
    sid = await _register(registry, tmp_path, "ado", StrategyStatus.ADOPTED)
    deps = SimpleNamespace(strategy_registry=registry, bot_manager=manager)
    executors = build_executors(deps)  # type: ignore[arg-type]
    await executors["bot_create"](
        {"config": {"bot_id": "bot-c", "strategy_id": sid, "account_id": LIVE}}
    )
    assert (await _bot_row(db, "bot-c"))["strategy_id"] == sid


# ── 정적 잠금 ─────────────────────────────────────────────────────────────

_SRC = Path(ante.__file__).parent


def _call_sites(predicate) -> list[tuple[str, str]]:
    """``src/ante`` 의 호출 중 ``predicate`` 를 만족하는 것의 (파일, 함수)."""
    found: list[tuple[str, str]] = []

    def _visit(node: ast.AST, rel: str, owner: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            owner = getattr(node, "name", "<lambda>")
        if isinstance(node, ast.Call) and predicate(node):
            found.append((rel, owner))
        for child in ast.iter_child_nodes(node):
            _visit(child, rel, owner)

    for path in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        _visit(tree, path.relative_to(_SRC).as_posix(), "<module>")
    return found


def _calls_attr(name: str):
    def _match(node: ast.Call) -> bool:
        target = node.func
        return isinstance(target, ast.Attribute) and target.attr == name

    return _match


def _restoring_not_false(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg == "restoring":
            value = kw.value
            return not (isinstance(value, ast.Constant) and value.value is False)
    return False


def test_adopt_via_approval_is_called_only_by_the_adopt_executor():
    """결재 전용 채택 메서드의 호출부는 채택 결재의 실행 하나뿐이다."""
    sites = _call_sites(_calls_attr("adopt_via_approval"))
    assert sites == [("approval/handlers.py", "_exec_strategy_adopt")]


def test_restoring_is_set_only_by_restore():
    """배정 검사를 건너뛰는 복원 표시를 주는 호출부는 복원 함수 하나뿐이다."""
    sites = _call_sites(_restoring_not_false)
    assert sites == [("bot/manager.py", "_restore_bot")]
    default = inspect.signature(BotManager._prepare_strategy).parameters["restoring"]
    assert default.default is False
