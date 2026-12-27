"""해외 어댑터의 봉 (#3937).

증권사와 마스터 파일의 서버는 가짜 세션(``kis_overseas_wire``)이다. 기대는 글자로
적는다.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import polars as pl
import pytest

from ante.broker.exceptions import APIError, BrokerError
from ante.broker.kis import KISDomesticAdapter
from ante.broker.kis_overseas import KISOverseasAdapter
from ante.broker.registry import BROKER_REGISTRY
from ante.core.market_data_vocab import CANONICAL_TIMEFRAMES
from ante.data.normalizer import DataNormalizer
from ante.data.store import ParquetStore
from ante.eventbus.bus import EventBus
from ante.feed.injector import FeedInjector
from ante.gateway.data_provider import LiveDataProvider
from ante.gateway.gateway import APIGateway
from tests.conftest import ManualClock
from tests.unit.kis_overseas_adapter_kit import (
    CONFIG,
    DAILY_PATH,
    LIVE,
    MINUTES_PATH,
    PAPER,
    master_replies,
    overseas,
    quick_window,
)
from tests.unit.kis_overseas_master import masters, row
from tests.unit.kis_overseas_replies import (
    BarServer,
    bars_body,
    daily_row,
    minute_row,
    records,
)
from tests.unit.kis_overseas_wire import Answer, FakeWire, Reply
from tests.unit.kis_query_matrix import ABSENT, VALUES

FILES = masters(
    {
        "NAS": [row("NAS", "AAPL"), row("NAS", "TSLA"), row("NAS", "DUP")],
        "NYS": [row("NYS", "KO"), row("NYS", "BRK/B"), row("NYS", "DUP")],
        "AMS": [row("AMS", "SPY", kind="3")],
    }
)
PATHS = {"daily": DAILY_PATH, "minutes": MINUTES_PATH}
NAMES = ["daily", "minutes"]
FRAME = {"daily": "1d", "minutes": "1m"}
MALFORMED = "응답의 출력을 해석하지 못했다"
ZERO = {"open": "0", "high": "0", "low": "0"}
ALL_ZERO = {
    "daily": {**ZERO, "clos": "0", "tvol": "0"},
    "minutes": {**ZERO, "last": "0", "evol": "0"},
}


@pytest.fixture(autouse=True)
def window() -> Iterator[ManualClock]:
    with quick_window() as manual:
        yield manual


def _days(count: int) -> list[date]:
    """2026-03-13(금)에서 뒤로 센 평일들. 오름차순이다."""
    found: list[date] = []
    day = date(2026, 3, 13)
    while len(found) < count:
        if day.weekday() < 5:
            found.append(day)
        day -= timedelta(days=1)
    return found[::-1]


def _minutes(count: int, step: int = 1) -> list[datetime]:
    """2026-03-09(월)에서 뒤로 센 정규장의 봉의 현지 시각들. 오름차순이다."""
    found: list[datetime] = []
    for day in reversed(_days(300)):
        if day <= date(2026, 3, 9):
            opened = datetime.combine(day, time(9, 30))
            found += [
                opened + timedelta(minutes=at) for at in range(0, 390, step)[::-1]
            ]
        if len(found) >= count:
            break
    return found[:count][::-1]


def _rows(name: str, count: int) -> list[dict[str, Any]]:
    """오름차순의 행들. 종가가 차례를 드러낸다."""
    if name == "daily":
        return [
            daily_row(day, clos=f"{n + 1}.5", tvol=str(n + 1))
            for n, day in enumerate(_days(count))
        ]
    return [
        minute_row(local, last=f"{n + 1}.5", evol=str(n + 1))
        for n, local in enumerate(_minutes(count))
    ]


def _blank(name: str) -> dict[str, Any]:
    return dict.fromkeys(_rows(name, 1)[0], "")


def _attached(
    name: str, answer: Answer, *, is_paper: bool = False
) -> tuple[KISOverseasAdapter, FakeWire]:
    """마스터와 한 조회를 답하는 증권사에 붙은 어댑터. 재시도하지 않는다."""
    host = PAPER if is_paper else LIVE
    replies = {**master_replies(FILES), f"{host}{PATHS[name]}": answer}
    return overseas(replies, is_paper=is_paper, **{"retry.max_retries_query": 0})


def _api_calls(wire: FakeWire) -> list[tuple[str, str, dict[str, Any]]]:
    return [call for call in wire.calls if "koreainvestment" in call[1]]


async def _asked(
    name: str, answer: Answer, limit: int = 100, timeframe: str = ""
) -> list[dict[str, Any]] | str:
    """봉이거나 해석 오류의 표시."""
    adapter, _ = _attached(name, answer)
    try:
        return await adapter.get_ohlcv("AAPL", timeframe or FRAME[name], limit)
    except json.JSONDecodeError as exc:
        assert exc.msg == MALFORMED
        return "malformed"


async def _one(name: str, *rows: Any, limit: int = 100) -> Any:
    """행들을 가진 한 쪽의 답. 이어 묻지 않게 요청 수를 맞춘다."""
    return await _asked(name, Reply.of(bars_body(name, list(rows))), limit)


def _closes(bars: list[dict[str, Any]] | str) -> list[float]:
    assert isinstance(bars, list), bars
    return [bar["close"] for bar in bars]


def _gateway(broker: Any) -> APIGateway:
    """증권사 하나를 답하는 계좌 서비스에 붙은 실제 게이트웨이."""

    async def get_broker(account_id: str) -> Any:
        return broker

    service: Any = SimpleNamespace(get_broker=get_broker, get_sync=lambda _: None)
    return APIGateway(account_service=service, eventbus=EventBus())


# ── 국내가 그대로다 ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["kis-domestic", "test", "mock"])
async def test_the_other_adapters_have_no_bars(name: str) -> None:
    """등록된 어댑터의 봉은 요청 없이 빈 목록이다."""
    broker = BROKER_REGISTRY[name](dict(CONFIG))
    wire = FakeWire({})
    if isinstance(broker, KISDomesticAdapter):
        broker._session = wire
    assert not hasattr(broker, "get_ohlcv")
    asked = {"exchange": "KRX", "account_id": "acc"}
    assert await _gateway(broker).get_ohlcv("005930", "1d", 100, **asked) == []
    assert wire.calls == []


def test_only_the_overseas_adapter_has_bars() -> None:
    assert {
        name for name, cls in BROKER_REGISTRY.items() if hasattr(cls, "get_ohlcv")
    } == {"kis-overseas"}
    assert len(BROKER_REGISTRY) == 4


# ── 요청 ────────────────────────────────────────────────────────────────────

NMIN = {"1m": "1", "5m": "5", "15m": "15", "1h": "60"}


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
async def test_the_daily_request(
    symbol: str, exchange: str, original: str, is_paper: bool
) -> None:
    body = bars_body(
        "daily", [daily_row(date(2026, 3, 9))], rsym=f"D{exchange}{original}"
    )
    adapter, wire = _attached("daily", Reply.of(body), is_paper=is_paper)
    assert len(await adapter.get_ohlcv(symbol, limit=1)) == 1
    [(method, url, options)] = _api_calls(wire)
    host = (
        "https://openapivts.koreainvestment.com:29443"
        if is_paper
        else "https://openapi.koreainvestment.com:9443"
    )
    path = "/uapi/overseas-price/v1/quotations/dailyprice"
    assert (method, url) == ("GET", host + path)
    assert options["headers"]["tr_id"] == "HHDFS76240000"
    assert options["params"] == {
        "AUTH": "",
        "EXCD": exchange,
        "SYMB": original,
        "GUBN": "0",
        "BYMD": "",
        "MODP": "1",
    }


@pytest.mark.parametrize("timeframe", NMIN)
@pytest.mark.parametrize(
    ("symbol", "exchange", "original"),
    [("AAPL", "NAS", "AAPL"), ("BRK.B", "NYS", "BRK/B"), ("SPY", "AMS", "SPY")],
)
async def test_the_minutes_request(
    timeframe: str, symbol: str, exchange: str, original: str
) -> None:
    body = bars_body(
        "minutes",
        [minute_row(datetime(2026, 3, 9, 9, 30))],
        rsym=f"D{exchange}{original}",
    )
    adapter, wire = _attached("minutes", Reply.of(body))
    assert len(await adapter.get_ohlcv(symbol, timeframe, 1)) == 1
    [(method, url, options)] = _api_calls(wire)
    assert (method, url) == (
        "GET",
        "https://openapi.koreainvestment.com:9443"
        "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice",
    )
    assert options["headers"]["tr_id"] == "HHDFS76950200"
    assert options["params"] == {
        "AUTH": "",
        "EXCD": exchange,
        "SYMB": original,
        "NMIN": NMIN[timeframe],
        "PINC": "1",
        "NEXT": "",
        "NREC": "120",
        "FILL": "",
        "KEYB": "",
    }


async def test_the_next_pages_ask_the_oldest_bar_again() -> None:
    days, minutes = (BarServer(name, _rows(name, 250)) for name in NAMES)
    await _asked("daily", days, 250)
    assert [asked.pop("BYMD") for asked in days.asked] == [
        "",
        _days(100)[0].strftime("%Y%m%d"),
        _days(199)[0].strftime("%Y%m%d"),
    ]
    assert days.asked[0] == days.asked[1] == days.asked[2]
    await _asked("minutes", minutes, 250)
    assert [(asked.pop("NEXT"), asked.pop("KEYB")) for asked in minutes.asked] == [
        ("", ""),
        ("1", "20260309140000"),
        ("1", "20260309120100"),
    ]
    assert minutes.asked[0] == minutes.asked[1] == minutes.asked[2]


def test_every_timeframe_of_the_vocabulary_is_asked() -> None:
    assert {"1d", *NMIN} == set(CANONICAL_TIMEFRAMES)


# ── 받지 못하는 요청 ────────────────────────────────────────────────────────


@pytest.mark.parametrize("timeframe", NMIN)
async def test_paper_has_no_minutes(timeframe: str) -> None:
    adapter, wire = _attached("minutes", Reply.of({}), is_paper=True)
    with pytest.raises(BrokerError, match="모의투자가 지원하지 않는.*minutes"):
        await adapter.get_ohlcv("AAPL", timeframe, 1)
    assert _api_calls(wire) == []


@pytest.mark.parametrize("timeframe", ["1D", "60m", "1w", "", "1M", "2m", None, ["1d"]])
async def test_other_timeframes_are_refused(timeframe: Any) -> None:
    adapter, wire = overseas(master_replies(FILES))
    with pytest.raises(BrokerError, match="주기"):
        await adapter.get_ohlcv("AAPL", timeframe, 1)
    assert wire.calls == []


@pytest.mark.parametrize(
    ("timeframe", "limit"),
    [
        *[
            (frame, limit)
            for frame in ("1d", "1m")
            for limit in (0, -1, True, False, 1.5, 100.0, "5", None)
        ],
        ("1d", 9_902),
        *[(frame, 11_902) for frame in NMIN],
    ],
)
async def test_counts_out_of_reach_are_refused(timeframe: str, limit: Any) -> None:
    adapter, wire = overseas(master_replies(FILES))
    with pytest.raises(BrokerError, match="건수"):
        await adapter.get_ohlcv("AAPL", timeframe, limit)
    assert wire.calls == []


@pytest.mark.parametrize(("name", "limit"), [("daily", 9_901), ("minutes", 11_901)])
async def test_the_largest_counts_are_reached(name: str, limit: int) -> None:
    """가장 큰 건수를 100쪽으로 꼭 채운다."""
    server = BarServer(name, _rows(name, limit))
    assert _closes(await _asked(name, server, limit)) == [
        n + 0.5 for n in range(1, limit + 1)
    ]
    assert len(server.asked) == 100


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    ("symbol", "reason"), [("NOPE", "모르는 종목"), ("DUP", "겹친 종목")]
)
async def test_symbols_without_an_exchange_are_not_asked(
    name: str, symbol: str, reason: str
) -> None:
    adapter, wire = _attached(name, Reply.of({}))
    with pytest.raises(BrokerError, match=reason):
        await adapter.get_ohlcv(symbol, FRAME[name], 1)
    assert _api_calls(wire) == []


async def test_nothing_is_asked_before_connecting() -> None:
    adapter, wire = overseas(connected=False)
    with pytest.raises(BrokerError, match="연결되지 않았습니다"):
        await adapter.get_ohlcv("AAPL")
    assert wire.calls == []


# ── 값 ──────────────────────────────────────────────────────────────────────

READ_PRICE = {
    "int_str": 12345.0,
    "dec_str": 1234.5,
    "spaced_str": 12.0,
    "exp_str": 1000.0,
    "underscore_str": 1000.0,
    "fullwidth_str": 12.0,
    "json_int": 12345.0,
    "json_float": 1234.5,
}
READ_VOLUME = {
    "int_str": 12345,
    "zero_str": 0,
    "spaced_str": 12,
    "exp_str": 1000,
    "underscore_str": 1000,
    "fullwidth_str": 12,
    "json_int": 12345,
    "json_zero": 0,
}
COLUMNS = {
    "daily": {"open": "open", "high": "high", "low": "low", "clos": "close"},
    "minutes": {"open": "open", "high": "high", "low": "low", "last": "close"},
}
VOLUME = {"daily": "tvol", "minutes": "evol"}


@pytest.mark.parametrize("kind", [kind for kind, _ in VALUES])
@pytest.mark.parametrize(
    ("name", "cell", "column"),
    [
        (name, cell, column)
        for name in NAMES
        for cell, column in {**COLUMNS[name], VOLUME[name]: "volume"}.items()
    ],
)
async def test_the_values(name: str, cell: str, column: str, kind: str) -> None:
    value = dict(VALUES)[kind]
    cells = {**_rows(name, 1)[0], cell: value}
    if value is ABSENT:
        del cells[cell]
    answer = await _one(name, cells, limit=1)
    expected: Any = (READ_VOLUME if column == "volume" else READ_PRICE).get(kind)
    if expected is None:
        assert answer == "malformed"
        return
    [bar] = answer
    assert bar[column] == expected
    assert type(bar[column]) is type(expected)


def test_the_value_tables_are_complete() -> None:
    assert len(VALUES) == 25
    assert (len(READ_PRICE), len(READ_VOLUME)) == (8, 8)


@pytest.mark.parametrize("name", NAMES)
async def test_the_columns_and_their_types(name: str) -> None:
    cells = {"open": "1.2345", "high": "2", "low": "0.0001", VOLUME[name]: "3000000000"}
    cells["clos" if name == "daily" else "last"] = "1.23456789"
    [bar] = await _one(name, {**_rows(name, 1)[0], **cells}, limit=1)
    assert list(bar) == ["timestamp", "open", "high", "low", "close", "volume"]
    assert list(bar.values())[1:] == [1.2345, 2.0, 0.0001, 1.23456789, 3_000_000_000]
    assert [type(value) for value in bar.values()] == [datetime, *[float] * 4, int]
    assert bar["timestamp"].tzinfo is UTC


def _changed(name: str, **cells: Any) -> dict[str, Any]:
    """두 조회의 종가와 거래량의 칸의 이름을 맞춰 바꾼 행."""
    names = {"close": "clos" if name == "daily" else "last", "volume": VOLUME[name]}
    return {**_rows(name, 1)[0], **{names.get(k, k): v for k, v in cells.items()}}


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    ("cells", "expected"),
    [
        ({**ZERO, "close": "0", "volume": "0"}, []),
        ({**ZERO, "close": 0, "volume": 0}, []),
        ({"volume": "0"}, [1.5]),
        ({**ZERO, "volume": "0"}, [1.5]),
        ({"open": "-1", "volume": "0"}, "malformed"),
        ({"high": "-1", "volume": "0"}, "malformed"),
        ({"low": "-1", "volume": "0"}, "malformed"),
        ({"close": "0", "volume": "0"}, "malformed"),
        ({"close": "-1", "volume": "0"}, "malformed"),
        ({"open": "0"}, "malformed"),
        ({"high": "0"}, "malformed"),
        ({"low": "0"}, "malformed"),
        ({"close": "0"}, "malformed"),
        ({**ZERO, "close": "0"}, "malformed"),
        ({"volume": "-1"}, "malformed"),
        ({"volume": "0.5"}, "malformed"),
        ({"open": "", "high": "", "low": "", "close": "", "volume": ""}, "malformed"),
    ],
)
async def test_rows_without_a_trade(name: str, cells: Any, expected: Any) -> None:
    answer = await _asked(name, BarServer(name, [_changed(name, **cells)]))
    assert (answer if answer == "malformed" else _closes(answer)) == expected


@pytest.mark.parametrize("name", NAMES)
async def test_blank_rows_are_dropped_and_other_shapes_are_not(name: str) -> None:
    good = _rows(name, 1)[0]
    assert _closes(await _one(name, good, _blank(name), limit=1)) == [1.5]
    assert await _one(name, _blank(name), _blank(name)) == []
    for bad in ({}, None, "text", [], 0, {**_blank(name), VOLUME[name]: "0"}):
        assert await _one(name, good, bad, limit=1) == "malformed"


@pytest.mark.parametrize("name", NAMES)
async def test_a_high_below_the_low_is_given_as_it_is(name: str) -> None:
    [bar] = await _one(name, _changed(name, high="1", low="9"), limit=1)
    assert (bar["high"], bar["low"]) == (1.0, 9.0)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    ("volume", "good"),
    [
        ("9223372036854774784", True),
        ("9223372036854775808", False),
        (2**63, False),
        ("1e300", False),
    ],
)
async def test_a_volume_fits_in_64_bits(name: str, volume: Any, good: bool) -> None:
    """첫 칸은 2의 63제곱보다 작은 가장 큰 ``float`` 다."""
    answer = await _one(name, _changed(name, volume=volume), limit=1)
    if good:
        assert [bar["volume"] for bar in answer] == [int(volume)]
        assert pl.DataFrame(answer).schema["volume"] == pl.Int64
    else:
        assert answer == "malformed"


async def test_a_quiet_day_keeps_its_zeros() -> None:
    """한계: 거래가 없던 날의 시가와 고가와 저가는 0일 수 있다."""
    [bar] = await _one("daily", _changed("daily", **ZERO, volume="0"), limit=1)
    assert list(bar.values())[1:] == [0.0, 0.0, 0.0, 1.5, 0]


# ── 날짜와 시각 ─────────────────────────────────────────────────────────────

BAD_DATES: list[Any] = [
    "2026039",
    "202603099",
    "20260230",
    "20261301",
    "2026-3-9",
    "２０２６０３０９",
    " 20260309",
    "",
    None,
    20260309,
    ["20260309"],
    ABSENT,
]
BAD_TIMES: list[Any] = [
    "93000",
    "0930",
    "0930000",
    "240000",
    "096000",
    "０９３０００",
    "",
    None,
    93000,
    ABSENT,
]


@pytest.mark.parametrize(
    ("name", "cell", "value"),
    [
        *[("daily", "xymd", value) for value in BAD_DATES],
        *[("minutes", cell, v) for cell in ("xymd", "kymd") for v in BAD_DATES],
        *[("minutes", cell, v) for cell in ("xhms", "khms") for v in BAD_TIMES],
    ],
)
async def test_dates_and_times_are_plain_digits(
    name: str, cell: str, value: Any
) -> None:
    cells = {**_rows(name, 1)[0], cell: value}
    if value is ABSENT:
        del cells[cell]
    assert await _one(name, cells, limit=1) == "malformed"


@pytest.mark.parametrize(
    ("korea", "expected"),
    [
        ("20260309223000", "2026-03-09T13:30:00+00:00"),
        ("20260309233000", "2026-03-09T14:30:00+00:00"),
        ("20260309213000", None),
        ("20260310003000", None),
        ("20260309093000", None),
        ("20260309223001", None),
        ("20260309230000", None),
        ("20260308193000", None),
    ],
)
async def test_the_two_clocks_must_be_thirteen_or_fourteen_hours_apart(
    korea: str, expected: str | None
) -> None:
    local = datetime(2026, 3, 9, 9, 30)
    cells = minute_row(local, kymd=korea[:8], khms=korea[8:])
    answer = await _one("minutes", cells, limit=1)
    if expected is None:
        assert answer == "malformed"
    else:
        assert [bar["timestamp"].isoformat() for bar in answer] == [expected]


@pytest.mark.parametrize(
    ("local", "expected"),
    [
        (datetime(2026, 1, 15, 9, 30), "2026-01-15T14:30:00+00:00"),
        (datetime(2026, 7, 15, 9, 30), "2026-07-15T13:30:00+00:00"),
        (datetime(2026, 3, 6, 9, 30), "2026-03-06T14:30:00+00:00"),
        (datetime(2026, 3, 9, 9, 30), "2026-03-09T13:30:00+00:00"),
        (datetime(2026, 10, 30, 9, 30), "2026-10-30T13:30:00+00:00"),
        (datetime(2026, 11, 2, 9, 30), "2026-11-02T14:30:00+00:00"),
        (datetime(2026, 1, 15, 9, 59), "2026-01-15T14:59:00+00:00"),
        (datetime(2026, 1, 15, 10, 0), "2026-01-15T15:00:00+00:00"),
        (datetime(2026, 1, 15, 15, 59), "2026-01-15T20:59:00+00:00"),
        (datetime(2026, 3, 9, 4, 0), "2026-03-09T08:00:00+00:00"),
        (datetime(2026, 1, 15, 17, 55), "2026-01-15T22:55:00+00:00"),
    ],
)
async def test_a_minute_bar_is_at_its_start_in_utc(
    local: datetime, expected: str
) -> None:
    """마지막 두 칸은 한계의 짝이다: 정규장 밖의 봉을 거르지 않는다."""
    [bar] = await _one("minutes", minute_row(local), limit=1)
    assert bar["timestamp"].isoformat() == expected


@pytest.mark.parametrize("day", [date(2026, 1, 15), date(2026, 7, 15)])
async def test_a_daily_bar_is_at_midnight_utc_of_its_local_date(day: date) -> None:
    [bar] = await _one("daily", daily_row(day), limit=1)
    assert bar["timestamp"].isoformat() == f"{day.isoformat()}T00:00:00+00:00"


async def test_the_unfinished_bar_is_given(window: ManualClock) -> None:
    """한계: 마지막 봉은 끝나지 않았을 수 있다. 시계는 현지 10:00이다."""
    assert window.now(UTC) == datetime(2026, 12, 24, 15, 0, tzinfo=UTC)
    [today] = await _one("daily", daily_row(date(2026, 12, 24)), limit=1)
    assert today["timestamp"] == datetime(2026, 12, 24, tzinfo=UTC)
    local = datetime(2026, 12, 24, 10, 0)
    [now] = await _one("minutes", minute_row(local), limit=1)
    assert now["timestamp"] == datetime(2026, 12, 24, 15, 0, tzinfo=UTC)


# ── 자리의 꼴 ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    ("rows", "expected"),
    [(ABSENT, 0), (None, 0), ({}, 0), ("", 0), ("x", 0), (0, 0), (False, 0), ([], 1)],
    ids=["absent", "null", "object", "blank", "text", "zero", "false", "empty"],
)
async def test_the_shape_of_the_rows(name: str, rows: Any, expected: int) -> None:
    body = bars_body(name, rows)
    if rows is ABSENT:
        del body["output2"]
    answer = await _asked(name, Reply.of(body))
    assert answer == ([] if expected else "malformed")


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("output1", [ABSENT, None, [], "", {}])
async def test_the_head_is_read_only_with_rows(name: str, output1: Any) -> None:
    for rows in ([], _rows(name, 1)):
        body = {**bars_body(name, rows), "output1": output1}
        if output1 is ABSENT:
            del body["output1"]
        answer = await _asked(name, Reply.of(body), 1)
        if rows and output1 != {}:
            assert answer == "malformed"
        else:
            assert _closes(answer) == ([1.5] if rows else [])


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    ("rsym", "good"),
    [
        ("DNASAAPL", True),
        ("RNASAAPL", True),
        ("  ", True),
        ("DNASTSLA", False),
        ("DNYSAAPL", False),
        ("NASAAPL", False),
        (None, False),
        (0, False),
    ],
)
async def test_the_reply_must_be_for_the_asked_symbol(
    name: str, rsym: Any, good: bool
) -> None:
    body = bars_body(name, _rows(name, 1), rsym=rsym)
    answer = await _asked(name, Reply.of(body), 1)
    assert (_closes(answer) == [1.5]) if good else (answer == "malformed")


# ── 이어 받기 ───────────────────────────────────────────────────────────────

DAILY_COUNTS = {
    0: {1: 1, 99: 1, 100: 1, 101: 1, 500: 1},
    1: {1: 1, 99: 2, 100: 2, 101: 2, 500: 2},
    99: {1: 1, 99: 1, 100: 2, 101: 2, 500: 2},
    100: {1: 1, 99: 1, 100: 1, 101: 2, 500: 2},
    101: {1: 1, 99: 1, 100: 1, 101: 2, 500: 3},
    500: {1: 1, 99: 1, 100: 1, 101: 2, 500: 6},
}
"가진 봉과 요청한 수마다의 요청의 수. 기준일이 제외면 500건을 다섯 번에 받는다."
MINUTE_COUNTS = {
    0: {1: 1, 120: 1, 121: 1, 500: 1},
    1: {1: 1, 120: 2, 121: 2, 500: 2},
    119: {1: 1, 120: 2, 121: 2, 500: 2},
    120: {1: 1, 120: 1, 121: 2, 500: 2},
    121: {1: 1, 120: 1, 121: 2, 500: 3},
    500: {1: 1, 120: 1, 121: 2, 500: 5},
}


def _cells(table: dict[int, dict[int, int]]) -> list[tuple[int, int, int]]:
    return [(held, asked, n) for held, row in table.items() for asked, n in row.items()]


def _newest(name: str, held: int, limit: int) -> list[float]:
    return [n + 0.5 for n in range(1, held + 1)][-limit:]


@pytest.mark.parametrize("reads", ["local", "exclusive"])
@pytest.mark.parametrize(("held", "limit", "requests"), _cells(DAILY_COUNTS))
async def test_daily_bars_by_count(
    held: int, limit: int, requests: int, reads: str
) -> None:
    """기준일이 포함이든 제외든 최신의 것들이 빠짐없이 온다."""
    server = BarServer("daily", _rows("daily", held), reads)
    bars = await _asked("daily", server, limit)
    assert _closes(bars) == _newest("daily", held, limit)
    exact = 5 if (held, limit, reads) == (500, 500, "exclusive") else requests
    assert len(server.asked) == exact
    assert isinstance(bars, list)
    assert [bar["timestamp"].date() for bar in bars] == _days(held)[-limit:]


@pytest.mark.parametrize(("held", "limit", "requests"), _cells(MINUTE_COUNTS))
async def test_minute_bars_by_count(held: int, limit: int, requests: int) -> None:
    """한계: 가진 봉이 모자라면 요청한 수보다 적게 온다."""
    server = BarServer("minutes", _rows("minutes", held))
    bars = await _asked("minutes", server, limit)
    assert _closes(bars) == _newest("minutes", held, limit)
    assert len(server.asked) == requests


@pytest.mark.parametrize("name", NAMES)
async def test_the_order_of_the_reply_does_not_matter(name: str) -> None:
    rows = _rows(name, 7)
    shuffled = [rows[n] for n in (3, 0, 6, 1, 5, 2, 4)]
    assert _closes(await _one(name, *shuffled, limit=5)) == [3.5, 4.5, 5.5, 6.5, 7.5]


@pytest.mark.parametrize("reads", ["local", "korea", "utc", "exclusive"])
@pytest.mark.parametrize(("held", "limit"), [(500, 500), (500, 121), (50, 100)])
async def test_a_misread_minute_base_is_an_error(
    held: int, limit: int, reads: str
) -> None:
    """기준을 현지 시각으로, 그 봉을 포함해 읽을 때만 값이다."""
    server = BarServer("minutes", _rows("minutes", held), reads)
    answer = await _asked("minutes", server, limit)
    if reads == "local":
        assert _closes(answer) == _newest("minutes", held, limit)
    else:
        assert answer == "malformed"
        assert len(server.asked) == 2


@pytest.mark.parametrize("reads", ["local", "korea", "utc", "exclusive"])
@pytest.mark.parametrize(("held", "limit"), [(500, 120), (50, 50), (50, 1)])
async def test_a_full_first_page_does_not_need_the_base(
    held: int, limit: int, reads: str
) -> None:
    server = BarServer("minutes", _rows("minutes", held), reads)
    answer = await _asked("minutes", server, limit)
    assert _closes(answer) == _newest("minutes", held, limit)
    assert len(server.asked) == 1


def _pages(name: str, *pages: list[dict[str, Any]]) -> tuple[Answer, list[int]]:
    """차례로 내는 쪽들. 다 쓰면 마지막 쪽을 되풀이한다."""
    sent: list[int] = []

    def answer(_: dict[str, str]) -> Reply:
        sent.append(len(sent))
        return Reply.of(bars_body(name, pages[min(sent[-1], len(pages) - 1)]))

    return answer, sent


SIZE = {"daily": 100, "minutes": 120}


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("held", ["full", "short", "two"])
@pytest.mark.parametrize("blanks", [0, 3])
async def test_the_same_page_again_is_an_error(
    name: str, held: str, blanks: int
) -> None:
    """기준을 옮긴 것이 먹지 않으면 상장이 짧은 것으로 읽지 않는다."""
    count = {"full": SIZE[name] - blanks, "short": 40, "two": 2}[held]
    answer, sent = _pages(name, _rows(name, count) + [_blank(name)] * blanks)
    assert await _asked(name, answer, 500) == "malformed"
    assert len(sent) == 2


@pytest.mark.parametrize("name", NAMES)
async def test_a_later_zero_row_in_the_next_page_is_an_error(name: str) -> None:
    """기준보다 뒤의 시각은 거래가 없는 행을 빼기 전에 본다."""
    rows = _rows(name, 10)
    late = {**rows[9], **ALL_ZERO[name]}
    answer, sent = _pages(name, rows[5:9], [*rows[:6], late])
    assert await _asked(name, answer, 500) == "malformed"
    assert len(sent) == 2


@pytest.mark.parametrize("name", NAMES)
async def test_a_full_page_of_only_the_base_is_an_error(name: str) -> None:
    """기준의 봉만 되풀이한 꽉 찬 쪽을 끝으로 읽어 조용히 덜 주지 않는다."""
    rows = _rows(name, SIZE[name])
    answer, sent = _pages(name, rows, [rows[0]] * SIZE[name])
    assert await _asked(name, answer, 250) == "malformed"
    assert len(sent) == 2


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("older", [0, 3])
async def test_two_rows_at_the_base_are_an_error(name: str, older: int) -> None:
    """기준과 같은 시각에 값이 다른 봉이 둘 오면 하나를 말없이 버리지 않는다."""
    rows = _rows(name, 10)
    other = {**rows[5], "open": "7.5"}
    second = [*rows[5 - older : 5], rows[5], other]
    answer, sent = _pages(name, rows[5:], second)
    assert await _asked(name, answer, 500) == "malformed"
    assert len(sent) == 2


@pytest.mark.parametrize("name", NAMES)
async def test_one_new_bar_a_page_stops_at_a_hundred_pages(name: str) -> None:
    server = BarServer(name, _rows(name, 300), sizes=(2,) * 200)
    adapter, _ = _attached(name, server)
    with pytest.raises(BrokerError, match="100쪽"):
        await adapter.get_ohlcv("AAPL", FRAME[name], 200)
    assert len(server.asked) == 100
    enough = BarServer(name, _rows(name, 300), sizes=(2,) * 200)
    assert len(_closes(await _asked(name, enough, 101))) == 101


async def test_the_end_on_the_hundredth_page_is_not_known() -> None:
    """한계: 100쪽째에 가진 봉이 다 와도 끝을 확인하지 못해 오류다."""
    server = BarServer("daily", _rows("daily", 9_900))
    adapter, _ = _attached("daily", server)
    with pytest.raises(BrokerError, match="100쪽"):
        await adapter.get_ohlcv("AAPL", "1d", 9_901)
    assert len(server.asked) == 100
    assert len(await adapter.get_ohlcv("AAPL", "1d", 9_900)) == 9_900


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("sizes", [(100, 3), (5, 100), (3, 2, 2, 50)])
async def test_a_short_page_is_not_the_end(name: str, sizes: tuple[int, ...]) -> None:
    server = BarServer(name, _rows(name, 300), sizes=sizes)
    assert _closes(await _asked(name, server, 250)) == _newest(name, 300, 250)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("quiet", [1, 40, 100, 120, 130, 260])
@pytest.mark.parametrize("sizes", [(), (30, 30)])
async def test_bars_behind_zero_rows_are_reached(
    name: str, quiet: int, sizes: tuple[int, ...]
) -> None:
    """0뿐인 행만 온 쪽도 그 시각만큼 나아간 것이다. 꽉 찼든 짧든 같다."""
    rows = _rows(name, 300)
    zeros = [{**row, **ALL_ZERO[name]} for row in rows[300 - quiet :]]
    server = BarServer(name, rows[: 300 - quiet] + zeros, sizes=sizes)
    answer = await _asked(name, server, 30)
    assert _closes(answer) == _newest(name, 300 - quiet, 30)


@pytest.mark.parametrize("name", NAMES)
async def test_blank_rows_fill_the_last_page(name: str) -> None:
    server = BarServer(name, [_blank(name)] * 200 + _rows(name, 130))
    assert _closes(await _asked(name, server, 500)) == _newest(name, 130, 500)
    assert len(server.asked) == 3


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        (slice(0, 6), "bars"),
        (slice(5, 6), "end"),
        (slice(0, 0), "malformed"),
        (slice(0, 5), "malformed"),
        (slice(0, 7), "malformed"),
    ],
    ids=["overlap", "only-the-base", "empty", "older-only", "later"],
)
async def test_the_minute_overlap(second: slice, expected: str) -> None:
    """한계: 앞 쪽의 마지막 봉이 다음 쪽에 다시 와야 이어진다."""
    rows = _rows("minutes", 10)
    answer, sent = _pages("minutes", rows[5:], rows[second], rows[:1])
    bars = await _asked("minutes", answer, 500)
    if expected == "malformed":
        assert bars == "malformed"
    else:
        assert _closes(bars) == _newest("minutes", 10, 10 if expected == "bars" else 5)
    assert len(sent) == (3 if expected == "bars" else 2)


async def test_a_blank_second_page_of_minutes_is_an_error() -> None:
    answer, _ = _pages("minutes", _rows("minutes", 3), [_blank("minutes")])
    assert await _asked("minutes", answer, 500) == "malformed"


async def test_an_empty_second_page_of_days_is_the_end() -> None:
    for second in ([], [_blank("daily")]):
        answer, sent = _pages("daily", _rows("daily", 3), second)
        assert _closes(await _asked("daily", answer, 500)) == [1.5, 2.5, 3.5]
        assert len(sent) == 2


REFUSED = Reply.of({"rt_cd": "1", "msg_cd": "FAKE0001", "msg1": "거부"})


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    ("second", "error"),
    [
        (REFUSED, APIError),
        (Reply(error=TimeoutError()), APIError),
        (Reply(chunks=(b"[]",)), json.JSONDecodeError),
        (Reply(chunks=(b"<html>",)), json.JSONDecodeError),
        (Reply.of({"rt_cd": "0"}), json.JSONDecodeError),
        (Reply(status=500), APIError),
    ],
    ids=["refused", "timeout", "not-an-object", "html", "no-rows", "status"],
)
async def test_a_failure_on_the_way_gives_no_bars(
    name: str, second: Reply, error: type[Exception]
) -> None:
    server = BarServer(name, _rows(name, 300))

    def answer(params: dict[str, str]) -> Reply:
        first = server(params)
        return first if len(server.asked) == 1 else second

    adapter, _ = _attached(name, answer)
    with pytest.raises(error):
        await adapter.get_ohlcv("AAPL", FRAME[name], 250)
    assert len(server.asked) == 2


# ── 구간 ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", NAMES)
async def test_two_bars_at_one_time_are_an_error(name: str) -> None:
    first, second = _rows(name, 2)
    zero = {**second, **ALL_ZERO[name]}
    assert await _one(name, first, second, zero, limit=1) == "malformed"
    assert await _one(name, first, second, dict(second), limit=1) == "malformed"


@pytest.mark.parametrize(
    ("timeframe", "step", "count", "good"),
    [
        ("1h", 1, 90, False),
        ("1h", 30, 13, False),
        ("15m", 5, 12, False),
        ("5m", 1, 12, False),
        ("5m", 5, 78, True),
        ("5m", 15, 26, True),
        ("1m", 5, 78, True),
    ],
)
async def test_the_interval_of_the_bars(
    timeframe: str, step: int, count: int, good: bool
) -> None:
    """한계: 물은 주기보다 성긴 봉은 알아채지 못한다(``5m`` 에 15분 간격)."""
    rows = [minute_row(local) for local in _minutes(count, step)]
    answer = await _asked("minutes", Reply.of(bars_body("minutes", rows)), 1, timeframe)
    assert (len(answer) == 1) if good else (answer == "malformed")


async def test_an_early_bar_in_the_opening_hour_is_an_error() -> None:
    """한계: ``1h`` 에서 정규장 밖의 봉과 09:30의 봉이 같은 시간에 들면 오류다."""
    early, opening = datetime(2026, 3, 9, 9), datetime(2026, 3, 9, 9, 30)
    for at, good in (([early], True), ([opening], True), ([early, opening], False)):
        body = bars_body("minutes", [minute_row(local) for local in at])
        bars = await _asked("minutes", Reply.of(body), 1, "1h")
        assert (len(bars) == 1) if good else (bars == "malformed")


async def test_hours_may_start_at_the_opening() -> None:
    at = [
        datetime(2026, 3, 9, 9, 30),
        datetime(2026, 3, 9, 10),
        datetime(2026, 3, 9, 11),
    ]
    body = bars_body("minutes", [minute_row(local) for local in at])
    bars = await _asked("minutes", Reply.of(body), 3, "1h")
    assert isinstance(bars, list)
    assert [bar["timestamp"].strftime("%H:%M") for bar in bars] == [
        "13:30",
        "14:00",
        "15:00",
    ]


# ── 고정 자료 ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", [*records("daily"), *records("minutes")])
async def test_recorded_bars_are_read(name: str) -> None:
    """명세의 예시(와, 생기면 실제 응답)를 그 요청의 종목으로 읽는다."""
    record = {**records("daily"), **records("minutes")}[name]
    kind, asked = record["request"]["name"], record["request"]["params"]
    rows = record["response"]["body"]["output2"]
    frame = "1d"
    if kind == "minutes":
        frame = {value: key for key, value in NMIN.items()}[asked["NMIN"]]
    files = masters({asked["EXCD"]: [row(asked["EXCD"], asked["SYMB"])]})
    reply = Reply.of(record["response"]["body"])
    adapter, _ = overseas({**master_replies(files), f"{LIVE}{PATHS[kind]}": reply})
    symbol = asked["SYMB"].replace("/", ".")
    bars = await adapter.get_ohlcv(symbol, frame, len(rows))
    close = "clos" if kind == "daily" else "last"
    assert _closes(bars) == [float(item[close]) for item in reversed(rows)]
    if kind == "daily":
        assert all(bar["timestamp"].weekday() < 5 for bar in bars)
    elif frame == "5m":
        assert _first_of_days(rows) == {"093000"}


def _first_of_days(rows: list[dict[str, Any]]) -> set[str]:
    """날마다의 정규장의 첫 봉의 현지 시각. 잘려 있는 가장 오래된 날은 뺀다."""
    days = sorted({item["xymd"] for item in rows})[1:]
    assert days
    return {
        min(r["xhms"] for r in rows if r["xymd"] == day and r["xhms"] >= "093000")
        for day in days
    }


def test_the_spec_examples_are_there() -> None:
    assert "spec/daily" in records("daily")
    assert "spec/minutes" in records("minutes")
    for name in NAMES:
        body = records(name)[f"spec/{name}"]["response"]["body"]
        assert len(body["output2"]) == SIZE[name]


# ── 소비자까지 ──────────────────────────────────────────────────────────────


def _provider(broker: Any, store: ParquetStore | None = None) -> LiveDataProvider:
    return LiveDataProvider(
        gateway=_gateway(broker), parquet_store=store, account_id="acc", exchange="US"
    )


def _utc(frame: pl.DataFrame) -> pl.DataFrame:
    """여섯 열. 시각의 단위만 마이크로초로 맞춘다."""
    columns = ["timestamp", "open", "high", "low", "close", "volume"]
    return frame.select(columns).with_columns(
        pl.col("timestamp").dt.cast_time_unit("us")
    )


@pytest.mark.parametrize("name", NAMES)
async def test_a_strategy_reads_the_same_bars_as_from_the_store(
    name: str, tmp_path: Path
) -> None:
    """한계: 저장소에 봉이 있으면 그것만 읽고 증권사의 봉과 섞지 않는다."""
    server = BarServer(name, _rows(name, 300))
    adapter, wire = _attached(name, server)
    frame, store = FRAME[name], ParquetStore(tmp_path)
    direct = await _provider(adapter, store).get_ohlcv("AAPL", frame, 250)
    assert len(direct) == 250
    given = pl.DataFrame(
        {
            "timestamp": [
                day.isoformat()
                if name == "daily"
                else at.strftime("%Y-%m-%dT%H:%M:%SZ")
                for day, at in zip(_days(250), direct["timestamp"], strict=True)
            ],
            "open": [float(item["open"]) for item in server.rows[50:]],
            "high": [float(item["high"]) for item in server.rows[50:]],
            "low": [float(item["low"]) for item in server.rows[50:]],
            "close": _newest(name, 300, 250),
            "volume": list(range(51, 301)),
        }
    )
    csv = tmp_path / "bars.csv"
    given.write_csv(csv)
    injector = FeedInjector(store, DataNormalizer())
    injector.inject_csv(csv, "AAPL", frame, exchange="US")
    sent = len(wire.calls)
    stored = await _provider(adapter, store).get_ohlcv("AAPL", frame, 250)
    assert len(wire.calls) == sent
    assert _utc(stored).equals(_utc(direct))
    assert _utc(stored).schema == _utc(direct).schema


async def test_an_indicator_is_the_same_on_both_roads(tmp_path: Path) -> None:
    adapter, _ = _attached("daily", BarServer("daily", _rows("daily", 600)))
    direct = await _provider(adapter).get_ohlcv("AAPL", "1d", 500)
    store = ParquetStore(tmp_path)
    FeedInjector(store, DataNormalizer()).inject_dataframe(
        direct, "AAPL", "1d", exchange="US"
    )
    roads = [
        await _provider(broker, kept).get_indicator("AAPL", "sma")
        for broker, kept in ((adapter, None), (object(), store))
    ]
    values = [road["sma"].tolist() for road in roads]
    assert len(values[0]) == 500
    assert values[0][19:] == values[1][19:]
    assert values[0][-1] == pytest.approx(591.0)


async def test_the_gateway_keeps_bars_but_not_errors(window: ManualClock) -> None:
    server = BarServer("daily", _rows("daily", 3))
    broken = True

    def answer(params: dict[str, str]) -> Reply:
        good = server(params)
        return REFUSED if broken else good

    adapter, _ = _attached("daily", answer)
    provider = _provider(adapter)
    for asked in (1, 2):
        with pytest.raises(APIError):
            await provider.get_ohlcv("AAPL", "1d", 3)
        assert len(server.asked) == asked
    broken = False
    first = await provider.get_ohlcv("AAPL", "1d", 3)
    assert (await provider.get_ohlcv("AAPL", "1d", 3)).equals(first)
    assert len(server.asked) == 3
    window.advance(61)
    await provider.get_ohlcv("AAPL", "1d", 3)
    assert len(server.asked) == 4
