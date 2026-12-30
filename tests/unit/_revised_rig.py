"""정정하면 새 주문번호를 주는 가짜 증권사와, 그 위에서 정정하는 도우미 (#3946).

``_stop_limit_rig`` 의 실전의 길(봇, 규칙, 자금, 게이트웨이, 추적기, 반영, 폴러, 국내
어댑터, DB가 실제)에 정정과 살아 있는 주문의 조회를 더한다. HTTP와 시계만 가짜다.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from ante.core import clock
from ante.eventbus.events import (
    Event,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
)
from ante.trade.order_tracker import OrderTrackerRecord
from tests.unit._stop_limit_rig import (
    GONE,
    LIMIT,
    Desk,
    Exchange,
    Hands,
    Placed,
    _Answer,
    ok,
    signal,
    within,
)
from tests.unit.test_kis_order_outcome_unknown import _status

PRICE = LIMIT - 10.0
"정정한 가격."
LIVING = "inquire-psbl-rvsecncl"
type Raw = dict[str, Any]


def lost() -> Any:
    """답을 받지 못한 요청."""
    return TimeoutError()


class Applied:
    """정정이 들어간 뒤에 주는 답. 답을 잃은 정정을 만든다."""

    def __init__(self, answer: Callable[[], Any]) -> None:
        self.answer = answer


class RevisingExchange(Exchange):
    """``revisions`` 는 정정의, ``asks`` 는 살아 있는 주문의 조회의 답을 갈아 끼운다.

    ``same`` 이면 정정이 같은 번호로 끝난다. ``stale_cancels`` 면 정정된 옛 번호의
    취소에도 성공이라고 답한다. ``ghosts`` 는 살아 있는 주문의 조회에 더할 행이다.
    """

    def __init__(self) -> None:
        super().__init__()
        self.revisions: list[Any] = []
        self.asks: list[Any] = []
        self.ghosts: list[Raw] = []
        self.asked = 0
        self.same = False
        self.stale_cancels = False

    @property
    def revise_bodies(self) -> list[Raw]:
        return [b for b in self.changes if b["RVSE_CNCL_DVSN_CD"] == "01"]

    @property
    def changes(self) -> list[Raw]:
        """정정과 취소의 바디."""
        return [body for _, body in self.sent if "ORGN_ODNO" in body]

    @property
    def cancel_bodies(self) -> list[Raw]:
        return [b for b in self.changes if b["RVSE_CNCL_DVSN_CD"] == "02"]

    @property
    def cancelled_numbers(self) -> list[str]:
        return [body["ORGN_ODNO"] for body in self.cancel_bodies]

    def _answer(self, body: Raw, *, cancel: bool) -> Any:
        if body.get("RVSE_CNCL_DVSN_CD") != "01":
            return super()._answer(body, cancel=cancel)
        given = self.revisions.pop(0) if self.revisions else None
        if isinstance(given, Applied):
            self.revise(body["ORGN_ODNO"], body["ORD_UNPR"])
            return given.answer
        return given or self._revise(body)

    def _revise(self, body: Raw) -> Any:
        number = self.revise(body["ORGN_ODNO"], body["ORD_UNPR"])
        if number is None:
            return GONE
        return ok(ODNO=number, KRX_FWDG_ORD_ORGNO="00950" if self.same else "00951")

    def revise(self, odno: str, price: str = "990", part: float = 0.0) -> str | None:
        """그 주문을 새 번호로 옮긴다. ``part`` 면 그만큼만 옮겨 둘 다 산다."""
        order = self.orders.get(odno)
        if order is None or not order.open:
            return None
        if self.same:
            order.row["ord_unpr"] = price
            return odno
        moved = part or order.left
        number = f"{len(self.orders) + 1:010d}"
        self.orders[number] = Placed(
            {
                **order.row,
                "odno": number,
                "orgn_odno": odno,
                "ord_qty": f"{moved:g}",
                "tot_ccld_qty": "0",
                "tot_ccld_amt": "0",
                "ord_unpr": price,
            },
            moved,
        )
        order.left -= moved
        order.open = order.left > 0
        return number

    def _cancel(self, body: Raw) -> Any:
        if self.stale_cancels and body["ORGN_ODNO"] in self.orders:
            return ok(ODNO="9999999999")
        return super()._cancel(body)

    def living(self) -> list[Raw]:
        """살아 있는 주문의 조회의 행."""
        return [
            {
                "odno": number,
                "orgn_odno": order.row["orgn_odno"],
                "pdno": order.row["pdno"],
                "sll_buy_dvsn_cd": order.row["sll_buy_dvsn_cd"],
                "ord_qty": order.row["ord_qty"],
                "tot_ccld_qty": order.row["tot_ccld_qty"],
                "psbl_qty": f"{order.left:g}",
            }
            for number, order in self.orders.items()
            if order.open
        ] + self.ghosts

    def get(self, url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        if not url.endswith(LIVING):
            return super().get(url, headers, params)
        self.asked += 1
        given = self.asks.pop(0) if self.asks else None
        if given is not None:
            return _Answer(self, given)
        body = {"rt_cd": "0", "output": self.living()}
        return _Answer(self, _status(200, json.dumps(body)))


SEEN: tuple[type[Event], ...] = (
    OrderFilledEvent,
    OrderCancelledEvent,
    OrderCancelFailedEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
)


class Revised:
    """정정한 주문 하나를 보는 자리."""

    def __init__(self, desk: Desk, exchange: RevisingExchange) -> None:
        self.desk, self.exchange = desk, exchange
        self.order_id = ""
        self.events: list[Event] = []
        self.watch()

    def watch(self) -> None:
        for kind in SEEN:
            self.desk.bus.subscribe(kind, self.events.append, priority=0)

    async def submit(self, side: str = "buy", quantity: float = 10.0) -> str:
        (self.order_id,) = await self.desk.give(
            signal("limit", side=side, quantity=quantity)
        )
        return next(reversed(self.exchange.orders))

    async def modify(self, price: float = PRICE, order_id: str = "") -> None:
        """전략의 스텝 하나로 정정한다."""
        self.desk.script.modifies = [(order_id or self.order_id, price)]
        await self.desk.step()

    async def cancel(self, order_id: str = "") -> None:
        self.desk.script.cancels = [order_id or self.order_id]
        await self.desk.step()

    async def record(self) -> OrderTrackerRecord:
        record = await self.desk.tracker.get(self.order_id)
        assert record is not None
        return record

    async def poll(self) -> None:
        await self.desk.poll()

    def of(self, kind: type[Event]) -> list[Any]:
        return [e for e in self.events if isinstance(e, kind)]

    @property
    def filled(self) -> float:
        """체결 이벤트의 수량의 합."""
        return float(sum(e.quantity for e in self.of(OrderFilledEvent)))

    async def traded(self) -> float:
        row = await self.desk.db.fetch_one(
            "SELECT COALESCE(SUM(quantity), 0) AS q FROM trades"
            " WHERE order_id = ? AND status = 'filled'",
            (self.order_id,),
        )
        assert row is not None
        return float(row["q"])

    async def numbers(self) -> list[Raw]:
        """번호의 표의 행."""
        return await self.desk.db.fetch_all(
            "SELECT * FROM order_broker_numbers WHERE order_id = ? ORDER BY seq",
            (self.order_id,),
        )


async def revised(hands: Hands) -> Revised:
    """그 기동 위에 새 번호를 주는 증권사를 놓은 자리."""
    exchange = hands.exchange = RevisingExchange()
    return Revised(await hands.boot(), exchange)


@asynccontextmanager
async def fresh(path: Path, hands: Hands) -> AsyncIterator[Revised]:
    """격자의 칸 하나. 새 DB와 새 증권사로 돌고 끝에 닫는다."""
    cell = Hands(path)
    cell.clock, cell.fees = hands.clock, hands.fees
    try:
        yield await revised(cell)
    finally:
        for desk in reversed(cell.opened):
            if desk.db._writer is not None:
                await within(desk.shut())


def now() -> float:
    return clock.monotonic()
