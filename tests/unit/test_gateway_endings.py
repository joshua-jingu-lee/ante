"""게이트웨이의 처리기가 받은 요청은 정해진 끝 하나로 끝난다 (#3905).

갈래마다(``_ending_rig.SITUATIONS``) 처리기가 부르는 호출을 처음부터 끝까지 세고, 호출
하나하나에서 예외와 취소를 낸다. 실제로 기다리는 자리마다 그 태스크를 취소하기도 한다.
칸마다 끝 이벤트의 수, 증권사로 나간 요청, 추적과 예약, 전략의 통보를 본다.

끝이 난 뒤에 끊긴 칸은 끝의 수만 본다. 그 발행의 뒤의 구독자는 받지 못할 수 있고
다시 내지 않는다. ``refuse`` 가 부르는 호출에는 이미 난 예외가 있으므로 넣지 않고,
그 둘째 예외의 칸은 ``test_an_end_that_cannot_be_made_is_logged`` 가 따로 본다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ante.gateway.gateway as gateway_module
from ante.account.models import TradingMode
from ante.core.notice_interval import NoticeInterval
from ante.eventbus.events import OrderFailedEvent, OrderSubmittedEvent
from tests.unit._async_test_utils import until
from tests.unit._ending_rig import (
    CANCEL,
    COST,
    DONE,
    KINDS,
    LANES,
    MODIFY,
    NEW,
    ORDER,
    REFUSED,
    SIDES,
    SITUATIONS,
    Ends,
    InjectedError,
    Seen,
    ends,
)
from tests.unit._readiness_gate_helpers import ready_registry
from tests.unit._stop_limit_rig import ACCOUNT, BOT, LOST, UNKNOWN, within

NOT_SENT = "증권사로 보내기 전에 처리가 취소되었습니다(봇 정지·서버 종료 등)"
CUT_CANCEL = (
    "취소 요청의 처리가 도중에 끊겼습니다(봇 정지·서버 종료 등) — 취소됐을 수도, "
    "아닐 수도 있습니다. 열린 주문을 확인하세요"
)
CUT_MODIFY = "modify_interrupted"
NOT_CANCELLED = "주문 취소 실패"
SHAPES = ("none", "number", "text", "object")


@dataclass
class Fault:
    """예외나 취소 하나를 넣은 칸."""

    where: str
    told: int = -1
    sent: int = 0
    placing: bool = False
    seen: Any = None

    @property
    def label(self) -> str:
        kinds = [type(e).__name__ for e in self.seen.ends]
        return f"{self.where}: 끝 {kinds}, 취소 {self.seen.cancelled}"


@pytest.fixture
async def made(tmp_path: Path) -> AsyncIterator[Ends]:
    async with ends(tmp_path / "ledger.db") as opened:
        yield opened


def _so_far(made: Ends, lane: str, fault: Fault) -> None:
    """넣는 그 순간의 끝의 수와 나간 요청의 수를 적는다."""
    if fault.told < 0:
        kinds = (REFUSED[lane], DONE[lane])
        fault.told = sum(isinstance(e, kinds) for e in made.events)
        fault.sent = len(made.desk.exchange.sent)
        fault.placing = any("self._place(" in site.call for site in made.marks.path())


async def _calls(
    made: Ends, lane: str, kind: str, side: str, name: str, error: type[BaseException]
) -> list[Fault]:
    """그 갈래의 호출마다 ``error`` 를 하나씩 낸 칸들."""

    async def once(turn: int | None) -> Seen:
        event = await made.ready(lane, kind, side)
        await SITUATIONS[lane][name](made)
        made.desk.exchange.sent.clear()
        with made.marks.raising(turn, error=error):
            return await made.publish(lane, event)

    await once(None)
    path, aside = made.marks.path(), set(made.marks.aside)
    refusing = next(
        (n for n, site in enumerate(path) if site.function.startswith("_refuse_")),
        len(path),
    )
    found = []
    for turn in range(refusing):
        if turn in aside:
            continue
        fault = Fault(f"{lane}/{kind}/{side}/{name} {path[turn]}")
        made.marks.on_fire = lambda f=fault: _so_far(made, lane, f)
        fault.seen = await once(turn)
        assert made.marks.fired, fault.where
        found.append(fault)
    assert found
    return found


async def _waits(
    made: Ends, lane: str, kind: str, side: str, name: str, *more: int
) -> list[Fault]:
    """그 갈래가 실제로 기다리는 자리마다(``more`` 만큼 뒤에서도) 취소한 칸들."""

    async def once(*turns: int) -> Seen:
        event = await made.ready(lane, kind, side)
        await SITUATIONS[lane][name](made)
        made.desk.exchange.sent.clear()
        with made.cuts.cutting(*turns):
            return await made.publish(lane, event)

    await once()
    found = []
    for turn in range(1, made.cuts.count + 1):
        fault = Fault(f"{lane}/{kind}/{side}/{name} 기다림 {turn}")

        def at(count: int, f: Fault = fault, chosen: int = turn) -> None:
            if count == chosen:
                _so_far(made, lane, f)

        made.cuts.on_wait = at
        fault.seen = await once(turn, *(turn + n for n in more))
        found.append(fault)
    made.cuts.on_wait = lambda _: None
    return found


def _wrong(found: list[Fault], *, cut: bool) -> list[str]:
    """끝이 하나가 아니거나, 취소가 올라가지 않은 칸."""
    return [
        fault.label
        for fault in found
        if len(fault.seen.ends) != 1 or fault.seen.cancelled is not cut
    ]


def _cells(lanes: tuple[str, ...] = LANES) -> list[Any]:
    return [
        pytest.param(lane, kind, side, id=f"{lane}-{kind}-{side}")
        for lane in lanes
        for kind in (KINDS if lane == NEW else ("limit", "stop_limit"))
        for side in SIDES
        if not (lane == MODIFY and kind == "stop_limit")
    ]


# ── 주입의 표 ──


@pytest.mark.parametrize(("lane", "kind", "side"), _cells())
async def test_an_exception_at_any_call_ends_the_request_once(
    made: Ends, lane: str, kind: str, side: str
) -> None:
    made.mark()
    found = [
        fault
        for name in SITUATIONS[lane]
        for fault in await _calls(made, lane, kind, side, name, InjectedError)
    ]
    assert _wrong(found, cut=False) == []
    early = [f for f in found if f.told == 0 and f.seen.refusals]
    assert early
    for fault in early:
        [end], seen = fault.seen.refusals, fault.seen
        if lane == NEW:
            _assert_reserved(fault, side)
            if fault.sent and not _raised_by_the_broker(fault):
                assert end.error_code == "order_outcome_unknown", fault.label
                assert UNKNOWN in seen.titles, fault.label
        else:
            assert seen.reserved == (COST if side == "buy" else 0.0), fault.label
            assert seen.tracked in ("open", "partially_filled", ""), fault.label
        assert seen.statuses[-1:] == [_status(lane)], fault.label


def _assert_reserved(fault: Fault, side: str) -> None:
    """제출의 기록이 남은 매수의 예약만 남는다(#3945)."""
    held = COST if side == "buy" and fault.seen.submission is not None else 0.0
    assert fault.seen.reserved == held, fault.label


def _raised_by_the_broker(fault: Fault) -> bool:
    """증권사가 이미 거부한 답의 뒤처리에서 난 예외이다(코드는 그 답의 것이다)."""
    return any(f"/{name} " in fault.where for name in ("refused", "lost"))


def _status(lane: str) -> str:
    return {NEW: "failed", CANCEL: "cancel_failed", MODIFY: "modify_rejected"}[lane]


@pytest.mark.parametrize("how", ["calls", "waits"])
@pytest.mark.parametrize(("lane", "kind", "side"), _cells())
async def test_a_cut_at_any_place_ends_the_request_once(
    made: Ends, lane: str, kind: str, side: str, how: str
) -> None:
    found = []
    if how == "calls":
        made.mark()
    for name in SITUATIONS[lane]:
        if how == "calls":
            found += await _calls(made, lane, kind, side, name, asyncio.CancelledError)
        else:
            found += await _waits(made, lane, kind, side, name)
    assert _wrong(found, cut=True) == []
    early = [f for f in found if f.told == 0]
    assert early
    for fault in early:
        [end] = fault.seen.refusals
        assert fault.seen.statuses[-1:] == [_status(lane)], fault.label
        _assert_cut(fault, end, lane, kind, side)


def _assert_cut(fault: Fault, end: Any, lane: str, kind: str, side: str) -> None:
    """끝을 내기 전에 끊긴 요청의 끝의 내용.

    제출의 도우미를 부른 뒤에는 증권사에 닿기 앞이어도 접수 여부 미상일 수 있다.
    """
    seen: Seen = fault.seen
    if lane == NEW:
        assert seen.tracked in ("", "failed"), fault.label
        _assert_reserved(fault, side)
        assert seen.rows == ["failed"], fault.label
        if fault.sent or (fault.placing and end.error_code):
            assert end.error_code == "order_outcome_unknown", fault.label
            assert UNKNOWN in seen.titles and LOST not in seen.titles, fault.label
        else:
            assert (end.error_code, end.error_message) == ("", NOT_SENT), fault.label
            assert UNKNOWN not in seen.titles, fault.label
            assert (LOST in seen.titles) is (kind == "stop_limit"), fault.label
        return
    assert seen.tracked in ("open", "partially_filled", ""), fault.label
    assert seen.reserved == (COST if side == "buy" else 0.0), fault.label
    if lane == CANCEL:
        assert end.error_message == CUT_CANCEL, fault.label
        assert seen.titles == [NOT_CANCELLED], fault.label
    else:
        assert end.reason == CUT_MODIFY, fault.label


@pytest.mark.parametrize(("lane", "kind", "side"), _cells())
@pytest.mark.parametrize("gap", [1, 2])
async def test_a_second_cut_does_not_add_or_lose_the_end(
    made: Ends, lane: str, kind: str, side: str, gap: int
) -> None:
    """끝을 내는 도중에 다시 끊겨도 끝은 하나이고 취소가 올라간다."""
    found = [
        fault
        for name in ("ok", "lost")
        for fault in await _waits(made, lane, kind, side, name, gap)
    ]
    assert _wrong(found, cut=True) == []


async def test_nothing_is_left_after_a_second_cut_and_a_stop(made: Ends) -> None:
    """실패의 처리의 도중에 다시 끊겨도 정지의 회수 뒤에 남은 예약이 없다."""
    for gap in range(1, 6):
        event = await made.ready(NEW)
        await SITUATIONS[NEW]["refused"](made)
        with made.cuts.cutting(1, 1 + gap):
            seen = await made.publish(NEW, event)
        assert len(seen.ends) == 1
        assert seen.tracked == ""
        await made.desk.treasury.reclaim_bot_reservations(BOT)
        assert made.desk.reserved() == {}


@pytest.mark.parametrize("lane", LANES)
async def test_a_cut_while_an_exception_is_ended_goes_up(
    made: Ends, monkeypatch: pytest.MonkeyPatch, lane: str
) -> None:
    """뜻밖의 예외를 끝내는 도중에 온 취소는 끝 하나를 남기고 다시 올라온다."""

    async def early(_: Any) -> Any:
        raise InjectedError("앞의 조회")

    def broken(*_: Any) -> Any:
        raise InjectedError("조회를 감싸는 자리")

    async def once(turn: int) -> Seen:
        event = await made.ready(lane)
        with monkeypatch.context() as patch:
            if lane == NEW:
                patch.setattr(made.gateway, "_skips_broker_submit", early)
            elif lane == CANCEL:
                patch.setattr(gateway_module, "_logging_failure", broken)
            else:
                patch.setattr(made._tracker, "get", early)
            with made.cuts.cutting(turn):
                task = asyncio.ensure_future(made.desk.bus.publish(event))
                made.events.clear()
                await asyncio.wait({task}, timeout=10.0)
        assert task.done()
        return await made.seen(lane, event, 0, task.cancelled())

    async def slow(_: Any) -> None:
        await asyncio.sleep(0)

    made.desk.bus.subscribe(REFUSED[lane], slow, priority=90)
    seen = await once(0)
    assert (len(seen.refusals), len(seen.ends), seen.cancelled) == (1, 1, False)
    waits = made.cuts.count
    assert waits
    for turn in range(1, waits + 1):
        seen = await once(turn)
        assert (len(seen.ends), seen.cancelled) == (1, True), turn


@pytest.mark.parametrize("first", ["broker", "cut", "early"])
@pytest.mark.parametrize("lane", LANES)
async def test_an_end_that_cannot_be_made_is_logged(
    made: Ends,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    lane: str,
    first: str,
) -> None:
    """실패의 끝을 만드는 자리까지 예외를 내면 끝이 없다(스펙의 알려진 한계).

    예외는 처리기의 밖으로 나가지 않고 취소는 올라간다. 고치기 전에도 끝이 없었다.
    """

    def broken(**_: Any) -> None:
        raise InjectedError("끝을 만들지 못함")

    async def early(_: Any) -> Any:
        raise InjectedError("앞의 조회")

    event = await made.ready(lane)
    if first == "broker":
        await SITUATIONS[lane]["lost"](made)
    elif first == "early" and lane == NEW:
        monkeypatch.setattr(made.gateway, "_skips_broker_submit", early)
    elif first == "early":
        made.gateway._order_tracker = SimpleNamespace(get=early)
    monkeypatch.setattr(gateway_module, REFUSED[lane].__name__, broken)
    with made.cuts.cutting(*((1,) if first == "cut" else ())):
        seen = await made.publish(lane, event)
    assert (seen.ends, seen.statuses) == ([], [])
    assert seen.cancelled is (first == "cut")
    assert caplog.text.count("요청을 끝내지 못함") == 1
    assert seen.reserved == COST
    if lane == NEW:
        await made.desk.treasury.reclaim_bot_reservations(BOT)
        assert made.desk.reserved() == ({ORDER: COST} if first == "broker" else {})


type Left = tuple[int, bool, str]
"""(끝의 수, 매수의 예약이 남았는가, 추적의 상태)."""

UNSENT_ENDS: dict[tuple[str, str, str], tuple[Left, Left, Left]] = {
    (NEW, "ok", "before"): ((1, False, ""), (0, True, ""), (0, True, "")),
    (NEW, "ok", "after"): (
        (2, False, "failed"),
        (2, False, "failed"),
        (1, True, "open"),
    ),
    (NEW, "lost", "before"): ((0, True, ""), (0, True, ""), (0, True, "")),
    (NEW, "lost", "after"): ((1, False, ""), (1, False, ""), (1, True, "")),
    (CANCEL, "ok", "before"): ((1, True, "open"), (0, True, "open"), (0, True, "open")),
    (CANCEL, "ok", "after"): (
        (2, False, "cancelled"),
        (2, False, "cancelled"),
        (1, False, "cancelled"),
    ),
    (CANCEL, "lost", "before"): ((0, True, "open"),) * 3,
    (CANCEL, "lost", "after"): ((1, True, "open"),) * 3,
    (MODIFY, "ok", "before"): ((0, True, "open"),) * 3,
    (MODIFY, "ok", "after"): ((1, True, "open"),) * 3,
    (MODIFY, "lost", "before"): ((0, True, "open"),) * 3,
    (MODIFY, "lost", "after"): ((1, True, "open"),) * 3,
}
"""끝의 발행이 버스에 닿기 앞(before)이나 뒤(after)에 예외를 낸 칸.

값은 고치기 전의 (한 번만, 늘)과 지금(둘이 같다)이다.
"""
ACCEPTED_BUT_UNTOLD = {(NEW, "ok", "before"), (CANCEL, "ok", "before")}
"""끝이 1에서 0으로 준 칸. 전의 끝은 증권사가 받아들인 일을 알리는 틀린 실패였다."""


def test_only_the_named_cells_lost_an_end() -> None:
    lost = {
        cell
        for cell, (once, always, now) in UNSENT_ENDS.items()
        if now[0] < min(1, max(once[0], always[0]))
    }
    assert lost == ACCEPTED_BUT_UNTOLD


@pytest.mark.parametrize("always", [False, True], ids=["once", "always"])
@pytest.mark.parametrize(("lane", "name", "when"), list(UNSENT_ENDS))
async def test_an_end_the_bus_did_not_take_is_logged_and_not_told_again(
    made: Ends,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    lane: str,
    name: str,
    when: str,
    always: bool,
) -> None:
    """실제의 버스는 구독자의 예외를 올리지 않으므로 발행을 바꿔 낸다."""
    event = await made.ready(lane)
    await SITUATIONS[lane][name](made)
    real, failed = made.desk.bus.publish, []

    async def publish(given: Any) -> None:
        if isinstance(given, (DONE[lane], REFUSED[lane])) and (always or not failed):
            failed.append(given)
            if when == "after":
                await real(given)
            raise InjectedError("끝의 발행")
        await real(given)

    monkeypatch.setattr(made.desk.bus, "publish", publish)
    seen = await made.publish(lane, event)
    assert len(failed) == 1
    assert not seen.cancelled
    now = UNSENT_ENDS[lane, name, when][-1]
    assert (len(seen.ends), seen.reserved == COST, seen.tracked) == now
    assert caplog.text.count("요청을 끝내지 못함") == 1


# ── 취소의 앞의 조회 ──


@contextmanager
def _failing_lookups(made: Ends, *numbers: int) -> Iterator[list[int]]:
    """추적기의 ``numbers`` 번째 조회가 예외를 낸다."""
    tracker, asked = made._tracker, [0]
    read = tracker.get

    async def get(order_id: str) -> Any:
        asked[0] += 1
        if asked[0] in numbers:
            raise InjectedError("조회의 실패")
        return await read(order_id)

    tracker.get = get
    try:
        yield asked
    finally:
        tracker.get = read


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("kind", ["limit", "stop_limit"])
async def test_a_failed_lookup_of_the_shown_values_does_not_stop_the_cancel(
    made: Ends, kind: str, side: str
) -> None:
    event = await made.ready(CANCEL, kind, side)
    with _failing_lookups(made, 1):
        seen = await made.publish(CANCEL, event)
    [end] = seen.ends
    assert (seen.statuses, seen.sent) == (["cancelled"], 1)
    assert (end.symbol, end.side, end.exchange) == ("", "", "KRX")
    assert (seen.tracked, seen.reserved) == ("cancelled", 0.0)


async def test_a_past_day_is_still_asked_after_a_failed_lookup(made: Ends) -> None:
    event = await made.ready(CANCEL)
    await SITUATIONS[CANCEL]["past_day"](made)
    with _failing_lookups(made, 1):
        seen = await made.publish(CANCEL, event)
    [end] = seen.refusals
    assert "지난 날의 주문이라" in end.error_message
    assert seen.sent == 0


async def test_a_record_never_read_ends_the_cancel_and_the_modify(made: Ends) -> None:
    for lane, numbers in ((CANCEL, (1, 2)), (MODIFY, (1,))):
        event = await made.ready(lane)
        with _failing_lookups(made, *numbers):
            seen = await made.publish(lane, event)
        [end] = seen.refusals
        text = end.error_message if lane == CANCEL else end.reason
        assert (text, seen.sent) == ("조회의 실패", 0)
        assert (seen.tracked, seen.reserved) == ("open", COST)


# ── 답의 꼴 ──


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "answer", [None, "", "  ", 7, object(), ["1"]], ids=lambda a: type(a).__name__
)
async def test_an_order_answered_without_a_number_is_unknown(
    made: Ends, answer: Any, kind: str
) -> None:
    held: list[list[str]] = []
    made.desk.bus.subscribe(
        OrderFailedEvent, lambda _: held.append(made.gateway.pending_submits(BOT)), 7
    )
    event = await made.ready(NEW, kind)
    made.answers("place_order", answer)
    seen = await made.publish(NEW, event)
    [end] = seen.refusals
    assert end.error_code == "order_outcome_unknown"
    assert end.error_message
    assert seen.titles == [UNKNOWN]
    assert held == [[ORDER]]
    assert seen.pending == []


