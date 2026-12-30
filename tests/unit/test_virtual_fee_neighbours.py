"""가상 체결의 요율을 바꿔도 그대로여야 하는 것 (#3918).

실전 모드의 예약, 국내 가상 계좌의 매수, 백테스트의 비용. 숫자는 바꾸기 전의 코드에서
잰 값이다. 실전 모드의 정산과 기록과 일일 손실에는 계좌의 요율의 수수료가 든다(#3962).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from ante.account.models import Account, TradingMode
from ante.backtest.data_provider import BacktestDataProvider
from ante.backtest.executor import BacktestExecutor
from ante.core.database import Database
from ante.data.store import ParquetStore
from ante.eventbus import EventBus
from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
)
from tests.unit._virtual_fee_rig import (
    Book,
    account,
    executor,
    order,
    rated_account,
    rejects_buy,
)
from tests.unit.test_backtest import BuySellStrategy, _make_ohlcv_df

LIVE = {
    name: account(
        name,
        "kis-domestic",
        "0.0003",
        "0.002",
        mode=TradingMode.LIVE,
        is_paper=name == "paper",
    )
    for name in ("real", "paper")
}


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    made = Database(str(tmp_path / "fee.db"))
    await made.connect()
    try:
        yield made
    finally:
        await made.close()


@pytest.mark.parametrize("acct", LIVE.values(), ids=LIVE)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("price", [None, 70_000.0], ids=["market", "limit"])
async def test_a_live_order_is_never_filled_here(
    acct: Account, side: str, price: float | None
) -> None:
    """봇이 등록돼 있어도 실전 모드의 주문에는 체결도 표지도 없다."""
    bus = EventBus()
    seen: list[object] = []
    executor(bus, acct)
    for kind in (OrderFilledEvent, OrderFailedEvent):
        bus.subscribe(kind, seen.append)
    event = order(OrderApprovedEvent, acct, side, 10.0, price)

    await bus.publish(event)

    assert seen == []
    assert not hasattr(event, "_virtual_handled")


@pytest.mark.parametrize("acct", LIVE.values(), ids=LIVE)
@pytest.mark.parametrize(
    ("price", "reserved"), [(70_000.0, 700_210.0), (None, 703_711.05)]
)
async def test_a_live_buy_reserves_with_the_account_rate(
    db: Database, acct: Account, price: float | None, reserved: float
) -> None:
    book = await Book(db, acct).open(1_000_000.0)

    await book.send("buy", 10.0, price)

    (approved,) = book.of(OrderApprovedEvent)
    assert approved.reserved_amount == reserved
    assert book.funds["reserved"] == reserved
    assert book.funds["available"] == 1_000_000.0 - reserved
    assert book.of(OrderFilledEvent) == []


@pytest.mark.parametrize("acct", LIVE.values(), ids=LIVE)
async def test_a_live_round_trip_records_the_commission(
    db: Database, acct: Account
) -> None:
    book = await Book(db, acct).open(1_000_000.0)

    await book.broker_fill("buy", 10.0, 70_000.0)
    await book.broker_fill("sell", 10.0, 69_000.0)

    fees = pytest.approx([210.0, 1_380.0])
    assert [event.commission for event in book.of(OrderFilledEvent)] == fees
    assert await book.commissions() == fees
    assert book.funds["spent"] == pytest.approx(700_210.0)
    assert book.funds["returned"] == pytest.approx(688_620.0)
    assert book.funds["reserved"] == pytest.approx(0.0, abs=1e-6)
    assert book.funds["available"] == pytest.approx(988_410.0, abs=1e-6)
    assert await book.realized() == pytest.approx(-11_380.0)


@pytest.mark.parametrize("acct", LIVE.values(), ids=LIVE)
@pytest.mark.parametrize(
    ("price", "refused"), [(65_132.0, False), (65_131.0, False), (65_130.0, True)]
)
async def test_the_live_daily_loss_counts_the_commission_of_the_sell(
    db: Database, acct: Account, price: float, refused: bool
) -> None:
    """10주의 손실과 매도의 수수료가 전일 자산의 5%가 되는 가격의 양옆."""
    book = await Book(db, acct).open(1_000_000.0)
    await book.broker_fill("buy", 10.0, 70_000.0)
    await book.broker_fill("sell", 10.0, price)

    pnl = (price - 70_000.0) * 10.0 - price * 10.0 * 0.002
    assert await book.realized() == pytest.approx(pnl)
    assert rejects_buy(await book.realized()) is refused


async def test_the_domestic_virtual_buy_costs_the_same(db: Database) -> None:
    book = await Book(db, rated_account("kis-domestic")).open(1_000_000.0)

    await book.send("buy", 1.0, 70_000.0)

    assert book.of(OrderRejectedEvent) + book.of(OrderFailedEvent) == []
    (approved,), (filled,) = book.of(OrderApprovedEvent), book.of(OrderFilledEvent)
    assert approved.reserved_amount == 70_010.5
    assert filled.commission == 70_000.0 * 0.00015
    assert await book.commissions() == [70_000.0 * 0.00015]
    assert book.funds == {
        "available": 929_989.5,
        "reserved": 0.0,
        "spent": 70_010.5,
        "returned": 0.0,
    }


async def test_the_backtest_costs_the_same(tmp_path: Path) -> None:
    """율을 주지 않은 백테스트의 비용과 결과."""
    store = ParquetStore(base_path=tmp_path / "data")
    store.write("005930", "1d", _make_ohlcv_df())
    data = BacktestDataProvider(
        store=store, start_date="2026-01-01", end_date="2026-12-31"
    )
    data.load("005930", "1d")

    result = await BacktestExecutor(
        strategy_cls=BuySellStrategy, data_provider=data, initial_balance=10_000_000
    ).run()

    assert [(t.side, t.price, t.commission) for t in result.trades] == [
        ("buy", 50075.024999999994, 75.11253749999999),
        ("sell", 50174.775, 978.4081124999999),
    ]
    assert result.final_balance == 9999943.97935
