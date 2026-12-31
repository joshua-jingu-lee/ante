"""해외 어댑터의 체결 내역과 미체결과 주문의 상태 (#3942, 스펙 broker-adapter/09).

증권사만 가짜(``kis_overseas_orders``)이다. 기대는 칸마다 손으로 적고, 표는 매개변수로
펴지 않고 한 테스트 안에서 돈다.
"""

from __future__ import annotations

import itertools
import json
import logging
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest

from ante.broker.exceptions import (
    APIError,
    BrokerError,
    IncompleteListError,
    OrderNotFoundError,
)
from ante.core import clock
from tests.conftest import ManualClock
from tests.unit.kis_overseas_orders import (
    CUTS,
    NEXT_KEY,
    NO_KEYS,
    NO_SLOT,
    NULL_SLOT,
    TODAY,
    Orders,
    Page,
    blank_order_row,
    cut,
    fill_row,
    pages_of,
)
from tests.unit.kis_overseas_replies import records
from tests.unit.kis_overseas_wire import Reply
from tests.unit.kis_query_matrix import ABSENT, VALUES

NOW = datetime(2026, 12, 29, 1, 0, tzinfo=UTC)
"한국 시각 12월 29일 10시, 뉴욕 12월 28일 20시."
FIRST, SECOND, THIRD = "0000000001", "0000000002", "0000000003"
HISTORY, PENDING, STATUS = (
    "get_order_history",
    "get_pending_orders",
    "get_order_status",
)
HISTORY_KEY, PENDING_KEY = "order-history-mismatch", "open-orders-mismatch"
MALFORMED = "malformed"
"해석 오류로 끝난 것."


@pytest.fixture(autouse=True)
def hand() -> Iterator[ManualClock]:
    made = ManualClock(NOW)
    with clock.use_clock(made):
        yield made


async def ask(orders: Orders, name: str = HISTORY, *args: str) -> Any:
    """조회 하나의 값이나 오류. 해석 오류는 ``MALFORMED`` 다."""
    if name == STATUS and not args:
        args = (FIRST,)
    try:
        return await getattr(orders.adapter, name)(*args)
    except json.JSONDecodeError:
        return MALFORMED
    except (APIError, BrokerError) as exc:
        return exc


def mismatched(found: Any, key: str = HISTORY_KEY) -> bool:
    return isinstance(found, IncompleteListError) and found.query == key


# ── 요청 ────────────────────────────────────────────────────────────────────

ACCOUNT = {"CANO": "12345678", "ACNT_PRDT_CD": "01"}
CURSORS = {"CTX_AREA_FK200": "", "CTX_AREA_NK200": ""}


def _fills_params(start: str, end: str, *, is_paper: bool) -> dict[str, str]:
    return {
        **ACCOUNT,
        **CURSORS,
        "PDNO": "" if is_paper else "%",
        "ORD_STRT_DT": start,
        "ORD_END_DT": end,
        "SLL_BUY_DVSN": "00",
        "CCLD_NCCS_DVSN": "00",
        "OVRS_EXCG_CD": "" if is_paper else "NASD",
        "SORT_SQN": "" if is_paper else "DS",
        "ORD_DT": "",
        "ORD_GNO_BRNO": "",
        "ODNO": "",
    }


OPEN_PARAMS = {**ACCOUNT, **CURSORS, "OVRS_EXCG_CD": "NASD", "SORT_SQN": "DS"}


async def test_the_requests() -> None:
    """기간을 준 것, 안 준 것, 한쪽만 준 것과 두 환경의 주소와 거래 코드와 인자."""
    periods = [
        ((), "20261221", "20261228"),
        (("20261101", "20261130"), "20261101", "20261130"),
        (("20261225",), "20261225", "20261228"),
    ]
    for is_paper, (args, start, end) in itertools.product((False, True), periods):
        orders = Orders(is_paper=is_paper)
        assert await ask(orders, HISTORY, *args) == []
        expected = _fills_params(start, end, is_paper=is_paper)
        assert orders.asked == [("inquire-ccnl", expected)]
        code = "VTTS3035R" if is_paper else "TTTS3035R"
        assert [h["tr_id"] for h in orders.headers] == [code]
    only_end = Orders()
    await only_end.adapter.get_order_history(to_date="20261227")
    assert only_end.asked[0][1]["ORD_STRT_DT"] == "20261221"
    assert only_end.asked[0][1]["ORD_END_DT"] == "20261227"

    for name in (PENDING, STATUS):
        live, paper = Orders(), Orders(is_paper=True)
        await ask(live, name)
        await ask(paper, name)
        assert live.asked == [("inquire-nccs", OPEN_PARAMS)]
        assert live.headers[0]["tr_id"] == "TTTS3018R"
        assert paper.asked == [
            ("inquire-ccnl", _fills_params(TODAY, TODAY, is_paper=True))
        ]


async def test_the_second_page_carries_the_key_and_the_mark() -> None:
    for name, is_paper in itertools.product((HISTORY, PENDING), (False, True)):
        orders = Orders(
            pages_of([fill_row(FIRST)], [fill_row(SECOND)]), is_paper=is_paper
        )
        assert [row["order_id"] for row in await ask(orders, name)] == [FIRST, SECOND]
        assert [p["CTX_AREA_NK200"] for _, p in orders.asked] == ["", "K1"]
        assert [h.get("tr_cont", "") for h in orders.headers] == ["", "N"]


async def test_nothing_is_sent_before_connecting() -> None:
    for name in (HISTORY, PENDING, STATUS):
        orders = Orders()
        orders.adapter.is_connected = False
        assert isinstance(await ask(orders, name), BrokerError)
        assert orders.wire.calls == []


