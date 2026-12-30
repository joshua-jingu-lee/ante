"""정지의 표지에 적는 주문의 ID: 보내는 중이거나 접수 여부를 모르던 것 (#3945).

때와 끝의 표는 ``test_halt_mark.py`` 다. 여기는 표지의 글과 표의 밖의 칸이다.
"""

from __future__ import annotations

import ast
import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, get_type_hints
from uuid import UUID, uuid4

import pytest

from ante.bot.desired_store import DesiredRow, StopMark, last_order, sent_orders, stamp
from ante.bot.lifecycle import Desired, Reason
from ante.core import clock
from ante.eventbus.events import OrderRequestEvent
from tests.unit._halt_mark_table import (
    ENDED,
    OK,
    SENDING,
    UNKNOWN,
    Parked,
    adopt,
    ask,
    last_number,
    parking,
    submitted,
)
from tests.unit._leftover_rig import relisted, restored, retries, rounds
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    NO,
    Desk,
    Hands,
    desk,
    hands,
    signal,
    within,
)
from tests.unit.contracts.test_order_type_definitions import (
    _nodes,
    _Site,
    _Sources,
    _sources,
)

__all__ = ["desk", "hands"]

AT = datetime(2026, 12, 29, 1, 2, 3, tzinfo=UTC)


# ── 표지의 글 ──


def row(text: str) -> DesiredRow:
    return DesiredRow("b", Desired.STOP, Reason.COMMAND, True, text)


@pytest.mark.parametrize("last", ["", "ord-1", "a|b", "a,b"])
@pytest.mark.parametrize("sent", [set(), {"x"}, {"x", "y"}])
def test_the_ids_are_read_back_to_the_letter(last: str, sent: set[str]) -> None:
    text = stamp(AT, last, sent)
    assert last_order(row(text)) == last
    assert sent_orders(row(text)) == sent
    assert text.startswith(AT.isoformat())
    if not sent:
        assert text == f"{AT.isoformat()}|{last}"


@pytest.mark.parametrize("text", ["", "?", "2026-12-29 01:02:03", "a,b", "a|b,c"])
def test_a_mark_of_an_older_version_has_no_ids(text: str) -> None:
    assert sent_orders(row(text)) == frozenset()
    assert sent_orders(None) == frozenset()


def order_ids(sources: _Sources) -> dict[_Site, str]:
    """검증된 주문을 만드는 자리마다 그 주문의 ID로 넘기는 것."""
    return {
        site: ast.unparse(k.value)
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).rsplit(".", 1)[-1] == "OrderValidatedEvent"
        for k in node.keywords
        if k.arg == "order_id"
    }


def test_an_order_id_is_a_uuid() -> None:
    """표지의 글의 구분자(쉼표와 세로줄)가 기대는 사실이다."""
    assert get_type_hints(OrderRequestEvent)["event_id"] is UUID
    assert order_ids(_sources()) == {
        ("rule/engine.py", "RuleEngine._on_order_request"): "str(event.event_id)"
    }
    text = stamp(AT, "", {str(uuid4())})
    assert (text.count(","), text.count("|")) == (1, 1)


# ── 표의 밖의 칸 ──


def mark(desk: Desk) -> StopMark:
    return desk.manager._executors[BOT].mark  # type: ignore[union-attr]


async def test_the_unknown_order_of_an_empty_tracker_is_owed_after_a_restart(
    hands: Hands,
) -> None:
    """정지 때 추적에 주문이 하나도 없었어도 ID로 남는다."""
    desk = await hands.boot()
    order_id = await submitted(desk, ENDED, UNKNOWN)
    number = last_number(desk)
    assert (mark(desk).last, mark(desk).sent) == ("", {order_id})
    again = await relisted(hands)
    assert (mark(again).orders, mark(again).sent) == ({order_id}, {order_id})
    await adopt(again, order_id, number)
    await rounds(again, hands, 2)
    assert await again.status(order_id) == "cancelled"


