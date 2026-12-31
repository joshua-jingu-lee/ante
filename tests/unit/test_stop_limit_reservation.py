"""매수 스톱지정가의 예약의 전이를 칸마다 본다 (#3867).

실제 봇, 규칙 엔진, 자금, 게이트웨이, 추적기, 체결의 반영과 발행, 폴러 위에서 돈다.
칸의 끝마다 원장의 등식과 메모리와 DB의 일치(``Desk.problems``)도 선다.
"""

from __future__ import annotations

from typing import Any

import pytest

from ante.bot.exceptions import BotError
from ante.eventbus.events import OrderCancelledEvent, OrderRejectedEvent
from ante.trade.models import TradeStatus
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import BUY_RATE
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    COST,
    LIMIT,
    LOT,
    NO,
    STOP,
    UNTRACKED,
    Desk,
    Hands,
    desk,
    hands,
    signal,
    stop_limit,
    within,
)

__all__ = ["desk", "hands"]

ALLOCATED = 1_000_000.0
WITH_FEE = 1 + BUY_RATE
HALF_DAY = 12 * 3600.0
PART = 4.0
PART_COST = PART * LIMIT * WITH_FEE


async def hung(desk: Desk, **over: Any) -> str:
    """매수 스톱지정가 하나를 걸고 그 주문 ID를 준다."""
    [order_id] = await desk.give(stop_limit(**over))
    assert desk.reserved() == {order_id: COST}
    assert desk.available() == ALLOCATED - COST
    return order_id


async def cancel(desk: Desk, order_id: str) -> None:
    desk.script.cancels = [order_id]
    await desk.step()


# ── 낼 때 ──


async def test_it_reserves_the_limit_price_with_the_commission(desk: Desk) -> None:
    """조건 가격이 아니라 지정가 곱하기 수량에 수수료를 더한 금액이다."""
    assert round(COST, 6) == 10_001.5 != round(STOP * LOT * 1.00015, 6)
    order_id = await hung(desk)
    assert desk.problems() == []
    [trade] = [desk.treasury.get_budget(BOT)]
    assert trade is not None and trade.reserved == COST
    assert await desk.status(order_id) == "open"


async def test_the_limit_order_reserves_the_same_amount(desk: Desk) -> None:
    [order_id] = await desk.give(signal("limit"))
    assert desk.reserved() == {order_id: COST}


async def test_a_buy_beyond_the_budget_is_refused(desk: Desk) -> None:
    """걸어 둔 매수가 예산을 묶으므로 남은 것보다 큰 다음 매수는 거부된다."""
    big = (ALLOCATED - COST) / LIMIT
    await hung(desk)
    await desk.give(stop_limit(quantity=big))
    [rejected] = desk.seen[OrderRejectedEvent]
    assert rejected.reason.startswith("insufficient_budget: need ")
    assert len(desk.exchange.sent) == 1
    assert desk.available() == ALLOCATED - COST


async def test_a_sell_reserves_nothing(desk: Desk) -> None:
    await desk.give(stop_limit("sell"))
    assert (desk.reserved(), desk.available()) == ({}, ALLOCATED)


# ── 접수의 실패와 미상 ──


@pytest.mark.parametrize("answer", [NO, TimeoutError], ids=["refused", "unknown"])
async def test_only_a_clear_refusal_releases_it(desk: Desk, answer: Any) -> None:
    """미상이면 끝을 모르는 제출의 행과 예약이 남는다(#3945)."""
    desk.exchange.refusals = [answer]
    [order_id] = await desk.give(stop_limit())
    held = {order_id: COST} if answer is TimeoutError else {}
    assert (desk.reserved(), desk.available()) == (held, ALLOCATED - sum(held.values()))
    left = [f"R10 {ACCOUNT}/{BOT}/{order_id}: 모름 != 끝남"]
    assert desk.problems() == (left if answer is TimeoutError else [])


async def test_an_unknown_submit_the_broker_took_fills_with_its_reservation(
    desk: Desk,
) -> None:
    """「접수 여부 미상 — 그대로 묶인다」(treasury/04).

    증권사가 주문을 받고 답만 잃는다. 추적되는 다른 지정가가 폴러를 조회하게 하고,
    그 답이 주문을 붙여 체결을 그 예약으로 정산한다.
    """
    exchange = desk.exchange

    def taken_but_unanswered() -> TimeoutError:
        exchange._place(exchange.sent[-1][1])
        return TimeoutError()

    [tracked] = await desk.give(signal("limit"))
    exchange.refusals = [taken_but_unanswered]
    [unknown] = await desk.give(stop_limit())
    assert desk.codes() == ["order_outcome_unknown"]
    [_, taken] = exchange.orders
    assert exchange.orders[taken].open
    assert desk.reserved() == {tracked: COST, unknown: COST}

    exchange.fill(LOT, odno=taken)
    asked = exchange.queries
    await desk.poll()

    assert exchange.queries == asked + 1
    assert exchange.orders[taken].row["tot_ccld_qty"] == f"{LOT:g}"
    assert await desk.status(unknown) == "filled"
    assert desk.reserved() == {tracked: COST}


