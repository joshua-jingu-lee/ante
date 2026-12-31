"""한국투자증권 (KIS) Open API 어댑터."""

from __future__ import annotations

import asyncio
import calendar
import json
import logging
from abc import abstractmethod
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, NoReturn, cast

from ante.broker.base import (
    BrokerAdapter,
    ensure_order_side,
    ensure_order_type,
    ensure_stop_limit_prices,
)
from ante.broker.circuit_breaker import CircuitBreaker
from ante.broker.error_codes import (
    GATEWAY_MSG_CODE_PREFIXES,
    PERMANENT_MSG_CODES,
    TOKEN_RATE_LIMIT_MSG_CODE,
    TRANSIENT_MSG_CODES,
    UNSURE_MSG_CODES,
    describe_error_body,
    error_code_values,
    get_error_message,
    is_retryable_http_status,
    is_retryable_msg_code,
)
from ante.broker.exceptions import (
    ORDER_OUTCOME_UNKNOWN,
    APIError,
    AuthenticationError,
    BrokerError,
    CircuitOpenError,
    IncompleteListError,
    ModifyNotAppliedError,
    ModifyOrgnoUnavailableError,
    OrderNotFoundError,
    RateLimitError,
    TokenRateLimitError,
)
from ante.broker.fill_scheduler import business_date_kst
from ante.broker.kis_response import (
    CURSOR_ABSENT,
    CURSOR_NOT_TEXT,
    CURSOR_PRESENT,
    KISBalanceSummary,
    KISBuyable,
    KISClosedHolding,
    KISFillRow,
    KISHolding,
    KISLivingRow,
    KISOrderOutput,
    KISOrderRow,
    KISPage,
    KISPrice,
    KISResponse,
    KISTokenResponse,
    text_or_empty,
)
from ante.broker.models import CommissionInfo, LivingOrder, StopLimitTerms
from ante.broker.unfinished_lists import NAMELESS_FILLS, UnfinishedLists
from ante.core import clock
from ante.core.fill_report import known_amount, order_number_key, sent_quantity
from ante.core.request_line import RequestLine, order_place
from ante.core.time import default_order_history_range

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator, Mapping

    import aiohttp

    from ante.eventbus.bus import EventBus

logger = logging.getLogger(__name__)


DEFAULT_MAX_RETRIES_ORDER = 3
DEFAULT_MAX_RETRIES_QUERY = 2
DEFAULT_MAX_RETRIES_AUTH = 2

DEFAULT_TIMEOUT_ORDER = 10
DEFAULT_TIMEOUT_QUERY = 5
DEFAULT_TIMEOUT_AUTH = 10

DEFAULT_BACKOFF_BASE = 1.0

_RATE_WINDOW_SECONDS = 1.15

TOKEN_AUTH_BACKOFF_SECONDS = 60.0

TOKEN_RATE_LIMIT_COOLDOWN_SECONDS = 60.0

_TOKEN_EXPIRY_MARGIN_MINUTES = 5

DEFAULT_CB_FAILURE_THRESHOLD = 5
DEFAULT_CB_RECOVERY_TIMEOUT = 60

_TR_CONT_HAS_NEXT = frozenset({"F", "M"})
_TR_CONT_LAST = frozenset({"D", "E"})
DEFAULT_MAX_PAGINATION_PAGES = 100

_OVERSEAS_NEW_ORDER_TR_IDS = frozenset(
    {"VTTT1002U", "TTTT1002U", "VTTT1001U", "TTTT1006U"}
)

_OVERSEAS_ORDER_TR_IDS = _OVERSEAS_NEW_ORDER_TR_IDS | {"VTTT1004U", "TTTT1004U"}

_NEW_ORDER_TR_IDS = _OVERSEAS_NEW_ORDER_TR_IDS | frozenset(
    {"VTTC0012U", "TTTC0012U", "VTTC0011U", "TTTC0011U"}
)

_ORDER_TR_IDS = _OVERSEAS_ORDER_TR_IDS | frozenset(
    {
        "VTTC0012U",
        "TTTC0012U",
        "VTTC0011U",
        "TTTC0011U",
        "VTTC0013U",
        "TTTC0013U",
    }
)

_UNKNOWN_OUTCOME_HTTP_STATUSES = frozenset({500, 502, 503, 504})

_ORDER_OUTCOME_UNKNOWN_PREFIX = "주문 접수 여부 미상 — 다시 보내지 않음: "

_RT_CD_MISSING_ATTR = "_kis_rt_cd_missing"
_ANSWERED_ATTR = "_kis_answered_refusal"
_LIMITED_ATTR = "_kis_call_limited"
_MAYBE_PLACED_ATTR = "_kis_maybe_placed"

_CALL_LIMIT_MSG_CODE = "EGW00201"
_OVERSEAS_ACCEPTED_EXAMPLE_MSG_CODE = "APBK0013"

_REGISTERED_MSG_CODES = (
    PERMANENT_MSG_CODES | TRANSIENT_MSG_CODES | {TOKEN_RATE_LIMIT_MSG_CODE}
)

DEFAULT_EXCG_ID_DVSN_CD = "KRX"

_CCLD_TR_ID_INNER_PAPER = "VTTC0081R"
_CCLD_TR_ID_INNER_LIVE = "TTTC0081R"
_CCLD_TR_ID_BEFORE_PAPER = "VTSC9215R"
_CCLD_TR_ID_BEFORE_LIVE = "CTSC9215R"

_CCLD_BOUNDARY_MONTHS = 3

_BALANCE_PAGE_LIMIT_PAPER, _BALANCE_PAGE_LIMIT_LIVE = 20, 50
_CCLD_PAGE_LIMIT_PAPER, _CCLD_PAGE_LIMIT_LIVE = 15, 100
_PENDING_PAGE_LIMIT_PAPER, _PENDING_PAGE_LIMIT_LIVE = 50, 50

_PSBL_ORDER_TR_ID_PAPER = "VTTC8908R"
_PSBL_ORDER_TR_ID_LIVE = "TTTC8908R"

_AUTH_PATH = "/oauth2/tokenP"

_ORD_DVSN = {"market": "01", "limit": "00", "stop_limit": "22"}

_MODIFIABLE_ORDER_TYPES = frozenset(_ORD_DVSN) - {"stop_limit"}


_TokenCacheKey = tuple[str, str, str]
"""(app_key, app_secret, env) config fingerprint — ``_token_cache`` 키 타입."""

_token_cache: dict[_TokenCacheKey, tuple[str, datetime]] = {}
"""config fingerprint → (access_token, expires_at) in-process shared 캐시 (T2)."""

_token_locks: dict[str, asyncio.Lock] = {}
"""app_key → 발급 직렬화 Lock (T1, lock key=app_key — rate-limit 단위)."""

_token_cooldowns: dict[str, float] = {}
"""app_key → 단조 마감(``clock.monotonic()``) — EGW00133 source-level cooldown.

T2 불변: 유효 캐시 토큰 read 는 cooldown 과 무관(hydrate 먼저)하다."""


def _get_token_lock(app_key: str) -> asyncio.Lock:
    """app_key 별 발급 Lock 을 lazy 생성/반환 (동기 구간, race-free)."""
    return _token_locks.setdefault(app_key, asyncio.Lock())


def _reset_token_cache() -> None:
    """module-level 토큰 캐시/lock/cooldown dict 초기화 (테스트 격리용)."""
    _token_cache.clear()
    _token_locks.clear()
    _token_cooldowns.clear()


def _cooldown_wall_time(deadline: float) -> datetime:
    """단조 마감을 지금의 잔여로 환산한 UTC 순간 (now 를 먼저, 단조를 나중에 읽는다)."""
    now = clock.now(UTC)
    return now + timedelta(seconds=deadline - clock.monotonic())


def _token_cooldown_until(app_key: str) -> datetime | None:
    """app_key 의 현재 EGW00133 cooldown 만료시각(UTC) 또는 ``None``."""
    deadline = _token_cooldowns.get(app_key)
    if deadline is None:
        return None
    if clock.monotonic() >= deadline:
        return None
    return _cooldown_wall_time(deadline)


def _record_token_cooldown(app_key: str) -> datetime:
    """EGW00133 수신 시 app_key cooldown 기록 후 만료시각 반환."""
    deadline = clock.monotonic() + TOKEN_RATE_LIMIT_COOLDOWN_SECONDS
    _token_cooldowns[app_key] = deadline
    return _cooldown_wall_time(deadline)


def _raise_token_rate_limit(app_key: str, *, record: bool = True) -> NoReturn:
    """EGW00133 ``TokenRateLimitError`` raise (cooldown_until 동봉)."""
    if record:
        until: datetime | None = _record_token_cooldown(app_key)
    else:
        until = _token_cooldown_until(app_key)
    msg = get_error_message(TOKEN_RATE_LIMIT_MSG_CODE)
    raise TokenRateLimitError(
        f"토큰 발급 빈도 제한 ({TOKEN_RATE_LIMIT_MSG_CODE}): {msg}",
        error_code=TOKEN_RATE_LIMIT_MSG_CODE,
        cooldown_until=until,
    )


def _is_cached_token_fresh(expires_at: datetime, *, now: datetime) -> bool:
    """캐시 토큰이 near-expiry 여유(만료 5분 전) 내에서 아직 신선한지 (T2)."""
    return now < expires_at - timedelta(minutes=_TOKEN_EXPIRY_MARGIN_MINUTES)


_KRX_FWDG_ORGNO_CACHE_MAXLEN = 1024


