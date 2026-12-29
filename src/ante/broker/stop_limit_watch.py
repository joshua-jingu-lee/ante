"""스톱지정가의 감시 셋의 판정과 알림의 글.

판정표와 한계의 정본은 ``docs/specs/broker-adapter/18-fill-recovery.md`` §6.4다."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum, auto
from typing import TYPE_CHECKING, Any

from ante.core.fill_report import order_number_key, sent_quantity, sent_symbol
from ante.eventbus.events import NotificationEvent

if TYPE_CHECKING:
    from ante.trade.order_tracker import OrderTrackerRecord

logger = logging.getLogger(__name__)

_KST = timezone(timedelta(hours=9))
_REPEATED_POLLS = 2
_MISSING_POLLS = 3
HELD_MAX = 100

type _Key = tuple[str, str]


def _key(number: str, date: str) -> _Key:
    """견주는 꼴의 주문번호와 영업일."""
    return order_number_key(number), date


def _order_key(order: OrderTrackerRecord) -> _Key:
    return _key(order.broker_order_id, order.submitted_date)


@dataclass(frozen=True, slots=True)
class HistoryRow:
    """감시가 읽는 이력의 행. ``None``은 그 칸을 모른다는 뜻이다."""

    order_id: str
    date: str
    symbol: str
    side: str
    quantity: float
    filled_quantity: float
    original_order_id: str
    stop_price: float | None
    rejected_quantity: float | None
    cancelled: bool | None

    @classmethod
    def from_item(cls, item: Mapping[str, Any], date: str) -> HistoryRow:
        """어댑터의 이력의 행과 그 영업일에서 만든다."""
        return cls(
            order_id=str(item.get("order_id", "")),
            date=date,
            symbol=str(item.get("symbol", "")),
            side=str(item.get("side", "")),
            quantity=float(item.get("quantity") or 0.0),
            filled_quantity=float(item.get("filled_quantity") or 0.0),
            original_order_id=str(item.get("original_order_id") or ""),
            stop_price=item.get("stop_price"),
            rejected_quantity=item.get("rejected_quantity"),
            cancelled=item.get("cancelled"),
        )

    @property
    def key(self) -> _Key:
        return _key(self.order_id, self.date)

    @property
    def rejected(self) -> bool:
        return self.rejected_quantity is not None and self.rejected_quantity > 0

    def came_from(self, order: OrderTrackerRecord) -> bool:
        """원주문번호와 영업일이 그 주문의 것인지."""
        return _key(self.original_order_id, self.date) == _order_key(order)


@dataclass(frozen=True, slots=True)
class WatchedPoll:
    """폴 하나의 재료. 주문은 ``stop_limit``뿐이다.

    ``open_orders``는 폴이 시작할 때 열려 있던 주문과, 그 뒤에 적혀 이 폴에서 체결이
    반영된 주문이다. ``complete``가 거짓이면 이력이 끝까지 오지 않았다.
    """

    at: datetime
    from_date: str
    open_orders: list[OrderTrackerRecord]
    late_orders: list[OrderTrackerRecord]
    rows: list[HistoryRow]
    complete: bool

    @property
    def targets(self) -> list[OrderTrackerRecord]:
        return [*self.open_orders, *self.late_orders]


class FindingKind(Enum):
    """알릴 일의 종류."""

    UNKNOWN_FILL = auto()
    STOP_PRICE = auto()
    MISSING = auto()
    REJECTED = auto()
    CANCELLED = auto()


_ENDINGS = frozenset({FindingKind.REJECTED, FindingKind.CANCELLED})
_CONFIRMING = frozenset({FindingKind.REJECTED, FindingKind.STOP_PRICE})


@dataclass(frozen=True, slots=True)
class Finding:
    """알릴 일 하나와 걸린 주문, 근거가 된 행."""

    kind: FindingKind
    orders: tuple[OrderTrackerRecord, ...]
    row: HistoryRow | None = None

    @property
    def order_ids(self) -> set[str]:
        return {order.order_id for order in self.orders}


@dataclass(slots=True)
class _Seen:
    """열린 주문 하나에 대한 기억."""

    missing_polls: int = 0
    cancelled_polls: int = 0
    confirmed: bool = False
    told_missing: bool = False
    told_ended: bool = False
    warned: bool = False

    def count_cancel(self, seen: bool, complete: bool) -> None:
        """취소의 행이 이어진 폴. 끝까지 오지 않은 폴은 없다고 0으로 하지 않는다."""
        if seen:
            self.cancelled_polls += 1
        elif complete:
            self.cancelled_polls = 0

    def count_missing(self, seen: bool, complete: bool) -> None:
        """자기 행이 없던 폴. 끝까지 오지 않은 폴은 없다고 세지 않는다."""
        if seen:
            self.missing_polls = 0
        elif complete:
            self.missing_polls += 1


def _stop_differs(seen: float, order: OrderTrackerRecord) -> bool:
    """행의 조건 가격이 보낸 값(정수로 자른 값)과 1원 이상 다른지."""
    return order.stop_price is None or abs(seen - int(order.stop_price)) >= 1


def _same_content(row: HistoryRow, order: OrderTrackerRecord) -> bool:
    """영업일·종목·방향·수량이 보낸 값과 같고 조건 가격이 같거나 비었는지."""
    return (
        row.date == order.submitted_date
        and sent_symbol(row.symbol) == sent_symbol(order.symbol)
        and row.side == order.side
        and sent_quantity(row.quantity) == sent_quantity(order.ordered_qty)
        and (row.stop_price is None or not _stop_differs(row.stop_price, order))
    )


def _regular_close(order: OrderTrackerRecord) -> datetime:
    """제출일의 정규장의 끝(한국 시각 15:30)."""
    day = datetime.strptime(order.submitted_date, "%Y%m%d")
    return day.replace(hour=15, minute=30, tzinfo=_KST)


class StopLimitWatch:
    """폴마다의 판정과 그 기억.

    판정한 일은 ``held``에 들고 있고, 알린 뒤에 ``remember``를 불러야 빠지고 「알린
    일」이 된다.
    """

    def __init__(self) -> None:
        self._orders: dict[str, _Seen] = {}
        self._row_polls: dict[_Key, int] = {}
        self._told_rows: set[_Key] = set()
        self._held: list[Finding] = []

    @property
    def held(self) -> tuple[Finding, ...]:
        """아직 알리지 못한 일. 오래된 것부터다."""
        return tuple(self._held)

    def suspects(self, poll: WatchedPoll) -> list[HistoryRow]:
        """대상 주문과 맞아떨어지는 남의 번호의 체결. 추적기가 아는지는 보지 않는다."""
        own = {_order_key(order) for order in poll.targets}
        held = {finding.row.key for finding in self._held if finding.row is not None}
        return [
            row
            for row in poll.rows
            if row.filled_quantity > 0
            and row.key not in own
            and row.key not in self._told_rows
            and row.key not in held
            and self._matches(poll, row)[0]
        ]

    def judge(self, poll: WatchedPoll, unknown: Collection[HistoryRow]) -> None:
        """폴 하나를 판정해 알릴 일을 ``held``에 더한다.

        ``unknown``은 추적기가 모르는 ``suspects``의 행이다. 전부터 들고 있던 것이
        ``HELD_MAX``를 넘으면 오래된 것부터 버린다. 끝까지 오지 않은 폴에서는 행이
        없다는 것으로 셈을 올리지도 지우지도 않는다.
        """
        if dropped := self._held[:-HELD_MAX]:
            self._held = self._held[-HELD_MAX:]
            logger.warning(
                "스톱지정가의 감시가 내지 못한 알림을 버림: %d건", len(dropped)
            )
        self._told_rows = {k for k in self._told_rows if k[1] >= poll.from_date}
        self._orders = {
            order.order_id: self._orders.get(order.order_id) or _Seen()
            for order in poll.open_orders
        }
        findings = list(self._unknown_fills(poll, unknown))
        for order in poll.open_orders:
            findings.extend(self._own_order(poll, order, self._orders[order.order_id]))
        self._held.extend(findings)

    def remember(self, finding: Finding) -> None:
        """알린 일을 적는다. 다음 폴부터 같은 일을 알리지 않는다."""
        self._held = [held for held in self._held if held is not finding]
        if finding.kind is FindingKind.UNKNOWN_FILL:
            if finding.row is not None:
                self._told_rows.add(finding.row.key)
            return
        for order in finding.orders:
            seen = self._orders.get(order.order_id)
            if seen is None:
                continue
            if finding.kind is FindingKind.MISSING:
                seen.told_missing = True
            if finding.kind in _ENDINGS:
                seen.told_ended = True
            if finding.kind in _CONFIRMING:
                seen.confirmed = True

    @staticmethod
    def _matches(
        poll: WatchedPoll, row: HistoryRow
    ) -> tuple[tuple[OrderTrackerRecord, ...], bool]:
        """행과 맞는 대상 주문과, 원주문번호로 맞았는지."""
        linked = tuple(order for order in poll.targets if row.came_from(order))
        if linked:
            return linked, True
        return tuple(o for o in poll.targets if _same_content(row, o)), False

    def _unknown_fills(
        self, poll: WatchedPoll, unknown: Collection[HistoryRow]
    ) -> Iterator[Finding]:
        """모르는 번호의 체결(가)."""
        before = self._row_polls
        self._row_polls = {} if poll.complete else dict(before)
        for row in unknown:
            orders, linked = self._matches(poll, row)
            polls = before.get(row.key, 0) + 1
            self._row_polls[row.key] = polls
            if linked or polls >= _REPEATED_POLLS:
                yield Finding(FindingKind.UNKNOWN_FILL, orders, row)

    def _own_order(
        self, poll: WatchedPoll, order: OrderTrackerRecord, seen: _Seen
    ) -> Iterator[Finding]:
        """자기 행의 조건 가격과 있음(나), 거부와 취소(다)."""
        row = next((r for r in poll.rows if r.key == _order_key(order)), None)
        self._warn_unknown(order, row, seen)
        held = {f.kind for f in self._held if order.order_id in f.order_ids}
        ended = seen.told_ended or not held.isdisjoint(_ENDINGS)
        if row is not None and row.rejected and not ended:
            yield Finding(FindingKind.REJECTED, (order,), row)
            return

        cancel = next((r for r in poll.rows if _cancels(r, order)), None)
        seen.count_cancel(cancel is not None, poll.complete)
        if (
            seen.cancelled_polls >= _REPEATED_POLLS
            and not ended
            and poll.at < _regular_close(order)
        ):
            yield Finding(FindingKind.CANCELLED, (order,), cancel)

        if seen.confirmed or not held.isdisjoint(_CONFIRMING):
            return
        seen.count_missing(row is not None, poll.complete)
        if row is None:
            if not poll.complete:
                return
            told = seen.told_missing or FindingKind.MISSING in held
            if seen.missing_polls >= _MISSING_POLLS and not told:
                yield Finding(FindingKind.MISSING, (order,))
        elif row.stop_price is None or _stop_differs(row.stop_price, order):
            yield Finding(FindingKind.STOP_PRICE, (order,), row)
        else:
            seen.confirmed = True

    @staticmethod
    def _warn_unknown(
        order: OrderTrackerRecord, row: HistoryRow | None, seen: _Seen
    ) -> None:
        """자기 행의 거부 수량이나 취소를 모르면 주문마다 한 번 경고 로그를 남긴다."""
        if row is None or seen.warned:
            return
        if row.rejected_quantity is None or row.cancelled is None:
            seen.warned = True
            logger.warning(
                "스톱지정가의 거부나 취소를 이력에서 읽지 못함: account=%s order=%s "
                "odno=%s rejected_quantity=%s cancelled=%s",
                order.account_id,
                order.order_id,
                order.broker_order_id,
                row.rejected_quantity,
                row.cancelled,
            )


def _cancels(row: HistoryRow, order: OrderTrackerRecord) -> bool:
    """자기 행이 취소로 보이거나, 거부되지 않은 취소의 행이 그 주문을 가리키는지."""
    if row.cancelled is not True:
        return False
    return row.key == _order_key(order) or (row.came_from(order) and not row.rejected)


def _span(value: object) -> str:
    """백틱을 지우고 Markdown 코드 스팬으로 감싼다."""
    return f"`{str(value).replace('`', '')[:200]}`"


def _won(value: float | None) -> str:
    return "없음" if value is None else f"{value:,.10g}원"


def _side(side: str) -> str:
    return "매수" if side == "buy" else "매도"


def notification(
    finding: Finding, label: Callable[[str, str | None], str]
) -> NotificationEvent:
    """알릴 일의 알림. ``label``은 종목 코드와 거래소의 표기를 준다."""
    row = finding.row
    orders = "\n".join(
        f"계좌 {_span(o.account_id)} · 봇 {_span(o.bot_id)} · "
        f"주문번호 {_span(o.broker_order_id)}\n"
        f"{_side(o.side)} {label(o.symbol, o.exchange)} {o.ordered_qty:,.10g}주 · "
        f"낸 조건 가격 {_won(o.stop_price)}"
        for o in finding.orders
    )
    if finding.kind is FindingKind.MISSING:
        return NotificationEvent(
            level="error",
            title="스톱지정가가 증권사의 주문 내역에 없음 — 직접 확인 필요",
            message=(
                f"{orders}\n"
                f"이어서 {_MISSING_POLLS}번 조회한 주문 내역에 이 주문이 없습니다. "
                "증권사 앱의 주문 내역과 미체결에서 이 주문이 있는지 확인하세요."
            ),
            category="trade",
        )
    if row is None:
        raise ValueError(f"근거가 된 행이 없다: {finding.kind.name}")
    if finding.kind is FindingKind.UNKNOWN_FILL:
        return NotificationEvent(
            level="error",
            title="스톱지정가와 맞아떨어지는 모르는 체결 — 직접 확인 필요",
            message=(
                f"{orders}\n"
                f"모르는 주문번호 {_span(row.order_id)}: {_side(row.side)} "
                f"{label(row.symbol, finding.orders[0].exchange)} "
                f"{row.quantity:,.10g}주 가운데 "
                f"{row.filled_quantity:,.10g}주 체결, "
                f"원주문번호 {_span(row.original_order_id or '없음')}, "
                f"조건 가격 {_won(row.stop_price)}\n"
                "이 체결은 위의 주문의 체결로 기록되지 않았습니다. 증권사 앱에서 "
                "위의 주문이 체결된 것인지 확인하세요. 직접 낸 주문이면 "
                "무시해도 됩니다."
            ),
            category="trade",
        )
    if finding.kind is FindingKind.STOP_PRICE:
        return NotificationEvent(
            level="error",
            title="스톱지정가의 조건 가격이 다름 — 직접 확인 필요",
            message=(
                f"{orders}\n"
                f"증권사의 주문 내역의 조건 가격: {_won(row.stop_price)}\n"
                "증권사 앱에서 이 주문이 낸 조건 가격대로 걸려 있는지 확인하세요. "
                "이미 발동한 주문이면 빌 수 있습니다."
            ),
            category="trade",
        )
    seen = (
        f"거부 수량 {row.rejected_quantity:,.10g}주"
        if finding.kind is FindingKind.REJECTED
        else "취소됨"
    )
    return NotificationEvent(
        level="error",
        title="스톱지정가가 증권사에서 거부되거나 취소됨 — 직접 확인 필요",
        message=(
            f"{orders}\n"
            f"증권사의 주문 내역(주문번호 {_span(row.order_id)}): {seen}\n"
            "이 주문은 더 걸려 있지 않을 수 있습니다. 증권사 앱에서 주문과 보유를 "
            "확인하고, 필요하면 주문을 다시 내세요."
        ),
        category="trade",
    )