async def test_the_default_day_is_the_day_of_the_account(hand: ManualClock) -> None:
    """한국과 뉴욕의 자정, 서머타임의 두 전환일의 앞뒤. 셋째 칸은 한국의 날짜다."""
    cells = [
        ("2026-12-28T14:59:59", "20261228", "20261228"),
        ("2026-12-28T15:00:00", "20261228", "20261229"),
        ("2026-12-29T04:59:59", "20261228", "20261229"),
        ("2026-12-29T05:00:00", "20261229", "20261229"),
        ("2026-03-08T04:59:59", "20260307", "20260308"),
        ("2026-03-08T05:00:00", "20260308", "20260308"),
        ("2026-03-09T03:59:59", "20260308", "20260309"),
        ("2026-03-09T04:00:00", "20260309", "20260309"),
        ("2026-11-01T03:59:59", "20261031", "20261101"),
        ("2026-11-01T04:00:00", "20261101", "20261101"),
        ("2026-11-02T04:59:59", "20261101", "20261102"),
        ("2026-11-02T05:00:00", "20261102", "20261102"),
    ]
    assert sum(local != korean for _, local, korean in cells) == 6
    for at, local, _ in cells:
        moment = datetime.fromisoformat(at).replace(tzinfo=UTC)
        with clock.use_clock(ManualClock(moment)):
            history, pending = Orders(), Orders(is_paper=True)
            await ask(history)
            await ask(pending, PENDING)
        day = date.fromisoformat(local)
        assert history.asked[0][1]["ORD_END_DT"] == local, at
        assert history.asked[0][1]["ORD_STRT_DT"] == (
            date.fromordinal(day.toordinal() - 7).strftime("%Y%m%d")
        )
        assert pending.asked[0][1]["ORD_STRT_DT"] == local, at
        assert pending.asked[0][1]["ORD_END_DT"] == local, at


async def test_only_the_history_forgives_a_timeout_of_the_breaker() -> None:
    for name, is_paper, counted in (
        (HISTORY, False, 0),
        (HISTORY, True, 0),
        (PENDING, False, 1),
        (PENDING, True, 1),
    ):
        orders = Orders(is_paper=is_paper)
        orders.failure = Reply(error=TimeoutError())
        assert isinstance(await ask(orders, name), APIError)
        assert orders.adapter.circuit_breaker.failure_count == counted, (name, is_paper)


# ── 값 ──────────────────────────────────────────────────────────────────────


async def test_the_row_of_the_history() -> None:
    row = fill_row(
        "0000004336", 10, 4, pdno="BRK/B", ovrs_excg_cd="NYSE", orgn_odno="0000004000"
    )
    assert await ask(Orders(pages_of([row]))) == [
        {
            "order_id": "0000004336",
            "symbol": "BRK.B",
            "side": "buy",
            "quantity": 10.0,
            "filled_quantity": 4.0,
            "price": 100.0,
            "status": "filled",
            "timestamp": TODAY,
            "original_order_id": "0000004000",
            "unread": (),
            "order_price": 101.0,
        }
    ]


async def test_the_rows_of_the_open_orders_and_the_status_of_one() -> None:
    rows = [
        fill_row(FIRST, 10, 4, sll_buy_dvsn_cd="01"),
        fill_row(SECOND, 3),
        fill_row(THIRD, 5, 0, 5, rvse_cncl_dvsn="02"),
        fill_row("0000000004", 5, 5),
        fill_row("0000000005", 5, 0, 0),
    ]
    first = {
        "order_id": FIRST,
        "symbol": "AAPL",
        "side": "sell",
        "quantity": 10.0,
        "filled_quantity": 4.0,
        "remaining_quantity": 6.0,
        "status": "partial_filled",
    }
    second = {
        "order_id": SECOND,
        "symbol": "AAPL",
        "side": "buy",
        "quantity": 3.0,
        "filled_quantity": 0.0,
        "remaining_quantity": 3.0,
        "status": "pending",
    }
    for is_paper in (False, True):
        orders = Orders(pages_of(rows), is_paper=is_paper)
        assert await ask(orders, PENDING) == [first, second]
        assert await ask(orders, STATUS, FIRST) == {
            **first,
            "price": 101.0,
            "avg_fill_price": 100.0,
        }
        assert await ask(orders, STATUS, "1") == await ask(orders, STATUS, FIRST)
        assert await ask(orders, STATUS, SECOND) == {
            **second,
            "price": 101.0,
            "avg_fill_price": None,
        }
        for number in (THIRD, "0000000004", "0000000005", "0000000009"):
            assert isinstance(await ask(orders, STATUS, number), OrderNotFoundError)


async def test_the_cancel_row_of_the_open_orders_query_is_not_open() -> None:
    """미체결의 응답의 정정취소구분은 이름이 다르다."""
    row = fill_row(FIRST)
    del row["rvse_cncl_dvsn"]
    for flag, count in (("00", 1), ("01", 1), ("02", 0), ("", 1)):
        orders = Orders(pages_of([{**row, "rvse_cncl_dvsn_cd": flag}]))
        assert len(await ask(orders, PENDING)) == count, flag


async def test_the_examples_of_the_spec() -> None:
    """명세의 응답 예시(와, 생기면 실제 응답)를 그대로 읽는다."""
    empty = records("fills")["spec/fills-empty"]["response"]["body"]
    opened = records("open-orders")["spec/open-orders"]["response"]["body"]
    for mark in ("D", None):
        assert await ask(Orders([(empty, mark)])) == []
        assert await ask(Orders([(empty, mark)], is_paper=True), PENDING) == []
        found = await ask(Orders([(opened, mark)]), PENDING)
        assert [(row["order_id"], row["symbol"]) for row in found] == [
            ("0030138112", "BA"),
            ("0030138113", "BA"),
        ]
    for name, record in {**records("fills"), **records("open-orders")}.items():
        query = HISTORY if record["request"]["name"] == "fills" else PENDING
        found = await ask(Orders([(record["response"]["body"], "D")]), query)
        assert isinstance(found, list), name


