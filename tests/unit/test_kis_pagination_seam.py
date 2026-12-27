"""연속 조회의 요청과, 온전한 결과가 전과 같다 (#3921, #3933, #3939).

「앞」은 고치기 전의 함수의 사본(``kis_pagination_before``)이고 「뒤」는 제품이다. 같은
가짜 응답으로 태워 돌려준 값, 오류, 요청마다의 인자, 로그를 견준다. 사본이 끝까지 받지
못한 칸(경고를 남겼거나 연속 키의 해석 오류)과 온전하지 않은 쪽을 값으로 낸 칸만
``IncompleteListError``로 바뀐다. 칸은 매개변수로 펴지 않고 표마다 한 테스트 안에서
돈다.

새 인자의 기대는 따로 적지 않고 「앞」의 결과에서 얻는다. 끝의 구조 테스트는 연속 조회를
가리키는 자리와 넘기는 인자의 이름을 닫는다 — 새 조회는 ``SITES``에 제 자리를 더한다.
"""

from __future__ import annotations

import ast
import inspect
import itertools
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from ante.broker.exceptions import APIError, CircuitOpenError, IncompleteListError
from ante.broker.kis import KISBaseAdapter, KISDomesticAdapter
from ante.broker.kis_response import KISPage
from tests.unit.kis_pagination_before import (
    ABSENT,
    ACCOUNT_NO,
    BASE_PARAMS,
    FK,
    NK,
    PARAM_FK,
    PARAM_NK,
    ROW_KEY,
    TR_ID,
    URL,
    AdapterBefore,
    Outcome,
    Reply,
    Wire,
    compare_options,
    could_not_finish,
    left_unsaid,
    make_adapter,
    page,
    run_core,
    run_wire,
)

ROWS: dict[str, Any] = {
    "absent": ABSENT,
    "null": None,
    "empty_list": [],
    "two_rows": [{"id": "a"}, {"id": "b"}],
    "text": "row",
    "object": {"id": "o", "qty": "1"},
    "empty_object": {},
    "zero": 0,
    "int": 7,
}
TR_CONT = ("D", "E", "F", "M", "", "X", "N", "FM", " F", "F ", "f", "m")
FRONT_KEYS: dict[str, Any] = {
    "absent": ABSENT,
    "empty": "",
    "blank": "   ",
    "text": " FRONT-1 ",
    "int": 11,
    "list": ["FRONT-1"],
}
BACK_KEYS: dict[str, Any] = {
    "absent": ABSENT,
    "empty": "",
    "blank": "   ",
    "text": " BACK-2 ",
    "int": 22,
    "list": ["BACK-2"],
}
BASES: dict[str, dict[str, str]] = {
    "full": BASE_PARAMS,
    "empty": {},
    "no_cursor": {"FAKE": "1"},
    "back_only": {PARAM_NK: "", "FAKE": "1"},
    "filled": {PARAM_FK: "OLD-F", PARAM_NK: "OLD-N"},
}

Cell = tuple[Any, list[Reply]]


def _more(number: int, tr_cont: str = "F") -> tuple[dict[str, Any], str]:
    """다음 쪽이 있는 ``number``쪽째."""
    return page([{"id": number}], tr_cont, f"F-{number}", f"N-{number}")


def shape_cells() -> Iterator[Cell]:
    """한 쪽의 모양의 모든 짝을 첫 쪽과 둘째 쪽에 둔다."""
    for rows, tr_cont, front, back in itertools.product(
        ROWS, TR_CONT, FRONT_KEYS, BACK_KEYS
    ):
        one = page(ROWS[rows], tr_cont, FRONT_KEYS[front], BACK_KEYS[back])
        yield (1, rows, tr_cont, front, back), [one]
        yield (2, rows, tr_cont, front, back), [_more(1), one]


ENDINGS: dict[str, tuple[str, Any, Any]] = {
    "last": ("D", "F-Z", "N-Z"),
    "last_without_keys": ("E", ABSENT, ABSENT),
    "more": ("F", "F-Z", "N-Z"),
    "more_m": ("M", "F-Z", "N-Z"),
    "front_only": ("F", "F-Z", ABSENT),
    "back_only": ("M", "", "N-Z"),
    "no_keys": ("F", ABSENT, ABSENT),
    "blank_keys": ("M", " ", ""),
    "front_list": ("F", ["F-Z"], "N-Z"),
    "back_list": ("M", "F-Z", ["N-Z"]),
    "list_on_last": ("D", ["F-Z"], ["N-Z"]),
    "header_absent": ("", "F-Z", "N-Z"),
    "header_spaced": (" F", "F-Z", "N-Z"),
}


def count_cells() -> Iterator[Cell]:
    """쪽의 수와 마지막으로 준비한 쪽의 끝나는 꼴."""
    for count, name in itertools.product((1, 2, 3, 99, 100, 101), ENDINGS):
        tr_cont, front, back = ENDINGS[name]
        pages: list[Reply] = [
            _more(number, "F" if number % 2 else "M") for number in range(1, count)
        ]
        yield (count, name), [*pages, page([{"id": "last"}], tr_cont, front, back)]


FAILURES: dict[str, Callable[[], Exception]] = {
    "api": lambda: APIError("가짜 거부", error_code="FAKE0001", status_code=500),
    "api_retryable": lambda: APIError("가짜 일시 오류", retryable=True),
    "timeout": lambda: TimeoutError("가짜 시간 초과"),
    "circuit_open": lambda: CircuitOpenError("가짜 차단"),
    "malformed": lambda: json.JSONDecodeError("가짜 해석 오류", "", 0),
}


