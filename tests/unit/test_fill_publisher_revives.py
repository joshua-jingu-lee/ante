"""체결의 발행기는 끝나면 다시 뜨고, 훅의 어떤 끝에도 공용의 길이 멎지 않는다 (#3983).

칸마다 전략의 훅과 버스의 맨 구독자(전략의 훅이 아닌 처리기)의 짝을 둔다. ``ENDS`` 의
이름은 훅이 끝나는 꼴의 번호일 뿐이다.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import logging
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ante.main as main_module
from ante.bot.lifecycle import STEP_DEADLINE_SECONDS
from ante.bot.manager import StopCleanup
from ante.core.notice_interval import NOTICE_INTERVAL
from ante.core.uncancelled import run_to_end
from ante.db import migrations
from ante.eventbus import EventBus
from ante.eventbus.events import (
    NotificationEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
)
from ante.main import _shutdown
from ante.trade.fill_outbox import (
    LOOP_BACKOFF_MULTIPLIER_CAP,
    FillOutbox,
    FillOutboxPublisher,
)
from ante.update import checker
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import LIVE, count
from tests.unit._first_cancels import HALTS
from tests.unit._leftover_rig import refused_stop
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    Desk,
    Hands,
    desk,
    hands,
    signal,
    within,
)
from tests.unit.contracts.test_leftover_order_sites import calls
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _sources,
)
from tests.unit.test_hook_cancel_kills_nothing import (
    DRAIN,
    Hooks,
    _asks,
    _buy,
    _left,
    _round,
    _settled,
    cut_short,
    delivered,
    once,
    outbox,
    put,
)
from tests.unit.test_virtual_fill_overlap import Boot, boot

__all__ = ["boot", "desk", "hands", "outbox"]

TITLE = "체결의 발행기가 끝나 다시 띄움"
NAME = "fill-outbox-publisher"
WHO = ["hook", "bare"]
SOON = 0.02
LONG = 100.0

type End = Callable[[], Awaitable[None]]

_things: list[Any] = []


@pytest.fixture(autouse=True)
async def _let_go() -> AsyncIterator[None]:
    """테스트가 남긴 것을 닫는다."""
    yield
    while _things:
        with contextlib.suppress(BaseException):
            await _things.pop().aclose()


class Odd(BaseException):
    """예외도 취소도 아닌 끝."""


def _me() -> asyncio.Task[Any]:
    task = asyncio.current_task()
    assert task is not None
    return task


async def _shape_a1() -> None:
    _me().cancel()
    await asyncio.sleep(0)


async def _shape_a2() -> None:
    _me().cancel()


async def _shape_a3() -> None:
    _me().cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.sleep(0)


async def _shape_a4() -> None:
    parent = _me()

    async def child() -> None:
        parent.cancel()

    _task = asyncio.ensure_future(child())
    await asyncio.sleep(3600)


async def _shape_a5() -> None:
    asyncio.get_running_loop().call_later(0.002, _me().cancel)


async def _part_a6() -> AsyncIterator[int]:
    async with asyncio.timeout(0.004):
        while True:
            yield 1


async def _part_a7() -> AsyncIterator[int]:
    async def bad() -> None:
        await asyncio.sleep(0.004)
        raise ValueError

    async with asyncio.TaskGroup() as group:
        group.create_task(bad())
        while True:
            yield 1


async def _shape_a6() -> None:
    made = _part_a6()
    _things.append(made)
    await anext(made)


async def _shape_a7() -> None:
    made = _part_a7()
    _things.append(made)
    await anext(made)


async def _shape_a8() -> None:
    await asyncio.timeout(0.004).__aenter__()


async def _shape_b1() -> None:
    raise Odd


async def _shape_b2() -> None:
    async def bad() -> None:
        raise Odd

    async with asyncio.TaskGroup() as group:
        group.create_task(bad())


async def _shape_b3() -> None:
    raise GeneratorExit


OUTSIDE: dict[str, End] = {"b1": _shape_b1, "b2": _shape_b2}
"예외도 취소도 아닌 것으로 끝나는 꼴."
ENDS: dict[str, End] = {
    "a1": _shape_a1,
    "a2": _shape_a2,
    "a3": _shape_a3,
    "a4": _shape_a4,
    "a5": _shape_a5,
    "a6": _shape_a6,
    "a7": _shape_a7,
    "a8": _shape_a8,
    "b3": _shape_b3,
    **OUTSIDE,
}


def _in_turn(*ends: End) -> End:
    """부를 때마다 다음 꼴로 끝나고, 다 쓰면 그냥 돌아온다."""
    left = list(ends)

    async def ended() -> None:
        if left:
            await left.pop(0)()

    return ended


def _live() -> list[asyncio.Task[Any]]:
    return [t for t in asyncio.all_tasks() if t.get_name() == NAME and not t.done()]


def _nothing_left(publisher: FillOutboxPublisher) -> None:
    """발행기의 태스크와 예약이 하나도 남지 않았다."""
    assert _live() == []
    loop: Any = asyncio.get_running_loop()
    mine = [
        handle
        for handle in loop._scheduled
        if not handle.cancelled()
        and getattr(handle._callback, "__self__", None) is publisher
    ]
    assert mine == []


async def _tick(seconds: float = 0.0) -> None:
    """실제로 조금 쉰다."""
    await asyncio.sleep(seconds or 0.005)


def _end_fills_with(desk: Desk, who: str, end: End) -> Hooks:
    """체결의 훅이나, 훅의 뒤에서 도는 맨 구독자가 ``end`` 로 끝난다."""
    hooks = Hooks(fill=end if who == "hook" else None)
    hooks.put_on(desk.bot)
    if who == "bare":
        seen: set[str] = set()

        async def bare(event: Any) -> None:
            if event.bot_id == BOT and event.fill_dedup_key not in seen:
                seen.add(event.fill_dedup_key)
                await end()

        desk.bus.subscribe(OrderFilledEvent, bare, -10)
    return hooks


def _end_cancels_with(desk: Desk, who: str, end: End) -> Hooks:
    """주문 갱신의 훅이나 맨 구독자가 취소됨에서 ``end`` 로 끝난다."""
    hooks = Hooks(update=end if who == "hook" else None)
    hooks.put_on(desk.bot)
    if who == "bare":

        async def bare(_: Any) -> None:
            await end()

        desk.bus.subscribe(OrderCancelledEvent, bare, -10)
    return hooks


@pytest.fixture
async def publisher(outbox: FillOutbox) -> AsyncIterator[FillOutboxPublisher]:
    made = FillOutboxPublisher(outbox=outbox, eventbus=EventBus(), drain_interval=LONG)
    try:
        yield made
    finally:
        made._running = False
        for _ in range(10):
            for task in _live():
                task.cancel()
            await _tick()


# ── 다시 뜬다 ──


@pytest.mark.parametrize("who", WHO)
@pytest.mark.parametrize("end", ENDS)
async def test_the_fills_go_on_whatever_ends_the_publisher(
    desk: Desk, end: str, who: str
) -> None:
    """뒤의 체결과 미발행으로 남은 행이 나가고 훅과 정산은 한 번이다."""
    hooks = _end_fills_with(desk, who, _in_turn(ENDS[end], cut_short))
    crowd: list[int] = []
    desk.bus.subscribe(OrderFilledEvent, lambda _: crowd.append(len(_live())), 2000)
    seen = delivered(desk.bus)
    mine = await _buy(desk, 3)
    publisher = desk.publisher
    publisher._drain_interval = SOON
    await publisher.start()

    def empty() -> bool:
        return count(desk.path, "fill_outbox WHERE published = 0") == 0

    await until(empty, "앞의 행", seconds=10)
    await _tick(0.01)
    await put(desk.outbox, "late")
    publisher.notify()
    await until(empty, "뒤의 행", seconds=10)

    assert hooks.fills == mine
    assert set(seen) == {*mine, "other-0", "other-1", "other-2", "late"}
    assert set(crowd) == {1}
    _settled(desk, 3)
    await within(publisher.stop())
    _nothing_left(publisher)


async def test_an_end_inside_the_drain_or_a_stray_cancel_is_revived(
    outbox: FillOutbox,
    publisher: FillOutboxPublisher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    publisher._drain_interval = SOON
    seen = delivered(publisher._eventbus)
    fetch, broken = outbox.fetch_unpublished, [Odd()]

    async def fetching(limit: int = 100) -> list[dict[str, Any]]:
        if broken:
            raise broken.pop()
        return await fetch(limit)

    monkeypatch.setattr(outbox, "fetch_unpublished", fetching)
    await put(outbox, "one")
    await publisher.start()
    busy = publisher._drain_lock.locked
    await until(lambda: seen == ["one"] and not busy(), "첫 행", seconds=10)
    [task] = _live()
    task.cancel()
    await until(task.done, "밖에서 끊긴 태스크의 끝", seconds=10)
    await put(outbox, "two")
    await until(lambda: seen == ["one", "two"], "둘째 행", seconds=10)
    assert _live() != [task]


# ── 예외의 밖의 끝에도 드레인은 다음 행으로 간다 ──


@pytest.mark.parametrize("who", WHO)
@pytest.mark.parametrize("end", ["cut", *OUTSIDE])
async def test_the_drain_goes_on_in_the_same_task(
    desk: Desk, end: str, who: str
) -> None:
    """다시 뜨는 것에 기대지 않는다: 태스크가 그대로다."""
    ending = {"cut": cut_short, **OUTSIDE}[end]
    hooks = _end_fills_with(desk, who, ending)
    mine = await _buy(desk, 3)
    publisher = desk.publisher
    publisher._drain_interval = SOON
    await publisher.start()
    task = publisher._task
    await until(
        lambda: (
            count(desk.path, "fill_outbox WHERE published = 0") == 0
            or (task is not None and task.done())
        ),
        "모든 행",
        seconds=10,
    )
    assert publisher._task is task
    assert task is not None and not task.done()
    assert hooks.fills == mine
    _settled(desk, 3)


@pytest.mark.parametrize("end", OUTSIDE)
async def test_one_drain_sends_the_rows_behind_an_ended_one(
    outbox: FillOutbox, publisher: FillOutboxPublisher, end: str
) -> None:
    seen = delivered(publisher._eventbus)

    async def bare(event: Any) -> None:
        if event.order_id == "bad":
            await OUTSIDE[end]()

    publisher._eventbus.subscribe(OrderFilledEvent, bare)
    await put(outbox, "bad", "one", "two")
    assert await within(publisher.catch_up_once()) == 2
    assert seen == ["bad", "one", "two", "bad"]
    assert await _left(outbox) == ["bad"]


@pytest.mark.parametrize("who", WHO)
@pytest.mark.parametrize("end", ["cut", *OUTSIDE])
@pytest.mark.parametrize("halt", ["stop", "delete", "fault", "account", "retry"])
async def test_the_other_orders_are_cancelled_whatever_the_end(
    desk: Desk, hands: Hands, halt: str, end: str, who: str
) -> None:
    """첫 주문의 구독자가 어떻게 끝나도 나머지의 취소가 나가고 집계가 맞다."""
    ending = {"cut": cut_short, **OUTSIDE}[end]
    _end_cancels_with(desk, who, once(ending))
    orders = (signal("limit"), signal("limit"), signal("limit", "sell"))
    reply: Any = None
    if halt == "retry":
        asked = await refused_stop(desk, hands, *orders)
        await _round(desk, hands)
        asks = _asks(desk)
        await _round(desk, hands)
    else:
        asked = await desk.give(*orders)
        asks = _asks(desk)
        halting = asyncio.ensure_future(HALTS[halt](desk))
        await asyncio.wait({halting}, timeout=8)
        if not halting.done():
            desk.parked.fire(STEP_DEADLINE_SECONDS)
        reply = await within(halting)

    assert sorted(order for order, _ in asks) == sorted(asked)
    assert [await desk.status(order) for order in asked] == ["cancelled"] * 3
    if halt in ("stop", "delete"):
        assert isinstance(reply, StopCleanup)
        assert (reply.cancelled, reply.failed, reply.incomplete) == (3, 0, 0)


@pytest.mark.parametrize("who", WHO)
@pytest.mark.parametrize("end", ["a1", "b3"])
async def test_a_cleanup_that_was_ended_is_carried_on_by_the_rounds(
    desk: Desk, hands: Hands, end: str, who: str
) -> None:
    """그 회차가 끊긴 계좌의 정리는 남은 주문의 다시 취소가 잇는다."""
    _end_cancels_with(desk, who, once(ENDS[end]))
    asked = await desk.give(signal("limit"), signal("limit", "sell"))
    await desk.suspend()
    assert sorted([await desk.status(o) for o in asked]) == ["cancelled", "open"]
    for _ in range(2):
        await _round(desk, hands)
    assert [await desk.status(order) for order in asked] == ["cancelled"] * 2


@pytest.mark.parametrize("who", WHO)
async def test_a_cleanup_cancelled_from_outside_still_ends(
    desk: Desk, who: str
) -> None:
    """구독자가 어떻게 끝나도 밖에서 취소한 정리는 거기서 끝난다."""
    manager = desk.manager
    assert manager is not None
    inside = asyncio.Event()

    async def ending() -> None:
        inside.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise Odd from None

    _end_cancels_with(desk, who, ending)
    asked = await desk.give(signal("limit"), signal("limit", "sell"))
    asks = _asks(desk)
    suspending = asyncio.ensure_future(desk.suspend())
    await within(inside.wait())
    task = manager._suspension_cleanups[ACCOUNT]
    task.cancel()
    await asyncio.wait({task}, timeout=5)
    assert task.done()
    assert isinstance(task.exception(), Odd)
    await within(suspending)
    assert len(asks) == 1
    assert sorted([await desk.status(o) for o in asked]) == ["cancelled", "open"]


# ── 그대로 올라가는 것 ──


class Rows:
    """기다림이 없는 outbox. 코루틴을 손으로 돌릴 때 쓴다."""

    def __init__(self, *keys: str) -> None:
        self.left = list(keys)

    async def fetch_unpublished(self, limit: int = 100) -> list[dict[str, Any]]:
        return [
            {
                "id": number,
                "fill_dedup_key": key,
                "payload": json.dumps(
                    {
                        "account_id": "other",
                        "order_id": key,
                        "bot_id": "z",
                        "fill_dedup_key": key,
                    }
                ),
            }
            for number, key in enumerate(self.left)
        ]

    def is_held(self, _: str) -> bool:
        return False

    async def mark_published(self, _: int) -> None:
        self.left.pop(0)


def _by_hand(
    path: str, desk: Desk, handler: Any, record: Any
) -> Coroutine[Any, Any, Any]:
    """두 길 가운데 하나의 코루틴. 구독자에 닿을 때까지 기다림이 없다."""
    bus = EventBus()
    if path == "drain":
        bus.subscribe(OrderFilledEvent, handler)
        rows: Any = Rows("one", "two")
        return FillOutboxPublisher(outbox=rows, eventbus=bus)._drain()
    manager = desk.manager
    assert manager is not None
    from ante.eventbus.events import OrderCancelEvent

    bus.subscribe(OrderCancelEvent, handler)
    manager._eventbus = bus
    manager._still_open = _yes  # type: ignore[method-assign]
    return manager._request_cancel(record, "test")


async def _yes(_: str) -> bool:
    return True


RECORD = SimpleNamespace(account_id=ACCOUNT, bot_id=BOT, strategy_id="s1", order_id="o")


@pytest.mark.parametrize("path", ["drain", "exit"])
@pytest.mark.parametrize("end", [KeyboardInterrupt, SystemExit, GeneratorExit])
async def test_what_ends_the_process_goes_up(
    desk: Desk, path: str, end: type[BaseException]
) -> None:
    async def handler(_: Any) -> None:
        raise end

    bus = desk.bus
    work = _by_hand(path, desk, handler, RECORD)
    try:
        with pytest.raises(end):
            work.send(None)
    finally:
        assert desk.manager is not None
        desk.manager._eventbus = bus


@pytest.mark.parametrize("path", ["drain", "exit"])
async def test_a_closed_coroutine_closes(desk: Desk, path: str) -> None:
    """구독자를 기다리던 코루틴을 닫으면 거기서 끝난다."""

    async def handler(_: Any) -> None:
        await asyncio.get_running_loop().create_future()

    bus = desk.bus
    work = _by_hand(path, desk, handler, RECORD)
    try:
        work.send(None)
        work.close()
    finally:
        assert desk.manager is not None
        desk.manager._eventbus = bus


# ── 간격과 알림 ──


class LoopTime:
    """루프의 시각을 손으로 앞당긴다."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._real = self.loop.time
        self._ahead = 0.0
        self.loop.time = lambda: self._real() + self._ahead  # type: ignore[method-assign]

    def advance(self, seconds: float) -> None:
        self._ahead += seconds

    def restore(self) -> None:
        self.loop.time = self._real  # type: ignore[method-assign]


