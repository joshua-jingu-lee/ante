"""끝까지 오지 않은 목록 조회의 이어진 횟수를 세고 알린다.

규칙의 정본은 ``docs/specs/broker-adapter/17-notification-events.md`` 4와 5다."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from ante.core.notice_interval import NoticeInterval
from ante.eventbus.events import NotificationEvent

if TYPE_CHECKING:
    from ante.broker.exceptions import IncompleteListError
    from ante.eventbus.bus import EventBus

logger = logging.getLogger(__name__)

_REPEATED = 3
NAMELESS_FILLS = "order-history-nameless"
"주문번호가 없는 체결의 행이 있는 체결 내역을 세는 이름."
_uncounted: ContextVar[bool] = ContextVar("uncounted_lists", default=False)

_HOLDINGS_EFFECT = (
    "받지 못한 종목의 대사가 쉬고 보유의 시세와 평가가 온전하지 않습니다. "
    "증권사 앱에서 보유를 확인하세요."
)
_HISTORY_EFFECT = (
    "지난 날의 주문이 열린 것으로 남을 수 있습니다. "
    "증권사 앱에서 주문과 체결을 확인하세요."
)
_PENDING_EFFECT = "증권사 앱에서 미체결 주문을 확인하세요."

_MISMATCH_EFFECT = (
    "그 주문의 체결은 반영되지 않고, 지난 날의 주문이 열린 것으로 남을 수 있습니다. "
    "증권사 앱에서 주문과 체결을 확인하세요."
)

_NAMELESS_EFFECT = (
    "누구의 체결인지 몰라 반영하지 않고, 그 날의 주문의 만료가 멈췄습니다. 증권사 "
    "앱에서 체결을 확인하세요. 끝내려면 그 날의 주문이 남은 봇을 정지하고 지우세요: "
    "`ante bot stop <BOT_ID>`, `ante bot remove <BOT_ID> --yes`"
)

_OTHER = "증권사 앱에서 같은 목록을 확인하세요."

_QUERIES = {
    "inquire-balance": ("잔고", _HOLDINGS_EFFECT, "positions"),
    "inquire-daily-ccld": ("체결 내역", _HISTORY_EFFECT, "order-history"),
    "inquire-psbl-rvsecncl": ("미체결", _PENDING_EFFECT, "order-history"),
    "inquire-ccnl": ("체결 내역", _HISTORY_EFFECT, "order-history"),
    "inquire-nccs": ("미체결", _PENDING_EFFECT, "order-history"),
    "order-history-mismatch": (
        "체결 내역의 맞지 않는 주문",
        _MISMATCH_EFFECT,
        "order-history",
    ),
    NAMELESS_FILLS: ("주문번호 없는 체결", _NAMELESS_EFFECT, "order-history"),
    "open-orders-mismatch": (
        "미체결의 맞지 않는 주문",
        _MISMATCH_EFFECT,
        "order-history",
    ),
}


@contextmanager
def logged(what: str, account_id: str) -> Iterator[None]:
    """알림의 실패를 로그로만 남긴다. 조회와 폴의 결과를 바꾸지 않는다."""
    try:
        yield
    except Exception:
        logger.exception("%s 실패: account=%s", what, account_id)


@contextmanager
def uncounted() -> Iterator[None]:
    """이 안의 조회는 이어진 횟수를 올리지도 지우지도 않는다."""
    token = _uncounted.set(True)
    try:
        yield
    finally:
        _uncounted.reset(token)


def _described(query: str) -> tuple[str, str, str]:
    """조회의 이름, 이어질 때의 영향, 확인할 명령."""
    return _QUERIES.get(query, (query, _OTHER, "status"))


class UnfinishedLists:
    """계좌 하나의 조회마다의 셈과 알린 기억. 메모리에만 있다."""

    def __init__(self) -> None:
        self._account_id = ""
        self._eventbus: EventBus | None = None
        self._failures: Counter[str] = Counter()
        self._intervals: dict[str, NoticeInterval] = {}
        self._told: set[str] = set()
        self._in_parts: set[str] = set()

    def bind(self, account_id: str, eventbus: EventBus) -> None:
        """알림에 적을 계좌와 알림을 낼 버스를 정한다. 없으면 로그만 남긴다."""
        self._account_id = account_id
        self._eventbus = eventbus

    def ask_in_parts(self, query: str) -> None:
        """여러 번 나누어 묻는 조회. 한 부분이 끝까지 온 것은 회복이 아니다."""
        self._in_parts.add(query)

    async def unfinished(self, error: IncompleteListError) -> None:
        """끝까지 오지 않은 조회를 세고, 세 번 이어졌으면 알린다."""
        if _uncounted.get():
            return
        self._failures[error.query] += 1
        if self._failures[error.query] >= _REPEATED:
            await self.tell(error)

    async def tell(self, error: IncompleteListError) -> None:
        """횟수를 보지 않고 알린다. 간격 안에 알린 조회면 알리지 않는다."""
        query = error.query
        interval = self._intervals.setdefault(query, NoticeInterval())
        with (
            logged("조회의 알림", self._account_id),
            interval.claim((query,)) as due,
        ):
            if due:
                notice = self._problem(error)
                logger.error("%s\n%s", notice.title, notice.message)
                if self._eventbus is not None:
                    await self._eventbus.publish(notice)
                self._told.add(query)

    async def finished(self, query: str) -> None:
        """끝까지 온 조회. 나누어 묻는 조회면 하지 않는다."""
        if query not in self._in_parts:
            await self.all_finished(query)

    async def all_finished(self, query: str) -> None:
        """모두 끝까지 온 조회의 셈을 지우고, 알린 조회였으면 회복을 알린다."""
        if _uncounted.get():
            return
        self._failures.pop(query, None)
        self._intervals.pop(query, None)
        if query not in self._told:
            return
        self._told.discard(query)
        published = False
        try:
            with logged("조회의 알림", self._account_id):
                notice = self._recovery(query)
                logger.info("%s\n%s", notice.title, notice.message)
                if self._eventbus is not None:
                    await self._eventbus.publish(notice)
                published = True
        finally:
            if not published:
                self._told.add(query)

    def _problem(self, error: IncompleteListError) -> NotificationEvent:
        name, effect, command = _described(error.query)
        return NotificationEvent(
            level="error",
            title="증권사의 목록 조회가 끝까지 오지 않음 — 직접 확인 필요",
            message=(
                f"계좌 `{self._account_id}` · {name} · "
                f"이어서 {self._failures[error.query]}번\n"
                f"{error}\n{effect}\n"
                f"확인: `ante broker {command} --account {self._account_id}`"
            ),
            category="broker",
        )

    def _recovery(self, query: str) -> NotificationEvent:
        return NotificationEvent(
            level="info",
            title="증권사의 목록 조회 회복",
            message=f"계좌 `{self._account_id}` · {_described(query)[0]}",
            category="broker",
        )
