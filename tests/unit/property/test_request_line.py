"""요청의 줄의 성질: 무작위의 도착과 끊음과 토큰의 실패와 한도 둘 (#4010, 스펙 07).

줄 하나를 가상의 시계로 돌리고, 온 것과 나간 것과 빠진 것의 기록만으로 판정한다.
"""

from __future__ import annotations

import asyncio
import itertools
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from ante.core import clock, request_line
from ante.core.request_line import RequestLine, order_place
from tests.conftest import ManualClock

AT = datetime(2026, 12, 30, 1, tzinfo=UTC)
LIVE, PAPER, GATEWAY = (3, 1.15), (1, 1.15), (3, 1.0)
"한도와 창. 어댑터의 실전과 모의, 게이트웨이."
GOES, CUT, FAILS, SLOW = "goes", "cut", "fails", "slow"
COME, GONE, LEFT = "come", "gone", "left"
YIELDS = 10


@dataclass(frozen=True)
class Job:
    """요청 하나. ``took`` 은 끊기까지나 토큰의 확인에 드는 초다."""

    at: float
    order: bool
    end: str = GOES
    took: float = 0.0


type Record = tuple[str, int, float]


class Times:
    """잠든 것 가운데 가장 이른 것까지만 시계를 옮긴다. 깨울 것이 없으면 실패한다."""

    def __init__(self, manual: ManualClock) -> None:
        self.manual = manual
        self.heap: list[tuple[float, int, asyncio.Future[None]]] = []
        self.slept, self.order = 0, itertools.count()

    async def sleep(self, delay: float) -> None:
        woken: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.heap.append((self.manual.monotonic() + delay, next(self.order), woken))
        await woken

    async def line_sleep(self, delay: float) -> None:
        assert delay > 0
        self.slept += 1
        await self.sleep(delay)

    def drive(self, loop: Any, tasks: Sequence[asyncio.Task[Any]]) -> None:
        """루프를 한 바퀴씩 돌리고, 돌 것이 없을 때만 시계를 옮긴다."""
        while not all(task.done() for task in tasks):
            loop.call_soon(loop.stop)
            loop.run_forever()
            if loop._ready or all(task.done() for task in tasks):
                continue
            self.heap = [entry for entry in self.heap if not entry[2].done()]
            assert self.heap, "깨울 것이 없는데 끝나지 않은 요청이 있다"
            first = min(self.heap)
            self.heap.remove(first)
            self.manual.advance(max(0.0, first[0] - self.manual.monotonic()))
            first[2].set_result(None)


def _run(jobs: Sequence[Job], limit: int, window: float) -> tuple[list[Record], int]:
    manual = ManualClock(AT)
    with clock.use_clock(manual), asyncio.Runner() as runner:
        times, line, log = Times(manual), RequestLine(), list[Record]()
        sent: deque[float] = deque()
        base = clock.monotonic()

        def told(what: str, number: int) -> None:
            log.append((what, number, clock.monotonic() - base))

        async def token(job: Job) -> None:
            if job.end == SLOW:
                await times.sleep(job.took)
            elif job.end == FAILS:
                await times.sleep(job.took)
                raise RuntimeError("토큰")

        async def ask(number: int, job: Job) -> None:
            told(COME, number)
            try:
                with order_place(job.order):
                    await line.take(sent, limit, window, partial(token, job))
            except BaseException:
                told(LEFT, number)
                raise
            told(GONE, number)

        async def play(number: int, job: Job) -> None:
            await times.sleep(job.at)
            task = asyncio.ensure_future(ask(number, job))
            if job.end == CUT:
                await times.sleep(job.took)
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        async def ended() -> None:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        loop = runner.get_loop()
        tasks = [loop.create_task(play(n, job)) for n, job in enumerate(jobs)]
        real, request_line.asyncio.sleep = asyncio.sleep, times.line_sleep  # type: ignore[attr-defined]
        try:
            times.drive(loop, tasks)
        finally:
            request_line.asyncio.sleep = real  # type: ignore[attr-defined]
            runner.run(ended())
        assert line._line == []
        assert line._awake is None
        return log, times.slept


