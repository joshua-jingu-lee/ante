"""문자열이 아닌 KIS 메시지 코드는 오류에 실리지 않고 정해진 분류로 끝난다 (#3494).

세션은 모두 가짜라 외부 주소에 닿지 않는다. 각 칸은 같은 상태의 대조(코드가
없는 응답, 또는 같은 등록된 코드의 문자열 응답)와 나란히 태워 오류의 메시지·
오류 코드·요청 수·차단기 기록을 본다.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

import ante.broker.kis as kis_module
from ante.broker.exceptions import APIError, AuthenticationError, TokenRateLimitError
from tests.unit.test_kis_undecodable_body import (
    BUY_TR,
    CANCEL_TR,
    JSON_CT,
    MARKER,
    MAX_ORDER,
    QUERY_TR,
    UNKNOWN,
    Outcome,
    _adapter_request,
    _assert_clean,
    _assert_log_clean,
    _token,
)

SELL_TR = "VTTC0011U"
NUM = 349434943494
_ABSENT = object()

_NON_STRING: list[tuple[str, Any]] = [
    ("non_string_1", None),
    ("non_string_2", NUM),
    ("non_string_3", 0),
    ("non_string_4", 1.5),
    ("non_string_5", True),
    ("non_string_6", False),
    ("non_string_7", [MARKER]),
    ("non_string_8", {"k": MARKER}),
    ("non_string_9", [[MARKER, NUM]]),
    ("non_string_10", 40910000.0),
]
_REGISTERED_LIKE: list[tuple[str, Any, str]] = [
    ("registered_like_1", 40910000, "40910000"),
    ("registered_like_2", 40580000, "40580000"),
]
_TRS = {"buy": BUY_TR, "sell": SELL_TR, "cancel": CANCEL_TR, "query": QUERY_TR}
_NEW_ORDER = {BUY_TR, SELL_TR}
_NON_200 = (500, 502, 503, 504, 400, 429)


@pytest.fixture
def _log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG)
    return caplog


def _body(status_rt: str | None, code: Any) -> bytes:
    body: dict[str, Any] = {"msg1": "", "echo": MARKER}
    if status_rt is not None:
        body["rt_cd"] = status_rt
    if code is not _ABSENT:
        body["msg_cd"] = code
    return json.dumps(body).encode()


async def _run(tr_id: str, status: int, rt: str | None, code: Any) -> Outcome:
    return await _adapter_request(tr_id, status, _body(rt, code), JSON_CT)


def _assert_no_value(got: Outcome, caplog: pytest.LogCaptureFixture) -> None:
    _assert_clean(got.exc)
    _assert_log_clean(caplog)
    assert str(NUM) not in caplog.text
    for link in [got.exc, got.exc.__cause__, got.exc.__context__]:
        if link is not None:
            assert str(NUM) not in repr(link)
            assert str(NUM) not in str(link)
    assert isinstance(got.exc, APIError), repr(got.exc)
    assert type(got.exc.error_code) is str


_CELLS = [
    (tn, tr, vid, value)
    for tn, tr in _TRS.items()
    for vid, value in _NON_STRING + [(r[0], r[1]) for r in _REGISTERED_LIKE]
]


class TestHttp200Rejection:
    @pytest.mark.parametrize(
        ("tr_id", "value"),
        [(tr, value) for _, tr, _, value in _CELLS],
        ids=[f"{tn}_{vid}" for tn, _, vid, _ in _CELLS],
    )
    async def test_ends_as_a_rejection_sent_once(
        self, tr_id: str, value: Any, _log: pytest.LogCaptureFixture
    ) -> None:
        got = await _run(tr_id, 200, "1", value)
        _assert_no_value(got, _log)
        assert got.signature == (APIError, "", 0, False, 1, 0)
        want = await _run(tr_id, 200, "1", _ABSENT)
        assert str(got.exc) == str(want.exc)
        assert got.exc.error_code == want.exc.error_code

    @pytest.mark.parametrize(
        ("tr_id", "value"),
        [(tr, value) for _, tr, _, value in _CELLS],
        ids=[f"{tn}_{vid}" for tn, _, vid, _ in _CELLS],
    )
    async def test_missing_result_code_keeps_its_label(
        self, tr_id: str, value: Any, _log: pytest.LogCaptureFixture
    ) -> None:
        got = await _run(tr_id, 200, None, value)
        _assert_no_value(got, _log)
        want = await _run(tr_id, 200, None, _ABSENT)
        assert str(got.exc) == str(want.exc)
        if tr_id in _NEW_ORDER:
            assert got.signature == (APIError, UNKNOWN, 0, False, 1, 0)
        else:
            assert got.signature == (APIError, "", 0, False, 1, 0)

    async def test_unregistered_string_code_is_still_retried(self) -> None:
        got = await _run(BUY_TR, 200, "1", "ZZZZ9999")
        assert got.signature == (
            APIError,
            "ZZZZ9999",
            0,
            True,
            MAX_ORDER + 1,
            MAX_ORDER + 1,
        )

    async def test_registered_string_code_is_unchanged(self) -> None:
        got = await _run(BUY_TR, 200, "1", "APBK0013")
        assert got.signature == (APIError, "APBK0013", 0, False, 1, 0)
        assert str(got.exc) == "KIS API Error [APBK0013]: 잘못된 종목코드"


_NON_200_CELLS = [
    (tn, tr, status, vid, value)
    for tn, tr in _TRS.items()
    for status in _NON_200
    for vid, value in _NON_STRING
]
_NON_200_REG_CELLS = [
    (tn, tr, status, vid, value, text)
    for tn, tr in _TRS.items()
    for status in _NON_200
    for vid, value, text in _REGISTERED_LIKE
]


class TestNon200:
    @pytest.mark.parametrize(
        ("tr_id", "status", "value"),
        [(tr, st, value) for _, tr, st, _, value in _NON_200_CELLS],
        ids=[f"{tn}_{st}_{vid}" for tn, _, st, vid, _ in _NON_200_CELLS],
    )
    async def test_same_as_a_response_without_code(
        self, tr_id: str, status: int, value: Any, _log: pytest.LogCaptureFixture
    ) -> None:
        got = await _run(tr_id, status, "1", value)
        _assert_no_value(got, _log)
        want = await _run(tr_id, status, "1", _ABSENT)
        assert got.signature == want.signature
        assert str(got.exc) == str(want.exc)

    @pytest.mark.parametrize(
        ("tr_id", "status", "value", "text"),
        [(tr, st, value, text) for _, tr, st, _, value, text in _NON_200_REG_CELLS],
        ids=[f"{tn}_{st}_{vid}" for tn, _, st, vid, _, _ in _NON_200_REG_CELLS],
    )
    async def test_registered_like_value_keeps_registered_code(
        self, tr_id: str, status: int, value: Any, text: str
    ) -> None:
        got = await _run(tr_id, status, "1", value)
        want = await _run(tr_id, status, "1", text)
        assert type(got.exc.error_code) is str
        assert got.signature == want.signature
        assert str(got.exc) == str(want.exc)

    async def test_registered_like_value_on_server_error_is_sent_once(self) -> None:
        for tr_id in (BUY_TR, QUERY_TR):
            got = await _run(tr_id, 503, "1", 40910000)
            assert got.signature == (APIError, "40910000", 503, False, 1, 0)


class TestTokenError:
    @pytest.mark.parametrize(
        "body",
        [
            {"msg_cd": [MARKER], "msg1": "가짜 인증 거절"},
            {"msg_cd": NUM},
            {"error_code": {"k": MARKER}},
            {"msg_cd": None, "error_code": [MARKER, NUM]},
        ],
        ids=["token_1", "token_2", "token_3", "token_4"],
    )
    async def test_value_not_in_error_code(
        self, body: dict[str, Any], _log: pytest.LogCaptureFixture
    ) -> None:
        got = await _token(500, json.dumps(body).encode(), JSON_CT)
        assert type(got.exc) is AuthenticationError
        assert got.exc.error_code == ""
        _assert_clean(got.exc)
        _assert_log_clean(_log)
        assert str(NUM) not in repr(got.exc)
        rest = {k: v for k, v in body.items() if k not in ("msg_cd", "error_code")}
        want = await _token(500, json.dumps(rest).encode(), JSON_CT)
        assert str(got.exc) == str(want.exc)
        assert got.sends == want.sends == 1

    @pytest.mark.parametrize("key", ["msg_cd", "error_code"])
    async def test_rate_limit_string_code_still_raises_rate_limit(
        self, key: str
    ) -> None:
        got = await _token(500, json.dumps({key: "EGW00133"}).encode(), JSON_CT)
        assert type(got.exc) is TokenRateLimitError

    @pytest.mark.parametrize(
        "code",
        [value for _, value in _NON_STRING] + [""],
        ids=[vid for vid, _ in _NON_STRING] + ["control_empty"],
    )
    async def test_next_key_rate_limit_code_records_cooldown(self, code: Any) -> None:
        assert kis_module._token_cooldowns == {}
        body = {"msg_cd": code, "error_code": "EGW00133"}
        got = await _token(500, json.dumps(body).encode(), JSON_CT)
        assert type(got.exc) is TokenRateLimitError
        assert got.exc.error_code == "EGW00133"
        assert got.exc.cooldown_until is not None
        assert set(kis_module._token_cooldowns) == {"TESTAPPKEYFAKE3415"}
        assert got.sends == 1
