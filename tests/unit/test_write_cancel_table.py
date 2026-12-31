"""쓰기의 단위는 어느 자리의 취소에도 반쯤 남지 않고 다음 쓰기를 막지 않는다 (#3902).

실제 DB 파일과 DB 스레드 위에서 쓰기의 단위마다 기다리는 자리를 틀이 세고, 자리마다
취소를 넣은 뒤 다음 쓰기를 한다. 취소의 때는 둘이다. 답이 오기 전은 DB 스레드의 일을
문으로 붙든 채 취소하고, 답이 온 뒤는 그 일의 future에 태스크보다 먼저 단 완료 콜백에서
취소한다. 정리가 맡긴 일마다 한 번 더 취소하는 칸과, 취소의 예외를 다음 쓰기까지 쥐는
칸을 둔다.

이 틀이 결함을 드러낼 수 있는지는 대조가 늘 단언한다: 고치기 전의 꼴을 그대로 옮긴
``OLD_WRITES`` 는 행을 낸 실행의 답이 온 뒤의 취소에서만, 예외를 쥔 동안만 붉다.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable, Coroutine, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from ante.core import Database
from tests.unit._async_test_utils import until
from tests.unit._one_test import in_one_test

WAIT = 10.0
BEFORE, AFTER = "답의 앞", "답의 뒤"
WHENS = (BEFORE, AFTER)
LOCK = 0
"쓰기 잠금의 기다림의 자리. DB 스레드의 일은 1부터 센다."

type Rows = list[tuple[int, str]]
type Write = Callable[[Database], Coroutine[Any, Any, Any]]

SEED: Rows = [(1, "seed"), (2, "seed"), (3, "seed")]
INSERT = "INSERT INTO t(who) VALUES ('unit')"
ONE = f"{INSERT} RETURNING id"
MANY = "UPDATE t SET who = 'unit' WHERE who = 'seed' RETURNING id"
NONE = "UPDATE t SET who = 'unit' WHERE who = 'nobody' RETURNING id"
NEXT = "INSERT INTO t(who) VALUES ('next')"
YIELDING = frozenset({ONE, MANY})
"행을 내는 문장."


# ── 고치기 전의 꼴 ──


async def _old_fetch_one(
    self: Database, sql: str, params: tuple[Any, ...] = ()
) -> dict[str, Any] | None:
    conn = self._get_writer()
    if self._in_transaction:
        async with conn.execute(sql, params) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None
    async with self._write_lock:
        try:
            async with conn.execute(sql, params) as cursor:
                row = await cursor.fetchone()
                result = dict(row) if row else None
            await conn.commit()
        except BaseException:
            await self._best_effort_rollback(conn)
            raise
    return result


async def _old_fetch_all(
    self: Database, sql: str, params: tuple[Any, ...] = ()
) -> list[dict[str, Any]]:
    conn = self._get_writer()
    if self._in_transaction:
        async with conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]
    async with self._write_lock:
        try:
            async with conn.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
                result = [dict(row) for row in rows]
            await conn.commit()
        except BaseException:
            await self._best_effort_rollback(conn)
            raise
    return result


OLD_WRITES: dict[str, Callable[..., Coroutine[Any, Any, Any]]] = {
    "execute_fetch_one": _old_fetch_one,
    "execute_fetch_all": _old_fetch_all,
}
"고치기 전의 행을 돌려받는 쓰기의 꼴. 대조와 견줌에만 쓴다."


def use_old_writes(patch: pytest.MonkeyPatch) -> None:
    for how, old in OLD_WRITES.items():
        patch.setattr(Database, how, old)


# ── 쓰기의 단위와 다음 쓰기 ──


async def _mixed(db: Database) -> None:
    async with db.transaction():
        await db.execute(INSERT)
        await db.execute_fetch_one(ONE)
        await db.execute_fetch_one(NONE)
        await db.execute_fetch_all(MANY)


async def _next_transaction(db: Database) -> None:
    async with db.transaction():
        await db.execute(NEXT)


UNITS: dict[str, Write] = {
    "execute": lambda db: db.execute(INSERT),
    "fetch_one의 한 행": lambda db: db.execute_fetch_one(ONE),
    "fetch_one의 여러 행": lambda db: db.execute_fetch_one(MANY),
    "fetch_one의 없음": lambda db: db.execute_fetch_one(NONE),
    "fetch_all의 한 행": lambda db: db.execute_fetch_all(ONE),
    "fetch_all의 여러 행": lambda db: db.execute_fetch_all(MANY),
    "fetch_all의 없음": lambda db: db.execute_fetch_all(NONE),
    "execute_script": lambda db: db.execute_script(f"{INSERT}; {INSERT};"),
    "transaction": _mixed,
}
NEXTS: dict[str, Write] = {
    "execute": lambda db: db.execute(NEXT),
    "execute_fetch_one": lambda db: db.execute_fetch_one(f"{NEXT} RETURNING id"),
    "transaction": _next_transaction,
    "execute_script": lambda db: db.execute_script(f"{NEXT};"),
}


# ── 취소의 주입 ──


class Cut(NamedTuple):
    """``site`` 번째 자리의 취소."""

    site: int
    when: str


class Cell(NamedTuple):
    """표의 칸 하나."""

    unit: str
    cuts: tuple[Cut, ...]
    held: bool
    next: str


class Injector:
    """쓰기 연결의 줄 앞에 서서 한 태스크가 맡긴 일을 세고 정한 자리에서 취소한다."""

    def __init__(self, db: Database, cuts: tuple[Cut, ...]) -> None:
        self._writer: Any = db._get_writer()
        self._real = self._writer._tx
        self._cuts = {cut.site: cut.when for cut in cuts}
        self._gates: list[threading.Event] = []
        self.task: asyncio.Task[Any] | None = None
        self.jobs: list[str] = []
        self.hits: list[Cut] = []
        self._writer._tx = self

    def put_nowait(self, item: tuple[asyncio.Future[Any], Any]) -> None:
        future, job = item
        if self.task is not None and asyncio.current_task() is self.task:
            texts = [one for one in getattr(job, "args", ()) if isinstance(one, str)]
            self.jobs.append(texts[0] if texts else job.func.__name__)
            when = self._cuts.get(len(self.jobs))
            if when is not None:
                job = self._cut(Cut(len(self.jobs), when), future, job)
        self._real.put_nowait((future, job))

    def _cut(self, cut: Cut, future: asyncio.Future[Any], job: Any) -> Any:
        assert self.task is not None
        if cut.when == AFTER:
            future.add_done_callback(lambda done: self._answered(cut, done))
            return job
        gate = threading.Event()
        self._gates.append(gate)
        future.add_done_callback(lambda done: self._refused(cut, done, gate))
        asyncio.get_running_loop().call_soon(self.task.cancel)

        def gated() -> Any:
            assert gate.wait(WAIT), "취소가 닿지 않아 문이 열리지 않았다"
            return job()

        return gated

    def _answered(self, cut: Cut, done: asyncio.Future[Any]) -> None:
        assert self.task is not None
        if not done.cancelled() and self.task.cancel():
            self.hits.append(cut)

    def _refused(
        self, cut: Cut, done: asyncio.Future[Any], gate: threading.Event
    ) -> None:
        if done.cancelled():
            self.hits.append(cut)
        gate.set()

    def restore(self) -> None:
        for gate in self._gates:
            gate.set()
        self._writer._tx = self._real


async def _cut_at_the_lock(db: Database, start: Callable[[], Any], when: str) -> None:
    """잠금을 쥔 채 단위를 띄우고, 놓기 전이나 놓은 바로 뒤에 취소한다."""
    lock = db._write_lock
    await lock.acquire()
    try:
        task = start()
        await until(lambda: lock._waiters, "쓰기 잠금의 기다림", seconds=WAIT)
        if when == BEFORE:
            assert task.cancel()
            await asyncio.wait({task}, timeout=WAIT)
    finally:
        lock.release()
    if when == AFTER:
        assert task.cancel()


async def cut_unit(
    db: Database, unit: Write, cuts: tuple[Cut, ...], keep: list[BaseException]
) -> Injector:
    """단위 하나를 돌리며 취소한다. 취소의 예외는 ``keep`` 에 담는다."""
    injector = Injector(db, cuts)

    async def run() -> None:
        try:
            await unit(db)
        except asyncio.CancelledError as cancelled:
            keep.append(cancelled)

    def start() -> asyncio.Task[None]:
        injector.task = asyncio.create_task(run())
        return injector.task

    try:
        if cuts and cuts[0].site == LOCK:
            await _cut_at_the_lock(db, start, cuts[0].when)
            injector.hits.append(cuts[0])
        else:
            start()
        assert injector.task is not None
        await asyncio.wait({injector.task}, timeout=WAIT)
        assert injector.task.done(), "단위가 기한 안에 끝나지 않았다"
        injector.task.result()
    finally:
        injector.restore()
    return injector


# ── 칸 하나 ──


async def _opened(path: Path) -> Database:
    db = Database(str(path))
    await db.connect()
    await db.execute_script(
        "CREATE TABLE t(id INTEGER PRIMARY KEY, who TEXT);"
        "INSERT INTO t(who) VALUES ('seed'), ('seed'), ('seed');"
    )
    return db


def _elsewhere(path: Path) -> Rows:
    """다른 연결에서 보이는 행."""
    with closing(sqlite3.connect(path)) as other:
        return [(int(a), str(b)) for a, b in other.execute("SELECT id, who FROM t")]


def _file_is_locked(path: Path) -> bool:
    """어느 연결이 파일의 쓰기 잠금을 쥐고 있는가."""
    with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as other:
        try:
            other.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return True
        other.execute("ROLLBACK")
    return False


def _only(rows: Rows, whose: str) -> int:
    return sum(who == whose for _, who in rows)


async def _whole(path: Path, unit: Write) -> tuple[Rows, list[str]]:
    """끊지 않은 단위가 남기는 행과 맡긴 일의 이름."""
    db = await _opened(path)
    try:
        injector = await cut_unit(db, unit, (), keep := [])
        assert not keep
        return _elsewhere(path), injector.jobs
    finally:
        await asyncio.wait_for(db.close(), WAIT)


async def run_cell(path: Path, cell: Cell, whole: Rows) -> tuple[list[str], list[str]]:
    """칸 하나의 어긋난 것과 맡긴 일의 이름."""
    found: list[str] = []
    kept: list[BaseException] = []
    db = await _opened(path)
    try:
        injector = await cut_unit(db, UNITS[cell.unit], cell.cuts, kept)
        assert injector.hits == list(cell.cuts), f"닿은 취소 {injector.hits}"
        assert len(kept) == 1, "취소가 올라오지 않았다"
        if not cell.held:
            kept.clear()
        if db._write_lock.locked() or db._txn_owner is not None:
            found.append("쓰기의 잠금이나 트랜잭션의 주인이 남았다")
        try:
            await asyncio.wait_for(NEXTS[cell.next](db), WAIT)
        except sqlite3.Error as error:
            found.append(f"다음 쓰기의 실패: {error}")
        if db._get_writer().in_transaction:
            found.append("열린 트랜잭션이 남았다")
        if _file_is_locked(path):
            found.append("파일의 쓰기 잠금이 남았다")
        rows = _elsewhere(path)
        if _only(rows, "next") != 1:
            found.append("다음 쓰기가 다른 연결에서 보이지 않는다")
        left = [row for row in rows if row[1] != "next"]
        if left not in _allowed(cell, injector.jobs, whole):
            found.append(f"단위가 남긴 행 {left}")
        return found, injector.jobs
    finally:
        kept.clear()
        await asyncio.wait_for(db.close(), WAIT)


def _allowed(cell: Cell, jobs: list[str], whole: Rows) -> list[Rows]:
    """그 칸에서 단위가 남겨도 되는 행. 커밋을 기다리다 끊긴 칸만 둘이다."""
    site = cell.cuts[0].site
    if site == LOCK:
        return [SEED]
    if cell.unit == "execute_script":
        return [whole]
    return [SEED, whole] if jobs[site - 1].upper() == "COMMIT" else [SEED]


# ── 표 ──


class Table(NamedTuple):
    """단위 하나의 표: 칸마다의 어긋난 것과 끊긴 자리의 일의 이름."""

    found: dict[Cell, list[str]]
    at: dict[Cell, str]

    @property
    def red(self) -> dict[Cell, list[str]]:
        return {cell: found for cell, found in self.found.items() if found}


async def table(folder: Path, unit: str) -> Table:
    """단위의 자리마다의 취소의 표. 두 번째 취소의 자리는 정리가 맡긴 일 전부다."""
    whole, jobs = await _whole(folder / "whole.db", UNITS[unit])
    assert jobs, "기다리는 자리가 없다"
    made = Table({}, {})
    paths: Iterator[Path] = (folder / f"{n}.db" for n in range(1_000_000))

    async def run(cuts: tuple[Cut, ...]) -> int:
        given = 0
        for held in (True, False):
            for name in NEXTS:
                cell = Cell(unit, cuts, held, name)
                found, seen = await run_cell(next(paths), cell, whole)
                made.found[cell] = found
                site = cuts[0].site
                made.at[cell] = "" if site == LOCK else seen[site - 1]
                given = len(seen)
        return given

    for site in range(LOCK, len(jobs) + 1):
        for when in WHENS:
            given = await run((first := Cut(site, when),))
            for again in range(site + 1, given + 1) if site != LOCK else ():
                for second in WHENS:
                    await run((first, Cut(again, second)))
    return made


@in_one_test("unit", UNITS)
def test_a_write_cut_anywhere_is_whole_and_the_next_write_lands(
    tmp_path: Path, unit: str
) -> None:
    made = asyncio.run(table(tmp_path, unit))
    assert made.red == {}


@in_one_test("unit", UNITS)
def test_control_the_old_writes_break_the_next_write_only_after_a_row(
    tmp_path: Path, unit: str
) -> None:
    with pytest.MonkeyPatch.context() as patch:
        use_old_writes(patch)
        made = asyncio.run(table(tmp_path, unit))
    expected = {
        cell
        for cell, job in made.at.items()
        if job in YIELDING and cell.cuts[0].when == AFTER and cell.held
    }
    assert set(made.red) == (expected if unit != "execute_script" else set())
    assert bool(made.red) == (
        unit == "transaction" or unit.endswith(("한 행", "러 행"))
    )