async def test_the_shapes_of_an_empty_result() -> None:
    """빈 배열, 자리에 바로 온 빈 틀, 배열 안의 빈 틀, 수량이 빈 글인 틀."""
    blank = blank_order_row()
    quantities = ("ft_ord_qty", "ft_ccld_qty", "nccs_qty")
    unwritten = {**blank, **dict.fromkeys(quantities, "")}
    empties: list[Any] = [[], blank, [blank], unwritten, [blank, blank]]
    for output, name in itertools.product(empties, (HISTORY, PENDING)):
        assert await ask(Orders([({"output": output}, "D")]), name) == []
    mixed = Orders([({"output": [blank, fill_row(FIRST)]}, "D")])
    assert [row["order_id"] for row in await ask(mixed)] == [FIRST]
    nothing: Page = ({"msg_cd": "70070000"}, "D")
    assert await ask(Orders([nothing])) == []
    for change in (
        {"ord_dt": TODAY},
        {"pdno": "AAPL"},
        {"sll_buy_dvsn_cd": "02"},
        {"ft_ord_qty": "1"},
        {"nccs_qty": "-1"},
        {"ft_ccld_qty": None},
        {"odno": None},
        {"odno": "  ", "pdno": "AAPL"},
    ):
        assert await ask(Orders(pages_of([{**blank, **change}]))) == MALFORMED, change
    assert await ask(Orders(pages_of([{}]))) == MALFORMED
    assert await ask(Orders(pages_of(["row"]))) == MALFORMED


V, M, E = "value", "mismatch", "malformed"
_TEXTS = {
    "int_str", "dec_str", "neg_str", "zero_str", "spaced_str", "exp_str",
    "underscore_str", "fullwidth_str", "empty", "blank", "alpha", "nan_str", "inf_str",
    "ninf_str", "big_exp_str",
}  # fmt: skip
_NUMBERS = {
    "int_str": V, "dec_str": V, "neg_str": M, "zero_str": V, "spaced_str": V,
    "exp_str": V, "underscore_str": V, "fullwidth_str": V, "json_int": V,
    "json_float": V, "json_zero": V, "blank": E, "alpha": E, "nan_str": M,
    "inf_str": M, "ninf_str": M, "big_exp_str": M, "big_int": M, "true": E,
    "false": E, "list": E, "object": E,
}  # fmt: skip
QUANTITY = {**_NUMBERS, "absent": E, "null": E, "empty": E}
AMOUNT = {**_NUMBERS, "absent": V, "null": V, "empty": V}


def _texts(default: str, **others: str) -> dict[str, str]:
    """글의 칸. 글이 아닌 값은 모두 해석 오류이고 글은 ``default`` 다."""
    found = {name: default if name in _TEXTS else E for name, _ in VALUES}
    return {**found, **others}


FIELDS: dict[str, dict[str, str]] = {
    "ft_ord_qty": QUANTITY,
    "ft_ccld_qty": QUANTITY,
    "nccs_qty": QUANTITY,
    "ft_ccld_amt3": AMOUNT,
    "ft_ccld_unpr3": AMOUNT,
    "ft_ord_unpr3": AMOUNT,
    "odno": _texts(V, empty=E, blank=E),
    "ord_dt": _texts(E),
    "pdno": _texts(V, empty=M, blank=M),
    "sll_buy_dvsn_cd": _texts(M),
    "ovrs_excg_cd": _texts(M, absent=V, empty=V, blank=V),
    "tr_crcy_cd": _texts(M, absent=V, empty=V, blank=V),
    "orgn_odno": _texts(V, absent=V),
    "ord_tmd": _texts(V, absent=V),
    "rvse_cncl_dvsn": _texts(V, absent=V),
}
"칸마다, 값의 종류마다 끝. 없는 거래소와 통화는 대조하지 못한다."


async def test_every_value_of_every_field() -> None:
    wrong = []
    for field, ends in FIELDS.items():
        assert ends.keys() == dict(VALUES).keys()
        for kind, value in VALUES:
            row = fill_row(FIRST, 99999, 0)
            if value is ABSENT:
                row.pop(field)
            else:
                row[field] = value
            if field in ("ft_ccld_amt3", "ft_ccld_unpr3"):
                row["ft_ccld_qty"] = "1"
            for name in (HISTORY, PENDING):
                found = await ask(Orders(pages_of([row])), name)
                key = HISTORY_KEY if name == HISTORY else PENDING_KEY
                end = (
                    E
                    if found == MALFORMED
                    else M
                    if mismatched(found, key)
                    else V
                    if isinstance(found, list)
                    else "other"
                )
                if end != ends[kind]:
                    wrong.append((field, kind, name, end))
    assert wrong == []


async def test_dates_that_are_not_on_the_calendar() -> None:
    for day in ("20260229", "20261301", "2026122", "2026-12-28", "20261228 ", ""):
        found = await ask(Orders(pages_of([fill_row(FIRST, ord_dt=day)])))
        assert found == MALFORMED, day
    found = await ask(Orders(pages_of([fill_row(FIRST, ord_dt="20240229")])))
    assert found[0]["timestamp"] == "20240229"


async def test_the_domestic_day_is_not_read() -> None:
    """``dmst_ord_dt`` 는 한국의 날짜라 이력의 날짜로 쓰지 않는다."""
    row = fill_row(FIRST, dmst_ord_dt="20261229", thco_ord_tmd="010000")
    assert (await ask(Orders(pages_of([row]))))[0]["timestamp"] == TODAY


