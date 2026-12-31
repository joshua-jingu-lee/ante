"""보낸 취소를 줄 밖에서 확인해 요청마다 끝 하나를 낸다 (#3965, 스펙 api-gateway)."""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

import pytest

from ante.bot.supervisor import _ACTIVE, in_supervisor
from ante.broker import kis
from ante.broker.exceptions import IncompleteListError
from ante.broker.models import LivingAnswer, LivingOrder
from ante.core import clock
from ante.eventbus.events import OrderCancelFailedEvent, OrderCancelledEvent
from ante.gateway import cancel_confirm
from ante.main import _close_db_on_exit, _shutdown
from tests.unit._async_test_utils import until
from tests.unit._confirm_rig import (
    DAY,
    LOT,
    UNSURE,
    Confirms,
    confirm_tasks,
    confirms,
    nothing,
    rows,
)
from tests.unit.kis_overseas_orders import Orders, fill_row, pages_of

CANCELLED, FAILED = "cancelled", "failed"
RESERVED = 1000.0


@pytest.fixture
async def desk(tmp_path: Path) -> AsyncIterator[Confirms]:
    async with confirms(tmp_path / "confirm.db") as made:
        yield made


def cut(number: str) -> Exception:
    return IncompleteListError("끝까지 받지 못함", query="q", received=[])


SHAPES: dict[str, Any] = {
    "취소로 끝남": rows,
    "행이 없음": lambda n: nothing,
    "답이 없음": lambda n: lambda _: None,
    "아직 아님": lambda n: rows(n, cancelled=False),
    "다른 날": lambda n: rows(n, timestamp="20261228"),
    "끊김": cut,
    "행 둘": lambda n: rows(n, n.lstrip("0")),
    "종목이 다름": lambda n: rows(n, symbol="000660"),
    "방향이 다름": lambda n: rows(n, side="sell"),
    "수량이 다름": lambda n: rows(n, quantity=LOT + 1),
    "누적보다 많음": lambda n: rows(n, filled_quantity=4.0),
    "전량 체결": lambda n: rows(n, cancelled=False, filled_quantity=LOT),
}
AGAIN = {"행이 없음", "아직 아님", "다른 날"}
"두 번째로 묻는 답."


async def test_every_answer_ends_every_request_once(desk: Confirms) -> None:
    """첫째 답과 둘째 답과 겹친 요청의 수와 ``retry`` 의 곱."""
    cells = itertools.product(SHAPES, SHAPES, (1, 3), (False, True))
    for first, second, count, retry in cells:
        order_id, number = await desk.open()
        desk.street.answers = [SHAPES[first](number), SHAPES[second](number)]
        asked = len(desk.street.asked)
        desk.ends.clear()
        for _ in range(count):
            await desk.cancel(order_id, retry=retry)
        assert desk.ends == []
        assert desk.reserved(order_id) == RESERVED
        await desk.settle()
        final = second if first in AGAIN else first
        done = final == "취소로 끝남"
        cell = (first, second, count, retry)
        kind = CANCELLED if done else FAILED
        assert desk.ended() == {(order_id, kind): count}, cell
        assert {e.retry for e in desk.ends} == {retry}
        assert len(desk.street.asked) - asked == 1 + (first in AGAIN), cell
        assert await desk.status(order_id) == ("cancelled" if done else "open"), cell
        assert desk.reserved(order_id) == (0.0 if done else RESERVED), cell
        if not done:
            assert all(e.error_message.startswith(UNSURE) for e in desk.ends)
        assert confirm_tasks() == []
    assert desk.street.asked_while_flying == 0


async def test_the_questions_wait_for_one_calm_second_and_two_more(
    desk: Confirms,
) -> None:
    order_id, number = await desk.open()
    desk.street.answers = [nothing, rows(number)]
    start = clock.monotonic()
    await desk.cancel(order_id)
    await desk.settle()
    assert desk.street.asked == [(start + 1.0, DAY), (start + 3.0, DAY)]


