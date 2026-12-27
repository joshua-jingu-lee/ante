"""CLI 명령어 account_id 연동 테스트 (#573)."""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from ante.account.models import Account, AccountStatus, TradingMode
from ante.cli.main import cli
from ante.member.models import Member, MemberRole, MemberType
from tests.unit.cli.conftest import (
    mock_bot_services_factory,
    mock_treasury_factory,
)

_MOCK_MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=[],
)

_MOCK_ACCOUNT_1 = Account(
    account_id="domestic",
    name="국내 주식",
    exchange="KRX",
    currency="KRW",
    timezone="Asia/Seoul",
    trading_mode=TradingMode.VIRTUAL,
    broker_type="test",
    buy_commission_rate=Decimal("0.00015"),
    sell_commission_rate=Decimal("0.00195"),
    status=AccountStatus.ACTIVE,
)

_MOCK_ACCOUNT_2 = Account(
    account_id="overseas",
    name="해외 주식",
    exchange="NYSE",
    currency="USD",
    timezone="America/New_York",
    trading_mode=TradingMode.VIRTUAL,
    broker_type="test",
    buy_commission_rate=Decimal("0"),
    sell_commission_rate=Decimal("0"),
    status=AccountStatus.ACTIVE,
)


@pytest.fixture
def runner():
    r = CliRunner()
    original_invoke = r.invoke

    def _invoke_with_auth(cli_cmd, args=None, **kwargs):
        with patch("ante.cli.main.authenticate_member") as mock_auth:

            def _set_member(ctx):
                ctx.obj = ctx.obj or {}
                ctx.obj["member"] = _MOCK_MASTER

            mock_auth.side_effect = _set_member
            return original_invoke(cli_cmd, args, **kwargs)

    r.invoke = _invoke_with_auth
    return r


def _make_mock_db(rows=None):
    """모의 Database 객체 생성."""
    db = AsyncMock()
    db.connect = AsyncMock()
    db.close = AsyncMock()
    db.execute = AsyncMock()
    db.execute_script = AsyncMock()
    if rows is not None:
        db.fetch_all = AsyncMock(return_value=rows)
        db.fetch_one = AsyncMock(return_value=rows[0] if rows else None)
    else:
        db.fetch_all = AsyncMock(return_value=[])
        db.fetch_one = AsyncMock(return_value=None)
    return db


def _make_mock_account_service(accounts=None):
    """모의 AccountService 객체 생성."""
    svc = AsyncMock()
    svc.initialize = AsyncMock()
    svc.list = AsyncMock(return_value=accounts or [])
    svc.get = AsyncMock()
    # Refs #1213: list[dict] 반환 타입.
    svc.suspend_all = AsyncMock(
        return_value=[
            {
                "account_id": "domestic",
                "previous_status": "active",
                "status": "suspended",
                "changed": True,
            },
            {
                "account_id": "overseas",
                "previous_status": "active",
                "status": "suspended",
                "changed": True,
            },
        ]
    )
    svc.activate_all = AsyncMock(
        return_value=[
            {
                "account_id": "domestic",
                "previous_status": "suspended",
                "status": "active",
                "changed": True,
            },
            {
                "account_id": "overseas",
                "previous_status": "suspended",
                "status": "active",
                "changed": True,
            },
        ]
    )
    return svc


# ── bot list --account ──────────────────────────────────


