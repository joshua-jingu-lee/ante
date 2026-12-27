"""봇이 읽는 봉의 거래소의 표 (#3899).

봇은 자기 계좌에 저장된 거래소의 봉을 읽고, 거래소가 ``TEST`` 인 계좌의 봇만 ``KRX`` 의
봉을 읽는다. 실제 저장소와 게이트웨이와 컨텍스트 팩토리를 쓰고, 증권사만 가짜다.
저장소에 넘긴 거래소, 게이트웨이에 넘긴 인자, 캐시의 열쇠를 함께 견준다.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import polars as pl
import pytest

from ante.account.errors import AccountNotFoundError
from ante.account.models import Account, TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.bot.config import BotConfig
from ante.bot.context_factory import StrategyContextFactory
from ante.core.exchange import CANONICAL_EXCHANGES
from ante.data.store import ParquetStore
from ante.eventbus.bus import EventBus
from ante.gateway.gateway import APIGateway
from ante.strategy.context import StrategyContext

SYMBOL = "005930"
LIMIT = 3
LIVE, VIRTUAL = TradingMode.LIVE, TradingMode.VIRTUAL

CLOSES = {
    "KRX": 100.0,
    "TEST": 200.0,
    "US": 300.0,
    "NYSE": 400.0,
    "NASDAQ": 500.0,
    "AMEX": 600.0,
    "LSE": 700.0,
}
"거래소마다 다른 첫 종가. ``LSE`` 는 어휘에 없는 옛 값이다."

_STORE_READ = inspect.signature(ParquetStore.read)
_GATEWAY_OHLCV = inspect.signature(APIGateway.get_ohlcv)


def _bars(close: float) -> pl.DataFrame:
    closes = [close + i for i in range(LIMIT)]
    return pl.DataFrame(
        {
            "timestamp": pl.Series(
                [datetime(2026, 3, 2 + i) for i in range(LIMIT)]
            ).dt.replace_time_zone("UTC"),
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1000] * LIMIT,
        }
    )


class _Store(ParquetStore):
    """읽을 때마다 받은 거래소를 적는 실제 저장소."""

    def __init__(self, base: Path) -> None:
        super().__init__(base)
        self.asked: list[str] = []
        self.broken = False

    def put(self, *exchanges: str) -> None:
        for exchange in exchanges:
            bars = _bars(CLOSES[exchange])
            if exchange in CANONICAL_EXCHANGES:
                self.write(SYMBOL, "1d", bars, exchange=exchange)
                continue
            path = self.resolve_path(SYMBOL, "1d", exchange=exchange)
            path.mkdir(parents=True)
            bars.write_parquet(path / "2026-03.parquet")

    def read(self, *args: Any, **kwargs: Any) -> pl.DataFrame:
        call = _STORE_READ.bind(self, *args, **kwargs)
        call.apply_defaults()
        self.asked.append(call.arguments["exchange"])
        if self.broken:
            raise OSError("읽기 실패")
        return super().read(*args, **kwargs)


class _Gateway(APIGateway):
    """봉의 조회마다 받은 인자를 적는 실제 게이트웨이."""

    def __init__(self, account_service: Any) -> None:
        super().__init__(account_service=account_service, eventbus=EventBus())
        self.asked: list[dict[str, Any]] = []

    async def get_ohlcv(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        call = _GATEWAY_OHLCV.bind(self, *args, **kwargs)
        call.apply_defaults()
        self.asked.append({k: v for k, v in call.arguments.items() if k != "self"})
        return await super().get_ohlcv(*args, **kwargs)

    def bar_keys(self) -> list[str]:
        return [key for key in self._cache._cache if key.startswith("ohlcv:")]


class _Bars:
    """봉의 조회를 가진 가짜 증권사."""

    def __init__(self, close: float) -> None:
        self.close = close

    async def get_ohlcv(
        self, symbol: str, timeframe: str = "1d", limit: int = 100
    ) -> list[dict[str, Any]]:
        return _bars(self.close).to_dicts()


@dataclass
class _World:
    store: _Store
    accounts: dict[str, Account] = field(default_factory=dict)
    brokers: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        async def get_broker(account_id: str) -> Any:
            return self.brokers.get(account_id, object())

        self.service = SimpleNamespace(
            get_sync=self.accounts.get, get_broker=get_broker
        )
        self.gateway = _Gateway(self.service)

    def add(self, account: Account, broker: Any = None) -> str:
        self.accounts[account.account_id] = account
        if broker is not None:
            self.brokers[account.account_id] = broker
        return account.account_id

    def context(self, account_id: str, *, service: bool = True) -> StrategyContext:
        factory = StrategyContextFactory(
            data_provider=MagicMock(),
            account_service=self.service if service else None,  # type: ignore[arg-type]
            live_portfolio=MagicMock(),
            api_gateway=self.gateway,
            parquet_store=self.store,
        )
        return factory.create(
            BotConfig(bot_id="bot", strategy_id="s1", account_id=account_id)
        )


@pytest.fixture
def world(tmp_path: Path) -> _World:
    return _World(_Store(tmp_path / "data"))


def _account(
    broker_type: str = "kis-domestic",
    mode: TradingMode = VIRTUAL,
    account_id: str = "acc",
    **changed: str,
) -> Account:
    """명령이 만드는 계좌처럼 프리셋의 값을 넣는다. 준 칸만 바꾼다."""
    preset = BROKER_PRESETS[broker_type]
    fields = {
        "exchange": preset.exchange,
        "currency": preset.currency,
        "timezone": preset.timezone,
        **changed,
    }
    return Account(
        account_id=account_id,
        name=account_id,
        broker_type=broker_type,
        trading_mode=mode,
        **fields,  # type: ignore[arg-type]
    )


def _closes(frame: pl.DataFrame) -> list[float]:
    return [] if frame.is_empty() else frame["close"].to_list()


def _marked(exchange: str) -> list[float]:
    return [CLOSES[exchange] + i for i in range(LIMIT)]


COMMAND_MADE = [
    ("kis-domestic", LIVE),
    ("kis-domestic", VIRTUAL),
    ("test", VIRTUAL),
    ("mock", VIRTUAL),
]


def _before_store(store: ParquetStore) -> pl.DataFrame:
    """이 이슈 앞의 ``LiveDataProvider`` 가 저장소를 읽던 호출."""
    return ParquetStore(store.base_path).read(SYMBOL, "1d", limit=LIMIT)


BEFORE_GATEWAY = {
    "symbol": SYMBOL,
    "timeframe": "1d",
    "limit": LIMIT,
    "exchange": "KRX",
    "account_id": "acc",
}
"이 이슈 앞의 ``LiveDataProvider`` 가 게이트웨이에 닿게 하던 인자(기본값을 채운 것)."
BEFORE_KEY = f"ohlcv:KRX:{SYMBOL}:1d:{LIMIT}"


@pytest.mark.parametrize(("broker_type", "mode"), COMMAND_MADE)
@pytest.mark.parametrize("state", ["stored", "missing", "broken"])
async def test_command_made_accounts_read_the_same_bars_as_before(
    world: _World, broker_type: str, mode: TradingMode, state: str
) -> None:
    """명령으로 만든 계좌는 전과 같은 ``KRX`` 의 봉과 인자와 캐시의 열쇠를 쓴다."""
    world.store.put(*(set(CLOSES) - ({"KRX"} if state == "missing" else set())))
    world.store.broken = state == "broken"
    world.add(_account(broker_type, mode), _Bars(900.0))

    frame = await world.context("acc").get_ohlcv(SYMBOL, "1d", limit=LIMIT)

    assert world.store.asked == ["KRX"]
    if state == "stored":
        assert frame.equals(_before_store(world.store))
        assert _closes(frame) == _marked("KRX")
        assert world.gateway.asked == []
        assert world.gateway.bar_keys() == []
    else:
        assert _closes(frame) == _closes(_bars(900.0))
        assert world.gateway.asked == [BEFORE_GATEWAY]
        assert world.gateway.bar_keys() == [BEFORE_KEY]


READS = {
    "KRX": "KRX",
    "TEST": "KRX",
    "US": "US",
    "NYSE": "NYSE",
    "NASDAQ": "NASDAQ",
    "AMEX": "AMEX",
    "LSE": "LSE",
}
"계좌에 저장된 거래소와 그 계좌의 봇이 읽는 봉의 거래소."


def test_the_table_covers_the_vocabulary() -> None:
    assert set(READS) == set(CLOSES) == CANONICAL_EXCHANGES | {"LSE"}


@pytest.mark.parametrize("mode", [LIVE, VIRTUAL])
@pytest.mark.parametrize(("exchange", "read"), READS.items())
async def test_store_gateway_and_cache_key_use_one_exchange(
    world: _World, exchange: str, read: str, mode: TradingMode
) -> None:
    """저장소에 있으면 그 거래소의 봉이고, 없으면 같은 거래소로 게이트웨이에 간다."""
    world.add(_account("mock", mode, exchange=exchange), _Bars(900.0))
    context = world.context("acc")

    await context.get_ohlcv(SYMBOL, "1d", limit=LIMIT)
    assert world.store.asked == [read]
    assert world.gateway.asked == [BEFORE_GATEWAY | {"exchange": read}]
    assert world.gateway.bar_keys() == [f"ohlcv:{read}:{SYMBOL}:1d:{LIMIT}"]

    world.store.put(*CLOSES)
    frame = await context.get_ohlcv(SYMBOL, "1d", limit=LIMIT)
    assert _closes(frame) == _marked(read)
    assert world.store.asked == [read, read]
    assert len(world.gateway.asked) == 1


async def test_missing_bars_are_not_looked_up_in_another_exchange(
    world: _World,
) -> None:
    world.store.put("KRX", "NYSE", "NASDAQ", "AMEX", "TEST")
    world.add(_account("mock", exchange="US"))
    frame = await world.context("acc").get_ohlcv(SYMBOL, "1d", limit=LIMIT)
    assert frame.is_empty()
    assert world.store.asked == ["US"]
    assert [call["exchange"] for call in world.gateway.asked] == ["US"]


async def test_indicators_are_computed_from_the_same_bars(world: _World) -> None:
    world.store.put(*CLOSES)
    world.add(_account("mock", exchange="US"))
    result = await world.context("acc").get_indicator(SYMBOL, "sma", {"length": 3})
    assert [values[-1] for values in result.values()] == [CLOSES["US"] + 1]


async def test_the_cache_keeps_two_markets_apart(world: _World) -> None:
    """같은 종목 코드의 봉을 두 시장의 계좌가 잇따라 물어도 제 것을 받는다."""
    world.add(_account(account_id="korea"), _Bars(CLOSES["KRX"]))
    world.add(_account("mock", account_id="usa", exchange="US"), _Bars(CLOSES["US"]))
    for _ in range(2):
        for account_id, exchange in (("korea", "KRX"), ("usa", "US")):
            frame = await world.context(account_id).get_ohlcv(SYMBOL, "1d", LIMIT)
            assert _closes(frame) == _marked(exchange)


async def test_accounts_reading_the_same_exchange_share_the_cache(
    world: _World,
) -> None:
    """``TEST`` 계좌는 ``KRX`` 계좌가 받아 둔 봉을 캐시에서 받는다."""
    world.add(_account(account_id="korea"), _Bars(CLOSES["KRX"]))
    world.add(_account("test", account_id="test"), _Bars(900.0))
    for account_id in ("korea", "test"):
        frame = await world.context(account_id).get_ohlcv(SYMBOL, "1d", LIMIT)
        assert _closes(frame) == _marked("KRX")


async def test_without_an_account_service_the_bars_are_krx(world: _World) -> None:
    """제품의 배선에는 없는 조립이다."""
    world.store.put(*CLOSES)
    context = world.context("acc", service=False)
    assert _closes(await context.get_ohlcv(SYMBOL, "1d", LIMIT)) == _marked("KRX")


async def test_the_bars_of_an_unknown_account_are_refused(world: _World) -> None:
    """저장된 어느 시장의 봉도 읽지 않고, 이어지는 조회가 계좌의 오류로 끝난다."""

    async def unknown(account_id: str) -> Any:
        raise AccountNotFoundError(account_id)

    world.store.put(*CLOSES)
    world.service.get_broker = unknown
    context = world.context("acc", service=True)
    with pytest.raises(AccountNotFoundError):
        await context.get_ohlcv(SYMBOL, "1d", LIMIT)
    assert world.store.asked == ["XXXX"]


@pytest.mark.parametrize(
    ("changed", "read"),
    [
        ({"exchange": "NYSE"}, "NYSE"),
        (
            {"exchange": "TEST", "currency": "USD", "timezone": "America/New_York"},
            "KRX",
        ),
        ({"timezone": "America/New_York"}, "KRX"),
        ({"timezone": "ROK"}, "KRX"),
        ({"timezone": "Not/AZone"}, "KRX"),
        ({"currency": "USD"}, "KRX"),
    ],
)
async def test_mismatched_domestic_account_reads_its_stored_exchange(
    world: _World, changed: dict[str, str], read: str
) -> None:
    """어긋난 채 저장된 계좌는 거래소만 따른다. 봉이 없어도 예외가 없다."""
    world.add(_account("kis-domestic", LIVE, **changed))
    context = world.context("acc")
    assert (await context.get_ohlcv(SYMBOL, "1d", LIMIT)).is_empty()
    world.store.put(*CLOSES)
    assert _closes(await context.get_ohlcv(SYMBOL, "1d", LIMIT)) == _marked(read)
    assert world.store.asked == [read, read]
