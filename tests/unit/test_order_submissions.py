"""새 주문은 증권사로 보내기 전에 적히고, 끝이 정해진 것만 지워진다 (#2998).

봇, 규칙 엔진, 자금, 게이트웨이, 추적기와 SQLite DB가 실제이고 증권사의 HTTP와 시계만
가짜다. 끊기의 표는 처리기가 실제로 기다리는 자리마다, 소스의 호출마다 하나씩 넣는다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import gc
import json
import logging
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from ante.broker.error_codes import UNSURE_MSG_CODES
from ante.broker.exceptions import (
    APIError,
    AuthenticationError,
    BrokerError,
    CircuitOpenError,
)
from ante.core.fill_report import order_number_key
from ante.eventbus.events import OrderFailedEvent, OrderSubmittedEvent
from ante.trade.order_submissions import RECORD_LIMIT, OrderSubmissions, Submission
from tests.unit._async_test_utils import until
from tests.unit._ending_rig import (
    ACCOUNT,
    BOT,
    COST,
    KINDS,
    NEW,
    ORDER,
    SIDES,
    SITUATIONS,
    Ends,
    InjectedError,
    Seen,
    ends,
)
from tests.unit._kis_wire import refused
from tests.unit._stop_limit_rig import (
    LIMIT,
    NO,
    STOP,
    UNKNOWN,
    Desk,
    desk,
    hands,
    signal,
)
from tests.unit._submission_cells import FIRST_NUMBER, cells
from tests.unit._submission_rounds import OTHER, STAGES, STOPS, crowded, rounds
from tests.unit.test_gateway_endings import Fault, _calls, _waits
from tests.unit.test_kis_order_outcome_unknown import _status

__all__ = ["desk", "hands"]

UNRECORDED = "보내기 전에 주문을 적지 못함 — 직접 확인 필요"
UNTRACKED = "주문의 추적 기록이 없음 — 직접 확인 필요"
CELLS = [(kind, side) for kind in KINDS for side in SIDES]


@pytest.fixture
async def made(tmp_path: Path) -> AsyncIterator[Ends]:
    async with ends(tmp_path / "ledger.db") as opened:
        yield opened


def committed(path: Path, table: str) -> list[dict[str, Any]]:
    """다른 연결이 읽는, 지금 프로세스가 죽으면 남는 행."""
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]


@contextmanager
def failing(made: Ends, *words: str, times: int = 99) -> Iterator[list[str]]:
    """``words`` 가 모두 든 문장의 실행이 실패한다. 실패한 문장을 준다."""
    db: Any = made.desk.db
    failed: list[str] = []
    real = {name: getattr(db, name) for name in ("execute", "execute_fetch_one")}

    def broken(name: str) -> Callable[..., Awaitable[Any]]:
        async def run(sql: str, params: Any = ()) -> Any:
            if all(word in sql for word in words) and len(failed) < times:
                failed.append(sql)
                raise sqlite3.OperationalError("disk I/O error")
            return await real[name](sql, params)

        return run

    for name in real:
        setattr(db, name, broken(name))
    try:
        yield failed
    finally:
        for name, run in real.items():
            setattr(db, name, run)


SAVING = ("INSERT INTO order_submissions",)
DROPPING = ("DELETE FROM order_submissions", "json_each")
TRACKING = ("INSERT INTO order_tracker",)


# ── 보내기 전에 적는다 ──


@pytest.mark.parametrize("entry", ["step", "fill", "external"])
@pytest.mark.parametrize(("kind", "side"), CELLS)
async def test_the_row_is_committed_when_the_broker_is_called(
    desk: Desk, entry: str, kind: str, side: str
) -> None:
    if side == "sell":
        await desk.hold()
    found: list[tuple[list[dict[str, Any]], dict[str, Any]]] = []
    real = desk.broker.place_order

    async def place_order(**given: Any) -> str:
        found.append((committed(desk.path, "order_submissions"), given))
        return await real(**given)

    desk.broker.place_order = place_order
    over = {"stop_price": STOP} if kind == "stop_limit" else {}
    await desk.enter(entry, signal(kind, side, **over))

    [([row], given)] = found
    [submitted] = desk.seen[OrderSubmittedEvent]
    assert {name: row[name] for name in given} == given
    assert row["stop_price"] == over.get("stop_price")
    assert row["price"] == (None if kind == "market" else LIMIT)
    assert (row["order_id"], row["account_id"], row["bot_id"]) == (
        submitted.order_id,
        ACCOUNT,
        BOT,
    )
    assert (row["strategy_id"], row["exchange"]) == (
        submitted.strategy_id,
        submitted.exchange,
    )
    assert (row["broker_order_id"], row["absent_at"]) == (None, None)
    record = await desk.tracker.get(submitted.order_id)
    assert record is not None and record.submitted_date == row["submitted_date"]
    assert row["submitted_at"][:10] == "2026-12-29"
    assert committed(desk.path, "order_submissions") == []


async def test_an_order_filled_in_parts_leaves_the_row_before_its_fills(
    desk: Desk,
) -> None:
    """추적 기록보다 먼저 온 체결은 다음 폴이 반영하고, 행은 그 앞에서 지워진다.

    나눠 체결된 몫은 저마다의 단가로 적힌다(#3989).
    """
    seen: list[tuple[int, int]] = []

    def look() -> None:
        rows = committed(desk.path, "order_submissions")
        fills = [t for t in committed(desk.path, "trades") if t["status"] == "filled"]
        seen.append((len(rows), len(fills)))

    async def early(_: object) -> None:
        desk.exchange.fill(4.0, 900.0)
        await desk.poll()
        look()

    desk.bus.subscribe(OrderSubmittedEvent, early, priority=6)
    [order_id] = await desk.give(signal("limit"))
    look()
    await desk.poll()
    look()
    desk.exchange.fill(6.0, 1000.0)
    await desk.poll()
    look()
    assert seen == [(1, 0), (0, 0), (0, 1), (0, 2)]
    fills = [
        (t["quantity"], t["price"])
        for t in committed(desk.path, "trades")
        if t["order_id"] == order_id and t["status"] == "filled"
    ]
    assert fills == [(4.0, 900.0), (6.0, 1000.0)]
    assert await desk.status(order_id) == "filled"
    assert desk.reserved() == {}


async def test_nothing_is_an_error_while_the_saves_succeed(
    hands: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """기동, 접수와 체결과 거부, 정지, 종료, 다시 띄움에서 오류 로그는 거부의 것뿐이다.

    e2e의 공통 판정은 로그의 ERROR를 실패로 본다.
    """
    desk = await hands.boot()
    await desk.hold(100.0)
    refused = []
    for kind, side in CELLS:
        over = {"stop_price": STOP} if kind == "stop_limit" else {}
        await desk.give(signal(kind, side, 1.0, **over))
        desk.exchange.refusals = [NO]
        refused += await desk.give(signal(kind, side, 1.0, **over))
    assert len(desk.seen[OrderSubmittedEvent]) == len(refused) == len(CELLS)
    desk.exchange.fill(1.0)
    await desk.poll()
    await desk.stop()
    again = await hands.reboot()
    await again.shut()
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == len(refused)
    for order_id, message in zip(refused, errors, strict=True):
        assert message.startswith(f"주문 제출 실패: {order_id} — "), message
    assert committed(desk.path, "order_submissions") == []


# ── 끊기의 표 ──


LEFT_UNSENT = ("broker.place_order(", "_clearly_refused", " _error_code: ")
"""나가지 않았는데 행이 남아도 되는 자리: 어댑터가 요청을 내기 전에 감싸지 않은 예외를
올림, 분명한 거부인지의 판정이 실패함(모름이 기본이다)."""


def _wrong(fault: Fault) -> str:
    """불변식을 어긴 까닭(없으면 빈 글)."""
    seen: Seen = fault.seen
    row, refused = seen.submission, "/refused " in fault.where
    if row and seen.tracked:
        return "두 표에 함께 있다"
    lost = seen.sent and not refused and not row and not seen.tracked
    if lost and UNRECORDED not in seen.titles:
        return "나갔을 수 있는데 어디에도 없다"
    if row and not seen.sent and not any(at in fault.where for at in LEFT_UNSENT):
        return "나가지 않았는데 행이 남았다"
    return ""


def _mistold(fault: Fault) -> str:
    """행과 끝이 다른 말을 하는 까닭(없으면 빈 글)."""
    seen: Seen = fault.seen
    codes = [e.error_code for e in seen.ends if isinstance(e, OrderFailedEvent)]
    unknown = codes == ["order_outcome_unknown"]
    return "" if unknown is (seen.submission is not None) else f"행과 끝 {codes}"


def _silent(found: list[Fault]) -> list[str]:
    """모르는 주문이 남았는데 알림이 나지도, 다음 폴이 내지도 않는 칸."""
    left = [f for f in found if f.seen.submission]
    heard = {UNKNOWN, UNTRACKED}
    return [f.label for f in left if not heard & {*f.seen.titles, *f.seen.next}]


def _again(found: list[Fault]) -> list[str]:
    """이미 알렸는데 다음 폴이 같은 제목을 또 내는 칸. 표지를 세우다 끊긴 것뿐이다."""
    return [
        f.label for f in found if UNKNOWN in f.seen.titles and UNKNOWN in f.seen.next
    ]


def _broken(found: list[Fault]) -> list[str]:
    return [f"{why} — {f.label}" for f in found if (why := _wrong(f))]


@pytest.mark.parametrize("more", [(), (1,), (2,)], ids=["once", "twice", "later"])
@pytest.mark.parametrize(("kind", "side"), CELLS)
async def test_a_cut_at_any_wait_keeps_what_may_be_at_the_broker(
    made: Ends, kind: str, side: str, more: tuple[int, ...]
) -> None:
    found = [
        fault
        for name in SITUATIONS[NEW]
        for fault in await _waits(made, NEW, kind, side, name, *more)
    ]
    assert _broken(found) == []
    assert [f.label for f in found if _mistold(f)] == []
    assert _silent(found) == []
    assert _again(found) == []
    left = [f for f in found if f.seen.submission]
    gone = [f for f in found if not f.seen.submission]
    assert left and gone
    assert made.desk.tracker.submissions._sending == {}


@pytest.mark.parametrize("error", [InjectedError, asyncio.CancelledError])
@pytest.mark.parametrize(("kind", "side"), CELLS)
async def test_a_fault_at_any_call_keeps_what_may_be_at_the_broker(
    made: Ends, kind: str, side: str, error: type[BaseException]
) -> None:
    made.mark()
    found = [
        fault
        for name in SITUATIONS[NEW]
        for fault in await _calls(made, NEW, kind, side, name, error)
    ]
    assert _broken(found) == []
    assert _silent(found) == []
    assert all("_told_unanswered" in where for where in _again(found))


@pytest.mark.parametrize(("kind", "side"), CELLS)
async def test_a_death_at_any_wait_leaves_what_may_be_at_the_broker(
    made: Ends, kind: str, side: str
) -> None:
    """기다리는 자리마다 다른 연결이 읽은 것이 그때 죽은 서버가 남기는 것이다."""
    desk, seen = made.desk, []
    event = await made.ready(NEW, kind, side)
    desk.exchange.sent.clear()

    def at(_: int) -> None:
        rows = committed(desk.path, "order_submissions")
        tracked = committed(desk.path, "order_tracker")
        seen.append((bool(desk.exchange.sent), bool(rows), bool(tracked)))

    made.cuts.on_wait = at
    with made.cuts.cutting():
        await made.publish(NEW, event)
    made.cuts.on_wait = lambda _: None
    states = list(dict.fromkeys(seen))
    assert states == [
        (False, False, False),
        (False, True, False),
        (True, True, False),
        (True, False, True),
    ]


@pytest.mark.parametrize("kind", ["market", "limit"])
async def test_a_stop_price_of_another_type_is_not_recorded(
    made: Ends, kind: str
) -> None:
    """조건 가격은 스톱지정가의 것만 적는다. 추적 기록과 같다."""
    event = await made.ready(NEW, kind)
    made.desk.exchange.refusals = [TimeoutError] * 8
    seen = await made.publish(NEW, dataclasses.replace(event, stop_price=STOP))
    assert seen.submission is not None
    assert seen.submission["stop_price"] is None


async def test_the_timer_of_the_limit_does_not_outlive_the_order(made: Ends) -> None:
    before = asyncio.all_tasks()
    for side in SIDES:
        await made.publish(NEW, await made.ready(NEW, "limit", side))
        await asyncio.sleep(0)
        assert asyncio.all_tasks() - before == set()


async def test_unknown_leaves_out_what_was_ended_as_absent(made: Ends) -> None:
    await made.ready(NEW)
    db, submissions = made.desk.db, made.desk.tracker.submissions
    made.desk.exchange.refusals = [TimeoutError] * 8
    await made.publish(NEW, made.approved("limit", "buy"))
    assert [s.order_id for s in submissions.unknown(ACCOUNT)] == [ORDER]
    await db.execute("UPDATE order_submissions SET absent_at = '2026-12-30'")
    await submissions.initialize()
    assert submissions.unknown(ACCOUNT) == []


@pytest.mark.parametrize("side", SIDES)
async def test_the_answers_of_the_broker_that_leave_the_row(
    made: Ends, side: str
) -> None:
    """직전 거래를 확인하라는 코드와 3xx는 미상이라 남고, 답한 거부는 지운다(#3951)."""
    found = {}
    answers = {code: refused(code) for code in (*UNSURE_MSG_CODES, "APBK0919")}
    answers["302"] = _status(302, "")
    for name, answer in answers.items():
        event = await made.ready(NEW, "limit", side)
        made.desk.exchange.refusals = [answer] * 8
        seen = await made.publish(NEW, event)
        [end] = seen.ends
        unknown = end.error_code == "order_outcome_unknown"
        found[name] = (unknown, seen.submission is not None)
    left = dict.fromkeys(answers, (True, True))
    assert found == {**left, "APBK0919": (False, False)}


ANSWERS: list[tuple[Exception, bool]] = [
    (RuntimeError("결함"), True),
    (KeyError("ODNO"), True),
    (OSError("끊김"), True),
    (APIError("모름", error_code="order_outcome_unknown"), True),
    (APIError("거부", error_code="APBK0919"), False),
    (BrokerError("거부"), False),
    (CircuitOpenError("열림"), False),
    (AuthenticationError("인증"), False),
]
"""증권사를 부른 뒤의 예외와 행이 남는가. 모르는 예외는 거부로 읽지 않는다."""


@pytest.mark.parametrize("side", SIDES)
async def test_only_a_clear_refusal_drops_the_row(made: Ends, side: str) -> None:
    real = made.desk.broker.place_order
    found = []
    for error, _ in ANSWERS:
        event = await made.ready(NEW, "limit", side)

        async def place_order(raised: Exception = error, **given: Any) -> str:
            await real(**given)
            raise raised

        made.desk.broker.place_order = place_order
        seen = await made.publish(NEW, event)
        left = seen.submission is not None
        held = COST if left and side == "buy" else 0.0
        assert (seen.sent, seen.tracked, seen.reserved) == (1, "", held)
        found.append((error, left))
    assert found == ANSWERS


async def test_an_unanswered_order_is_found_after_a_restart(
    hands: Any, desk: Desk
) -> None:
    hands.exchange.refusals += [TimeoutError] * 8
    [order_id] = await desk.give(signal("limit"))
    assert UNKNOWN in desk.titles()
    assert desk.reserved() == {order_id: COST}
    [before] = desk.tracker.submissions.unknown(ACCOUNT)

    again = await hands.reboot()

    [left] = again.tracker.submissions.unknown(ACCOUNT)
    assert left == before
    assert (left.order_id, left.broker_order_id) == (order_id, None)
    assert again.reserved() == {order_id: COST}


async def test_an_order_being_sent_is_not_unknown(desk: Desk) -> None:
    desk.exchange.gate.clear()
    desk.script.signals = [signal("limit")]
    desk.script.step.set()
    await until(lambda: desk.exchange.waiting, "증권사의 답을 기다림")
    assert len(committed(desk.path, "order_submissions")) == 1
    assert desk.tracker.submissions.unknown(ACCOUNT) == []
    desk.exchange.gate.set()
    await until(lambda: desk.seen[OrderSubmittedEvent], "접수")


# ── 적지 못함 ──


class Slow:
    """쓰기 잠금을 쥐어 적기를 붙들고, 기한을 곧바로 지나게 한다."""

    def __init__(self, made: Ends) -> None:
        self.made = made
        self.lock = made.desk.db._write_lock
        self.limits: list[float] = []
        self.submissions: Any = made.desk.tracker.submissions

    async def limit(self, seconds: float) -> None:
        self.limits.append(seconds)

    async def __aenter__(self) -> Slow:
        self.real, self.submissions._sleep = self.submissions._sleep, self.limit
        await self.lock.acquire()
        return self

    def release(self) -> None:
        if self.lock.locked():
            self.lock.release()

    async def __aexit__(self, *_: object) -> None:
        self.release()
        self.submissions._sleep = self.real


async def _slowly(made: Ends, event: Any, side: str) -> Seen:
    """적기가 기한을 넘기고, 매도가 나가거나 매수의 실패가 난 뒤에 끝난다."""
    async with Slow(made) as slow:
        going = asyncio.ensure_future(made.publish(NEW, event))
        ended = [OrderFailedEvent] if side == "buy" else [OrderSubmittedEvent]
        await until(
            lambda: any(type(e) in ended for e in made.events), "적지 못한 주문의 끝"
        )
        slow.release()
        seen = await going
        assert slow.limits == [RECORD_LIMIT] == [2.0]
    return seen


@pytest.mark.parametrize("how", ["error", "slow", "untracked"])
@pytest.mark.parametrize(("kind", "side"), CELLS)
async def test_an_unrecorded_buy_is_not_sent_and_a_sell_is(
    made: Ends, kind: str, side: str, how: str
) -> None:
    event = await made.ready(NEW, kind, side)
    if how == "slow":
        seen = await _slowly(made, event, side)
    elif how == "untracked":
        made.gateway._order_tracker = None
        seen = await made.publish(NEW, event)
    else:
        with failing(made, *SAVING) as failed:
            seen = await made.publish(NEW, event)
        assert len(failed) == 1
    assert seen.submission is None
    assert seen.reserved == 0.0
    [end] = seen.ends
    if side == "buy":
        assert seen.sent == 0
        assert isinstance(end, OrderFailedEvent)
        assert end.error_code == "submission_not_recorded"
        assert seen.titles == [UNRECORDED]
        assert seen.statuses == ["failed"]
    else:
        assert seen.sent == 1
        assert isinstance(end, OrderSubmittedEvent)
        assert seen.tracked == "open"
        assert seen.titles == [UNTRACKED] * (how == "untracked") + [UNRECORDED]
    assert made.desk.tracker.submissions._sending == {}


@pytest.mark.parametrize("side", SIDES)
async def test_a_write_that_lands_after_the_end_leaves_no_row(
    made: Ends, side: str
) -> None:
    """쓰기 잠금의 차례에 기대지 않는다: 적기가 그 앞에서 늦어도 같다."""
    submissions: Any = made.desk.tracker.submissions
    event = await made.ready(NEW, "limit", side)
    gate, landed, save = asyncio.Event(), asyncio.Event(), submissions._save

    async def late(submission: Any) -> None:
        await gate.wait()
        await save(submission)
        landed.set()

    async def at_once(_: float) -> None:
        return None

    submissions._save, sleep = late, submissions._sleep
    submissions._sleep = at_once
    ended = OrderFailedEvent if side == "buy" else OrderSubmittedEvent
    try:
        going = asyncio.ensure_future(made.publish(NEW, event))
        await until(lambda: any(isinstance(e, ended) for e in made.events), "끝")
        await until(
            lambda: side == "buy" or committed(made.desk.path, "order_tracker"), "추적"
        )
        gate.set()
        await going
        await landed.wait()
    finally:
        gate.set()
        submissions._save, submissions._sleep = save, sleep
    assert committed(made.desk.path, "order_submissions") == []
    assert submissions._sending == {}


@pytest.mark.parametrize("how", ["late", "cut"])
async def test_a_write_that_fails_later_is_told_with_its_order(
    made: Ends, how: str, caplog: pytest.LogCaptureFixture
) -> None:
    """기한을 넘기거나 끊긴 적기가 뒤에 실패해도 주문 ID와 함께 한 번 적힌다."""
    submissions: Any = made.desk.tracker.submissions
    event = await made.ready(NEW, "limit", "buy")
    gate, asked, save = asyncio.Event(), asyncio.Event(), submissions._save

    async def fails(_: Any) -> None:
        asked.set()
        await gate.wait()
        raise sqlite3.OperationalError("disk I/O error")

    async def at_once(_: float) -> None:
        return None

    submissions._save, sleep = fails, submissions._sleep
    if how == "late":
        submissions._sleep = at_once
    unhandled: list[dict[str, Any]] = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _, context: unhandled.append(context))
    try:
        going = asyncio.ensure_future(made.desk.bus.publish(event))
        await asked.wait()
        if how == "cut":
            going.cancel()
        await until(
            lambda: any(isinstance(e, OrderFailedEvent) for e in made.events), "실패"
        )
        gate.set()
        await asyncio.wait({going})
        gc.collect()
        await asyncio.sleep(0)
    finally:
        gate.set()
        loop.set_exception_handler(None)
        submissions._save, submissions._sleep = save, sleep
    assert unhandled == []
    told = [r for r in caplog.records if r.getMessage().startswith("제출을 적지 못함")]
    assert [ORDER in r.getMessage() for r in told if r.exc_info] == [True]
    assert submissions._sending == {}


async def test_the_notice_of_an_unrecorded_order_says_what_was_done(
    made: Ends,
) -> None:
    said = {}
    for side in SIDES:
        event = await made.ready(NEW, "limit", side)
        with failing(made, *SAVING):
            seen = await made.publish(NEW, event)
        [note] = [e for e in seen.events if getattr(e, "title", "") == UNRECORDED]
        said[side] = (note.level, note.category, note.message.splitlines()[-1])
    assert said == {
        "buy": ("warning", "trade", "제출을 저장하지 못해 매수를 내지 않았습니다."),
        "sell": (
            "error",
            "trade",
            "제출을 저장하지 못한 채 매도를 증권사로 보냈습니다. 증권사의 주문 "
            "내역에서 확인하세요.",
        ),
    }


@pytest.mark.parametrize("name", ["suspended", "deleted", "not_ready"])
async def test_an_unrecorded_sell_still_asks_the_gates(made: Ends, name: str) -> None:
    event = await made.ready(NEW, "limit", "sell")
    await SITUATIONS[NEW][name](made)
    with failing(made, *SAVING):
        seen = await made.publish(NEW, event)
    assert (seen.sent, seen.submission) == (0, None)
    assert UNRECORDED not in seen.titles


@pytest.mark.parametrize("times", [1, 99], ids=["once", "always"])
@pytest.mark.parametrize("how", ["lost", "cut"])
async def test_an_unrecorded_sell_without_an_answer_is_written_again(
    made: Ends, how: str, times: int
) -> None:
    event = await made.ready(NEW, "limit", "sell")
    gate = made.desk.exchange.gate
    with failing(made, *SAVING, times=times) as failed:
        if how == "lost":
            await SITUATIONS[NEW]["lost"](made)
            seen = await made.publish(NEW, event)
        else:
            gate.clear()
            going = asyncio.ensure_future(made.desk.bus.publish(event))
            await until(lambda: made.desk.exchange.waiting, "증권사의 답을 기다림")
            going.cancel()
            await asyncio.wait({going})
            gate.set()
            seen = await made.seen(NEW, event, 0, going.cancelled())
    assert len(failed) == min(times, 2)
    assert (seen.submission is not None) is (times == 1)
    assert {UNKNOWN, UNRECORDED} <= set(seen.titles)


@pytest.mark.parametrize("cuts", [1, 2])
@pytest.mark.parametrize("side", SIDES)
async def test_a_cut_while_recording_waits_for_the_write_and_leaves_nothing(
    made: Ends, side: str, cuts: int
) -> None:
    event = await made.ready(NEW, "limit", side)
    before = len(made.desk.exchange.sent)
    lock = made.desk.db._write_lock
    await lock.acquire()
    try:
        going = asyncio.ensure_future(made.desk.bus.publish(event))
        await until(lambda: lock._waiters, "적기가 줄을 섬")
        for _ in range(cuts):
            going.cancel()
            await asyncio.wait({going}, timeout=0.01)
        assert not going.done()
    finally:
        lock.release()
    await asyncio.wait({going})
    seen = await made.seen(NEW, event, before, going.cancelled())
    assert (seen.sent, seen.submission, seen.cancelled) == (0, None, True)
    assert [e.error_code for e in seen.ends] == [""]
    assert seen.reserved == 0.0


# ── 추적 기록이 없는 접수 ──


@pytest.mark.parametrize("how", ["error", "taken"])
@pytest.mark.parametrize(("kind", "side"), CELLS)
async def test_an_accepted_order_without_a_record_is_told_and_keeps_its_number(
    made: Ends, kind: str, side: str, how: str, caplog: pytest.LogCaptureFixture
) -> None:
    event = await made.ready(NEW, kind, side)
    if how == "taken":
        made.desk.exchange.orders.clear()
        await made.desk.tracker.open_submitted(
            OrderSubmittedEvent(
                account_id=ACCOUNT, order_id="o2", broker_order_id=FIRST_NUMBER
            )
        )
        seen = await made.publish(NEW, event)
    else:
        with failing(made, *TRACKING):
            seen = await made.publish(NEW, event)
    assert (seen.sent, seen.tracked) == (1, "")
    assert seen.titles == [UNTRACKED]
    assert seen.reserved == (COST if side == "buy" else 0.0)
    row = seen.submission
    assert row is not None
    [submitted] = seen.ends
    assert row["broker_order_id"] == submitted.broker_order_id
    assert ("다른 주문이 쓰는 번호라" in caplog.text) is (how == "taken")
    if how == "taken":
        assert order_number_key(row["broker_order_id"]) == "1"


async def test_an_unrecorded_sell_without_a_record_is_written_with_its_number(
    made: Ends,
) -> None:
    event = await made.ready(NEW, "limit", "sell")
    with failing(made, *SAVING, times=1), failing(made, *TRACKING):
        seen = await made.publish(NEW, event)
    assert seen.submission is not None
    assert seen.submission["broker_order_id"] == seen.ends[0].broker_order_id
    assert seen.titles == [UNTRACKED, UNRECORDED]


async def test_the_same_submitted_event_again_changes_nothing(
    made: Ends, caplog: pytest.LogCaptureFixture
) -> None:
    seen = await made.publish(NEW, await made.ready(NEW))
    [submitted] = seen.ends
    before = await made.desk.tracker.get(ORDER)
    await made.desk.tracker.open_submitted(submitted)
    assert await made.desk.tracker.get(ORDER) == before
    assert committed(made.desk.path, "order_submissions") == []
    assert "다른 주문이 쓰는 번호라" not in caplog.text


# ── 지움의 실패 ──


@pytest.mark.parametrize("name", ["refused", "suspended", "deleted", "slow"])
async def test_a_row_that_could_not_be_dropped_is_dropped_at_the_next_end(
    made: Ends, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    event = await made.ready(NEW, "limit", "buy")
    with failing(made, *DROPPING):
        if name == "slow":
            seen = await _slowly(made, event, "buy")
        else:
            await SITUATIONS[NEW][name](made)
            seen = await made.publish(NEW, event)
    submissions = made.desk.tracker.submissions
    assert seen.submission is not None
    assert "끝난 제출의 행을 지우지 못함" in caplog.text
    assert list(submissions._sending) == [ORDER]
    assert submissions.unknown(ACCOUNT) == []

    again = OrderSubmissions(made.desk.db)
    await again.initialize()
    assert [s.order_id for s in again.unknown(ACCOUNT)] == [ORDER]
    await submissions.close("other", alive=False, number=None)

    assert submissions._sending == {}
    assert committed(made.desk.path, "order_submissions") == []


async def test_the_end_of_another_order_keeps_the_row_of_an_unknown_one(
    desk: Desk,
) -> None:
    """모름으로 옮긴 주문의 저장이 끝나기 앞에 다른 주문이 끝나도 그 행은 남는다."""
    store = desk.tracker.submissions
    row = Submission(
        "unknown", ACCOUNT, "b", "s", "1", "buy", "limit", 1, 1, None, "KRX", "t", "d"
    )
    assert await store.record(row)
    assert await store.record(dataclasses.replace(row, order_id="refused"))
    store.finish("unknown", alive=True, number=None)
    await store.close("refused", alive=False, number=None)
    assert [r["order_id"] for r in committed(desk.path, "order_submissions")] == [
        "unknown"
    ]


# ── 고치기 전과의 견줌 ──

BEFORE = Path(__file__).resolve().parents[1] / "fixtures/order_submission_before.json"
CHANGED = {
    "record-error": "매수는 내지 않고, 매도는 낸 뒤 알린다",
    "track-error": "시장가와 지정가도 알린다. 스톱지정가는 제목만 바뀐다",
    "track-taken": "위와 같다",
}
"""고치기 전과 다른 갈래와 그 뜻. 유형과 방향의 여섯 칸이 모두 다르다."""


async def test_only_the_named_cells_differ_from_before(made: Ends) -> None:
    before, now = json.loads(BEFORE.read_text(encoding="utf-8")), await cells(made)
    assert len(now) == 102
    assert now.keys() == before.keys()
    held = {f"{k}/buy/{name}" for k in KINDS for name in ("lost", "sent")}
    for cell in held:
        assert _bound(now[cell]) == before[cell].replace("예약: 0", "예약: 10001.5")
    changed = {cell for cell in now if now[cell] != before[cell]} - held
    assert changed == {f"{k}/{s}/{name}" for k, s in CELLS for name in CHANGED}
    for cell in changed:
        if "/buy/record-error" not in cell:
            assert _unnoticed(now[cell]) == _unnoticed(before[cell]), cell
            assert now[cell].count("NotificationEvent") == 1, cell


def _bound(text: str) -> str:
    """접수 여부를 모르는 매수의 알림에 는 줄을 뺀 글(#3945)."""
    return text.replace(r"이 주문의 예약은 끝이 정해질 때까지 묶입니다.\n", "")


def _unnoticed(text: str) -> list[str]:
    """알림을 뺀 글."""
    return [x for x in text.splitlines() if not x.startswith("NotificationEvent")]


# ── 정지의 취소의 차례와 늦음 ──


async def test_a_write_waits_for_another_process_this_long(desk: Desk) -> None:
    [row] = await desk.db.execute_fetch_all("PRAGMA busy_timeout")
    assert list(row.values()) == [5000]


ROUNDS = {
    "idle": [1, 4, 7],
    "prepare": [3, 6, 9],
    "gate": [3, 6, 9],
    "sent": [3, 6, 9],
    "refused": [1, 4, 7],
    "tracking": [1, 4, 7],
}
"""고치기 전의 코드에서 센, 아는 주문의 취소마다 그 앞에 남이 쓰기 잠금을 쥔 회차."""
SOONER = {"sent": 1}
"""보내는 중에 끊긴 주문은 실패의 처리가 저장하지 않아 그만큼 덜 기다린다(#3945)."""
WRITES = {
    "idle": ([1, 4, 7], 0),
    "prepare": ([4, 7, 10], 2),
    "gate": ([4, 7, 10], 1),
    "sent": ([4, 7, 10], 0),
    "refused": ([2, 5, 8], 1),
    "tracking": ([2, 5, 8], 0),
}
"""고치기 전의 코드에서 센 취소마다의 앞의 쓰기의 수와, 새 주문 하나에 느는 수."""
CROWDED = {
    ("stop", ()): [6, 9, 12],
    ("stop", (BOT,)): [10, 14, 17],
    ("stop", (OTHER,)): [8, 11, 14],
    ("stop", (BOT, OTHER)): [12, 16, 19],
    ("suspend", ()): [6, 9, 12],
    ("suspend", (BOT,)): [10, 14, 17],
    ("suspend", (OTHER,)): [11, 15, 18],
    ("suspend", (BOT, OTHER)): [15, 20, 23],
}
"""스텝의 주문 하나에 그 봇들의 주문이 함께 적기에 있을 때의 취소마다의 앞의 쓰기."""


@pytest.mark.parametrize("how", STOPS)
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("stage", STAGES)
async def test_a_stop_waits_for_no_more_turns_of_another_writer(
    desk: Desk, how: str, stage: str, side: str
) -> None:
    """남이 잠금을 오래 쥐는 DB에서 회차가 같다. 한 회차에 쓰기 여럿이 지난다."""
    less = SOONER.get(stage, 0)
    assert await rounds(desk, how, stage, side) == [n - less for n in ROUNDS[stage]]


@pytest.mark.parametrize("how", STOPS)
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("stage", STAGES)
async def test_one_new_order_adds_these_writes_before_the_cancels(
    desk: Desk, how: str, stage: str, side: str
) -> None:
    """새 주문이 하나면 그 적기와 지움만큼 늦다. 여럿이면 아래처럼 더해진다."""
    before, more = WRITES[stage]
    more -= SOONER.get(stage, 0)
    now = await rounds(desk, how, stage, side, writes=True)
    assert now == [count + more for count in before]


@pytest.mark.parametrize(("how", "bots"), list(CROWDED))
async def test_every_order_being_recorded_adds_to_the_wait_of_the_cancels(
    desk: Desk, how: str, bots: tuple[str, ...]
) -> None:
    """적는 중인 새 주문마다 더해지고, 멈추지 않는 다른 봇의 것도 센다. 상한이 없다."""
    assert await crowded(desk, how, bots) == CROWDED[how, bots]
    alone = CROWDED[how, ()]
    assert all(n > a for n, a in zip(CROWDED[how, bots], alone, strict=True)) is (
        bots != ()
    )
