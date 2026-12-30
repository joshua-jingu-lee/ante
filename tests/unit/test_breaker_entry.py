"""열린 차단기가 매도와 취소를 막는 것은 주문의 길이 방금 실패했을 때뿐이다 (#4010).

스펙 broker-adapter 10의 「매도와 취소의 입구」의 짝이다. 표는 ``_breaker_entry.py``
이고 고치기 전의 소스에서 뜬 것과 나란히 견준다.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable
from typing import Any

import aiohttp
import pytest

from ante.broker.exceptions import (
    AuthenticationError,
    BrokerError,
    CircuitOpenError,
)
from tests.conftest import ManualClock
from tests.unit._breaker_entry import (
    ANSWERS,
    BEFORE,
    BUSY,
    CALLS,
    CANCEL,
    DOWN,
    GONE,
    LATE,
    LIMITED,
    NEXT,
    OK,
    OPENED,
    PASSING,
    PRIORS,
    RECOVERY,
    SELL,
    SELL_STOP,
    TOKEN,
    TOKEN_LATER,
    Cell,
    Line,
    Told,
    table,
    unpack,
)
from tests.unit._kis_wire import ACCEPTED


def _before_the_cell(cell: Cell) -> Told:
    told = Told()
    for step in PRIORS[cell.prior]:
        if isinstance(step, float):
            told.now += step
        else:
            told.see(*step, passed=False)
    told.now += cell.wait
    return told


def _sends(kind: str, answer: str) -> int:
    """지나간 요청이 나가는 수. 취소는 한 번이고, 매도는 다시 보낼 거부면 상한까지다."""
    if answer in (TOKEN, TOKEN_LATER):
        return 0
    again = answer in (BUSY, LIMITED) or (answer == GONE and kind == SELL)
    return 4 if again and kind in (SELL, SELL_STOP) else 1


async def test_only_the_sells_and_cancels_that_pass_differ_from_before() -> None:
    """앞의 실패와 때와 요청과 답의 곱에서, 표가 지나가게 한 칸만 고치기 전과 다르다."""
    logging.disable(logging.CRITICAL)
    try:
        now = await table()
    finally:
        logging.disable(logging.NOTSET)
    before = unpack(BEFORE.read_text(encoding="utf-8"))
    assert now.keys() == before.keys()
    passed: Counter[str] = Counter()
    kept: Counter[str] = Counter()
    for cell, (ends, turns) in now.items():
        was_ends, was_turns = before[cell]
        assert turns == was_turns, cell
        told = _before_the_cell(cell)
        for kind, was, after in zip((cell.kind, *NEXT), was_ends, ends, strict=True):
            shown = f"{cell} {kind}: {was} → {after}"
            assert after[4:] == was[4:], shown
            shut = was[3].startswith(OPENED)
            passes = shut and kind in PASSING and not told.lately
            if passes:
                closed = before[Cell("없음", 0.0, kind, cell.answer)][0][0]
                assert after[:4] == [_sends(kind, cell.answer), *closed[1:4]], shown
                passed[kind] += 1
            else:
                assert after == was, shown
                if shut and kind in PASSING:
                    kept[kind] += 1
            if not shut or passes:
                told.see(kind, cell.answer, passed=passes)
    assert set(passed) == set(kept) == set(PASSING)
    alone = [c for c in now if c.prior == "조회만" and c.kind in PASSING]
    shut = [c for c in alone if c.wait < RECOVERY]
    assert [_kept(before[c]) for c in shut] == [True] * len(shut)
    assert not any(_kept(now[c]) for c in alone), "조회만 실패해 막힌 매도와 취소"


def _kept(found: list[Any]) -> bool:
    return bool(found[0][0][3].startswith(OPENED))


def _opened(manual: ManualClock) -> Line:
    """조회의 실패만으로 차단기가 열린 어댑터."""
    line = Line(manual)
    while line.made.circuit_breaker._state != "open":
        line.made.circuit_breaker.record_failure()
    return line


@pytest.mark.parametrize("kind", PASSING)
@pytest.mark.parametrize("answer", [OK, DOWN, LATE, BUSY, GONE])
async def test_what_passed_is_not_counted_after_the_breaker_half_opens(
    manual_clock: ManualClock, kind: str, answer: str
) -> None:
    """지나감은 입구에서 정한다. 답이 오기 전에 반쯤 열려도 그 답은 시험이 아니다."""
    line = _opened(manual_clock)
    breaker, given = line.made.circuit_breaker, ANSWERS[answer]

    def late() -> Any:
        if breaker._state == "open":
            manual_clock.advance(RECOVERY)
            assert breaker.state == "half_open"
        return given()

    line.wire.script = [late]
    before = (breaker.failure_count, breaker._last_failure_time)
    try:
        await CALLS[kind](line.made)
    except BrokerError:
        assert answer != OK
    assert line.wire.sent
    after = (breaker.failure_count, breaker._last_failure_time)
    assert (breaker._state, after) == ("half_open", before)


@pytest.mark.parametrize("place", ["_ensure_authenticated", "_rate_limit_wait"])
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError,
        RuntimeError,
        AttributeError,
        lambda: AuthenticationError("fake"),
        aiohttp.ClientError,
        asyncio.CancelledError,
    ],
)
async def test_any_failure_before_sending_is_told_and_a_cut_is_not(
    manual_clock: ManualClock, place: str, error: Callable[[], BaseException]
) -> None:
    """보내기 전의 실패는 종류와 상관없이 때를 적는다. 끊긴 것은 실패가 아니다."""
    line = _opened(manual_clock)
    fine = getattr(line.made, place)

    async def fails() -> None:
        raise error()

    setattr(line.made, place, fails)
    raised = error()
    with pytest.raises(type(raised)):
        await line.made.cancel_order("777")
    setattr(line.made, place, fine)
    assert line.wire.sent == []
    if isinstance(raised, asyncio.CancelledError):
        assert await line.made.cancel_order("777")
        return
    with pytest.raises(CircuitOpenError):
        await line.made.cancel_order("777")
    manual_clock.advance(RECOVERY - 0.1)
    with pytest.raises(CircuitOpenError):
        await line.made.cancel_order("777")


async def test_a_late_success_forgets_a_failure_of_another_line(
    manual_clock: ManualClock,
) -> None:
    """지나간 취소가 답을 기다리는 사이에 다른 취소가 실패해도, 성공이 때를 지운다."""
    line = _opened(manual_clock)
    held, reached = asyncio.Event(), asyncio.Event()

    class Slow:
        async def __aenter__(self) -> Any:
            reached.set()
            await held.wait()
            return ACCEPTED()

        async def __aexit__(self, *_: object) -> None:
            return None

    post = line.wire.post
    line.wire.post = lambda *_, **__: Slow()  # type: ignore[assignment, method-assign]
    first = asyncio.ensure_future(line.made.cancel_order("777"))
    try:
        await asyncio.wait_for(reached.wait(), 5)
        line.wire.post = post  # type: ignore[method-assign]
        assert (await line.send(CANCEL, LATE))[0] == 1
        assert (await line.send(CANCEL, OK))[3].startswith(OPENED)
        held.set()
        assert await asyncio.wait_for(first, 5)
        assert (await line.send(CANCEL, OK))[:2] == [1, ""]
    finally:
        held.set()
        await asyncio.gather(first, return_exceptions=True)