def judged(jobs: Sequence[Job], log: list[Record], limit: int, window: float) -> None:
    """기록이 두 불변식과 한도를 지키는지 본다."""
    came = {n: i for i, (what, n, _) in enumerate(log) if what == COME}
    out = {n: i for i, (what, n, _) in enumerate(log) if what != COME}
    gone = [(i, n) for i, (what, n, _) in enumerate(log) if what == GONE]
    assert out.keys() == came.keys() == set(range(len(jobs)))
    for kind in (True, False):
        same = [n for _, n in gone if jobs[n].order is kind]
        assert same == sorted(same, key=came.__getitem__), "같은 쪽끼리 온 차례"

    def yielded(read: int, until: int) -> int:
        """그 조회가 조회의 맨 앞에 선 뒤 ``until`` 까지, 뒤에 온 주문이 나간 수."""
        ahead = [n for n in came if not jobs[n].order and came[n] < came[read]]
        head = max([came[read], *(out[n] for n in ahead)])
        return sum(
            head < i < until and came[n] > came[read] for i, n in gone if jobs[n].order
        )

    for read in (n for n in came if not jobs[n].order):
        assert yielded(read, out[read]) <= YIELDS, "불변식 2"
    for order in (n for n in came if jobs[n].order):
        between = [(i, n) for i, n in gone if came[order] < i < out[order]]
        reads = [(i, n) for i, n in between if not jobs[n].order]
        assert all(came[n] < came[order] for _, n in reads), "늦게 온 조회"
        assert all(yielded(n, i) == YIELDS for i, n in reads), "내준 조회만"
        assert len(reads) <= 1 + (len(between) - len(reads)) // YIELDS, "그 수"
    sends = [at for what, _, at in log if what == GONE]
    for at in sends:
        assert sum(at - window + 1e-9 < s <= at for s in sends) <= limit


def _earliest(jobs: Sequence[Job], limit: int, window: float) -> list[float]:
    """끊음과 토큰이 없을 때 한도가 허락하는 가장 이른 나감의 때."""
    sends: list[float] = []
    for at in sorted(job.at for job in jobs):
        room = sends[-limit] + window if len(sends) >= limit else 0.0
        sends.append(max(at, room))
    return sends


def check(jobs: list[Job], limit: tuple[int, float]) -> list[Record]:
    log, slept = _run(jobs, *limit)
    judged(jobs, log, *limit)
    assert slept <= 2 * len(jobs), "기다림이 헛돌지 않는다"
    if all(job.end == GOES for job in jobs):
        sends = [at for what, _, at in log if what == GONE]
        assert sends == pytest.approx(_earliest(jobs, *limit), abs=1e-6)
    return log


moments = st.integers(0, 60).map(lambda n: n / 20)
arrivals = st.builds(
    Job,
    at=moments,
    order=st.sampled_from([True, True, False]),
    end=st.sampled_from([GOES, GOES, GOES, CUT, FAILS, SLOW]),
    took=st.sampled_from([0.0, 0.05, 0.6, 1.15, 4.0]),
)
BURST = [Job(0.0, order=False)] * 3 + [Job(0.0, order=True)] * 35
"맨 앞의 조회가 여러 번 내주고 나가는 열."


@settings(max_examples=150, deadline=None)
@given(
    jobs=st.lists(arrivals, max_size=40),
    limit=st.sampled_from([LIVE, PAPER, GATEWAY]),
)
@example(jobs=BURST, limit=PAPER)
@example(jobs=BURST, limit=LIVE)
def test_any_arrivals_keep_the_two_invariants_and_the_limit(
    jobs: list[Job], limit: tuple[int, float]
) -> None:
    """한도를 넘은 칸과 멎은 줄이 없고, 주문의 앞과 조회의 양보가 불변식의 안이다."""
    check(jobs, limit)


@settings(max_examples=100, deadline=None)
@given(
    arrived=st.lists(st.tuples(moments, st.booleans()), min_size=1, max_size=40),
    limit=st.sampled_from([LIVE, PAPER, GATEWAY]),
)
def test_no_order_goes_later_than_its_arrival_would_give(
    arrived: list[tuple[float, bool]], limit: tuple[int, float]
) -> None:
    """온 차례로 고르던 때보다 늦게 나가는 주문이 없다."""
    jobs = [Job(at, order) for at, order in sorted(arrived, key=lambda job: job[0])]
    log = check(jobs, limit)
    sent = {n: at for what, n, at in log if what == GONE}
    for number, was in enumerate(_earliest(jobs, *limit)):
        if jobs[number].order:
            assert sent[number] <= was + 1e-6
