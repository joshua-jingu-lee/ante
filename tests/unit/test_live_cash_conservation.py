"""실전의 자금의 동기화에서 체결의 앞뒤의 미할당 (#3971).

불변식: 증권사의 현금과 봇의 예산이 모두 반영한 체결은 다음의 판단할 수 있는 동기화에서
미할당을 적힌 비용과 금액이 실제와 다른 만큼만 움직인다. 그 몫은 쌓인 채 남는다. 한쪽만
반영한 동안의 어긋남은 반영된 쪽의 몫까지다. 현금을 판단할 수 없는 동기화는 미할당을
바꾸지 않고, 동기화 한 번은 봇의 가용과 예약을 바꾸지 않는다. 만료된 예약을 푸는 것은
동기화의 루프가 따로 하는 일이다.

기대는 손으로 적은 식과 값이다. 제품의 지금의 동작과 스펙 treasury/03 「실전 미할당의
알려진 한계」의 문장을 잠근다. 해외의 계좌는 실전 꼴로 조립한 시험이다.
"""

from __future__ import annotations

import ast
import asyncio
import itertools
from collections.abc import AsyncIterator, Awaitable
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

import ante.treasury.treasury as treasury_module
from ante.core.database import Database
from ante.eventbus.events import DailyReportEvent, OrderFilledEvent
from ante.treasury.exceptions import (
    InsufficientFundsError,
    TreasuryInsufficientUnallocatedError,
)
from tests.unit._async_test_utils import until
from tests.unit._exposure_rig import (
    BY_ACCOUNT,
    LIMIT_BUY,
    MARKET_BUY,
    SELL,
    judge,
    use_rule,
)
from tests.unit._live_cash_rig import TOLERANCE, Bank, CashRig, Fill, overseas
from tests.unit._snapshot_rig import DAY, PROFITS, YESTERDAY, next_day, wipe, write
from tests.unit._stop_limit_rig import ACCOUNT, Desk, Hands, hands
from tests.unit._treasury_amounts_rig import BOT, OTHER
from tests.unit.kis_overseas_replies import holding_row
from tests.unit.kis_overseas_wallet import Wallet
from tests.unit.kis_overseas_wire import Reply
from tests.unit.test_kis_overseas_balance_consumers import (
    CASH,
    lot,
    money,
    opened,
    rows,
)

__all__ = ["hands"]

KRW, USD = "KRW", "USD"
CURRENCIES = (KRW, USD)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "cash.db"))
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


def near(actual: float | Fraction, expected: float | Fraction) -> bool:
    return abs(Fraction(actual) - Fraction(expected)) <= Fraction(TOLERANCE)


# ── V1. 보존의 표 ───────────────────────────────────────────────────────────

BUY, SOLD = "buy", "sell"
ONCE, SPLIT, CANCELLED = "once", "split", "cancelled"
FORMS = (ONCE, SPLIT, CANCELLED)
NOTHING, ESTIMATED, EXACT = "zero", "estimated", "exact"
FEES = (NOTHING, ESTIMATED, EXACT)

BOTH = "both"
SEEN = {
    BOTH: "VBs",
    "bank for one round": "VsBs",
    "bank for three rounds": "VsssBs",
    "bot while the cash is asked": "mVs",
    "bot for one round": "BsVs",
    "bot for three rounds": "BsssVs",
}
"""반영의 차례. ``V`` 는 증권사, ``B`` 는 봇, ``s`` 는 동기화이고 ``m`` 은 현금을 읽은
뒤 답이 오기 전에 봇이 반영하는 동기화다."""
UNPAID = {"the proceeds wait for the settlement": "BssssVs"}
"결제까지 매도 대금이 현금에 들지 않는 꼴."


@dataclass(frozen=True)
class Market:
    """통장 하나의 금액. 가격 둘은 나눈 체결의 앞과 뒤의 것이다."""

    currency: str
    cash: float
    budget: float
    other: float
    prices: tuple[float, float]
    rates: dict[str, float]
    actual: dict[str, float]


HOME = Market(
    KRW,
    1_000_000.0,
    400_000.0,
    100_000.0,
    (70_000.0, 70_500.0),
    {BUY: 0.00015, SOLD: 0.00195},
    {BUY: 0.00014, SOLD: 0.0018},
)
ABROAD = Market(
    USD,
    5_000.0,
    2_000.0,
    500.0,
    (187.35, 188.11),
    {BUY: 0.0025, SOLD: 0.0025206},
    {BUY: 0.0007, SOLD: 0.0007206},
)
SHARE = Fraction(1, 400)
"현금이 수수료의 몫으로 작게 읽히는 비율."


@dataclass(frozen=True)
class Cell:
    market: Market
    side: str
    form: str
    fee: str
    seen: str
    early: bool = False
    share: Fraction = Fraction(0)


CELLS = (
    *(
        Cell(market, BUY, form, fee, seen, early, share)
        for form in FORMS
        for fee in FEES
        for seen in SEEN
        for early in (False, True)
        for market, share in (
            (HOME, Fraction(0)),
            (ABROAD, Fraction(0)),
            (ABROAD, SHARE),
        )
    ),
    *(
        Cell(market, SOLD, form, fee, seen, share=share)
        for form in FORMS
        for fee in FEES
        for market, share, ways in (
            (HOME, Fraction(0), SEEN),
            (ABROAD, Fraction(0), SEEN | UNPAID),
            (ABROAD, SHARE, SEEN | UNPAID),
        )
        for seen in ways
    ),
)


def fills_of(cell: Cell, order: str) -> list[Fill]:
    """그 칸의 체결. 나눈 체결의 뒤의 적힌 가격은 누적 평균이다."""
    first, second = cell.market.prices
    if cell.form == SPLIT:
        parts = [(1, first, first), (2, second, (first + 2 * second) / 3)]
    else:
        parts = [(3 if cell.form == ONCE else 1, first, first)]
    made = []
    for quantity, price, booked in parts:
        actual = quantity * price * cell.market.actual[cell.side]
        recorded = {
            NOTHING: 0.0,
            ESTIMATED: quantity * booked * cell.market.rates[cell.side],
            EXACT: actual,
        }[cell.fee]
        made.append(Fill(order, cell.side, quantity, price, actual, booked, recorded))
    return made


def moved(fill: Fill, bank: bool, bot: bool) -> Fraction:
    """체결 하나가 미할당을 움직이는 값. 두 쪽의 반영의 표를 손으로 적었다."""
    amount = fill.quantity * Fraction(fill.price)
    booked = fill.quantity * Fraction(fill.booked)
    actual, recorded = Fraction(fill.actual), Fraction(fill.recorded)
    buying = fill.side == BUY
    if bank and bot:
        apart = booked - amount if buying else amount - booked
        return recorded - actual + apart
    if bank:
        return -(amount + actual) if buying else amount - actual
    if bot:
        return booked + recorded if buying else -(booked - recorded)
    return Fraction(0)


