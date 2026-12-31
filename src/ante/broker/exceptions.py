"""Broker Adapter 모듈 예외."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime
    from typing import Any


ORDER_OUTCOME_UNKNOWN = "order_outcome_unknown"
"""접수 여부를 알 수 없어 다시 보내지 않은 매수·매도 주문의 ``error_code``."""


class BrokerError(Exception):
    """Broker 기본 예외.

    ``BrokerError`` base 자체는 의도적으로 ``EXCEPTION_TO_SPEC`` 에 등록하지
    않는다 — sub-class 5건이 모두 안정 코드를 보유하므로 base class 가
    fallback 으로 자체 raise 되는 사용 사례가 없다 (account/member/approval/
    bot/treasury sweep 의 base class 처리 동형 — ``pending_migration``
    allowlist 에 baseline 으로 유지).
    """

    pass


class AuthenticationError(BrokerError):
    """인증 실패.

    ``error_code``: KIS 원천 ``msg_cd`` (예: ``EGW00133``)를 **구조적으로**
    보존한다. ``main`` 의 startup / self-healing connect 실패 경로가 reason 에
    ``EGW00133`` 을 문자열 grep 이 아니라 ``getattr(e, "error_code", None)`` /
    isinstance 로 추출하기 위함이다(D-ACC-09 readiness reason 연동). 기본값은 빈
    문자열이라 기존 호출부(코드 미지정)는 영향이 없다.
    """

    code: str = "BROKER_AUTH_FAILED"

    def __init__(self, message: str, *, error_code: str = "") -> None:
        super().__init__(message)
        self.error_code = error_code


class TokenRateLimitError(AuthenticationError):
    """토큰 발급 빈도 제한 (KIS ``EGW00133``).

    KIS 는 접근토큰 발급을 1분당 1회만 허용한다. ``_authenticate`` 가 발급 응답에서
    ``EGW00133`` 을 감지하면 **즉시** 본 예외를 raise 하고 **내부 sleep/retry 루프를
    절대 두지 않는다**(곱셈 원천 제거). ~60s backoff cadence 는 단일 레이어
    (``main`` startup 의 bounded retry **또는** self-healing loop 의 burst interval)
    에서만 적용된다(spec 07 OAuth2 §(4)(5)(6) 단일 cadence).
    """

    code: str = "BROKER_AUTH_FAILED"

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "",
        cooldown_until: datetime | None = None,
    ) -> None:
        super().__init__(message, error_code=error_code)
        self.cooldown_until = cooldown_until


class APIError(BrokerError):
    """API 호출 실패.

    원천 KIS ``msg_cd`` 노출 정책:
        public envelope (CLI ``OutputFormatter.error`` / IPC envelope
        ``{code, message}``) 에는 ante taxonomy 안정 코드만 노출한다.
        원천 ``msg_cd`` 는 ``self.error_code`` 필드 + log message
        (``KIS API Error [{msg_cd}]: {msg1}`` 형태) 에 보존되며, public
        surface 로 변환되지 않는다.
    """

    code: str = "BROKER_API_ERROR"

    def __init__(
        self,
        message: str,
        status_code: int = 0,
        error_code: str = "",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.retryable = retryable


class IncompleteListError(APIError):
    """목록을 끝까지 받지 못했거나, 받은 응답이 온전한 목록이라고 볼 수 없음.

    ``query``는 이 목록을 세는 이름이다(따로 정하지 않으면 조회의 경로의 끝 이름).
    ``received``는 그때까지 받은 행이고 온전한 목록이 아니다 — 행이 없다는 사실에
    기대는 판정에 쓰지 않는다. ``cursor_broken``은 다음 쪽이 있다고 밝힌 응답의 연속
    키가 문자열이 아니어서 이어 받지 못했는지다. ``whole_rows``는 받은 행 하나가 그
    종목의 보유의 전부라고 볼 수 있는지다(대사가 받은 행을 쓰는 조건). ``nameless``는
    주인을 모르는 체결의 종목이다(종목도 모르면 ``""``). ``dropped``는 맞지 않아 뺀
    주문의 번호(견주는 꼴)이고, 있으면 목록은 끝까지 왔다.
    """

    code: str = "BROKER_API_ERROR"

    def __init__(
        self,
        message: str,
        *,
        query: str,
        received: list[dict[str, Any]],
        cursor_broken: bool = False,
    ) -> None:
        super().__init__(message)
        self.query = query
        self.cursor_broken = cursor_broken
        self.received = received
        self.whole_rows = False
        self.nameless: frozenset[str] = frozenset()
        self.dropped: frozenset[str] = frozenset()


class OrderNotFoundError(BrokerError):
    """주문을 찾을 수 없음.

    broker side 에서 조회/취소 대상 주문이 존재하지 않을 때. taxonomy
    ``not_found`` 카테고리.
    """

    code: str = "BROKER_ORDER_NOT_FOUND"


class RateLimitError(BrokerError):
    """Rate limit 초과.

    KIS API rate limit 초과. retryable backoff 정책의 신호로 쓰인다.
    taxonomy ``external`` 카테고리 (외부 시스템 throttling).
    """

    code: str = "BROKER_RATE_LIMITED"


class CircuitOpenError(BrokerError):
    """Circuit breaker가 OPEN 상태 — API 호출 차단.

    연속 실패 임계 도달 시 circuit breaker 가 OPEN 으로 전이해 API 호출을
    차단한다. taxonomy ``service_unavailable`` 카테고리 (broker 가용성
    임시 차단).
    """

    code: str = "BROKER_CIRCUIT_OPEN"


class CancelUnconfirmedError(BrokerError):
    """취소를 보냈고 증권사가 받았으나 취소됐는지는 모름.

    취소됐다는 답이 아니다. 끝은 증권사의 목록을 확인한 쪽이 낸다. ``number`` 는 응답이
    준 취소의 번호이고, 받지 못했으면 빈 글이다.
    """

    code: str = "BROKER_CANCEL_UNCONFIRMED"

    def __init__(self, message: str, *, number: str = "") -> None:
        super().__init__(message)
        self.number = number


class ModifyNotAppliedError(BrokerError):
    """정정이 들어가지 않은 것이 분명함 — 보내지 않았거나 증권사가 거부했다.

    원주문은 그대로다. 정정의 다른 예외는 들어갔는지 모르는 것이다.
    """

    code: str = "BROKER_MODIFY_NOT_APPLIED"


class ModifyOrgnoUnavailableError(ModifyNotAppliedError):
    """주문 정정 KRX_FWDG_ORD_ORGNO 미상 — 정정 요청 전송 불가.

    KIS 국내주식 정정(order-rvsecncl)은 원주문별 ``KRX_FWDG_ORD_ORGNO``
    (한국거래소전송주문조직번호)를 요구한다. 이 값은 place_order(order-cash) 성공
    응답에서 캡처해 둔 인메모리 캐시(``_krx_fwdg_orgno_cache``)에서만 가져오며,
    캐시 miss(재기동 등으로 소실) 또는 제출 영업일 불일치(odno 재사용) 시에는
    오값 전송을 막기 위해 본 예외를 raise 한다(전송 금지, fail-closed). Gateway 는
    이를 ``modify_orgno_unavailable`` 거부 사유로 매핑한다. taxonomy
    ``state_conflict`` 카테고리 (정정 전송 전제조건 미충족).
    """

    code: str = "BROKER_MODIFY_ORGNO_UNAVAILABLE"