def failure_cells() -> Iterator[Cell]:
    """요청이 오류로 끝나는 쪽의 자리."""
    for at, name in itertools.product((1, 2, 3, 50, 100), FAILURES):
        yield (at, name), [*[_more(n) for n in range(1, at)], FAILURES[name]()]


async def _differences(
    cells: Iterator[Cell],
    bases: tuple[str, ...] = ("full",),
) -> tuple[int, tuple[int, int], list[Any]]:
    """견준 칸의 수, 바뀌는 칸의 수(#3933의 것, #3939의 것), 어긋난 칸."""
    before = make_adapter(AdapterBefore)
    after = make_adapter(KISDomesticAdapter)
    count = stopped = unsaid = 0
    different: list[Any] = []
    for name, replies in cells:
        for base in bases:
            for options in ({}, {"cb_exempt_timeout": True}):
                count += 1
                expected, _, problems = await compare_options(
                    (before, after), replies, options, base_params=BASES[base]
                )
                stopped += could_not_finish(expected, replies)
                unsaid += left_unsaid(expected, replies)
                if problems:
                    different.append((name, base, options, problems))
    return count, (stopped, unsaid), different


async def test_every_page_shape_answers_as_expected() -> None:
    """행의 자리, 다음 쪽의 표시, 두 연속 키의 모든 짝에서 어긋난 칸이 0이다."""
    count, (stopped, unsaid), different = await _differences(shape_cells())

    assert count == 9 * 12 * 6 * 6 * 2 * 2
    readable_rows, no_keys, a_key_not_text = 6, 3 * 3, 6 * 6 - 4 * 4
    assert stopped == readable_rows * 2 * (no_keys + a_key_not_text) * 2 * 2
    going_empty = 2 * 5 * (6 * 6 - no_keys - a_key_not_text)
    ended_without_a_slot = 2 * 4 * 6 * 6
    unmarked = 8 * 6 * (readable_rows * 3 + 4 * 3)
    assert unsaid == (going_empty + ended_without_a_slot + unmarked) * 2 * 2
    assert different == []


async def test_every_page_count_and_ending_answers_as_expected() -> None:
    """1쪽부터 101쪽까지, 첫 요청의 인자의 다섯 꼴에서 어긋난 칸이 0이다."""
    count, (stopped, unsaid), different = await _differences(
        count_cells(), tuple(BASES)
    )

    assert count == 6 * len(ENDINGS) * len(BASES) * 2
    stuck, going_at_100, all_at_101 = 5 * 4, 4, len(ENDINGS)
    assert stopped == (stuck + going_at_100 + all_at_101) * len(BASES) * 2
    assert unsaid == 5 * len(("header_absent", "header_spaced")) * len(BASES) * 2
    assert different == []


async def test_every_failed_page_is_the_same_as_before() -> None:
    """어느 쪽의 요청이 실패해도 같은 예외가 나가고 그 뒤의 요청이 없다."""
    count, changed, different = await _differences(failure_cells())
    assert count == 5 * len(FAILURES) * 2
    assert changed == (0, 0)
    assert different == []

    after = make_adapter(KISDomesticAdapter)
    for (at, _), replies in failure_cells():
        outcome = await run_core(after, replies)
        assert outcome.extra["same_exception"]
        assert len(outcome.calls) == at


async def test_a_query_reads_at_most_a_hundred_pages_and_sends_the_keys_back() -> None:
    """스펙의 값을 그대로 단언한다: ``F``와 ``M``, 두 키, 머리말 ``N``, 100쪽."""
    after = make_adapter(KISDomesticAdapter)
    outcome = await run_core(after, [_more(n) for n in range(1, 150)])

    assert type(outcome.exc) is IncompleteListError
    assert len(outcome.calls) == len(outcome.exc.received) == 100
    sent = [dict(kwargs) for _, kwargs in outcome.calls]
    assert [call["cont_header"] for call in sent] == ["", *["N"] * 99]
    assert [call["params"][PARAM_FK] for call in sent[1:]] == [
        f"F-{n}" for n in range(1, 100)
    ]
    assert [call["params"][PARAM_NK] for call in sent[1:]] == [
        f"N-{n}" for n in range(1, 100)
    ]
    continued = {
        mark
        for mark in TR_CONT
        if len((await run_core(after, [_more(1, mark)])).calls) == 2
    }
    assert continued == {"F", "M"}


# ── 공개 메서드, 세션의 층 ─────────────────────────────────────

METHODS: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "positions": ("output1", lambda a: a.get_positions()),
    "account_positions": ("output1", lambda a: a.get_account_positions()),
    "pending": ("output", lambda a: a.get_pending_orders()),
    "status": ("output", lambda a: a.get_order_status("0002")),
    "history": ("output1", lambda a: a.get_order_history()),
    "history_before": (
        "output1",
        lambda a: a.get_order_history("20250101", "20250131"),
    ),
}


def _wire_row(number: int) -> dict[str, Any]:
    return {
        "pdno": f"{number:06d}",
        "prdt_name": "가짜종목",
        "hldg_qty": "10",
        "pchs_avg_pric": "48000",
        "odno": f"{number:04d}",
        "ord_dt": "20260528",
        "sll_buy_dvsn_cd": "02",
        "ord_qty": "10",
        "tot_ccld_qty": "4",
        "tot_ccld_amt": "192000",
        "rmn_qty": "6",
        "ord_unpr": "48000",
        "ord_stat_cd": "20",
    }


