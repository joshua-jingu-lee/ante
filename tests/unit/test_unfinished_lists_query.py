"""목록을 끝까지 받지 못한 조회의 오류와 그 글 (#3933, 스펙 broker-adapter/07).

요청의 수와 끝까지 받은 조회의 전후 비교는 ``test_kis_pagination_seam`` 에 있다.
"""

from __future__ import annotations

import itertools
import json
from typing import Any

import pytest

from ante.broker import exceptions
from ante.broker.kis import KISDomesticAdapter
from ante.contracts.helpers import error_spec_for_exception
from tests.unit.kis_pagination_before import FK, NK, TR_ID, Outcome, Wire, run_wire

SECRET = "KEY-VALUE"
STATES: dict[str, list[Any]] = {
    "있음": [f"{SECRET} "],
    "없음": ["", "   ", None, 0, []],
    "문자열 아님": [[SECRET], 7, {SECRET: 1}, True],
}
QUERIES = {
    "positions": ("output1", lambda a: a.get_positions(), "VTTC8434R"),
    "account_positions": (
        "output1",
        lambda a: a.get_account_positions(),
        "VTTC8434R",
    ),
    "pending": ("output", lambda a: a.get_pending_orders(), "VTTC8036R"),
    "status": ("output", lambda a: a.get_order_status("0001"), "VTTC8036R"),
    "history": ("output1", lambda a: a.get_order_history(), "VTTC0081R"),
}
ROW = {
    "pdno": "005930",
    "hldg_qty": "3",
    "odno": "0001",
    "ord_dt": "20260529",
    "ord_qty": "10",
    "tot_ccld_qty": "4",
    "tot_ccld_amt": "4000",
    "sll_buy_dvsn_cd": "02",
}


async def ask(name: str, mark: str, front: Any, back: Any, rows: Any = None) -> Outcome:
    """모든 쪽이 같은 표시와 키를 갖는 조회."""
    row_key, call, _ = QUERIES[name]
    given = [ROW] if rows is None else rows
    body = {"rt_cd": "0", row_key: given, FK: front, NK: back}
    return await run_wire(
        KISDomesticAdapter, lambda _: Wire(body, mark), call, is_paper=True
    )


@pytest.mark.parametrize("name", QUERIES)
async def test_every_ending_says_what_came_and_not_the_keys(name: str) -> None:
    """까닭과 쪽과 표시와 두 키의 상태가 글에 있고, 키의 값과 계좌번호는 없다."""
    wrong = []
    for mark, front, back in itertools.product("FM", STATES, STATES):
        if "문자열 아님" in (front, back):
            reason, page = "연속 키가 문자열이 아니다", 1
        elif "있음" in (front, back):
            reason, page = "최대 쪽에 닿았다", 100
        else:
            reason, page = "연속 키가 없다", 1
        for one, other in itertools.product(STATES[front], STATES[back]):
            outcome = await ask(name, mark, one, other)
            exc: Any = outcome.exc
            text = (
                f"연속 조회를 끝까지 받지 못했다 [{QUERIES[name][2]}] {page}쪽: "
                f"{reason} (tr_cont={mark}, 앞의 키 {front}, 뒤의 키 {back})"
            )
            seen = (
                type(exc).__name__,
                str(exc),
                getattr(exc, "retryable", None),
                getattr(exc, "error_code", None),
                len(outcome.calls),
                outcome.value,
                outcome.logs,
                outcome.extra["failures"],
            )
            expected = ("IncompleteListError", text, False, "", page, None, [], 0)
            if seen != expected:
                wrong.append((mark, one, other, seen))
    assert wrong == []


def test_the_public_code_is_the_one_that_was() -> None:
    error = exceptions.IncompleteListError(TR_ID, query="q", received=[])
    assert isinstance(error, exceptions.APIError)
    spec = error_spec_for_exception(error)
    assert spec.code == "BROKER_API_ERROR"


@pytest.mark.parametrize("name", ["positions", "account_positions", "history"])
async def test_a_broken_row_is_the_parse_error_as_before(name: str) -> None:
    for broken in ({**ROW, "hldg_qty": ["3"], "tot_ccld_qty": ["4"]}, "row"):
        outcome = await ask(name, "F", "", "", rows=[ROW, broken])
        assert type(outcome.exc) is json.JSONDecodeError
        assert outcome.value is None


async def test_the_history_carries_the_received_orders_folded() -> None:
    """같은 주문의 행은 누적이 큰 것 하나로 접혀 실린다."""
    more = {**ROW, "tot_ccld_qty": "6", "tot_ccld_amt": "6000"}
    outcome = await ask("history", "F", "", "", rows=[ROW, more])
    exc: Any = outcome.exc
    (order,) = exc.received
    assert (order["order_id"], order["filled_quantity"]) == ("0001", 6.0)
    assert (order["price"], order["timestamp"]) == (1000.0, "20260529")


async def test_a_last_page_that_says_there_is_more_ends_in_an_error() -> None:
    """끝 쪽의 표시에 대한 가정이 틀렸을 때의 두 꼴. 조회는 스스로 물러서지 않는다."""
    without = await ask("history", "F", "", "")
    front_only = await ask("history", "F", SECRET, "")
    assert (len(without.calls), len(front_only.calls)) == (1, 100)
    assert "앞의 키 없음, 뒤의 키 없음" in str(without.exc)
    assert "앞의 키 있음, 뒤의 키 없음" in str(front_only.exc)


@pytest.mark.parametrize("name", QUERIES)
async def test_one_key_is_enough_to_go_on(name: str) -> None:
    row_key, call, _ = QUERIES[name]
    for front, back in ((SECRET, ""), ("", SECRET)):

        def reply(number: int, front: str = front, back: str = back) -> Wire:
            body = {"rt_cd": "0", row_key: [ROW], FK: front, NK: back}
            return Wire(body, "F" if number == 1 else "D")

        outcome = await run_wire(KISDomesticAdapter, reply, call, is_paper=True)
        assert outcome.exc is None
        assert outcome.value
        assert len(outcome.calls) == 2
