"""「읽기는 최신 커밋을 본다」가 기대는 사실을 잠그는 구조 테스트 (#3764).

- 공유 읽기 연결에 닿는 함수가 ``READER_USERS`` 뿐이고, 조회하는 것은 ``_read`` 하나다.
- 읽기 도우미의 기다림은 하나이고, 읽기 하나가 읽기 스레드에 맡기는 일도 하나다.
- 그 일은 기다릴 수 없는 함수이고 커서를 ``finally`` 에서 닫는다. 질의와 함께 받은
  함수를 등록하는 일이 그것을 한 번 감싸고, 등록도 ``finally`` 에서 뗀다.
- 두 읽기 도우미에 넘기는 SQL은 조회뿐이다. 글자로 넘기는 자리는 첫 낱말로 보고,
  이름이나 식으로 넘기는 자리는 ``NAMED_SQL`` 로 잠그고 그 값의 첫 낱말도 본다.

알려진 한계: 이름으로 본다. 연결을 다른 이름으로 옮겨 밖에 내주는 꼴은 세지 않는다.
SQL에 덧붙인 뒤쪽의 글자는 보지 않는다(한 번에 여러 문장을 실행할 수는 없다).
"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from ante.core import Database
from tests.unit.contracts.test_signal_connect_steps import (
    _function,
    _scoped,
    _sources,
    steps,
)
from tests.unit.test_database_read_freshness import HOWS, use_old_reads

_DATABASE = "src/ante/core/database.py"
_BACKUP = "src/ante/db/backup.py"

READER_USERS = {
    (_DATABASE, "Database.__init__"),
    (_DATABASE, "Database.connect"),
    (_DATABASE, "Database.close"),
    (_DATABASE, "Database._get_reader"),
    (_DATABASE, "Database._read"),
}
"공유 읽기 연결의 이름(``_reader``, ``_get_reader``)이 나오는 함수."

OPENERS = {
    (_DATABASE, "Database._init_conn"),
    (_DATABASE, "Database._open_ro_conn"),
    (_BACKUP, "backup_db"),
}
"DB의 연결을 여는 함수. 백업은 자기 연결을 따로 연다."

STEPS = {
    "Database._read": ["self._get_reader", "conn._execute", "await call"],
    "Database.fetch_one": ["await self._read"],
    "Database.fetch_all": ["await self._read"],
}
WATCHED = frozenset({"self._get_reader", "self._get_writer", "conn._execute"})

NAMED_SQL = [
    ("src/ante/approval/service.py", "ApprovalService.count", "query"),
    ("src/ante/approval/service.py", "ApprovalService.list_approvals", "query"),
    (
        "src/ante/approval/service.py",
        "ApprovalService.list_invalid_type_requests",
        "query",
    ),
    ("src/ante/audit/logger.py", "AuditLogger.count", "sql"),
    ("src/ante/audit/logger.py", "AuditLogger.query", "sql"),
    ("src/ante/bot/desired_store.py", "DesiredStore.is_deleting", "_DELETING"),
    ("src/ante/bot/desired_store.py", "DesiredStore.load", "_LOAD"),
    (
        "src/ante/cli/commands/bot.py",
        "bot_info._run_info_fallback",
        "'SELECT b.*, ' + JOINED_FROM_BOTS"
        " + \" WHERE b.bot_id = ? AND b.status != 'deleted'\"",
    ),
    ("src/ante/cli/commands/bot.py", "bot_list._run_list_fallback", "_LIST_SQL"),
    (
        "src/ante/cli/commands/bot.py",
        "bot_list._run_list_fallback",
        "_LIST_SQL + ' AND b.account_id = ?'",
    ),
    ("src/ante/cli/commands/instrument.py", "instrument_list._run", "query"),
    ("src/ante/eventbus/history.py", "EventHistoryStore.count", "sql"),
    ("src/ante/eventbus/history.py", "EventHistoryStore.query", "sql"),
    ("src/ante/instrument/service.py", "InstrumentService.search", "query"),
    ("src/ante/report/store.py", "ReportStore.list_reports", "query"),
    ("src/ante/trade/order_tracker.py", "OrderTracker._rows", "sql"),
    ("src/ante/trade/performance.py", "PerformanceTracker._get_filled_trades", "query"),
    (
        "src/ante/trade/performance.py",
        "PerformanceTracker.count_filled_orders",
        "sql",
    ),
    ("src/ante/trade/performance.py", "PerformanceTracker.get_daily_summary", "query"),
    (
        "src/ante/trade/performance.py",
        "PerformanceTracker.get_monthly_summary",
        "query",
    ),
    ("src/ante/trade/performance.py", "PerformanceTracker.get_weekly_summary", "query"),
    ("src/ante/trade/recorder.py", "TradeRecorder.get_trades", "query"),
]

UNKNOWN = "?"


def name_sites(sources: dict[str, str], *names: str) -> set[tuple[str, str]]:
    """그 이름의 속성이나 같은 글자의 문자열이 나오는 (파일, 둘러싼 함수)."""
    return {
        (path, scope)
        for path, source in sources.items()
        if any(name in source for name in names)
        for scope, node in _scoped(source)
        if (isinstance(node, ast.Attribute) and node.attr in names)
        or (isinstance(node, ast.Constant) and node.value in names)
    }


def opener_sites(sources: dict[str, str]) -> set[tuple[str, str]]:
    """``sqlite3.connect`` 나 ``aiosqlite.connect`` 를 쓰는 (파일, 둘러싼 함수)."""
    return {
        (path, scope)
        for path, source in sources.items()
        if "sqlite" in source
        for scope, node in _scoped(source)
        if isinstance(node, ast.Attribute)
        and ast.unparse(node) in ("sqlite3.connect", "aiosqlite.connect")
    }


def _assigned(source: str, scope: str, name: str) -> list[ast.expr]:
    """그 함수나 (없으면) 모듈에서 그 이름에 넣는 값들(덧붙임은 뺀다)."""
    for where in (scope, ""):
        found = [
            node.value
            for at, node in _scoped(source)
            if at == where
            and isinstance(node, ast.Assign | ast.AnnAssign)
            and node.value is not None
            for target in (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            )
            if isinstance(target, ast.Name) and target.id == name
        ]
        if found:
            return found
    return []


def first_words(
    source: str, scope: str, sql: ast.expr, seen: frozenset[str] = frozenset()
) -> set[str]:
    """그 식이 낼 수 있는 SQL의 첫 낱말들. 알 수 없으면 ``?`` 를 담는다."""
    match sql:
        case ast.Constant(value=str(text)) if text.split():
            words = text.split()
            if words[0].upper() == "PRAGMA" and len(words) > 1:
                return {f"PRAGMA {words[1].split('(')[0]}"}
            return {words[0].upper()}
        case ast.JoinedStr(values=[first, *_]):
            return first_words(source, scope, first, seen)
        case ast.BinOp(left=left, op=ast.Add()):
            return first_words(source, scope, left, seen)
        case ast.Name(id=name) if name in seen:
            return set()
        case ast.Name(id=name):
            values = _assigned(source, scope, name)
            found = [first_words(source, scope, v, seen | {name}) for v in values]
            return set().union(*found) if found else {UNKNOWN}
    return {UNKNOWN}


def read_calls(
    sources: dict[str, str],
) -> tuple[list[tuple[str, str, ast.expr | None]], int]:
    """두 읽기 도우미를 부르는 (파일, 함수, 넘긴 SQL)과 그 이름이 나오는 수."""
    calls: list[tuple[str, str, ast.expr | None]] = []
    named = 0
    for path, source in sources.items():
        if not any(how in source for how in HOWS):
            continue
        for scope, node in _scoped(source):
            if isinstance(node, ast.Attribute) and node.attr in HOWS:
                named += 1
            elif isinstance(node, ast.Constant) and node.value in HOWS:
                named += 1
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in HOWS
            ):
                calls.append((path, scope, node.args[0] if node.args else None))
    return calls, named


def not_queries(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """조회가 아니거나 알 수 없는 SQL을 읽기 도우미에 넘기는 자리."""
    bad = []
    for path, scope, sql in read_calls(sources)[0]:
        words = {UNKNOWN} if sql is None else first_words(sources[path], scope, sql)
        if words - {"SELECT", "PRAGMA table_info"}:
            bad.append((path, scope, "/".join(sorted(words))))
    return bad


def named_sql(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """SQL을 글자가 아니라 이름이나 식으로 넘기는 자리."""
    return sorted(
        (path, scope, "" if sql is None else ast.unparse(sql))
        for path, scope, sql in read_calls(sources)[0]
        if not isinstance(sql, ast.Constant | ast.JoinedStr)
    )


def closes_in_finally(source: str) -> bool:
    """읽기 스레드의 일이 실행 바로 뒤의 ``finally`` 에서만 커서를 닫고 끝나는가."""
    function = _function(source, "_read_rows")
    if not isinstance(function, ast.FunctionDef):
        return False
    match function.body[1:]:
        case [ast.Assign() as opened, ast.Try(handlers=[], orelse=[]) as guarded]:
            return (
                ast.unparse(opened) == "cursor = conn.execute(sql, params)"
                and [ast.unparse(s) for s in guarded.finalbody] == ["cursor.close()"]
                and [type(s) for s in guarded.body] == [ast.Return]
            )
    return False


def removes_in_finally(source: str) -> bool:
    """감싼 일이 등록과 조회 하나뿐이고 등록을 ``finally`` 에서 떼는가."""
    function = _function(source, "_read_rows_with")
    if not isinstance(function, ast.FunctionDef):
        return False
    match function.body[1:]:
        case [ast.Try(handlers=[], orelse=[], body=[ast.For(), ast.Return()]) as made]:
            loop, returned = made.body
            [removed] = made.finalbody
            reads = [n for n in ast.walk(function) if ast.unparse(n) == "_read_rows"]
            return (
                ast.unparse(returned)
                == "return _read_rows(conn, sql, params, first_only)"
                and len(reads) == 1
                and ast.unparse(loop.body[0])
                == "conn.create_function(name, count, function)"
                and isinstance(removed, ast.For)
                and ast.unparse(removed.body[0])
                == "conn.create_function(name, count, None)"
            )
    return False


def test_only_the_listed_functions_touch_the_shared_reader() -> None:
    sources = _sources()
    assert name_sites(sources, "_reader", "_get_reader") == READER_USERS
    assert opener_sites(sources) == OPENERS


@pytest.mark.parametrize("function", STEPS)
def test_a_read_waits_once(function: str) -> None:
    assert steps(_sources()[_DATABASE], function, WATCHED) == STEPS[function]


def test_the_work_of_the_reader_thread_closes_its_cursor() -> None:
    source = _sources()[_DATABASE]
    assert closes_in_finally(source)
    assert removes_in_finally(source)
    [waited] = [
        node.value
        for node in ast.walk(_function(source, "Database._read"))
        if isinstance(node, ast.Await)
    ]
    assert isinstance(waited, ast.Call)
    assert ast.unparse(waited.args[0]) == "_read_rows_with"


def test_the_read_helpers_are_given_only_queries() -> None:
    sources = _sources()
    calls, named = read_calls(sources)
    assert calls and len(calls) == named, "부르지 않고 넘기는 자리가 있다"
    assert not_queries(sources) == []
    assert named_sql(sources) == NAMED_SQL


# ── 실행으로 센다 ──


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    made = Database(str(tmp_path / "reads.db"))
    await made.connect()
    try:
        yield made
    finally:
        await asyncio.wait_for(made.close(), 5)


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize(("old", "jobs"), [(False, 1), (True, 3)], ids=["now", "old"])
async def test_a_read_gives_the_reader_thread_one_job(
    db: Database, monkeypatch: pytest.MonkeyPatch, how: str, old: bool, jobs: int
) -> None:
    if old:
        use_old_reads(monkeypatch)
    reader: Any = db._get_reader()
    real, given = reader._execute, []

    async def counted(job: Any, *args: Any, **kwargs: Any) -> Any:
        given.append(job)
        return await real(job, *args, **kwargs)

    monkeypatch.setattr(reader, "_execute", counted)
    await getattr(db, how)("SELECT 1 AS a UNION SELECT 2")
    assert len(given) == jobs


# ── 대조군 ──


def _with(old: str, new: str, path: str = _DATABASE) -> dict[str, str]:
    sources = _sources()
    assert sources[path].count(old) == 1, old
    return {**sources, path: sources[path].replace(old, new)}


def _probe(line: str) -> dict[str, str]:
    source = f"async def probe(self, db, sql):\n    {line}\n"
    return {**_sources(), "probe.py": source}


@pytest.mark.parametrize(
    "line",
    [
        "return db._reader",
        "return db._get_reader()",
        "return getattr(db, '_reader')",
    ],
)
def test_control_another_user_of_the_reader_is_caught(line: str) -> None:
    found = name_sites(_probe(line), "_reader", "_get_reader")
    assert found - READER_USERS == {("probe.py", "probe")}


def test_control_another_connection_is_caught() -> None:
    found = opener_sites(_probe("return sqlite3.connect(db)"))
    assert found - OPENERS == {("probe.py", "probe")}


@pytest.mark.parametrize(
    ("function", "old", "new"),
    [
        (
            "Database._read",
            "        return [dict(row) for row in rows]\n\n    async def fetch_one(",
            "        await asyncio.sleep(0)\n"
            "        return [dict(row) for row in rows]\n\n    async def fetch_one(",
        ),
        (
            "Database.fetch_one",
            "        rows = await self._read(sql, params, first_only=True)\n",
            "        async with self._write_lock:\n"
            "            rows = await self._read(sql, params, first_only=True)\n",
        ),
        (
            "Database.fetch_all",
            "        return await self._read("
            "sql, params, first_only=False, functions=functions)\n",
            "        async with self._get_reader().execute(sql, params) as cursor:\n"
            "            return [dict(row) for row in await cursor.fetchall()]\n",
        ),
    ],
)
def test_control_another_wait_is_caught(function: str, old: str, new: str) -> None:
    source = _with(old, new)[_DATABASE]
    assert steps(source, function, WATCHED) != STEPS[function]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("    finally:\n        cursor.close()\n", "    finally:\n        pass\n"),
        (
            "    finally:\n        cursor.close()\n",
            "    except ValueError:\n        cursor.close()\n        raise\n",
        ),
    ],
)
def test_control_a_cursor_left_open_is_caught(old: str, new: str) -> None:
    assert not closes_in_finally(_with(old, new)[_DATABASE])


def test_control_a_function_left_registered_is_caught() -> None:
    old = "            conn.create_function(name, count, None)\n"
    assert not removes_in_finally(_with(old, "            pass\n")[_DATABASE])


@pytest.mark.parametrize(
    ("line", "word"),
    [
        ("return await db.fetch_one('INSERT INTO t VALUES (1) RETURNING v')", "INSERT"),
        ("return await db.fetch_all(f'DELETE FROM {sql} RETURNING v')", "DELETE"),
        (
            "return await db.fetch_all('WITH c AS (SELECT 1) UPDATE t SET v = 1')",
            "WITH",
        ),
        ("return await db.fetch_one('PRAGMA journal_mode=DELETE')", None),
        ("return await db.fetch_one(sql)", UNKNOWN),
        ("return await db.fetch_one(sql=sql)", UNKNOWN),
    ],
)
def test_control_a_write_given_to_a_read_helper_is_caught(
    line: str, word: str | None
) -> None:
    [(path, scope, seen)] = not_queries(_probe(line))
    assert (path, scope) == ("probe.py", "probe")
    assert seen == word or (word is None and seen.startswith("PRAGMA"))


def test_control_a_write_behind_a_listed_name_is_caught() -> None:
    path = "src/ante/bot/desired_store.py"
    [value] = _assigned(_sources()[path], "DesiredStore.load", "_LOAD")
    text = ast.get_source_segment(_sources()[path], value)
    assert text is not None
    sources = _with(text, repr("DELETE FROM bot_desired RETURNING *"), path)
    assert not_queries(sources) == [(path, "DesiredStore.load", "DELETE")]
    assert named_sql(sources) == NAMED_SQL


def test_control_a_helper_handed_over_without_a_call_is_caught() -> None:
    for line in ("return db.fetch_one", "return getattr(db, 'fetch_all')"):
        calls, named = read_calls(_probe(line))
        assert named == len(calls) + 1