def _wire_page(row_key: str, number: int, tr_cont: str | None, **body: Any) -> Wire:
    return Wire(
        {
            "rt_cd": "0",
            row_key: [_wire_row(number)],
            FK: f"F-{number} ",
            NK: f"N-{number} ",
            **body,
        },
        tr_cont,
    )


Script = Callable[[str, int], Wire | Exception]

_REJECTED = {"rt_cd": "1", "msg_cd": "FAKE0001", "msg1": "가짜 거부"}


def _then(*steps: Callable[[str, int], Wire | Exception]) -> Script:
    return lambda key, number: steps[min(number, len(steps)) - 1](key, number)


def _ok(tr_cont: str | None, **body: Any) -> Script:
    return lambda key, number: _wire_page(key, number, tr_cont, **body)


def _rows(rows: Any) -> Script:
    return lambda key, number: _wire_page(key, number, "D", **{key: rows})


def _no_rows(key: str, number: int) -> Wire:
    return Wire({"rt_cd": "0"}, None)


def _timeout(key: str, number: int) -> Exception:
    return TimeoutError()


WIRE_SCRIPTS: dict[str, Script] = {
    "one_page": _ok("D"),
    "two_pages": _then(_ok("F"), _ok("D")),
    "three_pages": _then(_ok("F"), _ok("M"), _ok("E")),
    "no_rows": _rows([]),
    "no_row_key": _no_rows,
    "null_rows": _rows(None),
    "object_row": _rows(_wire_row(2)),
    "header_absent": _ok(None),
    "header_spaced": _ok(" F"),
    "keys_absent": _ok("F", **{FK: "", NK: ""}),
    "front_only": _then(_ok("F", **{NK: ""}), _ok("D")),
    "back_only": _then(_ok("M", **{FK: ""}), _ok("D")),
    "key_is_a_list": _ok("F", **{FK: ["F-1"]}),
    "keys_absent_on_second": _then(_ok("F"), _ok("M", **{FK: "", NK: ""})),
    "http_403": lambda key, number: Wire({}, None, 403),
    "http_500": lambda key, number: Wire({}, None, 500),
    "http_500_on_second_then_ok": _then(
        _ok("F"), lambda key, number: Wire({}, None, 500), _ok("D")
    ),
    "rejected_on_second": _then(_ok("F"), lambda key, number: Wire(_REJECTED)),
    "timeout": _timeout,
    "timeout_on_second": _then(_ok("F"), _timeout),
    "timeout_once": _then(_timeout, _ok("D")),
    "max_pages": _ok("F"),
}


UNFINISHED_SCRIPTS = {
    "keys_absent",
    "key_is_a_list",
    "keys_absent_on_second",
    "max_pages",
}
"끝까지 받지 못하는 각본."
UNSAID_SCRIPTS = {"no_row_key", "null_rows", "header_absent", "header_spaced"}
"온전하다고 밝히지 않은 응답의 각본(#3939)."


async def test_public_queries_send_and_return_the_same_as_before() -> None:
    """공개 메서드 다섯의 요청과, 끝까지 받은 결과가 실전과 모의에서 전과 같다."""
    different: list[Any] = []
    logged = stopped = unsaid = 0
    for method, script, is_paper, threshold in itertools.product(
        METHODS, WIRE_SCRIPTS, (True, False), (5, 2)
    ):
        if script == "max_pages" and threshold == 2:
            continue
        row_key, call = METHODS[method]
        reply = WIRE_SCRIPTS[script]

        def replies(
            number: int, reply: Script = reply, row_key: str = row_key
        ) -> Wire | Exception:
            return reply(row_key, number)

        config = {"circuit_breaker.failure_threshold": threshold}
        before, after = [
            await run_wire(cls, replies, call, is_paper=is_paper, **config)
            for cls in (AdapterBefore, KISDomesticAdapter)
        ]
        assert before.calls
        assert before.extra["rate_limit_waits"] == len(before.calls)
        logged += bool(before.logs)
        if script not in UNFINISHED_SCRIPTS | UNSAID_SCRIPTS:
            if before.seen() != after.seen():
                different.append((method, script, is_paper, threshold))
            continue
        stopped += script in UNFINISHED_SCRIPTS
        unsaid += script in UNSAID_SCRIPTS
        if (
            type(after.exc) is not IncompleteListError
            or after.value is not None
            or after.logs
            or repr((after.calls, after.extra)) != repr((before.calls, before.extra))
        ):
            different.append((method, script, is_paper, threshold))

    assert logged
    assert stopped == len(METHODS) * (3 * 4 + 2)
    assert unsaid == len(METHODS) * 4 * 4
    assert different == []


async def test_the_scripts_of_the_session_layer_reach_what_they_name() -> None:
    """세션의 층의 칸이 이름대로 이어 받고, 최대 쪽에 닿고, 차단기를 연다."""

    async def run(name: str, method: str = "positions", **config: Any) -> Outcome:
        row_key, call = METHODS[method]
        return await run_wire(
            KISDomesticAdapter,
            lambda number: WIRE_SCRIPTS[name](row_key, number),
            call,
            is_paper=True,
            **config,
        )

    assert [row["symbol"] for row in (await run("three_pages")).value] == [
        "000001",
        "000002",
        "000003",
    ]
    assert len((await run("max_pages")).calls) == 100
    assert (await run("timeout")).extra["failures"] == 3
    assert (await run("timeout", "history")).extra["failures"] == 0
    opened = await run("timeout", **{"circuit_breaker.failure_threshold": 2})
    assert opened.extra["breaker"] != (await run("one_page")).extra["breaker"]


