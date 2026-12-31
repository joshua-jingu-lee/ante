"""전략의 훅이 취소로 끝나도 공용의 길은 다음 체결과 다음 주문으로 간다 (#3983).

공용의 길은 체결의 발행기와 취소 요청의 출구다. 발행기나 정리 자신의 취소는 지금처럼
그 일을 끝낸다. 봇의 스텝에서 난 훅의 취소는 실행의 실패다. 남이 낸 이벤트의 훅은 봇의
줄에서 돌아 그 취소가 공용의 길에 닿지 않는다. 그 길의 취소는 맨 구독자(전략의 훅이 아닌
처리기)의 칸이 잠근다.
"""

from __future__ import annotations

import ast
import asyncio
import itertools
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from ante.account.models import AccountStatus
from ante.bot.lifecycle import STEP_DEADLINE_SECONDS
from ante.bot.manager import StopCleanup
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    AccountSuspendedEvent,
    NotificationEvent,
    OrderCancelEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
)
from ante.trade.fill_outbox import FillOutbox, FillOutboxPublisher
from tests.unit._async_test_utils import hooks_done, until
from tests.unit._budget_overlap_rig import BUY_RATE, RECORDING, Stack, count
from tests.unit._first_cancels import HALTS
from tests.unit._leftover_rig import launch, refused_stop
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    LIMIT,
    NO,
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
    _Site,
    _Sources,
    _sources,
    _walk,
)
from tests.unit.test_leftover_orders_live import _held_retry, _suspend_now
from tests.unit.test_virtual_fill_overlap import Boot, boot

__all__ = ["boot", "desk", "hands"]

QUIET = 3_600.0
"발행기가 통지로만 도는 간격."


async def cut_short() -> None:
    """제가 취소한 태스크를 기다려 취소로 끝난다."""
    child = asyncio.ensure_future(asyncio.sleep(QUIET))
    child.cancel()
    await child


@dataclass
class Hooks:
    """훅이 받은 것. ``fill`` 과 ``update`` 는 훅의 끝에서 불린다."""

    fill: Callable[[], Awaitable[None]] | None = None
    update: Callable[[], Awaitable[None]] | None = None
    on: str = "cancelled"
    side: str = ""
    follow: list[Any] = field(default_factory=list)
    fills: list[str] = field(default_factory=list)
    updates: list[tuple[str, str]] = field(default_factory=list)

    def put_on(self, bot: Any) -> None:
        """그 봇의 전략의 두 훅을 갈아 끼운다."""
        hooks = self

        async def on_fill(_: Any, fill: dict[str, Any]) -> list[Any]:
            hooks.fills.append(fill["fill_dedup_key"])
            if hooks.fill is not None:
                await hooks.fill()
            follow, hooks.follow = hooks.follow, []
            return follow

        async def on_order_update(_: Any, update: dict[str, Any]) -> None:
            hooks.updates.append((update["order_id"], update["status"]))
            hit = update["status"] == hooks.on and hooks.side in ("", update["side"])
            if hit and hooks.update is not None:
                await hooks.update()

        kind = type(bot.strategy)
        kind.on_fill = on_fill
        kind.on_order_update = on_order_update


