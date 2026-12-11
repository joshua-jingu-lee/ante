"""#3563이 바꾸는 칸과 바뀐 뒤의 기대 — 칸의 이름(자리와 값의 부류)에서만 계산한다.

두 고정 자료(``kis_query_output_baseline.json``과 #3560의
``kis_output_response_baseline.json``)는 바이트 그대로 두고, 이 모듈이 고른 칸만
뒤의 기대로 덮어 견준다. 구현의 판정 함수를 부르지 않는다.

- **E**: 해석할 수 없는 응답과 같은 오류(``json.JSONDecodeError``, 고정 문구).
- 매수 가능의 유한하지 않은 값과 큰 수는 같은 필드의 「못 읽음」(``alpha``)과 같다.
- ``cash_d2``의 불리언은 같은 필드의 배열(키 생략)과 같다.
- 자리의 거짓인 값(없음·null·빈 문자열·빈 배열·빈 객체·0·false)은 그대로다.
"""

from __future__ import annotations

from typing import Any

from tests.unit import kis_output_matrix as output_matrix
from tests.unit import kis_query_matrix as matrix

MALFORMED = "응답의 출력을 해석하지 못했다: line 1 column 1 (char 0)"

NUMBER = frozenset(name for name, _ in matrix.NUMBERS)
PLAIN_BAD = frozenset(name for name, _ in matrix.PLAIN_BAD)
NONFINITE = frozenset(name for name, _ in matrix.NONFINITE)
TYPED = frozenset(name for name, _ in matrix.TYPED)
TEXT = frozenset(
    name for name, value in matrix.VALUES if isinstance(value, str) and value
)

_E = "E"
_SAME = None

_BALANCE_BAD_FORMS = frozenset(
    {"true", "number", "text", "object", "first_null", "first_text", "first_list"}
)
_ROWS_BAD_FORMS = frozenset({"true", "number", "text", "object"})
_BAD_ROWS = frozenset({"null", "text", "number", "list"})
_BUYABLE_BAD_FORMS = frozenset({"true", "number", "text", "list"})


def _amount(value_class: str) -> str | None:
    return _SAME if value_class in NUMBER or value_class == "absent" else _E


def _buyable(value_class: str) -> str | None:
    if value_class in TYPED:
        return _E
    if value_class in NONFINITE:
        return "alpha"
    return _SAME


def _balance(place: str, value_class: str) -> str | None:
    if place == "output2":
        return _E if value_class in _BALANCE_BAD_FORMS else _SAME
    if place == matrix.CASH_D2:
        return "list" if value_class in {"true", "false"} else _SAME
    return _amount(value_class)


def _positions(place: str, value_class: str) -> str | None:
    if place == "hldg_qty" or place in matrix.HOLDING_AMOUNTS:
        return _amount(value_class)
    if place == "pdno":
        return _SAME if value_class in TEXT else _E
    if place == "output1":
        return _E if value_class in _ROWS_BAD_FORMS else _SAME
    if place == "row":
        return _E if value_class in _BAD_ROWS else _SAME
    if place == "pages":
        bad = {"second_bad_row", "key_int_F", "key_list_F"}
        return _E if value_class in bad else _SAME
    return _SAME


def _buyable_cell(place: str, value_class: str) -> str | None:
    if place == "output":
        return _E if value_class in _BUYABLE_BAD_FORMS else _SAME
    return _buyable(value_class)


def _price(place: str, value_class: str) -> str | None:
    if place == "output":
        return _SAME if value_class == "valid" else _E
    return _SAME if value_class in NUMBER else _E


def query_rule(name: str) -> str | None:
    """조회 칸의 뒤: ``None``(그대로), ``"E"``, 또는 같은 자리의 형제 부류의 이름."""
    kind, place, value_class = name.split("__")
    if kind == "balance":
        return _balance(place, value_class)
    if kind == "positions":
        return _positions(place, value_class)
    if kind == "buyable":
        return _buyable_cell(place, value_class)
    return _price(place, value_class)


def _error(sends: int, **extra: Any) -> dict[str, Any]:
    return {
        "outcome": "error",
        "type": "JSONDecodeError",
        "error_code": None,
        "status_code": None,
        "retryable": None,
        "rt_cd_missing": False,
        "cause_type": None,
        "cause_rt_cd_missing": None,
        "message": MALFORMED,
        "unknown": False,
        "sends": sends,
        "warnings": [],
        **extra,
    }


def _query_sends(name: str) -> int:
    return 2 if name == "positions__pages__second_bad_row" else 1


def query_after(
    name: str, baseline: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """조회 칸의 뒤의 기대(그대로인 칸은 ``None``)."""
    rule = query_rule(name)
    if rule is None:
        return None
    if rule == _E:
        return _error(_query_sends(name), breaker=0)
    kind, place, _ = name.split("__")
    return baseline[f"{kind}__{place}__{rule}"]


_ROWS_BAD = frozenset({"string", "object", "int"})
_KEY_BAD = frozenset({"int", "deep"})
_HAS_NEXT = frozenset({"F", "M"})


_ONE_PAGE = {
    cell.name: cell.pages[0]
    for cell in output_matrix.cells()
    if cell.kind == "page" and len(cell.pages) == 1
}


def _page_spec(name: str) -> tuple[str, str, str, str] | None:
    return _ONE_PAGE.get(name)


def page_rule(name: str) -> bool:
    """#3560의 연속 조회의 칸이 E로 바뀌는지(한 쪽짜리 칸만 — 여러 쪽은 그대로)."""
    spec = _page_spec(name)
    if spec is None:
        return False
    rows, tr_cont, fk, nk = spec
    if rows in _ROWS_BAD:
        return True
    return tr_cont in _HAS_NEXT and (fk in _KEY_BAD or nk in _KEY_BAD)


def page_after(name: str, baseline_record: dict[str, Any]) -> dict[str, Any] | None:
    """#3560의 칸의 뒤의 기대(그대로인 칸은 ``None``)."""
    if not page_rule(name):
        return None
    return _error(1, calls=baseline_record["calls"][:1])
