"""다시 보낸 것은 계좌마다, 회차마다 실제로 보낸 것만 센다 (#3965 5b).

스펙: ``docs/specs/bot/03-design-decisions.md`` 「남은 주문의 다시 취소」."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from ante.bot.leftover_orders import LeftoverOrders
from ante.core import clock
from ante.gateway.cancel_confirm import CancelConfirm


async def test_each_round_of_each_account_counts_only_its_own() -> None:
    confirm = CancelConfirm(None, lambda _: asyncio.sleep(0))
    sent: list[str] = []
    begun = {"a": asyncio.Event(), "b": asyncio.Event()}
    owed: Any = SimpleNamespace(covers=lambda _: True, reason="t")

    def order(name: str) -> Any:
        return SimpleNamespace(
            order_id=name, account_id=name[0], bot_id=name[0], number_unknown=False
        )

    async def end(_: str) -> None:
        return None

    async def recancel(record: Any, *_: Any) -> str:
        if confirm.holds(record.order_id):
            return "sent"
        sent.append(record.order_id)
        manager.met.pop(record.order_id)
        with confirm.underway(record.account_id):
            await asyncio.sleep(0)
        confirm.hand(record, end)
        begun[record.account_id].set()
        await begun["b" if record.account_id == "a" else "a"].wait()
        return "sent"

    async def told(value: Any = None) -> Any:
        return value

    manager: Any = SimpleNamespace(
        met={name: order(name) for name in ("a1", "a2", "b1", "b2")},
        is_cleaning=lambda _: False,
        waits=lambda record: confirm.holds(record.order_id),
        confirming=confirm.busy,
        owed_of=lambda *_: told(owed),
        still_owed=lambda *_: True,
        recancel=recancel,
        confirm_failed=lambda _: False,
    )
    opened: list[Any] = []
    tracker: Any = SimpleNamespace(
        get_open_orders=lambda _: told(opened), is_past_day=lambda _: False
    )
    broker = SimpleNamespace(answer_limit=1.0)
    accounts: Any = SimpleNamespace(get_cached_broker=lambda _: told(broker))
    bus: Any = None
    made: Any = LeftoverOrders(manager, tracker, bus, accounts, asyncio.sleep)
    made._tell = lambda *_: told()
    made._waited = lambda *_: told(True)
    made._tick = clock.monotonic()
    try:
        async with asyncio.timeout(5.0):
            await asyncio.gather(made._sweep("a", 1), made._sweep("b", 1))
            assert sorted(sent) == ["a1", "a2", "b1", "b2"]
            # 앞 회차가 보낸 a1과 a2는 확인이 아직 맡고 있어 이 회차가 보낸 것이 아니다
            opened += [order("a1"), order("a2")]
            manager.met["a3"] = order("a3")
            await made._sweep("a", 2)
        assert (sorted(sent), list(manager.met)) == (["a1", "a2", "b1", "b2"], ["a3"])
    finally:
        await confirm.close()
