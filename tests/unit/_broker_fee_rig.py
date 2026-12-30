"""증권사를 거친 체결의 수수료를 실제의 서비스로 태우는 틀 (#3962).

계좌 서비스, 자금 관리, 추적기, 반영, 발행기, 포지션, DB가 실제이고 증권사의 현금과
시계만 가짜다. 고치기 전의 표(``fixtures/broker_fill_fees_before.json``)는 고치기 전의
소스에서 ``python -m tests.unit._broker_fee_rig <낼 파일>`` 로 떴다. 제품을 고칠 때 따라
고치지 않는다. 칸마다의 값은 ``digests`` 다.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from functools import partial
from itertools import product
from pathlib import Path
from typing import Any

from ante.account.models import Account, TradingMode
from ante.account.presets import BROKER_PRESETS, VIRTUAL_ONLY_BROKER_TYPES
from ante.account.service import AccountService
from ante.account.timezone import day_zone_of
from ante.core import clock
from ante.core.database import Database
from ante.core.fill_report import FillReport, PriceBasis, UnfitFill
from ante.eventbus import EventBus
from ante.eventbus.events import (
    OrderCancelledEvent,
    OrderFilledEvent,
    OrderValidatedEvent,
)
from ante.main import _account_fees
from ante.trade.fill_applier import FillApplier
from ante.trade.fill_outbox import FillOutbox, FillOutboxPublisher
from ante.trade.order_tracker import OrderTracker
from ante.trade.performance import PerformanceTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.treasury.manager import TreasuryManager
from tests.conftest import ManualClock
from tests.unit._live_cash_rig import Bank, NoHoldings
from tests.unit._virtual_fee_rig import ready

TABLE = Path(__file__).parents[1] / "fixtures" / "broker_fill_fees_before.json"
NOON = datetime.fromisoformat("2026-12-29T12:00:00+09:00")
BUY, SELL = "buy", "sell"
FUNDS, CASH = 5_000_000.0, 100_000_000.0
QUANTITY = 10.0
FIVE = ("allocated", "available", "reserved", "spent", "returned")
FREE = ("0", "0")
RATED = {"KRW": ("0.00015", "0.00195"), "USD": ("0.0025", "0.0025206")}
"통화마다의 매수와 매도의 요율. 두 방향이 다르다."
type Row = dict[str, Any]


@dataclass(frozen=True)
class Kind:
    """증권사 타입과 거래 모드."""

    broker: str
    mode: TradingMode

    @property
    def name(self) -> str:
        return f"{self.broker}/{self.mode.value}"

    @property
    def dollars(self) -> bool:
        return BROKER_PRESETS[self.broker].currency == "USD"

    @property
    def rates(self) -> tuple[str, str]:
        return RATED[BROKER_PRESETS[self.broker].currency]

    @property
    def price(self) -> float:
        """주문의 가격."""
        return 210.37 if self.dollars else 70_000.0


KINDS = tuple(
    Kind(broker, mode)
    for broker, mode in product(BROKER_PRESETS, TradingMode)
    if not (mode is TradingMode.LIVE and broker in VIRTUAL_ONLY_BROKER_TYPES)
)
"등록된 모든 타입과, 그 타입이 받는 거래 모드."


class Shop:
    """계좌 하나와 그 주문 하나. 여러 칸이 한 DB를 계좌로 나눠 쓴다.

    ``wired`` 가 거짓이면 반영에 요율의 함수를 주지 않는다. ``boxed`` 가 거짓이면 발행
    대기 없이 바로 발행한다.
    """

    def __init__(
        self,
        db: Database,
        kind: Kind,
        name: str,
        rates: tuple[str, str],
        *,
        wired: bool = True,
        boxed: bool = True,
        cash: float = CASH,
    ) -> None:
        self.db, self.kind, self.account_id = db, kind, name
        self.wired, self.boxed = wired, boxed
        self.rates = rates
        self.bot, self.order = f"bot-{name}", f"order-{name}"
        self.symbol = "AAPL" if kind.dollars else "005930"
        self.bank = Bank(cash)
        self.events: list[OrderFilledEvent] = []

    # ── 띄움 ──

    async def open(self) -> Shop:
        """계좌를 저장하고 띄운 뒤 예산을 배정한다."""
        preset = BROKER_PRESETS[self.kind.broker]
        accounts = self._accounts()
        await accounts.initialize()
        await accounts.create(
            Account(
                account_id=self.account_id,
                name=self.account_id,
                exchange=preset.exchange,
                currency=preset.currency,
                timezone=preset.timezone,
                trading_mode=self.kind.mode,
                broker_type=self.kind.broker,
                credentials=dict.fromkeys(preset.required_credentials, "fake"),
                buy_commission_rate=Decimal(self.rates[0]),
                sell_commission_rate=Decimal(self.rates[1]),
                market_order_reserve_buffer_rate=(
                    preset.market_order_reserve_buffer_rate
                ),
            )
        )
        await self.boot()
        await self.treasury.set_account_balance(CASH)
        await self.treasury.allocate(self.bot, FUNDS)
        return self

    def _accounts(self) -> AccountService:
        self.bus = EventBus()
        self.accounts = AccountService(self.db, self.bus)
        return self.accounts

    async def boot(self) -> None:
        """같은 DB에 새 서비스를 올린다."""
        await self._accounts().initialize()
        self.account = await self.accounts.get(self.account_id)
        self.zone = day_zone_of(self.account.broker_type, self.account.timezone)
        self.bus.subscribe(OrderFilledEvent, self._hear, priority=0)
        self.outbox = FillOutbox(self.db) if self.boxed else None
        self.tracker = OrderTracker(
            self.db, outbox=self.outbox, day_zone=lambda _: self.zone
        )
        self.positions = PositionHistory(self.db)
        self.recorder = TradeRecorder(self.db, self.positions)
        for part in (self.tracker, self.positions, self.recorder, self.outbox):
            if part is not None:
                await part.initialize()
        self.performance = PerformanceTracker(self.db)
        wiring: Any = {}
        if self.wired:
            wiring = {"fees": partial(_account_fees, self.accounts)}
        self.applier = FillApplier(
            db=self.db,
            order_tracker=self.tracker,
            position_history=self.positions,
            eventbus=self.bus,
            outbox=self.outbox,
            market=self.accounts.market,
            **wiring,
        )
        manager = TreasuryManager(
            self.db,
            self.bus,
            order_tracker=self.tracker,
            runtime_readiness=ready(self.account),
        )
        self.treasury = await manager.create_treasury(self.account)
        manager.set_order_reserve_price_resolver(self.account_id, self._quote)

    async def _quote(self, symbol: str) -> float:
        return self.kind.price

    def _hear(self, event: OrderFilledEvent) -> None:
        if event.account_id == self.account_id:
            self.events.append(event)

    # ── 주문 ──

    async def place(
        self,
        side: str,
        kind: str = "limit",
        quantity: float = QUANTITY,
        price: float = 0.0,
        *,
        tag: str = "",
        symbol: str = "",
    ) -> None:
        """규칙을 지난 주문 하나를 예약하고 추적에 넣는다.

        ``tag`` 가 없으면 이 계좌의 하나뿐인 주문이고, 매도면 그만큼 보유하게 둔다.
        """
        price = price or self.kind.price
        if tag:
            self.order = f"order-{self.account_id}-{tag}"
        self.symbol = symbol or self.symbol
        self.limit = None if kind == "market" else price
        stop = price if kind == "stop_limit" else None
        if side == SELL and not tag:
            await self.positions.force_update(
                self.bot, self.symbol, quantity, price, account_id=self.account_id
            )
        given: Row = {
            "order_id": self.order,
            "account_id": self.account_id,
            "bot_id": self.bot,
            "strategy_id": "s1",
            "symbol": self.symbol,
            "side": side,
            "order_type": kind,
            "exchange": self.account.exchange,
            "stop_price": stop,
        }
        await self.bus.publish(
            OrderValidatedEvent(**given, quantity=quantity, price=self.limit)
        )
        assert (self.order in self.treasury.get_reservations(self.bot)) is (side == BUY)
        self.day = clock.now(self.zone).strftime("%Y%m%d")
        await self.tracker.open(
            **given,
            broker_order_id=f"1-{self.order}",
            ordered_qty=quantity,
            order_price=self.limit,
            submitted_date=self.day,
        )

    async def fill(
        self,
        cumulative: float,
        average: float,
        *,
        number: int = 1,
        published: bool = True,
        **known: Any,
    ) -> float:
        """증권사의 통보 하나를 반영한다. 반영한 수량을 준다."""
        numbers = [f"{n}-{self.order}" for n in range(number, 0, -1)]
        report = FillReport(
            number=numbers[0],
            date=self.day,
            cumulative=cumulative,
            price=average,
            chain=numbers,
            **{"basis": PriceBasis.FILLED, **known},
        )
        delta = await self.applier.apply_cumulative(
            account_id=self.account_id, report=report, frees=True
        )
        if published:
            await self.publish()
        return delta

    async def publish(self) -> None:
        if self.outbox is not None:
            publisher = FillOutboxPublisher(outbox=self.outbox, eventbus=self.bus)
            await publisher.catch_up_once()

    async def again(self) -> None:
        """마지막 이벤트를 한 번 더 발행한다."""
        await self.bus.publish(self.events[-1])
        self.events.pop()

    async def cancel(self) -> None:
        """남은 수량이 취소된다."""
        await self.tracker.mark_terminal(self.order, "cancelled")
        await self.bus.publish(
            OrderCancelledEvent(
                order_id=self.order,
                account_id=self.account_id,
                bot_id=self.bot,
                strategy_id="s1",
                symbol=self.symbol,
            )
        )

    async def hold(self) -> None:
        """그 주문의 통보를 보류한다."""
        record = await self.tracker.get(self.order)
        assert record is not None
        self.tracker.hold_fill(
            record, UnfitFill(record.broker_order_id, self.day, "가짜", True)
        )

    async def sync(self) -> None:
        await self.treasury._do_sync(self.bank, NoHoldings())  # type: ignore[arg-type]

    async def store_rates(self, buy: float, sell: float) -> None:
        """저장된 두 율을 검사 없이 고치고 다시 띄운다."""
        await self.db.execute(
            "UPDATE accounts SET buy_commission_rate = ?, sell_commission_rate = ? "
            "WHERE account_id = ?",
            (buy, sell, self.account_id),
        )
        await self.boot()

    # ── 봄 ──

    async def commissions(self) -> list[float]:
        return [row["commission"] for row in await self.trades()]

    async def trades(self) -> list[Row]:
        rows: list[Row] = await self.db.fetch_all(
            "SELECT * FROM trades WHERE account_id = ? ORDER BY rowid",
            (self.account_id,),
        )
        return rows

    async def payloads(self) -> list[str]:
        """이 주문의 발행 대기의 글."""
        if self.outbox is None:
            return []
        rows = await self.db.fetch_all(
            "SELECT payload FROM fill_outbox WHERE fill_dedup_key LIKE ? ORDER BY id",
            (f"{self.order}:%",),
        )
        return [row["payload"] for row in rows]

    def five(self) -> dict[str, float]:
        budget = self.treasury.get_budget(self.bot)
        assert budget is not None
        return {name: getattr(budget, name) for name in FIVE}

    async def realized(self) -> float:
        """당일 실현 손익. 일일 손실 한도의 분자다."""
        start = clock.now(self.zone).replace(hour=0, minute=0, second=0)
        end = start.replace(hour=23, minute=59, second=59)
        pnl: float = await self.performance.get_realized_pnl(
            account_id=self.account_id, start=start, end=end
        )
        return pnl

    async def seen(self) -> Row:
        """저장된 것과 이벤트의 전부. 식별자와 시각은 뺀다."""

        async def rows(sql: str) -> list[Row]:
            found = await self.db.fetch_all(sql, (self.account_id,))
            drop = {"trade_id", "id", "last_updated", "updated_at", "created_at"}
            return [
                {k: v for k, v in row.items() if k not in drop and "time" not in k}
                for row in found
            ]

        shown = [
            {
                name: getattr(event, name)
                for name in event.__dataclass_fields__
                if name not in ("event_id", "timestamp")
            }
            for event in self.events
        ]
        budgets = await rows("SELECT * FROM bot_budgets WHERE account_id = ?")
        where = "WHERE account_id = ? ORDER BY rowid"
        found = {
            "거래": await rows(f"SELECT * FROM trades {where}"),
            "포지션": await rows(f"SELECT * FROM positions {where}"),
            "이력": await rows(f"SELECT * FROM position_history {where}"),
            "예산": budgets,
            "메모리의 예산": self.five(),
            "예약": await rows(f"SELECT * FROM treasury_reservations {where}"),
            "자금 기록": await rows(f"SELECT * FROM treasury_transactions {where}"),
            "발행 대기": await self.payloads(),
            "이벤트": shown,
            "당일 실현 손익": await self.realized(),
        }
        if self.kind.mode is TradingMode.LIVE:
            await self.sync()
        return {**found, "미할당": self.treasury.unallocated}


def nameless(seen: Row, name: str) -> str:
    """계좌의 이름을 지운 글."""
    return json.dumps(seen, ensure_ascii=False, default=str).replace(name, "계좌")


def digests(made: dict[str, Row]) -> dict[str, str]:
    """칸마다의 요약."""
    return {
        name: hashlib.sha256(json.dumps(row, ensure_ascii=False).encode()).hexdigest()[
            :20
        ]
        for name, row in made.items()
    }


@asynccontextmanager
async def ledger(path: Path) -> AsyncIterator[Database]:
    """시계가 멈춘 채로 쓰는 DB 하나. 나올 때 닫는다."""
    with clock.use_clock(ManualClock(NOON)):
        db = Database(str(path))
        await db.connect()
        try:
            yield db
        finally:
            await db.close()


# ── 체결이 오는 꼴 ──


async def _whole(shop: Shop, price: float) -> None:
    await shop.fill(10.0, price)


async def _split(shop: Shop, price: float) -> None:
    """단가가 다른 셋. 누적의 평균으로 온다."""
    await shop.fill(3.0, price)
    await shop.fill(5.0, price * 0.99)
    await shop.fill(10.0, price * 0.98)


async def _repeated(shop: Shop, price: float) -> None:
    """같은 관측과 같은 이벤트가 되풀이된다."""
    for total in (3.0, 10.0):
        await shop.fill(total, price)
        assert await shop.fill(total, price) == 0.0
        await shop.again()


async def _part(shop: Shop, price: float) -> None:
    await shop.fill(3.0, price)


async def _part_cancelled(shop: Shop, price: float) -> None:
    await shop.fill(3.0, price)
    await shop.cancel()


async def _late(shop: Shop, price: float) -> None:
    """취소의 뒤에 온 체결."""
    await _part_cancelled(shop, price)
    await shop.fill(10.0, price)


async def _rebooted(shop: Shop, price: float) -> None:
    """저장과 발행의 사이에 다시 띄운다."""
    await shop.fill(3.0, price)
    await shop.fill(10.0, price, published=False)
    await shop.boot()
    await shop.publish()


async def _held(shop: Shop, price: float) -> None:
    """보류됐다 온전한 통보에 풀린다."""
    await shop.hold()
    await shop.fill(10.0, price)


async def _held_rebooted(shop: Shop, price: float) -> None:
    await shop.fill(3.0, price)
    await shop.hold()
    await shop.boot()
    await shop.fill(10.0, price)


async def _revised(shop: Shop, price: float) -> None:
    """정정으로 새 번호가 나머지를 체결한다."""
    await shop.fill(3.0, price)
    await shop.fill(7.0, price * 0.99, number=2)


async def _filled_in(shop: Shop, price: float) -> None:
    """주문가로 메운 뒤 온전한 누적이 온다."""
    await shop.fill(3.0, shop.limit or price, basis=PriceBasis.ORDERED)
    await shop.fill(10.0, price * 0.995)


SHAPES: dict[str, Callable[[Shop, float], Any]] = {
    "전량": _whole,
    "셋으로 나뉨": _split,
    "되풀이": _repeated,
    "일부": _part,
    "일부 뒤 취소": _part_cancelled,
    "취소 뒤 늦은 체결": _late,
    "발행 앞의 재기동": _rebooted,
    "보류 뒤 풀림": _held,
    "보류와 재기동 뒤 풀림": _held_rebooted,
    "정정": _revised,
    "메움": _filled_in,
}
SHAPES_OF = {
    "limit": tuple(SHAPES),
    "market": tuple(name for name in SHAPES if name not in ("정정", "메움")),
    "stop_limit": ("전량", "셋으로 나뉨"),
}
"주문 유형마다의 꼴. 정정과 주문가의 메움은 지정가의 것이다."


@dataclass(frozen=True)
class Cell:
    """타입과 모드, 방향, 주문 유형, 체결이 오는 꼴."""

    kind: Kind
    side: str
    order: str
    shape: str

    @property
    def name(self) -> str:
        return f"{self.kind.name}/{self.side}/{self.order}/{self.shape}"

    async def run(self, db: Database, name: str, **options: Any) -> Shop:
        shop = await Shop(db, self.kind, name, **options).open()
        await shop.place(self.side, self.order)
        await SHAPES[self.shape](shop, self.kind.price * 0.999)
        return shop


CELLS = tuple(
    Cell(kind, side, order, shape)
    for kind, side, order in product(KINDS, (BUY, SELL), SHAPES_OF)
    for shape in SHAPES_OF[order]
)
OWN = tuple(
    cell
    for cell in CELLS
    if cell.kind.mode is TradingMode.LIVE
    or cell.kind.broker in VIRTUAL_ONLY_BROKER_TYPES
)
"요율이 있는 표의 칸. 타입마다 하나씩이고, 실전 모드를 받는 타입은 실전 모드다."


async def table(db: Database, *, rated: bool, wired: bool) -> dict[str, Row]:
    """칸마다 저장된 것과 이벤트의 전부. 요율이 0이면 모든 칸, 있으면 ``OWN`` 이다."""
    made = {}
    for at, cell in enumerate(OWN if rated else CELLS):
        name = f"{'rated' if rated else 'free'}-{'on' if wired else 'off'}-{at}"
        rates = cell.kind.rates if rated else FREE
        shop = await cell.run(db, name, rates=rates, wired=wired)
        made[cell.name] = json.loads(nameless(await shop.seen(), name))
    return made


async def _main(target: Path) -> None:
    with tempfile.TemporaryDirectory() as folder:
        async with ledger(Path(folder) / "cells.db") as db:
            made = {
                "요율 0": digests(await table(db, rated=False, wired=False)),
                "요율 있음": digests(await table(db, rated=True, wired=False)),
            }
    target.write_text(json.dumps(made, ensure_ascii=False, indent=1) + "\n")


if __name__ == "__main__":
    asyncio.run(_main(Path(sys.argv[1])))
