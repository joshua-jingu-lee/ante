"""텔레그램 어댑터의 속도 제한(429) 대기·서식 오류(400) 평문 재전송·실패 로그 (#3168).

실제 텔레그램 API는 부르지 않는다. 가짜 세션이 정해 둔 응답을 돌려주고,
시계는 ``manual_clock`` 으로 움직인다.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import patch

import pytest

from ante.notification.base import NotificationLevel
from ante.notification.telegram import TelegramAdapter

_TOKEN = "123456:TESTFAKE"
_CHAT_ID = "-100111"
_PARSE_ERROR = "Bad Request: can't parse entities: Can't find end of the entity"
_BUTTONS = [[{"text": "승인", "callback_data": "approve:x"}]]
_NOT_JSON = object()


def _rate_limited(retry_after: Any) -> tuple[int, Any]:
    return (
        429,
        {
            "ok": False,
            "error_code": 429,
            "description": f"Too Many Requests: retry after {retry_after}",
            "parameters": {"retry_after": retry_after},
        },
    )


_OK: tuple[int, Any] = (200, {"ok": True, "result": {}})


class _FakeResponse:
    def __init__(self, status: int, body: Any) -> None:
        self.status = status
        self._body = body

    async def json(self, **kwargs: Any) -> Any:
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

    def post(self, url: str, json: dict[str, Any]) -> _FakeResponse:
        self._owner.payloads.append(dict(json))
        status, body = self._owner.responses.pop(0) if self._owner.responses else _OK
        return _FakeResponse(status, body)


class _Sessions:
    def __init__(self) -> None:
        self.created = 0
        self.payloads: list[dict[str, Any]] = []
        self.responses: list[tuple[int, Any]] = []

    def factory(self, *args: Any, **kwargs: Any) -> _FakeSession:
        self.created += 1
        return _FakeSession(self)


@pytest.fixture
def sessions():
    record = _Sessions()
    with patch("aiohttp.ClientSession", side_effect=record.factory):
        yield record


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records]


# ── A1: 429 뒤 대기 시각 전에는 세션을 만들지 않는다 ─────────────


async def test_rate_limit_blocks_requests_until_resume(sessions, manual_clock):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [_rate_limited(30)]
    start = manual_clock.monotonic()

    assert await adapter.send_rich(NotificationLevel.WARNING, "제목", "본문") is False
    assert adapter.resume_at == start + 30
    assert sessions.created == 1

    manual_clock.advance(29)
    assert await adapter.send(NotificationLevel.CRITICAL, "킬 스위치") is False
    assert sessions.created == 1

    manual_clock.advance(1)
    assert await adapter.send(NotificationLevel.CRITICAL, "킬 스위치") is True
    assert sessions.created == 2


async def test_rate_limit_wait_logs_warning_without_request(
    sessions, manual_clock, caplog
):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [_rate_limited(30)]
    await adapter.send(NotificationLevel.INFO, "첫 알림")
    caplog.clear()

    with caplog.at_level(logging.WARNING, logger="ante.notification.telegram"):
        assert await adapter.send(NotificationLevel.INFO, "둘째 알림") is False

    assert sessions.created == 1
    assert any("둘째 알림" in m for m in _messages(caplog)), _messages(caplog)


async def test_fresh_adapter_has_no_resume_at():
    assert TelegramAdapter(_TOKEN, _CHAT_ID).resume_at is None


# ── A2: retry_after의 정의역 ─────────────────────────────


@pytest.mark.parametrize(
    "response",
    [
        _rate_limited(0),
        _rate_limited(-1),
        _rate_limited(None),
        _rate_limited("5"),
        _rate_limited(True),
        _rate_limited(float("nan")),
        _rate_limited(float("inf")),
        _rate_limited(10**400),
        (429, {"ok": False, "error_code": 429, "description": "Too Many Requests"}),
        (429, {"ok": False, "parameters": [30]}),
        (429, ["not", "a", "dict"]),
        (429, _NOT_JSON),
    ],
    ids=[
        "zero",
        "negative",
        "none",
        "string",
        "bool",
        "nan",
        "inf",
        "overflow",
        "no-parameters",
        "parameters-not-dict",
        "body-not-dict",
        "body-not-json",
    ],
)
async def test_invalid_retry_after_does_not_wait(sessions, manual_clock, response):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [response]

    assert await adapter.send(NotificationLevel.INFO, "알림") is False
    assert adapter.resume_at is None

    assert await adapter.send(NotificationLevel.INFO, "알림") is True
    assert sessions.created == 2


async def test_positive_float_retry_after_waits(sessions, manual_clock):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [_rate_limited(1.5)]
    start = manual_clock.monotonic()

    await adapter.send(NotificationLevel.INFO, "알림")

    assert adapter.resume_at == start + 1.5


async def test_overflow_retry_after_logs_send_failure(sessions, manual_clock, caplog):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [_rate_limited(10**400)]

    with caplog.at_level(logging.WARNING, logger="ante.notification.telegram"):
        assert await adapter.send(NotificationLevel.INFO, "넘침") is False

    messages = _messages(caplog)
    assert any(
        "텔레그램 발송 실패" in m and "status=429" in m and "넘침" in m
        for m in messages
    ), messages
    assert all("발송 오류" not in m for m in messages), messages


# ── A3: 429가 아닌 상태에 붙은 retry_after ───────────────────


@pytest.mark.parametrize("status", [400, 500])
async def test_retry_after_on_other_status_does_not_wait(
    sessions, manual_clock, status
):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [
        (status, {"ok": False, "description": "x", "parameters": {"retry_after": 30}})
    ]

    assert await adapter.send(NotificationLevel.INFO, "알림") is False
    assert adapter.resume_at is None
    assert await adapter.send(NotificationLevel.INFO, "알림") is True
    assert sessions.created == 2


# ── A4: 서식 오류 400은 parse_mode 없이 한 번 다시 보낸다 ─────────


def _parse_error() -> tuple[int, Any]:
    return (400, {"ok": False, "error_code": 400, "description": _PARSE_ERROR})


async def test_parse_error_resends_plain_with_same_buttons(sessions, manual_clock):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [_parse_error(), _OK]

    assert await adapter.send_with_buttons(NotificationLevel.INFO, "결재 *", _BUTTONS)

    first, second = sessions.payloads
    assert first["parse_mode"] == "Markdown"
    assert "parse_mode" not in second
    assert second["text"] == first["text"]
    assert second["reply_markup"] == first["reply_markup"]
    assert second["reply_markup"] == {"inline_keyboard": _BUTTONS}


async def test_parse_error_resend_failure_is_not_resent_again(sessions, manual_clock):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [_parse_error(), _parse_error(), _OK]

    result = await adapter.send_rich(NotificationLevel.INFO, "제목", "본문 _")

    assert result is False
    assert len(sessions.payloads) == 2


async def test_parse_error_resend_rate_limited_records_resume(sessions, manual_clock):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [_parse_error(), _rate_limited(7)]
    start = manual_clock.monotonic()

    assert await adapter.send_rich(NotificationLevel.INFO, "제목", "본문") is False
    assert len(sessions.payloads) == 2
    assert adapter.resume_at == start + 7


# ── A5: 서식 오류가 아니면 다시 보내지 않는다 ──────────────────


async def test_other_400_is_not_resent(sessions, manual_clock):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [
        (400, {"ok": False, "description": "Bad Request: chat not found"})
    ]

    assert await adapter.send_rich(NotificationLevel.INFO, "제목", "본문") is False
    assert len(sessions.payloads) == 1


async def test_parse_error_without_parse_mode_is_not_resent(sessions, manual_clock):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [_parse_error()]

    assert await adapter.send(NotificationLevel.INFO, "평문") is False
    assert len(sessions.payloads) == 1


@pytest.mark.parametrize("status", [429, 500])
async def test_parse_error_text_on_other_status_is_not_resent(
    sessions, manual_clock, status
):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [(status, {"ok": False, "description": _PARSE_ERROR})]

    assert await adapter.send_rich(NotificationLevel.INFO, "제목", "본문") is False
    assert len(sessions.payloads) == 1


# ── A6: 실패 로그에 설명과 대기 시간, 토큰은 가린다 ──────────────


async def test_failure_log_has_description_and_retry_after(
    sessions, manual_clock, caplog
):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [_rate_limited(30)]

    with caplog.at_level(logging.WARNING, logger="ante.notification.telegram"):
        await adapter.send_rich(NotificationLevel.WARNING, "봇 중지", "둘째 줄")

    messages = _messages(caplog)
    assert any(
        "status=429" in m
        and "봇 중지" in m
        and "Too Many Requests: retry after 30" in m
        and "retry_after=30" in m
        for m in messages
    ), messages
    assert all("둘째 줄" not in m for m in messages)


async def test_failure_log_redacts_token_in_description(sessions, manual_clock, caplog):
    adapter = TelegramAdapter(_TOKEN, _CHAT_ID)
    sessions.responses = [
        (401, {"ok": False, "description": f"Unauthorized token {_TOKEN}"})
    ]

    with caplog.at_level(logging.WARNING, logger="ante.notification.telegram"):
        await adapter.send(NotificationLevel.INFO, "알림")

    messages = _messages(caplog)
    assert any("status=401" in m and "Unauthorized token ***" in m for m in messages)
    assert all(_TOKEN not in m for m in messages), messages