@pytest.mark.parametrize("answer", [None, 1, "Y", object()], ids=SHAPES)
@pytest.mark.parametrize("lane", [CANCEL, MODIFY])
async def test_only_its_own_answer_is_a_success(
    made: Ends, lane: str, answer: Any
) -> None:
    """취소는 참만, 정정은 주문번호의 글만 성공이다(#3946)."""
    event = await made.ready(lane)
    made.answers(f"{lane}_order", answer)
    seen = await made.publish(lane, event)
    if lane == MODIFY and answer == "Y":
        assert [type(e) for e in seen.ends] == [DONE[lane]]
        return
    assert len(seen.refusals) == len(seen.ends) == 1
    assert (seen.tracked, seen.reserved) == ("open", COST)


# ── 막힌 두 번째 끝 ──


@pytest.mark.parametrize("kind", KINDS)
async def test_a_failure_after_the_submitted_event_adds_nothing(
    made: Ends, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    async def boom(_: Any) -> None:
        raise InjectedError("추적의 확인")

    monkeypatch.setattr(made.gateway, "_check_tracked", boom)
    submits: list[Any] = []

    def _told(_: Any) -> None:
        submits.extend(made.gateway._submits)

    made.desk.bus.subscribe(OrderSubmittedEvent, _told, 7)
    seen = await made.publish(NEW, await made.ready(NEW, kind))
    assert [type(e) for e in seen.ends] == [OrderSubmittedEvent]
    assert [submit.told for submit in submits] == seen.ends
    assert seen.titles == []
    assert (seen.tracked, seen.reserved, seen.pending) == ("open", COST, [])


@pytest.mark.parametrize("kind", KINDS)
async def test_an_order_cut_at_the_broker_is_pending_until_its_failure_is_handled(
    made: Ends, kind: str
) -> None:
    """증권사의 답을 기다리다 끊긴 주문은 실패의 처리가 끝날 때까지 제출 중이다."""
    held: list[list[str]] = []
    made.desk.bus.subscribe(
        OrderFailedEvent, lambda _: held.append(made.gateway.pending_submits(BOT)), 7
    )
    event = await made.ready(NEW, kind)
    made.desk.exchange.gate.clear()
    task = asyncio.ensure_future(made.publish(NEW, event))
    try:
        await until(lambda: made.desk.exchange.waiting == 1, "증권사의 답을 기다림")
        assert made.gateway.pending_submits(BOT) == [ORDER]
        [publishing] = [
            t for t in asyncio.all_tasks() if "EventBus.publish" in repr(t.get_coro())
        ]
        publishing.cancel()
        seen = await within(task)
    finally:
        made.desk.exchange.gate.set()
    [end] = seen.refusals
    assert end.error_code == "order_outcome_unknown"
    assert (held, seen.pending, seen.cancelled) == ([[ORDER]], [], True)


@pytest.mark.parametrize("side", SIDES)
async def test_an_unforeseen_failure_does_not_hide_the_next_one(
    made: Ends, monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    """처리의 앞의 예외로 끝난 스톱지정가의 알림이 코드 없는 뒤의 실패를 막지 않는다."""
    told = NoticeInterval()

    async def early(_: Any) -> bool:
        raise InjectedError("앞의 조회")

    titles = []
    for name in ("early", "early", "tripped", "tripped"):
        event = await made.ready(NEW, "stop_limit", side)
        made.gateway._stop_failures_told = told
        with monkeypatch.context() as patch:
            if name == "early":
                patch.setattr(made.gateway, "_skips_broker_submit", early)
            else:
                await SITUATIONS[NEW][name](made)
            seen = await made.publish(NEW, event)
        assert [end.error_code for end in seen.refusals] == [""]
        titles.append(seen.titles)
    assert titles == [[LOST], [], [LOST], []]


@pytest.mark.parametrize("kind", ["market", "limit"])
async def test_a_cut_order_without_a_notice_takes_no_interval(
    made: Ends, kind: str
) -> None:
    event = await made.ready(NEW, kind)
    with made.cuts.cutting(1):
        seen = await made.publish(NEW, event)
    assert (len(seen.refusals), seen.titles) == (1, [])
    assert len(made.gateway._stop_failures_told) == 0


# ── 놓는 요청과 남이 맡은 요청 ──


@pytest.mark.parametrize(
    ("lane", "marker"), [(NEW, "_virtual_handled"), (MODIFY, "_consumed")]
)
async def test_a_request_of_another_is_left(made: Ends, lane: str, marker: str) -> None:
    event = await made.ready(lane)
    object.__setattr__(event, marker, True)
    seen = await made.publish(lane, event)
    assert (seen.ends, seen.titles, seen.sent) == ([], [], 0)


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("kind", KINDS)
async def test_an_unmarked_order_of_a_virtual_account_ends_as_a_failure(
    made: Ends, kind: str, side: str
) -> None:
    """가상 실행기에 등록되지 않은 봇의 주문이다. 실제 실행기도 버스에 붙어 있다."""
    event = await made.ready(NEW, kind, side)
    made.accounts.over = {"trading_mode": TradingMode.VIRTUAL}
    seen = await made.publish(NEW, event)
    [end] = seen.refusals
    assert (end.error_message, end.error_code) == ("virtual_order_not_handled", "")
    assert (seen.sent, seen.reserved, seen.rows) == (0, 0.0, ["failed"])
    assert seen.titles == []
    assert len(made.gateway._stop_failures_told) == 0


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize("virtual", [True, False])
@pytest.mark.parametrize("first", ["executor", "gateway"])
async def test_one_handler_ends_each_order(
    made: Ends, registered: bool, virtual: bool, first: str
) -> None:
    """두 처리기가 함께 붙은 버스에서 구독을 넣은 차례와 무관하게 끝이 하나다."""
    desk, bus = made.desk, made.desk.bus
    if registered:
        desk.virtual.register_bot(BOT)
    event = await made.ready(NEW)
    if virtual:
        made.accounts.over = {"trading_mode": TradingMode.VIRTUAL}
    desk.virtual._account_service = made.accounts
    desk.virtual._runtime_readiness = ready_registry(
        ACCOUNT, trading_mode=TradingMode.VIRTUAL
    )
    handler = desk.virtual._on_order_approved
    bus.unsubscribe(type(event), handler)
    desk.virtual.subscribe()
    if first == "executor":
        made._subscribe()
    seen = await made.publish(NEW, event)
    fills = [e for e in seen.events if type(e).__name__ == "OrderFilledEvent"]
    names = [type(e).__name__ for e in (*seen.ends, *fills)]
    if not virtual:
        assert (names, seen.sent) == (["OrderSubmittedEvent"], 1)
    elif registered:
        assert (names, seen.sent) == (["OrderFilledEvent"], 0)
    else:
        assert (names, seen.sent) == (["OrderFailedEvent"], 0)
