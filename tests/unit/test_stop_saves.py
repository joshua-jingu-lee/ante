"""주문의 제출과 정지가 겹치는 자리마다 저장이 실패하지 않는다 (#3902).

제출이 기다리는 자리마다 정지를 겹친다. 자리는 ``Probe`` 의 방법으로 세고 이벤트 루프의
차례 수로 고르지 않는다. 때는 둘이다. 답이 오기 전은 기다림에 들 때 정지를 띄우고, 답이
온 뒤는 받은 답을 코루틴에 넘기지 않은 채 정지의 취소가 닿기를 기다린다.

추적의 기록은 이미 끊기지 않고 끝까지 돌아, 정지의 표는 고치기 전의 쓰기에서도 설 수
있다. 그래서 대조가 있다: 옛 꼴의 쓰기와 끊기는 추적의 기록을 함께 넣으면 같은 표에서
저장이 실패한다.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import sqlite3
import types
from collections.abc import Callable, Coroutine, Generator, Iterator
from contextvars import ContextVar, copy_context
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from ante.account.models import AccountStatus
from ante.core import clock
from ante.eventbus.events import AccountSuspendedEvent, BotStopEvent
from ante.strategy import Signal
from ante.trade.order_tracker import OrderTracker
from tests.unit._async_test_utils import hooks_done, until
from tests.unit._budget_overlap_rig import (
    ACCOUNT,
    ALLOCATED,
    BOT,
    LIVE,
    VIRTUAL,
    Probe,
    Site,
    Stack,
    Watch,
    within,
)
from tests.unit._stop_limit_rig import Desk, Hands, signal, stop_limit
from tests.unit.test_write_cancel_table import (
    AFTER,
    BEFORE,
    WHENS,
    Cut,
    use_old_writes,
)

HALTS = ("bot", "account", "rule")
PRICE = 50_000.0
ORDERS = 3
"스텝 하나가 내는 주문의 수."
SUBMITTING = ContextVar("submitting", default=False)
"제출하는 스텝과 그것이 띄운 태스크 안에서 참이다."


# ── 틀 ──


class CutProbe(Probe):
    """``on`` 인 동안의 자리를 세고 ``cuts`` 의 자리마다 ``cut`` 을 부른다.

    답이 온 뒤의 칸은 그 태스크가 취소되거나 ``landed`` 가 참이 될 때까지 답을 넘기지
    않는다. 취소되면 코루틴은 답 대신 취소를 받는다. 답이 아니라 취소나 예외로 끝난
    기다림(다른 일이 먼저 끝난 기한의 타이머)은 ``unanswered`` 에 적고 끊지 않는다.
    """

    def __init__(
        self,
        watch: Watch,
        cuts: tuple[Cut, ...] = (),
        cut: Callable[[], object] = lambda: None,
        landed: Callable[[], object] = lambda: True,
        on: Callable[[], object] = lambda: True,
    ) -> None:
        super().__init__(watch, cut_at=len(cuts))
        self._when = {one.site: one.when for one in cuts}
        self._cut, self._landed, self._on = cut, landed, on
        self.hits: list[Cut] = []
        self.unanswered: list[Cut] = []

    def _arrived(self) -> Cut | None:
        if not self._on():
            return None
        watch = self._watch
        self.sites.append(Site(watch.pending == "COMMIT", watch.tables))
        site = len(self.sites)
        return Cut(site, self._when[site]) if site in self._when else None

    def _hit(self, cut: Cut) -> None:
        self.hits.append(cut)
        self._cut()

    async def _hold(self) -> None:
        await asyncio.sleep(0)
        await until(self._landed, "취소가 닿음", seconds=10.0)

    @types.coroutine
    def _drive(self, coro: Any) -> Generator[Any, Any, Any]:
        step, value = coro.send, None
        while True:
            try:
                waited = step(value)
            except StopIteration as done:
                return done.value
            cut = self._arrived()
            if cut is not None and cut.when == BEFORE:
                self._hit(cut)
            try:
                value = yield waited
                if cut is not None and cut.when == AFTER:
                    self._hit(cut)
                    yield from self._hold()
                step = coro.send
            except BaseException as error:
                if cut is not None and cut not in self.hits:
                    self.unanswered.append(cut)
                value, step = error, coro.throw


class SaveErrors(logging.Handler):
    """DB의 오류가 실린 로그와, 저장의 실패를 말하는 로그."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[str] = []
        self.unanswered = 0

    def emit(self, record: logging.LogRecord) -> None:
        carried = [*(record.args if isinstance(record.args, tuple) else ())]
        if record.exc_info:
            carried.append(record.exc_info[1])
        text = record.getMessage()
        if any(isinstance(one, sqlite3.Error) for one in carried) or (
            record.levelno >= logging.WARNING and "저장 실패" in text
        ):
            self.found.append(text)


