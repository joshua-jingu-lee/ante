"""새 주문의 길의 끊김과 저장의 실패의 칸을 글로 적는다 (#2998).

같은 칸을 고치기 전의 코드에서도 돌리므로 제출 기록의 이름을 쓰지 않는다. 고치기 전의
글은 ``fixtures/order_submission_before.json`` 에 있다.
"""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Any

from ante.eventbus.events import OrderSubmittedEvent
from tests.unit._async_test_utils import until
from tests.unit._ending_rig import ACCOUNT, KINDS, NEW, SIDES, SITUATIONS, Ends

FIRST_NUMBER = "0000000001"


class Stop:
    """한 자리에 온 주문을 붙든다."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()

    async def here(self, *_: Any, **__: Any) -> Any:
        self.reached.set()
        await asyncio.Event().wait()


async def _cut(made: Ends, event: Any, at: str) -> Any:
    """그 자리에 온 주문을 취소하고 본 것을 준다."""
    stop, gateway, bus = Stop(), made.gateway, made.desk.bus
    before = len(made.desk.exchange.sent)
    if at == "limit":
        gateway._rate_limiters[ACCOUNT] = type("Limit", (), {"acquire": stop.here})()
        undo = gateway._rate_limiters.clear
    elif at in ("broker", "account"):
        name = "get_broker" if at == "broker" else "get"
        real, asked = getattr(made.accounts, name), []

        async def ask(account_id: str) -> Any:
            asked.append(account_id)
            if len(asked) == (1 if at == "broker" else 2):
                await stop.here()
            return await real(account_id)

        setattr(made.accounts, name, ask)
        undo = lambda: delattr(made.accounts, name)  # noqa: E731
    elif at == "sent":
        made.desk.exchange.gate.clear()
        undo = made.desk.exchange.gate.set
    else:
        bus.subscribe(OrderSubmittedEvent, stop.here, 10 if at == "told" else 2)
        undo = lambda: bus.unsubscribe(OrderSubmittedEvent, stop.here)  # noqa: E731
    made.events.clear()
    made.desk.script.updates.clear()
    going = asyncio.ensure_future(bus.publish(event))
    try:
        if at == "sent":
            await until(lambda: made.desk.exchange.waiting, "증권사의 답을 기다림")
        else:
            await until(stop.reached.is_set, at)
        going.cancel()
        await asyncio.wait({going}, timeout=10.0)
        assert going.done()
    finally:
        undo()
    return await made.seen(NEW, event, before, going.cancelled())


async def _failing(made: Ends, event: Any, table: str) -> Any:
    """그 표에 넣는 문장이 모두 실패하는 동안 주문을 낸다."""
    db: Any = made.desk.db
    real = {name: getattr(db, name) for name in ("execute", "execute_fetch_one")}

    def broken(name: str) -> Any:
        async def run(sql: str, params: Any = ()) -> Any:
            if f"INSERT INTO {table}" in sql:
                raise sqlite3.OperationalError("disk I/O error")
            return await real[name](sql, params)

        return run

    for name in real:
        setattr(db, name, broken(name))
    try:
        return await made.publish(NEW, event)
    finally:
        for name, run in real.items():
            setattr(db, name, run)


async def _taken(made: Ends, event: Any) -> Any:
    """증권사가 준 번호를 그날의 다른 주문이 이미 쓴다."""
    await made.desk.tracker.open_submitted(
        OrderSubmittedEvent(
            account_id=ACCOUNT, order_id="o2", broker_order_id=FIRST_NUMBER
        )
    )
    return await made.publish(NEW, event)


CUTS = ("limit", "broker", "account", "sent", "told", "tracked")
UNSAVED = ("record-error", "track-error", "track-taken")


async def cells(made: Ends) -> dict[str, str]:
    """유형, 방향, 갈래와 끊기와 저장의 실패의 곱의 글."""
    found = {}
    for kind in KINDS:
        for side in SIDES:
            for name in (*SITUATIONS[NEW], *CUTS, *UNSAVED):
                event = await made.ready(NEW, kind, side)
                made.desk.exchange.orders.clear()
                if name in SITUATIONS[NEW]:
                    await SITUATIONS[NEW][name](made)
                    seen = await made.publish(NEW, event)
                elif name in CUTS:
                    seen = await _cut(made, event, name)
                elif name == "track-taken":
                    seen = await _taken(made, event)
                else:
                    table = "order_tracker"
                    if name == "record-error":
                        table = "order_submissions"
                    seen = await _failing(made, event, table)
                found[f"{kind}/{side}/{name}"] = "\n".join(
                    [
                        *seen.trace(),
                        f"취소: {seen.cancelled}",
                        f"제출 중: {seen.pending}",
                    ]
                )
    return found