def _ccld_three_month_cutoff(today_kst: str) -> str:
    """inquire-daily-ccld inner/before 경계 cutoff ``YYYYMMDD`` (normative)."""
    year = int(today_kst[:4])
    month = int(today_kst[4:6])
    day = int(today_kst[6:8])
    total = (year * 12 + (month - 1)) - _CCLD_BOUNDARY_MONTHS
    target_year, target_month = divmod(total, 12)
    target_month += 1
    last_day = calendar.monthrange(target_year, target_month)[1]
    target_day = min(day, last_day)
    return f"{target_year:04d}{target_month:02d}{target_day:02d}"


def _why_stuck(page: int, cursors: tuple[str, str]) -> str | None:
    """다음 쪽이 있다는 응답에서 이어 받지 못하는 까닭(이어 받을 수 있으면 없다)."""
    if CURSOR_NOT_TEXT in cursors:
        return "연속 키가 문자열이 아니다"
    if CURSOR_PRESENT not in cursors:
        return "연속 키가 없다"
    if page == DEFAULT_MAX_PAGINATION_PAGES:
        return "최대 쪽에 닿았다"
    return None


def _why_not_whole(tr_cont: str, page: KISPage, page_limit: int) -> str | None:
    """온전한 목록의 쪽이라고 볼 수 없는 까닭(볼 수 있으면 없다)."""
    if tr_cont in _TR_CONT_HAS_NEXT:
        return None if page.rows else "다음 쪽이 있다는데 행이 없다"
    if tr_cont not in _TR_CONT_LAST:
        if page.cursor_states[1] != CURSOR_ABSENT:
            return "끝을 밝히지 않았는데 다음 키가 있다"
        if len(page.rows) >= page_limit:
            return "끝을 밝히지 않았는데 쪽이 꽉 찼다"
    if page.unlisted:
        return "행의 자리도 조회할 내용이 없다는 코드도 없다"
    return None


def _described(
    page: int, reason: str, tr_cont: str, body: KISPage, more: str = ""
) -> str:
    """그 쪽의 번호와 까닭과, 표시와 두 키의 상태와 덧붙일 값."""
    front, back = body.cursor_states
    return (
        f"{page}쪽: {reason} "
        f"(tr_cont={tr_cont or '없음'}, 앞의 키 {front}, 뒤의 키 {back}{more})"
    )


def _order_outcome_unknown(error: Exception, tr_id: str = "") -> bool:
    """접수 여부를 알 수 없는 실패인지. 해외의 신규 주문은 한도와 거부 밖의 모두다."""
    unsure = isinstance(error, APIError) and (
        error.error_code in UNSURE_MSG_CODES or 300 <= error.status_code < 400
    )
    unread = tr_id in _OVERSEAS_NEW_ORDER_TR_IDS and not (
        getattr(error, _LIMITED_ATTR, False) or _overseas_refused(error, tr_id)
    )
    return unsure or unread or _unanswered(error)


def _overseas_refused(error: Exception, tr_id: str) -> bool:
    """해외의 신규 주문과 취소에 거부라고 답한 응답인지. 다시 보내지 않는다."""
    return tr_id in _OVERSEAS_ORDER_TR_IDS and _answered_refusal(error)


def _answered_refusal(error: Exception) -> bool:
    """해외의 주문의 응답 가운데 거부의 정의. 거래 코드는 부르는 쪽이 본다."""
    return (
        isinstance(error, APIError)
        and bool(getattr(error, _ANSWERED_ATTR, False))
        and not getattr(error, _MAYBE_PLACED_ATTR, False)
        and error.status_code < 500
        and error.status_code != 408
        and error.error_code != _OVERSEAS_ACCEPTED_EXAMPLE_MSG_CODE
        and error.error_code.strip() in ("", error.error_code)
    )


def _unanswered(error: Exception) -> bool:
    """답을 알 수 없는 실패(무응답·끊김·미등록 코드 5xx·해석 못 한 200)인지."""
    import aiohttp

    if isinstance(
        error, (TimeoutError, ConnectionError, OSError, json.JSONDecodeError)
    ):
        return True
    if isinstance(
        error,
        (
            aiohttp.ClientConnectionError,
            aiohttp.ClientPayloadError,
            aiohttp.ContentTypeError,
        ),
    ):
        return True
    if isinstance(error, APIError):
        if getattr(error, _RT_CD_MISSING_ATTR, False):
            return True
        return (
            error.status_code in _UNKNOWN_OUTCOME_HTTP_STATUSES
            and error.error_code not in _REGISTERED_MSG_CODES
        )
    return False


def _marked(error: APIError, resp: KISResponse) -> APIError:
    """증권사가 답한 분명한 거부와, 호출의 한도로 돌려보낸 응답에 표지를 단다."""
    refused = isinstance(resp.rt_cd, str) and resp.rt_cd.strip() not in ("", "0")
    coded = error.status_code == 0 or bool(resp.code.strip())
    busy = error.status_code == 429 or resp.code in TRANSIENT_MSG_CODES
    if refused and coded and not busy:
        gateway = resp.code.startswith(GATEWAY_MSG_CODE_PREFIXES)
        setattr(error, _ANSWERED_ATTR, not gateway)
    over = error.status_code == 429
    told = refused or (over and "rt_cd" not in resp.body)
    codes = error_code_values(resp.body)
    named = resp.code == _CALL_LIMIT_MSG_CODE or (over and not codes)
    alone = all(code == _CALL_LIMIT_MSG_CODE for code in codes)
    placed = KISOrderOutput.from_body(resp.body).odno not in (None, "")
    unsure = any(text_or_empty(code).strip() in UNSURE_MSG_CODES for code in codes)
    heard = error.status_code == 0 or is_retryable_http_status(error.status_code)
    setattr(error, _LIMITED_ATTR, told and named and alone and not placed and heard)
    setattr(error, _MAYBE_PLACED_ATTR, placed or unsure)
    return error


def _refused_with_code(error: Exception) -> bool:
    """일시 코드와 토큰 코드가 아닌 오류 코드가 붙은 ``APIError``인지."""
    return (
        isinstance(error, APIError)
        and bool(error.error_code)
        and error.error_code not in TRANSIENT_MSG_CODES
        and error.error_code != TOKEN_RATE_LIMIT_MSG_CODE
    )


def _clearly_refused(error: Exception) -> bool:
    """증권사가 분명히 거부한 응답인지(접수 여부를 모르는 실패는 아니다)."""
    return _refused_with_code(error) and not _order_outcome_unknown(error)


def _second_cancel_refused(error: Exception) -> bool:
    """취소의 둘째 바디가 거부된 응답인지."""
    return _refused_with_code(error) and not _unanswered(error)


def _cancel_refused(error: Exception) -> bool:
    """취소의 첫 바디가 거부된 응답인지(HTTP 상태는 보지 않는다)."""
    return _refused_with_code(error) and not getattr(error, _RT_CD_MISSING_ATTR, False)


@dataclass
class _StopLimitCall:
    """요청 하나의 표지. ``refused``인 실패는 재시도와 차단기 기록 없이 끝난다.

    ``no_resend``면 접수 여부를 모르는 실패를 다시 보내지 않는다. ``in_doubt``는 보낸
    것이 들어갔는지 모르는지다. ``past_queries``면 조회의 실패만으로 열린 차단기를
    지나간다.
    """

    refused: Callable[[Exception], bool] = lambda _: False
    retries_used: int = 0
    past_breaker: bool = False
    no_resend: bool = False
    in_doubt: bool = False
    past_queries: bool = False


class KISErrorClassifier:
    """KIS API 에러를 분류하여 재시도/즉시실패/서킷브레이크를 결정한다."""

    @staticmethod
    def classify(error: Exception) -> tuple[bool, bool]:
        """에러를 분류하여 (retryable, record_cb_failure) 튜플을 반환한다.

        Returns:
            retryable: 재시도 가능 여부
            record_cb_failure: circuit breaker에 실패 기록 여부
        """
        if isinstance(error, (CircuitOpenError, AuthenticationError)):
            return False, False
        if isinstance(error, TimeoutError):
            return True, True
        if isinstance(error, (ConnectionError, OSError)):
            return True, True
        if isinstance(error, RateLimitError):
            return True, True
        if isinstance(error, APIError):
            if not error.retryable:
                return False, False
            return True, True
        return False, False

    @staticmethod
    def to_api_error(error: Exception, timeout: float) -> Exception:
        """네트워크/타임아웃 에러를 APIError로 래핑한다."""
        if isinstance(error, TimeoutError):
            return APIError(f"타임아웃 ({timeout:.0f}초 초과)", retryable=True)
        if isinstance(error, (ConnectionError, OSError)):
            return APIError(str(error), retryable=True)
        return error

    @staticmethod
    def log_label(error: Exception) -> str:
        """에러 종류별 로그 라벨 반환."""
        if isinstance(error, TimeoutError):
            return "API 타임아웃"
        if isinstance(error, (ConnectionError, OSError)):
            return "네트워크 오류"
        if isinstance(error, RateLimitError):
            return "Rate limit"
        return "API 오류"


@contextmanager
def _told_as_error(timeout: float) -> Iterator[None]:
    """증권사의 오류가 아닌 실패를 글이 있는 ``APIError`` 로 올린다."""
    try:
        yield
    except BrokerError:
        raise
    except Exception as e:
        cause = str(KISErrorClassifier.to_api_error(e, timeout))
        raise APIError(cause or type(e).__name__, retryable=True) from e


