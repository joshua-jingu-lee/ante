"""#2141: bot_delete approval 검증의 account_id 스코핑 회귀 테스트.

``_validate_bot_delete`` 는 봇 row 에서 계좌를 알고 있으므로 보유 포지션 카운트를
``PositionHistory.get_positions_sync(bot_id, account_id=bot.config.account_id)`` 로
봇 계좌에 스코프해야 한다. account_id 없이 호출하면 같은 bot_id 의 타 계좌
stale/legacy 포지션까지 세어 삭제 결재가 잘못 거부될 수 있다 (#2138/2140/2139/
2136/2137 account_id 스코핑 family 와 동형).

main.py 내부 클로저(``_validate_bot_delete``)를 직접 import 할 수 없으므로,
실제 ``_init_approval(s)`` 를 실행해 등록된 validator 를 ApprovalService 에서
꺼내 호출한다. 이렇게 하면 재현 대역이 아니라 실제 코드 경로(클로저가 실제로
account_id 를 전달하는지)를 검증한다.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.bot.config import BotConfig, BotStatus
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.main import Services, _init_approval

_ACCOUNT_A = "acc-a"
_ACCOUNT_B = "acc-b"
_BOT_ID = "bot-shared"


@pytest.fixture
async def db(tmp_path):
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


class _FakePositionHistory:
    """get_positions_sync 의 account_id 스코핑을 재현하는 대역.

    실제 ``PositionHistory.get_positions_sync`` 와 동일하게 account_id 가
    주어지면 해당 계좌 포지션만, None 이면 같은 bot_id 의 모든 계좌 포지션을
    반환한다. validator 가 어떤 account_id 로 호출했는지 캡처한다.
    """

    def __init__(self, by_account: dict[str, list]):
        self._by_account = by_account
        self.calls: list[dict] = []

    def get_positions_sync(self, bot_id: str, *, account_id: str | None = None):
        self.calls.append({"bot_id": bot_id, "account_id": account_id})
        if account_id is not None:
            return list(self._by_account.get(account_id, []))
        positions: list = []
        for acct_positions in self._by_account.values():
            positions.extend(acct_positions)
        return positions


def _make_services(
    db: Database,
    eventbus: EventBus,
    *,
    bot_account_id: str,
    bot_status: BotStatus,
    positions_by_account: dict[str, list],
) -> tuple[Services, _FakePositionHistory]:
    """_init_approval 실행에 필요한 최소 mock 으로 채운 Services 를 구성한다."""
    bot = SimpleNamespace(
        bot_id=_BOT_ID,
        status=bot_status,
        config=BotConfig(
            bot_id=_BOT_ID,
            strategy_id="strat-1",
            name=_BOT_ID,
            account_id=bot_account_id,
        ),
    )

    bot_manager = MagicMock()
    bot_manager.get_bot = MagicMock(
        side_effect=lambda bid: bot if bid == _BOT_ID else None
    )

    position_history = _FakePositionHistory(positions_by_account)

    config = MagicMock()
    config.get = MagicMock(return_value={})

    s = Services()
    s.db = db
    s.eventbus = eventbus
    s.config = config
    s.bot_manager = bot_manager
    s.position_history = position_history
    s.account_service = None
    return s, position_history


async def _run_bot_delete_validator(s: Services):
    """_init_approval 을 실제 실행하고 등록된 bot_delete validator 를 호출한다."""
    await _init_approval(s)
    try:
        validator = s.approval_service._validators["bot_delete"]
        return validator({"bot_id": _BOT_ID})
    finally:
        # 만료 스케줄러 task 정리 (DB connection 은 fixture 가 닫는다).
        if s.approval_expire_task is not None:
            s.approval_expire_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await s.approval_expire_task


def _fake_position(symbol: str):
    return SimpleNamespace(
        symbol=symbol,
        quantity=1.0,
        avg_entry_price=100.0,
    )


class TestBotDeleteAccountScope:
    """bot_delete 검증이 봇 계좌로 스코프되는지 회귀 검증."""

    async def test_other_account_positions_do_not_block_delete(self, db, eventbus):
        """봇 계좌(acc-a)엔 포지션이 없고 타 계좌(acc-b)에만 포지션이 있으면
        삭제 검증은 pass 해야 한다 (타 계좌 포지션 때문에 거부하지 않음)."""
        s, position_history = _make_services(
            db,
            eventbus,
            bot_account_id=_ACCOUNT_A,
            bot_status=BotStatus.STOPPED,
            positions_by_account={_ACCOUNT_B: [_fake_position("BBB")]},
        )

        results = await _run_bot_delete_validator(s)

        assert len(results) == 1
        assert results[0].grade == "pass"
        # validator 가 봇 계좌(acc-a)로 스코프해서 조회했는지 확인.
        assert position_history.calls == [{"bot_id": _BOT_ID, "account_id": _ACCOUNT_A}]

    async def test_bot_account_positions_block_delete(self, db, eventbus):
        """봇 계좌(acc-a)에 포지션이 있으면 삭제 검증은 fail 해야 한다."""
        s, position_history = _make_services(
            db,
            eventbus,
            bot_account_id=_ACCOUNT_A,
            bot_status=BotStatus.STOPPED,
            positions_by_account={
                _ACCOUNT_A: [_fake_position("AAA")],
                _ACCOUNT_B: [_fake_position("BBB")],
            },
        )

        results = await _run_bot_delete_validator(s)

        fail_results = [r for r in results if r.grade == "fail"]
        assert len(fail_results) == 1
        # 봇 계좌 포지션 1건만 카운트되어야 한다 (타 계좌 BBB 미포함).
        assert "보유 포지션 1건 존재" in fail_results[0].detail
        assert fail_results[0].reviewer == "system:trade"
        assert position_history.calls == [{"bot_id": _BOT_ID, "account_id": _ACCOUNT_A}]

    async def test_validator_passes_bot_account_id_to_get_positions_sync(
        self, db, eventbus
    ):
        """validator 는 get_positions_sync 를 account_id=봇 계좌로 호출한다.

        (인자 캡처 검증)
        """
        s, position_history = _make_services(
            db,
            eventbus,
            bot_account_id=_ACCOUNT_A,
            bot_status=BotStatus.STOPPED,
            positions_by_account={},
        )

        await _run_bot_delete_validator(s)

        assert position_history.calls == [{"bot_id": _BOT_ID, "account_id": _ACCOUNT_A}]


_INVALID_ACCOUNT_PARAMS = [
    pytest.param({}, id="missing"),
    pytest.param({"account_id": None}, id="none"),
    pytest.param({"account_id": ""}, id="empty"),
    pytest.param({"account_id": "default"}, id="reserved-default"),
    pytest.param({"account_id": "bad_id!"}, id="pattern"),
]


async def _approval_services_with_accounts(  # noqa: ANN202
    db,  # noqa: ANN001
    eventbus,  # noqa: ANN001
    bot_account_id: str = _ACCOUNT_A,
):
    s, _ = _make_services(
        db,
        eventbus,
        bot_account_id=bot_account_id,
        bot_status=BotStatus.STOPPED,
        positions_by_account={},
    )
    treasury = SimpleNamespace(
        update_budget=AsyncMock(),
        unallocated=1_000_000.0,
        account_balance=1_000_000.0,
    )
    s.treasury_manager = MagicMock()
    s.treasury_manager.get = MagicMock(return_value=treasury)
    engine = MagicMock()
    s.rule_engine_manager = MagicMock()
    s.rule_engine_manager.get = MagicMock(return_value=engine)
    s.rule_engine_manager.store_strategy_rules = AsyncMock()
    await _init_approval(s)
    return s, treasury, engine


async def _stop_expire_task(s: Services) -> None:
    if s.approval_expire_task is not None:
        s.approval_expire_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await s.approval_expire_task


class TestApprovalAccountIdRevalidation:
    """결재 executor·validator 는 account_id 를 다른 값으로 메우지 않고 재검증한다."""

    @pytest.mark.parametrize("account_params", _INVALID_ACCOUNT_PARAMS)
    @pytest.mark.parametrize("approval_type", ["budget_change", "rule_change"])
    async def test_executor_rejects_invalid_account_id_before_touching_services(
        self, db, eventbus, approval_type, account_params
    ):
        from ante.account.errors import InvalidAccountIdError

        s, treasury, engine = await _approval_services_with_accounts(db, eventbus)
        try:
            executor = s.approval_service._executors[approval_type]
            params = {"bot_id": _BOT_ID, "amount": 10.0, "rules": [], **account_params}
            with pytest.raises(InvalidAccountIdError) as ei:
                await executor(params)
            assert f"approval.{approval_type}.exec" in str(ei.value)
            s.treasury_manager.get.assert_not_called()
            s.rule_engine_manager.get.assert_not_called()
            treasury.update_budget.assert_not_awaited()
            s.rule_engine_manager.store_strategy_rules.assert_not_awaited()
        finally:
            await _stop_expire_task(s)

    async def test_executors_use_the_given_account_id(self, db, eventbus):
        s, treasury, engine = await _approval_services_with_accounts(
            db, eventbus, bot_account_id=_ACCOUNT_B
        )
        try:
            await s.approval_service._executors["budget_change"](
                {"bot_id": _BOT_ID, "amount": 10.0, "account_id": _ACCOUNT_B}
            )
            await s.approval_service._executors["rule_change"](
                {"bot_id": _BOT_ID, "rules": [], "account_id": _ACCOUNT_B}
            )
            s.treasury_manager.get.assert_called_once_with(_ACCOUNT_B)
            treasury.update_budget.assert_awaited_once_with(_BOT_ID, 10.0)
            s.rule_engine_manager.store_strategy_rules.assert_awaited_once_with(
                dynamic_config=s.dynamic_config,
                account_id=_ACCOUNT_B,
                strategy_id="strat-1",
                rules=[],
                changed_by="approval:rule_change",
            )
        finally:
            await _stop_expire_task(s)

    async def test_approving_stored_request_without_account_id_fails_execution(
        self, db, eventbus
    ):
        """생성 검증을 거치지 않고 저장된 결재도 승인 시점에 account_id 로 막힌다."""
        import json

        from ante.approval.models import ApprovalStatus

        s, treasury, _ = await _approval_services_with_accounts(db, eventbus)
        try:
            await db.execute(
                """INSERT INTO approvals
                   (id, type, status, requester, title, body, params,
                    reviews, history, reference_id, expires_at, created_at,
                    resolved_at, resolved_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "legacy-1",
                    "budget_change",
                    ApprovalStatus.PENDING,
                    "agent-1",
                    "legacy budget",
                    "",
                    json.dumps({"bot_id": _BOT_ID, "amount": 10.0}),
                    "[]",
                    "[]",
                    "",
                    "",
                    "2026-01-01T00:00:00+00:00",
                    None,
                    None,
                ),
            )

            result = await s.approval_service.approve("legacy-1", resolved_by="owner")

            assert result.status == ApprovalStatus.EXECUTION_FAILED
            assert result.history[-1]["action"] == "execution_failed"
            s.treasury_manager.get.assert_not_called()
            treasury.update_budget.assert_not_awaited()
        finally:
            await _stop_expire_task(s)

    @pytest.mark.parametrize("account_params", _INVALID_ACCOUNT_PARAMS)
    async def test_budget_validator_returns_fail_instead_of_raising(
        self, db, eventbus, account_params
    ):
        s, _, _ = await _approval_services_with_accounts(db, eventbus)
        try:
            validator = s.approval_service._validators["budget_change"]
            results = validator({"bot_id": _BOT_ID, "amount": 10.0, **account_params})
            assert len(results) == 1
            assert results[0].grade == "fail"
            assert results[0].reviewer == "system:treasury"
            assert "approval.budget_change.validate" in results[0].detail
            s.treasury_manager.get.assert_not_called()
        finally:
            await _stop_expire_task(s)
