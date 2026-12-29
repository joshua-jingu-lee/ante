"""보류한 통보와 읽지 못한 체결 내역의 이어진 폴을 세고 알린다.

규칙의 정본은 ``docs/specs/broker-adapter/17-notification-events.md`` 8부터 10이다."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from ante.broker.unfinished_lists import logged
from ante.core.notice_interval import NoticeInterval
from ante.eventbus.events import NotificationEvent

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus
    from ante.trade.order_tracker import HeldFill, OrderTrackerRecord

logger = logging.getLogger(__name__)

_REPEATED = 3
_HISTORY = ("", "")
"해석 오류를 세는 열쇠. 보류의 열쇠는 (주문, 견주는 번호)다."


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
        self._eventbus = eventbus
        self._label = label
        self._gone = gone
        self._polls: Counter[tuple[str, str]] = Counter()
        self._intervals: dict[tuple[str, str], NoticeInterval] = {}
        self._told: set[tuple[str, str]] = set()
        self._held: dict[tuple[str, str], HeldFill] = {}
        self._doubts: dict[str, str] = {}
        self._doubted: set[str] = set()

    def looked(self, held: list[HeldFill]) -> None:
        """이력을 읽은 폴의 끝에 남은 보류를 센다. 없어진 것의 셈은 지운다."""
        left = {(h.record.order_id, h.unfit.key): h for h in held}
        for key in self._polls.keys() - left.keys() - {_HISTORY}:
            self._clear(key)
        self._polls.update(left.keys())
        kept = {k: h for k, h in self._held.items() if k in self._told}
        self._held = kept | left

    def unreadable(self) -> None:
        """해석 오류로 끝난 이력의 조회를 센다."""
        self._polls[_HISTORY] += 1

    def readable(self) -> None:
        """끝까지 읽은 이력이다. 해석 오류의 셈을 지운다."""
        self._clear(_HISTORY)

    def doubted(self, record: OrderTrackerRecord, reasons: list[str]) -> None:
        """모르는 것이 있는 채 반영한 주문. 주문마다 한 번만 알린다."""
        if reasons and record.order_id not in self._doubted:
            self._doubted.add(record.order_id)
            self._doubts[record.order_id] = (
                f"{self._order(record)}\n{', '.join(reasons)}.\n"
                "증권사 앱에서 이 주문의 체결의 수량과 가격을 확인하세요."
            )

    async def tell(self) -> None:
        """알릴 때가 된 것을 알린다. 발행이 실패한 것은 다음 폴에서 다시 난다."""
        for key, polls in list(self._polls.items()):
            if polls < _REPEATED:
                continue
            interval = self._intervals.setdefault(key, NoticeInterval())
            with logged("체결의 알림", self._account_id), interval.claim(key) as due:
                if due:
                    await self._tell_problem(key, polls)
                    self._told.add(key)
        for key in sorted(self._told - self._polls.keys()):
            with logged("체결의 알림", self._account_id):
                await self._tell_end(key)
                self._told.discard(key)
        for order_id, message in list(self._doubts.items()):
            with logged("체결의 알림", self._account_id):
                title = "값이 빠진 체결을 반영함 — 직접 확인 필요"
                await self._publish("error", title, message, "trade")
                del self._doubts[order_id]

    def _clear(self, key: tuple[str, str]) -> None:
        self._polls.pop(key, None)
        self._intervals.pop(key, None)

    async def _publish(
        self, level: str, title: str, message: str, category: str
    ) -> None:
        log = logger.info if level == "info" else logger.error
        log("%s\n%s", title, message)
        if self._eventbus is not None:
            await self._eventbus.publish(
                NotificationEvent(
                    level=level, title=title, message=message, category=category
                )
            )

    def _order(self, record: OrderTrackerRecord) -> str:
        """알림에 적는 주문의 두 줄."""
        return (
            f"계좌 `{record.account_id}` · 봇 `{record.bot_id}` · "
            f"주문 `{record.order_id}` · 주문번호 `{record.broker_order_id}`\n"
            f"{'매수' if record.side == 'buy' else '매도'} "
            f"{self._label(record.symbol, record.exchange)} {record.ordered_qty:g}주"
        )

    async def _tell_problem(self, key: tuple[str, str], polls: int) -> None:
        """이어진 보류나 해석 오류를 알린다."""
        if key == _HISTORY:
            await self._publish(
                "error",
                "체결 내역을 읽지 못함 — 직접 확인 필요",
                f"계좌 `{self._account_id}` · 이어서 {polls}번\n"
                "이 계좌의 체결의 반영과 지난 날의 주문의 만료가 쉽니다. "
                "증권사 앱에서 주문과 체결을 확인하세요.",
                "broker",
            )
            return
        held = self._held[key]
        bot_id = held.record.bot_id
        await self._publish(
            "error",
            "체결을 반영하지 못하고 있음 — 직접 확인 필요",
            f"{self._order(held.record)}\n"
            f"까닭: {held.unfit.reason} (이어서 {polls}번)\n"
            "이 주문의 예약은 남아 있고 보유는 반영되지 않았습니다. 증권사 앱에서 이 "
            "주문의 체결과 보유를 확인하세요. 온전한 내역이 오면 스스로 풀립니다. 더 "
            "기다리지 않으려면 봇을 정지하고 지우세요: "
            f"`ante bot stop {bot_id}`, `ante bot remove {bot_id} --yes`",
            "trade",
        )

    async def _tell_end(self, key: tuple[str, str]) -> None:
        """알린 것의 끝을 알린다. 봇의 삭제로 끝난 보류는 알리지 않는다."""
        if key == _HISTORY:
            message = f"계좌 `{self._account_id}`"
            await self._publish("info", "체결 내역의 읽기 회복", message, "broker")
            return
        record = self._held[key].record
        if not await self._gone(record.bot_id):
            message = self._order(record)
            await self._publish("info", "보류한 체결의 회복", message, "trade")
