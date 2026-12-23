"""변형 — 머지하지 않는다. 데몬에 변형 하나를 켜 공통 판정이 실패하는 것을 본다.

``sitecustomize``가 임시 루트의 표식 파일을 볼 때만 싣는다. 파일에 변형의 이름이 있다.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Callable
from typing import Any

from ante.core.database import Database
from ante.ipc.server import IPCServer
from ante.trade.position import PositionHistory
from ante.treasury.treasury import Treasury


def _swap(cls: type, name: str, make: Callable[[Any], Any]) -> None:
    setattr(cls, name, make(cls.__dict__[name]))


async def _nothing(*args: Any, **kwargs: Any) -> None:
    return None


def _error_after_boot(start: Any) -> Any:
    async def wrapped(self: Any) -> Any:
        result = await start(self)
        logging.getLogger("ante.judge_mutation").error("변형: 기동 뒤의 오류")
        return result

    return wrapped


async def _boom() -> None:
    raise RuntimeError("변형: 잡히지 않는 예외")


def _lost_task_after_boot(start: Any) -> Any:
    async def wrapped(self: Any) -> Any:
        result = await start(self)
        asyncio.get_running_loop().create_task(_boom())
        return result

    return wrapped


def _spent_not_raised(settle: Any) -> Any:
    def wrapped(self: Any, event: Any, budget: Any, *args: Any) -> None:
        spent = budget.spent
        settle(self, event, budget, *args)
        budget.spent = spent

    return wrapped


def _reservation_row_kept(persist: Any) -> Any:
    async def wrapped(self: Any, order_id: str) -> None:
        if self._reservations.get(order_id) is not None:
            await persist(self, order_id)

    return wrapped


def _allocate_not_logged(log: Any) -> Any:
    async def wrapped(self: Any, *args: Any, **kwargs: Any) -> None:
        if "allocate" not in (*args, *kwargs.values()):
            await log(self, *args, **kwargs)

    return wrapped


def _one_more_held(update: Any) -> Any:
    async def wrapped(
        self: Any, bot: str, symbol: str, quantity: float, *args: Any, **kwargs: Any
    ) -> None:
        await update(self, bot, symbol, quantity + 1, *args, **kwargs)

    return wrapped


def _tracker_off_by_one(close: Any) -> Any:
    async def wrapped(self: Any) -> None:
        await self.execute(
            "UPDATE order_tracker SET recorded_filled_qty = recorded_filled_qty + 1"
            " WHERE status = 'filled'"
        )
        await close(self)

    return wrapped


def _settled_twice(apply: Any) -> Any:
    def wrapped(self: Any, event: Any, budget: Any, record: Any) -> Any:
        apply(self, event, budget, record)
        return apply(self, event, budget, record)

    return wrapped


MUTATIONS: dict[str, list[tuple[type, str, Callable[[Any], Any]]]] = {
    "log-error": [(IPCServer, "start", _error_after_boot)],
    "lost-task": [(IPCServer, "start", _lost_task_after_boot)],
    "R1": [(Treasury, "_settle_buy_fill", _spent_not_raised)],
    "R2": [(Treasury, "_persist_reservation", _reservation_row_kept)],
    "R3": [(Treasury, "_log_transaction", _allocate_not_logged)],
    "R4": [
        (Treasury, "release_reservation", lambda _: _nothing),
        (Treasury, "reclaim_bot_reservations", lambda _: _nothing),
    ],
    "R5": [(PositionHistory, "_update_position", _one_more_held)],
    "R6": [(Database, "close", _tracker_off_by_one)],
    "R7": [(Treasury, "_apply_fill_settlement", _settled_twice)],
}


def apply(name: str) -> None:
    for cls, attribute, make in MUTATIONS[name]:
        _swap(cls, attribute, make)
    print(f"judge mutation on: {name}", file=sys.stderr, flush=True)
