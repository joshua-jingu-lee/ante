"""해외의 지정가의 매수와 매도가 한 번 나가고 주문번호로 끝난다 (#3963, 스펙 09).

기대는 이슈와 스펙의 표에서 손으로 적었다. 저장소에 이 주문의 명세의 예시는 없다.
증권사와 마스터 파일의 서버만 가짜이고 준비와 요청과 응답의 읽기는 실제다.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, timedelta
from itertools import product
from typing import Any
from unittest.mock import patch

import pytest

from ante.broker.exceptions import ORDER_OUTCOME_UNKNOWN, APIError, BrokerError
from ante.broker.kis import _reset_token_cache
from ante.broker.kis_response import KISOverseasPlace
from ante.core import clock
from tests.conftest import ManualClock
from tests.unit._breaker_matrix import AnyWire
from tests.unit._kis_wire import ACCEPTED as NUMBERED
from tests.unit.kis_overseas_adapter_kit import (
    BALANCE_PATH,
    LIVE,
    ORDER_PATH,
    PAPER,
    master_replies,
    overseas,
)
from tests.unit.kis_overseas_replies import holding_row
from tests.unit.kis_overseas_wallet import FILES
from tests.unit.kis_overseas_wire import Reply
from tests.unit.test_kis_order_outcome_unknown import Outcome, _status
from tests.unit.test_kis_overseas_order_ends import (
    ACCEPTED,
    ORDER_TRS,
    REFUSED,
    SHAPES,
    UNKNOWN,
    told,
)

SIDES = ("buy", "sell")
SENT = {"rt_cd": "0", "output": {"ODNO": "0030138295"}}
CODES = {
    (False, "buy"): "TTTT1002U",
    (False, "sell"): "TTTT1006U",
    (True, "buy"): "VTTT1002U",
    (True, "sell"): "VTTT1001U",
}
PLACES = {
    "AAPL": ("NASD", "AAPL"),
    "BRK.B": ("NYSE", "BRK/B"),
    "SPY": ("AMEX", "SPY"),
}
"종목마다 요청의 거래소와 증권사의 표기."


def _desk(*, is_paper: bool = False, listed: bool = True, rows: Any = ()) -> Any:
    """목록과 보유와 주문에 답하는 연결과 어댑터."""
    host = PAPER if is_paper else LIVE
    files: dict[str, Any] = dict(master_replies(FILES))
    if not listed:
        files = {url: Reply(status=404) for url in files}

    def held(params: dict[str, str]) -> Reply:
        asked = params["OVRS_EXCG_CD"]
        found = [r for r in rows if not is_paper or r["ovrs_excg_cd"] == asked]
        return Reply.of({"rt_cd": "0", "output1": found}, tr_cont="D")

    made, wire = overseas(
        {
            **files,
            f"{host}{BALANCE_PATH}": held,
            f"{host}{ORDER_PATH}": Reply.of(SENT),
        },
        is_paper=is_paper,
    )

    async def at_once() -> None:
        return None

    made._rate_limit_wait = at_once  # type: ignore[method-assign]
    return made, wire


def _orders(wire: Any) -> list[tuple[str, str, dict[str, Any]]]:
    return [call for call in wire.calls if call[0] != "GET"]


def _body(side: str, exchange: str, symbol: str, **over: str) -> dict[str, str]:
    return {
        "CANO": "12345678",
        "ACNT_PRDT_CD": "01",
        "OVRS_EXCG_CD": exchange,
        "PDNO": symbol,
        "ORD_QTY": "10",
        "OVRS_ORD_UNPR": "145.25",
        "SLL_TYPE": "" if side == "buy" else "00",
        "ORD_SVR_DVSN_CD": "0",
        "ORD_DVSN": "00",
        **over,
    }


# ── 요청의 표 ──


async def test_the_twelve_requests() -> None:
    """환경 둘, 거래소 셋, 방향 둘의 주소와 거래 코드와 바디와 시간 제한."""
    seen = set()
    for (is_paper, side), code in CODES.items():
        for symbol, (exchange, original) in PLACES.items():
            made, wire = _desk(is_paper=is_paper)
            made._timeout_order, limits = 7.5, []
            real = asyncio.timeout

            def noted(
                seconds: float | None, limits: list[Any] = limits, real: Any = real
            ) -> Any:
                limits.append(seconds)
                return real(seconds)

            await made.prepare_order(symbol, side)
            with patch.object(asyncio, "timeout", noted):
                number = await made.place_order(symbol, side, 10.0, "limit", 145.25)
            assert number == "0030138295"
            [(method, url, options)] = _orders(wire)
            host = PAPER if is_paper else LIVE
            path = "/uapi/overseas-stock/v1/trading/order"
            assert (method, url) == ("POST", f"{host}{path}")
            assert options["headers"]["tr_id"] == code
            assert options["json"] == _body(side, exchange, original)
            assert options["allow_redirects"] is False
            assert limits == [7.5]
            seen.add((code, exchange))
    assert len(seen) == 12


@pytest.mark.parametrize("is_paper", [False, True], ids=["live", "paper"])
async def test_a_sale_the_listing_cannot_answer_uses_the_holding(
    is_paper: bool,
) -> None:
    """목록을 받지 못한 날의 매도는 보유의 행으로 나가고 매수는 나가지 않는다."""
    rows = [holding_row("BRK/B", ovrs_excg_cd="NYSE")]
    made, wire = _desk(is_paper=is_paper, listed=False, rows=rows)
    await made.prepare_order("BRK.B", "sell")
    await made.place_order("BRK.B", "sell", 10, "limit", 145.25)
    [(_, _, options)] = _orders(wire)
    assert options["json"] == _body("sell", "NYSE", "BRK/B")
    with pytest.raises(BrokerError, match="거래소를 정하지 못했습니다"):
        await made.place_order("BRK.B", "buy", 10, "limit", 145.25)
    assert len(_orders(wire)) == 1


async def test_the_request_uses_the_place_that_was_prepared() -> None:
    """준비와 보내기의 사이에 목록이 바뀌어도 준비가 정한 것으로 나간다."""
    made, wire = _desk()
    await made.prepare_order("AAPL", "buy")
    with patch.object(made._listing, "known", return_value=None):
        await made.place_order("AAPL", "buy", 10, "limit", 145.25)
    [(_, _, options)] = _orders(wire)
    assert options["json"] == _body("buy", "NASD", "AAPL")


# ── 확인하지 못한 채 정한 것 ──


async def _one_body(side: str = "buy", price: float = 145.25) -> dict[str, str]:
    made, wire = _desk()
    await made.prepare_order("AAPL", side)
    await made.place_order("AAPL", side, 10, "limit", price)
    [(_, _, options)] = _orders(wire)
    return dict(options["json"])


async def test_unconfirmed_whether_the_empty_optional_fields_are_required() -> None:
    """공개 예제가 빈 값으로 싣는 두 칸을 싣지 않는다."""
    for side in SIDES:
        body = await _one_body(side)
        assert not {"CTAC_TLNO", "MGCO_APTM_ODNO"} & body.keys()
        assert body.keys() == _body(side, "NASD", "AAPL").keys()


async def test_unconfirmed_whether_a_price_without_trailing_zeros_is_taken() -> None:
    assert (await _one_body(price=145.0))["OVRS_ORD_UNPR"] == "145"
    assert (await _one_body(price=145.5))["OVRS_ORD_UNPR"] == "145.5"


async def test_unconfirmed_the_name_of_the_order_number() -> None:
    """``output`` 의 ``ODNO`` 만 읽고, 다른 이름의 번호는 접수 여부 미상이다."""
    for name, end in (("ODNO", ACCEPTED), ("odno", UNKNOWN), ("ORD_NO", UNKNOWN)):
        text = json.dumps({"rt_cd": "0", "output": {name: "0030138295"}})
        got = await _place("TTTT1002U", [_status(200, text)])
        assert (got["sent"], got["end"]) == (1, end), name


# ── 요청 없이 거부하는 값 ──

MANY = 10**400
GOOD_COUNTS = {1: "1", 10.0: "10", 1e6: "1000000", 123456789: "123456789"}
BAD_COUNTS = (0.5, 1.0000001, 9.999999, 0, -1, -10.0, math.nan, math.inf, -math.inf)
GOOD_PRICES = {
    145: "145",
    145.5: "145.5",
    0.1 + 0.2: "0.3",
    1.01: "1.01",
    1.0: "1",
    0.9999: "0.9999",
    0.0001: "0.0001",
    1.005: "1.005",
    0.12345: "0.12345",
    1e-8: "0.00000001",
    1234567.89: "1234567.89",
}
"가격과 요청의 글자. ``1.005`` 와 ``0.12345`` 는 호가 단위에 맞지 않아도 그대로다."
BAD_PRICES = (None, 0, 0.0, -1.0, 1e-9, math.nan, math.inf, -math.inf, True, "145")


async def _refused(made: Any, wire: Any, text: str, *order: Any) -> None:
    before = len(wire.calls)
    with pytest.raises(BrokerError, match=text) as caught:
        await made.place_order(*order)
    assert not isinstance(caught.value, APIError)
    assert len(wire.calls) == before


async def test_the_values_go_out_as_given_or_not_at_all() -> None:
    """방향과 유형과 수량과 가격과 거래소의 칸. 거부의 칸은 토큰도 받지 않는다."""
    for is_paper in (False, True):
        made, wire = _desk(is_paper=is_paper)
        for side in SIDES:
            await made.prepare_order("AAPL", side)
            for count, written in GOOD_COUNTS.items():
                assert await made.place_order("AAPL", side, count, "limit", 145.25)
                assert _orders(wire)[-1][2]["json"]["ORD_QTY"] == written
            for price, written in GOOD_PRICES.items():
                assert await made.place_order("AAPL", side, 10, "limit", price)
                assert _orders(wire)[-1][2]["json"]["OVRS_ORD_UNPR"] == written
        assert len(_orders(wire)) == 2 * (len(GOOD_COUNTS) + len(GOOD_PRICES))
        made.access_token = None
        for side in SIDES:
            for count in (*BAD_COUNTS, True, MANY, "10", None):
                order = ("AAPL", side, count, "limit", 145.25)
                await _refused(made, wire, "수량은 양의 정수", *order)
            for price in BAD_PRICES:
                order = ("AAPL", side, 10, "limit", price)
                await _refused(made, wire, "실을 수 없는 단가", *order)
            for kind in ("market", "stop_limit", "stop", "LIMIT", "", None):
                order = ("AAPL", side, 10, kind, 145.25, 140.0)
                await _refused(made, wire, "지원하지 않는 주문 유형", *order)
            for symbol in ("TSLA", "aapl", "BRK/B", " AAPL", ""):
                order = (symbol, side, 10, "limit", 145.25)
                await _refused(made, wire, "거래소를 정하지 못했습니다", *order)
        await _refused(made, wire, "주문 유형", "AAPL", "buy", 10)
        for side in ("BUY", "short", "", None, 1, []):
            order = ("AAPL", side, 10, "limit", 145.25)
            await _refused(made, wire, "지원하지 않는 주문 side", *order)
        await made.disconnect()
        order = ("AAPL", "buy", 10, "limit", 145.25)
        await _refused(made, wire, "연결되지 않았습니다", *order)


@contextmanager
def sending() -> Iterator[tuple[Any, AnyWire]]:
    """준비를 마친 어댑터와 각본의 연결."""
    made, _ = overseas()
    wire = AnyWire(NUMBERED)
    made._session = wire
    made._ready = {("AAPL", side): KISOverseasPlace("NASD", "AAPL") for side in SIDES}

    async def at_once() -> None:
        return None

    made._rate_limit_wait = at_once  # type: ignore[method-assign]
    yield made, wire


# ── 한 번만 나간다 ──


async def _place(tr_id: str, script: Sequence[Outcome]) -> dict[str, Any]:
    """실제 ``place_order`` 로 보낸 주문의 끝."""
    [(is_paper, side)] = [key for key, code in CODES.items() if code == tr_id]
    with sending() as (made, wire):
        made.is_paper = is_paper
        wire.script, waits = list(script), []

        async def wait(attempt: int, *_: Any) -> None:
            waits.append(attempt)

        made._retry_handler.wait_and_log = wait
        end = ACCEPTED
        try:
            await made.place_order("AAPL", side, 1, "limit", 1.5)
        except BrokerError as caught:
            code = getattr(caught, "error_code", None)
            end = UNKNOWN if code == ORDER_OUTCOME_UNKNOWN else REFUSED
            assert isinstance(caught, APIError)
        assert {sent for sent, _ in wire.sent} == {tr_id}
        assert len({json.dumps(body) for body in wire.bodies}) == 1
        assert len(waits) == len(wire.sent) - 1
        counted = made.circuit_breaker.failure_count
    return {"sent": len(wire.sent), "end": end, "counted": counted}


def _expected(name: str, before: int = 0) -> dict[str, Any]:
    """2a의 표. 성공의 답에 주문번호가 없으면 접수 여부 미상이다."""
    found = told(name, before)
    found.pop("in_doubt")
    if found["end"] == ACCEPTED:
        found["end"] = UNKNOWN
    return found


async def test_the_replies_end_the_order_as_the_frozen_table_says() -> None:
    wrong, ends = [], Counter[str]()
    for name, answer in SHAPES.items():
        for tr_id in ORDER_TRS:
            got = await _place(tr_id, [answer])
            if got != _expected(name):
                wrong.append(f"{tr_id} {name}: {got}")
            ends[f"{got['sent']} {got['end']}"] += 1
    assert not wrong, (len(wrong), wrong[:20])
    assert ends == {f"4 {REFUSED}": 76, f"1 {REFUSED}": 84, f"1 {UNKNOWN}": 8264}


@pytest.mark.parametrize("limits", [1, 3])
async def test_the_reply_after_a_limit_ends_the_order(limits: int) -> None:
    wrong = []
    for name, answer in SHAPES.items():
        script = [*[SHAPES["200/one/EGW00201"]] * limits, answer]
        if (got := await _place("TTTT1006U", script)) != _expected(name, limits):
            wrong.append(f"{name}: {got}")
    assert not wrong, (len(wrong), wrong[:20])


async def test_only_a_readable_number_is_a_success() -> None:
    for tr_id in ORDER_TRS:
        done = {"sent": 1, "end": ACCEPTED, "counted": 0}
        assert await _place(tr_id, [NUMBERED]) == done
        after = {**done, "sent": 2}
        assert await _place(tr_id, [SHAPES["429/one/EGW00201"], NUMBERED]) == after
        for output in (None, [], {}, {"ODNO": ""}, {"ODNO": None}, {"ODNO": 7}):
            text = json.dumps({"rt_cd": "0", "output": output})
            unread = await _place(tr_id, [_status(200, text)])
            assert unread == {**done, "end": UNKNOWN}, output


async def test_a_failure_before_sending_is_a_refusal() -> None:
    """토큰의 확인이 실패하거나 차단기가 열렸으면 요청이 없고 미상이 아니다."""
    for error in (TimeoutError(), ConnectionResetError(), RuntimeError("closed")):
        with sending() as (made, wire):

            async def fails(error: Exception = error) -> None:
                raise error

            made._ensure_authenticated = fails
            with pytest.raises(BrokerError, match="보내기 전에 실패했습니다") as caught:
                await made.place_order("AAPL", "buy", 1, "limit", 1.5)
            assert not isinstance(caught.value, APIError)
            assert wire.sent == []
    with sending() as (made, wire):
        for _ in range(5):
            made.circuit_breaker.record_failure()
        with pytest.raises(BrokerError) as opened:
            await made.place_order("AAPL", "buy", 1, "limit", 1.5)
        assert getattr(opened.value, "error_code", "") != ORDER_OUTCOME_UNKNOWN
        assert wire.sent == []


@pytest.mark.parametrize("is_paper", [False, True], ids=["live", "paper"])
async def test_a_failing_preparation_keeps_no_sell_in(
    is_paper: bool, manual_clock: ManualClock
) -> None:
    """준비의 보유의 조회만 실패해 열린 차단기는 매수를 막고 매도를 지나가게 한다.

    지나간 매도가 답을 받지 못하거나 매수가 방금 실패했으면 회복의 시간까지 매도도
    막는다.
    """
    host = PAPER if is_paper else LIVE
    for lost in ("", "sell", "buy"):
        made, wire = _desk(is_paper=is_paper)
        breaker = made.circuit_breaker
        for side in SIDES:
            await made.prepare_order("AAPL", side)
        if lost == "buy":
            wire.replies[f"{host}{ORDER_PATH}"] = Reply(error=TimeoutError())
            assert await _order_end(made, wire, "buy") == (1, True)
            wire.replies[f"{host}{ORDER_PATH}"] = Reply.of(SENT)
        held = wire.replies[f"{host}{BALANCE_PATH}"]
        wire.replies[f"{host}{BALANCE_PATH}"] = Reply(status=500)
        while breaker._state != "open":
            with pytest.raises(BrokerError, match="찾지 못했습니다"):
                await made.prepare_order("NOSUCH", "sell")
        wire.replies[f"{host}{BALANCE_PATH}"] = held
        assert await _order_end(made, wire, "buy") == (0, True), lost
        if lost == "sell":
            wire.replies[f"{host}{ORDER_PATH}"] = Reply(error=TimeoutError())
            assert await _order_end(made, wire, "sell") == (1, True)
            wire.replies[f"{host}{ORDER_PATH}"] = Reply.of(SENT)
        kept = lost != ""
        assert await _order_end(made, wire, "sell") == (int(not kept), kept), lost
        assert breaker._state == "open"
        manual_clock.advance(60.0)
        assert await _order_end(made, wire, "sell") == (1, False), lost


async def _order_end(made: Any, wire: Any, side: str) -> tuple[int, bool]:
    """그 주문이 나간 수와 실패했는지."""
    before = len(_orders(wire))
    try:
        await made.place_order("AAPL", side, 1, "limit", 1.5)
    except BrokerError:
        return len(_orders(wire)) - before, True
    return len(_orders(wire)) - before, False


async def test_an_unforeseen_error_after_sending_is_not_a_refusal() -> None:
    """보낸 뒤의 모르는 예외는 거부의 꼴로 나가지 않는다."""
    with sending() as (made, wire):
        wire.script = [lambda: RuntimeError("fake")]
        with pytest.raises(APIError) as caught:
            await made.place_order("AAPL", "buy", 1, "limit", 1.5)
        assert caught.value.error_code == ORDER_OUTCOME_UNKNOWN
        assert len(wire.sent) == 1


async def test_the_token_is_issued_once_before_the_order() -> None:
    """만료된 토큰은 주문의 앞에서 한 번 새로 받는다."""
    _reset_token_cache()
    made, wire = _desk()
    wire.replies[f"{LIVE}/oauth2/tokenP"] = Reply.of({"access_token": "fake-new"})
    made.token_expires_at = clock.now(UTC) - timedelta(seconds=1)
    try:
        await made.prepare_order("AAPL", "buy")
        await made.place_order("AAPL", "buy", 10, "limit", 145.25)
    finally:
        _reset_token_cache()
    paths = [url.removeprefix(LIVE) for _, url, _ in _orders(wire)]
    assert paths == ["/oauth2/tokenP", ORDER_PATH]


def test_the_values_cover_both_environments() -> None:
    assert set(CODES) == set(product((False, True), SIDES))
    assert set(CODES.values()) == set(ORDER_TRS)
