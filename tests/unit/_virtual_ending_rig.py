"""가상 실행기의 처리기의 끝을 실제 조립 위에서 세는 틀 (#3905).

봇, 자금, 게이트웨이, 실행기, 체결의 기록과 발행 대기 표, 거래 기록과 이벤트 버스가
실제이고 시세와 증권사만 가짜다. 승인된 주문을 버스에 바로 낸다. 칸마다 주문의 ID가
다르고(체결의 키는 한 번만 정산된다) 글에는 ID 대신 ``<주문>`` 을 적는다.

예외와 취소를 넣는 두 방법은 ``_ending_rig`` 의 것이다. ``Marks`` 는 실행기나 기록의
소스의 호출마다 단 표지이고, ``Cuts`` 는 실행기의 처리기가 기다리는 자리다.
"""

from __future__ import annotations

import asyncio
import types
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import ante.bot.providers.virtual as virtual_module
import ante.trade.fill_applier as applier_module
from ante.account.models import AccountStatus, TradingMode
from ante.core import clock
from ante.eventbus.events import (
    Event,
    NotificationEvent,
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderSubmittedEvent,
)
from ante.gateway.rate_limiter import RateLimitConfig
from tests.conftest import ManualClock
from tests.unit._budget_overlap_rig import ACCOUNT, BOT, SYMBOL, VIRTUAL, Stack, within
from tests.unit._ending_rig import Cuts, InjectedError, _Accounts
from tests.unit._readiness_gate_helpers import not_ready_registry, ready_registry
from tests.unit._rule_verdict_rig import Marks, _rendered, marked_module
from tests.unit._stop_limit_rig import Script

EXECUTOR = Path(virtual_module.__file__)
RECORDER = Path(applier_module.__file__)
PRICE = 100.0
HELD = 100_000.0
"미리 사 두는 수량. 매도의 칸이 하나씩 판다."
COST = PRICE * 1.00015
KINDS = ("limit", "market")
SIDES = ("buy", "sell")
ENDS = (OrderFilledEvent, OrderFailedEvent, OrderSubmittedEvent)


@dataclass(frozen=True)
class Seen:
    """주문 하나를 내고 재전달까지 돌린 뒤 관측한 것."""

    order_id: str
    events: list[Event]
    updates: list[dict[str, Any]]
    rows: list[str]
    reserved: float
    available: float
    held: float
    left: int
    sent: int
    cancelled: bool
    problems: list[str]

    @property
    def fills(self) -> set[str]:
        """체결의 키. 같은 키의 재전달은 같은 끝이다."""
        return {
            e.fill_dedup_key or str(e.event_id)
            for e in self.events
            if isinstance(e, OrderFilledEvent)
        }

    @property
    def failures(self) -> list[OrderFailedEvent]:
        return [e for e in self.events if isinstance(e, OrderFailedEvent)]

    @property
    def submits(self) -> int:
        return sum(isinstance(e, OrderSubmittedEvent) for e in self.events)

    @property
    def ends(self) -> int:
        return len(self.fills) + len(self.failures) + self.submits

    @property
    def titles(self) -> list[str]:
        return [e.title for e in self.events if isinstance(e, NotificationEvent)]

    def trace(self) -> list[str]:
        """나간 것과 남은 것의 글."""
        lines = [_rendered(event) for event in self.events]
        lines += [f"전략: {u['status']} {u.get('reason', '')}" for u in self.updates]
        lines += [
            f"거래: {self.rows}",
            f"예약: {self.reserved:g}",
            f"가용: {self.available:+.4f}",
            f"보유: {self.held:+g}",
            f"미발행: {self.left}",
            f"증권사: {self.sent}",
        ]
        return [line.replace(self.order_id, "<주문>") for line in lines]