# ── 새 인자 ────────────────────────────────────────────────────


def _adapters() -> tuple[KISDomesticAdapter, KISDomesticAdapter]:
    return make_adapter(AdapterBefore), make_adapter(KISDomesticAdapter)


def _all_cells() -> Iterator[Cell]:
    return itertools.chain(shape_cells(), count_cells(), failure_cells())


async def test_the_overseas_key_names_page_like_the_domestic_ones() -> None:
    """``200``의 이름으로 태운 결과는 이름을 되돌리면 ``100``의 결과와 같다."""
    adapters = _adapters()
    wrong = [
        (name, problems)
        for name, replies in _all_cells()
        if (
            problems := (
                await compare_options(adapters, replies, {"cursor_suffix": "200"})
            )[2]
        )
    ]
    assert wrong == []


async def test_a_response_with_the_other_key_names_has_no_keys() -> None:
    """부른 접미사와 다른 이름의 키만 온 응답은 키가 없는 응답과 같다."""
    after = make_adapter(KISDomesticAdapter)
    expected = await run_core(after, [page([{"id": 1}], "F", ABSENT, ABSENT)])
    assert type(expected.exc) is IncompleteListError
    body = {"rt_cd": "0", ROW_KEY: [{"id": 1}]}
    for suffix, other in (("200", "100"), ("100", "200")):
        crossed = {**body, f"ctx_area_fk{other}": "F", f"ctx_area_nk{other}": "N"}
        actual = await run_core(
            after, [(crossed, "F")], options={"cursor_suffix": suffix}
        )
        assert actual.seen() == expected.seen()


async def test_the_second_overseas_request_carries_the_overseas_keys() -> None:
    """둘째 쪽의 요청에 첫 쪽의 ``200``의 키의 값이 실리고 ``100``의 키는 없다."""
    first = {
        "rt_cd": "0",
        "output1": [{"id": 1}],
        "ctx_area_fk200": " FRONT-1 ",
        "ctx_area_nk200": "BACK-1  ",
    }
    second = {"rt_cd": "0", "output1": [{"id": 2}]}
    outcome = await run_core(
        make_adapter(KISDomesticAdapter),
        [(first, "F"), (second, "D")],
        base_params={"FAKE": "1", "CTX_AREA_FK200": "", "CTX_AREA_NK200": ""},
        options={"cursor_suffix": "200"},
    )

    assert outcome.value == [{"id": 1}, {"id": 2}]
    sent = [dict(kwargs) for _, kwargs in outcome.calls]
    assert [(call["params"], call["cont_header"]) for call in sent] == [
        ({"FAKE": "1", "CTX_AREA_FK200": "", "CTX_AREA_NK200": ""}, ""),
        (
            {"FAKE": "1", "CTX_AREA_FK200": "FRONT-1", "CTX_AREA_NK200": "BACK-1"},
            "N",
        ),
    ]
    assert outcome.logs == []


async def test_the_wrong_suffix_stops_after_one_page() -> None:
    """``200``으로 불렀는데 ``100``의 키만 오면 한 쪽 뒤에 오류다."""
    body = {
        "rt_cd": "0",
        "output1": [{"id": 1}],
        "ctx_area_fk100": "FRONT-1",
        "ctx_area_nk100": "BACK-1",
    }
    after = make_adapter(KISDomesticAdapter)
    outcome = await run_core(after, [(body, "F")], options={"cursor_suffix": "200"})
    assert type(outcome.exc) is IncompleteListError
    assert outcome.value is None
    assert len(outcome.calls) == 1
    assert outcome.logs == []


async def test_a_query_never_returns_a_list_it_could_not_finish() -> None:
    """끝까지 받지 못했거나 온전하지 않은 칸은 모두 오류이고, 나머지는 결과가 같다.

    응답이 ``F``나 ``M``으로 다음 쪽이 있다고 밝혔는데 이어 받지 못한 칸 가운데 값이
    나가는 것이 0이다. 요청의 수는 모든 칸에서 사본과 같다.
    """
    adapters = _adapters()
    wrong: list[Any] = []
    leaked: list[Any] = []
    stopped = finished = 0
    for name, replies in _all_cells():
        _, actual, problems = await compare_options(adapters, replies, {})
        if problems:
            wrong.append((name, problems))
        if actual.exc is not None:
            stopped += 1
            continue
        finished += 1
        last = replies[len(actual.calls) - 1 : len(actual.calls)]
        if last and not isinstance(last[0], Exception) and last[0][1] in ("F", "M"):
            leaked.append(name)

    assert stopped and finished
    assert wrong == []
    assert leaked == []


async def test_a_query_with_no_rows_at_all_still_ends_in_an_error() -> None:
    """100쪽이 모두 0행이고 100쪽째에도 다음 쪽이 있으면 빈 목록이 아니라 오류다."""
    after = make_adapter(KISDomesticAdapter)
    empty: list[Reply] = [page([], "F", f"F-{n}", f"N-{n}") for n in range(1, 101)]
    outcome = await run_core(after, empty)

    assert type(outcome.exc) is IncompleteListError
    assert outcome.value is None
    assert len(outcome.calls) == 100


