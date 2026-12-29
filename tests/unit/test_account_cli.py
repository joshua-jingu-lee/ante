"""ante account CLI 명령어 테스트."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from ante.cli.commands.account import mask_value

# ── mask_value 단위 테스트 ──────────────────────────────


class TestMaskValue:
    """mask_value 함수 테스트."""

    def test_short_value_masked_fully(self) -> None:
        """6자 이하는 '****'로 마스킹."""
        assert mask_value("key", "abc") == "****"
        assert mask_value("key", "123456") == "****"

    def test_long_value_partial_mask(self) -> None:
        """6자 초과는 앞 4자 + '****' + 뒤 2자."""
        assert mask_value("key", "PSxxxxxxxx") == "PSxx****xx"
        assert mask_value("key", "1234567") == "1234****67"

    def test_exactly_seven_chars(self) -> None:
        """7자(경계값) 테스트."""
        assert mask_value("key", "abcdefg") == "abcd****fg"

    def test_empty_value(self) -> None:
        """빈 문자열은 6자 이하이므로 '****'."""
        assert mask_value("key", "") == "****"


# ── CLI 통합 테스트 헬퍼 ──────────────────────────────


def _make_cli():
    """테스트용 CLI 인스턴스를 생성한다 (인증 우회)."""
    from ante.cli.main import cli

    return cli


def _invoke(args: list[str]):
    """CLI를 실행하고 결과를 반환한다."""
    runner = CliRunner()
    cli = _make_cli()
    env = {"ANTE_MEMBER_TOKEN": ""}
    result = runner.invoke(cli, args, env=env, catch_exceptions=False)
    return result


# ── Account 모듈 Mock ──────────────────────────────


def _mock_account(
    account_id: str = "test",
    name: str = "테스트",
    exchange: str = "TEST",
    currency: str = "KRW",
    broker_type: str = "test",
    status: str = "active",
    trading_mode: str = "virtual",
    credentials: dict | None = None,
):
    """테스트용 Account mock 객체."""
    from decimal import Decimal

    from ante.account.models import Account, AccountStatus, TradingMode

    return Account(
        account_id=account_id,
        name=name,
        exchange=exchange,
        currency=currency,
        broker_type=broker_type,
        status=AccountStatus(status),
        trading_mode=TradingMode(trading_mode),
        credentials=credentials or {},
        buy_commission_rate=Decimal("0.00015"),
        sell_commission_rate=Decimal("0.00195"),
    )


@pytest.fixture
def mock_account_service():
    """AccountService mock을 patch하는 fixture.

    #1856: ``_create_account_service`` 가 async context manager 로 전환됐다.
    fake factory 도 ``@asynccontextmanager`` + ``ctx`` 인자로 정렬한다.
    """
    from contextlib import asynccontextmanager

    svc = AsyncMock()

    @asynccontextmanager
    async def _create_service(ctx=None):  # noqa: ANN001, ANN202
        yield svc

    with patch(
        "ante.cli.commands.account._create_account_service", new=_create_service
    ):
        yield svc


@pytest.fixture(autouse=True)
def bypass_auth():
    """인증을 우회한다."""
    from ante.member.models import Member, MemberRole, MemberStatus, MemberType

    mock_member = Member(
        member_id="tester",
        name="테스터",
        type=MemberType.HUMAN,
        role=MemberRole.MASTER,
        status=MemberStatus.ACTIVE,
        scopes=[],
    )
    with patch(
        "ante.cli.main.authenticate_member",
        side_effect=lambda ctx: ctx.obj.update({"member": mock_member}),
    ):
        yield


# ── account list 테스트 ──────────────────────────────


class TestAccountList:
    """ante account list 테스트."""

    def test_list_empty(self, mock_account_service: AsyncMock) -> None:
        """계좌가 없으면 빈 목록 메시지."""
        mock_account_service.list.return_value = []
        result = _invoke(["account", "list"])
        assert result.exit_code == 0
        assert "등록된 계좌가 없습니다" in result.output

    def test_list_text_format(self, mock_account_service: AsyncMock) -> None:
        """텍스트 모드로 계좌 목록 출력."""
        mock_account_service.list.return_value = [
            _mock_account("test", "테스트", "TEST", "KRW", "test"),
            _mock_account("domestic", "국내 주식", "KRX", "KRW", "kis-domestic"),
        ]
        result = _invoke(["account", "list"])
        assert result.exit_code == 0
        assert "test" in result.output
        assert "domestic" in result.output

    def test_list_json_format(self, mock_account_service: AsyncMock) -> None:
        """JSON 모드로 계좌 목록 출력."""
        mock_account_service.list.return_value = [
            _mock_account("test", "테스트", "TEST", "KRW", "test"),
        ]
        result = _invoke(["--format", "json", "account", "list"])
        assert result.exit_code == 0
        data = json.loads(result.output)["data"]
        assert "accounts" in data
        assert len(data["accounts"]) == 1
        assert data["accounts"][0]["account_id"] == "test"

    def test_list_with_status_filter(self, mock_account_service: AsyncMock) -> None:
        """--status 필터로 목록 조회."""
        mock_account_service.list.return_value = [
            _mock_account("test", "테스트", status="suspended"),
        ]
        result = _invoke(["account", "list", "--status", "suspended"])
        assert result.exit_code == 0

    def test_account_list_invalid_status_rejected_before_db(self) -> None:
        """invalid `--status`는 `_create_account_service` 호출 전 차단된다 (#1462).

        AccountStatus enum (SSOT)에 없는 status 값이 들어오면 preflight가
        `ACCOUNT_INVALID_STATUS` 구조화 에러로 종료시키며, DB 접속을 위한
        `_create_account_service`는 호출되지 않아야 한다.
        """
        mock_create = AsyncMock()
        with patch(
            "ante.cli.commands.account._create_account_service",
            new=mock_create,
        ):
            result = _invoke(
                [
                    "--format",
                    "json",
                    "account",
                    "list",
                    "--status",
                    "sample_invalid_status",
                ]
            )
        assert result.exit_code == 1
        data = json.loads(result.output.strip())
        assert data["status"] == "error"
        assert data["code"] == "ACCOUNT_INVALID_STATUS"
        assert "sample_invalid_status" in data["message"]
        assert "Traceback" not in result.output
        mock_create.assert_not_called()

    def test_account_list_valid_status_still_works(
        self, mock_account_service: AsyncMock
    ) -> None:
        """valid `--status` 입력은 회귀 없이 정상 동작한다 (#1462).

        ACTIVE / SUSPENDED / DELETED 세 가지 valid 값 모두 preflight를 통과하고
        AccountService.list가 enum 값으로 호출된다.
        """
        from ante.account.models import AccountStatus

        mock_account_service.list.return_value = []
        for valid in ("active", "suspended", "deleted"):
            mock_account_service.list.reset_mock()
            result = _invoke(["account", "list", "--status", valid])
            assert result.exit_code == 0, result.output
            mock_account_service.list.assert_called_once_with(
                status=AccountStatus(valid),
            )


# ── account info 테스트 ──────────────────────────────


class TestAccountInfo:
    """ante account info 테스트."""

    def test_info_text_format(self, mock_account_service: AsyncMock) -> None:
        """텍스트 모드로 계좌 상세 출력."""
        mock_account_service.get.return_value = _mock_account(
            "domestic", "국내 주식", "KRX", "KRW", "kis-domestic"
        )
        result = _invoke(["account", "info", "domestic"])
        assert result.exit_code == 0
        assert "국내 주식" in result.output
        assert "KRX" in result.output

    def test_info_json_format(self, mock_account_service: AsyncMock) -> None:
        """JSON 모드로 계좌 상세 출력."""
        mock_account_service.get.return_value = _mock_account(
            "domestic", "국내 주식", "KRX", "KRW", "kis-domestic"
        )
        result = _invoke(["--format", "json", "account", "info", "domestic"])
        assert result.exit_code == 0
        data = json.loads(result.output)["data"]
        assert data["account_id"] == "domestic"
        assert data["exchange"] == "KRX"

    def test_info_not_found(self, mock_account_service: AsyncMock) -> None:
        """존재하지 않는 계좌 조회."""
        from ante.account.errors import AccountNotFoundError

        mock_account_service.get.side_effect = AccountNotFoundError("not found")
        result = _invoke(["account", "info", "nope"])
        assert result.exit_code == 1


# ── account credentials 마스킹 테스트 ──────────────────


class TestAccountCredentials:
    """ante account credentials 테스트."""

    def test_credentials_masking(self, mock_account_service: AsyncMock) -> None:
        """인증 정보가 마스킹되어 출력된다."""
        mock_account_service.get.return_value = _mock_account(
            "domestic",
            credentials={
                "app_key": "PSxxxxxxxx",
                "app_secret": "abcdefghij1234567890abcdefghij12",
                "account_no": "50123456-01",
            },
        )
        result = _invoke(["account", "credentials", "domestic"])
        assert result.exit_code == 0
        assert "PSxx****xx" in result.output
        assert "abcd****12" in result.output
        assert "5012****01" in result.output

    def test_credentials_json_format(self, mock_account_service: AsyncMock) -> None:
        """JSON 모드로 마스킹된 인증 정보 출력."""
        mock_account_service.get.return_value = _mock_account(
            "domestic",
            credentials={"app_key": "PSxxxxxxxx"},
        )
        result = _invoke(["--format", "json", "account", "credentials", "domestic"])
        assert result.exit_code == 0
        data = json.loads(result.output)["data"]
        assert data["credentials"]["app_key"] == "PSxx****xx"

    def test_credentials_empty(self, mock_account_service: AsyncMock) -> None:
        """인증 정보가 없는 계좌."""
        mock_account_service.get.return_value = _mock_account("test", credentials={})
        result = _invoke(["account", "credentials", "test"])
        assert result.exit_code == 0
        assert "등록된 인증 정보가 없습니다" in result.output


# ── active runtime guard 헬퍼 ──────────────────────────────


@pytest.fixture
def offline_runtime():
    """active runtime이 없는 상태(PID 파일 부재)를 모사한다.

    cold-path 명령이 active runtime guard를 통과하도록 read_pid_file이
    None을 반환하게 하고, 보강 socket guard가 호출되어도 안전하도록
    get_socket_path가 존재하지 않는 임시 경로를 반환하게 한다.
    """
    with (
        patch("ante.main.read_pid_file", return_value=None),
        patch(
            "ante.cli.commands.ipc_helpers.get_socket_path",
            return_value="/tmp/__ante_offline_runtime_test__.sock",
        ),
    ):
        yield


@pytest.fixture
def active_runtime():
    """active runtime(PID alive + socket present)을 모사한다."""
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(
        prefix="ante_active_runtime_", suffix=".sock"
    ) as f:
        socket_path = f.name
        # 파일이 존재하는 상태로 patches 적용
        with (
            patch("ante.main.read_pid_file", return_value=12345),
            patch(
                "ante.cli.commands.account.os.kill",
                return_value=None,
            ),
            patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value=socket_path,
            ),
        ):
            assert Path(socket_path).exists()
            yield


# ── account create 비대화형 테스트 ──────────────────

# 비대화형 입력 계약 SSOT: docs/specs/cli/02-design-decisions.md
# (비대화형 입력 계약 — CLI Non-Interactive Input Contract).


def _create_args_test_broker(
    *,
    account_id: str = "test2",
    name: str = "테스트2",
    trading_mode: str = "virtual",
    extra: list[str] | None = None,
) -> list[str]:
    """``broker-type=test``용 표준 비대화형 인자 세트.

    test broker preset은 ``required_credentials=["app_key", "app_secret"]``이므로
    두 credential을 ``--credential``로 직접 제공한다.
    """
    args = [
        "account",
        "create",
        "--broker-type",
        "test",
        "--account-id",
        account_id,
        "--name",
        name,
        "--trading-mode",
        trading_mode,
        "--credential",
        "app_key=K",
        "--credential",
        "app_secret=S",
    ]
    if extra:
        args.extend(extra)
    return args


class TestAccountCreate:
    """ante account create 비대화형 테스트."""

    def test_create_with_options(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """옵션 기반 비대화형 생성이 정상 동작한다."""
        created = _mock_account("test2", "테스트2", "TEST", "KRW", "test")
        mock_account_service.create.return_value = created

        result = _invoke(_create_args_test_broker())
        assert result.exit_code == 0, result.output
        assert "생성 완료" in result.output
        mock_account_service.create.assert_called_once()

    def test_create_market_buffer_default_uses_preset(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """``--market-order-reserve-buffer-rate`` 누락 시 BrokerPreset 기본값을
        그대로 사용한다 (test broker → 0; #1333).
        """
        from decimal import Decimal

        created = _mock_account("test2", "테스트2", "TEST", "KRW", "test")
        mock_account_service.create.return_value = created

        result = _invoke(_create_args_test_broker())
        assert result.exit_code == 0, result.output
        new_account = mock_account_service.create.call_args.args[0]
        assert new_account.market_order_reserve_buffer_rate == Decimal("0")

    def test_create_market_buffer_explicit_decimal_conversion(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """명시한 ``--market-order-reserve-buffer-rate`` 값이 ``Decimal(str(...))``
        로 변환되어 Account 에 전달된다 (#1333).
        """
        from decimal import Decimal

        created = _mock_account("test2", "테스트2", "TEST", "KRW", "test")
        mock_account_service.create.return_value = created

        result = _invoke(
            _create_args_test_broker(
                extra=["--market-order-reserve-buffer-rate", "0.0075"]
            )
        )
        assert result.exit_code == 0, result.output
        new_account = mock_account_service.create.call_args.args[0]
        # ``Decimal(str(0.0075))`` 는 정확히 ``Decimal("0.0075")``.
        assert new_account.market_order_reserve_buffer_rate == Decimal("0.0075")
        assert isinstance(new_account.market_order_reserve_buffer_rate, Decimal)

    def test_create_json_output(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """--format json 출력이 success 페이로드를 포함한다."""
        created = _mock_account("test2", "테스트2", "TEST", "KRW", "test")
        mock_account_service.create.return_value = created

        result = _invoke(_create_args_test_broker(extra=["--format", "json"]))
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["status"] == "ok"
        assert data["data"]["account_id"] == "test2"
        assert data["data"]["broker_type"] == "test"

    def test_create_blocked_when_active_runtime(
        self, mock_account_service: AsyncMock, active_runtime
    ) -> None:
        """active runtime이 있으면 cold-path가 차단된다."""
        result = _invoke(_create_args_test_broker())
        assert result.exit_code == 1
        assert "ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER" in result.output
        mock_account_service.create.assert_not_called()

    def test_create_blocked_when_pid_signal_permission_denied(
        self, mock_account_service: AsyncMock, tmp_path, monkeypatch
    ) -> None:
        """PID 신호 확인이 권한 오류를 내면 실행 중으로 보고 차단한다."""
        import errno

        run_dir = tmp_path / "run"
        run_dir.mkdir()
        (run_dir / "ante.pid").write_text("2147483646")
        (run_dir / "ante.sock").write_text("")
        monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path))
        with patch(
            "ante.cli.commands.account.os.kill",
            side_effect=PermissionError(errno.EPERM, "Operation not permitted"),
        ) as kill:
            result = _invoke(_create_args_test_broker())
        assert result.exit_code == 1
        assert "ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER" in result.output
        kill.assert_called_once_with(2147483646, 0)
        mock_account_service.create.assert_not_called()

    def test_create_offline_succeeds(self, mock_account_service: AsyncMock) -> None:
        """PID 파일 부재(offline) 시 guard 통과."""
        created = _mock_account("test2", "테스트2", "TEST", "KRW", "test")
        mock_account_service.create.return_value = created

        with (
            patch("ante.main.read_pid_file", return_value=None),
            patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value="/tmp/__ante_does_not_exist__.sock",
            ),
        ):
            result = _invoke(_create_args_test_broker())
        assert result.exit_code == 0, result.output
        mock_account_service.create.assert_called_once()

    def test_create_offline_when_pid_alive_but_socket_absent(
        self, mock_account_service: AsyncMock
    ) -> None:
        """PID는 alive지만 socket이 부재하면 stale PID로 보고 guard 통과."""
        created = _mock_account("test2", "테스트2", "TEST", "KRW", "test")
        mock_account_service.create.return_value = created

        with (
            patch("ante.main.read_pid_file", return_value=12345),
            patch(
                "ante.cli.commands.account.os.kill",
                return_value=None,
            ),
            patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value="/tmp/__ante_no_such_socket_xxx__.sock",
            ),
        ):
            result = _invoke(_create_args_test_broker())
        assert result.exit_code == 0, result.output
        mock_account_service.create.assert_called_once()

    def test_create_missing_broker_type(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """필수 옵션 ``--broker-type`` 누락 시 즉시 에러로 종료한다."""
        result = _invoke(
            [
                "account",
                "create",
                "--account-id",
                "x",
                "--name",
                "X",
                "--trading-mode",
                "virtual",
                "--credential",
                "app_key=K",
                "--credential",
                "app_secret=S",
            ]
        )
        assert result.exit_code == 1
        assert "CLI_MISSING_REQUIRED_INPUT" in result.output
        assert "--broker-type" in result.output
        mock_account_service.create.assert_not_called()

    def test_create_missing_required_credential(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """``required_credentials``에 정의된 key 누락 시 명시적 에러."""
        result = _invoke(
            [
                "account",
                "create",
                "--broker-type",
                "test",
                "--account-id",
                "test2",
                "--name",
                "테스트2",
                "--trading-mode",
                "virtual",
                "--credential",
                "app_key=K",
                # app_secret 누락
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_MISSING_REQUIRED_CREDENTIAL" in result.output
        assert "app_secret" in result.output
        mock_account_service.create.assert_not_called()

    def test_create_unknown_credential_key(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """``required_credentials`` 외 key는 ``ACCOUNT_UNKNOWN_CREDENTIAL_KEY``."""
        result = _invoke(
            [
                "account",
                "create",
                "--broker-type",
                "test",
                "--account-id",
                "test2",
                "--name",
                "테스트2",
                "--trading-mode",
                "virtual",
                "--credential",
                "app_key=K",
                "--credential",
                "app_secret=S",
                "--credential",
                "extra_key=X",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_UNKNOWN_CREDENTIAL_KEY" in result.output
        mock_account_service.create.assert_not_called()

    def test_create_duplicate_credential_key_across_channels(
        self, mock_account_service: AsyncMock, offline_runtime, monkeypatch
    ) -> None:
        """같은 key를 두 채널로 입력하면 ``ACCOUNT_DUPLICATE_CREDENTIAL_KEY``."""
        monkeypatch.setenv("TEST_APP_SECRET_ENV", "S")
        result = _invoke(
            [
                "account",
                "create",
                "--broker-type",
                "test",
                "--account-id",
                "test2",
                "--name",
                "테스트2",
                "--trading-mode",
                "virtual",
                "--credential",
                "app_key=K",
                "--credential",
                "app_secret=S1",
                "--credential-env",
                "app_secret=TEST_APP_SECRET_ENV",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_DUPLICATE_CREDENTIAL_KEY" in result.output
        mock_account_service.create.assert_not_called()

    def test_create_credential_env_not_set(
        self, mock_account_service: AsyncMock, offline_runtime, monkeypatch
    ) -> None:
        """``--credential-env``이 참조한 환경변수가 없으면 명시적 에러."""
        monkeypatch.delenv("TEST_NO_SUCH_ENV", raising=False)
        result = _invoke(
            [
                "account",
                "create",
                "--broker-type",
                "test",
                "--account-id",
                "test2",
                "--name",
                "테스트2",
                "--trading-mode",
                "virtual",
                "--credential",
                "app_key=K",
                "--credential-env",
                "app_secret=TEST_NO_SUCH_ENV",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_CREDENTIAL_ENV_NOT_SET" in result.output
        mock_account_service.create.assert_not_called()

    def test_create_credential_env_blank(
        self, mock_account_service: AsyncMock, offline_runtime, monkeypatch
    ) -> None:
        """``--credential-env`` 환경변수 값이 공란이면 명시적 에러."""
        monkeypatch.setenv("TEST_BLANK_ENV", "")
        result = _invoke(
            [
                "account",
                "create",
                "--broker-type",
                "test",
                "--account-id",
                "test2",
                "--name",
                "테스트2",
                "--trading-mode",
                "virtual",
                "--credential",
                "app_key=K",
                "--credential-env",
                "app_secret=TEST_BLANK_ENV",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_CREDENTIAL_ENV_NOT_SET" in result.output
        mock_account_service.create.assert_not_called()

    def test_create_credential_file(
        self, mock_account_service: AsyncMock, offline_runtime, tmp_path
    ) -> None:
        """``--credential-file`` 경로의 파일을 읽어 credential로 사용한다."""
        secret_path = tmp_path / "secret.txt"
        secret_path.write_text("FILE_SECRET\n", encoding="utf-8")

        created = _mock_account("test2", "테스트2", "TEST", "KRW", "test")
        mock_account_service.create.return_value = created

        result = _invoke(
            [
                "account",
                "create",
                "--broker-type",
                "test",
                "--account-id",
                "test2",
                "--name",
                "테스트2",
                "--trading-mode",
                "virtual",
                "--credential",
                "app_key=K",
                "--credential-file",
                f"app_secret={secret_path}",
            ]
        )
        assert result.exit_code == 0, result.output
        mock_account_service.create.assert_called_once()
        # service.create에 전달된 Account의 credentials 검증
        account_arg = mock_account_service.create.call_args[0][0]
        assert account_arg.credentials == {"app_key": "K", "app_secret": "FILE_SECRET"}

    def test_create_credential_file_strips_only_trailing_newlines(
        self, real_account_db, offline_runtime, tmp_path
    ) -> None:
        """credential 파일 값은 끝의 개행만 지우고 앞뒤 공백·탭은 그대로 저장한다."""
        import asyncio

        secret_path = tmp_path / "secret.txt"
        secret_path.write_bytes(b"  FILE SECRET\t\r\n")

        result = _invoke(
            [
                "--config-dir",
                str(tmp_path),
                "--format",
                "json",
                "account",
                "create",
                "--broker-type",
                "test",
                "--account-id",
                "test2",
                "--name",
                "테스트2",
                "--trading-mode",
                "virtual",
                "--credential",
                "app_key=K",
                "--credential-file",
                f"app_secret={secret_path}",
            ]
        )

        async def _load():
            async with real_account_db() as svc:
                return await svc.get("test2")

        account = asyncio.run(_load())
        assert account.credentials == {
            "app_key": "K",
            "app_secret": "  FILE SECRET\t",
        }, result.output

    def test_create_credential_file_not_found(
        self, mock_account_service: AsyncMock, offline_runtime, tmp_path
    ) -> None:
        """credential-file 경로가 부재하면 ACCOUNT_CREDENTIAL_FILE_NOT_FOUND."""
        missing = tmp_path / "nonexistent.txt"
        result = _invoke(
            [
                "account",
                "create",
                "--broker-type",
                "test",
                "--account-id",
                "test2",
                "--name",
                "테스트2",
                "--trading-mode",
                "virtual",
                "--credential",
                "app_key=K",
                "--credential-file",
                f"app_secret={missing}",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_CREDENTIAL_FILE_NOT_FOUND" in result.output
        mock_account_service.create.assert_not_called()

    def test_create_kis_with_env_and_broker_config(
        self, mock_account_service: AsyncMock, offline_runtime, monkeypatch
    ) -> None:
        """KIS 계좌: env credential + ``--broker-config is_paper=true``."""
        monkeypatch.setenv("ANTE_KIS_APP_KEY", "K")
        monkeypatch.setenv("ANTE_KIS_APP_SECRET", "S")
        monkeypatch.setenv("ANTE_KIS_ACCOUNT_NO", "5012XXXX-01")

        created = _mock_account("domestic", "국내 주식", "KRX", "KRW", "kis-domestic")
        mock_account_service.create.return_value = created

        result = _invoke(
            [
                "account",
                "create",
                "--broker-type",
                "kis-domestic",
                "--account-id",
                "domestic",
                "--name",
                "국내 주식",
                "--trading-mode",
                "virtual",
                "--credential-env",
                "app_key=ANTE_KIS_APP_KEY",
                "--credential-env",
                "app_secret=ANTE_KIS_APP_SECRET",
                "--credential-env",
                "account_no=ANTE_KIS_ACCOUNT_NO",
                "--broker-config",
                "is_paper=true",
            ]
        )
        assert result.exit_code == 0, result.output
        account_arg = mock_account_service.create.call_args[0][0]
        assert account_arg.credentials == {
            "app_key": "K",
            "app_secret": "S",
            "account_no": "5012XXXX-01",
        }
        assert account_arg.broker_config == {"is_paper": True}

    def test_create_unknown_broker_type(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """``BROKER_REGISTRY`` 미등록 broker_type은 입력 단계에서 거부한다."""
        # #1724: account-id ingress 검증이 _validate_broker_type 직전에 배치되어,
        # invalid pattern (``"x"`` 1자)은 broker_type 검증에 도달하기 전에 먼저
        # 거부된다. 본 테스트의 의도는 broker_type 거부이므로 account_id는 valid
        # 패턴을 사용한다.
        result = _invoke(
            [
                "account",
                "create",
                "--broker-type",
                "no-such-broker",
                "--account-id",
                "valid-x",
                "--name",
                "X",
                "--trading-mode",
                "virtual",
                "--credential",
                "app_key=K",
                "--credential",
                "app_secret=S",
            ]
        )
        assert result.exit_code == 1
        assert "no-such-broker" in result.output
        mock_account_service.create.assert_not_called()

    def test_create_rejects_empty_direct_credential(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """직접 채널 ``--credential KEY=`` (빈 값)은 env/file과 일관되게 거부한다.

        Codex P2-2: env 채널은 ``ACCOUNT_CREDENTIAL_ENV_NOT_SET``, file 채널은
        ``ACCOUNT_CREDENTIAL_FILE_NOT_FOUND``로 빈 값을 거부하지만, 직접
        채널은 빈 문자열을 그대로 통과시켜 unusable 계좌가 만들어질 위험이
        있었다. broker adapter 인증에 사용할 수 없는 빈 값은
        ``ACCOUNT_MISSING_REQUIRED_CREDENTIAL``로 즉시 실패한다.
        """
        result = _invoke(
            [
                "account",
                "create",
                "--broker-type",
                "test",
                "--account-id",
                "test2",
                "--name",
                "테스트2",
                "--trading-mode",
                "virtual",
                "--credential",
                "app_key=",  # 빈 값
                "--credential",
                "app_secret=S",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_MISSING_REQUIRED_CREDENTIAL" in result.output
        assert "app_key" in result.output
        mock_account_service.create.assert_not_called()

    def test_create_broker_config_decimal_stored_as_float(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """``--broker-config retry_seconds=1.5`` 같은 소수는 ``float``로 저장한다.

        Codex P2-3: 이전 구현은 ``Decimal(text)`` 검증 후 ``str(text)``를 반환하여
        broker_config에 string이 저장됐다. KIS adapter는
        ``config.get("retry.backoff_base_seconds", DEFAULT)``처럼 numeric 값을
        직접 소비하므로(`src/ante/broker/kis.py`), 문자열 저장은 후속 산술
        연산에서 ``TypeError``를 유발한다. 또한 ``Account.broker_config``는
        ``json.dumps(...)``로 직렬화되므로 ``Decimal``은 JSON serializable이
        아니다 — ``float``로 변환해야 한다.
        """
        created = _mock_account("test2", "테스트2", "TEST", "KRW", "test")
        mock_account_service.create.return_value = created

        result = _invoke(
            [
                "account",
                "create",
                "--broker-type",
                "test",
                "--account-id",
                "test2",
                "--name",
                "테스트2",
                "--trading-mode",
                "virtual",
                "--credential",
                "app_key=K",
                "--credential",
                "app_secret=S",
                "--broker-config",
                "retry_seconds=1.5",
                "--broker-config",
                "commission_rate=0.00015",
            ]
        )
        assert result.exit_code == 0, result.output
        account_arg = mock_account_service.create.call_args[0][0]
        assert account_arg.broker_config == {
            "retry_seconds": 1.5,
            "commission_rate": 0.00015,
        }
        # 값이 float native 타입인지 명시적으로 확인 (str/Decimal 회귀 방지)
        assert isinstance(account_arg.broker_config["retry_seconds"], float)
        assert isinstance(account_arg.broker_config["commission_rate"], float)


# ── account suspend/activate/delete 테스트 ──────────


class TestAccountStateTransitions:
    """계좌 상태 전이 커맨드 테스트."""

    def test_suspend(self) -> None:
        """계좌 정지 (IPC 전환)."""
        mock_response = {"id": "t", "status": "ok", "result": {}}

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
                result = _invoke(["account", "suspend", "domestic"])

        assert result.exit_code == 0
        assert "정지 완료" in result.output
        mock_client.send.assert_called_once()

    def test_activate(self) -> None:
        """계좌 활성화 (IPC 전환)."""
        mock_response = {"id": "t", "status": "ok", "result": {}}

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
                result = _invoke(["account", "activate", "domestic"])

        assert result.exit_code == 0
        assert "활성화 완료" in result.output
        mock_client.send.assert_called_once()

    def test_delete_with_yes(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """계좌 삭제 (--yes 옵션, cold-path direct service 호출)."""
        mock_account_service.delete.return_value = None

        result = _invoke(["account", "delete", "domestic", "--yes"])

        assert result.exit_code == 0
        assert "삭제 완료" in result.output
        mock_account_service.delete.assert_called_once()

    def test_delete_without_yes_requires_confirmation(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """``--yes`` 없이 호출하면 prompt 없이 ``CLI_CONFIRMATION_REQUIRED``로 실패한다.

        SSOT: ante.contracts.cli_registry.CONFIRMATION_REQUIRED_PATHS.
        """
        result = _invoke(["account", "delete", "domestic"])
        assert result.exit_code == 1
        assert "CLI_CONFIRMATION_REQUIRED" in result.output
        mock_account_service.delete.assert_not_called()

    def test_delete_blocked_when_active_runtime(
        self, mock_account_service: AsyncMock, active_runtime
    ) -> None:
        """active runtime이 있으면 cold-path delete가 차단된다."""
        result = _invoke(["account", "delete", "domestic", "--yes"])
        assert result.exit_code == 1
        assert "ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER" in result.output
        mock_account_service.delete.assert_not_called()

    def test_delete_offline_succeeds(self, mock_account_service: AsyncMock) -> None:
        """PID 파일 부재(offline) 시 guard 통과 후 delete 호출."""
        mock_account_service.delete.return_value = None
        with (
            patch("ante.main.read_pid_file", return_value=None),
            patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value="/tmp/__ante_does_not_exist_del__.sock",
            ),
        ):
            result = _invoke(["account", "delete", "domestic", "--yes"])
        assert result.exit_code == 0
        mock_account_service.delete.assert_called_once()

    def test_delete_offline_when_pid_alive_but_socket_absent(
        self, mock_account_service: AsyncMock
    ) -> None:
        """PID alive지만 socket 부재면 stale PID로 보고 guard 통과."""
        mock_account_service.delete.return_value = None
        with (
            patch("ante.main.read_pid_file", return_value=12345),
            patch("ante.cli.commands.account.os.kill", return_value=None),
            patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value="/tmp/__ante_no_socket_del_xxx__.sock",
            ),
        ):
            result = _invoke(["account", "delete", "domestic", "--yes"])
        assert result.exit_code == 0
        mock_account_service.delete.assert_called_once()

    def test_delete_blocks_when_active_bots_present(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """non-deleted 봇이 있는 계좌의 delete는 명확한 메시지로 차단된다."""
        from ante.account.errors import AccountHasActiveBotsError

        mock_account_service.delete.side_effect = AccountHasActiveBotsError(
            account_id="domestic",
            bot_count=2,
        )

        result = _invoke(["account", "delete", "domestic", "--yes"])

        assert result.exit_code == 1
        assert "domestic" in result.output
        # bot_count 또는 명확한 메시지가 사용자에게 노출되어야 한다
        assert "봇" in result.output or "bot" in result.output.lower()
        mock_account_service.delete.assert_called_once()


# ── account set-credentials cold-path guard 테스트 ──────


def _kis_account_for_setcred() -> Any:
    """KIS 계좌 mock (set-credentials 테스트용)."""
    from decimal import Decimal

    from ante.account.models import Account, AccountStatus, TradingMode

    return Account(
        account_id="domestic",
        name="국내",
        exchange="KRX",
        currency="KRW",
        broker_type="kis-domestic",
        status=AccountStatus.ACTIVE,
        trading_mode=TradingMode.VIRTUAL,
        credentials={},
        buy_commission_rate=Decimal("0.00015"),
        sell_commission_rate=Decimal("0.00195"),
    )


class TestAccountSetCredentialsRuntimeGuard:
    """ante account set-credentials cold-path active runtime guard."""

    def test_set_credentials_blocked_when_active_runtime(
        self, mock_account_service: AsyncMock, active_runtime
    ) -> None:
        """active runtime이 있으면 cold-path set-credentials가 차단된다."""
        result = _invoke(
            [
                "account",
                "set-credentials",
                "domestic",
                "--credential",
                "app_key=k",
                "--credential",
                "app_secret=s",
                "--credential",
                "account_no=5012XXXX-01",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER" in result.output
        mock_account_service.update.assert_not_called()

    def test_set_credentials_offline_succeeds(
        self, mock_account_service: AsyncMock
    ) -> None:
        """PID 파일 부재(offline) 시 guard 통과 후 update 호출."""
        mock_account_service.get.return_value = _kis_account_for_setcred()
        mock_account_service.update.return_value = None

        with (
            patch("ante.main.read_pid_file", return_value=None),
            patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value="/tmp/__ante_offline_setc__.sock",
            ),
        ):
            result = _invoke(
                [
                    "account",
                    "set-credentials",
                    "domestic",
                    "--credential",
                    "app_key=k",
                    "--credential",
                    "app_secret=s",
                    "--credential",
                    "account_no=5012XXXX-01",
                ]
            )
        assert result.exit_code == 0, result.output
        mock_account_service.update.assert_called_once()
        creds = mock_account_service.update.call_args.kwargs["credentials"]
        assert creds == {
            "app_key": "k",
            "app_secret": "s",
            "account_no": "5012XXXX-01",
        }

    def test_set_credentials_offline_when_pid_alive_but_socket_absent(
        self, mock_account_service: AsyncMock
    ) -> None:
        """PID alive지만 socket 부재면 stale PID로 보고 guard 통과."""
        mock_account_service.get.return_value = _kis_account_for_setcred()
        mock_account_service.update.return_value = None

        with (
            patch("ante.main.read_pid_file", return_value=12345),
            patch("ante.cli.commands.account.os.kill", return_value=None),
            patch(
                "ante.cli.commands.ipc_helpers.get_socket_path",
                return_value="/tmp/__ante_no_socket_setc_xxx__.sock",
            ),
        ):
            result = _invoke(
                [
                    "account",
                    "set-credentials",
                    "domestic",
                    "--credential",
                    "app_key=k",
                    "--credential",
                    "app_secret=s",
                    "--credential",
                    "account_no=5012XXXX-01",
                ]
            )
        assert result.exit_code == 0, result.output
        mock_account_service.update.assert_called_once()


class TestAccountSetCredentialsContract:
    """``account set-credentials`` 비대화형 입력 계약 검증."""

    def test_no_options_fails_without_prompt(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """credential 옵션이 하나도 없으면 prompt 없이 즉시 실패."""
        mock_account_service.get.return_value = _kis_account_for_setcred()

        result = _invoke(["account", "set-credentials", "domestic"])
        assert result.exit_code == 1
        assert "ACCOUNT_MISSING_REQUIRED_CREDENTIAL" in result.output
        mock_account_service.update.assert_not_called()

    def test_partial_credentials_rejected(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """KIS preset의 required_credentials 일부만 제공하면 실패."""
        mock_account_service.get.return_value = _kis_account_for_setcred()

        result = _invoke(
            [
                "account",
                "set-credentials",
                "domestic",
                "--credential",
                "app_key=k",
                "--credential",
                "app_secret=s",
                # account_no 누락
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_MISSING_REQUIRED_CREDENTIAL" in result.output
        assert "account_no" in result.output
        mock_account_service.update.assert_not_called()

    def test_unknown_credential_key_rejected(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """required_credentials 외 key는 ``ACCOUNT_UNKNOWN_CREDENTIAL_KEY``."""
        mock_account_service.get.return_value = _kis_account_for_setcred()

        result = _invoke(
            [
                "account",
                "set-credentials",
                "domestic",
                "--credential",
                "app_key=k",
                "--credential",
                "app_secret=s",
                "--credential",
                "account_no=5012XXXX-01",
                "--credential",
                "extra=X",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_UNKNOWN_CREDENTIAL_KEY" in result.output
        mock_account_service.update.assert_not_called()

    def test_duplicate_key_across_channels_rejected(
        self,
        mock_account_service: AsyncMock,
        offline_runtime,
        monkeypatch,
    ) -> None:
        """같은 key가 둘 이상 채널로 들어오면 ``ACCOUNT_DUPLICATE_CREDENTIAL_KEY``."""
        mock_account_service.get.return_value = _kis_account_for_setcred()

        monkeypatch.setenv("KIS_APP_SECRET", "S")
        result = _invoke(
            [
                "account",
                "set-credentials",
                "domestic",
                "--credential",
                "app_key=k",
                "--credential",
                "app_secret=s1",
                "--credential-env",
                "app_secret=KIS_APP_SECRET",
                "--credential",
                "account_no=5012XXXX-01",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_DUPLICATE_CREDENTIAL_KEY" in result.output
        mock_account_service.update.assert_not_called()

    def test_env_and_file_resolution(
        self,
        mock_account_service: AsyncMock,
        offline_runtime,
        monkeypatch,
        tmp_path,
    ) -> None:
        """env + file + direct 채널을 합쳐 update에 그대로 전달한다."""
        mock_account_service.get.return_value = _kis_account_for_setcred()
        mock_account_service.update.return_value = None

        monkeypatch.setenv("KIS_APP_KEY", "ENV_KEY")
        secret_path = tmp_path / "kis_secret.txt"
        secret_path.write_text("FILE_SECRET\n", encoding="utf-8")

        result = _invoke(
            [
                "account",
                "set-credentials",
                "domestic",
                "--credential-env",
                "app_key=KIS_APP_KEY",
                "--credential-file",
                f"app_secret={secret_path}",
                "--credential",
                "account_no=5012XXXX-01",
            ]
        )
        assert result.exit_code == 0, result.output
        creds = mock_account_service.update.call_args.kwargs["credentials"]
        assert creds == {
            "app_key": "ENV_KEY",
            "app_secret": "FILE_SECRET",
            "account_no": "5012XXXX-01",
        }


# ── account repair-timezone 테스트 (#1474) ──────────


class TestAccountRepairTimezone:
    """``ante account repair-timezone`` (cold-path) 회귀 테스트."""

    def test_account_repair_timezone_cold_path_success(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """cold-path 에서 valid 입력 → exit 0 + structured success (#1474)."""
        from decimal import Decimal

        from ante.account.models import Account, AccountStatus, TradingMode

        repaired = Account(
            account_id="legacy-tz",
            name="레거시",
            exchange="TEST",
            currency="KRW",
            timezone="Asia/Tokyo",
            timezone_invalid=False,
            broker_type="test",
            status=AccountStatus.ACTIVE,
            trading_mode=TradingMode.VIRTUAL,
            credentials={"app_key": "k", "app_secret": "s"},
            buy_commission_rate=Decimal("0"),
            sell_commission_rate=Decimal("0"),
        )
        mock_account_service.repair_timezone.return_value = repaired

        result = _invoke(
            [
                "--format",
                "json",
                "account",
                "repair-timezone",
                "legacy-tz",
                "Asia/Tokyo",
            ]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["status"] == "ok"
        assert data["data"]["code"] == "ACCOUNT_REPAIR_TIMEZONE_OK"
        assert data["data"]["account_id"] == "legacy-tz"
        assert data["data"]["timezone"] == "Asia/Tokyo"
        assert data["data"]["timezone_invalid"] is False
        mock_account_service.repair_timezone.assert_called_once_with(
            "legacy-tz", "Asia/Tokyo"
        )

    def test_account_repair_timezone_invalid_input_rejected(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """invalid IANA 입력 → exit 1 + ``ACCOUNT_INVALID_TIMEZONE`` (#1474)."""
        mock_account_service.repair_timezone.side_effect = ValueError(
            "invalid IANA timezone: 'Mars/Olympus'"
        )
        result = _invoke(
            [
                "--format",
                "json",
                "account",
                "repair-timezone",
                "legacy-tz",
                "Mars/Olympus",
            ]
        )
        assert result.exit_code == 1
        data = json.loads(result.output.strip())
        assert data["status"] == "error"
        assert data["code"] == "ACCOUNT_INVALID_TIMEZONE"
        assert "Mars/Olympus" in data["message"]

    def test_account_repair_timezone_deleted_account_code(
        self, mock_account_service: AsyncMock, offline_runtime, tmp_path
    ) -> None:
        """삭제된 계좌의 repair-timezone 은 ``ACCOUNT_ALREADY_DELETED`` 로 끝난다."""
        from ante.account.errors import AccountDeletedError

        mock_account_service.repair_timezone.side_effect = AccountDeletedError(
            "계좌 'legacy-tz'는 삭제되었습니다."
        )
        result = _invoke(
            [
                "--config-dir",
                str(tmp_path),
                "--format",
                "json",
                "account",
                "repair-timezone",
                "legacy-tz",
                "Asia/Tokyo",
            ]
        )
        mock_account_service.repair_timezone.assert_awaited_once()
        data = json.loads(result.output.strip())
        assert data["code"] == "ACCOUNT_ALREADY_DELETED"

    def test_account_repair_timezone_active_runtime_blocked(
        self, active_runtime
    ) -> None:
        """active runtime 시 cold-path guard 가 ``_create_account_service`` 호출 이전에
        차단한다 (#1474). ``account create``/``account delete`` 와 동형 패턴.
        """
        mock_create = AsyncMock()
        with patch(
            "ante.cli.commands.account._create_account_service",
            new=mock_create,
        ):
            result = _invoke(
                [
                    "account",
                    "repair-timezone",
                    "legacy-tz",
                    "Asia/Tokyo",
                ]
            )
        assert result.exit_code == 1
        assert "ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER" in result.output
        mock_create.assert_not_called()


@pytest.fixture
def real_account_db(tmp_path):
    """실제 AccountService를 임시 DB 위에 띄워 CLI에 주입한다."""
    from contextlib import asynccontextmanager

    from ante.account.service import AccountService
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus

    db_path = str(tmp_path / "accounts.db")

    @asynccontextmanager
    async def _create_service(ctx=None):  # noqa: ANN001, ANN202
        db = Database(db_path)
        await db.connect()
        try:
            svc = AccountService(db, EventBus())
            await svc.initialize()
            yield svc
        finally:
            await db.close()

    with patch(
        "ante.cli.commands.account._create_account_service", new=_create_service
    ):
        yield _create_service


def _mock_create_args(
    prices_file: str, *, trading_mode: str = "virtual", extra: list[str] | None = None
) -> list[str]:
    args = [
        "--format",
        "json",
        "account",
        "create",
        "--broker-type",
        "mock",
        "--account-id",
        "scenario",
        "--name",
        "시나리오",
        "--trading-mode",
        trading_mode,
        "--broker-config",
        f"prices_file={prices_file}",
    ]
    if extra:
        args.extend(extra)
    return args


class TestAccountCreateMockBroker:
    """``--broker-type mock`` 계좌 생성 CLI 경로."""

    @pytest.fixture
    def prices_file(self, tmp_path) -> str:
        path = tmp_path / "prices.json"
        path.write_text(json.dumps({"prices": {"000001": 72000}}), encoding="utf-8")
        return str(path)

    def test_virtual_create_succeeds_without_credentials(
        self, real_account_db, offline_runtime, prices_file: str
    ) -> None:
        import asyncio

        result = _invoke(_mock_create_args(prices_file))
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["status"] == "ok"
        assert data["data"]["broker_type"] == "mock"
        assert data["data"]["exchange"] == "TEST"

        async def _load():
            async with real_account_db() as svc:
                return await svc.get("scenario")

        account = asyncio.run(_load())
        assert account.broker_type == "mock"
        assert account.credentials == {}
        assert account.broker_config == {"prices_file": prices_file}

    def test_live_create_rejected_with_invalid_broker_type(
        self, real_account_db, offline_runtime, prices_file: str
    ) -> None:
        result = _invoke(_mock_create_args(prices_file, trading_mode="live"))
        assert result.exit_code == 1
        data = json.loads(result.output.strip())
        assert data["status"] == "error"
        assert data["code"] == "ACCOUNT_INVALID_BROKER_TYPE"
        assert "trading_mode" in data["message"]

    @pytest.mark.parametrize(
        "credential_args",
        [
            ["--credential", "app_key=K"],
            ["--credential-env", "app_key=ANTE_TEST_MOCK_CRED"],
        ],
    )
    def test_credential_input_rejected_with_unknown_key(
        self,
        real_account_db,
        offline_runtime,
        prices_file: str,
        credential_args: list[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ANTE_TEST_MOCK_CRED", "value")
        result = _invoke(_mock_create_args(prices_file, extra=credential_args))
        assert result.exit_code == 1
        data = json.loads(result.output.strip())
        assert data["status"] == "error"
        assert data["code"] == "ACCOUNT_UNKNOWN_CREDENTIAL_KEY"


# ── 출력 바이트 고정 (#2751) ──────────────────────────────

_BYTES_CASE_ARGS: dict[str, list[str]] = {
    "list_empty": ["account", "list"],
    "list_rows": ["account", "list"],
    "info": ["account", "info", "domestic"],
    "credentials_empty": ["account", "credentials", "test"],
    "credentials_rows": ["account", "credentials", "domestic"],
    "set_credentials_not_required": ["account", "set-credentials", "test"],
    "set_credentials_ok": [
        "account",
        "set-credentials",
        "test",
        "--credential",
        "app_key=K2",
        "--credential",
        "app_secret=S2",
    ],
    "create": _create_args_test_broker(),
    "delete": ["account", "delete", "domestic", "--yes"],
    "repair_timezone": ["account", "repair-timezone", "domestic", "Asia/Seoul"],
    "suspend": ["account", "suspend", "domestic"],
    "activate": ["account", "activate", "domestic"],
}


def _bytes_case_prepare(branch: str, svc: AsyncMock) -> None:
    """분기마다 AccountService mock의 반환값을 채운다."""
    if branch == "list_empty":
        svc.list.return_value = []
    elif branch == "list_rows":
        svc.list.return_value = [
            _mock_account("test", "테스트", "TEST", "KRW", "test"),
            _mock_account(
                "domestic", "국내 주식", "KRX", "KRW", "kis-domestic", "suspended"
            ),
        ]
    elif branch in ("info", "repair_timezone"):
        acct = _mock_account("domestic", "국내 주식", "KRX", "KRW", "kis-domestic")
        svc.get.return_value = acct
        svc.repair_timezone.return_value = acct
    elif branch == "credentials_empty":
        svc.get.return_value = _mock_account("test", credentials={})
    elif branch == "credentials_rows":
        svc.get.return_value = _mock_account(
            "domestic",
            credentials={"app_key": "PSxxxxxxxx", "app_secret": "secret"},
        )
    elif branch == "set_credentials_not_required":
        svc.get.return_value = _mock_account(
            "test", credentials={}, broker_type="some-future-broker"
        )
    elif branch == "set_credentials_ok":
        svc.get.return_value = _mock_account(
            "test", credentials={"app_key": "old", "app_secret": "old"}
        )
        svc.update.return_value = None
    elif branch == "create":
        svc.create.return_value = _mock_account(
            "test2", "테스트2", "TEST", "KRW", "test"
        )
    elif branch == "delete":
        svc.delete.return_value = None


def _bytes_case_invoke(branch: str, mode: str, svc: AsyncMock) -> Any:
    """분기와 모드로 CLI를 실행한다. IPC는 대역으로 둔다."""
    from contextlib import ExitStack

    _bytes_case_prepare(branch, svc)
    args = list(_BYTES_CASE_ARGS[branch])
    if mode == "json":
        args = ["--format", "json", *args]
    with ExitStack() as stack:
        mock_cls = stack.enter_context(
            patch("ante.cli.commands.ipc_helpers.IPCClient", autospec=True)
        )
        mock_client = AsyncMock()
        mock_client.send.return_value = {"id": "t", "status": "ok", "result": {}}
        mock_cls.return_value = mock_client
        if branch == "set_credentials_not_required":
            stack.enter_context(patch("ante.account.presets.BROKER_PRESETS", {}))
        return _invoke(args)


_ACCOUNT_OUTPUT_BYTES: dict[tuple[str, str], str] = {
    ("list_empty", "text"): ("등록된 계좌가 없습니다.\n"),
    ("list_empty", "json"): (
        "{\n"
        '  "status": "ok",\n'
        '  "message": "",\n'
        '  "data": {\n'
        '    "message": "등록된 계좌가 없습니다.",\n'
        '    "accounts": []\n'
        "  }\n"
        "}\n"
    ),
    ("list_rows", "text"): (
        "  account_id |         name |     exchange | "
        "    currency |  broker_type |       status\n"
        "---------------------------------------------"
        "------------------------------------------\n"
        "        test |          테스트 |         TEST | "
        "         KRW |         test |       active\n"
        "    domestic |        국내 주식 |          KRX | "
        "         KRW | kis-domestic |    suspended\n"
    ),
    ("list_rows", "json"): (
        "{\n"
        '  "status": "ok",\n'
        '  "message": "",\n'
        '  "data": {\n'
        '    "accounts": [\n'
        "      {\n"
        '        "account_id": "test",\n'
        '        "name": "테스트",\n'
        '        "exchange": "TEST",\n'
        '        "currency": "KRW",\n'
        '        "broker_type": "test",\n'
        '        "status": "active"\n'
        "      },\n"
        "      {\n"
        '        "account_id": "domestic",\n'
        '        "name": "국내 주식",\n'
        '        "exchange": "KRX",\n'
        '        "currency": "KRW",\n'
        '        "broker_type": "kis-domestic",\n'
        '        "status": "suspended"\n'
        "      }\n"
        "    ]\n"
        "  }\n"
        "}\n"
    ),
    ("info", "text"): (
        "\n"
        "계좌 정보\n"
        "-----------------------------------\n"
        "  ID            : domestic\n"
        "  이름            : 국내 주식\n"
        "  거래소           : KRX\n"
        "  통화            : KRW\n"
        "  브로커           : kis-domestic\n"
        "  거래 모드         : virtual\n"
        "  매수 수수료        : 0.015%\n"
        "  매도 수수료        : 0.195%\n"
        "  시장가 매수 버퍼     : 0.000%\n"
        "  상태            : active\n"
        "  시간대           : Asia/Seoul\n"
        "  거래 시간         : 09:00-15:30\n"
        "  생성일           : \n"
    ),
    ("info", "json"): (
        "{\n"
        '  "status": "ok",\n'
        '  "message": "",\n'
        '  "data": {\n'
        '    "account_id": "domestic",\n'
        '    "name": "국내 주식",\n'
        '    "exchange": "KRX",\n'
        '    "currency": "KRW",\n'
        '    "broker_type": "kis-domestic",\n'
        '    "trading_mode": "virtual",\n'
        '    "buy_commission_rate": "0.00015",\n'
        '    "sell_commission_rate": "0.00195",\n'
        '    "market_order_reserve_buffer_rate": "0",\n'
        '    "status": "active",\n'
        '    "timezone": "Asia/Seoul",\n'
        '    "trading_hours": "09:00-15:30",\n'
        '    "created_at": ""\n'
        "  }\n"
        "}\n"
    ),
    ("credentials_empty", "text"): ("등록된 인증 정보가 없습니다.\n"),
    ("credentials_empty", "json"): (
        "{\n"
        '  "status": "ok",\n'
        '  "message": "",\n'
        '  "data": {\n'
        '    "message": "등록된 인증 정보가 없습니다.",\n'
        '    "account_id": "test",\n'
        '    "credentials": {}\n'
        "  }\n"
        "}\n"
    ),
    ("credentials_rows", "text"): (
        "\n"
        "인증 정보 (domestic)\n"
        "-----------------------------------\n"
        "  APP_KEY       : PSxx****xx\n"
        "  APP_SECRET    : ****\n"
    ),
    ("credentials_rows", "json"): (
        "{\n"
        '  "status": "ok",\n'
        '  "message": "",\n'
        '  "data": {\n'
        '    "account_id": "domestic",\n'
        '    "credentials": {\n'
        '      "app_key": "PSxx****xx",\n'
        '      "app_secret": "****"\n'
        "    }\n"
        "  }\n"
        "}\n"
    ),
    ("set_credentials_not_required", "text"): (
        "브로커 'some-future-broker'에는 인증 정보가 필요하지 않습니다.\n"
    ),
    ("set_credentials_not_required", "json"): (
        "{\n"
        '  "status": "ok",\n'
        '  "message": "",\n'
        '  "data": {\n'
        '    "message": "브로커 \'some-future-broker\'에는 인증 '
        '정보가 필요하지 않습니다."\n'
        "  }\n"
        "}\n"
    ),
    ("set_credentials_ok", "text"): ('계좌 "test" 인증 정보 재설정 완료\n'),
    ("set_credentials_ok", "json"): (
        "{\n"
        '  "status": "ok",\n'
        '  "message": "계좌 \\"test\\" 인증 정보 재설정 완료",\n'
        '  "data": {}\n'
        "}\n"
    ),
    ("create", "text"): (
        '계좌 "test2" 생성 완료 (TEST / KRW / test)\n'
        "  매수 수수료: 0.015%\n"
        "  매도 수수료: 0.195%\n"
        "  수수료율은 서버를 멈춘 때 ante account set-commission으로 고친다\n"
    ),
    ("create", "json"): (
        "{\n"
        '  "status": "ok",\n'
        '  "message": "계좌 \\"test2\\" 생성 완료 (TEST / KRW '
        '/ test)",\n'
        '  "data": {\n'
        '    "account_id": "test2",\n'
        '    "exchange": "TEST",\n'
        '    "currency": "KRW",\n'
        '    "broker_type": "test",\n'
        '    "buy_commission_rate": "0.00015",\n'
        '    "sell_commission_rate": "0.00195"\n'
        "  }\n"
        "}\n"
    ),
    ("delete", "text"): ('계좌 "domestic" 삭제 완료\n'),
    ("delete", "json"): (
        "{\n"
        '  "status": "ok",\n'
        '  "message": "계좌 \\"domestic\\" 삭제 완료",\n'
        '  "data": {}\n'
        "}\n"
    ),
    ("repair_timezone", "text"): ('계좌 "domestic" timezone 복구 완료 (Asia/Seoul)\n'),
    ("repair_timezone", "json"): (
        "{\n"
        '  "status": "ok",\n'
        '  "message": "계좌 \\"domestic\\" timezone 복구 완료 '
        '(Asia/Seoul)",\n'
        '  "data": {\n'
        '    "code": "ACCOUNT_REPAIR_TIMEZONE_OK",\n'
        '    "account_id": "domestic",\n'
        '    "timezone": "Asia/Seoul",\n'
        '    "timezone_invalid": false\n'
        "  }\n"
        "}\n"
    ),
    ("suspend", "text"): ('계좌 "domestic" 정지 완료\n'),
    ("suspend", "json"): (
        "{\n"
        '  "status": "ok",\n'
        '  "message": "계좌 \\"domestic\\" 정지 완료",\n'
        '  "data": {}\n'
        "}\n"
    ),
    ("activate", "text"): ('계좌 "domestic" 활성화 완료\n'),
    ("activate", "json"): (
        "{\n"
        '  "status": "ok",\n'
        '  "message": "계좌 \\"domestic\\" 활성화 완료",\n'
        '  "data": {}\n'
        "}\n"
    ),
}


class TestAccountOutputBytes:
    """account 9개 명령 × 분기 × {text, json}의 출력 바이트를 고정한다 (#2751).

    비교 대상은 stdout과 stderr를 합친 ``result.output`` 이다. 출력 훅으로
    옮기는 동안 이 리터럴은 한 글자도 바뀌지 않아야 한다.
    """

    def test_cases_cover_every_branch_and_mode(self) -> None:
        assert set(_ACCOUNT_OUTPUT_BYTES) == {
            (branch, mode) for branch in _BYTES_CASE_ARGS for mode in ("text", "json")
        }
        assert len(_ACCOUNT_OUTPUT_BYTES) == 24

    @pytest.mark.parametrize(
        ("branch", "mode"),
        [(b, m) for b in _BYTES_CASE_ARGS for m in ("text", "json")],
    )
    def test_output_bytes(
        self,
        branch: str,
        mode: str,
        mock_account_service: AsyncMock,
        offline_runtime: None,
    ) -> None:
        result = _bytes_case_invoke(branch, mode, mock_account_service)
        assert result.exit_code == 0, result.output
        assert result.output == _ACCOUNT_OUTPUT_BYTES[(branch, mode)]


# ── 공백만인 credential 값의 채널별 거부 (#2825) ──────────────

_CLI_SECRET_MARK = "SECRET-MARK-2825"
_CREATE_PREFIX = [
    "account",
    "create",
    "--broker-type",
    "test",
    "--account-id",
    "test2",
    "--name",
    "테스트2",
    "--trading-mode",
    "virtual",
]


def _cli_full_output(result: Any) -> str:
    """stdout·stderr를 합친 출력 전체."""
    stderr = result.stderr if result.stderr_bytes is not None else ""
    return result.stdout + stderr + result.output


class TestWhitespaceOnlyCredentialRejected:
    """공백만인 값은 빈 값과 같은 채널별 코드로 거부하고 값을 싣지 않는다."""

    @pytest.mark.parametrize("blank", ["  ", "\t", "　"])
    def test_direct_channel(
        self, mock_account_service: AsyncMock, offline_runtime, blank: str
    ) -> None:
        """``--credential app_key=<공백>``은 ``ACCOUNT_MISSING_REQUIRED_CREDENTIAL``."""
        result = _invoke(
            [
                *_CREATE_PREFIX,
                "--credential",
                f"app_key={blank}",
                "--credential",
                f"app_secret={_CLI_SECRET_MARK}",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_MISSING_REQUIRED_CREDENTIAL" in result.output
        assert "app_key" in result.output
        assert _CLI_SECRET_MARK not in _cli_full_output(result)
        mock_account_service.create.assert_not_called()

    def test_env_channel(
        self, mock_account_service: AsyncMock, offline_runtime, monkeypatch
    ) -> None:
        """환경변수 값이 공백만이면 ``ACCOUNT_CREDENTIAL_ENV_NOT_SET``."""
        monkeypatch.setenv("TEST_WS_ONLY_ENV_2825", "  ")
        result = _invoke(
            [
                *_CREATE_PREFIX,
                "--credential",
                f"app_key={_CLI_SECRET_MARK}",
                "--credential-env",
                "app_secret=TEST_WS_ONLY_ENV_2825",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_CREDENTIAL_ENV_NOT_SET" in result.output
        assert _CLI_SECRET_MARK not in _cli_full_output(result)
        mock_account_service.create.assert_not_called()

    def test_file_channel(
        self, mock_account_service: AsyncMock, offline_runtime, tmp_path
    ) -> None:
        """파일 내용이 공백만이면 ``ACCOUNT_CREDENTIAL_FILE_NOT_FOUND``."""
        secret_path = tmp_path / "ws.txt"
        secret_path.write_text("  \n", encoding="utf-8")
        result = _invoke(
            [
                *_CREATE_PREFIX,
                "--credential",
                f"app_key={_CLI_SECRET_MARK}",
                "--credential-file",
                f"app_secret={secret_path}",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_CREDENTIAL_FILE_NOT_FOUND" in result.output
        assert "비어 있습니다" in result.output
        assert _CLI_SECRET_MARK not in _cli_full_output(result)
        mock_account_service.create.assert_not_called()

    def test_set_credentials_direct_channel(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """``set-credentials``도 같은 판정으로 거부하고 수정을 부르지 않는다."""
        mock_account_service.get.return_value = _kis_account_for_setcred()
        result = _invoke(
            [
                "account",
                "set-credentials",
                "domestic",
                "--credential",
                f"app_key={_CLI_SECRET_MARK}",
                "--credential",
                "app_secret= ",
                "--credential",
                "account_no=5012XXXX-01",
            ]
        )
        assert result.exit_code == 1
        assert "ACCOUNT_MISSING_REQUIRED_CREDENTIAL" in result.output
        assert "app_secret" in result.output
        assert _CLI_SECRET_MARK not in _cli_full_output(result)
        mock_account_service.update.assert_not_called()

    def test_surrounding_whitespace_value_passes_unchanged(
        self, mock_account_service: AsyncMock, offline_runtime
    ) -> None:
        """앞뒤 공백이 있는 값은 거부하지도 자르지도 않는다."""
        mock_account_service.create.return_value = _mock_account(
            "test2", "테스트2", "TEST", "KRW", "test"
        )
        result = _invoke(
            [
                *_CREATE_PREFIX,
                "--credential",
                "app_key= K ",
                "--credential",
                "app_secret=S",
            ]
        )
        assert result.exit_code == 0, result.output
        account_arg = mock_account_service.create.call_args[0][0]
        assert account_arg.credentials == {"app_key": " K ", "app_secret": "S"}


@pytest.mark.parametrize(
    ("empty", "rows"),
    [
        ("credentials_empty", "credentials_rows"),
    ],
)
def test_empty_json_keys_match_rows(empty: str, rows: str) -> None:
    """빈 결과의 data 키에서 안내 키 message를 빼면 행의 키와 같다 (#2795)."""
    empty_data = json.loads(_ACCOUNT_OUTPUT_BYTES[(empty, "json")])["data"]
    rows_data = json.loads(_ACCOUNT_OUTPUT_BYTES[(rows, "json")])["data"]
    assert set(empty_data) - {"message"} == set(rows_data)