async def test_the_fill_price() -> None:
    """체결, 금액, 단가, 주문가의 모든 짝. 체결이 있으면 주문가가 나가지 않는다."""
    cells = {
        (4, "410", "99", "7"): 102.5,
        (4, "410", "99", "0"): 102.5,
        (4, "410", "0", "7"): 102.5,
        (4, "410", "0", "0"): 102.5,
        (4, "0", "99", "7"): 99.0,
        (4, "0", "99", "0"): 99.0,
        (4, "0", "0", "7"): 0.0,
        (4, "0", "0", "0"): 0.0,
        (0, "410", "99", "7"): 7.0,
        (0, "410", "99", "0"): 0.0,
        (0, "410", "0", "7"): 7.0,
        (0, "410", "0", "0"): 0.0,
        (0, "0", "99", "7"): 7.0,
        (0, "0", "99", "0"): 0.0,
        (0, "0", "0", "7"): 7.0,
        (0, "0", "0", "0"): 0.0,
        (1, "0", "123.12345678", "7"): 123.12345678,
        (1, "123.12345", "123.12345678", "7"): 123.12345,
    }
    for (filled, amount, unit, order), price in cells.items():
        row = fill_row(
            FIRST,
            10,
            filled,
            ft_ccld_amt3=amount,
            ft_ccld_unpr3=unit,
            ft_ord_unpr3=order,
        )
        [found] = await ask(Orders(pages_of([row])))
        assert found["price"] == price, (filled, amount, unit, order)
        assert found["status"] == ("filled" if filled else "pending")
    beyond = fill_row(FIRST, 1, 0.5, ft_ccld_amt3="1.7e308")
    assert mismatched(await ask(Orders(pages_of([beyond]))))


async def test_a_refused_or_cancelled_row_is_pending_in_the_history() -> None:
    """``pending`` 은 체결이 없다는 뜻이다. 거부와 취소를 가르지 않는다."""
    rows = [
        fill_row(FIRST, 10, 0, 0, prcs_stat_name="거부", rjct_rson="1"),
        fill_row(SECOND, 10, 0, 0, prcs_stat_name="완료"),
        fill_row(THIRD, 10, 0, 0, rvse_cncl_dvsn="02", orgn_odno=SECOND),
    ]
    found = await ask(Orders(pages_of(rows)))
    assert [row["status"] for row in found] == ["pending"] * 3
    assert [row["original_order_id"] for row in found] == ["", "", SECOND]


# ── 접기 ────────────────────────────────────────────────────────────────────

BAD = "mismatch"
YESTERDAY = "20261227"


def _r(filled: float, left: float | None = None, **cells: Any) -> dict[str, Any]:
    return fill_row(FIRST, cells.pop("quantity", 10), filled, left, **cells)


FOLDS: dict[str, tuple[list[dict[str, Any]], Any]] = {
    "하나, 체결 없음": ([_r(0)], [0]),
    "하나, 일부": ([_r(4)], [4]),
    "하나, 전부": ([_r(10)], [10]),
    "하나는 합을 보지 않는다": ([_r(4, 0)], [4]),
    "하나, 합이 큰 값": ([_r(4, 9)], [4]),
    "같은 두 행, 체결 없음": ([_r(0), _r(0)], [0]),
    "늘어난 체결": ([_r(4), _r(7)], [7]),
    "늘어난 체결, 거꾸로": ([_r(7), _r(4)], [7]),
    "없다가 전부": ([_r(0), _r(10)], [10]),
    "세 행": ([_r(4), _r(10), _r(7)], [10]),
    "같은 일부": ([_r(4), _r(4)], [4]),
    "다 체결된 똑같은 두 행": ([_r(10), _r(10)], [10]),
    "되풀이된 취소나 거부": ([_r(0, 0), _r(0, 0)], [0]),
    "체결이 없으면 합을 보지 않는다": ([_r(0), _r(0, 0)], [0]),
    "일부 뒤에 취소": ([_r(4), _r(4, 0)], BAD),
    "취소가 앞": ([_r(4, 0), _r(4)], BAD),
    "세 행 가운데 하나가 안 맞음": ([_r(4), _r(7, 1), _r(10)], BAD),
    "체결마다의 행, 남은 것은 그때의 것": ([_r(4), _r(3, 3)], BAD),
    "체결마다의 행, 남은 것은 지금의 것": ([_r(4, 3), _r(3, 3)], BAD),
    "체결마다의 행, 주문 수량도 체결마다": (
        [_r(4, 0, quantity=4), _r(3, 0, quantity=3)],
        BAD,
    ),
    "주문 수량이 다름, 체결 없음": ([_r(0), _r(0, quantity=9)], BAD),
    "종목이 다름": ([_r(0), _r(0, pdno="KO")], BAD),
    "방향이 다름": ([_r(0), _r(0, sll_buy_dvsn_cd="01")], BAD),
    "종목의 공백은 다름이 아니다": ([_r(4), _r(4, pdno="AAPL ")], [4]),
    "날짜가 다르면 두 행": ([_r(4, ord_dt=YESTERDAY), _r(7)], [4, 7]),
    "날짜가 다르면 수량이 달라도 된다": (
        [_r(4, ord_dt=YESTERDAY), _r(0, quantity=3)],
        [4, 0],
    ),
}
"이름마다 행과, 나가는 행의 체결 수량(또는 맞지 않는 주문)."


