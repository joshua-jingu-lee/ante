"""스톱지정가가 증권사의 주문이 되면서 달라지는 동작 (#3867).

전략의 취소와 정정, 한 번뿐인 규칙의 평가, 미복구 매수의 가드, 대사, 받는 시간, 묶이는
매도 가능 수량, 체결의 폴, 발동과 만료의 침묵이다. 정지와 예약은
``test_stop_limit_halt_live.py`` 와 ``test_stop_limit_reservation.py`` 가 본다.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from ante.broker.fill_scheduler import DEFAULT_POLL_INTERVAL
from ante.broker.mock import MockBrokerAdapter
from ante.eventbus.events import NotificationEvent, OrderRejectedEvent
from ante.rule.defaults import resolve_effective_rules
from ante.trade.reconciler import PositionReconciler
from tests.unit._async_test_utils import until
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    KST,
    LIMIT,
    LOST,
    LOT,
    SYMBOL,
    Desk,
    Hands,
    desk,
    hands,
    signal,
    stop_limit,
)

__all__ = ["desk", "hands"]


def sent(desk: Desk) -> list[str]:
    return [body["ORGN_ODNO"][-1] for body in desk.exchange.cancel_bodies]


# ── 전략의 취소와 정정 ──


@pytest.mark.parametrize("entry", ["step", "fill", "update", "external"])
async def test_a_cancel_of_the_strategy_waits_for_the_answer(
    desk: Desk, entry: str
) -> None:
    """어디서 냈든 스텝의 루프가 내고, 답이 오기 전에는 뒤 액션도 다음 스텝도 없다."""
    first, second = await desk.give(stop_limit(), stop_limit())
    desk.script.cancels = [first, second]
    if entry != "step":
        desk.script.cancel_on = "submitted"
        await desk.enter(entry)
        assert (sent(desk), desk.script.cancels) == ([], [])
    done = desk.script.steps
    desk.exchange.gate.clear()
    desk.script.step.set()
    await until(lambda: desk.exchange.waiting == 1, "첫 취소의 답을 기다림")
    desk.script.step.set()
    for _ in range(50):
        await asyncio.sleep(0)
    assert sent(desk) == ["1"]
    assert "cancelled" not in desk.script.statuses()
    assert desk.script.steps == done

    desk.exchange.gate.set()
    await until(lambda: desk.script.steps >= done + 2, "밀린 스텝까지의 끝")
    assert sent(desk) == ["1", "2"]
    assert desk.script.statuses().count("cancelled") == 2


async def test_a_stop_cuts_the_waiting_cancel_and_sends_it_again(desk: Desk) -> None:
    """전략의 취소의 답을 기다리는 동안에도 정지가 끝나고, 정지의 취소가 다시 낸다."""
    first, second = await desk.give(stop_limit(), stop_limit())
    desk.exchange.gate.clear()
    desk.script.cancels = [first]
    desk.script.step.set()
    await until(lambda: desk.exchange.waiting == 1, "취소의 답을 기다림")

    assert desk.manager is not None
    work = asyncio.ensure_future(desk.manager.stop_bot(BOT))
    await until(lambda: sent(desk) == ["1", "1"], "정지의 취소")
    desk.exchange.gate.set()
    cleanup = await asyncio.wait_for(work, 5)

    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed) == (2, 0)
    assert sent(desk) == ["1", "1", "2"]
    assert [await desk.status(o) for o in (first, second)] == ["cancelled"] * 2
    assert desk.reserved() == {}


async def test_a_modify_is_rejected_without_a_request(desk: Desk) -> None:
    [order_id] = await desk.give(stop_limit())
    requests = len(desk.exchange.sent)
    desk.script.modifies = [(order_id, LIMIT - 10)]
    await desk.step()
    update = desk.script.updates[-1]
    assert (update["status"], update["reason"]) == (
        "modify_rejected",
        "modify_unsupported_order_type",
    )
    assert len(desk.exchange.sent) == requests
    assert await desk.status(order_id) == "open"


# ── 규칙과 가드 ──


async def test_the_rules_are_judged_once_when_it_is_placed(desk: Desk) -> None:
    """낸 뒤 보유가 늘어도 걸린 매수는 체결된다. 같은 때의 새 매수는 거부된다."""
    desk.engine.load_rules_from_config(
        [{"type": "position_size", "max_position_amount": 1.5 * LOT * LIMIT}]
    )
    [hung] = await desk.give(stop_limit())
    [bought] = await desk.give(signal("limit"))
    desk.exchange.fill(LOT)
    await desk.poll()
    assert await desk.status(bought) == "filled"

    await desk.give(stop_limit())
    [rejected] = desk.seen[OrderRejectedEvent]
    assert "Position size would exceed limit" in rejected.reason

    desk.exchange.fill(LOT, odno="0000000001")
    await desk.poll()
    assert await desk.status(hung) == "filled"
    [held] = desk.positions.get_positions_sync(BOT, account_id=ACCOUNT)
    assert held.quantity == 2 * LOT
    assert len(desk.seen[OrderRejectedEvent]) == 1


@pytest.mark.parametrize(
    ("seconds", "allowed", "passes"),
    [(59, False, True), (60, False, False), (60, True, True)],
)
async def test_a_hanging_buy_is_an_unrecovered_buy_after_a_minute(
    desk: Desk, hands: Hands, seconds: int, allowed: bool, passes: bool
) -> None:
    await desk.give(stop_limit())
    desk.engine.set_unrecovered_buy_overlap(BOT, allowed)
    hands.clock.advance(seconds)
    await desk.give(signal("limit"))
    assert len(desk.exchange.placed) == 1 + int(passes)
    assert len(desk.seen[OrderRejectedEvent]) == int(not passes)


# ── 대사 ──


@pytest.mark.parametrize(
    ("left", "kept"), [(6.0, LOT), (5.0, 5.0)], ids=["within", "beyond"]
)
async def test_an_outside_sell_within_the_hanging_sell_is_not_corrected(
    desk: Desk, left: float, kept: float
) -> None:
    """걸린 매도 네 주 안의 차이는 미반영 체결로 보고 고치지 않는다. 넘으면 고친다."""
    await desk.hold()
    await desk.give(stop_limit("sell", 4.0))
    reconciler = PositionReconciler(desk.trades, desk.bus, desk.tracker)
    await reconciler.reconcile(
        BOT,
        [{"symbol": SYMBOL, "quantity": left, "avg_price": LIMIT}],
        account_id=ACCOUNT,
    )
    [held] = desk.positions.get_positions_sync(BOT, account_id=ACCOUNT)
    assert held.quantity == kept
    levels = {n.level for n in desk.seen[NotificationEvent]}
    assert levels == ({"info"} if kept == LOT else {"critical"})


# ── 받는 시간과 묶이는 수량 ──


@pytest.mark.parametrize(
    ("hour", "minute", "accepted"),
    [(8, 29, False), (8, 30, True), (15, 29, True), (15, 30, False)],
)
async def test_an_order_outside_the_hours_is_refused_and_told(
    desk: Desk, hands: Hands, hour: int, minute: int, accepted: bool
) -> None:
    desk.exchange.hours = True
    at = datetime(2026, 12, 30, hour, minute, tzinfo=KST)
    hands.clock.advance((at - hands.clock.now(UTC)) / timedelta(seconds=1))
    await desk.give(stop_limit("sell"))
    assert len(await desk.open_orders()) == int(accepted)
    assert desk.titles() == ([] if accepted else [LOST])


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize(("hour", "accepted"), [(8, False), (9, True)])
async def test_the_hours_rule_refuses_first_and_tells_a_sell(
    desk: Desk, hands: Hands, hour: int, accepted: bool, side: str
) -> None:
    """기본 규칙이 실린 실전 국내 계좌의 8시 45분은 증권사에 닿기 전에 거부된다.

    매도의 거부만 알린다 (#3904).
    """
    desk.exchange.hours = True
    desk.engine.load_rules_from_config(resolve_effective_rules(desk.account, None))
    at = datetime(2026, 12, 30, hour, 45, tzinfo=KST)
    hands.clock.advance((at - hands.clock.now(UTC)) / timedelta(seconds=1))
    await desk.give(stop_limit(side))
    assert len(desk.exchange.sent) == int(accepted)
    assert desk.script.statuses() == ["submitted" if accepted else "rejected"]
    told = not accepted and side == "sell"
    assert desk.titles() == ["매도가 거부됨 — 직접 확인 필요"] * told
    rows = await desk.trades.get_trades(bot_id=BOT)
    assert [str(r.status) for r in rows] == ([] if accepted else ["rejected"])


async def test_a_hanging_sell_holds_the_quantity_until_its_cancel(desk: Desk) -> None:
    """걸린 수량을 빼고 답하는 증권사에서 다른 매도는 거부되고, 취소 뒤에는 나간다."""
    await desk.hold()
    [hung] = await desk.give(stop_limit("sell"))
    await desk.give(signal("market", "sell"))
    assert desk.script.statuses() == ["submitted", "failed"]

    desk.script.cancels = [hung]
    await desk.step()
    assert desk.script.statuses()[-1] == "cancelled"
    await desk.give(signal("market", "sell"))
    assert desk.script.statuses()[-1] == "submitted"


# ── 체결의 폴, 발동과 만료의 침묵 ──


async def test_the_poll_reads_the_history_while_it_hangs(
    desk: Desk, hands: Hands
) -> None:
    assert DEFAULT_POLL_INTERVAL == 60
    await desk.poll()
    assert desk.exchange.queries == 0
    await desk.give(stop_limit())
    for count in (1, 2, 3):
        hands.clock.advance(60)
        await desk.poll()
        assert desk.exchange.queries == count


async def test_the_trigger_and_the_expiry_are_silent(hands: Hands) -> None:
    """``mock`` 의 실제 발동과 날짜의 넘김에서 전략이 받는 상태는 접수뿐이다."""
    hands.broker = MockBrokerAdapter({"prices": {SYMBOL: 900.0}})
    desk = await hands.boot()
    fired, kept = await desk.give(
        stop_limit(stop_price=950.0), stop_limit(stop_price=1200.0, price=1210.0)
    )
    await desk.poll()
    assert await desk.status(fired) == "open"
    hands.broker.set_price(SYMBOL, 960.0)
    await desk.poll()
    assert (await desk.status(fired), await desk.status(kept)) == ("filled", "open")

    hands.clock.advance(24 * 3600)
    await desk.poll()
    assert await desk.status(kept) == "expired"
    assert desk.script.statuses() == ["submitted", "submitted"]
