"""정지가 취소하기로 한 주문은 봇이 다시 돈 뒤의 새 정지에서만 새로 정한다 (#3957).

정리하는 도중에 온 뒤의 명령이 그 목록을 넓히지 않는지, 끝의 알림이 그 봇의 대상인 열린
주문을 모두 보는지, 겹침의 받아들인 칸이 다음 회차나 재기동 뒤에 이어지는지 본다.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from ante.account.models import AccountStatus
from ante.bot.exceptions import BotStateConflict
from ante.bot.lifecycle import STEP_DEADLINE_SECONDS
from ante.eventbus.events import (
    AccountActivatedEvent,
    AccountSuspendedEvent,
    BotStopEvent,
    OrderCancelFailedEvent,
)
from tests.unit._async_test_utils import until
from tests.unit._leftover_rig import (
    leftovers,
    refused_stop,
    relisted,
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
    FAILED,
    STILL,
    _held_retry,
    _suspended_without_a_sweep,
    notes,
)
from tests.unit.test_leftover_orders_overlap import _suspended

__all__ = ["desk", "hands"]


# ── 정지의 목록 ──


async def _stop(desk: Desk) -> Any:
    return await desk.manager.stop_bot(BOT)  # type: ignore[union-attr]


async def _start(desk: Desk) -> Any:
    return await desk.manager.start_bot(BOT)  # type: ignore[union-attr]


async def _rule(desk: Desk) -> Any:
    await desk.bus.publish(BotStopEvent(account_id=ACCOUNT, bot_id=BOT, reason="t"))


async def _halt(desk: Desk) -> Any:
    desk.account.status = AccountStatus.SUSPENDED
    event = AccountSuspendedEvent(account_id=ACCOUNT, reason="t", suspended_by="t")
    await desk.bus.publish(event)


ORDERS = {
    "stop": [_stop],
    "start-stop": [_start, _stop],
    "start-rule": [_start, _rule],
    "start-halt": [_start, _halt],
    "start-stop-start-stop": [_start, _stop, _start, _stop],
    "halt": [_halt],
}


def _refusing(desk: Desk) -> Any:
    """취소를 모두 거부하게 하고, 받게 되돌리는 함수를 준다."""
    real = desk.exchange._cancel
    desk.exchange._cancel = lambda _: NO  # type: ignore[method-assign]

    def accept() -> None:
        desk.exchange._cancel = real  # type: ignore[method-assign]

    return accept


async def _activate(desk: Desk) -> None:
    desk.account.status = AccountStatus.ACTIVE
    await within(desk.bus.publish(AccountActivatedEvent(account_id=ACCOUNT)))
    await within(desk.manager._supervisors[BOT].join())  # type: ignore[union-attr]


@pytest.mark.parametrize("again", [False, True], ids=["running", "after-a-restart"])
@pytest.mark.parametrize("later", ORDERS)
async def test_a_later_command_during_the_cleanup_does_not_widen_the_stop(
    desk: Desk, hands: Hands, later: str, again: bool
) -> None:
    """정리 중의 재개와 정지가 이어 와도 그 사이의 후속 주문은 대상이 아니다."""
    [old] = await desk.give(signal("limit"))
    accept, gate, entered = _refusing(desk), asyncio.Event(), asyncio.Event()
    cancel = desk.gateway.cancel_order

    async def held(*args: Any, **options: Any) -> Any:
        entered.set()
        await gate.wait()
        return await cancel(*args, **options)

    desk.gateway.cancel_order = held  # type: ignore[method-assign]
    work = [asyncio.ensure_future(_stop(desk))]
    await within(entered.wait())
    await desk.enter("fill", stop_limit("sell"))
    [guard] = [o.order_id for o in await desk.open_orders() if o.order_id != old]
    for command in ORDERS[later]:
        work.append(asyncio.ensure_future(command(desk)))
        for _ in range(5):
            await asyncio.sleep(0)
    gate.set()
    await within(asyncio.gather(*work, return_exceptions=True))
    await desk.swept()
    if again:
        desk = await relisted(hands)
    elif desk.account.status is AccountStatus.SUSPENDED:
        await _activate(desk)
    accept()
    seen = retries(desk)
    await rounds(desk, hands, 3)
    sent = [e.order_id for e in seen]
    assert guard not in sent
    assert await desk.status(guard) == "open"
    if not again:
        assert await desk.status(old) == "cancelled"


async def test_only_a_new_run_lets_a_stop_name_its_orders_again(
    desk: Desk, hands: Hands
) -> None:
    """목록은 봇이 다시 돈 뒤의 첫 정지에서만 바뀐다. 삭제도 새로 적지 않는다."""
    manager = desk.manager
    assert manager is not None
    executor = manager._executors[BOT]
    changed: list[int] = []
    save = executor._save_desired

    async def watched(effect: Any, state: Any) -> None:
        before = executor.mark.orders
        await save(effect, state)
        if executor.mark.orders != before:
            changed.append(state.run)

    executor._save_desired = watched  # type: ignore[method-assign]
    _refusing(desk)
    for _ in range(3):
        await desk.give(stop_limit("sell"))
        await desk.stop()
        await desk.enter("fill", stop_limit("sell"))
        await within(manager.start_bot(BOT))
    await desk.stop()
    kept = executor.mark.orders
    await desk.enter("fill", stop_limit("sell"))
    with pytest.raises(BotStateConflict):
        await within(manager.delete_bot(BOT))
    assert executor.mark.orders == kept
    assert changed == [1, 2, 3, 4]


# ── 끝의 알림 ──


async def test_no_end_is_told_while_another_order_of_the_bot_is_owed(
    desk: Desk, hands: Hands
) -> None:
    """다시 취소하던 주문이 끝나도, 새로 대상이 된 열린 주문이 있으면 끝이 아니다."""
    [old] = await refused_stop(desk, hands, signal("limit"))
    accept = _refusing(desk)
    await rounds(desk, hands, 2)
    await desk.enter("fill", stop_limit("sell"))
    accept()
    real = desk.exchange._cancel
    desk.exchange._cancel = (  # type: ignore[method-assign]
        lambda body: real(body) if body["ORGN_ODNO"].endswith("1") else NO
    )
    await _suspended(desk)
    await desk.swept()
    assert await desk.status(old) == "cancelled"
    assert len(await desk.open_orders()) == 1
    await rounds(desk, hands, 3)
    assert notes(desk, DONE) == []
    desk.exchange._cancel = real  # type: ignore[method-assign]
    await rounds(desk, hands, 2)
    assert await desk.open_orders() == []
    assert len(notes(desk, DONE)) == 1


async def test_a_round_that_asked_nothing_tells_nothing(
    desk: Desk, hands: Hands
) -> None:
    """날을 넘겨 요청을 내지 않는 회차는 6시간이 지나도 다시 알리지 않는다."""
    await refused_stop(desk, hands)
    _refusing(desk)
    await rounds(desk, hands, 2)
    assert len(notes(desk, STILL)) == 1
    hands.clock.advance(24 * 3600)
    await rounds(desk, hands, 2)
    assert len(notes(desk, STILL)) == 1


async def test_the_end_is_told_for_an_account_no_longer_listed(
    desk: Desk, hands: Hands
) -> None:
    [old] = await refused_stop(desk, hands)
    _refusing(desk)
    await rounds(desk, hands, 2)

    async def nothing() -> list[Any]:
        return []

    leftovers(desk)
    desk.accounts.list = nothing
    await desk.tracker.mark_terminal(old, "cancelled")
    await rounds(desk, hands, 1)
    assert len(notes(desk, DONE)) == 1


async def test_a_plain_no_of_the_broker_is_a_quiet_retry_too(
    desk: Desk, hands: Hands
) -> None:
    """증권사가 거짓으로 답한 다시 낸 취소도 알림을 내지 않는다."""
    await refused_stop(desk, hands)
    desk.forget()
    failed: list[Any] = []
    desk.bus.subscribe(OrderCancelFailedEvent, failed.append)

    async def refuses(*_: Any, **__: Any) -> bool:
        return False

    desk.broker.cancel_order = refuses
    await rounds(desk, hands, 2)
    assert [e.retry for e in failed] == [True]
    assert notes(desk, FAILED) == []


# ── 활성화 ──


async def test_an_account_activated_while_its_bot_is_busy_keeps_the_guard(
    desk: Desk, hands: Hands
) -> None:
    """감독자가 편집으로 바빠 재개를 처리하지 못했어도 활성 계좌의 손절은 남는다."""
    await desk.stop()
    await desk.enter("fill", stop_limit("sell"))
    [guard] = [o.order_id for o in await desk.open_orders()]
    await _suspended_without_a_sweep(desk)
    await rounds(desk, hands, 1)
    supervisor = desk.manager._supervisors[BOT]  # type: ignore[union-attr]
    done, busy = asyncio.Event(), asyncio.Event()

    async def slow() -> None:
        busy.set()
        await done.wait()

    editing = asyncio.ensure_future(supervisor.edit(slow))
    await within(busy.wait())
    desk.account.status = AccountStatus.ACTIVE
    await within(desk.bus.publish(AccountActivatedEvent(account_id=ACCOUNT)))
    try:
        assert supervisor.state.account_suspended
        sent = retries(desk)
        await rounds(desk, hands, 3)
        assert sent == []
        assert await desk.status(guard) == "open"
    finally:
        done.set()
        await within(editing)


# ── 받아들인 칸 ──


async def test_an_order_tried_earlier_waits_for_the_next_round(
    desk: Desk, hands: Hands
) -> None:
    """첫째를 맡긴 정리가 둘째를 일찍 시도해 거부되면, 둘째는 다음 회차가 거둔다."""
    task, [first, second] = await _held_retry(
        desk, hands, signal("limit"), signal("limit")
    )
    await _suspended(desk)
    desk.exchange.cancels = [NO, NO]
    desk.exchange.gate.set()
    await within(task)
    await desk.swept()
    assert await desk.status(first) == "cancelled"
    assert await desk.status(second) == "open"
    await rounds(desk, hands, 2)
    assert await desk.status(second) == "cancelled"


@pytest.mark.deadline_fact("step", "기다린 몫까지 취소 단계의 기한을 쓴다")
async def test_a_delete_may_stall_by_the_wait_and_then_ends(
    desk: Desk, hands: Hands
) -> None:
    """기다리다 기한에 닿은 삭제는 멈추고, 예산은 남고, 다시 지우면 끝난다."""
    task, [asked] = await _held_retry(desk, hands, signal("limit"))
    manager = desk.manager
    assert manager is not None
    parked = manager._cancelling_order_ids[asked]
    deleting = asyncio.ensure_future(manager.delete_bot(BOT))
    await until(lambda: parked._waiters, "삭제의 기다림")
    desk.parked.fire(STEP_DEADLINE_SECONDS)
    with pytest.raises(BotStateConflict):
        await within(deleting)
    assert desk.treasury.get_budget(BOT) is not None
    assert manager.get_bot(BOT) is not None
    desk.exchange.gate.set()
    await within(task)
    await until(lambda: not manager._cancelling_order_ids, "남은 취소")
    assert await desk.status(asked) == "cancelled"
    await within(manager.delete_bot(BOT))
    assert manager.get_bot(BOT) is None


@pytest.mark.deadline_fact("cap", "맡은 취소가 상한 안에 끝나지 않는다")
async def test_a_cancel_cut_by_the_cap_goes_on_after_the_restart(
    desk: Desk, hands: Hands
) -> None:
    """종료의 상한에 끊긴 맡은 취소의 주문은 다시 뜬 뒤 이어서 거둔다."""
    _, [asked] = await _held_retry(desk, hands, signal("limit"))
    await _suspended(desk)
    manager = desk.manager
    assert manager is not None
    ending = asyncio.ensure_future(manager.stop_all())
    for _ in range(50):
        await asyncio.sleep(0)
    desk.parked.fire_cap()
    await within(ending)
    assert await desk.status(asked) == "open"
    desk.exchange.gate.set()
    again = await relisted(hands)
    await rounds(again, hands, 2)
    assert await again.status(asked) == "cancelled"


async def test_a_delete_waits_for_two_cancels_at_most(desk: Desk, hands: Hands) -> None:
    """다시 낸 취소와 맡은 취소까지만 기다린다. 셋째가 나가 있으면 건너뛴다."""
    [asked] = await desk.give(signal("limit"))
    manager = desk.manager
    record = await desk.tracker.get(asked)
    assert manager is not None
    assert record is not None
    steps = [asyncio.Event() for _ in range(3)]
    manager._handed[asked] = []
    manager._cancelling_order_ids[asked] = steps[0]
    work = asyncio.ensure_future(manager._request_cancel(record, "t", wait=True))
    try:
        for now, then in zip(steps, steps[1:], strict=False):
            await until(lambda now=now: now._waiters, "기다림")
            manager._cancelling_order_ids[asked] = then
            now.set()
        assert await within(work) == "skipped"
    finally:
        manager._handed.clear()
        manager._cancelling_order_ids.clear()
    assert desk.exchange.cancel_bodies == []
