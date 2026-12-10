"""같은 전략의 상태 전이가 겹쳐도 차례로 부른 결과와 같은지 (#3459).

실제 임시 ``Database``·``StrategyRegistry``·``ReportStore`` 를 쓴다. 겹침은
대기로 확정한다 — 두 호출이 모두 전략 행을 읽은 뒤에야 둘 다 진행하고, 둘째
호출의 상태 쓰기는 첫째 호출이 끝난 뒤에 한다(sleep·양보 횟수에 기대지 않는다).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.approval.handlers import build_executors
from ante.core import Database
from ante.report.models import ReportStatus, StrategyReport
from ante.report.store import ReportStore
from ante.strategy.base import StrategyMeta
from ante.strategy.registry import (
    _ALLOWED_TRANSITIONS,
    StrategyRegistry,
    StrategyStatus,
)

SELECT_SQL = "SELECT * FROM strategies WHERE strategy_id = ?"
STATUS_WRITE = "UPDATE strategies SET status"
TIMEOUT = 10.0

Op = Callable[[StrategyRegistry, str], Awaitable[None]]

OPS: dict[str, Op] = {
    "adopt": lambda r, s: r.adopt_via_approval(s),
    "archive": lambda r, s: r.update_status(s, StrategyStatus.ARCHIVED),
    "set_registered": lambda r, s: r.update_status(s, StrategyStatus.REGISTERED),
    "set_adopted": lambda r, s: r.update_status(s, StrategyStatus.ADOPTED),
}
TARGET = {
    "adopt": StrategyStatus.ADOPTED,
    "archive": StrategyStatus.ARCHIVED,
    "set_registered": StrategyStatus.REGISTERED,
    "set_adopted": StrategyStatus.ADOPTED,
}
CASES = [(start, a, b) for start in StrategyStatus for a in OPS for b in OPS]
CASE_IDS = [f"{start.value}-{a}-{b}" for start, a, b in CASES]


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "overlap.db"))
    await database.connect()
    yield database
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(database.close(), timeout=5.0)


@pytest.fixture
async def registry(db):
    reg = StrategyRegistry(db)
    await reg.initialize()
    return reg


async def _seed(registry: StrategyRegistry, name: str, status: StrategyStatus) -> str:
    record = await registry.register(
        Path(f"{name}.py"), StrategyMeta(name=name, version="1.0.0", description="")
    )
    await registry._db.execute(
        "UPDATE strategies SET status = ? WHERE strategy_id = ?",
        (status.value, record.strategy_id),
    )
    return record.strategy_id


async def _status(registry: StrategyRegistry, sid: str) -> StrategyStatus:
    record = await registry.get(sid)
    assert record is not None
    return record.status


def _outcome(result: BaseException | None) -> Any:
    if result is None:
        return "ok"
    return (type(result).__name__, str(result))


async def _call(op: Callable[[], Awaitable[None]]) -> Any:
    try:
        await op()
    except Exception as exc:
        return _outcome(exc)
    return "ok"


class _Overlap:
    """두 호출을 겹치게 하는 가짜 DB 대기 — 실제 DB 메서드를 감싼다."""

    def __init__(self, db: Database, sid: str) -> None:
        self.db = db
        self.sid = sid
        self.reads = 0
        self.both_read = asyncio.Event()
        self.first_done = asyncio.Event()
        self.first_task: asyncio.Task[Any] | None = None
        self.second_task: asyncio.Task[Any] | None = None
        self.lost = False
        self.committed: str | None = None
        self.reread: list[str | None] = []
        self._fetch_one = db.fetch_one
        self._execute = db.execute
        self._execute_fetch_one = db.execute_fetch_one

    def install(self) -> None:
        self.db.fetch_one = self.fetch_one  # type: ignore[method-assign]
        self.db.execute = self.execute  # type: ignore[method-assign]
        self.db.execute_fetch_one = self.execute_fetch_one  # type: ignore[method-assign]

    def uninstall(self) -> None:
        for name in ("fetch_one", "execute", "execute_fetch_one"):
            self.db.__dict__.pop(name, None)

    async def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        row = await self._fetch_one(sql, params)
        if sql != SELECT_SQL or params != (self.sid,):
            return row
        if not self.both_read.is_set():
            self.reads += 1
            if self.reads >= 2:
                self.both_read.set()
            await self.both_read.wait()
        elif self.lost and asyncio.current_task() is self.second_task:
            self.reread.append(row["status"] if row else None)
        return row

    async def _gate(self, sql: str) -> bool:
        if not sql.startswith(STATUS_WRITE):
            return False
        if asyncio.current_task() is self.second_task:
            await self.first_done.wait()
        return True

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        status_write = await self._gate(sql)
        await self._execute(sql, params)
        if status_write and asyncio.current_task() is self.first_task:
            self.committed = params[0]

    async def execute_fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        status_write = await self._gate(sql)
        row = await self._execute_fetch_one(sql, params)
        if status_write:
            task = asyncio.current_task()
            if task is self.first_task and row is not None:
                self.committed = params[0]
            if task is self.second_task and row is None:
                self.lost = True
        return row

    async def run(
        self,
        first: Callable[[], Awaitable[None]],
        second: Callable[[], Awaitable[None]],
    ) -> tuple[Any, Any]:
        async def run_first() -> None:
            try:
                await first()
            finally:
                self.first_done.set()

        async def run_second() -> None:
            await second()

        self.first_task = asyncio.create_task(run_first())
        self.second_task = asyncio.create_task(run_second())
        self.install()
        try:
            results = await asyncio.wait_for(
                asyncio.gather(
                    self.first_task, self.second_task, return_exceptions=True
                ),
                timeout=TIMEOUT,
            )
        finally:
            self.uninstall()
        return _outcome(results[0]), _outcome(results[1])


async def _run_case(
    registry: StrategyRegistry, tag: str, start: StrategyStatus, a: str, b: str
) -> dict[str, Any]:
    ab = await _seed(registry, f"{tag}ab", start)
    first_ab = await _call(lambda: OPS[a](registry, ab))
    second_ab = await _call(lambda: OPS[b](registry, ab))
    serial_ab = (_named((first_ab, second_ab), ab), await _status(registry, ab))

    ba = await _seed(registry, f"{tag}ba", start)
    first_ba = await _call(lambda: OPS[b](registry, ba))
    second_ba = await _call(lambda: OPS[a](registry, ba))
    serial_ba = (_named((second_ba, first_ba), ba), await _status(registry, ba))

    ov = await _seed(registry, f"{tag}ov", start)
    harness = _Overlap(registry._db, ov)
    outcomes = await harness.run(
        lambda: OPS[a](registry, ov), lambda: OPS[b](registry, ov)
    )
    overlap = (_named(outcomes, ov), await _status(registry, ov))
    return {
        "overlap": overlap,
        "serial": (serial_ab, serial_ba),
        "reads": harness.reads,
        "lost": harness.lost,
        "loser": outcomes[1] == "ok",
        "committed": harness.committed,
        "reread": harness.reread,
    }


def _named(outcomes: tuple[Any, Any], sid: str) -> tuple[Any, Any]:
    return tuple(
        out if out == "ok" else (out[0], out[1].replace(sid, "<sid>"))
        for out in outcomes
    )  # type: ignore[return-value]


def _check_case(start: StrategyStatus, a: str, b: str, case: dict[str, Any]) -> None:
    assert case["reads"] == 2
    (outcomes, final) = case["overlap"]
    assert case["overlap"] in case["serial"], (case["overlap"], case["serial"])
    succeeded = {TARGET[op] for op, out in zip((a, b), outcomes) if out == "ok"}
    if succeeded:
        assert final in succeeded
    else:
        assert final == start
    if case["lost"]:
        assert case["reread"]
        assert all(status == case["committed"] for status in case["reread"])


def test_cases_cover_every_start_and_ordered_pair():
    """매개변수가 시작 상태와 조작의 순서쌍 전부다(공허 통과 방어)."""
    assert len(CASES) == len(StrategyStatus) * len(OPS) * len(OPS) == 48
    assert len(set(CASE_IDS)) == len(CASES)


@pytest.mark.parametrize(("start", "a", "b"), CASES, ids=CASE_IDS)
async def test_overlapping_transitions_match_a_serial_order(registry, start, a, b):
    """겹친 두 전이의 결과·문구·최종 상태가 차례로 부른 결과의 하나와 같다."""
    case = await _run_case(registry, "c", start, a, b)
    _check_case(start, a, b, case)


async def test_losing_writer_rejudges_both_ways_on_the_latest_state(registry):
    """진 쪽은 이긴 쪽이 커밋한 상태를 다시 읽어 판정한다 — 허용·거부 모두 관측."""
    rejudged: dict[str, int] = {"ok": 0, "rejected": 0}
    for n, (start, a, b) in enumerate(CASES):
        case = await _run_case(registry, f"k{n}", start, a, b)
        _check_case(start, a, b, case)
        if case["lost"]:
            assert case["reread"] == [case["committed"]] * len(case["reread"])
            rejudged["ok" if case["loser"] else "rejected"] += 1
    assert rejudged["ok"] >= 1
    assert rejudged["rejected"] >= 1


def _longest_path(table: dict[StrategyStatus, set[StrategyStatus]]) -> int:
    def walk(state: StrategyStatus, seen: tuple[StrategyStatus, ...]) -> int:
        assert state not in seen, f"전이표에 순환이 있다: {seen + (state,)}"
        return max(
            (1 + walk(nxt, seen + (state,)) for nxt in table.get(state, set())),
            default=0,
        )

    return max(walk(state, ()) for state in table)


def test_transition_table_is_acyclic():
    """전이표가 비순환이라 진 쪽의 다시 쓰기가 끝난다 — 경로가 상태 수보다 짧다."""
    assert set(_ALLOWED_TRANSITIONS) == set(StrategyStatus)
    assert _longest_path(_ALLOWED_TRANSITIONS) < len(StrategyStatus)


class _Counting:
    """실제 DB 의 읽기·쓰기 호출 수를 센다."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.reads = 0
        self.writes = 0
        self._orig = {
            name: getattr(db, name)
            for name in ("fetch_one", "fetch_all", "execute", "execute_fetch_one")
        }

    def __enter__(self) -> _Counting:
        def wrap(name: str, kind: str) -> Callable[..., Awaitable[Any]]:
            async def call(*args: Any, **kwargs: Any) -> Any:
                setattr(self, kind, getattr(self, kind) + 1)
                return await self._orig[name](*args, **kwargs)

            return call

        self.db.fetch_one = wrap("fetch_one", "reads")  # type: ignore[method-assign]
        self.db.fetch_all = wrap("fetch_all", "reads")  # type: ignore[method-assign]
        self.db.execute = wrap("execute", "writes")  # type: ignore[method-assign]
        self.db.execute_fetch_one = wrap("execute_fetch_one", "writes")  # type: ignore[method-assign]
        return self

    def __exit__(self, *exc: object) -> None:
        for name in self._orig:
            self.db.__dict__.pop(name, None)


