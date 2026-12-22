"""data.go.kr 응답 판정 ``classify_response`` 의 속성 테스트 (#3710).

상태 코드와 본문(두 형식, 원문)을 생성해 네 불변식을 본다. 고정 변형의
행렬은 ``tests/unit/feed/test_data_go_kr_classify.py`` 에 있다.

- (가) 오류 상태에서 본문의 ``00`` 은 성공이 아니다.
- (나) 본문의 명시적 ``22`` 는 상태와 무관하게 일일 한도다.
- (다) 표에 없는 원문·HTML과 표에 없는 오류명·메시지는 인증 실패·권한이 아니다.
- (라) 본문의 코드 문자열은 선행 0을 잃지 않는다.
"""

from __future__ import annotations

from typing import Any

from hypothesis import assume, given
from hypothesis import strategies as st

from ante.feed.sources.data_go_kr import (
    GUIDE_MESSAGE_KINDS,
    NAME_KINDS,
    ResponseKind,
    classify_response,
)
from tests.unit.feed.datagokr_stub import gateway, legacy

_KNOWN_WORDS = frozenset(GUIDE_MESSAGE_KINDS) | frozenset(NAME_KINDS)
_STOPPING = (ResponseKind.AUTH, ResponseKind.PERMISSION)

_error_status = st.integers(min_value=400, max_value=599)
_any_status = st.integers(min_value=100, max_value=599)
_words = st.sampled_from(
    ["Unauthorized key", "forbidden", "UNAUTHORIZED", "<html>Forbidden</html>", ""]
) | st.text(max_size=40)
_formats = st.sampled_from(["gateway", "legacy"])


def _body(fmt: str, code: str | None, word: str | None = None) -> dict[str, Any]:
    if fmt == "gateway":
        return gateway(code, word, word)
    if code is None:
        return {"response": {"header": {"resultMsg": word or ""}}}
    return legacy(code, word or "MSG")


@given(status=_error_status, fmt=_formats)
def test_zero_zero_on_error_status_is_not_success(status: int, fmt: str) -> None:
    decision = classify_response(status, _body(fmt, "00"), "{}")
    assert decision.kind is not ResponseKind.OK


@given(status=_any_status, fmt=_formats)
def test_explicit_22_is_daily_limit(status: int, fmt: str) -> None:
    decision = classify_response(status, _body(fmt, "22"), "{}")
    assert decision.kind is ResponseKind.DAILY_LIMIT


@given(status=_error_status, text=_words)
def test_unknown_text_is_not_auth(status: int, text: str) -> None:
    assume(text.strip() not in _KNOWN_WORDS)
    decision = classify_response(status, None, text)
    assert decision.kind not in _STOPPING


@given(status=_any_status, fmt=_formats, word=_words)
def test_unknown_words_without_code_are_not_auth(
    status: int, fmt: str, word: str
) -> None:
    assume(word not in _KNOWN_WORDS)
    decision = classify_response(status, _body(fmt, None, word), "{}")
    assert decision.kind not in _STOPPING


@given(
    status=_any_status,
    fmt=_formats,
    code=st.from_regex(r"\A0[0-9]{1,3}\Z", fullmatch=True),
)
def test_code_keeps_leading_zero(status: int, fmt: str, code: str) -> None:
    decision = classify_response(status, _body(fmt, code), "{}")
    if decision.from_body:
        assert decision.code == code
