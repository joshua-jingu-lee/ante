"""CLI 라이브 커맨드(system/bot/trade/treasury/rule/broker) 단위 테스트."""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from ante.cli.main import cli
from ante.member.models import Member, MemberRole, MemberType
from tests.unit.cli.conftest import (
    mock_bot_services_factory,
    mock_rule_engine_factory,
    mock_system_services_factory,
    mock_trade_service_factory,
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


@pytest.fixture
def runner():
    """인증된 상태의 CliRunner."""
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


# ── system 커맨드 ──────────────────────────────────


class TestSystemCommands:
    def _mock_account_service(self, suspended: bool = False):
        from ante.account.models import AccountStatus

        mock_svc = AsyncMock()
        mock_svc.initialize = AsyncMock()
        if suspended:
            from types import SimpleNamespace

            acct = SimpleNamespace(account_id="test", status=AccountStatus.SUSPENDED)
            mock_svc.list = AsyncMock(return_value=[acct])
        else:
            from types import SimpleNamespace

            acct = SimpleNamespace(account_id="test", status=AccountStatus.ACTIVE)
            mock_svc.list = AsyncMock(return_value=[acct])
        # Refs #1213: suspend_all/activate_all 반환 타입은 list[dict].
        mock_svc.suspend_all = AsyncMock(
            return_value=[
                {
                    "account_id": "test",
                    "previous_status": "active",
                    "status": "suspended",
                    "changed": True,
                }
            ]
        )
        mock_svc.activate_all = AsyncMock(
            return_value=[
                {
                    "account_id": "test",
                    "previous_status": "suspended",
                    "status": "active",
                    "changed": True,
                }
            ]
        )
        return mock_svc

    def test_system_status(self, runner):
        mock_db = AsyncMock()
        mock_db.fetch_one = AsyncMock(return_value={"cnt": 3})
        mock_db.close = AsyncMock()

        with patch(
            "ante.cli.commands.system._create_services",
            new=mock_system_services_factory(mock_db, MagicMock()),
        ):
            with patch(
                "ante.account.service.AccountService",
                return_value=self._mock_account_service(suspended=False),
            ):
                result = runner.invoke(cli, ["system", "status"])
                assert result.exit_code == 0
                assert "active" in result.output

    def test_system_status_json(self, runner):
        mock_db = AsyncMock()
        mock_db.fetch_one = AsyncMock(return_value={"cnt": 2})
        mock_db.close = AsyncMock()

        with patch(
            "ante.cli.commands.system._create_services",
            new=mock_system_services_factory(mock_db, MagicMock()),
        ):
            with patch(
                "ante.account.service.AccountService",
                return_value=self._mock_account_service(suspended=False),
            ):
                result = runner.invoke(cli, ["--format", "json", "system", "status"])
                assert result.exit_code == 0
                data = json.loads(result.output)["data"]
                assert data["trading_state"] == "active"
                assert data["bot_count"] == 2

    def test_system_halt(self, runner):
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
                result = runner.invoke(cli, ["system", "halt", "--reason", "test halt"])
                assert result.exit_code == 0
                assert "HALTED" in result.output

    def test_system_clear_halt(self, runner):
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


# ── bot 커맨드 ─────────────────────────────────────


class TestBotCommands:
    def test_bot_list_empty(self, runner):
        mock_db = AsyncMock()
        mock_db.fetch_all = AsyncMock(return_value=[])
        mock_db.close = AsyncMock()
        with patch(
            "ante.cli.commands.bot._create_services",
            new=mock_bot_services_factory(
                mock_db, MagicMock(), MagicMock(), MagicMock()
            ),
        ):
            result = runner.invoke(cli, ["bot", "list"])
            assert result.exit_code == 0

    def test_bot_list_with_data(self, runner):
        mock_db = AsyncMock()
        mock_db.fetch_all = AsyncMock(
            return_value=[
                {
                    "bot_id": "bot-1",
                    "name": "테스트봇",
                    "strategy_id": "stg-1",
                    "account_id": "test",
                    "status": "created",
                    "created_at": "2026-01-01",
                }
            ]
        )
        mock_db.close = AsyncMock()
        with patch(
            "ante.cli.commands.bot._create_services",
            new=mock_bot_services_factory(
                mock_db, MagicMock(), MagicMock(), MagicMock()
            ),
        ):
            result = runner.invoke(cli, ["--format", "json", "bot", "list"])
            assert result.exit_code == 0
            data = json.loads(result.output)["data"]
            assert len(data["bots"]) == 1
            assert data["bots"][0]["bot_id"] == "bot-1"

    def test_bot_info_not_found(self, runner):
        mock_db = AsyncMock()
        mock_db.fetch_one = AsyncMock(return_value=None)
        mock_db.close = AsyncMock()
        with patch(
            "ante.cli.commands.bot._create_services",
            new=mock_bot_services_factory(
                mock_db, MagicMock(), MagicMock(), MagicMock()
            ),
        ):
            result = runner.invoke(cli, ["bot", "info", "nonexistent"])
            # #1515: missing-resource는 ctx.exit(1)로 non-zero exit
            assert result.exit_code == 1
            assert "찾을 수 없습니다" in result.output

    def test_bot_info_found(self, runner):
        mock_db = AsyncMock()
        mock_db.fetch_one = AsyncMock(
            return_value={
                "bot_id": "bot-1",
                "name": "테스트봇",
                "strategy_id": "stg-1",
                "account_id": "test",
                "status": "running",
                "created_at": "2026-01-01",
                "config_json": "{}",
                "auto_start": 0,
                "updated_at": "2026-01-01",
            }
        )
        mock_db.close = AsyncMock()
        with patch(
            "ante.cli.commands.bot._create_services",
            new=mock_bot_services_factory(
                mock_db, MagicMock(), MagicMock(), MagicMock()
            ),
        ):
            result = runner.invoke(cli, ["bot", "info", "bot-1"])
            assert result.exit_code == 0
            assert "bot-1" in result.output

    def test_bot_create(self, runner):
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
                    "stg-1",
                    "--account",
                    "test",
                ],
            )
            assert result.exit_code == 0
            assert "생성 완료" in result.output


