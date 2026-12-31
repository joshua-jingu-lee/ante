"""멈춘 봇의 남은 주문을 국내 어댑터까지 이어 다시 취소한다 (#3957).

봇, 게이트웨이, 추적기, 국내 어댑터와 SQLite DB가 실제이고 증권사의 HTTP와 시계만
가짜다. 회차는 손으로 하나씩 돌린다. 첫 회차는 대상을 적어 두기만 하고 다음 회차부터
취소하므로, 받을 수 있게 된 뒤 두 회차 안에 취소된다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.account.models import AccountStatus
from ante.bot import BotManager
from ante.bot.executor import SAVE_DEADLINE_SECONDS
from ante.bot.leftover_orders import LeftoverOrders
from ante.bot.lifecycle import AccountSuspended
from ante.bot.signal_channel import SignalChannel
from ante.broker.exceptions import APIError
from ante.broker.kis import _RATE_WINDOW_SECONDS
from ante.eventbus.events import (
    AccountActivatedEvent,
    AccountSuspendedEvent,
    NotificationEvent,
    OrderCancelEvent,
    OrderCancelFailedEvent,
)
from ante.main import _restore_bots
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import VIRTUAL, Stack
from tests.unit._first_cancels import ANSWERS, HALTS, KINDS, fault, first_cancels, hang
from tests.unit._kis_wire import adapter
from tests.unit._leftover_rig import (
    launch,
    past,
    refused_stop,
    relisted,
    restored,
    retries,
    rounds,
)
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    LOT,
    NO,
    SYMBOL,
    Desk,
    Hands,
    desk,
    hands,
    signal,
    stop_limit,
    within,
)
from tests.unit.test_bot_desired_save import HeldDb

__all__ = ["desk", "hands", "past"]

FAILED = "주문 취소 실패"
STILL = "멈춘 봇의 주문을 다시 취소하는 중 — 직접 확인 필요"
DONE = "멈춘 봇의 남은 주문 정리 끝"


def notes(desk: Desk, title: str) -> list[NotificationEvent]:
    return [n for n in desk.seen[NotificationEvent] if n.title == title]


# ── 재기동의 앞에 낸 후속 손절 ──


@pytest.mark.parametrize("late", [False, True], ids=["same-second", "late-save"])
async def test_a_follow_up_after_the_stop_survives_a_restart(
    past: Hands, late: bool
) -> None:
    """정지와 엇갈린 체결에 낸 손절은 같은 초여도, 저장이 늦게 끝났어도 남는다."""
    desk = await past.boot()
    manager = desk.manager
    assert manager is not None
    await desk.give(signal("limit"))
    past.clock.advance(1.2)
    held = HeldDb(desk.db)
    manager._desired._db = held  # type: ignore[assignment]
    if late:
        held.hold()
        stopping = asyncio.ensure_future(manager.stop_bot(BOT))
        parked = desk.parked
        await until(lambda: parked.live(SAVE_DEADLINE_SECONDS), "저장을 기다림")
        parked.fire(SAVE_DEADLINE_SECONDS)
        await within(stopping)
    else:
        await desk.stop()
    past.clock.advance(0.3)
    await desk.enter("fill", stop_limit("sell"))
    past.clock.advance(4 if late else 0)
    held.release()
    executor = manager._executors[BOT]
    await until(lambda: not executor.orphans, "늦은 저장")
    [guard] = [o for o in await desk.open_orders() if o.side == "sell"]

    again = await relisted(past)
    sent = retries(again)
    await rounds(again, past, 3)

    assert sent == []
    assert await again.status(guard.order_id) == "open"


# ── 남은 주문이 거둬진다 ──


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("halt", HALTS)
async def test_what_each_halt_left_is_cancelled_within_two_rounds(
    hands: Hands, halt: str, answer: str, kind: str
) -> None:
    """처음에 취소된 정지에는 아무것도 더하지 않고, 남긴 것은 두 회차 안에 거둔다."""
    desk = await hands.boot()
    asked = await hang(desk, kind)
    hands.clock.advance(1)
    tape = await first_cancels(hands, halt, answer, kind, desk=desk, asked=asked)
    left = [o for o in asked if await desk.status(o) == "open"]
    if answer == "ok" or (answer == "breaker" and kind == "stop_limit"):
        assert left == []
        await rounds(desk, hands, 3)
        assert await tape.now() == tape.first
        return
    assert left == asked

    await rounds(desk, hands, 2)

    assert [await desk.status(o) for o in asked] == ["cancelled"] * 2
    assert desk.reserved() == {}
    [end] = notes(desk, DONE)
    assert "취소 2건, 이미 끝남 0건, 그만둠 0건" in end.message
    assert end.level == "info"
    assert notes(desk, STILL) == []


@pytest.mark.parametrize("kind", KINDS)
async def test_a_breaker_opened_during_the_stop_leaves_nothing_behind(
    hands: Hands, kind: str
) -> None:
    """정지 도중에 열린 차단기가 막은 주문도 닿을 수 있게 되면 거둔다."""
    desk = await hands.boot()
    asked = await hang(desk, kind)
    hands.clock.advance(1)
    desk.exchange.cancels = [TimeoutError] * 8
    await desk.stop()
    if kind == "limit":
        assert desk.broker.circuit_breaker.state == "open"
    desk.exchange.cancels = []
    await rounds(desk, hands, 2)
    assert [await desk.status(o) for o in asked] == ["cancelled"] * 2


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("halt", ["stop", "account", "delete", "fault"])
async def test_a_broker_that_refuses_twice_more_is_asked_again(
    hands: Hands, halt: str, kind: str
) -> None:
    desk = await hands.boot()
    asked = await hang(desk, kind)
    hands.clock.advance(1)
    await first_cancels(hands, halt, "refused", kind, desk=desk, asked=asked)
    each = 1 if kind == "limit" else 2
    desk.exchange.cancels = [NO] * (each * 4)
    sent = len(desk.exchange.cancel_bodies)

    await rounds(desk, hands, 3)
    assert len(desk.exchange.cancel_bodies) - sent == each * 4
    assert [await desk.status(o) for o in asked] == ["open"] * 2
    await rounds(desk, hands, 1)
    assert [await desk.status(o) for o in asked] == ["cancelled"] * 2


async def test_a_partly_filled_rest_is_cancelled_and_a_full_fill_ends_it(
    desk: Desk, hands: Hands
) -> None:
    first, second = await refused_stop(desk, hands, stop_limit(), stop_limit())
    desk.exchange.fill(4.0, odno="0000000001")
    desk.exchange.fill(LOT, odno="0000000002")
    await desk.poll()
    await rounds(desk, hands, 2)
    assert await desk.status(first) == "cancelled"
    assert await desk.status(second) == "filled"
    assert desk.reserved() == {}


async def test_a_stalled_delete_goes_through_after_the_orders_are_gone(
    desk: Desk, hands: Hands
) -> None:
    """취소하지 못해 멈춘 삭제는 스스로 잇지 않고, 주문이 취소되면 다시 지울 수 있다."""
    asked = await hang(desk, "limit")
    hands.clock.advance(1)
    await first_cancels(hands, "delete", "refused", "limit", desk=desk, asked=asked)
    manager = desk.manager
    assert manager is not None
    await rounds(desk, hands, 2)
    assert manager.get_bot(BOT) is not None
    await within(manager.delete_bot(BOT))
    assert manager.get_bot(BOT) is None


@pytest.mark.parametrize("entry", ["fill", "external"])
async def test_a_submit_in_flight_at_the_stop_is_cancelled(
    desk: Desk, hands: Hands, entry: str
) -> None:
    """정지하는 순간 보내는 중이던 주문은 접수된 뒤 같은 길로 취소한다."""
    desk.exchange.gate.clear()
    late = asyncio.ensure_future(desk.enter(entry, stop_limit()))
    await until(lambda: desk.exchange.waiting == 1, "제출의 답을 기다림")
    await desk.stop()
    hands.clock.advance(2)
    desk.exchange.gate.set()
    await within(late)
    [order] = await desk.open_orders()

    await rounds(desk, hands, 2)

    assert await desk.status(order.order_id) == "cancelled"


async def test_the_first_retry_waits_a_minute_after_the_stop(
    desk: Desk, hands: Hands
) -> None:
    await refused_stop(desk, hands)
    sent = retries(desk)
    await rounds(desk, hands, 1)
    assert sent == []
    await rounds(desk, hands, 1)
    assert len(sent) == 1


async def test_the_first_round_after_a_restart_only_takes_note(hands: Hands) -> None:
    """기억이 빈 재기동 뒤에도 유예 한 회차가 지켜진다."""
    desk = await hands.boot()
    [old] = await refused_stop(desk, hands)
    await rounds(desk, hands, 1)
    again = await relisted(hands)
    sent = retries(again)
    await rounds(again, hands, 1)
    assert sent == []
    await rounds(again, hands, 1)
    assert [e.order_id for e in sent] == [old]


@pytest.mark.parametrize("halt", ["account", "delete"])
async def test_a_second_halt_gives_the_grace_again(
    desk: Desk, hands: Hands, halt: str
) -> None:
    """다시 정지한 계좌와 다시 지운 봇에도 첫 취소는 1분이 지난 뒤다."""
    asked = await hang(desk, "limit")
    hands.clock.advance(1)
    refusing = desk.exchange._cancel
    desk.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    await HALTS[halt](desk)
    await rounds(desk, hands, 1)
    if halt == "account":
        desk.account.status = AccountStatus.ACTIVE
        await within(desk.bus.publish(AccountActivatedEvent(account_id=ACCOUNT)))
    hands.clock.advance(1)
    await HALTS[halt](desk)
    desk.exchange._cancel = refusing  # type: ignore[method-assign]
    sent = retries(desk)
    await rounds(desk, hands, 1)
    assert sent == []
    await rounds(desk, hands, 1)
    assert [e.order_id for e in sent] == asked


# ── 일부러 남긴 주문을 건드리지 않는다 ──


async def _left_alone(desk: Desk, hands: Hands, order_id: str) -> None:
    sent = retries(desk)
    await rounds(desk, hands, 3)
    assert sent == []
    assert await desk.status(order_id) == "open"


async def test_the_guard_of_a_bot_resting_after_a_restart_stays(hands: Hands) -> None:
    [guard] = await (await hands.boot()).give(stop_limit("sell"))
    again = await relisted(hands)
    await _left_alone(again, hands, guard)
    assert hands.exchange.cancel_bodies == []


async def test_a_bot_waiting_to_restart_keeps_its_orders(
    desk: Desk, hands: Hands
) -> None:
    """자동 재시작을 기다리는 동안에도, 그대로 종료를 맞고 다시 떠도 남는다."""
    [guard] = await desk.give(stop_limit("sell"))
    hands.clock.advance(1)
    desk.bot.config.auto_restart = True
    desk.script.boom = True
    desk.script.step.set()
    supervisor = desk.manager._supervisors[BOT]  # type: ignore[union-attr]
    await until(lambda: supervisor.state.stage.value == "restart_wait", "재시작 대기")
    await _left_alone(desk, hands, guard)
    again = await relisted(hands)
    await _left_alone(again, hands, guard)


async def test_a_follow_up_after_the_stop_stays(desk: Desk, hands: Hands) -> None:
    [old] = await refused_stop(desk, hands)
    hands.clock.advance(1)
    await desk.enter("fill", stop_limit("sell"))
    [guard] = [o.order_id for o in await desk.open_orders() if o.order_id != old]
    await rounds(desk, hands, 3)
    assert await desk.status(old) == "cancelled"
    assert await desk.status(guard) == "open"


async def test_a_bot_started_again_keeps_old_and_new_orders(
    desk: Desk, hands: Hands
) -> None:
    [old] = await refused_stop(desk, hands)
    await rounds(desk, hands, 1)
    await desk.manager.start_bot(BOT)  # type: ignore[union-attr]
    hands.clock.advance(1)
    [new] = await desk.give(stop_limit("sell"))
    await _left_alone(desk, hands, old)
    assert await desk.status(new) == "open"


async def test_a_bot_started_just_before_the_send_is_not_touched(
    desk: Desk, hands: Hands
) -> None:
    """추적기를 다시 읽는 사이에 다시 실행되면 보내지 않는다."""
    [old] = await refused_stop(desk, hands)
    await rounds(desk, hands, 1)
    manager = desk.manager
    assert manager is not None
    still_open = manager._still_open

    async def started_meanwhile(order_id: str) -> bool:
        await manager.start_bot(BOT)
        return await still_open(order_id)

    manager._still_open = started_meanwhile  # type: ignore[method-assign]
    sent = len(desk.exchange.cancel_bodies)
    await rounds(desk, hands, 1)
    assert len(desk.exchange.cancel_bodies) == sent
    assert await desk.status(old) == "open"


async def test_a_stop_during_the_shutdown_does_not_reach_the_guard(
    hands: Hands,
) -> None:
    """종료 중에 온 정지는 취소하지 않았으므로 다시 뜬 뒤에도 취소하지 않는다."""
    desk = await hands.boot()
    [guard] = await desk.give(stop_limit("sell"))
    hands.clock.advance(1)
    manager = desk.manager
    assert manager is not None
    desk.script.stuck = asyncio.Event()
    desk.script.step.set()
    await until(lambda: not desk.script.step.is_set(), "멈추지 않는 스텝의 시작")
    ending = asyncio.ensure_future(manager.stop_all())
    supervisor = manager._supervisors[BOT]
    await until(lambda: supervisor.state.shutting_down, "종료의 시작")
    manager.request_stop(BOT)
    await within(supervisor.join())
    desk.script.stuck.set()
    await within(ending)

    again = await relisted(hands)
    row = await again.manager._desired.load(BOT)  # type: ignore[union-attr]
    assert row is not None
    assert (row.desired.value, row.updated_at) == ("stop", "")
    await _left_alone(again, hands, guard)


@pytest.mark.parametrize("ordered", [True, False], ids=["ordered", "named-trade-off"])
async def test_a_run_whose_save_failed_before_a_restart(
    hands: Hands, ordered: bool
) -> None:
    """실행의 저장이 실패한 봇은 다시 돈 뒤 주문을 냈으면 닿지 않는다.

    주문을 하나도 내지 않은 칸은 이름 붙은 대가다: 앞의 정지가 취소하기로 했던
    주문만 이어서 취소한다.
    """
    desk = await hands.boot()
    [old] = await refused_stop(desk, hands)
    manager = desk.manager
    assert manager is not None

    async def broken(*_: Any, **__: Any) -> None:
        raise OSError("가짜 저장 실패")

    manager._desired.save = broken  # type: ignore[method-assign]
    await manager.start_bot(BOT)
    hands.clock.advance(1)
    new = await desk.give(stop_limit("sell")) if ordered else []

    again = await relisted(hands)
    sent = retries(again)
    await rounds(again, hands, 3)

    assert [e.order_id for e in sent] == ([] if ordered else [old])
    assert [await again.status(o) for o in new] == ["open"] * len(new)


async def test_a_stop_whose_save_failed_is_not_carried_over_a_restart(
    hands: Hands,
) -> None:
    """정지의 의도를 저장하지 못했으면 다시 뜬 뒤에는 재기동으로 쉬는 봇이다."""
    desk = await hands.boot()
    manager = desk.manager
    assert manager is not None

    async def broken(*_: Any, **__: Any) -> None:
        raise OSError("가짜 저장 실패")

    manager._desired.save = broken  # type: ignore[method-assign]
    [old] = await refused_stop(desk, hands)
    await _left_alone(await relisted(hands), hands, old)


@pytest.mark.parametrize(
    ("side", "place"), [("buy", "reserve"), ("buy", "prepare"), ("sell", "prepare")]
)
async def test_an_order_not_yet_on_its_way_at_the_stop_is_left(
    desk: Desk, hands: Hands, side: str, place: str
) -> None:
    """증권사로 보내기 시작하지 않은 주문이 정지 뒤에 나가면 다시 취소하지 않는다.

    게이트웨이가 받은 뒤 기다리던 매수는 나가지 않는다(#2998).
    """
    owner: Any = desk.gateway if place == "prepare" else desk.treasury
    name = "_prepare_submit" if place == "prepare" else "reserve_for_order"
    prepare, waiting, go = getattr(owner, name), asyncio.Event(), asyncio.Event()

    async def held(*args: Any, **options: Any) -> Any:
        waiting.set()
        await go.wait()
        return await prepare(*args, **options)

    setattr(owner, name, held)
    late = asyncio.ensure_future(desk.enter("fill", stop_limit(side)))
    try:
        await within(waiting.wait())
        await desk.stop()
        hands.clock.advance(1)
    finally:
        go.set()
    await within(late)
    if (side, place) == ("buy", "prepare"):
        assert (await desk.open_orders(), desk.exchange.placed) == ([], [])
        return
    [order] = await desk.open_orders()
    await _left_alone(desk, hands, order.order_id)


async def test_a_submit_in_flight_at_the_stop_is_cancelled_after_a_restart(
    hands: Hands,
) -> None:
    """추적에 뒤에 적혔어도 정지의 앞에 보낸 주문이다(#3945)."""
    desk = await hands.boot()
    desk.exchange.gate.clear()
    late = asyncio.ensure_future(desk.enter("fill", stop_limit()))
    await until(lambda: desk.exchange.waiting == 1, "제출의 답을 기다림")
    await desk.stop()
    hands.clock.advance(2)
    desk.exchange.gate.set()
    await within(late)
    [order] = await desk.open_orders()
    again = await relisted(hands)
    await rounds(again, hands, 2)
    assert await again.status(order.order_id) == "cancelled"


async def test_the_notice_starts_over_after_a_restart(hands: Hands) -> None:
    """알린 기억은 메모리에만 있다."""
    desk = await hands.boot()
    await refused_stop(desk, hands)
    hands.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    await rounds(desk, hands, 2)
    assert len(notes(desk, STILL)) == 1
    again = await relisted(hands)
    await rounds(again, hands, 2)
    assert len(notes(again, STILL)) == 1


# ── 재기동 뒤 ──


async def test_the_stop_goes_on_after_a_restart(hands: Hands) -> None:
    desk = await hands.boot()
    [old] = await refused_stop(desk, hands)
    kept = desk.manager._executors[BOT].mark.at  # type: ignore[union-attr]
    again = await relisted(hands)
    assert again.manager._executors[BOT].mark.at == kept  # type: ignore[union-attr]
    await rounds(again, hands, 2)
    assert await again.status(old) == "cancelled"


@pytest.mark.parametrize(
    "stamp", ["", "?", "2026-12-29 01:00:59", "2026-12-29T01:00:01+00:00|?"]
)
async def test_an_unreadable_moment_is_left_unless_the_account_is_suspended(
    hands: Hands, stamp: str
) -> None:
    """때를 모르면 정지로 쉬는 봇은 대상이 아니고, 정지된 계좌의 봇은 때를 안 본다."""
    desk = await hands.boot()
    [old] = await refused_stop(desk, hands)
    hands.clock.advance(120)
    await desk.db.execute("UPDATE bot_desired SET updated_at = ?", (stamp,))
    again = await relisted(hands)
    await _left_alone(again, hands, old)
    await _suspended_without_a_sweep(again)
    await rounds(again, hands, 2)
    assert await again.status(old) == "cancelled"


async def _suspended_without_a_sweep(desk: Desk) -> None:
    """감독자들에 계좌 정지만 넣는다(처음의 정리는 여기서 보지 않는다)."""
    desk.account.status = AccountStatus.SUSPENDED
    supervisor = desk.manager._supervisors[BOT]  # type: ignore[union-attr]
    supervisor.put(AccountSuspended())
    await within(supervisor.join())


async def test_the_time_of_an_order_is_not_asked(hands: Hands) -> None:
    """주문의 때를 읽지 못해도 추적에 적힌 차례로 가른다."""
    desk = await hands.boot()
    old, other = await refused_stop(desk, hands, stop_limit(), stop_limit())
    await desk.db.execute(
        "UPDATE order_tracker SET submitted_at = NULL WHERE order_id = ?", (other,)
    )
    again = await relisted(hands)
    await rounds(again, hands, 2)
    assert [await again.status(o) for o in (old, other)] == ["cancelled"] * 2


async def test_a_suspended_account_keeps_cancelling_and_activation_ends_it(
    hands: Hands,
) -> None:
    """정지된 계좌의 재기동으로 쉬던 봇의 주문은 활성화하면 그만 취소한다."""
    [order] = await (await hands.boot()).give(stop_limit("sell"))
    hands.clock.advance(1)
    again = await relisted(hands)
    await _suspended_without_a_sweep(again)
    hands.exchange.cancels = [NO] * 4
    await rounds(again, hands, 3)
    assert len(hands.exchange.cancel_bodies) == 4
    again.account.status = AccountStatus.ACTIVE
    await within(again.bus.publish(AccountActivatedEvent(account_id=ACCOUNT)))
    await within(again.manager._supervisors[BOT].join())  # type: ignore[union-attr]
    await _left_alone(again, hands, order)
    [end] = notes(again, DONE)
    assert "취소 0건, 이미 끝남 0건, 그만둠 1건" in end.message


@pytest.mark.parametrize(
    ("left", "suspended", "cancelled"),
    [
        ("stop", False, True),
        ("run", False, False),
        ("run", True, True),
        ("delete", False, True),
        ("gone", False, False),
        ("gone", True, True),
    ],
)
async def test_the_orders_of_a_bot_not_in_the_list(
    hands: Hands, left: str, suspended: bool, cancelled: bool
) -> None:
    """복원이 건너뛰어진 봇은 저장된 바라는 상태의 행으로 가른다."""
    desk = await hands.boot()
    if left == "run":
        [order] = await desk.give(stop_limit("sell"))
        hands.clock.advance(1)
    else:
        [order] = await refused_stop(desk, hands)
    if left == "delete":
        await desk.db.execute("UPDATE bot_desired SET desired = 'delete'")
    elif left == "gone":
        await desk.db.execute("DELETE FROM bot_desired")
    again = await restored(hands)
    if suspended:
        again.account.status = AccountStatus.SUSPENDED
    await rounds(again, hands, 3)
    assert (await again.status(order) == "cancelled") is cancelled


async def test_main_starts_the_work_once_after_the_restore(
    hands: Hands,
) -> None:
    """``main.py`` 의 복원이 작업을 띄우고, 도는 되풀이가 남은 주문을 거둔다."""
    desk = await hands.boot()
    [old] = await refused_stop(desk, hands)
    again = await restored(hands)
    manager = again.manager
    assert manager is not None
    ticks: asyncio.Queue[None] = asyncio.Queue()

    async def tick(_: float) -> None:
        await ticks.get()
        hands.clock.advance(60)

    manager._account_service = again.accounts
    real, manager._sleep = manager._sleep, tick
    await _restore_bots(SimpleNamespace(bot_manager=manager))  # type: ignore[arg-type]
    manager._sleep = real
    ticks.put_nowait(None)

    async def gone() -> bool:
        return await again.status(old) == "cancelled"

    for _ in range(2000):
        if await gone():
            break
        await asyncio.sleep(0.001)
    assert await gone()
    works = manager._leftovers
    assert works is not None
    manager.start_leftover_orders()
    assert manager._leftovers is works
    loop = works._loop
    assert loop is not None
    assert not loop.done()
    await within(manager.stop_all())
    assert loop.done()


# ── 다른 정리와 겹침 ──


async def _held_retry(desk: Desk, hands: Hands, *signals: Any) -> tuple[Any, list[str]]:
    """다시 낸 취소 하나를 증권사의 답 앞에 붙든다."""
    asked = await refused_stop(desk, hands, *signals)
    await rounds(desk, hands, 1)
    hands.clock.advance(60)
    desk.exchange.gate.clear()
    [task] = await launch(desk)
    await until(lambda: desk.exchange.waiting == 1, "다시 낸 취소의 답을 기다림")
    return task, asked


async def _suspend_now(desk: Desk) -> None:
    desk.account.status = AccountStatus.SUSPENDED
    event = AccountSuspendedEvent(account_id=ACCOUNT, reason="t", suspended_by="t")
    await within(desk.bus.publish(event))
    await desk.swept()


async def _restart_and_stop(desk: Desk) -> None:
    manager = desk.manager
    assert manager is not None
    await within(manager.start_bot(BOT))
    cleanup = await within(manager.stop_bot(BOT))
    assert cleanup is not None
    assert cleanup.skipped == 1


MEETS: dict[str, Callable[[Desk], Awaitable[None]]] = {
    "account": _suspend_now,
    "stop": _restart_and_stop,
}


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("answer", ["ok", "refused", "silent"])
@pytest.mark.parametrize("meet", MEETS)
async def test_a_cleanup_that_meets_the_retry_leaves_its_cancel_with_it(
    desk: Desk, hands: Hands, meet: str, answer: str, kind: str
) -> None:
    """정리는 기다리지 않고 답하고, 나가 있던 취소가 실패하면 곧바로 다시 나간다."""
    order = signal("limit") if kind == "limit" else stop_limit()
    task, [asked] = await _held_retry(desk, hands, order)
    events: list[bool] = []
    desk.bus.subscribe(OrderCancelFailedEvent, lambda e: events.append(e.retry))

    await MEETS[meet](desk)
    assert desk.exchange.waiting == 1

    bodies = 2 if kind == "stop_limit" and answer == "refused" else 1
    if answer != "ok":
        given = NO if answer == "refused" else TimeoutError
        desk.exchange.cancels = [given] * bodies
    desk.exchange.gate.set()
    await within(task)

    assert await desk.status(asked) == "cancelled"
    assert events == ([] if answer == "ok" else [True])
    assert desk.reserved() == {}


async def test_the_handed_cancel_is_the_cleanups_own(desk: Desk, hands: Hands) -> None:
    """맡은 취소는 재시도와 차단기와 실패의 알림이 정리가 직접 낸 것과 같다."""
    task, _ = await _held_retry(desk, hands, signal("limit"))
    desk.forget()
    await _suspend_now(desk)
    desk.exchange.cancels = [NO, *[TimeoutError] * 4]
    before = len(desk.exchange.cancel_bodies)
    desk.exchange.gate.set()
    await within(task)
    assert len(desk.exchange.cancel_bodies) - before == 4
    assert desk.broker.circuit_breaker.failure_count == 4
    [failed] = notes(desk, FAILED)
    assert "타임아웃" in failed.message


@pytest.mark.parametrize("valid", [(), (0,), (1,), (0, 1)], ids=str)
async def test_two_handed_cancels_go_once_while_one_is_valid(
    desk: Desk, hands: Hands, valid: tuple[int, ...]
) -> None:
    task, [asked] = await _held_retry(desk, hands, signal("limit"))
    manager = desk.manager
    assert manager is not None
    record = await desk.tracker.get(asked)
    assert record is not None
    for at in (0, 1):
        outcome = await manager._request_cancel(
            record, f"why-{at}", lambda _, at=at: at not in valid
        )
        assert outcome == "skipped"
    reasons: list[str] = []
    desk.bus.subscribe(OrderCancelEvent, lambda e: reasons.append(e.reason))
    desk.exchange.cancels = [NO]
    desk.exchange.gate.set()
    await within(task)
    assert reasons == [f"why-{at}" for at in valid[:1]]
    assert await desk.status(asked) == ("cancelled" if valid else "open")


@pytest.mark.parametrize("answer", ["ok", "refused", "silent"])
async def test_a_delete_waits_for_the_retry_once_and_sends_its_own(
    desk: Desk, hands: Hands, answer: str
) -> None:
    task, [asked] = await _held_retry(desk, hands, signal("limit"))
    manager = desk.manager
    assert manager is not None
    deleting = asyncio.ensure_future(manager.delete_bot(BOT))
    await until(lambda: manager.is_bot_deleting(BOT), "삭제의 시작")
    if answer != "ok":
        desk.exchange.cancels = [NO if answer == "refused" else TimeoutError]
    desk.exchange.gate.set()
    await within(task)
    await within(deleting)
    assert await desk.status(asked) == "cancelled"
    assert manager.get_bot(BOT) is None


async def test_the_work_steps_aside_for_another_bots_stop(
    desk: Desk, hands: Hands
) -> None:
    """그 계좌에 정지 중인 봇이 있으면 다음 요청의 앞에서 비킨다."""
    asked = await refused_stop(desk, hands, signal("limit"), signal("limit", "sell"))
    await rounds(desk, hands, 1)
    manager = desk.manager
    assert manager is not None
    busy = [False]
    real = manager.is_cleaning
    manager.is_cleaning = (  # type: ignore[method-assign]
        lambda account_id: busy[0] or real(account_id)
    )
    sent = retries(desk)
    desk.bus.subscribe(OrderCancelEvent, lambda _: busy.__setitem__(0, True))
    await rounds(desk, hands, 1)
    assert len(sent) == 1
    busy[0] = False
    await rounds(desk, hands, 1)
    assert len(sent) == 2
    assert [await desk.status(o) for o in asked] == ["cancelled"] * 2


async def test_a_stop_that_begins_just_before_the_send_goes_first(
    desk: Desk, hands: Hands
) -> None:
    """추적기를 다시 읽는 사이에 다른 봇의 정지가 시작되면 보내지 않고 비킨다."""
    [asked] = await refused_stop(desk, hands)
    await rounds(desk, hands, 1)
    manager = desk.manager
    assert manager is not None
    busy, still_open, real = [False], manager._still_open, manager.is_cleaning

    async def stopping_meanwhile(order_id: str) -> bool:
        busy[0] = True
        return await still_open(order_id)

    manager._still_open = stopping_meanwhile  # type: ignore[method-assign]
    manager.is_cleaning = (  # type: ignore[method-assign]
        lambda account_id: busy[0] or real(account_id)
    )
    sent = retries(desk)
    await rounds(desk, hands, 1)
    assert sent == []
    manager._still_open = still_open  # type: ignore[method-assign]
    busy[0] = False
    await rounds(desk, hands, 1)
    assert await desk.status(asked) == "cancelled"


# ── 다른 요청을 막지 않는다 ──


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("answer", [NO, TimeoutError], ids=["refused", "silent"])
async def test_ten_dead_orders_do_not_touch_the_breaker(
    desk: Desk, hands: Hands, answer: Any, kind: str
) -> None:
    """이미 끝난 주문 열 건을 열 회차 다시 취소해도 차단기는 그대로다."""
    made = signal("limit", quantity=1) if kind == "limit" else stop_limit(quantity=1)
    await refused_stop(desk, hands, *[made] * 10)
    breaker = desk.broker.circuit_breaker
    breaker.record_failure()
    before = (str(breaker.state), breaker.failure_count, breaker._last_failure_time)
    script = desk.exchange._cancel
    desk.exchange._cancel = lambda _: answer  # type: ignore[method-assign]
    sent = len(desk.exchange.cancel_bodies)
    failed: list[Any] = []
    desk.bus.subscribe(OrderCancelFailedEvent, failed.append)
    await rounds(desk, hands, 11)
    each = 2 if kind == "stop_limit" and answer is NO else 1
    assert len(desk.exchange.cancel_bodies) - sent == 100 * each
    after = (str(breaker.state), breaker.failure_count, breaker._last_failure_time)
    assert after == before
    assert len(failed) == 100
    assert all(e.retry and e.error_message for e in failed)
    desk.exchange._cancel = script  # type: ignore[method-assign]


@pytest.mark.parametrize("kind", KINDS)
async def test_one_request_at_a_time_per_account(
    desk: Desk, hands: Hands, kind: str
) -> None:
    """한 번에 요청 하나이고, 앞 회차가 끝나지 않았으면 새 회차를 띄우지 않는다."""
    made = signal("limit") if kind == "limit" else stop_limit()
    task, _ = await _held_retry(desk, hands, made, made)
    for _ in range(3):
        assert await launch(desk) == [task]
        await asyncio.sleep(0)
    assert desk.exchange.waiting == 1
    desk.exchange.gate.set()
    await within(task)


class Queued:
    """어댑터의 요청 창의 대기를 시계로 재는 ``asyncio``.

    ``waits`` 는 자리를 기다리기 시작할 때마다 시계가 가기 앞에 기다린다.
    """

    def __init__(
        self, hands: Hands, waits: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        self.hands, self.waits = hands, waits

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    async def sleep(self, seconds: float) -> None:
        if self.waits is not None:
            await self.waits()
        self.hands.clock.advance(seconds)
        await asyncio.sleep(0)


@pytest.mark.parametrize("other", ["place", "cancel", "history"])
@pytest.mark.parametrize("paper", [False, True], ids=["live", "paper"])
async def test_another_request_waits_for_two_slots_at_most(
    hands: Hands, monkeypatch: pytest.MonkeyPatch, paper: bool, other: str
) -> None:
    """어느 때에 온 다른 요청도 앞에 이 작업의 요청이 많아야 하나이고 두 자리 안이다."""
    hands.broker = adapter(hands.exchange, is_paper=paper)  # type: ignore[arg-type]
    desk = await hands.boot()
    exchange, broker = hands.exchange, hands.broker
    await refused_stop(desk, hands, *[signal("limit", quantity=1)] * 10)
    await rounds(desk, hands, 1)
    exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    del broker._rate_limit_wait
    monkeypatch.setattr("ante.broker.kis.asyncio", Queued(hands))
    met: list[tuple[int, float, asyncio.Task[None]]] = []

    async def meet() -> None:
        """이 작업이 처음 자리를 기다릴 때 다른 요청 하나를 뒤에 세운다."""
        if met or asyncio.current_task() is not task:
            return
        at = (len(started), hands.clock.monotonic())
        met.append((*at, asyncio.create_task(ask())))
        await until(lambda: len(broker._request_line._line) == 2, "다른 요청이 줄에 섬")

    monkeypatch.setattr("ante.core.request_line.asyncio", Queued(hands, meet))
    requests = {
        "place": lambda: broker.place_order(SYMBOL, "buy", 1, "limit", 1000.0),
        "cancel": lambda: broker.cancel_order("0000000099"),
        "history": lambda: broker.get_order_history(),
    }
    started: list[tuple[float, Any]] = []
    real_send = broker._send_http

    async def send(*args: Any) -> Any:
        started.append((hands.clock.monotonic(), asyncio.current_task()))
        return await real_send(*args)

    async def ask() -> None:
        with suppress(APIError):
            await requests[other]()

    def ahead(before: int, asked: float, work: Any) -> list[Any]:
        """그 요청이 온 뒤 앞서 나간 것들. 기다림이 두 자리 안인지도 본다."""
        [mine] = [n for n, (_, by) in enumerate(started) if by is work][:1]
        assert started[mine][0] - asked <= 2 * _RATE_WINDOW_SECONDS + 1e-6
        return [by for _, by in started[before:mine]]

    broker._send_http = send
    hands.clock.advance(60)
    [task] = await launch(desk)
    await until(lambda: met, "이 작업의 요청이 자리를 기다림")
    [(before, asked, work)] = met
    await within(work)
    assert ahead(before, asked, work) == [task]
    while not task.done():
        before, asked = len(started), hands.clock.monotonic()
        work = asyncio.create_task(ask())
        await within(work)
        assert ahead(before, asked, work) in ([], [task])
        await asyncio.sleep(0)


# ── 끝과 알림 ──


async def test_the_notices_begin_repeat_and_end(desk: Desk, hands: Hands) -> None:
    """한 회차를 돌고도 남으면 한 번, 6시간마다 다시, 끝나면 한 번. 다음 정지도 같다."""
    [first] = await refused_stop(desk, hands)
    real = desk.exchange._cancel
    desk.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    desk.forget()
    await rounds(desk, hands, 1)
    assert notes(desk, STILL) == []
    await rounds(desk, hands, 1)
    [note] = notes(desk, STILL)
    assert (note.level, note.category) == ("warning", "bot")
    assert BOT in note.message and first in note.message
    hands.clock.advance(6 * 3600 - 180)
    await rounds(desk, hands, 1)
    assert len(notes(desk, STILL)) == 1
    await rounds(desk, hands, 2)
    assert len(notes(desk, STILL)) == 2
    desk.exchange._cancel = real  # type: ignore[method-assign]
    await rounds(desk, hands, 3)
    assert len(notes(desk, DONE)) == 1
    assert notes(desk, FAILED) == []
    assert "cancel_failed" not in desk.script.statuses()

    await desk.manager.start_bot(BOT)  # type: ignore[union-attr]
    await refused_stop(desk, hands)
    desk.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    await rounds(desk, hands, 2)
    assert len(notes(desk, STILL)) == 3


async def test_a_fill_and_an_expiry_end_it(desk: Desk, hands: Hands) -> None:
    """날을 넘긴 주문에는 요청도 이벤트도 없고, 만료되면 끝으로 센다."""
    await refused_stop(desk, hands, stop_limit(), stop_limit())
    desk.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    await rounds(desk, hands, 2)
    desk.exchange.fill(LOT, odno="0000000001")
    await desk.poll()
    desk.exchange.close()
    hands.clock.advance(24 * 3600)
    sent = retries(desk)
    await rounds(desk, hands, 3)
    assert sent == []
    assert notes(desk, DONE) == []
    await desk.tracker.expire_stale(ACCOUNT, "20261230")
    await rounds(desk, hands, 1)
    [end] = notes(desk, DONE)
    assert "취소 0건, 이미 끝남 2건, 그만둠 0건" in end.message


async def test_a_failed_publish_is_told_again(desk: Desk, hands: Hands) -> None:
    await refused_stop(desk, hands)
    real = desk.exchange._cancel
    desk.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    publish, broken = desk.bus.publish, [True]

    async def flaky(event: Any) -> None:
        if broken[0] and getattr(event, "title", "") in (STILL, DONE):
            raise OSError("가짜 발행 실패")
        await publish(event)

    desk.bus.publish = flaky  # type: ignore[method-assign]
    await rounds(desk, hands, 2)
    assert notes(desk, STILL) == []
    broken[0] = False
    await rounds(desk, hands, 1)
    assert len(notes(desk, STILL)) == 1
    desk.exchange._cancel = real  # type: ignore[method-assign]
    broken[0] = True
    await rounds(desk, hands, 1)
    assert notes(desk, DONE) == []
    broken[0] = False
    await rounds(desk, hands, 1)
    assert len(notes(desk, DONE)) == 1


async def test_a_faulted_bots_open_channel_hears_no_retry(
    desk: Desk, hands: Hands
) -> None:
    """닫힌 채 멈춘 봇의 시그널 채널은 열려 있어도 다시 낸 취소의 실패를 받지 않는다."""
    await desk.give(stop_limit())
    hands.clock.advance(1)
    frames: list[dict[str, Any]] = []
    channel = SignalChannel(desk.bot, desk.bus, desk.bot._ctx, sink=frames.append)
    channel._subscribe_events()
    try:
        desk.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
        await fault(desk)
        assert [f["status"] for f in frames] == ["cancel_failed"]
        await rounds(desk, hands, 3)
        assert [f["status"] for f in frames] == ["cancel_failed"]
    finally:
        channel._unsubscribe_events()


async def test_a_virtual_account_gets_no_request(tmp_path: Path) -> None:
    """가상의 주문은 추적 기록이 없어 이 작업이 볼 것이 없다."""
    stack = Stack(tmp_path / "virtual.db", VIRTUAL)
    await stack.open(fund=True)
    try:
        manager = BotManager(stack.bus, stack.db, order_tracker=stack.tracker)
        await manager.initialize()
        works = LeftoverOrders(
            manager, stack.tracker, stack.bus, stack.accounts, asyncio.sleep
        )
        await within(stack.bus.publish(stack.validated("o1", "buy", 1000.0)))
        for _ in range(3):
            await works.launch()
            await asyncio.gather(*works._tasks.values())
        assert await stack.tracker.get("o1") is None
        assert stack.broker.cancelled == []
    finally:
        await stack.close()


# ── 종료 ──


async def test_a_shutdown_ends_the_work(desk: Desk, hands: Hands) -> None:
    """회차의 도중에 서버를 멈추면 남는 태스크도 그 뒤의 요청도 없다."""
    task, _ = await _held_retry(desk, hands, signal("limit"), signal("limit"))
    sent = len(desk.exchange.cancel_bodies)
    manager = desk.manager
    assert manager is not None
    await within(manager.stop_all())
    assert task.done()
    desk.exchange.gate.set()
    manager.start_leftover_orders()
    works = manager._leftovers
    assert works is not None
    assert works._loop is None
    assert all(t.done() for t in works._tasks.values())
    assert len(desk.exchange.cancel_bodies) == sent