@pytest.mark.parametrize(
    ("start", "op", "final"),
    [
        (StrategyStatus.REGISTERED, "adopt", StrategyStatus.ADOPTED),
        (StrategyStatus.REGISTERED, "archive", StrategyStatus.ARCHIVED),
        (StrategyStatus.ADOPTED, "archive", StrategyStatus.ARCHIVED),
    ],
)
async def test_single_transition_reads_once_and_writes_once(registry, start, op, final):
    """겹치지 않는 허용 전이는 읽기 하나·쓰기 하나로 목표 상태가 된다."""
    sid = await _seed(registry, "one", start)
    with _Counting(registry._db) as counting:
        await OPS[op](registry, sid)
    assert (counting.reads, counting.writes) == (1, 1)
    assert await _status(registry, sid) == final


@pytest.mark.parametrize(
    ("start", "op", "error", "message"),
    [
        (
            StrategyStatus.ARCHIVED,
            "archive",
            "StrategyStatusTransitionError",
            "전환 불가: archived → archived (허용: )",
        ),
        (
            StrategyStatus.ADOPTED,
            "adopt",
            "StrategyStatusTransitionError",
            "전환 불가: adopted → adopted (허용: archived)",
        ),
        (
            StrategyStatus.ADOPTED,
            "set_registered",
            "StrategyStatusTransitionError",
            "전환 불가: adopted → registered (허용: archived)",
        ),
        (
            StrategyStatus.REGISTERED,
            "set_registered",
            "StrategyStatusTransitionError",
            "전환 불가: registered → registered (허용: adopted, archived)",
        ),
        (
            StrategyStatus.REGISTERED,
            "set_adopted",
            "StrategyAdoptionRequiresApprovalError",
            "전략 채택은 strategy_adopt 결재로만 할 수 있습니다: one_v1.0.0 "
            "(registered)",
        ),
    ],
)
async def test_single_rejected_transition_keeps_message_and_does_not_write(
    registry, start, op, error, message
):
    """겹치지 않는 거부는 문구가 그대로이고 읽기 하나에 쓰기가 없다."""
    sid = await _seed(registry, "one", start)
    with _Counting(registry._db) as counting:
        outcome = await _call(lambda: OPS[op](registry, sid))
    assert outcome == (error, message)
    assert (counting.reads, counting.writes) == (1, 0)
    assert await _status(registry, sid) == start


