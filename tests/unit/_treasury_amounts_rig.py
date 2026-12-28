"""봇 하나의 예산과 예약과 체결을 실제 DB와 ``Treasury`` 로 움직이는 틀 (#3944).

재시작은 같은 DB에 새 버스와 추적기와 ``Treasury`` 를 올리는 것이다.
"""

from __future__ import annotations

import itertools
from typing import Any

from ante.account.models import TradingMode
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import OrderCancelledEvent, OrderFilledEvent
from ante.trade.order_tracker import OrderTracker
from ante.treasury import Treasury

ACCOUNT = "domestic"
BOT = "bot-a"
OTHER = "bot-b"
MODES = (TradingMode.VIRTUAL, TradingMode.LIVE)
FIELDS = ("allocated", "available", "reserved", "spent", "returned")
KRW, USD = ("KRW", 0.00015), ("USD", 0.0025)
"통화와 매수의 수수료율."

type Five = tuple[float, float, float, float, float]


def with_fee(amount: float, rate: float) -> float:
    """제품이 지정가의 예약에 쓰는 꼴의 금액."""
    return amount + amount * rate


class Rig:
    def __init__(
        self,
        db: Database,
        mode: TradingMode = TradingMode.VIRTUAL,
        currency: str = "KRW",
        account: str = ACCOUNT,
    ) -> None:
        self.db = db
        self.account = account
        self.mode = mode
        self.currency = currency
        self.status = ""
        self._orders = itertools.count()

    async def boot(self) -> Treasury:
        self.bus = EventBus()
        self.tracker = OrderTracker(db=self.db)
        await self.tracker.initialize()
        self.treasury = Treasury(
            db=self.db,
            eventbus=self.bus,
            account_id=self.account,
            currency=self.currency,
            order_tracker=self.tracker,
            trading_mode=self.mode,
            bot_status_checker=lambda bot_id: self.status,
        )
        await self.treasury.initialize()
        return self.treasury

    async def open(self, balance: float, allocated: float = 0.0) -> Rig:
        await self.boot()
        await self.treasury.set_account_balance(balance)
        if allocated:
            await self.treasury.allocate(BOT, allocated)
        return self

    async def restart(self) -> None:
        """같은 DB로 다시 띄운다. 봇의 다섯 값과 예약의 항목이 앞과 같다."""
        before = (self.five(), self.treasury.get_reservations(BOT))
        await self.boot()
        assert (self.five(), self.treasury.get_reservations(BOT)) == before

    def five(self, bot: str = BOT) -> Five:
        budget = self.treasury.get_budget(bot)
        assert budget is not None
        return (
            budget.allocated,
            budget.available,
            budget.reserved,
            budget.spent,
            budget.returned,
        )

    @property
    def available(self) -> float:
        return self.five()[1]

    @property
    def reserved(self) -> float:
        return self.five()[2]

    async def row(self, bot: str = BOT) -> Five | None:
        """저장된 다섯 값."""
        row = await self.db.fetch_one(
            "SELECT * FROM bot_budgets WHERE bot_id = ?", (bot,)
        )
        if row is None:
            return None
        return tuple(float(row[name]) for name in FIELDS)  # type: ignore[return-value]

    async def logged(self) -> list[tuple[str, float]]:
        """거래 기록의 종류와 금액."""
        rows = await self.db.fetch_all(
            "SELECT transaction_type, amount FROM treasury_transactions ORDER BY id"
        )
        return [(row["transaction_type"], float(row["amount"])) for row in rows]

    async def state(self) -> tuple[Any, ...]:
        """메모리와 DB의 예산과 예약과 미할당과 거래 기록."""
        rows = [
            [tuple(row) for row in await self.db.fetch_all(sql)]
            for sql in (
                "SELECT bot_id, allocated, available, reserved, spent, returned "
                "FROM bot_budgets ORDER BY bot_id",
                "SELECT order_id, bot_id, remaining FROM treasury_reservations "
                "ORDER BY order_id",
            )
        ]
        memory = [
            (b.bot_id, self.five(b.bot_id), self.treasury.get_reservations(b.bot_id))
            for b in self.treasury.list_budgets()
        ]
        return rows, memory, self.treasury.unallocated, await self.logged()

    async def track(
        self, order: str, quantity: float, bot: str = BOT, side: str = "buy"
    ) -> None:
        await self.tracker.open(
            order_id=order,
            account_id=self.account,
            bot_id=bot,
            strategy_id="s1",
            broker_order_id=f"bk-{order}",
            symbol="005930",
            side=side,
            order_type="limit",
            ordered_qty=quantity,
            submitted_date="2026-12-27",
        )

    async def fill(
        self,
        order: str,
        quantity: float,
        price: float,
        *,
        side: str = "buy",
        commission: float = 0.0,
        total: float | None = None,
        bot: str = BOT,
    ) -> None:
        """체결. ``total`` 이 있으면 추적기에 그 누적으로 적은 뒤에 낸다."""
        if total is not None:
            await self.tracker.record_fill(order, total, price)
        await self.bus.publish(
            OrderFilledEvent(
                account_id=self.account,
                order_id=order,
                broker_order_id=f"bk-{order}",
                bot_id=bot,
                strategy_id="s1",
                symbol="005930",
                side=side,
                quantity=quantity,
                price=price,
                commission=commission,
                order_type="limit",
                fill_dedup_key=f"{order}:{next(self._orders)}",
            )
        )

    async def cancel(self, order: str, bot: str = BOT) -> None:
        await self.bus.publish(
            OrderCancelledEvent(account_id=self.account, order_id=order, bot_id=bot)
        )
