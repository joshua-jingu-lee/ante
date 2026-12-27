"""결재 유형별 executor 등록 및 승인→실행 테스트.

Refs #446: 8건 executor 신규 등록 검증.
Refs #2933: 실제 build_executors·build_validators 조립을 쓴다.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.approval.handlers import build_executors, build_validators
from ante.approval.models import ApprovalStatus, ApprovalValidationError
from ante.approval.service import ApprovalService
from ante.bot.lifecycle import IntentReason
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.report.models import ReportStatus


@pytest.fixture
async def db(tmp_path):
    """테스트용 SQLite DB."""
    db = Database(str(tmp_path / "test.db"))
    await db.connect()
    # Refs #1897: aiosqlite Connection 누수 차단.
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture
async def eventbus():
    return EventBus()


def _build_deps(monkeypatch: pytest.MonkeyPatch) -> tuple[SimpleNamespace, dict]:
    """실제 executor·validator 조립에 넘길 mock deps를 생성.

    Returns:
        (deps, mocks) — mocks에서 호출 검증 가능.
    """
    from ante.bot.config import BotStatus
    from ante.strategy.loader import StrategyLoader
    from ante.strategy.registry import StrategyStatus

    class FakeStrategy:
        pass

    report_store = MagicMock()
    report_store.get = AsyncMock(
        return_value=SimpleNamespace(
            report_id="rpt", strategy_name="momentum", strategy_version="1.0"
        )
    )
    report_store.update_status = AsyncMock()

    strategy_registry = MagicMock()
    strategy_record = SimpleNamespace(
        strategy_id="strat-1",
        name="momentum",
        version="1.0",
        filepath="/tmp/strategy.py",
        status=StrategyStatus.ADOPTED,
    )
    strategy_registry.get = AsyncMock(return_value=strategy_record)
    strategy_registry.update_status = AsyncMock()
    strategy_registry.adopt_via_approval = AsyncMock()
    strategy_loader = MagicMock(return_value=FakeStrategy)
    monkeypatch.setattr(StrategyLoader, "load", strategy_loader)

    bots = {
        "bot-1": SimpleNamespace(
            bot_id="bot-1",
            status=BotStatus.STOPPED,
            config=SimpleNamespace(account_id="acc-test"),
        )
    }
    bot_manager = MagicMock()
    bot_manager.get_bot = MagicMock(side_effect=bots.get)
    bot_manager.is_bot_id_taken = AsyncMock(side_effect=lambda b: b in bots)
    bot_manager.create_bot = AsyncMock()
    bot_manager.assign_strategy = AsyncMock()
    bot_manager.change_strategy = AsyncMock()
    bot_manager.stop_bot = AsyncMock()
    bot_manager.resume_bot = AsyncMock()
    bot_manager.delete_bot = AsyncMock()
    deleting: set[str] = set()
    bot_manager.is_bot_deleting = MagicMock(side_effect=deleting.__contains__)

    treasury = MagicMock()
    treasury.unallocated = 100_000_000
    treasury.currency = "KRW"
    treasury.update_budget = AsyncMock()
    treasury_manager = MagicMock()
    treasury_manager.get = MagicMock(return_value=treasury)

    rule_engine = MagicMock()
    rule_engine_manager = MagicMock()
    rule_engine_manager.get = MagicMock(return_value=rule_engine)

    position_history = MagicMock()
    position_history.get_positions_sync = MagicMock(return_value=[])

    deps = SimpleNamespace(
        report_store=report_store,
        strategy_registry=strategy_registry,
        bot_manager=bot_manager,
        treasury_manager=treasury_manager,
        rule_engine_manager=rule_engine_manager,
        position_history=position_history,
        eventbus=None,
    )
    mocks = {
        "report_store": report_store,
        "strategy_registry": strategy_registry,
        "strategy_record": strategy_record,
        "strategy_loader": strategy_loader,
        "strategy_cls": FakeStrategy,
        "bot_manager": bot_manager,
        "bots": bots,
        "deleting": deleting,
        "treasury": treasury,
        "treasury_manager": treasury_manager,
        "rule_engine": rule_engine,
        "rule_engine_manager": rule_engine_manager,
    }
    return deps, mocks


@pytest.fixture
async def service_with_executors(db, eventbus, monkeypatch):
    """실제 executor·validator가 등록된 ApprovalService."""
    deps, mocks = _build_deps(monkeypatch)
    svc = ApprovalService(
        db=db,
        eventbus=eventbus,
        executors=build_executors(deps),
        validators=build_validators(deps),
    )
    await svc.initialize()
    return svc, mocks


class TestStrategyAdoptExecutor:
    """strategy_adopt executor 테스트."""

    async def test_approve_calls_adopt_via_approval(self, service_with_executors):
        from ante.strategy.registry import StrategyStatus

        svc, mocks = service_with_executors
        mocks["strategy_record"].status = StrategyStatus.REGISTERED
        order: list[str] = []
        mocks["strategy_registry"].adopt_via_approval.side_effect = lambda *_: (
            order.append("strategy")
        )
        mocks["report_store"].update_status.side_effect = lambda *_: order.append(
            "report"
        )
        req = await svc.create(
            type="strategy_adopt",
            requester="agent",
            title="전략 채택",
            params={
                "report_id": "rpt-001",
                "strategy_id": "strat-001",
                "strategy_name": "momentum",
            },
        )
        await svc.approve(req.id)
        mocks["report_store"].update_status.assert_awaited_once_with(
            "rpt-001", ReportStatus.ADOPTED
        )
        mocks["strategy_registry"].adopt_via_approval.assert_awaited_once_with(
            "strat-001"
        )
        mocks["strategy_registry"].update_status.assert_not_awaited()
        assert order == ["strategy", "report"]


class TestStrategyRetireExecutor:
    """strategy_retire executor 테스트."""

    async def test_approve_calls_update_status_retired(self, service_with_executors):
        from ante.strategy.registry import StrategyStatus

        svc, mocks = service_with_executors
        req = await svc.create(
            type="strategy_retire",
            requester="agent",
            title="전략 폐기",
            params={
                "report_id": "rpt-002",
                "strategy_id": "strat-002",
                "strategy_name": "mean_revert",
            },
        )
        await svc.approve(req.id)
        mocks["report_store"].update_status.assert_awaited_once_with(
            "rpt-002", ReportStatus.ARCHIVED
        )
        mocks["strategy_registry"].update_status.assert_awaited_once_with(
            "strat-002", StrategyStatus.ARCHIVED
        )


class TestStrategyReportCheck:
    """채택·폐기 결재의 리포트 대조 (#2900)."""

    @pytest.mark.parametrize("approval_type", ["strategy_adopt", "strategy_retire"])
    @pytest.mark.parametrize(
        ("report", "message"),
        [
            pytest.param(None, "리포트를 찾을 수 없습니다: rpt-x", id="missing"),
            pytest.param(
                SimpleNamespace(strategy_name="other", strategy_version="1.0"),
                "리포트가 전략과 맞지 않습니다: rpt-x "
                "(전략 이름 'momentum', 버전 '1.0')",
                id="other_name",
            ),
            pytest.param(
                SimpleNamespace(strategy_name="momentum", strategy_version="v1.0"),
                "리포트가 전략과 맞지 않습니다: rpt-x "
                "(전략 이름 'momentum', 버전 '1.0')",
                id="other_version",
            ),
        ],
    )
    async def test_create_and_reopen_refuse_mismatched_report(
        self, service_with_executors, approval_type, report, message
    ):
        from ante.strategy.registry import StrategyStatus

        svc, mocks = service_with_executors
        mocks["strategy_record"].status = StrategyStatus.REGISTERED
        params = {"report_id": "rpt-x", "strategy_id": "strat-1"}
        mocks["report_store"].get.return_value = report

        with pytest.raises(ApprovalValidationError) as ei:
            await svc.create(
                type=approval_type, requester="agent", title="t", params=params
            )
        assert str(ei.value) == message
        assert await svc.list_approvals() == []

        mocks["report_store"].get.return_value = SimpleNamespace(
            strategy_name="momentum", strategy_version="1.0"
        )
        req = await svc.create(
            type=approval_type, requester="agent", title="t", params=params
        )
        await svc.reject(req.id, reject_reason="수정")
        mocks["report_store"].get.return_value = report

        with pytest.raises(ApprovalValidationError) as ei:
            await svc.reopen(req.id, requester="agent", params=params)
        assert str(ei.value) == message
        reloaded = await svc.get(req.id)
        assert reloaded is not None
        assert reloaded.status == ApprovalStatus.REJECTED
        mocks["report_store"].update_status.assert_not_awaited()
        mocks["strategy_registry"].update_status.assert_not_awaited()
        mocks["strategy_registry"].adopt_via_approval.assert_not_awaited()


def _report(report_id: str) -> Any:
    from datetime import UTC, datetime

    from ante.report.models import StrategyReport

    return StrategyReport(
        report_id=report_id,
        strategy_name="momentum",
        strategy_version="1.0",
        strategy_path="strategies/momentum.py",
        status=ReportStatus.SUBMITTED,
        submitted_at=datetime(2026, 12, 8, tzinfo=UTC),
        submitted_by="agent",
        backtest_period="2025-01 ~ 2026-01",
        total_return_pct=1.0,
        total_trades=3,
        sharpe_ratio=0.5,
        max_drawdown_pct=-2.0,
        win_rate=0.5,
        summary="요약",
        rationale="근거",
        risks="위험",
        recommendations="권고",
        detail_json="{}",
    )


async def _real_stores(
    db: Database, eventbus: EventBus, tmp_path: Path, *report_ids: str
) -> tuple[ApprovalService, Any, Any, str]:
    """실제 리포트 저장소·전략 레지스트리·결재 서비스를 조립한다."""
    from ante.report.store import ReportStore
    from ante.strategy.base import StrategyMeta
    from ante.strategy.registry import StrategyRegistry

    reports = ReportStore(db)
    await reports.initialize()
    registry = StrategyRegistry(db)
    await registry.initialize()
    record = await registry.register(
        tmp_path / "momentum.py", StrategyMeta("momentum", "1.0", "모멘텀")
    )
    for report_id in report_ids:
        await reports.submit(_report(report_id))
    deps = SimpleNamespace(
        report_store=reports,
        strategy_registry=registry,
        bot_manager=MagicMock(),
        treasury_manager=MagicMock(),
        rule_engine_manager=MagicMock(),
        position_history=MagicMock(),
        eventbus=None,
    )
    svc = ApprovalService(
        db=db,
        eventbus=eventbus,
        executors=build_executors(deps),
        validators=build_validators(deps),
    )
    await svc.initialize()
    return svc, registry, reports, record.strategy_id


async def _states(
    registry: Any, reports: Any, strategy_id: str, report_id: str
) -> tuple[Any, Any]:
    stored = await registry.get(strategy_id)
    report = await reports.get(report_id)
    assert stored is not None
    assert report is not None
    return stored.status, report.status


async def test_adopt_then_retire_with_matching_report_runs_to_end(
    db, eventbus, tmp_path
):
    """맞는 리포트로 채택·폐기 결재가 요청·승인·실행을 끝까지 간다 (#2900)."""
    from ante.strategy.registry import StrategyStatus

    svc, registry, reports, strategy_id = await _real_stores(
        db, eventbus, tmp_path, "rpt-2900"
    )
    params = {"report_id": "rpt-2900", "strategy_id": strategy_id}

    for approval_type, strategy_status, report_status in (
        ("strategy_adopt", StrategyStatus.ADOPTED, ReportStatus.ADOPTED),
        ("strategy_retire", StrategyStatus.ARCHIVED, ReportStatus.ARCHIVED),
    ):
        req = await svc.create(
            type=approval_type, requester="agent", title="t", params=params
        )
        approved = await svc.approve(req.id)
        assert approved.status == ApprovalStatus.APPROVED
        stored = await registry.get(strategy_id)
        assert stored is not None
        assert stored.status == strategy_status
        report = await reports.get("rpt-2900")
        assert report is not None
        assert report.status == report_status
        assert report.reviewed_at is not None


class TestStrategyAdoptStatus:
    """채택 결재는 등록 상태의 전략만 받고, 실행기는 전략을 먼저 바꾼다 (#3441)."""

    @pytest.mark.parametrize(
        ("prepare", "message"),
        [
            pytest.param("adopt", "이미 채택된 전략입니다", id="adopted"),
            pytest.param("archive", "이미 보관된 전략입니다", id="archived"),
        ],
    )
    async def test_create_refuses_unregistered_strategy(
        self, db, eventbus, tmp_path, prepare, message
    ):
        from ante.strategy.registry import StrategyStatus

        svc, registry, reports, strategy_id = await _real_stores(
            db, eventbus, tmp_path, "rpt-a"
        )
        if prepare == "adopt":
            await registry.adopt_via_approval(strategy_id)
            expected = StrategyStatus.ADOPTED
        else:
            await registry.update_status(strategy_id, StrategyStatus.ARCHIVED)
            expected = StrategyStatus.ARCHIVED

        with pytest.raises(ApprovalValidationError) as ei:
            await svc.create(
                type="strategy_adopt",
                requester="agent",
                title="t",
                params={"report_id": "rpt-a", "strategy_id": strategy_id},
            )
        assert str(ei.value) == message
        assert ei.value.code == "APPROVAL_VALIDATION_ERROR"
        assert await svc.list_approvals() == []
        assert await _states(registry, reports, strategy_id, "rpt-a") == (
            expected,
            ReportStatus.SUBMITTED,
        )

    async def test_reopen_refuses_archived_strategy(self, db, eventbus, tmp_path):
        from ante.strategy.registry import StrategyStatus

        svc, registry, reports, strategy_id = await _real_stores(
            db, eventbus, tmp_path, "rpt-a"
        )
        params = {"report_id": "rpt-a", "strategy_id": strategy_id}
        req = await svc.create(
            type="strategy_adopt", requester="agent", title="t", params=params
        )
        await svc.reject(req.id, reject_reason="보완")
        await registry.update_status(strategy_id, StrategyStatus.ARCHIVED)

        with pytest.raises(ApprovalValidationError) as ei:
            await svc.reopen(req.id, requester="agent", params=params)
        assert str(ei.value) == "이미 보관된 전략입니다"
        reloaded = await svc.get(req.id)
        assert reloaded is not None
        assert reloaded.status == ApprovalStatus.REJECTED
        assert await _states(registry, reports, strategy_id, "rpt-a") == (
            StrategyStatus.ARCHIVED,
            ReportStatus.SUBMITTED,
        )

    async def test_strategy_archived_after_request_leaves_report(
        self, db, eventbus, tmp_path
    ):
        from ante.strategy.registry import StrategyStatus

        svc, registry, reports, strategy_id = await _real_stores(
            db, eventbus, tmp_path, "rpt-a"
        )
        req = await svc.create(
            type="strategy_adopt",
            requester="agent",
            title="t",
            params={"report_id": "rpt-a", "strategy_id": strategy_id},
        )
        await registry.update_status(strategy_id, StrategyStatus.ARCHIVED)

        result = await svc.approve(req.id)
        assert result.status == ApprovalStatus.EXECUTION_FAILED
        assert result.history[-1]["action"] == "execution_failed"
        assert await _states(registry, reports, strategy_id, "rpt-a") == (
            StrategyStatus.ARCHIVED,
            ReportStatus.SUBMITTED,
        )

    async def test_second_pending_adoption_leaves_its_report(
        self, db, eventbus, tmp_path
    ):
        from ante.strategy.registry import StrategyStatus

        svc, registry, reports, strategy_id = await _real_stores(
            db, eventbus, tmp_path, "rpt-a", "rpt-b"
        )
        first = await svc.create(
            type="strategy_adopt",
            requester="agent",
            title="t",
            params={"report_id": "rpt-a", "strategy_id": strategy_id},
        )
        second = await svc.create(
            type="strategy_adopt",
            requester="agent",
            title="t",
            params={"report_id": "rpt-b", "strategy_id": strategy_id},
        )

        assert (await svc.approve(first.id)).status == ApprovalStatus.APPROVED
        failed = await svc.approve(second.id)
        assert failed.status == ApprovalStatus.EXECUTION_FAILED
        assert await _states(registry, reports, strategy_id, "rpt-a") == (
            StrategyStatus.ADOPTED,
            ReportStatus.ADOPTED,
        )
        assert await _states(registry, reports, strategy_id, "rpt-b") == (
            StrategyStatus.ADOPTED,
            ReportStatus.SUBMITTED,
        )

    async def test_report_update_failure_leaves_strategy_adopted(
        self, db, eventbus, tmp_path, monkeypatch
    ):
        from ante.strategy.registry import StrategyStatus

        svc, registry, reports, strategy_id = await _real_stores(
            db, eventbus, tmp_path, "rpt-a"
        )
        req = await svc.create(
            type="strategy_adopt",
            requester="agent",
            title="t",
            params={"report_id": "rpt-a", "strategy_id": strategy_id},
        )
        monkeypatch.setattr(
            reports, "update_status", AsyncMock(side_effect=RuntimeError("db"))
        )

        result = await svc.approve(req.id)
        assert result.status == ApprovalStatus.EXECUTION_FAILED
        assert await _states(registry, reports, strategy_id, "rpt-a") == (
            StrategyStatus.ADOPTED,
            ReportStatus.SUBMITTED,
        )

        monkeypatch.undo()
        again = await svc.approve(req.id)
        assert again.status == ApprovalStatus.EXECUTION_FAILED
        assert await _states(registry, reports, strategy_id, "rpt-a") == (
            StrategyStatus.ADOPTED,
            ReportStatus.SUBMITTED,
        )


async def test_adopt_validator_accepts_exactly_adoptable_statuses(monkeypatch):
    """검증기가 받는 상태가 전이표에서 채택으로 갈 수 있는 상태와 같다 (#3441)."""
    from ante.strategy.registry import _ALLOWED_TRANSITIONS, StrategyStatus

    deps, mocks = _build_deps(monkeypatch)
    validate = build_validators(deps)["strategy_adopt"]
    accepted = set()
    rejected = {}
    for status in StrategyStatus:
        mocks["strategy_record"].status = status
        results = await validate({"report_id": "rpt", "strategy_id": "strat-1"})
        if all(r.grade != "fail" for r in results):
            accepted.add(status)
        else:
            rejected[status] = next(r.detail for r in results if r.grade == "fail")

    assert set(_ALLOWED_TRANSITIONS) == set(StrategyStatus)
    adoptable = {
        status
        for status, targets in _ALLOWED_TRANSITIONS.items()
        if StrategyStatus.ADOPTED in targets
    }
    assert accepted == adoptable == {StrategyStatus.REGISTERED}
    assert rejected == {
        StrategyStatus.ADOPTED: "이미 채택된 전략입니다",
        StrategyStatus.ARCHIVED: "이미 보관된 전략입니다",
    }


class TestBotCreateExecutor:
    """bot_create executor 테스트."""

    async def test_approve_calls_create_bot(self, service_with_executors):
        from ante.bot.config import BotConfig

        svc, mocks = service_with_executors
        params = {
            "config": {
                "bot_id": "bot-new",
                "strategy_id": "strat-1",
                "name": "momentum-bot",
                "account_id": "acc-test",
                "interval_seconds": 60,
            }
        }
        req = await svc.create(
            type="bot_create",
            requester="agent",
            title="봇 생성",
            params=params,
        )
        await svc.approve(req.id)
        expected_config = BotConfig(
            bot_id="bot-new",
            strategy_id="strat-1",
            name="momentum-bot",
            account_id="acc-test",
            interval_seconds=60,
        )
        mocks["bot_manager"].create_bot.assert_awaited_once_with(
            config=expected_config,
            strategy_cls=mocks["strategy_cls"],
            source_path=Path("/tmp/strategy.py"),
        )
        mocks["strategy_registry"].get.assert_awaited_with("strat-1")
        mocks["strategy_loader"].assert_called_once_with(Path("/tmp/strategy.py"))

    async def test_create_rejects_legacy_flat_payload(self, service_with_executors):
        svc, mocks = service_with_executors
        with pytest.raises(ApprovalValidationError, match="params.config"):
            await svc.create(
                type="bot_create",
                requester="agent",
                title="봇 생성",
                params={"account_id": "acc-test", "strategy_id": "strat-1"},
            )
        mocks["bot_manager"].create_bot.assert_not_awaited()

    async def test_create_rejects_unadopted_strategy(self, service_with_executors):
        from ante.strategy.registry import StrategyStatus

        svc, mocks = service_with_executors
        mocks["strategy_record"].status = StrategyStatus.REGISTERED
        with pytest.raises(ApprovalValidationError, match="adopted"):
            await svc.create(
                type="bot_create",
                requester="agent",
                title="봇 생성",
                params={
                    "config": {
                        "bot_id": "bot-new",
                        "strategy_id": "strat-1",
                        "account_id": "acc-test",
                    }
                },
            )
        mocks["bot_manager"].create_bot.assert_not_awaited()


class TestBotAssignStrategyExecutor:
    """bot_assign_strategy executor 테스트."""

    async def test_approve_calls_assign_strategy(self, service_with_executors):
        svc, mocks = service_with_executors
        req = await svc.create(
            type="bot_assign_strategy",
            requester="agent",
            title="전략 배정",
            params={"bot_id": "bot-1", "strategy_id": "strat-1"},
        )
        await svc.approve(req.id)
        mocks["bot_manager"].assign_strategy.assert_awaited_once_with(
            "bot-1", "strat-1"
        )

    async def test_create_rejects_missing_bot(self, service_with_executors):
        svc, mocks = service_with_executors
        with pytest.raises(ApprovalValidationError, match="봇이 존재하지 않음"):
            await svc.create(
                type="bot_assign_strategy",
                requester="agent",
                title="전략 배정",
                params={"bot_id": "bot-missing", "strategy_id": "strat-1"},
            )
        mocks["bot_manager"].assign_strategy.assert_not_awaited()

    async def test_approve_fails_when_strategy_unadopted_after_create(
        self, service_with_executors
    ):
        from ante.strategy.registry import StrategyStatus

        svc, mocks = service_with_executors
        req = await svc.create(
            type="bot_assign_strategy",
            requester="agent",
            title="전략 배정",
            params={"bot_id": "bot-1", "strategy_id": "strat-1"},
        )
        mocks["strategy_record"].status = StrategyStatus.REGISTERED
        result = await svc.approve(req.id)
        assert result.status == ApprovalStatus.EXECUTION_FAILED
        mocks["bot_manager"].assign_strategy.assert_not_awaited()


class TestBotChangeStrategyExecutor:
    """bot_change_strategy executor 테스트."""

    async def test_approve_calls_change_strategy(self, service_with_executors):
        svc, mocks = service_with_executors
        req = await svc.create(
            type="bot_change_strategy",
            requester="agent",
            title="전략 변경",
            params={"bot_id": "bot-1", "strategy_id": "strat-2"},
        )
        await svc.approve(req.id)
        mocks["bot_manager"].change_strategy.assert_awaited_once_with(
            "bot-1", "strat-2"
        )


class TestBotStopExecutor:
    """bot_stop executor 테스트."""

    async def test_approve_calls_stop_bot(self, service_with_executors):
        svc, mocks = service_with_executors
        req = await svc.create(
            type="bot_stop",
            requester="agent",
            title="봇 중지",
            params={"bot_id": "bot-1", "reason": "손실 누적"},
        )
        await svc.approve(req.id)
        mocks["bot_manager"].stop_bot.assert_awaited_once_with(
            "bot-1", reason=IntentReason.APPROVAL
        )


class TestBotResumeExecutor:
    """bot_resume executor 테스트."""

    async def test_approve_calls_resume_bot(self, service_with_executors):
        svc, mocks = service_with_executors
        req = await svc.create(
            type="bot_resume",
            requester="agent",
            title="봇 재개",
            params={"bot_id": "bot-1", "reason": "에러 해소"},
        )
        await svc.approve(req.id)
        mocks["bot_manager"].resume_bot.assert_awaited_once_with("bot-1")


class TestBotDeleteExecutor:
    """bot_delete executor 테스트."""

    async def test_approve_calls_delete_bot(self, service_with_executors):
        svc, mocks = service_with_executors
        req = await svc.create(
            type="bot_delete",
            requester="agent",
            title="봇 삭제",
            params={"bot_id": "bot-1", "reason": "전략 폐기"},
        )
        await svc.approve(req.id)
        mocks["bot_manager"].delete_bot.assert_awaited_once_with("bot-1")


class TestBudgetChangeExecutor:
    """budget_change executor 테스트."""

    async def test_approve_calls_update_budget(self, service_with_executors):
        svc, mocks = service_with_executors
        req = await svc.create(
            type="budget_change",
            requester="agent",
            title="예산 변경",
            params={
                "account_id": "acc-test",
                "bot_id": "bot-1",
                "amount": 25000000,
                "current": 10000000,
            },
        )
        await svc.approve(req.id)
        mocks["treasury"].update_budget.assert_awaited_once_with("bot-1", 25000000)


_FOREIGN = (
    "bot_id='bot-1' 의 account_id는 'acc-test' 인데 요청은 'acc-x' 입니다. "
    "다른 계좌의 예산을 변경할 수 없습니다."
)


class TestBudgetChangeTarget:
    """예산 변경의 사전 검증과 실행이 봇의 존재와 계좌와 삭제 중을 확인한다."""

    @pytest.mark.parametrize(
        ("bot_id", "account_id", "detail"),
        [
            ("bot-gone", "acc-test", "봇이 존재하지 않음"),
            ("bot-1", "acc-x", f"(approval.budget_change.validate) {_FOREIGN}"),
            ("bot-del", "acc-test", "삭제 중인 봇입니다 — 예산을 바꿀 수 없습니다"),
        ],
        ids=["missing", "other-account", "deleting"],
    )
    def test_validator_fails_an_unfit_target(
        self, monkeypatch, bot_id, account_id, detail
    ):
        from ante.bot.config import BotStatus

        deps, mocks = _build_deps(monkeypatch)
        mocks["bots"]["bot-del"] = SimpleNamespace(
            bot_id="bot-del",
            status=BotStatus.STOPPED,
            config=SimpleNamespace(account_id="acc-test"),
        )
        mocks["deleting"].add("bot-del")
        checks = build_validators(deps)["budget_change"](
            {"bot_id": bot_id, "account_id": account_id, "amount": 100}
        )
        assert [(c.grade, c.detail, c.reviewer) for c in checks] == [
            ("fail", detail, "system:bot_manager")
        ]

    @pytest.mark.parametrize(
        ("bot_id", "account_id", "code", "message"),
        [
            ("bot-gone", "acc-test", "BOT_NOT_FOUND", "Bot not found: bot-gone"),
            (
                "bot-1",
                "acc-x",
                "VALIDATION_ERROR",
                f"(approval.budget_change.exec) {_FOREIGN}",
            ),
        ],
        ids=["missing", "other-account"],
    )
    async def test_executor_refuses_before_the_treasury(
        self, monkeypatch, bot_id, account_id, code, message
    ):
        deps, mocks = _build_deps(monkeypatch)
        run = build_executors(deps)["budget_change"]
        from ante.bot.exceptions import BotNotFoundError
        from ante.core.account_id import InvalidAccountIdError

        with pytest.raises((BotNotFoundError, InvalidAccountIdError)) as refused:
            await run({"bot_id": bot_id, "account_id": account_id, "amount": 100})
        assert getattr(refused.value, "code", None) == code
        assert str(refused.value) == message
        mocks["treasury"].update_budget.assert_not_awaited()


class TestRuleChangeExecutor:
    """rule_change executor 테스트."""

    async def test_approve_stores_the_strategy_rules(self, db, eventbus, monkeypatch):
        from ante.config.dynamic import DynamicConfigService
        from ante.rule.manager import RuleEngineManager

        deps, mocks = _build_deps(monkeypatch)
        mocks["bots"]["bot-1"].config = SimpleNamespace(
            account_id="acc-test", strategy_id="momentum_v1.0"
        )
        dynamic_config = DynamicConfigService(db, eventbus)
        await dynamic_config.initialize()
        manager = RuleEngineManager(eventbus=eventbus, account_service=MagicMock())
        manager.create_engine("acc-test")
        deps.rule_engine_manager = manager
        deps.dynamic_config = dynamic_config
        svc = ApprovalService(
            db=db,
            eventbus=eventbus,
            executors=build_executors(deps),
            validators=build_validators(deps),
        )
        await svc.initialize()
        rules = [{"type": "position_size", "max_position_percent": 0.2}]
        req = await svc.create(
            type="rule_change",
            requester="agent",
            title="규칙 변경",
            params={"account_id": "acc-test", "bot_id": "bot-1", "rules": rules},
        )

        await svc.approve(req.id)

        stored = await svc.get(req.id)
        assert stored is not None
        assert stored.status == ApprovalStatus.APPROVED, stored.history
        assert await dynamic_config.get("accounts.acc-test.strategy_rules") == {
            "momentum_v1.0": rules
        }
        assert manager.get("acc-test").strategy_rule_configs("momentum_v1.0") == rules


class TestAllExecutorsRegistered:
    """모든 결재 유형에 executor가 등록되어 있는지 확인."""

    def test_all_types_have_executor(self, monkeypatch):
        """10개 결재 유형 모두 executor가 등록되어 있다."""
        deps, _ = _build_deps(monkeypatch)
        executors = build_executors(deps)
        expected_types = {
            "strategy_adopt",
            "strategy_retire",
            "bot_create",
            "bot_assign_strategy",
            "bot_change_strategy",
            "bot_stop",
            "bot_resume",
            "bot_delete",
            "budget_change",
            "rule_change",
        }
        assert set(executors.keys()) == expected_types


_BIG_INT = 10**400

_BAD_BUDGET_EXEC = [
    {"bot_id": "bot-1", "amount": -1},
    {"bot_id": "bot-1", "amount": True},
    {"bot_id": "bot-1", "amount": "1000"},
    {"bot_id": "bot-1", "amount": None},
    {"bot_id": "bot-1", "amount": float("nan")},
    {"bot_id": "bot-1", "amount": float("inf")},
    {"bot_id": "bot-1", "amount": float("-inf")},
    {"bot_id": "bot-1", "amount": _BIG_INT},
    {"bot_id": "bot-1"},
    {"amount": 100},
    {"bot_id": "", "amount": 100},
    {"bot_id": 123, "amount": 100},
    {"bot_id": None, "amount": 100},
    {"bot_id": 1, "amount": 1_000, "current": 0},
    {"bot_id": "bot-1", "amount": -1, "current": 0},
]
_BAD_BUDGET_CURRENT = [
    {"bot_id": "bot-1", "amount": 100, "current": "abc"},
    {"bot_id": "bot-1", "amount": 100, "current": _BIG_INT},
    {"bot_id": "bot-1", "amount": 100, "current": True},
    {"bot_id": "bot-1", "amount": 100, "current": None},
    {"bot_id": "bot-1", "amount": 100, "current": -1},
    {"bot_id": "bot-1", "amount": 100, "current": float("nan")},
]
_BAD_BUDGET = _BAD_BUDGET_EXEC + _BAD_BUDGET_CURRENT
_GOOD_BUDGET = [
    {"bot_id": "bot-1", "amount": 25000, "current": 0},
    {"bot_id": "bot-1", "amount": 2500.5},
    {"bot_id": "bot-1", "amount": 0},
    {"bot_id": "bot-1", "amount": 0.0, "current": 1000.5},
    {"bot_id": "bot-1", "amount": 1000},
]


def _ids(prefix: str, cases: list[Any]) -> list[str]:
    return [f"{prefix}-{i:02d}" for i in range(len(cases))]


@pytest.fixture
async def budget_env(db, eventbus, monkeypatch):
    """실제 검증기·실행기·Treasury 와 검증기 없이 저장만 하는 서비스."""
    from ante.treasury.treasury import Treasury

    deps, mocks = _build_deps(monkeypatch)
    treasury = Treasury(db, eventbus, account_id="acc-test")
    await treasury.initialize()
    await treasury.set_account_balance(1_000_000)
    await treasury.allocate("bot-1", 1000)
    deps.treasury_manager = MagicMock()
    deps.treasury_manager.get = MagicMock(
        side_effect={"acc-test": treasury}.__getitem__
    )
    svc = ApprovalService(
        db=db,
        eventbus=eventbus,
        executors=build_executors(deps),
        validators=build_validators(deps),
    )
    await svc.initialize()
    raw = ApprovalService(
        db=db, eventbus=eventbus, executors=build_executors(deps), validators={}
    )
    return SimpleNamespace(svc=svc, raw=raw, treasury=treasury, mocks=mocks)


def _allocated(treasury: Any) -> float | None:
    budget = treasury.get_budget("bot-1")
    return budget.allocated if budget else None


class TestBudgetChangeFormat:
    """예산 변경 결재가 받는 형식 밖의 요청을 제출·재상신·승인 실행에서 막는다."""

    @pytest.mark.parametrize("params", _BAD_BUDGET, ids=_ids("bad", _BAD_BUDGET))
    async def test_create_rejects_and_saves_nothing(self, budget_env, params):
        with pytest.raises(ApprovalValidationError) as exc_info:
            await budget_env.svc.create(
                type="budget_change",
                requester="agent",
                title="예산 변경",
                params={**params, "account_id": "acc-test"},
            )
        assert exc_info.value.code == "APPROVAL_VALIDATION_ERROR"
        assert await budget_env.svc.list_approvals() == []
        assert _allocated(budget_env.treasury) == 1000

    @pytest.mark.parametrize("params", _BAD_BUDGET, ids=_ids("bad", _BAD_BUDGET))
    async def test_reopen_rejects_and_keeps_request(self, budget_env, params):
        svc = budget_env.svc
        good = {"bot_id": "bot-1", "amount": 2000, "account_id": "acc-test"}
        req = await svc.create(
            type="budget_change", requester="agent", title="예산 변경", params=good
        )
        await svc.reject(req.id, reject_reason="다시")
        with pytest.raises(ApprovalValidationError) as exc_info:
            await svc.reopen(
                req.id, requester="agent", params={**params, "account_id": "acc-test"}
            )
        assert exc_info.value.code == "APPROVAL_VALIDATION_ERROR"
        stored = await svc.get(req.id)
        assert stored is not None
        assert stored.status == ApprovalStatus.REJECTED
        assert stored.params == good

    @pytest.mark.parametrize(
        "params", _BAD_BUDGET_EXEC, ids=_ids("bad", _BAD_BUDGET_EXEC)
    )
    async def test_pending_request_fails_at_approval(self, budget_env, params):
        req = await budget_env.raw.create(
            type="budget_change",
            requester="agent",
            title="예산 변경",
            params={**params, "account_id": "acc-test"},
        )
        done = await budget_env.svc.approve(req.id)
        assert done.status == ApprovalStatus.EXECUTION_FAILED
        assert _allocated(budget_env.treasury) == 1000
        assert budget_env.treasury.get_budget("") is None

    async def test_pending_request_current_is_not_rechecked_at_approval(
        self, budget_env
    ):
        req = await budget_env.raw.create(
            type="budget_change",
            requester="agent",
            title="예산 변경",
            params={
                "bot_id": "bot-1",
                "amount": 100,
                "current": "abc",
                "account_id": "acc-test",
            },
        )
        done = await budget_env.svc.approve(req.id)
        assert done.status == ApprovalStatus.APPROVED
        assert _allocated(budget_env.treasury) == 100

    @pytest.mark.parametrize("params", _GOOD_BUDGET, ids=_ids("good", _GOOD_BUDGET))
    async def test_accepted_amount_is_applied_as_requested(self, budget_env, params):
        req = await budget_env.svc.create(
            type="budget_change",
            requester="agent",
            title="예산 변경",
            params={**params, "account_id": "acc-test"},
        )
        assert req.status == ApprovalStatus.PENDING
        assert req.reviews == []
        done = await budget_env.svc.approve(req.id)
        assert done.status == ApprovalStatus.APPROVED
        assert [h["action"] for h in done.history] == [
            "created",
            "approved",
            "executed",
        ]
        assert _allocated(budget_env.treasury) == params["amount"]

    async def test_accepted_amount_over_unallocated_keeps_warning(self, budget_env):
        req = await budget_env.svc.create(
            type="budget_change",
            requester="agent",
            title="예산 변경",
            params={
                "bot_id": "bot-1",
                "amount": 5000000,
                "current": 1000.5,
                "account_id": "acc-test",
            },
        )
        assert req.status == ApprovalStatus.PENDING
        assert [(r["reviewer"], r["result"], r["detail"]) for r in req.reviews] == [
            (
                "system:treasury",
                "warn",
                "미할당 잔액(999,000원) < 증액분(4,999,000원)",
            )
        ]


_BOT_CFG = {"bot_id": "bot-new", "strategy_id": "strat-1", "account_id": "acc-test"}
_BAD_BOT_CFG = [
    {**_BOT_CFG, "max_signals_per_step": 3},
    {**_BOT_CFG, "auto_restart": False},
    {**_BOT_CFG, "unknown_key": "x"},
    {**_BOT_CFG, "interval_seconds": "30"},
    {**_BOT_CFG, "interval_seconds": 30.0},
    {**_BOT_CFG, "interval_seconds": True},
    {**_BOT_CFG, "interval_seconds": None},
    {**_BOT_CFG, "interval_seconds": "x"},
]
_GOOD_BOT_CFG = [
    ({**_BOT_CFG, "name": "n", "interval_seconds": 30}, 30),
    (dict(_BOT_CFG), 60),
]


async def _bot_services(db, eventbus, monkeypatch):
    deps, mocks = _build_deps(monkeypatch)
    svc = ApprovalService(
        db=db,
        eventbus=eventbus,
        executors=build_executors(deps),
        validators=build_validators(deps),
    )
    await svc.initialize()
    raw = ApprovalService(
        db=db, eventbus=eventbus, executors=build_executors(deps), validators={}
    )
    return svc, raw, mocks


class TestBotCreateFormat:
    """봇 생성 결재가 받지 않는 설정 키와 정수가 아닌 실행 간격을 막는다."""

    @pytest.mark.parametrize("config", _BAD_BOT_CFG, ids=_ids("bad", _BAD_BOT_CFG))
    async def test_create_rejects_and_saves_nothing(
        self, service_with_executors, config
    ):
        svc, mocks = service_with_executors
        with pytest.raises(ApprovalValidationError) as exc_info:
            await svc.create(
                type="bot_create",
                requester="agent",
                title="봇 생성",
                params={"config": config},
            )
        assert exc_info.value.code == "APPROVAL_VALIDATION_ERROR"
        assert await svc.list_approvals() == []
        mocks["bot_manager"].create_bot.assert_not_awaited()

    @pytest.mark.parametrize("config", _BAD_BOT_CFG, ids=_ids("bad", _BAD_BOT_CFG))
    async def test_reopen_rejects_and_keeps_request(
        self, service_with_executors, config
    ):
        svc, _ = service_with_executors
        good = {"config": dict(_BOT_CFG)}
        req = await svc.create(
            type="bot_create", requester="agent", title="봇 생성", params=good
        )
        await svc.reject(req.id, reject_reason="다시")
        with pytest.raises(ApprovalValidationError) as exc_info:
            await svc.reopen(req.id, requester="agent", params={"config": config})
        assert exc_info.value.code == "APPROVAL_VALIDATION_ERROR"
        stored = await svc.get(req.id)
        assert stored is not None
        assert stored.status == ApprovalStatus.REJECTED
        assert stored.params == good

    @pytest.mark.parametrize("config", _BAD_BOT_CFG, ids=_ids("bad", _BAD_BOT_CFG))
    async def test_pending_request_fails_at_approval(
        self, db, eventbus, monkeypatch, config
    ):
        svc, raw, mocks = await _bot_services(db, eventbus, monkeypatch)
        req = await raw.create(
            type="bot_create",
            requester="agent",
            title="봇 생성",
            params={"config": config},
        )
        done = await svc.approve(req.id)
        assert done.status == ApprovalStatus.EXECUTION_FAILED
        mocks["bot_manager"].create_bot.assert_not_awaited()

    @pytest.mark.parametrize(
        ("config", "interval"), _GOOD_BOT_CFG, ids=_ids("good", _GOOD_BOT_CFG)
    )
    async def test_accepted_config_is_applied_as_requested(
        self, service_with_executors, config, interval
    ):
        svc, mocks = service_with_executors
        req = await svc.create(
            type="bot_create",
            requester="agent",
            title="봇 생성",
            params={"config": config},
        )
        assert req.status == ApprovalStatus.PENDING
        done = await svc.approve(req.id)
        assert done.status == ApprovalStatus.APPROVED
        applied = mocks["bot_manager"].create_bot.await_args.kwargs["config"]
        assert applied.interval_seconds == interval
        assert type(applied.interval_seconds) is int
        assert applied.name == config.get("name", config["bot_id"])
