"""훅의 줄: 온 차례로 하나씩, 어떻게 끝나든 다음으로, 끊지 않고 알린다 (#3983)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from typing import Any

import pytest

from ante.bot.config import MAX_STEP_TIMEOUT_SECONDS
from ante.bot.hook_line import HookLine, HookWork
from ante.core.notice_interval import NOTICE_INTERVAL
from ante.eventbus.events import NotificationEvent
from tests.unit._async_test_utils import until
from tests.unit.test_fill_publisher_revives import (
    ENDS,
    LoopTime,
    Odd,
    _let_go,
    loop_time,
)
from tests.unit.test_hook_cancel_kills_nothing import cut_short

__all__ = ["_let_go", "loop_time"]

LIMIT = MAX_STEP_TIMEOUT_SECONDS
LOG = "ante.bot.hook_line"
TITLE = "전략의 훅이 끝나지 않음 — 이 봇의 같은 훅이 밀리는 중"


class Bench:
    """줄 하나와, 넣은 일들이 부른 차례."""

    def __init__(self, hook: str = "on_fill") -> None:
        self.told: list[NotificationEvent] = []
        self.publish: Callable[[Any], Awaitable[None]] | None = None
        self.line = HookLine("bot-1", hook, self._publish)
        self.calls: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}

    async def _publish(self, event: Any) -> None:
        if self.publish is not None:
            await self.publish(event)
        self.told.append(event)

    def put(
        self, name: str, end: Callable[[], Awaitable[None]] | None = None, **how: Any
    ) -> None:
        """``held`` 면 그 이름의 문이 열릴 때까지, ``sends`` 면 내는 중으로 돈다."""

        async def run(work: HookWork) -> None:
            work.begun = True
            work.order = name if how.get("sends") else ""
            self.calls.append(name)
            if how.get("held"):
                await self.gates[name].wait()
            if end is not None:
                await end()
            self.calls.append(f"{name}.")

        if how.get("held"):
            self.gates[name] = asyncio.Event()
        self.line.put(name, run)

    async def saw(self, *calls: str) -> None:
        await until(lambda: len(self.calls) >= len(calls), f"{calls}", seconds=5)
        assert self.calls == list(calls)

    async def idle(self) -> None:
        await until(lambda: not self.line._works, "빈 줄", seconds=5)

    def rest(self) -> set[asyncio.Task[None]]:
        return set(self.line._works.values()) | self.line._telling


@pytest.fixture
async def bench() -> AsyncIterator[Bench]:
    made = Bench()
    try:
        yield made
    finally:
        for gate in made.gates.values():
            gate.set()
        for _ in range(5):
            for task in made.rest():
                task.cancel()
            await asyncio.sleep(0.001)
        assert made.rest() == set()


# ── 차례와 끝 ──


async def test_the_works_run_one_by_one_in_the_order_they_came(bench: Bench) -> None:
    bench.put("a", held=True)
    bench.put("b", held=True)
    bench.put("c")
    await bench.saw("a")
    assert len(bench.line._works) == 1
    bench.gates["a"].set()
    await bench.saw("a", "a.", "b")
    bench.gates["b"].set()
    await bench.idle()
    assert bench.calls == ["a", "a.", "b", "b.", "c", "c."]


async def test_a_put_calls_nothing_by_itself(bench: Bench) -> None:
    """넣는 쪽은 전략의 코드를 부르지 않는다."""
    bench.put("a")
    assert bench.calls == []
    await bench.saw("a", "a.")


async def _raises() -> None:
    raise ValueError("전략의 가짜 실패")


@pytest.mark.parametrize("end", ["raises", "cut", *ENDS])
async def test_the_next_work_runs_however_this_one_ends(
    bench: Bench, end: str, caplog: pytest.LogCaptureFixture
) -> None:
    ends = {"raises": _raises, "cut": cut_short, **ENDS}
    bench.put("a", ends[end])
    bench.put("b")
    bench.put("c", ends[end])
    bench.put("d")
    await until(lambda: "d." in bench.calls, "마지막 일", seconds=5)
    await bench.idle()
    await asyncio.sleep(0.01)
    assert [c for c in bench.calls if c[0] in "bd"] == ["b", "b.", "d", "d."]


@pytest.mark.parametrize(
    ("end", "level", "name", "trace"),
    [
        (_raises, logging.ERROR, "ValueError", True),
        (cut_short, logging.WARNING, "CancelledError", False),
        (ENDS["b1"], logging.WARNING, "Odd", True),
        (ENDS["b3"], logging.WARNING, "GeneratorExit", True),
    ],
)
async def test_an_end_that_is_not_a_return_is_logged_with_its_order(
    bench: Bench,
    end: Any,
    level: int,
    name: str,
    trace: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bench.put("o1", end)
    await bench.saw("o1")
    await bench.idle()
    [log] = [r for r in caplog.records if r.name == LOG]
    assert log.levelno == level
    assert log.getMessage() == f"훅이 끝남[{name}] — on_fill: bot-1 (o1)"
    assert bool(log.exc_info) is trace


@pytest.mark.parametrize("end", [KeyboardInterrupt, SystemExit])
def test_what_ends_the_process_goes_up(end: type[BaseException]) -> None:
    async def stop() -> None:
        raise end

    async def main() -> None:
        Bench().put("a", stop)
        await asyncio.sleep(5)

    with pytest.raises(end):
        asyncio.run(main())


async def test_a_work_does_not_take_the_context_of_its_putter(bench: Bench) -> None:
    """먼저 넣은 것과, 앞의 일이 끝나 이어 뜬 것과, 알림이 모두 그렇다."""
    mark: ContextVar[str] = ContextVar("mark", default="없음")
    seen: list[str] = []

    async def see() -> None:
        seen.append(mark.get())
        mark.set("앞의 일")

    mark.set("넣은 쪽")
    bench.put("a", see)
    bench.put("b", see)
    await bench.saw("a", "a.", "b", "b.")
    assert seen == ["없음", "없음"]


# ── 새로 열기 ──


async def test_a_renewed_line_leaves_the_running_work_and_goes_on(
    bench: Bench,
) -> None:
    """둔 일은 끊기지 않고, 뒤에 든 것은 온 차례대로 돈다."""
    bench.put("old", held=True)
    for name in "abc":
        bench.put(name)
    await bench.saw("old")
    bench.line.renew()
    await until(lambda: "c." in bench.calls, "뒤에 든 것", seconds=5)
    assert bench.calls == ["old", "a", "a.", "b", "b.", "c", "c."]
    bench.put("next", held=True)
    await until(lambda: "next" in bench.calls, "새로 든 것", seconds=5)
    assert len(bench.rest()) == 2
    bench.gates["old"].set()
    await until(lambda: "old." in bench.calls, "둔 일의 끝", seconds=5)
    assert "next." not in bench.calls


async def test_the_end_of_a_left_work_does_not_start_another(bench: Bench) -> None:
    bench.put("old", held=True)
    await bench.saw("old")
    bench.line.renew()
    bench.put("now", held=True)
    bench.put("then")
    await bench.saw("old", "now")
    bench.gates["old"].set()
    await until(lambda: len(bench.line._works) == 1, "둔 일의 끝", seconds=5)
    await asyncio.sleep(0.005)
    assert "then" not in bench.calls


async def test_a_work_not_begun_is_not_left(bench: Bench) -> None:
    """전략의 코드에 닿지 않은 일을 두면 새 인스턴스의 훅 둘이 겹친다."""
    bench.put("a", held=True)
    bench.put("b")
    bench.line.renew()
    await bench.saw("a")
    await asyncio.sleep(0.005)
    assert bench.calls == ["a"]


async def test_an_empty_line_renews_to_itself(bench: Bench) -> None:
    bench.line.renew()
    bench.put("a")
    await bench.saw("a", "a.")


# ── 삭제와 종료 ──


async def test_a_cut_ends_the_code_and_drops_the_rest_with_a_log(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    bench.put("a", held=True)
    bench.put("b")
    bench.put("c")
    await bench.saw("a")
    bench.line.cut()
    await bench.idle()
    bench.put("late")
    await asyncio.sleep(0.005)
    assert bench.calls == ["a"]
    logs = [r.getMessage() for r in caplog.records if r.name == LOG]
    assert logs == [
        "훅의 줄 닫힘 — on_fill 2건 버림: bot-1 (b, c)",
        "훅이 끝남[CancelledError] — on_fill: bot-1 (a)",
        "훅의 줄 닫힘 — on_fill 1건 버림: bot-1 (late)",
    ]


async def test_a_cut_leaves_what_is_sending(bench: Bench) -> None:
    bench.put("a", held=True, sends=True)
    bench.put("b")
    await bench.saw("a")
    bench.line.cut()
    await asyncio.sleep(0.005)
    [task] = bench.rest()
    assert not task.done() and not task.cancelling()
    bench.gates["a"].set()
    await bench.idle()
    assert bench.calls == ["a", "a."]


async def test_a_cut_of_the_server_keeps_only_the_orders_named(bench: Bench) -> None:
    """낸 주문이 증권사의 답을 기다리는 것만 두고, 두 번 불러도 한 번만 끊는다."""
    cuts: list[str] = []

    async def stubborn() -> None:
        while len(cuts) < 2:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cuts.append("cut")

    bench.put("sent", held=True, sends=True)
    await bench.saw("sent")
    bench.line._now = None
    bench.put("before", stubborn, sends=True)
    await bench.saw("sent", "before")
    for _ in range(3):
        assert len(bench.line.cut(["sent"])) == 2
        await asyncio.sleep(0.005)
    assert cuts == ["cut"]
    assert all(work.over for work in bench.line._works)


@pytest.mark.parametrize("server", [False, True], ids=["delete", "server"])
async def test_only_the_server_cuts_a_notice_on_its_way(
    bench: Bench, loop_time: LoopTime, server: bool
) -> None:
    """삭제는 나가는 알림을 잃지 않는다. 서버의 종료는 함께 끊는다."""
    go = asyncio.Event()

    async def slow(_: Any) -> None:
        await go.wait()

    bench.publish = slow
    bench.put("a", held=True)
    await bench.saw("a")
    loop_time.advance(LIMIT + 1)
    await until(lambda: bench.line._telling, "알림의 시도", seconds=5)
    await asyncio.sleep(0.005)
    bench.line.cut(() if server else None)
    await asyncio.sleep(0.005)
    go.set()
    await until(lambda: not bench.line._telling, "알림의 끝", seconds=5)
    assert len(bench.told) == (0 if server else 1)


async def test_a_closed_line_names_only_the_first_orders_it_drops(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    bench.put("a", held=True)
    for number in range(20):
        bench.put(f"o{number}")
    bench.line.close()
    [log] = [r.getMessage() for r in caplog.records if r.name == LOG]
    assert log == "훅의 줄 닫힘 — on_fill 20건 버림: bot-1 (o0, o1, o2, o3, o4)"


async def test_a_cut_ends_the_left_work_too(bench: Bench) -> None:
    bench.put("old", held=True)
    await bench.saw("old")
    bench.line.renew()
    bench.put("now", held=True)
    await bench.saw("old", "now")
    bench.line.cut()
    await bench.idle()
    assert bench.calls == ["old", "now"]


async def test_a_close_cuts_nothing(bench: Bench) -> None:
    bench.put("a", held=True)
    await bench.saw("a")
    bench.line.close()
    [task] = bench.rest()
    await asyncio.sleep(0.005)
    assert not task.done()


# ── 오래 도는 일 ──


async def test_a_long_work_is_logged_every_limit_and_told_once(
    bench: Bench,
    loop_time: LoopTime,
    manual_clock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """119초에는 조용하고, 120초마다 로그가 있고, 알림은 6시간에 한 번이다."""

    def logs() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.name == LOG]

    bench.put("o1", held=True)
    bench.put("o2")
    bench.put("o3")
    await bench.saw("o1")
    loop_time.advance(LIMIT - 1)
    await asyncio.sleep(0.01)
    assert (logs(), bench.told) == ([], [])

    loop_time.advance(1)
    await until(lambda: bench.told, "알림", seconds=5)
    line = "봇 `bot-1`의 on_fill — 120초째 끝나지 않음, 밀린 것 2건"
    assert logs() == [f"{line} (o1)"]
    [told] = bench.told
    assert (told.title, told.level, told.category) == (TITLE, "warning", "bot")
    assert told.message == f"{line}\n봇을 삭제하거나 서버를 다시 띄우면 풀립니다."

    for turn in range(2, 5):
        loop_time.advance(LIMIT)
        await until(lambda n=turn: len(logs()) >= n, "다음 로그", seconds=5)
    assert [m.split("—")[1].split("초")[0].strip() for m in logs()] == [
        "120",
        "240",
        "360",
        "480",
    ]
    assert len(bench.told) == 1

    manual_clock.advance(NOTICE_INTERVAL.total_seconds())
    loop_time.advance(LIMIT)
    await until(lambda: len(bench.told) == 2, "다시 알림", seconds=5)
    assert bench.calls == ["o1"]
    bench.gates["o1"].set()
    await bench.idle()
    assert bench.calls[:2] == ["o1", "o1."]


async def test_another_long_work_of_the_line_shares_the_interval(
    bench: Bench, loop_time: LoopTime, manual_clock: Any
) -> None:
    for name in ("a", "b"):
        bench.put(name, held=True)
        await until(lambda n=name: n in bench.calls, "시작", seconds=5)
        loop_time.advance(LIMIT + 1)
        await until(lambda: bench.told, "알림", seconds=5)
        await until(lambda: not bench.line._telling, "알림의 끝", seconds=5)
        bench.gates[name].set()
        await bench.idle()
    assert len(bench.told) == 1


async def test_a_left_work_is_still_watched(bench: Bench, loop_time: LoopTime) -> None:
    bench.put("old", held=True)
    await bench.saw("old")
    bench.line.renew()
    loop_time.advance(LIMIT + 1)
    await until(lambda: bench.told, "알림", seconds=5)
    assert "밀린 것 0건" in bench.told[0].message


async def test_the_update_line_names_the_restart_as_a_way_out(
    loop_time: LoopTime,
) -> None:
    bench = Bench("on_order_update")
    bench.put("a", held=True)
    try:
        await bench.saw("a")
        loop_time.advance(LIMIT + 1)
        await until(lambda: bench.told, "알림", seconds=5)
        assert bench.told[0].message.endswith(
            "봇을 다시 시작하거나 삭제하거나 서버를 다시 띄우면 풀립니다."
        )
    finally:
        bench.gates["a"].set()
        await bench.idle()


async def test_a_short_work_leaves_no_timer(bench: Bench) -> None:
    bench.put("a", _raises)
    await bench.saw("a")
    await bench.idle()
    loop: Any = asyncio.get_running_loop()
    mine = [
        handle
        for handle in loop._scheduled
        if not handle.cancelled()
        and getattr(handle._callback, "__self__", None) is bench.line
    ]
    assert mine == []


@pytest.mark.parametrize("end", ["raises", "cut", "odd"])
async def test_a_failed_notice_neither_stops_the_line_nor_counts_as_told(
    bench: Bench, loop_time: LoopTime, end: str
) -> None:
    tries: list[int] = []

    async def odd() -> None:
        raise Odd

    ends = {"raises": _raises, "cut": cut_short, "odd": odd}

    async def broken(_: Any) -> None:
        tries.append(1)
        if len(tries) == 1:
            await ends[end]()

    bench.publish = broken
    bench.put("a", held=True)
    bench.put("b")
    await bench.saw("a")
    for turn in (1, 2):
        loop_time.advance(LIMIT + 1)
        await until(lambda n=turn: len(tries) >= n, "알림의 시도", seconds=5)
    await until(lambda: bench.told, "다음 알림", seconds=5)
    bench.gates["a"].set()
    await until(lambda: "b." in bench.calls, "다음 일", seconds=5)


async def test_a_stuck_notice_does_not_hold_the_line_and_is_handed_over(
    bench: Bench, loop_time: LoopTime
) -> None:
    async def stuck(_: Any) -> None:
        await asyncio.Event().wait()

    bench.publish = stuck
    bench.put("a", held=True)
    bench.put("b")
    await bench.saw("a")
    loop_time.advance(LIMIT + 1)
    await until(lambda: bench.line._telling, "알림의 시도", seconds=5)
    bench.gates["a"].set()
    await until(lambda: "b." in bench.calls, "다음 일", seconds=5)
    assert len(bench.line.cut()) == 1