@pytest.mark.parametrize("second", [False, True])
async def test_thirty_orders_share_the_questions(desk: Confirms, second: bool) -> None:
    opened = [await desk.open() for _ in range(30)]
    whole = rows(*(number for _, number in opened))
    desk.street.answers = [nothing, whole] if second else [whole]
    for order_id, _ in opened:
        await desk.cancel(order_id)
    await desk.settle()
    assert len(desk.street.asked) == 1 + second
    assert desk.ended() == {(order_id, CANCELLED): 1 for order_id, _ in opened}


async def test_nothing_is_asked_while_cancels_go_on(desk: Confirms) -> None:
    """60초까지 조용해지지 않은 것은 묻지 않고, 멎은 뒤에 남은 것만 묻는다."""
    opened = [await desk.open() for _ in range(3)]
    start = clock.monotonic()
    for turn in range(140):
        await desk.cancel(opened[turn % 3][0])
        await desk.pass_time(0.5)
    last = desk.street.sent[-1][0]
    assert desk.street.asked == []
    early = sum(1 for at, _ in desk.street.sent if at + 60.0 <= last + 0.5)
    assert sum(desk.ended().values()) == early
    await desk.settle()
    assert [at for at, _ in desk.street.asked] == [last + 1.0, last + 3.0]
    assert sum(desk.ended().values()) == 140
    assert {kind for _, kind in desk.ended()} == {FAILED}
    assert start + 60.0 < last


async def test_a_cancel_still_on_its_way_holds_the_question(desk: Confirms) -> None:
    first, second = await desk.open(), await desk.open()
    await desk.cancel(first[0])
    desk.street.hold = asyncio.Event()
    going = asyncio.create_task(desk.cancel(second[0]))
    await until(lambda: desk.street.flying == 1)
    await desk.pass_time(70.0)
    assert desk.street.asked == []
    assert desk.ended() == {(first[0], FAILED): 1}
    desk.street.hold.set()
    await going
    desk.street.answers = [rows(second[1])]
    await desk.settle()
    assert desk.ended() == {(first[0], FAILED): 1, (second[0], CANCELLED): 1}


