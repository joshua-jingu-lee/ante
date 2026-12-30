"""두 유형이 섞인 취소들이 증권사에 닿은 때를 가상의 시계로 재는 틀 (#3951).

봇, 감독자의 기한, 게이트웨이, 추적기, 남은 주문의 회차, 국내 어댑터와 요청의 한도와
차단기가 실제이고 증권사의 답과 시계만 가짜다. 고치기 전의 소스에서도 돌아서 새 이름을
쓰지 않는다. ``fixtures/halt_lanes_before.json`` 을 다시 뜨려면 고치기 전의 ``src`` 를
앞에 둔 ``PYTHONPATH`` 로 ``python -m tests.unit._halt_lanes <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from itertools import product
from pathlib import Path
from typing import Any

import aiohttp

from ante.account.service import AccountService
from ante.bot import BotConfig
from ante.bot.providers.live import LiveOrderView, LivePortfolioView
from ante.core import clock
from ante.eventbus.events import NotificationEvent, OrderCancelEvent
from ante.gateway.rate_limiter import RateLimitConfig
from ante.strategy import StrategyContext
from tests.conftest import ManualClock
from tests.unit._cancel_times import Sleeps
from tests.unit._kis_wire import refused, trip
from tests.unit._leftover_rig import leftovers
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    TEN,
    Desk,
    Hands,
    Script,
    signal,
    stop_limit,
    within,
)
from tests.unit.test_bot_stop_cancels_orders import FakeDataProvider

HALTS = ("stop", "delete", "account", "kill")
"``kill`` 은 실제 계좌 서비스의 전체 정지다."
STRATEGY = "strategy"
WAYS = (*HALTS, STRATEGY)
FULL = ("stop", "delete", "account", STRATEGY)
"모든 격자를 도는 길. 전체 정지는 계좌의 정지와 같은 정리라 주문 셋의 격자만 돈다."
OK, REFUSED, COLD, CUT, SILENT = "ok", "refused", "cold", "cut", "silent"
"""그 주문의 취소가 받는 답. 거부는 등록되지 않은 코드이고 ``cold`` 는 HTTP 500에
붙은 것이다. 답이 없으면 10초가 간다."""
LOST = "lost"
"9초 뒤에 끊기는 답. 차단기는 세지 않는다."
BUSY = "busy"
"첫 요청은 일시의 코드로 거부하고 그 뒤는 받는다."
UNREACHED = (CUT, SILENT)
CLOSED, HALF, NEARLY = None, "half", 58.0
"차단기의 처음. 수를 주면 그 초만큼 앞에 열렸다."
BACK, HORIZON = 100.0, 260.0
"정지 뒤 증권사가 모든 취소를 받기 시작하는 때와, 보기를 멈추는 때."
type Order = tuple[str, str, int]
"유형(``L``, ``S``), 취소의 답, 봇의 번호."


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
    """주문마다의 때(초). 없으면 그런 일이 없었다."""

    first: list[float | None]
    "정지나 전략의 취소가 처음 나간 때. 남은 주문의 회차의 것은 뺀다."
    done: list[float | None]
    "증권사가 취소를 받은 때."
    opened: list[float] = field(default_factory=list)
    "그동안 차단기가 열린 때."
    told: list[list[str]] = field(default_factory=list)
    "전략이 받은 ``cancel_failed`` 의 사유."
    failed: int = 0
    "정리의 알림에 적힌 실패의 수를 더한 것."
    ended: float = 0.0
    "정지의 부름이 돌아온 때."
    rounds: list[float] = field(default_factory=list)
    "남은 주문의 회차가 시작한 때."
    left: int = 0
    "끝난 뒤 남은 줄의 태스크."
    sent: list[float] = field(default_factory=list)
    "증권사가 취소의 요청을 받은 때."
    overran: int = 0
    "기한을 넘겨 뒤에서 이어진 정리의 단계의 수."


async def _bots(desk: Desk, count: int) -> tuple[list[Any], list[Script]]:
    """첫 봇에 봇을 더한다. 실행은 붙들어 둔다. 봇들과 그 전략의 각본을 준다."""
    manager, bots, scripts = desk.manager, [desk.bot], [desk.script]
    assert manager is not None
    for number in range(1, count):
        bot_id, script = f"bot-{number}", Script()
        await desk.treasury.allocate(bot_id, 100_000.0)
        bot = await manager.create_bot(
            BotConfig(
                bot_id=bot_id,
                strategy_id=f"s-{number}",
                account_id=ACCOUNT,
                auto_restart=False,
                interval_seconds=3600,
            ),
            script.strategy(),
            StrategyContext(
                bot_id=bot_id,
                data_provider=FakeDataProvider(),
                portfolio=LivePortfolioView(desk.treasury, desk.positions, ACCOUNT),
                order_view=LiveOrderView(desk.tracker, ACCOUNT),
            ),
        )

        async def resting(*_: Any) -> bool:
            await asyncio.Event().wait()
            return True

        bot._supervised_step = resting  # type: ignore[method-assign]
        await manager.start_bot(bot_id)
        bots.append(bot)
        scripts.append(script)
    return bots, scripts


async def _cancel_all(bot: Any, ids: list[str]) -> None:
    for order_id in ids:
        bot._ctx.cancel_order(order_id, reason="test")
    await bot._publish_actions(bot._ctx._drain_actions(), run=bot._run)


async def halted(
    path: Path,
    how: str,
    orders: list[Order],
    *,
    breaker: float | str | None = CLOSED,
    back: float = BACK,
    horizon: float = HORIZON,
    shut_at: float | None = None,
    again_at: float | None = None,
    by_orders: bool = False,
) -> Seen:
    """주문들을 걸고 그 길로 거둔 뒤 ``horizon`` 까지 본다.

    ``shut_at`` 을 주면 그때 서버를 끄고 끝난 때까지만 본다. ``again_at`` 을 주면
    전략이 그때 열린 주문의 취소를 다시 낸다. ``by_orders`` 면 차단기를 조회가 아니라
    주문의 길의 실패로 연다.
    """
    hands = Hands(path)
    manual = hands.clock = ManualClock(TEN)
    with clock.use_clock(manual):
        desk = await hands.boot()
        try:
            cell = _Cell(desk, manual, how, orders)
            await cell.arrange(breaker, back, by_orders)
            return await cell.run(horizon, shut_at, again_at)
        finally:
            await within(desk.shut())


class _Cell:
    def __init__(
        self, desk: Desk, manual: ManualClock, how: str, orders: list[Order]
    ) -> None:
        self.desk, self.manual, self.how, self.orders = desk, manual, how, orders
        self.sleeps = Sleeps(manual)
        self.seen = Seen([None] * len(orders), [None] * len(orders))
        self.seen.told = [[] for _ in orders]
        self.retried: set[str] = set()
        self.hurried: set[int] = set()

    async def arrange(
        self, breaker: float | str | None, back: float, by_orders: bool = False
    ) -> None:
        desk, orders = self.desk, self.orders
        self.bots, self.scripts = await _bots(desk, 1 + max(bot for *_, bot in orders))
        self.ids = ids = await desk.give(
            *[stop_limit() if k == "S" else signal("limit") for k, *_ in orders]
        )
        for order_id, (*_, bot) in zip(ids, orders, strict=True):
            if bot:
                await desk.db.execute(
                    "UPDATE order_tracker SET bot_id = ? WHERE order_id = ?",
                    (self.bots[bot].bot_id, order_id),
                )
        await desk.tracker._warm_open_cache()
        self.manual.advance(120.0)
        records = [await desk.tracker.get(order_id) for order_id in ids]
        self.numbers = [r.broker_order_id for r in records if r is not None]
        self._pace()
        self._watch()
        broken = desk.broker.circuit_breaker
        if breaker is not CLOSED:
            while broken._state != "open":
                broken.record_failure()
            if by_orders:
                trip(broken)
            self.manual.advance(60.0 if breaker == HALF else float(breaker))
            assert (broken.state == "half_open") is (breaker == HALF)
        transition = broken._transition

        def traced(new: Any, why: str) -> None:
            transition(new, why)
            if new == "open":
                self.seen.opened.append(self.now())

        broken._transition = traced
        self.began, self.back = clock.monotonic(), back

    def now(self) -> float:
        return round(clock.monotonic() - self.began, 1)

    def _pace(self) -> None:
        """한도와 백오프는 실제의 값이고, 감독자의 기한도 가상의 시계로 센다."""
        desk = self.desk
        broker, manager = desk.broker, desk.manager
        assert manager is not None
        broker._rate_limit_wait = type(broker)._rate_limit_wait.__get__(broker)
        broker._retry_handler._backoff_base = 1.0
        desk.gateway._default_rate_config = RateLimitConfig(3, 1)
        desk.gateway._rate_limiters.clear()
        self.works = leftovers(desk)
        sweep = self.works._sweep

        async def counted(account_id: str, number: int) -> None:
            self.seen.rounds.append(self.now())
            await sweep(account_id, number)

        self.works._sweep = counted  # type: ignore[method-assign]
        self.timed = [self.works, manager]
        self.timed += [*manager._executors.values(), *manager._supervisors.values()]
        for executor in manager._executors.values():
            self._count_overruns(executor)
        for connection in (desk.db._writer, desk.db._reader):
            self.sleeps.count(connection)

    def _count_overruns(self, executor: Any) -> None:
        keep = executor._keep

        def counted(task: Any) -> None:
            self.seen.overran += 1
            keep(task)

        executor._keep = counted

    def _watch(self) -> None:
        exchange, bus = self.desk.exchange, self.desk.bus

        def post(url: str, headers: Mapping[str, str], json: Any, **_: Any) -> Any:
            index = self.numbers.index(json["ORGN_ODNO"])
            self.seen.sent.append(self.now())
            if self.ids[index] not in self.retried and self.seen.first[index] is None:
                self.seen.first[index] = self.now()
            answer = OK if self.now() >= self.back else self.orders[index][1]
            if answer == SILENT:
                return _Slow(self.sleeps, TimeoutError, 10.0)
            if answer == BUSY:
                again = index in self.hurried
                self.hurried.add(index)
                answer = OK if again else BUSY
            if answer == BUSY:
                return _Slow(self.sleeps, refused("EGW00201"), 0.1)
            if answer == LOST:
                return _Slow(self.sleeps, aiohttp.ServerDisconnectedError, 9.0)
            if answer == CUT:
                return _Slow(self.sleeps, ConnectionResetError, 0.1)
            if answer != OK:
                no = refused("ZZZZ9999", 500 if answer == COLD else 200)
                return _Slow(self.sleeps, no, 0.1)
            if self.seen.done[index] is None:
                self.seen.done[index] = self.now()
            return _Slow(self.sleeps, exchange._cancel(json), 0.1)

        def asked(event: Any) -> None:
            mark = self.retried.add if event.retry else self.retried.discard
            mark(event.order_id)

        def told(event: Any) -> None:
            if event.title in (
                "봇 정리 미완 — 직접 확인 필요",
                "계좌 정지 — 주문 정리 결과",
            ):
                self.seen.failed += int(event.message.split("(실패 ")[1].split("건")[0])

        exchange.post = post  # type: ignore[method-assign, assignment]
        bus.subscribe(OrderCancelEvent, asked, priority=1000)
        bus.subscribe(NotificationEvent, told, priority=1000)

    async def _halt(self) -> None:
        manager = self.desk.manager
        assert manager is not None
        if self.how in ("account", "kill"):
            self.desk.swept = self._swept  # type: ignore[method-assign]
            try:
                await (self.desk.suspend() if self.how == "account" else self._kill())
            finally:
                del self.desk.swept
            self.seen.ended = self.now()
            return
        works = []
        for number, bot in enumerate(self.bots):
            if self.how == "stop":
                works.append(manager.stop_bot(bot.bot_id))
            elif self.how == "delete":
                works.append(manager.delete_bot(bot.bot_id))
            else:
                mine = zip(self.ids, self.orders, strict=True)
                works.append(_cancel_all(bot, [i for i, o in mine if o[2] == number]))
        # 남은 주문이 있어 멈춘 삭제는 거부로 끝난다
        await asyncio.gather(*works, return_exceptions=self.how == "delete")
        self.seen.ended = self.now()

    async def _swept(self) -> None:
        """계좌의 정리의 끝을 가상의 시계로 기다린다. 실제 시간이면 그 때가 흔들린다."""
        manager = self.desk.manager
        assert manager is not None
        while manager._settling or manager._suspension_cleanups:
            await self.sleeps.sleep(0.1)

    async def _kill(self) -> None:
        desk = self.desk
        service = AccountService(desk.db, desk.bus)
        await service.initialize()
        service._accounts[ACCOUNT] = desk.account
        await service.suspend_all(reason="test", suspended_by="test")
        await desk.swept()

    async def _until(self, at: float) -> None:
        if (left := at - self.now()) > 0:
            await self.sleeps.sleep(left)

    async def _again(self, at: float) -> None:
        await self._until(at)
        opened = {r.order_id for r in await self.desk.open_orders()}
        await _cancel_all(self.bots[0], [i for i in self.ids if i in opened])

    async def _work(
        self, horizon: float, shut_at: float | None, again_at: float | None
    ) -> None:
        manager = self.desk.manager
        assert manager is not None
        self.works.start()
        halting = asyncio.ensure_future(self._halt())
        try:
            if again_at is not None:
                await halting
                await self._again(again_at)
            await self._until(horizon if shut_at is None else shut_at)
            if shut_at is not None:
                await manager.stop_all()
                # 끝난 뒤에 나간 것이 있으면 여기서 드러난다
                await self.sleeps.sleep(30.0)
                self.seen.left = sum(
                    ".lane" in getattr(task.get_coro(), "__qualname__", "")
                    for task in asyncio.all_tasks()
                )
        finally:
            halting.cancel()
            await asyncio.gather(halting, return_exceptions=True)
            tasks = self.works.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run(
        self, horizon: float, shut_at: float | None, again_at: float | None
    ) -> Seen:
        kept = [owner._sleep for owner in self.timed]
        real, asyncio.sleep = asyncio.sleep, self.sleeps.sleep  # type: ignore[assignment]
        for owner in self.timed:
            owner._sleep = self.sleeps.sleep
        try:
            await self.sleeps.drive(self._work(horizon, shut_at, again_at))
        finally:
            asyncio.sleep = real
            for owner, sleep in zip(self.timed, kept, strict=True):
                owner._sleep = sleep
        for update in [u for script in self.scripts for u in script.updates]:
            if update["status"] == "cancel_failed":
                index = self.ids.index(update["order_id"])
                self.seen.told[index].append(update["reason"])
        return self.seen


# ── 격자 ──


@dataclass(frozen=True)
class Grid:
    """한 칸. ``name`` 이 고정 자료의 열쇠다."""

    how: str
    orders: tuple[Order, ...]
    breaker: float | str | None
    shut_at: float | None = None

    @property
    def name(self) -> str:
        shown = " ".join(f"{k}{bot}:{answer}" for k, answer, bot in self.orders)
        shut = "" if self.shut_at is None else f" | 종료 {self.shut_at:g}"
        return f"{self.how} | {self.breaker} | {shown}{shut}"

    @property
    def bots(self) -> int:
        return 1 + max(bot for *_, bot in self.orders)

    @property
    def torn(self) -> bool:
        """봇이 여럿이고 차단기가 첫 취소들이 몰리는 2초 안에 회복되는 칸.

        회복된 자리를 어느 봇의 취소가 잡는지가 DB의 답의 차례로 갈려, 같은 칸에서도
        막히는 주문이 바뀐다. 고치기 전의 소스도 그렇다. 그래서 때를 얼리지 않는다.
        """
        return self.bots > 1 and self.breaker == NEARLY

    @property
    def reached(self) -> bool:
        """답이 없거나 끊긴 취소가 없는 칸."""
        return not any(answer in UNREACHED for _, answer, _ in self.orders)


STATES: tuple[float | str | None, ...] = (CLOSED, 0.0, 40.0, 55.0, HALF)


def three() -> list[Grid]:
    """봇 하나에 주문 셋. 유형과 답과 차단기의 처음의 곱."""
    kinds = [("L", OK), ("L", REFUSED), ("L", CUT), ("S", OK), ("S", SILENT)]
    return [
        Grid(how, tuple((k, a, 0) for k, a in orders), breaker)
        for how in WAYS
        for orders in product(kinds, repeat=3)
        if len({k for k, _ in orders}) == 2 and any(a == OK for _, a in orders)
        for breaker in (CLOSED, 0.0, 40.0)
    ]


def dead(
    bots: tuple[int, ...],
    counts: tuple[int, ...],
    states: tuple[float | str | None, ...],
) -> list[Grid]:
    """봇마다 이미 끝난 주문 몇과 살아 있는 주문 하나. 그 자리는 앞, 가운데, 뒤다."""
    made: dict[str, Grid] = {}
    for how, many, count, gone, alive, place, breaker in product(
        FULL,
        bots,
        counts,
        (("L", REFUSED), ("L", COLD), ("L", SILENT), ("S", REFUSED), ("S", SILENT)),
        ("L", "S"),
        (0, 1, 2),
        states,
    ):
        one = [gone] * count
        one.insert(count * place // 2, (alive, OK))
        orders = tuple((k, a, bot) for bot in range(many) for k, a in one)
        grid = Grid(how, orders, breaker)
        made[grid.name] = grid
    return list(made.values())


def between() -> list[Grid]:
    """닿지 못하는 지정가 사이에 받아들여지는 스톱지정가가 낀 칸."""
    cut, held = ("L", CUT, 0), ("S", OK, 0)
    rows = [(cut, held) * many + (("L", OK, 0),) for many in (2, 3)]
    return [Grid(how, row, CLOSED) for how in FULL for row in rows]


def shut() -> list[Grid]:
    """정지와 계좌의 정지의 도중에 서버를 끄는 칸."""
    halts = [g for g in three() if g.how in ("stop", "account") and g.breaker is None]
    return [replace(g, shut_at=at) for g in halts for at in (0.5, 5.0, 12.0, 35.0)]


def grids() -> list[Grid]:
    """견주는 모든 칸."""
    cells = [
        *between(),
        *shut(),
        *three(),
        *dead((1,), (0, 1, 2, 3, 5), (CLOSED, 40.0)),
        *dead((1,), (1, 3), (55.0, HALF)),
        *dead((2,), (1, 3), (CLOSED, 40.0)),
        *dead((4,), (1, 2), (CLOSED,)),
        *dead((2,), (1, 3), (NEARLY,)),
    ]
    return list({cell.name: cell for cell in cells}.values())


async def measure(path: Path, cells: list[Grid]) -> dict[str, Seen]:
    """칸마다 새 DB로 돌린다."""
    seen: dict[str, Seen] = {}
    for number, grid in enumerate(cells):
        file = path / f"{number}.db"
        seen[grid.name] = await halted(
            file,
            grid.how,
            list(grid.orders),
            breaker=grid.breaker,
            shut_at=grid.shut_at,
        )
        for made in path.glob(f"{number}.db*"):
            made.unlink()
    return seen


async def _write(target: Path) -> None:
    with tempfile.TemporaryDirectory() as made:
        seen = await measure(Path(made), [g for g in grids() if not g.torn])
    rows = []
    for name, s in seen.items():
        times = json.dumps([s.first, s.done], separators=(",", ":"))
        rows.append(f"{json.dumps(name, ensure_ascii=False)}: {times}")
    target.write_text("{\n" + ",\n".join(rows) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(_write(Path(sys.argv[1])))
