"""UTF-8로 읽히지 않는 KIS 응답 본문도 UTF-8 본문과 같은 분류로 끝난다 (#3415).

가짜 응답은 aiohttp의 실제 ``ClientResponse.text``·``json``·``get_encoding``을
빌려 디코드 규칙을 흉내 내지 않는다. 세션은 모두 가짜라 외부 주소에 닿지 않는다.
각 칸은 디코드할 수 없는 본문과 같은 칸의 대조(UTF-8 본문 — 200의 칸은 UTF-8의
JSON이 아닌 본문)를 나란히 태워 예외의 종류·오류 코드·상태 코드·재시도 가능
여부·요청 수·차단기 기록 수가 같은지 본다.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import aiohttp
import pytest
import yarl
from multidict import CIMultiDict, CIMultiDictProxy

import ante.broker.kis as kis_module
from ante.broker.exceptions import APIError, AuthenticationError
from ante.broker.kis import KISAdapter, KISDomesticAdapter
from ante.broker.kis_stream import KISStreamClient

MARKER = "FAKE-MARKER-3415"
UNKNOWN = "order_outcome_unknown"
BUY_TR = "VTTC0012U"
CANCEL_TR = "VTTC0013U"
QUERY_TR = "VTTC8434R"
URL = "https://example.invalid/uapi/domestic-stock/v1/trading/order-cash"
MAX_ORDER = kis_module.DEFAULT_MAX_RETRIES_ORDER
MAX_QUERY = kis_module.DEFAULT_MAX_RETRIES_QUERY

HTML = "text/html"
JSON_CT = "application/json"
UNDECODABLE = "응답 본문을 디코드하지 못했다"

_PAGE = f"<html><body>{MARKER} 서버 점검 중입니다</body></html>"
EUC_PAGE = _PAGE.encode("euc-kr")
UTF_PAGE = _PAGE.encode("utf-8")
UTF_NOT_JSON = f"<html>{MARKER}</html>".encode()


def _json_bytes(body: dict[str, Any], encoding: str) -> bytes:
    return json.dumps(body, ensure_ascii=False).encode(encoding)


_SUCCESS = {
    "rt_cd": "0",
    "msg_cd": "APBK0013",
    "msg1": "주문 전송 완료 되었습니다.",
    "echo": MARKER,
    "output": {"ODNO": "0000001", "KRX_FWDG_ORD_ORGNO": "00950"},
}
EUC_SUCCESS = _json_bytes(_SUCCESS, "euc-kr")
_TRANSIENT = {
    "rt_cd": "1",
    "msg_cd": "EGW00201",
    "msg1": "초당 거래건수를 초과하였습니다.",
    "echo": MARKER,
}
_PERMANENT = {
    "rt_cd": "1",
    "msg_cd": "APBK0013",
    "msg1": "가짜 한글 사업 오류",
    "echo": MARKER,
}


class _Resp:
    """aiohttp의 실제 본문 읽기 함수를 빌린 가짜 응답."""

    text = aiohttp.ClientResponse.text
    json = aiohttp.ClientResponse.json
    get_encoding = aiohttp.ClientResponse.get_encoding

    def __init__(self, status: int, body: bytes, content_type: str) -> None:
        self.status = status
        self._body = body
        self.headers = CIMultiDictProxy(CIMultiDict({"Content-Type": content_type}))
        url = yarl.URL(URL)
        self.request_info = aiohttp.RequestInfo(url, "POST", self.headers, url)
        self.history = ()

    @staticmethod
    def _resolve_charset(resp: Any, body: bytes) -> str:
        return "utf-8"

    async def read(self) -> bytes:
        return self._body

    async def __aenter__(self) -> _Resp:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Session:
    """요청마다 같은 상태·본문의 새 가짜 응답을 돌려주고 요청 수를 센다."""

    def __init__(self, status: int, body: bytes, content_type: str) -> None:
        self._spec = (status, body, content_type)
        self.sends = 0

    def _next(self) -> _Resp:
        self.sends += 1
        return _Resp(*self._spec)

    def post(self, url: str, **kwargs: Any) -> _Resp:
        return self._next()

    def get(self, url: str, **kwargs: Any) -> _Resp:
        return self._next()

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


@dataclass(frozen=True)
class Outcome:
    exc: BaseException
    sends: int
    breaker: int

    @property
    def signature(self) -> tuple[Any, ...]:
        return (
            type(self.exc),
            getattr(self.exc, "error_code", None),
            getattr(self.exc, "status_code", None),
            getattr(self.exc, "retryable", None),
            self.sends,
            self.breaker,
        )


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    stack = [exc]
    while stack:
        cur = stack.pop()
        if any(cur is s for s in seen):
            continue
        seen.append(cur)
        stack.extend(e for e in (cur.__cause__, cur.__context__) if e is not None)
    return seen


def _assert_clean(exc: BaseException) -> None:
    for link in _chain(exc):
        assert not isinstance(link, UnicodeDecodeError), repr(link)
        assert MARKER not in str(link)
        assert MARKER not in repr(link)
        assert all(MARKER not in repr(a) for a in link.args)


async def _adapter_request(
    tr_id: str, status: int, body: bytes, content_type: str
) -> Outcome:
    adapter = KISDomesticAdapter(
        config={
            "app_key": "fake-key",
            "app_secret": "fake-secret",
            "account_no": "0000000001",
            "is_paper": True,
        }
    )

    async def _noop() -> None:
        return None

    adapter._ensure_authenticated = _noop  # type: ignore[method-assign]
    adapter._rate_limit_wait = _noop  # type: ignore[method-assign]
    adapter._retry_handler._backoff_base = 0.0
    session = _Session(status, body, content_type)
    adapter._session = session
    method = "GET" if tr_id == QUERY_TR else "POST"
    with pytest.raises(Exception) as ei:
        await adapter._request_with_cont(method, URL, tr_id, json_data={"fake": 1})
    return Outcome(ei.value, session.sends, adapter.circuit_breaker.failure_count)


async def _token(status: int, body: bytes, content_type: str) -> Outcome:
    adapter = KISAdapter(
        {
            "app_key": "TESTAPPKEYFAKE3415",
            "app_secret": "TESTAPPSECRETFAKE",
            "account_no": "0000000001",
            "is_paper": True,
        }
    )
    session = _Session(status, body, content_type)
    adapter._session = session
    with pytest.raises(Exception) as ei:
        await adapter._issue_token()
    return Outcome(ei.value, session.sends, adapter.circuit_breaker.failure_count)


async def _approval(
    monkeypatch: pytest.MonkeyPatch,
    guard: Any,
    status: int,
    body: bytes,
    content_type: str,
) -> Outcome:
    sessions: list[_Session] = []

    def _factory(*args: Any, **kwargs: Any) -> _Session:
        session = _Session(status, body, content_type)
        sessions.append(session)
        return session

    monkeypatch.setattr(aiohttp, "ClientSession", _factory)
    client = KISStreamClient(
        websocket_url="ws://ops.koreainvestment.com:31000",
        app_key="TESTAPPKEYFAKE",
        app_secret="TESTAPPSECRETFAKE",
        eventbus=MagicMock(),
    )
    with pytest.raises(Exception) as ei:
        await guard.original_get_approval_key(client)
    return Outcome(ei.value, sum(s.sends for s in sessions), 0)


@pytest.fixture
def _log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG)
    return caplog


def _assert_log_clean(caplog: pytest.LogCaptureFixture) -> None:
    assert MARKER not in caplog.text
    assert "UnicodeDecodeError" not in caplog.text


# ── 요청 처리: 칸마다 디코드 불가 본문 대 대조 ─────────────────────────

_REQUEST_CELLS: list[tuple[str, str, int, bytes, str, bytes, str]] = [
    ("buy_503_html", BUY_TR, 503, EUC_PAGE, HTML, UTF_PAGE, HTML),
    ("buy_400_html", BUY_TR, 400, EUC_PAGE, HTML, UTF_PAGE, HTML),
    ("buy_200_json", BUY_TR, 200, EUC_SUCCESS, JSON_CT, UTF_NOT_JSON, JSON_CT),
    ("cancel_503_html", CANCEL_TR, 503, EUC_PAGE, HTML, UTF_PAGE, HTML),
    ("query_503_html", QUERY_TR, 503, EUC_PAGE, HTML, UTF_PAGE, HTML),
    ("query_200_json", QUERY_TR, 200, EUC_SUCCESS, JSON_CT, UTF_NOT_JSON, JSON_CT),
    (
        "buy_503_registered_code",
        BUY_TR,
        503,
        _json_bytes(_TRANSIENT, "euc-kr"),
        JSON_CT,
        _json_bytes(_TRANSIENT, "utf-8"),
        JSON_CT,
    ),
]

_EXPECTED: dict[str, tuple[Any, ...]] = {
    "buy_503_html": (APIError, UNKNOWN, 503, False, 1, 1),
    "buy_400_html": (APIError, "", 400, False, 1, 0),
    "buy_200_json": (APIError, UNKNOWN, 0, False, 1, 0),
    "cancel_503_html": (APIError, "", 503, True, MAX_ORDER + 1, MAX_ORDER + 1),
    "query_503_html": (APIError, "", 503, True, MAX_QUERY + 1, MAX_QUERY + 1),
    "query_200_json": (json.JSONDecodeError, None, None, None, 1, 0),
}


class TestRequestCells:
    @pytest.mark.parametrize(
        ("case", "tr_id", "status", "body", "ctype", "control", "control_ctype"),
        _REQUEST_CELLS,
        ids=[c[0] for c in _REQUEST_CELLS],
    )
    async def test_same_as_control(
        self,
        case: str,
        tr_id: str,
        status: int,
        body: bytes,
        ctype: str,
        control: bytes,
        control_ctype: str,
        _log: pytest.LogCaptureFixture,
    ) -> None:
        got = await _adapter_request(tr_id, status, body, ctype)
        _assert_clean(got.exc)
        _assert_log_clean(_log)
        want = await _adapter_request(tr_id, status, control, control_ctype)
        assert got.signature == want.signature
        if case in _EXPECTED:
            assert got.signature == _EXPECTED[case]
        if status == 200:
            assert str(got.exc) != str(want.exc)
            assert UNDECODABLE not in str(want.exc)

    async def test_new_order_server_error_is_unknown_and_sent_once(self) -> None:
        got = await _adapter_request(BUY_TR, 503, EUC_PAGE, HTML)
        assert isinstance(got.exc, APIError)
        assert got.exc.error_code == UNKNOWN
        assert got.sends == 1
        assert "주문 접수 여부 미상" in str(got.exc)
        assert str(got.exc) == str(
            (await _adapter_request(BUY_TR, 503, UTF_PAGE, HTML)).exc
        )

    async def test_new_order_undecodable_200_is_unknown_and_sent_once(self) -> None:
        got = await _adapter_request(BUY_TR, 200, EUC_SUCCESS, JSON_CT)
        assert isinstance(got.exc, APIError)
        assert got.exc.error_code == UNKNOWN
        assert got.exc.retryable is False
        assert got.sends == 1
        assert isinstance(got.exc.__cause__, json.JSONDecodeError)
        assert got.exc.__cause__.doc == ""

    async def test_new_order_400_is_a_clear_rejection(self) -> None:
        got = await _adapter_request(BUY_TR, 400, EUC_PAGE, HTML)
        assert isinstance(got.exc, APIError)
        assert got.exc.error_code != UNKNOWN
        assert got.exc.status_code == 400
        assert got.exc.retryable is False
        assert str(got.exc) == "HTTP 400: 응답 본문 생략"

    async def test_partially_broken_body_keeps_registered_code(self) -> None:
        got = await _adapter_request(
            BUY_TR, 503, _json_bytes(_TRANSIENT, "euc-kr"), JSON_CT
        )
        assert isinstance(got.exc, APIError)
        assert got.exc.error_code == "EGW00201"
        assert got.exc.status_code == 503

    async def test_declared_charset_reads_the_message(self) -> None:
        declared = await _adapter_request(
            QUERY_TR,
            500,
            _json_bytes(_PERMANENT, "euc-kr"),
            f"{JSON_CT}; charset=euc-kr",
        )
        control = await _adapter_request(
            QUERY_TR, 500, _json_bytes(_PERMANENT, "utf-8"), JSON_CT
        )
        assert str(declared.exc) == "KIS API Error [APBK0013]: 가짜 한글 사업 오류"
        assert str(declared.exc) == str(control.exc)
        assert declared.signature == control.signature


# ── 토큰 발급·접속키 발급의 200이 아닌 응답 ────────────────────────────


class TestTokenAndApproval:
    async def test_token_500(self, _log: pytest.LogCaptureFixture) -> None:
        got = await _token(500, EUC_PAGE, HTML)
        _assert_clean(got.exc)
        _assert_log_clean(_log)
        want = await _token(500, UTF_PAGE, HTML)
        assert type(got.exc) is AuthenticationError
        assert str(got.exc) == "인증 실패 (HTTP 500): 응답 본문 생략"
        assert str(got.exc) == str(want.exc)
        assert got.signature == want.signature
        assert got.sends == 1

    async def test_approval_500(
        self,
        monkeypatch: pytest.MonkeyPatch,
        kis_stream_external_guard: Any,
        _log: pytest.LogCaptureFixture,
    ) -> None:
        got = await _approval(
            monkeypatch, kis_stream_external_guard, 500, EUC_PAGE, HTML
        )
        _assert_clean(got.exc)
        _assert_log_clean(_log)
        want = await _approval(
            monkeypatch, kis_stream_external_guard, 500, UTF_PAGE, HTML
        )
        assert type(got.exc) is RuntimeError
        assert str(got.exc) == "WebSocket 접속키 발급 실패: HTTP 500: 응답 본문 생략"
        assert str(got.exc) == str(want.exc)
        assert got.sends == want.sends == 1


# ── 접속키 발급의 200 응답: 키를 얻지 못하면 200이 아닌 응답과 같은 오류 (#3418) ──

APPROVAL_200 = "WebSocket 접속키 발급 실패: HTTP 200: "
OMITTED = "응답 본문 생략"


def _jb(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


_APPROVAL_200_CELLS: list[tuple[str, bytes, str, str]] = [
    ("no_key", _jb({"echo": MARKER}), JSON_CT, OMITTED),
    ("empty_object", b"{}", JSON_CT, OMITTED),
    ("list", _jb([MARKER]), JSON_CT, OMITTED),
    ("string", _jb(MARKER), JSON_CT, OMITTED),
    ("null", b"null", JSON_CT, OMITTED),
    ("empty_body", b"", JSON_CT, OMITTED),
    ("not_json", UTF_NOT_JSON, JSON_CT, OMITTED),
    ("html_content_type", UTF_PAGE, HTML, OMITTED),
    ("undecodable", EUC_SUCCESS, JSON_CT, OMITTED),
    ("key_null", _jb({"approval_key": None, "echo": MARKER}), JSON_CT, OMITTED),
    ("key_empty", _jb({"approval_key": "", "echo": MARKER}), JSON_CT, OMITTED),
    ("key_number", _jb({"approval_key": 123, "echo": MARKER}), JSON_CT, OMITTED),
    ("msg1", _jb({"msg1": "M", "echo": MARKER}), JSON_CT, "M"),
]


async def _approval_call(
    monkeypatch: pytest.MonkeyPatch,
    guard: Any,
    resp: Any,
) -> tuple[Any, int]:
    sends: list[int] = []

    class _OneSession(_Session):
        def _next(self) -> Any:
            sends.append(1)
            return resp

    def _factory(*args: Any, **kwargs: Any) -> _Session:
        return _OneSession(0, b"", JSON_CT)

    monkeypatch.setattr(aiohttp, "ClientSession", _factory)
    client = KISStreamClient(
        websocket_url="ws://ops.koreainvestment.com:31000",
        app_key="TESTAPPKEYFAKE",
        app_secret="TESTAPPSECRETFAKE",
        eventbus=MagicMock(),
    )
    try:
        value: Any = await guard.original_get_approval_key(client)
    except Exception as exc:
        value = exc
    return value, len(sends)


class _ReadFails(_Resp):
    def __init__(self, error: BaseException) -> None:
        super().__init__(200, b"", JSON_CT)
        self._body = None
        self._error = error

    async def read(self) -> bytes:
        raise self._error


class TestApproval200:
    @pytest.mark.parametrize(
        ("case", "body", "ctype", "summary"),
        _APPROVAL_200_CELLS,
        ids=[c[0] for c in _APPROVAL_200_CELLS],
    )
    async def test_failure_is_one_approval_error(
        self,
        case: str,
        body: bytes,
        ctype: str,
        summary: str,
        monkeypatch: pytest.MonkeyPatch,
        kis_stream_external_guard: Any,
        _log: pytest.LogCaptureFixture,
    ) -> None:
        exc, sends = await _approval_call(
            monkeypatch, kis_stream_external_guard, _Resp(200, body, ctype)
        )
        assert type(exc) is RuntimeError, repr(exc)
        assert str(exc) == APPROVAL_200 + summary
        assert exc.__cause__ is None
        assert exc.__context__ is None
        _assert_clean(exc)
        _assert_log_clean(_log)
        assert sends == 1

    async def test_non_empty_string_key_is_returned(
        self,
        monkeypatch: pytest.MonkeyPatch,
        kis_stream_external_guard: Any,
    ) -> None:
        body = _jb({"approval_key": "k", "echo": MARKER})
        got, sends = await _approval_call(
            monkeypatch, kis_stream_external_guard, _Resp(200, body, JSON_CT)
        )
        assert got == "k"
        assert sends == 1

    async def test_non_200_message_unchanged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        kis_stream_external_guard: Any,
    ) -> None:
        body = _jb({"msg1": "가짜 거절", "echo": MARKER})
        got, _ = await _approval_call(
            monkeypatch, kis_stream_external_guard, _Resp(403, body, JSON_CT)
        )
        assert type(got) is RuntimeError
        assert str(got) == "WebSocket 접속키 발급 실패: HTTP 403: 가짜 거절"

    @pytest.mark.parametrize(
        "error",
        [aiohttp.ClientPayloadError("fake cut"), TimeoutError()],
        ids=["payload_cut", "timeout"],
    )
    async def test_read_cut_and_timeout_propagate_as_before(
        self,
        error: BaseException,
        monkeypatch: pytest.MonkeyPatch,
        kis_stream_external_guard: Any,
    ) -> None:
        got, sends = await _approval_call(
            monkeypatch, kis_stream_external_guard, _ReadFails(error)
        )
        assert got is error
        assert sends == 1

    async def test_cancel_during_read_propagates(
        self,
        monkeypatch: pytest.MonkeyPatch,
        kis_stream_external_guard: Any,
    ) -> None:
        error = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError) as ei:
            await _approval_call(
                monkeypatch, kis_stream_external_guard, _ReadFails(error)
            )
        assert ei.value is error


# ── 본문 해석 단계의 다른 예외도 같은 상태의 대조와 같은 분류 (#3491) ──

_PARSE_ERRORS = (LookupError, RecursionError, UnicodeError)
_DEEP = b"[" * 100000 + MARKER.encode()
_JSON_P1 = f"{JSON_CT}; charset=base64"
_HTML_P1 = f"{HTML}; charset=base64"
_JSON_P2 = f"{JSON_CT}; charset=undefined"
_TRANSIENT_UTF = _json_bytes(_TRANSIENT, "utf-8")
_SUCCESS_UTF = _json_bytes(_SUCCESS, "utf-8")

_NON_200_BODIES: list[tuple[str, bytes, str]] = [
    ("p1", _TRANSIENT_UTF, _JSON_P1),
    ("p1_text", UTF_PAGE, _HTML_P1),
    ("p2", _TRANSIENT_UTF, _JSON_P2),
    ("p3", _DEEP, JSON_CT),
]
_OK_BODIES: list[tuple[str, bytes, str]] = [
    ("p1", _SUCCESS_UTF, _JSON_P1),
    ("p2", _SUCCESS_UTF, _JSON_P2),
    ("p3", _DEEP, JSON_CT),
]
_STATUSES = {
    "buy": (BUY_TR, (500, 502, 503, 504, 400, 429)),
    "cancel": (CANCEL_TR, (503, 400, 429)),
    "query": (QUERY_TR, (503, 400, 429)),
}

_PARSE_CELLS: list[tuple[str, str, int, bytes, str, bytes, str]] = [
    (f"{name}_{status}_{bid}", tr_id, status, body, ctype, UTF_PAGE, HTML)
    for name, (tr_id, statuses) in _STATUSES.items()
    for status in statuses
    for bid, body, ctype in _NON_200_BODIES
] + [
    (f"{name}_200_{bid}", tr_id, 200, body, ctype, UTF_NOT_JSON, JSON_CT)
    for name, (tr_id, _) in _STATUSES.items()
    for bid, body, ctype in _OK_BODIES
]


def _assert_log_names_clean(caplog: pytest.LogCaptureFixture) -> None:
    _assert_log_clean(caplog)
    for kind in _PARSE_ERRORS:
        assert kind.__name__ not in caplog.text


class _ReadFailsWith(_Resp):
    def __init__(self, status: int, error: BaseException) -> None:
        super().__init__(status, b"", HTML)
        self._body = None
        self._error = error

    async def read(self) -> bytes:
        raise self._error


class _ReadFailsSession(_Session):
    def __init__(self, status: int, error: BaseException) -> None:
        super().__init__(status, b"", HTML)
        self._error = error

    def _next(self) -> _Resp:
        self.sends += 1
        return _ReadFailsWith(self._spec[0], self._error)


async def _adapter_request_on(tr_id: str, session: _Session) -> Outcome:
    adapter = KISDomesticAdapter(
        config={
            "app_key": "fake-key",
            "app_secret": "fake-secret",
            "account_no": "0000000001",
            "is_paper": True,
        }
    )

    async def _noop() -> None:
        return None

    adapter._ensure_authenticated = _noop  # type: ignore[method-assign]
    adapter._rate_limit_wait = _noop  # type: ignore[method-assign]
    adapter._retry_handler._backoff_base = 0.0
    adapter._session = session
    method = "GET" if tr_id == QUERY_TR else "POST"
    with pytest.raises(Exception) as ei:
        await adapter._request_with_cont(method, URL, tr_id, json_data={"fake": 1})
    return Outcome(ei.value, session.sends, adapter.circuit_breaker.failure_count)


class TestParseStageErrors:
    async def test_new_order_429_control_send_count(self) -> None:
        want = await _adapter_request(BUY_TR, 429, UTF_PAGE, HTML)
        assert want.signature == (
            APIError,
            "",
            429,
            True,
            MAX_ORDER + 1,
            MAX_ORDER + 1,
        )
        got = await _adapter_request(BUY_TR, 429, _TRANSIENT_UTF, _JSON_P1)
        assert got.sends == want.sends
        assert got.signature == want.signature

    @pytest.mark.parametrize(
        ("case", "tr_id", "status", "body", "ctype", "control", "control_ctype"),
        _PARSE_CELLS,
        ids=[c[0] for c in _PARSE_CELLS],
    )
    async def test_same_as_control(
        self,
        case: str,
        tr_id: str,
        status: int,
        body: bytes,
        ctype: str,
        control: bytes,
        control_ctype: str,
        _log: pytest.LogCaptureFixture,
    ) -> None:
        got = await _adapter_request(tr_id, status, body, ctype)
        _assert_clean(got.exc)
        assert not any(isinstance(e, _PARSE_ERRORS) for e in _chain(got.exc))
        _assert_log_names_clean(_log)
        want = await _adapter_request(tr_id, status, control, control_ctype)
        assert got.signature == want.signature
        if tr_id == BUY_TR and status != 400 and status != 429:
            assert got.signature[1] == UNKNOWN
            assert got.sends == 1
        if status == 200:
            link = got.exc.__cause__ if tr_id == BUY_TR else got.exc
            assert isinstance(link, json.JSONDecodeError)
            assert link.msg == UNDECODABLE
            assert link.doc == ""
        else:
            assert str(got.exc).endswith(str(want.exc).split(": ", 1)[-1])

    @pytest.mark.parametrize(
        ("tr_id", "status"),
        [(BUY_TR, 503), (QUERY_TR, 503), (CANCEL_TR, 429)],
        ids=["buy", "query", "cancel"],
    )
    async def test_read_cut_on_non_200_propagates_as_before(
        self, tr_id: str, status: int
    ) -> None:
        error = aiohttp.ClientPayloadError("fake cut")
        got = await _adapter_request_on(tr_id, _ReadFailsSession(status, error))
        if tr_id == BUY_TR:
            assert isinstance(got.exc, APIError)
            assert got.exc.error_code == UNKNOWN
            assert got.exc.__cause__ is error
            assert got.sends == 1
        else:
            assert got.exc is error

    async def test_readable_200_failures_keep_their_exception(self) -> None:
        not_json = await _adapter_request(QUERY_TR, 200, UTF_NOT_JSON, JSON_CT)
        assert type(not_json.exc) is json.JSONDecodeError
        assert not_json.exc.msg != UNDECODABLE
        wrong_type = await _adapter_request(QUERY_TR, 200, UTF_PAGE, HTML)
        assert type(wrong_type.exc) is aiohttp.ContentTypeError

    async def test_cancel_during_non_200_read_propagates(self) -> None:
        error = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError) as ei:
            await _adapter_request_on(QUERY_TR, _ReadFailsSession(503, error))
        assert ei.value is error


# ── AST 불변식: 본문의 텍스트 읽기는 읽히지 않는 바이트를 대체한다 ──────

BROKER_DIR = Path(__file__).resolve().parents[2] / "src" / "ante" / "broker"


def _text_reads(source: str) -> list[tuple[str, bool]]:
    found: list[tuple[str, bool]] = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Await)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Attribute)
                and node.value.func.attr == "text"
            ):
                replaced = any(
                    k.arg == "errors"
                    and isinstance(k.value, ast.Constant)
                    and k.value.value == "replace"
                    for k in node.value.keywords
                )
                found.append((fn.name, replaced))
    return found


class TestTextReadInvariant:
    def test_pre_fix_shape_is_caught(self) -> None:
        src = "async def f(r):\n    t = await r.text()\n"
        assert _text_reads(src) == [("f", False)]

    def test_every_text_read_replaces_and_sites_are_fixed(self) -> None:
        reads: list[tuple[str, str, bool]] = []
        for path in sorted(BROKER_DIR.glob("*.py")):
            reads += [(path.name, fn, ok) for fn, ok in _text_reads(path.read_text())]
        assert reads
        assert all(ok for *_, ok in reads), reads
        assert {(name, fn) for name, fn, _ in reads} == {
            ("kis.py", "_handle_response"),
            ("kis.py", "_read_token_error_body"),
            ("kis_stream.py", "_get_approval_key"),
        }
