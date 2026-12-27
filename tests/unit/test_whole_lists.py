"""연속 조회가 온전한 목록만 값으로 내는 판정의 표 (#3939, 스펙 broker-adapter/07).

기대는 구현의 함수를 부르지 않고 이 파일이 글자로 적은 규칙(``_verdict``)에서 셈한다.
온전한 응답의 전후 비교는 ``test_whole_lists_unchanged`` 와 ``test_kis_pagination_seam``
에, 읽는 자리마다의 일은 ``test_unfinished_lists_*`` 에 있다.
"""

from __future__ import annotations

import itertools
import json
from collections import Counter
from collections.abc import Iterable, Iterator
from typing import Any

import pytest

from ante.broker.exceptions import APIError, CircuitOpenError, IncompleteListError
from ante.broker.kis import KISDomesticAdapter
from tests.unit._stop_limit_rig import Hands, hands, signal
from tests.unit._unfinished_rig import (
    EMPTY_FIRST,
    HISTORY,
    LOT,
    cut_hands,
    poll_through,
)
from tests.unit.kis_pagination_before import (
    ABSENT,
    ACCOUNT_NO,
    BASE_PARAMS,
    FK,
    NK,
    ROW_KEY,
    TR_ID,
    URL,
    AdapterBefore,
    Reply,
    Wire,
    make_adapter,
    page,
    run_core,
    run_wire,
)
from tests.unit.test_unfinished_lists_query import QUERIES, ROW
from tests.unit.test_whole_lists_unchanged import LIMITS, NO_LIST, NOTHING, UNMARKED

__all__ = ["hands"]

LIMIT = 3
EMPTY = "다음 쪽이 있다는데 행이 없다"
NEXT = "끝을 밝히지 않았는데 다음 키가 있다"
FULL = "끝을 밝히지 않았는데 쪽이 꽉 찼다"
SLOT = "행의 자리도 조회할 내용이 없다는 코드도 없다"
NO_KEYS = "연속 키가 없다"
NOT_TEXT = "연속 키가 문자열이 아니다"
LAST = "최대 쪽에 닿았다"


async def test_a_fill_after_an_empty_page_is_applied_once_and_the_poll_fails(
    hands: Hands,
) -> None:
    """첫 쪽은 다음이 있다면서 비었고 둘째 쪽이 끝이며 체결이 있다."""
    exchange = cut_hands(hands)
    desk = await hands.boot()
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    exchange.fill(4.0)
    exchange.cut = {HISTORY: EMPTY_FIRST}
    for polls in (1, 2):
        error = await poll_through(desk)
        assert exchange.queries == 2 * polls
        assert type(error) is IncompleteListError
        record = await desk.tracker.get(order.order_id)
        assert record is not None
        assert (record.status, record.recorded_filled_qty) == ("partially_filled", 4.0)
        rows = await desk.db.fetch_all(
            "SELECT quantity FROM trades WHERE status='filled'"
        )
        assert [row["quantity"] for row in rows] == [4.0]
        assert desk.poller._last_success_poll_date is None
    exchange.fill(LOT - 4.0)
    exchange.cut = {}
    assert await poll_through(desk) is None
    assert await desk.status(order.order_id) == "filled"


# ── 판정의 표 ──


def _rows(count: int) -> list[dict[str, Any]]:
    return [{"id": number} for number in range(count)]


