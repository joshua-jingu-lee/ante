"""거래의 행은 계좌의 시장의 통화를 적고, 대사 보정의 행은 거래소도 적는다 (#3917).

스펙: ``docs/specs/trade/03-01-trade-record.md`` 의 ``currency``. 부품은 ``main`` 의
배선이 조립한 것이고(``_account_day_orders.daemon``), 계좌의 행은 검사를 지나지 않고
DB에 넣는다.
``DOMESTIC_ROWS`` 는 고치기 전의 소스가 쓴 행을 글자로 떠 둔 것이다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from collections import Counter
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from click.testing import CliRunner

import ante.account.presets as presets
import ante.account.service as service_module
from ante.account.errors import AccountNotFoundError
from ante.account.models import Account
from ante.account.timezone import day_zone
from ante.broker.registry import BROKER_REGISTRY
from ante.cli.main import cli
from ante.core import clock
from ante.eventbus.events import (
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderModifyExecutedEvent,
    OrderRejectedEvent,
)
from tests.conftest import ManualClock
from tests.unit._account_day import ACCT, BOT, NEW_YORK, STRATEGY, account, utc
from tests.unit._account_day_orders import Daemon, Scripted, daemon, live
from tests.unit._fill_reports import apply_fill
from tests.unit.test_trade_cli_output_bytes import _MASTER

NOW = utc("2026-07-15T01:00")
RANDOM_IDS = ("broker fill", "adjustment")
"만들 때마다 ``trade_id`` 가 달라지는 종류."

COLUMNS = (
    "trade_id bot_id strategy_id symbol side quantity price status order_type reason "
    "commission timestamp order_id account_id currency exchange"
)
KINDS = {
    "rejected": OrderRejectedEvent,
    "failed": OrderFailedEvent,
    "cancelled": OrderCancelledEvent,
    "modified": OrderModifyExecutedEvent,
}
SEVEN = ("broker fill", "virtual fill", *KINDS, "adjustment")


async def written(made: Daemon) -> dict[str, Any]:
    """방금 쓰인 하나뿐인 거래의 행. 읽고 지운다."""
    db = made.services.db
    [row] = await db.fetch_all("SELECT * FROM trades")
    await db.execute("DELETE FROM trades")
    return dict(row)


async def broker_fill(made: Daemon, account_id: str, exchange: str) -> float:
    services = made.services
    await services.order_tracker.open(
        order_id=f"{account_id}-real",
        account_id=account_id,
        bot_id=BOT,
        strategy_id=STRATEGY,
        broker_order_id="0000001",
        symbol="000001",
        side="buy",
        order_type="limit",
        ordered_qty=10.0,
        submitted_date="20260715",
        exchange=exchange,
    )
    return await apply_fill(
        services.fill_applier,
        account_id=account_id,
        broker_order_id="0000001",
        observed_cumulative=4.0,
        avg_price=100.0,
        submitted_date="20260715",
    )


async def virtual_fill(made: Daemon, account_id: str, exchange: str) -> bool:
    return await made.services.fill_applier.apply_direct_fill(
        account_id=account_id,
        order_id=f"{account_id}-virtual",
        bot_id=BOT,
        strategy_id=STRATEGY,
        symbol="000002",
        side="buy",
        quantity=3.0,
        price=200.0,
        commission=0.5,
        order_type="market",
        exchange=exchange,
        timestamp=NOW,
    )


async def publish(made: Daemon, kind: str, account_id: str, exchange: str) -> None:
    about = "error_message" if kind == "failed" else "reason"
    more: dict[str, Any] = {about: f"why {kind}"}
    if kind in ("rejected", "failed"):
        more["order_type"] = "limit"
    await made.bus.publish(
        KINDS[kind](
            event_id=UUID(int=1 + list(KINDS).index(kind)),
            timestamp=NOW,
            account_id=account_id,
            order_id=f"{account_id}-{kind}",
            bot_id=BOT,
            strategy_id=STRATEGY,
            symbol="000003",
            side="sell",
            quantity=2.0,
            price=300.0,
            exchange=exchange,
            **more,
        )
    )


async def write(made: Daemon, kind: str, account_id: str, exchange: str) -> None:
    if kind == "broker fill":
        assert await broker_fill(made, account_id, exchange) == 4.0
    elif kind == "virtual fill":
        assert await virtual_fill(made, account_id, exchange)
    elif kind == "adjustment":
        await made.services.trade_service.correct_position(
            BOT, "000001", 9.0, account_id=account_id, reason="reconciliation"
        )
    else:
        await publish(made, kind, account_id, exchange)


async def seven(
    made: Daemon, exchange: str, account_id: str = ACCT
) -> dict[str, dict[str, Any]]:
    """일곱 종류의 행. ``exchange`` 는 이벤트와 추적 기록이 싣는 거래소다."""
    rows = {}
    for kind in SEVEN:
        await write(made, kind, account_id, exchange)
        rows[kind] = await written(made)
    return rows


# ── 국내는 고치기 전과 같다 ──

DOMESTIC_ROWS: dict[str, tuple[Any, ...]] = {
    "broker fill": (
        "-",
        "bot-1",
        "s1",
        "000001",
        "buy",
        4.0,
        100.0,
        "filled",
        "limit",
        "",
        0.0,
        "2026-07-15T01:00:00+00:00",
        "acc-real",
        "acc",
        "KRW",
        "KRX",
    ),
    "virtual fill": (
        "25cde9e9-32f4-5f4f-9e35-1ee328188658",
        "bot-1",
        "s1",
        "000002",
        "buy",
        3.0,
        200.0,
        "filled",
        "market",
        "",
        0.5,
        "2026-07-15T01:00:00+00:00",
        "acc-virtual",
        "acc",
        "KRW",
        "KRX",
    ),
    "rejected": (
        "00000000-0000-0000-0000-000000000001",
        "bot-1",
        "s1",
        "000003",
        "sell",
        2.0,
        300.0,
        "rejected",
        "limit",
        "why rejected",
        0.0,
        "2026-07-15T01:00:00+00:00",
        "acc-rejected",
        "acc",
        "KRW",
        "KRX",
    ),
    "failed": (
        "00000000-0000-0000-0000-000000000002",
        "bot-1",
        "s1",
        "000003",
        "sell",
        2.0,
        0.0,
        "failed",
        "limit",
        "why failed",
        0.0,
        "2026-07-15T01:00:00+00:00",
        "acc-failed",
        "acc",
        "KRW",
        "KRX",
    ),
    "cancelled": (
        "00000000-0000-0000-0000-000000000003",
        "bot-1",
        "s1",
        "000003",
        "sell",
        2.0,
        0.0,
        "cancelled",
        "",
        "why cancelled",
        0.0,
        "2026-07-15T01:00:00+00:00",
        "acc-cancelled",
        "acc",
        "KRW",
        "KRX",
    ),
    "modified": (
        "00000000-0000-0000-0000-000000000004",
        "bot-1",
        "s1",
        "000003",
        "sell",
        2.0,
        300.0,
        "modified",
        "",
        "why modified",
        0.0,
        "2026-07-15T01:00:00+00:00",
        "acc-modified",
        "acc",
        "KRW",
        "KRX",
    ),
    "adjustment": (
        "-",
        "bot-1",
        "",
        "000001",
        "adjustment",
        5.0,
        0.0,
        "adjusted",
        "",
        "reconciliation",
        0.0,
        "2026-07-15T01:00:00+00:00",
        None,
        "acc",
        "KRW",
        "KRX",
    ),
}

STORED = {
    "fits": ("KRX", "KRW"),
    "usd": ("KRX", "USD"),
    "blank": ("KRX", ""),
    "lower case": ("KRX", "krw"),
    "nyse": ("NYSE", "KRW"),
    "test": ("TEST", "KRW"),
    "us": ("US", "USD"),
}
"``kis-domestic`` 으로 저장된 (거래소, 통화). 첫 줄만 프리셋과 같다."


@pytest.mark.parametrize("stored", list(STORED))
async def test_every_domestic_row_is_word_for_word_the_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """어긋난 채 저장된 계좌도 같다. 이벤트의 거래소는 저장된 값이 그대로 실린다."""
    given = live(zone=NEW_YORK) if stored != "fits" else live()
    given.exchange, given.currency = STORED[stored]
    with clock.use_clock(ManualClock(NOW)):
        async with daemon(tmp_path / "a.db", monkeypatch, given) as made:
            kept = made.services.account_service.get_sync(ACCT)
            assert (kept.exchange, kept.currency) == STORED[stored]
            rows = await seven(made, given.exchange)
    for kind, row in rows.items():
        assert row.pop("created_at")
        assert " ".join(row) == COLUMNS
        if kind in RANDOM_IDS:
            assert UUID(row.pop("trade_id"))
            row = {"trade_id": "-", **row}
        *expected, exchange = DOMESTIC_ROWS[kind]
        if kind != "adjustment":
            exchange = given.exchange
        assert tuple(row.values()) == (*expected, exchange), kind


# ── 행의 표 ──

LONDON, CARRIED = "Europe/London", "AMEX"
"모든 계좌에 저장된 시간대, 이벤트와 추적 기록이 싣는 거래소. 어느 프리셋과도 다르다."
GHOST = "ghost"
"행이 없는 계좌."

ACCOUNTS: dict[str, tuple[str, str, str, tuple[str, str]]] = {
    "kis": ("kis-domestic", "KRX", "KRW", ("KRX", "KRW")),
    "kis-usd": ("kis-domestic", "KRX", "USD", ("KRX", "KRW")),
    "kis-blank": ("kis-domestic", "KRX", "", ("KRX", "KRW")),
    "kis-lower": ("kis-domestic", "KRX", "krw", ("KRX", "KRW")),
    "kis-nyse": ("kis-domestic", "NYSE", "KRW", ("KRX", "KRW")),
    "kis-test": ("kis-domestic", "TEST", "KRW", ("KRX", "KRW")),
    "kis-us": ("kis-domestic", "US", "KRW", ("KRX", "KRW")),
    "test-won": ("test", "TEST", "KRW", ("TEST", "KRW")),
    "mock-won": ("mock", "TEST", "KRW", ("TEST", "KRW")),
    "mock-usd": ("mock", "US", "USD", ("US", "USD")),
    "old-usd": ("no-such-type", "NYSE", "USD", ("NYSE", "USD")),
    "us-nyse": ("kis-overseas", "NYSE", "USD", ("US", "USD")),
    "new-usd": ("temp-us", "KRX", "KRW", ("US", "USD")),
}
"계좌마다 (타입, 저장된 거래소, 저장된 통화, 새 행의 (거래소, 통화))."


def stored_account(name: str) -> Account:
    broker_type, exchange, currency, _ = ACCOUNTS[name]
    real = broker_type in ("kis-domestic", "temp-us")
    given = live(name, broker_type) if real else account(broker_type)
    given.account_id, given.timezone = name, LONDON
    given.exchange, given.currency = exchange, currency
    return given


@pytest.fixture
def temp_us(monkeypatch: pytest.MonkeyPatch) -> None:
    """임시로 끼운 미국 시장의 타입."""
    preset = dataclasses.replace(
        presets.BROKER_PRESETS["kis-domestic"],
        exchange="US",
        currency="USD",
        timezone=NEW_YORK,
        required_credentials=[],
    )
    monkeypatch.setitem(presets.BROKER_PRESETS, "temp-us", preset)
    for registry in (service_module._BROKER_REGISTRY, BROKER_REGISTRY):
        monkeypatch.setitem(registry, "temp-us", Scripted)


@pytest.fixture
async def everyone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, temp_us: None
) -> AsyncIterator[Daemon]:
    """표의 계좌를 모두 함께 띄운 서버. 메모리에 없는 계좌만 없다."""
    with clock.use_clock(ManualClock(NOW)):
        async with daemon(
            tmp_path / "a.db", monkeypatch, *map(stored_account, ACCOUNTS)
        ) as made:
            yield made


def expected_cell(name: str, kind: str) -> tuple[str, str]:
    exchange, currency = ACCOUNTS[name][3] if name in ACCOUNTS else ("XXXX", "XXX")
    return (exchange if kind == "adjustment" else CARRIED), currency


@pytest.mark.parametrize("kind", SEVEN)
async def test_the_rows_of_every_account_carry_its_market(
    everyone: Daemon, kind: str
) -> None:
    """한 서버의 계좌마다 자기 통화다. 거래소를 정의에서 적는 것은 보정의 행뿐이다."""
    got = {}
    for name in (*ACCOUNTS, GHOST):
        await write(everyone, kind, name, CARRIED)
        row = await written(everyone)
        assert row["account_id"] == name
        got[name] = (row["exchange"], row["currency"])
    assert got == {name: expected_cell(name, kind) for name in got}


async def test_only_the_dollar_and_unknown_accounts_differ_from_the_old_formula(
    everyone: Daemon,
) -> None:
    """옛 산식은 언제나 ``KRW`` 이고 보정의 거래소는 언제나 ``KRX`` 다."""
    different: Counter[str] = Counter()
    for name in (*ACCOUNTS, GHOST):
        for kind, row in (await seven(everyone, CARRIED, name)).items():
            old = ("KRX" if kind == "adjustment" else CARRIED, "KRW")
            different[name] += (row["exchange"], row["currency"]) != old
    dollars = {"mock-usd": 7, "old-usd": 7, "us-nyse": 7, "new-usd": 7}
    # 행이 없는 계좌는 통화를 정할 수 없다고 적는다 (#3953)
    unknown = {GHOST: 7}
    # 가짜 증권사의 보정의 행은 제품에서 생기지 않는다
    fakes = {"test-won": 1, "mock-won": 1}
    assert +different == {**dollars, **unknown, **fakes}


@pytest.mark.parametrize("name", [*ACCOUNTS, None])
def test_the_market_and_the_day_choose_the_same_side(
    temp_us: None, name: str | None
) -> None:
    """저장된 세 값이 모두 프리셋과 다를 때 둘 다 프리셋이거나 둘 다 저장된 값이다."""
    if name is None:
        assert presets.account_market(None) == ("KRX", "KRW")
        assert str(day_zone(None)) == "Asia/Seoul"
        return
    given = stored_account(name)
    given.exchange, given.currency = "AMEX", "EUR"
    preset = presets.BROKER_PRESETS.get(given.broker_type)
    zone, market = str(day_zone(given)), presets.account_market(given)
    if zone == LONDON:
        assert market == ("AMEX", "EUR")
    else:
        assert preset is not None
        assert (*market, zone) == (preset.exchange, preset.currency, preset.timezone)


# ── 체결을 막지 않는다 ──


async def applied(made: Daemon, name: str) -> dict[str, Any]:
    """그 계좌의 거래와 보유와 추적의 누적과 발행 대기의 행."""
    db = made.services.db
    trades = await db.fetch_all(
        "SELECT quantity, currency FROM trades WHERE account_id = ? ORDER BY rowid",
        (name,),
    )
    held = await db.fetch_all(
        "SELECT symbol, quantity FROM positions WHERE account_id = ?", (name,)
    )
    tracked = await db.fetch_all(
        "SELECT recorded_filled_qty FROM order_tracker WHERE account_id = ?", (name,)
    )
    waiting = await db.fetch_all("SELECT payload FROM fill_outbox ORDER BY id")
    return {
        "trades": [tuple(r.values()) for r in map(dict, trades)],
        "held": [tuple(r.values()) for r in map(dict, held)],
        "tracked": [r["recorded_filled_qty"] for r in tracked],
        "waiting": [json.loads(r["payload"]) for r in waiting],
    }


async def test_a_fill_of_an_unknown_account_is_applied_with_an_error(
    everyone: Daemon, caplog: pytest.LogCaptureFixture
) -> None:
    with pytest.raises(AccountNotFoundError):
        everyone.services.account_service.market(GHOST)
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="ante.trade.market"):
        assert await broker_fill(everyone, GHOST, "KRX") == 4.0
        warned = [r.getMessage() for r in caplog.records if GHOST in r.getMessage()]
        assert any("XXX" in message for message in warned), warned
        caplog.clear()
        assert await virtual_fill(everyone, GHOST, "KRX")
        warned = [r.getMessage() for r in caplog.records if GHOST in r.getMessage()]
        assert any("XXX" in message for message in warned), warned
    got = await applied(everyone, GHOST)
    assert got["trades"] == [(4.0, "XXX"), (3.0, "XXX")]
    assert got["held"] == [("000001", 4.0), ("000002", 3.0)]
    assert got["tracked"] == [4.0]
    assert [p["quantity"] for p in got["waiting"]] == [4.0, 3.0]


async def test_a_fill_is_applied_while_the_accounts_cannot_be_read(
    everyone: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """계좌의 표도 계좌 서비스의 조회도 실패한다. 통화는 메모리의 계좌의 것이다."""

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("accounts cannot be read")

    accounts = everyone.services.account_service
    for name in ("get", "list"):
        monkeypatch.setattr(accounts, name, broken)
    await everyone.services.db.execute("ALTER TABLE accounts RENAME TO gone")
    assert await broker_fill(everyone, "mock-usd", "US") == 4.0
    assert await virtual_fill(everyone, "mock-usd", "US")
    got = await applied(everyone, "mock-usd")
    assert got["trades"] == [(4.0, "USD"), (3.0, "USD")]
    assert got["held"] == [("000001", 4.0), ("000002", 3.0)]
    assert (got["tracked"], len(got["waiting"])) == ([4.0], 2)


async def money_and_rows(path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """실전 주문의 체결, 가상 체결, 거부, 보정 뒤의 장부와 행마다의 시장."""
    given = live(ACCT, "mock")
    given.exchange, given.currency = "US", "USD"
    async with daemon(path, monkeypatch, given) as made:
        order = await made.submit()
        services = made.services
        await apply_fill(
            services.fill_applier,
            account_id=ACCT,
            broker_order_id=order.broker_order_id,
            observed_cumulative=4.0,
            avg_price=100.0,
            submitted_date=order.submitted_date,
        )
        assert await virtual_fill(made, ACCT, "US")
        await services.fill_outbox_publisher.catch_up_once()
        await publish(made, "rejected", ACCT, "US")
        await write(made, "adjustment", ACCT, "US")
        rows = await services.db.fetch_all(
            "SELECT status, exchange, currency FROM trades ORDER BY rowid"
        )
        books = await made.books()
        # 가짜 증권사가 주문마다 임의로 만드는 번호
        assert books["order_tracker"][0].pop("broker_order_id")
        return books, [tuple(dict(row).values()) for row in rows]


UNREADABLE: dict[str, Any] = {
    "raises": RuntimeError("market cannot be read"),
    "none": None,
    "another object": object(),
    "plain tuple": ("US", "USD"),
    "currency none": ("US", None),
    "currency blank": ("US", ""),
    "currency spaces": ("US", " "),
    "currency number": ("US", 840),
    "exchange none": (None, "USD"),
    "exchange blank": ("", "USD"),
    "exchange number": (1, "USD"),
}
"시장을 읽는 함수의 틀린 답. ``plain tuple`` 이 아닌 짝은 ``Market`` 으로 감싼다."


@pytest.mark.parametrize("answer", list(UNREADABLE))
async def test_everything_is_recorded_while_the_market_cannot_be_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: str,
) -> None:
    """예외도 꼴이 틀린 답도 같다. 장부는 같고 행은 ``XXX`` 와 오류 한 줄이다."""

    def broken(_: Any, account_id: str) -> Any:
        given = UNREADABLE[answer]
        if isinstance(given, Exception):
            raise given
        if isinstance(given, tuple) and answer != "plain tuple":
            return presets.Market(*given)
        return given

    # 틀의 실전 주문은 거래소를 싣지 않아 이벤트의 기본값이다
    carried = [("filled", "KRX"), ("filled", "US"), ("rejected", "US")]
    with clock.use_clock(ManualClock(NOW)):
        books, rows = await money_and_rows(tmp_path / "a.db", monkeypatch)
        assert rows == [
            *((*row, "USD") for row in carried),
            ("adjusted", "US", "USD"),
        ]
        assert books["budget"][2] == 4.0 * 100.0 + 3.0 * 200.0 + 0.5
        monkeypatch.setattr(service_module.AccountService, "market", broken)
        with caplog.at_level(logging.WARNING):
            caplog.clear()
            found, rows = await money_and_rows(tmp_path / "b.db", monkeypatch)
    assert found == books
    assert rows == [*((*row, "XXX") for row in carried), ("adjusted", "XXXX", "XXX")]
    warned = [r.getMessage() for r in caplog.records if "XXX" in r.getMessage()]
    assert len(warned) == len(rows) and all(ACCT in message for message in warned)


PAYLOAD = set(
    "account_id order_id broker_order_id bot_id strategy_id symbol side quantity price "
    "order_type fill_dedup_key exchange".split()
)
"""발행 대기의 내용의 열쇠. ``commission`` 은 가상 체결의 것에 늘 있고, 증권사를 거친
체결의 것에는 0이 아닐 때만 있다."""


async def test_partial_fills_and_a_second_look_keep_their_rows_and_events(
    everyone: Daemon,
) -> None:
    """부분 체결마다 한 행이고 다시 본 누적은 행을 더하지 않는다. 통화는 행에만 있다."""
    applier = everyone.services.fill_applier
    assert await broker_fill(everyone, "mock-usd", "US") == 4.0
    for seen, delta in ((4.0, 0.0), (10.0, 6.0), (10.0, 0.0)):
        found = await apply_fill(
            applier,
            account_id="mock-usd",
            broker_order_id="0000001",
            observed_cumulative=seen,
            avg_price=100.0,
            submitted_date="20260715",
        )
        assert found == delta
    assert await virtual_fill(everyone, "mock-usd", "US")
    assert not await virtual_fill(everyone, "mock-usd", "US")
    got = await applied(everyone, "mock-usd")
    assert got["trades"] == [(4.0, "USD"), (6.0, "USD"), (3.0, "USD")]
    assert got["held"] == [("000001", 10.0), ("000002", 3.0)]
    assert got["tracked"] == [10.0]
    keys = [set(payload) for payload in got["waiting"]]
    assert keys == [PAYLOAD, PAYLOAD, PAYLOAD | {"commission"}]
    assert "currency" not in {f.name for f in dataclasses.fields(OrderFilledEvent)}


async def test_a_rated_account_adds_its_fee_to_the_waiting_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """제품의 조립이 계좌의 요율을 반영에 준다. 매수 4주를 100달러에 0.25%다 (#3962)."""
    given = stored_account("mock-usd")
    with clock.use_clock(ManualClock(NOW)):
        async with daemon(tmp_path / "a.db", monkeypatch, given) as made:
            read = made.services.account_service.get_sync("mock-usd")
            read.buy_commission_rate = Decimal("0.0025")
            assert await broker_fill(made, "mock-usd", "US") == 4.0
            [payload] = (await applied(made, "mock-usd"))["waiting"]
            [row] = await made.services.db.fetch_all("SELECT commission FROM trades")
    assert payload.keys() == PAYLOAD | {"commission"}
    assert payload["commission"] == row["commission"] == 1.0


# ── 이미 저장된 행 ──


def test_a_stored_row_is_left_alone_and_listed_as_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``USD`` 계좌의 ``KRW`` 로 저장된 옛 행. 다시 띄운 뒤의 새 행만 ``USD`` 다."""
    path = tmp_path / "db" / "ante.db"
    path.parent.mkdir()
    given = stored_account("mock-usd")

    async def old() -> dict[str, Any]:
        async with daemon(path, monkeypatch, given) as made:
            await publish(made, "rejected", "mock-usd", "US")
            db = made.services.db
            await db.execute("UPDATE trades SET currency = 'KRW'")
            [row] = await db.fetch_all("SELECT * FROM trades")
            return dict(row)

    async def again() -> list[dict[str, Any]]:
        async with daemon(path, monkeypatch) as made:
            await publish(made, "failed", "mock-usd", "US")
            db = made.services.db
            found = await db.fetch_all("SELECT * FROM trades ORDER BY trade_id")
            return [dict(row) for row in found]

    with clock.use_clock(ManualClock(NOW)):
        before = asyncio.run(old())
        rows = asyncio.run(again())
    assert rows[0] == before
    assert [row["currency"] for row in rows] == ["KRW", "USD"]
    with patch(
        "ante.cli.main.authenticate_member",
        side_effect=lambda ctx: ctx.obj.update({"member": _MASTER}),
    ):
        result = CliRunner().invoke(
            cli,
            ["--config-dir", str(tmp_path), "--format", "json", "trade", "list"],
            catch_exceptions=False,
        )
    assert result.exit_code == 0, result.output
    listed = json.loads(result.stdout)["data"]["trades"]
    assert {t["trade_id"]: t["currency"] for t in listed} == {
        str(UUID(int=1)): "KRW",
        str(UUID(int=2)): "USD",
    }
    assert all(list(t)[-2:] == ["account_id", "currency"] for t in listed)