async def test_the_fold() -> None:
    """한 쪽에 온 것과 어느 자리에서든 두 쪽에 나뉜 것이 같다."""
    for name, (rows, expected) in FOLDS.items():
        splits = [pages_of(rows)]
        splits += [pages_of(rows[:at], rows[at:]) for at in range(1, len(rows))]
        for pages in splits:
            found = await ask(Orders(pages))
            if expected == BAD:
                assert mismatched(found), name
                assert found.received == [], name
            else:
                assert [row["filled_quantity"] for row in found] == expected, name


async def test_the_open_orders_are_folded_too() -> None:
    """겹친 행이 한 행이고 남은 수량이 두 번 세어지지 않는다."""
    for name, (rows, expected) in FOLDS.items():
        for is_paper in (False, True):
            found = await ask(Orders(pages_of(rows), is_paper=is_paper), PENDING)
            if expected == BAD:
                assert mismatched(found, PENDING_KEY), name
                assert found.received == []
            elif len(expected) == 1:
                assert len(found) <= 1, name
    [row] = await ask(Orders(pages_of([_r(4)], [_r(7)])), PENDING)
    assert (row["filled_quantity"], row["remaining_quantity"]) == (7.0, 3.0)


async def test_the_later_of_two_equal_rows_is_kept() -> None:
    rows = [_r(4, orgn_odno="1"), _r(4, orgn_odno="2")]
    [row] = await ask(Orders(pages_of(rows)))
    assert row["original_order_id"] == "2"
    rows = [_r(0, orgn_odno="1"), _r(0, orgn_odno="2")]
    [row] = await ask(Orders(pages_of(rows)))
    assert row["original_order_id"] == "2"


# ── 맞지 않는 주문 ──────────────────────────────────────────────────────────

MARK = "HIDDENSYM"


def _bad(**cells: Any) -> list[dict[str, Any]]:
    return [fill_row(FIRST, 10, 4, **{"pdno": MARK, **cells})]


FLAWS: dict[str, tuple[list[dict[str, Any]], str]] = {
    "체결이 큼": (_bad(ft_ccld_qty="11"), "체결이 주문보다 많다"),
    "음수": (_bad(ft_ccld_amt3="-1"), "음수이거나 유한하지 않은 수가 있다"),
    "유한하지 않음": (_bad(nccs_qty="inf"), "음수이거나 유한하지 않은 수가 있다"),
    "방향": (_bad(sll_buy_dvsn_cd="03"), "방향을 모른다"),
    "종목": (_bad(pdno=""), "종목이 비었다"),
    "거래소": (_bad(ovrs_excg_cd="SEHK"), "거래소가 미국이 아니다"),
    "통화": (_bad(tr_crcy_cd="HKD"), "통화가 달러가 아니다"),
    "행끼리 다름": (
        [*_bad(), *_bad(ft_ord_qty="12", nccs_qty="8")],
        "행끼리 수량이나 종목이나 방향이나 주문시각이 다르다",
    ),
    "시각이 다름": (
        [*_bad(ord_tmd="100000"), *_bad(ord_tmd="100001")],
        "행끼리 수량이나 종목이나 방향이나 주문시각이 다르다",
    ),
    "합이 다름": (
        [*_bad(), *_bad(nccs_qty="0")],
        "체결과 미체결의 합이 주문과 다르다",
    ),
}
"닫힌 목록의 일곱(둘째와 다섯째와 여섯째는 두 꼴)과 그 까닭의 글."
WHOLE = "whole"
ENDS = (WHOLE, NO_KEYS, NEXT_KEY, "malformed_row")


def _placed(bad: list[Any], good: list[Any], place: str) -> tuple[list[Any], list[Any]]:
    """두 쪽의 행. 맞지 않는 주문이 첫 쪽, 둘째 쪽, 또는 두 쪽에 나뉜다."""
    if place == "first":
        return [*bad, *good[:1]], good[1:]
    if place == "second":
        return good[:1], [*good[1:], *bad]
    return [*good[:1], bad[0]], [*bad[1:], *good[1:]]


def _ended(end: str, limit: int, *given: list[Any]) -> list[Page]:
    """행이 없는 쪽은 보내지 않는다(다음이 있다면서 빈 쪽은 다른 꼴이다)."""
    lots = [lot for lot in given if lot]
    if end in (NO_KEYS, NEXT_KEY):
        return cut(end, limit, *lots)
    if end == WHOLE:
        return pages_of(*lots)
    return pages_of(*lots[:-1], [*lots[-1], {"odno": SECOND}])


METHODS = (
    (HISTORY, False),
    (HISTORY, True),
    (PENDING, False),
    (PENDING, True),
    (STATUS, False),
)


async def test_only_the_mismatched_order_is_left_out() -> None:
    """일곱 꼴, 맞는 주문의 수, 자리, 목록의 끝, 다른 날의 같은 번호, 세 메서드의 곱.

    끝까지 받지 못한 미체결은 받은 행을 읽지 않으므로 늘 원래의 오류다.
    """
    goods = [fill_row(SECOND, 10, 10), fill_row(THIRD, 5, 2)]
    other_day = fill_row(FIRST, 3, 3, ord_dt=YESTERDAY)
    seen = 0
    for count, (name, is_paper) in itertools.product((0, 1, 2), METHODS):
        alone = await ask(Orders(pages_of(goods[:count]), is_paper=is_paper))
        for (kind, (bad, why)), place, end, twice in itertools.product(
            FLAWS.items(), ("first", "second", "split"), ENDS, (False, True)
        ):
            if place == "split" and len(bad) == 1:
                continue
            cell = (kind, count, place, end, twice, name, is_paper)
            first, second = _placed(bad, goods[:count], place)
            if twice:
                second = [other_day, *second]
            pages = _ended(end, 15 if is_paper else 20, first, second)
            found = await ask(Orders(pages, is_paper=is_paper), name)
            seen += 1
            if end == "malformed_row":
                assert found == MALFORMED, cell
                continue
            assert isinstance(found, IncompleteListError), cell
            text = str(found)
            assert MARK not in text and "12345678" not in text, cell
            history = name == HISTORY
            assert found.received == (alone if history else []), cell
            if end != WHOLE:
                path = "inquire-ccnl" if history else "inquire-nccs"
                assert found.query == path, cell
                assert "연속 조회를 끝까지 받지 못했다" in text, cell
                continue
            assert found.query == (HISTORY_KEY if history else PENDING_KEY), cell
            assert f"맞지 않는 주문 {1 + twice}건을 뺐다 — " in text, cell
            assert f"{why} 1건" in text, cell
            assert f"{FIRST} {TODAY}({why})" in text, cell
            assert (f"{FIRST} {YESTERDAY}(같은 번호)" in text) is twice, cell
            assert ("같은 번호 1건" in text) is twice, cell
    assert seen == 3 * len(METHODS) * len(ENDS) * 2 * (2 * len(FLAWS) + 3)


