"""정지와 종료가 끊은 요청의 끝과 그 뒤의 정리 (#3905).

봇의 정지, 계좌의 정지, 서버의 종료가 증권사의 답을 기다리는 취소를 끊는다. 끊긴 취소는
실패로 끝나고 추적과 예약은 그대로이며, 뒤이은 정리가 그 주문을 다시 거둔다. 실제의 봇
관리자와 자금과 추적기 위에서 보고 증권사의 HTTP와 관리자의 시계만 가짜다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from ante.account.models import AccountStatus
from ante.eventbus.events import (
    AccountSuspendedEvent,
    NotificationEvent,
    OrderApprovedEvent,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderSubmittedEvent,
)
from tests.unit._bot_supervisor_fakes import Sleep, stop_all_waiting
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    COST,
    LIMIT,
    LOT,
    Desk,
    Hands,
    desk,
    hands,
    signal,
    stop_limit,
    until,
    within,
)

__all__ = ["desk", "hands"]

CUT = "취소 요청의 처리가 도중에 끊겼습니다"
NOT_CANCELLED = "주문 취소 실패"


def _ends(desk: Desk) -> list[Any]:
    """그 뒤로 나는 취소의 끝을 차례로 모은다."""
    seen: list[Any] = []
    for kind in (OrderCancelledEvent, OrderCancelFailedEvent):
        desk.bus.subscribe(kind, seen.append, priority=0)
    return seen


async def _cancel_in_flight(desk: Desk, kind: str = "limit") -> str:
    """전략의 스텝이 낸 취소가 증권사의 답을 기다린다."""
    given = signal("limit") if kind == "limit" else stop_limit()
    [order_id] = await desk.give(given)
    desk.exchange.gate.clear()
    desk.script.cancels = [order_id]
    desk.script.step.set()
    await until(lambda: desk.exchange.waiting == 1, "취소의 답을 기다림")
    desk.forget()
    return order_id


@pytest.mark.parametrize("kind", ["limit", "stop_limit"])
@pytest.mark.parametrize("how", ["bot", "account"])
@pytest.mark.parametrize("accepted", [False, True], ids=["unanswered", "accepted"])
async def test_the_stop_cancels_again_what_it_cut(
    desk: Desk, how: str, accepted: bool, kind: str
) -> None:
    """``accepted`` 면 증권사가 이미 취소를 받아들인 뒤에 답을 잃었다."""
    order_id = await _cancel_in_flight(desk, kind)
    ends = _ends(desk)
    [placed] = desk.exchange.orders.values()
    placed.open = not accepted
    stopping: asyncio.Future[Any] = asyncio.ensure_future(
        desk.stop() if how == "bot" else desk.suspend()
    )
    try:
        await until(lambda: ends, "끊긴 취소의 끝")
        [failed] = ends
        assert isinstance(failed, OrderCancelFailedEvent)
        assert failed.error_message.startswith(CUT)
        assert failed.order_id == order_id
        assert await desk.status(order_id) == "open"
        assert desk.reserved() == pytest.approx({order_id: COST})
    finally:
        desk.exchange.gate.set()
        await within(stopping)
    assert [type(e) for e in ends[1:]] == [
        OrderCancelFailedEvent if accepted else OrderCancelledEvent
    ]
    assert desk.titles().count(NOT_CANCELLED) == 1 + accepted
    if accepted:
        assert await desk.status(order_id) == "open"
        assert desk.reserved() == pytest.approx({order_id: COST})
    else:
        assert await desk.status(order_id) == "cancelled"
        assert desk.reserved() == {}
    assert desk.problems() == []


async def _sweeping(desk: Desk) -> list[str]:
    """계좌의 정리의 첫 취소가 증권사의 답을 기다린다."""
    orders = await desk.give(signal("limit"), signal("limit"))
    desk.exchange.gate.clear()
    desk.forget()
    desk.account.status = AccountStatus.SUSPENDED
    event = AccountSuspendedEvent(account_id=ACCOUNT, reason="t", suspended_by="t")
    await within(desk.bus.publish(event))
    await until(lambda: desk.exchange.waiting == 1, "정리의 취소")
    return orders


async def test_a_shutdown_ends_the_cancel_of_the_sweep_it_cut(desk: Desk) -> None:
    orders = await _sweeping(desk)
    ends = _ends(desk)
    assert desk.manager is not None
    await stop_all_waiting(desk.manager, desk.parked)
    [failed] = ends
    assert isinstance(failed, OrderCancelFailedEvent)
    assert failed.error_message.startswith(CUT)
    assert desk.titles().count(NOT_CANCELLED) == 1
    assert [await desk.status(o) for o in orders] == ["open", "open"]
    assert desk.reserved() == pytest.approx(dict.fromkeys(orders, COST))


@pytest.mark.deadline_fact("cap", "알림의 전송이 돌아오지 않는 종료를 시험한다")
@pytest.mark.parametrize("cut", [_cancel_in_flight, _sweeping])
async def test_a_shutdown_does_not_wait_past_its_cap_for_the_notices(
    desk: Desk, cut: Callable[[Desk], Awaitable[Any]]
) -> None:
    """끊긴 취소의 알림의 전송이 돌아오지 않아도 관리자는 상한에서 돌아온다."""
    await cut(desk)
    sending, sent = asyncio.Event(), asyncio.Event()

    async def slow(event: NotificationEvent) -> None:
        if event.title == NOT_CANCELLED:
            sending.set()
            await sent.wait()

    desk.bus.subscribe(NotificationEvent, slow)
    assert desk.manager is not None
    try:
        stopping = asyncio.ensure_future(desk.manager.stop_all())
        await within(sending.wait())

        def capped() -> bool:
            desk.parked._wake({Sleep.OTHER, Sleep.CAP})
            return stopping.done()

        await until(capped, "종료의 상한")
        await within(stopping)
    finally:
        sent.set()
    assert len(desk.bus.get_history(OrderCancelFailedEvent)) == 1


async def test_a_buy_cut_after_the_shutdown_is_kept_for_the_next_boot(
    hands: Hands,
) -> None:
    """DB가 닫힌 뒤에 끊긴 매수의 예약은 다음 기동에 남고 그 뒤의 정지가 푼다."""
    desk = await hands.boot()
    gate, entered = asyncio.Event(), asyncio.Event()
    real = desk.gateway._get_broker

    async def held(account_id: str) -> Any:
        entered.set()
        await gate.wait()
        return await real(account_id)

    desk.gateway._get_broker = held  # type: ignore[method-assign]
    asked = desk.validated("late", "buy", LIMIT, LOT)
    buying = asyncio.ensure_future(desk.bus.publish(asked))
    try:
        await within(entered.wait())
        desk.forget()
        await desk.shut()
        buying.cancel()
        await asyncio.wait({buying}, timeout=10.0)
    finally:
        gate.set()
    assert buying.cancelled()
    assert desk.codes() == [""]
    again = await hands.boot()
    assert again.reserved() == pytest.approx({"late": COST})
    await again.stop()
    assert again.reserved() == {}


async def test_an_order_cut_before_it_reaches_a_handler_has_no_end(
    desk: Desk,
) -> None:
    """버스의 미들웨어에서 끊긴 승인은 맡은 처리기가 없다. 예약은 정지의 회수가 푼다."""
    entered = asyncio.Event()

    async def held(event: object) -> None:
        if isinstance(event, OrderApprovedEvent):
            entered.set()
            await asyncio.Event().wait()

    desk.bus.use(held)
    asked = desk.validated("early", "buy", LIMIT, LOT)
    buying = asyncio.ensure_future(desk.bus.publish(asked))
    await within(entered.wait())
    buying.cancel()
    await asyncio.wait({buying}, timeout=10.0)
    assert buying.cancelled()
    assert desk.seen[OrderFailedEvent] == desk.seen[OrderSubmittedEvent] == []
    assert desk.exchange.sent == []
    assert desk.reserved() == pytest.approx({"early": COST})
    await desk.stop()
    assert desk.reserved() == {}
