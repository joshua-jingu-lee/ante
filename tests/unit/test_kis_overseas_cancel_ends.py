"""해외 어댑터가 「취소로 끝났다」를 묻는 요청 (#3965, 스펙 broker-adapter/09와 10).

증권사만 가짜(``kis_overseas_orders``)이고 요청, 이어 받기, 해석, 접기, 셈, 차단기는
실제다.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from ante.broker.circuit_breaker import CircuitState
from ante.broker.exceptions import APIError, CircuitOpenError, IncompleteListError
from ante.broker.mock import MockBrokerAdapter
from ante.broker.test import TestBrokerAdapter as FakeBroker
from ante.core import clock
from tests.conftest import ManualClock
from tests.unit.kis_overseas_orders import (
    CUTS,
    TODAY,
    Orders,
    cut,
    fill_row,
    pages_of,
)
from tests.unit.kis_overseas_wire import Reply

NOW = datetime(2026, 12, 29, 1, 0, tzinfo=UTC)
"한국 시각 12월 29일 10시, 뉴욕 12월 28일 20시."
FIRST, SECOND, CANCEL = "0000000001", "0000000002", "0000000008"
SINCE, TOMORROW = "20261226", "20261229"
THRESHOLD = 5
"차단기의 임계의 기본값."


@pytest.fixture(autouse=True)
def hand() -> Iterator[ManualClock]:
    made = ManualClock(NOW)
    with clock.use_clock(made):
        yield made


def ended(number: str = FIRST, filled: float = 0, **cells: Any) -> dict[str, Any]:
    given = {"orgn_odno": "", "prcs_stat_name": "완료", "rjct_rson": "", **cells}
    return fill_row(number, 10, filled, 0, **given)


def cancelled(original: str = FIRST, **cells: Any) -> dict[str, Any]:
    given = {"rvse_cncl_dvsn": "02", "orgn_odno": original, **cells}
    return ended(CANCEL, **given)


def orders_of(*rows: Any, is_paper: bool = False, **config: Any) -> Orders:
    return Orders(pages_of(list(rows)), is_paper=is_paper, **config)


@pytest.mark.parametrize("is_paper", [False, True], ids=["live", "paper"])
async def test_one_question_answers_every_order(is_paper: bool) -> None:
    alive = fill_row(SECOND, 10, 3, prcs_stat_name="전송", rjct_rson="")
    orders = orders_of(ended(filled=4), alive, cancelled(), is_paper=is_paper)
    found = await orders.adapter.cancel_ends(SINCE)
    same = {"symbol": "AAPL", "side": "buy", "quantity": 10.0, "timestamp": TODAY}
    by, none = frozenset({CANCEL.lstrip("0")}), frozenset[str]()
    assert found == [
        {"order_id": FIRST, "filled_quantity": 4.0, "cancelled_by": by, **same},
        {"order_id": SECOND, "filled_quantity": 3.0, "cancelled_by": none, **same},
        {"order_id": CANCEL, "filled_quantity": 0.0, "cancelled_by": none, **same},
    ]
    [(query, params)] = orders.asked
    assert query == "inquire-ccnl"
    assert (params["ORD_STRT_DT"], params["ORD_END_DT"]) == (SINCE, TODAY)


async def test_the_question_is_the_query_of_the_history() -> None:
    orders = orders_of(ended(), cancelled())
    await orders.adapter.cancel_ends(SINCE)
    await orders.adapter.get_order_history(SINCE, TODAY)
    [ours, history] = orders.asked
    assert ours == history


async def test_the_number_of_orders_does_not_add_a_question() -> None:
    rows = [ended(f"{n:010d}") for n in range(1, 16)]
    more = [
        ended(f"{n + 100:010d}", rvse_cncl_dvsn="02", orgn_odno=f"{n:010d}")
        for n in range(1, 16)
    ]
    orders = Orders(pages_of(rows, more))
    found = await orders.adapter.cancel_ends(SINCE)
    assert found is not None
    assert [row["cancelled_by"] for row in found] == [
        *({str(n + 100)} for n in range(1, 16)),
        *[set()] * 15,
    ]
    assert len(orders.asked) == 2


async def test_the_date_of_the_row_is_not_moved() -> None:
    """한국의 날짜로 적힌 행도 받은 날짜 그대로 나간다. 부르는 쪽이 견준다."""
    orders = orders_of(ended(ord_dt=TOMORROW), cancelled(ord_dt=TOMORROW))
    found = await orders.adapter.cancel_ends(SINCE)
    assert found is not None
    assert [(row["timestamp"], row["cancelled_by"]) for row in found] == [
        (TOMORROW, {CANCEL.lstrip("0")}),
        (TOMORROW, set()),
    ]


async def test_rows_of_one_number_that_disagree_are_not_a_cancel() -> None:
    """접으면 하나만 남아도 판정은 접기 전의 행을 모두 본다."""
    still = fill_row(FIRST, 10, 0, prcs_stat_name="전송", rjct_rson="", orgn_odno="")
    for rows in ([still, ended()], [ended(), still]):
        orders = orders_of(*rows, cancelled())
        found = await orders.adapter.cancel_ends(SINCE)
        assert found is not None
        assert [row["cancelled_by"] for row in found] == [set(), set()]
    orders = orders_of(ended(), ended(), cancelled())
    found = await orders.adapter.cancel_ends(SINCE)
    assert found is not None
    assert [row["cancelled_by"] for row in found] == [{CANCEL.lstrip("0")}, set()]


BROKEN = "해석 오류"
FAILURES: dict[str, tuple[Reply | None, list[Any] | None, type[Exception], bool]] = {
    "맞지 않는 주문": (
        None,
        [ended(), cancelled(), ended(SECOND, 0, ovrs_excg_cd="SEHK")],
        IncompleteListError,
        False,
    ),
    BROKEN: (None, [ended(), cancelled(), {"odno": 1}], json.JSONDecodeError, False),
    "시간 초과": (Reply(error=TimeoutError()), None, TimeoutError, False),
    "연결 오류": (Reply(error=OSError("끊김")), None, OSError, True),
    "5xx": (Reply(status=500, chunks=(b"{}",)), None, APIError, True),
    "429": (Reply(status=429, chunks=(b"{}",)), None, APIError, True),
    "일시 거부": (
        Reply.of({"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초과"}),
        None,
        APIError,
        True,
    ),
}
"실패마다의 답이나 행, 올라오는 오류, 이력의 조회였으면 차단기가 세는지."


@pytest.mark.parametrize("name", FAILURES)
async def test_a_failure_is_asked_once_and_never_counted(name: str) -> None:
    """임계의 세 배를 이어도 차단기가 닫혀 있고 알림이 없다."""
    reply, rows, error, counts = FAILURES[name]
    orders = Orders(pages_of(rows or []), **{"retry.max_retries_query": 2})
    orders.failure = reply
    breaker = orders.adapter.circuit_breaker
    for turn in range(1, 3 * THRESHOLD + 1):
        with pytest.raises(error):
            await orders.adapter.cancel_ends(SINCE)
        assert len(orders.asked) == turn
        assert breaker.failure_count == 0
    assert breaker.state is CircuitState.CLOSED
    assert orders.adapter._unfinished_lists._failures == {}
    assert orders.alerts == []
    control = Orders(pages_of(rows or []))
    control.failure = reply
    with pytest.raises((error, APIError)):
        await control.adapter.get_order_history(SINCE, TODAY)
    assert (control.adapter.circuit_breaker.failure_count == 1) is counts


@pytest.mark.parametrize("is_paper", [False, True], ids=["live", "paper"])
@pytest.mark.parametrize("shape", CUTS)
async def test_a_list_cut_short_never_answers(shape: str, is_paper: bool) -> None:
    """끊긴 목록이 취소의 두 행을 모두 실어도 답하지 않는다."""
    pages = cut(shape, 15 if is_paper else 20, [ended()], [cancelled()])
    orders = Orders(pages, is_paper=is_paper)
    for _ in range(4):
        with pytest.raises(IncompleteListError):
            await orders.adapter.cancel_ends(SINCE)
    assert orders.adapter._unfinished_lists._failures == {}
    assert orders.alerts == []


async def test_an_open_breaker_is_not_asked() -> None:
    orders = orders_of(ended(), cancelled())
    for _ in range(THRESHOLD):
        orders.adapter.circuit_breaker.record_failure()
    with pytest.raises(CircuitOpenError):
        await orders.adapter.cancel_ends(SINCE)
    assert orders.asked == []


async def test_a_whole_answer_does_not_clear_the_count_of_the_poll() -> None:
    whole = pages_of([ended(), cancelled()])
    orders = Orders(cut(CUTS[0], 20, [ended()]))
    broken = orders.pages
    for turn in range(3):
        orders.pages = broken
        with pytest.raises(IncompleteListError):
            await orders.adapter.get_order_history(SINCE, TODAY)
        assert len(orders.alerts) == (turn == 2)
        orders.pages = whole
        assert await orders.adapter.cancel_ends(SINCE)


@pytest.mark.parametrize("value", [None, 1, ["거부"], {}, "거부", "완료"])
async def test_the_two_new_cells_do_not_change_the_other_answers(value: Any) -> None:
    """두 칸이 없던 때의 이력과 미체결이 그대로이고 해석 오류도 나지 않는다."""
    rows = [fill_row(FIRST, 10, 4), fill_row(SECOND, 10, 0)]
    bare = [
        {k: v for k, v in r.items() if k not in ("prcs_stat_name", "rjct_rson")}
        for r in rows
    ]
    given = [{**r, "prcs_stat_name": value, "rjct_rson": value} for r in rows]
    before, after = orders_of(*bare), orders_of(*given)
    for name in ("get_order_history", "get_pending_orders"):
        expected = await getattr(before.adapter, name)()
        assert expected and await getattr(after.adapter, name)() == expected
    assert after.asked == before.asked
    assert len(after.asked) == 2


async def test_the_other_adapters_do_not_know() -> None:
    for adapter in (MockBrokerAdapter({}), FakeBroker({})):
        assert await adapter.cancel_ends(SINCE) is None