async def test_another_day_of_the_same_number_is_left_out_with_it() -> None:
    """어긋남이 사라지거나 그 행이 기간에서 벗어나면 다시 나온다."""
    good = fill_row(FIRST, 3, 3, ord_dt=YESTERDAY)
    orders = Orders(pages_of([good, *_bad(ovrs_excg_cd="SEHK")]))
    found = await ask(orders)
    assert found.received == []
    orders.pages = pages_of([good])
    [row] = await ask(orders)
    assert (row["timestamp"], row["filled_quantity"]) == (YESTERDAY, 3.0)


async def test_the_text_names_at_most_three_orders_it_can_write() -> None:
    long, spaced = "1" * 21, "00 1"
    rows = [
        fill_row(number, 10, 11, 0)
        for number in (long, spaced, "A1", "0000000002", "z" * 20, "0000000009")
    ]
    text = str(await ask(Orders(pages_of(rows))))
    why = "체결이 주문보다 많다"
    assert text == (
        f"맞지 않는 주문 6건을 뺐다 — {why} 6건. "
        f"주문: A1 {TODAY}({why}), 0000000002 {TODAY}({why}), "
        f"{'z' * 20} {TODAY}({why})"
    )
    text = str(await ask(Orders(pages_of([fill_row(long, 10, 11, 0)]))))
    assert text == f"맞지 않는 주문 1건을 뺐다 — {why} 1건"


async def test_a_dropped_order_of_an_unfinished_list_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """나가는 오류가 원래의 것이라 뺀 주문은 로그로만 남는다."""
    pages = cut(NO_KEYS, 20, [*_bad(ovrs_excg_cd="SEHK"), fill_row(SECOND, 1, 1)])
    with caplog.at_level(logging.WARNING, logger="ante.broker.kis_overseas"):
        found = await ask(Orders(pages))
    assert [row["order_id"] for row in found.received] == [SECOND]
    [line] = [r.getMessage() for r in caplog.records if "맞지 않는" in r.getMessage()]
    assert f"{FIRST} {TODAY}(거래소가 미국이 아니다)" in line
    assert MARK not in line


async def test_a_row_of_another_market_stops_the_paper_history() -> None:
    """모의투자는 거래소로 거를 수 없다. 미국의 체결은 오류에 실린다."""
    hong_kong = fill_row(
        SECOND, 100, 100, pdno="00700", ovrs_excg_cd="SEHK", tr_crcy_cd="HKD"
    )
    orders = Orders(pages_of([fill_row(FIRST, 1, 1), hong_kong]), is_paper=True)
    for _ in range(2):
        found = await ask(orders)
        assert mismatched(found)
        assert [row["order_id"] for row in found.received] == [FIRST]


async def test_a_row_without_an_exchange_or_a_currency_is_not_compared() -> None:
    row = fill_row(FIRST, 1, 1, pdno="00700", ovrs_excg_cd="", tr_crcy_cd="")
    assert [r["symbol"] for r in await ask(Orders(pages_of([row])))] == ["00700"]


async def test_the_paper_open_orders_cannot_tell_an_ended_order() -> None:
    """뉴욕의 장이 끝난 뒤(20시)에도 오늘의 행에 남은 수량이 있으면 든다."""
    row = fill_row(FIRST, 10, 0, 10, prcs_stat_name="완료")
    orders = Orders(pages_of([row]), is_paper=True)
    assert [r["order_id"] for r in await ask(orders, PENDING)] == [FIRST]


# ── 온전하지 않은 목록 ──────────────────────────────────────────────────────


async def test_an_unfinished_list_is_never_a_value() -> None:
    """판정의 전수 표는 공통부의 것이다. 여기서는 세 메서드에 걸리는지만 본다."""
    rows = [fill_row(FIRST, 10, 4), fill_row(FIRST, 10, 7), fill_row(SECOND, 1, 1)]
    whole = await ask(Orders(pages_of(rows)))
    assert len(whole) == 2
    for shape, (name, is_paper) in itertools.product(CUTS, METHODS):
        limit = 40 if name != HISTORY and not is_paper else 15 if is_paper else 20
        for lots in ([rows], [rows[:1], rows[1:]]):
            orders = Orders(cut(shape, limit, *lots), is_paper=is_paper)
            found = await ask(orders, name)
            assert isinstance(found, IncompleteListError), (shape, name)
            query = "inquire-ccnl" if name == HISTORY else "inquire-nccs"
            assert found.query == query, (shape, name, is_paper)
            assert found.received == (whole if name == HISTORY else []), (shape, name)