class Run:
    """칸 하나. 동기화마다 기대와 어긋난 것을 적는다."""

    def __init__(self, db: Database, cell: Cell, number: int) -> None:
        self.cell = cell
        market = cell.market
        self.name = f"{number}"
        self.bank = Bank(market.cash, share=cell.share, early=cell.early)
        self.rig = CashRig(db, self.bank, market.currency, f"live-{number}")
        self.bot, self.other = f"a-{number}", f"b-{number}"
        self.wrong: list[str] = []
        self.syncs = 0

    async def run(self) -> list[str]:
        cell, market = self.cell, self.cell.market
        order = f"ord-{self.name}"
        await self.rig.ready(**{self.bot: market.budget, self.other: market.other})
        self.start = Fraction(self.rig.treasury.unallocated)
        self.cash = self.bank.cash
        self.fills = [
            Fill(**{**vars(f), "bot": self.bot}) for f in fills_of(cell, order)
        ]
        self.bank_has, self.bot_has = set[int](), set[int]()
        if cell.side == BUY:
            limit = max(market.prices)
            assert await self.rig.order(
                order, 3, limit, market.rates[BUY], bot=self.bot
            )
            self.limit = Fraction(limit)
        await self.sync()
        total = 0
        for number, fill in enumerate(self.fills):
            total += fill.quantity
            await self.reflect(number, fill, total)
        if cell.form == CANCELLED:
            self.bank.open.clear()
            if cell.side == BUY:
                await self.rig.tracker.mark_terminal(order, "cancelled")
            await self.rig.cancel(order, self.bot)
            await self.sync()
        return self.wrong

    async def reflect(self, number: int, fill: Fill, total: int) -> None:
        async def bot() -> None:
            await self.rig.bot_sees(fill, total)
            self.bot_has.add(number)

        for step in (SEEN | UNPAID)[self.cell.seen]:
            if step == "V":
                left = (3 - total) * self.limit if fill.side == BUY else Fraction(0)
                self.rig.bank_sees(fill, left)
                self.bank_has.add(number)
            elif step == "B":
                await bot()
            else:
                self.bank.meanwhile = bot if step == "m" else None
                await self.sync()

    async def sync(self) -> None:
        """동기화 한 번과 그 뒤의 미할당과 봇의 돈의 견줌."""
        self.syncs += 1
        before = [self.rig.five(b) for b in (self.bot, self.other)]
        inside = self.bank.meanwhile
        if inside is not None:

            async def watched() -> None:
                await inside()
                before[0] = self.rig.five(self.bot)

            self.bank.meanwhile = watched
        await self.rig.sync()
        waiting = sum(self.bank.open.values(), Fraction(0)) if self.cell.early else 0
        expected = self.start - waiting
        for number, fill in enumerate(self.fills):
            expected += moved(fill, number in self.bank_has, number in self.bot_has)
        expected -= (self.bank.cash - waiting - self.cash) * self.cell.share
        shown = self.rig.treasury.unallocated
        if not near(shown, expected):
            self.wrong.append(f"동기화 {self.syncs}: {shown} != {float(expected)}")
        if [self.rig.five(b) for b in (self.bot, self.other)] != before:
            self.wrong.append(f"동기화 {self.syncs}: 봇의 돈이 바뀌었다")
        if not near(shown + self.rig.held, self.bank.reported):
            self.wrong.append(f"동기화 {self.syncs}: 합이 증권사의 현금이 아니다")


async def test_a_fill_moves_the_unallocated_as_the_table_says(db: Database) -> None:
    """체결의 꼴, 적힌 수수료, 반영의 차례, 현금의 뜻의 504칸."""
    assert len(CELLS) == len(set(map(repr, CELLS))) == 504
    wrong = {}
    for number, cell in enumerate(CELLS):
        found = await Run(db, cell, number).run()
        if found:
            wrong[repr(cell)] = found
    assert wrong == {}


@dataclass(frozen=True)
class Named:
    """이름 붙은 칸 하나의 금액. 모두 손으로 셈했다."""

    currency: str
    side: str
    price: float
    actual: float
    recorded: float
    start: float
    bank_only: float
    bot_only: float
    end: float


NAMED = (
    Named(KRW, BUY, 70_000, 29.4, 31.5, 500_000, 289_970.6, 710_031.5, 500_002.1),
    Named(KRW, SOLD, 70_000, 378.0, 409.5, 500_000, 709_622.0, 290_409.5, 500_031.5),
    Named(USD, BUY, 187.35, 0.39, 1.41, 2_500, 1_937.56, 3_063.46, 2_501.02),
    Named(USD, SOLD, 187.35, 0.40, 1.42, 2_500, 3_061.65, 1_939.37, 2_501.02),
)


async def funded(
    db: Database, currency: str, account: str = "live", *, real: bool = True
) -> CashRig:
    """봇 둘에 배정하고 첫 동기화를 마친 자금. 해외는 실제 해외 어댑터를 지난다."""
    market = HOME if currency == KRW else ABROAD
    rig = CashRig(db, Bank(market.cash), currency, account)
    if currency == USD and real:
        overseas(rig)
    return await rig.ready(**{BOT: market.budget, OTHER: market.other})


@pytest.mark.parametrize("only", ["bank", "bot"])
@pytest.mark.parametrize("case", NAMED, ids=lambda c: f"{c.currency}-{c.side}")
async def test_a_fill_seen_by_one_side_is_off_by_its_share_until_both_see_it(
    db: Database, case: Named, only: str
) -> None:
    """국내와 해외, 매수와 매도, 증권사만과 봇만의 여덟 칸 (treasury/03 한계 2와 3)."""
    rig = await funded(db, case.currency)
    fill = Fill("o", case.side, 3, case.price, case.actual, case.price, case.recorded)
    if case.side == BUY:
        assert await rig.order("o", 3, case.price, 0.0025)
    await rig.sync()
    assert near(rig.treasury.unallocated, case.start)

    if only == "bank":
        rig.bank_sees(fill)
    else:
        await rig.bot_sees(fill)
    off = case.bank_only if only == "bank" else case.bot_only
    for _ in range(3):
        await rig.sync()
        assert near(rig.treasury.unallocated, off)
    bigger = (only == "bot") is (case.side == BUY)
    assert (rig.treasury.unallocated > case.start) is bigger

    if only == "bank":
        await rig.bot_sees(fill)
    else:
        rig.bank_sees(fill)
    await rig.sync()
    assert near(rig.treasury.unallocated, case.end)
    assert near(rig.treasury.unallocated + rig.held, rig.bank.cash)