@pytest.fixture
def save_errors() -> Iterator[SaveErrors]:
    handler = SaveErrors()
    logging.getLogger().addHandler(handler)
    try:
        yield handler
    finally:
        logging.getLogger().removeHandler(handler)


async def _cut_short(
    self: OrderTracker, write: Callable[[], Coroutine[Any, Any, Any]], mirror: Any
) -> Any:
    """``run_to_end`` 를 거치지 않는 추적의 기록. 대조에만 쓴다."""
    async with self._db.transaction():
        written = await write()
    mirror(written)
    return written


# ── 제출의 자리마다의 정지 ──


def _signals() -> list[Signal]:
    return [stop_limit(), stop_limit("sell"), signal("limit")]


class _Step(asyncio.Event):
    """스텝을 여는 문. 지난 태스크에 표시하고 그 태스크를 적는다."""

    run: asyncio.Task[Any]

    async def wait(self) -> bool:  # type: ignore[override]
        await super().wait()
        SUBMITTING.set(True)
        run = asyncio.current_task()
        assert run is not None
        self.run = run
        return True


async def _halt(desk: Desk, halt: str) -> None:
    """정지를 걸고 그 호출의 끝까지 기다린다. 계좌의 정리는 그 뒤에도 돈다."""
    if halt == "bot":
        assert desk.manager is not None
        await desk.manager.stop_bot(BOT)
    elif halt == "account":
        desk.account.status = AccountStatus.SUSPENDED
        given = {"reason": "t", "suspended_by": "t"}
        await desk.bus.publish(AccountSuspendedEvent(account_id=ACCOUNT, **given))
    else:
        event = BotStopEvent(account_id=ACCOUNT, bot_id=BOT, reason="t")
        await desk.bus.publish(event)


async def _quiet(earlier: set[asyncio.Task[Any]]) -> None:
    """그 뒤에 뜬 일의 끝을 기다린다. 봇의 감독자는 정지 뒤에도 산다."""
    await until(
        lambda: all(
            "supervisor" in t.get_name() for t in asyncio.all_tasks() - earlier
        ),
        "제출과 정지가 띄운 일의 끝",
    )


