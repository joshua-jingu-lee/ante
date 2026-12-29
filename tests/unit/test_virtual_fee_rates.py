"""가상 체결의 수수료는 그 계좌의 그 방향의 율로 셈한다 (#3918).

- 체결: 계좌 여섯, 방향 둘, 주문 유형 둘의 모든 조합.
- 예약: 같은 계좌로 만든 자금 관리의 예약과 체결의 지출이 같다.
- 셈할 수 없는 율: 체결하지 않고 실패로 끝내며 예약을 푼다.
- 일일 손실: 고치기 전의 산식과 견줘 답이 바뀐 칸을 센다.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.account.models import Account
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
)
from tests.unit._virtual_fee_rig import (
    QUOTE,
    RATED_TYPES,
    SYMBOL,
    Book,
    account,
    executor,
    order,
    rated_account,
    rejects_buy,
)

BUY, SELL = 0.00015, 0.00195
OLD_RATE = {"buy": 0.00015, "sell": 0.00015 + 0.0023}
"고치기 전의 실행기가 모든 계좌에 쓰던 상수."

ACCOUNTS: dict[str, tuple[Account, float, float]] = {
    **{name: (rated_account(name), BUY, SELL) for name in RATED_TYPES},
    "won": (account("won", "kis-domestic", "0.0004", "0.0031"), 0.0004, 0.0031),
    "zero": (account("zero", "kis-domestic", "0", "0"), 0.0, 0.0),
    "dollar": (
        account("dollar", "test", "0.0025", "0.0027", currency="USD"),
        0.0025,
        0.0027,
    ),
}
"이름마다의 계좌와 기대하는 매수와 매도의 율."


def rate(name: str, side: str) -> float:
    return ACCOUNTS[name][1 if side == "buy" else 2]


async def fees(*orders: tuple[Account, str, float, float | None]) -> list[float]:
    """승인된 주문들을 실행기 하나에 차례로 흘려 얻은 수수료."""
    bus = EventBus()
    filled: list[OrderFilledEvent] = []
    known = {acct.account_id: acct for acct, *_ in orders}
    executor(bus, *known.values())
    bus.subscribe(OrderFilledEvent, filled.append)  # type: ignore[arg-type]
    for acct, side, quantity, price in orders:
        await bus.publish(order(OrderApprovedEvent, acct, side, quantity, price))
    assert len(filled) == len(orders)
    return [event.commission for event in filled]


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    made = Database(str(tmp_path / "fee.db"))
    await made.connect()
    try:
        yield made
    finally:
        await made.close()


@pytest.mark.parametrize("name", ACCOUNTS)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("price", [None, 71_000.0], ids=["market", "limit"])
async def test_the_fee_is_the_amount_times_the_account_rate(
    name: str, side: str, price: float | None
) -> None:
    (fee,) = await fees((ACCOUNTS[name][0], side, 3.0, price))

    assert fee == (price or QUOTE) * 3.0 * rate(name, side)


@pytest.mark.parametrize("name", RATED_TYPES)
async def test_the_domestic_buy_is_the_same_and_the_sell_is_less(name: str) -> None:
    """국내의 율이면 매수는 전과 비트까지 같고, 매도는 체결 금액의 0.05%만큼 준다."""
    acct = ACCOUNTS[name][0]
    grid = [(q, p) for q in (1.0, 7.0, 130.0) for p in (995.0, 70_000.0, 412_500.0)]

    bought = await fees(*[(acct, "buy", q, p) for q, p in grid])
    sold = await fees(*[(acct, "sell", q, p) for q, p in grid])

    assert bought == [p * q * OLD_RATE["buy"] for q, p in grid]
    assert [p * q * OLD_RATE["sell"] - fee for (q, p), fee in zip(grid, sold)] == (
        pytest.approx([p * q * 0.0005 for q, p in grid])
    )


async def test_two_accounts_do_not_share_a_rate() -> None:
    """실행기 하나에 율이 다른 계좌의 주문을 번갈아 흘린다."""
    names = ["won", "test", "dollar", "won", "zero", "test"]
    turns = [(name, side) for name in names for side in ("buy", "sell")]

    got = await fees(*[(ACCOUNTS[name][0], side, 1.0, 1_000.0) for name, side in turns])

    assert got == [1_000.0 * rate(name, side) for name, side in turns]


@pytest.mark.parametrize("name", ACCOUNTS)
async def test_the_buy_costs_what_was_reserved(
    db: Database, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """가용이 예약액과 같으면 체결되고, 지출이 예약액이고, 남는 것이 없다."""
    need = 70_000.0 + 70_000.0 * rate(name, "buy")
    book = await Book(db, ACCOUNTS[name][0]).open(need)
    caplog.set_level(logging.WARNING, logger="ante.treasury.treasury")

    await book.send("buy", 1.0, 70_000.0)

    assert book.of(OrderRejectedEvent) + book.of(OrderFailedEvent) == []
    (approved,) = book.of(OrderApprovedEvent)
    assert approved.reserved_amount == need
    assert await book.commissions() == [70_000.0 * rate(name, "buy")]
    assert book.funds == {"available": 0, "reserved": 0, "spent": need, "returned": 0}
    assert [r for r in caplog.records if "shortfall" in r.getMessage()] == []


@pytest.mark.parametrize("name", ACCOUNTS)
async def test_the_amount_alone_is_enough_only_without_a_rate(
    db: Database, name: str
) -> None:
    book = await Book(db, ACCOUNTS[name][0]).open(70_000.0)

    await book.send("buy", 1.0, 70_000.0)

    reasons = [event.reason for event in book.of(OrderRejectedEvent)]
    if rate(name, "buy"):
        assert [reason.partition(":")[0] for reason in reasons] == [
            "insufficient_budget"
        ]
        assert book.of(OrderFilledEvent) == []
        assert book.funds["available"] == 70_000.0
    else:
        assert reasons == []
        assert len(book.of(OrderFilledEvent)) == 1
        assert book.funds["available"] == 0


async def test_the_rate_is_read_for_every_order(db: Database) -> None:
    """같은 봇의 뒤 주문은 그때 읽은 계좌의 율로 셈한다."""
    book = await Book(db, ACCOUNTS["test"][0]).open(1_000_000.0)

    await book.send("buy", 1.0, 70_000.0)
    book.store(replace(book.account, sell_commission_rate=Decimal("0.0031")))
    await book.send("sell", 1.0, 71_000.0)

    assert await book.commissions() == pytest.approx([10.5, 71_000.0 * 0.0031])


@pytest.mark.parametrize(("side", "slipped"), [("buy", 1.01), ("sell", 0.99)])
async def test_the_fee_is_of_the_slipped_price(side: str, slipped: float) -> None:
    bus = EventBus()
    filled: list[OrderFilledEvent] = []
    acct = ACCOUNTS["won"][0]
    executor(bus, acct, slippage_rate=0.01)
    bus.subscribe(OrderFilledEvent, filled.append)  # type: ignore[arg-type]

    await bus.publish(order(OrderApprovedEvent, acct, side, 3.0, None))

    (event,) = filled
    assert event.price == pytest.approx(QUOTE * slipped)
    assert event.commission == pytest.approx(event.price * 3.0 * rate("won", side))


UNUSABLE: dict[str, Any] = {
    "below-zero": Decimal("-0.001"),
    "one": 1,
    "infinite": Decimal("Infinity"),
    "minus-infinite": float("-inf"),
    "nan": Decimal("NaN"),
    "signaling-nan": Decimal("sNaN"),
    "too-big": 10**400,
    "none": None,
    "text": "0.0015",
    "bool": True,
}
FIELDS = ("buy_commission_rate", "sell_commission_rate")


@pytest.mark.parametrize("value", UNUSABLE.values(), ids=UNUSABLE)
@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("price", [None, 64_000.0], ids=["market", "limit"])
async def test_an_order_with_an_unusable_rate_fails_and_frees_its_money(
    db: Database,
    caplog: pytest.LogCaptureFixture,
    value: Any,
    field: str,
    side: str,
    price: float | None,
) -> None:
    """어느 방향의 율이 틀려도 체결 없이 실패 하나로 끝나고, 자금과 보유가 그대로다."""
    book = await Book(db, ACCOUNTS["kis-domestic"][0]).open(1_000_000.0)
    await book.send("buy", 10.0, 70_000.0)
    before, realized = book.funds, await book.realized()
    book.seen.clear()
    book.store(replace(book.account, **{field: value}))
    caplog.set_level(logging.WARNING, logger="ante.bot.providers.virtual")

    order_id = await book.send(side, 1.0, price)

    (failed,) = book.of(OrderFailedEvent)
    assert (failed.order_id, failed.error_message) == (
        order_id,
        "virtual_commission_rate_invalid",
    )
    assert book.of(OrderFilledEvent) == []
    trades = await db.fetch_all("SELECT status FROM trades ORDER BY rowid")
    assert [row["status"] for row in trades] == ["filled", "failed"]
    held = await book.positions.get_current(
        book.bot, SYMBOL, account_id=book.account.account_id
    )
    assert held["quantity"] == 10.0
    assert book.funds == pytest.approx(before)
    assert book.treasury.get_reservations(book.bot) == {}
    assert await book.realized() == realized
    (said,) = [r.getMessage() for r in caplog.records]
    assert book.account.account_id in said and repr(value) in said


async def test_an_account_without_the_rates_fails_the_order(db: Database) -> None:
    acct = ACCOUNTS["test"][0]
    book = await Book(db, acct).open(1_000_000.0)
    known = {k: v for k, v in vars(acct).items() if k not in FIELDS}
    book.store(SimpleNamespace(**known))

    await book.send("buy", 1.0, 70_000.0)

    (failed,) = book.of(OrderFailedEvent)
    assert failed.error_message == "virtual_commission_rate_invalid"
    assert book.funds["available"] == 1_000_000.0


@pytest.mark.parametrize("value", [0, 0.0, -0.0, Decimal("0"), 0.5, 0.999])
async def test_a_usable_rate_fills(value: Any) -> None:
    acct = replace(ACCOUNTS["test"][0], sell_commission_rate=value)

    assert await fees((acct, "sell", 1.0, 1_000.0)) == [1_000.0 * float(value)]


@pytest.mark.parametrize("name", RATED_TYPES)
async def test_a_round_trip_of_one_share(db: Database, name: str) -> None:
    """한 주를 70,000원에 사서 71,000원에 판 왕복의 원장과 자금과 성과."""
    book = await Book(db, ACCOUNTS[name][0]).open(1_000_000.0)

    await book.send("buy", 1.0, 70_000.0)
    await book.send("sell", 1.0, 71_000.0)

    assert await book.commissions() == pytest.approx([10.5, 138.45])
    assert book.funds["spent"] == pytest.approx(70_010.5)
    assert book.funds["returned"] == pytest.approx(70_861.55)
    assert await book.realized() == pytest.approx(861.55)
    metrics = await book.performance.calculate(
        account_id=book.account.account_id, bot_id=book.bot
    )
    assert metrics.total_commission == pytest.approx(148.95)
    assert metrics.net_pnl == pytest.approx(851.05)


LOT, COST = 10.0, 70_000.0
PRICES = [float(price) for price in range(64_900, 65_301)]
"10주를 70,000원에 샀을 때 손실이 전일 자산 1,000,000원의 5%가 되는 가격의 양옆."


@pytest.mark.parametrize("name", RATED_TYPES)
async def test_the_daily_loss_limit_moves_only_by_the_fee(name: str) -> None:
    """답이 바뀐 칸은 모두 「거부에서 통과」이고 비용의 차이 안이다."""
    sold = await fees(*[(ACCOUNTS[name][0], "sell", LOT, p) for p in PRICES])
    limit = 50_000.0
    flipped = []
    for price, fee in zip(PRICES, sold, strict=True):
        amount, gross = price * LOT, (price - COST) * LOT
        old, new = gross - amount * OLD_RATE["sell"], gross - fee
        if rejects_buy(old) != rejects_buy(new):
            assert (rejects_buy(old), rejects_buy(new)) == (True, False)
            assert 0 < -old - limit <= amount * 0.0005 + 1e-6
            flipped.append(price)

    assert flipped == [float(price) for price in range(65_127, 65_160)]


@pytest.mark.parametrize(
    ("price", "refused"),
    [(65_126.0, True), (65_127.0, False), (65_159.0, False)],
)
async def test_the_recorded_loss_gives_the_same_answer(
    db: Database, price: float, refused: bool
) -> None:
    book = await Book(db, ACCOUNTS["test"][0]).open(1_000_000.0)
    await book.send("buy", LOT, COST)
    await book.send("sell", LOT, price)

    realized = await book.realized()

    assert realized == pytest.approx((price - COST) * LOT - price * LOT * SELL)
    assert rejects_buy(realized) is refused