# ── N1에서 N4. 스스로 끝나지 않는 것, 통과한 배정, 재시작 ─────────────────────


def a_fill(currency: str, side: str, order: str = "o", bot: str = BOT) -> Fill:
    """수량 3의 체결. 적힌 비용이 실제 비용과 다르다."""
    [case] = [c for c in NAMED if (c.currency, c.side) == (currency, side)]
    return Fill(order, side, 3, case.price, case.actual, case.price, case.recorded, bot)


async def ordered(rig: CashRig, fill: Fill) -> None:
    if fill.side == BUY:
        assert await rig.order(fill.order, fill.quantity, fill.price, 0.0025)


@pytest.mark.parametrize("side", [BUY, SOLD])
@pytest.mark.parametrize("currency", CURRENCIES)
async def test_a_cost_booked_as_zero_piles_up_and_leaves_the_bot_too_much(
    db: Database, currency: str, side: str
) -> None:
    """한계 3. 미할당은 실제 비용만큼 작고 봇의 가용은 그만큼 크다. 합은 현금이다."""
    rig = await funded(db, currency)
    start, own = rig.treasury.unallocated, Fraction(rig.available)
    for number in range(1, 4):
        order = f"o{number}"
        fill = replace(a_fill(currency, side, order), quantity=1, recorded=0.0)
        await ordered(rig, fill)
        rig.bank_sees(fill)
        await rig.bot_sees(fill)
        own += fill.paid
        for _ in range(2):
            await rig.sync()
            assert near(rig.treasury.unallocated, start - number * fill.actual)
            assert near(rig.available, own + number * Fraction(fill.actual))
            assert near(rig.treasury.unallocated + rig.held, rig.bank.cash)


@pytest.mark.parametrize(
    ("side", "prices", "off"),
    [
        (BUY, (900.0, 1_000.0), -50.0),
        (BUY, (1_000.0, 900.0), 50.0),
        (SOLD, (900.0, 1_000.0), 50.0),
        (SOLD, (1_000.0, 900.0), -50.0),
        (BUY, (900.0, 900.0), 0.0),
        (SOLD, (900.0, 900.0), 0.0),
    ],
)
@pytest.mark.parametrize("currency", CURRENCIES)
async def test_an_order_filled_at_two_prices_stays_off_by_the_booked_amount(
    db: Database, currency: str, side: str, prices: tuple[float, float], off: float
) -> None:
    """한계 3. 1주씩 두 번 체결되고 비용은 양쪽 다 0이다. 뒤의 체결분은 평균으로 적힌다.

    실제 ``FillApplier`` 가 적은 체결을 자금이 정산한다. 두 쪽이 모두 반영한 뒤에도
    남고, 재시작과 수동 잔고 설정에서도 남으며, 그 봇을 지우면 끝난다.
    """
    rig = await funded(db, currency)
    start, own = rig.treasury.unallocated, rig.available
    if side == BUY:
        assert await rig.order("o", 2, max(prices), 0.0)
    else:
        await rig.track("o", 2.0, side=side)
    signed, paid = (-1 if side == BUY else 1), 0.0
    for total, price in enumerate(prices, 1):
        paid += price
        rig.bank.cash += signed * Fraction(price)
        rig.bank.open.clear()
        await rig.polled("o", total, paid / total)
        await rig.sync()
        assert near(rig.treasury.unallocated, start + (off if total == 2 else 0.0))
    for _ in range(3):
        await rig.sync()
        assert near(rig.treasury.unallocated, start + off)
    assert rig.reserved == 0
    assert near(rig.available, own + signed * paid - off)
    await rig.restart()
    await rig.treasury.set_account_balance(float(rig.bank.cash))
    assert near(rig.treasury.unallocated, start + off)
    await rig.treasury.release_budget(BOT)
    assert near(rig.treasury.unallocated, rig.bank.cash - rig.held)


@pytest.mark.parametrize(
    ("price", "average", "off"), [(900.0, 950.0, 50.0), (1_100.0, 1_050.0, -50.0)]
)
@pytest.mark.parametrize("currency", CURRENCIES)
async def test_a_fill_read_from_the_holdings_stays_off_by_their_average(
    db: Database, currency: str, price: float, average: float, off: float
) -> None:
    """한계 3. 1000에 산 1주가 있는 종목의 매수를 잔고의 평단으로 메운다(18 §11.4).

    증권사가 모의투자일 때의 길이다. 적힌 단가는 두 주의 평단이고 실제와 50 다르다.
    """
    rig = await funded(db, currency, real=False)
    start, own = rig.treasury.unallocated, rig.available
    _, trades = await rig._applier()
    await trades._position_history.force_update(
        BOT, "005930", 1.0, 1_000.0, account_id=rig.account
    )
    assert await rig.order("o", 1, price, 0.0)
    rig.bank.is_paper = True
    rig.bank.cash -= Fraction(price)
    rig.bank.open.clear()
    rig.bank.holdings = [{"symbol": "005930", "quantity": 2.0, "avg_price": average}]
    await rig.polled_from_holdings()
    for _ in range(3):
        await rig.sync()
        assert near(rig.treasury.unallocated, start + off)
    assert near(rig.available, own - average)
    assert near(rig.treasury.unallocated + rig.held, rig.bank.cash)


@pytest.mark.parametrize("side", [BUY, SOLD])
@pytest.mark.parametrize("currency", CURRENCIES)
async def test_a_fill_whose_settlement_failed_stays_off_until_the_bot_is_deleted(
    db: Database, currency: str, side: str
) -> None:
    rig = await funded(db, currency)
    start, fill = Fraction(rig.treasury.unallocated), a_fill(currency, side)
    await ordered(rig, fill)
    rig.bank_sees(fill)
    five = rig.five()
    treasury: Any = rig.treasury

    async def failing(*_: Any) -> None:
        raise OSError("fake")

    treasury._persist_fill_settlement = failing
    await rig.bot_sees(fill)
    del treasury._persist_fill_settlement
    assert rig.five() == five

    off = start + fill.paid
    for _ in range(3):
        await rig.sync()
        assert near(rig.treasury.unallocated, off)
    await rig.restart()
    assert near(rig.treasury.unallocated, off)
    await rig.treasury.set_account_balance(float(rig.bank.cash))
    assert near(rig.treasury.unallocated, off)
    await rig.sync()
    assert near(rig.treasury.unallocated, off)

    await rig.treasury.release_budget(BOT)
    alone = rig.bank.cash - Fraction(rig.five(OTHER)[0])
    assert near(rig.treasury.unallocated, alone)
    await rig.sync()
    assert near(rig.treasury.unallocated, alone)