def once(end: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
    """첫 번째에만 ``end`` 로 끝난다."""
    left = [end]

    async def ended() -> None:
        if left:
            await left.pop()()

    return ended


WHO = ["hook", "bare"]


def cut_first_fill(bus: EventBus, who: str, bot_id: str = BOT) -> Hooks:
    """그 봇의 첫 체결에서 훅이나, 훅의 뒤에서 도는 맨 구독자가 취소로 끝난다."""
    end = once(cut_short)

    async def bare(event: Any) -> None:
        if event.bot_id == bot_id:
            await end()

    if who == "bare":
        bus.subscribe(OrderFilledEvent, bare, -10)
    return Hooks(fill=end if who == "hook" else None)


def delivered(bus: EventBus) -> list[str]:
    """발행된 체결의 키를 발행된 차례로."""
    keys: list[str] = []
    bus.subscribe(OrderFilledEvent, lambda e: keys.append(e.fill_dedup_key), 1000)
    return keys


async def put(outbox: FillOutbox, *keys: str, account_id: str = "other") -> None:
    """다른 계좌의 체결의 행."""
    for key in keys:
        event = dict(account_id=account_id, order_id=key, bot_id="z")
        payload = {**event, "fill_dedup_key": key}
        await outbox.enqueue(fill_dedup_key=key, payload=payload)


async def published(stack: Any) -> None:
    """발행기가 남은 행을 모두 내기를 기다린다. 발행기가 끝나면 실패한다."""
    publisher = stack.publisher
    publisher._drain_interval = QUIET
    await publisher.start()
    for _ in range(3):
        publisher.notify()
        await until(
            lambda: not publisher._wakeup.is_set() or publisher._task.done(), "깨어남"
        )
        await asyncio.wait_for(publisher._drain_lock.acquire(), 5)
        publisher._drain_lock.release()
        assert not publisher._task.done(), "발행기가 끝났다"
    assert not publisher._task.done(), "발행기가 끝났다"
    assert count(stack.path, "fill_outbox WHERE published = 0") == 0


# ── 체결의 발행 ──


async def _buy(desk: Desk, lots: int) -> list[str]:
    """매수 하나를 걸고 한 주씩 체결시킨다. 사이에 다른 계좌의 행을 둔다."""
    [asked] = await desk.give(signal("limit", quantity=float(lots)))
    for lot in range(lots):
        desk.exchange.fill(1.0)
        await within(desk.poller._poll_and_apply())
        await put(desk.outbox, f"other-{lot}")
    return [f"{asked}:{float(lot + 1)}" for lot in range(lots)]


def _settled(desk: Desk, lots: int) -> None:
    """정산이 체결마다 한 번이다."""
    budget = desk.treasury.get_budget(BOT)
    assert budget is not None
    assert budget.spent == pytest.approx(lots * LIMIT * (1 + BUY_RATE))
    assert count(desk.path, "treasury_fill_dedup") == lots


@pytest.mark.parametrize("who", WHO)
async def test_the_fills_after_a_cut_hook_go_out(desk: Desk, who: str) -> None:
    """실전의 체결. 다른 계좌와 같은 봇의 뒤의 체결이 나가고 훅과 정산은 한 번이다."""
    hooks = cut_first_fill(desk.bus, who)
    hooks.put_on(desk.bot)
    seen = delivered(desk.bus)
    mine = await _buy(desk, 2)

    await published(desk)
    await hooks_done(desk.bot)

    assert hooks.fills == mine
    times = 2 if who == "bare" else 1
    assert Counter(seen) == {mine[0]: times, mine[1]: 1, "other-0": 1, "other-1": 1}
    _settled(desk, 2)


async def test_every_fill_moves_on_when_every_hook_is_cut(desk: Desk) -> None:
    hooks = Hooks(fill=cut_short)
    hooks.put_on(desk.bot)
    mine = await _buy(desk, 3)

    await published(desk)

    assert hooks.fills == mine
    _settled(desk, 3)


@pytest.mark.parametrize("who", WHO)
async def test_a_redelivered_virtual_fill_does_not_end_the_publisher(
    boot: Boot, who: str
) -> None:
    """끊긴 가상의 체결을 발행기가 다시 낼 때."""
    stack: Stack = await boot(fund=True)
    manager = await stack.manage()
    hooks = cut_first_fill(stack.bus, who)
    hooks.put_on(manager.get_bot(BOT))
    held = stack.watch.hold(RECORDING)
    run = asyncio.create_task(stack.order("buy", 70_000.0))
    await within(held.entered.wait())
    run.cancel()
    held.release()
    await asyncio.wait({run}, timeout=10)
    assert run.cancelled()
    assert hooks.fills == []
    await put(stack.outbox, "other-0")
    seen = delivered(stack.bus)

    await published(stack)
    await hooks_done(manager)

    [mine] = hooks.fills
    assert Counter(seen) == {mine: 2 if who == "bare" else 1, "other-0": 1}
    assert stack.problems() == []


async def test_a_cut_update_of_a_follow_up_does_not_end_the_publisher(
    desk: Desk,
) -> None:
    """후속 주문의 주문 갱신. 후속 주문은 한 번 나가고 추적된다."""
    hooks = Hooks(update=cut_short, on="submitted", side="sell")
    hooks.put_on(desk.bot)
    hooks.follow = [signal("limit", "sell", 1.0)]
    seen = delivered(desk.bus)
    mine = await _buy(desk, 2)

    await published(desk)
    await hooks_done(desk.bot)

    assert hooks.fills == mine
    assert Counter(seen) == {mine[0]: 1, mine[1]: 1, "other-0": 1, "other-1": 1}
    [follow] = [o for o in await desk.open_orders() if o.side == "sell"]
    assert hooks.updates.count((follow.order_id, "submitted")) == 1
    assert len(desk.exchange.placed) == 2
    _settled(desk, 2)


@pytest.mark.parametrize("cut", ["none", "hook", "bare", "before-settlement"])
async def test_a_cut_fill_arrives_after_the_next_one_and_the_sums_agree(
    desk: Desk, cut: str
) -> None:
    """끊긴 체결은 같은 주문의 뒤 체결보다 늦게 닿고, 예산과 포지션의 끝값은 같다.

    체결마다 그 체결분의 단가로 적힌다. 지출 1900은 증권사의 누적 금액(900과 1000의
    1주씩)을 손으로 더한 값이다.
    """
    hooks = cut_first_fill(desk.bus, cut)
    hooks.put_on(desk.bot)
    first = once(cut_short)

    async def early(_: Any) -> None:
        if cut == "before-settlement":
            await first()

    settling: list[str] = []
    last: list[str] = []
    desk.bus.subscribe(OrderFilledEvent, early, 1000)
    desk.bus.subscribe(
        OrderFilledEvent, lambda e: settling.append(e.fill_dedup_key), 999
    )
    desk.bus.subscribe(OrderFilledEvent, lambda e: last.append(e.fill_dedup_key), -20)
    [asked] = await desk.give(signal("limit", quantity=2.0))
    for price in (LIMIT - 100, LIMIT):
        desk.exchange.fill(1.0, price)
        await within(desk.poller._poll_and_apply())
    one, two = f"{asked}:1.0", f"{asked}:2.0"

    await published(desk)

    assert last == ([one, two] if cut in ("none", "hook") else [two, one])
    if cut == "before-settlement":
        assert settling == [two, one]
    spent = (LIMIT - 100) + LIMIT
    assert spent == 1900.0
    budget = desk.treasury.get_budget(BOT)
    assert budget is not None
    paid = spent * (1 + BUY_RATE)
    assert (budget.spent, budget.reserved) == pytest.approx((paid, 0.0))
    assert budget.available == pytest.approx(budget.allocated - paid)
    assert desk.reserved() == {}
    [held] = desk.positions.get_positions_sync(BOT)
    assert (held.quantity, held.avg_entry_price) == pytest.approx((2.0, spent / 2))


# ── 거듭 취소로 끝나는 행 ──


@pytest.fixture
async def outbox(tmp_path: Path) -> Any:
    db = Database(str(tmp_path / "outbox.db"))
    await db.connect()
    try:
        made = FillOutbox(db)
        await made.initialize()
        yield made
    finally:
        await db.close()


@pytest.fixture
async def publisher(outbox: FillOutbox) -> Any:
    made = FillOutboxPublisher(outbox=outbox, eventbus=EventBus(), drain_interval=QUIET)
    try:
        yield made
    finally:
        if made._task is not None:
            made._running = False
            made._task.cancel()
            await asyncio.wait({made._task}, timeout=5)


async def _left(outbox: FillOutbox) -> list[str]:
    rows = await outbox.fetch_unpublished(1000)
    return [str(row["fill_dedup_key"]) for row in rows]


async def test_a_row_cut_every_time_stays_and_the_others_go(
    outbox: FillOutbox, publisher: FillOutboxPublisher
) -> None:
    """발행된 행이 없는 바퀴에서 드레인이 끝난다. 시도의 수를 센다."""
    seen = delivered(publisher._eventbus)

    async def subscriber(event: Any) -> None:
        if event.order_id == "bad":
            await cut_short()

    publisher._eventbus.subscribe(OrderFilledEvent, subscriber)
    await put(outbox, "bad", "one", "two")

    assert await within(publisher.catch_up_once()) == 2
    assert seen == ["bad", "one", "two", "bad"]
    assert await within(publisher.catch_up_once()) == 0
    assert seen[4:] == ["bad"]
    await put(outbox, "three")
    assert await within(publisher.catch_up_once()) == 1
    assert seen[5:] == ["bad", "three", "bad"]
    assert await _left(outbox) == ["bad"]


async def test_a_row_cut_every_time_waits_for_the_next_interval(
    outbox: FillOutbox, publisher: FillOutboxPublisher
) -> None:
    """매번 취소로 끝나는 행만 남으면 드레인마다 한 번 시도하고 간격만큼 쉰다."""
    loop = asyncio.get_running_loop()
    tried: list[float] = []

    async def subscriber(_: Any) -> None:
        tried.append(loop.time())
        await cut_short()

    publisher._eventbus.subscribe(OrderFilledEvent, subscriber)
    publisher._drain_interval = 0.1
    await put(outbox, "bad")
    await publisher.start()
    await until(lambda: len(tried) >= 4, "네 번의 시도", seconds=10)
    gaps = [after - before for before, after in itertools.pairwise(tried[:4])]
    assert min(gaps) >= 0.09, gaps


async def test_a_row_left_by_a_cut_hook_is_logged(
    outbox: FillOutbox,
    publisher: FillOutboxPublisher,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def subscriber(event: Any) -> None:
        if event.order_id == "bad":
            await cut_short()

    publisher._eventbus.subscribe(OrderFilledEvent, subscriber)
    await put(outbox, "bad", "good")
    [row, _] = await outbox.fetch_unpublished()
    with caplog.at_level(logging.WARNING, logger="ante.trade.fill_outbox"):
        assert await within(publisher.catch_up_once()) == 1
    logs = [r for r in caplog.records if r.name == "ante.trade.fill_outbox"]
    assert {r.levelno for r in logs} == {logging.WARNING}
    assert {r.getMessage() for r in logs} == {
        f"체결의 구독자가 끝남[CancelledError] (id={row['id']}, key=bad) — 재전달 대기"
    }
    assert all(r.exc_info for r in logs)


async def test_more_rows_than_one_look_all_go_out(
    outbox: FillOutbox, publisher: FillOutboxPublisher
) -> None:
    """한 번의 조회보다 많은 행이 저마다 한 번씩 취소로 끝나도 세 드레인 안에 나간다."""
    known: set[str] = set()

    async def subscriber(event: Any) -> None:
        if event.order_id not in known:
            known.add(event.order_id)
            await cut_short()

    publisher._eventbus.subscribe(OrderFilledEvent, subscriber)
    keys = [f"k{n}" for n in range(102)]
    await put(outbox, *keys)

    assert [await within(publisher.catch_up_once()) for _ in range(3)] == [0, 100, 2]
    assert await _left(outbox) == []


async def test_an_exception_still_ends_the_drain(
    outbox: FillOutbox,
    publisher: FillOutboxPublisher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = delivered(publisher._eventbus)
    await put(outbox, "one", "two")

    async def broken(_: Any) -> None:
        raise RuntimeError("가짜 실패")

    monkeypatch.setattr(publisher, "_publish_row", broken)
    assert await within(publisher.catch_up_once()) == 0
    assert (seen, await _left(outbox)) == ([], ["one", "two"])


# ── 발행기 자신의 취소 ──


@pytest.mark.parametrize(
    "when", ["during", "just-after", "hook-first", "stop-first", "twice"]
)
async def test_a_stop_ends_the_publisher(
    outbox: FillOutbox, publisher: FillOutboxPublisher, when: str
) -> None:
    """훅의 도중, 훅이 취소로 끝난 바로 뒤, 두 취소가 겹친 때에 와도 끝난다."""
    called: list[str] = []
    inside = asyncio.Event()
    stops: list[asyncio.Task[None]] = []
    child: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

    async def subscriber(event: Any) -> None:
        called.append(event.order_id)
        if when != "just-after":
            inside.set()
            await child
            return
        try:
            await cut_short()
        finally:
            if not stops:
                stops.append(asyncio.create_task(publisher.stop()))
            inside.set()

    publisher._eventbus.subscribe(OrderFilledEvent, subscriber)
    await put(outbox, "one", "two", "three")
    await publisher.start()
    task = publisher._task
    assert task is not None
    publisher.notify()
    await within(inside.wait())
    loop = asyncio.get_running_loop()
    if when == "hook-first":
        loop.call_soon(child.cancel)
    if when != "just-after":
        stops.append(asyncio.create_task(publisher.stop()))
    if when == "stop-first":
        loop.call_soon(child.cancel)
    if when == "twice":
        stops.append(asyncio.create_task(publisher.stop()))

    done, _ = await asyncio.wait(stops, timeout=5)

    assert done == set(stops), "멈춤이 끝나지 않았다"
    assert task.done()
    if when == "just-after":
        assert "three" not in called
        assert await _left(outbox) in (["one", "two", "three"], ["one", "three"])
    else:
        assert called == ["one"]
        assert await _left(outbox) == ["one", "two", "three"]


async def test_a_stop_ends_an_idle_publisher(
    outbox: FillOutbox, publisher: FillOutboxPublisher
) -> None:
    await publisher.start()
    task = publisher._task
    assert task is not None
    publisher.notify()
    await until(lambda: not publisher._wakeup.is_set(), "한 번 깨어남")
    await within(publisher.stop())
    assert task.done()


# ── 취소 요청의 출구 ──


async def _round(desk: Desk, hands: Hands) -> None:
    """60초 뒤의 다시 취소의 한 회차. 회차가 취소로 끝나도 여기서는 묻지 않는다."""
    hands.clock.advance(60)
    for task in await launch(desk):
        await asyncio.wait({task}, timeout=10)
        assert task.done()


async def _halted(desk: Desk, halt: str) -> Any:
    """멈춤 하나를 끝까지 돌린다. 돌아오지 않으면 단계의 기한을 깨운다."""
    halting = asyncio.ensure_future(HALTS[halt](desk))
    await asyncio.wait({halting}, timeout=8)
    if not halting.done():
        desk.parked.fire(STEP_DEADLINE_SECONDS)
    return await within(halting)


def _asks(desk: Desk) -> list[tuple[str, str]]:
    """그 뒤로 요청된 취소의 (주문, 사유)."""
    seen: list[tuple[str, str]] = []
    desk.bus.subscribe(
        OrderCancelEvent, lambda e: seen.append((e.order_id, e.reason)), 1000
    )
    return seen


CLEANUPS = ["stop", "telegram", "approval", "rule", "exhausted", "delete", "fault"]
SWEEPS = ["account", "kill", "retry"]


@pytest.mark.parametrize("halt", [*CLEANUPS, *SWEEPS])
async def test_the_other_orders_are_cancelled_after_a_cut_hook(
    desk: Desk, hands: Hands, halt: str
) -> None:
    """첫 주문의 훅이 취소로 끝나도 나머지의 취소가 나가고 집계가 추적기와 같다."""
    hooks = Hooks(update=once(cut_short))
    hooks.put_on(desk.bot)
    orders = (signal("limit"), signal("limit"), signal("limit", "sell"))
    if halt == "retry":
        asked = await refused_stop(desk, hands, *orders)
        await _round(desk, hands)
        asks = _asks(desk)
        reply = None
        await _round(desk, hands)
    else:
        asked = await desk.give(*orders)
        asks = _asks(desk)
        reply = await _halted(desk, halt)

    assert sorted(order for order, _ in asks) == sorted(asked)
    assert [await desk.status(order) for order in asked] == ["cancelled"] * 3
    assert Counter(o for o, s in hooks.updates if s == "cancelled") == Counter(asked)
    if isinstance(reply, StopCleanup):
        assert (reply.cancelled, reply.failed, reply.incomplete) == (3, 0, 0)
    if halt in ("stop", "telegram", "approval", "delete"):
        assert isinstance(reply, StopCleanup)
    if halt in ("account", "kill"):
        [note] = _notes(desk, "계좌 정지 — 주문 정리 결과")
        assert note.level == "info"
        assert "3건" in note.message
    if halt == "fault":
        [note] = _notes(desk, "봇 감독자 결함 — 닫힌 채 멈춤")
        assert "미체결 주문 취소: 3건 (실패 0건" in note.message


def _notes(desk: Desk, title: str) -> list[NotificationEvent]:
    return [n for n in desk.seen[NotificationEvent] if n.title == title]


async def test_a_refused_cancel_with_a_cut_hook_is_counted_as_failed(
    desk: Desk,
) -> None:
    """거부된 첫 주문은 실패로, 나머지는 취소로 센다."""
    hooks = Hooks(update=once(cut_short), on="cancel_failed")
    hooks.put_on(desk.bot)
    asked = await desk.give(signal("limit"), signal("limit", "sell"))
    desk.exchange.cancels = [NO]

    reply = await _halted(desk, "stop")

    assert (reply.cancelled, reply.failed, reply.incomplete) == (1, 1, 0)
    statuses = [await desk.status(order) for order in asked]
    assert sorted(statuses) == ["cancelled", "open"]


async def test_a_cancel_request_with_a_cut_hook_is_logged(
    desk: Desk, caplog: pytest.LogCaptureFixture
) -> None:
    hooks = Hooks()
    hooks.put_on(desk.bot)
    end = once(cut_short)
    desk.bus.subscribe(OrderCancelledEvent, lambda _: end(), -10)
    await desk.give(signal("limit"), signal("limit", "sell"))
    with caplog.at_level(logging.WARNING, logger="ante.bot.manager"):
        await _halted(desk, "stop")
    [log] = [r for r in caplog.records if "취소 요청의 구독자" in r.getMessage()]
    first = hooks.updates[-2][0]
    assert (log.name, log.levelno) == ("ante.bot.manager", logging.WARNING)
    assert log.getMessage().endswith(f"추적기의 상태로 센다: {first}")
    assert log.exc_info


async def test_a_handed_cancel_goes_out_after_a_cut_hook(
    desk: Desk, hands: Hands, monkeypatch: pytest.MonkeyPatch
) -> None:
    """다시 낸 취소의 훅이 취소로 끝나고 주문이 열린 채면, 맡은 취소가 나간다."""
    hooks = Hooks(update=once(cut_short))
    hooks.put_on(desk.bot)
    task, [asked] = await _held_retry(desk, hands, signal("limit"))
    await _suspend_now(desk)
    asks = _asks(desk)

    async def unwritten(*_: Any) -> None:
        raise RuntimeError("가짜 저장 실패")

    monkeypatch.setattr(desk.tracker, "mark_terminal", unwritten)
    desk.exchange.gate.set()
    await asyncio.wait({task}, timeout=10)

    assert task.done() and not task.cancelled()
    assert hooks.updates[-1][0] == asked
    assert asks == [(asked, "account_suspended")]


@pytest.mark.parametrize("when", ["during", "just-after", "overlapped"])
async def test_a_cancelled_cleanup_ends_where_it_was(desk: Desk, when: str) -> None:
    """정리를 밖에서 취소하면 남은 주문의 취소를 내지 않고 끝난다."""
    manager = desk.manager
    assert manager is not None
    inside = asyncio.Event()
    child: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

    async def ended() -> None:
        inside.set()
        if when != "just-after":
            await child
            return
        try:
            await cut_short()
        finally:
            asyncio.get_running_loop().call_soon(
                manager._suspension_cleanups[ACCOUNT].cancel
            )

    Hooks(update=ended).put_on(desk.bot)
    asked = await desk.give(signal("limit"), signal("limit", "sell"))
    asks = _asks(desk)
    desk.account.status = AccountStatus.SUSPENDED
    event = AccountSuspendedEvent(account_id=ACCOUNT, reason="t", suspended_by="t")
    await within(desk.bus.publish(event))
    await until(lambda: manager._suspension_cleanups, "정리의 시작")
    task = manager._suspension_cleanups[ACCOUNT]
    await within(inside.wait())
    if when == "overlapped":
        child.cancel()
    if when != "just-after":
        task.cancel()

    await asyncio.wait({task}, timeout=5)

    assert task.cancelled()
    assert len(asks) == 1
    assert sorted([await desk.status(o) for o in asked]) == ["cancelled", "open"]
    assert manager._cancelling_order_ids == {}


# ── 봇의 스텝 ──


async def test_a_cut_hook_in_a_step_is_still_a_failed_run(desk: Desk) -> None:
    """봇이 스스로 낸 주문의 훅은 공용의 길이 아니다."""
    hooks = Hooks(update=cut_short, on="submitted")
    hooks.put_on(desk.bot)
    await desk.give(signal("limit"))
    await until(lambda: "봇 에러" in desk.titles(), "실행의 실패")
    await until(lambda: len(hooks.updates) == 2, "실패 뒤의 정리가 낸 갱신")
    assert [status for _, status in hooks.updates] == ["submitted", "cancelled"]


# ── 자리의 표 ──

DRAIN = ("trade/fill_outbox.py", "FillOutboxPublisher._drain")
EXIT = ("bot/manager.py", "BotManager._request_cancel")
EVENT_CALLS = {
    "publish",
    "_publish_row",
    "_request_cancel",
    "_sweep_round",
    "recancel",
    "_again",
    "_send",
}

LOOPS = {
    (DRAIN, "_publish_row"): "공용의 길: 제자리에서 가른다",
    (("bot/manager.py", "BotManager._sweep_account.lane"), "_request_cancel"): "출구",
    (("bot/manager.py", "BotManager._run_suspension_cleanup"), "_sweep_round"): "출구",
    (("bot/leftover_orders.py", "LeftoverOrders._sweep"), "_again"): "출구",
    (("bot/leftover_orders.py", "LeftoverOrders._send_met"), "_again"): "출구",
    (("bot/leftover_orders.py", "LeftoverOrders._tell"), "publish"): "알림",
    (("bot/bot.py", "Bot._publish_actions.lane"), "publish"): "그 봇의 태스크",
    (("bot/bot.py", "Bot._publish_signals"), "_send"): "그 봇의 태스크",
    (
        ("broker/fill_scheduler.py", "FillReconcileScheduler._tell_stop_limits"),
        "publish",
    ): "알림",
    (("broker/circuit_breaker.py", "CircuitBreaker._tell"), "publish"): "알림",
    (("broker/unfit_fills.py", "UnfitFills.tell"), "_send"): "알림",
    (("broker/unanswered_orders.py", "UnansweredOrders._remind"), "_send"): "알림",
    (("broker/unanswered_orders.py", "UnansweredOrders._tell_attached"), "_send"): (
        "접수의 통보와 알림. 전략의 훅은 줄에 넣는다"
    ),
    (("main.py", "_init_gateway"), "publish"): "알림",
    (("main.py", "_init_treasury_sync"), "publish"): "알림",
    (("main.py", "_notify_rules_unavailable"), "publish"): "알림",
    (("main.py", "_notify_strategy_rules_unavailable"), "publish"): "알림",
    (("rule/engine.py", "RuleEngine._execute_actions"), "publish"): "알림과 봇의 정지",
    (("rule/engine.py", "RuleEngine._on_order_request"), "publish"): "알림",
    (("trade/reconciler.py", "PositionReconciler.detect_account_level"), "publish"): (
        "알림"
    ),
    (
        ("trade/reconciler.py", "PositionReconciler.reconcile"),
        "publish",
    ): "불일치와 알림",
}
"이벤트를 내고 다음으로 가는 되풀이의 전부. 봇의 정리의 되풀이는 출구를 넘겨받는다."


def loops(sources: _Sources) -> set[tuple[_Site, str]]:
    """되풀이의 안에서 이벤트를 내는 호출을 기다리는 (자리, 부르는 이름)."""
    return {
        ((path, owner), name)
        for path, text in sources.items()
        for owner, node in _walk(ast.parse(text))
        if isinstance(node, ast.For | ast.While | ast.AsyncFor)
        for inner in ast.walk(node)
        if isinstance(inner, ast.Await) and isinstance(inner.value, ast.Call)
        if (name := ast.unparse(inner.value.func).rsplit(".", 1)[-1]) in EVENT_CALLS
    }


def test_every_loop_that_sends_events_is_listed() -> None:
    assert loops(_sources()) == set(LOOPS)


def test_the_cancel_requests_leave_by_one_exit() -> None:
    """정지, 삭제, 닫힌 채 멈춤, 계좌의 정리, 다시 취소가 모두 한 출구를 지난다."""
    sources = _sources()
    assert calls(sources, "OrderCancelEvent") == {
        EXIT: 1,
        ("bot/bot.py", "Bot._publish_actions.lane"): 1,
    }
    assert calls(sources, "_request_cancel") == {
        ("bot/manager.py", "BotManager._sweep_account.lane"): 1,
        ("bot/manager.py", "BotManager.recancel"): 2,
        ("bot/manager.py", "BotManager._ports"): 1,
    }
    assert calls(sources, "_cancel_orders") == {
        ("bot/executor.py", "BotEffects._step_effect"): 1,
        ("bot/executor.py", "BotEffects._clean_once"): 1,
    }


def test_one_function_judges_where_a_cancel_came_from() -> None:
    """편집과 텔레그램의 수신은 이 길이 아니다."""
    sources = _sources()
    assert calls(sources, "cancelling") == {
        ("core/uncancelled.py", "cancel_requested"): 1,
        ("bot/manager.py", "BotManager._edit_in"): 1,
        ("notification/telegram_receiver.py", "TelegramCommandReceiver._work"): 1,
    }
    assert calls(sources, "cancel_requested") == {
        ("broker/circuit_breaker.py", "CircuitBreaker._tell"): 1,
        DRAIN: 1,
        (DRAIN[0], "FillOutboxPublisher._run"): 1,
        EXIT: 1,
        ("broker/kis_overseas_listing.py", "download"): 1,
        ("broker/fill_scheduler.py", "FillReconcileScheduler._poll_and_apply"): 1,
    }


def test_control_an_added_loop_and_an_added_judgment_are_found() -> None:
    line = "    async def _publish_row(self, row: dict[str, Any]) -> None:\n"
    more = (
        "    async def _other(self, rows: list[Any]) -> None:\n"
        "        for row in rows:\n"
        "            await self._eventbus.publish(row)\n"
        "        asyncio.current_task().cancelling()\n\n"
    )
    changed = _changed(DRAIN[0], line, more + line)
    other = (DRAIN[0], "FillOutboxPublisher._other")
    assert loops(changed) - set(LOOPS) == {(other, "publish")}
    assert calls(changed, "cancelling")[other] == 1