# ── trade 커맨드 ────────────────────────────────────


class TestTradeCommands:
    def test_trade_list_empty(self, runner):
        mock_service = AsyncMock()
        mock_service.get_trades = AsyncMock(return_value=[])
        mock_db = AsyncMock()
        mock_db.close = AsyncMock()
        with patch(
            "ante.cli.commands.trade._create_trade_service",
            new=mock_trade_service_factory(mock_service, mock_db),
        ):
            result = runner.invoke(cli, ["trade", "list"])
            assert result.exit_code == 0

    def test_create_trade_service_constructor_args(self):
        """_create_trade_service가 올바른 생성자 시그니처로 호출되는지 검증.

        이전 버전에서는 EventBus를 잘못된 인자로 전달하여 hang이 발생했다.
        Refs #642.

        #1857 이후 ``_create_trade_service`` 는 ``@asynccontextmanager`` async
        ctxmgr 이므로 ``async with`` 로 진입한다 (#1900 sweep — 이전 ``asyncio.run
        (_create_trade_service())`` 호출은 ``_AsyncGeneratorContextManager`` 객체를
        coroutine 으로 오인해 ValueError 로 fail 했다).
        """
        import asyncio

        import click

        with (
            patch("ante.cli.main.get_db_path", return_value=":memory:"),
            patch("ante.core.database.Database") as mock_db_cls,
            patch("ante.trade.position.PositionHistory") as mock_ph_cls,
            patch("ante.trade.recorder.TradeRecorder") as mock_rec_cls,
            patch("ante.trade.performance.PerformanceTracker") as mock_perf_cls,
            patch("ante.trade.service.TradeService") as mock_svc_cls,
        ):
            mock_db = AsyncMock()
            mock_db.connect = AsyncMock()
            mock_db.close = AsyncMock()
            mock_db_cls.return_value = mock_db

            mock_ph = AsyncMock()
            mock_ph.initialize = AsyncMock()
            mock_ph_cls.return_value = mock_ph

            mock_rec = AsyncMock()
            mock_rec.initialize = AsyncMock()
            mock_rec_cls.return_value = mock_rec

            mock_perf = MagicMock()
            mock_perf_cls.return_value = mock_perf

            mock_service = MagicMock()
            mock_svc_cls.return_value = mock_service

            from ante.cli.commands.trade import _create_trade_service

            async def _drive() -> None:
                # ctx 을 만들어 ``open_cli_db`` 가 silent fallback 으로 raise
                # 하지 않도록 한다.
                ctx = click.Context(click.Command("test"))
                async with _create_trade_service(ctx=ctx) as (_svc, db):
                    assert db is mock_db

            asyncio.run(_drive())

            # PositionHistory는 db만 받아야 한다
            mock_ph_cls.assert_called_once_with(db=mock_db)
            # TradeRecorder는 db + position_history를 받아야 한다
            mock_rec_cls.assert_called_once_with(db=mock_db, position_history=mock_ph)
            # PerformanceTracker는 db만 받아야 한다
            mock_perf_cls.assert_called_once_with(db=mock_db)

    def test_trade_info_not_found(self, runner):
        with patch("ante.core.database.Database") as mock_db_cls:
            mock_db = AsyncMock()
            mock_db.connect = AsyncMock()
            mock_db.fetch_one = AsyncMock(return_value=None)
            mock_db.close = AsyncMock()
            mock_db_cls.return_value = mock_db

            result = runner.invoke(cli, ["trade", "info", "fake-id"])
            # #1515: missing-resource는 ctx.exit(1)로 non-zero exit
            assert result.exit_code == 1
            assert "찾을 수 없습니다" in result.output


