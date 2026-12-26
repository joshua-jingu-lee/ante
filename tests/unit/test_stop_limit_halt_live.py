"""실제로 낸 스톱지정가를 정지의 길마다 증권사에 취소한다 (#3867).

순서의 불변식은 ``test_stop_limit_halt.py`` 가 손으로 넣은 주문으로 잠근다. 여기는 실제
어댑터의 취소까지 이어 요청, 결과의 수, 알림, 남은 예약을 함께 본다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from ante.account.models import AccountStatus
from ante.account.service import AccountService
from ante.bot.lifecycle import STEP_DEADLINE_SECONDS, Stage
from ante.eventbus.events import (
    AccountSuspendedEvent,
    NotificationEvent,
    OrderCancelFailedEvent,
    OrderFilledEvent,
)
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    COST,
    LIMIT,
    LOT,
    NO,
    Desk,
    Hands,
    desk,
    hands,
    signal,
    stop_limit,
    until,
    within,
)
from tests.unit.test_account_suspend_all_blocks_first import _make_account

__all__ = ["desk", "hands"]

ALLOCATED = 1_000_000.0
CLEANUP = "봇 정리 미완 — 직접 확인 필요"
SWEEP = "계좌 정지 — 주문 정리 결과"

type Halt = Callable[[Desk], Awaitable[None]]


async def _stop(desk: Desk) -> None:
    await desk.stop()


async def _exhaust(desk: Desk) -> None:
    """자동 재시작을 끈 봇의 실행이 예외로 끝난다."""
    assert desk.manager is not None
    state = desk.manager._supervisors[BOT]
    desk.script.boom = True
    desk.script.step.set()
    await until(lambda: state.state.stage is Stage.IDLE, "소진의 정리의 끝")


async def _suspend(desk: Desk) -> None:
    await desk.suspend()


async def _kill(desk: Desk) -> None:
    service = AccountService(desk.db, desk.bus)
    await service.initialize()
    await service.create(_make_account(ACCOUNT))
    desk.account.status = AccountStatus.SUSPENDED
    await within(service.suspend_all(reason="halt", suspended_by="admin"))
    await desk.swept()


async def _delete(desk: Desk) -> None:
    assert desk.manager is not None
    await within(desk.manager.delete_bot(BOT))


HALTS: dict[str, Halt] = {
    "stop": _stop,
    "exhausted": _exhaust,
    "account": _suspend,
    "kill": _kill,
    "delete": _delete,
}
RESTING = [h for h in HALTS if h != "delete"]


async def hang(desk: Desk) -> list[str]:
    """매수 스톱지정가 둘과 매도 스톱지정가 하나를 건다."""
    asked = await desk.give(
        stop_limit(), stop_limit(price=LIMIT + 5), stop_limit("sell")
    )
    assert len(await desk.open_orders()) == 3
    return asked


def bodies(desk: Desk) -> list[tuple[str, str]]:
    """취소 요청의 원주문번호와 주문 구분."""
    return [
        (body["ORGN_ODNO"][-1], body["ORD_DVSN"])
        for body in desk.exchange.cancel_bodies
    ]


@pytest.mark.parametrize("halt", HALTS)
async def test_each_halt_cancels_every_hanging_order_once(
    desk: Desk, halt: str
) -> None:
    """주문마다 원주문의 값을 실은 취소가 한 번이고, 예약이 모두 풀린다."""
    asked = await hang(desk)
    assert len(desk.reserved()) == 2

    await HALTS[halt](desk)

    assert bodies(desk) == [("1", "22"), ("2", "22"), ("3", "22")]
    first = desk.exchange.cancel_bodies[0]
    assert (first["ORD_UNPR"], first["CNDT_PRIC"]) == ("1000", "990")
    assert [await desk.status(o) for o in asked] == ["cancelled"] * 3
    assert desk.reserved() == {}
    assert CLEANUP not in desk.titles()
    if halt != "delete":
        assert desk.available() == ALLOCATED
        assert desk.problems() == []


SILENT = [TimeoutError] * 4


@pytest.mark.parametrize("halt", RESTING)
async def test_the_failures_are_counted_and_the_rest_go_on(
    desk: Desk, halt: str
) -> None:
    """첫째는 두 바디가 거부, 둘째는 답이 없음, 셋째는 성공. 차단기는 그대로다."""
    first, second, third = await hang(desk)
    held = desk.reserved()
    failed: list[str] = []
    desk.bus.subscribe(OrderCancelFailedEvent, lambda e: failed.append(e.order_id))
    desk.exchange.cancels = [NO, NO, *SILENT]

    await HALTS[halt](desk)

    assert bodies(desk) == [
        ("1", "22"),
        ("1", "01"),
        *[("2", "22")] * 4,
        ("3", "22"),
    ]
    assert failed == [first, second]
    assert [await desk.status(o) for o in (first, second, third)] == [
        "open",
        "open",
        "cancelled",
    ]
    assert dict(desk.reserved()) == dict(held)
    title = SWEEP if halt in ("account", "kill") else CLEANUP
    [note] = [n for n in desk.seen[NotificationEvent] if n.title == title]
    assert note.level == "warning"
    assert "미체결 주문 취소: 1건 (실패 2건" in note.message
    assert desk.broker.circuit_breaker.failure_count == 0
    assert desk.problems() == []


async def test_a_mixed_stop_cancels_the_limit_order_as_before(desk: Desk) -> None:
    await desk.give(signal("limit"), stop_limit())
    cleanup = await desk.stop()
    assert (cleanup.cancelled, cleanup.failed) == (2, 0)
    assert bodies(desk) == [("1", "01"), ("2", "22")]
    assert "CNDT_PRIC" not in desk.exchange.cancel_bodies[0]
    assert desk.reserved() == {}


@pytest.mark.deadline_fact("step", "기한을 넘긴 취소의 단계가 뒤에서 이어진다")
async def test_a_stop_past_its_deadline_finishes_the_cancels_behind(
    desk: Desk,
) -> None:
    """기한을 넘기면 미완 하나로 답하고, 남은 취소가 이어진 뒤 예약이 0이다."""
    await hang(desk)
    desk.exchange.gate.clear()
    assert desk.manager is not None
    work = asyncio.ensure_future(desk.manager.stop_bot(BOT))
    await until(
        lambda: (
            desk.exchange.waiting == 1 and desk.parked.live(STEP_DEADLINE_SECONDS) >= 1
        ),
        "첫 취소의 답을 기다림",
    )
    desk.parked.fire(STEP_DEADLINE_SECONDS)
    cleanup = await within(work)

    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.incomplete) == (0, 1)
    assert CLEANUP in desk.titles()
    assert len(desk.reserved()) == 2

    desk.exchange.gate.set()
    orphans = desk.manager._executors[BOT]
    await until(lambda: not orphans.orphans, "남은 취소")
    assert len(bodies(desk)) == 3
    assert (desk.reserved(), desk.available()) == ({}, ALLOCATED)


async def test_a_stop_ends_while_a_settlement_is_stuck(desk: Desk) -> None:
    """체결의 발행이 멈춘 동안에도 정지가 끝나고, 정산을 기다리는 몫만 남는다."""
    [order_id] = await desk.give(stop_limit())
    gate, entered = asyncio.Event(), asyncio.Event()

    async def stuck(event: object) -> None:
        entered.set()
        await gate.wait()

    desk.bus.subscribe(OrderFilledEvent, stuck, priority=1000)
    desk.exchange.fill(4.0)
    await desk.poller._poll_and_apply()
    drain = asyncio.ensure_future(desk.publisher.catch_up_once())
    try:
        await within(entered.wait())
        cleanup = await desk.stop()
        assert (cleanup.cancelled, cleanup.failed, cleanup.incomplete) == (1, 0, 0)
        assert desk.reserved() == {order_id: 4.0 * LIMIT}
    finally:
        gate.set()
        await within(drain)
    assert (desk.reserved(), desk.available()) == ({}, ALLOCATED - 4.0 * LIMIT)
    assert desk.problems() == []


async def test_an_account_halt_cancels_only_after_the_bots_settled(
    desk: Desk,
) -> None:
    """멈추지 않는 스텝이 있는 동안에는 취소가 나가지 않고, 그 사이에 체결될 수 있다."""
    first, second = await desk.give(stop_limit(), stop_limit())
    desk.script.stuck = asyncio.Event()
    desk.script.step.set()
    await until(lambda: not desk.script.step.is_set(), "멈추지 않는 스텝의 시작")

    desk.account.status = AccountStatus.SUSPENDED
    event = AccountSuspendedEvent(account_id=ACCOUNT, reason="t", suspended_by="t")
    await within(desk.bus.publish(event))
    desk.exchange.fill(LOT, odno="0000000001")
    await desk.poll()
    assert await desk.status(first) == "filled"
    assert bodies(desk) == []
    assert await desk.status(second) == "open"

    desk.script.stuck.set()
    await desk.swept()
    assert bodies(desk) == [("2", "22")]
    assert await desk.status(second) == "cancelled"
    assert (desk.reserved(), desk.available()) == ({}, ALLOCATED - LOT * LIMIT)
    assert desk.problems() == []


# ── 실패한 취소, 장이 끝난 뒤 ──


async def test_a_failed_cancel_is_not_retried_by_stopping_again(desk: Desk) -> None:
    await desk.give(stop_limit())
    desk.exchange.cancels = [NO, NO]
    assert (await desk.stop()).failed == 1
    sent = len(bodies(desk))

    again = await desk.stop()

    assert (again.cancelled, again.failed) == (0, 0)
    assert len(bodies(desk)) == sent
    assert desk.reserved() != {}


async def test_a_stop_after_the_close_counts_the_refused_cancel(
    desk: Desk, hands: Hands
) -> None:
    """추적기에 열린 채이므로 취소를 내고, 거부되면 실패로 세어 알린다."""
    await desk.give(stop_limit())
    desk.exchange.close()
    hands.clock.advance(6 * 3600)
    cleanup = await desk.stop()
    assert (cleanup.cancelled, cleanup.failed) == (0, 1)
    assert CLEANUP in desk.titles()
    assert list(desk.reserved().values()) == [COST]


# ── 서버 종료와 재기동 ──


async def _start_then_stop(desk: Desk) -> None:
    assert desk.manager is not None
    await desk.manager.start_bot(BOT)
    await desk.stop()


REACHES: dict[str, Halt] = {
    "account": _suspend,
    "delete": _delete,
    "start-then-stop": _start_then_stop,
}


async def test_a_shutdown_sends_no_cancel(hands: Hands) -> None:
    desk = await hands.boot()
    await hang(desk)
    await desk.shut()
    assert hands.exchange.cancel_bodies == []
    assert [o.open for o in hands.exchange.orders.values()] == [True] * 3


@pytest.mark.parametrize("reach", REACHES)
async def test_after_a_restart_three_ways_reach_the_order(
    hands: Hands, reach: str
) -> None:
    """쉬는 봇의 정지는 취소 0으로 성공하고, 나머지 세 길은 취소를 낸다."""
    [order_id] = await (await hands.boot()).give(stop_limit())
    again = await hands.reboot()
    [order] = await again.open_orders()
    assert (order.order_type, order.stop_price, order.submitted_date) == (
        "stop_limit",
        990.0,
        "20261229",
    )

    cleanup = await again.stop()
    assert (cleanup.cancelled, cleanup.failed) == (0, 0)
    assert hands.exchange.cancel_bodies == []
    assert again.reserved() == {order_id: COST}

    await REACHES[reach](again)
    assert bodies(again) == [("1", "22")]
    assert await again.status(order_id) == "cancelled"
    assert again.reserved() == {}


async def test_a_fill_after_a_restart_is_carried_on(hands: Hands) -> None:
    [order_id] = await (await hands.boot()).give(stop_limit())
    again = await hands.reboot()
    hands.exchange.fill(LOT)
    await again.poll()
    assert await again.status(order_id) == "filled"
    positions: Any = again.positions.get_positions_sync(BOT, account_id=ACCOUNT)
    assert [(p.quantity, p.avg_entry_price) for p in positions] == [(LOT, LIMIT)]
