"""남은 주문의 다시 취소와 겹친 삭제, 종료, 시계의 되돌아감, 느린 회차 (#3957).

``test_leftover_orders_live.py`` 와 같은 실전의 길 위에서 본다.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from ante.account.models import AccountStatus
from ante.bot.exceptions import BotStateConflict
from ante.bot.leftover_orders import INTERVAL_SECONDS
from ante.core import clock
from ante.eventbus.events import AccountSuspendedEvent, OrderCancelEvent
from tests.unit._async_test_utils import until
from tests.unit._first_cancels import ticking
from tests.unit._leftover_rig import (
    launch,
    leftovers,
    refused_stop,
    relisted,
    restored,
    retries,
    rounds,
)
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    NO,
    Desk,
    Hands,
    desk,
    hands,
    signal,
    stop_limit,
    within,
)
from tests.unit.test_leftover_orders_live import (
    DONE,
    _held_retry,
    _suspend_now,
    notes,
)

__all__ = ["desk", "hands"]


# ── 삭제 ──


@pytest.mark.parametrize("orders", [1, 3])
@pytest.mark.parametrize(
    ("failures", "sweeps"), [(f, s) for s in (0, 1, 2) for f in (0, 1, 2) if f <= s + 1]
)
async def test_a_delete_that_meets_the_retry_ends(
    desk: Desk, hands: Hands, failures: int, sweeps: int, orders: int
) -> None:
    """계좌의 정리가 맡긴 취소와 겹쳐도 삭제는 제 취소까지 내고 끝난다."""
    task, asked = await _held_retry(desk, hands, *[signal("limit")] * orders)
    manager = desk.manager
    assert manager is not None
    parked = manager._cancelling_order_ids[asked[0]]
    for _ in range(sweeps):
        await _suspended(desk)
    deleting = asyncio.ensure_future(manager.delete_bot(BOT))
    await until(lambda: parked._waiters, "삭제가 나가 있던 취소를 기다림")
    desk.exchange.cancels = [NO] * failures
    started = hands.clock.monotonic()
    desk.exchange.gate.set()
    await within(task)
    await within(deleting)
    assert manager.get_bot(BOT) is None
    assert [await desk.status(o) for o in asked] == ["cancelled"] * orders
    assert hands.clock.monotonic() == started
    await desk.swept()


async def _suspended(desk: Desk) -> None:
    """계좌를 정지하고 그 정리가 첫 주문에 닿을 만큼만 기다린다."""
    manager = desk.manager
    assert manager is not None
    desk.account.status = AccountStatus.SUSPENDED
    event = AccountSuspendedEvent(account_id=ACCOUNT, reason="t", suspended_by="t")
    await within(desk.bus.publish(event))
    await until(lambda: not manager._settling, "정리의 시작")
    handed = list(manager._handed.values())
    await until(lambda: any(handed) or not handed, "맡김")


@pytest.mark.parametrize("sweeps", [0, 1])
@pytest.mark.parametrize("answer", ["refused", "silent"])
async def test_a_delete_is_late_by_the_one_request_at_most(
    desk: Desk, hands: Hands, answer: str, sweeps: int
) -> None:
    """삭제가 늦는 것은 나가 있던 요청 하나의 몫뿐이다(거부 1초, 답 없음 10초)."""
    task, _ = await _held_retry(desk, hands, signal("limit"))
    manager = desk.manager
    assert manager is not None
    ticking(desk, hands)
    [parked] = manager._cancelling_order_ids.values()
    for _ in range(sweeps):
        await _suspended(desk)
    deleting = asyncio.ensure_future(manager.delete_bot(BOT))
    await until(lambda: parked._waiters, "삭제가 나가 있던 취소를 기다림")
    first = NO if answer == "refused" else TimeoutError
    desk.exchange.cancels = [first, *[NO] * sweeps]
    started = hands.clock.monotonic()
    desk.exchange.gate.set()
    await within(task)
    await within(deleting)
    own = sweeps + 1
    mine = 1 if answer == "refused" else 10
    assert hands.clock.monotonic() - started == mine + own


async def test_a_delete_that_still_stalls_is_carried_on(
    desk: Desk, hands: Hands
) -> None:
    """삭제의 취소까지 거부되면 멈추고, 그 뒤의 회차가 주문을 이어 취소한다."""
    task, [asked] = await _held_retry(desk, hands, signal("limit"))
    manager = desk.manager
    assert manager is not None
    await _suspend_now(desk)
    deleting = asyncio.ensure_future(manager.delete_bot(BOT))
    parked = manager._cancelling_order_ids[asked]
    await until(lambda: parked._waiters, "삭제가 나가 있던 취소를 기다림")
    desk.exchange.cancels = [NO] * 3
    desk.exchange.gate.set()
    await within(task)
    with pytest.raises(BotStateConflict):
        await within(deleting)
    assert await desk.status(asked) == "open"
    assert notes(desk, DONE) == []
    await rounds(desk, hands, 2)
    assert await desk.status(asked) == "cancelled"
    await within(manager.delete_bot(BOT))
    assert manager.get_bot(BOT) is None


@pytest.mark.parametrize(
    ("kind", "answers", "mine"),
    [
        ("limit", [NO], 1),
        ("limit", [TimeoutError], 10),
        ("stop_limit", [NO, NO], 2),
        ("stop_limit", [NO, TimeoutError], 11),
        ("stop_limit", [TimeoutError], 10),
    ],
)
async def test_a_halt_that_meets_the_retry_is_late_by_that_request_only(
    desk: Desk, hands: Hands, kind: str, answers: list[Any], mine: float
) -> None:
    """계좌 정지와 겹쳐도 주문이 거둬지는 때는 나가 있던 요청의 몫만 늦다."""
    order = signal("limit") if kind == "limit" else stop_limit()
    task, [asked] = await _held_retry(desk, hands, order)
    ticking(desk, hands)
    started = hands.clock.monotonic()
    await _suspend_now(desk)
    assert hands.clock.monotonic() == started
    desk.exchange.cancels = list(answers)
    desk.exchange.gate.set()
    await within(task)
    assert await desk.status(asked) == "cancelled"
    assert hands.clock.monotonic() - started == mine + 1


# ── 종료 ──


@pytest.mark.parametrize("answer", ["refused", "silent"])
@pytest.mark.parametrize("meet", ["account", "stop"])
async def test_a_handed_cancel_goes_out_during_the_shutdown(
    desk: Desk, hands: Hands, meet: str, answer: str
) -> None:
    """맡은 취소가 있으면 종료의 상한 안에서 그것까지 내고, 나머지 회차는 끊는다."""
    task, asked = await _held_retry(desk, hands, signal("limit"), signal("limit"))
    if meet == "account":
        await _suspended(desk)
    else:
        await _restarted_and_stopping(desk)
    manager = desk.manager
    assert manager is not None
    ending = asyncio.ensure_future(manager.stop_all())
    for _ in range(20):
        await asyncio.sleep(0)
    desk.exchange.cancels = [NO if answer == "refused" else TimeoutError]
    sent = retries(desk)
    desk.exchange.gate.set()
    await within(ending)
    assert task.done()
    assert await desk.status(asked[0]) == "cancelled"
    assert sent == []


async def _restarted_and_stopping(desk: Desk) -> None:
    """다시 시작한 봇을 멈춰, 그 정지가 첫 주문의 취소를 맡기게 한다."""
    manager = desk.manager
    assert manager is not None
    await within(manager.start_bot(BOT))
    manager.request_stop(BOT)
    handed = list(manager._handed.values())
    await until(lambda: any(handed), "맡김")


@pytest.mark.deadline_fact("cap", "맡은 취소가 답이 없어도 종료는 상한에서 끝난다")
async def test_a_handed_cancel_does_not_hold_the_shutdown_past_its_cap(
    desk: Desk, hands: Hands
) -> None:
    task, _ = await _held_retry(desk, hands, signal("limit"))
    await _suspended(desk)
    manager = desk.manager
    assert manager is not None
    ending = asyncio.ensure_future(manager.stop_all())
    for _ in range(50):
        await asyncio.sleep(0)
    assert not ending.done()
    desk.parked.fire_cap()
    await within(ending)
    with pytest.raises(asyncio.CancelledError):
        await within(task)


async def test_a_retry_with_nothing_handed_is_cut_by_the_shutdown(
    desk: Desk, hands: Hands
) -> None:
    task, _ = await _held_retry(desk, hands, signal("limit"))
    manager = desk.manager
    assert manager is not None
    await within(manager.stop_all())
    assert task.cancelled()


# ── 시계 ──


@pytest.mark.parametrize("again", [False, True], ids=["running", "after-a-restart"])
@pytest.mark.parametrize("moved", [3600, 0, -1, -3600, -86_400])
async def test_a_follow_up_is_left_wherever_the_clock_goes(
    hands: Hands, moved: float, again: bool
) -> None:
    """정지 뒤에 시계가 어디로 가든 후속 주문은 남고, 정지의 앞의 주문만 취소한다."""
    desk = await hands.boot()
    [old] = await refused_stop(desk, hands)
    _move(hands, moved)
    await desk.enter("fill", stop_limit("sell"))
    [guard] = [o.order_id for o in await desk.open_orders() if o.order_id != old]
    if moved == -86_400:
        _move(hands, 86_400)
        moved = 0
    if again:
        desk = await relisted(hands)
    sent = retries(desk)
    await rounds(desk, hands, 3)
    assert guard not in [e.order_id for e in sent]
    assert await desk.status(guard) == "open"
    if not again:
        assert await desk.status(old) == "cancelled"


def _move(hands: Hands, seconds: float) -> None:
    """벽시계만 옮긴다. 단조 시계는 그대로다."""
    hands.clock._at += timedelta(seconds=seconds)


@pytest.mark.parametrize("moved", [3600, -1, -3600])
async def test_an_order_before_the_stop_is_owed_wherever_the_clock_goes(
    hands: Hands, moved: float
) -> None:
    desk = await hands.boot()
    [order] = await desk.give(stop_limit("sell"))
    _move(hands, moved)
    real = desk.exchange._cancel
    desk.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    await desk.stop()
    desk.exchange._cancel = real  # type: ignore[method-assign]
    await rounds(desk, hands, 2)
    assert await desk.status(order) == "cancelled"


# ── 목록에 없는 봇 ──


async def test_an_account_activated_just_before_the_send_keeps_an_unlisted_guard(
    hands: Hands,
) -> None:
    """복원이 건너뛰어진 봇의 손절은 보내기 직전에 활성화되면 보내지 않는다."""
    desk = await hands.boot()
    [guard] = await desk.give(stop_limit("sell"))
    again = await restored(hands)
    again.account.status = AccountStatus.SUSPENDED
    await rounds(again, hands, 1)
    manager = again.manager
    assert manager is not None
    still_open = manager._still_open

    async def activated_meanwhile(order_id: str) -> bool:
        again.account.status = AccountStatus.ACTIVE
        return await still_open(order_id)

    manager._still_open = activated_meanwhile  # type: ignore[method-assign]
    await rounds(again, hands, 2)
    assert hands.exchange.cancel_bodies == []
    assert await again.status(guard) == "open"


# ── 알림 ──


@pytest.mark.parametrize("ends", ["deleting", "stalled"])
async def test_no_end_is_told_while_a_delete_is_judged(
    desk: Desk, hands: Hands, ends: str
) -> None:
    """끝을 가르는 도중에 삭제가 시작되거나 멈춰도 열린 주문을 끝났다고 하지 않는다."""
    await refused_stop(desk, hands)
    real = desk.exchange._cancel
    desk.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    await rounds(desk, hands, 2)
    manager = desk.manager
    assert manager is not None
    works = leftovers(desk)
    read, sort_out = desk.tracker.get_open_orders, works._sort_out
    busy, gate = asyncio.Event(), desk.exchange.gate
    deleting: list[asyncio.Task[Any]] = []

    async def judging(*args: Any) -> Any:
        gate.clear()
        deleting.append(asyncio.ensure_future(manager.delete_bot(BOT)))
        await until(lambda: desk.exchange.waiting, "삭제의 취소")
        busy.set()
        return await sort_out(*args)

    async def reading(account_id: str) -> Any:
        found = await read(account_id)
        if busy.is_set() and ends == "stalled" and not gate.is_set():
            gate.set()
            await asyncio.wait(deleting)
        return found

    works._sort_out = judging  # type: ignore[method-assign]
    desk.tracker.get_open_orders = reading  # type: ignore[method-assign]
    await rounds(desk, hands, 1)
    assert busy.is_set()
    assert notes(desk, DONE) == []
    gate.set()
    with pytest.raises(BotStateConflict):
        await within(deleting[0])
    works._sort_out = sort_out  # type: ignore[method-assign]
    desk.exchange._cancel = real  # type: ignore[method-assign]
    desk.tracker.get_open_orders = read  # type: ignore[method-assign]
    await rounds(desk, hands, 2)
    assert len(notes(desk, DONE)) == 1


# ── 유예와 되풀이 ──


async def test_a_stop_that_ends_in_a_slow_round_still_gets_its_minute(
    desk: Desk, hands: Hands
) -> None:
    """느린 회차의 도중에 끝난 정지의 주문은 곧이어 온 회차가 취소하지 않는다."""
    task, asked = await _held_retry(desk, hands, signal("limit"), signal("limit"))
    manager = desk.manager
    assert manager is not None
    await within(manager.start_bot(BOT))
    desk.exchange.cancels = [NO] * 4
    stopping = asyncio.ensure_future(manager.stop_bot(BOT))
    handed = list(manager._handed.values())
    await until(lambda: any(handed), "맡김")
    desk.exchange.gate.set()
    await within(stopping)
    stopped = clock.monotonic()
    await within(task)
    assert [await desk.status(o) for o in asked] == ["open"] * 2
    sent: list[float] = []

    def see(event: Any) -> None:
        if event.retry:
            sent.append(clock.monotonic() - stopped)

    desk.bus.subscribe(OrderCancelEvent, see, priority=1000)
    for wait in (1, 1, 60, 60):
        hands.clock.advance(wait)
        for running in await launch(desk):
            await within(running)
    assert sent
    assert min(sent) >= INTERVAL_SECONDS
    assert [await desk.status(o) for o in asked] == ["cancelled"] * 2


async def test_a_round_a_little_early_waits_for_the_rest_of_the_minute(
    desk: Desk, hands: Hands
) -> None:
    """대상을 회차의 시작보다 조금 늦게 봤으면 다음 회차는 모자란 만큼 기다린다."""
    [asked] = await refused_stop(desk, hands)
    works = leftovers(desk)
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)
        hands.clock.advance(seconds)

    works._sleep = sleep
    for wait in (0, INTERVAL_SECONDS - 0.25):
        hands.clock.advance(wait)
        for running in await launch(desk):
            await within(running)
    assert waited == [pytest.approx(0.25)]
    assert await desk.status(asked) == "cancelled"


async def test_the_loop_outlives_an_exception(desk: Desk, hands: Hands) -> None:
    """회차를 띄우다 예외가 나도 되풀이는 다음 간격에 다시 띄운다."""
    works = leftovers(desk)
    ticks: asyncio.Queue[None] = asyncio.Queue()
    calls: list[int] = []

    async def broken() -> None:
        calls.append(1)
        raise OSError("가짜 실패")

    works.launch = broken  # type: ignore[method-assign]
    works._sleep = lambda _: ticks.get()
    works.start()
    for _ in range(2):
        ticks.put_nowait(None)
    await until(lambda: len(calls) == 3, "세 번째 회차")
    assert works._loop is not None
    assert not works._loop.done()