@pytest.mark.parametrize("when", ["after a sync", "before a sync", "before the cash"])
@pytest.mark.parametrize("cause", ["settlement failed", "cost zero", "amount"])
@pytest.mark.parametrize("side", [BUY, SOLD])
@pytest.mark.parametrize("currency", CURRENCIES)
async def test_deleting_the_bot_ends_it_then_or_at_the_next_sync(
    db: Database, currency: str, side: str, cause: str, when: str
) -> None:
    """한계 2와 3. 계좌 잔고가 담았으면 지운 때, 아니면 다음 동기화에서 끝난다."""
    synced, held_back = when == "after a sync", when == "before the cash"
    rig = await funded(db, currency)
    fill = a_fill(currency, side)
    if cause == "cost zero":
        fill = replace(fill, recorded=0.0)
    if cause == "amount":
        fill = replace(fill, actual=0.0, recorded=0.0, booked=fill.price + 2)
    await ordered(rig, fill)
    if not held_back:
        rig.bank_sees(fill)
    booked = Fraction(0)
    if cause == "settlement failed":
        treasury: Any = rig.treasury

        async def failing(*_: Any) -> None:
            raise OSError("fake")

        treasury._persist_fill_settlement = failing
        await rig.bot_sees(fill)
        del treasury._persist_fill_settlement
    else:
        await rig.bot_sees(fill)
        booked = fill.settled
    if synced:
        await rig.sync()
    await rig.treasury.release_budget(BOT)
    alone = Fraction((HOME if currency == KRW else ABROAD).cash) - rig.held
    if synced:
        assert near(rig.treasury.unallocated, alone + fill.paid)
    else:
        assert near(rig.treasury.unallocated, alone + booked)
        assert booked != fill.paid
    if held_back:
        await rig.sync()
        assert near(rig.treasury.unallocated, alone)
        rig.bank_sees(fill)
    for _ in range(2):
        await rig.sync()
        assert near(rig.treasury.unallocated, alone + fill.paid)


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_a_fill_both_saw_while_the_cash_was_asked_is_off_for_that_sync(
    db: Database, currency: str
) -> None:
    """한계 2. 읽은 현금에는 없고 봇의 예산에는 있다. 다음 동기화에서 끝난다."""
    rig = await funded(db, currency, real=False)
    start, fill = Fraction(rig.treasury.unallocated), a_fill(currency, BUY)
    await ordered(rig, fill)

    async def both() -> None:
        rig.bank_sees(fill)
        await rig.bot_sees(fill)

    rig.bank.meanwhile = both
    await rig.sync()
    assert near(rig.treasury.unallocated, start - fill.settled)
    await rig.sync()
    assert near(rig.treasury.unallocated, start + fill.paid - fill.settled)


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_a_sale_that_costs_more_than_it_brings_is_off_the_other_way(
    db: Database, currency: str
) -> None:
    """한계 2. 1에 팔고 실제로 5, 적힌 것으로 4가 든다."""
    rig = await funded(db, currency)
    start = rig.treasury.unallocated
    first = Fill("s1", SOLD, 1, 1.0, 5.0, 1.0, 4.0)
    rig.bank_sees(first)
    await rig.sync()
    assert near(rig.treasury.unallocated, start - 4)
    await rig.bot_sees(first)
    await rig.sync()
    assert near(rig.treasury.unallocated, start - 1)
    await rig.bot_sees(replace(first, order="s2"))
    await rig.sync()
    assert near(rig.treasury.unallocated, start - 1 + 3)


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_a_cancelled_buy_narrows_until_the_bank_gives_it_back(
    db: Database, currency: str
) -> None:
    """한계 1. 주문이 끝나도 증권사가 풀기 전의 동기화에서는 끝나지 않는다."""
    rig = await funded(db, currency)
    start, fill = Fraction(rig.treasury.unallocated), a_fill(currency, BUY)
    rig.bank.early = True
    await ordered(rig, fill)
    taken = fill.quantity * Fraction(fill.price)
    await rig.sync()
    assert near(rig.treasury.unallocated, start - taken)
    await rig.tracker.mark_terminal("o", "cancelled")
    await rig.cancel("o")
    assert rig.reserved == 0
    await rig.sync()
    assert near(rig.treasury.unallocated, start - taken)
    rig.bank.open.clear()
    await rig.sync()
    assert near(rig.treasury.unallocated, start)


@pytest.mark.parametrize("side", [BUY, SOLD])
@pytest.mark.parametrize("currency", CURRENCIES)
async def test_a_fill_of_a_bot_without_a_budget_is_the_unallocated_itself(
    db: Database, currency: str, side: str
) -> None:
    """그 몫을 가질 봇이 없다. 증권사의 현금이 움직인 그대로가 참값이다."""
    rig = await funded(db, currency)
    start, fill = Fraction(rig.treasury.unallocated), a_fill(currency, side, bot="gone")
    before = [rig.five(bot) for bot in (BOT, OTHER)]
    await rig.bot_sees(fill)
    await rig.sync()
    assert near(rig.treasury.unallocated, start)
    rig.bank_sees(fill)
    await rig.sync()
    assert near(rig.treasury.unallocated, start + fill.paid)
    assert near(rig.treasury.unallocated, rig.bank.cash - rig.held)
    assert [rig.five(bot) for bot in (BOT, OTHER)] == before


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_an_allocation_made_while_the_unallocated_is_big_stays(
    db: Database, currency: str
) -> None:
    """봇만 반영한 매수의 창에서 통과한 배정은 남고, 끝난 뒤의 미할당이 그만큼 작다."""
    for number, whole in enumerate((False, True)):
        rig = CashRig(
            db,
            Bank((HOME if currency == KRW else ABROAD).cash),
            currency,
            f"window-{number}",
        )
        if currency == USD:
            overseas(rig)
        market = HOME if currency == KRW else ABROAD
        bot, other = f"{BOT}-{number}", f"{OTHER}-{number}"
        await rig.ready(**{bot: market.budget, other: market.other})
        start = Fraction(rig.treasury.unallocated)
        fill = a_fill(currency, BUY, f"o-{number}", bot)
        assert await rig.order(fill.order, 3, fill.price, 0.0025, bot)
        await rig.bot_sees(fill)
        await rig.sync()
        big = rig.treasury.unallocated
        assert near(big, start - fill.settled)

        amount = big if whole else 100.0
        await rig.treasury.allocate(other, amount)
        assert rig.five(other)[1] == market.other + amount
        rig.bank_sees(fill)
        await rig.sync()
        end = start + fill.paid - fill.settled
        assert near(rig.treasury.unallocated, end - Fraction(amount))
        assert rig.five(other)[1] == market.other + amount
        if not whole:
            assert rig.treasury.unallocated > 0
            continue
        assert rig.treasury.unallocated < 0
        with pytest.raises(TreasuryInsufficientUnallocatedError):
            await rig.treasury.allocate(other, 1.0)
        with pytest.raises(InsufficientFundsError):
            await rig.treasury.update_budget(other, market.other + amount + 1)