async def test_a_submit_the_stop_itself_cut_is_owed_after_a_restart(
    hands: Hands,
) -> None:
    """스텝이 보내던 주문을 정지가 끊어도, 뒤에 추적되면 다시 취소한다."""
    desk = await hands.boot()
    parked = Parked(SENDING, OK)
    with parking(desk, parked):
        desk.script.signals = [_sell()]
        desk.script.step.set()
        await within(parked.entered.wait())
        await desk.stop()
    [cut] = desk.tracker.submissions.unknown(ACCOUNT)
    assert mark(desk).sent == {cut.order_id}
    number = last_number(desk)
    again = await relisted(hands)
    await adopt(again, cut.order_id, number)
    await rounds(again, hands, 2)
    assert await again.status(cut.order_id) == "cancelled"


async def test_the_ids_stay_through_a_stop_that_comes_during_the_cleanup(
    hands: Hands,
) -> None:
    """정리 중에 이어 온 재개와 정지가 때를 새로 적어도 ID는 남는다."""
    desk = await hands.boot()
    manager: Any = desk.manager
    gateway: Any = desk.gateway
    await desk.give(_sell())
    with parking(desk, Parked(ENDED, UNKNOWN)):
        sending, order_id = await ask(desk)
        await within(sending)
    number = last_number(desk)
    cancel, entered, go = gateway.cancel_order, asyncio.Event(), asyncio.Event()

    async def held(*args: Any, **more: Any) -> Any:
        entered.set()
        await go.wait()
        return await cancel(*args, **more)

    gateway.cancel_order = held
    work = [asyncio.ensure_future(manager.stop_bot(BOT))]
    try:
        await within(entered.wait())
        first = mark(desk).at
        hands.clock.advance(1)
        work.append(asyncio.ensure_future(manager.start_bot(BOT)))
        await asyncio.sleep(0)
        work.append(asyncio.ensure_future(manager.stop_bot(BOT)))
        await asyncio.sleep(0)
    finally:
        go.set()
        await within(asyncio.gather(*work, return_exceptions=True))
    assert mark(desk).at != first
    saved = await manager._desired.load(BOT)
    assert sent_orders(saved) == mark(desk).sent == {order_id}
    again = await relisted(hands)
    await adopt(again, order_id, number)
    await rounds(again, hands, 2)
    assert await again.status(order_id) == "cancelled"


async def test_an_unlisted_bot_reads_the_ids_from_its_row(hands: Hands) -> None:
    """목록에 없는 봇도 저장된 행의 ID를 본다."""
    desk = await hands.boot()
    order_id = await submitted(desk, ENDED, UNKNOWN)
    number = last_number(desk)
    again = await restored(hands)
    assert again.manager is not None
    assert again.manager.get_bot(BOT) is None
    await adopt(again, order_id, number)
    await rounds(again, hands, 2)
    assert await again.status(order_id) == "cancelled"


@pytest.mark.parametrize("again", [False, True], ids=["running", "after-a-restart"])
@pytest.mark.parametrize("unknown", [2, 3])
@pytest.mark.parametrize("in_flight", [False, True])
async def test_every_unknown_order_of_a_stop_is_owed(
    hands: Hands, unknown: int, in_flight: bool, again: bool
) -> None:
    """모르던 주문이 여럿이고 보내는 중인 것이 섞여도 모두 표지에 든다."""
    desk = await hands.boot()
    [left] = await desk.give(_sell())
    exchange: Any = desk.exchange
    accept, exchange._cancel = exchange._cancel, lambda _: NO
    numbers: dict[str, str] = {}
    for _ in range(unknown):
        with parking(desk, Parked(ENDED, UNKNOWN)):
            sending, order_id = await ask(desk)
            await within(sending)
        numbers[order_id] = last_number(desk)
    if in_flight:
        order_id = await submitted(desk, SENDING, UNKNOWN)
        numbers[order_id] = last_number(desk)
    else:
        await desk.stop()
    assert len(set(numbers.values())) == unknown + in_flight
    assert mark(desk).sent == numbers.keys()
    assert mark(desk).orders == {left, *numbers}
    if again:
        desk = await relisted(hands)
        assert mark(desk).sent == numbers.keys()
    for order_id, number in numbers.items():
        await adopt(desk, order_id, number)
    exchange._cancel = accept
    await rounds(desk, hands, 2)
    ended = [await desk.status(order_id) for order_id in (left, *numbers)]
    assert ended == ["cancelled"] * (1 + len(numbers))


