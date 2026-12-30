"""접수 여부를 모르는 주문과 증권사의 이력의 행의 짝을 정하는 순수한 함수.

규칙의 정본: ``docs/specs/broker-adapter/18-fill-recovery.md`` 4.6절."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from enum import Enum, auto
from math import inf
from typing import TYPE_CHECKING

from ante.core.fill_report import order_number_key, sent_quantity, sent_symbol

if TYPE_CHECKING:
    from ante.broker.fill_rows import SeenRow


@dataclass(frozen=True, slots=True)
class Terms:
    """주문의 조건. 행에서 ``None`` 은 읽지 못한 칸이고, 조건 가격만 없다는 뜻이다.

    보낸 주문에서 ``price`` 가 ``None`` 이면 견주지 않는다(시장가)."""

    date: str | None
    symbol: str | None
    side: str | None
    quantity: float | None
    price: float | None = None
    stop_price: float | None = None


def stop_differs(seen: float, sent: float | None) -> bool:
    """행의 조건 가격이 보낸 값(정수로 자른 값)과 1원 이상 다른지."""
    return sent is None or abs(seen - int(sent)) >= 1


def same_terms(seen: Terms, sent: Terms) -> bool | None:
    """행이 보낸 값과 같은지. 다른 칸은 없고 읽지 못한 칸이 있으면 모름이다."""
    symbol, quantity, stop = seen.symbol, seen.quantity, seen.stop_price
    price, limit = (0.0, 0.0) if sent.price is None else (seen.price, sent.price)
    same = (
        seen.date in (None, sent.date)
        and seen.side in (None, sent.side)
        and (symbol is None or sent_symbol(symbol) == sent_symbol(sent.symbol or ""))
        and (
            quantity is None
            or sent_quantity(quantity) == sent_quantity(sent.quantity or 0)
        )
        and price in (None, limit, int(limit or 0))
        and (stop is None or not stop_differs(stop, sent.stop_price))
    )
    unread = None in (seen.date, symbol, seen.side, quantity, price)
    return None if same and unread else same


@dataclass(frozen=True, slots=True)
class Unanswered:
    """접수 여부를 모르는 주문. ``terms`` 는 증권사로 보낸 값이다."""

    order_id: str
    bot_id: str
    order_type: str
    terms: Terms


class NoticeKind(Enum):
    """알릴 일의 종류. 차례로 찾지 못해 끝냄, 가를 수 없음, 행이나 봇이 여럿이다.

    뒤의 둘은 짝의 함수가 내지 않는다: 아직 모름, 체결이 있는 짝이 보임."""

    NOT_FOUND = auto()
    UNCLEAR = auto()
    SEVERAL = auto()
    LEFT = auto()
    APPEARED = auto()


@dataclass(slots=True)
class Matches:
    """붙일 짝, 끝낼 주문, 알릴 일(종류, 주문, 근거가 되거나 남은 행)."""

    attached: list[tuple[Unanswered, SeenRow]]
    ended: list[Unanswered]
    notices: list[tuple[NoticeKind, list[Unanswered], list[SeenRow]]]


def row_terms(row: SeenRow) -> Terms:
    """행의 조건."""
    quantity, price = row.amount("quantity"), row.amount("order_price")
    stop = row.item.get("stop_price")
    return Terms(row.date or None, row.symbol, row.side, quantity, price, stop)


def _unknown(
    rows: Sequence[SeenRow], known: Collection[tuple[str, str]]
) -> list[tuple[SeenRow, bool | None]]:
    """추적이 모르는 번호의 행과 그 답이 하나인지. 원주문번호의 것은 ``None`` 이다."""
    numbers: dict[tuple[str, str], list[SeenRow]] = {}
    for row in rows:
        numbers.setdefault((row.key, row.date), []).append(row)
    found: list[tuple[SeenRow, bool | None]] = []
    for number in sorted(numbers.keys() - set(known)):
        same = numbers[number]
        keys = [order_number_key(r.item.get("original_order_id") or "") for r in same]
        paid = [r for r in same if r.amount("price") and r.filled]
        full = [r for r in paid if (r.filled or 0) >= (r.amount("quantity") or inf)]
        same = full if len(full) == 1 and not any(keys) else same
        only = None if all(keys) else len(same) == 1
        found += [(row, only) for row in same]
    return found


def _alike(others: Collection[Terms], terms: Terms) -> bool:
    """날짜, 종목, 방향, 수량이 같은 다른 주문이 있는지."""
    bare = replace(terms, price=None)
    return any(same_terms(replace(o, stop_price=None), bare) for o in others)


def _claim(row: SeenRow, only: bool, order: Terms, touched: bool) -> bool | None:
    """행이 그 주문의 후보인지. 가를 수 없으면 ``None`` 이다."""
    same = same_terms(row_terms(row), order)
    rejected, cancelled = row.item.get("rejected_quantity"), row.item.get("cancelled")
    refused = (rejected or 0) >= (row.amount("quantity") or inf)
    if same is False or (row.filled == 0 and (cancelled or refused)):
        return False
    marked = row.filled == 0 and None not in (rejected, cancelled) and not touched
    clear = not refused if row.filled else marked
    return True if same and only and clear else None


def match_submissions(
    orders: Sequence[Unanswered],
    rows: Sequence[SeenRow],
    *,
    whole: bool,
    nameless: Collection[str | None],
    known: Collection[tuple[str, str]],
    sending: Collection[Terms],
    changed: Collection[Terms],
    day: str,
    today: str,
) -> Matches:
    """``day`` 에 보낸 차례의 주문들과 그 날을 물은 이력의 행의 짝을 정한다.

    ``nameless`` 는 번호 없는 체결의 종목, ``known`` 은 추적이 아는 (견주는 번호, 날짜),
    ``sending`` 과 ``changed`` 는 보내는 중인 주문과 취소하거나 정정한 주문이다."""
    found, seen = Matches([], [], []), _unknown(rows, known)
    groups: dict[tuple[bool, Terms], list[Unanswered]] = {}
    for order in orders if whole and all(row.dated for row in rows) else ():
        market, sent = order.order_type == "market", order.terms
        symbol = sent_symbol(sent.symbol or "")
        quantity = sent_quantity(sent.quantity or 0)
        price = None if market else sent.price
        terms = replace(sent, symbol=symbol, quantity=quantity, price=price)
        groups.setdefault((market, terms), []).append(order)
    for (market, terms), group in groups.items():
        if terms.date != day or (terms.price is None and not market):
            continue
        names = {name and sent_symbol(name) for name in nameless}
        lost = names & {None, "", terms.symbol}
        if lost or _alike(sending, terms):
            continue
        over, touched = today > day, _alike(changed, terms)
        kept = [s for s in seen if s[1] is not None and (s[0].filled != 0 or not over)]
        claims = [(r, _claim(r, bool(only), terms, touched)) for r, only in kept]
        picked = [row for row, claim in claims if claim]
        others = [other for key, other in groups if (key, other) != (market, terms)]
        doubtful = [row for row, claim in claims if claim is None]
        doubtful += [
            row
            for row in picked
            if any(same_terms(row_terms(row), o) is not False for o in others)
        ]
        several = len(picked) > len(group) or len({o.bot_id for o in group}) > 1
        paid = [(row.filled or 0) * (row.amount("price") or 0) for row in picked]
        if over and several and len(picked) > 1 and 0 in paid:
            doubtful = picked
        if doubtful or (picked and several):
            kind = NoticeKind.UNCLEAR if doubtful else NoticeKind.SEVERAL
            if over or not doubtful:
                found.notices.append((kind, group, doubtful or picked))
            if doubtful or not over:
                continue
        ranked = sorted(
            zip(paid, picked), key=lambda p: p[0], reverse=terms.side == "buy"
        )
        found.attached += [(o, row) for o, (_, row) in zip(group, ranked)]
        found.ended += group[len(picked) :] if over else []
    taken = [row for _, row in found.attached]
    for order in found.ended:
        left = [
            row
            for row, _ in seen
            if row not in taken
            and same_terms(Terms(row.date, row.symbol, row.side, None), order.terms)
            is None
        ]
        found.notices.append((NoticeKind.NOT_FOUND, [order], left))
    return found