ROWS: dict[str, tuple[Any, int, bool]] = {
    **{name: (value, 0, False) for name, value in NO_LIST.items()},
    "empty": ([], 0, True),
    "one": (_rows(1), 1, True),
    "one_less": (_rows(LIMIT - 1), LIMIT - 1, True),
    "full": (_rows(LIMIT), LIMIT, True),
    "one_more": (_rows(LIMIT + 1), LIMIT + 1, True),
}
"행의 자리의 값과 행의 수와 자리가 있었는지."
OBJECT = {"id": "o"}
BROKEN: dict[str, Any] = {"object": OBJECT, "text": "row", "int": 7, "true": True}
MARKS = ("F", "M", "D", "E", "", "X", " F", " D", "D ", "f", "d")
BACK: dict[str, tuple[Any, str]] = {
    "absent": (ABSENT, "없음"),
    "blank": ("   ", "없음"),
    "text": ("BACK ", "있음"),
    "int": (7, "문자열 아님"),
    "list": (["BACK"], "문자열 아님"),
}
FRONT: dict[str, tuple[Any, str]] = {
    "absent": (ABSENT, "없음"),
    "text": ("SEARCH ", "있음"),
}
CODES: dict[str, tuple[Any, str]] = {
    "absent": (ABSENT, "없음"),
    "success": ("KIOK0510", "KIOK0510"),
    "nothing": ("KIOK0560", "KIOK0560"),
    "nothing_paper": ("70070000", "70070000"),
    "unknown": ("70070001", "70070001"),
    "spaced": ("KIOK0560 ", "읽지 못함"),
    "spaced_paper": (" 70070000", "읽지 못함"),
    "lower": ("kiok0560", "읽지 못함"),
    "int": (70070000, "읽지 못함"),
    "list": (["KIOK0560"], "읽지 못함"),
}
"``msg_cd`` 의 값과 오류의 글에 실리는 글자."


def _verdict(
    count: int, slot: bool, mark: str, back: str, front: str, code: str, at: int
) -> tuple[str | None, bool]:
    """한 쪽의 판정: 까닭(없으면 온전)과 여기서 끝나는지. 행이 깨진 쪽은 따로 본다."""
    if mark in ("F", "M"):
        states = (FRONT[front][1], BACK[back][1])
        if "문자열 아님" in states:
            return NOT_TEXT, True
        if "있음" not in states:
            return NO_KEYS, True
        if at == 100:
            return LAST, True
        return (None if count else EMPTY), False
    if mark not in ("D", "E"):
        if BACK[back][1] != "없음":
            return NEXT, True
        if count >= LIMIT:
            return FULL, True
    if slot or CODES[code][0] in NOTHING:
        return None, True
    return SLOT, True


def said(at: int, reason: str, mark: str, front: str, back: str, rows: str = "") -> str:
    """오류의 글. ``rows`` 는 새 까닭의 행의 수와 최대 건수와 코드다."""
    return (
        f"연속 조회를 끝까지 받지 못했다 [{TR_ID}] {at}쪽: {reason} "
        f"(tr_cont={mark or '없음'}, 앞의 키 {front}, 뒤의 키 {back}{rows})"
    )


class Asked:
    """쪽의 열을 태운 조회 하나의 결과."""

    def __init__(self, adapter: Any) -> None:
        self.adapter = adapter
        self.value: Any = None
        self.exc: Any = None
        self.requests = 0

    async def of(self, pages: Iterable[Reply], **options: Any) -> Asked:
        given = iter(pages)

        async def reply(*_: Any, **__: Any) -> tuple[dict[str, Any], str]:
            self.requests += 1
            answer = next(given)
            if isinstance(answer, Exception):
                raise answer
            return answer

        self.adapter._request_with_cont = reply
        try:
            self.value = await self.adapter._request_paginated(
                "GET",
                URL,
                TR_ID,
                BASE_PARAMS,
                ROW_KEY,
                **{"page_limit": LIMIT} | options,
            )
        except Exception as exc:
            self.exc = exc
        return self


def _one(
    rows: Any, mark: str, front: str, back: str, code: str, suffix: str = "100"
) -> tuple[dict[str, Any], str]:
    body, _ = page(rows, mark, FRONT[front][0], BACK[back][0])
    if suffix == "200":
        body = {k.replace("100", "200"): v for k, v in body.items()}
    if CODES[code][0] is not ABSENT:
        body["msg_cd"] = CODES[code][0]
    return body, mark