class TestBotListAccountFilter:
    def test_bot_list_with_account_filter(self, runner):
        """--account 옵션으로 특정 계좌의 봇만 필터링."""
        bot_rows = [
            {
                "bot_id": "bot-1",
                "name": "테스트봇",
                "strategy_id": "s1",
                "account_id": "domestic",
                "status": "idle",
                "created_at": "2026-01-01",
            },
        ]
        mock_db = _make_mock_db(bot_rows)
        mock_account_svc = _make_mock_account_service()

        with patch(
            "ante.cli.commands.bot._create_services",
            new=mock_bot_services_factory(
                mock_db, MagicMock(), MagicMock(), mock_account_svc
            ),
        ):
            result = runner.invoke(cli, ["bot", "list", "--account", "domestic"])

        assert result.exit_code == 0
        # fetch_all 호출 시 account_id 파라미터가 전달됨
        call_args = mock_db.fetch_all.call_args
        assert "domestic" in call_args[0][1]

    def test_bot_list_without_account_filter(self, runner):
        """--account 미지정 시 전체 봇 목록."""
        mock_db = _make_mock_db([])
        mock_account_svc = _make_mock_account_service()

        with patch(
            "ante.cli.commands.bot._create_services",
            new=mock_bot_services_factory(
                mock_db, MagicMock(), MagicMock(), mock_account_svc
            ),
        ):
            result = runner.invoke(cli, ["bot", "list"])

        assert result.exit_code == 0
        call_args = mock_db.fetch_all.call_args
        # 파라미터 없이 호출
        assert len(call_args[0]) == 1  # SQL만 전달

    def test_bot_list_with_account_json(self, runner):
        """JSON 모드에서 --account 필터."""
        bot_rows = [
            {
                "bot_id": "bot-1",
                "name": "테스트봇",
                "strategy_id": "s1",
                "account_id": "domestic",
                "status": "idle",
                "created_at": "2026-01-01",
            },
        ]
        mock_db = _make_mock_db(bot_rows)
        mock_account_svc = _make_mock_account_service()

        with patch(
            "ante.cli.commands.bot._create_services",
            new=mock_bot_services_factory(
                mock_db, MagicMock(), MagicMock(), mock_account_svc
            ),
        ):
            result = runner.invoke(
                cli, ["--format", "json", "bot", "list", "--account", "domestic"]
            )

        assert result.exit_code == 0
        data = json.loads(result.output)["data"]
        assert "bots" in data
        assert data["bots"][0]["account_id"] == "domestic"


# ── bot create --account (비대화형) ─────────────────────


class TestBotCreateAccountOption:
    def test_bot_create_with_account_option(self, runner):
        """--account 옵션으로 계좌 지정."""
        mock_client = AsyncMock()
        mock_client.send.return_value = {
            "id": "req-1",
            "status": "ok",
            "result": {"bot_id": "bot-abc123"},
        }

        with (
            patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value="/tmp/test.sock",
            ),
            patch("ante.cli.commands.ipc_helpers.IPCClient", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                [
                    "bot",
                    "create",
                    "--name",
                    "테스트봇",
                    "--strategy",
                    "s1",
                    "--account",
                    "domestic",
                ],
            )

        assert result.exit_code == 0
        assert "봇 생성 완료" in result.output
        # IPC로 전달된 account_id 확인
        sent_args = mock_client.send.call_args[0][1]
        assert sent_args["account_id"] == "domestic"

    def test_bot_create_interactive_single_account(self, runner):
        """계좌 미지정 + 활성 계좌 1개 → 자동 선택 (비대화형)."""
        mock_account_svc = _make_mock_account_service([_MOCK_ACCOUNT_1])
        mock_client = AsyncMock()
        mock_client.send.return_value = {
            "id": "req-1",
            "status": "ok",
            "result": {"bot_id": "bot-abc123"},
        }

        with (
            patch(
                "ante.cli.commands.bot._create_services",
                new=mock_bot_services_factory(
                    _make_mock_db(), MagicMock(), MagicMock(), mock_account_svc
                ),
            ),
            patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value="/tmp/test.sock",
            ),
            patch("ante.cli.commands.ipc_helpers.IPCClient", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                ["bot", "create", "--name", "테스트봇", "--strategy", "s1"],
            )

        assert result.exit_code == 0
        # 단일 active 계좌가 자동 선택되어 IPC payload의 account_id로 전달된다.
        sent_args = mock_client.send.call_args[0][1]
        assert sent_args["account_id"] == _MOCK_ACCOUNT_1.account_id

    def test_bot_create_multiple_accounts_requires_explicit_account(self, runner):
        """계좌 미지정 + 활성 계좌 여러 개 → BOT_MISSING_REQUIRED_ACCOUNT 에러.

        prompt 없이 즉시 실패해야 한다 (비대화형 입력 계약).
        """
        mock_account_svc = _make_mock_account_service(
            [_MOCK_ACCOUNT_1, _MOCK_ACCOUNT_2]
        )

        with patch(
            "ante.cli.commands.bot._create_services",
            new=mock_bot_services_factory(
                _make_mock_db(), MagicMock(), MagicMock(), mock_account_svc
            ),
        ):
            result = runner.invoke(
                cli,
                [
                    "--format",
                    "json",
                    "bot",
                    "create",
                    "--name",
                    "테스트봇",
                    "--strategy",
                    "s1",
                ],
            )

        assert result.exit_code == 1
        data = json.loads(result.output)
        assert data["code"] == "BOT_MISSING_REQUIRED_ACCOUNT"
        assert "--account" in data["message"]

    def test_bot_create_no_accounts_returns_missing_required_account(self, runner):
        """계좌 미지정 + 활성 계좌 0개 → BOT_MISSING_REQUIRED_ACCOUNT 에러."""
        mock_account_svc = _make_mock_account_service([])

        with patch(
            "ante.cli.commands.bot._create_services",
            new=mock_bot_services_factory(
                _make_mock_db(), MagicMock(), MagicMock(), mock_account_svc
            ),
        ):
            result = runner.invoke(
                cli,
                [
                    "--format",
                    "json",
                    "bot",
                    "create",
                    "--name",
                    "테스트봇",
                    "--strategy",
                    "s1",
                ],
            )

        assert result.exit_code == 1
        data = json.loads(result.output)
        assert data["code"] == "BOT_MISSING_REQUIRED_ACCOUNT"


