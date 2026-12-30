"""나눠 체결된 주문의 단가를 실제의 길로 태우는 틀 (#3989).

어댑터(국내와 해외), 폴러, 추적기, 반영, 발행기, 자금, 포지션, DB가 실제이고 증권사의
답과 시계만 가짜다. 고치기 전의 표(``fixtures/unit_price_before.json``)는 고치기 전의
소스에서 ``python -m tests.unit._unit_price_rig <낼 파일>`` 로 떴다. 제품을 고칠 때 따라
고치지 않는다.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from fractions import Fraction
from itertools import product
from pathlib import Path
from typing import Any

from ante.account.models import TradingMode
from ante.account.timezone import day_zone
from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.core import clock
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import NotificationEvent, OrderFilledEvent
from ante.trade.fill_applier import FillApplier
from ante.trade.fill_outbox import FillOutbox, FillOutboxPublisher
from ante.trade.order_tracker import OrderTracker
from ante.trade.performance import PerformanceTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.trade.service import TradeService
from ante.treasury import Treasury
from tests.conftest import ManualClock
from tests.unit._exposure_rig import judge
from tests.unit._kis_wire import adapter
from tests.unit._live_cash_rig import Bank, NoHoldings
from tests.unit._snapshot_rig import YESTERDAY, wipe, write
from tests.unit._stop_limit_rig import (
    SYMBOL,
    TEN,
    Desk,
    Exchange,
    Hands,
    Placed,
    signal,
    within,
)
from tests.unit.kis_overseas_orders import Orders, fill_row
from tests.unit.kis_overseas_replies import NEW_YORK

TABLE = Path(__file__).parents[1] / "fixtures" / "unit_price_before.json"
BOT, ODNO, ENTRY = "bot-a", "0000000001", 950.0
"파는 보유의 평단은 체결가의 사이다."
HOME, ABROAD = "국내", "해외"
BUY, SELL = "buy", "sell"
ORDER_PRICE = {BUY: 1200.0, SELL: 800.0}
"지정가는 체결가의 한계다. 매수는 모든 체결가보다 높고 매도는 낮다."
type Row = dict[str, Any]


class HomeSide:
    """국내의 어댑터와 그 주문의 행."""

    currency, symbol, day, exchange, unit = "KRW", SYMBOL, "20261229", "KRX", 1.0

    def __init__(self) -> None:
        self.wire = Exchange()
        self.broker: Any = adapter(self.wire)  # type: ignore[arg-type]
        self.zone = day_zone(None)

    def show(self, side: str, ordered: int, filled: int, amount: float) -> Row:
        row = {
            "ord_dt": self.day,
            "odno": ODNO,
            "orgn_odno": "",
            "pdno": self.symbol,
            "sll_buy_dvsn_cd": "02" if side == BUY else "01",
            "ord_qty": f"{ordered}",
            "tot_ccld_qty": f"{filled}",
            "tot_ccld_amt": repr(amount),
            "ord_unpr": repr(ORDER_PRICE[side]),
        }
        self.wire.orders = {ODNO: Placed(row, float(ordered - filled))}
        return row


class AbroadSide:
    """해외의 어댑터와 그 주문의 행. 달러의 가격은 국내의 0.1873배다."""

    currency, symbol, day, exchange, unit = "USD", "AAPL", "20261228", "US", 0.1873

    def __init__(self) -> None:
        self.wire = Orders()
        self.broker: Any = self.wire.adapter
        self.zone = NEW_YORK

    def show(self, side: str, ordered: int, filled: int, amount: float) -> Row:
        row = fill_row(
            ODNO,
            ordered,
            filled,
            sll_buy_dvsn_cd="02" if side == BUY else "01",
            ft_ccld_amt3=f"{amount:.5f}",
            ft_ccld_unpr3=f"{amount / filled if filled else 0:.8f}",
            ft_ord_unpr3=f"{ORDER_PRICE[side] * self.unit:.8f}",
        )
        self.wire.book = [row]
        return row


SIDES: dict[str, type[HomeSide] | type[AbroadSide]] = {
    HOME: HomeSide,
    ABROAD: AbroadSide,
}


class Till:
    """계좌 하나의 주문 하나. 여러 칸이 한 DB를 계좌로 나눠 쓴다."""

    def __init__(self, db: Database, market: str, account: str) -> None:
        self.db, self.account = db, account
        self.at = SIDES[market]()
        self.bank = Bank(1_000_000.0)
        self.order = f"order-{account}"
        self.events: list[OrderFilledEvent] = []
        self.notices: list[NotificationEvent] = []

    async def boot(self) -> None:
        """같은 DB와 증권사 위에 새 서비스를 올린다."""
        self.bus = EventBus()
        self.bus.subscribe(OrderFilledEvent, self.events.append, priority=0)
        self.bus.subscribe(NotificationEvent, self.notices.append, priority=0)
        self.outbox = FillOutbox(self.db)
        await self.outbox.initialize()
        self.tracker = OrderTracker(
            self.db, outbox=self.outbox, day_zone=lambda _: self.at.zone
        )
        await self.tracker.initialize()
        self.positions = PositionHistory(self.db)
        await self.positions.initialize()
        recorder = TradeRecorder(self.db, self.positions)
        await recorder.initialize()
        self.treasury = Treasury(
            db=self.db,
            eventbus=self.bus,
            account_id=self.account,
            currency=self.at.currency,
            order_tracker=self.tracker,
            trading_mode=TradingMode.LIVE,
        )
        await self.treasury.initialize()
        self.applier = FillApplier(
            db=self.db,
            order_tracker=self.tracker,
            position_history=self.positions,
            eventbus=self.bus,
            outbox=self.outbox,
        )
        self.publisher = FillOutboxPublisher(outbox=self.outbox, eventbus=self.bus)
        self.trades = TradeService(
            recorder, self.positions, PerformanceTracker(self.db)
        )
        self.poller = FillReconcileScheduler(
            broker=self.at.broker,
            order_tracker=self.tracker,
            fill_applier=self.applier,
            account_id=self.account,
            trade_service=self.trades,
            eventbus=self.bus,
        )

    async def sync(self) -> None:
        await self.treasury._do_sync(self.bank, NoHoldings())  # type: ignore[arg-type]

    async def place(self, side: str, kind: str, quantity: int) -> None:
        """예산을 배정하고 주문 하나를 낸 뒤의 모습. 매도면 그만큼 보유한다."""
        await self.boot()
        await self.sync()
        await self.treasury.allocate(BOT, 500_000.0)
        price = ORDER_PRICE[side] * self.at.unit
        if side == BUY:
            assert await self.treasury.reserve_for_order(
                BOT, self.order, quantity * price
            )
        else:
            await self.positions.force_update(
                BOT,
                self.at.symbol,
                float(quantity),
                ENTRY * self.at.unit,
                account_id=self.account,
            )
        await self.tracker.open(
            order_id=self.order,
            account_id=self.account,
            bot_id=BOT,
            strategy_id="s1",
            broker_order_id=ODNO,
            symbol=self.at.symbol,
            side=side,
            order_type=kind,
            ordered_qty=float(quantity),
            submitted_date=self.at.day,
            order_price=None if kind == "market" else price,
            exchange=self.at.exchange,
        )

    async def poll(self) -> None:
        self.at.broker.token_expires_at = clock.now(TEN.tzinfo).replace(year=2100)
        await self.poller._poll_and_apply()
        await self.publisher.catch_up_once()

    async def money(self) -> list[float]:
        """가용과 예약과 보유의 수량."""
        held = await self.held()
        budget = self.treasury.get_budget(BOT)
        assert budget is not None
        return [budget.available, budget.reserved, held["quantity"]]

    async def held(self) -> Row:
        return await self.positions.get_current(
            BOT, self.at.symbol, account_id=self.account
        )

    async def fills(self) -> list[list[float]]:
        """거래마다의 수량과 단가."""
        rows = await self.db.fetch_all(
            "SELECT quantity, price FROM trades WHERE account_id = ? ORDER BY rowid",
            (self.account,),
        )
        return [[row["quantity"], row["price"]] for row in rows]

    async def seen(self) -> Row:
        """그 주문의 저장된 값과 이벤트와, 동기화 뒤의 미할당."""
        held = await self.held()
        budget = self.treasury.get_budget(BOT)
        record = await self.tracker.get(self.order)
        assert budget is not None
        await self.sync()
        return {
            "trades": await self.fills(),
            "events": [[e.quantity, e.price] for e in self.events],
            "five": [
                budget.allocated,
                budget.available,
                budget.reserved,
                budget.spent,
                budget.returned,
            ],
            "held": [
                held["quantity"],
                held["avg_entry_price"],
                held["realized_pnl"],
            ],
            "tracked": None
            if record is None
            else [record.recorded_filled_qty, record.avg_fill_price, record.status],
            "unallocated": self.treasury.unallocated,
        }


@asynccontextmanager
async def ledger(path: Path) -> AsyncIterator[Database]:
    """시계가 멈춘 채로 쓰는 DB 하나. 나올 때 닫는다."""
    with clock.use_clock(ManualClock(TEN)):
        db = Database(str(path))
        await db.connect()
        try:
            yield db
        finally:
            await db.close()


# ── 온전한 관측의 표 ──

SHAPES: dict[str, tuple[float, ...]] = {
    "뒤가 비싸다": (900.0, 1000.0, 1100.0),
    "뒤가 싸다": (1100.0, 1000.0, 900.0),
    "같다": (995.0, 995.0, 995.0),
    "오르내린다": (900.0, 1100.0, 1000.0),
    "둘, 뒤가 비싸다": (900.0, 1000.0),
    "둘, 뒤가 싸다": (1000.0, 900.0),
    "둘, 같다": (995.0, 995.0),
}
GROUPS = {3: ((1, 1, 1), (1, 2), (2, 1), (3,)), 2: ((1, 1), (2,))}


@dataclass(frozen=True)
class Whole:
    """온전한 관측만 온 주문 하나. ``groups`` 는 폴마다 늘어난 주식의 수다."""

    market: str
    side: str
    shape: str
    groups: tuple[int, ...]
    rebooted: bool
    again: bool

    @property
    def name(self) -> str:
        cut = "+".join(map(str, self.groups))
        marks = f"{'재기동' * self.rebooted}/{'다시 보냄' * self.again}"
        return f"{self.market}/{self.side}/{self.shape}/{cut}/{marks}"

    @property
    def prices(self) -> list[Fraction]:
        """주식마다의 체결가."""
        unit = Fraction(str(SIDES[self.market].unit))
        return [Fraction(price) * unit for price in SHAPES[self.shape]]

    @property
    def lots(self) -> list[tuple[int, Fraction]]:
        """폴마다 늘어난 수량과 그 실제의 금액. 손으로 셈한 값의 바탕이다."""
        left, made = list(self.prices), []
        for count in self.groups:
            made.append((count, sum(left[:count], Fraction(0))))
            left = left[count:]
        return made


WHOLES = tuple(
    Whole(market, side, shape, groups, rebooted, again)
    for market, side, shape, rebooted, again in product(
        SIDES, (BUY, SELL), SHAPES, (False, True), (False, True)
    )
    for groups in GROUPS[len(SHAPES[shape])]
)


async def run_whole(db: Database, number: int, cell: Whole) -> Row:
    till = Till(db, cell.market, f"whole-{number}")
    total = sum(cell.groups)
    await till.place(cell.side, "limit", total)
    filled, amount = 0, Fraction(0)
    for count, paid in cell.lots:
        filled, amount = filled + count, amount + paid
        till.bank.cash += paid if cell.side == SELL else -paid
        till.at.show(cell.side, total, filled, float(amount))
        await till.poll()
        if cell.again:
            await till.bus.publish(till.events[-1])
            till.events.pop()
        if cell.rebooted:
            await till.boot()
    return await till.seen()


# ── 온전하지 않은 관측의 표 ──

KNOWN, BLANK, STALE, PART = "온전", "빔", "그대로", "일부"
SEEN = (KNOWN, BLANK, STALE, PART)
"""관측의 금액. ``그대로`` 는 누적 수량만 늘고 금액은 앞의 관측의 것이고, ``일부`` 는
늘어난 금액의 절반만 왔다."""


@dataclass(frozen=True)
class Broken:
    """1주씩 세 번 체결된 국내의 주문. 관측마다 금액이 온 꼴이 다르다."""

    side: str
    kind: str
    shape: str
    seen: tuple[str, ...]

    @property
    def name(self) -> str:
        return f"{self.side}/{self.kind}/{self.shape}/{'+'.join(self.seen)}"

    @property
    def shown(self) -> list[tuple[int, float | None]]:
        """폴마다의 누적 수량과 온 누적 금액."""
        made: list[tuple[int, float | None]] = []
        true = last = 0.0
        for count, (price, how) in enumerate(
            zip(SHAPES[self.shape], self.seen, strict=True), 1
        ):
            true += price
            if how == KNOWN:
                last = true
            elif how == PART:
                last += (true - last) / 2
            made.append((count, None if how == BLANK else last))
        return made


BROKENS = tuple(
    Broken(side, kind, shape, seen)
    for side, kind, shape in product(
        (BUY, SELL), ("limit", "market"), ("뒤가 비싸다", "뒤가 싸다", "같다")
    )
    for seen in product(SEEN, repeat=3)
)


async def run_broken(db: Database, number: int, cell: Broken) -> Row:
    till = Till(db, HOME, f"broken-{number}")
    await till.place(cell.side, cell.kind, 3)
    after = []
    for filled, amount in cell.shown:
        row = till.at.show(cell.side, 3, filled, amount or 0.0)
        if amount is None:
            row["tot_ccld_amt"] = ""
        await till.poll()
        after.append(await till.money())
    return {
        "trades": await till.fills(),
        "after": after,
        "pnl": (await till.held())["realized_pnl"],
    }


# ── 룰의 판정의 표 ──

SOLD, BOUGHT, SPENT = "일일 손실", "미실현 손실", "예산"
PAIRS = {
    SOLD: ((990.0, 970.0), (970.0, 990.0), (980.0, 980.0)),
    BOUGHT: ((1100.0, 1300.0), (1300.0, 1100.0), (1200.0, 1200.0)),
    SPENT: ((900.0, 1000.0), (1000.0, 900.0), (950.0, 950.0)),
}
"1주씩 두 번의 체결가. 셋째는 가격이 같다."
ASSET, ALLOCATED, QUOTE = 1000.0, 1_000_000.0, 1000.0
STEPS = (-60.0, -30.0, -10.0, 0.0, 10.0, 30.0, 60.0)
"실제의 금액에서 잰 한도의 거리(원)."


def exactly(kind: str, pair: tuple[float, float]) -> float:
    """실제의 금액으로 손으로 셈한 손실이나 지출."""
    paid = sum(pair)
    return {SOLD: 2 * QUOTE - paid, BOUGHT: paid - 2 * QUOTE, SPENT: paid}[kind]


async def _filled(at: Desk, side: str, pair: tuple[float, float]) -> None:
    await at.give(signal("limit", side=side, quantity=2.0))
    for price in pair:
        at.exchange.fill(1.0, price)
        await at.poll()


async def run_rules(path: Path, kind: str, pair: tuple[float, float]) -> list[bool]:
    """한도를 실제의 값의 앞뒤로 옮기며 받은 판정. 참이면 통과다.

    보는 것은 단가이고 견주는 표가 수수료를 적기 전의 것이라 ``fees`` 를 끈다(#3962).
    """
    from ante.rule.global_rules import DailyLossLimitRule
    from ante.rule.strategy_rules import UnrealizedLossLimitRule

    hands = Hands(path)
    hands.fees = False
    with clock.use_clock(hands.clock):
        try:
            desk = await hands.boot()
            engine: Any = desk.engine
            if kind == SOLD:
                await desk.hold()
                await wipe(desk)
                await write(desk, YESTERDAY, total_asset=ASSET)
            await _filled(desk, SELL if kind == SOLD else BUY, pair)
            desk.treasury._sync_interval_seconds = 300
            desk.treasury._record_synced_price(SYMBOL, QUOTE)
            true, passed = exactly(kind, pair), []
            for step in STEPS:
                engine.clear_rules()
                if kind == SPENT:
                    name = f"next-{step}"
                    want = ALLOCATED - true - step
                    passed.append(
                        await desk.treasury.reserve_for_order(BOT, name, want)
                    )
                    if passed[-1]:
                        await desk.treasury.release_reservation(BOT, name)
                    continue
                if kind == SOLD:
                    engine.add_account_rule(
                        DailyLossLimitRule(
                            "loss",
                            {
                                "type": "daily_loss_limit",
                                "max_daily_loss_percent": (true + step) / ASSET,
                            },
                        )
                    )
                else:
                    engine.add_strategy_rule(
                        "s1",
                        UnrealizedLossLimitRule(
                            "unrealized",
                            {
                                "type": "unrealized_loss_limit",
                                "max_unrealized_loss_percent": (true + step)
                                / ALLOCATED,
                            },
                        ),
                    )
                passed.append((await judge(desk)).passed)
            return passed
        finally:
            for opened in reversed(hands.opened):
                if opened.db._writer is not None:
                    await within(opened.shut())


# ── 가상 체결 ──


async def run_virtual(db: Database, number: int, side: str) -> Row:
    """가상 체결 하나의 저장된 값과 이벤트. 추적을 지나지 않는 길이다."""
    till = Till(db, HOME, f"virtual-{number}")
    await till.place(side, "limit", 3)
    await till.db.execute("DELETE FROM order_tracker WHERE order_id = ?", (till.order,))
    await till.applier.apply_direct_fill(
        account_id=till.account,
        order_id=till.order,
        bot_id=BOT,
        strategy_id="s1",
        symbol=SYMBOL,
        side=side,
        quantity=3.0,
        price=995.0,
        commission=0.45,
        order_type="limit",
        exchange="KRX",
        timestamp=clock.now(TEN.tzinfo),
    )
    await till.publisher.catch_up_once()
    return await till.seen()


# ── 표 ──


async def wholes(db: Database) -> dict[str, Row]:
    return {c.name: await run_whole(db, n, c) for n, c in enumerate(WHOLES)}


async def brokens(db: Database, cells: Sequence[Broken] = BROKENS) -> dict[str, Row]:
    return {c.name: await run_broken(db, n, c) for n, c in enumerate(cells)}


async def rules(path: Path) -> dict[str, list[bool]]:
    return {
        f"{kind}/{pair[0]:g}+{pair[1]:g}": await run_rules(
            path / f"{kind}-{number}.db", kind, pair
        )
        for kind, pairs in PAIRS.items()
        for number, pair in enumerate(pairs)
    }


async def virtuals(db: Database) -> dict[str, Row]:
    return {side: await run_virtual(db, n, side) for n, side in enumerate((BUY, SELL))}


def _lines(rows: Iterable[tuple[str, Any]]) -> str:
    """칸마다 한 줄."""
    return ",\n".join(
        f"  {json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}"
        for k, v in rows
    )


async def _main(target: Path) -> None:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder)
        async with ledger(path / "cells.db") as db:
            table: dict[str, dict[str, Any]] = {
                "whole": await wholes(db),
                "broken": await brokens(db),
                "virtual": await virtuals(db),
            }
        table["rules"] = await rules(path)
    parts = [f' "{name}": {{\n{_lines(t.items())}\n }}' for name, t in table.items()]
    target.write_text("{\n" + ",\n".join(parts) + "\n}\n")


if __name__ == "__main__":
    asyncio.run(_main(Path(sys.argv[1])))
