"""취소가 증권사로 나간 때를 가상의 시계로 재는 틀 (#3946).

어댑터와 게이트웨이의 요청의 한도와 재시도의 쉼이 실제이고, 쉼은 모두가 쉴 때만 가장
이른 것까지 시계를 옮긴다. 모르는 주문은 답을 잃었지만 들어간 정정으로 만든다.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import json
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from ante.account.service import AccountService
from ante.bot import BotConfig
from ante.bot.providers.live import LiveOrderView, LivePortfolioView
from ante.core import clock
from ante.gateway.rate_limiter import RateLimitConfig
from ante.strategy import StrategyContext
from tests.unit._revised_rig import LIVING, Applied, Revised, fresh, lost
from tests.unit._stop_limit_rig import ACCOUNT, BOT, Hands, Script, _Answer
from tests.unit.test_bot_stop_cancels_orders import FakeDataProvider
from tests.unit.test_kis_order_outcome_unknown import _status

OTHER = "bot-b"
NEVER = 9999.0
"나가지 않은 취소의 때."
SLOT = 1.15
"요청의 한도의 창. 한 창에 셋이 나간다."
BOTS, STOP, SUSPEND = "bots", "stop", "suspend"
PAIR, HALT = "pair", "halt"
WITH_ACCOUNT, WITH_ALL = "with-account", "with-all"
"모르는 주문을 가진 봇의 정지와 계좌의 정지, 전체의 정지. 모르는 주문을 뒤에 낸다."
"두 봇을 함께 멈춤과 전체 정지. 아는 주문의 절반은 둘째 봇의 것이다."
FAILURES: dict[str, Callable[[], Any]] = {
    "5xx": _status(500, ""),
    "cut": lambda: ConnectionResetError(),
    "malformed": _status(200, json.dumps({"rt_cd": "0", "output": [{"odno": "1"}]})),
}
HUNG = "hung"
"조회가 답하지 않는다."
TOLD = "told"
"번호를 이미 아는 칸. 조회가 없다."


_WAIT = asyncio.wait


class _Hung:
    """오지 않는 답."""

    async def __aenter__(self) -> Any:
        await asyncio.Event().wait()

    async def __aexit__(self, *_: Any) -> None:
        return None


class Sleeps:
    """쉼을 모아 두었다가 돌 것도 기다릴 DB도 없을 때 가장 이른 것을 깨운다."""

    def __init__(self, manual: Any) -> None:
        self.clock, self.real = manual, asyncio.sleep
        self.waiting: list[tuple[float, int, asyncio.Future[None]]] = []
        self.order = itertools.count()
        self.busy = 0
        "DB의 스레드에 맡기고 아직 답을 받지 못한 일의 수."

    def count(self, connection: Any) -> None:
        """그 DB의 연결에 맡기는 일을 센다."""
        execute = connection._execute

        async def counted(*args: Any, **kwargs: Any) -> Any:
            self.busy += 1
            try:
                return await execute(*args, **kwargs)
            finally:
                self.busy -= 1

        connection._execute = counted

    async def sleep(self, delay: float, *_: Any) -> None:
        if delay <= 0:
            await self.real(0)
            return
        woken: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (self.clock.monotonic() + delay, next(self.order), woken)
        heapq.heappush(self.waiting, entry)
        await woken

    async def wait(self, waited: Any, *, timeout: float | None = None) -> Any:
        """기한이 있는 ``asyncio.wait``. 기한도 가상의 시계로 센다."""
        if timeout is None:
            return await _WAIT(waited)
        timer = asyncio.ensure_future(self.sleep(timeout))
        try:
            await _WAIT({*waited, timer}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
        done = {w for w in waited if w.done()}
        return done, set(waited) - done

    async def drive(self, *work: Awaitable[Any]) -> None:
        tasks = [asyncio.ensure_future(w) for w in work]
        try:
            async with asyncio.timeout(30.0):
                while not all(task.done() for task in tasks):
                    await self.real(0)
                    if self.busy or asyncio.get_running_loop()._ready:  # type: ignore[attr-defined]
                        await self.real(0.0005 if self.busy else 0)
                        continue
                    if not self.waiting:
                        await self.real(0.0005)
                        continue
                    at, _, woken = heapq.heappop(self.waiting)
                    self.clock.advance(max(0.0, at - self.clock.monotonic()))
                    if not woken.done():
                        woken.set_result(None)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def _orders(
    at: Revised, unknown: int, known: int, kind: str, *, last: bool
) -> list[Any]:
    """모르는 주문을 먼저(``last`` 면 뒤에) 낸다. 모르는 것과 아는 것의 ID를 준다."""
    made: list[list[str]] = [[], []]
    for _ in range(known if last else 0):
        await at.submit(quantity=1.0)
        made[1].append(at.order_id)
    for _ in range(unknown):
        await at.submit(quantity=1.0)
        at.exchange.revisions = [Applied(lost)]
        await at.modify()
        if kind == TOLD:
            number = next(reversed(at.exchange.orders))
            assert await at.desk.tracker.finish_modify(at.order_id, number)
        made[0].append(at.order_id)
    for _ in range(0 if last else known):
        await at.submit(quantity=1.0)
        made[1].append(at.order_id)
    return made


def _watch(at: Revised, sleeps: Sleeps, kind: str) -> dict[str, float]:
    """번호마다 처음 나간 취소의 때를 적고, 조회의 답을 그 꼴로 바꾼다."""
    exchange, desk = at.exchange, at.desk
    post, get = exchange.post, exchange.get
    began, sent = clock.monotonic(), dict[str, float]()

    def logged(url: str, headers: Mapping[str, str], json: Any, **_: Any) -> Any:
        sent.setdefault(json["ORGN_ODNO"], round(clock.monotonic() - began, 2))
        return post(url, headers, json)

    def asked(url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        if url.endswith(LIVING) and kind in FAILURES:
            exchange.asked += 1
            return _Answer(exchange, FAILURES[kind])
        if url.endswith(LIVING) and kind == HUNG:
            exchange.asked += 1
            return _Hung()
        return get(url, headers, params)

    exchange.post, exchange.get = logged, asked  # type: ignore[method-assign]
    broker = desk.broker
    broker._rate_limit_wait = type(broker)._rate_limit_wait.__get__(broker)
    broker._retry_handler._backoff_base = 1.0
    desk.gateway._default_rate_config = RateLimitConfig(3, 1)
    desk.gateway._rate_limiters.clear()
    return sent


async def _second_bot(at: Revised, orders: list[str]) -> None:
    """둘째 봇을 띄우고 그 주문들을 그 봇의 것으로 옮긴다."""
    desk = at.desk
    manager = desk.manager
    assert manager is not None
    await desk.treasury.allocate(OTHER, 100_000.0)
    bot = await manager.create_bot(
        BotConfig(
            bot_id=OTHER,
            strategy_id="s2",
            account_id=ACCOUNT,
            auto_restart=False,
            interval_seconds=3600,
        ),
        Script().strategy(),
        StrategyContext(
            bot_id=OTHER,
            data_provider=FakeDataProvider(),
            portfolio=LivePortfolioView(desk.treasury, desk.positions, ACCOUNT),
            order_view=LiveOrderView(desk.tracker, ACCOUNT),
        ),
    )
    held = asyncio.Event()

    async def resting(*_: Any) -> bool:
        await held.wait()
        return True

    bot._supervised_step = resting  # type: ignore[method-assign]
    await manager.start_bot(OTHER)
    for order_id in orders:
        await desk.db.execute(
            "UPDATE order_tracker SET bot_id = ? WHERE order_id = ?", (OTHER, order_id)
        )
    await desk.tracker._warm_open_cache()


async def _halt(at: Revised) -> None:
    """실제 계좌 서비스의 전체 정지와, 그것이 띄운 정리의 끝."""
    desk = at.desk
    service = AccountService(desk.db, desk.bus)
    await service.initialize()
    service._accounts[ACCOUNT] = desk.account
    await service.suspend_all(reason="test", suspended_by="test")
    await desk.swept()


async def cancel_times(
    path: Path, hands: Hands, how: str, unknown: int, known: int, kind: str = "ok"
) -> tuple[list[float], int]:
    """아는 주문마다 취소가 처음 나간 때와, 살아 있는 주문을 물은 수."""
    async with fresh(path, hands) as at:
        desk = at.desk
        strangers, ours = await _orders(
            at, unknown, known, kind, last=how in (WITH_ACCOUNT, WITH_ALL)
        )
        numbers = [(await desk.tracker.get(o)) for o in ours]
        if how in (PAIR, HALT, WITH_ACCOUNT, WITH_ALL):
            await _second_bot(at, ours[1::2])
        hands.clock.advance(120.0)
        sleeps, before = Sleeps(hands.clock), at.exchange.asked
        sent = _watch(at, sleeps, kind)
        for connection in (desk.db._writer, desk.db._reader):
            sleeps.count(connection)

        async def each(order_ids: list[str]) -> None:
            for order_id in order_ids:
                try:
                    await desk.gateway.cancel_order(order_id, account_id=ACCOUNT)
                except Exception:
                    continue

        real, asyncio.sleep = asyncio.sleep, sleeps.sleep  # type: ignore[assignment]
        if kind == HUNG:
            asyncio.wait = sleeps.wait  # type: ignore[assignment]
        try:
            if how == BOTS:
                await sleeps.drive(each(strangers), each(ours))
            elif how == STOP:
                assert desk.manager is not None
                await sleeps.drive(desk.manager.stop_bot(BOT))
            elif how == PAIR:
                assert desk.manager is not None
                stop = desk.manager.stop_bot
                await sleeps.drive(stop(BOT), stop(OTHER))
            elif how in (WITH_ACCOUNT, WITH_ALL):
                assert desk.manager is not None
                account = desk.suspend() if how == WITH_ACCOUNT else _halt(at)
                await sleeps.drive(desk.manager.stop_bot(BOT), account)
            elif how == HALT:
                await sleeps.drive(_halt(at))
            else:
                await sleeps.drive(desk.suspend())
        finally:
            asyncio.sleep, asyncio.wait = real, _WAIT
        times = [sent.get(r.broker_order_id, NEVER) for r in numbers if r is not None]
        return times, at.exchange.asked - before
