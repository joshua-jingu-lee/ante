"""BotManager start_bot/stop_bot state machine 회귀 (#1759).

Refs #1759: 중복 start/stop 이 성공으로 끝나던 silent-success 결함 잠금.
``BotManager.start_bot`` / ``stop_bot`` 는
``Bot.start`` / ``Bot.stop`` 위에 strict state machine 을 적용해 중복
호출을 ``BotStateConflict`` (code=``BOT_STATE_CONFLICT``) 로 거부한다.
``resume_bot`` 의 status 체크 + raise 패턴과 동형.

회귀 매트릭스:

- R1: ``start_bot`` 두 번 → 두 번째 ``BotStateConflict`` raise + code.
- R2: ``stop_bot`` 두 번 → 두 번째 ``BotStateConflict`` raise + code.
- R3: ``ante bot start <id>`` CLI 가 IPC server 의 ``BOT_STATE_CONFLICT``
  응답을 JSON envelope (``{status: "error", code, message}``) 로 그대로
  매핑하고 exit 1.
- R4: ``ante bot stop <id>`` CLI 가 동일하게 ``BOT_STATE_CONFLICT`` envelope
  + exit 1 을 보존한다.
- R5 (caller silent-ignore 회귀 보존):
  - EventBus 경로 ``_on_bot_stop_request`` 가 비실행 봇에서도 raise 하지
    않는다 (rule engine 의 중복 발행 / cold path 호환).
  - approval ``bot_stop`` executor (``main.py`` lambda 대체) 가 비실행
    봇에서도 raise 하지 않는다 (BotStoppedEvent 재처리 호환).

R3/R4 는 ``tests/unit/test_cli_bot_lifecycle.py`` 의 동형 envelope 테스트
(``test_bot_start_state_conflict_envelope`` /
``test_bot_stop_state_conflict_envelope``) 와 중복 잠금이지만 #1759 의
silent-success → strict state machine 전환 회귀를 한 파일에서 self-contained
하게 추적할 수 있도록 명시 포함한다 (Codex branch review 1 blocking).
"""

from __future__ import annotations

import asyncio
import contextlib

import polars as pl
import pytest

from ante.bot import BotConfig, BotManager
from ante.bot.config import BotStatus
from ante.bot.exceptions import BOT_STATE_CONFLICT_CODE, BotStateConflict
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import BotStopEvent
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    Strategy,
    StrategyContext,
    StrategyMeta,
)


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


class _NoopStrategy(Strategy):
    meta = StrategyMeta(name="noop", version="1.0.0", description="state conflict test")

    async def on_step(self, context):  # type: ignore[override]
        return []


@pytest.fixture
def eventbus() -> EventBus:
    return EventBus()