async def test_a_key_that_is_not_text_on_the_last_page_says_so() -> None:
    """100쪽째의 연속 키가 문자열이 아닌 참인 값이면 까닭은 최대 쪽이 아니라 키다."""
    after = make_adapter(KISDomesticAdapter)
    before_last: list[Reply] = [_more(n) for n in range(1, 100)]
    for front, back in ((["F"], "N"), ("F", 7), ("", {"k": "v"})):
        outcome = await run_core(
            after,
            [*before_last, page([{"id": 100}], "F", front, back)],
        )
        assert type(outcome.exc) is IncompleteListError
        assert "연속 키가 문자열이 아니다" in str(outcome.exc)
        assert outcome.value is None
        assert len(outcome.calls) == 100
        assert outcome.logs == []


async def test_a_query_tells_what_is_not_whole_from_what_it_cannot_see() -> None:
    """표시가 없거나 모르는 글자면 뒤의 키나 꽉 찬 쪽만 안다. 나머지는 값이 나간다."""
    after = make_adapter(KISDomesticAdapter)
    limit = {"page_limit": 2}
    for mark in ("", "X", " F", "F ", "f", "m"):
        outcome = await run_core(after, [_more(1, mark), _more(2, "D")])
        assert type(outcome.exc) is IncompleteListError
        assert outcome.exc.received == [{"id": 1}]
        assert len(outcome.calls) == 1
        full, cut = [page([{"id": 1}] * n, mark, "F-1", ABSENT) for n in (2, 1)]
        outcome = await run_core(after, [full], options=limit)
        assert type(outcome.exc) is IncompleteListError
        assert (await run_core(after, [cut], options=limit)).value == [{"id": 1}]
    for rows in (ABSENT, None):
        body, mark = page(rows, "D", ABSENT, ABSENT)
        outcome = await run_core(after, [(body, mark)])
        assert type(outcome.exc) is IncompleteListError
        said = {**body, "msg_cd": "70070000"}
        assert (await run_core(after, [(said, mark)])).value == []
    ended = page([{"id": 1}] * 2, "D", "F-1", "N-1")
    assert len((await run_core(after, [ended], options=limit)).value) == 2


async def test_the_error_names_no_key_and_is_not_retried() -> None:
    """오류의 글에 연속 키와 계좌번호가 없고, 재시도와 차단기의 기록이 없다."""
    marker = "SECRET-KEY"
    keys = {FK: f"{marker}{ACCOUNT_NO}", NK: f"{marker}{ACCOUNT_NO}"}
    scripts: dict[str, tuple[Script, int]] = {
        "연속 키가 없다": (_then(_ok("F", **keys), _ok("M", **{FK: "", NK: " "})), 2),
        "최대 쪽": (_ok("F", **keys), 100),
    }
    for reason, (script, pages) in scripts.items():
        outcome = await run_wire(
            KISDomesticAdapter,
            lambda number, script=script: script(ROW_KEY, number),
            lambda adapter: adapter._request_paginated(
                "GET", URL, TR_ID, adapter._balance_params(), ROW_KEY, page_limit=20
            ),
            is_paper=True,
        )
        exc = outcome.exc
        assert type(exc) is IncompleteListError
        assert exc.code == "BROKER_API_ERROR"
        assert (exc.retryable, exc.error_code, exc.status_code) == (False, "", 0)
        text = str(exc)
        assert reason in text and TR_ID in text and str(pages) in text
        assert marker not in text and ACCOUNT_NO[:8] not in text
        assert len(outcome.calls) == outcome.extra["rate_limit_waits"] == pages
        assert outcome.extra["failures"] == 0
        assert outcome.logs == []


async def test_only_a_filled_object_becomes_one_row() -> None:
    """``object_row``에서 채워진 객체만 한 행이고 빈 객체는 행의 자리가 없는 것이다."""
    adapters = _adapters()
    wrong = [
        (name, problems)
        for name, replies in shape_cells()
        if (
            problems := (
                await compare_options(adapters, replies, {"object_row": True})
            )[2]
        )
    ]
    assert wrong == []

    after = adapters[1]
    row = {"id": "o"}
    pages: list[Reply] = [page(row, "F", "F-1", "N-1"), page(row, "D", "", "")]
    assert (await run_core(after, pages, options={"object_row": True})).value == [
        row,
        row,
    ]
    empty: list[Reply] = [page({}, "D", "", "")]
    outcome = await run_core(after, empty, options={"object_row": True})
    assert type(outcome.exc) is IncompleteListError
    assert (await run_core(after, pages)).error is not None


async def test_the_options_do_not_change_each_other() -> None:
    """두 인자의 네 짝이 첫 요청의 인자의 다섯 꼴에서 모두 기대와 같다."""
    adapters = _adapters()
    wrong: list[Any] = []
    cells = [cell for cell in count_cells() if cell[0][0] in (1, 2, 100)]
    for (name, replies), base, suffix, object_row in itertools.product(
        [*cells, ((0, "object"), [page({"id": 1}, "M", ABSENT, ABSENT)])],
        BASES,
        ("100", "200"),
        (False, True),
    ):
        options = {
            "cursor_suffix": suffix,
            "object_row": object_row,
        }
        problems = (
            await compare_options(adapters, replies, options, base_params=BASES[base])
        )[2]
        if problems:
            wrong.append((name, base, options, problems))
    assert wrong == []


# ── 구조 ───────────────────────────────────────────────────────