def _going(number: int, suffix: str) -> tuple[dict[str, Any], str]:
    keys = {f"ctx_area_fk{suffix}": "F", f"ctx_area_nk{suffix}": f"N-{number}"}
    return {"rt_cd": "0", ROW_KEY: [{"id": f"p{number}"}], **keys}, "F"


END = ({"rt_cd": "0", ROW_KEY: [{"id": "end"}]}, "D")


async def _wrong(cells: Iterator[tuple[str, ...]], at: int, **options: Any) -> Any:
    """``at`` 쪽째에 둔 칸마다 기대와 견줘 (어긋난 칸, 끝의 종류마다의 수)."""
    adapter = make_adapter(KISDomesticAdapter)
    suffix = options.get("cursor_suffix", "100")
    before = [_going(number, suffix) for number in range(1, at)]
    had = [row for body, _ in before for row in body[ROW_KEY]]
    wrong: list[Any] = []
    seen: Counter[str] = Counter()
    for cell in cells:
        name, mark, back, front, code = cell
        value, count, slot = ROWS.get(name) or (BROKEN[name], 1, True)
        this = _one(value, mark, front, back, code, suffix)
        asked = await Asked(adapter).of([*before, this, END], **options)
        got: Any
        want: Any
        if name in BROKEN and not (name == "object" and options.get("object_row")):
            want = (json.JSONDecodeError, None, at)
            got = (type(asked.exc), asked.value, asked.requests)
            seen["parse"] += 1
            if got != want:
                wrong.append((cell, got, want))
            continue
        rows = [*had, *([value] if name == "object" else value if slot else [])]
        reason, ends = _verdict(count, slot, mark, back, front, code, at)
        rows += [] if ends else [{"id": "end"}]
        seen[reason or "whole"] += 1
        if reason is None:
            want = (None, rows, at + (not ends))
            got = (asked.exc, asked.value, asked.requests)
        else:
            tail = f", 행 {count}건, 최대 {LIMIT}건, msg_cd={CODES[code][1]}"
            text = said(
                at,
                reason,
                mark,
                FRONT[front][1],
                BACK[back][1],
                "" if reason in (NOT_TEXT, NO_KEYS, LAST) else tail,
            )
            want = (IncompleteListError, text, None, at + (not ends), rows)
            want += (reason == NOT_TEXT, False, "")
            exc = asked.exc
            got = (type(exc), str(exc), asked.value, asked.requests)
            got += (getattr(exc, "received", None), getattr(exc, "cursor_broken", None))
            got += (getattr(exc, "retryable", None), getattr(exc, "error_code", None))
        if got != want:
            wrong.append((cell, got, want))
    return wrong[:20], seen


ALL_ROWS = (*ROWS, *BROKEN)


@pytest.mark.parametrize("at", [1, 2])
async def test_every_page_is_judged_by_the_table(at: int) -> None:
    """행의 자리, 표지, 두 키, 코드의 모든 짝이 첫 쪽과 둘째 쪽에서 규칙대로 끝난다."""
    cells = itertools.product(ALL_ROWS, MARKS, BACK, FRONT, CODES)
    wrong, seen = await _wrong(cells, at)
    assert wrong == []
    assert sum(seen.values()) == 15 * 11 * 5 * 2 * 10
    assert set(seen) == {
        "whole",
        "parse",
        EMPTY,
        NEXT,
        FULL,
        SLOT,
        NO_KEYS,
        NOT_TEXT,
    }


async def test_the_hundredth_page_is_judged_by_the_table() -> None:
    cells = itertools.product(
        ALL_ROWS, ("F", "D", ""), ("absent", "text", "int"), ("text",), ("absent",)
    )
    wrong, seen = await _wrong(cells, 100)
    assert wrong == []
    assert seen[LAST] and EMPTY not in seen


