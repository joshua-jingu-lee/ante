"""증권사 어댑터의 오류 메시지가 응답 본문의 원문을 싣지 않는다 (#2782).

HTTP 응답으로 오류를 만드는 네 자리를 가짜 본문으로 태운다.

- A: ``KISBaseAdapter._raise_token_error`` — 200이 아닌 토큰 응답
- B: 같은 함수 — 200인데 ``access_token``이 없는 토큰 응답
- C: ``KISBaseAdapter._handle_response``의 대체 분기
- D: ``KISStreamClient._get_approval_key`` — 200이 아닌 접속키 응답

어디서든 본문의 표식 문자열이 나가지 않고 상태 코드는 남는지, 오류의 클래스·
속성·재시도 판정이 그대로인지 본다. 세 표면(``broker status``의 직접 연결 분기·
IPC의 오류 응답·로그)은 실제 어댑터 함수가 만든 예외로 본다. 외부 주소에는 닿지
않는다 — HTTP 세션은 모두 가짜다.
"""

from __future__ import annotations

import ast
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from ante.broker import error_codes
from ante.broker.exceptions import APIError, AuthenticationError
from ante.broker.kis import KISAdapter, KISErrorClassifier, KISRetryHandler
from ante.broker.kis_stream import KISStreamClient
from ante.contracts.helpers import ipc_error_payload
from ante.contracts.ipc_client_errors import IPCServerNotRunningError
from ante.member.models import Member

MARKER = "FAKE-BODY-MARKER-2782"
OMITTED = "응답 본문 생략"

KIS_CONFIG = {
    "app_key": "TESTAPPKEYFAKE",
    "app_secret": "TESTAPPSECRETFAKE",
    "account_no": "0000000001",
    "is_paper": True,
}

WITH_MESSAGE: dict[str, Any] = {
    "msg_cd": "TESTFAKE01",
    "msg1": "가짜 메시지",
    "echo": MARKER,
}
CODE_ONLY: dict[str, Any] = {"msg_cd": "TESTFAKE02", "echo": MARKER}
NO_FIELD: dict[str, Any] = {"echo": MARKER, "headers": {"appsecret": MARKER}}
TEXT_BODY = f"<html><body>{MARKER} appsecret=TESTSECRETFAKE</body></html>"

DICT_BODIES = {
    "with_message": (WITH_MESSAGE, "가짜 메시지"),
    "code_only": (CODE_ONLY, "응답 코드 TESTFAKE02"),
    "no_field": (NO_FIELD, OMITTED),
}
ALL_BODIES = {**DICT_BODIES, "text": (TEXT_BODY, OMITTED)}


def _raw(body: dict[str, Any] | str) -> str:
    return body if isinstance(body, str) else json.dumps(body)


def _token_code(body: dict[str, Any] | str) -> str:
    if isinstance(body, dict):
        return str(body.get("msg_cd") or body.get("error_code") or "")
    return ""


def _assert_clean(exc: BaseException) -> None:
    assert MARKER not in str(exc)
    assert MARKER not in repr(exc)
    assert exc.__cause__ is None
    assert exc.__context__ is None


class _FakeResponse:
    def __init__(self, status: int, body: dict[str, Any] | str) -> None:
        self.status = status
        self._body = body

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def text(self, encoding: str | None = None, errors: str = "strict") -> str:
        return _raw(self._body)

    async def json(self) -> Any:
        if isinstance(self._body, str):
            return json.loads(self._body)
        return self._body


class _FakeSession:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response
        self.posted: list[str] = []

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.posted.append(url)
        return self._response

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _token_adapter(response: _FakeResponse) -> tuple[KISAdapter, _FakeSession]:
    session = _FakeSession(response)
    adapter = KISAdapter(dict(KIS_CONFIG))
    adapter._session = session
    return adapter, session


def _patch_client_session(
    monkeypatch: pytest.MonkeyPatch, response: _FakeResponse
) -> list[_FakeSession]:
    import aiohttp

    sessions: list[_FakeSession] = []

    def _factory(*args: Any, **kwargs: Any) -> _FakeSession:
        session = _FakeSession(response)
        sessions.append(session)
        return session

    monkeypatch.setattr(aiohttp, "ClientSession", _factory)
    return sessions


async def _token_error(status: int, body: dict[str, Any] | str) -> AuthenticationError:
    adapter, session = _token_adapter(_FakeResponse(status, body))
    with pytest.raises(AuthenticationError) as ei:
        await adapter._issue_token()
    assert len(session.posted) == 1
    return ei.value


async def _response_error(status: int, text: str | bytes) -> APIError:
    adapter = KISAdapter.__new__(KISAdapter)
    response = MagicMock()
    response.status = status
    response.text = AsyncMock(return_value=text)
    with pytest.raises(APIError) as ei:
        await adapter._handle_response(response)
    return ei.value