SRC = Path(__file__).resolve().parents[2] / "src" / "ante"
KIS = "broker/kis.py"
OVERSEAS = "broker/kis_overseas.py"
RESPONSE = "broker/kis_response.py"
FETCH = "_request_paginated"
NEW_OPTIONS = {"cursor_suffix", "object_row", "counted_as"}
COUNT_NAMES = Counter(
    {
        (OVERSEAS, "KISOverseasAdapter._open_orders", "OPEN_ORDERS_LIST"): 1,
        (OVERSEAS, "KISOverseasAdapter._fills", "counted_as"): 1,
        (OVERSEAS, "KISOverseasAdapter._get_all", "counted_as"): 1,
    }
)
"셈의 이름을 넘기는 자리와 그 식. 정하는 자리는 모의투자의 미체결 하나다."
PAGE_MENTIONS = 7
"``KISPage`` 를 가리키는 자리의 수(정의, 가져오기, 만들기, 판정과 글의 형)."

SITES: dict[tuple[str, str], frozenset[str]] = {
    (KIS, "KISDomesticAdapter._holdings"): frozenset({"row_key", "page_limit"}),
    (KIS, "KISDomesticAdapter.get_order_status"): frozenset({"row_key", "page_limit"}),
    (KIS, "KISDomesticAdapter.get_pending_orders"): frozenset(
        {"row_key", "page_limit"}
    ),
    (KIS, "KISDomesticAdapter.get_order_history"): frozenset(
        {"row_key", "page_limit", "cb_exempt_timeout"}
    ),
    (OVERSEAS, "KISOverseasAdapter._get_all"): frozenset(
        {
            "row_key",
            "page_limit",
            "cb_exempt_timeout",
            "cursor_suffix",
            "object_row",
            "counted_as",
        }
    ),
}
OVERSEAS_VALUES = {
    "row_key": "row_key",
    "page_limit": "limit",
    "cb_exempt_timeout": "cb_exempt_timeout",
    "cursor_suffix": "'200'",
    "object_row": "True",
    "counted_as": "counted_as",
}
OVERSEAS_LIMIT = (
    "limit = query.paper_page_limit if self.is_paper else query.live_page_limit"
)
"""해외의 자리가 넘기는 값의 식. 최대 건수는 조회의 표의 행에서만 온다.

행마다의 수는 ``contracts/test_overseas_adapter_sites`` 가 견준다."""
PAGE_LIMITS: dict[tuple[str, str], tuple[int, int]] = {
    (KIS, "KISDomesticAdapter._holdings"): (50, 20),
    (KIS, "KISDomesticAdapter.get_order_status"): (50, 50),
    (KIS, "KISDomesticAdapter.get_pending_orders"): (50, 50),
    (KIS, "KISDomesticAdapter.get_order_history"): (100, 15),
}
"자리마다 한 쪽의 최대 건수(실전, 모의투자). 스펙 broker-adapter/08의 표다."
FETCH_ARGUMENTS = [
    "self",
    "method",
    "url",
    "tr_id",
    "base_params",
    "row_key",
    "page_limit",
    "cb_exempt_timeout",
    "cursor_suffix",
    "object_row",
    "counted_as",
]
"연속 조회의 인자의 닫힌 목록. 온전함의 판정을 끄는 것이 없다."


def _sources() -> dict[str, str]:
    return {
        path.relative_to(SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SRC.rglob("*.py"))
    }


def _functions(tree: ast.Module) -> dict[str, ast.AST]:
    """모듈의 함수와 클래스의 메서드(안쪽의 함수는 바깥의 것에 든다)."""
    found: dict[str, ast.AST] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    found[f"{node.name}.{item.name}"] = item
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = node
    return found


def _mentions(tree: ast.AST, name: str) -> int:
    """이름을 가리키는 자리의 수(정의, 속성, 이름, 가져오기, 글자)."""
    return sum(
        getattr(node, "attr", None) == name
        or getattr(node, "id", None) == name
        or (isinstance(node, ast.alias) and name in (node.name, node.asname))
        or (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == name
        )
        or (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and name in node.value
        )
        for node in ast.walk(tree)
    )


def _calls(tree: ast.AST, *names: str) -> list[ast.Call]:
    """``….<이름들>(…)`` 꼴의 호출."""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).split(".")[-len(names) :] == list(names)
    ]


def _literals(function: ast.AST) -> list[str]:
    """접미사까지 박힌 연속 키의 글자(독스트링은 뺀다)."""
    doc = ast.get_docstring(function, clean=False)  # type: ignore[arg-type]
    return [
        node.value
        for node in ast.walk(function)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value != doc
        and re.search(r"ctx_area_[fn]k\d", node.value, re.IGNORECASE)
    ]


def _numbers(tree: ast.Module) -> dict[str, int]:
    """모듈에 적은 정수의 상수(여럿을 한 줄에 적은 것도)."""
    found: dict[str, int] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(
            node.targets[0], ast.Tuple
        ):
            continue
        names = [ast.unparse(name) for name in node.targets[0].elts]
        found |= dict(zip(names, ast.literal_eval(node.value), strict=True))
    return found


def _limits(tree: ast.Module, call: ast.Call) -> tuple[int, int] | None:
    """호출이 넘기는 최대 건수(실전, 모의투자). 모의 여부로 고르는 꼴만 읽는다."""
    given = {keyword.arg: keyword.value for keyword in call.keywords}.get("page_limit")
    if not isinstance(given, ast.IfExp) or ast.unparse(given.test) != "self.is_paper":
        return None
    numbers = _numbers(tree)
    live, paper = ast.unparse(given.orelse), ast.unparse(given.body)
    return (numbers[live], numbers[paper])


