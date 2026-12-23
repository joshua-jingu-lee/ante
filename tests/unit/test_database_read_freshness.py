"""커밋이 끝난 뒤 시작한 읽기는 다른 읽기와 무관하게 그 커밋을 본다 (#3764).

``Database.fetch_one`` 과 ``Database.fetch_all`` 을 실제 SQLite 파일 위에서 본다. 다른
읽기와의 겹침, 취소된 읽기의 뒤, 실패한 읽기의 뒤, 읽기 전용 연결의 칸을 둔다.

이 틀이 결함을 드러낼 수 있는지는 대조 칸이 늘 단언한다: 고치기 전의 꼴을 그대로 옮긴
``OLD_READS`` 는 같은 틀에서 옛 값을 본다. 대조가 서지 않으면 나머지 칸은 증거가 아니다.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from ante.core import Database

HOWS = ("fetch_one", "fetch_all")
WAIT = 5.0
LIMIT = 20.0
"겹친 채로 도는 본문의 상한. 넘으면 그 읽기를 놓고 실패한다."
LONG = (
    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 9)"
    " SELECT x, (SELECT COUNT(*) FROM sqlite_master) FROM c"
)
"붙드는 읽기의 조회: 여러 행이고 DB의 파일을 읽는다."


# ── 틀 ──


async def _old_fetch_one(
    self: Database, sql: str, params: tuple[Any, ...] = ()
) -> dict[str, Any] | None:
    async with self._get_reader().execute(sql, params) as cursor:
        row = await cursor.fetchone()
        return dict(row) if row else None


async def _old_fetch_all(
    self: Database, sql: str, params: tuple[Any, ...] = ()
) -> list[dict[str, Any]]:
    async with self._get_reader().execute(sql, params) as cursor:
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


OLD_READS: dict[str, Callable[..., Coroutine[Any, Any, Any]]] = {
    "fetch_one": _old_fetch_one,
    "fetch_all": _old_fetch_all,
}
"고치기 전의 읽기 도우미의 꼴. 대조에만 쓴다."


def use_old_reads(patch: pytest.MonkeyPatch, *hows: str) -> None:
    """``Database`` 의 읽기 도우미를 고치기 전의 꼴로 바꾼다(기본은 둘 다)."""
    for how in hows or HOWS:
        patch.setattr(Database, how, OLD_READS[how])


class Held:
    """읽기의 코루틴을 읽기 스레드의 답 ``answers`` 개 뒤에 세운다."""

    def __init__(self, coro: Coroutine[Any, Any, Any], answers: int = 1) -> None:
        self.coro = coro
        self.left = answers
        self.at = asyncio.Event()
        self.go = asyncio.Event()

    async def run(self) -> Any:
        steps = self.coro.__await__()
        try:
            while True:
                try:
                    waiting = steps.send(None)
                except StopIteration as end:
                    return end.value
                assert getattr(waiting, "_asyncio_future_blocking", None) is True, (
                    "asyncio가 기다림을 알리는 꼴이 바뀌었다 — 이 틀을 고쳐야 한다"
                )
                waiting._asyncio_future_blocking = False
                await asyncio.wait([waiting])
                self.left -= 1
                if self.left == 0:
                    self.at.set()
                    await self.go.wait()
        finally:
            self.at.set()
            self.coro.close()


@asynccontextmanager
async def overlapped(
    db: Database, how: str = "fetch_all", answers: int = 1, sql: str = LONG
) -> AsyncIterator[None]:
    """본문이 도는 동안 공유 읽기 연결에 다른 읽기 하나가 끝나지 않은 채 있다."""
    held = Held(getattr(db, how)(sql), answers)
    task = asyncio.create_task(held.run())
    try:
        await asyncio.wait_for(held.at.wait(), WAIT)
        async with asyncio.timeout(LIMIT):
            yield
    finally:
        held.go.set()
        await asyncio.wait_for(task, WAIT)


class Mark:
    """읽기 스레드가 조회의 안에 들어온 것을 알리는 SQL 함수 ``mark()``."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.seen = asyncio.Event()

    @classmethod
    async def on(cls, db: Database) -> Mark:
        """그 DB의 읽기 연결에 한 번 등록한다(조회가 열려 있으면 등록할 수 없다)."""
        made = cls()
        await db._get_reader().create_function("mark", 0, made)
        return made

    def __call__(self) -> int:
        self.loop.call_soon_threadsafe(self.seen.set)
        return 0


async def cancelled(db: Database, how: str, mark: Mark) -> None:
    """읽기 하나를 취소하고 읽기 스레드가 그 조회를 시작한 것까지 본다."""
    mark.seen.clear()
    task = asyncio.create_task(getattr(db, how)("SELECT v, mark() FROM t"))
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.wait([task], timeout=WAIT)
    assert task.cancelled()
    await asyncio.wait_for(mark.seen.wait(), WAIT)


async def value(db: Database, how: str) -> int:
    """``t`` 의 값을 그 도우미로 읽는다."""
    if how == "fetch_one":
        row = await db.fetch_one("SELECT v FROM t")
        assert row is not None
        return int(row["v"])
    [only] = await db.fetch_all("SELECT v FROM t")
    return int(only["v"])


async def write(db: Database, new: int) -> None:
    await db.execute("UPDATE t SET v = ?", (new,))


