"""보류한 통보와 읽지 못한 체결 내역의 이어진 폴을 세고 알린다.

규칙의 정본은 ``docs/specs/broker-adapter/17-notification-events.md`` 8부터 10이다."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from enum import StrEnum
from typing import TYPE_CHECKING

from ante.broker.exceptions import BrokerError
from ante.broker.unfinished_lists import logged
from ante.core.notice_interval import NoticeInterval
from ante.eventbus.events import NotificationEvent

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus
    from ante.trade.order_tracker import HeldFill, OrderTrackerRecord

logger = logging.getLogger(__name__)

_REPEATED = 3
UNSEEN = "다시 띄운 뒤 그 날의 내역을 보지 못했다"
"보류의 까닭. 온전하지 않은 행이 아니라 아직 묻지 못한 날이다."
_HISTORY = ("", "")
"해석 오류를 세는 열쇠. 보류의 열쇠는 (주문, 견주는 번호)다."


class Excuse(StrEnum):
    """이력의 조회의 실패를 차단기에 적지 않는 까닭. 묻는 주문이 모두 가져야 한다."""

    HELD = "보류가 걸려 있다"
    UNSEEN = "다시 띄운 뒤 못 본 날이다"
    NAMELESS = "번호 없는 체결로 만료가 멈췄다"


def excuse(
    record: OrderTrackerRecord,
    date: str,
    held: Iterable[HeldFill],
    halted: Collection[str],
    today: str,
) -> Excuse | None:
    """``date`` 를 묻는 그 주문의 지금의 까닭. ``today`` 와 같은 날이면 없다.

    ``held`` 는 지금 걸려 있는 보류이고 ``halted`` 는 만료가 멈춘 주문의 ID다.
    """
    if date == today:
        return None
    for hold in held:
        if (hold.record.order_id, hold.unfit.date) == (record.order_id, date):
            return Excuse.UNSEEN if hold.unfit.reason == UNSEEN else Excuse.HELD
    stopped = record.is_open and record.order_id in halted
    return Excuse.NAMELESS if stopped else None


class UnfitFills:
    """계좌 하나의 보류와 해석 오류의 셈과 알린 기억. 메모리에만 있다."""

    def __init__(
        self,
        account_id: str,
        eventbus: EventBus | None,
        label: Callable[[str, str | None], str],
        gone: Callable[[str], Awaitable[bool]],
    ) -> None:
        """``gone`` 은 지운 봇인지 답한다. 그런 봇의 보류의 끝은 알리지 않는다."""
        self._account_id = account_id
        self._send = _nowhere if eventbus is None else eventbus.publish
        self._label = label
        self._gone = gone
        self._polls: Counter[tuple[str, str]] = Counter()
        self._intervals: dict[tuple[str, str], NoticeInterval] = {}
        self._told: set[tuple[str, str]] = set()
        self._held: dict[tuple[str, str], HeldFill] = {}
        self._doubts: dict[str, NotificationEvent] = {}
        self._doubted: set[str] = set()

    def looked(self, held: list[HeldFill], asked: str = "") -> None:
        """폴의 끝에 남은 보류를 센다. 못 본 날은 그 날을 물은 폴(``asked``)만 센다."""
        left = {(h.record.order_id, h.unfit.key): h for h in held}
        for key in self._polls.keys() - left.keys() - {_HISTORY}:
            self._clear(key)
        self._polls.update(
            key
            for key, h in left.items()
            if h.unfit.reason != UNSEEN or h.unfit.date == asked
        )
        kept = {k: h for k, h in self._held.items() if k in self._told}
        self._held = kept | left

    @contextmanager
    def reading(self, excused: bool) -> Iterator[None]:
        """해석 오류로 끝난 본 조회를 센다. ``excused`` 면 요청의 실패도 센다."""
        try:
            yield
        except (ValueError, BrokerError) as exc:
            if excused or isinstance(exc, ValueError):
                self._polls[_HISTORY] += 1
            raise

    def readable(self, *, whole: bool) -> None:
        """해석한 이력이다. 끝까지 온 것이면 해석 오류의 셈을 지운다."""
        if whole:
            self._clear(_HISTORY)

    def unasked(self) -> None:
        """이력을 묻지 않은 폴. 해석 오류가 이어지는지 모르므로 셈과 기억을 지운다."""
        self._clear(_HISTORY)
        self._told.discard(_HISTORY)

    def doubted(self, record: OrderTrackerRecord, reasons: list[str]) -> None:
        """모르는 것이 있는 채 반영한 주문. 주문마다 한 번만 알린다."""
        if reasons and record.order_id not in self._doubted:
            self._doubted.add(record.order_id)
            self._doubts[record.order_id] = NotificationEvent(
                level="error",
                title="값이 빠진 체결을 반영함 — 직접 확인 필요",
                message=(
                    f"{self._order(record)}\n{', '.join(reasons)}.\n"
                    "증권사 앱에서 이 주문의 체결의 수량과 가격을 확인하세요."
                ),
                category="trade",
            )

    async def tell(self) -> None:
        """알릴 때가 된 것을 알린다. 발행이 실패한 것은 다음 폴에서 다시 난다."""
        for key, polls in list(self._polls.items()):
            if polls < _REPEATED:
                continue
            interval = self._intervals.setdefault(key, NoticeInterval())
            with logged("체결의 알림", self._account_id), interval.claim(key) as due:
                if due:
                    await self._send(_shown(self._problem(key, polls)))
                    self._told.add(key)
        for key in sorted(self._told - self._polls.keys()):
            with logged("체결의 알림", self._account_id):
                held = self._held.get(key)
                if held is None or not await self._gone(held.record.bot_id):
                    await self._send(_shown(self._ending(held)))
                self._told.discard(key)
        for order_id, notice in list(self._doubts.items()):
            with logged("체결의 알림", self._account_id):
                await self._send(_shown(notice))
                del self._doubts[order_id]

    def _clear(self, key: tuple[str, str]) -> None:
        self._polls.pop(key, None)
        self._intervals.pop(key, None)

    def _order(self, record: OrderTrackerRecord) -> str:
        """알림에 적는 주문의 두 줄."""
        return (
            f"계좌 `{record.account_id}` · 봇 `{record.bot_id}` · "
            f"주문 `{record.order_id}` · 주문번호 `{record.broker_order_id}`\n"
            f"{'매수' if record.side == 'buy' else '매도'} "
            f"{self._label(record.symbol, record.exchange)} {record.ordered_qty:g}주"
        )

    def _problem(self, key: tuple[str, str], polls: int) -> NotificationEvent:
        """이어진 보류나 해석 오류의 알림."""
        held = self._held.get(key)
        if held is None or held.unfit.reason == UNSEEN:
            what = (
                "이 계좌의 체결의 반영과 지난 날의 주문의 만료가 쉽니다. 증권사 앱에서 "
                "주문과 체결을 확인하세요."
                if held is None
                else f"{self._order(held.record)}\n까닭: {UNSEEN} "
                f"({held.unfit.date}). 체결이 있었는지 모르므로 이 주문에 남은 예약을 "
                f"풀지 않습니다. {_todo(held)}"
            )
            return NotificationEvent(
                level="error",
                title="체결 내역을 읽지 못함 — 직접 확인 필요",
                message=f"계좌 `{self._account_id}` · 이어서 {polls}번\n{what}",
                category="broker",
            )
        return NotificationEvent(
            level="error",
            title="체결을 반영하지 못하고 있음 — 직접 확인 필요",
            message=(
                f"{self._order(held.record)}\n까닭: {held.unfit.reason} "
                f"(이어서 {polls}번)\n이 주문의 예약은 남아 있고 보유는 반영되지 "
                f"않았습니다. {_todo(held)}"
            ),
            category="trade",
        )

    def _ending(self, held: HeldFill | None) -> NotificationEvent:
        """알린 보류나 해석 오류의 끝의 알림."""
        if held is None or held.unfit.reason == UNSEEN:
            what = "" if held is None else f"\n{self._order(held.record)}"
            return NotificationEvent(
                level="info",
                title="체결 내역의 읽기 회복",
                message=f"계좌 `{self._account_id}`{what}",
                category="broker",
            )
        return NotificationEvent(
            level="info",
            title="보류한 체결의 회복",
            message=self._order(held.record),
            category="trade",
        )


def _todo(held: HeldFill) -> str:
    """보류의 알림에 적는 할 일."""
    bot_id = held.record.bot_id
    return (
        "증권사 앱에서 이 주문의 체결과 보유를 확인하세요. 온전한 내역이 오면 스스로 "
        "풀립니다. 더 기다리지 않으려면 앱에서 이 보유를 정리한 뒤 봇을 정지하고 "
        f"지우세요: `ante bot stop {bot_id}`, `ante bot remove {bot_id} --yes`"
    )


async def _nowhere(_: NotificationEvent) -> None:
    """이벤트 버스가 없으면 로그만 남긴다."""


def _shown(notice: NotificationEvent) -> NotificationEvent:
    """로그에 남긴 알림."""
    log = logger.info if notice.level == "info" else logger.error
    log("%s\n%s", notice.title, notice.message)
    return notice