# ── system halt/clear-halt (IPC) ──────────────────────────


class TestSystemHaltClearHalt:
    def test_system_halt_sends_ipc(self, runner):
        """system halt가 IPC system.halt 커맨드 전송."""
        mock_response = {
            "id": "t",
            "status": "ok",
            "result": {
                "status": "halted",
                "accounts_changed": 2,
                "changed_at": "2026-05-03T05:21:33+00:00",
                "accounts": [],
            },
        }

        with patch(
            "ante.cli.commands.ipc_helpers.IPCClient", autospec=True
        ) as mock_cls:
            mock_client = AsyncMock()
            mock_client.send.return_value = mock_response
            mock_cls.return_value = mock_client

            with patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value="/tmp/test.sock",
            ):
                result = runner.invoke(cli, ["system", "halt"])

        assert result.exit_code == 0
        assert "HALTED" in result.output
        mock_client.send.assert_called_once()

    def test_system_clear_halt_sends_ipc(self, runner):
        """system clear-halt가 IPC system.clear_halt 커맨드 전송."""
        mock_response = {
            "id": "t",
            "status": "ok",
            "result": {
                "status": "halt_cleared",
                "accounts_changed": 2,
                "changed_at": "2026-05-03T05:21:33+00:00",
                "accounts": [],
            },
        }

        with patch(
            "ante.cli.commands.ipc_helpers.IPCClient", autospec=True
        ) as mock_cls:
            mock_client = AsyncMock()
            mock_client.send.return_value = mock_response
            mock_cls.return_value = mock_client

            with patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value="/tmp/test.sock",
            ):
                result = runner.invoke(cli, ["system", "clear-halt"])

        assert result.exit_code == 0
        assert "정지 해제" in result.output
        mock_client.send.assert_called_once()


# ── treasury status --account ───────────────────────────


class TestTreasuryStatusAccount:
    def test_treasury_status_with_account(self, runner):
        """--account 옵션으로 계좌별 자금 현황 조회."""
        mock_treasury = MagicMock()
        mock_treasury.get_summary.return_value = {
            "currency": "KRW",
            "account_balance": 10000000,
            "purchasable_amount": 8000000,
            "total_evaluation": 12000000,
            "total_profit_loss": 200000,
            "total_allocated": 5000000,
            "total_reserved": 1000000,
            "unallocated": 3000000,
            "bot_count": 2,
        }
        mock_treasury.initialize = AsyncMock()
        mock_db = _make_mock_db()

        with patch(
            "ante.cli.commands.treasury._create_treasury",
            side_effect=mock_treasury_factory(mock_treasury, mock_db),
        ) as mock_ct:
            result = runner.invoke(cli, ["treasury", "status", "--account", "domestic"])

        assert result.exit_code == 0
        assert "10,000,000" in result.output
        # _create_treasury가 account_id와 함께 호출됨 (production: positional
        # account_id + ctx kwarg).
        mock_ct.assert_called_once()
        call_args = mock_ct.call_args
        assert call_args.args[:1] == ("domestic",)

    def test_treasury_status_without_account(self, runner):
        """--account 미지정 시 Click usage error (필수 옵션)."""
        mock_treasury = MagicMock()
        mock_treasury.get_summary.return_value = {
            "currency": "KRW",
            "account_balance": 10000000,
            "purchasable_amount": 8000000,
            "total_evaluation": 12000000,
            "total_profit_loss": 200000,
            "total_allocated": 5000000,
            "total_reserved": 1000000,
            "unallocated": 3000000,
            "bot_count": 2,
        }
        mock_treasury.initialize = AsyncMock()
        mock_db = _make_mock_db()

        with patch(
            "ante.cli.commands.treasury._create_treasury",
            side_effect=mock_treasury_factory(mock_treasury, mock_db),
        ) as mock_ct:
            result = runner.invoke(cli, ["treasury", "status"])

        # #1217: --account가 required이므로 missing option은 usage error(2)
        assert result.exit_code == 2
        mock_ct.assert_not_called()

    def test_treasury_status_with_account_json(self, runner):
        """JSON 모드에서 --account 필터."""
        mock_treasury = MagicMock()
        mock_treasury.get_summary.return_value = {
            "currency": "KRW",
            "account_balance": 10000000,
            "purchasable_amount": 8000000,
            "total_evaluation": 12000000,
            "total_profit_loss": 200000,
            "total_allocated": 5000000,
            "total_reserved": 1000000,
            "unallocated": 3000000,
            "bot_count": 2,
        }
        mock_treasury.initialize = AsyncMock()
        mock_db = _make_mock_db()

        with patch(
            "ante.cli.commands.treasury._create_treasury",
            side_effect=mock_treasury_factory(mock_treasury, mock_db),
        ):
            result = runner.invoke(
                cli,
                ["--format", "json", "treasury", "status", "--account", "domestic"],
            )

        assert result.exit_code == 0
        data = json.loads(result.output)["data"]
        assert data["account_balance"] == 10000000


