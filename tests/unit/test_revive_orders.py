"""추적하지 못한 주문을 되살리는 동안 무엇이 끼어도 장부가 맞는다 (#3945 W2).

틀은 ``_revive_table.py`` 다. 끝의 돈과 보유는 처음부터 추적된 같은 주문과 견준다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC
from pathlib import Path
from typing import Any

import pytest

import ante.gateway.gateway as gateway_module
from ante.bot.desired_store import DesiredStore
from ante.bot.lifecycle import Desired, Reason
from ante.core import clock
from ante.core.fill_report import Stage
from ante.eventbus.events import OrderFailedEvent, OrderRequestEvent
from ante.trade.order_tracker import FillDoubt
from ante.treasury import Treasury
from tests.unit._fill_verdicts import NONE, SAME, SIZE, judged, use
from tests.unit._revive_table import (
    ACTS,
    CELLS,
    CUT_ACTS,
    GONE,
    OPEN,
    PART,
    ROW_ACTS,
    WHOLE,
    broken,
    filled,
    happen,
    happened,
    ledger,
    place,
)
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, signal, within
from tests.unit._unanswered_rig import DAY, OTHER, TITLE, Raw, World, lose


@pytest.mark.parametrize("act", ACTS)
async def test_the_books_are_right_whatever_comes_during_a_revival(
    tmp_path: Path, act: str
) -> None:
    assert await broken(tmp_path, act) == []


# ── 하지 않는 되살리기 ──


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    async with ledger(tmp_path, "one") as made:
        yield made


async def _look(at: World) -> None:
    await within(at.desk.poller._unanswered.look())


async def _row(at: World) -> dict[str, Any] | None:
    return await at.desk.db.fetch_one(
        "SELECT * FROM order_submissions WHERE order_id = ?", (at.order_id,)
    )


async def _another(at: World, number: str) -> None:
    """같은 날 그 번호를 쓰는 다른 주문이 추적에 든다."""
    now = clock.now(UTC)
    await at.desk.tracker.open(
        order_id="another",
        account_id=ACCOUNT,
        bot_id=BOT,
        strategy_id="s1",
        broker_order_id=number,
        symbol=SYMBOL,
        side="buy",
        order_type="limit",
        ordered_qty=1.0,
        submitted_date=at.sent_on,
        submitted_at=now.isoformat(),
    )


async def _end(at: World) -> None:
    await at.desk.tracker.submissions.end([at.order_id], clock.now(UTC).isoformat(), ())


async def _end_unseen(at: World) -> None:
    """끝의 커밋 뒤에 폴이 끊겨 메모리가 처졌다."""
    await at.desk.db.execute(
        "UPDATE order_submissions SET absent_at = ? WHERE order_id = ?",
        (clock.now(UTC).isoformat(), at.order_id),
    )


REFUSALS: dict[str, Callable[[World], Awaitable[None]]] = {
    "같은 번호": lambda at: _another(at, at.number),
    "앞의 0이 없는 같은 번호": lambda at: _another(at, at.number.lstrip("0")),
    "끝냄": _end,
    "끝냈으나 메모리가 처짐": _end_unseen,
    "삭제가 저장됨": lambda at: DesiredStore(at.desk.db).save(
        BOT, Desired.DELETE, Reason.COMMAND, ran=True, at="2026-12-29T01:00:00+00:00"
    ),
    "표지에 없음": lambda at: DesiredStore(at.desk.db).save(
        BOT, Desired.STOP, Reason.COMMAND, ran=True, at="2026-12-29T01:00:00+00:00|x"
    ),
}


@pytest.mark.parametrize("late", [False, True], ids=["미리", "쓰기의 바로 앞"])
@pytest.mark.parametrize("why", REFUSALS)
async def test_an_order_that_may_not_be_tracked_is_left_as_it_was(
    at: World, why: str, late: bool
) -> None:
    """트랜잭션 안에서 다시 본다. 그 기록의 번호는 바뀌지 않는다."""
    await place(at, "limit", "buy")
    before = await _row(at)
    tracker: Any = at.desk.tracker
    real = tracker.open
    if not late:
        await REFUSALS[why](at)
    else:

        async def opened(**given: Any) -> None:
            tracker.open = real
            await REFUSALS[why](at)
            await real(**given)

        tracker.open = opened
    await _look(at)
    assert tracker.open == real
    assert await tracker.get(at.order_id) is None
    after = await _row(at)
    assert before is not None and after is not None
    assert after["broker_order_id"] == before["broker_order_id"] == at.number
    assert tracker.may_live(ACCOUNT, at.order_id) is (why != "끝냄")


async def test_the_refusals_are_the_reason(at: World) -> None:
    """대조군: 까닭이 없으면 되살린다. 행은 반영할 때까지 남는다."""
    await place(at, "limit", "buy")
    await _look(at)
    record = await at.desk.tracker.get(at.order_id)
    assert record is not None
    row = await _row(at)
    assert row is not None and row["absent_at"] is None
    assert (record.broker_order_id, record.submitted_date) == (at.number, at.sent_on)
    assert (record.order_type, record.ordered_qty, record.order_price) == (
        "limit",
        10.0,
        1000.0,
    )
    await at.poll()
    assert await _row(at) is None


async def test_a_revived_stop_limit_keeps_its_stop_and_its_time(at: World) -> None:
    await place(at, "stop_limit", "buy")
    [sent] = at.desk.tracker.submissions.unknown(ACCOUNT)
    at.hands.clock.advance(30.0)
    await _look(at)
    record = await at.desk.tracker.get(at.order_id)
    assert record is not None
    assert (record.stop_price, record.submitted_at) == (990.0, sent.submitted_at)


async def test_an_order_without_a_number_is_not_revived(
    at: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await lose(at, "limit", "buy", 0.0)
    written: list[Any] = []

    async def opened(**given: Any) -> None:
        written.append(given)

    monkeypatch.setattr(at.desk.tracker, "open", opened)
    await at.poll()
    assert written == []
    [left] = at.desk.tracker.submissions.unknown(ACCOUNT)
    assert (left.order_id, left.broker_order_id) == (at.order_id, None)
    assert await at.desk.tracker.get(at.order_id) is None


async def test_a_revival_asks_and_tells_nothing(at: World) -> None:
    """증권사에 묻지 않고, 전략과 사람에게 새로 보내는 것이 없다."""
    await place(at, "limit", "buy")
    at.told.clear()
    asked = len(at.exchange.asked)
    updates = list(at.desk.script.statuses())
    at.hands.clock.advance(6 * 3600.0)
    await _look(at)
    assert (len(at.exchange.asked), at.told) == (asked, [])
    assert at.desk.script.statuses() == updates


async def test_a_tracked_order_is_not_written_again(at: World) -> None:
    await place(at, "limit", "buy")
    [left] = at.desk.tracker.submissions.unknown(ACCOUNT)
    await _look(at)
    rows = await at.desk.db.fetch_all("SELECT * FROM order_tracker")
    await at.desk.tracker.revive(left)
    assert await at.desk.db.fetch_all("SELECT * FROM order_tracker") == rows


async def test_a_failed_write_leaves_the_order_unknown_and_told(
    at: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """추적에 적지 못한 폴은 알리고 다음 폴이 다시 한다."""
    await place(at, "limit", "buy")
    tracker: Any = at.desk.tracker
    at.hands.clock.advance(6 * 3600.0)
    at.told.clear()

    async def broken(**_: Any) -> None:
        raise OSError("disk I/O error")

    with monkeypatch.context() as patched:
        patched.setattr(tracker, "open", broken)
        await _look(at)
    assert [n.title for n in at.told] == [TITLE]
    assert len(tracker.submissions.unknown(ACCOUNT)) == 1
    await _look(at)
    assert tracker.submissions.unseen(at.order_id)


async def test_a_revival_between_the_look_and_the_refund_is_refused(
    at: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """환수가 열린 주문을 읽은 뒤 예산을 지우기 앞의 폴은 되살리지 않는다."""
    await place(at, "limit", "buy")
    real, seen = Treasury.release_budget, []

    async def released(self: Treasury, bot_id: str) -> float:
        await _look(at)
        seen.append(await at.desk.tracker.get(at.order_id))
        return await real(self, bot_id)

    monkeypatch.setattr(Treasury, "release_budget", released)
    assert at.desk.manager is not None
    await within(at.desk.manager.remove_bot(BOT))
    assert seen and set(seen) == {None}
    await at.poll()
    assert await at.desk.tracker.get(at.order_id) is None


# ── 실패의 통보 ──


def _failing_after_the_number(monkeypatch: pytest.MonkeyPatch) -> None:
    """번호를 받은 뒤 끝을 내기 앞의 예외. 실패로 통보된다."""

    def broken(*_: Any) -> None:
        raise OSError("가짜 실패")

    monkeypatch.setattr(gateway_module, "_log_submitted", broken)


@pytest.mark.parametrize(
    ("priority", "revived"),
    [(1000, False), (50, False), (2, False), (0, True)],
    ids=["자금의 앞", "자금과 추적의 사이", "추적의 뒤", "모두 처리한 뒤"],
)
async def test_a_poll_during_the_notice_does_not_revive(
    at: World, monkeypatch: pytest.MonkeyPatch, priority: int, revived: bool
) -> None:
    """통보를 추적과 자금이 모두 처리하기 앞에는 되살리지 않는다."""
    _failing_after_the_number(monkeypatch)
    seen: list[bool] = []

    async def poll(event: OrderFailedEvent) -> None:
        await _look(at)
        seen.append(await at.desk.tracker.get(event.order_id) is not None)

    at.desk.bus.subscribe(OrderFailedEvent, poll, priority=priority)
    [at.order_id] = await at.desk.give(signal("limit", "buy"))
    assert seen == [revived]
    await _look(at)
    assert await at.desk.status(at.order_id) == "open"
    assert at.desk.reserved().get(at.order_id)


@pytest.mark.parametrize("priority", [1000, 50, 2])
async def test_a_cut_notice_does_not_keep_the_order_from_being_revived(
    at: World, monkeypatch: pytest.MonkeyPatch, priority: int
) -> None:
    """통보가 끊기면 제출의 처리가 끝난 뒤의 폴이 되살린다."""
    _failing_after_the_number(monkeypatch)
    entered = asyncio.Event()

    async def stuck(_: OrderFailedEvent) -> None:
        entered.set()
        await asyncio.Event().wait()

    at.desk.bus.subscribe(OrderFailedEvent, stuck, priority=priority)
    asked: list[Any] = []
    at.desk.bus.subscribe(OrderRequestEvent, asked.append, priority=1000)
    going = asyncio.ensure_future(at.desk.enter("external", signal("limit", "buy")))
    try:
        await within(entered.wait())
        order_id = str(asked[0].event_id)
        await _look(at)
        assert await at.desk.tracker.get(order_id) is None
    finally:
        going.cancel()
        await asyncio.wait({going}, timeout=10.0)
    await _look(at)
    assert await at.desk.status(order_id) == "open"
    assert at.desk.reserved().get(order_id)


async def test_a_reclaim_that_read_no_record_does_not_free_a_revived_order(
    at: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """회수가 추적 기록을 읽는 사이에 되살리고 반영해도 예약이 남는다."""
    _failing_after_the_number(monkeypatch)
    [at.order_id] = await at.desk.give(signal("limit", "buy"))
    at.reclaims = False
    tracker: Any = at.desk.tracker
    get, treasury = tracker.get, at.desk.treasury

    async def slow(order_id: str) -> Any:
        found = await get(order_id)
        if found is None and order_id == at.order_id:
            tracker.get = get
            await at.poll()
            assert not tracker.may_live(ACCOUNT, order_id)
        return found

    tracker.get = slow
    before = at.desk.reserved()[at.order_id]
    await treasury._release_expired_reservations()
    assert at.desk.reserved()[at.order_id] == before
    tracker.get = get
    await at.poll()
    assert await at.desk.status(at.order_id) == "open"
    await treasury._release_expired_reservations()
    assert at.desk.reserved()[at.order_id] == before


# ── 모름에서 빼는 때 ──


def _unread(at: World) -> bool:
    """되살린 그 주문을 아직 모름으로 세는가."""
    store = at.desk.tracker.submissions
    found = store.unanswered(ACCOUNT, (Stage.UNKNOWN,))
    assert store.unseen(at.order_id) or found == []
    return [o.order_id for o in found] == [at.order_id]


def _stray(at: World, symbol: str) -> Raw:
    """그 날의 번호 없는 체결의 행."""
    row = dict(at.exchange.orders[at.number].row)
    return {**row, "odno": "", "pdno": symbol, "ord_qty": "3", "tot_ccld_qty": "3"}


@pytest.mark.parametrize("fact", [OPEN, PART, GONE])
@pytest.mark.parametrize(
    ("answer", "read"),
    [
        ("온전함", True),
        ("다른 종목의 번호 없는 체결", True),
        ("같은 종목의 번호 없는 체결", False),
        ("종목을 모르는 번호 없는 체결", False),
        ("날짜를 읽지 못한 행", False),
        ("끊긴 목록", False),
        ("실패", False),
    ],
)
async def test_the_order_is_unread_until_a_whole_list_is_applied(
    at: World, monkeypatch: pytest.MonkeyPatch, answer: str, read: bool, fact: str
) -> None:
    take = at.desk.poller._take

    async def undated(*given: Any) -> Any:
        return (*(await take(*given))[:2], True)

    await place(at, "limit", "buy")
    happen(at, fact)
    named = {"다": OTHER, "같": SYMBOL, "종": ""}.get(answer[0])
    if named is not None:
        at.exchange.extra = [_stray(at, named)]
    elif answer.startswith("날짜"):
        monkeypatch.setattr(at.desk.poller, "_take", undated)
    elif answer.startswith("끊긴"):
        at.exchange.cut = {at.sent_on}
    if answer == "실패":
        at.exchange.down = True  # type: ignore[attr-defined]
    await at.poll()
    assert _unread(at) is not read
    if not read:
        assert at.desk.tracker.doubts(ACCOUNT)
    monkeypatch.setattr(at.desk.poller, "_take", take)
    at.exchange.extra, at.exchange.cut = [], set()
    at.exchange.down = False  # type: ignore[attr-defined]
    await at.poll()
    assert not _unread(at)
    assert await filled(at) == happened(at)


async def test_a_fill_in_a_broken_list_is_booked_while_the_order_stays_unknown(
    at: World,
) -> None:
    """번호 없는 체결이 섞인 목록의 체결은 장부에 들고 그만큼만 예약이 준다."""
    await place(at, "limit", "buy")
    happen(at, PART)
    at.exchange.extra = [_stray(at, SYMBOL)]
    before = at.desk.reserved()[at.order_id]
    await at.poll()
    assert await filled(at) == 4.0
    assert _unread(at)
    assert at.desk.reserved()[at.order_id] == pytest.approx(before * 0.6, rel=0.01)


async def test_a_cancel_alone_does_not_end_the_wait_for_the_fills(at: World) -> None:
    """취소로 끝난 뒤 보고되는 체결이 있을 수 있다. 온전한 목록이 뺀다."""
    await place(at, "limit", "buy")
    happen(at, PART)
    at.exchange.cut = {at.sent_on}
    at.exchange.hidden = {at.number}
    await at.poll()
    assert at.desk.manager is not None
    await at.desk.stop()
    assert await at.desk.status(at.order_id) == "cancelled"
    await at.poll()
    assert _unread(at)
    assert at.desk.tracker.known_doubt(ACCOUNT, SYMBOL) is FillDoubt.UNANSWERED
    at.exchange.cut, at.exchange.hidden = set(), set()
    await at.poll()
    assert not _unread(at)
    assert await filled(at) == 4.0


async def test_a_whole_fill_of_a_cut_list_ends_the_wait(at: World) -> None:
    await place(at, "limit", "buy")
    happen(at, WHOLE)
    at.exchange.cut = {at.sent_on}
    await at.poll()
    assert await filled(at) == 10.0
    assert not _unread(at)


async def test_a_held_fill_keeps_the_order_unread_too(at: World) -> None:
    """체결가를 모르는 체결은 보류되고, 보류가 풀려 반영할 때까지 모름도 남는다."""
    await place(at, "market", "buy")
    happen(at, PART)
    at.exchange.orders[at.number].row["tot_ccld_amt"] = ""
    at.exchange.cut = {at.sent_on}
    await at.poll()
    assert await filled(at) == 0.0
    assert _unread(at)
    assert at.desk.tracker.known_doubt(ACCOUNT, SYMBOL) is FillDoubt.HELD
    at.exchange.orders[at.number].row["tot_ccld_amt"] = "3980"
    at.exchange.cut = set()
    await at.poll()
    assert not _unread(at)
    assert await filled(at) == 4.0


async def test_a_refund_ends_the_wait(at: World) -> None:
    """취소된 뒤 온전한 목록을 못 본 채 지운 봇의 주문이 매수를 막지 않는다."""
    await place(at, "limit", "buy")
    at.exchange.cut = {at.sent_on}
    await at.poll()
    assert _unread(at) and at.desk.manager is not None
    await within(at.desk.manager.remove_bot(BOT))
    assert await at.desk.status(at.order_id) == "cancelled"
    assert at.desk.treasury.get_budget(BOT) is None
    await at.poll()
    assert not _unread(at)


async def test_a_nameless_fill_of_the_day_keeps_an_unseen_order_like_before(
    at: World,
) -> None:
    """그 날에 같은 종목의 번호 없는 체결이 있으면 봇의 삭제가 끝낸다."""
    await place(at, "limit", "buy")
    at.exchange.extra = [_stray(at, SYMBOL)]
    await at.poll()
    await at.desk.stop()
    for _ in range(3):
        at.hands.clock.advance(DAY)
        await at.poll()
        await at.poll()
        assert _unread(at)
    assert at.desk.manager is not None
    await within(at.desk.manager.remove_bot(BOT))
    await at.poll()
    assert not _unread(at)


async def test_a_later_list_that_does_not_cover_the_day_ends_the_wait(
    at: World,
) -> None:
    """뒤의 날만 묻는 목록에 같은 종목의 번호 없는 체결이 있어도 그 주문은 뺀다."""
    await place(at, "limit", "buy")
    at.exchange.extra = [_stray(at, SYMBOL)]
    await at.poll()
    await at.desk.stop()
    first = at.order_id
    at.hands.clock.advance(DAY)
    await at.poll()
    assert at.desk.manager is not None
    await within(at.desk.manager.start_bot(BOT))
    await place(at, "limit", "sell", tracked=True)
    at.exchange.extra = [{**_stray(at, SYMBOL), "ord_dt": at.sent_on}]
    await at.poll()
    left = at.desk.tracker.submissions.unanswered(ACCOUNT, (Stage.UNKNOWN,))
    assert first not in [order.order_id for order in left]


async def test_the_nameless_fills_of_the_day_are_remembered_until_the_list(
    at: World,
) -> None:
    """따로 물어 본 그 날의 번호 없는 체결은 되살린 뒤에도 반영까지 관문이 본다."""
    await place(at, "limit", "buy")
    store = at.desk.tracker.submissions
    store.saw_nameless_apart(ACCOUNT, at.sent_on, {OTHER}, whole=True)
    await _look(at)
    assert store.nameless(ACCOUNT) == {OTHER}
    await at.poll()
    assert store.nameless(ACCOUNT) == set()


@pytest.mark.parametrize("rule", [NONE, SIZE])
async def test_a_buy_is_refused_until_the_fills_are_applied(
    at: World, rule: str
) -> None:
    """되살린 뒤 조회가 실패하는 동안에도 전처럼 막는다.

    포지션 크기의 열은 미복구 매수 가드를 끄고 매수의 관문만 본다.
    """
    if rule == SIZE:
        at.repeat()
    await place(at, "limit", "buy")
    happen(at, PART)
    before = await _refused(at, rule)
    at.exchange.down = True  # type: ignore[attr-defined]
    for _ in range(3):
        await at.poll()
        assert await _refused(at, rule) == before
    assert before


async def _refused(at: World, rule: str) -> bool:
    use(at.desk, rule, 90000.0)
    return bool(await judged(at.desk, SAME))


def test_the_cells_cover_every_wait() -> None:
    acts = {*ACTS, *CUT_ACTS, *ROW_ACTS}
    assert len(CELLS) * len(acts) == 4 * 4 * 13 * 10
