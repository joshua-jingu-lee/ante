"""보류한 통보와 읽지 못한 체결 내역의 이어진 폴을 세고 알린다.

규칙의 정본은 ``docs/specs/broker-adapter/17-notification-events.md`` 8부터 10이다."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable
from enum import IntEnum, StrEnum
from typing import TYPE_CHECKING, NamedTuple, cast

from ante.broker.unfinished_lists import logged
from ante.core.fill_report import sent_symbol
from ante.core.notice_interval import NoticeInterval
from ante.eventbus.events import NotificationEvent, OrderRequestEvent

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus
    from ante.trade.order_submissions import Submission
    from ante.trade.order_tracker import Doubt, HeldFill, OrderTrackerRecord, Rested

logger = logging.getLogger(__name__)

_REPEATED = 3
UNSEEN = "그 날의 내역을 끝까지 보지 못했다"
"보류의 까닭. 온전하지 않은 행이 아니라 아직 묻지 못한 날이다."
NOT_SHOWN = (
    "온전한 체결 내역에 값이 같은 행이 없다",
    "그 날의 내역에 값이 같은 행이 없다",
)
"보류의 까닭. 행이 보이지 않는 오늘의 주문과 지난 날의 주문이다."
_HISTORY = ("", "")
"폴의 실패를 세는 열쇠. 보류의 열쇠는 (주문, 견주는 번호)다."


class Excuse(StrEnum):
    """이력의 조회의 실패를 차단기에 적지 않는 까닭. 묻는 주문이 모두 가져야 한다."""

    HELD = "보류가 걸려 있다"
    UNSEEN = "아직 못 본 날이다"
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


class FillScope(IntEnum):
    """보류된 체결이 룰의 값에서 빠지는 매수의 범위. 큰 것이 작은 것을 품는다."""

    NONE, SYMBOL, BOT, ACCOUNT = range(4)


class MissingFill(NamedTuple):
    """매수를 막는 상태의 상세와 그 주문. ``held`` 면 봇을 지워 끝낼 수 있다."""

    detail: str
    record: OrderTrackerRecord | Submission | Rested | None
    held: bool


_DETAILS = {
    "HELD": "held_fill",
    "UNSEEN": "unseen_day",
    "NAMELESS": "unowned_fill",
    "UNANSWERED": "unanswered_order",
    "UNREAD": "history_overdue",
    "RESTED": "reconcile_pending",
}
"``FillDoubt`` 마다 거부의 사유에 적는 상세. 겹치면 앞의 것을 적는다."


_NEVER = "내역으로 끝내지 않는 증권사면 스스로 풀리지 않습니다. "


def missing_fill(
    doubts: Iterable[Doubt], scope: FillScope, bot_id: str, symbol: str
) -> MissingFill | None:
    """룰의 값에서 빠진 체결이 있어 그 매수를 막는 상태. 여럿이면 앞선 것이다.

    ``excuse`` 와 다르다. 그것은 조회의 실패를 차단기에 적을지라 오늘의 보류를 빼고,
    이것은 장부에 빠진 체결이 있는지라 오늘의 보류도 든다.
    """
    found = []
    for kind, record, unfit, _ in doubts:
        unseen = unfit is not None and unfit.reason == UNSEEN
        detail = _DETAILS["UNSEEN" if unseen else kind.name]
        if scope >= _least_scope(record, bot_id, symbol):
            found.append(MissingFill(detail, record, held=unfit is not None))
    order = list(_DETAILS.values())
    return min(found, key=lambda m: order.index(m.detail), default=None)


def _least_scope(
    record: OrderTrackerRecord | Submission | Rested | None, bot_id: str, symbol: str
) -> FillScope:
    """그 주문의 체결이 빠지면 이 매수에 닿는 가장 좁은 범위. 주인을 모르면 모두다."""
    if record is not None and record.bot_id != bot_id:
        return FillScope.ACCOUNT
    apart = record is not None and sent_symbol(record.symbol) != sent_symbol(symbol)
    return FillScope.BOT if apart else FillScope.SYMBOL


def missing_notice(
    event: OrderRequestEvent, missing: MissingFill, *, undated: bool = False
) -> NotificationEvent:
    """빠진 체결이 있어 매수를 거부한 알림. 까닭과 끝나는 길을 적는다.

    ``undated`` 면 모르는 주문을 이력으로 끝내지 않는 계좌다."""
    record = missing.record
    why = "그 날의 체결 내역을 끝까지 읽지 못했습니다. 읽으면 풀립니다."
    if missing.detail == _DETAILS["UNREAD"]:
        why = "체결 내역을 기한 안에 끝까지 읽지 못했습니다. 다시 읽으면 풀립니다."
    if missing.detail == _DETAILS["NAMELESS"]:
        why = (
            "마지막으로 읽은 체결 내역에 주문번호가 없는 체결이 있습니다. 그런 체결이 "
            "없는 내역을 읽거나 그 날을 더 묻지 않으면 풀립니다. 앱에서 확인하세요. "
            "지난 날의 것이면 그 날의 주문의 봇을 정지하고 지우세요(`ante bot stop "
            "<bot_id>`, `ante bot remove <bot_id> --yes`). 그 뒤에도 그 날을 묻는 "
            "동안은 막힙니다."
        )
    if record is not None and missing.detail == _DETAILS["UNANSWERED"]:
        why = (
            "증권사가 접수했는지 모르는 주문입니다. 주문을 낸 날이 지나 그 날의 체결 "
            f"내역으로 끝나면 풀립니다. {_NEVER if undated else ''}"
            "더 기다리지 않으려면 앱에서 이 주문과 보유를 "
            f"정리한 뒤 봇을 정지하고 지우세요: {_removal(record.bot_id)}"
        )
    if record is not None and missing.detail == _DETAILS["RESTED"]:
        why = (
            f"봇 `{record.bot_id}` · 종목 `{record.symbol}`\n대사가 이 종목의 보유를 "
            "아직 맞추지 못했습니다. 다음 대사가 다시 판정하면 풀립니다. 바로 하려면 "
            f"`ante broker reconcile --account {event.account_id} --fix`."
        )
    elif record is not None:
        order = cast("OrderTrackerRecord | Submission", record)
        end = _todo(order.bot_id) if missing.held else why
        why = f"봇 `{order.bot_id}` · 주문 `{order.order_id}`\n{end}"
    return NotificationEvent(
        level="warning",
        title="체결을 다 반영하지 못해 매수를 내지 않음",
        message=f"계좌 `{event.account_id}` · 봇 `{event.bot_id}` · "
        f"매수 `{event.symbol}`\n{why}",
        category="trade",
    )


class UnfitFills:
    """계좌 하나의 보류와 실패한 폴의 셈과 알린 기억. 메모리에만 있다."""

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

    def failed(self) -> None:
        """폴이 실패했다. 까닭을 가리지 않고 센다."""
        self._polls[_HISTORY] += 1

    def readable(self) -> None:
        """읽은 폴의 끝이거나 번호 없는 체결만 빼고 반영했다. 실패의 셈을 지운다."""
        self._clear(_HISTORY)

    def unasked(self) -> None:
        """이력을 묻지 않은 폴. 실패가 이어지는지 모르므로 셈과 기억을 지운다."""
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
            held = self._held.get(key)
            past = held is not None and held.unfit.reason == NOT_SHOWN[True]
            if polls < _REPEATED and not past:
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
        """이어진 보류나 폴의 실패의 알림."""
        held = self._held.get(key)
        if held is None or held.unfit.reason == UNSEEN:
            what = (
                "이 계좌의 체결의 폴이 끝까지 돌지 못합니다. 체결이 반영되지 않았을 수 "
                "있고 지난 날의 주문의 만료가 쉽니다. 증권사 앱에서 주문과 체결을 "
                "확인하세요."
                if held is None
                else f"{self._order(held.record)}\n까닭: {UNSEEN} "
                f"({held.unfit.date}). 체결이 있었는지 모르므로 이 주문에 남은 예약을 "
                f"풀지 않습니다. {_todo(held.record.bot_id)}"
            )
            return NotificationEvent(
                level="error",
                title="체결 내역을 읽지 못함 — 직접 확인 필요",
                message=f"계좌 `{self._account_id}` · 이어서 {polls}번\n{what}",
                category="broker",
            )
        done = "보유는 반영되지 않았습니다"
        if held.unfit.reason in NOT_SHOWN:
            done = "이미 반영한 체결 말고는 보유에 반영되지 않았습니다"
        return NotificationEvent(
            level="error",
            title="체결을 반영하지 못하고 있음 — 직접 확인 필요",
            message=(
                f"{self._order(held.record)}\n까닭: {held.unfit.reason} "
                f"(이어서 {polls}번)\n이 주문의 예약은 남아 있고 {done}. "
                f"{_todo(held.record.bot_id)}"
            ),
            category="trade",
        )

    def _ending(self, held: HeldFill | None) -> NotificationEvent:
        """알린 보류나 폴의 실패의 끝의 알림."""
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


def _todo(bot_id: str) -> str:
    """보류의 알림에 적는 할 일."""
    return (
        "증권사 앱에서 이 주문의 체결과 보유를 확인하세요. 온전한 내역이 오면 스스로 "
        "풀립니다. 더 기다리지 않으려면 앱에서 이 보유를 정리한 뒤 봇을 정지하고 "
        f"지우세요: {_removal(bot_id)}"
    )


def _removal(bot_id: str) -> str:
    """봇을 정지하고 지우는 명령."""
    return f"`ante bot stop {bot_id}`, `ante bot remove {bot_id} --yes`"


async def _nowhere(_: NotificationEvent) -> None:
    """이벤트 버스가 없으면 로그만 남긴다."""


def _shown(notice: NotificationEvent) -> NotificationEvent:
    """로그에 남긴 알림."""
    log = logger.info if notice.level == "info" else logger.error
    log("%s\n%s", notice.title, notice.message)
    return notice
