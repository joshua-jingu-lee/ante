"""#3576이 바꾸는 칸과 뒤의 기대 — 칸의 이름(자리와 값의 부류)에서만 계산한다.

고정 자료(``kis_order_query_baseline.json``)는 바이트 그대로 두고, 이 모듈이 고른 칸만
뒤의 기대로 덮어 견준다. 구현의 판정 함수를 부르지 않는다.

- **E**: 해석할 수 없는 응답과 같은 오류(``json.JSONDecodeError``, 고정 문구).
- 주문의 조회의 수량·가격은 유한한 수로 읽히는 값과 없음만 그대로다(매칭 뒤의 행도
  같다). 미체결 목록은 가격을 읽지 않아 그 칸은 그대로다.
- 일별 체결의 수는 그 위에 null과 빈 문자열(0으로 읽음)도 그대로다.
- 문자열의 자리(주문번호·종목·날짜·구분·상태의 코드)는 문자열과 없음만 그대로다.
- 행의 원소가 객체가 아니면 E다. 건너뛰는 행과 접기의 칸은 그대로다.
"""

from __future__ import annotations

from typing import Any

from tests.unit import kis_order_query_matrix as matrix
from tests.unit import kis_query_matrix as values
from tests.unit.kis_query_changes import _error

NUMBER = frozenset(name for name, _ in values.NUMBERS)
STRING = frozenset(name for name, value in values.VALUES if isinstance(value, str))

_E = "E"
_SAME = None

_BAD_ROWS = frozenset({"null", "text", "number", "list"})
_AFTER_MATCH = "after_match_"


def _text(value_class: str) -> str | None:
    return _SAME if value_class in STRING or value_class == "absent" else _E


def _amount(value_class: str) -> str | None:
    return _SAME if value_class in NUMBER or value_class == "absent" else _E


def _fill_amount(value_class: str) -> str | None:
    if value_class in {"null", "empty"}:
        return _SAME
    return _amount(value_class)


def _order(kind: str, place: str, value_class: str) -> str | None:
    field = place.removeprefix(_AFTER_MATCH)
    if kind == "pending" and field in matrix.ORDER_PRICES:
        return _SAME
    if field in matrix.ORDER_TEXTS:
        return _text(value_class)
    if field in matrix.ORDER_AMOUNTS or field in matrix.ORDER_PRICES:
        return _amount(value_class)
    if place == "row":
        return _E if value_class in _BAD_ROWS else _SAME
    return _SAME


def _history(place: str, value_class: str) -> str | None:
    if place in matrix.FILL_TEXTS:
        return _text(value_class)
    if place in matrix.FILL_AMOUNTS:
        return _fill_amount(value_class)
    if place == "row":
        return _E if value_class in _BAD_ROWS else _SAME
    return _SAME


def rule(name: str) -> str | None:
    """칸의 뒤: ``None``(그대로) 또는 ``"E"``."""
    kind, place, value_class = name.split("__")
    if kind == "history":
        return _history(place, value_class)
    return _order(kind, place, value_class)


def after(name: str) -> dict[str, Any] | None:
    """칸의 뒤의 기대(그대로인 칸은 ``None``)."""
    if rule(name) is None:
        return None
    return _error(1, breaker=0)


NONFINITE = frozenset(name for name, _ in values.NONFINITE)
RENEWED = (
    {f"history__{f}__{v}" for f in matrix.FILL_AMOUNTS for v in NONFINITE}
    | {f"history__{f}__null" for f in matrix.FILL_TEXTS if f != "odno"}
    | {"history__fold__price_ord_unpr"}
)
"#3903이 다시 바꾸는 칸: 유한하지 않은 수와 null은 모름이고, 주문가로 메우지 않는다."
NAMELESS = {
    f"history__odno__{v}" for v in ("null", "zero_str", "absent", "empty", "blank")
}
"주문번호 없는 체결이라 온전하지 않은 목록이 되는 칸(#3903)."
BROKEN = {"history__skipped__odno_empty", "history__skipped__odno_absent"}
"주문번호가 없고 체결의 칸의 형이 깨져 해석 오류가 되는 칸(#3903)."
