"""답의 임의의 열에서 거부는 차단기에 없는 것과 같다 (#3951, 스펙 10).

열린 차단기를 지나간 매도와 취소도 차단기에 없는 것과 같다 (#4010).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime

from hypothesis import given
from hypothesis import strategies as st

from ante.broker.exceptions import BrokerError
from ante.core import clock
from tests.conftest import ManualClock
from tests.unit._breaker_entry import (
    ANSWERS,
    DOWN,
    GAP,
    OK,
    OPENED,
    PASSING,
    QUERY,
    RECOVERY,
    Line,
    Told,
)
from tests.unit._breaker_entry import CALLS as KINDS
from tests.unit._breaker_matrix import CALLS, AnyWire, answers, ready

SHAPES = answers()
REFUSED = [
    "200/one/ZZZZ0001",
    "200/one/absent",
    "200/one/empty",
    "200/one/blank",
    "200/one/APBK0919",
    "500/one/ZZZZ0001",
    "502/one/ZZZZ0001",
    "503/one/APBK0919",
]
OTHERS = sorted(set(SHAPES) - set(REFUSED))
steps = st.lists(
    st.one_of(
        st.sampled_from(REFUSED),
        st.sampled_from(REFUSED),
        st.sampled_from(["timeout", "reset", "500/not-json", "accepted"]),
        st.sampled_from(OTHERS),
    ),
    max_size=20,
)


async def _states(names: Sequence[str]) -> list[tuple[str, int]]:
    """이름마다 취소 하나를 보낸 뒤의 차단기. 회복의 시간은 지나지 않는다."""
    wire = AnyWire()
    made = ready(wire, **{"retry.max_retries_order": 0})
    breaker, seen = made.circuit_breaker, []
    for name in names:
        if name != "accepted":
            wire.script = [SHAPES[name]]
        else:
            wire.script = AnyWire().script
        try:
            await CALLS["cancel"](made)
        except (BrokerError, OSError, ValueError, asyncio.CancelledError):
            pass
        except Exception as error:
            assert type(error).__module__.startswith("aiohttp"), error
        seen.append((str(breaker._state), breaker.failure_count))
    return seen


@given(names=steps)
def test_dropping_the_refusals_leaves_the_breaker_the_same(names: list[str]) -> None:
    with clock.use_clock(ManualClock(datetime(2026, 12, 29, 1, tzinfo=UTC))):
        whole = asyncio.run(_states(names))
        kept = asyncio.run(_states([n for n in names if n not in REFUSED]))
    left = [s for n, s in zip(names, whole, strict=True) if n not in REFUSED]
    assert left == kept
    for index, name in enumerate(names):
        if name in REFUSED:
            before = whole[index - 1] if index else ("closed", 0)
            assert whole[index] == before


moves = st.lists(
    st.tuples(
        st.one_of(st.just(QUERY), st.sampled_from(sorted(KINDS))),
        st.one_of(st.sampled_from([OK, DOWN]), st.sampled_from(sorted(ANSWERS))),
        st.sampled_from([0.0, 0.0, 0.0, 10.0, GAP, RECOVERY - 1, RECOVERY]),
    ),
    max_size=20,
)
"요청과 그 답과, 보내기 전에 흐른 초."


async def _sent(asked: list[tuple[str, str, float]], *, passing: bool) -> Line:
    """``passing`` 이 아니면 고치기 전처럼 열린 차단기가 매도와 취소를 모두 막는다."""
    manual = clock.current_clock()
    assert isinstance(manual, ManualClock)
    line = Line(manual)
    if not passing:
        line.made.circuit_breaker.opened_by_queries = lambda: False  # type: ignore[method-assign]
    for kind, answer, passes in asked:
        manual.advance(passes)
        line.ends.append(await line.send(kind, answer))
    return line


@given(asked=moves)
def test_what_passes_an_open_breaker_leaves_it_the_same(
    asked: list[tuple[str, str, float]],
) -> None:
    lines = []
    for passing in (False, True):
        with clock.use_clock(ManualClock(datetime(2026, 12, 29, 1, tzinfo=UTC))):
            lines.append(asyncio.run(_sent(asked, passing=passing)))
    was, now = lines
    assert now.turns == was.turns
    told = Told()
    for (kind, answer, passes), before, after in zip(
        asked, was.ends, now.ends, strict=True
    ):
        told.now += passes
        assert after[4:] == before[4:]
        shut = before[3].startswith(OPENED)
        if not shut or kind not in PASSING:
            assert after == before
        kept = after[3].startswith(OPENED)
        if kind in PASSING:
            assert kept == (shut and told.lately)
        if not kept:
            told.see(kind, answer, passed=shut)