@pytest.fixture
def ctx() -> StrategyContext:
    return StrategyContext(
        bot_id="bot-1759",
        data_provider=_FakeDataProvider(),
        portfolio=_FakePortfolio(),
        order_view=_FakeOrders(),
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
async def manager(eventbus: EventBus, db: Database) -> BotManager:
    m = BotManager(eventbus=eventbus, db=db, supervised=False)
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
async def supervised(eventbus: EventBus, db: Database) -> BotManager:
    """운영의 조립과 같은 새 길의 관리자(#3654)."""
    m = BotManager(eventbus=eventbus, db=db, supervised=True)
    await m.initialize()
    yield m
    await asyncio.wait_for(m.stop_all(), timeout=5.0)


async def _create_bot(
    manager: BotManager, ctx: StrategyContext, *, bot_id: str = "bot-1759"
):
    config = BotConfig(
        bot_id=bot_id,
        strategy_id=f"strat-{bot_id}",
        account_id="acc-test",
    )
    return await manager.create_bot(config, _NoopStrategy, ctx)


# ── R1: start_bot 두 번 → BotStateConflict ─────────────────────────────


async def test_start_bot_twice_raises_state_conflict(
    manager: BotManager, ctx: StrategyContext
) -> None:
    """이미 실행 중인 봇에 대한 두 번째 start_bot 은 BotStateConflict."""
    bot = await _create_bot(manager, ctx)
    await manager.start_bot(bot.bot_id)
    try:
        assert bot.status == BotStatus.RUNNING

        with pytest.raises(BotStateConflict) as exc:
            await manager.start_bot(bot.bot_id)

        assert exc.value.code == BOT_STATE_CONFLICT_CODE
        # 메시지에 bot_id 및 현재 상태가 노출된다 (운영 추적용).
        assert bot.bot_id in str(exc.value)
        assert BotStatus.RUNNING.value in str(exc.value)
        # 봇 상태는 RUNNING 그대로 — 거부가 부수효과를 남기지 않는다.
        assert bot.status == BotStatus.RUNNING
    finally:
        await manager.stop_bot(bot.bot_id)


# ── R2: stop_bot 두 번 → BotStateConflict ──────────────────────────────


async def test_stop_bot_twice_raises_state_conflict(
    manager: BotManager, ctx: StrategyContext
) -> None:
    """이미 정지된 봇에 대한 두 번째 stop_bot 은 BotStateConflict."""
    bot = await _create_bot(manager, ctx)
    await manager.start_bot(bot.bot_id)
    await manager.stop_bot(bot.bot_id)
    assert bot.status == BotStatus.STOPPED

    with pytest.raises(BotStateConflict) as exc:
        await manager.stop_bot(bot.bot_id)

    assert exc.value.code == BOT_STATE_CONFLICT_CODE
    assert bot.bot_id in str(exc.value)
    assert BotStatus.STOPPED.value in str(exc.value)
    assert bot.status == BotStatus.STOPPED


async def test_stop_bot_on_created_state_raises_state_conflict(
    manager: BotManager, ctx: StrategyContext
) -> None:
    """``CREATED`` 상태(시작된 적 없는 봇) stop_bot 은 BotStateConflict.

    ``Bot.stop()`` 이 ``RUNNING``/``ERROR`` 만 처리하므로 manager 도 동일
    범위로 정합.
    """
    bot = await _create_bot(manager, ctx, bot_id="bot-1759-created")
    assert bot.status == BotStatus.CREATED

    with pytest.raises(BotStateConflict) as exc:
        await manager.stop_bot(bot.bot_id)

    assert exc.value.code == BOT_STATE_CONFLICT_CODE
    assert BotStatus.CREATED.value in str(exc.value)


async def test_state_conflict_is_caught_by_except_bot_error(
    manager: BotManager, ctx: StrategyContext
) -> None:
    """start/stop 의 상태 충돌은 except BotError 로 잡히는 예외로 던져진다."""
    from ante.bot.exceptions import BotError

    bot = await _create_bot(manager, ctx, bot_id="bot-conflict-base")

    with pytest.raises(BotError) as stop_exc:
        await manager.stop_bot(bot.bot_id)
    await manager.start_bot(bot.bot_id)
    try:
        with pytest.raises(BotError) as start_exc:
            await manager.start_bot(bot.bot_id)
    finally:
        if bot.status == BotStatus.RUNNING:
            await manager.stop_bot(bot.bot_id)

    assert type(stop_exc.value) is BotStateConflict
    assert type(start_exc.value) is BotStateConflict


# ── R5: caller silent-ignore 회귀 보존 ─────────────────────────────────


async def test_on_bot_stop_request_silent_ignores_state_conflict(
    manager: BotManager, ctx: StrategyContext, eventbus: EventBus
) -> None:
    """EventBus ``BotStopEvent`` 핸들러는 비실행 봇에서도 raise 하지 않는다.

    rule engine 이 한도 위반으로 발행한 이벤트가 중복 수신되거나 봇이
    이미 중지되어 있을 수 있다 — 이 cold path 는 idempotent 의미를
    유지한다.
    """
    bot = await _create_bot(manager, ctx, bot_id="bot-1759-evt")
    # 시작된 적 없는 봇 (status=CREATED) — stop_bot 직접 호출은 R2 에서
    # BotStateConflict 가 발생함을 확인했다. 같은 봇에 BotStopEvent 를
    # 발행하면 핸들러가 silent ignore 하여 raise 가 전파되지 않는다.
    assert bot.status == BotStatus.CREATED

    # 핸들러가 BotStateConflict 를 흡수하는지 직접 호출로 검증한다
    # (eventbus.publish 는 핸들러 예외를 로깅만 하고 삼킬 수 있어 회귀
    # 보장이 약하다 — 핸들러 함수를 직접 await 한다).
    event = BotStopEvent(
        account_id="acc-test", bot_id=bot.bot_id, reason="test-1759-cold-path"
    )
    # raise 가 전파되지 않으면 통과. 어떤 예외든 잡히면 회귀.
    await manager._on_bot_stop_request(event)
    # 상태는 CREATED 그대로 (silent ignore).
    assert bot.status == BotStatus.CREATED


async def test_approval_bot_stop_executor_silent_ignores_state_conflict(
    supervised: BotManager, ctx: StrategyContext
) -> None:
    """approval ``bot_stop`` executor 는 비실행 봇에서도 raise 하지 않는다.

    #3654: 인라인 사본 대신 실제 ``approval.handlers._exec_bot_stop_idempotent``
    를 운영의 관리자(새 길)에서 부른다. 멱등은 관리자의 정지가 맡는다(쉬는 봇의
    정지는 빈 정리 결과로 성공) — executor 는 충돌을 삼키지 않는다.
    """
    from types import SimpleNamespace

    from ante.approval.handlers import _exec_bot_stop_idempotent

    bot = await _create_bot(supervised, ctx, bot_id="bot-1759-approval")
    assert bot.status == BotStatus.CREATED

    deps = SimpleNamespace(bot_manager=supervised)
    await _exec_bot_stop_idempotent(deps, {"bot_id": bot.bot_id})  # type: ignore[arg-type]
    assert bot.status == BotStatus.CREATED


async def _approval_service_on(manager: BotManager, db: Database, eventbus: EventBus):
    """실제 ``_init_approval`` 로 executor 가 등록된 ApprovalService 를 만든다."""
    from types import SimpleNamespace

    from ante.main import Services, _init_approval

    s = Services()
    s.db = db
    s.eventbus = eventbus
    s.config = SimpleNamespace(get=lambda key, default=None: {})
    s.bot_manager = manager
    await _init_approval(s)
    return s


async def _cancel_expire_task(s) -> None:  # noqa: ANN001
    if s.approval_expire_task is not None:
        s.approval_expire_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await s.approval_expire_task


async def test_approval_bot_stop_on_already_stopped_bot_succeeds_without_side_effects(
    supervised: BotManager, ctx: StrategyContext, db: Database, eventbus: EventBus
) -> None:
    """이미 멈춘 봇에 대한 bot_stop 결재도 성공하고, 중지 이벤트는 한 번만 난다.

    #3654: 운영의 관리자(새 길)에서 본다 — 멱등은 관리자의 정지가 맡는다.
    """
    manager = supervised
    from ante.approval.models import ApprovalStatus
    from ante.eventbus.events import ApprovalResolvedEvent, BotStoppedEvent

    stopped: list[BotStoppedEvent] = []

    async def _on_stopped(event: BotStoppedEvent) -> None:
        stopped.append(event)

    eventbus.subscribe(BotStoppedEvent, _on_stopped)
    resolutions: list[ApprovalResolvedEvent] = []

    async def _on_resolved(event: ApprovalResolvedEvent) -> None:
        resolutions.append(event)

    eventbus.subscribe(ApprovalResolvedEvent, _on_resolved)
    bot = await _create_bot(manager, ctx, bot_id="bot-approval-stop")
    await manager.start_bot(bot.bot_id)
    s = await _approval_service_on(manager, db, eventbus)
    try:
        approvals = s.approval_service
        first = await approvals.create(
            type="bot_stop",
            requester="agent-1",
            title="stop",
            params={"bot_id": bot.bot_id},
        )
        await approvals.approve(first.id, resolved_by="owner")
        assert bot.status == BotStatus.STOPPED
        assert len(stopped) == 1
        stopped_at_first = bot.get_info()["stopped_at"]
        assert stopped_at_first is not None

        second = await approvals.create(
            type="bot_stop",
            requester="agent-1",
            title="stop again",
            params={"bot_id": bot.bot_id},
        )
        result = await approvals.approve(second.id, resolved_by="owner")

        assert result.status == ApprovalStatus.APPROVED
        assert [h["action"] for h in result.history][-1] == "executed"
        stored = await approvals.get(second.id)
        assert stored is not None and stored.status == ApprovalStatus.APPROVED
        assert bot.status == BotStatus.STOPPED
        assert len(stopped) == 1
        assert bot.get_info()["stopped_at"] == stopped_at_first
        resolved = [e for e in resolutions if e.approval_id in (first.id, second.id)]
        assert [e.resolution for e in resolved] == [
            ApprovalStatus.APPROVED,
            ApprovalStatus.APPROVED,
        ]
    finally:
        await _cancel_expire_task(s)


async def test_approval_bot_stop_propagates_errors_other_than_state_conflict(
    manager: BotManager, db: Database, eventbus: EventBus
) -> None:
    """state conflict 가 아닌 BotError 는 삼키지 않아 결재가 실행 실패로 남는다."""
    from ante.approval.models import ApprovalStatus

    s = await _approval_service_on(manager, db, eventbus)
    try:
        approvals = s.approval_service
        request = await approvals.create(
            type="bot_stop",
            requester="agent-1",
            title="stop ghost",
            params={"bot_id": "bot-ghost"},
        )
        result = await approvals.approve(request.id, resolved_by="owner")

        assert result.status == ApprovalStatus.EXECUTION_FAILED
        failure = result.history[-1]
        assert failure["action"] == "execution_failed"
        assert "bot-ghost" in failure["detail"]
    finally:
        await _cancel_expire_task(s)


# ── 정상 흐름 sanity (회귀 보존) ──────────────────────────────────────


async def test_start_then_stop_remains_legal(
    manager: BotManager, ctx: StrategyContext
) -> None:
    """정상 start → stop 흐름은 state machine 도입 후에도 그대로 동작."""
    bot = await _create_bot(manager, ctx, bot_id="bot-1759-happy")
    await manager.start_bot(bot.bot_id)
    assert bot.status == BotStatus.RUNNING
    await manager.stop_bot(bot.bot_id)
    assert bot.status == BotStatus.STOPPED


# ── R3/R4: CLI envelope passthrough (BOT_STATE_CONFLICT) ──────────────
#
# IPC server.py 의 ``except BotError`` 분기가 ``BotStateConflict.code`` 를
# 그대로 응답 envelope 에 실어주고, CLI(``ante bot start``/``ante bot stop``)
# 의 ipc_helpers 가 ``{status, code, message}`` JSON 으로 통과시키는지 잠근다.
# ``test_cli_bot_lifecycle.py`` 와 동형이지만 #1759 회귀 파일에 명시 포함하여
# silent-success → strict state machine 전환을 한 자리에서 추적한다.


def _make_member_mock():
    from unittest.mock import MagicMock

    from ante.member.models import MemberType

    member = MagicMock()
    member.member_id = "test-user-1759"
    member.type = MemberType.HUMAN
    return member


def _invoke_cli_with_mock_ipc(args: list[str], ipc_response: dict):
    """``ante bot ...`` CLI 호출 + IPC 응답 mock (인증 우회).

    ``test_cli_bot_lifecycle.py`` 의 ``_invoke_cli`` 와 동형 패턴.
    """
    from unittest.mock import AsyncMock, patch

    from click.testing import CliRunner

    from ante.cli.main import cli

    def _mock_auth(ctx):
        ctx.obj["member"] = _make_member_mock()

    runner = CliRunner()
    with (
        patch("ante.cli.main.authenticate_member", side_effect=_mock_auth),
        patch(
            "ante.cli.commands.ipc_helpers.get_socket_path",
            return_value="/tmp/test-1759.sock",
        ),
        patch("ante.cli.commands.ipc_helpers.IPCClient") as mock_ipc_cls,
    ):
        mock_client = AsyncMock()
        mock_client.send.return_value = ipc_response
        mock_ipc_cls.return_value = mock_client
        result = runner.invoke(
            cli,
            args,
            obj={"member": _make_member_mock()},
            env={"ANTE_MEMBER_TOKEN": ""},
            catch_exceptions=False,
        )
    return result


def test_cli_bot_start_state_conflict_envelope_passthrough() -> None:
    """R3: ``ante --format json bot start <id>`` 가 IPC 의 BOT_STATE_CONFLICT 를
    JSON envelope 으로 그대로 통과시키고 exit 1."""
    import json

    ipc_response = {
        "id": "req-1759-r3",
        "status": "error",
        "error": {
            "code": BOT_STATE_CONFLICT_CODE,
            "message": "이미 실행 중인 봇입니다: bot-1759",
        },
    }
    result = _invoke_cli_with_mock_ipc(
        ["--format", "json", "bot", "start", "bot-1759"], ipc_response
    )

    assert result.exit_code == 1
    data = json.loads(result.output)
    assert data["status"] == "error"
    assert data["code"] == BOT_STATE_CONFLICT_CODE
    assert "이미 실행 중인" in data["message"]


def test_cli_bot_stop_state_conflict_envelope_passthrough() -> None:
    """R4: ``ante --format json bot stop <id>`` 가 IPC 의 BOT_STATE_CONFLICT 를
    JSON envelope 으로 그대로 통과시키고 exit 1."""
    import json

    ipc_response = {
        "id": "req-1759-r4",
        "status": "error",
        "error": {
            "code": BOT_STATE_CONFLICT_CODE,
            "message": "정지할 수 없는 상태입니다: bot-1759 (stopped)",
        },
    }
    result = _invoke_cli_with_mock_ipc(
        ["--format", "json", "bot", "stop", "bot-1759"], ipc_response
    )

    assert result.exit_code == 1
    data = json.loads(result.output)
    assert data["status"] == "error"
    assert data["code"] == BOT_STATE_CONFLICT_CODE
    assert "정지할 수 없는" in data["message"]
