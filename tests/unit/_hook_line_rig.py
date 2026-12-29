"""전략의 훅이 붙들린 동안 공용의 길이 가는지 보는 틀 (#3983).

``_stop_limit_rig`` 의 실전의 길에 같은 계좌의 둘째 봇을 더한다. 붙드는 봇의 첫 훅이
``SHAPES`` 의 꼴로 돌고, 길마다 그 훅을 놓기 전에 끝나야 하는 일을 ``done`` 이 본다.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from ante.account.models import AccountStatus
from ante.account.service import AccountService
from ante.bot import BotConfig
from ante.bot.providers.live import LiveOrderView, LivePortfolioView
from ante.eventbus.events import (
    AccountSuspendedEvent,
    ExternalSignalEvent,
    OrderFilledEvent,
    OrderRequestEvent,
)
from ante.strategy import Signal, Strategy, StrategyContext, StrategyMeta
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import RECORDING, Stack, count
from tests.unit._leftover_rig import launch
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    LIMIT,
    NO,
    SYMBOL,
    Desk,
    Hands,
    signal,
    within,
)
from tests.unit.test_account_suspend_all_blocks_first import _make_account
from tests.unit.test_bot_stop_cancels_orders import FakeDataProvider

OTHER = "bot2"
HOOKS = ["on_fill", "on_order_update"]
SHAPES = ["returns", "raises", "cut", "slow", "never", "ignores"]
HOLDING = SHAPES[3:]
"놓아 줄 때까지 끝나지 않는 꼴."
QUIET = 3_600.0


class Hook:
    """첫 부름에만 ``shape`` 으로 도는 훅. ``go`` 를 열면 놓아 준다."""

    def __init__(self, shape: str) -> None:
        self.shape = shape
        self.entered = asyncio.Event()
        self.go = asyncio.Event()
        self.ended = False
        self.cuts = 0

    async def run(self) -> None:
        if self.entered.is_set():
            return
        self.entered.set()
        try:
            await self._run()
        finally:
            self.ended = True

    async def _run(self) -> None:
        if self.shape == "raises":
            raise RuntimeError("전략의 가짜 실패")
        if self.shape == "cut":
            child = asyncio.ensure_future(asyncio.sleep(QUIET))
            child.cancel()
            await child
        elif self.shape in ("slow", "never"):
            await self.go.wait()
        elif self.shape == "ignores":
            while not self.go.is_set():
                try:
                    await self.go.wait()
                except asyncio.CancelledError:
                    self.cuts += 1


class Player:
    """봇 하나의 전략이 받은 것과 낼 후속 주문."""

    def __init__(self) -> None:
        self.on_fill: Callable[[], Awaitable[None]] | None = None
        self.on_update: Callable[[], Awaitable[None]] | None = None
        self.update_on, self.update_side = "", ""
        self.gives: list[Signal] = []
        self.follow: list[Signal] = []
        self.every: list[Signal] = []
        self.fills: list[str] = []
        self.updates: list[tuple[str, str]] = []

    def strategy(self) -> type[Strategy]:
        player = self

        class Played(Strategy):
            meta = StrategyMeta(
                name="played",
                version="1.0.0",
                description="test",
                accepts_external_signals=True,
            )

            async def on_step(self, context: Any) -> list[Signal]:
                return []

            async def on_data(self, data: dict[str, Any]) -> list[Signal]:
                gives, player.gives = player.gives, []
                return gives

            async def on_fill(self, fill: dict[str, Any]) -> list[Signal]:
                return await player.filled(fill)

            async def on_order_update(self, update: dict[str, Any]) -> None:
                await player.updated(update)

        return Played

    async def filled(self, fill: dict[str, Any]) -> list[Signal]:
        self.fills.append(fill["fill_dedup_key"])
        follow, self.follow = self.follow, []
        if self.on_fill is not None:
            await self.on_fill()
        return [*follow, *self.every]

    async def updated(self, update: dict[str, Any]) -> None:
        self.updates.append((update["order_id"], update["status"]))
        hit = update["status"] == self.update_on
        if hit and self.update_side in ("", update["side"]) and self.on_update:
            await self.on_update()

    def put_on(self, bot: Any) -> None:
        """이미 선 봇의 전략의 두 훅을 갈아 끼운다."""
        player = self

        async def on_fill(_: Any, fill: dict[str, Any]) -> list[Signal]:
            return await player.filled(fill)

        async def on_order_update(_: Any, update: dict[str, Any]) -> None:
            await player.updated(update)

        kind = type(bot.strategy)
        kind.on_fill = on_fill
        kind.on_order_update = on_order_update


class Pair:
    """실전의 봇 둘. 앞의 봇의 훅이 붙들리고 뒤의 봇이 피해를 본다."""

    def __init__(self, desk: Desk, hands: Hands) -> None:
        self.desk, self.hands = desk, hands
        self.mine, self.other = Player(), Player()
        self.hook = Hook("returns")
        self.work: list[asyncio.Task[Any]] = []
        self.mine.put_on(desk.bot)

    async def open(self) -> Pair:
        desk = self.desk
        manager = desk.manager
        assert manager is not None
        await desk.treasury.allocate(OTHER, 1_000_000.0)
        self.bot2 = await manager.create_bot(
            BotConfig(
                bot_id=OTHER,
                strategy_id="s2",
                account_id=ACCOUNT,
                auto_restart=False,
                interval_seconds=3600,
            ),
            self.other.strategy(),
            StrategyContext(
                bot_id=OTHER,
                data_provider=FakeDataProvider(),
                portfolio=LivePortfolioView(desk.treasury, desk.positions, ACCOUNT),
                order_view=LiveOrderView(desk.tracker, ACCOUNT),
            ),
        )
        await manager.start_bot(OTHER)
        desk.publisher._drain_interval = QUIET
        return self

    async def close(self) -> None:
        """붙든 훅을 놓고 길의 끝을 기다린다."""
        self.hook.go.set()
        for task in self.work:
            await asyncio.wait({task}, timeout=5)
            if not task.done():
                task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*self.work, return_exceptions=True)

    # ── 주문과 체결 ──

    async def give_other(self, *signals: Signal) -> list[str]:
        """둘째 봇이 외부 시그널로 주문을 낸다."""
        asked: list[str] = []
        kind = OrderRequestEvent
        self.desk.bus.subscribe(kind, lambda e: asked.append(str(e.event_id)), 2000)
        self.other.gives = list(signals)
        event = ExternalSignalEvent(
            account_id=ACCOUNT, bot_id=OTHER, signal_id="s", symbol=SYMBOL
        )
        await within(self.bot2.on_external_signal(event))
        return asked[: len(signals)]

    async def fill(self, order_id: str, quantity: float = 1.0) -> None:
        """그 주문이 증권사에서 체결되고 폴러가 그것을 적는다(발행은 발행기가)."""
        record = await self.desk.tracker.get(order_id)
        assert record is not None
        self.desk.exchange.fill(quantity, odno=record.broker_order_id)
        await within(self.desk.poller._poll_and_apply())

    def hold(self, hook: str, shape: str, update_on: str = "cancelled") -> None:
        self.hook = Hook(shape)
        if hook == "on_fill":
            self.mine.on_fill = self.hook.run
        else:
            self.mine.on_update = self.hook.run
            self.mine.update_on = update_on

    def spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(coro)
        self.work.append(task)
        return task

    def unpublished(self) -> int:
        return count(self.desk.path, "fill_outbox WHERE published = 0")

    async def stuck_fill(self) -> None:
        """발행기가 낸 체결의 ``on_fill`` 에 첫째 봇이 붙들린다."""
        [bought] = await self.desk.give(signal("limit", quantity=2.0))
        await self.fill(bought)
        await self.desk.publisher.start()
        self.desk.publisher.notify()
        await until(self.hook.entered.is_set, "훅의 시작", seconds=5)

    def closed(self) -> bool:
        """두 봇의 열린 주문이 남지 않았다."""
        states = "status IN ('open', 'partially_filled')"
        return count(self.desk.path, f"order_tracker WHERE {states}") == 0


type Done = Callable[[], bool]
type Way = Callable[[Pair, str], Awaitable[Done]]


async def way_live(pair: Pair, hook: str) -> Done:
    """실전의 체결의 발행. 둘째 봇의 손절과 뒤의 체결의 정산까지 본다."""
    desk = pair.desk
    pair.other.follow = [signal("limit", "sell", 1.0)]
    if hook == "on_order_update":
        pair.mine.follow = [signal("limit", "sell", 1.0)]
        pair.mine.update_on, pair.mine.update_side = "submitted", "sell"
    [bought] = await desk.give(signal("limit", quantity=2.0))
    [theirs] = await pair.give_other(signal("limit", quantity=1.0))
    await pair.fill(bought)
    await pair.fill(theirs)
    await pair.fill(bought)
    before = len(desk.exchange.placed)
    own = int(hook == "on_order_update")
    await desk.publisher.start()
    desk.publisher.notify()

    def done() -> bool:
        return (
            pair.unpublished() == 0
            and len(pair.other.fills) == 1
            and len(desk.exchange.placed) == before + 1 + own
            and count(desk.path, "treasury_fill_dedup") == 3
        )

    return done


def _halting(run: Callable[[Pair], Awaitable[Any]], *, both: bool) -> Way:
    """멈춤이 열린 주문을 모두 취소하고 돌아온다."""

    async def way(pair: Pair, hook: str) -> Done:
        if hook == "on_fill":
            await pair.stuck_fill()
        orders = (signal("limit"), signal("limit"), signal("limit", "sell"))
        asked = await pair.desk.give(*orders)
        if both:
            asked += await pair.give_other(signal("limit"))
        task = pair.spawn(run(pair))

        def done() -> bool:
            left = ", ".join(f"'{o}'" for o in asked)
            cancelled = count(
                pair.desk.path,
                f"order_tracker WHERE status = 'cancelled' AND order_id IN ({left})",
            )
            return cancelled == len(asked) and task.done()

        return done

    return way


async def _stop(pair: Pair) -> Any:
    assert pair.desk.manager is not None
    return await pair.desk.manager.stop_bot(BOT)


async def _delete(pair: Pair) -> Any:
    assert pair.desk.manager is not None
    return await pair.desk.manager.delete_bot(BOT)


async def _account(pair: Pair) -> None:
    desk = pair.desk
    desk.account.status = AccountStatus.SUSPENDED
    event = AccountSuspendedEvent(account_id=ACCOUNT, reason="t", suspended_by="t")
    await desk.bus.publish(event)
    await desk.swept()


async def _kill(pair: Pair) -> None:
    desk = pair.desk
    service = AccountService(desk.db, desk.bus)
    await service.initialize()
    await service.create(_make_account(ACCOUNT))
    desk.account.status = AccountStatus.SUSPENDED
    await service.suspend_all(reason="halt", suspended_by="admin")
    await desk.swept()


async def _retry(pair: Pair) -> None:
    """거부된 정지 뒤의 두 회차."""
    desk, manager = pair.desk, pair.desk.manager
    assert manager is not None
    broker = desk.exchange
    answer = broker._cancel
    pair.hands.clock.advance(1.5)
    broker._cancel = lambda _: NO  # type: ignore[method-assign]
    try:
        await manager.stop_bot(BOT)
        await manager.stop_bot(OTHER)
    finally:
        broker._cancel = answer  # type: ignore[method-assign]
    for _ in range(2):
        pair.hands.clock.advance(60)
        for task in await launch(desk):
            pair.work.append(task)
            await asyncio.wait({task})


WAYS: dict[str, Way] = {
    "live": way_live,
    "stop": _halting(_stop, both=False),
    "delete": _halting(_delete, both=False),
    "account": _halting(_account, both=True),
    "kill": _halting(_kill, both=True),
    "retry": _halting(_retry, both=True),
}
"""다시 발행되는 가상의 체결은 ``virtual_way`` 가 따로 본다."""


async def virtual_way(
    stack: Stack, player: Player, held: Hook, hook: str
) -> tuple[Done, list[asyncio.Task[Any]]]:
    """끊긴 가상의 체결을 발행기가 다시 낸다. 뒤에 다른 계좌의 체결이 있다."""
    manager = stack.manager
    assert manager is not None
    player.put_on(manager.get_bot(BOT))
    if hook == "on_fill":
        player.on_fill = held.run
    else:
        player.follow = [signal("limit", quantity=1_000_000.0)]
        player.on_update, player.update_on = held.run, "rejected"
    cut = stack.watch.hold(RECORDING)
    run = asyncio.create_task(stack.order("buy", LIMIT))
    await within(cut.entered.wait())
    run.cancel()
    cut.release()
    await asyncio.wait({run}, timeout=10)
    assert run.cancelled() and player.fills == []
    seen: list[str] = []
    stack.bus.subscribe(OrderFilledEvent, lambda e: seen.append(e.order_id), 1000)
    payload = dict(account_id="other", order_id="late", bot_id="z")
    await stack.outbox.enqueue(
        fill_dedup_key="late", payload={**payload, "fill_dedup_key": "late"}
    )
    stack.publisher._drain_interval = QUIET
    await stack.publisher.start()
    stack.publisher.notify()

    def done() -> bool:
        left = count(stack.path, "fill_outbox WHERE published = 0")
        return left == 0 and "late" in seen

    return done, []


async def opened(desk: Desk, hands: Hands) -> AsyncIterator[Pair]:
    """``Pair`` 를 세우고, 끝에 붙든 것을 먼저 놓는다."""
    pair = await Pair(desk, hands).open()
    try:
        yield pair
    finally:
        await pair.close()


# ── 후속 주문과 봇의 때 ──


async def _nothing(_: Pair) -> None:
    return None


async def _restart(pair: Pair) -> None:
    assert pair.desk.manager is not None
    await _stop(pair)
    await pair.desk.manager.start_bot(BOT)


async def _fails_to_waiting(pair: Pair) -> None:
    """실행이 예외로 끝나 재시작을 기다린다."""
    desk = pair.desk
    desk.bot.config.auto_restart = True
    desk.script.boom = True
    desk.script.step.set()
    await until(lambda: desk.bot.status.value == "error", "재시작 대기")


async def _blocked(pair: Pair) -> None:
    """정지가 요청됐고 감독자가 아직 처리하지 않았다."""
    pair.desk.bot._blocked = lambda: True


TURNS: dict[str, Callable[[Pair], Awaitable[Any]]] = {
    "running": _nothing,
    "stopped": _stop,
    "restart-waiting": _fails_to_waiting,
    "blocked": _blocked,
    "deleting": _delete,
    "restarted": _restart,
}


async def follow_ups(pair: Pair, turn: str, held: int) -> list[str]:
    """체결 셋이 저마다 매도를 돌려준다. ``held`` 번째 훅이 도는 사이에 때를 바꾼다.

    매도가 증권사로 나간 체결의 차례를 낸다.
    """
    desk, mine = pair.desk, pair.mine
    entered, go = asyncio.Event(), pair.hook.go
    mine.every = [signal("limit", "sell", 1.0)]
    sent: list[str] = []

    async def on_fill() -> None:
        if len(mine.fills) == held:
            entered.set()
            await go.wait()

    def see(event: Any) -> None:
        if event.bot_id == BOT and event.side == "sell":
            sent.append(str(len(mine.fills)))

    mine.on_fill = on_fill
    desk.bus.subscribe(OrderRequestEvent, see, 2000)
    [bought] = await desk.give(signal("limit", quantity=3.0))
    for _ in range(3):
        await pair.fill(bought)
    before = len(desk.exchange.placed)
    await desk.publisher.start()
    desk.publisher.notify()
    await until(entered.is_set, "훅의 시작", seconds=5)
    await within(TURNS[turn](pair))
    go.set()
    await until(lambda: pair.unpublished() == 0, "발행의 끝", seconds=5)
    await quiet(desk.bot)
    assert len(desk.exchange.placed) - before == len(sent)
    return sent


async def quiet(bot: Any) -> None:
    """그 봇의 훅의 줄이 비기를 기다린다."""
    lines = [getattr(bot, name, None) for name in ("_fill_line", "_update_line")]
    await until(
        lambda: not any(line and (line._works or line._waiting) for line in lines),
        "훅의 줄이 빔",
        seconds=5,
    )
