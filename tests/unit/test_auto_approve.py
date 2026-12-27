"""AutoApproveEvaluator 및 전결 연동 단위 테스트."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from ante.account.models import Account, TradingMode
from ante.approval.auto_approve import (
    EXCLUDED_TYPES,
    AutoApproveConfig,
    AutoApproveEvaluator,
    BudgetAllocation,
)
from ante.approval.models import ApprovalStatus
from ante.approval.service import ApprovalService
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import ApprovalCreatedEvent, ApprovalResolvedEvent

# ── Fixtures ─────────────────────────────────────────


def _account(account_id: str, trading_mode: TradingMode) -> Account:
    return Account(
        account_id=account_id,
        name=account_id,
        exchange="KRX",
        currency="KRW",
        trading_mode=trading_mode,
    )


@pytest.fixture
def accounts() -> dict[str, Account]:
    return {
        "virtual-acc": _account("virtual-acc", TradingMode.VIRTUAL),
        "live-acc": _account("live-acc", TradingMode.LIVE),
    }


@pytest.fixture
def account_resolver(accounts):
    async def resolve(account_id: str) -> Account | None:
        return accounts.get(account_id)

    return resolve


@pytest.fixture
def enabled_config() -> AutoApproveConfig:
    """전결 활성화 설정."""
    return AutoApproveConfig(
        enabled=True,
        bot_stop=True,
        bot_create_virtual=True,
        budget_change_max=5_000_000,
    )


@pytest.fixture
def disabled_config() -> AutoApproveConfig:
    """전결 비활성화 설정."""
    return AutoApproveConfig(enabled=False)


@pytest.fixture
def evaluator(
    enabled_config: AutoApproveConfig, account_resolver
) -> AutoApproveEvaluator:
    return AutoApproveEvaluator(
        config=enabled_config,
        account_resolver=account_resolver,
    )


@pytest.fixture
def disabled_evaluator(disabled_config: AutoApproveConfig) -> AutoApproveEvaluator:
    return AutoApproveEvaluator(config=disabled_config)


@pytest.fixture
async def db(tmp_path):
    """테스트용 SQLite DB."""
    database = Database(str(tmp_path / "test.db"))
    await database.connect()
    # Refs #1897: aiosqlite Connection 누수 차단.
    try:
        yield database
    finally:
        await database.close()


@pytest.fixture
async def eventbus():
    return EventBus()


@pytest.fixture
async def service_with_auto_approve(db, eventbus, enabled_config):
    """전결 활성화된 ApprovalService."""
    executed = []

    async def mock_executor(params: dict) -> None:
        executed.append(params)

    async def resolve_account(account_id: str) -> Account | None:
        accounts = {
            "virtual-acc": _account("virtual-acc", TradingMode.VIRTUAL),
            "live-acc": _account("live-acc", TradingMode.LIVE),
        }
        return accounts.get(account_id)

    evaluator = AutoApproveEvaluator(
        config=enabled_config,
        account_resolver=resolve_account,
    )
    svc = ApprovalService(
        db=db,
        eventbus=eventbus,
        executors={"bot_stop": mock_executor, "bot_create": mock_executor},
        auto_approve_evaluator=evaluator,
    )
    await svc.initialize()
    return svc, executed


@pytest.fixture
async def service_without_auto_approve(db, eventbus):
    """전결 비활성화된 ApprovalService (기본)."""
    svc = ApprovalService(db=db, eventbus=eventbus)
    await svc.initialize()
    return svc


# ── AutoApproveConfig ────────────────────────────────


class TestAutoApproveConfig:
    def test_default_config(self):
        """기본 설정: 비활성화."""
        config = AutoApproveConfig()
        assert config.enabled is False
        assert config.bot_stop is True
        assert config.bot_create_virtual is True
        assert config.budget_change_max == 5_000_000

    def test_from_dict(self):
        """dict에서 설정 생성."""
        data = {
            "enabled": True,
            "rules": {
                "bot_stop": True,
                "bot_create_virtual": False,
                "budget_change_max": 3000000,
            },
        }
        config = AutoApproveConfig.from_dict(data)
        assert config.enabled is True
        assert config.bot_stop is True
        assert config.bot_create_virtual is False
        assert config.budget_change_max == 3_000_000

    def test_from_dict_empty(self):
        """빈 dict에서 기본값 적용."""
        config = AutoApproveConfig.from_dict({})
        assert config.enabled is False
        assert config.bot_stop is True

    def test_from_dict_missing_rules(self):
        """rules 키 없이 enabled만 있는 경우."""
        config = AutoApproveConfig.from_dict({"enabled": True})
        assert config.enabled is True
        assert config.bot_stop is True
        assert config.budget_change_max == 5_000_000


# ── AutoApproveEvaluator ─────────────────────────────


class TestAutoApproveEvaluator:
    async def test_disabled_returns_false(self, disabled_evaluator):
        """비활성화 시 항상 False."""
        assert await disabled_evaluator.should_auto_approve("bot_stop") is False
        assert await disabled_evaluator.should_auto_approve("budget_change") is False

    async def test_bot_stop_auto_approved(self, evaluator):
        """bot_stop은 자동 승인."""
        assert (
            await evaluator.should_auto_approve("bot_stop", {"bot_id": "bot-1"}) is True
        )

    async def test_bot_create_virtual_account_auto_approved(self, evaluator):
        """virtual Account 봇 생성은 자동 승인."""
        assert (
            await evaluator.should_auto_approve(
                "bot_create",
                {"account_id": "virtual-acc", "strategy_name": "test"},
            )
            is True
        )

    async def test_bot_create_live_account_not_auto_approved(self, evaluator):
        """live Account 봇 생성은 자동 승인 안 됨."""
        assert (
            await evaluator.should_auto_approve(
                "bot_create",
                {"account_id": "live-acc", "strategy_name": "test"},
            )
            is False
        )

    async def test_bot_create_no_account_not_auto_approved(self, evaluator):
        """account_id 없는 봇 생성은 자동 승인 안 됨."""
        assert (
            await evaluator.should_auto_approve("bot_create", {"strategy_name": "test"})
            is False
        )

    async def test_bot_create_config_account_id_first(self, evaluator):
        """config.account_id가 flat account_id보다 우선한다."""
        assert (
            await evaluator.should_auto_approve(
                "bot_create",
                {
                    "config": {
                        "account_id": "virtual-acc",
                        "strategy_id": "s1",
                    },
                    "account_id": "live-acc",
                },
            )
            is True
        )

    async def test_bot_create_flat_account_id_fallback(self, evaluator):
        """flat account_id도 resolver 입력으로 사용한다."""
        assert (
            await evaluator.should_auto_approve(
                "bot_create",
                {"account_id": "virtual-acc", "strategy_id": "s1"},
            )
            is True
        )

    async def test_bot_create_missing_account_not_auto_approved(self, evaluator):
        """Account 조회 실패 시 자동 승인하지 않는다."""
        assert (
            await evaluator.should_auto_approve(
                "bot_create",
                {"account_id": "missing-acc", "strategy_id": "s1"},
            )
            is False
        )

    async def test_bot_create_mode_value_is_ignored(self, evaluator):
        """mode 값만으로는 자동 승인하지 않는다."""
        assert (
            await evaluator.should_auto_approve(
                "bot_create",
                {"account_id": "live-acc", "mode": "virtual", "strategy_id": "s1"},
            )
            is False
        )

    async def test_bot_create_without_resolver_not_auto_approved(self, enabled_config):
        """Account resolver가 없으면 bot_create를 자동 승인하지 않는다."""
        evaluator = AutoApproveEvaluator(config=enabled_config)
        assert (
            await evaluator.should_auto_approve(
                "bot_create",
                {"account_id": "virtual-acc", "strategy_id": "s1"},
            )
            is False
        )

    async def test_budget_change_within_limit(self):
        """예산 변경이 한도 이내이면 자동 승인."""
        ev = _budget_evaluator(_allocation_resolver(10000000))
        assert (
            await ev.should_auto_approve(
                "budget_change",
                _budget_params(12000000, current=10000000),
            )
            is True
        )

    async def test_budget_change_at_limit(self):
        """예산 변경이 정확히 한도이면 자동 승인."""
        ev = _budget_evaluator(_allocation_resolver(10000000))
        assert (
            await ev.should_auto_approve(
                "budget_change",
                _budget_params(15000000, current=10000000),
            )
            is True
        )

    async def test_budget_change_over_limit(self, evaluator):
        """예산 변경이 한도 초과이면 자동 승인 안 됨."""
        assert (
            await evaluator.should_auto_approve(
                "budget_change",
                {"bot_id": "bot-1", "amount": 20000000, "current": 10000000},
            )
            is False
        )

    async def test_budget_change_decrease_within_limit(self):
        """예산 감액도 변경액 기준으로 평가."""
        ev = _budget_evaluator(_allocation_resolver(10000000))
        assert (
            await ev.should_auto_approve(
                "budget_change",
                _budget_params(7000000, current=10000000),
            )
            is True
        )

    async def test_strategy_adopt_excluded(self, evaluator):
        """strategy_adopt는 전결 대상에서 제외."""
        assert (
            await evaluator.should_auto_approve(
                "strategy_adopt", {"strategy_name": "test", "report_id": "r1"}
            )
            is False
        )

    async def test_strategy_retire_excluded(self, evaluator):
        """strategy_retire는 전결 대상에서 제외."""
        assert (
            await evaluator.should_auto_approve(
                "strategy_retire", {"strategy_name": "test", "report_id": "r1"}
            )
            is False
        )

    def test_excluded_types_constant(self):
        """제외 유형 상수 확인."""
        assert "strategy_adopt" in EXCLUDED_TYPES
        assert "strategy_retire" in EXCLUDED_TYPES

    async def test_unknown_type_not_auto_approved(self, evaluator):
        """알 수 없는 유형은 자동 승인 안 됨."""
        assert await evaluator.should_auto_approve("unknown_type") is False

    async def test_rule_change_not_auto_approved(self, evaluator):
        """rule_change는 전결 규칙에 없으므로 자동 승인 안 됨."""
        assert (
            await evaluator.should_auto_approve("rule_change", {"bot_id": "bot-1"})
            is False
        )

    async def test_bot_stop_disabled_in_config(self):
        """bot_stop 규칙이 비활성화된 경우."""
        config = AutoApproveConfig(enabled=True, bot_stop=False)
        ev = AutoApproveEvaluator(config=config)
        assert await ev.should_auto_approve("bot_stop", {"bot_id": "bot-1"}) is False

    async def test_budget_change_max_zero_disables(self):
        """budget_change_max가 0이면 예산 변경 전결 비활성화."""
        config = AutoApproveConfig(enabled=True, budget_change_max=0)
        ev = AutoApproveEvaluator(config=config)
        assert (
            await ev.should_auto_approve(
                "budget_change",
                {"bot_id": "bot-1", "amount": 10000000, "current": 10000000},
            )
            is False
        )


# ── ApprovalService 전결 연동 ─────────────────────────


class TestServiceAutoApprove:
    async def test_auto_approve_creates_approved_request(
        self, service_with_auto_approve
    ):
        """전결 조건 충족 시 approved 상태로 생성."""
        svc, _executed = service_with_auto_approve
        req = await svc.create(
            type="bot_stop",
            requester="agent:dev",
            title="봇 중지 요청",
            params={"bot_id": "bot-1"},
        )

        assert req.status == ApprovalStatus.APPROVED
        assert req.resolved_by == "system:auto_approve"
        assert req.resolved_at != ""
        # history: created + approved + executed
        assert len(req.history) == 3
        assert req.history[0]["action"] == "created"
        assert req.history[1]["action"] == "approved"
        assert req.history[1]["actor"] == "system:auto_approve"
        assert req.history[2]["action"] == "executed"

    async def test_auto_approve_executes_handler(self, service_with_auto_approve):
        """전결 시 executor가 실행된다."""
        svc, executed = service_with_auto_approve
        await svc.create(
            type="bot_stop",
            requester="agent:dev",
            title="봇 중지 요청",
            params={"bot_id": "bot-1"},
        )

        assert len(executed) == 1
        assert executed[0]["bot_id"] == "bot-1"

    async def test_bot_create_virtual_account_auto_approved_by_service(
        self, service_with_auto_approve
    ):
        """bot_create는 virtual Account 기준으로 자동 승인된다."""
        svc, executed = service_with_auto_approve
        req = await svc.create(
            type="bot_create",
            requester="agent:dev",
            title="봇 생성 요청",
            params={"account_id": "virtual-acc", "strategy_id": "s1"},
        )

        assert req.status == ApprovalStatus.APPROVED
        assert req.resolved_by == "system:auto_approve"
        assert len(executed) == 1
        assert executed[0]["account_id"] == "virtual-acc"

    async def test_bot_create_live_account_stays_pending_by_service(
        self, service_with_auto_approve
    ):
        """bot_create live Account는 자동 승인되지 않는다."""
        svc, executed = service_with_auto_approve
        req = await svc.create(
            type="bot_create",
            requester="agent:dev",
            title="봇 생성 요청",
            params={"account_id": "live-acc", "strategy_id": "s1"},
        )

        assert req.status == ApprovalStatus.PENDING
        assert req.resolved_by == ""
        assert len(executed) == 0

    async def test_auto_approve_publishes_created_event_with_flag(
        self, service_with_auto_approve, eventbus
    ):
        """전결 시 ApprovalCreatedEvent에 auto_approved=True."""
        svc, _executed = service_with_auto_approve
        received = []

        async def handler(event: object) -> None:
            if isinstance(event, ApprovalCreatedEvent):
                received.append(event)

        eventbus.subscribe(ApprovalCreatedEvent, handler)

        await svc.create(
            type="bot_stop",
            requester="agent:dev",
            title="봇 중지 요청",
            params={"bot_id": "bot-1"},
        )

        assert len(received) == 1
        assert received[0].auto_approved is True

    async def test_auto_approve_publishes_resolved_event(
        self, service_with_auto_approve, eventbus
    ):
        """전결 시 ApprovalResolvedEvent도 발행된다."""
        svc, _executed = service_with_auto_approve
        received = []

        async def handler(event: object) -> None:
            if isinstance(event, ApprovalResolvedEvent):
                received.append(event)

        eventbus.subscribe(ApprovalResolvedEvent, handler)

        await svc.create(
            type="bot_stop",
            requester="agent:dev",
            title="봇 중지 요청",
            params={"bot_id": "bot-1"},
        )

        assert len(received) == 1
        assert received[0].resolution == "approved"
        assert received[0].resolved_by == "system:auto_approve"

    async def test_non_matching_request_stays_pending(self, service_with_auto_approve):
        """전결 조건 미충족 시 pending 상태 유지."""
        svc, executed = service_with_auto_approve
        req = await svc.create(
            type="budget_change",
            requester="agent:dev",
            title="예산 대폭 증액",
            params={
                "account_id": "acc-test",
                "bot_id": "bot-1",
                "amount": 100000000,
                "current": 10000000,
            },
        )

        assert req.status == ApprovalStatus.PENDING
        assert req.resolved_by == ""
        assert len(executed) == 0

    async def test_disabled_auto_approve_stays_pending(
        self, service_without_auto_approve
    ):
        """전결 비활성화 시 항상 pending."""
        svc = service_without_auto_approve
        req = await svc.create(
            type="bot_stop",
            requester="agent:dev",
            title="봇 중지 요청",
            params={"bot_id": "bot-1"},
        )

        assert req.status == ApprovalStatus.PENDING

    async def test_auto_approve_persisted_in_db(self, service_with_auto_approve):
        """전결 결과가 DB에 영속화."""
        svc, _executed = service_with_auto_approve
        req = await svc.create(
            type="bot_stop",
            requester="agent:dev",
            title="봇 중지 요청",
            params={"bot_id": "bot-1"},
        )

        fetched = await svc.get(req.id)
        assert fetched is not None
        assert fetched.status == "approved"
        assert fetched.resolved_by == "system:auto_approve"
        assert len(fetched.history) == 3

    async def test_created_event_auto_approved_false_for_normal(
        self, service_without_auto_approve, eventbus
    ):
        """일반 요청의 ApprovalCreatedEvent에 auto_approved=False."""
        svc = service_without_auto_approve
        received = []

        async def handler(event: object) -> None:
            if isinstance(event, ApprovalCreatedEvent):
                received.append(event)

        eventbus.subscribe(ApprovalCreatedEvent, handler)

        await svc.create(
            type="bot_stop",
            requester="agent:dev",
            title="봇 중지 요청",
        )

        assert len(received) == 1
        assert received[0].auto_approved is False

    async def test_strategy_adopt_never_auto_approved(self, service_with_auto_approve):
        """strategy_adopt는 전결 활성화되어도 자동 승인 안 됨."""
        svc, _executed = service_with_auto_approve
        req = await svc.create(
            type="strategy_adopt",
            requester="agent:dev",
            title="전략 채택 요청",
            params={"strategy_name": "test", "report_id": "r1"},
        )

        assert req.status == ApprovalStatus.PENDING

    async def test_strategy_retire_never_auto_approved(self, service_with_auto_approve):
        """strategy_retire는 전결 활성화되어도 자동 승인 안 됨."""
        svc, _executed = service_with_auto_approve
        req = await svc.create(
            type="strategy_retire",
            requester="agent:dev",
            title="전략 폐기 요청",
            params={"strategy_name": "test", "report_id": "r1"},
        )

        assert req.status == ApprovalStatus.PENDING


# ── 예산 변경 전결: 실제 할당 기준 ─────────────────────

_ACC = "acc-test"
_BOT = "bot-1"
_ALLOCATED = 10_000_000.0
_LIMIT = 5_000_000


def _allocation_resolver(allocated: float | None, calls: list | None = None):
    async def resolve(account_id: str, bot_id: str) -> BudgetAllocation | None:
        if calls is not None:
            calls.append((account_id, bot_id))
        if (account_id, bot_id) != (_ACC, _BOT):
            return None
        return None if allocated is None else BudgetAllocation(allocated, "KRW")

    return resolve


def _budget_params(amount, **extra):
    return {"account_id": _ACC, "bot_id": _BOT, "amount": amount, **extra}


def _budget_evaluator(resolver) -> AutoApproveEvaluator:
    return AutoApproveEvaluator(
        config=AutoApproveConfig(enabled=True, budget_change_max=_LIMIT),
        allocation_resolver=resolver,
    )


_CURRENT_VARIANTS = [
    pytest.param({}, id="current-omitted"),
    pytest.param({"current": 0}, id="current-zero"),
    pytest.param({"current": _ALLOCATED}, id="current-actual"),
    pytest.param({"current": 13_000_000}, id="current-equals-amount"),
    pytest.param({"current": 16_000_000}, id="current-near-amount"),
    pytest.param({"current": 20_000_000}, id="current-equals-other-amount"),
    pytest.param({"current": 90_000_000}, id="current-far"),
]


class TestBudgetChangeEvaluatorActualAllocation:
    @pytest.mark.parametrize("extra", _CURRENT_VARIANTS)
    async def test_within_limit_of_actual_allocation_is_auto_approved(self, extra):
        """실제 할당과의 변경분이 한도 이내면 요청의 다른 값과 무관하게 전결."""
        ev = _budget_evaluator(_allocation_resolver(_ALLOCATED))
        params = _budget_params(13_000_000, **extra)
        assert await ev.should_auto_approve("budget_change", params) is True

    @pytest.mark.parametrize("extra", _CURRENT_VARIANTS)
    async def test_over_limit_of_actual_allocation_is_not_auto_approved(self, extra):
        """실제 할당과의 변경분이 한도를 넘으면 요청의 다른 값과 무관하게 전결 안 함."""
        ev = _budget_evaluator(_allocation_resolver(_ALLOCATED))
        params = _budget_params(20_000_000, **extra)
        assert await ev.should_auto_approve("budget_change", params) is False

    async def test_decrease_is_judged_against_actual_allocation(self):
        """감액도 실제 할당과의 변경분으로 판정."""
        ev = _budget_evaluator(_allocation_resolver(_ALLOCATED))
        params = _budget_params(4_000_000, current=6_000_000)
        assert await ev.should_auto_approve("budget_change", params) is False
        params = _budget_params(6_000_000, current=0)
        assert await ev.should_auto_approve("budget_change", params) is True

    async def test_without_allocation_resolver_not_auto_approved(self):
        """할당을 읽는 함수가 없으면 전결 안 함."""
        ev = _budget_evaluator(None)
        params = _budget_params(_ALLOCATED, current=_ALLOCATED)
        assert await ev.should_auto_approve("budget_change", params) is False

    async def test_unreadable_allocation_not_auto_approved(self):
        """할당을 읽을 수 없으면 전결 안 함."""
        ev = _budget_evaluator(_allocation_resolver(None))
        params = _budget_params(_ALLOCATED, current=_ALLOCATED)
        assert await ev.should_auto_approve("budget_change", params) is False

    async def test_allocation_read_error_not_auto_approved(self):
        """할당 읽기가 예외로 끝나면 예외 없이 전결 안 함."""

        async def broken(account_id: str, bot_id: str) -> float | None:
            raise RuntimeError("read failed")

        ev = _budget_evaluator(broken)
        params = _budget_params(_ALLOCATED, current=_ALLOCATED)
        assert await ev.should_auto_approve("budget_change", params) is False

    @pytest.mark.parametrize(
        "ids",
        [
            pytest.param({"bot_id": 1}, id="bot-int"),
            pytest.param({"bot_id": None}, id="bot-none"),
            pytest.param({"bot_id": [_BOT]}, id="bot-list"),
            pytest.param({"account_id": 1}, id="account-int"),
        ],
    )
    async def test_non_string_ids_not_auto_approved(self, ids):
        """봇·계좌 ID 가 문자열이 아니면 할당을 읽지 않고 전결 안 함."""
        calls: list = []
        ev = _budget_evaluator(_allocation_resolver(_ALLOCATED, calls))
        params = {**_budget_params(_ALLOCATED, current=_ALLOCATED), **ids}
        assert await ev.should_auto_approve("budget_change", params) is False
        assert calls == []

    @pytest.mark.parametrize(
        "amount",
        [
            pytest.param(float("nan"), id="nan"),
            pytest.param(float("inf"), id="inf"),
            pytest.param(float("-inf"), id="neg-inf"),
            pytest.param(-1, id="negative"),
            pytest.param(True, id="bool"),
            pytest.param("10000000", id="str"),
            pytest.param(None, id="none"),
            pytest.param(10**400, id="huge-int"),
            pytest.param(-(10**400), id="huge-neg-int"),
            pytest.param({"v": 1}, id="dict"),
        ],
    )
    async def test_malformed_amount_not_auto_approved(self, amount):
        """금액이 0 이상의 유한한 숫자가 아니면 예외 없이 전결 안 함."""
        ev = AutoApproveEvaluator(
            config=AutoApproveConfig(enabled=True, budget_change_max=10**9),
            allocation_resolver=_allocation_resolver(0.0),
        )
        params = _budget_params(amount, current=amount)
        assert await ev.should_auto_approve("budget_change", params) is False

    async def test_missing_amount_not_auto_approved(self):
        """금액이 없으면 전결 안 함."""
        ev = _budget_evaluator(_allocation_resolver(_ALLOCATED))
        params = {"account_id": _ACC, "bot_id": _BOT, "current": _ALLOCATED}
        assert await ev.should_auto_approve("budget_change", params) is False

    async def test_disabled_config_does_not_read_allocation(self):
        """전결을 끈 설정에서는 할당을 읽지 않고 전결 안 함."""
        calls: list = []
        ev = AutoApproveEvaluator(
            config=AutoApproveConfig(enabled=False),
            allocation_resolver=_allocation_resolver(_ALLOCATED, calls),
        )
        params = _budget_params(_ALLOCATED, current=_ALLOCATED)
        assert await ev.should_auto_approve("budget_change", params) is False
        assert calls == []


# ── 예산 변경 전결: 실제 결재 서비스·실제 Treasury ─────


class _Bots:
    """예산 변경의 확인이 보는 봇 관리자의 가짜: 이름의 봇은 모두 그 계좌의 쉬는 봇."""

    def __init__(self, *bot_ids: str) -> None:
        self._bots = {
            bot_id: SimpleNamespace(
                bot_id=bot_id, status="stopped", config=SimpleNamespace(account_id=_ACC)
            )
            for bot_id in bot_ids
        }

    def get_bot(self, bot_id: str) -> SimpleNamespace | None:
        return self._bots.get(bot_id)

    def is_bot_deleting(self, bot_id: str) -> bool:
        return False


class _FundedApproval:
    def __init__(self, s, treasury, created, notified) -> None:
        self.s = s
        self.treasury = treasury
        self.created = created
        self.notified = notified


async def _funded_approval(db, eventbus, *, auto_approve: dict) -> _FundedApproval:
    from ante.eventbus.events import NotificationEvent
    from ante.main import Services, _init_approval
    from ante.treasury.manager import TreasuryManager

    manager = TreasuryManager(db=db, eventbus=eventbus)
    treasury = await manager.create_treasury(_account(_ACC, TradingMode.VIRTUAL))
    await treasury.set_account_balance(100_000_000)
    await treasury.allocate(_BOT, _ALLOCATED)

    created: list = []
    notified: list = []

    async def on_created(event) -> None:
        created.append(event)

    async def on_notified(event) -> None:
        notified.append(event)

    eventbus.subscribe(ApprovalCreatedEvent, on_created)
    eventbus.subscribe(NotificationEvent, on_notified)

    s = Services(
        config={"approval.auto_approve": auto_approve},
        db=db,
        eventbus=eventbus,
        treasury_manager=manager,
        bot_manager=_Bots(_BOT, "bot-new", "bot-other"),
    )
    await _init_approval(s)
    return _FundedApproval(s, treasury, created, notified)


async def _stop_expire(env: _FundedApproval) -> None:
    task = env.s.approval_expire_task
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


_ENABLED = {"enabled": True, "rules": {"budget_change_max": _LIMIT}}


@pytest.fixture
async def funded_enabled(db, eventbus):
    env = await _funded_approval(db, eventbus, auto_approve=_ENABLED)
    try:
        yield env
    finally:
        await _stop_expire(env)


@pytest.fixture
async def funded_disabled(db, eventbus):
    env = await _funded_approval(db, eventbus, auto_approve={})
    try:
        yield env
    finally:
        await _stop_expire(env)


def _allocated(treasury, bot_id: str = _BOT) -> float:
    budget = treasury.get_budget(bot_id)
    return budget.allocated if budget else 0.0


class TestBudgetChangeServiceActualAllocation:
    @pytest.mark.parametrize("extra", _CURRENT_VARIANTS)
    async def test_within_limit_auto_approved_and_applied(self, funded_enabled, extra):
        """실제 할당과의 변경분이 한도 이내면 전결되어 적용된다."""
        env = funded_enabled
        req = await env.s.approval_service.create(
            type="budget_change",
            requester="agent:dev",
            title="예산 변경",
            params=_budget_params(13_000_000, **extra),
        )
        assert req.status == ApprovalStatus.APPROVED
        assert req.resolved_by == "system:auto_approve"
        assert [h["action"] for h in req.history] == ["created", "approved", "executed"]
        assert _allocated(env.treasury) == 13_000_000
        assert [e.auto_approved for e in env.created] == [True]

    @pytest.mark.parametrize("extra", _CURRENT_VARIANTS)
    async def test_over_limit_stays_pending_and_unapplied(self, funded_enabled, extra):
        """실제 할당과의 변경분이 한도를 넘으면 대기로 남고 적용되지 않는다."""
        env = funded_enabled
        req = await env.s.approval_service.create(
            type="budget_change",
            requester="agent:dev",
            title="예산 변경",
            params=_budget_params(20_000_000, **extra),
        )
        assert req.status == ApprovalStatus.PENDING
        assert req.resolved_by == ""
        assert [h["action"] for h in req.history] == ["created"]
        assert _allocated(env.treasury) == _ALLOCATED
        assert [e.auto_approved for e in env.created] == [False]

    async def test_bot_without_allocation_record_counts_as_zero(self, funded_enabled):
        """할당 기록이 없는 봇은 할당 0 으로 판정한다."""
        env = funded_enabled
        within = await env.s.approval_service.create(
            type="budget_change",
            requester="agent:dev",
            title="예산 변경",
            params={
                "account_id": _ACC,
                "bot_id": "bot-new",
                "amount": 4_000_000,
                "current": 30_000_000,
            },
        )
        assert within.status == ApprovalStatus.APPROVED
        assert _allocated(env.treasury, "bot-new") == 4_000_000

        over = await env.s.approval_service.create(
            type="budget_change",
            requester="agent:dev",
            title="예산 변경",
            params={
                "account_id": _ACC,
                "bot_id": "bot-other",
                "amount": 6_000_000,
                "current": 5_000_000,
            },
        )
        assert over.status == ApprovalStatus.PENDING
        assert _allocated(env.treasury, "bot-other") == 0.0

    async def test_non_string_bot_id_not_auto_approved_by_wired_evaluator(
        self, funded_enabled
    ):
        """봇 ID 가 문자열이 아니면 기동이 주입한 평가기가 예외 없이 전결 안 함."""
        env = funded_enabled
        ev = env.s.approval_service._auto_approve
        params = {"account_id": _ACC, "bot_id": 1, "amount": 1_000, "current": 0}
        assert await ev.should_auto_approve("budget_change", params) is False
        assert _allocated(env.treasury) == _ALLOCATED

    @pytest.mark.parametrize(
        "amount",
        [
            pytest.param(-1, id="negative"),
            pytest.param(True, id="bool"),
            pytest.param("1000", id="str"),
            pytest.param(float("nan"), id="nan"),
        ],
    )
    async def test_malformed_amount_not_auto_approved_by_wired_evaluator(
        self, funded_enabled, amount
    ):
        """금액이 받는 형식 밖이면 기동이 주입한 평가기가 예외 없이 전결 안 함."""
        env = funded_enabled
        ev = env.s.approval_service._auto_approve
        params = _budget_params(amount, current=0)
        assert await ev.should_auto_approve("budget_change", params) is False
        unallocated_bot = {**params, "bot_id": "bot-new"}
        assert await ev.should_auto_approve("budget_change", unallocated_bot) is False
        assert _allocated(env.treasury) == _ALLOCATED

    async def test_wired_evaluator_without_treasury_not_auto_approved(
        self, funded_enabled
    ):
        """기동이 주입한 할당 읽기: 그 계좌의 Treasury 가 없으면 전결 안 함."""
        ev = funded_enabled.s.approval_service._auto_approve
        params = {"account_id": "acc-none", "bot_id": _BOT, "amount": 1_000}
        assert await ev.should_auto_approve("budget_change", params) is False

    async def test_wired_evaluator_without_treasury_manager_not_auto_approved(
        self, funded_enabled
    ):
        """기동이 주입한 할당 읽기: 자금 관리자가 없으면 전결 안 함."""
        funded_enabled.s.treasury_manager = None
        ev = funded_enabled.s.approval_service._auto_approve
        params = _budget_params(_ALLOCATED + 1_000, current=_ALLOCATED)
        assert await ev.should_auto_approve("budget_change", params) is False

    async def test_wired_evaluator_read_error_not_auto_approved(self, funded_enabled):
        """기동이 주입한 할당 읽기가 예외로 끝나면 예외 없이 전결 안 함."""

        class _Broken:
            def get(self, account_id: str):
                raise RuntimeError("read failed")

        funded_enabled.s.treasury_manager = _Broken()
        ev = funded_enabled.s.approval_service._auto_approve
        params = _budget_params(_ALLOCATED + 1_000, current=_ALLOCATED)
        assert await ev.should_auto_approve("budget_change", params) is False

    async def test_wired_evaluator_reads_actual_allocation(self, funded_enabled):
        """기동이 주입한 할당 읽기는 그 계좌의 그 봇의 할당을 돌려준다."""
        ev = funded_enabled.s.approval_service._auto_approve
        assert await ev.allocation_resolver(_ACC, _BOT) == (_ALLOCATED, "KRW")
        assert await ev.allocation_resolver(_ACC, "bot-new") == (0.0, "KRW")
        assert await ev.allocation_resolver("acc-none", _BOT) is None


class TestBudgetChangeDisabledUnchanged:
    @pytest.mark.parametrize(
        "params",
        [
            pytest.param(_budget_params(13_000_000, current=10_000_000), id="small"),
            pytest.param(_budget_params(20_000_000, current=16_000_000), id="over"),
        ],
    )
    async def test_disabled_config_keeps_pending_output(self, funded_disabled, params):
        """전결을 끈 설정에서는 결재의 상태·이력·이벤트·알림이 그대로다."""
        env = funded_disabled
        req = await env.s.approval_service.create(
            type="budget_change",
            requester="agent:dev",
            title="예산 변경",
            params=params,
        )
        assert req.status == ApprovalStatus.PENDING
        assert req.resolved_by == ""
        assert not req.resolved_at
        assert [(h["action"], h["actor"]) for h in req.history] == [
            ("created", "agent:dev")
        ]
        assert req.reviews == []
        assert [e.auto_approved for e in env.created] == [False]
        assert len(env.notified) == 1
        note = env.notified[0]
        assert note.title == "결재 요청"
        assert note.message == (
            f"유형: `budget_change`\n제목: 예산 변경\n"
            f"요청자: `agent:dev`\nID: `{req.id}`"
        )
        assert note.buttons == [
            [
                {"text": "승인", "callback_data": f"approve:{req.id}"},
                {"text": "거절", "callback_data": f"reject:{req.id}"},
            ]
        ]
        assert _allocated(env.treasury) == _ALLOCATED

    @pytest.mark.parametrize(
        "params",
        [
            pytest.param(_budget_params(-1, current=0), id="malformed"),
            pytest.param(
                {"account_id": _ACC, "bot_id": 1, "amount": 1_000}, id="bot-int"
            ),
        ],
    )
    async def test_disabled_wired_evaluator_does_not_auto_approve(
        self, funded_disabled, params
    ):
        """전결을 끈 설정의 평가기는 받는 형식 밖의 요청을 예외 없이 전결 안 함."""
        env = funded_disabled
        ev = env.s.approval_service._auto_approve
        assert await ev.should_auto_approve("budget_change", params) is False
        assert _allocated(env.treasury) == _ALLOCATED
