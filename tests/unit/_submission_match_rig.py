"""짝의 표의 재료: 이력의 행의 종류와 손으로 적은 답 (#3945, 스펙 18 §4.6)."""

from __future__ import annotations

from typing import Any

from ante.broker.fill_rows import SeenRow
from ante.broker.submission_match import (
    Matches,
    Terms,
    Unanswered,
    match_submissions,
)

DAY, NEXT, LATER = "20261229", "20261230", "20261231"
YES, NO, HUH = "후보", "아니다", "가를 수 없다"
TYPES: dict[str, tuple[float | None, float | None]] = {
    "limit": (100.4, None),
    "stop_limit": (100.4, 90.4),
    "market": (None, None),
}


def row(
    number: str,
    kind: str = "limit",
    *,
    date: str = DAY,
    dated: bool = True,
    **over: Any,
) -> SeenRow:
    price, stop = TYPES[kind]
    item = {
        "symbol": "005930", "side": "buy", "quantity": 10.0, "filled_quantity": 0.0,
        "price": 100.0, "order_price": price and 100.0, "stop_price": stop and 90.0,
        "original_order_id": "", "rejected_quantity": 0.0, "cancelled": False, **over,
    }  # fmt: skip
    filled = (
        None if "filled_quantity" in item.get("unread", ()) else item["filled_quantity"]
    )
    return SeenRow(item, number, date, filled, dated=dated)


F4, F10 = {"filled_quantity": 4.0}, {"filled_quantity": 10.0}
BLANK = {"rejected_quantity": None, "cancelled": None}
LINKED = {"original_order_id": "500"}
KINDS: dict[str, tuple[list[dict[str, Any]], str, str]] = {
    "산 주문": ([{}], YES, NO),
    "부분 체결": ([F4], YES, YES),
    "전량 체결": ([F10], YES, YES),
    "체결됐고 표시를 모름": ([{**F4, **BLANK}], YES, YES),
    "체결된 채 취소된 원주문": ([{**F4, "cancelled": True}], YES, YES),
    "0으로 채운 원주문번호": ([{"original_order_id": "0000000000"}], YES, NO),
    "취소: 원주문번호만": ([{"original_order_id": "0000000500"}], NO, NO),
    "취소: 표시만": ([{"cancelled": True}], NO, NO),
    "취소: 둘 다": ([{"original_order_id": "500", "cancelled": True}], NO, NO),
    "취소의 표시를 모름": ([{"cancelled": None}], HUH, NO),
    "거부의 표시를 모름": ([{"rejected_quantity": None}], HUH, NO),
    "정정": ([{**F4, "original_order_id": "500"}], NO, NO),
    "전량 거부": ([{"rejected_quantity": 10.0}], NO, NO),
    "일부 거부": ([{"rejected_quantity": 4.0}], YES, NO),
    "전량 거부인데 체결": ([{**F4, "rejected_quantity": 10.0}], HUH, HUH),
    "종목을 못 읽음": ([{**F4, "unread": ("symbol",)}], HUH, HUH),
    "수량을 못 읽고 체결 0": ([{"unread": ("quantity",)}], HUH, NO),
    "체결을 못 읽음": ([{"unread": ("filled_quantity",)}], HUH, HUH),
    "다른 종목": ([{**F4, "symbol": "000660"}], NO, NO),
    "다른 방향": ([{**F4, "side": "sell"}], NO, NO),
    "다른 수량": ([{**F4, "quantity": 11.0}], NO, NO),
    "다른 조건 가격": ([{**F4, "stop_price": 91.0}], NO, NO),
    "아는 번호": ([F10], NO, NO),
    "한 번호의 두 행": ([F4, {"unread": ("filled_quantity",)}], HUH, HUH),
    "한 번호의 두 행, 체결가만 모름": (
        [F4, {"filled_quantity": 6.0, "price": 0.0}], HUH, HUH,
    ),
    "섞인 번호": ([F4, {**F4, **LINKED}], HUH, HUH),
    "섞인 번호, 체결 없음": ([{}, LINKED], HUH, NO),
    "섞인 번호, 빈 쪽이 전량": ([F10, LINKED], HUH, HUH),
    "섞인 번호, 정정이 전량": ([F4, {**F10, **LINKED}], HUH, HUH),
    "섞인 번호, 정정만 맞음": ([{**F4, "quantity": 11.0}, {**F4, **LINKED}], HUH, HUH),
    "정정의 두 행": ([{**F4, **LINKED}, {**F10, **LINKED}], NO, NO),
    "한 번호의 전량과 못 읽은 행": ([F10, {"unread": ("filled_quantity",)}], YES, YES),
}  # fmt: skip
"이름마다 행의 칸, 제출일의 답, 뒤의 날의 답. 뒤의 날에 체결 0은 없는 것이다."


def cells(
    kinds: tuple[str, ...], kind: str, side: str
) -> tuple[list[SeenRow], set[tuple[str, str]]]:
    """그 종류의 행들과 추적이 아는 번호. 행마다 번호가 다르다."""
    rows, known = [], set()
    for at, name in enumerate(kinds):
        number = f"00{at + 71}"
        if name == "아는 번호":
            known.add((number.lstrip("0"), DAY))
        for over in KINDS[name][0]:
            turned = {"side": side, **over}
            if name == "다른 방향":
                turned["side"] = "buy" if side == "sell" else "sell"
            rows.append(row(number, kind, **turned))
    return rows, known


def ask(
    orders: list[Unanswered], rows: list[SeenRow], today: str, **over: Any
) -> Matches:
    """막는 것이 없는 온전한 목록으로 묻는다."""
    given = {
        "day": DAY,
        "whole": True,
        "nameless": (),
        "known": (),
        "sending": (),
        "changed": (),
        **over,
    }
    return match_submissions(orders, rows, today=today, **given)


def orders_of(bots: str, kind: str, side: str) -> list[Unanswered]:
    return [
        Unanswered(f"o{i}", b, kind, Terms(DAY, "5930", side, 10.4, *TYPES[kind]))
        for i, b in enumerate(bots)
    ]