@pytest.mark.parametrize("object_row", [False, True])
@pytest.mark.parametrize("suffix", ["100", "200"])
async def test_the_table_is_the_same_for_the_other_choices(
    suffix: str, object_row: bool
) -> None:
    cells = itertools.product(
        ALL_ROWS, MARKS, BACK, FRONT, ("success", "nothing", "unknown")
    )
    wrong, seen = await _wrong(cells, 1, cursor_suffix=suffix, object_row=object_row)
    assert wrong == []
    assert seen["whole"]


# ── 빈 가운데 쪽 ──

FAILURES = {
    "timeout": lambda: TimeoutError("가짜 시간 초과"),
    "refused": lambda: APIError("가짜 거부", error_code="FAKE0001"),
    "blocked": lambda: CircuitOpenError("가짜 차단"),
}
_A, _B = [{"id": "a"}], [{"id": "b"}]
_FULL_ROWS = [{"id": f"r{number}"} for number in range(LIMIT)]
AFTER: dict[str, tuple[Any, str | None, list[Any]]] = {
    "last_with_rows": ([page(_A, "D", "", "")], EMPTY, _A),
    "last_empty": ([page([], "E", "", "")], EMPTY, []),
    "last_without_a_slot": ([page(ABSENT, "D", "", "")], EMPTY, []),
    "unmarked_full": ([page(_FULL_ROWS, "", "", "")], EMPTY, _FULL_ROWS),
    "unmarked_with_a_key": ([page(_A, "", "", "N")], EMPTY, _A),
    "more_then_last": (
        [page(_A, "F", "F", "N"), page(_B, "D", "", "")],
        EMPTY,
        _A + _B,
    ),
    "no_keys": ([page(_A, "F", "", "")], NO_KEYS, _A),
    "endless": ([page(_A, "F", "F", "N")] * 100, LAST, None),  # type: ignore[dict-item]
    "broken_rows": ([page("row", "D", "", "")], None, []),
    "broken_list": ([page({"id": "o"}, "D", "", "")], None, []),
    **{name: ([make()], None, []) for name, make in FAILURES.items()},  # type: ignore[misc]
    **{
        f"last_{code}": (
            [({**page(ABSENT, "D", "", "")[0], "msg_cd": code}, "D")],
            EMPTY,
            [],
        )
        for code in NOTHING
    },
}
"빈 쪽의 뒤에 오는 쪽들, 까닭(없으면 고치기 전의 오류), 뒤에서 받은 행."


def _empty_page(slot: Any, mark: str) -> tuple[dict[str, Any], str]:
    return page(slot, mark, "FRONT", "BACK")


@pytest.mark.parametrize("name", AFTER)
async def test_an_empty_page_in_the_middle_does_not_stop_the_query(name: str) -> None:
    """요청의 수는 고치기 전과 같고, 끝에서 처음의 까닭과 받은 행 전부를 싣는다."""
    after, reason, later = AFTER[name]
    first = page([{"id": "first"}], "M", "F", "N")
    before, now = make_adapter(AdapterBefore), make_adapter(KISDomesticAdapter)
    for slot, mark in itertools.product(([], ABSENT, None), "FM"):
        empty = _empty_page(slot, mark)
        for head, at in (([empty], 1), ([first, empty], 2), ([empty, empty], 1)):
            pages: list[Reply] = [*head, *after]
            old = await run_core(before, pages)
            new = await run_core(now, pages, options={"page_limit": LIMIT})
            assert repr(new.calls) == repr(old.calls)
            if reason is None:
                assert new.seen() == old.seen()
                assert new.error is not None
                continue
            exc: Any = new.exc
            assert type(exc) is IncompleteListError
            where = {EMPTY: at, LAST: 100}.get(reason, len(pages))
            assert f"{where}쪽: {reason} (" in str(exc)
            got = [{"id": "first"}] if at == 2 else []
            if later is not None:
                assert exc.received == got + later
            else:
                assert len(exc.received) == 100 - len(head) + len(got)


