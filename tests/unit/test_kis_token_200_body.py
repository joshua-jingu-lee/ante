"""토큰 발급의 200이 토큰을 주지 못하면 200이 아닌 응답과 같은 인증 실패다 (#3449).

가짜 응답은 aiohttp의 실제 본문 읽기를 빌린다(``test_kis_undecodable_body``의
``_Resp``). 연결(``connect``)을 거쳐 부르고, 세션은 모두 가짜라 외부 주소에
닿지 않는다. 각 칸은 예외·메시지·원인 사슬·로그·토큰 캐시·요청 수를 본다.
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
    UTF_PAGE,
    _assert_clean,
    _assert_log_clean,
    _ReadFails,
    _Resp,
    _Session,
)

APP_KEY = "TESTAPPKEYFAKE3449"
TOKEN = "TESTTOKENFAKE3449"
TOKEN_INT = 34493449
PREFIX = "인증 실패 (HTTP 200): "
OMITTED = "응답 본문 생략"


def _jb(value: Any, encoding: str = "utf-8") -> bytes:
    return json.dumps(value, ensure_ascii=False).encode(encoding)


_DEEP = ("[" * 200_000 + json.dumps(MARKER) + "]" * 200_000).encode()

_FAIL_CELLS: list[tuple[str, bytes, str]] = [
    (
        "undecodable",
        _jb({"access_token": TOKEN, "msg1": "가짜 한글", "echo": MARKER}, "euc-kr"),
        JSON_CT,
    ),
    ("not_json", UTF_NOT_JSON, JSON_CT),
    ("html_content_type", UTF_PAGE, HTML),
    ("empty_body", b"", JSON_CT),
    ("null", b"null", JSON_CT),
    ("list", _jb([MARKER, TOKEN]), JSON_CT),
    ("string", _jb(MARKER + TOKEN), JSON_CT),
    ("deep_nested", _DEEP, JSON_CT),
    (
        "non_text_charset",
        _jb({"access_token": TOKEN, "echo": MARKER}),
        f"{JSON_CT}; charset=base64",
    ),
    ("token_int", _jb({"access_token": TOKEN_INT, "echo": MARKER}), JSON_CT),
    ("token_list", _jb({"access_token": [TOKEN], "echo": MARKER}), JSON_CT),
    ("token_object", _jb({"access_token": {"t": TOKEN}, "echo": MARKER}), JSON_CT),
    ("token_null", _jb({"access_token": None, "echo": MARKER}), JSON_CT),
    ("token_empty", _jb({"access_token": "", "echo": MARKER}), JSON_CT),
]


class _Outcome:
    def __init__(self, value: Any, sends: int, adapter: KISAdapter) -> None:
        self.value = value
        self.sends = sends
        self.adapter = adapter


async def _connect(monkeypatch: pytest.MonkeyPatch, resp: Any) -> _Outcome:
    sends: list[int] = []

    class _OneSession(_Session):
        def _next(self) -> Any:
            sends.append(1)
            return resp

    def _factory(*args: Any, **kwargs: Any) -> _Session:
        return _OneSession(0, b"", JSON_CT)

    monkeypatch.setattr(aiohttp, "ClientSession", _factory)
    adapter = KISAdapter(
        {
            "app_key": APP_KEY,
            "app_secret": "TESTAPPSECRETFAKE",
            "account_no": "0000000001",
            "is_paper": True,
        }
    )
    value: Any = None
    try:
        await adapter.connect()
    except BaseException as exc:
        value = exc
    return _Outcome(value, len(sends), adapter)


def _assert_no_token(exc: BaseException, text: str) -> None:
    for leak in (TOKEN, str(TOKEN_INT)):
        assert leak not in str(exc)
        assert leak not in repr(exc)
        assert leak not in text


@pytest.fixture
def _log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level("DEBUG")
    return caplog


class TestToken200Failure:
    @pytest.mark.parametrize(
        ("case", "body", "ctype"), _FAIL_CELLS, ids=[c[0] for c in _FAIL_CELLS]
    )
    async def test_failure_is_one_auth_error(
        self,
        case: str,
        body: bytes,
        ctype: str,
        monkeypatch: pytest.MonkeyPatch,
        _log: pytest.LogCaptureFixture,
    ) -> None:
        got = await _connect(monkeypatch, _Resp(200, body, ctype))
        exc = got.value
        assert type(exc) is AuthenticationError, repr(exc)
        assert str(exc) == PREFIX + OMITTED
        assert exc.error_code == ""
        assert exc.__cause__ is None
        assert exc.__context__ is None
        _assert_clean(exc)
        _assert_log_clean(_log)
        _assert_no_token(exc, _log.text)
        assert "RecursionError" not in repr(exc) + _log.text
        assert kis_module._token_cache == {}
        assert kis_module._token_cooldowns == {}
        assert got.adapter.is_connected is False
        assert got.adapter.access_token != TOKEN
        assert got.sends == 1

    async def test_non_string_token_carries_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        body = _jb({"access_token": TOKEN_INT, "msg1": "M", "echo": MARKER})
        got = await _connect(monkeypatch, _Resp(200, body, JSON_CT))
        assert type(got.value) is AuthenticationError
        assert str(got.value) == PREFIX + "M"
        assert kis_module._token_cache == {}
        assert got.sends == 1


class TestToken200Controls:
    @pytest.mark.parametrize(
        "body",
        [
            {"msg_cd": "EGW00133", "echo": MARKER},
            {"access_token": TOKEN_INT, "msg_cd": "EGW00133", "echo": MARKER},
        ],
        ids=["no_token", "non_string_token"],
    )
    async def test_rate_limit_body_keeps_dedicated_error_and_cooldown(
        self, body: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        got = await _connect(monkeypatch, _Resp(200, _jb(body), JSON_CT))
        assert type(got.value) is TokenRateLimitError
        assert got.value.error_code == "EGW00133"
        assert APP_KEY in kis_module._token_cooldowns
        assert kis_module._token_cache == {}
        assert got.sends == 1

    @pytest.mark.parametrize("token", [TOKEN, "   "], ids=["token", "whitespace"])
    async def test_string_token_is_cached_as_is(
        self, token: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        body = _jb({"access_token": token, "echo": MARKER})
        got = await _connect(monkeypatch, _Resp(200, body, JSON_CT))
        assert got.value is None
        assert got.adapter.is_connected is True
        assert got.adapter.access_token == token
        cached = kis_module._token_cache[got.adapter._token_cache_key()]
        assert cached[0] == token
        assert type(cached[0]) is str
        assert got.sends == 1

    @pytest.mark.parametrize(
        ("status", "body", "ctype", "message"),
        [
            (403, _jb({"msg1": "가짜 거절", "echo": MARKER}), JSON_CT, "가짜 거절"),
            (403, _jb({"msg_cd": "EGW00999"}), JSON_CT, "응답 코드 EGW00999"),
            (500, UTF_PAGE, HTML, OMITTED),
        ],
        ids=["msg1", "msg_cd", "html"],
    )
    async def test_non_200_message_unchanged(
        self,
        status: int,
        body: bytes,
        ctype: str,
        message: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        got = await _connect(monkeypatch, _Resp(status, body, ctype))
        assert type(got.value) is AuthenticationError
        assert str(got.value) == f"인증 실패 (HTTP {status}): {message}"
        assert kis_module._token_cache == {}
        assert got.sends == 1

    async def test_non_200_rate_limit_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        body = _jb({"msg_cd": "EGW00133", "echo": MARKER})
        got = await _connect(monkeypatch, _Resp(403, body, JSON_CT))
        assert type(got.value) is TokenRateLimitError
        assert APP_KEY in kis_module._token_cooldowns

    @pytest.mark.parametrize(
        "error",
        [
            aiohttp.ClientPayloadError("fake cut"),
            aiohttp.ServerDisconnectedError(),
            TimeoutError(),
        ],
        ids=["payload_cut", "disconnected", "timeout"],
    )
    async def test_read_cut_and_timeout_propagate_as_before(
        self, error: BaseException, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        got = await _connect(monkeypatch, _ReadFails(error))
        assert got.value is error
        assert kis_module._token_cache == {}
        assert got.sends == 1

    async def test_cancel_propagates_as_before(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        error = asyncio.CancelledError()
        got = await _connect(monkeypatch, _ReadFails(error))
        assert got.value is error
        assert kis_module._token_cache == {}
