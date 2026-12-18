"""Bot CLI direct path ↔ IPC path error code equivalence lock (#1843 sub-PR 3).

본 모듈은 #1816 의 4차 migration domain (bot) 의 대표 fault 8 건이 CLI path
와 IPC envelope path 양쪽에서 **동일한 public code** 를 노출함을 lock 한다.
#1842 (account) / #1843 sub-PR 1 (member) / sub-PR 2 (approval) 의 1:1 동형
패턴.

검증 대상 fault:

- ``BotNotFoundError`` → ``BOT_NOT_FOUND`` (not_found; ``bot remove`` /
  ``bot start`` 표면, IPC envelope helper)
- ``BotAccountCredentialsNotConfigured`` → ``BOT_ACCOUNT_CREDENTIALS_NOT_CONFIGURED``
  (validation; ``bot start`` 표면 ``app_key`` preflight 거부)
- ``BotStateConflict`` → ``BOT_STATE_CONFLICT`` (state_conflict; ``bot start``
  / ``bot stop`` 표면 상태머신 거부)
- ``BotNotAcceptingSignals`` → ``BOT_NOT_ACCEPTING_SIGNALS`` (state_conflict;
  ``accepts_external_signals=False`` 전략 거부)
- ``BotAlreadyExistsError`` → ``BOT_ALREADY_EXISTS`` (state_conflict;
  ``bot create`` 표면 중복 등록 거부, 실제 ``bot.create`` IPC handler 회귀)
- ``BotStrategyAlreadyRunningError`` → ``BOT_STRATEGY_ALREADY_RUNNING``
  (state_conflict; ``bot create`` 표면 "1전략 1봇" 정책 거부)
- ``BotImmutableFieldError`` → ``BOT_IMMUTABLE_FIELD`` (validation; #2282
  ``bot.update`` 표면 ``account_id`` 변경 거부 — treasury 예산·broker
  credential·포지션이 account-bound 라 생성 후 불변. 실제 ``bot.update`` IPC
  handler 회귀로 envelope code surface 확인)
- ``StrategyNotFoundError`` → ``STRATEGY_NOT_FOUND`` (not_found; #3440
  ``bot create`` / ``bot.update`` 표면 없는 전략 ID 거부)

bot CLI 의 mutating 표면 (``create``/``remove``/``start``/``stop``/``status``)
은 모두 ``ipc_send`` 경유이므로 CLI direct path equivalence 는 ``ipc_send``
mock 으로 server-side envelope 을 ``IPCRemoteError`` 로
주입한 뒤 CLI 진입점 훅이 동일 코드를 surface 함을 확인
한다. ``signal-key --rotate`` 는 CLI 안에서 직접 sentinel (``code`` 키) 을
반환하므로 별도 분기.

IPC path 는 ``ante.contracts.ipc_error_payload`` helper
(``ante.ipc.server.IPCServer._dispatch`` 가 부르는 helper) 로 직접 직렬화하거나,
``BotAlreadyExistsError`` 의 경우 실제 ``bot.create`` IPC handler 를
``IPCServer`` 위에서 실행해 envelope code 를 확인한다 (#1842 ``account.suspend``
1:1 동형 회귀 lock).
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from ante.audit import AuditLogger
from ante.bot import BotManager
from ante.bot.config import (
    MAX_INTERVAL_SECONDS,
    MAX_MAX_RESTART_ATTEMPTS,
    MAX_MAX_SIGNALS_PER_STEP,
    MAX_RESTART_COOLDOWN_SECONDS,
    MAX_STEP_TIMEOUT_SECONDS,
    MIN_INTERVAL_SECONDS,
    MIN_MAX_RESTART_ATTEMPTS,
    MIN_MAX_SIGNALS_PER_STEP,
    MIN_RESTART_COOLDOWN_SECONDS,
    MIN_STEP_TIMEOUT_SECONDS,
    validate_interval,
    validate_new_bot_id,
    validate_runtime_controls,
)
from ante.bot.exceptions import (
    BotAccountCredentialsNotConfigured,
    BotAlreadyExistsError,
    BotImmutableFieldError,
    BotNotAcceptingSignals,
    BotNotFoundError,
    BotStateConflict,
    BotStrategyAlreadyRunningError,
)
from ante.cli.main import cli
from ante.contracts import ipc_error_payload
from ante.contracts.helpers import error_spec_for_exception
from ante.contracts.ipc_client_errors import IPCRemoteError
from ante.core import Database
from ante.core.registry import ServiceRegistry
from ante.eventbus import EventBus
from ante.ipc.client import IPCClient
from ante.ipc.registry import (
    CommandRegistry,
    _handle_bot_create,
    register_all_handlers,
)
from ante.ipc.requests import BotCreateRequest, BotUpdateFields
from ante.ipc.server import IPCServer, IPCServerState
from ante.member.models import Member, MemberRole, MemberType
from ante.strategy.exceptions import StrategyLoadError, StrategyNotFoundError
from ante.strategy.registry import StrategyRegistry

_MOCK_MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=["bot:read", "bot:write", "bot:admin"],
)


@pytest.fixture
def runner() -> CliRunner:
    """``ante --format json bot ...`` 호출용 ``CliRunner`` fixture.

    auth middleware 를 master member 로 우회한다 (#1865 ``member`` /
    #1866 ``approval`` equivalence test fixture 동형). ``require_scope``
    decorator 는 그대로 동작하므로 모든 bot scope 를 부여한다.
    """
    r = CliRunner()
    original_invoke = r.invoke

    def _invoke_with_auth(cli_cmd, args=None, **kwargs):  # noqa: ANN001, ANN202
        with patch("ante.cli.main.authenticate_member") as mock_auth:

            def _set_member(ctx) -> None:  # noqa: ANN001
                ctx.obj = ctx.obj or {}
                ctx.obj["member"] = _MOCK_MASTER

            mock_auth.side_effect = _set_member
            return original_invoke(cli_cmd, args, **kwargs)

    r.invoke = _invoke_with_auth  # type: ignore[method-assign]
    return r


def _ipc_envelope_code(exc: BaseException) -> str:
    """주어진 exception 을 IPC envelope 으로 직렬화했을 때의 ``code``.

    IPC 서버(``ante.ipc.server.IPCServer._dispatch``)는 이 helper
    (``ipc_error_payload``)로 코드를 정한다 — registry 우선, 그다음 예외의
    ``.code``.
    본 helper 는 helper 경로를 그대로 사용해 contract 동등성을 단언한다.
    """

    payload = ipc_error_payload(exc)
    return payload["code"]


def _cli_envelope_payload(result_output: str) -> dict:
    """``CliRunner.result.output`` 에서 JSON envelope 첫 객체를 추출."""
    payload_line = next(
        (line for line in result_output.splitlines() if line.startswith("{")),
        None,
    )
    assert payload_line is not None, f"JSON envelope 발견 실패: {result_output!r}"
    return json.loads(payload_line)


def _make_click_exc(code: str, message: str) -> IPCRemoteError:
    """``ipc_send`` 가 server error envelope 을 변환한 ``IPCRemoteError`` 대역."""

    return IPCRemoteError(code, message)


# ── (1) BotNotFoundError ↔ BOT_NOT_FOUND ────────────────────────────────────


class TestBotNotFoundEquivalence:
    """``BotNotFoundError`` 는 양쪽에서 ``BOT_NOT_FOUND``.

    CLI direct path: ``bot remove`` 표면 — ``ipc_send`` 가 server error
    envelope (code=``BOT_NOT_FOUND``) 을 ``IPCRemoteError`` 로 변환하고, 예외가
    전파되어 ``AuthenticatedGroup.main`` 이 그 ``.code`` 로 동일 코드의 CLI
    envelope 을 surface 한다. IPC 쪽은 ``BotNotFoundError`` 가 #1840 에서 이미
    registry 등록되어 있으므로 helper resolver 가 ``BOT_NOT_FOUND`` 로 resolve 한다.
    """

    def test_cli_direct_not_found_via_remove(self, runner: CliRunner) -> None:
        click_exc = _make_click_exc("BOT_NOT_FOUND", "Bot not found: missing")

        async def _raise(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            raise click_exc

        # #2309: ``bot remove`` 는 ``if is_active_runtime(): ipc_send(...) else:
        # cold-path`` 분기(``ante.cli.commands.bot.bot_remove``)를 가진다.
        # ``is_active_runtime`` 은
        # ``get_config_dir()`` 의 PID/socket 파일 존재로 판정하므로, mock 하지
        # 않으면 xdist 워커에서 선행 테스트가 남긴 runtime-state 에 따라 분기가
        # 비결정적이 된다(False → cold-path → 미설정 DB → code 없는 예외 →
        # ``EXECUTION_ERROR`` 오분류). IPC-path equivalence 를 검증하는 본
        # 테스트는 ``is_active_runtime`` 을 ``True`` 로 고정해 결정적으로
        # ipc_send 경로를 타게 한다(``test_bot_cli_output_bytes.py`` /
        # ``test_cli_bot_treasury_ipc.py`` 의 bot_remove IPC 테스트 미러).
        with (
            patch("ante.cli.commands.bot.is_active_runtime", return_value=True),
            patch("ante.cli.commands.ipc_helpers.ipc_send", new=_raise),
        ):
            result = runner.invoke(
                cli,
                ["--format", "json", "bot", "remove", "missing", "--yes"],
            )

        assert result.exit_code != 0, result.output
        payload = _cli_envelope_payload(result.output)
        assert payload["status"] == "error"
        assert payload["code"] == "BOT_NOT_FOUND"

    def test_ipc_envelope_not_found(self) -> None:
        exc = BotNotFoundError("missing")
        assert _ipc_envelope_code(exc) == "BOT_NOT_FOUND"


# ── (2) BotAccountCredentialsNotConfigured ↔ BOT_ACCOUNT_CREDENTIALS_NOT_CONFIGURED


class TestBotAccountCredentialsNotConfiguredEquivalence:
    """``BotAccountCredentialsNotConfigured`` 는 양쪽에서
    ``BOT_ACCOUNT_CREDENTIALS_NOT_CONFIGURED`` (validation; ``app_key`` 부재
    preflight 거부).

    CLI direct path: ``bot start`` 표면 — ``ipc_send`` 가 server preflight
    envelope (code=``BOT_ACCOUNT_CREDENTIALS_NOT_CONFIGURED``) 을
    ClickException 으로 변환하고, ``except click.ClickException`` 분기가
    JSON 모드에서 동일 코드로 CLI envelope 을 surface 한다.
    """

    def test_cli_direct_credentials_not_configured_via_start(
        self, runner: CliRunner
    ) -> None:
        click_exc = _make_click_exc(
            "BOT_ACCOUNT_CREDENTIALS_NOT_CONFIGURED",
            "계좌에 인증정보(app_key)가 설정되지 않았습니다",
        )

        async def _raise(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            raise click_exc

        with patch("ante.cli.commands.ipc_helpers.ipc_send", new=_raise):
            result = runner.invoke(
                cli,
                ["--format", "json", "bot", "start", "bot-1"],
            )

        assert result.exit_code != 0, result.output
        payload = _cli_envelope_payload(result.output)
        assert payload["status"] == "error"
        assert payload["code"] == "BOT_ACCOUNT_CREDENTIALS_NOT_CONFIGURED"

    def test_ipc_envelope_credentials_not_configured(self) -> None:
        exc = BotAccountCredentialsNotConfigured(
            "계좌에 인증정보(app_key)가 설정되지 않았습니다"
        )
        assert _ipc_envelope_code(exc) == "BOT_ACCOUNT_CREDENTIALS_NOT_CONFIGURED"


# ── (3) BotStateConflict ↔ BOT_STATE_CONFLICT (start/stop) ──────────────────


class TestBotStateConflictEquivalence:
    """``BotStateConflict`` 는 양쪽에서 ``BOT_STATE_CONFLICT``.

    CLI direct path: ``bot start`` / ``bot stop`` 양쪽 표면 모두 IPC envelope
    을 ClickException 으로 받아 surface 한다. middleware 분기는 ``bot
    start``/``bot stop`` 가 공유하는 동일 패턴 (#1673 미러).
    """

    def test_cli_direct_state_conflict_via_start(self, runner: CliRunner) -> None:
        click_exc = _make_click_exc(
            "BOT_STATE_CONFLICT", "이미 실행 중인 봇입니다: bot-1"
        )

        async def _raise(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            raise click_exc

        with patch("ante.cli.commands.ipc_helpers.ipc_send", new=_raise):
            result = runner.invoke(
                cli,
                ["--format", "json", "bot", "start", "bot-1"],
            )

        assert result.exit_code != 0, result.output
        payload = _cli_envelope_payload(result.output)
        assert payload["status"] == "error"
        assert payload["code"] == "BOT_STATE_CONFLICT"

    def test_cli_direct_state_conflict_via_stop(self, runner: CliRunner) -> None:
        click_exc = _make_click_exc(
            "BOT_STATE_CONFLICT", "중지된 봇은 중지할 수 없습니다: bot-1"
        )

        async def _raise(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            raise click_exc

        with patch("ante.cli.commands.ipc_helpers.ipc_send", new=_raise):
            result = runner.invoke(
                cli,
                ["--format", "json", "bot", "stop", "bot-1"],
            )

        assert result.exit_code != 0, result.output
        payload = _cli_envelope_payload(result.output)
        assert payload["status"] == "error"
        assert payload["code"] == "BOT_STATE_CONFLICT"

    def test_ipc_envelope_state_conflict(self) -> None:
        exc = BotStateConflict("이미 실행 중인 봇입니다")
        assert _ipc_envelope_code(exc) == "BOT_STATE_CONFLICT"


# ── (4) BotNotAcceptingSignals ↔ BOT_NOT_ACCEPTING_SIGNALS ──────────────────


class TestBotNotAcceptingSignalsEquivalence:
    """``BotNotAcceptingSignals`` 는 양쪽에서ApprovalStatusConflict
    안정 코드 ``BOT_NOT_ACCEPTING_SIGNALS`` (state_conflict 카테고리;
    ``accepts_external_signals=False`` 전략 거부).

    CLI direct path 는 IPC envelope helper-direct path 와 동일 코드를
    surface 한다는 contract 동등성을 lock 한다. CLI 실제 surface 는
    ``signal connect``/``bot signal-key --rotate`` 가 cold-path sentinel
    분기에서 동일 코드를 발급하지만, 본 test 는 contract level (registry
    helper) 동등성만 단언한다 — 회귀 lock 은 별도 `test_bot_signal_key*`/
    `signal connect` 표면 test (#1761) 가 책임진다.
    """

    def test_ipc_envelope_not_accepting_signals(self) -> None:
        exc = BotNotAcceptingSignals(
            "이 봇의 전략은 외부 시그널을 받지 않습니다: bot_id=bot-1"
        )
        assert _ipc_envelope_code(exc) == "BOT_NOT_ACCEPTING_SIGNALS"


# ── (5) BotAlreadyExistsError ↔ BOT_ALREADY_EXISTS (create) ─────────────────


class TestBotAlreadyExistsEquivalence:
    """``BotAlreadyExistsError`` 는 양쪽에서 ``BOT_ALREADY_EXISTS``.

    CLI direct path: ``bot create`` 표면 — ``ipc_send`` 가 server error
    envelope 을 ``IPCRemoteError`` 로 변환하고, 예외가 전파되어
    ``AuthenticatedGroup.main`` 이 그 ``.code`` 로 동일 코드를 surface 한다. IPC
    쪽은 registry MRO lookup 으로 ``BotAlreadyExistsError`` →
    ``BOT_ALREADY_EXISTS`` resolve.

    IPC path: 실제 ``bot.create`` IPC handler 를 ``IPCServer`` 위에서
    실행해 envelope code 를 확인한다 (#1842 ``account.suspend`` 1:1 동형
    회귀 lock).
    """

    def test_cli_direct_already_exists_via_create(self, runner: CliRunner) -> None:
        click_exc = _make_click_exc("BOT_ALREADY_EXISTS", "Bot already exists: bot-dup")

        async def _raise(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            raise click_exc

        with patch("ante.cli.commands.ipc_helpers.ipc_send", new=_raise):
            result = runner.invoke(
                cli,
                [
                    "--format",
                    "json",
                    "bot",
                    "create",
                    "--name",
                    "test",
                    "--strategy",
                    "s1",
                    "--account",
                    "acc1",
                    "--id",
                    "bot-dup",
                ],
            )

        assert result.exit_code != 0, result.output
        payload = _cli_envelope_payload(result.output)
        assert payload["status"] == "error"
        assert payload["code"] == "BOT_ALREADY_EXISTS"

    def test_ipc_envelope_already_exists(self) -> None:
        exc = BotAlreadyExistsError("Bot already exists: bot-dup")
        assert _ipc_envelope_code(exc) == "BOT_ALREADY_EXISTS"

    @pytest.mark.asyncio
    async def test_ipc_envelope_already_exists_via_real_handler(self) -> None:
        """실제 ``bot.create`` IPC handler 가 typed code 를 envelope 으로
        surface 한다 (#1842 ``account.suspend`` 1:1 동형 회귀 lock).

        ``BotManager.create_bot`` 가 ``BotAlreadyExistsError`` 를 raise 하는
        시나리오를 mock 으로 재현하고, ``StrategyRegistry.get`` 도 mock 으로
        valid record 를 돌려준 뒤 ``StrategyLoader.load`` 를 patch 해 cold-path
        파일 IO 를 피한다 (handler 가 strategy lookup 이후에 ``create_bot`` 을
        호출하므로 둘 다 필요).
        """

        td = tempfile.mkdtemp(prefix="ipc_bot_equiv", dir="/tmp")
        socket_path = str(Path(td) / "t.sock")

        bot_manager = MagicMock()
        bot_manager.create_bot = AsyncMock(
            side_effect=BotAlreadyExistsError("Bot already exists: bot-dup")
        )

        strategy_record = MagicMock()
        strategy_record.filepath = "/tmp/_fake_strategy.py"
        strategy_registry = MagicMock()
        strategy_registry.get = AsyncMock(return_value=strategy_record)

        # Refs #2110: bot.create 가 audit 대상이 되어 required_services 에
        # audit_logger 가 추가됐다 — preflight 통과를 위해 주입한다
        # (account.suspend 동형). 실패 경로(BotAlreadyExistsError)라 audit
        # 발화는 일어나지 않지만 preflight 는 audit_logger 존재를 요구한다.
        audit_logger = MagicMock()
        audit_logger.log = AsyncMock(return_value=None)
        svc_registry = ServiceRegistry(
            account=MagicMock(),
            bot_manager=bot_manager,
            treasury_manager=MagicMock(),
            dynamic_config=MagicMock(),
            approval=MagicMock(),
            reconciler=MagicMock(),
            eventbus=MagicMock(),
            member_service=MagicMock(),
            strategy_registry=strategy_registry,
            audit_logger=audit_logger,
        )
        cmd_registry = CommandRegistry()
        register_all_handlers(cmd_registry)

        server = IPCServer(socket_path, svc_registry, cmd_registry)
        await server.start()
        try:
            client = IPCClient(socket_path, timeout=5.0)
            with patch("ante.strategy.loader.StrategyLoader.load") as mock_load:
                mock_load.return_value = MagicMock()
                response = await client.send(
                    "bot.create",
                    {
                        "account_id": "acc1",
                        "strategy_id": "s1",
                        "name": "test",
                        "bot_id": "bot-dup",
                    },
                    actor="tester",
                )
            assert response["status"] == "error"
            assert response["error"]["code"] == "BOT_ALREADY_EXISTS"
        finally:
            await server.stop()


# ── (6) BotStrategyAlreadyRunningError ↔ BOT_STRATEGY_ALREADY_RUNNING ──────


class TestBotStrategyAlreadyRunningEquivalence:
    """``BotStrategyAlreadyRunningError`` 는 양쪽에서
    ``BOT_STRATEGY_ALREADY_RUNNING`` ("1전략 1봇" 정책 거부).

    CLI direct path: ``bot create`` 표면 — ``ipc_send`` 가 server error
    envelope 을 ``IPCRemoteError`` 로 변환하고, 예외가 전파되어
    ``AuthenticatedGroup.main`` 이 그 ``.code`` 로 동일 코드를 surface 한다. IPC
    쪽은 registry MRO lookup 으로 ``BotStrategyAlreadyRunningError`` →
    ``BOT_STRATEGY_ALREADY_RUNNING`` resolve.
    """

    def test_cli_direct_strategy_already_running_via_create(
        self, runner: CliRunner
    ) -> None:
        click_exc = _make_click_exc(
            "BOT_STRATEGY_ALREADY_RUNNING",
            "전략 s1 은 이미 실행 중인 다른 봇이 사용 중입니다",
        )

        async def _raise(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            raise click_exc

        with patch("ante.cli.commands.ipc_helpers.ipc_send", new=_raise):
            result = runner.invoke(
                cli,
                [
                    "--format",
                    "json",
                    "bot",
                    "create",
                    "--name",
                    "test",
                    "--strategy",
                    "s1",
                    "--account",
                    "acc1",
                ],
            )

        assert result.exit_code != 0, result.output
        payload = _cli_envelope_payload(result.output)
        assert payload["status"] == "error"
        assert payload["code"] == "BOT_STRATEGY_ALREADY_RUNNING"

    def test_ipc_envelope_strategy_already_running(self) -> None:
        exc = BotStrategyAlreadyRunningError(
            "전략 s1 은 이미 실행 중인 다른 봇이 사용 중입니다"
        )
        assert _ipc_envelope_code(exc) == "BOT_STRATEGY_ALREADY_RUNNING"


# ── (7) BotImmutableFieldError ↔ BOT_IMMUTABLE_FIELD (update) ───────────────


class TestBotImmutableFieldEquivalence:
    """``BotImmutableFieldError`` 는 양쪽에서 ``BOT_IMMUTABLE_FIELD`` (#2282).

    CLI direct path: ``bot update`` 표면 — ``ipc_send`` 가 server error
    envelope (code=``BOT_IMMUTABLE_FIELD``) 을 ClickException 으로 변환하고
    CLI middleware 분기가 동일 코드를 surface 한다. registry MRO lookup 으로
    ``BotImmutableFieldError`` → ``BOT_IMMUTABLE_FIELD`` resolve.

    IPC path: 실제 ``bot.update`` IPC handler 를 ``IPCServer`` 위에서 실행해
    ``account_id`` 변경 요청이 envelope code 로 거부됨을 확인한다 (#1842
    ``account.suspend`` / ``bot.create`` 1:1 동형 회귀 lock).
    """

    def test_ipc_envelope_immutable_field(self) -> None:
        exc = BotImmutableFieldError("account_id 는 생성 후 변경할 수 없습니다")
        assert _ipc_envelope_code(exc) == "BOT_IMMUTABLE_FIELD"

    @pytest.mark.asyncio
    async def test_ipc_envelope_immutable_field_via_real_handler(self) -> None:
        """실제 ``bot.update`` IPC handler 가 ``account_id`` 변경 거부 코드를
        envelope 으로 surface 한다 (#2282; ``bot.create`` 1:1 동형 회귀 lock).

        handler 는 ``svc.bot_manager.get_bot`` 으로 봇 존재를 먼저 확인한 뒤
        ``update_bot`` 을 호출하므로, ``get_bot`` 은 봇을 돌려주고 ``update_bot``
        이 ``BotImmutableFieldError`` 를 raise 하도록 mock 한다. handler 의
        ``except BotError: raise`` 가 typed 예외를 그대로 propagate 하고 IPC
        server 가 ``getattr(e, "code", ...)`` 로 ``BOT_IMMUTABLE_FIELD`` envelope
        을 생성한다.
        """

        td = tempfile.mkdtemp(prefix="ipc_bot_immutable", dir="/tmp")
        socket_path = str(Path(td) / "t.sock")

        bot_manager = MagicMock()
        bot_manager.get_bot = MagicMock(return_value=MagicMock())
        bot_manager.update_bot = AsyncMock(
            side_effect=BotImmutableFieldError(
                "account_id 는 생성 후 변경할 수 없습니다: bot-1"
            )
        )

        audit_logger = MagicMock()
        audit_logger.log = AsyncMock(return_value=None)
        svc_registry = ServiceRegistry(
            account=MagicMock(),
            bot_manager=bot_manager,
            treasury_manager=MagicMock(),
            dynamic_config=MagicMock(),
            approval=MagicMock(),
            reconciler=MagicMock(),
            eventbus=MagicMock(),
            member_service=MagicMock(),
            strategy_registry=MagicMock(),
            audit_logger=audit_logger,
        )
        cmd_registry = CommandRegistry()
        register_all_handlers(cmd_registry)

        server = IPCServer(socket_path, svc_registry, cmd_registry)
        await server.start()
        try:
            client = IPCClient(socket_path, timeout=5.0)
            response = await client.send(
                "bot.update",
                {
                    "bot_id": "bot-1",
                    "updates": {"account_id": "acc-new"},
                },
                actor="tester",
            )
            assert response["status"] == "error"
            assert response["error"]["code"] == "BOT_IMMUTABLE_FIELD"
        finally:
            await server.stop()


# ── (8) StrategyNotFoundError ↔ STRATEGY_NOT_FOUND (create / update) ────────


class TestBotStrategyNotFoundEquivalence:
    """없는 전략 ID는 create·update 양쪽에서 ``STRATEGY_NOT_FOUND`` (#3440).

    IPC path: 임시 DB 의 실제 ``StrategyRegistry``·``AuditLogger``·``BotManager``
    와 실제 핸들러를 ``IPCServer._dispatch`` 로 부른다. ``bot.create`` 의 메시지는
    핸들러의 문구 그대로이고, 봇과 감사 기록은 남지 않는다.
    """

    @staticmethod
    async def _real_services(db: Database) -> tuple[IPCServer, BotManager]:
        strategy_registry = StrategyRegistry(db)
        await strategy_registry.initialize()
        audit_logger = AuditLogger(db)
        await audit_logger.initialize()
        bot_manager = BotManager(eventbus=EventBus(), db=db)
        await bot_manager.initialize()
        services = ServiceRegistry(
            account=MagicMock(),
            bot_manager=bot_manager,
            treasury_manager=MagicMock(),
            dynamic_config=MagicMock(),
            approval=MagicMock(),
            reconciler=MagicMock(),
            eventbus=MagicMock(),
            member_service=MagicMock(),
            strategy_registry=strategy_registry,
            audit_logger=audit_logger,
        )
        cmd_registry = CommandRegistry()
        register_all_handlers(cmd_registry)
        server = IPCServer("/tmp/unused-3440.sock", services, cmd_registry)
        server._state = IPCServerState.RUNNING
        return server, bot_manager

    @staticmethod
    async def _row_counts(db: Database) -> tuple[int, int]:
        bots = await db.fetch_one("SELECT COUNT(*) AS n FROM bots")
        audits = await db.fetch_one("SELECT COUNT(*) AS n FROM audit_log")
        assert bots is not None and audits is not None
        return bots["n"], audits["n"]

    @pytest.mark.asyncio
    async def test_create_and_update_reject_unknown_strategy_alike(
        self, tmp_path: Path
    ) -> None:
        db = Database(str(tmp_path / "ante.db"))
        await db.connect()
        bot_manager = None
        try:
            server, bot_manager = await self._real_services(db)
            create = await server._dispatch(
                {
                    "id": "req-1",
                    "command": "bot.create",
                    "args": {
                        "account_id": "acc1",
                        "strategy_id": "nope",
                        "name": "test",
                        "bot_id": "bot-new",
                    },
                    "actor": "tester",
                }
            )
            assert create == {
                "id": "req-1",
                "status": "error",
                "error": {
                    "code": "STRATEGY_NOT_FOUND",
                    "message": "전략을 찾을 수 없습니다: nope",
                },
            }
            assert bot_manager.get_bot("bot-new") is None
            assert await self._row_counts(db) == (0, 0)

            from ante.bot import BotConfig
            from ante.strategy import Strategy, StrategyMeta

            class _Old(Strategy):
                meta = StrategyMeta(name="old", version="1.0.0", description="t")

                async def on_step(self, context):
                    return []

            await bot_manager.create_bot(
                BotConfig(bot_id="bot-1", strategy_id="old", account_id="acc1"),
                _Old,
                MagicMock(),
            )
            update = await server._dispatch(
                {
                    "id": "req-2",
                    "command": "bot.update",
                    "args": {"bot_id": "bot-1", "updates": {"strategy_id": "nope"}},
                    "actor": "tester",
                }
            )
            assert update["status"] == "error"
            assert update["error"]["code"] == "STRATEGY_NOT_FOUND"
            assert bot_manager.get_bot("bot-1").config.strategy_id == "old"
            assert await self._row_counts(db) == (1, 0)
        finally:
            if bot_manager is not None:
                await bot_manager.stop_all()
            await db.close()

    @pytest.mark.asyncio
    async def test_handler_error_is_not_found_category(self, tmp_path: Path) -> None:
        db = Database(str(tmp_path / "ante.db"))
        await db.connect()
        bot_manager = None
        try:
            server, bot_manager = await self._real_services(db)
            with pytest.raises(StrategyNotFoundError) as excinfo:
                await _handle_bot_create(
                    server._service_registry,
                    BotCreateRequest(
                        strategy_id="nope", account_id="acc1", bot_id="bot-new"
                    ),
                    "tester",
                )
            spec = error_spec_for_exception(excinfo.value)
            assert (spec.code, spec.category, spec.exit_code) == (
                "STRATEGY_NOT_FOUND",
                "not_found",
                1,
            )
            assert ipc_error_payload(excinfo.value) == {
                "code": "STRATEGY_NOT_FOUND",
                "message": "전략을 찾을 수 없습니다: nope",
            }
        finally:
            if bot_manager is not None:
                await bot_manager.stop_all()
            await db.close()

    @pytest.mark.parametrize(
        ("fmt", "expected"),
        [
            ("json", None),
            ("text", "Error: STRATEGY_NOT_FOUND: 전략을 찾을 수 없습니다: s-x"),
        ],
    )
    def test_cli_create_surfaces_strategy_not_found(
        self, runner: CliRunner, fmt: str, expected: str | None
    ) -> None:
        click_exc = _make_click_exc(
            "STRATEGY_NOT_FOUND", "전략을 찾을 수 없습니다: s-x"
        )

        async def _raise(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            raise click_exc

        with patch("ante.cli.commands.ipc_helpers.ipc_send", new=_raise):
            result = runner.invoke(
                cli,
                [
                    "--format",
                    fmt,
                    "bot",
                    "create",
                    "--name",
                    "test",
                    "--strategy",
                    "s-x",
                    "--account",
                    "acc1",
                ],
            )

        assert result.exit_code == 1, result.output
        if expected is None:
            payload = _cli_envelope_payload(result.output)
            assert payload["status"] == "error"
            assert payload["code"] == "STRATEGY_NOT_FOUND"
            assert payload["message"] == "전략을 찾을 수 없습니다: s-x"
        else:
            assert expected in result.output


# ── (9) bot.create 는 전략보다 봇 ID 를 먼저 검사한다 (#3450) ────────────────


def _bot_id_message(bot_id: str) -> str:
    return (
        f"(ipc.bot.create) bot_id 형식이 올바르지 않습니다: {bot_id!r}. "
        "영문, 숫자, 밑줄, 하이픈만 허용하며 3~30자여야 합니다."
    )


class _CreateScene:
    """실제 ``register_all_handlers``·``IPCServer._dispatch`` 위의 ``bot.create``.

    전략 레지스트리·봇 관리자·감사 기록기는 호출을 기록하는 대역이다. 대역의
    ``create_bot`` 은 실제 ``BotManager.create_bot`` 의 첫 줄과 같은 검사를 부른다.
    """

    def __init__(self, strategy: str, *, duplicate: bool = False) -> None:
        self.strategy_registry = MagicMock()
        self.strategy_registry.get = AsyncMock(
            return_value=None
            if strategy == "missing"
            else SimpleNamespace(filepath="/tmp/_fake_strategy_3450.py")
        )
        self.load = MagicMock(return_value=MagicMock())
        if strategy == "load_error":
            self.load.side_effect = StrategyLoadError("Cannot load module: x")

        async def _create_bot(config, strategy_cls, source_path):  # noqa: ANN001, ANN202
            validate_new_bot_id(config.bot_id, context="BotManager.create_bot")
            if duplicate:
                raise BotAlreadyExistsError(f"Bot already exists: {config.bot_id}")
            return SimpleNamespace(bot_id=config.bot_id)

        self.bot_manager = MagicMock()
        self.bot_manager.create_bot = AsyncMock(side_effect=_create_bot)
        self.audit_logger = MagicMock()
        self.audit_logger.log = AsyncMock(return_value=None)
        services = ServiceRegistry(
            account=MagicMock(),
            bot_manager=self.bot_manager,
            treasury_manager=MagicMock(),
            dynamic_config=MagicMock(),
            approval=MagicMock(),
            reconciler=MagicMock(),
            eventbus=MagicMock(),
            member_service=MagicMock(),
            strategy_registry=self.strategy_registry,
            audit_logger=self.audit_logger,
        )
        cmd_registry = CommandRegistry()
        register_all_handlers(cmd_registry)
        self.server = IPCServer("/tmp/unused-3450.sock", services, cmd_registry)
        self.server._state = IPCServerState.RUNNING

    async def send(self, args: dict) -> dict:
        with patch("ante.strategy.loader.StrategyLoader.load", new=self.load):
            return await self.server._dispatch(
                {
                    "id": "req-1",
                    "command": "bot.create",
                    "args": args,
                    "actor": "tester",
                }
            )


_BASE_CREATE_ARGS = {"account_id": "acc1", "strategy_id": "s1", "name": "test"}


class TestBotCreateChecksBotIdFirst:
    """봇 ID 가 없거나 형식을 어긴 ``bot.create`` 는 전략과 무관하게
    ``VALIDATION_ERROR`` 이고 전략을 조회·적재하지 않는다(#3450). 봇 ID 가 맞는
    요청의 결과와 감사 기록은 그대로다.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("strategy", ["missing", "load_error", "present"])
    @pytest.mark.parametrize("bot_id", [None, "", "!!", "ab", "a" * 31])
    async def test_bad_bot_id_is_validation_error_before_strategy(
        self, strategy: str, bot_id: str | None
    ) -> None:
        scene = _CreateScene(strategy)
        args = dict(_BASE_CREATE_ARGS)
        if bot_id is not None:
            args["bot_id"] = bot_id
        response = await scene.send(args)
        assert response == {
            "id": "req-1",
            "status": "error",
            "error": {
                "code": "VALIDATION_ERROR",
                "message": _bot_id_message(bot_id or ""),
            },
        }
        scene.strategy_registry.get.assert_not_awaited()
        scene.load.assert_not_called()
        scene.bot_manager.create_bot.assert_not_awaited()
        scene.audit_logger.log.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_valid_bot_id_succeeds_and_audits(self) -> None:
        scene = _CreateScene("present")
        response = await scene.send({**_BASE_CREATE_ARGS, "bot_id": "bot-ok"})
        assert response == {
            "id": "req-1",
            "status": "ok",
            "result": {"bot_id": "bot-ok"},
        }
        scene.strategy_registry.get.assert_awaited_once_with("s1")
        scene.load.assert_called_once_with(Path("/tmp/_fake_strategy_3450.py"))
        scene.bot_manager.create_bot.assert_awaited_once()
        scene.audit_logger.log.assert_awaited_once_with(
            member_id="tester",
            action="bot.create",
            resource="bot:bot-ok",
            detail="",
            ip="",
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("strategy", "duplicate", "code", "message", "loads", "creates"),
        [
            (
                "missing",
                False,
                "STRATEGY_NOT_FOUND",
                "전략을 찾을 수 없습니다: s1",
                0,
                0,
            ),
            (
                "load_error",
                False,
                "STRATEGY_LOAD_ERROR",
                "Cannot load module: x",
                1,
                0,
            ),
            (
                "present",
                True,
                "BOT_ALREADY_EXISTS",
                "Bot already exists: bot-ok",
                1,
                1,
            ),
        ],
    )
    async def test_valid_bot_id_keeps_existing_errors(
        self,
        strategy: str,
        duplicate: bool,
        code: str,
        message: str,
        loads: int,
        creates: int,
    ) -> None:
        scene = _CreateScene(strategy, duplicate=duplicate)
        response = await scene.send({**_BASE_CREATE_ARGS, "bot_id": "bot-ok"})
        assert response == {
            "id": "req-1",
            "status": "error",
            "error": {"code": code, "message": message},
        }
        scene.strategy_registry.get.assert_awaited_once_with("s1")
        assert scene.load.call_count == loads
        assert scene.bot_manager.create_bot.await_count == creates
        scene.audit_logger.log.assert_not_awaited()


# ── (10) bot.create 의 범위 밖 실행 간격은 스키마 단계에서 거부된다 (#3493) ──────


def _interval_message(kind: str) -> str:
    return f"bot.create 인자 검증 실패: interval_seconds({kind})"


class TestBotCreateIntervalRange:
    """범위 밖의 ``interval_seconds`` 는 전략과 무관하게 ``VALIDATION_ERROR``
    이고 전략의 조회·적재, 봇 생성, 감사 기록이 일어나지 않는다(#3493).
    경계값과 생략은 응답·호출·감사가 그대로다.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("strategy", ["missing", "load_error", "present"])
    @pytest.mark.parametrize(
        ("interval", "kind"),
        [
            (9, "greater_than_equal"),
            (3601, "less_than_equal"),
            (0, "greater_than_equal"),
            (-1, "greater_than_equal"),
        ],
    )
    async def test_out_of_range_is_validation_error_before_strategy(
        self, strategy: str, interval: int, kind: str
    ) -> None:
        scene = _CreateScene(strategy)
        response = await scene.send(
            {**_BASE_CREATE_ARGS, "bot_id": "bot-ok", "interval_seconds": interval}
        )
        assert response == {
            "id": "req-1",
            "status": "error",
            "error": {"code": "VALIDATION_ERROR", "message": _interval_message(kind)},
        }
        scene.strategy_registry.get.assert_not_awaited()
        scene.load.assert_not_called()
        scene.bot_manager.create_bot.assert_not_awaited()
        scene.audit_logger.log.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("interval", "expected"), [(10, 10), (3600, 3600), (None, 60)]
    )
    async def test_boundary_and_default_succeed_and_audit(
        self, interval: int | None, expected: int
    ) -> None:
        scene = _CreateScene("present")
        args: dict = {**_BASE_CREATE_ARGS, "bot_id": "bot-ok"}
        if interval is not None:
            args["interval_seconds"] = interval
        response = await scene.send(args)
        assert response == {
            "id": "req-1",
            "status": "ok",
            "result": {"bot_id": "bot-ok"},
        }
        scene.strategy_registry.get.assert_awaited_once_with("s1")
        scene.load.assert_called_once_with(Path("/tmp/_fake_strategy_3450.py"))
        scene.bot_manager.create_bot.assert_awaited_once()
        config = scene.bot_manager.create_bot.await_args.kwargs["config"]
        assert config.interval_seconds == expected
        scene.audit_logger.log.assert_awaited_once_with(
            member_id="tester",
            action="bot.create",
            resource="bot:bot-ok",
            detail="",
            ip="",
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("interval", [True, 10.0, "60"])
    async def test_strict_types_still_rejected(self, interval: object) -> None:
        scene = _CreateScene("present")
        response = await scene.send(
            {**_BASE_CREATE_ARGS, "bot_id": "bot-ok", "interval_seconds": interval}
        )
        assert response == {
            "id": "req-1",
            "status": "error",
            "error": {
                "code": "VALIDATION_ERROR",
                "message": _interval_message("int_type"),
            },
        }
        scene.strategy_registry.get.assert_not_awaited()
        scene.audit_logger.log.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_bad_bot_id_and_interval_reports_schema_message(self) -> None:
        scene = _CreateScene("present")
        response = await scene.send(
            {**_BASE_CREATE_ARGS, "bot_id": "!!", "interval_seconds": 5}
        )
        assert response == {
            "id": "req-1",
            "status": "error",
            "error": {
                "code": "VALIDATION_ERROR",
                "message": _interval_message("greater_than_equal"),
            },
        }
        scene.strategy_registry.get.assert_not_awaited()
        scene.audit_logger.log.assert_not_awaited()

    def test_range_literals(self) -> None:
        assert (MIN_INTERVAL_SECONDS, MAX_INTERVAL_SECONDS) == (10, 3600)

    @pytest.mark.parametrize(
        "interval",
        [
            MIN_INTERVAL_SECONDS - 1,
            MIN_INTERVAL_SECONDS,
            MAX_INTERVAL_SECONDS,
            MAX_INTERVAL_SECONDS + 1,
        ],
    )
    def test_request_range_matches_bot_config(self, interval: int) -> None:
        try:
            BotCreateRequest.model_validate(
                {
                    "strategy_id": "s1",
                    "account_id": "acc1",
                    "interval_seconds": interval,
                }
            )
            request_ok = True
        except ValidationError:
            request_ok = False
        try:
            validate_interval(interval)
            config_ok = True
        except ValueError:
            config_ok = False
        assert request_ok == config_ok


# ── (11) bot.update 의 범위 밖 다섯 필드는 스키마 단계에서 거부된다 (#3502) ──────

_UPDATE_RANGES: dict[str, tuple[int, int]] = {
    "interval_seconds": (10, 3600),
    "max_restart_attempts": (1, 10),
    "restart_cooldown_seconds": (10, 600),
    "step_timeout_seconds": (5, 120),
    "max_signals_per_step": (1, 200),
}

_RUNTIME_DEFAULTS = {
    "max_restart_attempts": 3,
    "restart_cooldown_seconds": 60,
    "step_timeout_seconds": 30,
    "max_signals_per_step": 50,
}


def _validate_like_bot_config(fields: dict) -> None:
    if fields.get("interval_seconds") is not None:
        validate_interval(fields["interval_seconds"])
    runtime = {
        name: default if fields.get(name) is None else fields[name]
        for name, default in _RUNTIME_DEFAULTS.items()
    }
    validate_runtime_controls(**runtime)


def _update_message(field: str, kind: str) -> str:
    return f"bot.update 인자 검증 실패: updates.{field}({kind})"


class _UpdateScene:
    """실제 ``register_all_handlers``·``IPCServer._dispatch`` 위의 ``bot.update``.

    봇 관리자·감사 기록기는 호출을 기록하는 대역이다. 대역의 ``update_bot`` 은
    실제 봇 설정이 만들어질 때와 같은 범위 검사를 부른다.
    """

    def __init__(self) -> None:
        async def _update_bot(bot_id, **fields):  # noqa: ANN001, ANN003, ANN202
            _validate_like_bot_config(fields)
            return SimpleNamespace(get_info=lambda: {"bot_id": bot_id})

        self.bot_manager = MagicMock()
        self.bot_manager.get_bot = MagicMock(return_value=MagicMock())
        self.bot_manager.update_bot = AsyncMock(side_effect=_update_bot)
        self.audit_logger = MagicMock()
        self.audit_logger.log = AsyncMock(return_value=None)
        services = ServiceRegistry(
            account=MagicMock(),
            bot_manager=self.bot_manager,
            treasury_manager=MagicMock(),
            dynamic_config=MagicMock(),
            approval=MagicMock(),
            reconciler=MagicMock(),
            eventbus=MagicMock(),
            member_service=MagicMock(),
            strategy_registry=MagicMock(),
            audit_logger=self.audit_logger,
        )
        cmd_registry = CommandRegistry()
        register_all_handlers(cmd_registry)
        self.server = IPCServer("/tmp/unused-3502.sock", services, cmd_registry)
        self.server._state = IPCServerState.RUNNING

    async def send(self, updates: dict) -> dict:
        return await self.server._dispatch(
            {
                "id": "req-1",
                "command": "bot.update",
                "args": {"bot_id": "bot-1", "updates": updates},
                "actor": "tester",
            }
        )


def _out_of_range_cases() -> list[tuple[str, int, str]]:
    cases = []
    for field, (low, high) in _UPDATE_RANGES.items():
        cases.append((field, low - 1, "greater_than_equal"))
        cases.append((field, high + 1, "less_than_equal"))
    return cases


def _in_domain_cases() -> list[tuple[str, int | None]]:
    cases: list[tuple[str, int | None]] = []
    for field, (low, high) in _UPDATE_RANGES.items():
        cases.extend([(field, low), (field, high), (field, None)])
    return cases


class TestBotUpdateRuntimeRange:
    """범위 밖의 실행 간격과 런타임 제어 넷은 ``VALIDATION_ERROR`` 이고 봇
    관리자의 갱신과 감사 기록이 일어나지 않는다(#3502). 경계값·생략·없음은
    응답·호출·감사가 그대로다.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("field", "value", "kind"), _out_of_range_cases())
    async def test_out_of_range_is_validation_error_before_update(
        self, field: str, value: int, kind: str
    ) -> None:
        scene = _UpdateScene()
        response = await scene.send({field: value})
        assert response == {
            "id": "req-1",
            "status": "error",
            "error": {
                "code": "VALIDATION_ERROR",
                "message": _update_message(field, kind),
            },
        }
        assert str(value) not in response["error"]["message"]
        scene.bot_manager.update_bot.assert_not_awaited()
        scene.audit_logger.log.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("field", "value"), _in_domain_cases())
    async def test_boundary_and_null_succeed_and_audit(
        self, field: str, value: int | None
    ) -> None:
        scene = _UpdateScene()
        response = await scene.send({field: value})
        assert response == {
            "id": "req-1",
            "status": "ok",
            "result": {"bot": {"bot_id": "bot-1"}},
        }
        scene.bot_manager.update_bot.assert_awaited_once_with("bot-1", **{field: value})
        scene.audit_logger.log.assert_awaited_once_with(
            member_id="tester",
            action="bot.update",
            resource="bot:bot-1",
            detail=f"fields={[] if value is None else [field]}",
            ip="",
        )

    @pytest.mark.asyncio
    async def test_omitted_succeeds_and_audits(self) -> None:
        scene = _UpdateScene()
        response = await scene.send({})
        assert response == {
            "id": "req-1",
            "status": "ok",
            "result": {"bot": {"bot_id": "bot-1"}},
        }
        scene.bot_manager.update_bot.assert_awaited_once_with("bot-1")
        scene.audit_logger.log.assert_awaited_once_with(
            member_id="tester",
            action="bot.update",
            resource="bot:bot-1",
            detail="fields=[]",
            ip="",
        )

    @pytest.mark.asyncio
    async def test_audit_lists_only_non_null_fields_in_model_order(self) -> None:
        """감사 상세는 null이 아닌 키만 요청 모델의 선언 순서로 적는다(#3520)."""
        scene = _UpdateScene()
        updates = {
            "budget": 500.0,
            "account_id": None,
            "name": "renamed",
            "interval_seconds": None,
        }
        response = await scene.send(updates)
        assert response == {
            "id": "req-1",
            "status": "ok",
            "result": {"bot": {"bot_id": "bot-1"}},
        }
        scene.bot_manager.update_bot.assert_awaited_once_with("bot-1", **updates)
        scene.audit_logger.log.assert_awaited_once_with(
            member_id="tester",
            action="bot.update",
            resource="bot:bot-1",
            detail="fields=['name', 'budget']",
            ip="",
        )

    @pytest.mark.asyncio
    async def test_all_null_fields_audit_one_row_with_empty_list(self) -> None:
        """모든 키가 null이면 감사 행 하나에 빈 목록을 적는다(#3520)."""
        scene = _UpdateScene()
        updates = dict.fromkeys(BotUpdateFields.model_fields)
        response = await scene.send(updates)
        assert response == {
            "id": "req-1",
            "status": "ok",
            "result": {"bot": {"bot_id": "bot-1"}},
        }
        scene.bot_manager.update_bot.assert_awaited_once_with("bot-1", **updates)
        scene.audit_logger.log.assert_awaited_once_with(
            member_id="tester",
            action="bot.update",
            resource="bot:bot-1",
            detail="fields=[]",
            ip="",
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", list(_UPDATE_RANGES))
    @pytest.mark.parametrize("value", [True, 10.0, "60"])
    async def test_strict_types_still_rejected(self, field: str, value: object) -> None:
        scene = _UpdateScene()
        response = await scene.send({field: value})
        assert response == {
            "id": "req-1",
            "status": "error",
            "error": {
                "code": "VALIDATION_ERROR",
                "message": _update_message(field, "int_type"),
            },
        }
        scene.bot_manager.update_bot.assert_not_awaited()
        scene.audit_logger.log.assert_not_awaited()

    def test_range_literals(self) -> None:
        assert {
            "interval_seconds": (MIN_INTERVAL_SECONDS, MAX_INTERVAL_SECONDS),
            "max_restart_attempts": (
                MIN_MAX_RESTART_ATTEMPTS,
                MAX_MAX_RESTART_ATTEMPTS,
            ),
            "restart_cooldown_seconds": (
                MIN_RESTART_COOLDOWN_SECONDS,
                MAX_RESTART_COOLDOWN_SECONDS,
            ),
            "step_timeout_seconds": (
                MIN_STEP_TIMEOUT_SECONDS,
                MAX_STEP_TIMEOUT_SECONDS,
            ),
            "max_signals_per_step": (
                MIN_MAX_SIGNALS_PER_STEP,
                MAX_MAX_SIGNALS_PER_STEP,
            ),
        } == _UPDATE_RANGES

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            (field, value)
            for field, (low, high) in _UPDATE_RANGES.items()
            for value in (low - 1, low, high, high + 1)
        ],
    )
    def test_request_range_matches_bot_config(self, field: str, value: int) -> None:
        try:
            BotUpdateFields.model_validate({field: value})
            request_ok = True
        except ValidationError:
            request_ok = False
        try:
            _validate_like_bot_config({field: value})
            config_ok = True
        except ValueError:
            config_ok = False
        assert request_ok == config_ok