@pytest.mark.parametrize("side", [BUY, SOLD])
@pytest.mark.parametrize("currency", CURRENCIES)
async def test_a_restart_after_a_settlement_is_off_until_the_next_sync(
    db: Database, currency: str, side: str
) -> None:
    """현금이 0이 아니면 첫 동기화에서, 0이면 그 뒤에도 남는다 (한계 4와 6)."""
    rig = await funded(db, currency)
    start, fill = Fraction(rig.treasury.unallocated), a_fill(currency, side)
    await ordered(rig, fill)
    rig.bank_sees(fill)
    await rig.bot_sees(fill)
    assert near(rig.treasury.unallocated, start)
    await rig.restart()
    off = start - fill.settled
    assert near(rig.treasury.unallocated, off)
    assert (off > start) is (side == BUY)
    if side == BUY:
        await rig.treasury.allocate(OTHER, 100.0)
        off -= 100
    cash, rig.bank.cash = rig.bank.cash, Fraction(0)
    for _ in range(3):
        await rig.sync()
        assert near(rig.treasury.unallocated, off)
    await rig.restart()
    assert near(rig.treasury.unallocated, off)
    rig.bank.cash = cash
    await rig.sync()
    passed = 100 if side == BUY else 0
    assert near(rig.treasury.unallocated, start + fill.paid - fill.settled - passed)


# ── V3. 현금의 0과 음수 ──────────────────────────────────────────────────────

P, Q, NEGATIVE = 5_000.0, 3_200.0, -40.0
ERROR = "error"
SERIES: dict[str, tuple[float | str, ...]] = {
    "to zero": (P, 0.0),
    "stays zero": (P, 0.0, 0.0, 0.0),
    "back from zero": (P, 0.0, Q),
    "zero to negative": (P, 0.0, NEGATIVE),
    "zero to an error": (P, 0.0, ERROR),
    "zero from the start": (0.0, 0.0),
}
EMPTY, FREE, RESERVED, HOLDING = "no bot", "available", "reserved", "holding"
STATES = (EMPTY, FREE, RESERVED, HOLDING)


@dataclass
class Trace:
    """칸 하나가 남긴 것: 동기화와 연산마다의 미할당과 계좌 잔고, 봇의 다섯 값."""

    idle: list[float] = field(default_factory=list)
    balance: list[float] = field(default_factory=list)
    bots: list[Any] = field(default_factory=list)
    wrong: list[str] = field(default_factory=list)


async def through(
    db: Database, currency: str, state: str, series: tuple[Any, ...], name: str
) -> Trace:
    """현금의 열을 지나며 사이마다 봇의 연산을 하고 합과 계좌 잔고를 견준다."""
    rig = CashRig(db, Bank(P), currency, name)
    if currency == USD:
        overseas(rig)
    bot, trace = f"bot-{name}", Trace()
    await rig.boot()
    treasury = rig.treasury
    await treasury.set_account_balance(P)
    basis = saved = Fraction(P)
    if state != EMPTY:
        await treasury.allocate(bot, 2_000.0)
    if state == RESERVED:
        assert await rig.order(f"all-{name}", 2, 1_000.0, 0.0, bot)
    if state == HOLDING:
        assert await rig.order(f"all-{name}", 2, 1_000.0, 0.0, bot)
        await rig.bot_sees(Fill(f"all-{name}", BUY, 2, 1_000.0, 0.0, 1_000.0, 0.0, bot))
        basis -= 2_000

    def note(what: str) -> None:
        trace.idle.append(treasury.unallocated)
        trace.balance.append(treasury.account_balance)
        if not near(treasury.unallocated + rig.held, basis):
            trace.wrong.append(f"{what}: {treasury.unallocated} + {float(rig.held)}")
        if not near(treasury.account_balance, saved):
            trace.wrong.append(f"{what}: 계좌 잔고 {treasury.account_balance}")

    note("앞")
    for turn, cash in enumerate(series):
        rig.bank.answer = OSError("fake") if cash == ERROR else cash
        idle, bots = (
            treasury.unallocated,
            [b.available for b in treasury.list_budgets()],
        )
        try:
            await rig.sync()
        except Exception:
            assert cash == ERROR
        else:
            assert cash != ERROR
        if cash in (0.0, ERROR):
            assert treasury.unallocated == idle
        else:
            basis = Fraction(cash)
        saved = saved if cash == ERROR else basis
        assert [b.available for b in treasury.list_budgets()] == bots
        note(f"동기화 {turn}")
        if state == EMPTY:
            continue
        sale = Fill(f"s{turn}-{name}", SOLD, 1, 60.0, 0.1, 60.0, 0.2, bot)
        await rig.bot_sees(sale)
        basis += sale.settled
        note("매도")
        fits = await rig.order(f"o{turn}-{name}", 1, 30.0, 0.0025, bot)
        await rig.cancel(f"o{turn}-{name}", bot)
        kept = await rig.order(f"k{turn}-{name}", 1, 20.0, 0.0, bot)
        await treasury.deallocate(bot, 10.0)
        await treasury.reclaim_bot_reservations(bot)
        trace.bots.append((fits, kept, rig.five(bot)))
        note("예약과 회수와 정지")
    if state != EMPTY:
        late = Fill(f"late-{name}", BUY, 1, 10.0, 0.0, 10.0, 0.0, bot)
        assert await rig.order(late.order, 1, 10.0, 0.0, bot)
        await rig.record(late, 1)
        await treasury.release_budget(bot)
        basis -= 10
        note("정산을 기다리는 매수가 있는 삭제")
    return trace


async def test_zero_and_negative_cash_are_the_same_in_both_accounts(
    db: Database,
) -> None:
    """두 통장, 봇의 몫 넷, 현금의 열 여섯의 48칸."""
    wrong: dict[str, Any] = {}
    for state, (label, series) in itertools.product(STATES, SERIES.items()):
        name = f"{STATES.index(state)}{list(SERIES).index(label)}"
        found = {
            c: await through(db, c, state, series, f"{c}{name}") for c in CURRENCIES
        }
        steady = await through(db, KRW, state, (P,) * len(series), f"even{name}")
        at = f"{state}, {label}"
        for currency, trace in found.items():
            if trace.wrong:
                wrong[f"{at}, {currency}"] = trace.wrong
            if trace.bots != steady.bots:
                wrong[f"{at}, {currency}: 봇"] = (trace.bots, steady.bots)
        if vars(found[KRW]) != vars(found[USD]):
            wrong[f"{at}: 두 통장이 다르다"] = found
    assert wrong == {}