# ── broker balance/positions --account ──────────────────


class TestBrokerAccountOption:
    def test_broker_balance_with_account(self, runner):
        """--account 옵션으로 계좌별 잔고 조회."""
        mock_adapter = AsyncMock()
        mock_adapter.get_account_balance = AsyncMock(
            return_value={"cash": 5000000.0, "total": 8000000.0}
        )
        mock_adapter.disconnect = AsyncMock()
        mock_db = _make_mock_db()

        with patch("ante.cli.commands.broker._get_broker") as mock_gb:
            mock_gb.return_value = (mock_adapter, mock_db)
            result = runner.invoke(cli, ["broker", "balance", "--account", "domestic"])

        assert result.exit_code == 0
        mock_gb.assert_called_once_with("domestic")

    def test_broker_balance_without_account(self, runner):
        """--account 미지정 시 click이 user-friendly 에러로 거부.

        #1217 SPLIT-1: account_id fallback 금지. Config 기반 무계좌 폴백 경로
        진입을 차단한다. _get_broker 자체는 호출되지 않아야 한다.
        """
        with patch("ante.cli.commands.broker._get_broker") as mock_gb:
            result = runner.invoke(cli, ["broker", "balance"])

        assert result.exit_code != 0
        assert "--account" in result.output
        mock_gb.assert_not_called()

    def test_broker_positions_with_account(self, runner):
        """--account 옵션으로 계좌별 포지션 조회."""
        mock_adapter = AsyncMock()
        mock_adapter.get_positions = AsyncMock(
            return_value=[
                {
                    "symbol": "005930",
                    "quantity": 10,
                    "avg_price": 70000.0,
                    "eval_amount": 700000.0,
                },
            ]
        )
        mock_adapter.disconnect = AsyncMock()
        mock_db = _make_mock_db()

        with patch("ante.cli.commands.broker._get_broker") as mock_gb:
            mock_gb.return_value = (mock_adapter, mock_db)
            result = runner.invoke(
                cli, ["broker", "positions", "--account", "domestic"]
            )

        assert result.exit_code == 0
        mock_gb.assert_called_once_with("domestic")

    def test_broker_positions_with_account_json(self, runner):
        """JSON 모드에서 --account로 포지션 조회."""
        mock_adapter = AsyncMock()
        mock_adapter.get_positions = AsyncMock(
            return_value=[
                {
                    "symbol": "005930",
                    "quantity": 10,
                    "avg_price": 70000.0,
                    "eval_amount": 700000.0,
                },
            ]
        )
        mock_adapter.disconnect = AsyncMock()
        mock_db = _make_mock_db()

        with patch("ante.cli.commands.broker._get_broker") as mock_gb:
            mock_gb.return_value = (mock_adapter, mock_db)
            result = runner.invoke(
                cli,
                [
                    "--format",
                    "json",
                    "broker",
                    "positions",
                    "--account",
                    "domestic",
                ],
            )

        assert result.exit_code == 0
        data = json.loads(result.output)["data"]
        assert len(data["positions"]) == 1
        assert data["positions"][0]["symbol"] == "005930"
