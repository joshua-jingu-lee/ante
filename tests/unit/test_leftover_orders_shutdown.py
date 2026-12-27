"""종료가 끝을 확인하지 못한 주문을 남기면 한 번 알리고, 다시 뜬 뒤 잇는다 (#3957)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from ante.account.models import AccountStatus
from ante.bot import manager as manager_module
from ante.eventbus.events import NotificationEvent
from tests.unit._async_test_utils import until
from tests.unit._leftover_rig import (
    leftovers,
    refused_stop,
    relisted,
    restored,
    rounds,
)
from tests.unit._stop_limit_rig import (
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
from tests.unit.test_leftover_orders_live import STILL, _held_retry, notes
from tests.unit.test_leftover_orders_overlap import _restarted_and_stopping, _suspended

__all__ = ["desk", "hands"]

LEFT = "서버를 끄는데 취소를 확인하지 못한 주문이 남음 — 직접 확인 필요"


async def _ended(desk: Desk) -> None:
    assert desk.manager is not None
    await within(desk.manager.stop_all())


@pytest.mark.deadline_fact("step", "종료가 삭제의 취소 단계를 끊는다")
@pytest.mark.parametrize("meet", ["alone", "delete"])
async def test_a_shutdown_that_cuts_a_retry_tells_once_and_goes_on(
    desk: Desk, hands: Hands, meet: str
) -> None:
    """다시 낸 취소를 끊은 종료는 경고 하나를 내고, 다시 뜬 뒤의 회차가 거둔다."""
    _, asked = await _held_retry(desk, hands, signal("limit"), signal("limit"))
    manager = desk.manager
    assert manager is not None
    work = []
    if meet == "delete":
        parked = manager._cancelling_order_ids[asked[0]]
        work.append(asyncio.ensure_future(manager.delete_bot(BOT)))
        await until(lambda: parked._waiters, "삭제의 기다림")
        desk.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    ending = asyncio.ensure_future(manager.stop_all())
    for _ in range(20):
        await asyncio.sleep(0)
    desk.exchange.gate.set()
    await within(ending)
    await within(asyncio.gather(*work, return_exceptions=True))
    [note] = notes(desk, LEFT)
    assert (note.level, note.category) == ("warning", "bot")
    assert "2건" in note.message
    assert "다시 띄우면 이어서 취소합니다" in note.message
    if meet == "delete":
        return
    again = await relisted(hands)
    await rounds(again, hands, 2)
    assert [await again.status(o) for o in asked] == ["cancelled"] * 2


async def test_a_shutdown_with_nothing_left_tells_nothing(
    desk: Desk, hands: Hands
) -> None:
    """맡은 취소까지 되었거나, 도는 봇의 손절뿐이면 알리지 않는다."""
    _, [asked] = await _held_retry(desk, hands, signal("limit"))
    await _suspended(desk)
    ending = asyncio.ensure_future(_ended(desk))
    for _ in range(20):
        await asyncio.sleep(0)
    desk.exchange.gate.set()
    await within(ending)
    assert await desk.status(asked) == "cancelled"
    assert notes(desk, LEFT) == []


@pytest.mark.parametrize("how", ["running", "follow-up", "past-day", "started-again"])
async def test_the_orders_left_on_purpose_are_not_told(
    desk: Desk, hands: Hands, how: str
) -> None:
    if how == "running":
        await desk.give(stop_limit("sell"))
    elif how == "follow-up":
        await desk.stop()
        await desk.enter("fill", stop_limit("sell"))
    else:
        await refused_stop(desk, hands)
        desk.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
        await rounds(desk, hands, 2)
        if how == "past-day":
            hands.clock.advance(24 * 3600)
        else:
            await desk.manager.start_bot(BOT)  # type: ignore[union-attr]
    await _ended(desk)
    assert len(await desk.open_orders()) == 1
    assert notes(desk, LEFT) == []


@pytest.mark.parametrize("meet", ["account", "stop"])
@pytest.mark.deadline_fact("cap", "맡은 취소가 답이 없어도 알림은 상한 앞에 나간다")
async def test_the_warning_comes_before_the_cap(
    desk: Desk, hands: Hands, monkeypatch: pytest.MonkeyPatch, meet: str
) -> None:
    """끝나지 않는 맡은 취소를 기다리는 동안에도, 상한을 늘리지 않고 먼저 알린다."""
    monkeypatch.setattr(manager_module, "LAST_WORD_SECONDS", 0.05)
    await _held_retry(desk, hands, signal("limit"))
    if meet == "account":
        await _suspended(desk)
    else:
        await _restarted_and_stopping(desk)
    ending = asyncio.ensure_future(_ended(desk))
    await until(lambda: notes(desk, LEFT), "종료의 경고")
    assert not ending.done()
    desk.parked.fire_cap()
    await within(ending)
    assert len(notes(desk, LEFT)) == 1


@pytest.mark.deadline_fact("cap", "느린 전송은 상한에서 끊긴다")
async def test_a_slow_delivery_does_not_hold_the_shutdown_past_its_cap(
    desk: Desk, hands: Hands
) -> None:
    leftovers(desk)
    await refused_stop(desk, hands)
    sending, sent = asyncio.Event(), []

    async def slow(event: Any) -> None:
        if event.title == LEFT:
            sending.set()
            await asyncio.Event().wait()
            sent.append(event)

    desk.bus.subscribe(NotificationEvent, slow, priority=-1)
    ending = asyncio.ensure_future(_ended(desk))
    await within(sending.wait())
    assert not ending.done()
    desk.parked.fire_cap()
    await within(ending)
    assert sent == []
    desk.bus.unsubscribe(NotificationEvent, slow)


async def test_many_orders_are_shown_as_a_few_and_a_number(
    desk: Desk, hands: Hands
) -> None:
    leftovers(desk)
    asked = await refused_stop(desk, hands, *[signal("limit", quantity=1)] * 7)
    await _ended(desk)
    [note] = notes(desk, LEFT)
    assert "7건" in note.message
    assert "외 2건" in note.message
    assert sum(order in note.message for order in asked) == 5


# ── 목록에 없는 봇 ──


async def test_the_retried_order_of_an_unlisted_bot_is_told(hands: Hands) -> None:
    """복원이 건너뛰어진 봇도, 다시 취소하던 주문이 열린 채 꺼지면 경고에 든다."""
    [asked] = await refused_stop(await hands.boot(), hands)
    again = await restored(hands)
    again.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    await rounds(again, hands, 2)
    await _ended(again)
    [note] = notes(again, LEFT)
    assert "1건" in note.message
    assert asked in note.message


async def test_an_unlisted_order_not_retried_yet_is_a_known_silence(
    hands: Hands,
) -> None:
    """알려진 한계: 기동 뒤 아직 다시 취소하지 않은 그 봇의 주문은 세지 않는다."""
    await refused_stop(await hands.boot(), hands)
    again = await restored(hands)
    await rounds(again, hands, 1)
    await _ended(again)
    assert len(await again.open_orders()) == 1
    assert notes(again, LEFT) == []


async def test_an_unlisted_order_just_let_go_is_a_known_false_warning(
    hands: Hands,
) -> None:
    """알려진 한계: 계좌가 활성화돼 대상에서 빠진 직후의 종료는 그 주문도 센다."""
    [guard] = await (await hands.boot()).give(stop_limit("sell"))
    again = await restored(hands)
    again.account.status = AccountStatus.SUSPENDED
    again.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    await rounds(again, hands, 2)
    again.account.status = AccountStatus.ACTIVE
    await _ended(again)
    [note] = notes(again, LEFT)
    assert guard in note.message


async def test_the_second_order_after_a_delete_overlap_is_not_silent(
    desk: Desk, hands: Hands
) -> None:
    """서버가 살아 있으면, 멈춘 삭제가 남긴 둘째 주문은 다음 회차가 잇고 알린다."""
    _, [first, second] = await _held_retry(
        desk, hands, signal("limit"), signal("limit")
    )
    manager = desk.manager
    assert manager is not None
    parked = manager._cancelling_order_ids[first]
    deleting = asyncio.ensure_future(manager.delete_bot(BOT))
    await until(lambda: parked._waiters, "삭제의 기다림")
    real = desk.exchange._cancel
    desk.exchange._cancel = (  # type: ignore[method-assign]
        lambda body: real(body) if body["ORGN_ODNO"].endswith("2") else NO
    )
    desk.exchange.gate.set()
    await within(asyncio.gather(deleting, return_exceptions=True))
    left = [o for o in (first, second) if await desk.status(o) == "open"]
    assert len(left) == 1
    desk.forget()
    await rounds(desk, hands, 2)
    [note] = notes(desk, STILL)
    assert left[0] in note.message
    began = time.monotonic()
    desk.exchange._cancel = real  # type: ignore[method-assign]
    await rounds(desk, hands, 1)
    assert await desk.open_orders() == []
    assert time.monotonic() - began < 5