class VirtualEnds:
    """가상 주문의 끝을 되풀이해 보는 자리."""

    def __init__(self, stack: Stack) -> None:
        self.stack = stack
        self.executor: Any = stack.virtual
        self.applier: Any = stack.applier
        self.script = Script()
        self.cuts = Cuts()
        self.marks = Marks(())
        self.events: list[Event] = []
        self.number = 0
        self.accounts = _Accounts(stack.accounts)
        self.quote: Any = PRICE
        self.executor._account_service = self.accounts
        self.executor._gateway = SimpleNamespace(get_current_price=self._price)
        self.gateway: Any = stack.gateway
        self.gateway._account_service = self.accounts
        self.gateway._default_rate_config = RateLimitConfig(1_000_000, 60)
        self.gateway._runtime_readiness = ready_registry(ACCOUNT, broker_type="test")
        self._ready = self.executor._runtime_readiness
        self._record = self.applier._record_direct
        stack.bus.use(self.events.append)
        self._handler: Any = None
        self.listen()

    async def _price(self, symbol: str, *, account_id: str) -> Any:
        await asyncio.sleep(0)
        if isinstance(self.quote, BaseException):
            raise self.quote
        return self.quote

    def listen(self, priority: int = 60) -> None:
        """실행기의 처리기를 기다림을 세는 것으로 건다."""
        bus = self.stack.bus
        for _, handler in bus.get_handlers(OrderApprovedEvent):
            mine = getattr(handler, "__self__", None) is self.executor
            if mine or handler is self._handler:
                bus.unsubscribe(OrderApprovedEvent, handler)
        self._handler = self.cuts.wrap(self.executor._on_order_approved)
        bus.subscribe(OrderApprovedEvent, self._handler, priority=priority)

    def mark(self, source: Path) -> Marks:
        """실행기나 기록을 호출마다 표지를 단 사본의 것으로 바꾼다."""
        module, self.marks = marked_module(source, f"{source.stem}_marked")
        if source == EXECUTOR:
            self.executor.__class__ = module.VirtualExecutor
            self.listen()
        else:
            self.applier.__class__ = module.FillApplier
            self._record = types.MethodType(
                module.FillApplier._record_direct, self.applier
            )
        return self.marks

    def ready(self, kind: str = "limit", side: str = "buy") -> OrderApprovedEvent:
        """앞 칸이 바꾼 것을 되돌리고 새 주문을 만든다."""
        self.number += 1
        executor = self.executor
        self.accounts.over, self.accounts.fail = {}, False
        self.quote = PRICE
        executor._runtime_readiness = self._ready
        executor._fill_applier = self.applier
        executor.register_bot(BOT)
        self.applier.__dict__.pop("_record_direct", None)
        return OrderApprovedEvent(
            account_id=ACCOUNT,
            order_id=f"order-{self.number:06d}",
            bot_id=BOT,
            strategy_id="s1",
            symbol=SYMBOL,
            side=side,
            quantity=1.0,
            price=None if kind == "market" else PRICE,
            order_type=kind,
            stop_price=PRICE if kind.startswith("stop") else None,
            exchange="KRX",
        )

    async def publish(self, event: OrderApprovedEvent, *, settle: bool = True) -> Seen:
        """주문을 버스에 내고, ``settle`` 이면 남은 체결의 재전달까지 돌린다."""
        stack = self.stack
        if event.side == "buy":
            await stack.treasury.reserve_for_order(BOT, event.order_id, COST)
        available = stack.treasury.get_available(BOT)
        held = self._held()
        sent = len(stack.broker.placed)
        self.events.clear()
        self.script.updates.clear()
        task = asyncio.ensure_future(stack.bus.publish(event))
        done, _ = await asyncio.wait({task}, timeout=10.0)
        assert done, "기한 안에 끝나지 않았다"
        if not task.cancelled():
            task.result()
        if settle:
            await within(stack.publisher.catch_up_once())
        return await self._seen(event, task.cancelled(), available, held, sent)

    def _held(self) -> float:
        positions = self.stack.positions.get_positions_sync(BOT)
        return sum(p.quantity for p in positions)

    async def _seen(
        self,
        event: OrderApprovedEvent,
        cancelled: bool,
        available: float,
        held: float,
        sent: int,
    ) -> Seen:
        stack = self.stack
        rows = await stack.db.fetch_all(
            "SELECT status FROM trades WHERE order_id = ? ORDER BY rowid",
            (event.order_id,),
        )
        left = await stack.db.fetch_all(
            "SELECT 1 FROM fill_outbox WHERE published = 0", ()
        )
        treasury = stack.treasury
        reserved = treasury.get_reservations(BOT).get(event.order_id, 0.0)
        return Seen(
            order_id=event.order_id,
            events=[e for e in self.events if e is not event],
            updates=list(self.script.updates),
            rows=[row["status"] for row in rows],
            reserved=reserved,
            available=round(treasury.get_available(BOT) - available, 4),
            held=round(self._held() - held, 6),
            left=len(left),
            sent=len(stack.broker.placed) - sent,
            cancelled=cancelled,
            problems=[],
        )

    async def clear(self) -> None:
        """칸이 남긴 예약과 추적 기록과 발행하지 않은 행을 거둔다."""
        await within(self.stack.publisher.catch_up_once())
        await self.stack.db.execute("DELETE FROM order_tracker")
        for order_id in self.stack.treasury.get_reservations(BOT):
            await self.stack.treasury.release_reservation(BOT, order_id)