@contextmanager
def _unsent_as_refused(call: _StopLimitCall, timeout: float) -> Iterator[None]:
    """신규 주문을 보내기 전의 실패를 ``BrokerError`` 로 바꾼다."""
    try:
        yield
    except BrokerError:
        raise
    except Exception as e:
        if call.in_doubt:
            raise
        cause = str(KISErrorClassifier.to_api_error(e, timeout))
        raise BrokerError(
            f"주문을 보내기 전에 실패했습니다: {cause or type(e).__name__}"
        ) from e


def _placed_output(body: dict[str, Any]) -> tuple[str, str | None]:
    """신규 주문의 주문번호와 조직번호. 번호를 읽지 못하면 접수 여부 미상이다."""
    output = KISOrderOutput.from_body(body)
    if output.order_id is None:
        raise APIError(
            f"{_ORDER_OUTCOME_UNKNOWN_PREFIX}성공 응답의 주문 번호를 읽지 못했다",
            error_code=ORDER_OUTCOME_UNKNOWN,
        )
    return output.order_id, output.exchange_orgno


class KISRetryHandler:
    """지수 백오프 기반 재시도 전략을 관리한다."""

    def __init__(self, backoff_base: float = DEFAULT_BACKOFF_BASE) -> None:
        self._backoff_base = backoff_base

    def backoff_delay(self, attempt: int) -> float:
        """attempt 번째 시도의 백오프 대기 시간(초)."""
        return cast("float", self._backoff_base * (2**attempt))

    def should_retry(self, attempt: int, max_retries: int) -> bool:
        """재시도 여부 결정."""
        return attempt < max_retries

    async def wait_and_log(
        self,
        attempt: int,
        max_retries: int,
        tr_id: str,
        error: Exception,
    ) -> None:
        """백오프 대기 후 로그를 남긴다."""
        wait = self.backoff_delay(attempt)
        label = KISErrorClassifier.log_label(error)
        detail = (
            f": {error}"
            if not isinstance(error, (TimeoutError, RateLimitError))
            else ""
        )
        logger.warning(
            "%s [%s] 재시도 %d/%d (%.1f초 후)%s",
            label,
            tr_id,
            attempt + 1,
            max_retries,
            wait,
            detail,
        )
        await asyncio.sleep(wait)


def reads_paper(config: Mapping[str, Any]) -> bool:
    """모의투자인지. 값이 없으면 모의이고, 있으면 그 값의 참 거짓으로 읽는다."""
    value: bool = config.get("is_paper", True)
    return value


