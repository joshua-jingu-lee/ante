"""텔레그램 폴링·명령 회신·버튼 응답의 실패 응답 로그 (#3185).

실제 텔레그램 API는 부르지 않는다. 가짜 세션이 정해 둔 응답을 돌려준다.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

import pytest

from ante.notification.telegram import TelegramAdapter
from ante.notification.telegram_receiver import TelegramCommandReceiver

_TOKEN = "123456:TESTFAKE"
_CHAT_ID = "-100111"
_REPLY_CHAT_ID = 55667788
_NOT_JSON = object()

_RECEIVER_LOGGER = "ante.notification.telegram_receiver"
_ADAPTER_LOGGER = "ante.notification.telegram"

_PREFIX = {
    "get_updates": "텔레그램 getUpdates 실패",
    "reply": "텔레그램 회신 실패",
    "answer_callback_query": "텔레그램 answerCallbackQuery 실패",
}
_LOGGER = {
    "get_updates": _RECEIVER_LOGGER,
    "reply": _RECEIVER_LOGGER,
    "answer_callback_query": _ADAPTER_LOGGER,
}
_FAILED_RETURN: dict[str, Any] = {
    "get_updates": [],
    "reply": None,
    "answer_callback_query": False,
}
_SITES = tuple(_PREFIX)


def _rate_limited() -> tuple[int, Any]:
    return (
        429,
        {
            "ok": False,
            "error_code": 429,
            "description": "Too Many Requests: retry after 30",
            "parameters": {"retry_after": 30},
        },
    )


def _unauthorized(description: str = "Unauthorized") -> tuple[int, Any]:
    return (401, {"ok": False, "error_code": 401, "description": description})


class _FakeResponse:
    def __init__(self, owner: _Sessions, status: int, body: Any) -> None:
        self._owner = owner
        self.status = status
        self._body = body

    async def json(self, **kwargs: Any) -> Any:
        self._owner.json_calls += 1
        if self._body is _NOT_JSON:
            raise ValueError("not json")
        return self._body

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _FakeSession:
    def __init__(self, owner: _Sessions) -> None:
        self._owner = owner

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def _respond(self) -> _FakeResponse:
        self._owner.requests += 1
        status, body = self._owner.responses.pop(0)
        return _FakeResponse(self._owner, status, body)

    def post(self, url: str, json: dict[str, Any]) -> _FakeResponse:
        return self._respond()

    def get(self, url: str, params: dict[str, Any]) -> _FakeResponse:
        return self._respond()


class _Sessions:
    def __init__(self) -> None:
        self.created = 0
        self.requests = 0
        self.json_calls = 0
        self.responses: list[tuple[int, Any]] = []

    def factory(self, *args: Any, **kwargs: Any) -> _FakeSession:
        self.created += 1
        return _FakeSession(self)


@pytest.fixture
def sessions():
    record = _Sessions()
    with patch("aiohttp.ClientSession", side_effect=record.factory):
        yield record


def _make() -> tuple[TelegramAdapter, TelegramCommandReceiver]:
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    return adapter, TelegramCommandReceiver(adapter=adapter, allowed_user_ids=[1])


async def _call(site: str, adapter: TelegramAdapter, receiver: Any) -> Any:
    if site == "get_updates":
        return await receiver._get_updates()
    if site == "reply":
        return await receiver._reply(_REPLY_CHAT_ID, "회신")
    return await adapter.answer_callback_query("cb-1", "확인")


def _warnings(caplog: pytest.LogCaptureFixture, name: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == name and r.levelno == logging.WARNING
    ]


@pytest.mark.parametrize("site", _SITES)
async def test_rate_limited_failure_logs_status_description_retry_after(
    site, sessions, caplog
):
    adapter, receiver = _make()
    sessions.responses = [_rate_limited()]
    caplog.set_level(logging.WARNING)

    assert await _call(site, adapter, receiver) == _FAILED_RETURN[site]

    assert _warnings(caplog, _LOGGER[site]) == [
        f"{_PREFIX[site]}: status=429, 설명=Too Many Requests: retry after 30"
        ", retry_after=30"
    ]
    assert adapter.resume_at is None
    assert sessions.created == 1
    assert sessions.requests == 1


@pytest.mark.parametrize("site", _SITES)
async def test_unauthorized_failure_logs_description_without_retry_after(
    site, sessions, caplog
):
    adapter, receiver = _make()
    sessions.responses = [_unauthorized()]
    caplog.set_level(logging.WARNING)

    assert await _call(site, adapter, receiver) == _FAILED_RETURN[site]

    assert _warnings(caplog, _LOGGER[site]) == [
        f"{_PREFIX[site]}: status=401, 설명=Unauthorized"
    ]
    assert sessions.requests == 1


@pytest.mark.parametrize("site", _SITES)
async def test_non_json_failure_logs_empty_description(site, sessions, caplog):
    adapter, receiver = _make()
    sessions.responses = [(500, _NOT_JSON)]
    caplog.set_level(logging.WARNING)

    assert await _call(site, adapter, receiver) == _FAILED_RETURN[site]

    assert _warnings(caplog, _LOGGER[site]) == [f"{_PREFIX[site]}: status=500, 설명="]
    assert sessions.requests == 1


@pytest.mark.parametrize("site", _SITES)
async def test_failure_log_hides_bot_token_in_description(site, sessions, caplog):
    adapter, receiver = _make()
    sessions.responses = [
        _unauthorized(f"Unauthorized: {_TOKEN} / {quote(_TOKEN, safe='')}")
    ]
    caplog.set_level(logging.WARNING)

    assert await _call(site, adapter, receiver) == _FAILED_RETURN[site]

    messages = _warnings(caplog, _LOGGER[site])
    assert len(messages) == 1
    assert messages[0].startswith(f"{_PREFIX[site]}: status=401, 설명=Unauthorized")
    for forbidden in (_TOKEN, quote(_TOKEN, safe=""), "TESTFAKE"):
        assert forbidden not in caplog.text


async def test_get_updates_ok_false_200_logs_and_returns_empty(sessions, caplog):
    adapter, receiver = _make()
    sessions.responses = [
        (
            200,
            {
                "ok": False,
                "description": "Conflict: terminated by other getUpdates request",
                "parameters": {"retry_after": 5},
            },
        )
    ]
    caplog.set_level(logging.WARNING)

    assert await receiver._get_updates() == []

    assert _warnings(caplog, _RECEIVER_LOGGER) == [
        "텔레그램 getUpdates 실패: status=200, "
        "설명=Conflict: terminated by other getUpdates request, retry_after=5"
    ]
    assert sessions.json_calls == 1
    assert adapter.resume_at is None


async def test_get_updates_ok_empty_result_adds_no_warning(sessions, caplog):
    _adapter, receiver = _make()
    sessions.responses = [(200, {"ok": True, "result": []})]
    caplog.set_level(logging.WARNING)

    assert await receiver._get_updates() == []

    assert _warnings(caplog, _RECEIVER_LOGGER) == []
    assert sessions.json_calls == 1
    assert sessions.requests == 1


async def test_ok_responses_add_no_warning(sessions, caplog):
    adapter, receiver = _make()
    update = {"update_id": 7, "message": {"text": "/status"}}
    sessions.responses = [
        (200, {"ok": True, "result": [update]}),
        (200, {"ok": True, "result": {}}),
        (200, {"ok": True, "result": True}),
    ]
    caplog.set_level(logging.WARNING)

    assert await receiver._get_updates() == [update]
    assert await receiver._reply(_REPLY_CHAT_ID, "회신") is None
    assert await adapter.answer_callback_query("cb-1", "확인") is True

    assert _warnings(caplog, _RECEIVER_LOGGER) == []
    assert _warnings(caplog, _ADAPTER_LOGGER) == []
    assert sessions.json_calls == 1
    assert sessions.requests == 3