# ── 갈래 ──


def _nothing(made: VirtualEnds) -> None:
    return None


def _suspended(made: VirtualEnds) -> None:
    made.accounts.over = {"status": AccountStatus.SUSPENDED}


def _unreadable(made: VirtualEnds) -> None:
    made.accounts.fail = True


def _no_mode(made: VirtualEnds) -> None:
    made.accounts.over = {"trading_mode": None}


def _no_type(made: VirtualEnds) -> None:
    made.accounts.over = {"broker_type": None}


def _unknown_type(made: VirtualEnds) -> None:
    made.accounts.over = {"broker_type": "no-such-broker"}


def _not_ready(made: VirtualEnds) -> None:
    made.executor._runtime_readiness = not_ready_registry(
        ACCOUNT, broker_type="test", trading_mode=TradingMode.VIRTUAL
    )


def _no_registry(made: VirtualEnds) -> None:
    made.executor._runtime_readiness = None


def _bad_rate(made: VirtualEnds) -> None:
    made.accounts.over = {"buy_commission_rate": Decimal("NaN")}


def _no_quote(made: VirtualEnds) -> None:
    made.quote = InjectedError("시세가 없다")


def _bad_quote(made: VirtualEnds) -> None:
    made.quote = float("nan")


def _unrecorded(made: VirtualEnds) -> None:
    """기록이 도중에 실패한다."""

    async def broken(trade: Any) -> bool:
        await asyncio.sleep(0)
        raise InjectedError("기록의 실패")

    made.applier._record_direct = broken


def _slow(made: VirtualEnds) -> None:
    """기록이 끝난 뒤에 한 번 더 기다린다."""
    record = made._record

    async def slow(trade: Any) -> bool:
        done: bool = await record(trade)
        await asyncio.sleep(0)
        return done

    made.applier._record_direct = slow


type Situation = Callable[[VirtualEnds], None]

SITUATIONS: dict[str, Situation] = {
    "ok": _nothing,
    "suspended": _suspended,
    "unreadable": _unreadable,
    "no_mode": _no_mode,
    "no_type": _no_type,
    "unknown_type": _unknown_type,
    "not_ready": _not_ready,
    "no_registry": _no_registry,
    "bad_rate": _bad_rate,
    "no_quote": _no_quote,
    "bad_quote": _bad_quote,
    "unrecorded": _unrecorded,
}
"예외도 취소도 넣지 않아도 끝이 하나인 갈래. 시세의 둘은 시장가에서만 다르다."


@asynccontextmanager
async def virtual_ends(path: Path) -> AsyncIterator[VirtualEnds]:
    """새 DB와 새 서비스들 위의 자리. 실패해도 봇과 DB를 닫는다."""
    ten = datetime(2026, 12, 29, 1, 0, tzinfo=UTC)
    with clock.use_clock(ManualClock(ten)):
        stack = await Stack(path, VIRTUAL).open(fund=True, drain_interval=3600.0)
        try:
            await stack.treasury.set_account_balance(100_000_000.0)
            await stack.treasury.allocate(BOT, 50_000_000.0)
            made = VirtualEnds(stack)
            stack.desk = made.script  # type: ignore[assignment]
            await stack.manage()
            bought = replace(made.ready(), quantity=HELD)
            await stack.bus.publish(bought)
            assert made._held() == HELD
            yield made
        finally:
            try:
                if stack.manager is not None:
                    await within(stack.manager.stop_all())
            finally:
                await stack.close()


__all__ = [
    "ACCOUNT",
    "BOT",
    "COST",
    "ENDS",
    "EXECUTOR",
    "KINDS",
    "PRICE",
    "RECORDER",
    "SIDES",
    "SITUATIONS",
    "InjectedError",
    "Seen",
    "VirtualEnds",
    "ready_registry",
    "virtual_ends",
]