# ── 취소 ──


async def test_a_cancel_before_the_trigger_releases_it(desk: Desk) -> None:
    order_id = await hung(desk)
    await cancel(desk, order_id)
    assert await desk.status(order_id) == "cancelled"
    assert (desk.reserved(), desk.available()) == ({}, ALLOCATED)
    assert desk.problems() == []


@pytest.mark.parametrize("settled", [False, True], ids=["before", "after"])
async def test_a_cancel_after_a_partial_fill_keeps_the_unsettled_part(
    desk: Desk, settled: bool
) -> None:
    order_id = await hung(desk)
    desk.exchange.fill(PART)
    await desk.poller._poll_and_apply()
    if settled:
        await desk.publisher.catch_up_once()
        assert desk.reserved() == {order_id: pytest.approx(COST - PART_COST)}

    await cancel(desk, order_id)

    waiting = {} if settled else {order_id: pytest.approx(PART_COST)}
    assert desk.reserved() == waiting
    assert desk.available() == pytest.approx(ALLOCATED - PART_COST)
    await desk.publisher.catch_up_once()
    assert (desk.reserved(), desk.available()) == ({}, ALLOCATED - PART_COST)
    assert desk.treasury.get_budget(BOT).spent == pytest.approx(PART_COST)  # type: ignore[union-attr]
    assert desk.problems() == []


async def test_a_fill_seen_after_the_cancel_leaves_the_available_directly(
    desk: Desk,
) -> None:
    order_id = await hung(desk)
    await cancel(desk, order_id)
    assert desk.available() == ALLOCATED

    desk.exchange.fill(PART)
    await desk.poll()

    assert (desk.reserved(), desk.available()) == ({}, ALLOCATED - PART_COST)
    assert desk.problems() == []


async def test_a_cancel_the_broker_refused_keeps_it(desk: Desk) -> None:
    order_id = await hung(desk)
    desk.exchange.cancels = [NO, NO]
    await cancel(desk, order_id)
    assert desk.script.statuses() == ["submitted", "cancel_failed"]
    assert desk.reserved() == {order_id: COST}
    assert desk.problems() == []


# ── 발동과 체결 ──


async def test_the_fills_after_the_trigger_move_it_to_spent(desk: Desk) -> None:
    """부분 체결은 그만큼만 옮기고, 전량이면 지정가보다 싸게 산 나머지를 푼다."""
    order_id = await hung(desk)
    desk.exchange.fill(PART, 995.0)
    await desk.poll()
    assert desk.reserved() == {order_id: pytest.approx(COST - PART * 995.0 * WITH_FEE)}

    desk.exchange.fill(LOT - PART, 995.0)
    await desk.poll()

    assert await desk.status(order_id) == "filled"
    assert (desk.reserved(), desk.available()) == (
        {},
        ALLOCATED - LOT * 995.0 * WITH_FEE,
    )
    [row] = await desk.trades.get_trades(bot_id=BOT, status=TradeStatus.FILLED, limit=1)
    assert row.order_type == "stop_limit"
    assert desk.problems() == []


# ── 장의 끝과 다음 날 ──


async def test_it_stays_bound_until_the_expiry_of_the_next_day(
    desk: Desk, hands: Hands
) -> None:
    order_id = await hung(desk)
    desk.exchange.close()
    hands.clock.advance(6 * 3600)
    await desk.poll()
    await desk.treasury._release_expired_reservations()
    assert await desk.status(order_id) == "open"
    assert desk.reserved() == {order_id: COST}

    desk.forget()
    hands.clock.advance(18 * 3600)
    await desk.treasury._release_expired_reservations()
    assert desk.reserved() == {order_id: COST}
    await desk.poll()
    assert await desk.status(order_id) == "expired"
    await desk.treasury._release_expired_reservations()
    assert (desk.reserved(), desk.available()) == ({}, ALLOCATED)
    assert desk.script.updates == []
    assert desk.problems() == []