async def _approval_error(
    monkeypatch: pytest.MonkeyPatch,
    guard: Any,
    status: int,
    body: dict[str, Any] | str,
) -> RuntimeError:
    sessions = _patch_client_session(monkeypatch, _FakeResponse(status, body))
    client = KISStreamClient(
        websocket_url="ws://ops.koreainvestment.com:31000",
        app_key="TESTAPPKEYFAKE",
        app_secret="TESTAPPSECRETFAKE",
        eventbus=MagicMock(),
    )
    with pytest.raises(RuntimeError) as ei:
        await guard.original_get_approval_key(client)
    assert [len(s.posted) for s in sessions] == [1]
    return ei.value


# ── 도우미 ─────────────────────────────────────────────────────────────


class TestDescribeErrorBody:
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ({"msg1": "본문 A", "error_description": "본문 B"}, "본문 A"),
            ({"msg1": "", "error_description": "본문 B"}, "본문 B"),
            ({"msg1": "  ", "msg_cd": "C1"}, "응답 코드 C1"),
            ({"error_code": "C2", "echo": MARKER}, "응답 코드 C2"),
            ({"msg_cd": "C3", "error_code": "C4"}, "응답 코드 C3"),
            ({"msg1": {"nested": MARKER}}, OMITTED),
            ({"msg_cd": ["x", MARKER]}, OMITTED),
            ({}, OMITTED),
            ({"echo": MARKER}, OMITTED),
            (TEXT_BODY, OMITTED),
            (TEXT_BODY.encode(), OMITTED),
            ("", OMITTED),
            (None, OMITTED),
            ([MARKER], OMITTED),
        ],
    )
    def test_summary(self, body: Any, expected: str) -> None:
        assert error_codes.describe_error_body(body) == expected


# ── A·B: 토큰 발급 ────────────────────────────────────────────────────


class TestTokenError:
    @pytest.mark.parametrize("case", sorted(ALL_BODIES))
    async def test_non_200(self, case: str) -> None:
        body, summary = ALL_BODIES[case]
        exc = await _token_error(401, body)
        _assert_clean(exc)
        assert str(exc) == f"인증 실패 (HTTP 401): {summary}"
        assert type(exc) is AuthenticationError
        assert exc.error_code == _token_code(body)
        assert KISErrorClassifier.classify(exc) == (False, False)

    @pytest.mark.parametrize("case", sorted(DICT_BODIES))
    async def test_200_without_access_token(self, case: str) -> None:
        body, summary = DICT_BODIES[case]
        exc = await _token_error(200, body)
        _assert_clean(exc)
        assert str(exc) == f"인증 실패 (HTTP 200): {summary}"
        assert type(exc) is AuthenticationError
        assert exc.error_code == _token_code(body)


# ── C: 응답 처리의 대체 분기 ──────────────────────────────────────────


class TestHandleResponseFallback:
    @pytest.mark.parametrize(("status", "retryable"), [(500, True), (401, False)])
    @pytest.mark.parametrize("case", sorted(ALL_BODIES))
    @pytest.mark.parametrize("as_bytes", [False, True], ids=["str", "bytes"])
    async def test_fallback(
        self, case: str, status: int, retryable: bool, as_bytes: bool
    ) -> None:
        body, summary = ALL_BODIES[case]
        raw = _raw(body)
        exc = await _response_error(status, raw.encode() if as_bytes else raw)
        _assert_clean(exc)
        assert str(exc) == f"HTTP {status}: {summary}"
        assert type(exc) is APIError
        assert exc.error_code == ""
        assert exc.status_code == status
        assert exc.retryable is retryable

    async def test_rt_cd_zero_message_is_not_promoted(self) -> None:
        body = {"rt_cd": "0", "msg_cd": "APBK0013", "msg1": "가짜", "echo": MARKER}
        exc = await _response_error(500, json.dumps(body))
        _assert_clean(exc)
        assert str(exc) == "HTTP 500: 가짜"
        assert exc.error_code == ""
        assert exc.retryable is True

    async def test_empty_body(self) -> None:
        exc = await _response_error(503, "")
        assert str(exc) == f"HTTP 503: {OMITTED}"
        assert exc.retryable is True

    async def test_promoted_path_is_unchanged(self) -> None:
        body = {"rt_cd": "1", "msg_cd": "APBK0013", "msg1": "가짜 사업 오류"}
        exc = await _response_error(500, json.dumps(body))
        assert str(exc) == "KIS API Error [APBK0013]: 가짜 사업 오류"
        assert exc.error_code == "APBK0013"
        assert exc.retryable is False


# ── D: 접속키 발급 ────────────────────────────────────────────────────


