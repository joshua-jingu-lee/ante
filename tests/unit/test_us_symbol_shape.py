"""종목의 꼴을 보는 여섯 자리의 표 (#3938).

자리마다 실제 명령이나 함수를 부르고, 답은 받아들였으면 빈 글, 거부했으면 그 문구다.
기대는 제품의 정규식을 들여오지 않고 글자로 적는다.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import polars as pl
import pytest
from click.testing import CliRunner, Result

from ante.backtest.exceptions import BacktestConfigError
from ante.backtest.service import BacktestService
from ante.broker.kis_overseas_listing import US_EXCHANGES, parse_listing
from ante.cli.main import cli
from ante.core import market_data_vocab
from ante.core.exchange import CANONICAL_EXCHANGES
from ante.data.normalizer import DataNormalizer
from ante.data.store import ParquetStore
from ante.feed.injector import FeedInjector, InjectSymbolError
from ante.member.models import Member, MemberRole, MemberType
from ante.strategy.validator import StrategyValidator
from tests.unit.kis_overseas_master import masters, row

GOOD = ("A", "AAPL", "BRK.B", "A.B.C", "005930")
BLANK = ("", " ")
UNUSABLE = (*BLANK, " AAPL", "AAPL ", "AAPL\n", ".", "..", "BRK/B")
"경로가 되지 못하거나 공백이 섞여, 꼴을 정하지 않은 거래소의 주입도 거부하는 글."
BAD = (
    *UNUSABLE,
    *("aapl", "A B", ".A", "A.", "A..B", "BF-B", "BRK_B", "애플", "ＡＡＰＬ", "BRK.b"),
)
FREE = ("NYSE", "NASDAQ", "AMEX", "TEST")
"꼴을 정하지 않은 거래소."

US_SHAPE = "점으로 이을 수 있는 영문 대문자와 숫자"
SHAPES = {"KRX": "6자리 숫자", "US": US_SHAPE}
ENGLISH = {"KRX": "6-digit canonical KRX symbol shape.", "US": US_SHAPE}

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
    def authenticate(ctx: Any) -> None:
        ctx.obj = {**(ctx.obj or {}), "member": _MASTER}

    with patch("ante.cli.main.authenticate_member", side_effect=authenticate):
        return CliRunner(mix_stderr=False).invoke(cli, ["--format", "json", *args])


def _refusal(result: Result, code: str) -> str:
    """성공이면 빈 글, ``code`` 의 거부면 그 문구."""
    if result.exit_code == 0:
        return ""
    body = json.loads(result.stdout)
    assert (result.exit_code, body["code"]) == (1, code), result.output
    return body["message"]


# ── 자리 여섯 ───────────────────────────────────────────────────────────────


def _import(place: Path, exchange: str, value: str) -> str:
    source = place / "rows.json"
    source.write_text(json.dumps([{"symbol": value, "exchange": exchange}]))
    db = place / "ante.db"
    result = _run("instrument", "import", str(source), "--db-path", str(db))
    assert db.exists() == (result.exit_code == 0)
    return _refusal(result, "INSTRUMENT_INVALID_SYMBOL")


def _inject_command(place: Path, exchange: str, value: str) -> str:
    bars = place / "bars.csv"
    bars.write_text("timestamp,open,high,low,close,volume\n2026-01-02,1,1,1,1,1\n")
    data = place / "data"
    with patch("polars.read_csv", wraps=pl.read_csv) as read:
        result = _run(
            *("feed", "inject", str(bars), "--data-path", str(data)),
            *("--symbol", value, "--exchange", exchange),
        )
    accepted = result.exit_code == 0
    assert (read.called, data.exists()) == (accepted, accepted)
    return _refusal(result, "FEED_INJECT_INVALID_SYMBOL")


def _injector(place: Path, exchange: str, value: str) -> str:
    day = pl.Series([datetime(2026, 1, 2, tzinfo=UTC)])
    prices = {name: [1.0] for name in ("open", "high", "low", "close")}
    frame = pl.DataFrame({"timestamp": day, **prices, "volume": [1]})
    data = place / "data"
    try:
        FeedInjector(ParquetStore(data), DataNormalizer()).inject_dataframe(
            frame, value, exchange=exchange
        )
    except InjectSymbolError as exc:
        assert not data.exists()
        return str(exc)
    except ValueError:
        assert exchange == "KRX"
    return ""


def _backtest_command(place: Path, exchange: str, value: str) -> str:
    strategy = place / "s.py"
    strategy.write_text("# 읽지 않는다")
    with patch("ante.backtest.service.BacktestService") as service:
        service.side_effect = RuntimeError("검사를 지났다")
        result = _run(
            *("backtest", "run", str(strategy), "--symbols", value),
            *("--start", "2026-01-01", "--end", "2026-01-02"),
            *("--exchange", exchange, "--db-path", str(place / "ante.db")),
        )
    if service.called:
        return ""
    return _refusal(result, "BACKTEST_INVALID_SYMBOL")


def _backtest_service(place: Path, exchange: str, value: str) -> str:
    config = {
        "strategy_path": str(place / "없는.py"),
        "start_date": "2026-01-01",
        "end_date": "2026-01-02",
        "symbols": [value],
        "exchange": exchange,
    }
    try:
        BacktestService()._validate_config(config)
    except BacktestConfigError as exc:
        return str(exc)
    return ""


def _strategy(place: Path, exchange: str, value: str) -> Path:
    path = place / "strategy.py"
    path.write_text(
        "from ante.strategy import Strategy, StrategyMeta\n\n"
        "class Shape(Strategy):\n"
        "    meta = StrategyMeta(\n"
        '        name="shape", version="1.0.0", description="shape",\n'
        f"        exchange={exchange!r}, symbols=[{value!r}],\n"
        "    )\n\n"
        "    async def on_step(self, context):\n"
        "        return []\n",
        encoding="utf-8",
    )
    return path


def _validator(place: Path, exchange: str, value: str) -> str:
    checked = StrategyValidator().validate(_strategy(place, exchange, value))
    assert checked.valid, checked.errors
    return "\n".join(checked.warnings)


SITES: dict[str, Callable[[Path, str, str], str]] = {
    "import": _import,
    "inject-command": _inject_command,
    "injector": _injector,
    "backtest-command": _backtest_command,
    "backtest-service": _backtest_service,
    "validator": _validator,
}


def _message(site: str, exchange: str, value: str) -> str:
    """꼴이 달라 거부하는 문구. ``KRX`` 의 글자는 고치기 전의 것이다."""
    head = f"유효하지 않은 종목 코드: {value!r}"
    shape = SHAPES[exchange]
    return {
        "import": f"{head} (행 1, exchange={exchange!r}, {exchange} {shape}).",
        "inject-command": f"{head} ({exchange} {shape})",
        "injector": f"{head} ({exchange} {shape})",
        "backtest-command": f"{head}. {exchange} 종목 코드는 {shape}여야 합니다.",
        "backtest-service": (
            f"Invalid {exchange} symbol: {value!r}. Expected {ENGLISH[exchange]}"
        ),
        "validator": (
            f"Symbol '{value}' does not match {exchange} symbol format "
            f"(exchange={exchange})"
        ),
    }[site]


def _blank(site: str, value: str) -> str | None:
    """백테스트는 거래소와 무관하게 빈 종목을 먼저 거부한다."""
    if value.strip():
        return None
    return {
        "backtest-command": (
            f"유효하지 않은 종목 코드: {value!r}. 빈 종목 코드를 포함할 수 없습니다."
        ),
        "backtest-service": f"Invalid symbols (empty/blank segment): {[value]!r}",
    }.get(site)


def _answers(site: str, tmp_path: Path, exchange: str) -> dict[str, str]:
    found = {}
    for number, value in enumerate((*GOOD, *BAD)):
        place = tmp_path / str(number)
        place.mkdir()
        found[value] = SITES[site](place, exchange, value)
    return found


# ── 꼴의 표 ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", GOOD)
def test_a_us_symbol_fits(value: str) -> None:
    assert market_data_vocab.symbol_fits("US", value)


@pytest.mark.parametrize(
    "value", [*BAD, "BRK\\B", "A\tB", "A\n", None, 5930, b"AAPL", ["A"]]
)
def test_anything_else_does_not_fit_us(value: object) -> None:
    assert not market_data_vocab.symbol_fits("US", value)


@pytest.mark.parametrize("exchange", sorted(CANONICAL_EXCHANGES - {"US"}))
def test_the_table_agrees_with_the_old_condition(exchange: str) -> None:
    """옛 조건: 거래소가 ``KRX`` 이고 여섯 자리 숫자가 아니면 거부한다."""
    for value in (*GOOD, *BAD, "12345", "1234567", "００５９３０", "005930\n"):
        refused = exchange == "KRX" and re.fullmatch("[0-9]{6}", value) is None
        assert market_data_vocab.symbol_fits(exchange, value) is not refused, value


@pytest.mark.parametrize("exchange", ["KRX", "US"])
def test_the_shape_is_described(exchange: str) -> None:
    assert market_data_vocab.symbol_shape(exchange) == SHAPES[exchange]


@pytest.mark.parametrize(("original", "listed"), [("A/B", True), ("A.B", False)])
def test_only_the_slash_spelling_is_listed(original: str, listed: bool) -> None:
    """바꾼 글은 같지만 목록은 원문을 본다. 정규식 둘을 합치지 않는 까닭이다."""
    files = masters({"NYS": [row("NYS", "KO"), row("NYS", original)]})
    listing = parse_listing({item: files[item.quote_code] for item in US_EXCHANGES})
    assert ("A.B" in listing.symbols) == listed
    assert market_data_vocab.symbol_fits("US", "A.B")


# ── 미국의 거부 ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("site", SITES)
def test_us_takes_only_the_shape(site: str, tmp_path: Path) -> None:
    for value, answer in _answers(site, tmp_path, "US").items():
        if value in GOOD:
            assert answer == "", value
        else:
            assert answer == (_blank(site, value) or _message(site, "US", value))


# ── 국내와 꼴을 정하지 않은 거래소는 고치기 전과 같다 ──────────────────────


@pytest.mark.parametrize("site", SITES)
def test_krx_is_judged_as_before(site: str, tmp_path: Path) -> None:
    for value, answer in _answers(site, tmp_path, "KRX").items():
        fits = re.fullmatch("[0-9]{6}", value) is not None
        expected = "" if fits else _blank(site, value) or _message(site, "KRX", value)
        assert answer == ("" if site == "injector" else expected), value


@pytest.mark.parametrize("exchange", FREE)
@pytest.mark.parametrize("site", SITES)
def test_exchanges_without_a_shape_are_judged_as_before(
    site: str, exchange: str, tmp_path: Path
) -> None:
    for value, answer in _answers(site, tmp_path, exchange).items():
        if site in {"inject-command", "injector"}:
            assert bool(answer) == (value in UNUSABLE), value
            assert US_SHAPE not in answer
        else:
            assert answer == (_blank(site, value) or ""), value


# ── import 의 종목의 값이 없는 행 ───────────────────────────────────────────

ROWS: dict[str, tuple[str, str]] = {
    "no-key": (
        "json",
        '[{{"symbol": "{ok}", "exchange": "{ex}"}}, {{"exchange": "{ex}"}}]',
    ),
    "null": ("json", '[{{"symbol": null, "exchange": "{ex}"}}]'),
    "csv-short-row": ("csv", "exchange,symbol\n{ex}\n"),
    "empty": ("json", '[{{"symbol": "", "exchange": "{ex}"}}]'),
    "number": ("json", '[{{"symbol": 5930, "exchange": "{ex}"}}]'),
}


def _import_code(tmp_path: Path, name: str, exchange: str, ok: str) -> str:
    suffix, body = ROWS[name]
    source = tmp_path / f"rows.{suffix}"
    source.write_text(body.format(ex=exchange, ok=ok))
    db = tmp_path / "ante.db"
    result = _run("instrument", "import", str(source), "--db-path", str(db))
    assert result.exit_code == 1, result.output
    assert not db.exists()
    return json.loads(result.stdout)["code"]


@pytest.mark.parametrize("name", ROWS)
def test_import_without_a_symbol_in_krx_is_as_before(tmp_path: Path, name: str) -> None:
    code = _import_code(tmp_path, name, "KRX", "005930")
    assert code == "INSTRUMENT_INVALID_SYMBOL"


@pytest.mark.parametrize("name", ["no-key", "null", "csv-short-row"])
@pytest.mark.parametrize("exchange", ["US", "NYSE"])
def test_import_without_a_symbol_elsewhere_is_as_before(
    tmp_path: Path, exchange: str, name: str
) -> None:
    code = _import_code(tmp_path, name, exchange, "AAPL")
    assert code == "INSTRUMENT_MISSING_COLUMNS"


@pytest.mark.parametrize("name", ["empty", "number"])
def test_import_of_a_wrong_value_in_us_is_a_shape_error(
    tmp_path: Path, name: str
) -> None:
    code = _import_code(tmp_path, name, "US", "AAPL")
    assert code == "INSTRUMENT_INVALID_SYMBOL"


# ── 전략이 적은 종목 ────────────────────────────────────────────────────────


def _run_strategy(tmp_path: Path, exchange: str, value: str) -> Result:
    """``--symbols`` 없이 실제 자식 프로세스까지 돌린다."""
    return _run(
        *("backtest", "run", str(_strategy(tmp_path, exchange, value))),
        *("--start", "2026-01-01", "--end", "2026-01-02", "--exchange", exchange),
        *("--data-path", str(tmp_path / "data")),
        *("--db-path", str(tmp_path / "ante.db")),
    )


def test_a_krx_strategy_symbol_of_another_shape_is_refused(tmp_path: Path) -> None:
    result = _run_strategy(tmp_path, "KRX", "AAPL")
    body = json.loads(result.stdout)
    assert (result.exit_code, body["code"]) == (1, "BACKTEST_ERROR")
    assert "Invalid KRX symbol: 'AAPL'" in body["message"]


def test_a_us_strategy_symbol_of_another_shape_is_refused(tmp_path: Path) -> None:
    result = _run_strategy(tmp_path, "US", "BRK/B")
    body = json.loads(result.stdout)
    assert (result.exit_code, body["code"]) == (1, "BACKTEST_ERROR")
    assert "Invalid US symbol: 'BRK/B'" in body["message"]