async def test_a_full_page_that_does_not_say_it_is_the_last() -> None:
    """최대 건수보다 하나 적으면 값이고 같으면 오류다. ``D`` 를 밝히면 값이다."""
    cells = [
        (HISTORY, False, 20),
        (HISTORY, True, 15),
        (PENDING, False, 40),
        (PENDING, True, 15),
    ]
    for name, is_paper, limit in cells:
        rows = [fill_row(f"{n:010d}") for n in range(limit)]
        for end, count, whole in (
            (None, limit - 1, True),
            (None, limit, False),
            ("D", limit, True),
        ):
            orders = Orders(pages_of(rows[:count], end=end), is_paper=is_paper)
            found = await ask(orders, name)
            assert isinstance(found, list) is whole, (name, is_paper, end, count)
            if whole:
                assert len(found) == count


async def test_a_broken_row_comes_before_the_unfinished_history() -> None:
    for shape in (NO_KEYS, NEXT_KEY, NO_SLOT, NULL_SLOT):
        pages = cut(shape, 20, [fill_row(FIRST), {"odno": SECOND}])
        assert await ask(Orders(pages)) == MALFORMED


# ── 기간 밖의 행 ────────────────────────────────────────────────────────────


async def test_rows_outside_the_period_are_counted_in_one_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = [
        fill_row(FIRST, ord_dt="20261220"),
        fill_row(SECOND, ord_dt="20261221"),
        fill_row(THIRD, ord_dt="20261229"),
        fill_row("0000000004", ord_dt="20261228"),
    ]
    with caplog.at_level(logging.WARNING, logger="ante.broker.kis_overseas"):
        assert len(await ask(Orders(pages_of(rows)))) == 4
        assert [r.getMessage() for r in caplog.records] == [
            "물은 기간(20261221~20261228) 밖의 날짜의 주문의 행: 2건"
        ]
        caplog.clear()
        assert len(await ask(Orders(pages_of(rows[3:])))) == 1
        assert len(await ask(Orders(pages_of(rows)), PENDING)) == 4
        assert caplog.records == []
        paper = Orders(pages_of(rows), is_paper=True)
        assert len(await ask(paper, PENDING)) == 4
        assert [r.getMessage() for r in caplog.records] == [
            "물은 기간(20261228~20261228) 밖의 날짜의 주문의 행: 3건"
        ]


# ── 셈과 알림 ───────────────────────────────────────────────────────────────

PROBLEM = "증권사의 목록 조회가 끝까지 오지 않음 — 직접 확인 필요"
RECOVERED = "증권사의 목록 조회 회복"
HISTORY_NAME, PENDING_NAME = "체결 내역의 맞지 않는 주문", "미체결의 맞지 않는 주문"
_BROKEN = {"odno": SECOND}
STEPS: dict[str, tuple[str, list[Page] | None]] = {
    "bad": ("bad", pages_of(_bad(ovrs_excg_cd="SEHK"))),
    "bad_cut": ("bad", cut(NO_KEYS, 20, _bad(ovrs_excg_cd="SEHK"))),
    "clean": ("clean", pages_of([fill_row(SECOND)])),
    "cut": ("unknown", cut(NEXT_KEY, 20, [fill_row(SECOND)])),
    "malformed": ("unknown", pages_of([*_bad(ovrs_excg_cd="SEHK"), _BROKEN])),
    "refused": ("unknown", None),
}
"이름마다 갈래와 쪽들. 요청이 거부되면 쪽이 없다."
REFUSED = Reply.of({"rt_cd": "1", "msg_cd": "FAKE0001", "msg1": "거부"})


async def _step(orders: Orders, step: str, name: str = HISTORY) -> None:
    kind, pages = STEPS[step]
    orders.failure = REFUSED if pages is None else None
    orders.pages = pages or []
    assert isinstance(await ask(orders, name), list) is (kind == "clean")


def _told(orders: Orders, name: str) -> list[str]:
    """그 이름의 알림의 제목."""
    return [e.title for e in orders.alerts if f"` · {name}" in e.message + "\n"]


async def test_the_count_of_the_mismatch() -> None:
    """길이 4까지의 모든 열. 모름은 셈을 바꾸지 않고 깨끗한 온전한 조회만 지운다."""
    for sequence in itertools.product(STEPS, repeat=4):
        orders = Orders()
        streak, told, expected = 0, False, []
        for step in sequence:
            kind = STEPS[step][0]
            if kind == "bad":
                streak += 1
                if streak == 3:
                    told = True
                    expected.append(PROBLEM)
            elif kind == "clean":
                if told:
                    expected.append(RECOVERED)
                streak, told = 0, False
            await _step(orders, step)
        assert _told(orders, HISTORY_NAME) == expected, sequence
        assert _told(orders, PENDING_NAME) == []


async def test_the_two_counts_do_not_clear_each_other() -> None:
    moves = list(itertools.product((HISTORY, PENDING), ("bad", "clean")))
    names = {HISTORY: HISTORY_NAME, PENDING: PENDING_NAME}
    for sequence in itertools.product(moves, repeat=5):
        orders = Orders()
        expected: dict[str, list[str]] = {HISTORY: [], PENDING: []}
        streaks = {HISTORY: 0, PENDING: 0}
        for name, step in sequence:
            await _step(orders, step, name)
            if step == "bad":
                streaks[name] += 1
                if streaks[name] == 3:
                    expected[name].append(PROBLEM)
            else:
                if streaks[name] >= 3:
                    expected[name].append(RECOVERED)
                streaks[name] = 0
        for name, shown in names.items():
            assert _told(orders, shown) == expected[name], sequence


