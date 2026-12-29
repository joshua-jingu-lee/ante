"""미국 통장(``kis-overseas``)의 가상 계좌의 정의와 주문의 끝과 하루 (#3954).

기대는 제품의 상수를 들여오지 않고 글자로 적는다. 증권사와 종목 파일의 서버는 가짜
세션이고, 서버의 조립과 규칙과 자금과 체결과 DB는 실제다.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import math
import sqlite3
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import closing
from contextvars import ContextVar
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

import pytest

from ante.account import service as service_module
from ante.account.errors import AccountBrokerMismatchError
from ante.account.models import TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.bot.config import BotConfig
from ante.broker import kis, kis_overseas_listing
from ante.broker.exceptions import AuthenticationError, BrokerError
from ante.broker.kis_overseas import KISOverseasAdapter
from ante.broker.registry import BROKER_REGISTRY
from ante.core import clock
from ante.core.exchange import CANONICAL_EXCHANGES
from ante.core.time import day_bounds
from ante.eventbus.events import (
    ExternalSignalEvent,
    NotificationEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
    OrderSubmittedEvent,
)
from ante.gateway.rate_limiter import RateLimitConfig
from ante.ipc import registry as ipc_registry
from ante.ipc import requests as ipc_requests
from ante.rule.defaults import resolve_effective_rules
from ante.rule.engine import build_rules
from ante.strategy.base import Signal, Strategy, StrategyMeta
from ante.trade.daily_report import _next_run
from tests.conftest import ManualClock
from tests.unit._account_day import (
    ACCT,
    ORDERS,
    Asked,
    Waits,
    books,
    load,
    utc,
)
from tests.unit._account_day_orders import Wire, live
from tests.unit._account_day_totals import ante, config_dir
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import WAIT_SECONDS, within
from tests.unit._fill_reports import apply_fill
from tests.unit._us_account import (
    BOT,
    BUY_RATE,
    KEYS,
    NEW_YORK,
    QUOTE,
    SELL_RATE,
    US,
    Net,
    Server,
    replies,
    server,
    us_account,
)
from tests.unit.kis_overseas_adapter_kit import (
    BALANCE_PATH,
    BUYABLE_PATH,
    CONFIG,
    LIVE,
    PRICE_PATH,
    master_replies,
    overseas,
)
from tests.unit.kis_overseas_master import masters
from tests.unit.kis_overseas_replies import buyable_output
from tests.unit.kis_overseas_wire import Reply

NOON = utc("2027-01-13T17:00")
"뉴욕의 수요일 낮 열두 시."
KOREA = ZoneInfo("Asia/Seoul")
ZONE = ZoneInfo(NEW_YORK)


@pytest.fixture
def noon() -> Any:
    manual = ManualClock(NOON)
    with clock.use_clock(manual):
        yield manual


@pytest.fixture
async def us(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, noon: ManualClock
) -> AsyncIterator[Server]:
    """미국의 가상 계좌 하나로 띄우고 돈을 넣은 서버."""
    async with server(tmp_path / "a.db", monkeypatch, us_account()) as made:
        await made.fund()
        yield made


# ── V1 정의가 한 벌이다 ─────────────────────────────────────────────────────


def test_the_three_tables_have_the_type() -> None:
    service_module._register_brokers()
    tables = (BROKER_REGISTRY, service_module._BROKER_REGISTRY, BROKER_PRESETS)
    names = {"test", "mock", "kis-domestic", "kis-overseas"}
    assert [set(table) for table in tables] == [names] * 3
    assert BROKER_REGISTRY["kis-overseas"] is KISOverseasAdapter
    assert service_module._BROKER_REGISTRY["kis-overseas"] is KISOverseasAdapter


def test_the_preset_reads_as_written() -> None:
    preset = BROKER_PRESETS["kis-overseas"]
    assert vars(preset) == {
        "exchange": "US",
        "currency": "USD",
        "timezone": "America/New_York",
        "trading_hours_start": "04:00",
        "trading_hours_end": "18:00",
        "buy_commission_rate": Decimal("0.0025"),
        "sell_commission_rate": Decimal("0.0025206"),
        "market_order_reserve_buffer_rate": Decimal("0.005"),
        "default_account_id": "us-stock",
        "default_name": "미국 주식",
        "required_credentials": ["app_key", "app_secret", "account_no"],
        "default_rule_types": ("trading_hours",),
    }
    adapter = KISOverseasAdapter(dict(CONFIG))
    assert (adapter.exchange, adapter.currency) == (preset.exchange, preset.currency)


@pytest.mark.parametrize("mode", ["virtual", "live"])
async def test_the_command_makes_only_a_virtual_account(
    tmp_path: Path, mode: str
) -> None:
    result = await asyncio.to_thread(
        ante,
        config_dir(tmp_path),
        *("account", "create", "--broker-type", "kis-overseas"),
        *("--account-id", US, "--name", "달러", "--trading-mode", mode),
        *(f"--credential={name}={value}" for name, value in KEYS.items()),
    )
    body = json.loads(result.stdout)
    [path] = tmp_path.rglob("ante.db")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(row) for row in conn.execute("SELECT * FROM accounts")]
    if mode == "live":
        assert (result.exit_code, body["code"], rows) == (
            1,
            "ACCOUNT_INVALID_BROKER_TYPE",
            [],
        )
        assert "trading_mode 'virtual'로 만드세요" in body["message"]
        return
    assert (result.exit_code, body["status"]) == (0, "ok"), result.output
    [row] = rows
    assert {name: row[name] for name in row if name not in _UNSTATED} == {
        "account_id": US,
        "name": "달러",
        "exchange": "US",
        "currency": "USD",
        "timezone": "America/New_York",
        "trading_hours_start": "04:00",
        "trading_hours_end": "18:00",
        "trading_mode": "virtual",
        "broker_type": "kis-overseas",
        "broker_config": "{}",
        "buy_commission_rate": 0.0025,
        "sell_commission_rate": 0.0025206,
        "market_order_reserve_buffer_rate": 0.005,
        "status": "active",
    }


_UNSTATED = {"credentials", "created_at", "updated_at"}


async def test_the_adapter_belongs_to_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with server(
        tmp_path / "a.db", monkeypatch, us_account(buy_commission_rate=Decimal("0.001"))
    ) as made:
        adapter = await made.services.account_service._build_broker_adapter(US)
        assert isinstance(adapter, KISOverseasAdapter)
        rates = adapter.get_commission_info()
        assert (rates.buy_commission_rate, rates.sell_commission_rate) == (
            0.001,
            SELL_RATE,
        )
        assert (adapter.exchange, adapter.currency) == ("US", "USD")
        assert str(adapter.config["day_zone"]) == NEW_YORK
        assert made.net.sent == []


async def test_only_one_pair_is_made(tmp_path: Path) -> None:
    from ante.core.database import Database

    db = Database(str(tmp_path / "a.db"))
    await db.connect()
    try:
        service = await load(db)
        cells = itertools.product(
            sorted(CANONICAL_EXCHANGES),
            ("USD", "KRW", "usd", ""),
            (NEW_YORK, "US/Eastern", "Asia/Seoul", "America/Chicago", "UTC"),
        )
        good = []
        for number, (exchange, currency, zone) in enumerate(cells):
            given = us_account(
                f"acc-{number}", exchange=exchange, currency=currency, timezone=zone
            )
            try:
                await service.create(given)
            except AccountBrokerMismatchError:
                continue
            good.append((exchange, currency, zone))
        assert good == [("US", "USD", NEW_YORK)]
        assert len(await service.list()) == 1
    finally:
        await db.close()


# ── V3 주문의 끝 ────────────────────────────────────────────────────────────

KINDS: tuple[Any, ...] = (
    *("limit", "market", "stop", "stop_limit", "LIMIT", "", None),
)


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_only_a_limit_order_is_filled(us: Server, side: str) -> None:
    """유형 일곱. 받지 않는 유형은 예산을 잡기 전에 거부하고 알린다."""
    assert await us.order(quantity=50) == "filled"
    before = us.held()
    for kind in KINDS:
        stop = 100.0 if kind in ("stop", "stop_limit") else None
        end = await us.order(side=side, order_type=kind, stop_price=stop)
        if kind == "limit":
            assert end == "filled"
            before = us.held()
            continue
        assert "(accepted: limit)" in end, kind
        assert us.held() == before
        [notice] = us.of(NotificationEvent)
        assert "받지 않는 주문 유형" in notice.title
    assert (us.net.sent, us.net.built) == ([], 0)


@pytest.mark.parametrize("known", [True, False], ids=["executor-knows", "unknown-bot"])
async def test_every_order_ends_once(us: Server, known: bool) -> None:
    """실행기의 체결이나 앞의 거부로 한 번만 끝난다. 실행기가 모르는 봇의 지정가는
    게이트웨이의 실패로 끝나고 예약이 풀린다."""
    if not known:
        us.services.virtual_executor.unregister_bot(BOT)
    endings = (
        OrderFilledEvent,
        OrderRejectedEvent,
        OrderFailedEvent,
        OrderSubmittedEvent,
    )
    for kind, side in itertools.product(KINDS, ("buy", "sell")):
        stop = 100.0 if kind in ("stop", "stop_limit") else None
        end = await us.order(side=side, order_type=kind, stop_price=stop)
        if kind != "limit":
            assert "(accepted: limit)" in end
        else:
            assert end == ("filled" if known else "virtual_order_not_handled")
        seen = [type(e).__name__ for e in us.seen if isinstance(e, endings)]
        assert len(seen) == 1, (kind, side, seen)
        assert us.held()[0] == 0.0
    assert (us.net.sent, us.net.built) == ([], 0)


SYMBOLS = {
    "AAPL": True,
    "BRK.B": True,
    "005930": True,
    "aapl": False,
    "BRK/B": False,
    "": False,
}
"종목의 글과 꼴이 맞는지. 여섯 자리 숫자도 꼴에 맞고, 없는 종목인지는 보지 않는다."
QUANTITIES: dict[Any, bool] = {1: True, 2.0: True, 10**6: True, 0.5: False, 1.25: False}


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_the_symbol_and_the_whole_quantity(us: Server, side: str) -> None:
    if side == "sell":
        for symbol, fits in SYMBOLS.items():
            if fits:
                assert await us.order(symbol=symbol, quantity=2 * 10**6) == "filled"
    for (symbol, fits), (quantity, whole) in itertools.product(
        SYMBOLS.items(), QUANTITIES.items()
    ):
        before, filled = us.held(), await us.rows("trades")
        end = await us.order(side=side, symbol=symbol, quantity=quantity, price=0.01)
        if fits and whole:
            assert end == "filled", (symbol, quantity)
            continue
        if not fits:
            assert end == (
                f"Invalid US symbol: {symbol!r} "
                "(점으로 이을 수 있는 영문 대문자와 숫자)"
            )
        else:
            assert end == (
                f"Fractional quantity: {quantity} (US orders take whole shares)"
            )
        assert us.held() == before
        assert us.of(NotificationEvent) == [], "꼴과 수량의 거부에는 알림이 없다"
        after = await us.rows("trades")
        assert [r["status"] for r in after[len(filled) :]] == ["rejected"]


async def test_a_quantity_near_a_whole_number_is_not_whole(us: Server) -> None:
    """정수로 보는 여유는 0이다. 1의 바로 옆의 수도 거부하고, 큰 정수는 받는다."""
    near = (math.nextafter(1.0, 2.0), math.nextafter(1.0, 0.0), 1.0000001, 1.000001)
    for quantity in near:
        for side in ("buy", "sell"):
            end = await us.order(side=side, quantity=quantity, price=0.01)
            assert end.startswith(f"Fractional quantity: {quantity} "), quantity
            assert us.held() == (0.0, 0.0)
    for whole in (1.0, float(10**7 + 1)):
        assert await us.order(quantity=whole, price=0.01) == "filled"


@pytest.mark.parametrize(
    ("quantity", "reason"),
    [
        (0, "Zero quantity: 0 "),
        (-0.5, "Negative quantity: -0.5 "),
        (math.nan, "Invalid quantity: nan "),
        (math.inf, "Invalid quantity: inf "),
    ],
)
async def test_the_older_refusals_come_first(
    us: Server, quantity: float, reason: str
) -> None:
    assert (await us.order(quantity=quantity)).startswith(reason)


async def test_the_fill_is_in_dollars_at_the_written_price(us: Server) -> None:
    """시세(210.5)와 무관하게 적은 값으로 체결한다. 예약과 수수료는 계좌의 율이다."""
    treasury = us.treasury()
    reserved: list[float] = []
    reserve = treasury.reserve_for_order

    async def noted(bot_id: str, order_id: str, amount: float) -> bool:
        reserved.append(amount)
        return bool(await reserve(bot_id, order_id, amount))

    treasury.reserve_for_order = noted
    assert await us.order(quantity=10, price=100.0) == "filled"
    assert await us.order(side="sell", quantity=4, price=120.0) == "filled"
    bought, sold = await us.rows("trades")
    names = ("symbol", "side", "quantity", "price", "exchange", "currency", "status")
    assert [bought[n] for n in names] == ["AAPL", "buy", 10, 100, "US", "USD", "filled"]
    assert [sold[n] for n in names] == ["AAPL", "sell", 4, 120, "US", "USD", "filled"]
    assert bought["commission"] == pytest.approx(1000 * BUY_RATE)
    assert sold["commission"] == pytest.approx(480 * SELL_RATE)
    assert reserved == [pytest.approx(1000 * (1 + BUY_RATE))]
    assert us.held() == (0.0, pytest.approx(reserved[0]))
    assert (us.net.sent, us.net.built) == ([], 0)


@pytest.mark.parametrize(
    ("broker_type", "stored", "checked"),
    [
        ("kis-overseas", "NYSE", False),
        ("mock", "US", True),
        ("test", "US", True),
        ("kis-domestic", "US", True),
    ],
    ids=["old-us-row", "mock-in-us", "test-in-us", "domestic-in-us"],
)
async def test_the_stored_exchange_is_the_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    noon: ManualClock,
    broker_type: str,
    stored: str,
    checked: bool,
) -> None:
    """두 검사는 증권사 타입이 아니라 주문의 거래소(저장된 값)를 본다.

    어긋난 채 저장된 국내와 가짜의 행은 막는 쪽으로 바뀐 칸이다. 꼴이 맞으면 지난다.
    """
    given = us_account(broker_type=broker_type, exchange=stored, broker_config={})
    async with server(tmp_path / "a.db", monkeypatch, given) as made:
        await made.fund()
        ends = [
            await made.order(exchange=stored, symbol="aapl"),
            await made.order(exchange=stored, quantity=0.5),
        ]
        assert [end != "filled" for end in ends] == [checked, checked], ends
        assert await made.order(exchange=stored, symbol="005930") == "filled"


# ── V4 거래 시간 ────────────────────────────────────────────────────────────

DAYS = {
    "winter": date(2027, 1, 13),
    "summer": date(2027, 7, 14),
    **{
        f"{name}{shift:+d}": day + timedelta(days=shift)
        for name, day in (
            ("spring", date(2027, 3, 14)),
            ("autumn", date(2027, 11, 7)),
        )
        for shift in (-1, 0, 1)
    },
}
OFFSETS = {
    **dict.fromkeys(("winter", "spring-1", "autumn+0", "autumn+1"), 5),
    **dict.fromkeys(("summer", "spring+0", "spring+1", "autumn-1"), 4),
}
"그날의 낮과 밤의 UTC와의 차이. 시간대의 자료를 부르지 않고 적은 값이다."
CLOCKS = {
    time(3, 59, 59): False,
    time(4, 0): True,
    time(17, 30): True,
    time(18, 0): True,
    time(18, 0, 1): False,
}


def _local(day: str, at: time) -> datetime:
    """그 이름의 날의 뉴욕의 벽시계를 UTC로."""
    wall = datetime.combine(DAYS[day], at, tzinfo=UTC)
    return wall + timedelta(hours=OFFSETS[day])


def _judge() -> Asked:
    given = us_account(ACCT)
    made = Asked(given)
    for rule in build_rules(resolve_effective_rules(given, None)):
        made.engine.add_account_rule(rule)
    return made


async def _asked(made: Asked, lane: str) -> bool:
    """그 시각의 주문이 룰을 지났는가."""
    made.refused.clear()
    event = ORDERS[lane]()
    if lane == "new":
        object.__setattr__(event, "exchange", "US")
        object.__setattr__(event, "symbol", "AAPL")
    await made.bus.publish(event)
    assert all("Trading not allowed" in reason for reason in made.refused)
    return not made.refused


@pytest.mark.parametrize("lane", list(ORDERS))
@pytest.mark.parametrize("day", list(DAYS))
async def test_the_trading_hours_are_new_york_time(day: str, lane: str) -> None:
    """겨울의 17시 30분도 지난다. 실전이면 증권사가 받지 않을 시간이다."""
    made = _judge()
    for at, allowed in CLOCKS.items():
        with clock.use_clock(ManualClock(_local(day, at))):
            assert await _asked(made, lane) is allowed, at


async def test_korean_daytime_is_closed_and_korean_dawn_is_open() -> None:
    made = _judge()
    for day, (hour, allowed) in itertools.product(
        ((2027, 1, 13), (2027, 7, 14)), {10: False, 15: False, 1: True, 6: True}.items()
    ):
        moment = datetime(*day, hour, tzinfo=KOREA)
        with clock.use_clock(ManualClock(moment)):
            assert await _asked(made, "new") is allowed, moment


# ── V5 하루 ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("day", list(DAYS))
async def test_the_report_runs_at_half_past_six(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, day: str
) -> None:
    given = us_account(ACCT)
    manual = ManualClock(_local(day, time(12, 0)))
    with clock.use_clock(manual):
        async with books(tmp_path / "a.db", given) as made:
            waits = Waits(monkeypatch, manual)
            await waits.loop(made.scheduler, 1)
            assert waits.woke == [_local(day, time(18, 30))]
            assert [r["snapshot_date"] for r in await made.rows()] == [
                DAYS[day].isoformat()
            ]


@pytest.mark.parametrize(
    ("day", "hours"), [("winter", 24), ("spring+0", 23), ("autumn+0", 25)]
)
async def test_a_loss_counts_once_in_its_own_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, day: str, hours: int
) -> None:
    """그날의 첫 순간과 마지막 순간의 손실만 한도의 분자에 든다."""
    start, end = (at.astimezone(UTC) for at in day_bounds(DAYS[day], ZONE))
    assert (end - start) == timedelta(hours=hours)
    second = timedelta(seconds=1)
    manual = ManualClock(_local(day, time(12, 0)))
    with clock.use_clock(manual):
        async with books(tmp_path / "a.db", us_account(ACCT)) as made:
            for amount, at in (
                (1.0, start - second),
                (20.0, start),
                (300.0, end - second),
                (4000.0, end),
            ):
                await made.lose(amount, at)
            for lane in ORDERS:
                event = ORDERS[lane]()
                object.__setattr__(event, "exchange", "NYSE")
                made.seen.contexts.clear()
                await made.bus.publish(event)
                [context] = made.seen.contexts
                assert (context.daily_pnl, context.currency) == (-320.0, "USD")


async def test_the_korean_midnight_does_not_split_the_day(tmp_path: Path) -> None:
    """한국의 자정을 사이에 둔 두 체결은 같은 날, 뉴욕의 자정의 앞뒤는 다른 날이다."""
    manual = ManualClock(NOON)
    with clock.use_clock(manual):
        async with books(tmp_path / "a.db", us_account(ACCT)) as made:
            await made.lose(1.0, utc("2027-01-13T14:59:59"))
            await made.lose(1.0, utc("2027-01-13T15:00:01"))
            await made.lose(1.0, utc("2027-01-14T04:59:59"))
            await made.lose(1.0, utc("2027-01-14T05:00:01"))
            days = await made.performance.get_daily_summary(account_id=ACCT)
            assert {str(d.date): d.realized_pnl for d in days} == {
                "2027-01-13": -3.0,
                "2027-01-14": -1.0,
            }


async def test_the_day_of_each_account_is_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, noon: ManualClock
) -> None:
    """국내의 실전 계좌와 함께 떠도 서로의 하루와 보고의 시각을 바꾸지 않는다."""
    given = (us_account(), live("home"))
    async with server(tmp_path / "a.db", monkeypatch, *given) as made:
        accounts = made.services.account_service
        assert str(accounts.day_zone(US)) == NEW_YORK
        assert str(accounts.day_zone("home")) == "Asia/Seoul"
        reports = made.services.daily_report_schedulers
        found = {
            name: _next_run(NOON, one._report_time, one._zone)
            for name, one in reports.items()
        }
        assert found == {
            US: (6.5 * 3600, date(2027, 1, 13)),
            # 한국은 이미 14일 새벽 두 시다
            "home": (14 * 3600, date(2027, 1, 14)),
        }


# ── V6 기동과 시세 ──────────────────────────────────────────────────────────


class _BuysOnce(Strategy):
    """첫 스텝에 지정가 하나를 내고 가만히 있는 전략."""

    meta = StrategyMeta(name="once", version="1", description="한 번", exchange="US")
    orders = 0

    async def on_step(self, context: Any) -> list[Signal]:
        self.orders += 1
        if self.orders > 1:
            return []
        return [
            Signal(
                symbol="BRK.B", side="buy", quantity=1, order_type="limit", price=9.0
            )
        ]


async def _run_a_bot(made: Server) -> None:
    """제품의 관리자로 봇을 만들어 시작하고, 체결을 본 뒤 멈춘다."""
    manager = made.services.bot_manager
    treasury = made.treasury()
    await treasury.deallocate(BOT, 1000.0)
    await treasury.allocate("runner", 1000.0)
    await manager.create_bot(
        BotConfig(bot_id="runner", strategy_id="once", account_id=US), _BuysOnce
    )
    await manager.start_bot("runner")
    made.seen.clear()
    await until(lambda: made.of(OrderFilledEvent), "봇의 체결")
    assert [e.symbol for e in made.of(OrderFilledEvent)] == ["BRK.B"]
    await within(manager.stop_bot("runner"))


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "with-domestic-live"])
async def test_nothing_is_asked_from_boot_to_suspension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, noon: ManualClock, beside: bool
) -> None:
    """보유가 없으면 기동부터 봇과 계좌의 정지까지 해외의 요청과 조립이 0이다."""
    given = (us_account(), *([live("home")] if beside else []))
    async with server(tmp_path / "a.db", monkeypatch, *given) as made:
        await made.fund()
        ready = made.services.runtime_readiness
        assert ready.active_trading_ready(
            US, broker_type="kis-overseas", trading_mode=TradingMode.VIRTUAL
        )
        await until(made.treasury().get_last_sync_coverage, "첫 동기화")
        assert await made.order() == "filled"
        assert await made.order(side="sell", quantity=3) == "filled"
        assert "(accepted: limit)" in await made.order(order_type="market", price=None)
        await _run_a_bot(made)
        accounts = made.services.account_service
        await within(accounts.suspend(US, reason="시험", suspended_by="t"))
        assert await made.order() == "account_suspended"
        assert (made.net.sent, made.net.built) == ([], 0)
        assert accounts._brokers.keys() == ({"home"} if beside else set())


ROUNDS = 3
PERIODIC = {
    "treasury-sync",
    "readiness-self-healing",
    f"daily-report-scheduler:{US}",
}
"해외의 가상 계좌 하나로 띄운 서버에서 때를 기다려 도는 것."


@pytest.mark.parametrize("holding", [False, True], ids=["empty", "holding"])
async def test_what_the_running_server_asks_by_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, noon: ManualClock, holding: bool
) -> None:
    """주기의 일이 모두 세 바퀴 도는 동안 스스로 나가는 조회를 이름으로 센다.

    보유가 있으면 자금의 동기화가 종목마다 바퀴에 한 번 현재가를 묻는다. 잔고와 보유와
    매수 가능 금액은 묻지 않고, 대사와 체결의 폴과 종목의 동기화는 없다.
    """
    path = tmp_path / "a.db"
    if holding:
        await _hold_and_close(path, monkeypatch)
    rounds: Counter[str] = Counter()
    real = asyncio.sleep

    async def sleep(seconds: float) -> None:
        if seconds >= 0.5:
            task = asyncio.current_task()
            assert task is not None
            rounds[_periodic(task)] += 1
            noon.advance(seconds)
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    given = () if holding else (us_account(),)
    async with server(path, monkeypatch, *given) as made:
        made.services.api_gateway._default_rate_config = RateLimitConfig(1_000_000, 1)
        await until(lambda: all(rounds[name] >= ROUNDS for name in PERIODIC), "세 바퀴")
        await made.services.fill_outbox_publisher.catch_up_once()
        queries = Counter(made.net.queries)
        synced = rounds["treasury-sync"]
        assert made.net.orders == []
        assert set(rounds) == PERIODIC
        assert made.services.fill_schedulers == {}
        assert made.services.reconcile_schedulers == {}
        if holding:
            assert set(queries) == {"token", "master", "price"}
            assert ROUNDS <= queries["price"] <= synced + 1
        else:
            assert (queries, made.net.built) == (Counter(), 0)


def _periodic(task: asyncio.Task[Any]) -> str:
    """때를 기다리는 태스크의 이름."""
    sync = task.get_name() == f"treasury-balance-sync-{US}"
    return "treasury-sync" if sync else task.get_name()


async def _hold_and_close(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with server(path, monkeypatch, us_account()) as made:
        await made.fund()
        assert await made.order(quantity=10, price=100.0) == "filled"


@pytest.mark.parametrize("refused", [False, True], ids=["quote", "auth-fails"])
async def test_a_holding_is_valued_by_the_sync_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, noon: ManualClock, refused: bool
) -> None:
    """기동은 시세를 기다리지 않는다. 묻지 못하면 평균 단가로 평가하고 정지는 돈다."""
    path = tmp_path / "a.db"
    await _hold_and_close(path, monkeypatch)
    token = Reply.of({"error_code": "EGW00103"}, status=403)
    answers = replies(token=token) if refused else replies()
    async with server(path, monkeypatch, answers=answers) as made:
        treasury = made.treasury()
        assert (made.net.sent, treasury.get_last_sync_coverage()) == ([], None)
        await until(treasury.get_last_sync_coverage, "첫 동기화")
        value = 1000.0 if refused else 10 * QUOTE
        assert treasury._eval_amount == pytest.approx(value)
        gateway = made.services.api_gateway
        if refused:
            with pytest.raises(AuthenticationError):
                await gateway.get_current_price("AAPL", account_id=US)
        else:
            assert await gateway.get_current_price("AAPL", account_id=US) == QUOTE
        assert made.net.orders == []
        accounts = made.services.account_service
        await within(accounts.suspend(US, reason="시험", suspended_by="t"))
        await made.services.bot_manager.stop_all()


HOOKS = ("on_fill", "on_order_update", "on_data")


class _Asks(Strategy):
    """``hook`` 이 불리면 그 안에서 현재가를 묻는 전략."""

    meta = StrategyMeta(
        name="asks",
        version="1",
        description="훅에서 묻는다",
        exchange="US",
        accepts_external_signals=True,
    )
    hook = ""
    symbol = "AAPL"
    limited: ClassVar[dict[str, bool]] = {}
    answers: ClassVar[list[float]] = []

    async def _ask(self, name: str) -> None:
        if self.hook == name:
            self.limited[name] = _LIMITED.get()
            self.answers.append(await self.ctx.get_current_price(self.symbol))

    async def on_step(self, context: Any) -> list[Signal]:
        if "on_step" in self.limited:
            return []
        self.limited["on_step"] = _LIMITED.get()
        if self.hook == "on_data":
            return []
        kind, price = {"on_fill": ("limit", 9.0)}.get(self.hook, ("market", None))
        return [
            Signal(
                symbol=self.symbol,
                side="buy",
                quantity=1,
                order_type=kind,
                price=price,
            )
        ]

    async def on_fill(self, fill: dict[str, Any]) -> list[Signal]:
        await self._ask("on_fill")
        return []

    async def on_order_update(self, update: dict[str, Any]) -> None:
        await self._ask("on_order_update")

    async def on_data(self, data: dict[str, Any]) -> list[Signal]:
        await self._ask("on_data")
        return []


_LIMITED: ContextVar[bool] = ContextVar("limited", default=False)
"지금의 코드를 ``asyncio.wait_for`` 가 재고 있는가."


async def _home_fill(made: Server) -> None:
    """국내 실전의 체결 하나를 반영하고 발행한다."""
    known = {"account_id": "home", "broker_order_id": "7"}
    await made.services.order_tracker.open(
        **known,
        order_id="home-1",
        bot_id="home-bot",
        strategy_id="s1",
        symbol="005930",
        side="buy",
        order_type="limit",
        ordered_qty=1.0,
        order_price=100.0,
        exchange="KRX",
        submitted_date="20270114",
    )
    await apply_fill(
        made.services.fill_applier,
        **known,
        observed_cumulative=1.0,
        avg_price=100.0,
        submitted_date="20270114",
    )
    await made.services.fill_outbox_publisher.catch_up_once()
    assert "home" in [e.account_id for e in made.of(OrderFilledEvent)]


def _suspend(name: str) -> Any:
    return lambda made: made.services.account_service.suspend(
        name, reason="시험", suspended_by="t"
    )


MEANWHILE: dict[str, Any] = {
    "domestic-live-suspend": _suspend("home"),
    "suspend-all": lambda made: made.services.account_service.suspend_all(
        reason="시험", suspended_by="t"
    ),
    "own-account-suspend": _suspend(US),
    "own-bot-stop": lambda made: made.services.bot_manager.stop_bot("asker"),
    "domestic-live-fill": _home_fill,
}
"훅이 답을 기다리는 동안 끝나야 하는 일."


@pytest.mark.parametrize("job", list(MEANWHILE))
@pytest.mark.parametrize("hook", HOOKS)
async def test_a_hook_that_asks_holds_back_no_stop_and_no_fill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    noon: ManualClock,
    hook: str,
    job: str,
) -> None:
    """전략의 훅이 시세를 물으면 그 처리기가 종목 파일을 기다린다.

    파일이 답하지 않는 동안에도 정지와 국내의 체결은 끝나고, 스텝의 시간 제한은 훅에
    걸리지 않는다.
    """
    wait_for = asyncio.wait_for

    async def noted(awaitable: Any, timeout: float | None) -> Any:
        token = _LIMITED.set(True)
        try:
            return await wait_for(awaitable, timeout)
        finally:
            _LIMITED.reset(token)

    monkeypatch.setattr(asyncio, "wait_for", noted)
    monkeypatch.setattr(_Asks, "hook", hook)
    monkeypatch.setattr(_Asks, "limited", {})
    monkeypatch.setattr(_Asks, "answers", [])
    slow = _slow_files()
    given = (us_account(), live("home"))
    answers = {**replies(), **{u: Reply(content=f) for u, f in slow.items()}}
    async with server(tmp_path / "a.db", monkeypatch, *given, answers=answers) as made:
        pushed = None
        try:
            await made.fund(bot="asker")
            manager = made.services.bot_manager
            await manager.create_bot(
                BotConfig(bot_id="asker", strategy_id="asks", account_id=US), _Asks
            )
            await manager.start_bot("asker")
            await until(lambda: "on_step" in _Asks.limited, "첫 스텝")
            if hook == "on_data":
                pushed = asyncio.create_task(
                    made.bus.publish(
                        ExternalSignalEvent(
                            account_id=US, bot_id="asker", symbol="AAPL", action="buy"
                        )
                    )
                )
            await until(lambda: any(f.asked for f in slow.values()), "파일의 요청")
            await within(MEANWHILE[job](made))
            assert _Asks.answers == [], "훅은 아직 기다린다"
            assert _Asks.limited == {"on_step": True, hook: False}
        finally:
            for one in slow.values():
                one.go.set()
            if pushed is not None:
                await within(pushed)


class _SlowWire(Wire):
    """현재가를 놓아 줄 때까지 답하지 않는 국내의 가짜 증권사."""

    go: ClassVar[asyncio.Event]
    priced: ClassVar[list[str]] = []

    async def get_current_price(self, symbol: str) -> float:
        self.priced.append(symbol)
        await self.go.wait()
        return QUOTE


@pytest.mark.parametrize("broker_type", ["kis-overseas", "kis-domestic"])
async def test_limit_a_republished_fill_waits_for_the_hook_and_holds_the_others(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    noon: ManualClock,
    broker_type: str,
) -> None:
    """한계: 끊긴 체결을 공용 발행기가 다시 발행할 때 훅이 시세를 물으면, 국내 실전의
    체결의 발행도 그 답까지 기다린다. 답이 오면 빠짐없이 한 번 나간다.

    국내의 가상 계좌에도 같은 꼴이 있다.
    """
    monkeypatch.setattr(_Asks, "hook", "on_fill")
    monkeypatch.setattr(_Asks, "limited", {})
    monkeypatch.setattr(_Asks, "answers", [])
    meta = StrategyMeta(name="asks", version="1", description="묻는다", exchange="*")
    monkeypatch.setattr(_Asks, "meta", meta)
    monkeypatch.setattr(_SlowWire, "go", asyncio.Event(), raising=False)
    monkeypatch.setattr(_SlowWire, "priced", [])
    slow = _slow_files()
    answers = {**replies(), **{u: Reply(content=f) for u, f in slow.items()}}
    if broker_type == "kis-overseas":
        given = us_account()
    else:
        given = live(US)
        given.trading_mode = TradingMode.VIRTUAL
        monkeypatch.setattr(_Asks, "symbol", "005930")
    cut, held = asyncio.Event(), asyncio.Event()

    async def stall(event: OrderFilledEvent) -> None:
        """첫 발행만 훅의 앞에서 붙든다."""
        if event.account_id == US and not held.is_set():
            held.set()
            await cut.wait()

    async with server(
        tmp_path / "a.db", monkeypatch, given, live("home"), answers=answers
    ) as made:
        services = made.services
        stops: list[asyncio.Task[Any]] = []
        try:
            if broker_type == "kis-domestic":
                monkeypatch.setitem(
                    service_module._BROKER_REGISTRY, broker_type, _SlowWire
                )
                noon.advance(10 * 3600.0)
            made.bus.subscribe(OrderFilledEvent, stall, priority=1)
            await made.fund(bot="asker")
            manager = services.bot_manager
            await manager.create_bot(
                BotConfig(bot_id="asker", strategy_id="asks", account_id=US), _Asks
            )
            await manager.start_bot("asker")
            await until(held.is_set, "끊을 발행")
            manager.get_bot("asker")._run.task.cancel()
            await until(
                lambda: _SlowWire.priced or any(f.asked for f in slow.values()),
                "다시 발행이 부른 훅의 물음",
            )
            stops.append(asyncio.create_task(_home_fill(made)))
            publisher = services.fill_outbox_publisher
            outbox = services.fill_outbox

            async def waiting() -> set[str]:
                rows = await outbox.fetch_unpublished(limit=100)
                return {json.loads(row["payload"])["account_id"] for row in rows}

            async with asyncio.timeout(WAIT_SECONDS):
                while "home" not in await waiting():
                    await asyncio.sleep(0.001)
            assert publisher._drain_lock.locked()
            assert await waiting() == {US, "home"}
            assert [e.account_id for e in made.of(OrderFilledEvent)] == []
            assert _Asks.answers == []
        finally:
            cut.set()
            _SlowWire.go.set()
            for one in slow.values():
                one.go.set()
            for task in stops:
                await within(task)
        assert _Asks.answers == [QUOTE]
        assert [e.account_id for e in made.of(OrderFilledEvent)] == [US, "home"]
        assert await waiting() == set()


async def test_the_wait_of_one_question_has_a_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """물음 하나의 기본의 기한: 토큰 10초와 파일 셋 30초, 그 뒤의 현재가 18초.

    토큰과 파일은 다시 시도하지 않고, 현재가는 세 번까지 1초와 2초를 쉬며 보낸다.
    """
    assert (kis.DEFAULT_TIMEOUT_AUTH, kis_overseas_listing.DOWNLOAD_TIMEOUT) == (10, 10)
    late = Reply(error=TimeoutError())
    rested: list[float] = []

    async def rest(handler: Any, attempt: int, *_: Any) -> None:
        rested.append(handler.backoff_delay(attempt))

    monkeypatch.setattr(kis.KISRetryHandler, "wait_and_log", rest)
    monkeypatch.setattr(kis.KISBaseAdapter, "_rate_limit_wait", _no_wait_of)
    net = Net(monkeypatch, replies(token=late))
    adapter = KISOverseasAdapter(dict(CONFIG))
    with pytest.raises(TimeoutError):
        await adapter.connect()
    assert net.queries == ["token"]
    for url in master_replies(masters()):
        answers = {**replies(price=late), url: late}
        broken, wire = overseas(answers)
        with pytest.raises(BrokerError):
            await broken.get_current_price("AAPL")
        assert len(wire.calls) <= 3
    asked, wire = overseas(replies(price=late))
    with pytest.raises(BrokerError):
        await asked.get_current_price("AAPL")
    assert [url.endswith(PRICE_PATH) for _, url, _ in wire.calls].count(True) == 3
    assert (rested, asked._timeout_query) == ([1.0, 2.0], 5)


async def _no_wait_of(adapter: Any) -> None:
    """호출의 창을 기다리지 않는다."""


async def test_broker_status_and_balance_read_the_dollar_wallet(us: Server) -> None:
    """가상 계좌의 두 명령은 증권사의 통장을 조회로만 읽는다."""
    us.net.replies |= {
        f"{LIVE}{BALANCE_PATH}": Reply.of({"rt_cd": "0", "output1": []}, tr_cont="D"),
        f"{LIVE}{BUYABLE_PATH}": Reply.of({"rt_cd": "0", "output": buyable_output()}),
    }
    services: Any = SimpleNamespace(account=us.services.account_service)
    broker = await us.services.account_service.get_broker(US)
    broker._rate_limit_wait = _no_wait
    status = await ipc_registry._handle_broker_status(
        services, ipc_requests.BrokerStatusRequest(account_id=US), "t"
    )
    assert status == {"connected": True, "healthy": True, "exchange": "US"}
    balance = await ipc_registry._handle_broker_balance(
        services, ipc_requests.BrokerBalanceRequest(account_id=US), "t"
    )
    assert balance["currency"] == "USD"
    held = await ipc_registry._handle_broker_positions(
        services, ipc_requests.BrokerPositionsRequest(account_id=US), "t"
    )
    assert held == {"positions": []}
    assert us.net.orders == []
    asked = {"token", "master", "price", "inquire-balance", "inquire-psamount"}
    assert set(us.net.queries) == asked


async def _no_wait() -> None:
    """멈춘 시계에서는 어댑터의 호출의 창이 지나지 않는다."""


class _Slow:
    """놓아 줄 때까지 본문을 내지 않는 파일. 기한은 테스트의 ``within`` 이 둔다."""

    def __init__(self, data: bytes) -> None:
        self.data, self.go, self.asked = data, asyncio.Event(), 0

    async def iter_chunked(self, _: int) -> AsyncIterator[bytes]:
        self.asked += 1
        await self.go.wait()
        yield self.data


def _slow_files() -> dict[str, _Slow]:
    """세 종목 파일의 주소마다의 답하지 않는 파일."""
    files = masters()
    return {
        url: _Slow(data)
        for url, data in zip(master_replies(files), files.values(), strict=True)
    }


async def test_the_load_goes_on_after_the_step_timed_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, noon: ManualClock
) -> None:
    """물음이 시간 초과로 취소돼도 받기는 이어지고, 다음 물음은 다시 받지 않는다."""
    slow = _slow_files()
    answers = {**replies(), **{u: Reply(content=f) for u, f in slow.items()}}
    async with server(
        tmp_path / "a.db", monkeypatch, us_account(), answers=answers
    ) as made:
        gateway = made.services.api_gateway
        try:
            step = asyncio.create_task(gateway.get_current_price("AAPL", account_id=US))
            await until(lambda: any(s.asked for s in slow.values()), "파일의 요청")
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(step, 0)
        finally:
            for one in slow.values():
                one.go.set()
        price = await within(gateway.get_current_price("AAPL", account_id=US))
        assert price == QUOTE
        assert [one.asked for one in slow.values()] == [1, 1, 1]
        assert made.net.sent.count(f"POST {LIVE}/oauth2/tokenP") == 1
