"""해외 어댑터의 뼈대와 현재가 (#3932).

증권사와 마스터 파일의 서버는 가짜 세션(``kis_overseas_wire``)이다. 기대는 글자로
적는다.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from typing import Any

import aiohttp
import pytest

from ante.broker import kis_overseas
from ante.broker.exceptions import APIError, BrokerError
from ante.broker.kis_overseas import KISOverseasAdapter, OverseasQuery
from ante.broker.kis_response import KISOverseasPrice
from ante.broker.models import StopLimitTerms
from tests.conftest import ManualClock
from tests.unit._async_test_utils import until
from tests.unit.kis_overseas_adapter_kit import (
    CONFIG,
    LIVE,
    PAPER,
    PRICE_PATH,
    master_replies,
    overseas,
)
from tests.unit.kis_overseas_master import masters, row
from tests.unit.kis_overseas_replies import price_body, records
from tests.unit.kis_overseas_wire import FakeWire, Reply
from tests.unit.kis_query_matrix import ABSENT, VALUES

FILES = masters(
    {
        "NAS": [row("NAS", "AAPL"), row("NAS", "TSLA"), row("NAS", "DUP")],
        "NYS": [row("NYS", "KO"), row("NYS", "BRK/B"), row("NYS", "DUP")],
        "AMS": [row("AMS", "SPY", kind="3")],
    }
)


def _priced(body: Any = None, *, is_paper: bool = False) -> tuple[Any, FakeWire]:
    """마스터를 답하고 현재가에 ``body`` 를 답하는 증권사에 붙은 어댑터."""
    host = PAPER if is_paper else LIVE
    answer = price_body() if body is None else body
    replies = {**master_replies(FILES), f"{host}{PRICE_PATH}": Reply.of(answer)}
    return overseas(replies, is_paper=is_paper)


def _api_calls(wire: FakeWire) -> list[tuple[str, str, dict[str, Any]]]:
    """증권사의 API로 나간 요청(공개 마스터 파일의 받기는 뺀다)."""
    return [call for call in wire.calls if "koreainvestment" in call[1]]


# ── 현재가의 요청 ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("is_paper", [False, True], ids=["live", "paper"])
@pytest.mark.parametrize(
    ("symbol", "exchange", "original"),
    [
        ("AAPL", "NAS", "AAPL"),
        ("KO", "NYS", "KO"),
        ("SPY", "AMS", "SPY"),
        ("BRK.B", "NYS", "BRK/B"),
    ],
)
async def test_the_price_request(
    symbol: str, exchange: str, original: str, is_paper: bool
) -> None:
    body = price_body(rsym=f"D{exchange}{original}", last="12.3400")
    adapter, wire = _priced(body, is_paper=is_paper)
    assert await adapter.get_current_price(symbol) == 12.34
    [(method, url, options)] = _api_calls(wire)
    host = (
        "https://openapivts.koreainvestment.com:29443"
        if is_paper
        else "https://openapi.koreainvestment.com:9443"
    )
    assert (method, url) == ("GET", f"{host}/uapi/overseas-price/v1/quotations/price")
    assert options["params"] == {"AUTH": "", "EXCD": exchange, "SYMB": original}
    assert options["headers"]["tr_id"] == "HHDFS00000300"
    assert set(options) == {"params", "headers"}


async def test_the_master_files_are_asked_without_credentials() -> None:
    adapter, wire = _priced(price_body(rsym=""))
    await adapter.get_current_price("AAPL")
    await adapter.get_current_price("KO")
    downloads = [call for call in wire.calls if "koreainvestment" not in call[1]]
    assert len(downloads) == 3
    assert all(options == {"allow_redirects": False} for _, _, options in downloads)
    assert len(_api_calls(wire)) == 2


@pytest.mark.parametrize("name", records("price"))
async def test_recorded_replies_are_read(name: str) -> None:
    """명세의 예시(와, 생기면 실제 응답)를 그 요청의 종목으로 묻는다."""
    record = records("price")[name]
    asked = record["request"]["params"]
    files = masters({asked["EXCD"]: [row(asked["EXCD"], asked["SYMB"])]})
    adapter, wire = overseas(
        {
            **master_replies(files),
            f"{LIVE}{PRICE_PATH}": Reply.of(record["response"]["body"]),
        }
    )
    price = await adapter.get_current_price(asked["SYMB"].replace("/", "."))
    assert price == float(record["response"]["body"]["output"]["last"]) > 0
    assert _api_calls(wire)[0][2]["params"] == asked


def test_the_spec_example_is_there() -> None:
    assert "spec/price" in records("price")


# ── 현재가의 값 ─────────────────────────────────────────────────────────────

READ = {
    "int_str": 12345.0,
    "dec_str": 1234.5,
    "spaced_str": 12.0,
    "exp_str": 1000.0,
    "underscore_str": 1000.0,
    "fullwidth_str": 12.0,
    "json_int": 12345.0,
    "json_float": 1234.5,
}


async def _asked(body: dict[str, Any], symbol: str = "TSLA") -> float | str:
    """값이거나 오류의 종류. 어느 쪽이든 증권사에 한 번 물었다."""
    adapter, wire = _priced(body)
    try:
        answer: float | str = await adapter.get_current_price(symbol)
    except json.JSONDecodeError as exc:
        assert exc.msg == "응답의 출력을 해석하지 못했다"
        answer = "malformed"
    assert len(_api_calls(wire)) == 1
    return answer


@pytest.mark.parametrize("kind", [name for name, _ in VALUES])
async def test_only_finite_positive_prices_are_values(kind: str) -> None:
    value = dict(VALUES)[kind]
    body = price_body(last=value)
    if value is ABSENT:
        del body["output"]["last"]
    assert await _asked(body) == READ.get(kind, "malformed")


def test_the_value_table_is_complete() -> None:
    assert len(VALUES) == len(dict(VALUES)) == 25
    assert len(READ) == 8


@pytest.mark.parametrize(
    ("last", "expected"),
    [("1091.2600", 1091.26), ("0.0001", 0.0001), (" 12.3456", 12.3456)],
)
async def test_prices_are_not_cut_or_rounded(last: str, expected: float) -> None:
    answer = await _asked(price_body(last=last))
    assert isinstance(answer, float)
    assert answer == expected


@pytest.mark.parametrize(
    "output", [ABSENT, None, [], [{"last": "1"}], {}, "text", 0, True]
)
async def test_an_output_of_another_shape_is_malformed(output: Any) -> None:
    body = {**price_body(), "output": output}
    if output is ABSENT:
        del body["output"]
    assert await _asked(body) == "malformed"


async def test_the_previous_close_never_stands_in() -> None:
    assert await _asked(price_body(last="", base="1091.2600")) == "malformed"


async def test_a_time_in_the_reply_changes_nothing() -> None:
    """현재가에는 시각이 없다. 응답에 생겨도 장이 닫힌 때의 값을 가르지 않는다."""
    body = price_body(xymd="19990101", xhms="000000", tvol="0", sign="0")
    assert await _asked(body) == 1091.26


@pytest.mark.parametrize(
    ("rsym", "symbol", "expected"),
    [
        ("DNASTSLA", "TSLA", 1091.26),
        ("RNASTSLA", "TSLA", 1091.26),
        (ABSENT, "TSLA", 1091.26),
        ("", "TSLA", 1091.26),
        ("   ", "TSLA", 1091.26),
        ("DNYSBRK/B", "BRK.B", 1091.26),
        ("DNYSBRK.B", "BRK.B", "malformed"),
        ("DNASAAPL", "TSLA", "malformed"),
        ("DNYSTSLA", "TSLA", "malformed"),
        ("DNASDTSLA", "TSLA", "malformed"),
        ("NASTSLA", "TSLA", "malformed"),
        ("DNASTSLAX", "TSLA", "malformed"),
        ("DNASTSL", "TSLA", "malformed"),
        ("dnastsla", "TSLA", "malformed"),
        ("D", "TSLA", "malformed"),
        (None, "TSLA", "malformed"),
        (0, "TSLA", "malformed"),
        (False, "TSLA", "malformed"),
        ([], "TSLA", "malformed"),
        (["DNASTSLA"], "TSLA", "malformed"),
        ({}, "TSLA", "malformed"),
    ],
)
async def test_the_reply_must_be_for_the_asked_symbol(
    rsym: Any, symbol: str, expected: float | str
) -> None:
    body = price_body(rsym=rsym)
    if rsym is ABSENT:
        del body["output"]["rsym"]
    assert await _asked(body, symbol) == expected


def test_the_model_reads_without_an_adapter() -> None:
    assert KISOverseasPrice.from_body(price_body(), "NASTSLA").price == 1091.26


async def test_a_refusal_of_the_broker_is_a_broker_error() -> None:
    body = {"rt_cd": "1", "msg_cd": "FAKE0001", "msg1": "거부"}
    replies = {**master_replies(FILES), f"{LIVE}{PRICE_PATH}": Reply.of(body)}
    adapter, _ = overseas(replies, **{"retry.max_retries_query": 0})
    with pytest.raises(APIError, match="FAKE0001"):
        await adapter.get_current_price("TSLA")


# ── 묻지 않는 것 ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("symbol", "reason"),
    [
        ("NOPE", "모르는 종목"),
        ("aapl", "모르는 종목"),
        ("BRK/B", "모르는 종목"),
        (" AAPL", "모르는 종목"),
        ("5930", "모르는 종목"),
        ("", "모르는 종목"),
        ("DUP", "겹친 종목"),
    ],
)
async def test_symbols_without_an_exchange_are_not_asked(
    symbol: str, reason: str
) -> None:
    adapter, wire = _priced()
    with pytest.raises(BrokerError, match=reason):
        await adapter.get_current_price(symbol)
    assert _api_calls(wire) == []


async def test_a_listing_that_did_not_load_asks_nothing() -> None:
    replies = {url: Reply(status=404) for url in master_replies(FILES)}
    adapter, wire = overseas(replies)
    with pytest.raises(BrokerError, match="받지 못했습니다"):
        await adapter.get_current_price("AAPL")
    with pytest.raises(BrokerError, match="받지 못했습니다"):
        await adapter.get_instruments()
    assert len(wire.calls) == 1


async def test_questions_before_connecting_leave_no_interval(
    manual_clock: ManualClock,
) -> None:
    """연결 전의 물음은 목록에 닿기 전에 거부되고, 연결하면 곧바로 답한다."""
    adapter, wire = overseas(connected=False)
    for question in (adapter.get_current_price("AAPL"), adapter.get_instruments()):
        with pytest.raises(BrokerError, match="연결되지 않았습니다"):
            await question
    ready, wire = _priced(price_body(rsym=""))
    adapter._session, adapter.is_connected = wire, True
    adapter.access_token = ready.access_token
    adapter.token_expires_at = ready.token_expires_at
    assert await adapter.get_current_price("AAPL") == 1091.26


async def test_disconnecting_ends_the_questions() -> None:
    adapter, wire = _priced(price_body(rsym=""))
    await adapter.get_current_price("AAPL")
    sent = len(wire.calls)
    await adapter.disconnect()
    with pytest.raises(BrokerError, match="연결되지 않았습니다"):
        await adapter.get_current_price("AAPL")
    with pytest.raises(BrokerError, match="연결되지 않았습니다"):
        await adapter._fetch("https://new.real.download.dws.co.kr/x")
    with pytest.raises(BrokerError, match="연결되지 않았습니다"):
        await adapter._get(kis_overseas.PRICE, {})
    assert len(wire.calls) == sent


async def test_disconnecting_during_a_load_is_a_broker_error() -> None:
    """받는 도중에 끊으면 기다리던 물음은 취소가 아니라 ``BrokerError`` 를 받는다."""
    replies = {
        url: Reply(chunks=(b"01",), repeat=True) for url in master_replies(FILES)
    }
    adapter, wire = overseas(replies)
    asked = asyncio.create_task(adapter.get_current_price("AAPL"))
    async with asyncio.timeout(10):
        await until(lambda: wire.open)
        await adapter.disconnect()
        with pytest.raises(BrokerError, match="받지 못했습니다"):
            await asked
    assert _api_calls(wire) == []


@pytest.mark.parametrize("is_paper", [False, True], ids=["live", "paper"])
async def test_a_query_without_a_paper_code_is_not_sent_on_paper(
    is_paper: bool,
) -> None:
    query = OverseasQuery("made-up", "/uapi/made/up", "LIVE0001", None)
    host = PAPER if is_paper else LIVE
    body = {"rt_cd": "0"}
    adapter, wire = overseas(
        {f"{host}/uapi/made/up": Reply.of(body)}, is_paper=is_paper
    )
    if is_paper:
        with pytest.raises(BrokerError, match="모의투자가 지원하지 않는.*made-up"):
            await adapter._get(query, {"A": "1"})
        assert wire.calls == []
    else:
        assert await adapter._get(query, {"A": "1"}) == body
        [(method, _, options)] = wire.calls
        assert (method, options["params"]) == ("GET", {"A": "1"})
        assert options["headers"]["tr_id"] == "LIVE0001"


# ── 주문의 거부 ─────────────────────────────────────────────────────────────

ORDERS = [
    ("place", side, kind, price, stop)
    for side, kind, price, stop in itertools.product(
        ("buy", "sell"),
        ("market", "limit", "stop_limit", "no-such-type"),
        (None, 10.5),
        (None, 11.5),
    )
]


@pytest.mark.parametrize("connected", [False, True])
@pytest.mark.parametrize("is_paper", [False, True], ids=["live", "paper"])
async def test_no_order_is_ever_sent(is_paper: bool, connected: bool) -> None:
    """신규와 정정과 취소의 모든 칸이 요청 없이 거부된다. 토큰도 받지 않는다."""
    adapter, wire = overseas(is_paper=is_paper, connected=connected)
    adapter._session = wire
    adapter.access_token = None
    for _, side, kind, price, stop in ORDERS:
        with pytest.raises(BrokerError, match="주문을 받지 않습니다: 신규"):
            await adapter.place_order("AAPL", side, 1, kind, price, stop)
    with pytest.raises(BrokerError, match="주문을 받지 않습니다: 신규"):
        await adapter.place_order("AAPL", "buy", 1)
    for terms in (None, StopLimitTerms(10.0, 11.0)):
        with pytest.raises(BrokerError, match="주문을 받지 않습니다: 취소"):
            await adapter.cancel_order("1", stop_limit=terms)
    for quantity, price, kind in itertools.product(
        (None, 1), (None, 10.5), ("limit", "market", "stop_limit", "no-such-type")
    ):
        with pytest.raises(BrokerError, match="주문을 받지 않습니다: 정정"):
            await adapter.modify_order(
                "1", quantity=quantity, price=price, order_type=kind
            )
    assert wire.calls == []
    assert len(ORDERS) == 2 * 4 * 2 * 2


@pytest.mark.parametrize("is_paper", [False, True, None])
def test_no_order_type_is_accepted(is_paper: bool | None) -> None:
    config = {} if is_paper is None else {"is_paper": is_paper}
    assert KISOverseasAdapter.accepted_order_types(config) == frozenset()


# ── 아직 없는 조회 ──────────────────────────────────────────────────────────

MISSING = {
    "get_account_balance": ((), "잔고"),
    "get_positions": ((), "보유"),
    "get_account_positions": ((), "대사용 보유"),
    "get_buyable": (("AAPL", 10.0, "limit"), "매수 가능 금액"),
    "get_order_status": (("1",), "주문의 상태"),
    "get_pending_orders": ((), "미체결"),
    "get_order_history": (("20260101", "20260102"), "주문 이력"),
}


@pytest.mark.parametrize("name", MISSING)
async def test_missing_queries_say_what_is_missing(name: str) -> None:
    adapter, wire = overseas()
    args, what = MISSING[name]
    with pytest.raises(BrokerError) as caught:
        await getattr(adapter, name)(*args)
    assert str(caught.value) == f"해외 어댑터에 아직 없는 조회입니다: {what}"
    assert wire.calls == []


async def test_health_is_false_without_a_request() -> None:
    adapter, wire = overseas()
    assert await adapter.health_check() is False
    assert wire.calls == []


# ── 종목 목록 ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("args", [(), ("US",)])
async def test_instruments_are_the_whole_listing(args: tuple[str, ...]) -> None:
    adapter, wire = overseas(master_replies(FILES))
    found = await adapter.get_instruments(*args)
    assert [item["symbol"] for item in found] == ["AAPL", "TSLA", "KO", "BRK.B", "SPY"]
    assert found[3] == {
        "symbol": "BRK.B",
        "name": "한글 BRK/B",
        "name_en": "ENGLISH BRK/B",
        "instrument_type": "stock",
        "listed": True,
    }
    assert found[4]["instrument_type"] == "etf"
    assert _api_calls(wire) == []


@pytest.mark.parametrize("exchange", ["KRX", "NYSE", "NASDAQ", "AMEX", "us", ""])
async def test_instruments_of_another_exchange_are_refused(exchange: str) -> None:
    adapter, wire = overseas(master_replies(FILES))
    with pytest.raises(BrokerError, match="US"):
        await adapter.get_instruments(exchange)
    assert wire.calls == []


# ── 만들기와 연결 ───────────────────────────────────────────────────────────


def test_defaults_are_the_us_market_and_the_config_is_untouched() -> None:
    config = dict(CONFIG)
    adapter = KISOverseasAdapter(config)
    assert (adapter.exchange, adapter.currency) == ("US", "USD")
    assert config == CONFIG
    given = KISOverseasAdapter({**CONFIG, "exchange": "TEST", "currency": "XXX"})
    assert (given.exchange, given.currency) == ("TEST", "XXX")


@pytest.mark.parametrize("key", ["buy_commission_rate", "sell_commission_rate"])
def test_a_missing_rate_is_an_error(key: str) -> None:
    config = {name: value for name, value in CONFIG.items() if name != key}
    with pytest.raises(KeyError, match=key):
        KISOverseasAdapter(config)


def test_the_rates_come_from_the_config() -> None:
    rates = overseas()[0].get_commission_info()
    assert (rates.buy_commission_rate, rates.sell_commission_rate) == (0.001, 0.002)


@pytest.mark.parametrize("symbol", ["AAPL", "BRK.B", "BRK/B", "aapl", "5930", " A "])
def test_symbols_are_kept_as_given(symbol: str) -> None:
    assert overseas()[0].normalize_symbol(symbol) == symbol


def test_the_probe_symbol() -> None:
    assert KISOverseasAdapter.purchasable_probe_symbol == "AAPL"


async def test_connecting_only_issues_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    token = {"access_token": "fake-token", "access_token_token_expired": ""}
    wire = FakeWire({f"{LIVE}/oauth2/tokenP": Reply.of(token)})
    monkeypatch.setattr(aiohttp, "ClientSession", lambda: wire)
    adapter, _ = overseas(connected=False)
    await adapter.connect()
    assert adapter.is_connected
    assert [call[:2] for call in wire.calls] == [("POST", f"{LIVE}/oauth2/tokenP")]
    await adapter.disconnect()
    assert wire.closed and not adapter.is_connected
