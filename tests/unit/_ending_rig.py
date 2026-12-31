"""게이트웨이의 세 주문 처리기의 끝을 실제 조립 위에서 세는 틀 (#3905).

봇, 자금, 게이트웨이, 추적기, 거래 기록과 이벤트 버스가 실제이고 증권사의 HTTP와
시계만 가짜다. 요청은 버스에 바로 내고, 정정의 승인의 표지는 틀이 단다.

예외와 취소는 두 방법으로 넣는다. ``Marks`` 는 소스의 호출마다 단 표지에서 내고
(자리의 목록이 소스에서 나온다), ``Cuts`` 는 처리기가 실제로 기다리는 자리마다 그
태스크를 취소한다.
"""

from __future__ import annotations

import asyncio
import types
from collections.abc import AsyncIterator, Callable, Generator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import ante.gateway.gateway as gateway_module
from ante.account.models import AccountStatus
from ante.broker.circuit_breaker import CircuitState
from ante.core import clock
from ante.core.notice_interval import NoticeInterval
from ante.eventbus.events import (
    Event,
    NotificationEvent,
    OrderApprovedEvent,
    OrderCancelEvent,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderModifyEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
    OrderSubmittedEvent,
)
from tests.conftest import ManualClock
from tests.unit._async_test_utils import hooks_done
from tests.unit._kis_wire import trip
from tests.unit._readiness_gate_helpers import not_ready_registry
from tests.unit._rule_verdict_rig import (
    STRATEGY,
    InjectedError,
    Marks,
    Site,
    _pairs,
    _rendered,
    marked_module,
)
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    COST,
    GONE,
    LIMIT,
    LOT,
    NO,
    STOP,
    SYMBOL,
    TEN,
    Desk,
    Hands,
)

GATEWAY_SOURCE = Path(gateway_module.__file__)
ORDER = "order-1"
NEW, CANCEL, MODIFY = "new", "cancel", "modify"
LANES = (NEW, CANCEL, MODIFY)
KINDS = ("market", "limit", "stop_limit")
SIDES = ("buy", "sell")
MODIFY_PRICE = LIMIT - 10.0

DONE: dict[str, type[Event]] = {
    NEW: OrderSubmittedEvent,
    CANCEL: OrderCancelledEvent,
    MODIFY: OrderModifyExecutedEvent,
}
REFUSED: dict[str, type[Event]] = {
    NEW: OrderFailedEvent,
    CANCEL: OrderCancelFailedEvent,
    MODIFY: OrderModifyRejectedEvent,
}


@dataclass(frozen=True)
class Seen:
    """요청 하나를 낸 뒤 관측한 것."""

    lane: str
    events: list[Event]
    updates: list[dict[str, Any]]
    sent: int
    tracked: str
    reserved: float
    rows: list[str]
    pending: list[str]
    cancelled: bool
    submission: dict[str, Any] | None = None
    next: tuple[str, ...] = ()
    "다음 폴의 앞에서 난 알림의 제목."

    @property
    def ends(self) -> list[Any]:
        """그 요청의 끝 이벤트."""
        kinds = (DONE[self.lane], REFUSED[self.lane])
        return [e for e in self.events if isinstance(e, kinds)]

    @property
    def refusals(self) -> list[Any]:
        return [e for e in self.events if isinstance(e, REFUSED[self.lane])]

    @property
    def titles(self) -> list[str]:
        return [e.title for e in self.events if isinstance(e, NotificationEvent)]

    @property
    def statuses(self) -> list[str]:
        """전략이 받은 상태."""
        return [u["status"] for u in self.updates]

    def trace(self) -> list[str]:
        """나간 것과 남은 것의 글(ID와 시각은 뺀다)."""
        lines = [_rendered(event) for event in self.events]
        lines += [
            "전략: " + _pairs({k: v for k, v in u.items() if k != "order_id"})
            for u in self.updates
        ]
        return [
            *lines,
            f"증권사: {self.sent}",
            f"추적: {self.tracked}",
            f"예약: {self.reserved:g}",
            f"거래: {self.rows}",
        ]


