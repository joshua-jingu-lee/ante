"""보낸 취소를 줄 밖에서 확인하는 길의 틀 (#3965).

이벤트 버스, 추적기, 자금, 체결의 반영, 게이트웨이가 실제이고 증권사와 시계와 확인의
쉼만 가짜다. 증권사의 ``cancel_order`` 는 「보냈으나 모른다」의 오류를 올린다. 실제
어댑터의 취소를 지나는 틀은 ``_overseas_cancel_road`` 다.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ante.broker.exceptions import CancelUnconfirmedError
from ante.broker.kis_overseas import KISOverseasAdapter
from ante.core import clock
from ante.eventbus.events import (
    NotificationEvent,
    OrderCancelEvent,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
)
from ante.gateway.cancel_confirm import NEEDED
from ante.gateway.rate_limiter import RateLimitConfig
from tests.conftest import ManualClock
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import ACCOUNT, BOT, LIVE, SYMBOL, FakeBroker, Stack

NOW = datetime(2026, 12, 29, 1, 0, tzinfo=UTC)
DAY = "20261229"
PRICE, LOT = 100.0, 10.0
UNSURE = "취소를 보냈으나 확인하지 못함"


def cancel_of(number: str) -> str:
    """그 주문에 처음 보낸 취소의 번호."""
    return f"C{number}"


type Answer = Callable[["Street"], list[dict[str, Any]] | None]


class Naps:
    """확인의 쉼. 시각은 ``wake`` 로만 가고, 깨는 때가 빠른 것부터 깬다."""

    def __init__(self, hand: ManualClock) -> None:
        self.hand = hand
        self.parked: list[tuple[float, asyncio.Future[None]]] = []

    async def sleep(self, seconds: float) -> None:
        nap: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (clock.monotonic() + seconds, nap)
        self.parked.append(entry)
        try:
            await nap
        finally:
            if entry in self.parked:
                self.parked.remove(entry)

    def wake(self) -> None:
        entry = min(self.parked, key=lambda e: e[0])
        self.parked.remove(entry)
        self.hand.advance(max(0.0, entry[0] - clock.monotonic()))
        if not entry[1].done():
            entry[1].set_result(None)


class Street(FakeBroker):
    """보낸 취소와 물음을 때와 함께 적는 증권사. 물음마다 ``answers`` 를 차례로 준다.

    ``replies`` 를 두면 취소마다 차례로 그 번호를 응답하거나 그 오류를 올린다. 없으면
    ``cancel_of`` 의 번호다.
    """

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[float, str]] = []
        self.asked: list[tuple[float, str]] = []
        self.answers: list[Answer | Exception] = []
        self.flying = 0
        self.asked_while_flying = 0
        self.hold: asyncio.Event | None = None
        self.stuck: asyncio.Event | None = None
        self.waiting = 0
        self.cut = 0
        self.sure = False
        self.replies: list[str | Exception] = []
        self.history_proofs: Any = None
        self.is_paper = False

    def refuses_cancel(self, error: Exception) -> bool:
        """해외 어댑터의 판정이다."""
        adapter: Any = self
        return KISOverseasAdapter.refuses_cancel(adapter, error)

    async def cancel_order(self, order_id: str, **_: Any) -> bool:
        self.flying += 1
        try:
            self.sent.append((clock.monotonic(), order_id))
            if self.hold is not None:
                await self.hold.wait()
        finally:
            self.flying -= 1
        if self.sure:
            return True
        reply = self.replies.pop(0) if self.replies else cancel_of(order_id)
        if isinstance(reply, Exception):
            raise reply
        raise CancelUnconfirmedError("주문 전송 완료", number=reply)

    async def cancel_ends(self, since: str) -> list[dict[str, Any]] | None:
        self.asked.append((clock.monotonic(), since))
        self.asked_while_flying += bool(self.flying)
        answer = self.answers.pop(0) if self.answers else nothing
        if self.stuck is not None:
            self.waiting += 1
            try:
                await self.stuck.wait()
            except asyncio.CancelledError:
                self.cut += 1
                raise
            finally:
                self.waiting -= 1
        if isinstance(answer, Exception):
            raise answer
        return answer(self)


def nothing(_: Street) -> list[dict[str, Any]]:
    return []


def rows(*numbers: str, **cells: Any) -> Answer:
    """그 번호들의 행. 칸을 주지 않으면 처음 보낸 취소로 끝난 매수다.

    ``cancelled`` 가 거짓이면 근거가 없고, ``cancelled_by`` 를 주면 그 번호들이 근거다.
    """

    def answer(_: Street) -> list[dict[str, Any]]:
        given = {
            "symbol": SYMBOL,
            "side": "buy",
            "quantity": LOT,
            "filled_quantity": 0.0,
            "timestamp": DAY,
            "cancelled": True,
        }
        found = [{"order_id": number, **given, **cells} for number in numbers]
        for row in found:
            by = {cancel_of(row["order_id"].zfill(10))} if row["cancelled"] else set()
            row.setdefault("cancelled_by", frozenset(by))
        return found

    return answer


class Confirms:
    """주문을 열고 취소를 내고 확인을 끝까지 돌리는 자리."""

    def __init__(self, stack: Stack, naps: Naps) -> None:
        self.stack, self.naps = stack, naps
        self.street: Any = stack.broker
        self.gateway: Any = stack.gateway
        self.tracker = stack.tracker
        self.ends: list[Any] = []
        self.notices: list[NotificationEvent] = []
        stack.bus.subscribe(OrderCancelledEvent, self.ends.append, priority=-1)
        stack.bus.subscribe(OrderCancelFailedEvent, self.ends.append, priority=-1)
        stack.bus.subscribe(NotificationEvent, self.notices.append)
        self._made = 0

    async def open(self, side: str = "buy", symbol: str = SYMBOL) -> tuple[str, str]:
        """열린 주문 하나와 그 예약. (주문 ID, 주문번호)를 준다."""
        self._made += 1
        order_id, number = f"order-{self._made}", f"{self._made:010d}"
        if side == "buy":
            await self.stack.treasury.reserve_for_order(BOT, order_id, PRICE * LOT)
        await self.tracker.open(
            order_id=order_id,
            account_id=ACCOUNT,
            bot_id=BOT,
            strategy_id="s1",
            broker_order_id=number,
            symbol=symbol,
            side=side,
            order_type="limit",
            ordered_qty=LOT,
            order_price=PRICE,
            submitted_date=DAY,
        )
        return order_id, number

    async def cancel(self, order_id: str, *, retry: bool = False) -> None:
        """취소 하나를 버스에 내고 줄이 다음으로 가기를 기다린다."""
        await asyncio.wait_for(
            self.stack.bus.publish(self.request(order_id, retry=retry)), 10.0
        )

    def request(self, order_id: str, *, retry: bool = False) -> OrderCancelEvent:
        return OrderCancelEvent(
            account_id=ACCOUNT,
            bot_id=BOT,
            strategy_id="s1",
            order_id=order_id,
            reason="시험",
            retry=retry,
        )

    @property
    def task(self) -> asyncio.Task[None] | None:
        line = self.gateway._confirm._lines.get(ACCOUNT)
        return None if line is None else line.task

    @property
    def at_rest(self) -> bool:
        """확인이 끝났거나 때를 기다리며 쉬는지."""
        if self.task is None or self.task.done():
            return True
        return bool(self.naps.parked)

    async def rest(self) -> None:
        await until(lambda: self.at_rest, "확인이 쉬기를")

    async def rest_or_asking(self) -> None:
        await until(lambda: self.at_rest or self.street.waiting > 0)

    async def settle(self, before: Callable[[], Any] | None = None) -> None:
        """확인이 끝날 때까지 시각을 보낸다."""
        while True:
            await self.rest()
            if self.task is None or self.task.done():
                return
            if before is not None:
                await before()
            self.naps.wake()

    async def pass_time(self, seconds: float) -> None:
        """그만큼 시각을 보내며 그 사이에 깰 것을 깨운다."""
        until_ = clock.monotonic() + seconds
        while True:
            await self.rest()
            due = min((nap[0] for nap in self.naps.parked), default=until_ + 1)
            if due > until_:
                break
            self.naps.wake()
        self.naps.hand.advance(until_ - clock.monotonic())

    def ended(self) -> Counter[tuple[str, str]]:
        """(주문, 끝의 종류)마다의 수."""
        kinds = {OrderCancelledEvent: "cancelled", OrderCancelFailedEvent: "failed"}
        return Counter((e.order_id, kinds[type(e)]) for e in self.ends)

    async def status(self, order_id: str) -> str:
        record = await self.tracker.get(order_id)
        assert record is not None
        return record.status

    def reserved(self, order_id: str) -> float:
        return self.stack.treasury.get_reservations(BOT).get(order_id, 0.0)


def confirm_tasks() -> list[asyncio.Task[Any]]:
    """남은 확인의 태스크(물음까지)."""
    return [
        task for task in asyncio.all_tasks() if "CancelConfirm." in str(task.get_coro())
    ]


@asynccontextmanager
async def confirms(
    path: Path, *, confirming: bool = True, opened: bool = True
) -> AsyncIterator[Confirms]:
    """새 DB 위의 자리. ``opened`` 면 여는 조건이 선 어댑터다(제품에는 없다).

    실패해도 붙든 것을 놓고 확인과 DB를 닫는다.
    """
    hand = ManualClock(NOW)
    with clock.use_clock(hand):
        stack = Stack(path, LIVE)
        street = Street()
        street.sure = not confirming
        stack.broker = street
        await stack.open(fund=True)
        naps = Naps(hand)
        gateway: Any = stack.gateway
        gateway._default_rate_config = RateLimitConfig(100_000, 60)
        if hasattr(gateway, "_confirm"):
            gateway._confirm._sleep = naps.sleep
            if opened:
                street.history_proofs = NEEDED
        try:
            yield Confirms(stack, naps)
        finally:
            for held in (street.hold, street.stuck):
                if held is not None:
                    held.set()
            try:
                if hasattr(gateway, "close"):
                    await gateway.close()
            finally:
                await stack.close()


__all__ = ["DAY", "LOT", "UNSURE", "Confirms", "Street", "confirms", "nothing", "rows"]