@pytest.mark.parametrize("currency", CURRENCIES)
@pytest.mark.parametrize("ending", ["cash", "negative", "manual", "manual zero"])
async def test_an_account_whose_cash_is_really_zero_keeps_an_old_unallocated(
    db: Database, currency: str, ending: str
) -> None:
    """한계 6. 실제의 현금은 0인데 미할당 3,000이 남아 배정이 통과한다."""
    rig = CashRig(db, Bank(5_000.0), currency)
    if currency == USD:
        overseas(rig)
    await rig.ready(**{BOT: 2_000.0})
    treasury = rig.treasury
    rig.bank.cash = Fraction(0)
    for _ in range(3):
        await rig.sync()
        assert (treasury.unallocated, treasury.account_balance) == (3_000.0, 5_000.0)
    await rig.restart()
    treasury = rig.treasury
    assert treasury.unallocated == 3_000.0
    await rig.sync()
    await treasury.allocate(OTHER, 1_000.0)
    assert treasury.unallocated == 2_000.0
    await treasury.save_daily_snapshot(DAY)
    row = await treasury.get_daily_snapshot(DAY)
    assert row is not None and row["total_asset"] == 2_000.0

    end = {"cash": 150.0, "negative": -40.0, "manual": 200.0, "manual zero": 0.0}[
        ending
    ]
    if ending in ("cash", "negative"):
        rig.bank.cash = Fraction(end)
        await rig.sync()
    else:
        await treasury.set_account_balance(end)
    assert (treasury.unallocated, treasury.account_balance) == (end - 3_000.0, end)
    with pytest.raises(TreasuryInsufficientUnallocatedError):
        await treasury.allocate(OTHER, 1.0)
    if ending == "manual zero":
        await rig.sync()
        assert treasury.unallocated == -3_000.0
        await treasury.save_daily_snapshot(DAY)
        row = await treasury.get_daily_snapshot(DAY)
        assert row is not None
        assert (row["total_asset"], row["unallocated"]) == (-3_000.0, -3_000.0)


@pytest.mark.parametrize("currency", CURRENCIES)
@pytest.mark.parametrize("before", ["negative cash", "a buy the bank alone saw"])
async def test_a_really_zero_cash_may_keep_a_smaller_unallocated(
    db: Database, currency: str, before: str
) -> None:
    """한계 6의 작아지는 쪽. 참값은 봇들의 몫의 합을 0에서 뺀 값이다."""
    rig = await funded(db, currency)
    fill = a_fill(currency, BUY)
    if before == "negative cash":
        rig.bank.cash = Fraction(-40)
        await rig.sync()
        off = Fraction(-40)
    else:
        await ordered(rig, fill)
        rig.bank.cash = 10 - fill.paid
        rig.bank_sees(fill)
        await rig.sync()
        assert rig.treasury.account_balance == 10.0
        off = 10 + fill.settled
    rig.bank.cash = Fraction(0)
    await rig.sync()
    if before != "negative cash":
        assert near(rig.treasury.unallocated, 10 - rig.held)
        await rig.bot_sees(fill)
    for _ in range(3):
        await rig.sync()
        assert near(rig.treasury.unallocated, off - rig.held)
    assert off < 0
    await rig.restart()
    assert near(rig.treasury.unallocated, off - rig.held)
    rig.bank.cash = Fraction(7)
    await rig.sync()
    assert near(rig.treasury.unallocated, 7 - rig.held)


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_a_bot_deleted_at_zero_cash_takes_its_waiting_buy_off_the_sum(
    db: Database, currency: str
) -> None:
    """한계 6. 정산을 기다리는 매수가 있는 봇을 지우면 합이 그 금액만큼 더 작다."""
    rig = await funded(db, currency)
    fill, cash = a_fill(currency, BUY), rig.bank.cash
    await ordered(rig, fill)
    rig.bank.cash = Fraction(0)
    await rig.sync()
    assert near(rig.treasury.unallocated + rig.held, cash)
    await rig.record(fill, fill.quantity)
    assert near(rig.treasury.unallocated + rig.held, cash)
    await rig.treasury.release_budget(BOT)
    assert near(rig.treasury.unallocated + rig.held, cash + fill.settled)
    await rig.settle(fill, fill.quantity)
    for _ in range(3):
        await rig.sync()
        assert near(rig.treasury.unallocated, cash + fill.settled - rig.held)
    rig.bank.cash = Fraction(7)
    await rig.sync()
    assert near(rig.treasury.unallocated, 7 - rig.held)


@pytest.mark.parametrize("currency", CURRENCIES)
@pytest.mark.parametrize("ending", ["cash", "manual"])
@pytest.mark.parametrize("given", [0.0, 300.0])
async def test_a_settlement_after_a_manual_balance_is_off_again(
    db: Database, currency: str, ending: str, given: float
) -> None:
    """한계 6. 수동으로 넣은 현금도 기준이다. 증권사만 반영한 매수가 뒤에 정산된다."""
    rig = await funded(db, currency)
    fill = a_fill(currency, BUY)
    await ordered(rig, fill)
    rig.bank.cash = 10 - fill.paid
    rig.bank_sees(fill)
    await rig.sync()
    rig.bank.cash = Fraction(0)
    await rig.sync()
    await rig.treasury.set_account_balance(given)
    assert near(rig.treasury.unallocated + rig.held, given)
    await rig.bot_sees(fill)
    off = Fraction(given) + fill.settled
    assert off < 0
    for _ in range(3):
        await rig.sync()
        assert near(rig.treasury.unallocated + rig.held, off)
    await rig.restart()
    await rig.sync()
    assert near(rig.treasury.unallocated + rig.held, off)
    if ending == "manual":
        await rig.treasury.set_account_balance(0.0)
        await rig.sync()
        assert near(rig.treasury.unallocated + rig.held, 0)
        return
    rig.bank.cash = Fraction(7)
    await rig.sync()
    assert near(rig.treasury.unallocated + rig.held, 7)


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_the_smallest_cash_is_still_a_value(db: Database, currency: str) -> None:
    """0만 판단할 수 없다. 1보다 작은 현금도 그대로 받는다."""
    rig = await funded(db, currency)
    for cash in (0.01, 0.5, 0.99, -0.01):
        rig.bank.answer = cash
        await rig.sync()
        assert rig.treasury.account_balance == cash
        assert near(rig.treasury.unallocated + rig.held, cash)


# ── N5. 다음 거래일의 일일 손실 한도의 분모 ─────────────────────────────────


async def desk_abroad(hands: Hands, wallet: Wallet) -> Desk:
    desk = await opened(hands, wallet)
    desk.hand = hands.clock  # type: ignore[attr-defined]
    return desk


