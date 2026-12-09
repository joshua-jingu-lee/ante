"""토큰·접속키 발급의 본문을 읽거나 해석하지 못하면 같은 발급 실패다 (#3486).

가짜 응답은 aiohttp의 실제 본문 읽기를 빌린다(``test_kis_undecodable_body``의
``_Resp``). 세션은 모두 가짜라 외부 주소에 닿지 않는다. 각 칸은 예외의 종류·
메시지 전문·요청 수·원인 사슬·로그를 보고, 같은 상태의 UTF-8 JSON이 아닌
본문 칸과 결과가 같은지 대조한다.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp
import pytest

import ante.broker.kis as kis_module
from ante.broker.exceptions import AuthenticationError, TokenRateLimitError
from ante.broker.kis import KISAdapter
from tests.unit.test_kis_undecodable_body import (
    HTML,
    JSON_CT,
    MARKER,
    UTF_NOT_JSON,
    _approval,
    _approval_call,
    _assert_clean,
    _assert_log_clean,
    _jb,
    _ReadFails,
    _Resp,
    _Session,
    _token,
)

OMITTED = "응답 본문 생략"
_DEEP = ("[" * 200_000 + json.dumps(MARKER) + "]" * 200_000).encode()
_RATE = {"msg_cd": "EGW00133", "msg1": "가짜 한도", "echo": MARKER}


def _eb(value: Any, encoding: str) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode(encoding)


_UNREADABLE: list[tuple[str, bytes, str]] = [
    ("rot13_json", _jb(_RATE), f"{JSON_CT}; charset=rot13"),
    ("base64_html", f"<html>{MARKER}</html>".encode(), f"{HTML}; charset=base64"),
    ("deep_nested", _DEEP, JSON_CT),
    ("idna_json", _jb(_RATE), f"{JSON_CT}; charset=idna"),
    ("undefined_json", _jb(_RATE), f"{JSON_CT}; charset=undefined"),
]
_IDS = [c[0] for c in _UNREADABLE]


def _assert_no_trace(exc: BaseException, log: pytest.LogCaptureFixture) -> None:
    assert exc.__cause__ is None
    assert exc.__context__ is None
    _assert_clean(exc)
    _assert_log_clean(log)
    for name in ("RecursionError", "LookupError", "UnicodeError"):
        assert name not in repr(exc) + log.text


@pytest.fixture
def _log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level("DEBUG")
    return caplog


class _StatusReadFails(_ReadFails):
    def __init__(self, status: int, error: BaseException) -> None:
        super().__init__(error)
        self.status = status


async def _token_call(resp: Any) -> tuple[Any, int]:
    sends: list[int] = []

    class _OneSession(_Session):
        def _next(self) -> Any:
            sends.append(1)
            return resp

    adapter = KISAdapter(
        {
            "app_key": "TESTAPPKEYFAKE3486",
            "app_secret": "TESTAPPSECRETFAKE",
            "account_no": "0000000001",
            "is_paper": True,
        }
    )
    adapter._session = _OneSession(0, b"", JSON_CT)
    value: Any = None
    try:
        value = await adapter._issue_token()
    except BaseException as exc:
        value = exc
    return value, len(sends)


class TestTokenNon200:
    @pytest.mark.parametrize(("case", "body", "ctype"), _UNREADABLE, ids=_IDS)
    async def test_unreadable_body_is_one_auth_error(
        self, case: str, body: bytes, ctype: str, _log: pytest.LogCaptureFixture
    ) -> None:
        got = await _token(503, body, ctype)
        exc = got.exc
        assert type(exc) is AuthenticationError, repr(exc)
        assert str(exc) == f"인증 실패 (HTTP 503): {OMITTED}"
        assert exc.error_code == ""
        assert got.sends == 1
        _assert_no_trace(exc, _log)
        assert kis_module._token_cooldowns == {}
        want = await _token(503, UTF_NOT_JSON, JSON_CT)
        assert str(exc) == str(want.exc)
        assert got.signature == want.signature


class TestApproval:
    @pytest.mark.parametrize("status", [503, 200])
    @pytest.mark.parametrize(("case", "body", "ctype"), _UNREADABLE, ids=_IDS)
    async def test_unreadable_body_is_one_approval_error(
        self,
        case: str,
        body: bytes,
        ctype: str,
        status: int,
        monkeypatch: pytest.MonkeyPatch,
        kis_stream_external_guard: Any,
        _log: pytest.LogCaptureFixture,
    ) -> None:
        got = await _approval(
            monkeypatch, kis_stream_external_guard, status, body, ctype
        )
        exc = got.exc
        assert type(exc) is RuntimeError, repr(exc)
        assert str(exc) == f"WebSocket 접속키 발급 실패: HTTP {status}: {OMITTED}"
        assert got.sends == 1
        _assert_no_trace(exc, _log)
        want = await _approval(
            monkeypatch, kis_stream_external_guard, status, UTF_NOT_JSON, JSON_CT
        )
        assert str(exc) == str(want.exc)
        assert got.signature == want.signature


_READ_ERRORS = [
    aiohttp.ClientPayloadError("fake cut"),
    TimeoutError(),
    asyncio.CancelledError(),
]
_READ_IDS = ["payload_cut", "timeout", "cancel"]


class TestReadFailurePropagates:
    @pytest.mark.parametrize("error", _READ_ERRORS, ids=_READ_IDS)
    async def test_token_non_200(self, error: BaseException) -> None:
        got, sends = await _token_call(_StatusReadFails(503, error))
        assert got is error
        assert sends == 1

    @pytest.mark.parametrize("status", [503, 200])
    @pytest.mark.parametrize("error", _READ_ERRORS, ids=_READ_IDS)
    async def test_approval(
        self,
        error: BaseException,
        status: int,
        monkeypatch: pytest.MonkeyPatch,
        kis_stream_external_guard: Any,
    ) -> None:
        resp = _StatusReadFails(status, error)
        if isinstance(error, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError) as ei:
                await _approval_call(monkeypatch, kis_stream_external_guard, resp)
            assert ei.value is error
            return
        got, sends = await _approval_call(monkeypatch, kis_stream_external_guard, resp)
        assert got is error
        assert sends == 1


_PARSED: list[tuple[str, int, bytes, str, str]] = [
    (
        "no_charset",
        403,
        _jb({"msg1": "가짜 거절", "echo": MARKER}),
        JSON_CT,
        "가짜 거절",
    ),
    (
        "unknown_charset",
        403,
        _jb({"msg1": "가짜 거절", "echo": MARKER}),
        f"{JSON_CT}; charset=fake-charset-3486",
        "가짜 거절",
    ),
    (
        "euc_kr",
        403,
        _eb({"msg1": "가짜 거절", "echo": MARKER}, "euc-kr"),
        f"{JSON_CT}; charset=euc-kr",
        "가짜 거절",
    ),
    (
        "code_only",
        403,
        _jb({"msg_cd": "EGW00999", "echo": MARKER}),
        JSON_CT,
        "응답 코드 EGW00999",
    ),
    ("list", 503, _jb([MARKER]), JSON_CT, OMITTED),
    ("empty", 503, b"", JSON_CT, OMITTED),
    ("not_json", 503, UTF_NOT_JSON, JSON_CT, OMITTED),
]
_PARSED_IDS = [c[0] for c in _PARSED]


class TestUnchanged:
    @pytest.mark.parametrize(
        ("case", "status", "body", "ctype", "summary"), _PARSED, ids=_PARSED_IDS
    )
    async def test_token_parsed_body(
        self, case: str, status: int, body: bytes, ctype: str, summary: str
    ) -> None:
        got = await _token(status, body, ctype)
        assert type(got.exc) is AuthenticationError
        assert str(got.exc) == f"인증 실패 (HTTP {status}): {summary}"
        assert got.sends == 1

    @pytest.mark.parametrize(
        ("case", "status", "body", "ctype", "summary"), _PARSED, ids=_PARSED_IDS
    )
    async def test_approval_parsed_body(
        self,
        case: str,
        status: int,
        body: bytes,
        ctype: str,
        summary: str,
        monkeypatch: pytest.MonkeyPatch,
        kis_stream_external_guard: Any,
    ) -> None:
        got = await _approval(
            monkeypatch, kis_stream_external_guard, status, body, ctype
        )
        assert type(got.exc) is RuntimeError
        assert str(got.exc) == f"WebSocket 접속키 발급 실패: HTTP {status}: {summary}"
        assert got.sends == 1

    @pytest.mark.parametrize(
        "ctype", [JSON_CT, f"{JSON_CT}; charset=euc-kr"], ids=["plain", "euc_kr"]
    )
    async def test_token_rate_limit_still_detected(self, ctype: str) -> None:
        got = await _token(403, _eb(_RATE, "utf-8"), ctype)
        assert type(got.exc) is TokenRateLimitError
        assert got.exc.error_code == "EGW00133"
        assert got.sends == 1

    async def test_token_success(self) -> None:
        body = _jb({"access_token": "TESTTOKENFAKE3486", "echo": MARKER})
        got, sends = await _token_call(_Resp(200, body, JSON_CT))
        assert got[0] == "TESTTOKENFAKE3486"
        assert sends == 1

    async def test_approval_success(
        self, monkeypatch: pytest.MonkeyPatch, kis_stream_external_guard: Any
    ) -> None:
        body = _jb({"approval_key": "TESTKEYFAKE3486", "echo": MARKER})
        got, sends = await _approval_call(
            monkeypatch, kis_stream_external_guard, _Resp(200, body, JSON_CT)
        )
        assert got == "TESTKEYFAKE3486"
        assert sends == 1