# ── 픽스처 ──


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    made = Database(str(tmp_path / "fresh.db"))
    await made.connect()
    try:
        await made.execute_script(
            "CREATE TABLE t(v INTEGER); INSERT INTO t VALUES (0);"
            "CREATE TABLE bad(id INTEGER PRIMARY KEY, x TEXT);"
            "INSERT INTO bad(x) VALUES (CAST(x'ff' AS TEXT)), ('ok');"
        )
        yield made
    finally:
        await asyncio.wait_for(made.close(), WAIT)


@pytest.fixture
async def read_only(db: Database, tmp_path: Path) -> AsyncIterator[Database]:
    made = Database(str(tmp_path / "fresh.db"), read_only=True)
    await made.connect()
    try:
        yield made
    finally:
        await asyncio.wait_for(made.close(), WAIT)


# ── 대조: 이 틀에서 고치기 전의 꼴은 옛 값을 본다 ──


@pytest.mark.parametrize("held", HOWS)
@pytest.mark.parametrize("read", HOWS)
@pytest.mark.parametrize("count", [1, 4, 8])
async def test_control_the_old_read_is_stale_in_an_overlap(
    db: Database, monkeypatch: pytest.MonkeyPatch, held: str, read: str, count: int
) -> None:
    use_old_reads(monkeypatch)
    async with AsyncExitStack() as stack:
        for _ in range(count):
            await stack.enter_async_context(overlapped(db, held))
        await write(db, 1)
        assert await value(db, read) == 0
    assert await value(db, read) == 1


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("read", HOWS)
async def test_control_the_old_read_is_stale_after_a_cancelled_read(
    db: Database, monkeypatch: pytest.MonkeyPatch, how: str, read: str
) -> None:
    use_old_reads(monkeypatch)
    await cancelled(db, how, await Mark.on(db))
    await write(db, 1)
    assert await value(db, read) == 0
    assert await value(db, read) == 1


@pytest.mark.parametrize("how", HOWS)
async def test_control_the_old_read_is_stale_on_a_read_only_connection(
    db: Database, read_only: Database, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    use_old_reads(monkeypatch)
    async with overlapped(read_only, how):
        await write(db, 1)
        assert await value(read_only, how) == 0


# ── 읽기는 최신 커밋을 본다 ──


@pytest.mark.parametrize("held", HOWS)
@pytest.mark.parametrize("read", HOWS)
@pytest.mark.parametrize("answers", [1, 2, 3])
@pytest.mark.parametrize("count", [1, 4, 8])
async def test_an_overlapped_read_sees_the_commit(
    db: Database, held: str, read: str, answers: int, count: int
) -> None:
    async with AsyncExitStack() as stack:
        for _ in range(count):
            await stack.enter_async_context(overlapped(db, held, answers))
        for new in (1, 2):
            await write(db, new)
            assert await value(db, read) == new


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("read", HOWS)
async def test_the_read_after_a_cancelled_read_sees_the_commit(
    db: Database, how: str, read: str
) -> None:
    await cancelled(db, how, await Mark.on(db))
    await write(db, 1)
    assert await value(db, read) == 1


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("read", HOWS)
async def test_the_read_after_a_failed_read_sees_the_commit(
    db: Database, how: str, read: str
) -> None:
    with pytest.raises(sqlite3.OperationalError, match="UTF-8") as kept:
        await getattr(db, how)("SELECT x FROM bad ORDER BY id")
    await write(db, 1)
    assert await value(db, read) == 1
    assert kept.value.__traceback__ is not None


@pytest.mark.parametrize("held", HOWS)
@pytest.mark.parametrize("read", HOWS)
async def test_a_read_only_connection_sees_the_commit_of_another_connection(
    db: Database, read_only: Database, held: str, read: str
) -> None:
    mark = await Mark.on(read_only)
    async with overlapped(read_only, held):
        await write(db, 1)
        assert await value(read_only, read) == 1
    await cancelled(read_only, held, mark)
    await write(db, 2)
    assert await value(read_only, read) == 2


@pytest.mark.parametrize("how", HOWS)
async def test_a_read_in_a_transaction_does_not_see_its_own_change(
    db: Database, how: str
) -> None:
    async with db.transaction():
        await write(db, 1)
        assert await value(db, how) == 0
    assert await value(db, how) == 1


# ── 반환의 꼴과 예외 ──


async def test_the_shape_of_the_answers(db: Database) -> None:
    assert await db.fetch_one("SELECT v FROM t WHERE v = ?", (9,)) is None
    assert await db.fetch_all("SELECT v FROM t WHERE v = ?", (9,)) == []
    assert await db.fetch_one("SELECT 1 AS a, 2 AS b") == {"a": 1, "b": 2}
    assert await db.fetch_all("SELECT 1 AS a UNION SELECT 2") == [{"a": 1}, {"a": 2}]


async def test_fetch_one_takes_only_the_first_row(db: Database) -> None:
    assert await db.fetch_one("SELECT x FROM bad ORDER BY id DESC") == {"x": "ok"}


@pytest.mark.parametrize("how", HOWS)
async def test_the_errors_of_a_read_keep_their_types(db: Database, how: str) -> None:
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        await getattr(db, how)("SELECT 1 FROM nowhere")
    with pytest.raises(sqlite3.ProgrammingError):
        await getattr(db, how)("SELECT ?")
    assert await value(db, how) == 0
