"""답을 잃은 주문을 내역에서 찾아 붙이는 때와 붙이지 않는 때 (#3945, 스펙 18 4.7절).

틀은 ``_attach_table.py`` 다. 기다림마다의 표는 ``test_attach_waits.py`` 다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ante.broker.base import HistoryProof
from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.broker.registry import BROKER_REGISTRY
from ante.core import clock
from ante.core.fill_report import Stage
from ante.eventbus.events import OrderFailedEvent, OrderSubmittedEvent
from ante.trade.order_submissions import untracked_reservations
from ante.trade.order_tracker import FillDoubt
from tests.unit._attach_table import (
    ALONE,
    BESIDE,
    CELLS,
    LANES,
    PAST,
    AttachTurn,
    arrive,
    place_lost,
)
from tests.unit._fill_verdicts import NONE, SIZE
from tests.unit._revive_table import (
    DIE,
    OPEN,
    PART,
    WHOLE,
    filled,
    happen,
    ledger,
)
from tests.unit._stop_limit_rig import ACCOUNT, BOT, KST, signal, within
from tests.unit._unanswered_rig import DAY, GONE, OTHER, TITLE, World
from tests.unit.test_revive_orders import REFUSALS, _refused, _row

ATTACHED = "접수 여부를 모르던 주문을 내역에서 찾아 붙임"
UNCLEAR = "접수 여부를 모르는 주문과 맞는 주문을 가르지 못함 — 직접 확인 필요"
APPEARED = "찾지 못해 끝낸 주문의 체결이 나타남 — 직접 확인 필요"


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    async with ledger(tmp_path, "one") as made:
        yield made


def heard(at: World) -> list[str]:
    """전략이 받은 그 주문의 상태."""
    updates = at.desk.script.updates
    return [str(u["status"]) for u in updates if u["order_id"] == at.order_id]


def titles(at: World) -> list[str]:
    """그동안의 알림의 제목. 읽으면 비운다."""
    seen = [n.title for n in at.told]
    at.told.clear()
    return seen


# ── 붙음의 통보 ──


@pytest.mark.parametrize("kind", ["limit", "stop_limit"])
@pytest.mark.parametrize("lane", LANES)
async def test_an_attached_order_is_told_once_and_then_filled(
    at: World, lane: str, kind: str
) -> None:
    events: list[OrderSubmittedEvent] = []
    await place_lost(at, lane, kind, "buy")
    [sent] = at.desk.tracker.submissions.unknown(ACCOUNT)
    arrive(at, lane, PART)
    at.desk.bus.subscribe(OrderSubmittedEvent, events.append, priority=0)
    at.told.clear()
    await at.poll()
    [event] = events
    assert (event.order_id, event.broker_order_id) == (at.order_id, at.number)
    assert (event.stop_price, event.price) == (sent.stop_price, sent.price)
    record = await at.desk.tracker.get(at.order_id)
    assert record is not None
    assert (record.submitted_at, record.submitted_date) == (
        sent.submitted_at,
        at.sent_on,
    )
    assert record.stop_price == sent.stop_price
    [notice] = [n for n in at.told if n.title == ATTACHED]
    assert notice.level == "warning"
    assert f"`{at.number}`" in notice.message and at.order_id in notice.message
    assert "직접 낸 주문이면 확인하세요" in notice.message
    assert await filled(at) == 4.0
    status = "expired" if lane == PAST else "partially_filled"
    assert await at.desk.status(at.order_id) == status
    for _ in range(3):
        at.hands.clock.advance(6 * 3600.0)
        await at.poll()
    assert len(events) == 1
    assert [n.title for n in at.told].count(ATTACHED) == 1


async def test_a_failed_telling_keeps_the_attachment_and_the_fill(at: World) -> None:
    await place_lost(at, ALONE, "limit", "buy")
    arrive(at, ALONE, PART)
    ends: Any = at.desk.poller._unanswered

    async def refuses(_: Any) -> None:
        raise RuntimeError("발행의 실패")

    ends._send = refuses
    await at.poll()
    assert await filled(at) == 4.0


@pytest.mark.parametrize(
    ("priority", "attached"), [(1000, False), (50, False), (2, False), (0, True)]
)
async def test_a_poll_during_the_notice_of_the_failure_does_not_attach(
    at: World, priority: int, attached: bool
) -> None:
    """실패의 통보를 추적과 자금이 모두 처리하기 앞의 주문은 다툼의 상대일 뿐이다."""
    seen: list[bool] = []

    async def poll(event: OrderFailedEvent) -> None:
        happen(at, PART)
        await at.desk.poller._poll_and_apply()
        seen.append(await at.desk.tracker.get(event.order_id) is not None)

    at.desk.bus.subscribe(OrderFailedEvent, poll, priority=priority)
    original = happen.__globals__["FACTS"]
    assert original[PART] == 4.0
    at.hands.clock.advance(DAY)
    at.exchange.losing = True
    at.number = f"{len(at.exchange.orders) + 1:010d}"
    [at.order_id] = await at.desk.give(signal("limit", "buy"))
    at.exchange.losing = False
    assert seen == [attached]
    await at.poll()
    assert await at.desk.status(at.order_id) == "partially_filled"
    assert at.desk.script.statuses()[-2:] == ["failed", "submitted"]
    assert at.desk.reserved().get(at.order_id)


async def test_the_failure_reaches_the_strategy_before_the_attachment(
    at: World,
) -> None:
    """통보의 동안에도 폴이 쉬지 않는다. 다섯이면 차단기가 열린다."""
    at.hands.clock.advance(DAY)
    going = True

    async def polls() -> None:
        while going:
            await at.desk.poller._poll_and_apply()

    polling = asyncio.ensure_future(polls())
    try:
        for i in range(4):
            at.exchange.losing = True
            at.repeat()
            await at.desk.give(signal("limit", "buy", quantity=1.0 + i))
            at.exchange.losing = False
    finally:
        going = False
        await within(polling)
    await at.poll()
    updates = [u for u in at.desk.script.updates]
    orders = {u["order_id"] for u in updates}
    assert len(orders) == 4
    for order_id in orders:
        told = [u["status"] for u in updates if u["order_id"] == order_id]
        assert told == ["failed", "submitted"]


# ── 붙이지 않는 때 ──


@pytest.mark.parametrize("late", [False, True], ids=["미리", "쓰기의 바로 앞"])
@pytest.mark.parametrize("lane", [ALONE, PAST])
@pytest.mark.parametrize("why", REFUSALS)
async def test_an_order_that_may_not_be_tracked_is_not_attached(
    at: World, why: str, lane: str, late: bool
) -> None:
    """트랜잭션 안에서 다시 본다. 그 날에는 그대로이고, 지나면 고치기 전처럼 끝난다."""
    await place_lost(at, lane, "limit", "buy")
    arrive(at, lane, PART)
    at.told.clear()
    tracker: Any = at.desk.tracker
    real = tracker.open
    if not late:
        await REFUSALS[why](at)
    else:

        async def opened(**given: Any) -> bool:
            tracker.open = real
            await REFUSALS[why](at)
            return bool(await real(**given))

        tracker.open = opened
    await at.poll()
    tracker.open = real
    assert await tracker.get(at.order_id) is None
    assert await filled(at) == 0.0
    row = await _row(at)
    assert row is not None and row["broker_order_id"] is None
    ended = why.startswith("끝냈") or why == "끝냄"
    if lane == ALONE:
        assert (row["absent_at"] is not None) is ended
        assert not {APPEARED, GONE, ATTACHED} & set(titles(at)) or ended
        return
    if "번호" in why and late:
        assert row["absent_at"] is None, "다음 폴이 다시 본다"
        await at.poll()
    row = await _row(at)
    assert row is not None and row["absent_at"] is not None
    told = {APPEARED, GONE, ATTACHED} & set(titles(at))
    if ended:
        assert ATTACHED not in told
    else:
        assert told == ({GONE} if "번호" in why else {APPEARED})


async def test_a_fill_that_appears_after_the_end_is_not_attached(at: World) -> None:
    """받아들이는 대가: 끝낸 주문은 알리기만 한다."""
    await place_lost(at, PAST, "limit", "buy")
    arrive(at, PAST, PART)
    at.exchange.hidden = {at.number}
    await at.poll()
    assert GONE in titles(at)
    at.exchange.hidden = set()
    for _ in range(3):
        at.hands.clock.advance(DAY)
        await at.poll()
    told = titles(at)
    assert (APPEARED in told, ATTACHED in told) == (True, False)
    assert await at.desk.tracker.get(at.order_id) is None
    assert await filled(at) == 0.0


async def _twin(at: World) -> str:
    """조건이 같은 모르는 주문 하나를 더 낸다. 처음의 주문의 ID를 준다."""
    at.repeat()
    first, number = at.order_id, at.number
    at.hands.clock.advance(1.0)
    at.exchange.losing = True
    [at.order_id] = await at.desk.give(signal("limit", "buy"))
    at.exchange.losing = False
    at.number = list(at.exchange.orders)[-1]
    at.exchange.row_of(number)["cncl_yn"] = "N"
    at.exchange.row_of(at.number)["cncl_yn"] = "N"
    return first


async def test_an_ended_order_still_contends_while_the_day_is_open(at: World) -> None:
    """그 날의 모르는 주문이 남은 동안 끝낸 주문의 행을 지우지 않는다."""
    await place_lost(at, PAST, "limit", "buy")
    first = await _twin(at)
    at.exchange.fill(4.0, 995.0, at.number)
    del at.exchange.orders[f"{int(at.number) - 1:010d}"]
    store = at.desk.tracker.submissions
    ended = clock.now(KST).isoformat()
    await store.end([first], ended, ())
    at.exchange.row_of(at.number)["ord_dt"] = at.sent_on
    at.exchange.down = True  # type: ignore[attr-defined]
    at.exchange.close()
    at.hands.clock.advance(3 * DAY)
    await at.poll()
    at.exchange.down = False  # type: ignore[attr-defined]
    at.told.clear()
    await at.poll()
    assert [o.order_id for o in store.unknown(ACCOUNT)] == []
    assert await at.desk.tracker.get(first) is None
    assert await at.desk.tracker.get(at.order_id) is None
    told = titles(at)
    assert APPEARED in told and ATTACHED not in told


async def test_the_last_look_of_an_ended_order_waits_for_the_others(
    at: World,
) -> None:
    """가를 수 없던 행이 뒤에 읽혀도, 끝낸 주문의 것일 수 있으면 붙지 않는다."""
    await place_lost(at, PAST, "limit", "buy")
    number = at.number
    first = await _twin(at)
    del at.exchange.orders[at.number]
    store = at.desk.tracker.submissions
    await store.end([first], clock.now(KST).isoformat(), ())
    row = at.exchange.row_of(number)
    row.update(tot_ccld_qty="", tot_ccld_amt="")
    at.exchange.close()
    at.hands.clock.advance(3 * DAY)
    for _ in range(3):
        await at.poll()
    assert {o.order_id for o in store.left(ACCOUNT)} == {first, at.order_id}
    row.update(tot_ccld_qty="4", tot_ccld_amt="3980")
    await at.poll()
    assert await at.desk.tracker.get(at.order_id) is None
    assert APPEARED in titles(at)
    assert store.unknown(ACCOUNT) == []


async def test_a_number_of_another_unknown_order_is_not_given_away(
    at: World,
) -> None:
    """번호를 받고 추적하지 못한 주문의 행은 같은 조건의 다른 주문의 것이 아니다."""
    await place_lost(at, ALONE, "limit", "buy")
    first = await _twin(at)
    store = at.desk.tracker.submissions
    store._left[at.order_id] = replace(
        store._left[at.order_id], broker_order_id=at.number
    )
    given: Any = at.desk.tracker
    real = given._may_revive

    async def refused(bot_id: str, order_id: str) -> bool:
        return order_id != at.order_id and await real(bot_id, order_id)

    given._may_revive = refused
    at.exchange.hidden = {f"{int(at.number) - 1:010d}"}
    await at.poll()
    assert await given.get(first) is None
    assert await given.get(at.order_id) is None


@pytest.mark.parametrize("proofs", [frozenset(), frozenset({HistoryProof.LOCAL_DATE})])
@pytest.mark.parametrize("lane", LANES)
async def test_an_adapter_with_a_list_of_proofs_needs_the_date(
    at: World, monkeypatch: pytest.MonkeyPatch, lane: str, proofs: Any
) -> None:
    """근거가 없으면 붙지도 끝나지도 않는다. 되살리기는 묻지 않는다."""
    monkeypatch.setattr(type(at.desk.broker), "history_proofs", proofs)
    await place_lost(at, lane, "limit", "buy")
    arrive(at, lane, PART)
    at.told.clear()
    asked = len(at.exchange.asked)
    for _ in range(2):
        await at.poll()
    if proofs:
        assert await filled(at) == 4.0
        return
    assert await at.desk.tracker.get(at.order_id) is None
    [left] = at.desk.tracker.submissions.unknown(ACCOUNT)
    assert left.order_id == at.order_id
    assert not {APPEARED, GONE, ATTACHED} & set(titles(at))
    if lane == ALONE:
        assert len(at.exchange.asked) == asked
    for _ in range(3):
        at.hands.clock.advance(DAY)
        await at.poll()
    assert at.desk.tracker.submissions.unknown(ACCOUNT) == [left]


# ── 여럿 ──


async def test_several_rows_of_today_are_told_and_wait(at: World) -> None:
    """그 날에는 6시간마다 알리기만 한다. 지나면 알리고 끝낸다."""
    await place_lost(at, ALONE, "limit", "buy")
    arrive(at, ALONE, PART)
    row = at.exchange.row_of(at.number)
    at.exchange.extra = [{**row, "odno": "0000000088"}]
    at.told.clear()
    for _ in range(5):
        await at.poll()
    told = [n for n in at.told if n.title == UNCLEAR]
    assert len(told) == 1
    assert f"bot remove {BOT}" in told[0].message
    assert "끝냈고" not in told[0].message
    at.told.clear()
    at.hands.clock.advance(6 * 3600.0)
    await at.poll()
    assert titles(at).count(UNCLEAR) == 1
    assert len(at.desk.tracker.submissions.unknown(ACCOUNT)) == 1
    at.hands.clock.advance(DAY)
    at.told.clear()
    await at.poll()
    [last] = [n for n in at.told if n.title == UNCLEAR]
    assert "장부에 붙이지 않고 끝냈고" in last.message
    assert at.desk.tracker.submissions.unknown(ACCOUNT) == []
    assert await at.desk.tracker.get(at.order_id) is None
    assert await filled(at) == 0.0


async def test_two_orders_of_a_bot_take_two_rows(at: World) -> None:
    await place_lost(at, ALONE, "limit", "buy")
    first = await _twin(at)
    for number in list(at.exchange.orders)[-2:]:
        at.exchange.fill(4.0, 995.0, number)
    await at.poll()
    numbers = set()
    for order_id in (first, at.order_id):
        record = await at.desk.tracker.get(order_id)
        assert record is not None and record.recorded_filled_qty == 4.0
        numbers.add(record.broker_order_id)
    assert len(numbers) == 2


# ── 체결이 없는 행 ──


async def test_a_row_whose_cancel_mark_is_unread_waits_for_a_fill(at: World) -> None:
    await place_lost(at, ALONE, "limit", "buy")
    row = at.exchange.row_of(at.number)
    row.update(cncl_yn="", cncl_cfrm_qty="")
    await at.poll()
    assert await at.desk.tracker.get(at.order_id) is None
    at.exchange.fill(4.0, 995.0, at.number)
    await at.poll()
    assert await filled(at) == 4.0


@pytest.mark.parametrize("touch", ["취소", "체결", "그대로"])
async def test_an_empty_row_waits_beside_a_tracked_order_with_the_same_terms(
    at: World, touch: str
) -> None:
    """그 주문의 취소의 행일 수 있다. 열려 있어도 취소가 답을 기다리는 중일 수 있다.
    체결이 있는 행에는 쓰지 않는다."""
    at.hands.clock.advance(DAY)
    [other] = await at.desk.give(signal("limit", "sell"))
    if touch == "취소":
        at.desk.script.cancels = [other]
        await at.desk.step()
        assert await at.desk.status(other) == "cancelled"
    elif touch == "체결":
        at.exchange.fill(10.0)
        await at.poll()
    at.exchange.holding = None
    at.exchange.losing = True
    [at.order_id] = await at.desk.give(signal("limit", "sell"))
    at.exchange.losing = False
    at.number = list(at.exchange.orders)[-1]
    await at.poll()
    assert await at.desk.tracker.get(at.order_id) is None
    at.exchange.fill(4.0, 995.0, at.number)
    await at.poll()
    assert await filled(at) == 4.0


# ── 반영과 그 밖의 폴 ──


@pytest.mark.parametrize("lane", LANES)
async def test_an_attached_order_was_seen_by_the_poll_that_attached_it(
    at: World, lane: str
) -> None:
    """그 행으로 붙었으므로 반영한 그 폴이 모름에서 뺀다. 뒤는 보통의 주문이다."""
    await place_lost(at, lane, "limit", "buy")
    arrive(at, lane, PART)
    store = at.desk.tracker.submissions
    assert not store.unseen(at.order_id)
    await at.poll()
    assert await filled(at) == 4.0
    assert store.unanswered(ACCOUNT, (Stage.UNKNOWN,)) == []
    assert not store.unseen(at.order_id)
    assert at.desk.tracker.doubts(ACCOUNT) == []
    await at.poll()
    assert await _row(at) is None


@pytest.mark.parametrize("lane", LANES)
async def test_an_attached_order_whose_fill_is_held_stays_unknown(
    at: World, lane: str
) -> None:
    """체결가를 모르면 반영하지 못한 것이다. 다시 띄워도 모름이 남고 예약이 묶인다."""
    await place_lost(at, lane, "market", "buy")
    arrive(at, lane, PART)
    at.exchange.row_of(at.number)["tot_ccld_amt"] = ""
    await at.poll()
    held = at.desk.reserved()[at.order_id]
    assert at.desk.tracker.submissions.unseen(at.order_id)
    await at.reboot()
    assert at.desk.tracker.submissions.unseen(at.order_id)
    assert at.desk.reserved()[at.order_id] == held
    at.exchange.row_of(at.number)["tot_ccld_amt"] = "3980"
    for _ in range(3):
        await at.poll()
    assert await filled(at) == 4.0
    assert not at.desk.tracker.submissions.unseen(at.order_id)
    assert at.desk.tracker.doubts(ACCOUNT) == []


async def test_a_past_order_whose_price_is_unread_is_held_and_not_closed(
    at: World,
) -> None:
    await place_lost(at, PAST, "market", "buy")
    arrive(at, PAST, PART)
    at.exchange.row_of(at.number)["tot_ccld_amt"] = ""
    await at.poll()
    assert await at.desk.status(at.order_id) == "open"
    symbol = "005930"
    assert at.desk.tracker.known_doubt(ACCOUNT, symbol) is FillDoubt.HELD
    at.exchange.row_of(at.number)["tot_ccld_amt"] = "3980"
    for _ in range(2):
        await at.poll()
    assert await filled(at) == 4.0
    assert await at.desk.status(at.order_id) == "expired"


async def test_the_answer_of_a_past_day_closes_only_its_order(at: World) -> None:
    """그 날의 다른 주문의 만료는 온전한 본 조회가 한다."""
    await place_lost(at, PAST, "limit", "buy")
    [other] = await at.desk.give(replace(signal("limit"), symbol=OTHER))
    arrive(at, PAST, PART)
    poller: Any = at.desk.poller
    poller._history_read = True
    await poller._ask_unanswered_day()
    assert await at.desk.status(at.order_id) == "expired"
    assert await at.desk.status(other) == "open"


async def test_a_list_asked_before_midnight_ends_nothing(at: World) -> None:
    """날이 바뀌는 사이에 온 답은 그 날의 답으로 읽는다."""
    await place_lost(at, ALONE, "limit", "buy")
    at.exchange.hidden = {at.number}
    poller: Any = at.desk.poller
    real = poller._ask

    async def slow(*given: Any, **more: Any) -> Any:
        answer = await real(*given, **more)
        at.hands.clock.advance(DAY)
        return answer

    poller._ask = slow
    await at.poll()
    poller._ask = real
    assert len(at.desk.tracker.submissions.unknown(ACCOUNT)) == 1
    await at.poll()
    assert at.desk.tracker.submissions.unknown(ACCOUNT) == []


@pytest.mark.parametrize("how", ["실패", "끊긴 목록"])
async def test_a_failure_of_the_day_of_today_reaches_no_other_order(
    at: World, how: str
) -> None:
    """차단기에 적지 않고, 읽은 폴로 세며, 다른 종목의 매수가 나간다."""
    await place_lost(at, ALONE, "limit", "buy")
    today = clock.now(KST).strftime("%Y%m%d")
    at.exchange.down = how == "실패"  # type: ignore[attr-defined]
    at.exchange.cut = set() if how == "실패" else {today}
    breaker = at.desk.broker.circuit_breaker
    breaker.record_success()
    for _ in range(3):
        await at.poll()
        assert breaker.failure_count == 0
        kinds = [doubt.kind for doubt in at.desk.tracker.doubts(ACCOUNT)]
        assert kinds == [FillDoubt.UNANSWERED], kinds
        at.hands.clock.advance(60.0)
    placed = len(at.exchange.placed)
    await at.desk.give(replace(signal("limit"), symbol=OTHER))
    assert len(at.exchange.placed) == placed + 1


# ── 묶은 알림과 보는 자리 ──


async def test_an_attached_order_is_neither_reminded_nor_shown_untracked(
    at: World,
) -> None:
    await place_lost(at, ALONE, "limit", "buy")
    db = at.desk.db
    assert [r["order_id"] for r in (await untracked_reservations(db, ACCOUNT))[BOT]]
    arrive(at, ALONE, OPEN)
    await at.poll()
    assert await untracked_reservations(db, ACCOUNT) == {}
    at.told.clear()
    for _ in range(3):
        at.hands.clock.advance(6 * 3600.0)
        await at.desk.poller._unanswered.look()
    assert TITLE not in titles(at)


async def test_an_attached_buy_that_is_cancelled_that_day_is_freed_that_day(
    at: World,
) -> None:
    """받아들이는 대가: 붙이지 않았으면 다음 날 끝낸 뒤까지 묶였을 예약이다."""
    await place_lost(at, ALONE, "limit", "buy")
    arrive(at, ALONE, OPEN)
    for _ in range(2):
        await at.poll()
    assert at.desk.reserved()[at.order_id]
    at.desk.script.cancels = [at.order_id]
    await at.desk.step()
    assert await at.desk.status(at.order_id) == "cancelled"
    assert at.order_id not in at.desk.reserved()


async def test_a_human_order_with_the_same_terms_may_be_attached(at: World) -> None:
    """받아들이는 대가: 돈은 봇의 예산에서 빠진다. 붙일 때 번호를 알린다."""
    at.hands.clock.advance(DAY)
    at.exchange.refusals = [TimeoutError] * 8
    [at.order_id] = await at.desk.give(signal("limit", "buy"))
    at.exchange.refusals.clear()
    today = clock.now(KST).strftime("%Y%m%d")
    first = next(iter(at.exchange.orders.values())).row
    at.exchange.extra = [{**first, "ord_dt": today, "odno": "0000000077"}]
    at.told.clear()
    await at.poll()
    assert await filled(at) == 10.0
    [notice] = [n for n in at.told if n.title == ATTACHED]
    assert "`0000000077`" in notice.message


async def test_a_whole_fill_of_a_past_day_is_booked_and_filled(at: World) -> None:
    await place_lost(at, PAST, "limit", "sell")
    arrive(at, PAST, WHOLE)
    await at.poll()
    assert await at.desk.status(at.order_id) == "filled"
    assert await filled(at) == 10.0


def test_the_lanes_are_all_walked() -> None:
    assert {cell[0] for cell in CELLS} == {BESIDE, ALONE, PAST}
    assert len(CELLS) == 716


@pytest.mark.parametrize("rule", [NONE, SIZE])
async def test_a_buy_is_judged_like_beside_an_answered_order_once_attached(
    tmp_path: Path, rule: str
) -> None:
    """붙기 앞에는 전처럼 막고, 붙어 반영한 뒤에만 보통의 주문과 같다."""
    verdicts = []
    for answered in (False, True):
        async with ledger(tmp_path, f"{answered}") as at:
            if rule == SIZE:
                at.repeat()
            await place_lost(at, ALONE, "limit", "buy", answered=answered)
            arrive(at, ALONE, PART)
            assert answered or await _refused(at, rule)
            at.exchange.down = True  # type: ignore[attr-defined]
            await at.poll()
            assert answered or await _refused(at, rule)
            at.exchange.down = False  # type: ignore[attr-defined]
            await at.poll()
            verdicts.append(await _refused(at, rule))
    assert verdicts[0] == verdicts[1]


@pytest.mark.parametrize(
    ("kind", "open_"),
    [("kis-domestic", True), ("mock", True), ("test", True), ("kis-overseas", False)],
)
def test_only_an_adapter_with_a_list_of_proofs_is_asked_for_one(
    kind: str, open_: bool
) -> None:
    broker: Any = object.__new__(BROKER_REGISTRY[kind])
    broker.is_paper = False
    parts: Any = {"order_tracker": None, "fill_applier": None}
    poller = FillReconcileScheduler(broker=broker, account_id=ACCOUNT, **parts)
    assert poller._unanswered._dated() is open_


async def test_a_death_after_the_write_loses_only_the_telling(at: World) -> None:
    """받아들이는 대가: 전략은 접수를 듣지 못하고, 체결은 다시 띄운 뒤 장부에 든다."""
    await place_lost(at, ALONE, "limit", "buy")
    arrive(at, ALONE, PART)
    turn = AttachTurn(at, "접수의 통보의 앞", DIE)
    await turn.run()
    assert turn.fired
    at.told.clear()
    await at.poll()
    assert await filled(at) == 4.0
    assert "submitted" not in heard(at)
    assert ATTACHED not in titles(at)
