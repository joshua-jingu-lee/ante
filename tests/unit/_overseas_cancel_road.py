"""해외의 취소를 요청에서 끝까지 한 길로 흘리는 틀 (#3965 5c).

해외 어댑터, 게이트웨이, 취소의 확인, 추적기, 자금, 체결의 폴이 실제이고 증권사의 연결과
시계와 확인의 쉼만 가짜다. 확인을 여는 근거는 이 틀에서만 채운다. 제품의 목록은 비어
있다. 계좌의 하루는 틀의 추적기에 맞춰 한국의 날이다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.gateway.cancel_confirm import NEEDED
from tests.unit._budget_overlap_rig import ACCOUNT, BOT
from tests.unit._confirm_rig import DAY, LOT, Confirms, confirms
from tests.unit.kis_overseas_adapter_kit import (
    CANCEL_PATH,
    FILLS_PATH,
    LIVE,
    OPEN_ORDERS_PATH,
    overseas,
)
from tests.unit.kis_overseas_orders import fill_row
from tests.unit.kis_overseas_wire import Reply

SYMBOL = "AAPL"
PLACED, LISTED, OPENED, CANCELLED = "접수", "내역", "미체결", "취소"
"번호가 오는 자리."
DONE, WAITING = "완료", "전송"
REFUSED = Reply.of({"rt_cd": "1", "msg_cd": "40330000", "msg1": "취소할 수량 없음"})
LOST = Reply(error=TimeoutError())
BUSY = Reply.of({"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초과"})


@dataclass
class Living:
    """증권사에 있는 주문 하나. 목록이 보여 주는 것은 ``shown`` 이 따로 정한다."""

    filled: float = 0.0
    alive: bool = True
    cancels: list[str] = field(default_factory=list)
    "받아진 취소의 번호."

    @property
    def left(self) -> float:
        return LOT - self.filled


class Book:
    """취소와 체결 내역에 답하는 증권사.

    ``replies`` 를 두면 취소마다 차례로 그 답이다. 없으면 산 주문만 받는다.
    ``hidden`` 이면 목록이 취소를 아직 보이지 않는다. ``strict`` 면 남은 수량과 다른
    취소를 거부한다. ``bare`` 의 자리의 답은 번호의 앞의 0을 뗀 것이다.
    """

    def __init__(self) -> None:
        self.orders: dict[str, Living] = {}
        self.replies: list[Reply] = []
        self.hidden = self.strict = False
        self.bare: frozenset[str] = frozenset()
        self.quantities: list[str] = []
        self.sent: list[str] = []
        self.asked = 0
        self._last = 9000

    def cancel(self, body: dict[str, str]) -> Reply:
        number = body["ORGN_ODNO"].zfill(10)
        self.quantities.append(body["ORD_QTY"])
        order = self.orders[number]
        self.sent.append(number)
        if self.replies:
            return self.replies.pop(0)
        if not order.alive or (self.strict and float(body["ORD_QTY"]) != order.left):
            return REFUSED
        self._last += 1
        order.alive = False
        order.cancels.append(f"{self._last:010d}")
        number = self._as(CANCELLED, order.cancels[-1])
        return Reply.of({"rt_cd": "0", "output": {"ODNO": number}})

    def _as(self, place: str, number: str) -> str:
        return number.lstrip("0") if place in self.bare else number

    def listed(self, asked: dict[str, str]) -> Reply:
        self.asked += 1
        own_row = LISTED if "ORD_STRT_DT" in asked else OPENED
        rows = []
        for number, order in self.orders.items():
            told = {"ord_dt": DAY, "rjct_rson": ""}
            gone = not order.alive and not self.hidden
            left = 0.0 if gone else order.left
            state = DONE if gone or order.filled else WAITING
            own = {**told, "orgn_odno": "", "prcs_stat_name": state}
            shown = self._as(own_row, number)
            rows.append(fill_row(shown, LOT, order.filled, left, **own))
            for cancel in order.cancels if gone else ():
                cells = {"rvse_cncl_dvsn": "02", "orgn_odno": shown, **told}
                mark = self._as(own_row, cancel)
                rows.append(fill_row(mark, 0, 0, 0, prcs_stat_name=DONE, **cells))
        return Reply.of({"rt_cd": "0", "output": rows}, tr_cont="D")


class Road:
    """주문을 열고 취소를 내고 폴을 돌리는 자리."""

    def __init__(self, desk: Confirms, *, opened: bool) -> None:
        self.desk, self.book = desk, Book()
        adapter, self.wire = overseas(
            {
                f"{LIVE}{CANCEL_PATH}": lambda body: self.book.cancel(body),
                f"{LIVE}{FILLS_PATH}": lambda asked: self.book.listed(asked),
                f"{LIVE}{OPEN_ORDERS_PATH}": lambda asked: self.book.listed(asked),
            },
            day_zone=ZoneInfo("Asia/Seoul"),
        )
        self.adapter: Any = adapter
        self.waits: list[int] = []

        async def at_once() -> None:
            return None

        async def wait(attempt: int, *_: Any) -> None:
            self.waits.append(attempt)

        self.adapter._rate_limit_wait = at_once
        self.adapter._retry_handler.wait_and_log = wait
        self.adapter.token_expires_at += timedelta(days=7)
        if opened:
            self.adapter.history_proofs = NEEDED
        desk.stack.broker = self.adapter
        desk.stack.accounts.get_broker.return_value = self.adapter
        desk.stack.accounts.get_cached_broker.return_value = self.adapter
        self.poller = FillReconcileScheduler(
            broker=self.adapter,
            order_tracker=desk.tracker,
            fill_applier=desk.stack.applier,
            account_id=ACCOUNT,
            eventbus=desk.stack.bus,
        )

    async def open(self, *, bare: bool = False) -> tuple[str, str]:
        """증권사에 있고 폴이 한 번 본 매수 하나. ``bare`` 면 추적의 번호에 0이 없다."""
        order_id, number = await self.desk.open(symbol=SYMBOL)
        self.book.orders[number] = Living()
        if bare:
            tracker, given = self.desk.tracker, (number.lstrip("0"), order_id)
            for table in ("order_tracker", "order_broker_numbers"):
                await tracker._db.execute(
                    f"UPDATE {table} SET broker_order_id = ? WHERE order_id = ?", given
                )
            tracker._open_cache.clear()
            await tracker._warm_open_cache()
        await self.poll()
        return order_id, number

    async def poll(self) -> None:
        await self.poller._poll_and_apply()
        await self.desk.stack.publisher.catch_up_once()

    async def cancel(self, order_id: str, *, once: bool = False) -> None:
        """취소 하나와 그 확인의 끝까지. 확인의 쉼은 가짜 시각이 지나게 한다."""
        await self.desk.cancel(order_id, retry=once)
        await self.desk.settle()

    async def money(self, order_id: str) -> tuple[str, float, float, float]:
        """(추적의 상태, 이 주문의 예약, 쓴 돈, 보유)."""
        stack = self.desk.stack
        budget = stack.treasury.get_budget(BOT)
        assert budget is not None
        held = await stack.positions.get_positions(BOT)
        return (
            await self.desk.status(order_id),
            round(self.desk.reserved(order_id), 4),
            round(budget.spent, 4),
            sum(position.quantity for position in held),
        )

    def ends(self, order_id: str) -> list[tuple[str, str]]:
        """이 주문의 취소마다의 끝과 사유의 앞."""
        return [
            (
                type(end).__name__.removeprefix("Order").removesuffix("Event"),
                getattr(end, "error_message", "").partition(":")[0],
            )
            for end in self.desk.ends
            if end.order_id == order_id
        ]


@asynccontextmanager
async def road(path: Path, *, opened: bool = True) -> AsyncIterator[Road]:
    async with confirms(path) as desk:
        yield Road(desk, opened=opened)


__all__ = ["BUSY", "LOST", "LOT", "REFUSED", "Book", "Living", "Road", "road"]
