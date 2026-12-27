"""정지의 길마다 처음의 취소를 떠서 견주는 틀 (#3957).

요청의 바디와 차례, 이벤트, 알림, 거래의 행, 정지의 답과 그 시각을 글로 뜬다. 증권사가
답할 때마다 시계가 간다(답 1초, 답 없음 10초). 주문 ID는 낸 차례의 이름으로 바꾼다.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ante.bot.lifecycle import IntentReason
from ante.core import clock
from ante.eventbus.events import (
    BotStopEvent,
    NotificationEvent,
    OrderCancelEvent,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
)
from tests.unit._async_test_utils import until
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    NO,
    Desk,
    Hands,
    signal,
    stop_limit,
    within,
)
from tests.unit.test_stop_limit_halt_live import _exhaust, _kill, _suspend

PINNED = Path(__file__).parents[1] / "fixtures" / "first_cancels_pinned.json"

type Halt = Callable[[Desk], Awaitable[Any]]


async def _stop(desk: Desk) -> Any:
    assert desk.manager is not None
    return await within(desk.manager.stop_bot(BOT))


async def _telegram(desk: Desk) -> Any:
    assert desk.manager is not None
    return await within(desk.manager.stop_bot(BOT, suppress_notification=True))


async def _approval(desk: Desk) -> Any:
    assert desk.manager is not None
    return await within(desk.manager.stop_bot(BOT, reason=IntentReason.APPROVAL))


async def _rule(desk: Desk) -> Any:
    await within(
        desk.bus.publish(BotStopEvent(account_id=ACCOUNT, bot_id=BOT, reason="t"))
    )


async def _delete(desk: Desk) -> Any:
    assert desk.manager is not None
    try:
        return await within(desk.manager.delete_bot(BOT))
    except Exception as error:
        return f"{type(error).__name__}: {error}"


async def fault(desk: Desk) -> Any:
    """감독자의 전이가 던져 닫힌 채 멈추고, 그 한 번의 정리가 끝난다."""
    assert desk.manager is not None
    supervisor = desk.manager._supervisors[BOT]

    def raiser(*_: object) -> Any:
        raise RuntimeError("가짜 결함")

    supervisor._transition = raiser
    reply = None
    try:
        reply = await within(desk.manager.stop_bot(BOT))
    except Exception as error:
        reply = f"{type(error).__name__}: {error}"
    executor = desk.manager._executors[BOT]
    await until(lambda: not executor.orphans, "닫힌 채 멈춤의 정리")
    return reply


HALTS: dict[str, Halt] = {
    "stop": _stop,
    "telegram": _telegram,
    "approval": _approval,
    "rule": _rule,
    "exhausted": _exhaust,
    "account": _suspend,
    "kill": _kill,
    "delete": _delete,
    "fault": fault,
}

ANSWERS = ["ok", "refused", "silent", "breaker"]
KINDS = ["limit", "stop_limit"]


def ticking(desk: Desk, hands: Hands) -> None:
    """증권사가 답할 때마다 시계를 옮긴다."""
    exchange, answer = desk.exchange, desk.exchange._answer

    def timed(body: Any, *, cancel: bool) -> Any:
        given = answer(body, cancel=cancel)

        def made() -> Any:
            out = given()
            hands.clock.advance(10.0 if isinstance(out, TimeoutError) else 1.0)
            return out

        return made

    exchange._answer = timed  # type: ignore[method-assign]


def script(desk: Desk, answer: str) -> None:
    """처음의 취소들이 받을 답."""
    exchange = desk.exchange
    if answer == "refused":
        exchange.cancels = [NO] * 16
    elif answer == "silent":
        exchange.cancels = [TimeoutError] * 16
    elif answer == "breaker":
        breaker = desk.broker.circuit_breaker
        while breaker.state != "open":
            breaker.record_failure()


class Tape:
    """본 것을 글로 뜬다."""

    def __init__(self, desk: Desk, hands: Hands) -> None:
        self.desk, self.hands = desk, hands
        self.names: dict[str, str] = {}
        self.events: list[Any] = []
        self.first: dict[str, Any] = {}
        self.started = hands.clock.monotonic()
        for kind in (
            OrderCancelEvent,
            OrderCancelledEvent,
            OrderCancelFailedEvent,
            NotificationEvent,
        ):
            desk.bus.subscribe(kind, self.see, priority=-1000)

    def see(self, event: Any) -> None:
        row = {
            f.name: getattr(event, f.name)
            for f in dataclasses.fields(event)
            if f.name not in ("event_id", "timestamp")
        }
        if not row.get("retry"):
            row.pop("retry", None)
        self.events.append(
            [type(event).__name__, clock.monotonic() - self.started, row]
        )

    async def read(self, halted: Halt, asked: list[str]) -> dict[str, Any]:
        self.names = {order: f"order-{n}" for n, order in enumerate(asked, 1)}
        reply = await halted(self.desk)
        took = self.hands.clock.monotonic() - self.started
        self.reply = str(reply)
        self.took = took
        return await self.now()

    async def now(self) -> dict[str, Any]:
        desk = self.desk
        trades = await desk.db.fetch_all(
            "SELECT order_id, status, side, quantity, price, order_type, reason"
            " FROM trades ORDER BY rowid"
        )
        breaker = desk.broker.circuit_breaker
        seen = {
            "reply": self.reply,
            "took": self.took,
            "sent": desk.exchange.cancel_bodies,
            "events": self.events,
            "trades": [dict(row) for row in trades],
            "orders": [await desk.status(o) for o in self.names],
            "breaker": [str(breaker._state), breaker.failure_count],
        }
        text = json.dumps(seen, ensure_ascii=False, default=str)
        for order, name in self.names.items():
            text = text.replace(order, name)
        return dict(json.loads(text))


async def hang(desk: Desk, kind: str) -> list[str]:
    """그 유형의 매수와 매도를 하나씩 건다."""
    if kind == "stop_limit":
        return await desk.give(stop_limit(), stop_limit("sell"))
    return await desk.give(signal("limit"), signal("limit", "sell"))


async def first_cancels(
    hands: Hands,
    halt: str,
    answer: str,
    kind: str,
    *,
    desk: Desk | None = None,
    asked: list[str] | None = None,
) -> Tape:
    """한 칸을 돌리고, 처음의 취소까지 뜬 것을 ``first`` 에 둔다."""
    if desk is None or asked is None:
        desk = await hands.boot()
        asked = await hang(desk, kind)
    ticking(desk, hands)
    script(desk, answer)
    tape = Tape(desk, hands)
    tape.first = await tape.read(HALTS[halt], asked)
    desk.exchange.cancels = []
    return tape