async def test_each_query_of_both_accounts_is_counted_on_its_own() -> None:
    """두 조회의 온전함과 끊김의 길이 6의 모든 열. 실전과 모의투자가 같다.

    모의투자의 미체결은 체결 내역의 조회로 묻지만 셈은 미체결의 것이다.
    """
    whole, broken = pages_of([]), cut(NO_KEYS, 15, [])
    moves = list(itertools.product((HISTORY, PENDING), (True, False)))
    names = {HISTORY: "체결 내역", PENDING: "미체결"}
    wrong: Counter[bool] = Counter()
    for is_paper, sequence in itertools.product(
        (False, True), itertools.product(moves, repeat=6)
    ):
        orders = Orders(is_paper=is_paper)
        expected: dict[str, list[str]] = {HISTORY: [], PENDING: []}
        streaks = {HISTORY: 0, PENDING: 0}
        for name, came in sequence:
            orders.pages = whole if came else broken
            assert isinstance(await ask(orders, name), list) is came
            if came and streaks[name] >= 3:
                expected[name].append(RECOVERED)
            streaks[name] = 0 if came else streaks[name] + 1
            if streaks[name] == 3:
                expected[name].append(PROBLEM)
        told = {
            name: [e.title for e in orders.alerts if f"` · {shown}" in e.message]
            for name, shown in names.items()
        }
        wrong[is_paper] += told != expected
    assert wrong == {False: 0, True: 0}


async def test_the_alert_names_the_mismatch_and_what_to_check() -> None:
    for name, shown in ((HISTORY, HISTORY_NAME), (PENDING, PENDING_NAME)):
        orders = Orders(pages_of(_bad(ovrs_excg_cd="SEHK")))
        for _ in range(3):
            error = await ask(orders, name)
        [told] = orders.alerts
        assert (told.level, told.title, told.category) == ("error", PROBLEM, "broker")
        assert told.message == (
            f"계좌 `acct1` · {shown} · 이어서 3번\n{error}\n"
            "그 주문의 체결은 반영되지 않고, 지난 날의 주문이 열린 것으로 남을 수 "
            "있습니다. 증권사 앱에서 주문과 체결을 확인하세요.\n"
            "확인: `ante broker order-history --account acct1`"
        )


async def test_the_alert_of_an_unfinished_list_has_its_name() -> None:
    cells = [
        (HISTORY, "체결 내역", "지난 날의 주문이 열린 것으로 남을 수 있습니다."),
        (PENDING, "미체결", "증권사 앱에서 미체결 주문을 확인하세요."),
    ]
    for (name, shown, effect), is_paper in itertools.product(cells, (False, True)):
        orders = Orders(cut(NO_KEYS, 20, [fill_row(FIRST)]), is_paper=is_paper)
        for _ in range(3):
            await ask(orders, name)
        [told] = orders.alerts
        assert f"계좌 `acct1` · {shown} · 이어서 3번\n" in told.message
        assert effect in told.message


async def test_a_clean_period_asked_by_hand_clears_the_count() -> None:
    """셈은 기간을 가리지 않는다. 그 뒤에 이어진 세 번째에 다시 알린다."""
    orders = Orders()
    for _ in range(3):
        await _step(orders, "bad")
    orders.pages = pages_of([])
    assert await ask(orders, HISTORY, "20261101", "20261102") == []
    for _ in range(3):
        await _step(orders, "bad")
    assert _told(orders, HISTORY_NAME) == [PROBLEM, RECOVERED, PROBLEM]


async def test_a_newly_dropped_order_waits_for_the_next_alert(
    hand: ManualClock,
) -> None:
    """6시간 안에 새로 빠진 주문은 그 폴의 오류의 글에만 있다."""
    orders = Orders()
    for _ in range(3):
        await _step(orders, "bad")
    more = [*_bad(ovrs_excg_cd="SEHK"), fill_row(THIRD, 1, 2)]
    orders.pages = pages_of(more)
    error = await ask(orders)
    assert f"{THIRD} {TODAY}" in str(error)
    assert len(orders.alerts) == 1
    assert THIRD not in orders.alerts[0].message
    hand.advance(6 * 60 * 60.0)
    await ask(orders)
    assert THIRD in orders.alerts[-1].message
    assert len(orders.alerts) == 2


# ── 날짜의 관계의 검사 ──────────────────────────────────────────────────────


def _day_flaws(rows: list[dict[str, Any]]) -> list[str]:
    """국내주문일자와 당사주문시각이 ``ord_dt`` 가 현지 날짜라는 것과 다른 주문번호."""
    found = []
    for row in rows:
        days = [
            datetime.strptime(row[key], "%Y%m%d").date()
            for key in ("dmst_ord_dt", "ord_dt")
        ]
        ahead = (days[0] - days[1]).days
        after_midnight = "000000" <= row["thco_ord_tmd"] <= "125959"
        if ahead not in (0, 1) or (after_midnight and ahead != 1):
            found.append(row["odno"])
    return found


def test_a_real_reply_is_checked_for_the_day_it_uses() -> None:
    """실제 응답을 ``observed`` 에 넣으면 그 행도 본다. 지금은 두 가정을 가르는지다."""

    def made(number: str, local: str, at: str) -> dict[str, Any]:
        return fill_row(number, ord_dt=local, dmst_ord_dt="20261229", thco_ord_tmd=at)

    local = [made("1", "20261228", "013000"), made("2", "20261229", "233000")]
    korean = [made("1", "20261229", "013000"), made("2", "20261229", "233000")]
    assert _day_flaws(local) == []
    assert _day_flaws(korean) == ["1"]
    for name, record in records("fills").items():
        if name.startswith("observed/"):
            output = record["response"]["body"]["output"]
            rows = output if isinstance(output, list) else [output]
            assert _day_flaws([row for row in rows if row["odno"]]) == [], name