def sync(desk: Desk) -> Awaitable[None]:
    return desk.treasury._do_sync(desk.broker, desk.positions)


async def settle(desk: Desk, side: str, price: float) -> None:
    """봇의 예산만 체결 한 주를 정산한다. 포지션과 거래 기록은 그대로다."""
    await desk.treasury._on_order_filled(
        OrderFilledEvent(
            account_id=ACCOUNT,
            order_id=f"only-{side}-{price}",
            bot_id=BOT,
            symbol="KO",
            side=side,
            quantity=1.0,
            price=price,
        )
    )


async def snapshot(desk: Desk, day: str = DAY) -> dict[str, Any] | None:
    return await desk.treasury.take_snapshot(
        DailyReportEvent(account_id=ACCOUNT, report_date=day, **PROFITS)
    )


async def test_a_wrong_unallocated_reaches_the_daily_loss_limit(hands: Hands) -> None:
    """어긋난 미할당의 스냅샷이 다음 거래일의 분모로 읽힌다. 한도는 5퍼센트다.

    ``KO`` 의 평가는 160달러다. 손실은 참의 분모와 어긋난 분모의 한도 사이에 둔다.
    """
    desk = await desk_abroad(hands, Wallet(rows()))
    await sync(desk)
    true = await snapshot(desk)
    assert true is not None
    idle = desk.treasury.unallocated
    assert true["total_asset"] == 160.0 + idle

    async def buys(loss: float) -> bool:
        async with next_day(desk, loss):
            return (await judge(desk, LIMIT_BUY)).passed

    limit = 0.05 * true["total_asset"]
    assert (await buys(limit - 100), await buys(limit + 100)) == (True, False)

    for side, loss, passes in ((BUY, limit + 100, True), (SOLD, limit - 100, False)):
        sign = 1 if side == BUY else -1
        await settle(desk, side, 100_000.0)
        await sync(desk)
        wrong = await snapshot(desk)
        assert wrong is not None
        assert wrong["total_asset"] == true["total_asset"] + sign * 100_000.0
        assert await buys(loss) is passes
        await settle(desk, SOLD if side == BUY else BUY, 100_000.0)
        await sync(desk)

    await write(desk, YESTERDAY, total_asset=true["total_asset"])
    await settle(desk, SOLD, 2_000_000.0)
    await sync(desk)
    below = await snapshot(desk)
    assert below is not None and below["total_asset"] < 0
    assert await buys(1e9) is True

    await wipe(desk)
    await write(desk, YESTERDAY, total_asset=true["total_asset"])
    desk.treasury._whole_sync = None
    assert await snapshot(desk) is None
    assert (await buys(limit - 100), await buys(limit + 100)) == (True, False)


async def test_a_wrong_row_is_the_denominator_until_the_day_of_the_next_row_ends(
    hands: Hands,
) -> None:
    """29일의 행이 어긋났다. 30일의 바른 행을 적어도 30일의 분모는 29일의 행이다."""
    desk = await desk_abroad(hands, Wallet(rows()))
    await sync(desk)
    true = 160.0 + desk.treasury.unallocated
    await settle(desk, BUY, 100_000.0)
    await sync(desk)
    wrong = await snapshot(desk)
    assert wrong is not None and wrong["total_asset"] == true + 100_000.0
    loss = 0.05 * true + 100

    async def buys(day: int) -> bool:
        async with next_day(desk, loss, day):
            return (await judge(desk, LIMIT_BUY)).passed

    assert await buys(30) is True
    await settle(desk, SOLD, 100_000.0)
    await sync(desk)
    right = await snapshot(desk, "2026-12-30")
    assert right is not None and right["total_asset"] == true
    assert (await buys(30), await buys(31)) == (True, False)


# ── V4. 온전한 짝 ───────────────────────────────────────────────────────────

WHOLE, UNFINISHED, NO_CASH, NO_BUYABLE, LATER = (
    "whole",
    "unfinished holdings of the balance",
    "no cash",
    "no buyable",
    "unfinished holdings after the balance",
)
CUT = Reply.of({"rt_cd": "0", "output1": rows()[:2]}, tr_cont="F")
REFUSED = Reply.of({"rt_cd": "1", "msg_cd": "FAKE0001"})
FAILURES = {
    UNFINISHED: {1: CUT},
    NO_CASH: {3: REFUSED},
    NO_BUYABLE: {5: REFUSED},
    LATER: {6: CUT},
}
"결과마다의 실패하는 요청. 잔고가 첫 셋이고 매수 가능 금액이 다음 둘이다."
PAIRED = (WHOLE, LATER)
"짝을 새로 두는 결과."


async def test_the_pair_of_an_overseas_sync_is_whole_or_two_rounds_old(
    hands: Hands,
) -> None:
    """결과 다섯의 길이 2의 모든 열과 마지막 동기화 뒤의 네 때 (treasury/04)."""
    wallet = Wallet(rows())
    desk = await desk_abroad(hands, wallet)
    desk.treasury._sync_interval_seconds = 300
    hand, treasury = hands.clock, desk.treasury
    use_rule(desk.engine, BY_ACCOUNT, max_exposure_percent=0.5)
    wrong = []
    for sequence in itertools.product((WHOLE, *FAILURES), repeat=2):
        wallet.failures = {}
        await sync(desk)
        entered = {0}
        for number, outcome in enumerate(sequence, 1):
            hand.advance(300)
            wallet.again()
            wallet.failures = FAILURES.get(outcome, {})
            pair, before = treasury._whole_sync, money(desk)
            try:
                await sync(desk)
            except Exception:
                assert outcome != WHOLE
            else:
                assert outcome == WHOLE
            if (treasury._whole_sync is not pair) is not (outcome in PAIRED):
                wrong.append(f"{sequence}: {number}의 짝")
            if outcome in PAIRED:
                entered.add(number)
            if outcome in (UNFINISHED, NO_CASH) and money(desk) != before:
                wrong.append(f"{sequence}: {number}에서 값이 바뀌었다")
        for passed, step in ((0, 0), (300, 300), (600, 300), (601, 1)):
            hand.advance(step)
            age = (2 - max(entered)) * 300 + passed
            for order in (LIMIT_BUY, MARKET_BUY, SELL):
                verdict = await judge(desk, order)
                if verdict.passed is not (order == SELL or age <= 600):
                    wrong.append(f"{sequence} {passed}초 {order}: {verdict}")
    assert wrong == []


# ── 멈춘 해외의 동기화를 운영자가 아는 길 ────────────────────────────────────

OVERDUE = "잔고 동기화가 기한을 넘김 — 직접 확인 필요"
RECOVERED = "잔고 동기화 회복"
CUT_NOTICE = "증권사의 목록 조회가 끝까지 오지 않음 — 직접 확인 필요"
CUT_RECOVERED = "증권사의 목록 조회 회복"