async def test_the_text_is_about_the_page_of_the_reason() -> None:
    """두 쪽의 값이 저마다 달라도 글은 까닭이 난 쪽의 것이고, 끝 쪽의 코드는 따로다."""
    adapter = make_adapter(KISDomesticAdapter)

    def coded(answer: tuple[dict[str, Any], str], code: Any) -> Any:
        body, mark = answer
        return ({**body, "msg_cd": code}, mark)

    empty = coded(page([], "M", ABSENT, "N"), "AAAA0001")
    first = page([{"id": 1}], "F", "F", "N")
    ends: list[tuple[Any, str]] = [
        (
            coded(page(ABSENT, "D", "F", ABSENT), "BBBB0002"),
            ", 끝 쪽의 msg_cd=BBBB0002",
        ),
        (coded(page(None, "", "F", "N"), "BBBB0002"), ", 끝 쪽의 msg_cd=BBBB0002"),
        (page(ABSENT, "D", "F", ABSENT), ", 끝 쪽의 msg_cd=없음"),
        (coded(page(ABSENT, "D", "", ""), "bad code"), ", 끝 쪽의 msg_cd=읽지 못함"),
        (coded(page(ABSENT, "D", "", ""), "70070000"), ""),
        (coded(page([], "D", "", ""), "BBBB0002"), ""),
        (coded(page(_rows(LIMIT), "", "", ""), "BBBB0002"), ""),
    ]
    for end, added in ends:
        asked = await Asked(adapter).of([first, empty, end])
        shown = ", 행 0건, 최대 3건, msg_cd=AAAA0001"
        assert str(asked.exc) == said(2, EMPTY, "M", "없음", "있음", shown) + added
    alone = await Asked(adapter).of([ends[0][0]])
    assert str(alone.exc) == said(
        1, SLOT, "D", "있음", "없음", ", 행 0건, 최대 3건, msg_cd=BBBB0002"
    )


async def test_the_text_carries_no_secret() -> None:
    """키와 계좌번호와 행과 이상한 코드에 심은 표식이 글에 없다."""
    adapter = make_adapter(KISDomesticAdapter)
    secret = f"SECRET {ACCOUNT_NO}"
    row = {"id": secret}
    codes = (secret, f"{secret}\n", {"k": secret}, "secret", "코드", "KIOK0560\n")
    shapes: dict[str, list[Any]] = {
        EMPTY: [page([], "F", secret, secret), page([row], "D", secret, secret)],
        NEXT: [page([row], "", secret, secret)],
        FULL: [page([row] * LIMIT, "", secret, "")],
        SLOT: [page(ABSENT, "D", secret, secret)],
    }
    for (reason, pages), code in itertools.product(shapes.items(), codes):
        (body, mark), *rest = pages
        asked = await Asked(adapter).of([({**body, "msg_cd": code}, mark), *rest])
        text = str(asked.exc)
        assert reason in text and "msg_cd=읽지 못함" in text and "최대 3건" in text
        assert "secret" not in text.lower() and ACCOUNT_NO[:8] not in text


# ── 한 쪽의 최대 건수와 국내의 자리 ──


async def test_the_limit_is_required_and_at_least_one() -> None:
    adapter: Any = make_adapter(KISDomesticAdapter)
    for limit in (0, -1):
        asked = await Asked(adapter).of([END], page_limit=limit)
        assert type(asked.exc) is ValueError
        assert asked.requests == 0
    assert (await Asked(adapter).of([END], page_limit=2)).value == [{"id": "end"}]
    with pytest.raises(TypeError, match="page_limit"):
        await adapter._request_paginated("GET", URL, TR_ID, {}, ROW_KEY)


