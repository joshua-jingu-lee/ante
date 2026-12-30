"""KIS API 에러코드 분류."""

from typing import Any

PERMANENT_MSG_CODES: frozenset[str] = frozenset(
    {
        "APBK0013",
        "APBK0014",
        "APBK0919",
        "APBK0920",
        "APBK0921",
        "APBK1000",
        "APBK1001",
        "APBK1002",
        "APBK1003",
        "APBK0501",
        "APBK0502",
        "APBK0503",
        "40580000",
        "40570000",
        "40240000",
        "40910000",
        "IGW00022",
    }
)

TRANSIENT_MSG_CODES: frozenset[str] = frozenset(
    {
        "APBK0600",
        "APBK0601",
        "APBK0602",
        "EGW00201",
    }
)

TOKEN_RATE_LIMIT_MSG_CODE = "EGW00133"

GATEWAY_MSG_CODE_PREFIXES = ("EGW", "IGW", "OPSQ")

UNSURE_MSG_CODES: frozenset[str] = frozenset({"EGW00301", "EGW00302"})
"""증권사가 직전 거래를 확인하라고 적은 시간 초과의 코드."""

RETRYABLE_HTTP_STATUS_CODES: frozenset[int] = frozenset({500, 502, 503, 429})

KIS_ERROR_MESSAGES: dict[str, str] = {
    "APBK0013": "잘못된 종목코드",
    "APBK0014": "매매 불가 종목",
    "APBK0919": "잔고 부족",
    "APBK0920": "매도 가능 수량 초과",
    "APBK0921": "주문 수량 제한 초과",
    "APBK1000": "호가 범위 초과",
    "APBK1001": "최소 주문 금액 미달",
    "APBK1002": "시장 마감",
    "APBK1003": "주문 불가 시간",
    "APBK0501": "잘못된 계좌번호",
    "APBK0502": "잘못된 비밀번호",
    "APBK0503": "잘못된 주문 유형",
    "APBK0600": "서버 과부하 (재시도 가능)",
    "APBK0601": "처리 지연 (재시도 가능)",
    "APBK0602": "일시적 서비스 불가 (재시도 가능)",
    "40580000": "장종료 또는 주문불가 시간",
    "40570000": "장시작전",
    "40240000": "모의투자 잔고내역 없음 (매도가능 잔고 없음)",
    "40910000": "모의투자 주문 불가 계좌 (모의 자격/신청 상태 확인 필요)",
    "IGW00022": "원주문번호 오류 또는 처리 불가",
    "EGW00133": "접근토큰 발급은 1분당 1회만 허용",
    "EGW00201": "초당 거래 건수 초과",
}


def is_retryable_msg_code(msg_cd: str) -> bool:
    """KIS msg_cd가 일반 재시도(``KISRetryHandler``) 경로에서 재시도 가능한지 판별.

    ``EGW00133``은 토큰 발급 경로 전용 ~60s backoff 로만 처리하므로 일반
    재시도 경로에서는 **non-retryable** 로 본다(혹시 ``_authenticate`` 외 경로로
    누수돼도 일반 지수 backoff 에 몰리지 않게 방어).
    """
    if msg_cd == TOKEN_RATE_LIMIT_MSG_CODE:
        return False
    if msg_cd in PERMANENT_MSG_CODES:
        return False
    if msg_cd in TRANSIENT_MSG_CODES:
        return True
    return True


def is_retryable_http_status(status_code: int) -> bool:
    """HTTP 상태 코드가 재시도 가능한지 판별."""
    return status_code in RETRYABLE_HTTP_STATUS_CODES


INSUFFICIENT_DEPOSIT_CODE = "APBK0919"


def is_insufficient_deposit(msg_cd: str) -> bool:
    """예수금 부족 에러인지 판별."""
    return msg_cd == INSUFFICIENT_DEPOSIT_CODE


def get_error_message(msg_cd: str, fallback: str = "") -> str:
    """KIS msg_cd에 대한 한글 에러 메시지 반환."""
    return KIS_ERROR_MESSAGES.get(msg_cd, fallback or f"알 수 없는 에러 ({msg_cd})")


_ERROR_BODY_OMITTED = "응답 본문 생략"


def error_code_values(body: dict[str, Any]) -> list[Any]:
    """본문에 있는 코드의 칸의 원값(``msg_cd``, ``error_code`` 의 차례)."""
    return [body[key] for key in ("msg_cd", "error_code") if key in body]


def describe_error_body(body: object) -> str:
    """오류 응답 본문을 메시지에 실을 요약으로 바꾼다.

    사전의 메시지 필드(``msg1``, 없으면 ``error_description``)가 있으면 그 값,
    코드 필드(``msg_cd``, 없으면 ``error_code``)만 있으면 ``응답 코드 <code>``,
    그 밖에는 고정 요약을 돌려준다. 본문의 원문은 돌려주지 않는다.
    """
    if isinstance(body, dict):
        for key in ("msg1", "error_description"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return value
        for value in error_code_values(body):
            if isinstance(value, str) and value.strip():
                return f"응답 코드 {value}"
    return _ERROR_BODY_OMITTED
