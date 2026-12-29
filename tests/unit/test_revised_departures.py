"""정정한 주문의 취소와 다음 정정은 살아 있는 번호로 나간다 (#3946)."""

from __future__ import annotations

from ante.broker.mock import MockBrokerAdapter
from ante.eventbus.events import (
    OrderCancelFailedEvent,
    OrderCancelledEvent,
    OrderModifyExecutedEvent,
)
from tests.unit._revised_rig import PRICE, Revised, revised
from tests.unit._stop_limit_rig import ACCOUNT, LOT, Hands, hands, signal

__all__ = ["hands"]


async def _cancelled_as(at: Revised, number: str) -> None:
    """그 번호로 취소가 한 번 나갔고 취소로 끝났다."""
    assert at.exchange.cancelled_numbers == [number]
    assert not at.exchange.orders[number].open
    assert len(at.of(OrderCancelledEvent)) == 1
    assert at.of(OrderCancelFailedEvent) == []
    assert (await at.record()).status == "cancelled"
    assert at.desk.reserved() == {}


async def test_a_cancel_after_a_modify_goes_to_the_living_number(hands: Hands) -> None:
    at = await revised(hands)
    first = await at.submit()
    await at.modify()
    await at.cancel()
    number = list(at.exchange.orders)[-1]
    assert number != first
    await _cancelled_as(at, number)


async def test_a_number_changed_during_the_wait_for_the_limit_is_used(
    hands: Hands,
) -> None:
    """요청의 한도를 기다리는 사이에 번호가 바뀌면 바뀐 번호로 나간다."""
    at = await revised(hands)
    first = await at.submit()
    tracker, gateway = at.desk.tracker, at.desk.gateway
    limiter = gateway._get_rate_limiter(ACCOUNT)
    acquire = limiter.acquire

    async def slow() -> None:
        assert await tracker.begin_modify(at.order_id) == first
        moved = at.exchange.revise(first)
        assert moved is not None
        assert await tracker.finish_modify(at.order_id, moved)
        tracker.end_modify(at.order_id)
        await acquire()

    limiter.acquire = slow  # type: ignore[method-assign]
    assert await gateway.cancel_order(at.order_id, account_id=ACCOUNT)
    number = list(at.exchange.orders)[-1]
    assert number != first
    assert at.exchange.cancelled_numbers == [number]
    assert not at.exchange.orders[number].open


async def test_the_next_modify_goes_to_the_living_number(hands: Hands) -> None:
    at = await revised(hands)
    first = await at.submit()
    await at.modify()
    second = list(at.exchange.orders)[-1]
    await at.modify(PRICE - 10.0)
    third = list(at.exchange.orders)[-1]
    assert [b["ORGN_ODNO"] for b in at.exchange.revise_bodies] == [first, second]
    assert [b["KRX_FWDG_ORD_ORGNO"] for b in at.exchange.revise_bodies] == [
        "00950",
        "00951",
    ]
    assert len(at.of(OrderModifyExecutedEvent)) == 2
    await at.cancel()
    await _cancelled_as(at, third)


async def test_the_stop_of_a_bot_cancels_the_living_number(hands: Hands) -> None:
    at = await revised(hands)
    await at.submit()
    await at.modify()
    cleanup = await at.desk.stop()
    assert (cleanup.cancelled, cleanup.order_failed) == (1, 0)
    await _cancelled_as(at, list(at.exchange.orders)[-1])


async def test_the_halt_of_an_account_cancels_the_living_number(hands: Hands) -> None:
    at = await revised(hands)
    await at.submit()
    await at.modify()
    await at.desk.suspend()
    await _cancelled_as(at, list(at.exchange.orders)[-1])


async def test_a_cancel_after_a_restart_goes_to_the_living_number(hands: Hands) -> None:
    at = await revised(hands)
    await at.submit()
    await at.modify()
    order_id, number = at.order_id, list(at.exchange.orders)[-1]
    again = Revised(await hands.reboot(start=True), at.exchange)
    again.order_id = order_id
    await again.cancel()
    await _cancelled_as(again, number)


async def test_the_fake_broker_gives_a_new_number_all_the_way(hands: Hands) -> None:
    """``mock`` 의 조립에서도 정정 뒤의 체결이 붙고 취소가 새 번호로 나간다."""
    broker = MockBrokerAdapter({"fill_mode": "delayed", "delay_polls": 2})
    hands.broker = broker
    at = await revised(hands)

    async def submit() -> list[str]:
        (at.order_id,) = await at.desk.give(signal("limit"))
        await at.modify()
        return list(broker._orders)[-2:]

    old, new = await submit()
    assert (await at.record()).broker_order_id == new
    await at.poll()
    await at.poll()
    assert ((await at.record()).status, at.filled) == ("filled", LOT)
    assert broker._orders[old].status == "modified"

    old, new = await submit()
    await at.cancel()
    assert (await at.record()).status == broker._orders[new].status == "cancelled"
    assert broker._orders[old].status == "modified"
