"""답을 잃은 주문을 내역에서 찾아 붙이는 폴의 기다림마다 다른 일을 끼우는 틀 (#3945 W2).

걷는 법과 끼우는 일과 어긋남의 판정은 ``_revive_table.py`` 의 것이다. 여기서는 번호를
받지 못한 주문을 만들고, 붙이는 길의 자리를 더 감싼다.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from itertools import product
from typing import Any

from ante.core import clock
from ante.eventbus.events import OrderSubmittedEvent
from tests.unit._revive_table import (
    ACTS as BOOK_ACTS,
)
from tests.unit._revive_table import (
    CHECKS,
    CUT_ACTS,
    FACTS,
    OPEN,
    ORDERS,
    ROW_ACTS,
    Turn,
    happen,
)
from tests.unit._stop_limit_rig import KST, signal, stop_limit
from tests.unit._unanswered_rig import DAY, OTHER, World

ACTS = (*BOOK_ACTS, *CUT_ACTS, *ROW_ACTS)
BESIDE, ALONE, PAST = "본 조회의 답", "오늘을 따로 물음", "지난 날을 따로 물음"
LANES = (BESIDE, ALONE, PAST)
ASKED = ("묻기 앞", "답을 받은 뒤")
READ = ("번호를 읽은 뒤", "손댄 주문을 읽은 뒤", "번호를 다시 본 뒤")
TELLS = ("접수의 통보의 앞", "접수의 통보의 뒤", "붙음의 알림의 뒤")
CLOSED = "만료로 닫은 뒤"
SPOTS = (
    *ASKED,
    *READ,
    *(f"쓰기의 앞, {c}" for c in CHECKS),
    *(f"쓰기의 안, {c}" for c in CHECKS),
    "적은 뒤",
    *TELLS,
    "반영한 뒤",
    CLOSED,
)
CELLS = [
    (lane, order, fact, spot)
    for lane, order, fact, spot in product(LANES, ORDERS, FACTS, SPOTS)
    if lane == PAST or spot != CLOSED
    if lane != PAST or fact != OPEN
]
"지난 날의 체결이 없는 주문은 붙지 않고 끝난다."

__all__ = ["ACTS", "CELLS", "LANES", "AttachTurn", "arrive", "place_lost"]


async def place_lost(
    at: World, lane: str, kind: str, side: str, *, answered: bool = False
) -> None:
    """답을 잃은 주문 하나. ``answered`` 면 같은 주문이 답을 받아 추적된다.

    보유를 만든 주문과 조건이 같아서, 그것이 손댄 주문이 되지 않게 날을 넘긴다."""
    at.hands.clock.advance(DAY)
    if lane == BESIDE:
        await at.desk.give(replace(signal("limit"), symbol=OTHER))
    at.sent_on = clock.now(KST).strftime("%Y%m%d")
    at.exchange.losing = not answered
    order = stop_limit(side) if kind == "stop_limit" else signal(kind, side)
    [at.order_id] = await at.desk.give(order)
    at.exchange.losing = False
    at.number = list(at.exchange.orders)[-1]


def arrive(at: World, lane: str, fact: str) -> None:
    """증권사에서 난 일과, 붙일 폴의 때. 취소의 표시는 취소되지 않았으면 「N」이다."""
    at.exchange.row_of(at.number)["cncl_yn"] = "N"
    happen(at, fact)
    if lane == PAST:
        at.exchange.close()
        at.hands.clock.advance(DAY)


class AttachTurn(Turn):
    """붙이는 폴 하나의 어느 기다림에 끼우는 일 하나. 처음 닿은 때에 한 번 끼운다."""

    def hook(self) -> Callable[[], None]:
        desk = self.at.desk
        tracker, poller = desk.tracker, desk.poller
        ends: Any = poller._unanswered
        places: list[tuple[Any, str]] = [
            (tracker.submissions, "revivable"),
            (tracker, "order_by_number"),
            (tracker, "_may_revive"),
            (tracker, "open"),
            (tracker, "numbers_on"),
            (tracker, "sent_on"),
            (tracker, "mark_terminal"),
            (ends, "_send"),
            (poller, "_ask"),
            (poller, "_take"),
        ]
        real = {name: getattr(owner, name) for owner, name in places}
        reads = {"numbers_on": [READ[0], READ[2]], "sent_on": [READ[1]]}
        attached: list[str] = []

        def check(name: str, what: str) -> Any:
            async def asked(*given: Any) -> Any:
                answer = await real[name](*given)
                side = "안" if self.inside else "앞"
                await self.here(f"쓰기의 {side}, {what}")
                return answer

            return asked

        def read(name: str) -> Any:
            async def asked(*given: Any) -> Any:
                answer = await real[name](*given)
                if reads[name]:
                    await self.here(reads[name].pop(0))
                return answer

            return asked

        async def opened(**given: Any) -> bool:
            self.inside = True
            try:
                known = await real["open"](**given)
            finally:
                self.inside = False
            await self.here("적은 뒤")
            return bool(known)

        async def ask(*given: Any, **more: Any) -> Any:
            await self.here(ASKED[0])
            answer = await real["_ask"](*given, **more)
            await self.here(ASKED[1])
            return answer

        async def send(told: Any) -> None:
            submitted = isinstance(told, OrderSubmittedEvent)
            if submitted:
                attached.append(told.order_id)
                await self.here(TELLS[0])
            await real["_send"](told)
            if submitted:
                await self.here(TELLS[1])
            elif "찾아 붙임" in told.title:
                await self.here(TELLS[2])

        async def take(*given: Any) -> Any:
            answer = await real["_take"](*given)
            if attached:
                await self.here("반영한 뒤")
            return answer

        async def closed(*given: Any) -> None:
            await real["mark_terminal"](*given)
            if given[0] in attached and given[1] == "expired":
                await self.here(CLOSED)

        fake = {
            **{
                name: check(name, what)
                for name, what in zip(
                    ("revivable", "order_by_number", "_may_revive"), CHECKS, strict=True
                )
            },
            "open": opened,
            "numbers_on": read("numbers_on"),
            "sent_on": read("sent_on"),
            "mark_terminal": closed,
            "_send": send,
            "_ask": ask,
            "_take": take,
        }
        for owner, name in places:
            setattr(owner, name, fake[name])

        def undo() -> None:
            for owner, name in places:
                setattr(owner, name, real[name])

        return undo