HISTORY_BEFORE = (
    "output1",
    lambda a: a.get_order_history("20250101", "20250131"),
    "VTSC9215R",
)
PLACES = {**QUERIES, "history_before": HISTORY_BEFORE}
PLACE_LIMITS = {**LIMITS, "history_before": LIMITS["history"]}


@pytest.mark.parametrize("is_paper", [True, False])
@pytest.mark.parametrize("name", PLACES)
async def test_each_domestic_query_knows_its_limit(name: str, is_paper: bool) -> None:
    """끝을 밝히지 않은 쪽은 하나 적으면 값, 같으면 오류다. 밝힌 쪽은 보지 않는다."""
    row_key, call, _ = PLACES[name]
    limit = PLACE_LIMITS[name][is_paper]

    async def ask(count: int, mark: str | None, **keys: str) -> Any:
        def reply(number: int) -> Wire:
            body = {"rt_cd": "0", row_key: [ROW] * count, FK: "SEARCH", NK: "", **keys}
            return Wire(body, mark if number == 1 else "D")

        return await run_wire(KISDomesticAdapter, reply, call, is_paper=is_paper)

    for mark in UNMARKED:
        assert (await ask(limit - 1, mark)).exc is None
        for count in (limit, limit + 1):
            outcome = await ask(count, mark)
            assert type(outcome.exc) is IncompleteListError
            assert f"{FULL} (" in str(outcome.exc)
            assert f"행 {count}건, 최대 {limit}건" in str(outcome.exc)
            assert len(outcome.calls) == 1
    for mark in ("D", "E"):
        outcome = await ask(limit, mark, **{NK: "BACK"})
        assert (outcome.exc, len(outcome.calls)) == (None, 1)
        assert outcome.value
    outcome = await ask(limit, "F", **{NK: "BACK"})
    assert (outcome.exc, len(outcome.calls)) == (None, 2)


@pytest.mark.parametrize("is_paper", [True, False])
@pytest.mark.parametrize("name", PLACES)
async def test_each_domestic_query_reads_only_two_codes_as_nothing(
    name: str, is_paper: bool
) -> None:
    """자리의 모든 꼴과 코드의 모든 짝. 빈 배열은 어느 코드여도 0행이다."""
    row_key, call, _ = PLACES[name]
    wrong = []
    for (slot, value), code in itertools.product(
        [*NO_LIST.items(), ("array", [])], CODES
    ):
        body: dict[str, Any] = {"rt_cd": "0"}
        if value is not ABSENT:
            body[row_key] = value
        if CODES[code][0] is not ABSENT:
            body["msg_cd"] = CODES[code][0]
        outcome = await run_wire(
            KISDomesticAdapter, lambda _, b=body: Wire(b, "D"), call, is_paper=is_paper
        )
        listed = slot == "array" or CODES[code][0] in NOTHING
        ends = type(outcome.exc).__name__
        nothing = "OrderNotFoundError" if name == "status" else "NoneType"
        if ends != (nothing if listed else "IncompleteListError"):
            wrong.append((slot, code, ends))
    assert wrong == []


# ── 스펙의 한계 ──


async def test_the_limits_of_what_can_be_known() -> None:
    """스펙 07의 「연속 조회」의 한계 넷. 모르는 것은 값이 나간다."""
    adapter = make_adapter(KISDomesticAdapter)
    paper = ({"rt_cd": "0", "msg_cd": "70070000"}, "D")
    assert (await Asked(adapter).of([paper])).value == []
    cut = page(_rows(LIMIT - 1), "", "SEARCH", "")
    assert (await Asked(adapter).of([cut])).value == _rows(LIMIT - 1)
    exactly = page(_rows(LIMIT), "", "SEARCH", "")
    assert type((await Asked(adapter).of([exactly])).exc) is IncompleteListError
    ended = page(_rows(LIMIT), "D", "SEARCH", "BACK")
    assert (await Asked(adapter).of([ended])).value == _rows(LIMIT)
