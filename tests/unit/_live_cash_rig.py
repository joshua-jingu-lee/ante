"""증권사의 현금을 분수로 따로 센 장부와 실전의 자금을 묶은 틀 (#3971).

``Bank`` 는 증권사의 현금이고 ``CashRig`` 는 #3944의 틀에 잔고의 동기화와 체결의 발행
대기를 더한 것이다. 체결(``Fill``)은 증권사와 봇에 따로 반영된다. 해외의 칸은
``overseas`` 가 가짜 응답을 낀 실제 해외 어댑터를 끼운다.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from ante.account.models import TradingMode
from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import OrderFilledEvent
from ante.trade.fill_applier import FillApplier
from ante.trade.fill_outbox import FillOutbox, FillOutboxPublisher
from ante.trade.order_tracker import OrderTracker
from ante.trade.performance import PerformanceTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.trade.service import TradeService
from ante.treasury import Treasury
from tests.unit._fill_reports import apply_fill
from tests.unit._treasury_amounts_rig import BOT, Rig
from tests.unit.kis_overseas_wallet import Wallet
from tests.unit.kis_overseas_wire import Reply

TOLERANCE = 1e-6
"견줌의 폭. 셈에 드는 금액의 부동소수의 끝자리보다 크고 돈의 단위보다 작다."


@dataclass(frozen=True)
class Fill:
    """체결 하나. ``price`` 와 ``actual`` 은 증권사의, 나머지 둘은 적힌 값이다."""

    order: str
    side: str
    quantity: int
    price: float
    actual: float
    booked: float
    recorded: float
    bot: str = BOT

    @property
    def sign(self) -> int:
        return -1 if self.side == "buy" else 1

    @property
    def paid(self) -> Fraction:
        """증권사의 현금이 움직인 몫."""
        return self._share(self.price, self.actual)

    @property
    def settled(self) -> Fraction:
        """봇의 가용과 예약의 합이 움직인 몫."""
        return self._share(self.booked, self.recorded)

    def _share(self, price: float, cost: float) -> Fraction:
        return self.sign * self.quantity * Fraction(price) - Fraction(cost)


class Bank:
    """증권사의 현금. ``open`` 은 미체결의 매수의 남은 금액이다.

    ``share`` 는 수수료의 몫으로 덜어 보이는 비율, ``early`` 는 미체결의 매수를 미리
    빼는가다. ``answer`` 가 있으면 현금의 답이 그것이고, 예외면 조회가 실패한다.
    ``meanwhile`` 은 현금을 읽은 뒤 답이 돌아오기 전에 한 번 돈다.
    """

    history_proofs = None
    purchasable_probe_symbol = "AAPL"

    def __init__(
        self, cash: float, *, share: Fraction = Fraction(0), early: bool = False
    ) -> None:
        self.cash = Fraction(cash)
        self.share, self.early = share, early
        self.open: dict[str, Fraction] = {}
        self.worth = 0.0
        self.holdings: list[dict[str, Any]] = []
        self.is_paper = False
        self.answer: object = None
        self.meanwhile: Callable[[], Awaitable[None]] | None = None

    @property
    def reported(self) -> Fraction:
        early = sum(self.open.values(), Fraction(0)) if self.early else 0
        return (self.cash - early) * (1 - self.share)

    @property
    def answered(self) -> object:
        return float(self.reported) if self.answer is None else self.answer

    async def get_account_balance(self) -> dict[str, Any]:
        cash = self.answered
        if self.meanwhile is not None:
            meanwhile, self.meanwhile = self.meanwhile, None
            await meanwhile()
        if isinstance(cash, Exception):
            raise cash
        worth = self.worth
        return {
            "cash": float(self.reported) + 12_345.0,
            "cash_d2": cash,
            "total_assets": float(self.reported) + worth,
            "purchase_amount": worth,
            "eval_amount": worth,
            "total_profit_loss": 0.0,
        }

    def backfills_from_holdings(self) -> bool:
        return self.is_paper

    async def get_buyable(self, symbol: str) -> dict[str, float]:
        return {"order_buyable_amount": float(self.reported)}

    async def get_positions(self) -> list[dict[str, Any]]:
        return self.holdings

    async def get_order_history(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return []


class NoHoldings:
    """Ante의 포지션이 없는 이력."""

    async def get_all_positions(self, account_id: str) -> list[Any]:
        return []


class CashRig(Rig):
    """실전의 자금과 증권사의 장부. 동기화는 제품의 한 번을 그대로 부른다."""

    def __init__(
        self, db: Database, bank: Bank, currency: str = "KRW", account: str = "live"
    ) -> None:
        super().__init__(db, TradingMode.LIVE, currency, account)
        self.bank = bank
        self.broker: Any = bank

    async def boot(self) -> Treasury:
        self.bus = EventBus()
        self.outbox = FillOutbox(self.db)
        await self.outbox.initialize()
        self.tracker = OrderTracker(db=self.db, outbox=self.outbox)
        await self.tracker.initialize()
        self.treasury = Treasury(
            db=self.db,
            eventbus=self.bus,
            account_id=self.account,
            currency=self.currency,
            order_tracker=self.tracker,
            trading_mode=self.mode,
        )
        await self.treasury.initialize()
        self.treasury._sync_interval_seconds = 300
        return self.treasury

    async def ready(self, **budgets: float) -> CashRig:
        """첫 동기화와 배정까지 마친 자금."""
        await self.boot()
        await self.sync()
        for bot, amount in budgets.items():
            await self.treasury.allocate(bot, amount)
        return self

    async def sync(self) -> None:
        await self.treasury._do_sync(self.broker, NoHoldings())  # type: ignore[arg-type]

    @property
    def held(self) -> Fraction:
        """모든 봇의 가용과 예약의 합."""
        return sum(
            (
                Fraction(b.available) + Fraction(b.reserved)
                for b in self.treasury.list_budgets()
            ),
            Fraction(0),
        )

    async def order(
        self, name: str, quantity: int, price: float, rate: float, bot: str = BOT
    ) -> bool:
        """지정가 매수의 예약. 증권사에는 그 금액의 미체결이 걸린다."""
        amount = quantity * price * (1 + rate)
        if not await self.treasury.reserve_for_order(bot, name, amount):
            return False
        await self.track(name, float(quantity), bot)
        self.bank.open[name] = quantity * Fraction(price)
        return True

    def bank_sees(self, fill: Fill, left: Fraction = Fraction(0)) -> None:
        """증권사의 현금이 체결을 반영한다. ``left`` 는 그 주문의 남은 금액이다."""
        self.bank.cash += fill.paid
        if fill.order in self.bank.open:
            self.bank.open[fill.order] = left

    def _event(self, fill: Fill, total: int) -> dict[str, Any]:
        return {
            "account_id": self.account,
            "order_id": fill.order,
            "broker_order_id": f"bk-{fill.order}",
            "bot_id": fill.bot,
            "strategy_id": "s1",
            "symbol": "005930",
            "side": fill.side,
            "quantity": float(fill.quantity),
            "price": fill.booked,
            "commission": fill.recorded,
            "order_type": "limit",
            "fill_dedup_key": f"{fill.order}:{total}",
        }

    async def record(self, fill: Fill, total: int) -> None:
        """추적 기록의 누적과 발행 대기의 행을 적는다. 정산은 아직이다."""
        event = self._event(fill, total)
        async with self.db.transaction():
            await self.tracker.record_fill(fill.order, float(total), fill.booked)
            await self.outbox.enqueue(
                fill_dedup_key=event["fill_dedup_key"], payload=event
            )

    async def settle(self, fill: Fill, total: int) -> None:
        """적힌 체결을 발행한다. 자금이 정산하고 발행 대기가 끝난다."""
        event = OrderFilledEvent(**self._event(fill, total))
        await self.bus.publish(event)
        await self.outbox.mark_key_published(event.fill_dedup_key)

    async def polled(self, order: str, total: int, average: float) -> None:
        """폴러가 본 누적과 그 평균을 실제 ``FillApplier`` 와 발행기로 반영한다."""
        applier, _ = await self._applier()
        await apply_fill(
            applier,
            account_id=self.account,
            broker_order_id=f"bk-{order}",
            observed_cumulative=float(total),
            avg_price=average,
            submitted_date="20261227",
        )
        await self._published()

    async def polled_from_holdings(self) -> None:
        """실제 폴러의 한 회. 체결의 조회가 비어 잔고의 증분과 평단으로 메운다."""
        applier, trades = await self._applier()
        poller = FillReconcileScheduler(
            broker=self.broker,
            order_tracker=self.tracker,
            fill_applier=applier,
            account_id=self.account,
            trade_service=trades,
            eventbus=self.bus,
        )
        await poller._poll_and_apply()
        await self._published()

    async def _applier(self) -> tuple[FillApplier, TradeService]:
        positions = PositionHistory(self.db)
        recorder = TradeRecorder(self.db, positions)
        await recorder.initialize()
        await positions.initialize()
        applier = FillApplier(
            db=self.db,
            order_tracker=self.tracker,
            position_history=positions,
            eventbus=self.bus,
            outbox=self.outbox,
        )
        return applier, TradeService(recorder, positions, PerformanceTracker(self.db))

    async def _published(self) -> None:
        publisher = FillOutboxPublisher(outbox=self.outbox, eventbus=self.bus)
        assert await publisher.catch_up_once() == 1

    async def bot_sees(self, fill: Fill, total: int = 0) -> None:
        """봇의 예산이 체결을 반영한다. ``total`` 은 그 주문의 누적 수량이다."""
        total = total or fill.quantity
        await self.record(fill, total)
        await self.settle(fill, total)


def overseas(rig: CashRig) -> Wallet:
    """그 자금의 증권사를 실제 해외 어댑터로 바꾼다. 현금은 같은 장부에서 온다."""
    wallet = Wallet()

    def cash(params: dict[str, str]) -> Reply:
        answer = rig.bank.answered
        if isinstance(answer, Exception):
            return Reply(error=TimeoutError())
        assert isinstance(answer, float)
        output = {**wallet.output, "ovrs_ord_psbl_amt": f"{answer:.4f}"}
        return Reply.of({"rt_cd": "0", "output": output})

    url = next(url for url in wallet.wire.replies if url.endswith("/inquire-psamount"))
    wallet.wire.replies[url] = cash
    rig.broker = wallet.adapter
    return wallet
