"""문자열이 아닌 KIS 메시지 필드는 오류에 실리지 않고 등록된 문구로 끝난다 (#3534).

세션은 모두 가짜라 외부 주소에 닿지 않는다. 각 칸은 같은 상태·같은 코드의
메시지 필드가 빈 응답과 나란히 태워 오류의 메시지·오류 코드·상태 코드·
재시도 여부·요청 수·차단기 기록을 본다.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from ante.broker.error_codes import get_error_message
from ante.broker.exceptions import APIError
from tests.unit.test_kis_undecodable_body import (
    BUY_TR,
    CANCEL_TR,
    JSON_CT,
    MARKER,
    QUERY_TR,
    Outcome,
    _adapter_request,
    _assert_clean,
    _assert_log_clean,
)

SELL_TR = "VTTC0011U"
NUM = 353435343534
_REGISTERED = "APBK0013"
_UNREGISTERED = "ZZZZ9999"

_NON_STRING: list[tuple[str, Any]] = [
    ("non_string_1", NUM),
    ("non_string_2", 1.5),
    ("non_string_3", True),
    ("non_string_4", [MARKER]),
    ("non_string_5", {"k": MARKER}),
    ("non_string_6", [[MARKER, NUM]]),
    ("non_string_7", None),
    ("non_string_8", 0),
    ("non_string_9", False),
    ("non_string_10", []),
]
_TRS = {"buy": BUY_TR, "sell": SELL_TR, "cancel": CANCEL_TR, "query": QUERY_TR}
_STATUSES = (200, 500, 503, 400, 429)
_CODES = {"registered": _REGISTERED, "unregistered": _UNREGISTERED}


@pytest.fixture
def _log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG)
    return caplog


async def _run(tr_id: str, status: int, code: str, msg: Any) -> Outcome:
    body = {"rt_cd": "1", "msg_cd": code, "msg1": msg}
    return await _adapter_request(tr_id, status, json.dumps(body).encode(), JSON_CT)


def _assert_no_value(got: Outcome, caplog: pytest.LogCaptureFixture) -> None:
    _assert_clean(got.exc)
    _assert_log_clean(caplog)
    assert str(NUM) not in caplog.text
    for link in [got.exc, got.exc.__cause__, got.exc.__context__]:
        if link is not None:
            assert str(NUM) not in repr(link)
            assert str(NUM) not in str(link)
            assert all(str(NUM) not in repr(a) for a in link.args)


_CELLS = [
    (f"{tn}_{st}_{cn}_{vid}", tr, st, code, value)
    for tn, tr in _TRS.items()
    for st in _STATUSES
    for cn, code in _CODES.items()
    for vid, value in _NON_STRING
]


class TestNonStringMessageField:
    @pytest.mark.parametrize(
        ("tr_id", "status", "code", "value"),
        [c[1:] for c in _CELLS],
        ids=[c[0] for c in _CELLS],
    )
    async def test_same_as_an_empty_message_field(
        self,
        tr_id: str,
        status: int,
        code: str,
        value: Any,
        _log: pytest.LogCaptureFixture,
    ) -> None:
        got = await _run(tr_id, status, code, value)
        _assert_no_value(got, _log)
        assert isinstance(got.exc, APIError), repr(got.exc)
        want = await _run(tr_id, status, code, "")
        assert got.signature == want.signature
        assert str(got.exc) == str(want.exc)


_STRING_CELLS = [
    (f"{tn}_{st}_{cn}", tr, st, code)
    for tn, tr in _TRS.items()
    for st in _STATUSES
    for cn, code in _CODES.items()
]


class TestStringMessageField:
    @pytest.mark.parametrize(
        ("tr_id", "status", "code"),
        [c[1:] for c in _STRING_CELLS],
        ids=[c[0] for c in _STRING_CELLS],
    )
    async def test_message_kept_as_trimmed_text(
        self, tr_id: str, status: int, code: str
    ) -> None:
        got = await _run(tr_id, status, code, "  가짜 거절 사유 \n")
        want = await _run(tr_id, status, code, "")
        head = f"KIS API Error [{code}]: "
        assert str(want.exc).endswith(head + get_error_message(code))
        assert str(got.exc) == str(want.exc).replace(
            head + get_error_message(code), head + "가짜 거절 사유"
        )
        assert got.signature == want.signature

    @pytest.mark.parametrize(
        ("tr_id", "status", "code"),
        [c[1:] for c in _STRING_CELLS],
        ids=[c[0] for c in _STRING_CELLS],
    )
    async def test_blank_text_uses_registered_phrase(
        self, tr_id: str, status: int, code: str
    ) -> None:
        got = await _run(tr_id, status, code, " \t ")
        want = await _run(tr_id, status, code, "")
        assert got.signature == want.signature
        assert str(got.exc) == str(want.exc)
