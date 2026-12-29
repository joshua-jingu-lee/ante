"""두 유형이 섞인 취소들이 증권사에 닿은 때를 가상의 시계로 재는 틀 (#3951).

봇, 게이트웨이, 추적기, 국내 어댑터와 요청의 한도와 차단기가 실제이고 증권사의 답과
시계만 가짜다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ante.core import clock
from ante.gateway.rate_limiter import RateLimitConfig
from tests.conftest import ManualClock
from tests.unit._cancel_times import Sleeps
from tests.unit._kis_wire import refused
from tests.unit._leftover_rig import leftovers
from tests.unit._stop_limit_rig import (
    BOT,
    TEN,
    Desk,
    Hands,
    signal,
    stop_limit,
    within,
)

HALTS = ("stop", "delete", "account")
STRATEGY = "strategy"
OK, REFUSED, CUT, SILENT = "ok", "refused", "cut", "silent"
"그 주문의 취소가 받는 답. 거부는 등록되지 않은 코드이고, 답이 없으면 10초가 간다."


class _Slow:
    """그만큼 지난 뒤에 오는 답."""

    def __init__(self, sleeps: Sleeps, answer: Any, took: float) -> None:
        self._sleeps, self._answer, self._took = sleeps, answer, took

    async def __aenter__(self) -> Any:
        await self._sleeps.sleep(self._took)
        made = self._answer()
        if isinstance(made, BaseException):
            raise made
        return made

    async def __aexit__(self, *_: object) -> None:
        return None


@dataclass
class Seen:
    """주문마다 취소가 처음 나간 때(나가지 않았으면 없다)와 상태."""

    first: list[float | None]
    status: list[str]
    later: list[str]
    "멈춘 뒤 증권사가 돌아오고 남은 주문의 회차가 돈 뒤의 상태."


async def _halt(desk: Desk, how: str, ids: list[str]) -> None:
    assert desk.manager is not None
    if how == "stop":
        await desk.manager.stop_bot(BOT)
    elif how == "delete":
        await desk.manager.delete_bot(BOT)
    elif how == "account":
        await desk.suspend()
    else:
        for order_id in ids:
            desk.bot._ctx.cancel_order(order_id, reason="test")
        actions = desk.bot._ctx._drain_actions()
        await desk.bot._publish_actions(actions, run=desk.bot._run)


async def halted(
    path: Path,
    how: str,
    orders: list[tuple[str, str]],
    *,
    opened_ago: float | None = None,
    rounds: int = 3,
) -> Seen:
    """(유형, 취소의 답)의 주문들을 걸고 그 길로 거둔다.

    ``opened_ago`` 를 주면 그 초만큼 앞에 차단기가 열려 있었다.
    """
    hands = Hands(path)
    manual = hands.clock = ManualClock(TEN)
    with clock.use_clock(manual):
        desk = await hands.boot()
        try:
            return await _run(desk, manual, how, orders, opened_ago, rounds)
        finally:
            await within(desk.shut())


async def _run(
    desk: Desk,
    manual: ManualClock,
    how: str,
    orders: list[tuple[str, str]],
    opened_ago: float | None,
    rounds: int,
) -> Seen:
    ids = await desk.give(
        *[stop_limit() if k == "stop_limit" else signal(k) for k, _ in orders]
    )

    async def statuses() -> list[str]:
        return [await desk.status(order_id) for order_id in ids]

    numbers = [r.broker_order_id for r in await desk.open_orders()]
    answers = dict(zip(numbers, [answer for _, answer in orders], strict=True))
    sleeps, sent = Sleeps(manual), dict[str, float]()
    exchange, broker = desk.exchange, desk.broker
    back = False

    def post(url: str, headers: Mapping[str, str], json: Any) -> Any:
        number = json["ORGN_ODNO"]
        sent.setdefault(number, round(clock.monotonic() - began, 2))
        answer = OK if back else answers[number]
        if answer == SILENT:
            return _Slow(sleeps, TimeoutError, 10.0)
        if answer == CUT:
            return _Slow(sleeps, ConnectionResetError, 0.1)
        if answer == REFUSED:
            return _Slow(sleeps, refused("ZZZZ9999"), 0.1)
        return _Slow(sleeps, exchange._cancel(json), 0.1)

    exchange.post = post  # type: ignore[method-assign, assignment]
    broker._rate_limit_wait = type(broker)._rate_limit_wait.__get__(broker)
    broker._retry_handler._backoff_base = 1.0
    desk.gateway._default_rate_config = RateLimitConfig(3, 1)
    desk.gateway._rate_limiters.clear()
    if opened_ago is not None:
        while broker.circuit_breaker.state != "open":
            broker.circuit_breaker.record_failure()
        manual.advance(opened_ago)
    for connection in (desk.db._writer, desk.db._reader):
        sleeps.count(connection)

    async def turn() -> None:
        made = leftovers(desk)
        await made.launch()
        await asyncio.gather(*made._tasks.values())

    began = clock.monotonic()
    real, asyncio.sleep = asyncio.sleep, sleeps.sleep  # type: ignore[assignment]
    try:
        await sleeps.drive(_halt(desk, how, ids))
        first, status = [sent.get(n) for n in numbers], await statuses()
        back = True
        for _ in range(rounds):
            manual.advance(60.0)
            await sleeps.drive(turn())
        return Seen(first, status, await statuses())
    finally:
        asyncio.sleep = real
