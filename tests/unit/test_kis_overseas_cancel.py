"""해외의 취소의 요청과 거래소와 되풀이 (#3965 5c, 스펙 broker-adapter/09 「취소」).

기대는 이슈와 스펙의 표에서 손으로 적었다. 증권사와 종목 파일의 서버만 가짜이고 요청과
응답의 읽기와 재시도와 차단기는 실제다.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from ante.account.timezone import day_zone_of
from ante.broker.exceptions import (
    APIError,
    BrokerError,
    CancelUnconfirmedError,
    CircuitOpenError,
    IncompleteListError,
    OrderNotFoundError,
)
from ante.core import clock
from tests.conftest import ManualClock
from tests.unit._breaker_matrix import MODEL, AnyWire
from tests.unit._kis_wire import trip
from tests.unit.kis_overseas_adapter_kit import (
    CANCEL_PATH,
    FILLS_PATH,
    LIVE,
    OPEN_ORDERS_PATH,
    ORDER_PATH,
    PAPER,
    master_replies,
    overseas,
)
from tests.unit.kis_overseas_orders import CUTS, TODAY, cut, fill_row, pages_of
from tests.unit.kis_overseas_wallet import FILES
from tests.unit.kis_overseas_wire import Reply
from tests.unit.test_kis_order_outcome_unknown import Outcome, _status
from tests.unit.test_kis_overseas_order_ends import REFUSALS, SHAPES, counted

NOW = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
"뉴욕의 12월 28일 10시."
NUMBER, CANCEL_NUMBER = "0030138295", "0030138301"
TAKEN = {"rt_cd": "0", "output": {"ODNO": CANCEL_NUMBER}}
CODES = {False: "TTTT1004U", True: "VTTT1004U"}
PLACES = {
    "AAPL": ("NASD", "AAPL"),
    "BRK.B": ("NYSE", "BRK/B"),
    "SPY": ("AMEX", "SPY"),
}


class Desk:
    """주문과 취소와 두 목록에 답하는 연결과 어댑터. ``pages`` 는 목록의 쪽들이다."""

    def __init__(self, *, is_paper: bool = False) -> None:
        self.host = PAPER if is_paper else LIVE
        self.pages = pages_of([])
        self.adapter, self.wire = overseas(
            {
                **master_replies(FILES),
                f"{self.host}{ORDER_PATH}": Reply.of(
                    {"rt_cd": "0", "output": {"ODNO": NUMBER}}
                ),
                f"{self.host}{CANCEL_PATH}": Reply.of(TAKEN),
                f"{self.host}{FILLS_PATH}": self._page,
                f"{self.host}{OPEN_ORDERS_PATH}": self._page,
            },
            is_paper=is_paper,
            **{"retry.max_retries_query": 0},
        )

        async def at_once() -> None:
            return None

        self.adapter._rate_limit_wait = at_once  # type: ignore[method-assign]

    def _page(self, params: dict[str, str]) -> Reply:
        cursor = params["CTX_AREA_NK200"]
        body, mark = self.pages[int(cursor[1:]) if cursor else 0]
        return Reply.of({"rt_cd": "0", **body}, tr_cont=mark)

    async def load(self) -> None:
        """종목의 목록을 받아 둔다."""
        await self.adapter.get_instruments()

    async def place(self, symbol: str = "AAPL") -> str:
        await self.adapter.prepare_order(symbol, "buy")
        return await self.adapter.place_order(symbol, "buy", 10.0, "limit", 145.25)

    async def cancel(self, number: str = NUMBER) -> tuple[str, str] | None:
        """나간 취소의 거래소와 표기. 요청이 없었으면 없다. 다른 요청은 0이다."""
        before = len(self.wire.calls)
        listing = self.adapter._listing
        with patch.object(listing, "start", side_effect=AssertionError("받기")):
            with pytest.raises(BrokerError) as caught:
                await self.adapter.cancel_order(number)
        calls = self.wire.calls[before:]
        if not calls:
            assert not isinstance(caught.value, APIError | CancelUnconfirmedError)
            assert "거래소를 모릅니다" in str(caught.value)
            assert not self.adapter.refuses_cancel(caught.value)
            return None
        assert isinstance(caught.value, CancelUnconfirmedError)
        [(method, url, options)] = calls
        assert (method, url) == ("POST", f"{self.host}{CANCEL_PATH}")
        assert options["json"]["ORGN_ODNO"] == number
        return options["json"]["OVRS_EXCG_CD"], options["json"]["PDNO"]


@pytest.fixture(autouse=True)
def hand() -> Iterator[ManualClock]:
    made = ManualClock(NOW)
    with clock.use_clock(made):
        yield made


# ── 요청의 표 ──


async def test_the_six_requests() -> None:
    """환경 둘과 거래소 셋의 주소와 거래 코드와 바디와 시간 제한. 끝은 참이 아니다."""
    seen = set()
    for is_paper, code in CODES.items():
        for symbol, (exchange, original) in PLACES.items():
            desk = Desk(is_paper=is_paper)
            desk.adapter._timeout_order, limits = 7.5, []
            number = await desk.place(symbol)
            real, before = asyncio.timeout, len(desk.wire.calls)

            def noted(
                seconds: float | None, limits: list[Any] = limits, real: Any = real
            ) -> Any:
                limits.append(seconds)
                return real(seconds)

            with patch.object(asyncio, "timeout", noted):
                with pytest.raises(CancelUnconfirmedError) as caught:
                    await desk.adapter.cancel_order(number)
            assert caught.value.number == CANCEL_NUMBER
            [(method, url, options)] = desk.wire.calls[before:]
            host = PAPER if is_paper else LIVE
            path = "/uapi/overseas-stock/v1/trading/order-rvsecncl"
            assert (method, url) == ("POST", f"{host}{path}")
            assert options["headers"]["tr_id"] == code
            assert options["json"] == {
                "CANO": "12345678",
                "ACNT_PRDT_CD": "01",
                "OVRS_EXCG_CD": exchange,
                "PDNO": original,
                "ORGN_ODNO": NUMBER,
                "RVSE_CNCL_DVSN_CD": "02",
                "ORD_QTY": "10",
                "OVRS_ORD_UNPR": "0",
                "ORD_SVR_DVSN_CD": "0",
            }
            assert options["allow_redirects"] is False
            assert limits == [7.5]
            seen.add((code, exchange))
    assert len(seen) == 6


async def test_a_number_that_cannot_be_read_is_blank() -> None:
    for output in (None, [], {}, {"ODNO": ""}, {"ODNO": None}, {"ODNO": 7}):
        desk = Desk()
        await desk.place()
        body = {"rt_cd": "0", "output": output}
        desk.wire.replies[f"{LIVE}{CANCEL_PATH}"] = Reply.of(body)
        with pytest.raises(CancelUnconfirmedError) as caught:
            await desk.adapter.cancel_order(NUMBER)
        assert caught.value.number == "", output


# ── 거래소의 출처 ──

type Case = Callable[[Desk], Awaitable[None]]


def _row(**cells: Any) -> dict[str, Any]:
    given = {"odno": NUMBER, "pdno": "BRK/B", "ovrs_excg_cd": "NYSE", **cells}
    return fill_row(**given)


def _reads(
    *rows: Any, shape: str = "", way: str = "history", load: bool = False
) -> Case:
    """그 행의 목록을 한 번 읽는다. ``shape`` 가 있으면 그 꼴로 끊긴 목록이다."""

    async def read(desk: Desk) -> None:
        if load:
            await desk.load()
        limit = 40 if way == "open" else 20
        desk.pages = cut(shape, limit, list(rows)) if shape else pages_of(list(rows))
        asked = {
            "history": lambda: desk.adapter.get_order_history("20261220", TODAY),
            "open": desk.adapter.get_pending_orders,
            "status": lambda: desk.adapter.get_order_status("none"),
            "ends": lambda: desk.adapter.cancel_ends("20261220"),
        }[way]
        with suppress(IncompleteListError, OrderNotFoundError, json.JSONDecodeError):
            await asked()

    return read


async def _placed(desk: Desk) -> None:
    await desk.place("SPY")


async def _placed_then_read(desk: Desk) -> None:
    await desk.place("SPY")
    await _reads(_row())(desk)


async def _read_then_placed(desk: Desk) -> None:
    await _reads(_row(ord_dt="20261231"))(desk)
    await desk.place("SPY")


BRK, SPY = ("NYSE", "BRK/B"), ("AMEX", "SPY")
OLD = {"pdno": "SPY", "ovrs_excg_cd": "AMEX", "ord_dt": "20261224"}
SOURCES: dict[str, tuple[Case, tuple[str, str] | None]] = {
    "낸 기억": (_placed, SPY),
    "낸 기억이 목록의 행을 이긴다": (_placed_then_read, SPY),
    "낸 기억이 앞서 읽은 뒤의 날짜의 행을 이긴다": (_read_then_placed, SPY),
    "아무것도 없음": (_reads(), None),
    "목록만 받아 둠": (_reads(load=True), None),
    "다른 번호의 행": (_reads(_row(odno="0000000009"), load=True), None),
    "온전한 체결 내역": (_reads(_row()), BRK),
    "온전한 미체결": (_reads(_row(), way="open"), BRK),
    "주문의 상태의 물음": (_reads(_row(), way="status"), BRK),
    "취소의 확인의 물음": (_reads(_row(), way="ends"), BRK),
    "0을 뗀 번호의 행": (_reads(_row(odno="30138295")), BRK),
    "끊긴 체결 내역": (_reads(_row(), shape=CUTS[0]), BRK),
    "끊긴 미체결": (_reads(_row(), shape=CUTS[0], way="open"), BRK),
    "끊긴 취소의 확인의 물음": (_reads(_row(), shape=CUTS[0], way="ends"), BRK),
    "거래소가 빈 행, 목록이 앎": (_reads(_row(ovrs_excg_cd=""), load=True), BRK),
    "거래소가 빈 행, 목록이 없음": (_reads(_row(ovrs_excg_cd="")), None),
    "거래소가 빈 행, 모르는 종목": (
        _reads(_row(ovrs_excg_cd="", pdno="NOSUCH"), load=True),
        None,
    ),
    "종목이 빈 행": (_reads(_row(pdno=""), _row(odno="0000000009")), None),
    "거래소가 미국이 아닌 행": (
        _reads(_row(ovrs_excg_cd="TKSE"), _row(odno="0000000009"), load=True),
        None,
    ),
    "읽히지 않는 행의 옆": (_reads({"odno": 7}, _row()), BRK),
    "같은 번호의 두 날, 뒤의 날이 뒤": (_reads(_row(**OLD), _row()), BRK),
    "같은 번호의 두 날, 뒤의 날이 앞": (_reads(_row(), _row(**OLD)), BRK),
    "앞선 날짜의 같은 번호만": (_reads(_row(**OLD)), None),
    "바로 앞의 날의 같은 번호만": (_reads(_row(ord_dt="20261227")), None),
    "하루 뒤로 적힌 행": (_reads(_row(ord_dt="20261229")), BRK),
    "뒤의 날의 다른 종목, 거래소가 빔": (
        _reads(_row(ord_dt="20261224"), _row(pdno="AAPL", ovrs_excg_cd="")),
        None,
    ),
    "같은 날의 두 행, 하나는 거래소가 빔": (
        _reads(_row(), _row(ovrs_excg_cd="")),
        BRK,
    ),
}


@pytest.mark.parametrize("name", SOURCES)
async def test_the_exchange_comes_from_the_first_source_that_answers(name: str) -> None:
    """모르면 요청이 0이고, 알면 취소 하나뿐이다. 조회와 종목 파일의 받기는 0이다."""
    read, expected = SOURCES[name]
    desk = Desk()
    await read(desk)
    assert await desk.cancel() == expected
    assert await desk.cancel("30138295") == expected


@pytest.mark.parametrize("shape", CUTS)
@pytest.mark.parametrize("way", ["history", "open", "ends"])
async def test_every_torn_list_fills_the_table(shape: str, way: str) -> None:
    desk = Desk()
    await _reads(_row(), shape=shape, way=way)(desk)
    assert await desk.cancel() == BRK


async def test_the_table_is_empty_after_a_restart_and_after_the_day(
    hand: ManualClock,
) -> None:
    """다시 띄우거나 계좌의 하루가 바뀌면 다음에 읽은 목록이 채울 때까지 모른다."""
    desk = Desk()
    await desk.place("SPY")
    hand.advance(3600.0 * 13)
    assert await desk.cancel() == SPY
    hand.advance(3600.0 * 2)
    assert await desk.cancel() is None
    await _reads(_row(ord_dt="20261229"))(desk)
    assert await desk.cancel() == BRK
    again = Desk()
    assert await again.cancel() is None
    await _reads(_row(ord_dt="20261229"))(again)
    assert await again.cancel() == BRK


@pytest.mark.parametrize(
    "at",
    [
        datetime(2026, 12, 28, 5, 0, tzinfo=UTC),
        datetime(2026, 12, 28, 14, 59, tzinfo=UTC),
        datetime(2026, 12, 28, 15, 0, tzinfo=UTC),
        datetime(2026, 12, 29, 4, 59, tzinfo=UTC),
    ],
    ids=["현지의 처음", "한국의 자정 앞", "한국의 자정", "현지의 끝"],
)
async def test_an_order_of_the_local_day_is_known_all_day(at: datetime) -> None:
    """현지의 오늘의 행은 하루의 어느 때에도 알고, 어제의 행은 모른다."""
    with clock.use_clock(ManualClock(at)):
        for day, expected in ((TODAY, BRK), ("20261227", None)):
            desk = Desk()
            await _reads(_row(ord_dt=day))(desk)
            assert await desk.cancel() == expected


@pytest.mark.parametrize("stored", ["America/New_York", "Asia/Seoul", "UTC"])
def test_the_day_of_the_account_is_the_day_of_the_market(stored: str) -> None:
    """저장된 시간대와 상관없이 해외의 통장의 하루는 현지의 하루다."""
    assert day_zone_of("kis-overseas", stored) == ZoneInfo("America/New_York")


async def test_nothing_is_sent_without_a_connection() -> None:
    desk = Desk()
    await desk.place()
    await desk.adapter.disconnect()
    before = len(desk.wire.calls)
    with pytest.raises(BrokerError, match="연결되지 않았습니다"):
        await desk.adapter.cancel_order(NUMBER)
    assert len(desk.wire.calls) == before


# ── 남은 수량 ──


async def _sent_quantity(desk: Desk, number: str = NUMBER) -> str | None:
    """나간 취소의 수량. 요청이 없었으면 없다."""
    before = len(desk.wire.calls)
    with pytest.raises(BrokerError):
        await desk.adapter.cancel_order(number)
    calls = desk.wire.calls[before:]
    assert len(calls) <= 1
    return calls[0][2]["json"]["ORD_QTY"] if calls else None


def _left(filled: float, left: float, **cells: Any) -> dict[str, Any]:
    return fill_row(NUMBER, 10, filled, left, **cells)


QUANTITIES: dict[str, tuple[bool, list[tuple[Any, ...]], str | None]] = {
    "낸 뒤 읽지 않음": (True, [], "10"),
    "읽은 행": (True, [(_left(4, 6),)], "6"),
    "거래소만 다른 행": (True, [(_left(4, 6, ovrs_excg_cd="NYSE"),)], "6"),
    "뒤에 읽은 값": (True, [(_left(4, 6),), (_left(7, 3),)], "3"),
    "뒤에 읽은 값이 더 크다": (True, [(_left(7, 3),), (_left(4, 6),)], "6"),
    "다시 띄운 뒤": (False, [(_left(4, 6),)], "6"),
    "다시 띄우고 읽지 않음": (False, [], None),
    "앞선 날짜의 같은 번호": (True, [(_left(1, 9, ord_dt="20261220"),)], "10"),
    "두 날짜가 섞임": (False, [(_left(4, 6), _left(1, 9, ord_dt="20261220"))], "6"),
    "같은 날의 두 행": (False, [(_left(4, 6), _left(0, 10))], "6"),
    "전량 체결": (True, [(_left(10, 0),)], None),
    "취소된 행": (True, [(_left(4, 0),)], None),
    "0 뒤에 다시 남음": (True, [(_left(4, 0),), (_left(4, 6),)], "6"),
    "음수의 행": (True, [(_left(4, -6),)], "10"),
    "음수의 행만": (False, [(_left(4, -6),)], None),
    **{
        f"{kind}이 다른 전량 체결, {when}": (True, lists, left)
        for kind, row in {
            "종목": _left(10, 0, pdno="KO", ovrs_excg_cd="NYSE"),
            "방향": _left(10, 0, sll_buy_dvsn_cd="01"),
            "주문 수량": fill_row(NUMBER, 20, 20, 0),
        }.items()
        for when, lists, left in (
            ("혼자", [(row,)], "10"),
            ("우리 행의 뒤", [(_left(4, 6),), (row,)], "6"),
            ("우리 행의 앞", [(row,), (_left(4, 6),)], "6"),
            ("한 목록의 앞", [(row, _left(4, 6))], "6"),
            ("한 목록의 뒤", [(_left(4, 6), row)], "6"),
        )
    },
    "다시 띄운 뒤의 다른 종목": (
        False,
        [(_left(4, 6),), (_left(10, 0, pdno="KO", ovrs_excg_cd="NYSE"),)],
        None,
    ),
    "소수": (False, [(_left(4, 5.5),)], None),
}
"낸 주문인지, 차례로 읽은 목록, 나간 수량."


@pytest.mark.parametrize("name", QUANTITIES)
@pytest.mark.parametrize("way", ["history", "open", "ends"])
async def test_the_quantity_is_what_was_last_read_to_be_left(
    name: str, way: str
) -> None:
    placed, lists, expected = QUANTITIES[name]
    desk = Desk()
    if placed:
        await desk.place()
    for rows in lists:
        await _reads(*rows, way=way)(desk)
    assert await _sent_quantity(desk) == expected
    if expected is not None:
        body = desk.wire.calls[-1][2]["json"]
        assert (body["OVRS_EXCG_CD"], body["PDNO"]) == ("NASD", "AAPL")


@pytest.mark.parametrize("ways", [("history", "open"), ("open", "history"), ("open",)])
async def test_the_lists_alone_are_enough_for_a_cancel_sent_once(
    ways: tuple[str, ...],
) -> None:
    """Ante가 내지 않은 주문도 목록을 읽은 뒤에는 거래소와 남은 수량을 알고 나간다."""
    desk = Desk()
    for way in ways:
        await _reads(_row(ft_ord_qty="1", nccs_qty="1"), way=way)(desk)
    before = len(desk.wire.calls)
    with pytest.raises(CancelUnconfirmedError) as caught:
        await desk.adapter.cancel_order(NUMBER, once=True)
    assert caught.value.number == CANCEL_NUMBER
    [(method, url, options)] = desk.wire.calls[before:]
    assert (method, url) == ("POST", f"{LIVE}{CANCEL_PATH}")
    sent = options["json"]
    assert (sent["OVRS_EXCG_CD"], sent["PDNO"], sent["ORD_QTY"]) == (*BRK, "1")


async def test_nothing_left_is_answered_like_a_refusal() -> None:
    """보내지 않지만 거부로 답한다. 번호를 받은 취소가 있으면 확인이 맡는다."""
    desk = Desk()
    await desk.place()
    assert await _sent_quantity(desk, "1") is None
    await _reads(_left(4, 0))(desk)
    before = len(desk.wire.calls)
    with pytest.raises(BrokerError, match="남은 수량이 없습니다") as caught:
        await desk.adapter.cancel_order(NUMBER)
    assert desk.adapter.refuses_cancel(caught.value)
    assert len(desk.wire.calls) == before


# ── 되풀이 ──

MOST = 4
"기본값에서 취소 하나가 나가는 수의 상한."
SENT, REFUSED, FAILED = "보냄", "거부", "실패"


PADDED = ("padded-APBK0919", "padded-APBK0013", "padded-EGW00201", "padded-ZZZZ0001")
SHARED = ("refused-other-name-padded", "refused-two-names", "refused-numbered", *PADDED)
UNCOUNTED = {
    *(f"200/{shape}" for shape in SHARED),
    "200/refused-other-name-301",
    "200/refused-other-name-302",
    "200/refused-numbered-no-code",
    *(
        f"{status}/{shape}"
        for status in (500, 502, 503)
        for shape in (*SHARED, f"one/{MODEL}", "refused-plain-two-names")
    ),
}
"""결과 코드가 거부의 글이라 차단기에 적지 않지만(스펙 10의 「무엇을 세는가」), 다른
칸 때문에 분명한 거부는 아니어서 다시 보내는 답."""


def expected(name: str, *, once: bool = False) -> dict[str, Any]:
    """그 답이 이어질 때의 끝. 거부는 언제나 한 번이고 차단기에 적지 않는다."""
    if name.startswith("200/zero/"):
        return {"sent": 1, "end": SENT, "counted": 0}
    if name in REFUSALS:
        return {"sent": 1, "end": REFUSED, "counted": 0}
    again = counted(name) and not once
    return {
        "sent": MOST if again else 1,
        "end": FAILED,
        "counted": MOST if again and name not in UNCOUNTED else 0,
    }


async def run(
    script: Sequence[Outcome], *, once: bool = False, is_paper: bool = False
) -> dict[str, Any]:
    """실제 ``cancel_order`` 하나를 각본의 답으로 끝까지 보낸다."""
    desk = Desk(is_paper=is_paper)
    await desk.place()
    made, wire, waits = desk.adapter, AnyWire(*script), []
    made._session = wire

    async def wait(attempt: int, *_: Any) -> None:
        waits.append(attempt)

    made._retry_handler.wait_and_log = wait  # type: ignore[method-assign]
    breaker = made.circuit_breaker
    with pytest.raises(BrokerError) as caught:
        await made.cancel_order(NUMBER, once=once)
    error = caught.value
    end = SENT if isinstance(error, CancelUnconfirmedError) else FAILED
    if made.refuses_cancel(error):
        end = REFUSED
    assert {sent for sent, _ in wire.sent} == {CODES[is_paper]}
    assert len({json.dumps(body) for body in wire.bodies}) == 1
    assert len(waits) == len(wire.sent) - 1
    return {
        "sent": len(wire.sent),
        "end": end,
        "counted": breaker.failure_count,
        "error": error,
    }


async def test_every_reply_ends_the_cancel_as_the_table_says() -> None:
    """응답의 격자와 ``once`` 둘과 환경 둘. 거부는 한 번이고 끝은 참이 아니다."""
    assert REFUSALS <= SHAPES.keys()
    wrong, ends = [], Counter[str]()
    for name, answer in SHAPES.items():
        for once in (False, True):
            for is_paper in (False, True):
                got = await run([answer], once=once, is_paper=is_paper)
                error = got.pop("error")
                if got != expected(name, once=once):
                    wrong.append(f"{name} {once} {is_paper}: {got}")
                assert str(error) or not once, name
                ends[got["end"]] += 1
    assert not wrong, (len(wrong), wrong[:40])
    assert ends[REFUSED] == 4 * len(REFUSALS) and ends[SENT] == 72


@pytest.mark.parametrize("before", [1, 2, 3])
async def test_a_refusal_after_other_failures_is_not_sent_again(before: int) -> None:
    """앞의 실패의 뒤에 온 거부도 거기서 끝나고 표지를 지닌다."""
    for first in ("timeout", "200/one/EGW00201", "503/absent/absent"):
        for name in sorted(REFUSALS):
            got = await run([*[SHAPES[first]] * before, SHAPES[name]])
            assert (got["sent"], got["end"]) == (before + 1, REFUSED), (first, name)
            assert got["counted"] == before


async def test_the_refusal_keeps_the_text_of_the_broker() -> None:
    said = {"rt_cd": "1", "msg_cd": "40330000", "msg1": "이미 취소된 주문입니다"}
    for once in (False, True):
        got = await run([_status(200, json.dumps(said))], once=once)
        assert type(got["error"]) is APIError
        assert (got["error"].error_code, got["end"]) == ("40330000", REFUSED)
        assert "이미 취소된 주문입니다" in str(got["error"])


@pytest.mark.parametrize("once", [False, True])
async def test_a_failure_before_sending_is_told_and_is_no_refusal(once: bool) -> None:
    """토큰의 확인이 실패하거나 차단기가 막으면 나가지 않고 글이 있는 오류다."""
    for error in (TimeoutError(), ConnectionResetError(), RuntimeError("closed")):
        desk = Desk()
        await desk.place()

        async def fails(error: Exception = error) -> None:
            raise error

        desk.adapter._ensure_authenticated = fails  # type: ignore[method-assign]
        before = len(desk.wire.calls)
        with pytest.raises(BrokerError) as caught:
            await desk.adapter.cancel_order(NUMBER, once=once)
        assert str(caught.value)
        assert not desk.adapter.refuses_cancel(caught.value)
        assert len(desk.wire.calls) == before
    desk = Desk()
    await desk.place()
    trip(desk.adapter.circuit_breaker)
    before = len(desk.wire.calls)
    with pytest.raises(CircuitOpenError):
        await desk.adapter.cancel_order(NUMBER, once=once)
    assert len(desk.wire.calls) == before


async def test_a_breaker_opened_by_queries_lets_the_cancel_through() -> None:
    desk = Desk()
    await desk.place()
    breaker = desk.adapter.circuit_breaker
    while breaker._state != "open":
        breaker.record_failure()
    assert await desk.cancel() == PLACES["AAPL"]


async def test_the_repeats_carry_the_quantity_of_the_first() -> None:
    """되풀이의 사이에 새로 읽은 남은 수량은 다음 취소부터 싣는다."""
    desk = Desk()
    await desk.place()
    wire = desk.wire
    wire.replies[f"{LIVE}{CANCEL_PATH}"] = Reply(error=TimeoutError())

    async def read(*_: Any) -> None:
        await _reads(_left(4, 6))(desk)

    desk.adapter._retry_handler.wait_and_log = read  # type: ignore[method-assign]
    for _ in range(2):
        with pytest.raises(APIError):
            await desk.adapter.cancel_order(NUMBER)
    sent = [o["json"]["ORD_QTY"] for _, url, o in wire.calls if CANCEL_PATH in url]
    assert sent == ["10"] * MOST + ["6"] * MOST


@pytest.mark.parametrize("refused", [False, True], ids=["lost", "refused"])
async def test_only_lost_answers_open_the_breaker(refused: bool) -> None:
    """답을 이어서 잃으면 차단기가 열려 다음 취소가 막힌다. 거부는 열지 않는다."""
    desk = Desk()
    await desk.place()
    said = Reply.of({"rt_cd": "1", "msg_cd": "40330000", "msg1": "거부"})
    lost = Reply(error=TimeoutError())
    desk.wire.replies[f"{LIVE}{CANCEL_PATH}"] = said if refused else lost

    async def at_once(*_: Any) -> None:
        return None

    desk.adapter._retry_handler.wait_and_log = at_once  # type: ignore[method-assign]
    for _ in range(10):
        with pytest.raises(BrokerError) as caught:
            await desk.adapter.cancel_order(NUMBER)
    assert isinstance(caught.value, CircuitOpenError) is not refused
    assert desk.adapter.circuit_breaker._state == ("closed" if refused else "open")