async def _stopped(
    path: Path, halt: str, cut: Cut | None, saves: SaveErrors
) -> tuple[int, list[str]]:
    """매수와 매도를 내는 스텝의 한 자리에 정지를 겹친 뒤의 자리의 수와 어긋난 것."""
    saves.found.clear()
    hands = Hands(path)
    loop = asyncio.get_running_loop()
    with clock.use_clock(hands.clock):
        desk = await hands.boot(start=False)
        manager = desk.manager
        assert manager is not None
        desk.script.step = step = _Step()
        stopping: list[asyncio.Task[None]] = []
        # 봇의 태스크의 문맥에서 띄우면 봇이 스스로 멈추는 길이 된다.
        outside = copy_context()

        def halt_now() -> None:
            stopping.append(asyncio.Task(_halt(desk, halt), loop=loop, context=outside))

        def landed() -> bool:
            return step.run.done() or step.run.cancelling() > 0

        probe = CutProbe(
            desk.watch,
            () if cut is None else (cut,),
            halt_now,
            landed,
            on=lambda: SUBMITTING.get() and not stopping and not desk.script.steps,
        )
        try:
            earlier = asyncio.all_tasks()
            loop.set_task_factory(probe._task)
            await manager.start_bot(BOT)
            desk.script.signals = _signals()
            step.set()
            await until(lambda: stopping or desk.script.steps, "정지나 스텝의 끝")
            if not stopping:
                halt_now()
            await within(stopping[0])
            await _quiet(earlier)
            assert probe.hits + probe.unanswered == ([] if cut is None else [cut])
            if probe.unanswered:
                assert probe.unanswered[0].when == AFTER
                saves.unanswered += 1
            return len(probe.sites), await _problems(desk, saves)
        finally:
            loop.set_task_factory(None)
            await desk.shut()


async def _problems(desk: Desk, saves: SaveErrors) -> list[str]:
    found = [f"저장 실패: {one}" for one in saves.found]
    if desk.reserved():
        found.append(f"남은 예약 {desk.reserved()}")
    if desk.available() != ALLOCATED:
        found.append(f"가용 {desk.available()}")
    return found + desk.problems()


async def _stop_table(
    folder: Path, halt: str, saves: SaveErrors
) -> dict[Cut | None, list[str]]:
    folder.mkdir()
    sites, whole = await _stopped(folder / "0.db", halt, None, saves)
    assert sites > 20
    found: dict[Cut | None, list[str]] = {None: whole}
    for site in range(1, sites + 1):
        for when in WHENS:
            cut = Cut(site, when)
            path = folder / f"{site}{WHENS.index(when)}.db"
            found[cut] = (await _stopped(path, halt, cut, saves))[1]
    return found


@pytest.mark.parametrize("halt", HALTS)
@pytest.mark.parametrize("record", ["whole", "cut"])
async def test_a_stop_at_any_wait_of_a_submit_fails_no_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    save_errors: SaveErrors,
    halt: str,
    record: str,
) -> None:
    """추적의 기록이 끊기는 꼴이어도 같다. 쓰기의 구조가 스스로 막는다."""
    if record == "cut":
        monkeypatch.setattr(OrderTracker, "_saved", _cut_short)
    found = await _stop_table(tmp_path / halt, halt, save_errors)
    assert {cut: bad for cut, bad in found.items() if bad} == {}
    assert save_errors.unanswered <= ORDERS, "끊지 못한 자리는 적기의 기한뿐이다"


@pytest.mark.parametrize("halt", HALTS)
async def test_control_the_old_writes_and_a_cut_record_fail_a_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, save_errors: SaveErrors, halt: str
) -> None:
    """주문마다 추적의 기록의 답이 온 뒤의 자리에서 저장이 실패한다."""
    use_old_writes(monkeypatch)
    monkeypatch.setattr(OrderTracker, "_saved", _cut_short)
    found = await _stop_table(tmp_path / halt, halt, save_errors)
    red = [cut for cut, bad in found.items() if any("저장 실패" in b for b in bad)]
    assert len([cut for cut in red if cut and cut.when == AFTER]) == ORDERS


# ── 정지의 시간: 옛 꼴과 견준다 ──


class Cost(NamedTuple):
    """쓰기 연결의 스레드에 맡긴 일의 수와 기다린 자리의 수."""

    jobs: int
    sites: int