def _slot_reads(path: str, tree: ast.Module) -> list[str]:
    """목록의 행의 자리를 읽는 함수(응답 모델의 한 번에 끝나는 조회는 뺀다)."""
    names = {"row_key", "'output'", "'output1'"} if path == KIS else {"row_key"}
    return [
        where
        for where, function in _functions(tree).items()
        for call in _calls(function, "get")
        if call.args and ast.unparse(call.args[0]) in names
    ]


def _count_names(sources: dict[str, str]) -> Counter[tuple[str, str, str]]:
    """셈의 이름을 이름 붙은 인자로 넘기는 (파일, 함수, 식)."""
    return Counter(
        (path, where, ast.unparse(keyword.value))
        for path, source in sources.items()
        if "counted_as" in source
        for where, function in _functions(ast.parse(source)).items()
        for keyword in ast.walk(function)
        if isinstance(keyword, ast.keyword) and keyword.arg == "counted_as"
    )


def _violations(sources: dict[str, str]) -> list[str]:
    """연속 조회의 자리와 인자의 규칙을 어긴 것."""
    found: list[str] = []
    seen: Counter[tuple[str, str]] = Counter()
    mentions = pages = 0
    readers: list[tuple[str, ast.Call]] = []
    slots: list[str] = []
    for path, source in sources.items():
        if FETCH not in source and "KISPage" not in source:
            continue
        tree = ast.parse(source)
        mentions += _mentions(tree, FETCH)
        pages += _mentions(tree, "KISPage")
        slots += _slot_reads(path, tree)
        for where, function in _functions(tree).items():
            for call in _calls(function, FETCH):
                site = (path, where)
                seen[site] += 1
                names = {keyword.arg for keyword in call.keywords}
                if None in names or any(isinstance(a, ast.Starred) for a in call.args):
                    found.append(f"{site}: 인자를 풀어 넘긴다")
                elif names != SITES.get(site):
                    found.append(f"{site}: 인자의 이름이 다르다")
                elif site not in PAGE_LIMITS:
                    given = {k.arg: ast.unparse(k.value) for k in call.keywords}
                    limits = [
                        ast.unparse(node)
                        for node in ast.walk(function)
                        if isinstance(node, ast.Assign)
                        and ast.unparse(node.targets[0]) == "limit"
                    ]
                    if given != OVERSEAS_VALUES or limits != [OVERSEAS_LIMIT]:
                        found.append(f"{site}: 해외의 인자의 값이 다르다")
                elif _limits(tree, call) != PAGE_LIMITS[site]:
                    found.append(f"{site}: 한 쪽의 최대 건수가 다르다")
            readers += [(where, c) for c in _calls(function, "KISPage", "from_body")]
            if where == f"KISBaseAdapter.{FETCH}":
                assert isinstance(function, ast.AsyncFunctionDef)
                given = function.args
                if [a.arg for a in (*given.args, *given.kwonlyargs)] != FETCH_ARGUMENTS:
                    found.append("연속 조회의 인자가 다르다")
                if given.kw_defaults[0] is not None or given.kwarg or given.vararg:
                    found.append("최대 건수를 빠뜨릴 수 있다")
            if where in (f"KISBaseAdapter.{FETCH}", "KISPage.from_body"):
                found += [f"{where}: 박힌 글자 {t}" for t in _literals(function)]
    if _count_names(sources) != COUNT_NAMES:
        found.append("셈의 이름을 넘기는 자리가 다르다")
    if seen != Counter(dict.fromkeys(SITES, 1)):
        found.append("부르는 자리가 표와 다르다")
    if mentions != 1 + len(SITES):
        found.append("정의와 표의 호출이 아닌 자리가 이 이름을 가리킨다")
    if [where for where, _ in readers] != [f"KISBaseAdapter.{FETCH}"]:
        found.append("쪽의 모델을 만드는 자리가 다르다")
    elif {k.arg for k in readers[0][1].keywords} != {"cursor_suffix", "object_row"}:
        found.append("쪽의 모델에 넘기는 인자가 다르다")
    if slots != ["KISPage.from_body"]:
        found.append("행의 자리를 읽는 자리가 다르다")
    if pages != PAGE_MENTIONS:
        found.append("쪽의 모델을 가리키는 자리의 수가 다르다")
    return found


def test_the_queries_that_page_are_a_closed_list() -> None:
    """국내의 네 자리와 해외의 하나다. 새 인자는 해외만 넘기고, 풀어 넘기지 않는다."""
    assert [path for (path, _), names in SITES.items() if names & NEW_OPTIONS] == [
        OVERSEAS
    ]
    assert SITES.keys() - PAGE_LIMITS.keys() == {
        (OVERSEAS, "KISOverseasAdapter._get_all")
    }
    assert _violations(_sources()) == []


def test_the_defaults_are_the_domestic_behavior_and_live_in_one_place() -> None:
    """기본값은 연속 조회 한 곳에만 있고 쪽의 모델은 두 인자를 요구한다."""
    fetch = inspect.signature(KISBaseAdapter._request_paginated).parameters
    assert {name: (fetch[name].default, fetch[name].kind) for name in NEW_OPTIONS} == {
        "cursor_suffix": ("100", inspect.Parameter.KEYWORD_ONLY),
        "object_row": (False, inspect.Parameter.KEYWORD_ONLY),
        "counted_as": ("", inspect.Parameter.KEYWORD_ONLY),
    }
    assert list(fetch) == FETCH_ARGUMENTS
    limit = fetch["page_limit"]
    assert (limit.default, limit.kind) == (
        inspect.Parameter.empty,
        inspect.Parameter.KEYWORD_ONLY,
    )
    read = inspect.signature(KISPage.from_body).parameters
    for name in ("cursor_suffix", "object_row"):
        assert read[name].default is inspect.Parameter.empty
        assert read[name].kind is inspect.Parameter.KEYWORD_ONLY


