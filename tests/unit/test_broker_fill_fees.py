"""증권사를 거친 체결은 계좌의 요율로 셈한 수수료를 적는다 (#3962).

고치기 전의 표는 ``fixtures/broker_fill_fees_before.json`` 이다(``_broker_fee_rig``).
요율이 0이면 모든 칸이 글자까지 그 표와 같고, 요율이 있으면 이름을 적은 칸만 다르다.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Callable
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.account.service import _RATES as RATE_FIELDS
from ante.account.service import _reject_invalid_rates
from ante.core import clock
from ante.core.amounts import slack
from ante.core.database import Database
from ante.core.fill_report import PriceBasis
from ante.eventbus.events import OrderFailedEvent, OrderFilledEvent
from ante.rule.base import RuleContext, RuleResult
from ante.rule.global_rules import DailyLossLimitRule, TotalExposureLimitRule
from ante.rule.strategy_rules import PositionSizeRule, UnrealizedLossLimitRule
from ante.trade.fill_applier import FillApplier
from tests.unit._broker_fee_rig import (
    BUY,
    CASH,
    FREE,
    FUNDS,
    KINDS,
    OWN,
    SELL,
    TABLE,
    Cell,
    Kind,
    Row,
    Shop,
    digests,
    ledger,
    table,
)
from tests.unit._exposure_rig import WHOLE, judge, opened, show, sync
from tests.unit._stop_limit_rig import ACCOUNT, signal
from tests.unit._virtual_fee_rig import Book, account

APPLIER = "ante.trade.fill_applier"
HOME = next(k for k in KINDS if k.name == "kis-domestic/live")
ABROAD = next(k for k in KINDS if k.name == "kis-overseas/virtual")
FAKE = next(k for k in KINDS if k.name == "mock/virtual")
BEFORE: dict[str, dict[str, str]] = json.loads(TABLE.read_text())


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    async with ledger(tmp_path / "ledger.db") as made:
        yield made


def errors(
    caplog: pytest.LogCaptureFixture, name: str = "ante"
) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.levelno >= logging.ERROR and record.name.startswith(name)
    ]


def close(value: float) -> Any:
    """제품의 허용 오차. 체결이 셋까지다."""
    return pytest.approx(value, rel=0, abs=3 * slack(value, CASH))


# ── V1. 요율이 0인 계좌 ──


async def test_an_account_without_rates_is_kept_to_the_letter(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """타입, 모드, 방향, 유형, 체결이 오는 꼴의 220칸. 오류 로그도 없다."""
    after = digests(await table(db, rated=False, wired=True))
    assert len(after) == 220
    assert after == BEFORE["요율 0"]
    assert errors(caplog) == []


# ── 요율이 있는 계좌: 고치기 전과 나란히 ──


def expected(cell: Cell, before: Row) -> Row:
    """고치기 전의 칸에서 바뀌는 자리만 손으로 바꾼 것. 나머지는 글자까지 같다."""
    row = deepcopy(before)
    sells = cell.side == SELL
    rate = Fraction(cell.kind.rates[sells])
    fees = []
    boxed = [json.loads(text) for text in row["발행 대기"]]
    for trade in row["거래"]:
        if trade["status"] == "filled":
            fee = Fraction(trade["quantity"]) * Fraction(trade["price"]) * rate
            fees.append(float(fee))
            trade["commission"] = close(float(fee))
    for shown in (row["이벤트"], boxed):
        for event, fee in zip(shown, fees, strict=True):
            event["commission"] = close(fee)
    row["발행 대기"] = boxed
    paid = sum(fees)
    (budget,), memory = row["예산"], row["메모리의 예산"]
    waiting = budget["reserved"] > 0
    for held in (budget, memory):
        changed = "returned" if sells else "spent"
        held[changed] = close(held[changed] + (-paid if sells else paid))
        source = "reserved" if waiting else "available"
        held[source] = close(held[source] - paid)
    for entry in row["예약"]:
        entry["remaining"] = close(entry["remaining"] - paid)
    if sells:
        for position in row["포지션"]:
            position["realized_pnl"] = close(position["realized_pnl"] - paid)
        sold = [line for line in row["이력"] if line["action"] == SELL]
        for line, fee in zip(sold, fees, strict=True):
            line["pnl"] = close(line["pnl"] - fee)
        row["당일 실현 손익"] = close(row["당일 실현 손익"] - paid)
    if cell.kind.mode is TradingMode.LIVE:
        row["미할당"] = close(row["미할당"] + paid)
    return row


async def test_only_the_named_values_change_with_rates(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """타입마다의 176칸에서 고치기 전과 다른 자리는 동작의 표의 행뿐이다."""
    before = await table(db, rated=True, wired=False)
    assert digests(before) == BEFORE["요율 있음"]
    after = await table(db, rated=True, wired=True)
    assert len(after) == 176
    wrong = []
    for cell in OWN:
        row = after[cell.name]
        assert row != before[cell.name]
        row["발행 대기"] = [json.loads(text) for text in row["발행 대기"]]
        if row != expected(cell, before[cell.name]):
            wrong.append(cell.name)
    assert wrong == []
    assert errors(caplog) == []


# ── V2. 세 자리의 값 ──

VALUES = [
    # 종류, 방향, 수량, 가격, 손으로 셈한 수수료
    (HOME, BUY, 1.0, 70_000.0, 10.5),
    (HOME, SELL, 1.0, 70_000.0, 136.5),
    (FAKE, BUY, 7.0, 1_234.0, 1.2957),
    (FAKE, SELL, 7.0, 1_234.0, 16.8441),
    (ABROAD, BUY, 10.0, 210.37, 5.25925),
    (ABROAD, SELL, 10.0, 210.37, 5.302586220),
    (ABROAD, BUY, 10.0, 0.4321, 0.0108025),
    (ABROAD, SELL, 1.0, 0.0001, 0.00000025206),
]
"마지막 칸은 센트보다 작다. 자르지 않는다."


@pytest.mark.parametrize("boxed", [True, False], ids=["발행 대기", "바로 발행"])
@pytest.mark.parametrize(("kind", "side", "quantity", "price", "fee"), VALUES)
async def test_the_row_the_event_and_the_settlement_carry_one_fee(
    db: Database,
    kind: Kind,
    side: str,
    quantity: float,
    price: float,
    fee: float,
    boxed: bool,
) -> None:
    shop = await Shop(db, kind, "one-fee", kind.rates, boxed=boxed).open()
    await shop.place(side, quantity=quantity, price=price)
    await shop.fill(quantity, price)

    (trade,), (event,) = await shop.trades(), shop.events
    assert trade["commission"] == pytest.approx(fee, rel=1e-12)
    assert event.commission == trade["commission"]
    funds, amount = shop.five(), quantity * price
    if side == BUY:
        assert funds["spent"] == pytest.approx(amount + fee, rel=1e-12)
        assert (funds["reserved"], funds["returned"]) == (0.0, 0.0)
        assert funds["available"] == close(FUNDS - amount - fee)
    else:
        assert funds["returned"] == pytest.approx(amount - fee, rel=1e-12)
        assert funds["available"] == close(FUNDS + amount - fee)
        assert await shop.realized() == pytest.approx(-fee, rel=1e-9)


async def test_a_split_order_multiplies_each_booked_amount(db: Database) -> None:
    """단가가 다른 둘: 3주는 1,000원, 2주는 900원이다. 요율은 매수의 것이다."""
    shop = await Shop(db, HOME, "split", HOME.rates).open()
    await shop.place(BUY, quantity=5.0, price=1_000.0)
    await shop.fill(3.0, 1_000.0)
    await shop.fill(5.0, 960.0)

    fees = await shop.commissions()
    assert fees == pytest.approx([0.45, 0.27], rel=1e-12)
    assert [event.commission for event in shop.events] == fees
    assert sum(fees) == pytest.approx(5 * 960 * 0.00015, rel=1e-12)


async def test_a_virtual_fill_of_the_same_amount_costs_the_same(db: Database) -> None:
    """가상의 체결과 증권사를 거친 체결의 수수료가 글자까지 같다."""
    acct = account("virtual-same", "kis-domestic", *HOME.rates)
    book = await Book(db, acct).open(1_000_000.0)
    await book.send(BUY, 3.0, 69_990.0)
    await book.send(SELL, 3.0, 69_990.0)
    made = []
    for side in (BUY, SELL):
        shop = await Shop(db, HOME, f"live-{side}", HOME.rates).open()
        await shop.place(side, quantity=3.0, price=69_990.0)
        await shop.fill(3.0, 69_990.0)
        made += await shop.commissions()
    virtual = [event.commission for event in book.of(OrderFilledEvent)]
    assert made == virtual
    assert 0.0 not in made


async def test_two_accounts_of_one_applier_pay_their_own_rates(db: Database) -> None:
    """제품의 반영은 모든 계좌가 함께 쓰는 하나다."""
    rates = {"first": ("0.001", "0.002"), "second": ("0.003", "0.004")}
    shops = [await Shop(db, HOME, name, given).open() for name, given in rates.items()]
    for shop in shops:
        await shop.place(BUY, quantity=1.0, price=1_000.0)
    first, second = shops
    await second.boot()
    first.applier = second.applier
    for shop in (second, first):
        await shop.fill(1.0, 1_000.0)
    assert await first.commissions() == pytest.approx([1.0], rel=1e-12)
    assert await second.commissions() == pytest.approx([3.0], rel=1e-12)


@pytest.mark.parametrize("rebooted", [False, True])
@pytest.mark.parametrize("side", [BUY, SELL])
async def test_a_suspended_account_pays_its_rate_in_silence(
    db: Database, side: str, rebooted: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """정지는 요율을 바꾸지 않는다. 정지한 뒤에 온 체결도 그 계좌의 요율이다."""
    shop = await Shop(db, HOME, "halted", HOME.rates).open()
    await shop.place(side)
    await shop.accounts.suspend(shop.account_id, "test", "test")
    if rebooted:
        await shop.boot()
    assert shop.accounts.get_sync(shop.account_id).status == "suspended"
    caplog.clear()
    await shop.fill(10.0, 70_000.0)
    due = 700_000.0 * float(HOME.rates[side == SELL])
    assert await shop.commissions() == pytest.approx([due], rel=1e-12)
    assert [r for r in caplog.records if r.name == APPLIER and r.levelno > 20] == []


async def test_a_symbol_without_tax_costs_the_same(db: Database) -> None:
    """한계: 요율은 종목을 가리지 않는다."""
    shop = await Shop(db, HOME, "symbols", HOME.rates).open()
    for tag, symbol in (("a", "005930"), ("b", "069500")):
        await shop.positions.force_update(
            shop.bot, symbol, 2.0, 100.0, account_id=shop.account_id
        )
        await shop.place(SELL, quantity=2.0, price=100.0, tag=tag, symbol=symbol)
        await shop.fill(2.0, 100.0)
    assert await shop.commissions() == pytest.approx([0.39, 0.39], rel=1e-12)


async def test_the_performance_counts_both_fees_once(db: Database) -> None:
    """1주를 70,000원에 사 71,000원에 판다. 손익에는 매도의 수수료만 빠진다."""
    shop = await Shop(db, HOME, "round", HOME.rates).open()
    await shop.place(BUY, quantity=1.0, price=70_000.0, tag="in")
    await shop.fill(1.0, 70_000.0)
    await shop.place(SELL, quantity=1.0, price=71_000.0, tag="out")
    await shop.fill(1.0, 71_000.0)

    seen = await shop.performance.calculate(shop.account_id)
    assert await shop.realized() == close(1_000 - 138.45)
    assert seen.total_pnl == close(1_000 - 138.45)
    assert seen.total_commission == close(10.5 + 138.45)
    assert seen.net_pnl == close(1_000 - 10.5 - 138.45)
    assert shop.five()["available"] == close(FUNDS + 1_000 - 10.5 - 138.45)


async def test_a_reconciled_row_has_no_fee(db: Database) -> None:
    shop = await Shop(db, HOME, "adjusted", HOME.rates).open()
    await shop.recorder.save_adjustment(
        bot_id=shop.bot,
        symbol=shop.symbol,
        old_quantity=0.0,
        new_quantity=3.0,
        reason="test",
        account_id=shop.account_id,
    )
    assert await shop.commissions() == [0.0]


# ── V3. 예약과 한 번만 ──


@pytest.mark.parametrize("kind", [HOME, ABROAD, FAKE], ids=lambda k: k.name)
@pytest.mark.parametrize("pieces", [1, 2, 3, 10])
async def test_a_limit_buy_filled_whole_leaves_no_reservation(
    db: Database, kind: Kind, pieces: int, caplog: pytest.LogCaptureFixture
) -> None:
    """주문가에 전량 체결되면 남는 예약도 모자라는 예약도 없다."""
    shop = await Shop(db, kind, "whole", kind.rates).open()
    await shop.place(BUY)
    for at in range(1, pieces + 1):
        await shop.fill(10.0 * at / pieces, kind.price)

    funds = shop.five()
    assert len(await shop.trades()) == pieces
    assert funds["reserved"] == 0.0
    assert shop.treasury.get_reservations(shop.bot) == {}
    cost = 10 * kind.price * (1 + float(kind.rates[0]))
    assert funds["available"] == close(FUNDS - cost)
    assert "reserve_shortfall" not in caplog.text


async def test_a_cheaper_fill_gives_back_the_difference_and_its_fee(
    db: Database,
) -> None:
    shop = await Shop(db, HOME, "cheap", HOME.rates).open()
    await shop.place(BUY, quantity=10.0, price=70_000.0)
    reserved = shop.five()["reserved"]
    await shop.fill(10.0, 69_000.0)
    freed = shop.five()["available"] - (FUNDS - reserved)
    assert reserved == close(700_105.0)
    assert freed == close(10_001.5)


async def _reopened(shop: Shop) -> None:
    """요율의 배선이 없던 서버를 있는 서버로 올린다."""
    shop.wired = True
    await shop.boot()


async def test_a_buy_open_at_the_upgrade_still_fits_its_reservation(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """올리기 앞의 체결은 0이고 뒤의 체결은 적힌다. 예약의 끝은 정확히 0이다."""
    shop = await Shop(db, HOME, "upgrade", HOME.rates, wired=False).open()
    await shop.place(BUY)
    await shop.fill(3.0, 70_000.0)
    await _reopened(shop)
    await shop.fill(10.0, 70_000.0)

    assert await shop.commissions() == pytest.approx([0.0, 73.5], rel=1e-12)
    funds = shop.five()
    assert (funds["reserved"], funds["spent"]) == (0.0, close(700_073.5))
    assert funds["available"] == close(FUNDS - 700_073.5)
    assert "reserve_shortfall" not in caplog.text


@pytest.mark.parametrize("side", [BUY, SELL])
async def test_an_old_waiting_fill_keeps_its_zero(db: Database, side: str) -> None:
    """올릴 때 발행을 기다리던 체결은 행도 이벤트도 수수료가 0이다."""
    shop = await Shop(db, HOME, "waiting", HOME.rates, wired=False).open()
    await shop.place(side)
    await shop.fill(10.0, 70_000.0, published=False)
    assert "commission" not in (await shop.payloads())[0]
    await _reopened(shop)
    await shop.publish()

    assert [event.commission for event in shop.events] == [0.0]
    assert await shop.commissions() == [0.0]
    moved = 700_000.0 if side == SELL else -700_000.0
    assert shop.five()["available"] == close(FUNDS + moved)


async def test_the_day_of_the_upgrade_never_loses_less_than_without_fees(
    db: Database,
) -> None:
    """판 셋의 앞의 ``n`` 이 올리기 전이다. 모두 0으로 적은 날의 손실보다 작지 않다."""
    losses = []
    for before in range(4):
        shop = await Shop(
            db, HOME, f"day-{before}", HOME.rates, wired=before == 0
        ).open()
        await shop.positions.force_update(
            shop.bot, shop.symbol, 3.0, 70_000.0, account_id=shop.account_id
        )
        for at in range(3):
            if at == before and not shop.wired:
                await _reopened(shop)
            await shop.place(SELL, quantity=1.0, price=69_000.0, tag=f"{at}")
            await shop.fill(1.0, 69_000.0)
        losses.append(-await shop.realized())
    fee = 69_000 * 0.00195
    assert losses == [close(3_000 + fee * n) for n in (3, 2, 1, 0)]
    assert min(losses) == losses[3] == 3_000.0


# ── V4. 돈의 보존 ──

type Cost = Callable[[float, float], float]
COSTS: dict[str, tuple[tuple[str, str], Cost]] = {
    "추정과 같다": (HOME.rates, lambda amount, rate: amount * rate),
    "추정보다 크다": (HOME.rates, lambda amount, rate: amount * rate * 1.5),
    "추정보다 작다": (HOME.rates, lambda amount, rate: amount * rate * 0.4),
    "최소 금액이 붙는다": (HOME.rates, lambda amount, rate: max(500.0, amount * rate)),
    "요율이 0이다": (FREE, lambda amount, rate: amount * 0.001),
}
TRADES = [
    # 방향, 수량, 주문가, 체결가
    (BUY, 3.0, 70_000.0, 69_900.0),
    (BUY, 2.0, 69_000.0, 69_000.0),
    (SELL, 4.0, 70_500.0, 70_600.0),
    (SELL, 1.0, 68_000.0, 68_000.0),
]


@pytest.mark.parametrize("name", COSTS)
async def test_the_gap_in_the_unallocated_is_the_gap_in_the_fees(
    db: Database, name: str
) -> None:
    """봇의 몫과 미할당의 합은 증권사의 현금이고, 미할당은 수수료의 차이만큼 는다."""
    rates, cost = COSTS[name]
    shop = await Shop(db, HOME, "bank", rates).open()
    await shop.sync()
    start, booked, actual = shop.treasury.unallocated, 0.0, 0.0
    for at, (side, quantity, limit, price) in enumerate(TRADES):
        await shop.place(side, quantity=quantity, price=limit, tag=f"{at}")
        await shop.fill(quantity, price)
        amount = quantity * price
        paid = cost(amount, float(rates[side == SELL]))
        shop.bank.cash += Fraction(amount if side == SELL else -amount) - Fraction(paid)
        actual += paid
        booked += (await shop.commissions())[-1]
        await shop.sync()
        funds = shop.five()
        held = funds["available"] + funds["reserved"]
        assert held + shop.treasury.unallocated == close(float(shop.bank.cash))
        assert shop.treasury.unallocated - start == close(booked - actual)
    assert (booked == 0.0) is (rates == FREE)
    more_left = {"추정과 같다": 0, "추정보다 작다": -1}.get(name, 1)
    gap = actual - booked
    assert (gap > 1e-6) - (gap < -1e-6) == more_left


@pytest.mark.parametrize("side", [BUY, SELL])
async def test_the_fee_follows_the_booked_amount(db: Database, side: str) -> None:
    """체결가를 몰라 주문가로 적힌 체결. 수수료의 차이는 금액의 차이의 율배다."""
    limit, true = (70_000.0, 69_000.0) if side == BUY else (69_000.0, 70_000.0)
    shop = await Shop(db, HOME, "booked", HOME.rates).open()
    await shop.sync()
    start = shop.treasury.unallocated
    await shop.place(side, quantity=1.0, price=limit)
    await shop.fill(1.0, limit, basis=PriceBasis.ORDERED)
    rate = float(HOME.rates[side == SELL])
    (fee,) = await shop.commissions()
    assert fee - true * rate == close((limit - true) * rate)
    sign = -1 if side == BUY else 1
    shop.bank.cash += Fraction(sign * true - true * rate)
    await shop.sync()
    missed = sign * (true - limit) + (fee - true * rate)
    assert shop.treasury.unallocated - start == close(missed)


# ── V5. 쓸 수 없는 요율 ──


def _raising(_: str) -> None:
    raise RuntimeError("가짜")


async def _bad(shop: Shop, how: str) -> None:
    """그 계좌의 요율을 쓸 수 없게 한다."""
    rows = {
        "매수가 음수": (-0.1, 0.00195),
        "매도가 음수": (0.00015, -0.1),
        "매수가 무한대": (float("inf"), 0.00195),
        "매도가 무한대": (0.00015, float("inf")),
        "둘 다 음수": (-0.1, -0.1),
    }
    if how in rows:
        await shop.store_rates(*rows[how])
    elif how == "읽다 난 예외":
        shop.applier._fees = _raising
    elif how == "모르는 계좌":
        shop.accounts._accounts.clear()
        shop.accounts._places.clear()
    else:
        assert how == "삭제된 계좌"
        await shop.accounts.delete(shop.account_id, "test")


BAD = (
    "매수가 음수",
    "매도가 음수",
    "매수가 무한대",
    "매도가 무한대",
    "둘 다 음수",
    "읽다 난 예외",
    "모르는 계좌",
)


@pytest.mark.parametrize("side", [BUY, SELL])
@pytest.mark.parametrize("how", BAD)
async def test_an_unusable_rate_books_zero_and_says_so_once_a_fill(
    db: Database, how: str, side: str, caplog: pytest.LogCaptureFixture
) -> None:
    """체결은 반영되고 수수료는 0이다. 로그는 새 체결마다 한 번이다."""
    shop = await Shop(db, HOME, "bad", HOME.rates).open()
    await shop.place(side)
    await _bad(shop, how)
    caplog.clear()
    for total, told in ((3.0, 1), (10.0, 2)):
        for _ in range(10):
            await shop.fill(total, 70_000.0)
        assert len(errors(caplog, APPLIER)) == told

    assert await shop.commissions() == [0.0, 0.0]
    assert [event.commission for event in shop.events] == [0.0, 0.0]
    assert all("commission" not in text for text in await shop.payloads())
    held = await shop.positions.get_current(
        shop.bot, shop.symbol, account_id=shop.account_id
    )
    assert held["quantity"] == (10.0 if side == BUY else 0.0)
    record = errors(caplog, APPLIER)[0]
    assert (record.exc_info is not None) is (how in ("읽다 난 예외", "모르는 계좌"))
    command = "`ante account set-commission bad --buy-rate <비율> --sell-rate <비율>`"
    assert command in record.getMessage()


STORED: dict[str, Any] = {
    "0": Decimal("0"),
    "정상": Decimal("0.00195"),
    "1의 바로 아래": 0.999999,
    "음수": Decimal("-0.1"),
    "1": Decimal("1"),
    "1 이상": 1.5,
    "아주 큰 값": 1e300,
    "넘치는 값": 1e308,
    "NaN": Decimal("NaN"),
    "무한대": Decimal("Infinity"),
    "글": "0.00195",
    "NULL": None,
}
"읽힌 계좌의 한 율. 다른 방향의 율은 정상이다."


def _storable(value: Any) -> bool:
    """저장의 검사가 그 값을 받는가."""
    try:
        _reject_invalid_rates({"sell_commission_rate": value})
    except ValueError:
        return False
    return True


async def _settled(shop: Shop) -> tuple[float, float]:
    """동기화한 뒤의 미할당과 그날의 행의 총 자산."""
    await shop.sync()
    today = clock.now(shop.zone).date().isoformat()
    await shop.treasury.save_daily_snapshot(today)
    row = await shop.treasury.get_daily_snapshot(today)
    assert row is not None
    return shop.treasury.unallocated, row["total_asset"]


async def test_the_fill_accepts_the_rates_the_store_accepts(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """율의 꼴 열둘, 율의 방향, 체결의 방향, 실전과 가상의 96칸.

    받지 않는 율이면 실전은 0으로 적고 오류를 남기며, 미할당과 총 자산이 율이 0인 계좌와
    같다. 가상은 주문의 실패로 끝난다.
    """
    zero = {}
    for side in (BUY, SELL):
        shop = await Shop(db, HOME, f"zero-{side}", FREE).open()
        await shop.place(side)
        await shop.fill(10.0, 70_000.0)
        zero[side] = await _settled(shop)
    accepted = {name for name, value in STORED.items() if _storable(value)}
    assert accepted == {"0", "정상", "1의 바로 아래"}
    wrong = []
    cells = product(STORED.items(), RATE_FIELDS, (BUY, SELL))
    for at, ((name, value), field, side) in enumerate(cells):
        shop = await Shop(db, HOME, f"live-{at}", HOME.rates).open()
        await shop.place(side)
        setattr(shop.accounts.get_sync(shop.account_id), field, value)
        caplog.clear()
        await shop.fill(10.0, 70_000.0)
        told = len(errors(caplog, APPLIER))
        [fee] = await shop.commissions()
        used = value if field == RATE_FIELDS[side == SELL] else HOME.rates[side == SELL]
        good = _storable(value)
        due = 700_000.0 * float(used) if good else 0.0
        if fee != pytest.approx(due) or told != (not good):
            wrong.append(("실전", name, field, side, fee, told))
        if not good and await _settled(shop) != zero[side]:
            wrong.append(("분모", name, field, side))

        acct = account(f"virtual-{at}", "kis-domestic", *HOME.rates)
        book = await Book(db, acct).open(1_000_000.0)
        await book.send(BUY, 2.0, 1_000.0)
        book.seen.clear()
        book.store(replace(acct, **{field: value}))
        await book.send(side, 1.0, 1_000.0)
        ends = len(book.of(OrderFilledEvent)), len(book.of(OrderFailedEvent))
        if ends != ((1, 0) if good else (0, 1)):
            wrong.append(("가상", name, field, side))
    assert wrong == []


@pytest.mark.parametrize("side", [BUY, SELL])
@pytest.mark.parametrize("rebooted", [False, True])
async def test_a_deleted_account_books_zero_with_a_warning_once_a_fill(
    db: Database, side: str, rebooted: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """지운 뒤에 남은 주문의 체결. 고칠 요율이 없어 오류도 명령도 말하지 않는다."""
    shop = await Shop(db, HOME, "gone", HOME.rates).open()
    await shop.place(side)
    if rebooted:
        await shop.accounts.delete(shop.account_id, "test")
        await shop.boot()
    else:
        await _bad(shop, "삭제된 계좌")
    caplog.clear()
    for total, told in ((3.0, 1), (10.0, 2)):
        for _ in range(10):
            await shop.fill(total, 70_000.0)
        said = [
            r for r in caplog.records if r.name == APPLIER and "0으로" in r.getMessage()
        ]
        assert [r.levelname for r in said] == ["WARNING"] * told
        assert all(shop.order in r.getMessage() for r in said)
    assert "set-commission" not in caplog.text
    assert errors(caplog) == []
    assert await shop.commissions() == [0.0, 0.0]
    assert [event.commission for event in shop.events] == [0.0, 0.0]


async def test_a_fill_that_is_rolled_back_says_nothing(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    shop = await Shop(db, HOME, "undone", HOME.rates).open()
    await shop.place(BUY)
    await _bad(shop, "매수가 음수")
    caplog.clear()
    assert shop.outbox is not None
    enqueue, shop.outbox.enqueue = shop.outbox.enqueue, _refuse  # type: ignore[method-assign]
    with pytest.raises(OSError, match="가짜"):
        await shop.fill(10.0, 70_000.0)
    assert (await shop.trades(), errors(caplog)) == ([], [])
    shop.outbox.enqueue = enqueue  # type: ignore[method-assign]
    await shop.fill(10.0, 70_000.0)
    assert (await shop.commissions(), len(errors(caplog))) == ([0.0], 1)


async def _refuse(**_: Any) -> None:
    raise OSError("가짜")


async def test_a_stored_rate_of_one_or_more_is_unusable(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """저장의 검사가 없던 행이나 손으로 고친 행. 저장의 검사와 같은 범위다."""
    shop = await Shop(db, HOME, "over", HOME.rates).open()
    await shop.store_rates(0.00015, 1.5)
    await shop.place(SELL, quantity=1.0, price=100.0)
    await shop.fill(1.0, 100.0)
    assert await shop.commissions() == [0.0]
    assert shop.five()["returned"] == 100.0
    assert len(errors(caplog, APPLIER)) == 1


async def test_the_command_brings_the_fees_back(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """명령이 부르는 ``update`` 로 두 율을 함께 고치고 띄우면 다음 체결부터 적힌다."""
    shop = await Shop(db, HOME, "fixed", HOME.rates).open()
    await shop.place(BUY)
    await _bad(shop, "둘 다 음수")
    await shop.fill(3.0, 70_000.0)
    await shop.accounts.update(
        shop.account_id, buy_commission_rate=0.00015, sell_commission_rate=0.00195
    )
    await shop.boot()
    caplog.clear()
    await shop.fill(10.0, 70_000.0)
    assert await shop.commissions() == pytest.approx([0.0, 73.5], rel=1e-12)
    assert errors(caplog) == []


async def test_a_failed_virtual_order_is_still_the_end_of_an_unusable_rate(
    db: Database,
) -> None:
    """가상의 주문은 같은 요율에서 체결되지 않는다."""
    acct = account("virtual-bad", "kis-domestic", *HOME.rates)
    book = await Book(db, acct).open(1_000_000.0)
    book.store(account("virtual-bad", "kis-domestic", "-0.1", "0.00195"))
    await book.send(BUY, 1.0, 70_000.0)
    assert book.of(OrderFilledEvent) == []
    assert len(book.of(OrderFailedEvent)) == 1


async def test_an_applier_without_fees_books_zero_in_silence(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """배선하지 않은 반영은 고치기 전과 같다. 제품은 언제나 배선한다."""
    shop = await Shop(db, HOME, "bare", HOME.rates, wired=False).open()
    assert isinstance(shop.applier, FillApplier) and shop.applier._fees is None
    await shop.place(BUY)
    await shop.fill(10.0, 70_000.0)
    assert (await shop.commissions(), errors(caplog)) == ([0.0], [])


# ── V6. 손실 통제 ──

DAY = 24 * 60 * 60.0
PAST: dict[str, tuple[tuple[str, float, float], ...]] = {
    "거래 없음": (),
    "샀다": ((BUY, 5.0, 70_000.0),),
    "사고팔았다": ((BUY, 5.0, 70_000.0), (SELL, 5.0, 70_100.0)),
    "여러 번": ((BUY, 9.0, 70_000.0), (SELL, 9.0, 69_900.0)) * 3,
}
"앞의 날의 체결: 방향, 수량, 가격."
KEPT, LEFT, LEFT_UNSYNCED, NO_ROW = "남음", "지우고 동기화", "지움", "행이 없음"
LEFT_LATER, LEFT_HELD = "행을 적은 뒤에 지움", "보류된 매수가 있는 채 지움"
ENDINGS = (KEPT, LEFT, LEFT_UNSYNCED, NO_ROW, LEFT_LATER, LEFT_HELD)
"앞의 날에 거래한 봇과 그날의 행."
TODAY = {"이익": 71_000.0, "손실": 69_000.0, "큰 손실": 1_000.0}
"평단이 70,000원인 보유 둘을 파는 가격."
STEPS = (-1e-3, -1e-5, -1e-9, 0.0, 1e-9, 1e-5, 1e-3)
"고치기 전의 비율에서 잰 한도의 거리."


async def _trade(shop: Shop, side: str, quantity: float, price: float) -> None:
    """체결 하나를 증권사의 현금과 봇에 함께 반영한다. 실제 비용은 추정과 같다."""
    number = len(await shop.trades())
    await shop.place(side, quantity=quantity, price=price, tag=f"{number}")
    await shop.fill(quantity, price)
    amount = Fraction(quantity) * Fraction(price)
    rate = Fraction(HOME.rates[side == SELL])
    shop.bank.cash += (-amount if side == BUY else amount) - amount * rate


async def _loss_inputs(
    db: Database, name: str, wired: bool, past: str, ending: str, price: float
) -> tuple[float, float, float]:
    """다음 날의 (분자, 분모, 행의 앞의 마지막 동기화 때 있던 봇의 수수료의 누적)."""
    clock.current_clock().advance(DAY)  # type: ignore[attr-defined]
    shop = await Shop(db, HOME, name, HOME.rates, wired=wired).open()
    await shop.sync()
    for trade in PAST[past]:
        await _trade(shop, *trade)
    if ending == LEFT_HELD:
        await shop.place(BUY, tag="held")
        await shop.fill(4.0, 70_000.0)
        shop.bank.cash -= 280_000 * (1 + Fraction(HOME.rates[0]))
        await shop.sync()
        await shop.hold()
    if ending in (LEFT, LEFT_UNSYNCED, LEFT_HELD):
        await shop.treasury.release_budget(shop.bot)
    if ending not in (LEFT_UNSYNCED, LEFT_HELD):
        await shop.sync()
    if ending != NO_ROW:
        today = clock.now(shop.zone).date().isoformat()
        await shop.treasury.save_daily_snapshot(today)
    booked = (
        sum(await shop.commissions()) if ending not in (LEFT, LEFT_UNSYNCED) else 0.0
    )

    clock.current_clock().advance(DAY)  # type: ignore[attr-defined]
    await shop.positions.force_update(
        shop.bot, shop.symbol, 2.0, 70_000.0, account_id=shop.account_id
    )
    await _trade(shop, SELL, 1.0, price)
    if not shop.wired and name.startswith("up"):
        await _reopened(shop)
    await _trade(shop, SELL, 1.0, price)
    today = clock.now(shop.zone).date().isoformat()
    if ending == LEFT_LATER:
        await shop.treasury.release_budget(shop.bot)
        await shop.sync()
    row = await shop.treasury.get_prev_day_snapshot(today)
    return await shop.realized(), row["total_asset"] if row else 0.0, booked


def _past_fees(past: str) -> float:
    return sum(q * p * float(HOME.rates[side == SELL]) for side, q, p in PAST[past])


def _refuses(numerator: float, denominator: float, limit: float) -> bool:
    context = RuleContext(
        account_id="loss",
        side=BUY,
        quantity=1.0,
        daily_pnl=numerator,
        prev_day_total_asset=denominator,
    )
    rule = DailyLossLimitRule("loss", {"max_daily_loss_percent": limit})
    return rule.evaluate(context).result is RuleResult.REJECT


async def test_the_daily_loss_only_opens_by_the_fees_in_the_asset(
    db: Database,
) -> None:
    """앞의 날의 체결, 봇과 행의 끝, 오늘의 가격의 72칸을 한도 일곱으로 견준다."""
    turned: dict[str, set[tuple[str, str]]] = {"통과로": set(), "거부로": set()}
    for at, (past, ending, today) in enumerate(product(PAST, ENDINGS, TODAY)):
        given = (past, ending, TODAY[today])
        old = await _loss_inputs(db, f"off{at}", False, *given)
        new = await _loss_inputs(db, f"on{at}", True, *given)
        mixed = await _loss_inputs(db, f"up{at}", False, *given)
        cell, sold = (past, ending, today), TODAY[today] * 0.00195
        width = 3 * slack(CASH)
        assert new[0] == close(old[0] - 2 * sold), cell
        assert mixed[0] == close(old[0] - sold), cell
        # 동기화하기 전에 지운 봇의 수수료만큼은 분모가 작다(더 막는 쪽)
        low = 0.0 if ending != LEFT_UNSYNCED else _past_fees(past)
        assert -low - width <= new[1] - old[1] <= new[2] + width, cell
        if ending == LEFT_LATER:
            # 지운 봇의 수수료도 그 행이 쓰이는 동안 분모에 든다
            assert new[1] - old[1] == close(new[2]), cell
        if ending == LEFT_HELD:
            # 남은 봇은 없지만 다음 동기화까지는 보류된 매수의 수수료만큼 크다
            assert new[1] - old[1] == close(42.0), cell
        assert mixed[1] == old[1], cell
        assert (ending == NO_ROW) is (old[1] == 0.0) is (new[1] == 0.0), cell
        if ending == NO_ROW:
            assert not _refuses(new[0], new[1], 0.0), cell
            continue
        ratio = max(-old[0], 0.0) / old[1]
        for limit in (ratio * (1 + step) for step in STEPS):
            was, now = _refuses(*old[:2], limit), _refuses(*new[:2], limit)
            assert _refuses(*mixed[:2], limit) or not was, cell
            # 까닭은 분모 하나다: 고치기 전의 분모로는 거부가 통과로 바뀌지 않는다
            assert _refuses(new[0], old[1], limit) or not was, cell
            if was != now:
                turned["통과로" if was else "거부로"].add((ending, today))
    assert turned["거부로"] == {
        (ending, today)
        for ending in ENDINGS
        if ending != NO_ROW
        for today in ("손실", "큰 손실")
    }
    # 앞의 날의 수수료가 분모를 키운 몫이 오늘의 수수료가 손실을 키운 몫보다 큰 날
    assert turned["통과로"] == {(KEPT, "큰 손실"), (LEFT_LATER, "큰 손실")}


async def test_the_asset_grows_by_the_fees_day_after_day(db: Database) -> None:
    """같은 왕복을 나흘 되풀이한다. 분모의 차이는 날마다 그날의 수수료만큼 는다."""
    grown = {}
    for wired in (False, True):
        shop = await Shop(db, HOME, f"days-{wired}", HOME.rates, wired=wired).open()
        await shop.sync()
        grown[wired] = []
        for _ in range(4):
            clock.current_clock().advance(DAY)  # type: ignore[attr-defined]
            for trade in PAST["사고팔았다"]:
                await _trade(shop, *trade)
            grown[wired].append((await _settled(shop))[1])
    gaps = [new - old for old, new in zip(*grown.values(), strict=True)]
    daily = _past_fees("사고팔았다")
    assert gaps == [close(daily * day) for day in (1, 2, 3, 4)]


LIMITS: dict[str, Callable[[float], Any]] = {
    "포지션 크기": lambda v: PositionSizeRule("size", {"max_position_percent": v}),
    "총 노출": lambda v: TotalExposureLimitRule("total", {"max_exposure_percent": v}),
    "미실현 손실": lambda v: UnrealizedLossLimitRule(
        "open", {"max_unrealized_loss_percent": v}
    ),
}
GRID = {
    "포지션 크기": (0.0, 0.0109, 0.010999, 0.011, 0.0111, 1.0),
    "총 노출": (0.0, 1.04e-3, 1.0499e-3, 1.05e-3, 1.06e-3, 1.0),
    "미실현 손실": (0.0, 4.7e-4, 4.769e-4, 4.770e-4, 4.8e-4, 1.0),
}
"한도의 비율. 가운데가 그 계좌의 값의 바로 양옆이다."


async def test_the_other_limits_judge_the_same(tmp_path: Path) -> None:
    """같은 체결을 태운 두 계좌에서 판정과 사유가 글자까지 같다."""
    seen = {}
    for fees in (False, True):
        async with opened(tmp_path / f"{fees}.db", fees=fees) as desk:
            await desk.give(signal("limit", quantity=3.0))
            desk.exchange.fill(3.0, 990.0)
            await desk.poll()
            await desk.give(signal("limit", side=SELL, quantity=3.0))
            desk.exchange.fill(3.0, 1_000.0)
            await desk.poll()
            await show(desk, 0, 950.0, 10.0, 10_000_000.0)
            await sync(desk, WHOLE)
            booked = [t.commission for t in await desk.trades.get_trades(ACCOUNT)]
            assert any(booked) is fees
            engine: Any = desk.engine
            verdicts = {}
            for name, limit in ((n, v) for n in LIMITS for v in GRID[n]):
                engine.clear_rules()
                rule = LIMITS[name](limit)
                if name == "총 노출":
                    engine.add_account_rule(rule)
                else:
                    engine.add_strategy_rule("s1", rule)
                verdicts[name, limit] = await judge(desk)
            seen[fees] = verdicts
    assert seen[True] == seen[False]
    for name in LIMITS:
        passed = [seen[True][name, limit].passed for limit in GRID[name]]
        assert passed == [False] * 3 + [True] * 3, name
