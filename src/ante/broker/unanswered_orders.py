"""접수 여부를 모르는 주문을 알리고, 그 날의 체결 내역으로 끝낸다.

규칙의 정본: ``docs/specs/broker-adapter/18-fill-recovery.md`` 4.7절."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC
from typing import TYPE_CHECKING

from ante.broker.submission_match import NoticeKind
from ante.broker.unfinished_lists import logged
from ante.broker.unfit_fills import _nowhere, _shown, _todo
from ante.core import clock
from ante.eventbus.events import NotificationEvent

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus
    from ante.trade.order_submissions import Submission
    from ante.trade.order_tracker import OrderTracker


class UnansweredOrders:
    """계좌 하나의 접수 여부를 모르는 주문의 알림과 끝."""

    def __init__(
        self,
        account_id: str,
        tracker: OrderTracker,
        eventbus: EventBus | None,
        label: Callable[[str, str | None], str],
    ) -> None:
        self._account_id = account_id
        self._tracker = tracker
        self._send = _nowhere if eventbus is None else eventbus.publish
        self._label = label

    async def look(self) -> None:
        """모르는 주문을 알리고, 예산을 환수한 봇의 것은 목록 없이 끝낸다."""
        store = self._tracker.submissions
        for order in store.unknown(self._account_id):
            with logged("접수 여부를 모르는 주문의 확인", self._account_id):
                if not await self._tracker.is_refunded(order.bot_id):
                    notice = self._notice(NoticeKind.LEFT, order)
                    await self._told((order.order_id,), notice)
                    continue
                why = "봇이 지워져 예산이 환수됐습니다."
                notice = self._notice(NoticeKind.NOT_FOUND, order, why)
                if await self._told((notice.title, order.order_id), notice):
                    await store.end([order.order_id], clock.now(UTC).isoformat())

    async def _told(self, key: tuple[str, ...], notice: NotificationEvent) -> bool:
        """알린다. 6시간 안에 알린 것이면 다시 내지 않는다. 내지 못했으면 거짓이다."""
        with logged("모르는 주문의 알림", self._account_id):
            with self._tracker.submissions.notices.claim(key) as due:
                if due:
                    await self._send(_shown(notice))
            return True
        return False

    def _notice(
        self, kind: NoticeKind, order: Submission, why: str = ""
    ) -> NotificationEvent:
        """주문과 할 일을 적은 알림. ``why`` 는 끝낸 까닭이다."""
        title, end = "주문 접수 여부 미상", _todo(order.bot_id)
        if kind is NoticeKind.NOT_FOUND:
            title = "접수 여부를 모르던 주문을 내역에서 찾지 못해 끝냄"
            end = f"{why} 증권사 앱에서 확인하세요."
        number = order.broker_order_id or "모름"
        side = "매수" if order.side == "buy" else "매도"
        label = self._label(order.symbol, order.exchange)
        return NotificationEvent(
            level="error",
            title=title,
            message=(
                f"계좌 `{order.account_id}` · 봇 `{order.bot_id}` · "
                f"주문 `{order.order_id}` · 주문번호 {number}\n"
                f"{side} {label} {order.quantity:g}주 · {order.submitted_date}\n{end}"
            ),
            category="trade",
        )