# ── treasury 커맨드 ──────────────────────────────────


class TestTreasuryCommands:
    def test_treasury_status(self, runner):
        mock_treasury = MagicMock()
        mock_treasury.get_summary.return_value = {
            "currency": "KRW",
            "account_balance": 10000000.0,
            "purchasable_amount": 8000000.0,
            "total_evaluation": 12000000.0,
            "total_profit_loss": 200000.0,
            "total_allocated": 5000000.0,
            "total_reserved": 100000.0,
            "unallocated": 5000000.0,
            "bot_count": 2,
        }
        mock_db = AsyncMock()
        mock_db.close = AsyncMock()
        with patch(
            "ante.cli.commands.treasury._create_treasury",
            new=mock_treasury_factory(mock_treasury, mock_db),
        ):
            result = runner.invoke(cli, ["treasury", "status", "--account", "domestic"])
            assert result.exit_code == 0
            assert "10,000,000" in result.output

    def test_treasury_status_json(self, runner):
        mock_treasury = MagicMock()
        mock_treasury.get_summary.return_value = {
            "currency": "KRW",
            "account_balance": 10000000.0,
            "purchasable_amount": 8000000.0,
            "total_evaluation": 12000000.0,
            "total_profit_loss": 200000.0,
            "total_allocated": 5000000.0,
            "total_reserved": 100000.0,
            "unallocated": 5000000.0,
            "bot_count": 2,
        }
        mock_db = AsyncMock()
        mock_db.close = AsyncMock()
        with patch(
            "ante.cli.commands.treasury._create_treasury",
            new=mock_treasury_factory(mock_treasury, mock_db),
        ):
            result = runner.invoke(
                cli,
                [
                    "--format",
                    "json",
                    "treasury",
                    "status",
                    "--account",
                    "domestic",
                ],
            )
            assert result.exit_code == 0
            data = json.loads(result.output)["data"]
            assert data["account_balance"] == 10000000.0

    def test_treasury_allocate_success(self, runner):
        mock_client = AsyncMock()
        mock_client.send.return_value = {
            "id": "req-1",
            "status": "ok",
            "result": {"account_id": "acc-1", "bot_id": "bot-1", "success": True},
        }

        with (
            patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value="/tmp/test.sock",
            ),
            patch("ante.cli.commands.ipc_helpers.IPCClient", return_value=mock_client),
        ):
            result = runner.invoke(
                cli, ["treasury", "allocate", "bot-1", "1000000", "--account", "acc-1"]
            )
            assert result.exit_code == 0
            assert "할당 완료" in result.output

    def test_treasury_allocate_fail(self, runner):
        mock_client = AsyncMock()
        mock_client.send.return_value = {
            "id": "req-1",
            "status": "ok",
            "result": {"account_id": "acc-1", "bot_id": "bot-1", "success": False},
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
                ["treasury", "allocate", "bot-1", "999999999", "--account", "acc-1"],
            )
            # #1517: IPC success=False는 ctx.exit(1)로 non-zero exit
            assert result.exit_code == 1
            assert "실패" in result.output

    def test_treasury_deallocate_success(self, runner):
        mock_client = AsyncMock()
        mock_client.send.return_value = {
            "id": "req-1",
            "status": "ok",
            "result": {"account_id": "acc-1", "bot_id": "bot-1", "success": True},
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
                ["treasury", "deallocate", "bot-1", "500000", "--account", "acc-1"],
            )
            assert result.exit_code == 0
            assert "회수 완료" in result.output