_HOLDINGS_CALL = (
    '                self._balance_params() | {"INQR_DVSN": "02"},\n'
    '                row_key="output1"'
)
_HOLDINGS_LIMIT = (
    ",\n                page_limit=_BALANCE_PAGE_LIMIT_PAPER\n"
    "                if self.is_paper\n                else _BALANCE_PAGE_LIMIT_LIVE"
)
_FETCH_LIMIT = "        page_limit: int,\n"
_BALANCE = "_BALANCE_PAGE_LIMIT_PAPER, _BALANCE_PAGE_LIMIT_LIVE = 20, 50"
_CONTROLS: dict[str, tuple[str, str, str]] = {
    "국내의 자리가 새 인자를 넘긴다": (
        KIS,
        _HOLDINGS_CALL,
        f"{_HOLDINGS_CALL}, object_row=True",
    ),
    "인자를 풀어 넘긴다": (KIS, _HOLDINGS_CALL, f"{_HOLDINGS_CALL}, **options"),
    "부르지 않고 가리킨다": (
        KIS,
        "    async def _holdings(self)",
        "    fetch = KISBaseAdapter._request_paginated\n\n"
        "    async def _holdings(self)",
    ),
    "글자로 가리킨다": (
        KIS,
        "    async def _holdings(self)",
        '    fetch = "_request_paginated"\n\n    async def _holdings(self)',
    ),
    "새 자리가 부른다": (
        KIS,
        "    async def _holdings(self)",
        "    async def _more(self) -> object:\n"
        '        return await self._request_paginated("", "", "", {}, row_key="")\n\n'
        "    async def _holdings(self)",
    ),
    "요청의 이름을 박는다": (
        KIS,
        'params[f"CTX_AREA_FK{cursor_suffix}"]',
        'params["CTX_AREA_FK100"]',
    ),
    "응답의 이름을 박는다": (
        RESPONSE,
        'f"ctx_area_nk{cursor_suffix}"',
        '"ctx_area_nk100"',
    ),
    "값을 바꾼다": (KIS, _BALANCE, _BALANCE.replace("20, 50", "50, 50")),
    "실전과 모의투자를 바꾼다": (KIS, _BALANCE, _BALANCE.replace("20, 50", "50, 20")),
    "최대 건수를 빼먹는다": (KIS, _HOLDINGS_LIMIT, ""),
    "최대 건수를 풀어 넘긴다": (KIS, _HOLDINGS_LIMIT, ", **self._limits"),
    "최대 건수를 수로 넘긴다": (KIS, _HOLDINGS_LIMIT, ", page_limit=50"),
    "최대 건수의 기본값": (KIS, _FETCH_LIMIT, "        page_limit: int = 100,\n"),
    "판정을 끄는 인자": (
        KIS,
        _FETCH_LIMIT,
        f"{_FETCH_LIMIT}        whole: bool = True,\n",
    ),
    "다른 자리에서 행의 자리를 읽는다": (
        KIS,
        "            rows.extend(page_body.rows)\n",
        "            rows.extend(body.get(row_key) or [])\n",
    ),
    "국내의 자리가 행의 자리를 읽는다": (
        KIS,
        "        return self._read_holdings(rows)\n",
        '        return self._read_holdings(self._last.get("output1") or [])\n',
    ),
    "해외의 접미사를 바꾼다": (
        OVERSEAS,
        'cursor_suffix="200"',
        'cursor_suffix="100"',
    ),
    "해외가 객체를 행으로 받지 않는다": (
        OVERSEAS,
        "object_row=True",
        "object_row=False",
    ),
    "해외가 최대 건수를 수로 넘긴다": (
        OVERSEAS,
        "page_limit=limit",
        "page_limit=100",
    ),
    "해외의 최대 건수가 환경을 바꿔 고른다": (
        OVERSEAS,
        "query.paper_page_limit if self.is_paper else query.live_page_limit",
        "query.live_page_limit if self.is_paper else query.paper_page_limit",
    ),
    "국내의 자리가 셈의 이름을 넘긴다": (
        KIS,
        _HOLDINGS_CALL,
        f'{_HOLDINGS_CALL}, counted_as="inquire-balance"',
    ),
    "모의투자의 미체결이 셈의 이름을 넘기지 않는다": (
        OVERSEAS,
        ", counted_as=OPEN_ORDERS_LIST",
        "",
    ),
    "체결 내역이 셈의 이름을 넘긴다": (
        OVERSEAS,
        "self._fills(start, end, ",
        "self._fills(start, end, counted_as=OPEN_ORDERS_LIST, ",
    ),
    "객체의 선택을 넘기지 않는다": (KIS, ", object_row=object_row", ""),
}


@pytest.mark.parametrize("name", _CONTROLS)
def test_control_a_broken_source_is_caught(name: str) -> None:
    """소스의 사본을 한 자리만 고치면 구조 테스트가 잡는다."""
    path, old, new = _CONTROLS[name]
    sources = _sources()
    assert sources[path].count(old) == 1
    sources[path] = sources[path].replace(old, new)
    assert _violations(sources)