class Paced:
    """실제 동기화 루프의 쉼을 손으로 놓는다. ``turn`` 이 300초 뒤의 한 바퀴다."""

    def __init__(self, desk: Desk, hand: Any) -> None:
        self.desk, self.hand = desk, hand
        self.rests = 0
        self.go = asyncio.Event()

    def __getattr__(self, name: str) -> Any:
        """제품이 부르는 asyncio의 나머지는 그대로다."""
        return getattr(asyncio, name)

    async def sleep(self, seconds: float) -> None:
        self.rests += 1
        await self.go.wait()
        self.go.clear()

    async def turn(self) -> list[str]:
        """다음 바퀴를 돌리고 그동안 나간 알림의 제목을 준다."""
        self.desk.forget()
        rests = self.rests
        self.hand.advance(300)
        self.go.set()
        await until(lambda: self.rests > rests, "동기화 한 바퀴", seconds=5)
        return self.desk.titles()


@pytest.fixture
async def paced(
    hands: Hands, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Paced, Wallet]]:
    wallet = Wallet(rows())
    desk = await desk_abroad(hands, wallet)
    made = Paced(desk, hands.clock)
    monkeypatch.setattr(treasury_module, "asyncio", made)
    try:
        desk.treasury.start_sync(desk.broker, desk.positions, 300)
        await until(lambda: made.rests, "첫 동기화", seconds=5)
        yield made, wallet
    finally:
        await desk.treasury.stop_sync()


async def test_a_stopped_overseas_sync_is_told_and_the_list_recovers_alone(
    paced: tuple[Paced, Wallet],
) -> None:
    """목록의 회복은 목록이 끝까지 왔다는 것뿐이다. 동기화의 회복은 따로 난다."""
    loop, wallet = paced
    broken = {**rows()[0], "ovrs_cblc_qty": ""}
    wallet.pages = lambda exchange, key: ({"output1": rows()}, "F")
    assert [await loop.turn() for _ in range(2)] == [[], []]
    assert sorted(await loop.turn()) == sorted([OVERDUE, CUT_NOTICE])
    wallet.pages, wallet.rows = None, [broken]
    assert await loop.turn() == [CUT_RECOVERED]
    assert loop.desk.treasury.get_exposure_inputs().unavailable
    assert await loop.turn() == []
    wallet.rows = rows()
    assert await loop.turn() == [RECOVERED]

    for shape in ([broken], [lot("KO", 16, 5.0, 10.0, "07")], [{"ovrs_pdno": 1}]):
        wallet.rows = shape
        loop.hand.advance(6 * 3600)
        told = [await loop.turn() for _ in range(3)]
        assert sum(titles.count(OVERDUE) for titles in told) == 1, shape
        wallet.rows = rows()
        assert await loop.turn() == [RECOVERED]


PART = rows()[:2]
CUT_SHAPES: dict[str, Reply] = {
    "no key": CUT,
    "a key without a mark": Reply.of(
        {"rt_cd": "0", "output1": PART, "ctx_area_nk200": "n"}
    ),
    "a full page": Reply.of(
        {"rt_cd": "0", "output1": [*PART, *[holding_row(ovrs_cblc_qty="0")] * 98]}
    ),
    "no place": Reply.of({"rt_cd": "0"}, tr_cont="D"),
    "a null place": Reply.of({"rt_cd": "0", "output1": None}, tr_cont="D"),
    "an empty object": Reply.of({"rt_cd": "0", "output1": {}}, tr_cont="D"),
    "only a success": Reply.of({"rt_cd": "0"}),
}
"보유가 끝까지 오지 않은 응답 가운데 받은 행을 평가에 쓸 수 있는 일곱 꼴."


async def test_the_log_of_an_unfinished_list_says_only_what_was_valued(
    paced: tuple[Paced, Wallet], caplog: pytest.LogCaptureFixture
) -> None:
    """잔고에서 끊기면 고친 값이 없고, 잔고 뒤의 보유에서 끊기면 평가만 고친다."""
    loop, wallet = paced
    wrong = []
    failed = "잔고 동기화 실패 -- "
    for (name, reply), (at, said) in itertools.product(
        CUT_SHAPES.items(), ((1, "이전 값 유지"), (6, "받은 보유로 평가만 고침"))
    ):
        wallet.failures = {}
        await loop.turn()
        wallet.output["ovrs_ord_psbl_amt"] = f"{CASH - at}"
        before = money(loop.desk)
        wallet.again()
        wallet.failures = {at: reply}
        caplog.clear()
        await loop.turn()
        logs = [r for r in caplog.records if failed in r.getMessage()]
        lines = [(r.levelname, r.getMessage()) for r in logs]
        if lines != [("WARNING", f"{failed}{said} (account={ACCOUNT})")]:
            wrong.append((name, at, lines))
        assert (money(loop.desk) == before) is (at == 1), name
    assert wrong == []


# ── V5. 표가 기대는 사실 ─────────────────────────────────────────────────────

SOURCE = Path(treasury_module.__file__)
RECOUNTS = {
    "_recalculate_unallocated": {
        "set_account_balance",
        "_recount_unallocated",
        "sync_balance",
        "_load_from_db",
    },
    "_recount_unallocated": {
        "_allocate",
        "_deallocate",
        "undo",
        "_release_budget",
    },
}
"미할당을 다시 셈하는 두 함수와, 그것을 부르는 함수."


def callers(source: str, name: str) -> set[str]:
    """그 메서드를 부르는 함수. 안쪽 함수의 호출은 안쪽 함수의 것이다."""
    found = set[str]()

    def visit(node: ast.AST, inside: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Attribute) and child.attr == name:
                found.add(inside)
            visit(child, inside)

    visit(ast.parse(source), "")
    return found


def test_only_these_functions_recount_the_unallocated() -> None:
    """체결의 정산은 다시 세지 않는다. 동기화의 자리는 #3955의 구조 테스트가 잠근다."""
    source = SOURCE.read_text(encoding="utf-8")
    for name, expected in RECOUNTS.items():
        assert callers(source, name) == expected
    outside = [
        path
        for path in SOURCE.parents[1].rglob("*.py")
        if path != SOURCE
        for name in RECOUNTS
        if callers(path.read_text(encoding="utf-8"), name)
    ]
    assert outside == []


def test_a_settlement_that_recounts_is_caught() -> None:
    source = SOURCE.read_text(encoding="utf-8")
    line = "        fill_value: float = event.quantity * event.price\n"
    assert source.count(line) == 1
    for name, expected in RECOUNTS.items():
        spoiled = source.replace(line, f"{line}        self.{name}()\n")
        assert callers(spoiled, name) == expected | {"_apply_fill_settlement"}