@pytest.fixture
async def loop_time() -> AsyncIterator[LoopTime]:
    made = LoopTime()
    try:
        yield made
    finally:
        made.restore()


@pytest.fixture
def notices(publisher: FillOutboxPublisher) -> list[NotificationEvent]:
    told: list[NotificationEvent] = []
    publisher._eventbus.subscribe(NotificationEvent, told.append)
    return told


@pytest.fixture
def broken(outbox: FillOutbox, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """``on`` 인 동안 드레인이 뜻밖의 것으로 끝난다. ``tried`` 는 시도의 수다."""
    state = SimpleNamespace(on=True, tried=0)
    fetch = outbox.fetch_unpublished

    async def fetching(limit: int = 100) -> list[dict[str, Any]]:
        state.tried += 1
        if state.on:
            raise Odd
        return await fetch(limit)

    monkeypatch.setattr(outbox, "fetch_unpublished", fetching)
    yield state


async def _ended(publisher: FillOutboxPublisher) -> float:
    """예약이 서기를 기다려 남은 초를 낸다."""
    await until(
        lambda: publisher._revival is not None and not _live(),
        "다시 띄우기의 예약",
        seconds=5,
    )
    assert _live() == []
    assert publisher._revival is not None
    return publisher._revival.when() - asyncio.get_running_loop().time()


async def test_the_gaps_grow_to_a_cap_and_it_never_gives_up(
    outbox: FillOutbox,
    publisher: FillOutboxPublisher,
    loop_time: LoopTime,
    notices: list[NotificationEvent],
    broken: Any,
    manual_clock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """끝나자마자 다시 끝나도 간격만큼 쉰다. 행이 발행되면 처음의 간격부터다."""
    await publisher.start()
    publisher.notify()
    gaps: list[float] = []
    with caplog.at_level(logging.ERROR, logger="ante.trade.fill_outbox"):
        for turn in range(1, 21):
            left = await _ended(publisher)
            gaps.append(round(left / LONG))
            loop_time.advance(left - 5)
            await _tick()
            assert broken.tried == turn
            broken.on = turn != 20
            loop_time.advance(6)
            await until(lambda t=turn: broken.tried > t, "다음 시도", seconds=5)
    assert gaps == [1, 2, 4, *[LOOP_BACKOFF_MULTIPLIER_CAP] * 17]
    logs = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(logs) == 20
    assert all("Odd" in r.getMessage() and r.exc_info for r in logs)

    [told] = notices
    assert (told.title, told.level, told.category) == (TITLE, "error", "system")
    for part in ("Odd", "미발행", "서버 로그"):
        assert part in told.message

    await put(outbox, "one")
    publisher.notify()
    await until(lambda: broken.tried >= 23, "발행한 드레인", seconds=5)
    assert await _left(outbox) == []
    broken.on = True
    publisher.notify()
    assert round(await _ended(publisher) / LONG) == 1


async def test_the_gaps_grow_when_a_look_sends_nothing(
    outbox: FillOutbox, publisher: FillOutboxPublisher, loop_time: LoopTime
) -> None:
    """행을 읽었어도 발행하지 못하고 끝나면 간격은 상한까지 는다."""
    tried = delivered(publisher._eventbus)
    publisher._eventbus.subscribe(OrderFilledEvent, lambda _: _shape_b3())
    await put(outbox, "bad")
    await publisher.start()
    publisher.notify()
    gaps: list[int] = []
    for turn in range(1, 7):
        left = await _ended(publisher)
        gaps.append(round(left / LONG))
        assert len(tried) == turn
        loop_time.advance(left + 1)
        await until(lambda n=turn: len(tried) > n, "다음 시도", seconds=5)
    assert gaps == [1, 2, 4, 8, 8, 8]


async def test_a_publisher_that_sends_a_row_and_ends_comes_back_every_interval(
    outbox: FillOutbox,
    publisher: FillOutboxPublisher,
    loop_time: LoopTime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """알려진 한계: 행을 내고 끝나기를 되풀이하면 간격이 늘지 않는다."""
    fetch = outbox.fetch_unpublished

    async def fetching(limit: int = 100) -> list[dict[str, Any]]:
        if rows := await fetch(limit):
            return rows
        raise Odd

    monkeypatch.setattr(outbox, "fetch_unpublished", fetching)
    seen = delivered(publisher._eventbus)
    await put(outbox, "k0")
    await publisher.start()
    publisher.notify()
    gaps: list[int] = []
    for turn in range(1, 7):
        left = await _ended(publisher)
        gaps.append(round(left / LONG))
        await put(outbox, f"k{turn}")
        loop_time.advance(left + 1)
        await until(lambda n=turn: len(seen) > n, "다음 행", seconds=5)
    assert gaps == [1] * 6
    assert seen == [f"k{turn}" for turn in range(7)]


async def test_the_gap_starts_over_only_after_the_row_is_marked(
    outbox: FillOutbox,
    publisher: FillOutboxPublisher,
    loop_time: LoopTime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """나갔어도 발행됨으로 적지 못하고 끝나기를 되풀이하면 간격은 는다."""

    async def unmarked(_: int) -> None:
        raise Odd

    monkeypatch.setattr(outbox, "mark_published", unmarked)
    seen = delivered(publisher._eventbus)
    await put(outbox, "one")
    await publisher.start()
    publisher.notify()
    gaps: list[int] = []
    for turn in range(1, 6):
        left = await _ended(publisher)
        gaps.append(round(left / LONG))
        loop_time.advance(left + 1)
        await until(lambda n=turn: len(seen) > n, "다음 시도", seconds=5)
    assert gaps == [1, 2, 4, 8, 8]


async def test_the_notice_is_one_whatever_the_ends(
    outbox: FillOutbox,
    publisher: FillOutboxPublisher,
    loop_time: LoopTime,
    notices: list[NotificationEvent],
    manual_clock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """끝의 종류가 달라도 알림은 간격에 한 번이다."""
    ends = [Odd, GeneratorExit, asyncio.CancelledError, BaseException, Odd]
    tried: list[str] = []

    async def fetching(limit: int = 100) -> list[dict[str, Any]]:
        end = ends[len(tried) % len(ends)]
        tried.append(end.__name__)
        raise end

    monkeypatch.setattr(outbox, "fetch_unpublished", fetching)
    await publisher.start()
    publisher.notify()
    for turn in range(1, len(ends) + 1):
        loop_time.advance(await _ended(publisher) + 1)
        await until(lambda n=turn: len(tried) > n, "다음 시도", seconds=5)
    assert len(set(tried)) == 4
    assert [n.title for n in notices] == [TITLE]


async def test_the_fills_behind_ending_ones_wait_an_interval_for_each(
    outbox: FillOutbox, publisher: FillOutboxPublisher, loop_time: LoopTime
) -> None:
    """알려진 한계: 발행기를 끝내는 행 하나마다 뒤의 행이 간격만큼 늦는다."""
    many = 10
    seen = delivered(publisher._eventbus)
    known: set[str] = set()

    async def bare(event: Any) -> None:
        if event.order_id != "behind" and event.order_id not in known:
            known.add(event.order_id)
            await _shape_b3()

    publisher._eventbus.subscribe(OrderFilledEvent, bare)
    await put(outbox, *(f"k{n}" for n in range(many)), "behind")
    await publisher.start()
    publisher.notify()
    late = 0
    for turn in range(1, many + 1):
        left = await _ended(publisher)
        late += round(left / LONG)
        assert "behind" not in seen
        loop_time.advance(left + 1)
        await until(
            lambda n=turn: len(known) > n or "behind" in seen, "다음 끝", seconds=5
        )
    assert late == many
    await until(lambda: "behind" in seen, "뒤의 행", seconds=5)


async def test_the_notice_comes_again_after_the_interval(
    publisher: FillOutboxPublisher,
    loop_time: LoopTime,
    notices: list[NotificationEvent],
    broken: Any,
    manual_clock: Any,
) -> None:
    await publisher.start()
    publisher.notify()
    told: list[int] = []
    for hours in (0, 0, NOTICE_INTERVAL.total_seconds(), 0):
        loop_time.advance(await _ended(publisher) + 1)
        manual_clock.advance(hours)
        tried = broken.tried
        await until(lambda n=tried: broken.tried > n, "다음 시도", seconds=5)
        told.append(len(notices))
    assert told == [1, 1, 2, 2]


@pytest.mark.parametrize("end", ["publish", "cut", "odd"])
async def test_a_failed_notice_does_not_hold_the_fills(
    outbox: FillOutbox,
    publisher: FillOutboxPublisher,
    broken: Any,
    monkeypatch: pytest.MonkeyPatch,
    end: str,
) -> None:
    """알림이 실패해도 발행은 이어지고, 다음에 끝날 때 다시 알린다."""
    publisher._drain_interval = SOON
    seen = delivered(publisher._eventbus)
    publish, tries = publisher._eventbus.publish, []

    async def publishing(event: Any) -> None:
        if isinstance(event, NotificationEvent):
            tries.append(event.title)
            if end == "publish":
                raise RuntimeError("가짜 실패")
            await (cut_short() if end == "cut" else _shape_b1())
        await publish(event)

    monkeypatch.setattr(publisher._eventbus, "publish", publishing)
    await put(outbox, "one")
    await publisher.start()
    await until(lambda: len(tries) >= 2, "두 번의 알림", seconds=10)
    broken.on = False
    await until(lambda: seen == ["one"], "행", seconds=10)
    assert set(tries) == {TITLE}


# ── 종료 ──


async def test_a_stop_while_waiting_to_revive_leaves_nothing(
    publisher: FillOutboxPublisher, loop_time: LoopTime, broken: Any
) -> None:
    await publisher.start()
    publisher.notify()
    await _ended(publisher)
    await within(publisher.stop())
    _nothing_left(publisher)
    loop_time.advance(LONG * 100)
    await _tick()
    assert (broken.tried, _live()) == (1, [])


@pytest.mark.parametrize("when", ["launched", "telling", "draining"])
async def test_a_stop_just_after_the_revival_leaves_nothing(
    outbox: FillOutbox,
    publisher: FillOutboxPublisher,
    loop_time: LoopTime,
    broken: Any,
    when: str,
) -> None:
    """다시 뜬 바로 뒤, 알림을 내는 중, 다시 뜬 뒤의 드레인 중."""
    inside = asyncio.Event()

    async def held(_: Any) -> None:
        inside.set()
        await asyncio.Event().wait()

    if when != "launched":
        kind = NotificationEvent if when == "telling" else OrderFilledEvent
        publisher._eventbus.subscribe(kind, held)
    await put(outbox, "one")
    await publisher.start()
    publisher.notify()
    left = await _ended(publisher)
    broken.on = False
    if when == "launched":
        publisher._launch("Odd")
        assert len(_live()) == 1
    else:
        loop_time.advance(left + 1)
        await within(inside.wait())
    await within(publisher.stop())
    _nothing_left(publisher)
    loop_time.advance(LONG * 100)
    await _tick()
    assert _live() == []
    assert await _left(outbox) == ["one"]


async def test_a_cancel_while_telling_ends_the_task(
    publisher: FillOutboxPublisher, loop_time: LoopTime, broken: Any
) -> None:
    """알림을 내는 중에 밖에서 온 취소를 알림의 실패로 삼키지 않는다."""
    inside = asyncio.Event()

    async def held(_: Any) -> None:
        inside.set()
        await asyncio.Event().wait()

    publisher._eventbus.subscribe(NotificationEvent, held)
    await publisher.start()
    publisher.notify()
    loop_time.advance(await _ended(publisher) + 1)
    await within(inside.wait())
    [task] = _live()
    task.cancel()
    await asyncio.wait({task}, timeout=5)
    assert task.cancelled()
    await within(publisher.stop())
    _nothing_left(publisher)


async def test_a_stop_in_the_same_turn_as_the_end_leaves_nothing(
    publisher: FillOutboxPublisher, broken: Any
) -> None:
    """태스크가 끝났고 끝의 콜백은 아직인 때. 곧바로 다시 시작해도 하나만 돈다."""
    await publisher.start()
    task = publisher._task
    assert task is not None
    again: list[bool] = []

    def stop_and_start(_: Any) -> None:
        broken.on = False
        for work in (publisher.stop(), publisher.start()):
            with pytest.raises(StopIteration):
                work.send(None)
        again.append(publisher._task is not task)

    task.remove_done_callback(publisher._ended)
    task.add_done_callback(stop_and_start)
    task.add_done_callback(publisher._ended)
    publisher.notify()
    await until(lambda: again and broken.tried == 2, "새 태스크의 드레인", seconds=5)
    assert again == [True]
    assert publisher._revival is None
    assert len(_live()) == 1
    await within(publisher.stop())
    _nothing_left(publisher)


@pytest.mark.parametrize("who", WHO)
@pytest.mark.parametrize("end", ["b1", "b2", "b3"])
async def test_a_stop_returns_whatever_the_cancelled_subscriber_ends_with(
    desk: Desk, end: str, who: str, caplog: pytest.LogCaptureFixture
) -> None:
    """멈춤이 끊은 구독자가 다른 것으로 끝나도 멈춤의 예외가 되지 않고 로그만 남는다."""
    inside = asyncio.Event()

    async def ending() -> None:
        inside.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await ENDS[end]()

    _end_fills_with(desk, who, ending)
    await _buy(desk, 1)
    publisher = desk.publisher
    await publisher.start()
    publisher.notify()
    await within(inside.wait())
    await within(publisher.stop())
    [log] = [r for r in caplog.records if "멈춘 체결의 발행기" in r.getMessage()]
    assert (log.levelno, bool(log.exc_info)) == (logging.WARNING, True)
    _nothing_left(publisher)


@pytest.mark.parametrize("who", WHO)
@pytest.mark.parametrize("end", ["b1", "b3"])
async def test_the_shutdown_reaches_the_bots(boot: Boot, end: str, who: str) -> None:
    """서버의 종료가 발행기를 지나 봇의 정지까지 간다."""
    stack = await boot(LIVE, fund=True)
    manager = await stack.manage()
    inside = asyncio.Event()

    async def ending() -> None:
        inside.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await ENDS[end]()

    _end_fills_with(
        SimpleNamespace(bot=manager.get_bot(BOT), bus=stack.bus),  # type: ignore[arg-type]
        who,
        ending,
    )
    await stack.publisher.start()
    await stack.order("buy", 70_000.0)
    await stack.fill_open()
    await within(inside.wait())
    run = stack.run_task()

    await within(_shutdown(stack.services()))

    assert run.done()
    _nothing_left(stack.publisher)


# ── 멈춤의 도중에 닿은 종료의 기한 ──


async def _wait() -> None:
    await asyncio.Event().wait()


async def _late_c1() -> None:
    try:
        await _wait()
    except asyncio.CancelledError:
        await _wait()


async def _late_c2() -> None:
    try:
        await _wait()
    except asyncio.CancelledError:
        await run_to_end(asyncio.sleep(LATE))
        raise


async def _late_c3() -> None:
    try:
        await _wait()
    finally:
        await asyncio.sleep(LATE)


async def _late_c4() -> None:
    """증권사로 보내는 중인 일: 답이 올 때까지 끊기지 않는다."""
    await run_to_end(asyncio.sleep(DEADLINE + LATE))


async def _late_c5() -> None:
    try:
        await _wait()
    except asyncio.CancelledError:
        await run_to_end(asyncio.sleep(LATE))
        raise Odd from None


DEADLINE, LATE = 0.05, 0.15
LATES: dict[str, End] = {
    "c1": _late_c1,
    "c2": _late_c2,
    "c3": _late_c3,
    "c4": _late_c4,
    "c5": _late_c5,
}
"멈춤이 끊은 뒤 종료의 기한보다 늦게 끝나는 구독자."


@pytest.mark.parametrize("who", WHO)
@pytest.mark.parametrize("late", LATES)
async def test_the_shutdown_reaches_the_bots_past_its_deadline(
    boot: Boot, late: str, who: str
) -> None:
    """종료의 기한이 발행기의 멈춤 안에서 닿아도 봇의 정지까지 간다."""
    stack = await boot(LIVE, fund=True)
    manager = await stack.manage()
    publisher = stack.publisher
    inside = asyncio.Event()

    async def ending() -> None:
        inside.set()
        await LATES[late]()

    _end_fills_with(
        SimpleNamespace(bot=manager.get_bot(BOT), bus=stack.bus),  # type: ignore[arg-type]
        who,
        ending,
    )
    await publisher.start()
    await stack.order("buy", 70_000.0)
    await stack.fill_open()
    await within(inside.wait())
    run = stack.run_task()
    loop = asyncio.get_running_loop()
    began = loop.time()
    stop, took = publisher.stop, [0.0]

    async def stopping() -> None:
        try:
            await stop()
        finally:
            took[0] = loop.time() - began

    publisher.stop = stopping  # type: ignore[method-assign]
    ending_all = asyncio.ensure_future(
        asyncio.wait_for(_shutdown(stack.services()), DEADLINE)
    )
    await asyncio.wait({ending_all}, timeout=5)
    assert ending_all.done(), "종료가 끝나지 않았다"
    with contextlib.suppress(TimeoutError):
        ending_all.result()

    assert took[0] >= DEADLINE * 0.9, "기한이 멈춤 안에서 닿지 않았다"
    assert run.done()
    _nothing_left(publisher)


@pytest.mark.parametrize("times", [1, 2, 3])
@pytest.mark.parametrize("kind", [OrderFilledEvent, NotificationEvent])
async def test_a_stop_cancelled_from_outside_waits_for_the_end(
    outbox: FillOutbox,
    publisher: FillOutboxPublisher,
    loop_time: LoopTime,
    broken: Any,
    kind: type[Any],
    times: int,
) -> None:
    """거듭 취소돼도 태스크를 다시 끊고 끝을 기다린 뒤 보통으로 돌아온다."""
    cuts: list[int] = []
    inside = asyncio.Event()

    async def stubborn(_: Any) -> None:
        while len(cuts) <= times:
            inside.set()
            try:
                await _wait()
            except asyncio.CancelledError:
                cuts.append(1)

    publisher._eventbus.subscribe(kind, stubborn)
    broken.on = kind is NotificationEvent
    await put(outbox, "one", "two")
    await publisher.start()
    publisher.notify()
    if broken.on:
        left = await _ended(publisher)
        broken.on = False
        loop_time.advance(left + 1)
    await within(inside.wait())
    stopping = asyncio.create_task(publisher.stop())
    await until(lambda: len(cuts) == 1, "멈춤의 취소", seconds=5)
    for turn in range(2, times + 2):
        assert not stopping.done()
        stopping.cancel()
        await until(
            lambda n=turn: len(cuts) == n or stopping.done(), "다시 끊음", seconds=5
        )
    await asyncio.wait({stopping}, timeout=5)

    assert stopping.done() and not stopping.cancelled()
    assert len(cuts) == times + 1
    _nothing_left(publisher)
    loop_time.advance(LONG * 100)
    await _tick()
    assert _live() == []


# ── 프로세스의 출구 ──


async def _nothing(*_: Any) -> None:
    return None


@pytest.fixture
def exiting(
    outbox: FillOutbox,
    publisher: FillOutboxPublisher,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    """실제 ``main`` 이 발행기를 띄운다. ``at_close`` 는 DB를 닫을 때의 수다."""
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", tmp_path / "old.pid")
    seen = SimpleNamespace(at_close=[], started=asyncio.Event(), last=_nothing)

    async def close() -> None:
        seen.at_close.append(len(_live()))

    async def core(s: Any) -> None:
        s.db = SimpleNamespace(close=close)

    async def gateway(s: Any) -> None:
        s.fill_outbox_publisher = publisher
        await main_module._init_fill_outbox_publisher(s)
        seen.started.set()

    async def ipc(s: Any) -> None:
        await seen.last(s)

    for name in (
        "_init_notification_service",
        "_init_services",
        "_init_account",
        "_init_trading",
        "_restore_bots",
        "_init_feed",
        "_init_approval",
        "_init_telegram_receiver",
        "_run",
    ):
        monkeypatch.setattr(main_module, name, _nothing)
    monkeypatch.setattr(main_module, "_init_core", core)
    monkeypatch.setattr(main_module, "_init_gateway", gateway)
    monkeypatch.setattr(main_module, "_init_ipc", ipc)
    monkeypatch.setattr(checker, "check_update_on_startup", _nothing)

    async def no_migrations(*_: Any, **__: Any) -> list[str]:
        return []

    monkeypatch.setattr(migrations, "run_migrations", no_migrations)
    return seen


@pytest.mark.parametrize("draining", [False, True], ids=["idle", "draining"])
@pytest.mark.parametrize("how", ["returns", "boot-fails", "cancelled", "deadline"])
async def test_every_exit_of_the_process_stops_the_publisher(
    outbox: FillOutbox,
    publisher: FillOutboxPublisher,
    notices: list[NotificationEvent],
    exiting: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    how: str,
    draining: bool,
) -> None:
    """DB를 닫기 전에 멈추고, 다시 띄운다는 로그와 알림과 예약이 없다."""
    inside = asyncio.Event()

    async def held(_: Any) -> None:
        inside.set()
        await _wait()

    async def ipc(_: Any) -> None:
        if draining:
            publisher._eventbus.subscribe(OrderFilledEvent, held)
            await put(outbox, "one")
            publisher.notify()
            await within(inside.wait())
        if how == "boot-fails":
            raise OSError("가짜 기동 실패")
        if how == "cancelled":
            await _wait()

    async def past_the_deadline(s: Any) -> None:
        s.telegram_receiver = SimpleNamespace(stop=_wait)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(_shutdown(s), DEADLINE)

    exiting.last = ipc
    if how == "deadline":
        monkeypatch.setattr(main_module, "_run", past_the_deadline)
    work = asyncio.create_task(main_module.main())
    if how == "cancelled":
        await within((inside if draining else exiting.started).wait())
        await _tick()
        work.cancel()
    await asyncio.wait({work}, timeout=10)

    assert work.done()
    if how == "boot-fails":
        assert isinstance(work.exception(), OSError)
    else:
        assert work.cancelled() == (how == "cancelled")
    assert exiting.at_close == [0]
    _nothing_left(publisher)
    await _tick()
    assert [r for r in caplog.records if "발행기가 끝남" in r.getMessage()] == []
    assert notices == []


# ── 자리의 표 ──


def _dotted(name: str) -> Counter[tuple[str, str]]:
    """제품의 소스에서 부르는 식이 ``name`` 으로 끝나는 자리."""
    return Counter(
        site
        for site, node in _nodes(_sources())
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith(name)
    )


def test_the_exit_that_closes_the_db_stops_the_publisher_first() -> None:
    """띄우는 자리는 하나이고, ``main`` 의 출구가 DB를 닫기 전에 멈춘다."""
    main = "main.py"
    assert _dotted("fill_outbox_publisher.stop") == {
        (main, "_shutdown"): 1,
        (main, "_close_db_on_exit"): 1,
    }
    assert _dotted("_init_fill_outbox_publisher") == {(main, "_init_gateway"): 1}
    [entry] = [
        node
        for site, node in _nodes({main: _sources()[main]})
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "main"
    ]
    finals = [
        ast.unparse(line)
        for node in ast.walk(entry)
        if isinstance(node, ast.Try)
        for line in node.finalbody
    ]
    assert finals.count("await _close_db_on_exit(s)") == 1


def test_the_publisher_is_launched_in_one_place_that_watches_its_end() -> None:
    path = DRAIN[0]
    source = {path: _sources()[path]}
    launch = (path, "FillOutboxPublisher._launch")
    assert calls(source, "create_task") == {launch: 1}
    assert calls(source, "add_done_callback") == {launch: 1}
    assert calls(source, "_launch") == {
        (path, "FillOutboxPublisher.start"): 1,
    }
    assert calls(source, "call_later") == {(path, "FillOutboxPublisher._ended"): 1}
    assert calls(source, "ensure_future") == calls(source, "TaskGroup") == {}


def test_control_another_launch_is_found() -> None:
    line = "    async def _publish_row(self, row: dict[str, Any]) -> None:\n"
    more = (
        "    def _other(self) -> None:\n        asyncio.create_task(self._loop())\n\n"
    )
    changed = _changed(DRAIN[0], line, more + line)
    assert calls(changed, "create_task")[(DRAIN[0], "FillOutboxPublisher._other")] == 1
