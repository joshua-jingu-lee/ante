"""해외의 취소가 요청에서 끝까지 한 길로 끝난다 (#3965 5c, 스펙 09와 api-gateway).

예약과 지출과 보유는 손으로 적었다. 매수 10주, 100달러다. 증권사의 연결만 가짜다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from itertools import product
from pathlib import Path

import pytest

from ante.broker.kis_overseas import KISOverseasAdapter
from tests.unit._budget_overlap_rig import BUY_RATE
from tests.unit._confirm_rig import UNSURE, confirm_tasks
from tests.unit._overseas_cancel_road import (
    BUSY,
    LISTED,
    LOST,
    OPENED,
    PLACED,
    REFUSED,
    Road,
    road,
)
from tests.unit._overseas_cancel_road import (
    CANCELLED as CANCEL_REPLY,
)
from tests.unit.kis_overseas_wire import Reply

OPEN = ("open", 1000.0, 0.0, 0.0)
GONE = ("cancelled", 0.0, 0.0, 0.0)
CANCELLED = ("Cancelled", "")
UNCONFIRMED = ("CancelFailed", UNSURE)
TOLD = ("CancelFailed", "KIS API Error [40330000]")
FEE = 1 + BUY_RATE
ONCE = pytest.mark.parametrize("once", [False, True], ids=["again", "once"])


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[Road]:
    async with road(tmp_path / "road.db") as made:
        yield made


@ONCE
async def test_a_cancel_shown_in_the_list_ends_as_cancelled(
    at: Road, once: bool
) -> None:
    order_id, number = await at.open()
    await at.desk.cancel(order_id, retry=once)
    assert (await at.money(order_id), at.ends(order_id)) == (OPEN, [])
    await at.desk.settle()
    assert await at.money(order_id) == GONE
    assert at.ends(order_id) == [CANCELLED]
    assert at.book.sent == [number]


@ONCE
async def test_a_later_cancel_finds_what_the_first_could_not(
    at: Road, once: bool
) -> None:
    """목록이 늦으면 예약이 그대로이고, 이미 취소된 주문의 거부를 확인이 끝낸다."""
    order_id, number = await at.open()
    at.book.hidden = True
    await at.cancel(order_id, once=once)
    assert at.ends(order_id) == [UNCONFIRMED]
    assert await at.money(order_id) == OPEN
    await at.cancel(order_id, once=once)
    assert at.ends(order_id) == [UNCONFIRMED] * 2
    assert await at.money(order_id) == OPEN
    at.book.hidden = False
    await at.cancel(order_id, once=once)
    assert at.ends(order_id) == [UNCONFIRMED, UNCONFIRMED, CANCELLED]
    assert await at.money(order_id) == GONE
    assert at.book.sent == [number] * 3


@ONCE
async def test_an_unseen_part_keeps_the_order_until_the_poll(
    at: Road, once: bool
) -> None:
    """반영하지 않은 체결이 있으면 끝내지 않고, 폴이 반영한 뒤의 취소가 끝낸다."""
    order_id, number = await at.open()
    at.book.orders[number].filled = 4.0
    await at.cancel(order_id, once=once)
    assert at.ends(order_id) == [UNCONFIRMED]
    assert await at.money(order_id) == OPEN
    await at.poll()
    state, reserved, spent, held = await at.money(order_id)
    assert (state, held) == ("partially_filled", 4.0)
    assert spent == pytest.approx(400.0 * FEE)
    assert reserved == pytest.approx(600.0, abs=1.0)
    await at.cancel(order_id, once=once)
    assert at.ends(order_id) == [UNCONFIRMED, CANCELLED]
    assert await at.money(order_id) == ("cancelled", 0.0, spent, 4.0)
    # 폴이 남은 수량 0을 읽어 둘째는 보내지 않고 확인이 맡는다
    assert at.book.sent == [number]


@ONCE
async def test_a_filled_order_refuses_the_cancel_and_the_poll_ends_it(
    at: Road, once: bool
) -> None:
    order_id, number = await at.open()
    living = at.book.orders[number]
    living.filled, living.alive = 10.0, False
    await at.cancel(order_id, once=once)
    assert at.ends(order_id) == [TOLD]
    assert await at.money(order_id) == OPEN
    await at.poll()
    state, reserved, spent, held = await at.money(order_id)
    assert (state, reserved, held) == ("filled", 0.0, 10.0)
    assert spent == pytest.approx(1000.0 * FEE)
    assert at.book.sent == [number]


@ONCE
async def test_a_refusal_leaves_the_order_until_a_cancel_is_taken(
    at: Road, once: bool
) -> None:
    """번호를 받은 취소가 없는 거부는 증권사의 글로 끝나고 한 번만 나간다."""
    order_id, number = await at.open()
    at.book.replies = [REFUSED]
    await at.cancel(order_id, once=once)
    assert at.ends(order_id) == [TOLD]
    assert await at.money(order_id) == OPEN
    assert at.book.sent == [number]
    await at.cancel(order_id, once=once)
    assert at.ends(order_id) == [TOLD, CANCELLED]
    assert await at.money(order_id) == GONE


@pytest.mark.parametrize("shown", [True, False], ids=["shown", "hidden"])
@pytest.mark.parametrize("retried", [(False, False), (True, False), (False, True)])
async def test_two_cancels_of_one_order_send_two_and_end_twice(
    at: Road, shown: bool, retried: tuple[bool, bool]
) -> None:
    """정지와 전략이 한 주문에 취소를 둘 내면 뒤의 것이 거부되고, 확인이 둘을 끝낸다."""
    order_id, number = await at.open()
    at.book.hidden = not shown
    for once in retried:
        await at.desk.cancel(order_id, retry=once)
    assert (await at.money(order_id), at.ends(order_id)) == (OPEN, [])
    assert at.book.sent == [number] * 2
    assert at.waits == []
    await at.desk.settle()
    assert at.ends(order_id) == [CANCELLED if shown else UNCONFIRMED] * 2
    assert await at.money(order_id) == (GONE if shown else OPEN)
    assert at.adapter.circuit_breaker.failure_count == 0


@pytest.mark.parametrize("lost", [LOST, BUSY], ids=["lost", "busy"])
async def test_a_failure_that_is_no_refusal_is_never_handed_over(
    at: Road, lost: object
) -> None:
    """번호를 받은 뒤에도 거부가 아닌 실패는 실패다. 예약은 그대로다."""
    order_id, _ = await at.open()
    at.book.hidden = True
    await at.cancel(order_id)
    at.book.replies = [lost] * 4  # type: ignore[list-item]
    at.book.sent.clear()
    await at.desk.cancel(order_id)
    assert at.ends(order_id)[0] == UNCONFIRMED
    assert at.ends(order_id)[1] not in (UNCONFIRMED, CANCELLED)
    assert not at.desk.gateway._confirm.holds(order_id)
    assert (len(at.book.sent), at.waits) == (4, [0, 1, 2])
    assert await at.money(order_id) == OPEN


async def test_a_lost_answer_then_a_refusal_ends_with_the_refusal(at: Road) -> None:
    """앞의 답을 잃어 번호가 없으면, 받아진 취소라도 거부는 실패로 끝난다."""
    order_id, number = await at.open()
    at.book.replies = [LOST, REFUSED]
    await at.cancel(order_id)
    assert at.ends(order_id) == [TOLD]
    assert at.book.sent == [number] * 2
    assert await at.money(order_id) == OPEN


async def test_a_cancel_taken_without_a_number_stays_until_the_expiry(
    at: Road,
) -> None:
    """확인이 열려 있어도 번호를 모르면 끝내지 않고 만료가 끝낸다."""
    order_id, number = await at.open()
    at.book.replies = [Reply.of({"rt_cd": "0", "output": {}})]
    await at.cancel(order_id)
    living = at.book.orders[number]
    living.alive, living.cancels = False, ["0000009001"]
    await at.poll()
    await at.cancel(order_id)
    assert at.ends(order_id)[0] == UNCONFIRMED
    assert CANCELLED not in at.ends(order_id)
    assert await at.money(order_id) == OPEN
    assert at.book.sent == [number]
    at.desk.naps.hand.advance(86400.0)
    await at.poll()
    await at.desk.stack.treasury._release_expired_reservations()
    assert await at.money(order_id) == ("expired", 0.0, 0.0, 0.0)


async def test_in_the_product_every_taken_cancel_stays_unconfirmed(
    tmp_path: Path,
) -> None:
    """근거가 비었으면 증권사가 취소했어도 묻지 않고, 만료까지 주문과 예약이 남는다."""
    assert KISOverseasAdapter.history_proofs == frozenset()
    async with road(tmp_path / "shut.db", opened=False) as at:
        order_id, _ = await at.open()
        asked = at.book.asked
        for _ in range(2):
            await at.cancel(order_id)
        assert at.ends(order_id) == [UNCONFIRMED] * 2
        assert at.book.asked == asked
        await at.poll()
        assert await at.money(order_id) == OPEN
        assert confirm_tasks() == []
        at.desk.naps.hand.advance(86400.0)
        await at.poll()
        await at.desk.stack.treasury._release_expired_reservations()
        assert await at.money(order_id) == ("expired", 0.0, 0.0, 0.0)


@ONCE
async def test_a_stale_quantity_is_refused_and_the_next_cancel_reads_anew(
    at: Road, once: bool
) -> None:
    """읽은 뒤에 는 체결로 거부되면, 폴이 읽은 남은 수량으로 다음 취소가 나간다."""
    order_id, number = await at.open()
    at.book.strict = True
    at.book.orders[number].filled = 4.0
    await at.cancel(order_id, once=once)
    assert at.ends(order_id) == [TOLD]
    assert await at.money(order_id) == OPEN
    await at.poll()
    await at.cancel(order_id, once=True)
    assert at.book.quantities == ["10", "6"]
    assert at.ends(order_id) == [TOLD, CANCELLED]
    state, reserved, _, held = await at.money(order_id)
    assert (state, reserved, held) == ("cancelled", 0.0, 4.0)


async def test_an_order_known_only_from_the_lists_is_cancelled_once(at: Road) -> None:
    """다시 띄운 뒤와 같다. 두 목록만 읽고 한 번 보내 확인까지 간다."""
    order_id, number = await at.open()
    at.book.orders[number].filled = 4.0
    await at.poll()
    at.adapter._known.clear()
    await at.adapter.get_order_history()
    await at.adapter.get_pending_orders()
    await at.cancel(order_id, once=True)
    assert (at.book.sent, at.book.quantities) == ([number], ["6"])
    assert at.ends(order_id) == [CANCELLED]


async def test_an_order_read_to_be_filled_is_not_cancelled(at: Road) -> None:
    order_id, number = await at.open()
    at.book.orders[number].filled = 10.0
    await at.adapter.get_pending_orders()
    await at.cancel(order_id)
    [(kind, why)] = at.ends(order_id)
    assert kind == "CancelFailed" and why.startswith("남은 수량이 없습니다")
    assert at.book.sent == []


async def test_every_spelling_of_the_numbers_meets(at: Road) -> None:
    """접수의 답, 내역의 행, 미체결의 행, 취소의 답이 앞의 0을 저마다 떼거나 붙인다.

    거래소와 남은 수량을 찾고, 취소가 확인되고, 주문의 상태를 찾지 못한 칸이 0이다.
    """
    places = (PLACED, LISTED, OPENED, CANCEL_REPLY)
    missed = []
    for forms in product((False, True), repeat=4):
        bare = frozenset(p for p, off in zip(places, forms, strict=True) if off)
        at.book.bare = bare
        order_id, number = await at.open(bare=PLACED in bare)
        at.book.orders[number].filled = 4.0
        await at.poll()
        at.adapter._known.clear()
        await at.adapter.get_pending_orders()
        tracked = number.lstrip("0") if PLACED in bare else number
        for asked in (tracked, number):
            found = await at.adapter.get_order_status(asked)
            assert found["remaining_quantity"] == 6.0
        at.book.quantities.clear()
        await at.cancel(order_id)
        got = at.book.quantities, at.ends(order_id), await at.desk.status(order_id)
        if got != (["6"], [CANCELLED], "cancelled"):
            missed.append((sorted(bare), got))
    assert missed == []


async def test_an_order_the_lists_never_showed_is_not_sent(at: Road) -> None:
    """거래소를 모르면 요청 없이 실패로 끝나고, 폴이 채운 뒤에는 나간다."""
    order_id, number = await at.open()
    at.adapter._known.clear()
    await at.cancel(order_id)
    [(kind, why)] = at.ends(order_id)
    assert (kind, why) == ("CancelFailed", "취소할 주문의 거래소를 모릅니다")
    assert at.book.sent == []
    assert await at.money(order_id) == OPEN
    await at.poll()
    await at.cancel(order_id)
    assert at.book.sent == [number]
    assert await at.money(order_id) == GONE
