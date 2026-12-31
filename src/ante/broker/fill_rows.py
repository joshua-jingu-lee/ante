"""체결 내역의 행을 반영할 통보와 보류할 통보로 읽는 순수한 분류.

답의 표의 정본: ``docs/specs/broker-adapter/18-fill-recovery.md`` 5.4절."""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING, Any

from ante.broker.base import ORDER_SIDES
from ante.broker.models import traced_numbers
from ante.core.amounts import slack
from ante.core.fill_report import (
    FillReport,
    PriceBasis,
    UnfitFill,
    known_amount,
    order_number_key,
    sent_quantity,
    sent_symbol,
)
from ante.core.time import business_date

if TYPE_CHECKING:
    from ante.trade.order_tracker import NumberedOrder, OrderTrackerRecord

_LIMITED = frozenset({"limit", "stop_limit"})
"주문가가 체결가의 한계인 유형."


def _normalize_history_date(raw: object, zone: tzinfo) -> str:
    """이력의 ``timestamp`` 를 ``YYYYMMDD`` 로. 읽지 못하면 빈 글이다."""
    text = str(raw or "")
    try:
        if len(text) == 8 and text.isdecimal():
            return datetime.strptime(text, "%Y%m%d").strftime("%Y%m%d")
        moment = datetime.fromisoformat(text)
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return business_date(moment, zone)


@dataclass(frozen=True, slots=True)
class SeenRow:
    """이력의 행 하나. ``date`` 가 비면 날짜를, ``filled`` 가 없으면 체결을 모른다."""

    item: Mapping[str, Any]
    number: str
    date: str
    filled: float | None
    chain: Sequence[str] = ()
    dated: bool = True

    @property
    def key(self) -> str:
        """견주는 꼴의 번호."""
        return order_number_key(self.number)

    def _text(self, name: str) -> str | None:
        value = str(self.item.get(name) or "")
        return None if not value or name in self.item.get("unread", ()) else value

    @property
    def symbol(self) -> str | None:
        return self._text("symbol")

    @property
    def side(self) -> str | None:
        side = self._text("side")
        return side if side in ORDER_SIDES else None

    def amount(self, name: str) -> float | None:
        """그 칸의 유한한 양수. 아니면 모름이다."""
        if name in self.item.get("unread", ()):
            return None
        return known_amount(self.item.get(name))


def _filled(item: Mapping[str, Any]) -> float | None:
    """누적 체결 수량. 음수와 유한하지 않은 것과 없는 것은 모름이다."""
    value = item.get("filled_quantity")
    if value is None or "filled_quantity" in item.get("unread", ()):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def read_rows(
    history: list[dict[str, Any]], start: str, end: str, zone: tzinfo
) -> list[SeenRow]:
    """물은 기간의 행들. 기간이 하루면 읽지 못한 날짜는 물은 날이다."""
    rows = []
    originals: dict[str, dict[str, str]] = {}
    for item in history:
        number = str(item.get("order_id") or "")
        day = _normalize_history_date(item.get("timestamp"), zone)
        date = day or (end if start == end else "")
        row = SeenRow(item, number, date, _filled(item), dated=bool(day))
        original = str(item.get("original_order_id") or "")
        numbers = originals.setdefault(date, {})
        if order_number_key(original):
            numbers.setdefault(row.key, original)
        rows.append(row)
    return [
        replace(row, chain=traced_numbers(row.number, originals[row.date]))
        for row in rows
        if row.key
    ]


def same_order(row: SeenRow, order: OrderTrackerRecord) -> bool:
    """종목과 방향과 주문 수량이 그 주문이 낸 것과 같은지. 모르는 칸은 다른 것이다."""
    return (sent_symbol(row.symbol or ""), row.side, row.amount("quantity")) == (
        sent_symbol(order.symbol),
        order.side,
        float(sent_quantity(order.ordered_qty)),
    )


def _unpaid(filled: float, price: float, owner: NumberedOrder) -> bool:
    """누적 수량은 앞에 적은 것보다 늘었는데 누적 금액은 늘지 않았는지."""
    amount = filled * price
    grown = filled > owner.counted > 0
    return grown and amount - owner.amount <= slack(amount, owner.amount)


def read_fill(row: SeenRow, owner: NumberedOrder) -> FillReport | UnfitFill:
    """번호와 날짜가 그 주문의 것인 행에서 반영할 통보나 보류할 까닭을 정한다."""
    order = owner.record
    if row.filled is None:
        return UnfitFill(row.number, row.date, "체결 수량을 모른다", filled=False)
    price, basis = row.amount("price"), PriceBasis.FILLED
    if price is not None and _unpaid(row.filled, price, owner):
        price = None
    if price is None and order.order_type in _LIMITED:
        price, basis = row.amount("order_price"), PriceBasis.ORDERED
    if price is None:
        return UnfitFill(row.number, row.date, "체결가를 모른다", filled=True)
    report = FillReport(
        number=row.number,
        date=row.date,
        cumulative=row.filled,
        price=price,
        basis=basis,
        symbol=row.symbol,
        side=row.side,
        quantity=row.amount("quantity"),
        chain=row.chain,
        assumed=() if row.dated else ("날짜를 몰라 물은 날로 보았다",),
    )
    reason = report.misfit(
        order.symbol, order.side, order.ordered_qty, revised=owner.revised
    )
    if reason is not None:
        return UnfitFill(row.number, row.date, reason, filled=True)
    return report


def astray(
    row: SeenRow, owners: list[NumberedOrder], rows: Collection[tuple[str, str]]
) -> NumberedOrder | None:
    """다른 날의 행이지만 그 주문의 체결일 수 있어 보류할 열린 주문. 없으면 무시한다.

    ``rows`` 는 같은 조회가 준 행의 (견주는 번호, 날짜)다.
    """
    for owner in owners:
        order = owner.record
        if (
            same_order(row, order)
            and row.date > owner.date
            and order.is_open
            and (row.key, owner.date) not in rows
        ):
            return owner
    return None