class KISBaseAdapter(BrokerAdapter):
    """KIS Open API 공통 레이어 (인증, HTTP, 에러 처리, 재시도, 서킷브레이커).

    국내/해외 공통 로직을 추상화하는 중간 계층.
    시장별 서브클래스(KISDomesticAdapter, KISOverseasAdapter)가 이를 상속한다.
    """

    def __init__(
        self,
        config: dict[str, Any],
        eventbus: EventBus | None = None,
    ) -> None:
        super().__init__(config)

        self.app_key: str = config["app_key"]
        self.app_secret: str = config["app_secret"]
        self.account_no: str = config["account_no"]
        self.is_paper: bool = reads_paper(config)
        self._eventbus = eventbus

        if self.is_paper:
            self.base_url = "https://openapivts.koreainvestment.com:29443"
        else:
            self.base_url = "https://openapi.koreainvestment.com:9443"

        self.access_token: str | None = None
        self.token_expires_at: datetime | None = None

        self._session: Any = None

        self._request_times: deque[float] = deque()
        self._request_line = RequestLine()
        self._rate_limit_per_window: int = 1 if self.is_paper else 3

        self._max_retries_order: int = config.get(
            "retry.max_retries_order", DEFAULT_MAX_RETRIES_ORDER
        )
        self._max_retries_query: int = config.get(
            "retry.max_retries_query", DEFAULT_MAX_RETRIES_QUERY
        )
        self._max_retries_auth: int = config.get(
            "retry.max_retries_auth", DEFAULT_MAX_RETRIES_AUTH
        )
        self._backoff_base: float = config.get(
            "retry.backoff_base_seconds", DEFAULT_BACKOFF_BASE
        )

        self._timeout_order: float = config.get("timeout.order", DEFAULT_TIMEOUT_ORDER)
        self._timeout_query: float = config.get("timeout.query", DEFAULT_TIMEOUT_QUERY)
        self._timeout_auth: float = config.get("timeout.auth", DEFAULT_TIMEOUT_AUTH)
        limits = (2 * self._timeout_auth, self._timeout_order, self._timeout_query)
        self.answer_limit = sum(limits)

        cb_threshold = config.get(
            "circuit_breaker.failure_threshold", DEFAULT_CB_FAILURE_THRESHOLD
        )
        cb_timeout = config.get(
            "circuit_breaker.recovery_timeout", DEFAULT_CB_RECOVERY_TIMEOUT
        )
        self._circuit_breaker = CircuitBreaker(
            failure_threshold=cb_threshold,
            recovery_timeout=cb_timeout,
            eventbus=eventbus,
            name="kis",
        )

        self._retry_handler = KISRetryHandler(backoff_base=self._backoff_base)
        self._unfinished_lists = UnfinishedLists()

    def bind_account(self, account_id: str, eventbus: EventBus) -> None:
        """목록 조회와 차단기의 알림에 적을 계좌와 알림을 낼 버스를 묶는다."""
        self._circuit_breaker.bind(account_id, eventbus)
        self._unfinished_lists.bind(account_id, eventbus)

    async def tell_incomplete_list(self, error: IncompleteListError) -> None:
        """끝까지 오지 않은 목록을 횟수를 기다리지 않고 알린다."""
        await self._unfinished_lists.tell(error)

    @property
    def circuit_breaker(self) -> CircuitBreaker:
        """Circuit breaker 접근자."""
        return self._circuit_breaker

    async def connect(self) -> None:
        """KIS API 연결 및 인증.

        멱등: 이미 연결된 상태(``is_connected`` 이고 활성 session 보유)면
        새 session 을 만들지 않고 즉시 반환한다. ``get_broker`` 가 connect-성공-후
        -캐시하므로, 호출자(CLI ``_get_broker``·runtime startup)가 캐시된
        어댑터에 connect 를 재호출해도 기존 session 교체로 인한 누수가 없다.
        """
        if self.is_connected and self._session is not None:
            return

        try:
            import aiohttp
        except ImportError as e:
            raise ImportError("aiohttp 패키지가 필요합니다: pip install aiohttp") from e

        self._session = aiohttp.ClientSession()
        try:
            await self._authenticate()
        except BaseException:
            session, self._session = self._session, None
            try:
                await session.close()
            except Exception:
                pass
            raise
        self.is_connected = True
        logger.info("KIS API 연결 완료 (모의투자: %s)", self.is_paper)

    async def disconnect(self) -> None:
        """연결 해제."""
        if self._session:
            await self._session.close()
            self._session = None
        self.is_connected = False
        logger.info("KIS API 연결 해제")

    async def _authenticate(self) -> None:
        """OAuth2 접근 토큰 발급 — single-flight + shared 캐시 + cooldown."""
        if self._hydrate_from_cache():
            return

        if _token_cooldown_until(self.app_key) is not None:
            _raise_token_rate_limit(self.app_key, record=False)

        lock = _get_token_lock(self.app_key)
        async with lock:
            if self._hydrate_from_cache():
                return
            if _token_cooldown_until(self.app_key) is not None:
                _raise_token_rate_limit(self.app_key, record=False)
            token, expires_at = await self._issue_token()
            _token_cache[self._token_cache_key()] = (token, expires_at)
            self.access_token = token
            self.token_expires_at = expires_at
            logger.info("KIS 토큰 발급 완료")

    def _token_cache_key(self) -> _TokenCacheKey:
        """``_token_cache`` config fingerprint 키 — (app_key, app_secret, env)."""
        env = "paper" if self.is_paper else "live"
        return (self.app_key, self.app_secret, env)

    def _hydrate_from_cache(self) -> bool:
        """shared 캐시에 신선한 토큰이 있으면 인스턴스에 hydrate (T2)."""
        cached = _token_cache.get(self._token_cache_key())
        if cached is None:
            return False
        token, expires_at = cached
        if not _is_cached_token_fresh(expires_at, now=clock.now(UTC)):
            return False
        self.access_token = token
        self.token_expires_at = expires_at
        return True

    async def _issue_token(self) -> tuple[str, datetime]:
        """KIS OAuth2 토큰 1회 발급 — msg_cd 파싱 + EGW00133 즉시 raise (T3/T4)."""
        import aiohttp

        url = f"{self.base_url}/oauth2/tokenP"
        data = {
            "grant_type": "client_credentials",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
        }

        timeout = self._get_timeout(url)
        async with asyncio.timeout(timeout):
            async with self._session.post(
                url, json=data, headers={"content-type": "application/json"}
            ) as response:
                if response.status != 200:
                    body = await self._read_token_error_body(response)
                    self._raise_token_error(response.status, body)

                payload: Any = None
                try:
                    payload = await response.json()
                except (
                    ValueError,
                    RecursionError,
                    LookupError,
                    aiohttp.ContentTypeError,
                ):
                    payload = None
                result: dict[str, Any] = payload if isinstance(payload, dict) else {}
                token = KISTokenResponse.from_payload(result).token
                if token is None:
                    self._raise_token_error(response.status, result)

                expires_at = clock.now(UTC) + timedelta(hours=24)
                return token, expires_at

    @staticmethod
    async def _read_token_error_body(response: Any) -> dict[str, Any] | str:
        """non-200 토큰 응답 body 를 dict(가능 시) 또는 빈 문자열로 반환 (T3)."""
        try:
            parsed = json.loads(await response.text(errors="replace"))
        except (ValueError, TypeError, RecursionError, LookupError):
            return ""
        return parsed if isinstance(parsed, dict) else ""

    def _raise_token_error(self, status: int, body: dict[str, Any] | str) -> NoReturn:
        """토큰 발급 에러 raise — EGW00133 은 TokenRateLimitError (T3/T4)."""
        code = KISTokenResponse.from_payload(body).code
        if code == TOKEN_RATE_LIMIT_MSG_CODE:
            _raise_token_rate_limit(self.app_key)
        raise AuthenticationError(
            f"인증 실패 (HTTP {status}): {describe_error_body(body)}",
            error_code=code,
        )

    async def _ensure_authenticated(self) -> None:
        """토큰 유효성 확인 및 재발급 (재발급도 single-flight/캐시 적용)."""
        if (
            not self.access_token
            or not self.token_expires_at
            or clock.now(UTC)
            >= self.token_expires_at - timedelta(minutes=_TOKEN_EXPIRY_MARGIN_MINUTES)
        ):
            await self._authenticate()

    async def _rate_limit_wait(self) -> None:
        """창 ``(t-1.15, t]`` 의 한도로 줄 세워 대기하고 인증 확인 뒤 시각을 기록."""
        await self._request_line.take(
            self._request_times,
            self._rate_limit_per_window,
            _RATE_WINDOW_SECONDS,
            self._ensure_authenticated,
        )

    def _get_timeout(self, url: str) -> float:
        """URL 기반 타임아웃 결정."""
        if _AUTH_PATH in url:
            return self._timeout_auth
        return self._timeout_order

    def _get_max_retries(self, url: str, tr_id: str) -> int:
        """API 유형별 최대 재시도 횟수."""
        if _AUTH_PATH in url:
            return self._max_retries_auth
        if tr_id in _ORDER_TR_IDS:
            return self._max_retries_order
        return self._max_retries_query

    def _get_headers(self, tr_id: str = "") -> dict[str, str]:
        """API 요청 헤더 구성."""
        return {
            "Content-Type": "application/json",
            "authorization": f"Bearer {self.access_token}",
            "appKey": self.app_key,
            "appSecret": self.app_secret,
            "tr_id": tr_id,
            "custtype": "P",
        }

    async def _handle_response(self, response: Any) -> dict[str, Any]:
        """API 응답 처리 (에러 분류 포함)."""
        if response.status != 200:
            retryable = is_retryable_http_status(response.status)
            msg_cd = ""
            payload: Any = None
            resp: KISResponse | None = None
            try:
                text = await response.text(errors="replace")
                if isinstance(text, bytes):
                    text = text.decode("utf-8", errors="replace")
                payload = json.loads(text) if text else {}
                resp = KISResponse.from_payload(payload)
                if resp is not None and resp.is_http_rejection:
                    msg_cd = resp.http_error_code(_REGISTERED_MSG_CODES)
            except (ValueError, TypeError, RecursionError, LookupError):
                payload = None
            if msg_cd and resp is not None:
                msg1 = resp.message
                if not msg1:
                    msg1 = get_error_message(msg_cd)
                if msg_cd in PERMANENT_MSG_CODES:
                    retryable = False
                elif not is_retryable_http_status(response.status):
                    retryable = False
                elif msg_cd in TRANSIENT_MSG_CODES:
                    retryable = True
                coded = APIError(
                    f"KIS API Error [{msg_cd}]: {msg1}",
                    error_code=msg_cd,
                    status_code=response.status,
                    retryable=retryable,
                )
                raise _marked(coded, resp)
            summary = describe_error_body(payload)
            plain = APIError(
                f"HTTP {response.status}: {summary}",
                status_code=response.status,
                retryable=retryable,
            )
            raise _marked(plain, resp) if resp is not None and text else plain

        decoded = True
        try:
            result: dict[str, Any] = await response.json()
        except (UnicodeError, LookupError, RecursionError):
            decoded = False
        if not decoded:
            raise json.JSONDecodeError("응답 본문을 디코드하지 못했다", "", 0)
        parsed = KISResponse.from_payload(result)
        if parsed is None:
            raise json.JSONDecodeError("응답 본문이 JSON 객체가 아니다", "", 0)
        if parsed.rt_cd != "0":
            msg_cd = parsed.code
            msg1 = parsed.message
            if not msg1:
                msg1 = get_error_message(msg_cd)
            retryable = parsed.msg_cd_is_text and is_retryable_msg_code(msg_cd)
            error = APIError(
                f"KIS API Error [{msg_cd}]: {msg1}",
                error_code=msg_cd,
                retryable=retryable,
            )
            if parsed.rt_cd in (None, ""):
                setattr(error, _RT_CD_MISSING_ATTR, True)
            raise _marked(error, parsed)
        return parsed.body

    async def _request(
        self,
        method: str,
        url: str,
        tr_id: str,
        params: dict[str, str] | None = None,
        json_data: dict[str, Any] | None = None,
        *,
        stop_limit: _StopLimitCall | None = None,
    ) -> dict[str, Any]:
        """API 요청 공통 래퍼 (circuit breaker + 재시도 + 타임아웃)."""
        body, _ = await self._request_with_cont(
            method,
            url,
            tr_id,
            params=params,
            json_data=json_data,
            stop_limit=stop_limit,
        )
        return body

    def _check_breaker(self, call: _StopLimitCall) -> bool:
        """차단기가 열려 있으면 요청을 막는다. 열린 것을 지나간 요청이면 참이다."""
        if call.past_queries and self._circuit_breaker.opened_by_queries():
            return True
        if not call.past_breaker:
            self._circuit_breaker.check()
        return False

    async def _before_sending(
        self, tr_id: str, cont_header: str, *, first: bool
    ) -> dict[str, str]:
        """토큰과 요청의 창을 기다려 머리말을 준다. 첫 시도는 토큰을 먼저 확인한다."""
        if first:
            await self._ensure_authenticated()
        with order_place(tr_id in _ORDER_TR_IDS):
            await self._rate_limit_wait()
        headers = self._get_headers(tr_id)
        if cont_header:
            headers["tr_cont"] = cont_header
        return headers

    def _count_success(self, tr_id: str, passed: bool) -> None:
        """성공을 적는다. 열린 차단기를 지나간 것은 차단기에 적지 않는다."""
        if not passed:
            self._circuit_breaker.record_success()
        if tr_id in _ORDER_TR_IDS:
            self._circuit_breaker.forget_order_failure()

    def _count_failure(self, tr_id: str, passed: bool) -> None:
        """세는 실패를 적는다. 열린 차단기를 지나간 것은 차단기에 적지 않는다."""
        if not passed:
            self._circuit_breaker.record_failure()
        if tr_id in _ORDER_TR_IDS:
            self._circuit_breaker.record_order_failure()

    def _record_lost(self, passed: bool, lost: bool = True) -> None:
        """열린 차단기를 지나간 요청이 답을 받지 못했으면 주문의 길의 실패로 적는다."""
        if passed and lost:
            self._circuit_breaker.record_order_failure()

    async def _request_with_cont(
        self,
        method: str,
        url: str,
        tr_id: str,
        params: dict[str, str] | None = None,
        json_data: dict[str, Any] | None = None,
        cont_header: str = "",
        *,
        cb_exempt_timeout: bool = False,
        stop_limit: _StopLimitCall | None = None,
    ) -> tuple[dict[str, Any], str]:
        """API 요청 공통 래퍼. ``past_breaker``면 차단기를 보지도 실패를 적지도 않음."""
        call = stop_limit or _StopLimitCall()
        passed = self._check_breaker(call)
        first = call.retries_used

        max_retries = self._get_max_retries(url, tr_id)
        timeout = self._timeout_order if tr_id in _ORDER_TR_IDS else self._timeout_query
        last_error: Exception | None = None

        for attempt in range(first, max_retries + 1):
            call.retries_used = attempt
            sending = False
            try:
                headers = await self._before_sending(
                    tr_id, cont_header, first=attempt == first
                )
                sending = call.in_doubt = True
                result = await self._send_http(
                    method, url, headers, params, json_data, timeout
                )
                self._count_success(tr_id, passed)
                return result
            except Exception as e:
                if not sending:
                    self._record_lost(passed)
                    raise
                doubtful = _order_outcome_unknown(e, tr_id)
                call.in_doubt = doubtful or not isinstance(e, APIError)
                self._record_lost(passed, call.in_doubt)
                if call.refused(e):
                    raise
                retryable, record_failure = KISErrorClassifier.classify(e)
                once = call.no_resend or tr_id in _NEW_ORDER_TR_IDS
                unknown = once and doubtful
                again = retryable and not _overseas_refused(e, tr_id)
                if not again and not unknown:
                    raise
                last_error = KISErrorClassifier.to_api_error(e, timeout)
                if (
                    record_failure
                    and not call.past_breaker
                    and (unknown or not getattr(e, _ANSWERED_ATTR, False))
                    and not (cb_exempt_timeout and isinstance(e, TimeoutError))
                ):
                    self._count_failure(tr_id, passed)
                if unknown:
                    cause = str(last_error) or type(e).__name__
                    raise APIError(
                        f"{_ORDER_OUTCOME_UNKNOWN_PREFIX}{cause}",
                        status_code=e.status_code if isinstance(e, APIError) else 0,
                        error_code=ORDER_OUTCOME_UNKNOWN,
                    ) from e
                more = self._retry_handler.should_retry(attempt, max_retries)
                if not more or (passed and not once):
                    break
                await self._retry_handler.wait_and_log(attempt, max_retries, tr_id, e)

        raise last_error  # type: ignore[misc]

    async def _send_http(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        params: dict[str, str] | None,
        json_data: dict[str, Any] | None,
        timeout: float,
    ) -> tuple[dict[str, Any], str]:
        """단일 HTTP 요청 실행 (타임아웃 적용)."""
        async with asyncio.timeout(timeout):
            if method == "GET":
                async with self._session.get(
                    url, headers=headers, params=params
                ) as resp:
                    body = await self._handle_response(resp)
                    return body, resp.headers.get("tr_cont", "")
            else:
                async with self._session.post(
                    url, headers=headers, json=json_data, allow_redirects=False
                ) as resp:
                    body = await self._handle_response(resp)
                    return body, resp.headers.get("tr_cont", "")

    async def _request_paginated(
        self,
        method: str,
        url: str,
        tr_id: str,
        base_params: dict[str, str],
        row_key: str,
        *,
        page_limit: int,
        cb_exempt_timeout: bool = False,
        cursor_suffix: Literal["100", "200"] = "100",
        object_row: bool = False,
        call: _StopLimitCall | None = None,
        counted_as: str = "",
    ) -> list[dict[str, Any]]:
        """``row_key`` 행 누적(온전한 목록이 아니면 ``IncompleteListError``)."""
        if page_limit < 1:
            raise ValueError(f"page_limit은 1 이상이어야 한다: {page_limit}")
        query = counted_as or url.rsplit("/", 1)[-1]
        flawed: KISPage | None = None
        said = ""
        rows: list[dict[str, Any]] = []
        params = dict(base_params)
        cont_header = ""

        marked: dict[str, Any] = {} if call is None else {"stop_limit": call}

        for page in range(1, DEFAULT_MAX_PAGINATION_PAGES + 1):
            body, tr_cont = await self._request_with_cont(
                method,
                url,
                tr_id,
                params=params,
                cont_header=cont_header,
                cb_exempt_timeout=cb_exempt_timeout,
                **marked,
            )
            page_body = KISPage.from_body(
                body, row_key, cursor_suffix=cursor_suffix, object_row=object_row
            )
            rows.extend(page_body.rows)

            doubt = _why_not_whole(tr_cont, page_body, page_limit)
            if doubt and flawed is None:
                flawed = page_body
                counts = f"행 {len(page_body.rows)}건, 최대 {page_limit}건"
                more = f", {counts}, msg_cd={page_body.shown_code}"
                said = _described(page, doubt, tr_cont, page_body, more)

            if tr_cont not in _TR_CONT_HAS_NEXT:
                break

            cursors = page_body.cursor_states
            if reason := _why_stuck(page, cursors):
                await self._end_unfinished(
                    f"[{tr_id}] {_described(page, reason, tr_cont, page_body)}",
                    query,
                    rows,
                    cursor_broken=CURSOR_NOT_TEXT in cursors,
                )

            params[f"CTX_AREA_FK{cursor_suffix}"] = page_body.next_fk
            params[f"CTX_AREA_NK{cursor_suffix}"] = page_body.next_nk
            cont_header = "N"

        if flawed is not None:
            if page_body is not flawed and page_body.unlisted:
                said += f", 끝 쪽의 msg_cd={page_body.shown_code}"
            await self._end_unfinished(f"[{tr_id}] {said}", query, rows)
        await self._unfinished_lists.finished(query)
        return rows

    async def _end_unfinished(
        self,
        said: str,
        query: str,
        rows: list[dict[str, Any]],
        *,
        cursor_broken: bool = False,
    ) -> NoReturn:
        """이어진 실패로 세고, 받은 행을 실은 오류로 끝낸다."""
        error = IncompleteListError(
            f"연속 조회를 끝까지 받지 못했다 {said}",
            query=query,
            received=rows,
            cursor_broken=cursor_broken,
        )
        await self._unfinished_lists.unfinished(error)
        raise error

    @abstractmethod
    async def get_account_balance(self) -> dict[str, Any]:
        """계좌 잔고 조회."""
        ...

    @abstractmethod
    async def get_positions(self) -> list[dict[str, Any]]:
        """보유 포지션 조회."""
        ...

    @abstractmethod
    async def get_current_price(self, symbol: str) -> float:
        """현재가 조회."""
        ...

    @abstractmethod
    async def get_buyable(
        self,
        symbol: str,
        price: float | None = None,
        order_type: str = "market",
    ) -> dict[str, float]:
        """매수가능 조회 (KIS ``inquire-psbl-order``)."""
        ...

    @abstractmethod
    async def place_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str = "market",
        price: float | None = None,
        stop_price: float | None = None,
    ) -> str:
        """주문 접수."""
        ...

    @abstractmethod
    async def cancel_order(
        self,
        order_id: str,
        *,
        stop_limit: StopLimitTerms | None = None,
        once: bool = False,
    ) -> bool:
        """주문 취소."""
        ...

    @abstractmethod
    async def modify_order(
        self,
        order_id: str,
        *,
        quantity: float | None = None,
        price: float | None = None,
        order_type: str = "limit",
    ) -> str | None:
        """주문 정정 (v1=price-only)."""
        ...

    @abstractmethod
    async def get_order_status(self, order_id: str) -> dict[str, Any]:
        """주문 상태 조회."""
        ...

    @abstractmethod
    async def get_pending_orders(self) -> list[dict[str, Any]]:
        """미체결 주문 목록 조회."""
        ...

    @abstractmethod
    async def get_account_positions(self) -> list[dict[str, Any]]:
        """대사용 보유 잔고 조회."""
        ...

    @abstractmethod
    async def get_order_history(
        self,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """주문/체결 이력 조회."""
        ...

    @abstractmethod
    async def get_instruments(self, exchange: str = "KRX") -> list[dict[str, Any]]:
        """종목 마스터 데이터 조회."""
        ...

    @abstractmethod
    def get_commission_info(self) -> CommissionInfo:
        """수수료율 정보 반환."""
        ...


def _nameless(
    rows: list[KISFillRow], received: list[dict[str, Any]]
) -> IncompleteListError:
    """누구의 체결인지 모르는 행이 있는 목록의 오류. 셈의 이름은 연속 조회와 따로다."""
    error = IncompleteListError(
        f"주문번호가 없는 체결의 행이 {len(rows)}건 있다",
        query=NAMELESS_FILLS,
        received=received,
    )
    error.nameless = frozenset(row.symbol for row in rows)
    return error


class KISDomesticAdapter(KISBaseAdapter):
    """한국투자증권 국내주식 전용 어댑터.

    KISBaseAdapter를 상속하여 국내주식 API 경로, 주문 파라미터,
    시세 조회, 수수료 등 국내 전용 로직을 구현한다.
    """

    broker_id: str = "kis-domestic"
    broker_name: str = "한국투자증권 국내"
    broker_short_name: str = "KIS"
    purchasable_probe_symbol: str = "005930"

    def __init__(
        self,
        config: dict[str, Any],
        eventbus: EventBus | None = None,
    ) -> None:
        config.setdefault("exchange", "KRX")
        config.setdefault("currency", "KRW")
        super().__init__(config, eventbus)

        self._buy_commission_rate: float = config.get(
            "buy_commission_rate",
            config.get("commission_rate", 0.00015),
        )
        self._sell_commission_rate: float = config.get(
            "sell_commission_rate",
            config.get("commission_rate", 0.00015)
            + config.get("sell_tax_rate", 0.0018),
        )

        self._krx_fwdg_orgno_cache: OrderedDict[str, tuple[str, str]] = OrderedDict()

    @classmethod
    def accepted_order_types(cls, broker_config: Mapping[str, Any]) -> frozenset[str]:
        """시장가와 지정가, 실전투자이면 스톱지정가도."""
        if reads_paper(broker_config):
            return frozenset({"market", "limit"})
        return frozenset({"market", "limit", "stop_limit"})

    def backfills_from_holdings(self) -> bool:
        """모의투자의 체결 내역은 당일의 체결을 늦게 줄 수 있다."""
        return self.is_paper

    def _balance_params(self) -> dict[str, str]:
        """잔고 조회 공통 파라미터."""
        return {
            "CANO": self.account_no[:8],
            "ACNT_PRDT_CD": self.account_no[8:10],
            "AFHR_FLPR_YN": "N",
            "OFL_YN": "",
            "INQR_DVSN": "01",
            "UNPR_DVSN": "01",
            "FUND_STTL_ICLD_YN": "N",
            "FNCG_AMT_AUTO_RDPT_YN": "N",
            "PRCS_DVSN": "00",
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        }

    async def get_account_balance(self) -> dict[str, float]:
        """계좌 잔고 조회."""
        tr_id = "VTTC8434R" if self.is_paper else "TTTC8434R"
        url = f"{self.base_url}/uapi/domestic-stock/v1/trading/inquire-balance"
        result = await self._request("GET", url, tr_id, params=self._balance_params())

        summary = KISBalanceSummary.from_body(result)
        balance = {"cash": summary.cash}
        if summary.cash_d2 is not None:
            balance["cash_d2"] = summary.cash_d2
        return balance | {
            "total_assets": summary.total_assets,
            "purchase_amount": summary.purchase_amount,
            "eval_amount": summary.eval_amount,
            "total_profit_loss": summary.total_profit_loss,
            "substitute_amount": summary.substitute_amount,
        }

    @staticmethod
    def _read_holdings(rows: list[dict[str, Any]]) -> list[KISHolding]:
        """보유의 행을 읽는다(수량이 0 이하면 뺀다)."""
        holdings = [KISHolding.from_row(row) for row in rows]
        return [h for h in holdings if h is not None]

    @staticmethod
    def _position_record(h: KISHolding) -> dict[str, Any]:
        """보유 하나의 반환 dict."""
        return {
            "symbol": h.symbol,
            "name": h.name,
            "quantity": h.quantity,
            "avg_price": h.avg_price,
            "current_price": h.current_price,
            "eval_amount": h.eval_amount,
            "profit_loss": h.profit_loss,
            "profit_loss_rate": h.profit_loss_rate,
        }

    async def _holdings(self, *, closed: bool = False) -> list[KISHolding]:
        """종목별로 모은 보유. 끊긴 오류는 받은 것(``closed`` 면 0주도)을 나른다."""
        tr_id = "VTTC8434R" if self.is_paper else "TTTC8434R"
        url = f"{self.base_url}/uapi/domestic-stock/v1/trading/inquire-balance"
        try:
            rows = await self._request_paginated(
                "GET",
                url,
                tr_id,
                self._balance_params() | {"INQR_DVSN": "02"},
                row_key="output1",
                page_limit=_BALANCE_PAGE_LIMIT_PAPER
                if self.is_paper
                else _BALANCE_PAGE_LIMIT_LIVE,
            )
        except IncompleteListError as exc:
            rows = exc.received
            exc.received = [self._position_record(h) for h in self._read_holdings(rows)]
            if closed:
                exc.whole_rows = True
                exc.received += [
                    {"symbol": ended.symbol, "quantity": 0.0, "avg_price": 0.0}
                    for ended in map(KISClosedHolding.from_row, rows)
                    if ended is not None
                ]
            raise
        return self._read_holdings(rows)

    async def get_positions(self) -> list[dict[str, Any]]:
        """보유 포지션 조회 (CTX_AREA 연속조회로 전 페이지 누적)."""
        return [self._position_record(h) for h in await self._holdings()]

    async def get_current_price(self, symbol: str) -> float:
        """현재가 조회."""
        tr_id = "FHKST01010100"
        url = f"{self.base_url}/uapi/domestic-stock/v1/quotations/inquire-price"
        params = {
            "fid_cond_mrkt_div_code": "J",
            "fid_input_iscd": self.normalize_symbol(symbol),
        }
        result = await self._request("GET", url, tr_id, params=params)
        return KISPrice.from_body(result).price

    async def get_buyable(
        self,
        symbol: str,
        price: float | None = None,
        order_type: str = "market",
    ) -> dict[str, float]:
        """매수가능 조회 (KIS ``inquire-psbl-order``).

        ``purchasable_amount``(주문가능액)의 SSOT다. 무인자 ``get_account_balance``
        (``inquire-balance``)는 종목 컨텍스트가 없어 주문가능액을 산출할 수 없으므로
        종목/단가/주문구분을 입력으로 받는 이 메서드가 별도로 조회한다. 모의
        rate-limit 안전을 위해 ``get_account_balance``와 분리한다.
        """
        tr_id = _PSBL_ORDER_TR_ID_PAPER if self.is_paper else _PSBL_ORDER_TR_ID_LIVE
        url = f"{self.base_url}/uapi/domestic-stock/v1/trading/inquire-psbl-order"

        ord_dvsn = self._map_order_type(order_type)
        unit_price = price
        if unit_price is None:
            unit_price = await self.get_current_price(symbol)

        params = {
            "CANO": self.account_no[:8],
            "ACNT_PRDT_CD": self.account_no[8:10],
            "PDNO": self.normalize_symbol(symbol),
            "ORD_UNPR": str(int(unit_price)),
            "ORD_DVSN": ord_dvsn,
            "CMA_EVLU_AMT_ICLD_YN": "N",
            "OVRS_ICLD_YN": "N",
        }
        result = await self._request("GET", url, tr_id, params=params)
        buyable = KISBuyable.from_body(result)
        return {
            "order_buyable_amount": buyable.order_buyable_amount,
            "max_buyable_amount": buyable.max_buyable_amount,
            "order_cash": buyable.order_cash,
            "order_buyable_qty": buyable.order_buyable_qty,
            "max_buyable_qty": buyable.max_buyable_qty,
        }

    async def place_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str = "market",
        price: float | None = None,
        stop_price: float | None = None,
    ) -> str:
        """주문 접수. 스톱지정가의 분명한 거부는 다시 보내지 않는다.

        보내기 전의 실패(토큰의 확인)는 ``BrokerError`` 다.
        """
        ensure_order_side(side)

        if side == "buy":
            tr_id = "VTTC0012U" if self.is_paper else "TTTC0012U"
        else:
            tr_id = "VTTC0011U" if self.is_paper else "TTTC0011U"

        url = f"{self.base_url}/uapi/domestic-stock/v1/trading/order-cash"
        order_data = self._build_order_data(
            symbol, side, quantity, order_type, price, stop_price
        )

        stop_limit = order_type == "stop_limit"
        call = _StopLimitCall(past_queries=side == "sell")
        if stop_limit:
            call.refused = _clearly_refused
        with _unsent_as_refused(call, self._timeout_auth):
            result = await self._request(
                "POST", url, tr_id, json_data=order_data, stop_limit=call
            )
        broker_order_id, orgno = _placed_output(result)
        self._cache_krx_fwdg_orgno(broker_order_id, orgno)
        logger.info(
            "주문 접수: %s %s %s %.0f주 → %s",
            side,
            order_type,
            symbol,
            quantity,
            broker_order_id,
        )
        return broker_order_id

    def _cache_krx_fwdg_orgno(self, broker_order_id: str, orgno: str | None) -> None:
        """order-cash 응답의 KRX_FWDG_ORD_ORGNO 를 제출 영업일과 함께 캐시."""
        if not orgno:
            return
        cache = self._krx_fwdg_orgno_cache
        key = order_number_key(broker_order_id)
        cache[key] = (orgno, business_date_kst())
        cache.move_to_end(key)
        while len(cache) > _KRX_FWDG_ORGNO_CACHE_MAXLEN:
            cache.popitem(last=False)

    def _build_order_data(
        self,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str,
        price: float | None,
        stop_price: float | None = None,
    ) -> dict[str, str]:
        """KIS 주문 데이터 구성. 받지 않는 유형과 쓸 수 없는 가격은 거부한다."""
        ord_dvsn = self._map_order_type(
            order_type, self.accepted_order_types(self.config)
        )
        data = {
            "CANO": self.account_no[:8],
            "ACNT_PRDT_CD": self.account_no[8:10],
            "PDNO": self.normalize_symbol(symbol),
            "ORD_DVSN": ord_dvsn,
            "ORD_QTY": str(sent_quantity(quantity)),
            "ORD_UNPR": "0",
            "EXCG_ID_DVSN_CD": DEFAULT_EXCG_ID_DVSN_CD,
        }
        if order_type == "limit" and price is not None:
            data["ORD_UNPR"] = str(int(price))
        elif order_type == "stop_limit":
            limit, stop = ensure_stop_limit_prices(price, stop_price)
            data |= {"ORD_UNPR": str(limit), "CNDT_PRIC": str(stop)}
        return data

    def _map_order_type(
        self, order_type: str, accepted: frozenset[str] = _MODIFIABLE_ORDER_TYPES
    ) -> str:
        """KIS ORD_DVSN 코드 매핑. 정정과 매수가능 조회는 스톱지정가를 받지 않는다."""
        ensure_order_type(order_type, accepted)
        return _ORD_DVSN[order_type]

    def _map_order_status(self, status_code: str) -> str:
        """KIS 주문 상태 코드 매핑."""
        mapping = {
            "10": "pending",
            "11": "confirmed",
            "20": "partial_filled",
            "30": "filled",
            "40": "cancelled",
            "50": "rejected",
        }
        return mapping.get(status_code, "unknown")

    async def cancel_order(
        self,
        order_id: str,
        *,
        stop_limit: StopLimitTerms | None = None,
        once: bool = False,
    ) -> bool:
        """주문 취소.

        body 에 원주문별 ``KRX_FWDG_ORD_ORGNO``(한국거래소전송주문조직번호)를
        조건부로 전송한다. 값은 place_order 시 order-cash 응답에서 캡처해
        둔 인메모리 캐시에서 가져오며, 순수 dict 조회로 네트워크/추가 조회를 하지
        않는다. 캐시 miss 또는 제출 영업일 불일치(odno 재사용 등) 시에는 필드를
        생략한다(기존 동작 유지).
        ``stop_limit``의 두 값을 쓸 수 있으면 그 값을 실은 body 를 먼저 보낸다.
        ``once``면 body 마다 한 번만 보내고 실패를 차단기에 적지 않는다.
        """
        tr_id = "VTTC0013U" if self.is_paper else "TTTC0013U"
        url = f"{self.base_url}/uapi/domestic-stock/v1/trading/order-rvsecncl"
        cancel_data = {
            "CANO": self.account_no[:8],
            "ACNT_PRDT_CD": self.account_no[8:10],
            "ORGN_ODNO": order_id,
            "ORD_DVSN": "01",
            "RVSE_CNCL_DVSN_CD": "02",
            "ORD_QTY": "0",
            "ORD_UNPR": "0",
            "QTY_ALL_ORD_YN": "Y",
            "EXCG_ID_DVSN_CD": DEFAULT_EXCG_ID_DVSN_CD,
        }
        cached = self._krx_fwdg_orgno_cache.get(order_number_key(order_id))
        if cached is not None and cached[1] == business_date_kst():
            cancel_data["KRX_FWDG_ORD_ORGNO"] = cached[0]
        else:
            logger.debug(
                "취소 KRX_FWDG_ORD_ORGNO 생략: %s (cache=%s)",
                order_id,
                "miss" if cached is None else "stale-date",
            )
        if once:
            await self._cancel_once(url, tr_id, cancel_data, stop_limit)
        elif stop_limit is None:
            call = _StopLimitCall(past_queries=True)
            await self._request(
                "POST", url, tr_id, json_data=cancel_data, stop_limit=call
            )
        else:
            await self._cancel_stop_limit(url, tr_id, cancel_data, stop_limit)
        logger.info("주문 취소 성공: %s", order_id)
        return True

    async def _cancel_once(
        self,
        url: str,
        tr_id: str,
        plain: dict[str, str],
        terms: StopLimitTerms | None,
    ) -> None:
        """바디마다 한 번 보낸다. 실패는 적지 않고 글이 있는 ``APIError``로 올린다."""
        with _told_as_error(self._timeout_order):
            if terms is not None:
                await self._cancel_stop_limit(url, tr_id, plain, terms, once=True)
                return
            call = _StopLimitCall(lambda _: True, past_queries=True)
            await self._request("POST", url, tr_id, json_data=plain, stop_limit=call)

    async def _cancel_stop_limit(
        self,
        url: str,
        tr_id: str,
        plain: dict[str, str],
        terms: StopLimitTerms,
        *,
        once: bool = False,
    ) -> None:
        """차단기 없이 취소한다. ``terms``의 바디가 거부되면 ``plain``을 보낸다."""
        call = _StopLimitCall(lambda _: once, past_breaker=True)
        prices = terms.truncated()
        if prices is not None:
            if not once:
                call.refused = _cancel_refused
            body = plain | {
                "ORD_DVSN": _ORD_DVSN["stop_limit"],
                "ORD_UNPR": str(prices[0]),
                "CNDT_PRIC": str(prices[1]),
            }
            try:
                await self._request("POST", url, tr_id, json_data=body, stop_limit=call)
                return
            except APIError as e:
                if not _cancel_refused(e):
                    raise
                logger.warning(
                    "스톱지정가의 값을 실은 취소가 거부돼 옛 바디로 보낸다: %s — %s",
                    plain["ORGN_ODNO"],
                    e,
                )
            if not once:
                call.refused = _second_cancel_refused
        await self._request("POST", url, tr_id, json_data=plain, stop_limit=call)

    async def modify_order(
        self,
        order_id: str,
        *,
        quantity: float | None = None,
        price: float | None = None,
        order_type: str = "limit",
    ) -> str | None:
        """주문 정정 (v1=price-only). 응답의 새 주문번호를 준다.

        ``KRX_FWDG_ORD_ORGNO``(한국거래소전송주문조직번호)는 cancel 과 동일하게
        place_order(order-cash) 응답 캡처 캐시(``_krx_fwdg_orgno_cache``)에서 가져온다.
        취소는 miss 시 필드를 생략(전송)하지만, 정정은 oracle 검증 전이라 보수적으로
        **miss/stale → :class:`ModifyOrgnoUnavailableError` raise(전송 금지)** 한다.
        답을 모르는 실패는 다시 보내지 않고 ``APIError`` 로, 나가지 않았거나 거부된 것은
        ``ModifyNotAppliedError`` 로 올린다.
        """
        import aiohttp

        tr_id = "VTTC0013U" if self.is_paper else "TTTC0013U"
        url = f"{self.base_url}/uapi/domestic-stock/v1/trading/order-rvsecncl"

        try:
            ord_dvsn = self._map_order_type(order_type)
        except BrokerError as e:
            raise ModifyNotAppliedError(str(e)) from e
        cached = self._krx_fwdg_orgno_cache.get(order_number_key(order_id))
        if cached is None or cached[1] != business_date_kst():
            logger.warning(
                "정정 KRX_FWDG_ORD_ORGNO 미상: %s (cache=%s) — 전송 차단",
                order_id,
                "miss" if cached is None else "stale-date",
            )
            raise ModifyOrgnoUnavailableError(
                f"주문 정정 KRX_FWDG_ORD_ORGNO 미상: {order_id}"
            )

        modify_data = {
            "CANO": self.account_no[:8],
            "ACNT_PRDT_CD": self.account_no[8:10],
            "KRX_FWDG_ORD_ORGNO": cached[0],
            "ORGN_ODNO": order_id,
            "ORD_DVSN": ord_dvsn,
            "RVSE_CNCL_DVSN_CD": "01",
            "ORD_QTY": str(int(quantity or 0)),
            "ORD_UNPR": str(int(price or 0)),
            "QTY_ALL_ORD_YN": "Y",
            "EXCG_ID_DVSN_CD": DEFAULT_EXCG_ID_DVSN_CD,
        }
        call = _StopLimitCall(no_resend=True)
        try:
            body = await self._request(
                "POST", url, tr_id, json_data=modify_data, stop_limit=call
            )
        except (BrokerError, OSError, ValueError, aiohttp.ClientError) as e:
            if call.in_doubt:
                raise
            raise ModifyNotAppliedError(str(e) or type(e).__name__) from e
        output = KISOrderOutput.from_body(body)
        number = output.order_id
        if number is None:
            raise APIError(
                f"{_ORDER_OUTCOME_UNKNOWN_PREFIX}정정의 응답의 주문 번호를 읽지 못했다",
                error_code=ORDER_OUTCOME_UNKNOWN,
            )
        self._cache_krx_fwdg_orgno(number, output.exchange_orgno)
        logger.info(
            "주문 정정 성공: %s → %s, 신규가격 %s",
            order_id,
            number,
            modify_data["ORD_UNPR"],
        )
        return number

    async def living_orders(self) -> list[LivingOrder] | None:
        """정정하거나 취소할 수 있는 주문. 한 번만 묻고 실패를 차단기에 적지 않는다."""
        if self.is_paper:
            return None
        with order_place():
            rows = await self._pending_rows(_StopLimitCall(lambda _: True))
        orders = [KISLivingRow.from_row(row) for row in rows]
        found = [order for order in orders if order is not None]
        if len(found) < len(orders):
            return None
        return [order for order in found if order.left > 0]

    async def _pending_rows(
        self, call: _StopLimitCall | None = None
    ) -> list[dict[str, Any]]:
        """정정취소가능주문(``inquire-psbl-rvsecncl``)의 모든 쪽의 행."""
        tr_id = "VTTC8036R" if self.is_paper else "TTTC8036R"
        url = f"{self.base_url}/uapi/domestic-stock/v1/trading/inquire-psbl-rvsecncl"
        params = {
            "CANO": self.account_no[:8],
            "ACNT_PRDT_CD": self.account_no[8:10],
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
            "INQR_DVSN_1": "1",
            "INQR_DVSN_2": "0",
        }
        return await self._request_paginated(
            "GET",
            url,
            tr_id,
            params,
            row_key="output",
            page_limit=_PENDING_PAGE_LIMIT_PAPER
            if self.is_paper
            else _PENDING_PAGE_LIMIT_LIVE,
            call=call,
        )

    async def get_order_status(self, order_id: str) -> dict[str, Any]:
        """주문 상태 조회 (CTX_AREA 연속조회로 전 페이지 확보 후 검색)."""
        rows = await self._pending_rows()
        orders = [KISOrderRow.from_row(row) for row in rows]

        for order in orders:
            if order_number_key(order.order_id or "") == order_number_key(order_id):
                return {
                    "order_id": order.order_id,
                    "symbol": order.symbol,
                    "side": "buy" if order.side_code == "02" else "sell",
                    "quantity": order.quantity,
                    "filled_quantity": order.filled_quantity,
                    "remaining_quantity": order.remaining_quantity,
                    "status": self._map_order_status(order.status_code),
                    "price": order.price or None,
                    "avg_fill_price": order.avg_price or None,
                }

        raise OrderNotFoundError(f"Order {order_id} not found")

    async def get_pending_orders(self) -> list[dict[str, Any]]:
        """미체결 주문 목록 조회 (CTX_AREA 연속조회로 전 페이지 누적)."""
        rows = await self._pending_rows()

        orders = []
        for order in [KISOrderRow.from_row(row, prices=False) for row in rows]:
            orders.append(
                {
                    "order_id": "" if order.order_id is None else order.order_id,
                    "symbol": order.symbol,
                    "side": "buy" if order.side_code == "02" else "sell",
                    "quantity": order.quantity,
                    "filled_quantity": order.filled_quantity,
                    "remaining_quantity": order.remaining_quantity,
                    "status": self._map_order_status(order.status_code),
                }
            )
        return orders

    async def get_instruments(self, exchange: str = "KRX") -> list[dict[str, Any]]:
        """공개 종목 마스터 파일로 종목 마스터 데이터 조회 (코스피 + 코스닥)."""
        return await self._collect_instruments(self._fetch_stock_list)

    @classmethod
    async def fetch_public_instruments(cls) -> list[dict[str, Any]]:
        """공개 종목 마스터 파일로 종목 목록 조회 (코스피 + 코스닥).

        인스턴스·인증(토큰 발급) 없이 자체 세션을 열고 닫는다.
        반환 형식은 ``get_instruments``와 같고, 한 시장이라도 실패·0건이면 빈 목록이다.
        """
        import functools

        import aiohttp

        async with aiohttp.ClientSession() as session:
            return await cls._collect_instruments(
                functools.partial(cls._download_master, session), all_markets=True
            )

    @classmethod
    async def _collect_instruments(
        cls,
        fetch: Callable[[str], Awaitable[list[dict[str, Any]]]],
        *,
        all_markets: bool = False,
    ) -> list[dict[str, Any]]:
        """시장별 받기 결과를 종목 dict 목록으로 변환."""
        instruments: list[dict[str, Any]] = []
        missing = False

        market_codes = [("J", "KOSPI"), ("Q", "KOSDAQ")]
        for mrkt_code, market_name in market_codes:
            try:
                items = await fetch(mrkt_code)
                for item in items:
                    inst_type = cls._classify_instrument_type(
                        item.get("std_pdno", ""),
                        item.get("prdt_name", ""),
                        item.get("rprs_mrkt_kor_name", market_name),
                    )
                    instruments.append(
                        {
                            "symbol": item.get("std_pdno", ""),
                            "name": item.get("prdt_name", ""),
                            "name_en": item.get("prdt_eng_name", ""),
                            "instrument_type": inst_type,
                            "listed": True,
                        }
                    )
                logger.info("KIS 종목 조회 완료: %s %d건", market_name, len(items))
                if all_markets and not items:
                    logger.warning("KIS %s 종목 0건", market_name)
                    missing = True
            except Exception:
                logger.warning("KIS %s 종목 조회 실패", market_name, exc_info=True)
                missing = True

        if all_markets and missing:
            return []
        return instruments

    _MASTER_FILES: dict[str, dict[str, str | int]] = {
        "J": {
            "url": "https://new.real.download.dws.co.kr/common/master/kospi_code.mst.zip",
            "filename": "kospi_code.mst",
            "tail_len": 228,
        },
        "Q": {
            "url": "https://new.real.download.dws.co.kr/common/master/kosdaq_code.mst.zip",
            "filename": "kosdaq_code.mst",
            "tail_len": 222,
        },
    }

    async def _fetch_stock_list(self, mrkt_code: str) -> list[dict[str, Any]]:
        """KIS 마스터 파일 다운로드로 종목 목록 조회."""
        return await self._download_master(self._session, mrkt_code)

    @classmethod
    async def _download_master(
        cls, session: aiohttp.ClientSession, mrkt_code: str
    ) -> list[dict[str, Any]]:
        """세션으로 시장의 마스터 파일을 내려받아 파싱."""
        import io
        import zipfile

        config = cls._MASTER_FILES.get(mrkt_code)
        if config is None:
            raise ValueError(f"지원하지 않는 시장 코드: {mrkt_code}")

        url = str(config["url"])
        filename = str(config["filename"])
        tail_len = int(config["tail_len"])

        async with session.get(url) as resp:
            resp.raise_for_status()
            zip_data = await resp.read()

        with zipfile.ZipFile(io.BytesIO(zip_data)) as zf:
            raw = zf.read(filename)

        items: list[dict[str, Any]] = []
        for line in raw.decode("cp949").splitlines():
            if not line.strip():
                continue
            part1 = line[: len(line) - tail_len]
            short_code = part1[0:9].strip()
            name = part1[21:].strip()

            if len(short_code) == 6 and short_code.isdigit():
                items.append(
                    {
                        "std_pdno": short_code,
                        "prdt_name": name,
                        "prdt_eng_name": "",
                    }
                )

        return items

    @staticmethod
    def _classify_instrument_type(symbol: str, name: str, market: str) -> str:
        """종목명/코드 기반 instrument_type 분류."""
        name_upper = name.upper()
        if "ETF" in name_upper or "KODEX" in name_upper or "TIGER" in name_upper:
            return "etf"
        if "ETN" in name_upper:
            return "etn"
        return "stock"

    def get_commission_info(self) -> CommissionInfo:
        """KIS 국내 수수료율 정보 반환."""
        return CommissionInfo(
            buy_commission_rate=self._buy_commission_rate,
            sell_commission_rate=self._sell_commission_rate,
        )

    async def get_account_positions(self) -> list[dict[str, Any]]:
        """대사용 보유 잔고 조회."""
        return [
            {"symbol": h.symbol, "quantity": h.quantity, "avg_price": h.avg_price}
            for h in await self._holdings(closed=True)
        ]

    async def get_order_history(
        self,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """주문/체결 이력 조회 (CTX_AREA 연속조회로 전 페이지 누적 후 fold).

        tr_id 는 KST 3개월 경계(inner/before) × 모의/실전 4코드로 분기한다.
        조회 시작일(``INQR_STRT_DT``)이 KST 오늘 기준 3개월 전 cutoff 이상이면
        inner(``*0081R``), 미만이면 before(``*9215R``)다(start-date 단독 기준).
        교차 구간(``from < cutoff <= to``)은 split query 없이 start-date 기준
        before 단일 쿼리로 처리하며, 그 완전성은 bounded known-limitation 이다.
        """
        now = clock.now(UTC)
        today = business_date_kst(now)
        default_start, default_end = default_order_history_range(
            date.fromisoformat(today)
        )
        start_date = from_date or default_start.strftime("%Y%m%d")
        end_date = to_date or default_end.strftime("%Y%m%d")

        cutoff = _ccld_three_month_cutoff(today)
        is_inner = start_date >= cutoff
        if is_inner:
            tr_id = _CCLD_TR_ID_INNER_PAPER if self.is_paper else _CCLD_TR_ID_INNER_LIVE
        else:
            tr_id = (
                _CCLD_TR_ID_BEFORE_PAPER if self.is_paper else _CCLD_TR_ID_BEFORE_LIVE
            )

        url = f"{self.base_url}/uapi/domestic-stock/v1/trading/inquire-daily-ccld"

        params = {
            "CANO": self.account_no[:8],
            "ACNT_PRDT_CD": self.account_no[8:10],
            "INQR_STRT_DT": start_date,
            "INQR_END_DT": end_date,
            "SLL_BUY_DVSN_CD": "00",
            "INQR_DVSN": "00",
            "PDNO": "",
            "CCLD_DVSN": "00",
            "ORD_GNO_BRNO": "",
            "ODNO": "",
            "INQR_DVSN_3": "00",
            "INQR_DVSN_1": "",
            "EXCG_ID_DVSN_CD": DEFAULT_EXCG_ID_DVSN_CD,
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        }

        try:
            rows = await self._request_paginated(
                "GET",
                url,
                tr_id,
                params,
                row_key="output1",
                page_limit=_CCLD_PAGE_LIMIT_PAPER
                if self.is_paper
                else _CCLD_PAGE_LIMIT_LIVE,
                cb_exempt_timeout=True,
            )
        except IncompleteListError as exc:
            nameless: list[KISFillRow] = []
            exc.received = self._fold_order_history(exc.received, nameless)
            if nameless:
                named = _nameless(nameless, [])
                exc.nameless = named.nameless
                await self._unfinished_lists.unfinished(named)
            raise
        nameless = []
        found = self._fold_order_history(rows, nameless)
        if nameless:
            error = _nameless(nameless, found)
            await self._unfinished_lists.unfinished(error)
            raise error
        await self._unfinished_lists.finished(NAMELESS_FILLS)
        return found

    @staticmethod
    def _fold_order_history(
        rows: list[dict[str, Any]], nameless: list[KISFillRow] | None = None
    ) -> list[dict[str, Any]]:
        """(odno, 영업일)별로 접는다. 온전하지 않은 행은 따로, 번호 없는 체결은 뺀다."""
        folded: dict[tuple[str, str, bool], KISFillRow | None] = {}
        for row in rows:
            fill = KISFillRow.from_row(row, details=False)
            if fill is None:
                continue
            if fill.is_nameless:
                if nameless is not None:
                    nameless.append(fill)
                continue
            for whole in (True, False):
                folded.setdefault((fill.order_id, fill.order_date, whole), None)
            key = (fill.order_id, fill.order_date, fill.is_whole)
            existing = folded.get(key)
            if existing is None or (fill.filled_quantity or 0.0) >= (
                existing.filled_quantity or 0.0
            ):
                folded[key] = KISFillRow.from_row(row) or fill
        return [KISDomesticAdapter._fill_record(f) for f in folded.values() if f]

    @staticmethod
    def _fill_record(fill: KISFillRow) -> dict[str, Any]:
        """접은 행 하나의 반환 dict. 체결이 있으면 체결가를 주문가로 메우지 않는다."""
        cum_qty = fill.filled_quantity or 0.0
        price = fill.fill_price
        if cum_qty <= 0:
            price = known_amount(fill.avg_price) or fill.order_price
        return {
            "order_id": fill.order_id,
            "symbol": fill.symbol,
            "side": "buy" if fill.side_code == "02" else "sell",
            "quantity": fill.quantity or 0.0,
            "filled_quantity": cum_qty,
            "price": price or 0.0,
            "status": "filled" if cum_qty > 0 else "pending",
            "timestamp": fill.order_date,
            "original_order_id": fill.original_order_id,
            "stop_price": fill.stop_price,
            "rejected_quantity": fill.rejected_quantity,
            "cancelled": fill.cancelled,
            "unread": fill.unread,
            "order_price": known_amount(fill.order_price),
        }


KISAdapter = KISDomesticAdapter