@pytest.mark.parametrize("op", sorted(OPS))
async def test_missing_strategy_is_still_not_found(registry, op):
    """없는 전략은 지금처럼 전략 없음으로 끝나고 쓰지 않는다."""
    with _Counting(registry._db) as counting:
        outcome = await _call(lambda: OPS[op](registry, "ghost_v1.0.0"))
    assert outcome == ("StrategyNotFoundError", "Strategy not found: ghost_v1.0.0")
    assert (counting.reads, counting.writes) == (1, 0)


async def _submit(store: ReportStore, report_id: str) -> None:
    await store.submit(
        StrategyReport(
            report_id=report_id,
            strategy_name="appr",
            strategy_version="1.0.0",
            strategy_path="appr.py",
            status=ReportStatus.SUBMITTED,
            submitted_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
    )


@pytest.mark.parametrize(
    ("first", "final", "r1", "notes", "message"),
    [
        (
            "archive",
            StrategyStatus.ARCHIVED,
            ReportStatus.SUBMITTED,
            0,
            "전환 불가: archived → adopted (허용: )",
        ),
        (
            "adopt_executor",
            StrategyStatus.ADOPTED,
            ReportStatus.ADOPTED,
            1,
            "전환 불가: adopted → adopted (허용: archived)",
        ),
    ],
)
async def test_losing_adopt_execution_fails_without_report_or_notification(
    db, registry, first, final, r1, notes, message
):
    """진 채택 실행은 실패로 끝나고, 그 결재의 리포트와 알림은 바뀌지 않는다."""
    store = ReportStore(db)
    await store.initialize()
    await _submit(store, "r-1")
    await _submit(store, "r-2")
    publish = AsyncMock()
    deps = SimpleNamespace(
        report_store=store,
        strategy_registry=registry,
        eventbus=SimpleNamespace(publish=publish),
    )
    adopt = build_executors(deps)["strategy_adopt"]  # type: ignore[arg-type]
    sid = await _seed(registry, "appr", StrategyStatus.REGISTERED)

    async def first_op() -> None:
        if first == "archive":
            await OPS["archive"](registry, sid)
        else:
            await adopt({"strategy_id": sid, "report_id": "r-1"})

    async def second_op() -> None:
        await adopt({"strategy_id": sid, "report_id": "r-2"})

    harness = _Overlap(db, sid)
    outcomes = await harness.run(first_op, second_op)

    assert outcomes == ("ok", ("StrategyStatusTransitionError", message))
    assert harness.lost
    assert await _status(registry, sid) == final
    report_1 = await store.get("r-1")
    report_2 = await store.get("r-2")
    assert report_1 is not None and report_2 is not None
    assert report_1.status == r1
    assert report_2.status == ReportStatus.SUBMITTED
    assert publish.await_count == notes