async def _costs(path: Path, halt: str) -> tuple[Cost, Cost]:
    """제출하는 스텝의 비용과, 그 주문들을 둔 정지의 비용."""
    hands = Hands(path)
    loop = asyncio.get_running_loop()
    with clock.use_clock(hands.clock):
        desk = await hands.boot(start=False)
        writer: Any = desk.db._get_writer()
        given, jobs = writer._execute, 0

        def counted(*args: Any, **kwargs: Any) -> Any:
            nonlocal jobs
            jobs += 1
            return given(*args, **kwargs)

        writer._execute = counted
        probe = CutProbe(desk.watch)
        try:
            earlier = asyncio.all_tasks()
            assert desk.manager is not None
            loop.set_task_factory(probe._task)
            await desk.manager.start_bot(BOT)
            desk.script.signals = _signals()
            await desk.step()
            await hooks_done(desk.bot)
            submit = Cost(jobs, len(probe.sites))
            await within(loop.create_task(_halt(desk, halt)))
            await _quiet(earlier)
            return submit, Cost(jobs - submit.jobs, len(probe.sites) - submit.sites)
        finally:
            loop.set_task_factory(None)
            await desk.shut()


async def _least(folder: Path, halt: str) -> tuple[Cost, Cost]:
    """같은 것을 여덟 번 돌린 가장 적은 비용.

    DB의 답이 기다리기 앞에 왔는지에 따라 자리의 수가 하나쯤 흔들린다.
    """
    folder.mkdir()
    runs = [await _costs(folder / f"{n}.db", halt) for n in range(8)]
    submits, stops = zip(*runs, strict=True)
    return Cost(*map(min, zip(*submits, strict=True))), Cost(
        *map(min, zip(*stops, strict=True))
    )


@pytest.mark.parametrize("halt", HALTS)
async def test_a_stop_gives_the_thread_no_more_work_than_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, halt: str
) -> None:
    """정지의 일과 기다리는 자리가 옛 꼴보다 많지 않고, 제출의 것은 준다."""
    submit, stop = await _least(tmp_path / "now", halt)
    use_old_writes(monkeypatch)
    old_submit, old_stop = await _least(tmp_path / "old", halt)
    assert stop.jobs > 0 and stop.sites > 0
    assert stop.jobs <= old_stop.jobs and stop.sites <= old_stop.sites
    assert submit.jobs < old_submit.jobs and submit.sites < old_submit.sites


# ── 접수된 주문의 추적의 기록 ──


class Kept(NamedTuple):
    """끊긴 뒤에 남은 추적의 기록: DB의 행과 인메모리의 열린 주문."""

    row: bool
    memory: bool


async def _recorded(path: Path, cuts: tuple[Cut, ...]) -> tuple[int, Kept]:
    """접수된 뒤의 자리들에서 제출을 끊고, 자리의 수와 남은 기록을 본다."""
    stack = await Stack(path, LIVE).open(fund=True)
    try:

        def cancel() -> None:
            assert probe._root is not None
            probe._root.cancel()

        probe = CutProbe(stack.watch, cuts, cancel, on=lambda: stack.broker.placed)
        await probe.run(stack.bus.publish(stack.validated("o1", "buy", PRICE)))
        assert {*probe.hits, *probe.unanswered} == set(cuts)
        assert stack.broker.placed
        row = await stack.tracker.get("o1")
        memory = any(key[2] == "o1" for key in stack.tracker._open_cache)
        return len(probe.sites), Kept(row is not None, memory)
    finally:
        await stack.close()


async def _cut_once_and_twice(folder: Path) -> dict[tuple[Cut, ...], Kept]:
    """접수된 뒤의 자리마다 한 번, 그 뒤의 자리마다 한 번 더 끊어 남은 기록."""
    paths: Iterator[Path] = (folder / f"{n}.db" for n in itertools.count())
    sites, whole = await _recorded(next(paths), ())
    assert sites > 5
    found: dict[tuple[Cut, ...], Kept] = {(): whole}
    for first in itertools.starmap(Cut, itertools.product(range(1, sites + 1), WHENS)):
        left, found[(first,)] = await _recorded(next(paths), (first,))
        for second in itertools.product(range(first.site + 1, left + 1), WHENS):
            cuts = (first, Cut(*second))
            found[cuts] = (await _recorded(next(paths), cuts))[1]
    return found