class Cuts:
    """처리기가 기다리는 자리를 세고, 고른 차례에서 그 태스크를 취소한다."""

    def __init__(self) -> None:
        self.at: frozenset[int] = frozenset()
        self.count = 0
        self.on_wait: Callable[[int], None] = lambda _: None

    def wrap(self, handler: Any) -> Any:
        async def driven(event: object) -> None:
            await self._drive(handler(event))

        driven.__qualname__ = handler.__qualname__
        return driven

    @types.coroutine
    def _drive(self, coro: Any) -> Generator[Any, Any, Any]:
        step, value = coro.send, None
        while True:
            try:
                waited = step(value)
            except StopIteration as done:
                return done.value
            self.count += 1
            self.on_wait(self.count)
            if self.count in self.at:
                task = asyncio.current_task()
                assert task is not None
                asyncio.get_running_loop().call_soon(task.cancel)
            try:
                value = yield waited
                step = coro.send
            except BaseException as error:
                value, step = error, coro.throw

    @contextmanager
    def cutting(self, *turns: int) -> Iterator[None]:
        """블록 안의 ``turns`` 번째 기다림에서 취소한다."""
        self.at, self.count = frozenset(turns), 0
        try:
            yield
        finally:
            self.at = frozenset()


class _Accounts:
    """게이트웨이가 보는 계좌. 물을 때마다 한 번 기다린다(끊을 자리가 된다)."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.over: dict[str, Any] = {}
        self.fail = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    async def get(self, account_id: str) -> Any:
        await asyncio.sleep(0)
        if self.fail:
            raise InjectedError("account")
        return replace(await self._real.get(account_id), **self.over)

    async def get_broker(self, account_id: str) -> Any:
        await asyncio.sleep(0)
        return await self._real.get_broker(account_id)


class Ends:
    """요청 하나의 끝을 되풀이해 보는 자리. 칸마다 처음 상태로 돌린다."""

    def __init__(self, desk: Desk) -> None:
        self.desk = desk
        self.gateway: Any = desk.gateway
        self.marks = Marks(())
        self.cuts = Cuts()
        self.events: list[Event] = []
        self._ready = self.gateway._runtime_readiness
        self.accounts = _Accounts(self.gateway._account_service)
        self.gateway._account_service = self.accounts
        self._gate = self.gateway._bot_gate
        self._tracker = self.gateway._order_tracker
        self._broker_calls = {
            name: getattr(desk.broker, name)
            for name in ("place_order", "cancel_order", "modify_order")
        }
        desk.bus.use(self.events.append)
        handlers = desk.bus._handlers
        handlers[OrderModifyEvent] = [
            (rank, handler)
            for rank, handler in handlers[OrderModifyEvent]
            if handler == self.gateway._on_order_modify
        ]
        self._subscribe()

    # ── 처리기 ──

    def _subscribe(self) -> None:
        """게이트웨이의 처리기를 기다림을 세는 것으로 다시 건다."""
        gateway, bus = self.gateway, self.desk.bus
        for kind in list(bus._handlers):
            for _, handler in bus.get_handlers(kind):
                owner = getattr(handler, "__self__", None)
                if owner is gateway or getattr(handler, "of_ends", False):
                    bus.unsubscribe(kind, handler)
        for name in ("_on_order_approved", "_on_order_cancel", "_on_order_modify"):
            gateway.__dict__.pop(name, None)
            driven = self.cuts.wrap(getattr(gateway, name))
            driven.of_ends = True
            setattr(gateway, name, driven)
        gateway._subscribe_events()

    def mark(self) -> Marks:
        """게이트웨이를 호출마다 표지를 단 사본의 것으로 바꾼다."""
        module, self.marks = marked_module(GATEWAY_SOURCE, "gateway_marked")
        self.gateway.__class__ = module.APIGateway
        self._subscribe()
        return self.marks

    # ── 칸 ──

    async def reset(self) -> None:
        """앞 칸이 남긴 것을 지운다."""
        desk, gateway = self.desk, self.gateway
        self.accounts.over, self.accounts.fail = {}, False
        gateway._runtime_readiness = self._ready
        gateway._bot_gate = self._gate
        gateway._order_tracker = self._tracker
        gateway._stop_failures_told = NoticeInterval()
        gateway._submits.clear()
        gateway._rate_limiters.clear()
        for name, call in self._broker_calls.items():
            setattr(desk.broker, name, call)
        breaker = desk.broker.circuit_breaker
        breaker._state, breaker._failure_count = CircuitState.CLOSED, 0
        desk.exchange.refusals.clear()
        desk.exchange.cancels.clear()
        for order_id in desk.reserved():
            await desk.treasury.release_reservation(BOT, order_id)
        self._tracker._evict_open_cache(ORDER)
        tables = (
            "order_tracker",
            "trades",
            "order_broker_numbers",
            "order_submissions",
        )
        for name in tables:
            await desk.db.execute(f"DELETE FROM {name}")
        await self._tracker._warm_open_cache()
        self._tracker.submissions._sending.clear()
        for kept in ("_telling", "_revived"):
            vars(self._tracker.submissions).get(kept, set()).clear()
        await self._tracker.submissions.initialize()
        self._tracker.submissions.notices = NoticeInterval()

    def approved(self, kind: str, side: str) -> OrderApprovedEvent:
        return OrderApprovedEvent(
            account_id=ACCOUNT,
            order_id=ORDER,
            bot_id=BOT,
            strategy_id=STRATEGY,
            symbol=SYMBOL,
            side=side,
            quantity=LOT,
            price=None if kind == "market" else LIMIT,
            order_type=kind,
            stop_price=STOP if kind == "stop_limit" else None,
            reserved_amount=COST if side == "buy" else 0.0,
        )

    async def ready(self, lane: str, kind: str = "limit", side: str = "buy") -> Any:
        """그 요청의 앞의 상태를 만들고 낼 이벤트를 준다."""
        await self.reset()
        if side == "buy":
            await self.desk.treasury.reserve_for_order(BOT, ORDER, COST)
        approved = self.approved(kind, side)
        if lane == NEW:
            return approved
        await self.desk.bus.publish(approved)
        assert await self.desk.status(ORDER) == "open"
        given = {
            "account_id": ACCOUNT,
            "bot_id": BOT,
            "strategy_id": STRATEGY,
            "order_id": ORDER,
            "reason": "test",
        }
        if lane == CANCEL:
            return OrderCancelEvent(**given)
        modify = OrderModifyEvent(**given, price=MODIFY_PRICE)
        object.__setattr__(modify, "_approved", True)
        return modify

    async def publish(self, lane: str, event: Any) -> Seen:
        """요청 하나를 버스에 내고, 끝난 뒤에 나간 것과 남은 것을 모은다."""
        desk = self.desk
        self.events.clear()
        desk.script.updates.clear()
        before = len(desk.exchange.sent)
        task = asyncio.ensure_future(desk.bus.publish(event))
        done, _ = await asyncio.wait({task}, timeout=10.0)
        assert done, "기한 안에 끝나지 않았다"
        if not task.cancelled():
            task.result()
        return await self.seen(lane, event, before, task.cancelled())

    async def seen(self, lane: str, event: Any, before: int, cancelled: bool) -> Seen:
        desk = self.desk
        await hooks_done(desk.bot)
        record = await self._tracker.get(ORDER)
        rows = await desk.db.fetch_all(
            "SELECT status FROM trades WHERE order_id = ? ORDER BY rowid", (ORDER,)
        )
        seen = Seen(
            lane=lane,
            events=[e for e in self.events if e is not event],
            updates=list(desk.script.updates),
            sent=len(desk.exchange.sent) - before,
            tracked="" if record is None else record.status,
            reserved=desk.reserved().get(ORDER, 0.0),
            rows=[row["status"] for row in rows],
            pending=self.gateway.pending_submits(BOT),
            cancelled=cancelled,
            submission=await desk.db.fetch_one(
                "SELECT * FROM order_submissions WHERE order_id = ?", (ORDER,)
            ),
        )
        if seen.submission is None or not hasattr(desk.poller, "_unanswered"):
            return seen
        told = len(self.events)
        await desk.poller._unanswered.look()
        later = [e for e in self.events[told:] if isinstance(e, NotificationEvent)]
        return replace(seen, next=tuple(e.title for e in later))

    async def set_row(self, name: str, value: Any) -> None:
        """추적 기록의 값 하나를 바꾼다."""
        await self.desk.db.execute(
            f"UPDATE order_tracker SET {name} = ? WHERE order_id = ?", (value, ORDER)
        )

    def answers(self, name: str, answer: Any) -> None:
        """어댑터의 그 호출이 그 답을 돌려준다."""

        async def call(*_: Any, **__: Any) -> Any:
            return answer

        setattr(self.desk.broker, name, call)


# ── 갈래 ──


async def _nothing(made: Ends) -> None:
    return None


async def _refused(made: Ends) -> None:
    made.desk.exchange.refusals.append(NO)
    made.desk.exchange.cancels += [GONE] * 8


async def _lost(made: Ends) -> None:
    """증권사가 끝내 답하지 않는다."""
    made.desk.exchange.refusals += [TimeoutError] * 8
    made.desk.exchange.cancels += [TimeoutError] * 8


async def _suspended(made: Ends) -> None:
    made.accounts.over = {"status": AccountStatus.SUSPENDED}


async def _unreadable(made: Ends) -> None:
    made.accounts.fail = True


async def _not_ready(made: Ends) -> None:
    made.gateway._runtime_readiness = not_ready_registry(ACCOUNT)


async def _deleted(made: Ends) -> None:
    made.gateway._bot_gate = SimpleNamespace(
        refuses=lambda *_: True, running=lambda _: None, moment=lambda _: None
    )


async def _tripped(made: Ends) -> None:
    trip(made.desk.broker.circuit_breaker)


async def _missing(made: Ends) -> None:
    await made.desk.db.execute("DELETE FROM order_tracker")


async def _other_account(made: Ends) -> None:
    await made.set_row("account_id", "other")


async def _past_day(made: Ends) -> None:
    await made.set_row("submitted_date", "20261228")


async def _untracked(made: Ends) -> None:
    made.gateway._order_tracker = None


async def _denied(made: Ends) -> None:
    made.answers("cancel_order", False)
    made.answers("modify_order", None)


async def _other_bot(made: Ends) -> None:
    await made.set_row("bot_id", "other")


async def _partly_filled(made: Ends) -> None:
    await made.set_row("status", "partially_filled")


async def _cheaper(made: Ends) -> None:
    await made.set_row("order_price", MODIFY_PRICE - 10.0)


async def _no_orgno(made: Ends) -> None:
    made.desk.broker._krx_fwdg_orgno_cache.clear()


type Situation = Callable[[Ends], Any]

COMMON: dict[str, Situation] = {
    "ok": _nothing,
    "refused": _refused,
    "lost": _lost,
    "suspended": _suspended,
    "deleted": _deleted,
    "tripped": _tripped,
}
RECORDED: dict[str, Situation] = {
    "missing": _missing,
    "other_account": _other_account,
    "untracked": _untracked,
    "denied": _denied,
}
SITUATIONS: dict[str, dict[str, Situation]] = {
    NEW: {**COMMON, "unreadable": _unreadable, "not_ready": _not_ready},
    CANCEL: {**COMMON, **RECORDED, "past_day": _past_day},
    MODIFY: {
        **COMMON,
        **RECORDED,
        "unreadable": _unreadable,
        "other_bot": _other_bot,
        "partly_filled": _partly_filled,
        "cheaper": _cheaper,
        "no_orgno": _no_orgno,
    },
}
"예외도 취소도 넣지 않아도 끝이 하나인 갈래."


@asynccontextmanager
async def ends(path: Path) -> AsyncIterator[Ends]:
    """새 DB와 새 서비스들 위의 자리. 실패해도 봇과 DB를 닫는다."""
    hands = Hands(path)
    with clock.use_clock(ManualClock(TEN)):
        try:
            yield Ends(await hands.boot())
        finally:
            for desk in hands.opened:
                await desk.shut()


__all__ = ["BOT", "COST", "Cuts", "Ends", "InjectedError", "Seen", "Site", "ends"]
