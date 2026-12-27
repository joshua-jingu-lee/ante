"""연속 조회의 공통부를 넓혀도 국내의 요청과 결과가 그대로다 (#3921).

「앞」은 고치기 전의 함수의 사본(``kis_pagination_before``)이고 「뒤」는 제품이다. 같은
가짜 응답으로 태워 돌려준 값, 오류, 요청마다의 인자, 로그를 견준다. 칸은 매개변수로
펴지 않고 표마다 한 테스트 안에서 돈다.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Iterator
from typing import Any

from ante.broker.exceptions import APIError, CircuitOpenError
from ante.broker.kis import KISDomesticAdapter
from tests.unit.kis_pagination_before import (
    BASE_PARAMS,
    FK,
    NK,
    PARAM_FK,
    PARAM_NK,
    ROW_KEY,
    AdapterBefore,
    Outcome,
    Reply,
    Wire,
    make_adapter,
    run_core,
    run_wire,
)

ABSENT = object()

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


def _page(rows: Any, tr_cont: str, front: Any, back: Any) -> tuple[dict[str, Any], str]:
    body: dict[str, Any] = {"rt_cd": "0"}
    for key, value in ((ROW_KEY, rows), (FK, front), (NK, back)):
        if value is not ABSENT:
            body[key] = value
    return body, tr_cont


def _more(number: int, tr_cont: str = "F") -> tuple[dict[str, Any], str]:
    """다음 쪽이 있는 ``number``쪽째."""
    return _page([{"id": number}], tr_cont, f"F-{number}", f"N-{number}")


def shape_cells() -> Iterator[Cell]:
    """한 쪽의 모양의 모든 짝을 첫 쪽과 둘째 쪽에 둔다."""
    for rows, tr_cont, front, back in itertools.product(
        ROWS, TR_CONT, FRONT_KEYS, BACK_KEYS
    ):
        page = _page(ROWS[rows], tr_cont, FRONT_KEYS[front], BACK_KEYS[back])
        yield (1, rows, tr_cont, front, back), [page]
        yield (2, rows, tr_cont, front, back), [_more(1), page]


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
        yield (count, name), [*pages, _page([{"id": "last"}], tr_cont, front, back)]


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
) -> tuple[int, list[Any]]:
    before = make_adapter(AdapterBefore)
    after = make_adapter(KISDomesticAdapter)
    count = 0
    different: list[Any] = []
    for name, replies in cells:
        for base in bases:
            for options in ({}, {"cb_exempt_timeout": True}):
                count += 1
                results = [
                    await run_core(
                        adapter, replies, base_params=BASES[base], options=options
                    )
                    for adapter in (before, after)
                ]
                if results[0].seen() != results[1].seen():
                    different.append((name, base, options))
    return count, different


async def test_every_page_shape_is_the_same_as_before() -> None:
    """행의 자리, 다음 쪽의 표시, 두 연속 키의 모든 짝에서 달라진 칸이 0이다."""
    count, different = await _differences(shape_cells())

    assert count == 9 * 12 * 6 * 6 * 2 * 2
    assert different == []


async def test_every_page_count_and_ending_is_the_same_as_before() -> None:
    """1쪽부터 101쪽까지, 첫 요청의 인자의 다섯 꼴에서 달라진 칸이 0이다."""
    count, different = await _differences(count_cells(), tuple(BASES))

    assert count == 6 * len(ENDINGS) * len(BASES) * 2
    assert different == []


async def test_every_failed_page_is_the_same_as_before() -> None:
    """어느 쪽의 요청이 실패해도 같은 예외가 나가고 그 뒤의 요청이 없다."""
    count, different = await _differences(failure_cells())
    assert count == 5 * len(FAILURES) * 2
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

    assert len(outcome.calls) == len(outcome.value) == 100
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


async def test_public_queries_send_and_return_the_same_as_before() -> None:
    """공개 메서드 다섯이 세션에 보내는 것과 돌려주는 것이 실전과 모의에서 같다."""
    different: list[Any] = []
    logged = 0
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
        if before.seen() != after.seen():
            different.append((method, script, is_paper, threshold))

    assert logged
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
