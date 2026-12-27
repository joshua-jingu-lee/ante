"""``ante feed inject`` 가 봉을 쓰는 거래소의 표 (#3899).

실제 CSV와 실제 저장소로 명령을 끝까지 돌린다. 인증만 가짜다.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import polars as pl
import pytest
from click.testing import CliRunner, Result

from ante.account.models import TradingMode
from ante.backtest.data_provider import BacktestDataProvider
from ante.bot.config import BotConfig
from ante.bot.context_factory import StrategyContextFactory
from ante.cli.main import cli
from ante.data.datasets import list_datasets
from ante.data.normalizer import DataNormalizer
from ante.data.retention import RetentionPolicy
from ante.data.store import ParquetStore
from ante.eventbus.bus import EventBus
from ante.feed.injector import FeedInjector, InjectSymbolError
from ante.gateway.gateway import APIGateway
from ante.member.models import Member, MemberRole, MemberType

HEADER = "timestamp,open,high,low,close,volume\n"
ROWS = "2026-01-02,100,110,90,105,1000\n2026-01-05,105,115,95,110,2000\n"

_MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=[],
)


def _run(*args: str) -> Result:
    def authenticate(ctx: object) -> None:
        ctx.obj = {**(ctx.obj or {}), "member": _MASTER}  # type: ignore[attr-defined]

    with patch("ante.cli.main.authenticate_member", side_effect=authenticate):
        return CliRunner(mix_stderr=False).invoke(cli, list(args))


@pytest.fixture
def data(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def bars(tmp_path: Path) -> Path:
    path = tmp_path / "bars.csv"
    path.write_text(HEADER + ROWS, encoding="utf-8")
    return path


@pytest.fixture
def empty(tmp_path: Path) -> Path:
    path = tmp_path / "empty.csv"
    path.write_text(HEADER, encoding="utf-8")
    return path


def _inject(
    csv: Path, data: Path, symbol: str, *extra: str, fmt: str = "text"
) -> Result:
    return _run(
        *("--format", fmt, "feed", "inject", str(csv)),
        *("--data-path", str(data), "--symbol", symbol, *extra),
    )


def _files(data: Path) -> list[str]:
    return sorted(str(p.relative_to(data)) for p in data.rglob("*") if p.is_file())


BEFORE_TEXT = {
    "bars": (
        "\nLoaded 2 rows from bars.csv\n"
        "Normalized: source=external, schema=OHLCV\n"
        "Validated: 2 rows passed\n"
        "Written to ohlcv/1d/KRX/005930/\n"
        "\nInjected 2 rows for 005930 (1d)\n"
    ),
    "empty": (
        "\nLoaded 0 rows from empty.csv\n"
        "Normalized: source=external, schema=OHLCV\n"
        "Validated: 0 rows passed\n"
        "Written to ohlcv/1d/KRX/005930/\n"
        "\nInjected 0 rows for 005930 (1d)\n"
    ),
}
BEFORE_JSON = (
    '{{\n  "rows": {rows},\n  "symbol": "005930",\n  "timeframe": "1d",\n'
    '  "source": "external",\n  "path": "{path}"\n}}\n'
)
"옵션이 생기기 전의 명령에서 받아 둔 출력."


@pytest.mark.parametrize("name", ["bars", "empty"])
@pytest.mark.parametrize("fmt", ["text", "json"])
def test_without_the_option_output_and_bars_are_as_before(
    request: pytest.FixtureRequest, data: Path, name: str, fmt: str
) -> None:
    csv: Path = request.getfixturevalue(name)
    result = _inject(csv, data, "005930", fmt=fmt)

    rows = {"bars": 2, "empty": 0}[name]
    json_text = BEFORE_JSON.format(rows=rows, path=csv)
    assert result.exit_code == 0
    assert result.stdout == (BEFORE_TEXT[name] if fmt == "text" else json_text)
    if name == "empty":
        assert not data.exists()
        return
    assert _files(data) == ["ohlcv/1d/KRX/005930/2026-01.parquet"]
    stored = pl.read_parquet(data / "ohlcv/1d/KRX/005930/2026-01.parquet")
    assert stored.drop("timestamp").rows() == [
        ("005930", 100.0, 110.0, 90.0, 105.0, 1000, None, "external"),
        ("005930", 105.0, 115.0, 95.0, 110.0, 2000, None, "external"),
    ]
    assert stored["timestamp"].dt.strftime("%Y-%m-%dT%H:%M:%S%z").to_list() == [
        "2026-01-02T00:00:00+0000",
        "2026-01-05T00:00:00+0000",
    ]


ALL = ["KRX", "NYSE", "NASDAQ", "AMEX", "TEST", "US"]


def _code(result: Result, fmt: str) -> str:
    """거부의 코드. ``json`` 은 표준 출력, ``text`` 는 표준 오류의 ``Error:`` 줄."""
    if fmt == "json":
        return json.loads(result.stdout)["code"]
    return re.findall(r"^Error: ([A-Z_]+): ", result.stderr, re.M)[0]


def _assert_refused(result: Result, data: Path, code: str, fmt: str = "json") -> None:
    assert result.exit_code == 1, result.output
    assert _code(result, fmt) == code
    assert not data.exists()


async def _bot_closes(data: Path, exchange: str, symbol: str) -> list[float]:
    """그 거래소의 계좌의 봇이 읽는 종가."""
    account = SimpleNamespace(exchange=exchange, trading_mode=TradingMode.VIRTUAL)

    async def get_broker(account_id: str) -> object:
        return object()

    service = SimpleNamespace(get_sync=lambda _: account, get_broker=get_broker)
    factory = StrategyContextFactory(
        data_provider=MagicMock(),
        account_service=service,  # type: ignore[arg-type]
        api_gateway=APIGateway(service, EventBus()),  # type: ignore[arg-type]
        parquet_store=ParquetStore(data),
    )
    context = factory.create(BotConfig(bot_id="b", strategy_id="s", account_id="acc"))
    frame = await context.get_ohlcv(symbol)
    return [] if frame.is_empty() else frame["close"].to_list()


async def _backtest_closes(data: Path, exchange: str, symbol: str) -> list[float]:
    provider = BacktestDataProvider(
        ParquetStore(data), "2026-01-01", "2026-01-31", exchange=exchange
    )
    if provider.load(symbol, "1d") == 0:
        return []
    return provider._cache[f"{symbol}:1d"]["close"].to_list()


@pytest.mark.parametrize("exchange", ALL)
def test_bars_go_to_the_given_exchange(bars: Path, data: Path, exchange: str) -> None:
    result = _inject(bars, data, "005930", "--exchange", exchange)
    assert result.exit_code == 0, result.output
    assert _files(data) == [f"ohlcv/1d/{exchange}/005930/2026-01.parquet"]
    assert f"\nWritten to ohlcv/1d/{exchange}/005930/\n" in result.stdout


def test_json_output_has_no_new_key(bars: Path, data: Path) -> None:
    result = _inject(bars, data, "AAPL", "--exchange", "US", fmt="json")
    assert set(json.loads(result.stdout)) == {
        *("rows", "symbol", "timeframe", "source", "path")
    }


async def test_bot_and_backtest_read_injected_us_bars(bars: Path, data: Path) -> None:
    assert _inject(bars, data, "AAPL", "--exchange", "US").exit_code == 0
    assert await _bot_closes(data, "US", "AAPL") == [105.0, 110.0]
    assert await _backtest_closes(data, "US", "AAPL") == [105.0, 110.0]
    assert await _bot_closes(data, "KRX", "AAPL") == []


async def test_bars_under_test_are_read_only_by_the_backtest(
    bars: Path, data: Path
) -> None:
    assert _inject(bars, data, "005930", "--exchange", "TEST").exit_code == 0
    for exchange in ALL:
        assert await _bot_closes(data, exchange, "005930") == []
    assert await _backtest_closes(data, "TEST", "005930") == [105.0, 110.0]


@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("name", ["bars", "empty"])
@pytest.mark.parametrize("exchange", ["LSE", "krx", "*", "", " US", "../x"])
def test_unknown_exchange_is_refused_before_the_file_is_read(
    request: pytest.FixtureRequest, data: Path, exchange: str, name: str, fmt: str
) -> None:
    csv = request.getfixturevalue(name)
    with patch("polars.read_csv", side_effect=AssertionError("파일을 읽었다")):
        result = _inject(csv, data, "005930", "--exchange", exchange, fmt=fmt)
    _assert_refused(result, data, "FEED_INJECT_INVALID_EXCHANGE", fmt)


@pytest.mark.parametrize("symbol", ["AAPL", "005930"])
@pytest.mark.parametrize("exchange", ALL)
def test_six_digits_are_required_only_in_krx(
    bars: Path, data: Path, exchange: str, symbol: str
) -> None:
    result = _inject(bars, data, symbol, "--exchange", exchange, fmt="json")
    if (exchange, symbol) == ("KRX", "AAPL"):
        _assert_refused(result, data, "FEED_INJECT_INVALID_SYMBOL")
    else:
        assert result.exit_code == 0, result.output


BAD_SYMBOLS = {
    "empty": "",
    "blank": "  ",
    "dot": ".",
    "dotdot": "..",
    "up": "../x",
    "slash": "a/b",
    "backslash": "a\\b",
    "absolute": "/tmp/x",
    "nul": "A\x00B",
    "leading-space": " AAPL",
    "trailing-space": "AAPL ",
    "trailing-newline": "AAPL\n",
    "tab-inside": "AA\tPL",
    "escape": "AA\x1bPL",
    "delete": "AAPL\x7f",
    "zero-width": "AAPL\u200b",
    "too-long": "A" * 256,
    "too-long-korean": "가" * 86,
}


@pytest.mark.parametrize("name", ["bars", "empty"])
@pytest.mark.parametrize("symbol", BAD_SYMBOLS.values(), ids=BAD_SYMBOLS)
@pytest.mark.parametrize("exchange", ["US", "NYSE"])
def test_unusable_symbol_is_refused_before_the_file_is_read(
    request: pytest.FixtureRequest, data: Path, exchange: str, symbol: str, name: str
) -> None:
    """``US`` 는 꼴이 먼저 거부한다. ``NYSE`` 의 칸이 경로와 공백의 검사를 잠근다."""
    csv = request.getfixturevalue(name)
    with patch("polars.read_csv", side_effect=AssertionError("파일을 읽었다")):
        result = _inject(csv, data, symbol, "--exchange", exchange, fmt="json")
    _assert_refused(result, data, "FEED_INJECT_INVALID_SYMBOL")
    assert sorted(p.name for p in data.parent.iterdir() if p.suffix == ".csv") == [
        csv.name
    ]


@pytest.mark.parametrize(
    ("symbol", "exchange"),
    [("A" * 255, "US"), ("가" * 85, "NYSE")],
    ids=["ascii", "korean"],
)
async def test_the_longest_directory_name_is_accepted(
    bars: Path, data: Path, symbol: str, exchange: str
) -> None:
    """종목은 디렉터리의 이름이고 한도는 255바이트다. 확장자가 붙지 않는다."""
    assert len(os.fsencode(symbol)) == 255
    result = _inject(bars, data, symbol, "--exchange", exchange, fmt="json")
    assert result.exit_code == 0, result.output
    assert _files(data) == [f"ohlcv/1d/{exchange}/{symbol}/2026-01.parquet"]
    assert await _bot_closes(data, exchange, symbol) == [105.0, 110.0]


@pytest.mark.parametrize("symbol", ["BRK.B", "BF-B", "A B", "애플"])
def test_other_symbols_are_left_to_the_symbol_contract(
    bars: Path, data: Path, symbol: str
) -> None:
    """``US`` 의 꼴은 core가 정한다. 꼴이 없는 거래소는 경로가 되는 이름을 받는다."""
    result = _inject(bars, data, symbol, "--exchange", "US", fmt="json")
    if symbol == "BRK.B":
        assert result.exit_code == 0, result.output
        assert _files(data) == [f"ohlcv/1d/US/{symbol}/2026-01.parquet"]
        return
    _assert_refused(result, data, "FEED_INJECT_INVALID_SYMBOL")
    assert _inject(bars, data, symbol, "--exchange", "NYSE").exit_code == 0
    assert _files(data) == [f"ohlcv/1d/NYSE/{symbol}/2026-01.parquet"]


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        (("--timeframe", "bad", "--exchange", "LSE"), "FEED_INJECT_INVALID_TIMEFRAME"),
        (("--exchange", "LSE"), "FEED_INJECT_INVALID_EXCHANGE"),
        (("--exchange", "US"), "FEED_INJECT_INVALID_SYMBOL"),
    ],
)
def test_checks_run_in_order(
    bars: Path, data: Path, extra: tuple[str, ...], code: str
) -> None:
    _assert_refused(_inject(bars, data, "../x", *extra, fmt="json"), data, code)


def _injector(data: Path) -> FeedInjector:
    return FeedInjector(ParquetStore(data), DataNormalizer())


def _frame() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "timestamp": pl.Series([datetime(2026, 1, 2)]).dt.replace_time_zone("UTC"),
            **{name: [1.0] for name in ("open", "high", "low", "close")},
            "volume": [1],
        }
    )


@pytest.mark.parametrize(
    ("symbol", "exchange"),
    [("AAPL", "LSE"), ("AAPL", "../x"), ("../x", "KRX")]
    + [(symbol, "US") for symbol in BAD_SYMBOLS.values()]
    + [(symbol, "NYSE") for symbol in BAD_SYMBOLS.values()],
    ids=[
        *("unknown-exchange", "exchange-path", "krx-path"),
        *BAD_SYMBOLS,
        *(f"{name}-no-shape" for name in BAD_SYMBOLS),
    ],
)
def test_injecting_a_frame_refuses_the_same_values(
    data: Path, symbol: str, exchange: str
) -> None:
    with pytest.raises(ValueError) as caught:
        _injector(data).inject_dataframe(_frame(), symbol, exchange=exchange)
    if exchange in {"US", "NYSE"}:
        assert isinstance(caught.value, InjectSymbolError)
        assert caught.value.code == "FEED_INJECT_INVALID_SYMBOL"
    assert not data.exists()


def test_injecting_a_frame_uses_the_exchange_and_defaults_to_krx(data: Path) -> None:
    injector = _injector(data)
    assert injector.inject_dataframe(_frame(), "AAPL", exchange="US") == 1
    assert injector.inject_dataframe(_frame(), "005930") == 1
    assert _files(data) == [
        "ohlcv/1d/KRX/005930/2026-01.parquet",
        "ohlcv/1d/US/AAPL/2026-01.parquet",
    ]


async def test_injecting_again_replaces_bars_of_the_same_time(
    tmp_path: Path, bars: Path, data: Path
) -> None:
    """잘못 넣은 봉을 바로잡는 법이다. 다른 시각의 봉은 남는다."""
    assert _inject(bars, data, "AAPL", "--exchange", "US").exit_code == 0
    fixed = tmp_path / "fixed.csv"
    fixed.write_text(HEADER + "2026-01-02,1,4,1,3,7\n", encoding="utf-8")
    assert _inject(fixed, data, "AAPL", "--exchange", "US").exit_code == 0
    assert await _bot_closes(data, "US", "AAPL") == [3.0, 110.0]


def test_removing_the_printed_directory_removes_only_those_bars(
    bars: Path, data: Path
) -> None:
    """통째로 지우는 법이다. 출력의 경로는 데이터 디렉터리 기준이다."""
    assert _inject(bars, data, "005930").exit_code == 0
    result = _inject(bars, data, "AAPL", "--exchange", "US")
    (printed,) = re.findall(r"^Written to (.+)/$", result.stdout, re.M)
    shutil.rmtree(data / printed)
    assert _files(data) == ["ohlcv/1d/KRX/005930/2026-01.parquet"]


OLD = "2020-01-02 00:00:00,100,110,90,105,1000\n"


def _data_command(data: Path, *args: str) -> Result:
    return _run("--format", "json", "data", *args, "--data-path", str(data))


@pytest.mark.parametrize("exchange", ["KRX", "US"])
def test_data_commands_and_retention_only_see_krx_bars(
    tmp_path: Path, data: Path, exchange: str
) -> None:
    """``KRX`` 의 칸은 같은 봉이 거기서는 보이고 지워진다는 대조다."""
    csv = tmp_path / "old.csv"
    csv.write_text(HEADER + OLD, encoding="utf-8")
    options = ("--timeframe", "1m", "--exchange", exchange)
    assert _inject(csv, data, "005930", *options).exit_code == 0
    seen = exchange == "KRX"
    store = ParquetStore(data)

    usage = json.loads(_data_command(data, "storage").stdout)["data"]
    assert store.get_storage_usage()["1m"] > 0 and "1m" in usage["by_timeframe"]

    assert list_datasets(store)["total"] == (1 if seen else 0)
    info = _data_command(data, "info", "005930__1m")
    checked = _data_command(data, "validate", "--timeframe", "1m")
    files = json.loads(checked.stdout)["data"]["summary"]["total_files"]
    assert (info.exit_code == 0, files) == ((True, 1) if seen else (False, 0))
    if not seen:
        listed = json.loads(_data_command(data, "list").stdout)["data"]
        assert listed == {"datasets": [], "count": 0}
        deleted = _data_command(data, "delete", "005930__1m", "--yes")
        for refused in (info, deleted):
            assert json.loads(refused.stdout)["code"] == "DATASET_NOT_FOUND"

    removed = RetentionPolicy(store).enforce(datetime(2026, 1, 1, tzinfo=UTC))
    assert removed == ({"1m": 1} if seen else {})
    assert _files(data) == ([] if seen else ["ohlcv/1m/US/005930/2020-01.parquet"])