async def test_a_question_without_an_answer_is_left_running(
    desk: Confirms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """기한은 기다리는 쪽만 뗀다. 나간 물음은 끊지 않고 겹쳐 묻지도 않는다."""
    monkeypatch.setattr(cancel_confirm, "ANSWER_SECONDS", 0.05)
    order_id, _ = await desk.open()
    desk.street.stuck = asyncio.Event()
    await desk.cancel(order_id)
    await desk.settle()
    assert desk.ended() == {(order_id, FAILED): 1}
    await desk.cancel(order_id)
    await desk.settle()
    assert desk.ended() == {(order_id, FAILED): 2}
    assert (desk.street.waiting, len(desk.street.asked)) == (1, 1)
    desk.street.stuck.set()
    await until(lambda: confirm_tasks() == [])
    assert desk.street.cut == 0


FILLS = {"일부": (4.0, 4.0, CANCELLED), "못 미침": (4.0, 0.0, FAILED)}


@pytest.mark.parametrize("name", FILLS)
@pytest.mark.parametrize("between", [False, True])
async def test_the_fills_are_compared_just_before_the_end(
    desk: Confirms, name: str, between: bool
) -> None:
    """확인하는 동안 폴이 체결을 반영한다. ``between`` 이면 두 물음의 사이다."""
    filled, shown, kind = FILLS[name]
    order_id, number = await desk.open()
    answer = rows(number, filled_quantity=shown)
    desk.street.answers = [nothing, answer] if between else [answer]

    async def fill() -> None:
        if len(desk.street.asked) == between:
            await desk.stack.fill(number, filled, 100.0)

    await desk.cancel(order_id)
    await desk.settle(fill)
    assert desk.ended() == {(order_id, kind): 1}
    await desk.stack.publisher.catch_up_once()
    assert desk.stack.problems() == []
    left = 0.0 if kind == CANCELLED else 600.0
    assert desk.reserved(order_id) == pytest.approx(left, abs=1.0)


@pytest.mark.parametrize("status", ["filled", "cancelled", "expired"])
async def test_an_order_that_ended_meanwhile_answers_with_that_end(
    desk: Confirms, status: str
) -> None:
    order_id, _ = await desk.open()
    await desk.cancel(order_id)
    await desk.tracker.mark_terminal(order_id, status)
    await desk.settle()
    kind = CANCELLED if status == "cancelled" else FAILED
    assert desk.ended() == {(order_id, kind): 1}
    assert await desk.status(order_id) == status


async def test_a_cancel_of_an_unknown_number_is_not_handed_over(desk: Confirms) -> None:
    order_id, _ = await desk.open()
    await desk.tracker.begin_modify(order_id)
    desk.tracker.end_modify(order_id)
    desk.street.ask_living_orders = _no_answer
    await desk.cancel(order_id)
    assert desk.ended() == {(order_id, FAILED): 1}
    assert desk.task is None
    assert len(desk.street.sent) == 1


async def test_an_old_number_known_to_live_is_not_handed_over(desk: Confirms) -> None:
    """물음이 보낸 번호를 살아 있다고 답했어도 맡기지 않는다. 국내의 성공이면 취소다."""
    for sure, kind in ((False, FAILED), (True, CANCELLED)):
        desk.street.sure = sure
        order_id, number = await desk.open()
        await desk.tracker.begin_modify(order_id)
        desk.tracker.end_modify(order_id)

        async def alive(_: float, number: str = number) -> LivingAnswer:
            living = [LivingOrder(number, "", LOT)]
            return LivingAnswer(living, clock.monotonic() + 1.0)

        desk.street.ask_living_orders = alive
        await desk.cancel(order_id)
        assert desk.ended()[(order_id, kind)] == 1
    assert desk.task is None


async def test_an_unread_record_is_not_handed_over(desk: Confirms) -> None:
    """표시할 기록의 첫 읽기만 실패한다. 취소는 나가고 끝은 하나다."""
    order_id, _ = await desk.open()
    read, reads = desk.tracker.get, []

    async def once(wanted: str) -> Any:
        reads.append(wanted)
        if len(reads) == 1:
            raise OSError("disk")
        return await read(wanted)

    desk.tracker.get = once  # type: ignore[method-assign]
    await desk.cancel(order_id)
    assert len(desk.street.sent) == 1
    assert desk.ended() == {(order_id, FAILED): 1}
    assert desk.ends[0].error_message.startswith(UNSURE)
    assert desk.task is None


async def _no_answer(_: float) -> Any:
    raise OSError("network")


async def test_a_cut_handler_ends_its_own_request(desk: Confirms) -> None:
    order_id, _ = await desk.open()
    desk.street.hold = asyncio.Event()
    going = asyncio.create_task(desk.cancel(order_id))
    await until(lambda: desk.street.flying == 1)
    going.cancel()
    with pytest.raises(asyncio.CancelledError):
        await going
    assert desk.ended() == {(order_id, FAILED): 1}
    assert desk.task is None


@pytest.mark.parametrize("when", ["at_once", "calm", "asking", "between"])
async def test_closing_ends_what_is_left(
    desk: Confirms, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    monkeypatch.setattr(cancel_confirm, "ANSWER_SECONDS", 0.2)
    opened = [await desk.open() for _ in range(3)]
    if when == "asking":
        desk.street.stuck = asyncio.Event()
    for order_id, _ in opened:
        await desk.cancel(order_id)
    if when != "at_once":
        await desk.rest()
    if when == "between":
        desk.naps.wake()
        await until(lambda: len(desk.street.asked) == 1 and desk.naps.parked)
    if when == "asking":
        desk.naps.wake()
        await until(lambda: desk.street.waiting == 1)
    await desk.gateway.close()
    assert desk.ended() == {(order_id, FAILED): 1 for order_id, _ in opened}
    if desk.street.stuck is not None:
        desk.street.stuck.set()
    await until(lambda: confirm_tasks() == [])
    assert desk.street.cut == 0
    await desk.cancel(opened[0][0])
    assert desk.ended()[(opened[0][0], FAILED)] == 2


async def test_a_confirm_cut_before_it_starts_ends_what_it_took(desk: Confirms) -> None:
    """태스크가 첫 걸음을 떼기 전에 끊기면 그 안의 정리가 돌지 않는다."""
    order_id, _ = await desk.open()
    told: list[str] = []

    async def end(why: str) -> None:
        told.append(why)

    record = await desk.tracker.get(order_id)
    assert record is not None
    desk.gateway._confirm.hand(record, end)
    await desk.gateway.close()
    assert told == [f"{UNSURE}: 확인이 끊겼다"]


@pytest.mark.parametrize("silent", [False, True], ids=["quick", "silent"])
@pytest.mark.parametrize("leave", [_shutdown, _close_db_on_exit])
async def test_the_server_ends_them_before_the_database_closes(
    desk: Confirms, monkeypatch: pytest.MonkeyPatch, leave: Any, silent: bool
) -> None:
    """``silent`` 면 나간 물음이 끝내 답하지 않는다. 종료는 그 기한까지만 는다."""
    monkeypatch.setattr(cancel_confirm, "ANSWER_SECONDS", 0.2)
    opened = [await desk.open() for _ in range(3)]
    if silent:
        desk.street.stuck = asyncio.Event()
    for order_id, _ in opened:
        await desk.cancel(order_id)
    await desk.rest()
    if silent:
        desk.naps.wake()
        await until(lambda: desk.street.waiting == 1)
    alive: list[bool] = []
    desk.stack.bus.subscribe(
        OrderCancelFailedEvent,
        lambda _: alive.append(desk.stack.db._writer is not None),
    )
    loop = asyncio.get_running_loop()
    began = loop.time()
    await asyncio.wait_for(leave(desk.stack.services()), 10.0)
    assert (loop.time() - began >= 0.2) is silent
    assert desk.stack.db._writer is None
    assert alive == [True] * 3
    assert desk.ended() == {(order_id, FAILED): 1 for order_id, _ in opened}
    assert desk.street.cut == 0
    if silent:
        desk.street.stuck.set()
    await until(lambda: confirm_tasks() == [])


@pytest.mark.parametrize("kind", [OrderCancelledEvent, OrderCancelFailedEvent])
async def test_a_stuck_subscriber_holds_neither_the_next_nor_the_close(
    desk: Confirms, monkeypatch: pytest.MonkeyPatch, kind: Any
) -> None:
    """멈춘 구독자의 끝은 끊지 않고 두고, 같은 묶음의 것과 다음 것은 끝난다."""
    monkeypatch.setattr(cancel_confirm, "ANSWER_SECONDS", 0.1)
    opened = [await desk.open() for _ in range(4)]
    stuck, reached = asyncio.Event(), []

    async def hang(event: Any) -> None:
        if event.order_id == opened[0][0]:
            reached.append(event.order_id)
            await stuck.wait()

    desk.stack.bus.subscribe(kind, hang, priority=-5)
    done = kind is OrderCancelledEvent
    answer = rows(*(number for _, number in opened), cancelled=done)
    desk.street.answers = [answer] * 6
    try:
        for order_id, _ in opened[:3]:
            await desk.cancel(order_id)
        await asyncio.wait_for(desk.settle(), 10.0)
        await desk.cancel(opened[3][0])
        await asyncio.wait_for(desk.settle(), 10.0)
        end = CANCELLED if done else FAILED
        assert desk.ended() == {(order_id, end): 1 for order_id, _ in opened}
        assert reached == [opened[0][0]]
        await asyncio.wait_for(desk.gateway.close(), 5.0)
        assert len(confirm_tasks()) == 1
    finally:
        stuck.set()
    await until(lambda: confirm_tasks() == [])
    assert desk.ended() == {(order_id, end): 1 for order_id, _ in opened}


@pytest.mark.parametrize("what", ["subscriber", "question", "both", "unstarted"])
async def test_both_exits_together_wait_only_one_limit(
    desk: Confirms, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """정상 종료는 두 출구를 모두 지난다. 답하지 않는 것이 있어도 기한은 하나다.

    ``unstarted`` 는 멈춘 구독자에 시작하기 전에 끊긴 확인이 겹친 때다.
    """
    opened = [await desk.open() for _ in range(2)]
    stuck = asyncio.Event()
    monkeypatch.setattr(cancel_confirm, "ANSWER_SECONDS", 0.5)
    if what in ("question", "both"):
        desk.street.stuck = asyncio.Event()

    async def hang(_: Any) -> None:
        await stuck.wait()

    if what != "question":
        desk.stack.bus.subscribe(OrderCancelFailedEvent, hang, priority=-5)
    await desk.cancel(opened[0][0])
    await desk.rest()
    if desk.street.stuck is not None:
        desk.naps.wake()
        await until(lambda: desk.street.waiting == 1)
    if what == "unstarted":
        record = await desk.tracker.get(opened[1][0])
        assert record is not None
        desk.gateway._confirm.hand(replace(record, account_id="other"), hang)
    loop = asyncio.get_running_loop()
    began = loop.time()
    try:
        await asyncio.wait_for(_shutdown(desk.stack.services()), 10.0)
        await asyncio.wait_for(_close_db_on_exit(desk.stack.services()), 10.0)
        took = loop.time() - began
        assert 0.5 <= took < 0.9
        assert desk.ended() == {(opened[0][0], FAILED): 1}
    finally:
        stuck.set()
        if desk.street.stuck is not None:
            desk.street.stuck.set()
    await until(lambda: confirm_tasks() == [])
    assert desk.street.cut == 0


async def test_a_stuck_end_takes_no_time_from_the_others(
    desk: Confirms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """멈춘 구독자가 있어도 다른 계좌의 끝의 구독자는 DB가 닫히기 전에 마저 쓴다."""
    monkeypatch.setattr(cancel_confirm, "ANSWER_SECONDS", 0.5)
    stuck_id, late_id = (await desk.open())[0], (await desk.open())[0]
    stuck, db = asyncio.Event(), desk.stack.db
    wrote: list[object] = []

    async def hang(_: Any) -> None:
        await stuck.wait()

    async def end(_: str) -> None:
        for _step in range(3):
            if db._writer is None:
                wrote.append("닫힌 DB")
                return
            await db.execute("UPDATE order_tracker SET symbol = symbol")
        wrote.append("다 썼다")

    desk.stack.bus.subscribe(OrderCancelFailedEvent, hang, priority=-5)
    await desk.cancel(stuck_id)
    await desk.rest()
    record = await desk.tracker.get(late_id)
    assert record is not None
    desk.gateway._confirm.hand(replace(record, account_id="other"), end)
    loop = asyncio.get_running_loop()
    began = loop.time()
    try:
        await asyncio.wait_for(_shutdown(desk.stack.services()), 10.0)
        await asyncio.wait_for(_close_db_on_exit(desk.stack.services()), 10.0)
        assert loop.time() - began < 0.9
        await until(lambda: wrote)
        assert wrote == ["다 썼다"]
    finally:
        stuck.set()
    await until(lambda: confirm_tasks() == [])


async def test_a_cut_confirm_still_reaches_every_subscriber(desk: Confirms) -> None:
    """끝을 내는 도중에 확인이 끊겨도 그 끝은 맨 뒤의 구독자까지 한 번 닿는다."""
    order_id, number = await desk.open()
    desk.street.answers = [rows(number)]
    held, reached = asyncio.Event(), []

    async def first(_: Any) -> None:
        reached.append("앞")
        await held.wait()

    desk.stack.bus.subscribe(OrderCancelledEvent, first, priority=200)
    desk.stack.bus.subscribe(
        OrderCancelledEvent, lambda _: reached.append("뒤"), priority=-9
    )
    await desk.cancel(order_id)
    await desk.rest()
    desk.naps.wake()
    await until(lambda: reached)
    assert desk.task is not None
    desk.task.cancel()
    held.set()
    await until(lambda: confirm_tasks() == [])
    assert reached == ["앞", "뒤"]
    assert desk.ended() == {(order_id, CANCELLED): 1}
    assert await desk.status(order_id) == "cancelled"


async def test_a_close_cut_short_is_finished_by_the_next(desk: Confirms) -> None:
    """서버의 종료의 기한이 닫기를 끊어도 다음 출구가 남은 끝을 기다린다."""
    order_id, _ = await desk.open()
    told: list[str] = []

    async def end(why: str) -> None:
        for _ in range(3):
            await desk.tracker.get(order_id)
        told.append(why)

    record = await desk.tracker.get(order_id)
    assert record is not None
    confirm = desk.gateway._confirm
    first = asyncio.create_task(confirm.close())
    confirm.hand(record, end)
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert told == []
    await confirm.close()
    assert told == [f"{UNSURE}: 확인이 끊겼다"]


async def test_a_cancel_of_a_new_account_does_not_break_the_close(
    desk: Confirms,
) -> None:
    opened = [await desk.open() for _ in range(2)]
    told: list[str] = []
    confirm = desk.gateway._confirm

    async def end(why: str) -> None:
        with confirm.underway(f"new-{len(told)}"):
            told.append(why)

    records = [await desk.tracker.get(order_id) for order_id, _ in opened]
    for record, account_id in zip(records, ("a", "b"), strict=True):
        assert record is not None
        confirm.hand(replace(record, account_id=account_id), end)
    await confirm.close()
    assert told == [f"{UNSURE}: 확인이 끊겼다"] * 2


async def test_a_late_read_of_the_first_round_waits_for_the_second_answer(
    desk: Confirms, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cancel_confirm, "ANSWER_SECONDS", 0.05)
    order_id, number = await desk.open()
    await desk.cancel(order_id)
    await desk.rest()
    held, read, reads = asyncio.Event(), desk.tracker.get, []

    async def late(wanted: str) -> Any:
        reads.append(wanted)
        if len(reads) == 1:
            await held.wait()
        return await read(wanted)

    desk.tracker.get = late  # type: ignore[method-assign]
    desk.street.answers = [nothing, rows(number)]
    desk.naps.wake()
    await until(lambda: len(desk.street.asked) == 1 and desk.naps.parked)
    monkeypatch.setattr(cancel_confirm, "ANSWER_SECONDS", 5.0)
    desk.street.stuck = asyncio.Event()
    while desk.street.waiting == 0:
        await desk.rest_or_asking()
        if desk.street.waiting == 0:
            desk.naps.wake()
    held.set()
    await until(lambda: len(confirm_tasks()) == 2)
    assert desk.ended() == {}
    desk.street.stuck.set()
    await desk.settle()
    assert desk.ended() == {(order_id, CANCELLED): 1}


async def test_a_request_that_never_left_starts_the_calm_again(desk: Confirms) -> None:
    """증권사에 닿지 않고 실패한 취소도 나가 있는 취소로 센다."""
    order_id, _ = await desk.open()
    start = clock.monotonic()
    await desk.cancel(order_id)
    await desk.pass_time(0.5)
    await desk.cancel("없는 주문")
    await desk.settle()
    assert desk.street.asked[0][0] == start + 1.5
    assert len(desk.street.sent) == 1


async def test_the_question_starts_at_the_earliest_order(desk: Confirms) -> None:
    """제출일이 다른 주문을 함께 맡으면 가장 이른 제출일부터 묻는다."""
    ends: list[str] = []

    async def end(why: str) -> None:
        ends.append(why)

    records: list[Any] = []
    for day in (DAY, "20261227", "20261228"):
        order_id, _ = await desk.open()
        record = await desk.tracker.get(order_id)
        assert record is not None
        records.append(replace(record, submitted_date=day))
    for record in records:
        desk.gateway._confirm.took(record.order_id, "9")
        desk.gateway._confirm.hand(record, end)
    await desk.settle()
    assert [since for _, since in desk.street.asked] == ["20261227"] * 2
    assert len(ends) == 3


async def test_the_confirm_leaves_the_context_of_the_cancel(desk: Confirms) -> None:
    """봇의 감독자의 문맥에서 낸 취소라도, 물음과 끝은 어느 봇의 문맥도 아니다."""
    order_id, number = await desk.open()
    inside: list[bool] = []

    def answer(_: Any) -> list[dict[str, Any]]:
        inside.append(in_supervisor())
        return rows(number)(desk.street) or []

    desk.street.answers = [answer]
    desk.stack.bus.subscribe(
        OrderCancelledEvent, lambda _: inside.append(in_supervisor())
    )
    supervisor: Any = object()
    token = _ACTIVE.set(supervisor)
    try:
        await desk.stack.bus.publish(desk.request(order_id))
        assert in_supervisor()
    finally:
        _ACTIVE.reset(token)
    await desk.settle()
    assert inside == [False, False]


BETWEEN = {
    "일부 체결": ("fill", 4.0, FAILED, "partially_filled"),
    "전량 체결": ("fill", LOT, FAILED, "filled"),
    "만료": ("end", "expired", FAILED, "expired"),
    "취소됨": ("end", "cancelled", CANCELLED, "cancelled"),
}


@pytest.mark.parametrize("name", BETWEEN)
async def test_what_the_poll_wrote_while_the_record_was_read_wins(
    desk: Confirms, name: str
) -> None:
    """증권사는 취소라 답했고, 추적을 읽은 값이 돌아오는 사이에 폴이 주문을 바꾼다."""
    how, value, kind, status = BETWEEN[name]
    order_id, number = await desk.open()
    desk.street.answers = [rows(number)]
    await desk.cancel(order_id)
    read, changed = desk.tracker.get, []

    async def late(wanted: str) -> Any:
        found = await read(wanted)
        if desk.street.asked and not changed:
            changed.append(wanted)
            if how == "fill":
                await desk.stack.fill(number, value, 100.0)
            else:
                await desk.tracker.mark_terminal(order_id, value)
        return found

    desk.tracker.get = late  # type: ignore[method-assign]
    await desk.settle()
    assert changed == [order_id]
    assert desk.ended() == {(order_id, kind): 1}
    assert await desk.status(order_id) == status


async def test_the_compared_fills_are_the_ones_at_the_end(desk: Confirms) -> None:
    """추적을 읽을 때마다 폴이 더 반영한다. 끝의 때의 누적이 견준 누적과 같다."""
    order_id, number = await desk.open()
    desk.street.answers = [rows(number, filled_quantity=4.0)]
    await desk.cancel(order_id)
    read, fills = desk.tracker.get, [4.0, 6.0, 8.0]
    seen: list[float] = []
    inside: list[str] = []

    async def late(wanted: str) -> Any:
        found = await read(wanted)
        if desk.street.asked and fills and not inside:
            inside.append(wanted)
            await desk.stack.fill(number, fills.pop(0), 100.0)
            inside.clear()
        return found

    def ending(_: Any) -> None:
        seen.extend(
            record.recorded_filled_qty
            for record in desk.tracker._open_cache.values()
            if record.order_id == order_id
        )

    desk.tracker.get = late  # type: ignore[method-assign]
    desk.stack.bus.subscribe(OrderCancelledEvent, ending, priority=200)
    await desk.settle()
    assert desk.ended() == {(order_id, CANCELLED): 1}
    assert seen == [4.0]


async def test_a_fill_that_comes_with_the_end_is_kept(desk: Confirms) -> None:
    """끝을 내는 도중에 온 체결이다. 끝은 하나이고 체결과 자금이 맞는다."""
    order_id, number = await desk.open()
    desk.street.answers = [rows(number)]

    async def fill(_: Any) -> None:
        await desk.stack.fill(number, 4.0, 100.0)

    desk.stack.bus.subscribe(OrderCancelledEvent, fill, priority=200)
    await desk.cancel(order_id)
    await desk.settle()
    await desk.stack.publisher.catch_up_once()
    assert desk.ended() == {(order_id, CANCELLED): 1}
    assert desk.stack.problems() == []
    assert desk.reserved(order_id) == 0.0
    record = await desk.tracker.get(order_id)
    assert record is not None and record.recorded_filled_qty == 4.0


async def test_an_answer_that_cannot_be_read_ends_everything(desk: Confirms) -> None:
    opened = [await desk.open() for _ in range(3)]
    desk.street.answers = [lambda _: [{}]]
    for order_id, _ in opened:
        await desk.cancel(order_id)
    await desk.settle()
    assert desk.ended() == {(order_id, FAILED): 1 for order_id, _ in opened}
    assert confirm_tasks() == []


async def test_an_exception_in_the_confirm_ends_everything(
    desk: Confirms, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = [await desk.open() for _ in range(3)]

    async def broken(*_: Any) -> None:
        raise RuntimeError("확인의 예외")

    monkeypatch.setattr(desk.gateway._confirm, "_round", broken)
    for order_id, _ in opened:
        await desk.cancel(order_id)
    await desk.settle()
    assert desk.ended() == {(order_id, FAILED): 1 for order_id, _ in opened}
    assert confirm_tasks() == []


async def test_a_record_that_never_comes_back_is_asked_only_twice(
    desk: Confirms,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """추적의 읽기가 멈춰도 그 요청은 끝나고, 물음은 둘을 넘지 않는다.

    늦게 돌아온 읽기는 끝난 요청의 끝을 다시 내려 하지 않는다.
    """
    monkeypatch.setattr(cancel_confirm, "ANSWER_SECONDS", 0.05)
    order_id, _ = await desk.open()
    await desk.cancel(order_id)
    held, read = asyncio.Event(), desk.tracker.get

    async def stuck(wanted: str) -> Any:
        await held.wait()
        return await read(wanted)

    desk.tracker.get = stuck  # type: ignore[method-assign]
    try:
        await asyncio.wait_for(desk.settle(), 10.0)
    finally:
        held.set()
    assert desk.ended() == {(order_id, FAILED): 1}
    assert len(desk.street.asked) == 2
    await until(lambda: confirm_tasks() == [])
    assert desk.ended() == {(order_id, FAILED): 1}
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_the_real_adapter_answers_the_confirm(desk: Confirms) -> None:
    """해외 어댑터의 실제 물음과 해석을 지난다. 증권사의 연결만 가짜다."""
    ended, alive = await desk.open(symbol="AAPL"), await desk.open(symbol="AAPL")
    given = {"ord_dt": DAY, "prcs_stat_name": "완료", "rjct_rson": ""}
    gone = fill_row(ended[1], LOT, 0, 0, orgn_odno="", **given)
    left = fill_row(alive[1], LOT, 0, LOT, orgn_odno="", **given)
    order = {"rvse_cncl_dvsn": "02", "orgn_odno": ended[1], **given}
    cancel = fill_row("0000000090", LOT, 0, 0, **order)
    orders = Orders(pages_of([gone, left, cancel]))
    desk.street.cancel_ends = orders.adapter.cancel_ends
    desk.street.replies = ["0000000090", "0000000091"]
    await desk.cancel(ended[0])
    await desk.cancel(alive[0])
    await desk.settle()
    assert desk.ended() == {(ended[0], CANCELLED): 1, (alive[0], FAILED): 1}
    assert [name for name, _ in orders.asked] == ["inquire-ccnl"] * 2


async def test_the_limit_does_not_cut_a_token_being_issued(
    desk: Confirms, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cancel_confirm, "ANSWER_SECONDS", 0.05)
    monkeypatch.setattr(kis, "_token_cache", {})
    orders = Orders(pages_of([]))
    adapter: Any = orders.adapter
    del adapter._rate_limit_wait
    adapter.token_expires_at = None
    held, seen = asyncio.Event(), []

    async def issue() -> tuple[str, Any]:
        seen.append("시작")
        try:
            await held.wait()
        except asyncio.CancelledError:
            seen.append("끊김")
            raise
        seen.append("끝")
        return "token", clock.now(UTC) + timedelta(hours=24)

    adapter._issue_token = issue
    desk.street.cancel_ends = adapter.cancel_ends
    order_id, _ = await desk.open()
    try:
        await desk.cancel(order_id)
        await desk.settle()
        assert desk.ended() == {(order_id, FAILED): 1}
        assert seen == ["시작"]
    finally:
        held.set()
    await until(lambda: confirm_tasks() == [])
    assert seen == ["시작", "끝"]
    assert len(orders.asked) == 1


async def test_a_plain_success_never_asks(tmp_path: Path) -> None:
    async with confirms(tmp_path / "plain.db", confirming=False) as desk:
        order_id, _ = await desk.open()
        await desk.cancel(order_id)
        assert desk.ended() == {(order_id, CANCELLED): 1}
        assert desk.task is None
        assert desk.street.asked == []