# ── rule 커맨드 ─────────────────────────────────────


class TestRuleCommands:
    @staticmethod
    def _make_mock_db(*, account_exists: bool):
        """`rule list`가 재사용하는 db 핸들을 mock한다.

        `rule list`는 AccountService 전체를 materialize/복호화하지 않고
        이미 열린 db 핸들로 lightweight 단건 존재 쿼리만 수행한다(#1559).
        `account_exists=True`면 accounts 존재 SELECT가 row를 반환(실재
        account), `False`면 None을 반환(미존재 account → exit 1).

        credentials 복호화 경로(`_row_to_account`/decrypt)를 전혀 타지
        않으므로, 다른 계좌의 credentials 복호화 실패가 rule list를 깨뜨릴
        수 없음을 함께 잠근다(회귀 가드).
        """
        mock_db = AsyncMock()
        mock_db.close = AsyncMock()
        mock_db.fetch_one = AsyncMock(return_value={"1": 1} if account_exists else None)
        return mock_db

    def test_rule_list_empty(self, runner):
        mock_engine = MagicMock()
        mock_engine._global_rules = []
        mock_engine._strategy_rules = {}
        mock_db = self._make_mock_db(account_exists=True)
        with patch(
            "ante.cli.commands.rule._create_rule_engine",
            new=mock_rule_engine_factory(mock_engine, mock_db),
        ):
            result = runner.invoke(cli, ["rule", "list", "--account", "acc-1"])
            assert result.exit_code == 0

    def test_rule_list_with_rules(self, runner):
        mock_rule = MagicMock()
        mock_rule.rule_id = "daily_loss"
        mock_rule.name = "Daily Loss Limit"
        mock_rule.enabled = True
        mock_rule.priority = 0
        mock_rule.description = "Daily loss limit rule"

        mock_engine = MagicMock()
        mock_engine._global_rules = [mock_rule]
        mock_engine._strategy_rules = {}
        mock_db = self._make_mock_db(account_exists=True)
        with patch(
            "ante.cli.commands.rule._create_rule_engine",
            new=mock_rule_engine_factory(mock_engine, mock_db),
        ):
            result = runner.invoke(
                cli,
                [
                    "--format",
                    "json",
                    "rule",
                    "list",
                    "--account",
                    "acc-1",
                ],
            )
            assert result.exit_code == 0
            data = json.loads(result.output)["data"]
            assert len(data["rules"]) == 1
            assert data["rules"][0]["rule_id"] == "daily_loss"

    def test_rule_list_missing_account_json_exit_1(self, runner):
        """미존재 account: JSON envelope + ACCOUNT_NOT_FOUND + exit 1 (#1559).

        #1726 SSOT consolidation 후: account 존재 SELECT/raise는
        ``_create_rule_engine`` 안에서 일어난다. mock helper가
        ``AccountNotFoundError`` 를 raise해 동일 envelope/message 회귀를
        보존한다(helper 내부 ``db.close()`` 호출은 R2 cleanup spy가 잠금).
        """
        from ante.account.errors import AccountNotFoundError

        with patch("ante.cli.commands.rule._create_rule_engine") as mock_svc:
            mock_svc.side_effect = AccountNotFoundError(
                "계좌 'sample-missing-account'를 찾을 수 없습니다."
            )

            result = runner.invoke(
                cli,
                [
                    "--format",
                    "json",
                    "rule",
                    "list",
                    "--account",
                    "sample-missing-account",
                ],
            )
            assert result.exit_code == 1
            data = json.loads(result.output)
            assert data["status"] == "error"
            assert data["code"] == "ACCOUNT_NOT_FOUND"
            assert "찾을 수 없습니다" in data["message"]
            # 미존재 account: mock 이 던진 AccountNotFoundError 의 메시지를
            # 바꾸지 않고 그대로 낸다(동일 envelope/message, #1559).
            assert (
                "계좌 'sample-missing-account'를 찾을 수 없습니다." == data["message"]
            )

    def test_rule_list_missing_account_text_exit_1(self, runner):
        """미존재 account: text 출력도 exit 1로 종료 (#1559).

        #1726 SSOT consolidation 후 mock helper가 raise하는 형태로 조정.
        """
        from ante.account.errors import AccountNotFoundError

        with patch("ante.cli.commands.rule._create_rule_engine") as mock_svc:
            mock_svc.side_effect = AccountNotFoundError(
                "계좌 'sample-missing-account'를 찾을 수 없습니다."
            )

            result = runner.invoke(
                cli,
                ["rule", "list", "--account", "sample-missing-account"],
            )
            assert result.exit_code == 1
            assert "찾을 수 없습니다" in result.output

    def test_rule_list_real_account_zero_rules_exit_0(self, runner):
        """regression guard: 실재 account + 0 rules는 정상 계약 유지 (#1559).

        exit 0 + {"message":"등록된 룰이 없습니다.","rules":[]} 그대로.
        """
        mock_engine = MagicMock()
        mock_engine._global_rules = []
        mock_engine._strategy_rules = {}
        mock_db = self._make_mock_db(account_exists=True)
        with patch(
            "ante.cli.commands.rule._create_rule_engine",
            new=mock_rule_engine_factory(mock_engine, mock_db),
        ):
            result = runner.invoke(
                cli,
                ["--format", "json", "rule", "list", "--account", "acc-1"],
            )
            assert result.exit_code == 0
            data = json.loads(result.output)["data"]
            assert data["message"] == "등록된 룰이 없습니다."
            assert data["rules"] == []

    def test_rule_list_real_account_no_credentials_decrypt(self, runner):
        """회귀 가드: 실재 account 조회가 다른 계좌 credentials 복호화에
        의존하지 않는다 (#1559).

        Codex 브랜치 리뷰 P2: AccountService.initialize()는 모든 non-deleted
        account를 materialize하며 credentials를 복호화하므로, 무관한 계좌의
        복호화 실패가 rule list를 깨뜨릴 수 있었다. lightweight 단건 존재
        쿼리로 교체 후 이 경로가 _row_to_account/decrypt를 전혀 타지 않고
        AccountService.initialize조차 호출하지 않음을 잠근다.

        #1726 SSOT consolidation 후: SELECT 1 은 ``_create_rule_engine``
        helper 안에서 직접 수행된다. 따라서 helper를 in-process로 직접
        호출해 동일한 invariant를 보존한다(#2814 뒤: 계좌 테이블은 상태 열과
        네 열의 두 조회뿐, 복호화 없음).

        #1900: ``_create_rule_engine`` 은 ``@asynccontextmanager`` 이므로
        ``async with`` 로 진입한다 (이전 ``asyncio.run(...)`` 은 ctxmgr 객체를
        coroutine 으로 오인해 ValueError 로 fail).
        """
        import asyncio

        import click

        from ante.account.service import AccountService
        from ante.cli.commands.rule import _create_rule_engine

        status_sql = "SELECT status FROM accounts WHERE account_id = ?"
        columns_sql = (
            "SELECT name, exchange, currency, broker_type FROM accounts "
            "WHERE account_id = ?"
        )

        async def _fetch_one(sql: str, params: tuple = ()) -> dict | None:
            if sql == status_sql:
                return {"status": "active"}
            if sql == columns_sql:
                return {
                    "name": "acc-1",
                    "exchange": "KRX",
                    "currency": "KRW",
                    "broker_type": "kis-domestic",
                }
            if "sqlite_master" in sql:
                return {"1": 1}
            return None

        mock_db = self._make_mock_db(account_exists=True)
        mock_db.fetch_one = AsyncMock(side_effect=_fetch_one)
        # connect/close 는 helper lifecycle 내부에서 호출된다.
        mock_db.connect = AsyncMock()
        decrypt = MagicMock(side_effect=AssertionError("decrypt called"))

        with (
            patch("ante.core.database.Database", return_value=mock_db),
            patch("ante.cli.main.get_db_path", return_value=":memory:"),
            patch.object(AccountService, "initialize") as mock_initialize,
            patch("ante.account.service._row_to_account") as mock_row_to_account,
            patch("ante.account.service.decrypt_credentials", decrypt),
            patch("ante.account.crypto.decrypt_credentials", decrypt),
        ):

            async def _drive() -> tuple:
                ctx = click.Context(click.Command("test"))
                async with _create_rule_engine("acc-1", ctx=ctx) as (engine, db):
                    return engine, db

            engine, db = asyncio.run(_drive())

            assert db is mock_db
            # 계좌 서비스의 전체 materialize/복호화 경로를 타지 않는다.
            mock_initialize.assert_not_called()
            mock_row_to_account.assert_not_called()
            decrypt.assert_not_called()
            # 실행된 SQL 전수: 계좌 테이블은 상태 열 하나와 네 열의 두 조회뿐이고,
            # 인증값 열을 읽는 조회는 없다.
            executed = [
                c.args[0]
                for c in mock_db.method_calls
                if c.args and isinstance(c.args[0], str)
            ]
            assert [sql for sql in executed if "accounts" in sql] == [
                status_sql,
                columns_sql,
            ]
            assert not [sql for sql in executed if "credentials" in sql]
            assert {c[0] for c in mock_db.method_calls} <= {
                "connect",
                "close",
                "fetch_one",
            }

    def test_rule_list_missing_accounts_table_json_exit_1(self, runner):
        """accounts 테이블 부재 DB: JSON envelope + ACCOUNT_NOT_FOUND + exit 1.

        Codex 브랜치 리뷰 attempt 2 P2: lightweight 존재 SELECT가 accounts
        테이블이 없는 부분 초기화/legacy DB에서 ``sqlite3.OperationalError:
        no such table: accounts`` 를 호출자까지 전파하면 신규
        ACCOUNT_NOT_FOUND envelope/exit 1 계약을 우회한다. 정의상 테이블
        부재 ⟹ account 미존재이므로 동일 계약으로 정규화됨을 잠근다
        (OperationalError 비누설 가드, #1559).

        #1726 SSOT consolidation 후: 테이블 부재 정규화는 helper 안에서
        일어난다. mock helper가 ``AccountNotFoundError`` 를 raise해 envelope/
        message 보존을 확인한다(helper-internal OperationalError 정규화는
        R2 cleanup spy와 R_LIST subprocess test가 잠금).
        """
        from ante.account.errors import AccountNotFoundError

        with patch("ante.cli.commands.rule._create_rule_engine") as mock_svc:
            mock_svc.side_effect = AccountNotFoundError(
                "계좌 'any-account'를 찾을 수 없습니다."
            )

            result = runner.invoke(
                cli,
                [
                    "--format",
                    "json",
                    "rule",
                    "list",
                    "--account",
                    "any-account",
                ],
            )
            assert result.exit_code == 1
            data = json.loads(result.output)
            assert data["status"] == "error"
            assert data["code"] == "ACCOUNT_NOT_FOUND"
            # 테이블 부재도 미존재 account와 동일 message로 정규화한다.
            assert data["message"] == "계좌 'any-account'를 찾을 수 없습니다."
            # raw OperationalError 텍스트가 누설되지 않는다.
            assert "no such table" not in result.output

    def test_rule_list_missing_accounts_table_text_exit_1(self, runner):
        """accounts 테이블 부재 DB: text 출력도 exit 1로 종료 (#1559).

        #1726 SSOT consolidation 후 mock helper raise 형태로 조정.
        """
        from ante.account.errors import AccountNotFoundError

        with patch("ante.cli.commands.rule._create_rule_engine") as mock_svc:
            mock_svc.side_effect = AccountNotFoundError(
                "계좌 'any-account'를 찾을 수 없습니다."
            )

            result = runner.invoke(
                cli,
                ["rule", "list", "--account", "any-account"],
            )
            assert result.exit_code == 1
            assert "찾을 수 없습니다" in result.output
            assert "no such table" not in result.output

    def test_rule_list_other_operational_error_not_swallowed(self, runner):
        """과흡수 방지: "no such table" 이외의 OperationalError는 그대로
        전파한다(malformed db 등). ACCOUNT_NOT_FOUND로 위장하지 않는다.

        #1726 SSOT consolidation 후: helper 안의 ``except sqlite3.OperationalError``
        가 "no such table" 메시지로만 좁혀 정규화하므로, 그 외 메시지는
        그대로 호출자까지 전파된다. mock helper가 raw OperationalError를
        raise해 호출 표면이 ACCOUNT_NOT_FOUND로 오분류하지 않음을 확인한다
        (helper-internal 메시지 좁힘 검증은 R2 cleanup spy + helper의
        직접 호출 회귀 가드가 잠금).
        """
        with patch("ante.cli.commands.rule._create_rule_engine") as mock_svc:
            mock_svc.side_effect = sqlite3.OperationalError(
                "database disk image is malformed"
            )

            result = runner.invoke(
                cli,
                ["rule", "list", "--account", "acc-1"],
            )
            # ACCOUNT_NOT_FOUND로 정규화되지 않고 그대로 전파되어, 진입점의
            # 단일 출구가 EXECUTION_ERROR 한 줄로 끝낸다(#2641).
            assert result.exit_code == 1
            assert result.output.splitlines() == [
                "Error: EXECUTION_ERROR: database disk image is malformed"
            ]
            assert "ACCOUNT_NOT_FOUND" not in result.output

    def test_rule_info_not_found(self, runner):
        mock_engine = MagicMock()
        mock_engine._global_rules = []
        mock_engine._strategy_rules = {}
        mock_db = AsyncMock()
        mock_db.close = AsyncMock()
        with patch(
            "ante.cli.commands.rule._create_rule_engine",
            new=mock_rule_engine_factory(mock_engine, mock_db),
        ):
            result = runner.invoke(
                cli,
                ["rule", "info", "nonexistent", "--account", "acc-1"],
            )
            assert result.exit_code == 1
            assert "찾을 수 없습니다" in result.output

    def test_rule_list_requires_account(self, runner):
        """--account 옵션 누락 시 click usage error로 실패."""
        result = runner.invoke(cli, ["rule", "list"])
        assert result.exit_code != 0
        assert "--account" in result.output

    def test_rule_info_requires_account(self, runner):
        """rule info도 --account 옵션 누락 시 실패."""
        result = runner.invoke(cli, ["rule", "info", "some-rule"])
        assert result.exit_code != 0
        assert "--account" in result.output