async def test_an_accepted_order_stays_recorded_after_one_and_two_cuts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DB의 행과 인메모리의 열린 주문이 함께 남는다. 끊기는 기록은 잃는다(대조)."""
    (tmp_path / "now").mkdir()
    now = await _cut_once_and_twice(tmp_path / "now")
    assert {cuts: kept for cuts, kept in now.items() if not all(kept)} == {}
    monkeypatch.setattr(OrderTracker, "_saved", _cut_short)
    (tmp_path / "cut").mkdir()
    cut = await _cut_once_and_twice(tmp_path / "cut")
    assert {len(cuts) for cuts, kept in cut.items() if not kept.row} == {2}
    assert {len(cuts) for cuts, kept in cut.items() if not kept.memory} == {1, 2}


async def _closed_at(path: Path, at: int) -> tuple[bool, list[str]]:
    """접수된 뒤 맡긴 ``at`` 번째 일에서 DB를 닫고, 다음 기동이 읽는 것을 본다."""
    stack = await Stack(path, LIVE).open(fund=True)
    writer: Any = stack.db._get_writer()
    given, jobs, reached = writer._execute, 0, asyncio.Event()

    async def counted(*args: Any, **kwargs: Any) -> Any:
        nonlocal jobs
        jobs += bool(stack.broker.placed)
        if jobs == at:
            reached.set()
        return await given(*args, **kwargs)

    writer._execute = counted
    submit = asyncio.create_task(stack.bus.publish(stack.validated("o1", "buy", PRICE)))
    waits = asyncio.create_task(reached.wait())
    try:
        await asyncio.wait({submit, waits}, return_when=asyncio.FIRST_COMPLETED)
        await stack.db.close()
        await asyncio.wait({submit}, timeout=10.0)
        assert submit.done()
    finally:
        waits.cancel()
        await stack.close()
    again = await Stack(path, LIVE).open()
    try:
        tracked = await again.tracker.get("o1") is not None
        unknown = again.tracker.submissions.unknown(ACCOUNT)
        return tracked, [one.order_id for one in unknown]
    finally:
        await again.close()


async def test_a_database_closed_before_the_record_leaves_an_unknown_order(
    tmp_path: Path,
) -> None:
    """추적의 기록이 빠져도 제출 기록이 남아 다음 기동이 모르는 주문으로 읽는다."""
    ends = [await _closed_at(tmp_path / f"{at}.db", at) for at in range(1, 6)]
    assert (False, ["o1"]) in ends
    assert [end for end in ends if end not in ((False, ["o1"]), (True, []))] == []


# ── 틀이 본 표 ──


async def _written(path: Path, mode: str) -> list[Site]:
    """주문과 체결과 정산이 기다린 자리(이어진 같은 자리는 하나로)."""
    stack = await Stack(path, mode).open(fund=True)

    async def chain() -> None:
        await stack.order("buy", PRICE)
        if mode == LIVE:
            await stack.fill_open()
        await stack.publisher.catch_up_once()

    try:
        probe = Probe(stack.watch)
        await probe.run(chain())
        return [site for site, _ in itertools.groupby(probe.sites)]
    finally:
        await stack.close()


@pytest.mark.parametrize("mode", [LIVE, VIRTUAL])
async def test_the_rig_sees_the_same_tables_as_with_the_old_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """행을 돌려받는 쓰기의 표도 빠지지 않는다."""
    now = await _written(tmp_path / "now.db", mode)
    use_old_writes(monkeypatch)
    assert now == await _written(tmp_path / "old.db", mode)
    returning = {"trades"} if mode == VIRTUAL else {"order_tracker"}
    assert any(returning <= site.tables for site in now if site.commit)
