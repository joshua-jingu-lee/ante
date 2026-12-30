"""해외의 주문이 취소로 끝났는지를 체결 내역의 행에서 정하는 순수한 함수.

규칙의 정본: ``docs/specs/broker-adapter/09-kis-overseas-adapter.md``."""

from __future__ import annotations

from collections.abc import Sequence

from ante.broker.kis_response import KISOverseasOrderRow
from ante.core.fill_report import order_number_key

DONE, REFUSED = "완료", "거부"
"증권사가 적는 처리상태명."


def cancel_ended(
    order: KISOverseasOrderRow, rows: Sequence[KISOverseasOrderRow]
) -> frozenset[str]:
    """그 주문을 끝낸 취소의 번호들. 비었으면 취소로 끝나지 않았다.

    ``rows`` 는 온전한 목록의 접기 전의 모든 행이다. 취소는 주문과 날짜가 같은 것만
    본다. 주문이든 취소든 번호와 날짜가 같은 행이 여럿이면 모두 조건을 채워야 한다.
    취소 하나로 읽히지 않는 행이 이 번호를 원주문으로 가리키면 정정으로 본다. 번호는
    앞의 0을 뗀 것이다.
    """
    day, number = order.order_date, order_number_key(order.order_id)
    linked = [row for row in rows if order_number_key(row.original_order_id) == number]
    revised = [row for row in linked if not _only_cancels(row)]
    if not all(_stopped(row) for row in (order, *_same(order, day, rows))) or any(
        row.status != REFUSED for row in revised
    ):
        return frozenset()
    return frozenset(
        order_number_key(row.order_id)
        for row in linked
        if row.order_date == day
        and all(twin in linked and _cancel_done(twin) for twin in _same(row, day, rows))
    )


def _same(
    one: KISOverseasOrderRow, day: str, rows: Sequence[KISOverseasOrderRow]
) -> list[KISOverseasOrderRow]:
    """그 날짜에 번호가 같은 행."""
    number = order_number_key(one.order_id)
    found = [row for row in rows if row.order_date == day]
    return [row for row in found if order_number_key(row.order_id) == number]


def _only_cancels(row: KISOverseasOrderRow) -> bool:
    """취소의 행인지. 정정이기도 하거나 정정인지 모르면 아니다."""
    return row.cancels and row.revises is False


def _stopped(row: KISOverseasOrderRow) -> bool:
    """새 주문의 행이고, 다 체결되지 않은 채 남은 것이 없고, 거부가 아닌 완료인지."""
    return (
        row.revises is False
        and not row.cancels
        and not order_number_key(row.original_order_id)
        and row.remaining_quantity == 0
        and row.filled_quantity < row.quantity
        and row.reject_reason == ""
        and row.status == DONE
    )


def _cancel_done(row: KISOverseasOrderRow) -> bool:
    """취소의 행이고 거부 없이 완료됐는지."""
    return _only_cancels(row) and row.status == DONE and row.reject_reason == ""
