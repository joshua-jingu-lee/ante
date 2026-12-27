"""#3563과 #3568이 바꾸는 칸과 뒤의 기대 — 칸의 이름(자리와 값의 부류)에서만 계산한다.

두 고정 자료(``kis_query_output_baseline.json``과 #3560의
``kis_output_response_baseline.json``)는 바이트 그대로 두고, 이 모듈이 고른 칸만
뒤의 기대로 덮어 견준다. 구현의 판정 함수를 부르지 않는다.

- **E**: 해석할 수 없는 응답과 같은 오류(``json.JSONDecodeError``, 고정 문구).
- 매수 가능의 유한하지 않은 값과 큰 수는 같은 필드의 「못 읽음」(``alpha``)과 같다.
- ``cash_d2``의 불리언은 같은 필드의 배열(키 생략)과 같다.
- 잔고의 합계의 자리는 원소가 있고 첫 원소가 객체인 배열만 그대로다(#3568).
- 매수 가능의 ``output``의 거짓인 값(없음·null·빈 문자열·빈 배열·빈 객체·0·false)과
  보유 종목의 행의 자리의 빈 배열은 그대로다.
- 신규 주문의 조직번호가 참이고 문자열이 아니면 캐시하지 않는다(#3568).
- 다음 쪽이 있다는데 두 연속 키가 비었거나, 문자열이 아니거나, 최대 쪽이면
  ``IncompleteListError``다(#3933). 경고와 값이던 칸과 연속 키의 해석 오류이던 칸이다.
- 다음 쪽이 있다는데 행이 없거나, 끝을 밝히지 않았는데 뒤의 키가 있거나, 행의 자리가
  배열이 아닌 거짓이면 같은 오류다(#3939). 값이던 칸이고 요청의 수는 그대로다.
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
_I = "I"
_U = "U"
_SAME = None

_BALANCE_GOOD_FORMS = frozenset({"valid", "first_empty_object", "valid_then_text"})
_ROWS_BAD_FORMS = frozenset({"true", "number", "text", "object"})
_ROWS_NO_SLOT = frozenset(
    {"absent", "null", "empty_str", "empty_object", "zero", "false"}
)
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
        return _SAME if value_class in _BALANCE_GOOD_FORMS else _E
    if place == matrix.CASH_D2:
        return "list" if value_class in {"true", "false"} else _SAME
    return _amount(value_class)


def _positions(place: str, value_class: str) -> str | None:
    if place == "hldg_qty" or place in matrix.HOLDING_AMOUNTS:
        return _amount(value_class)
    if place == "pdno":
        return _SAME if value_class in TEXT else _E
    if place == "output1":
        if value_class in _ROWS_NO_SLOT:
            return _U
        return _E if value_class in _ROWS_BAD_FORMS else _SAME
    if place == "row":
        return _E if value_class in _BAD_ROWS else _SAME
    if place == "pages":
        if value_class in {"key_int_F", "key_list_F"}:
            return _I
        return _E if value_class == "second_bad_row" else _SAME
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
    """조회 칸의 뒤: ``None``, ``"E"``, ``"I"``, ``"U"``나 같은 자리의 형제."""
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


_NO_KEYS, _LAST_PAGE, _NOT_TEXT = (
    "연속 키가 없다",
    "최대 쪽에 닿았다",
    "연속 키가 문자열이 아니다",
)
_EMPTY, _NEXT, _NO_SLOT = (
    "다음 쪽이 있다는데 행이 없다",
    "끝을 밝히지 않았는데 다음 키가 있다",
    "행의 자리도 조회할 내용이 없다는 코드도 없다",
)
_KEY_STATES = {"text": "있음", "int": "문자열 아님", "deep": "문자열 아님"}


def _incomplete(
    page: int, reason: str, tr_cont: str, front: str, back: str, **extra: Any
) -> dict[str, Any]:
    """목록을 끝까지 받지 못한 칸의 뒤. 키는 상태만 적힌다."""
    return {
        **_error(page),
        "type": "IncompleteListError",
        "error_code": "",
        "status_code": 0,
        "retryable": False,
        "message": (
            f"연속 조회를 끝까지 받지 못했다 [VTTC8434R] {page}쪽: {reason} "
            f"(tr_cont={tr_cont}, 앞의 키 {front}, 뒤의 키 {back})"
        ),
        **extra,
    }


def _not_whole(
    reason: str,
    tr_cont: str,
    states: tuple[str, str],
    counts: tuple[int, int],
    code: str = "없음",
    **extra: Any,
) -> dict[str, Any]:
    """온전하지 않은 한 쪽의 뒤(#3939). ``counts``는 행의 수와 최대 건수다."""
    made = _incomplete(1, reason, tr_cont or "없음", *states, **extra)
    more = f", 행 {counts[0]}건, 최대 {counts[1]}건, msg_cd={code})"
    return {**made, "message": made["message"][:-1] + more}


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
    if rule == _I:
        return _incomplete(1, _NOT_TEXT, "F", "문자열 아님", "없음", breaker=0)
    if rule == _U:
        return _not_whole(
            _NO_SLOT, "", ("없음", "없음"), (0, 20), "FAKE0000", breaker=0
        )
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
    """#3560의 연속 조회의 칸이 해석 오류로 바뀌는지(#3563, 한 쪽짜리 칸만)."""
    spec = _page_spec(name)
    return spec is not None and spec[0] in _ROWS_BAD


_LATER = {
    "page_second_page_key_missing": (2, _NO_KEYS, "M", "없음", "없음"),
    "page_max_pages": (output_matrix.MAX_PAGES, _LAST_PAGE, "F", "있음", "있음"),
}


def _stuck(name: str) -> tuple[int, str, str, str, str] | None:
    """끝까지 받지 못하는 칸의 쪽, 까닭, 표시, 두 키의 상태(#3933)."""
    spec = _page_spec(name)
    if spec is None or spec[0] in _ROWS_BAD:
        return _LATER.get(name)
    _, tr_cont, fk, nk = spec
    states = [_KEY_STATES.get(key, "없음") for key in (fk, nk)]
    if tr_cont not in _HAS_NEXT:
        return None
    if fk in _KEY_BAD or nk in _KEY_BAD:
        return (1, _NOT_TEXT, tr_cont, *states)
    return None if "있음" in states else (1, _NO_KEYS, tr_cont, *states)


_ROW_COUNT = {"rows": 2}
_LISTED = frozenset({"empty", "rows"})


def page_unsaid(name: str) -> tuple[str, str, tuple[str, str], int] | None:
    """온전하다고 밝히지 않은 칸의 까닭, 표시, 두 키의 상태, 행의 수(#3939)."""
    spec = _page_spec(name)
    if spec is None or spec[0] in _ROWS_BAD or _stuck(name):
        return None
    rows, tr_cont, fk, nk = spec
    states = (_KEY_STATES.get(fk, "없음"), _KEY_STATES.get(nk, "없음"))
    count = _ROW_COUNT.get(rows, 0)
    if tr_cont in _HAS_NEXT:
        reason = None if count else _EMPTY
    elif not tr_cont and states[1] != "없음":
        reason = _NEXT
    else:
        reason = None if rows in _LISTED else _NO_SLOT
    return None if reason is None else (reason, tr_cont, states, count)


def page_after(name: str, baseline_record: dict[str, Any]) -> dict[str, Any] | None:
    """#3560의 칸의 뒤의 기대(그대로인 칸은 ``None``)."""
    if page_rule(name):
        return _error(1, calls=baseline_record["calls"][:1])
    if stuck := _stuck(name):
        page = stuck[0]
        return _incomplete(*stuck, calls=baseline_record["calls"][:page])
    if unsaid := page_unsaid(name):
        reason, tr_cont, states, count = unsaid
        calls = baseline_record["calls"]
        made = _not_whole(
            reason, tr_cont, states, (count, output_matrix.PAGE_LIMIT), calls=calls
        )
        return {**made, "sends": len(calls)}
    return None


_ORGNO_VALUES = dict([*output_matrix.ORGNO, *output_matrix.ORGNO_EXTRA])
_UNCACHED_ORGNO = frozenset(
    g
    for g, value in _ORGNO_VALUES.items()
    if value is not output_matrix._ABSENT and value and not isinstance(value, str)
)
_ORDER_ORGNO_CELLS = frozenset(
    f"order_odno_text_orgno_{g}_{side}"
    for g in _UNCACHED_ORGNO
    for side in output_matrix.SIDES
)


def order_rule(name: str) -> bool:
    """#3560의 신규 주문의 칸이 「캐시 안 함」으로 바뀌는지(주문번호가 문자열인 칸)."""
    return name in _ORDER_ORGNO_CELLS


def order_after(name: str, baseline_record: dict[str, Any]) -> dict[str, Any] | None:
    """#3560의 신규 주문의 칸의 뒤의 기대(그대로인 칸은 ``None``)."""
    if not order_rule(name):
        return None
    return {
        **baseline_record,
        "cached_orgno": None,
        "cached_orgno_type": None,
        "cache_size": 0,
    }