# ── broker 커맨드 ───────────────────────────────────


class TestBrokerCommands:
    def test_broker_status_connected(self, runner):
        with patch("ante.cli.commands.broker._get_broker") as mock_create:
            mock_adapter = AsyncMock()
            mock_adapter.is_connected = True
            mock_adapter.health_check = AsyncMock(return_value=True)
            mock_adapter.exchange = "KRX"
            mock_create.return_value = (mock_adapter, None)

            result = runner.invoke(cli, ["broker", "status", "--account", "acc-1"])
            assert result.exit_code == 0
            assert "연결됨" in result.output

    def test_broker_status_error(self, runner):
        with patch("ante.cli.commands.broker._get_broker") as mock_create:
            mock_create.side_effect = Exception("connection failed")

            result = runner.invoke(cli, ["broker", "status", "--account", "acc-1"])
            assert result.exit_code == 0
            assert "미연결" in result.output

    def test_broker_balance(self, runner):
        with patch("ante.cli.commands.broker._get_broker") as mock_create:
            mock_adapter = AsyncMock()
            mock_adapter.get_account_balance = AsyncMock(
                return_value={"cash": 10000000.0, "total_assets": 15000000.0}
            )
            mock_adapter.disconnect = AsyncMock()
            mock_create.return_value = (mock_adapter, None)

            result = runner.invoke(
                cli, ["--format", "json", "broker", "balance", "--account", "acc-1"]
            )
            assert result.exit_code == 0
            data = json.loads(result.output)["data"]
            assert data["cash"] == 10000000.0

    def test_broker_positions_empty(self, runner):
        with patch("ante.cli.commands.broker._get_broker") as mock_create:
            mock_adapter = AsyncMock()
            mock_adapter.get_positions = AsyncMock(return_value=[])
            mock_adapter.disconnect = AsyncMock()
            mock_create.return_value = (mock_adapter, None)

            result = runner.invoke(cli, ["broker", "positions", "--account", "acc-1"])
            assert result.exit_code == 0

    def test_broker_status_requires_account(self, runner):
        """broker status도 --account 옵션 누락 시 user-friendly 에러로 거부.

        #1217 SPLIT-1: account_id fallback 금지. CLI 진입 시점에서 차단.
        """
        result = runner.invoke(cli, ["broker", "status"])
        assert result.exit_code != 0
        assert "--account" in result.output

    def test_broker_balance_requires_account(self, runner):
        """broker balance도 --account 옵션 누락 시 거부."""
        result = runner.invoke(cli, ["broker", "balance"])
        assert result.exit_code != 0
        assert "--account" in result.output

    def test_broker_positions_requires_account(self, runner):
        """broker positions도 --account 옵션 누락 시 거부."""
        result = runner.invoke(cli, ["broker", "positions"])
        assert result.exit_code != 0
        assert "--account" in result.output

    def test_broker_reconcile_requires_account(self, runner):
        """broker reconcile (--fix 유무 무관) --account 옵션 누락 시 거부."""
        result = runner.invoke(cli, ["broker", "reconcile"])
        assert result.exit_code != 0
        assert "--account" in result.output

        result_fix = runner.invoke(cli, ["broker", "reconcile", "--fix"])
        assert result_fix.exit_code != 0
        assert "--account" in result_fix.output

    def test_offline_broker_reconcile_filters_other_account(self, runner):
        """오프라인 fallback 도 ``--account`` 의 포지션만 비교한다.

        Refs #1240 review (P2-2): 서버 미기동 fallback 의
        ``position_history.get_all_positions()`` 호출이 모든 계좌를 보면
        다른 계좌의 포지션이 false discrepancy 로 잡힌다. 단일 계좌
        reconcile 은 해당 계좌만 보도록 ``account_id`` 필터를 전달해야 한다.
        """
        with (
            patch("ante.cli.commands.broker._get_broker") as mock_get_broker,
            patch("ante.cli.commands.ipc_helpers.IPCClient") as mock_ipc_cls,
            patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value="/tmp/test.sock",
            ),
            patch("ante.core.database.Database") as mock_db_cls,
            patch("ante.trade.position.PositionHistory") as mock_ph_cls,
        ):
            # IPC 는 서버 미기동으로 ClickException → fallback 으로 분기.
            from ante.ipc.exceptions import ServerNotRunningError

            mock_ipc = AsyncMock()
            mock_ipc.send = AsyncMock(side_effect=ServerNotRunningError("no server"))
            mock_ipc_cls.return_value = mock_ipc

            # Broker adapter mock — acc-a 의 포지션만 노출.
            mock_adapter = AsyncMock()
            mock_adapter.get_account_positions = AsyncMock(
                return_value=[{"symbol": "AAA", "quantity": 10.0}]
            )
            mock_adapter.disconnect = AsyncMock()
            mock_db = AsyncMock()
            mock_db.connect = AsyncMock()
            mock_db.close = AsyncMock()
            mock_db_cls.return_value = mock_db
            mock_get_broker.return_value = (mock_adapter, mock_db)

            # PositionHistory.get_all_positions(account_id=...) 의 인자 검증을
            # 위해 spec 을 정확히 맞춘 AsyncMock 사용.
            mock_ph = AsyncMock()
            mock_ph.initialize = AsyncMock()
            mock_ph.get_all_positions = AsyncMock(return_value=[])
            mock_ph_cls.return_value = mock_ph

            result = runner.invoke(cli, ["broker", "reconcile", "--account", "acc-a"])

            assert result.exit_code == 0, result.output
            mock_ph.get_all_positions.assert_awaited_once_with(account_id="acc-a")