class TestApprovalKeyError:
    @pytest.mark.parametrize("case", sorted(ALL_BODIES))
    async def test_non_200(
        self,
        case: str,
        monkeypatch: pytest.MonkeyPatch,
        kis_stream_external_guard: Any,
    ) -> None:
        body, summary = ALL_BODIES[case]
        exc = await _approval_error(monkeypatch, kis_stream_external_guard, 403, body)
        _assert_clean(exc)
        assert str(exc) == f"WebSocket 접속키 발급 실패: HTTP 403: {summary}"
        assert type(exc) is RuntimeError


# ── 표면: broker status·IPC·로그 ──────────────────────────────────────

_MASTER = Member(
    member_id="test-master",
    type="human",
    role="master",
    org="default",
    name="Test Master",
    status="active",
)


@pytest.fixture
def _bypass_auth() -> Iterator[None]:
    with patch(
        "ante.cli.main.authenticate_member",
        side_effect=lambda ctx: ctx.obj.update({"member": _MASTER}),
    ):
        yield


def _account_service() -> MagicMock:
    async def _get_broker(account_id: str) -> KISAdapter:
        adapter = KISAdapter(dict(KIS_CONFIG))
        await adapter.connect()
        return adapter

    account = MagicMock()
    account.get_broker = AsyncMock(side_effect=_get_broker)
    return account