@pytest.mark.parametrize("end", ["rejected", "cancelled"])
async def test_an_order_ended_outside_stays_bound_and_is_told(
    desk: Desk, hands: Hands, end: str
) -> None:
    """감시가 알리기만 하고 풀지 않는다. 다음 날의 만료가 푼다."""
    order_id = await hung(desk)
    row = desk.exchange.orders["0000000001"].row
    row |= {"rjct_qty": "10"} if end == "rejected" else {"cncl_yn": "Y"}
    desk.exchange.close()
    for _ in range(3):
        hands.clock.advance(60)
        await desk.poll()
        await desk.treasury._release_expired_reservations()
    assert desk.titles() == [
        "스톱지정가가 증권사에서 거부되거나 취소됨 — 직접 확인 필요"
    ]
    assert await desk.status(order_id) == "open"
    assert desk.reserved() == {order_id: COST}

    hands.clock.advance(2 * HALF_DAY)
    await desk.poll()
    await desk.treasury._release_expired_reservations()
    assert (desk.reserved(), desk.available()) == ({}, ALLOCATED)


# ── 추적 기록의 저장 실패, 재기동, 정지, 삭제 ──


async def test_an_untracked_order_keeps_it_when_the_bot_stops(desk: Desk) -> None:
    """접수됐는데 추적 기록이 없는 주문도 끝을 모른다. 정지가 풀지 않는다."""

    async def fail(**_: Any) -> None:
        raise RuntimeError("저장의 가짜 실패")

    desk.tracker.open = fail  # type: ignore[method-assign, assignment]
    order_id = await hung(desk)
    assert desk.titles() == [UNTRACKED]

    cleanup = await desk.stop()

    assert (cleanup.cancelled, cleanup.failed) == (0, 0)
    assert desk.exchange.cancel_bodies == []
    assert (desk.reserved(), desk.available()) == ({order_id: COST}, ALLOCATED - COST)


async def test_a_restarted_server_keeps_it_with_its_open_order(hands: Hands) -> None:
    order_id = await hung(await hands.boot())
    again = await hands.reboot()
    assert again.reserved() == {order_id: COST}
    [order] = await again.open_orders()
    assert order.order_id == order_id

    hands.exchange.fill(LOT)
    await again.poll()
    assert (again.reserved(), again.available()) == ({}, ALLOCATED - COST)
    assert again.problems() == []


async def test_a_stop_that_cancels_releases_it(desk: Desk) -> None:
    await hung(desk)
    cleanup = await desk.stop()
    assert (cleanup.cancelled, cleanup.failed) == (1, 0)
    assert (desk.reserved(), desk.available()) == ({}, ALLOCATED)


async def test_a_stop_whose_cancel_failed_keeps_it(desk: Desk) -> None:
    order_id = await hung(desk)
    desk.exchange.cancels = [NO, NO]
    cleanup = await desk.stop()
    assert (cleanup.cancelled, cleanup.failed) == (0, 1)
    assert desk.reserved() == {order_id: COST}
    assert desk.problems() == []


async def test_a_delete_does_not_refund_over_a_hanging_order(desk: Desk) -> None:
    """정지와 삭제의 취소가 모두 거부되면 예산을 환수하지 않고 멈춘다."""
    order_id = await hung(desk)
    desk.exchange.cancels = [NO] * 4
    assert desk.manager is not None
    with pytest.raises(BotError):
        await within(desk.manager.delete_bot(BOT))
    budget = desk.treasury.get_budget(BOT)
    assert budget is not None and budget.allocated == ALLOCATED
    assert desk.reserved() == {order_id: COST}

    await within(desk.manager.delete_bot(BOT))
    assert desk.reserved() == {}
    assert desk.treasury.get_budget(BOT) is None


async def test_a_cancel_in_flight_keeps_it_until_the_answer(desk: Desk) -> None:
    """취소의 답이 오기 전에는 풀지 않는다. 답과 함께 한 번 푼다."""
    order_id = await hung(desk)
    done: list[float] = []
    desk.bus.subscribe(OrderCancelledEvent, lambda _: done.append(desk.available()))
    desk.exchange.gate.clear()
    desk.script.cancels = [order_id]
    desk.script.step.set()
    await until(lambda: desk.exchange.waiting == 1, "취소의 답을 기다림")
    assert desk.available() == ALLOCATED - COST
    desk.exchange.gate.set()
    await until(lambda: desk.script.steps == 2, "스텝의 끝")
    assert done == [ALLOCATED]