async def test_an_ended_order_and_another_bots_order_are_not_written(
    desk: Desk, hands: Hands
) -> None:
    """찾지 못해 끝낸 주문과 다른 봇의 모르는 주문은 표지에 없다."""
    ended: list[str] = []
    others: list[str] = []
    asked: list[str] = []
    for found in (ended, others, asked):
        with parking(desk, Parked(ENDED, UNKNOWN)):
            sending, order_id = await ask(desk)
            await within(sending)
        found.append(order_id)
    store = desk.tracker.submissions
    await store.end(ended, clock.now(UTC).isoformat())
    left = store._left
    left[others[0]] = replace(left[others[0]], bot_id="another")
    await desk.stop()
    assert mark(desk).orders == mark(desk).sent == set(asked)


async def test_a_new_run_forgets_the_ids_of_the_stop_before(
    desk: Desk, hands: Hands
) -> None:
    """실행을 저장하면 표지의 ID는 사라지고, 다음 정지가 그때의 것을 새로 적는다."""
    order_id = await submitted(desk, ENDED, UNKNOWN)
    manager = desk.manager
    assert manager is not None
    await within(manager.start_bot(BOT))
    saved = await manager._desired.load(BOT)
    assert sent_orders(saved) == frozenset()
    await adopt(desk, order_id, last_number(desk))
    seen = retries(desk)
    await rounds(desk, hands, 3)
    assert seen == []
    assert await desk.status(order_id) == "open"
    await desk.stop()
    assert mark(desk).orders == {order_id}
    assert mark(desk).sent == frozenset()


async def test_the_stop_reads_the_unknown_orders_from_memory(desk: Desk) -> None:
    """표지를 적는 자리는 저장 하나 말고 DB와 증권사를 부르지 않는다."""
    order_id = await submitted(desk, ENDED, UNKNOWN)
    executor = desk.manager._executors[BOT]  # type: ignore[union-attr]
    asked, reads = desk.exchange.queries, []
    for name in ("fetch_all", "fetch_one"):
        real = getattr(desk.db, name)

        async def watched(*args: Any, _real: Any = real) -> Any:
            reads.append(args)
            return await _real(*args)

        setattr(desk.db, name, watched)
    found = executor._orders_now()
    assert found.sent == {order_id}
    assert (reads, desk.exchange.queries) == ([], asked)


async def test_the_open_orders_through_a_stop_count_the_named_ones(
    desk: Desk,
) -> None:
    """뒤에 적힌 이름 있는 주문은 그 봇의 다른 남은 주문을 빼지 않는다."""
    first, named_one, other = [(await desk.give(_sell()))[0] for _ in range(3)]
    through = desk.tracker.open_through
    assert await through(ACCOUNT, BOT, first) == frozenset()
    assert await through(ACCOUNT, BOT, first, {named_one}) == frozenset()
    both = {first, named_one, other}
    assert await through(ACCOUNT, BOT, first, {named_one, other}) == both
    assert await through(ACCOUNT, BOT, "", {named_one, other}) == frozenset()
    assert await through(ACCOUNT, BOT, "", both) == both
    assert await through(ACCOUNT, "another", "", {"later"}) == {"later"}


def _sell() -> Any:
    return signal("limit", "sell")