class TestSurfaces:
    @pytest.mark.usefixtures("_bypass_auth")
    @pytest.mark.parametrize("case", sorted(ALL_BODIES))
    def test_broker_status_direct(
        self,
        case: str,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from ante.cli.main import cli

        body, summary = ALL_BODIES[case]
        sessions = _patch_client_session(monkeypatch, _FakeResponse(401, body))
        account = _account_service()
        db = AsyncMock()
        caplog.set_level(logging.DEBUG)
        with (
            patch(
                "ante.cli.commands.ipc_helpers.ipc_send",
                new=AsyncMock(side_effect=IPCServerNotRunningError("not running")),
            ),
            patch(
                "ante.cli.commands.broker._create_account_service",
                new=AsyncMock(return_value=(account, db)),
            ),
        ):
            result = CliRunner(mix_stderr=False).invoke(
                cli,
                ["--format", "json", "broker", "status", "--account", "acc-1"],
                env={"ANTE_MEMBER_TOKEN": ""},
                catch_exceptions=False,
            )
        assert result.exit_code == 0
        assert MARKER not in result.stdout
        assert MARKER not in result.stderr
        assert MARKER not in caplog.text
        payload = json.loads(result.stdout)
        assert payload == {
            "status": "ok",
            "message": "",
            "data": {
                "connected": False,
                "healthy": False,
                "error": f"인증 실패 (HTTP 401): {summary}",
            },
        }
        assert [len(s.posted) for s in sessions] == [1]

    @pytest.mark.parametrize("case", sorted(ALL_BODIES))
    async def test_ipc_error_response_and_dispatch_log(
        self,
        case: str,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from ante.core.registry import ServiceRegistry
        from ante.ipc.registry import CommandRegistry, register_all_handlers
        from ante.ipc.server import IPCServer, IPCServerState

        body, summary = ALL_BODIES[case]
        _patch_client_session(monkeypatch, _FakeResponse(401, body))
        registry = CommandRegistry()
        register_all_handlers(registry)
        server = IPCServer(
            "/tmp/unused.sock",
            ServiceRegistry(
                account=_account_service(),
                bot_manager=MagicMock(),
                treasury_manager=MagicMock(),
                dynamic_config=MagicMock(),
                approval=MagicMock(),
                reconciler=MagicMock(),
                eventbus=MagicMock(),
                audit_logger=MagicMock(),
            ),
            registry,
        )
        server._state = IPCServerState.RUNNING
        caplog.set_level(logging.DEBUG)

        response = await server._dispatch(
            {
                "id": "req-1",
                "command": "broker.status",
                "args": {"account_id": "acc-1"},
                "actor": "ops",
            }
        )

        assert response == {
            "id": "req-1",
            "status": "error",
            "error": {
                "code": "BROKER_AUTH_FAILED",
                "message": f"인증 실패 (HTTP 401): {summary}",
            },
        }
        assert "IPC 커맨드 실행 오류" in caplog.text
        assert MARKER not in caplog.text

    @pytest.mark.parametrize("case", sorted(ALL_BODIES))
    async def test_ipc_payload_of_each_site(
        self,
        case: str,
        monkeypatch: pytest.MonkeyPatch,
        kis_stream_external_guard: Any,
    ) -> None:
        body, _ = ALL_BODIES[case]
        errors: list[BaseException] = [
            await _token_error(401, body),
            await _response_error(500, _raw(body)),
            await _approval_error(monkeypatch, kis_stream_external_guard, 403, body),
        ]
        if isinstance(body, dict):
            errors.append(await _token_error(200, body))
        for exc in errors:
            payload = ipc_error_payload(exc)
            assert MARKER not in payload["message"]
            assert payload["message"] == str(exc)

    @pytest.mark.parametrize("case", sorted(ALL_BODIES))
    async def test_retry_log(self, case: str, caplog: pytest.LogCaptureFixture) -> None:
        body, summary = ALL_BODIES[case]
        exc = await _response_error(503, _raw(body))
        caplog.set_level(logging.DEBUG)
        with patch("ante.broker.kis.asyncio.sleep", new=AsyncMock()):
            await KISRetryHandler(backoff_base=0.0).wait_and_log(0, 2, "TESTTR", exc)
        assert f"HTTP 503: {summary}" in caplog.text
        assert MARKER not in caplog.text


# ── AST 불변식: 직속 구조 ─────────────────────────────────────────────

BROKER_DIR = Path(__file__).resolve().parents[2] / "src" / "ante" / "broker"
_BODY_READERS = frozenset({"text", "json"})
_HELPER = "describe_error_body"


def _body_names(fn: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            value, targets = node.value, node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            value, targets = node.value, [node.target]
        else:
            continue
        if (
            isinstance(value, ast.Await)
            and isinstance(value.value, ast.Call)
            and isinstance(value.value.func, ast.Attribute)
            and value.value.func.attr in _BODY_READERS
        ):
            names.update(t.id for t in targets if isinstance(t, ast.Name))
    return names


def _is_json_dumps(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "dumps"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "json"
    )


def _direct(arg: ast.AST, names: set[str]) -> bool:
    if isinstance(arg, ast.Name):
        return arg.id in names
    if isinstance(arg, ast.JoinedStr):
        return any(
            isinstance(v, ast.FormattedValue) and _direct(v.value, names)
            for v in arg.values
        )
    if _is_json_dumps(arg):
        assert isinstance(arg, ast.Call)
        return any(_direct(a, names) for a in arg.args)
    return False


def _sinks(fn: ast.AST) -> Iterator[ast.Call]:
    for node in ast.walk(fn):
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            yield node.exc
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "logger"
        ) or _is_json_dumps(node):
            assert isinstance(node, ast.Call)
            yield node


def _violations(source: str, filename: str) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        names = _body_names(fn)
        if not names:
            continue
        for call in _sinks(fn):
            args = [*call.args, *(k.value for k in call.keywords)]
            if any(_direct(a, names) for a in args):
                found.add((filename, fn.name))
    return found


def _readers(source: str, filename: str) -> set[tuple[str, str]]:
    return {
        (filename, fn.name)
        for fn in ast.walk(ast.parse(source))
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and _body_names(fn)
    }


def _broker_sources() -> list[tuple[str, str]]:
    return [(p.name, p.read_text()) for p in sorted(BROKER_DIR.glob("*.py"))]


_PRE_FIX_SHAPES = """
async def _handle_response(self, response):
    if response.status != 200:
        text = await response.text()
        raise APIError(f"HTTP {response.status}: {text}")

async def _get_approval_key(self):
    async with session.post(url) as resp:
        if resp.status != 200:
            text = await resp.text()
            raise RuntimeError(f"WebSocket 접속키 발급 실패: {text}")

async def _logged(self, resp):
    body: str = await resp.json()
    logger.warning("x %s", json.dumps(body))
"""


class TestAstInvariant:
    def test_pre_fix_shapes_are_caught(self) -> None:
        assert _violations(_PRE_FIX_SHAPES, "s.py") == {
            ("s.py", "_handle_response"),
            ("s.py", "_get_approval_key"),
            ("s.py", "_logged"),
        }

    def test_scanned_functions_include_the_two_sites(self) -> None:
        readers: set[tuple[str, str]] = set()
        for name, source in _broker_sources():
            readers |= _readers(source, name)
        assert {
            ("kis.py", "_handle_response"),
            ("kis_stream.py", "_get_approval_key"),
        } <= readers

    def test_no_body_name_reaches_raise_log_or_dump(self) -> None:
        found: set[tuple[str, str]] = set()
        for name, source in _broker_sources():
            found |= _violations(source, name)
        assert found == set()

    def test_the_two_sites_use_the_helper(self) -> None:
        for name, fn_name in (
            ("kis.py", "_handle_response"),
            ("kis_stream.py", "_get_approval_key"),
            ("kis.py", "_raise_token_error"),
        ):
            tree = ast.parse((BROKER_DIR / name).read_text())
            fns = [
                fn
                for fn in ast.walk(tree)
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                and fn.name == fn_name
            ]
            assert len(fns) == 1
            calls = [
                n
                for n in ast.walk(fns[0])
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id == _HELPER
            ]
            assert calls, (name, fn_name)
