"""취소된 쓰기가 다음 쓰기를 막지 않게 하는 사실을 잠그는 구조 테스트 (#3902).

- ``Database`` 에서 커서로 행을 받는 메서드가 읽기 전용 연결의 확인(``_probe_ro_conn``)
  뿐이다. 커서가 이벤트 루프로 나오면 취소가 열린 문장을 남길 수 있다.
- 행을 돌려받는 쓰기 둘은 ``_write_rows`` 만 쓰고, 그것은 ``_read_rows`` 하나를 DB
  스레드에 맡긴다. ``_read_rows`` 는 커서를 ``finally`` 에서 닫는다.
- ``Database.execute`` 에 넘기는 SQL은 행을 내지 않는다. 그 문장의 커서는 닫지 않고
  버린다. 이름으로 넘긴 SQL은 그 값까지 보고, 값을 알 수 없으면 실패한다.

알려진 한계: 받는 쪽은 이름으로 본다. ``conn`` 처럼 ``DATABASES`` 밖의 이름으로 부르는
``execute`` 는 ``database.py`` 밖에 없음을 센다.
"""

from __future__ import annotations

import ast
import re

import pytest

from tests.unit.contracts.test_database_reads import closes_in_finally
from tests.unit.contracts.test_signal_connect_steps import (
    _function,
    _scoped,
    _sources,
)

_DATABASE = "src/ante/core/database.py"
DATABASES = frozenset({"db", "_db", "database", "_database"})
WRITES = {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER", "DROP"}
"``Database.execute`` 에 넘기는 SQL의 첫 낱말. 어느 것도 스스로 행을 내지 않는다."
FETCHES = frozenset({"fetchone", "fetchmany", "fetchall", "cursor", "execute_fetchall"})
PROBE = "Database._probe_ro_conn"
RETURNERS = ("Database.execute_fetch_one", "Database.execute_fetch_all")
UNKNOWN = "\0"


def cursor_users(source: str) -> set[str]:
    """``Database`` 에서 실행이 준 커서를 버리지 않거나 커서로 행을 받는 메서드."""
    dropped = {
        id(node.value.value)
        for _, node in _scoped(source)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Await)
    }
    return {
        scope
        for scope, node in _scoped(source)
        if scope.startswith("Database.")
        and (
            (isinstance(node, ast.Attribute) and node.attr in FETCHES)
            or (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute"
                and id(node) not in dropped
            )
        )
    }


def users(source: str, name: str) -> list[str]:
    """그 이름을 쓰는 함수들(쓰는 수만큼, 정의는 뺀다)."""
    return sorted(
        scope
        for scope, node in _scoped(source)
        if (isinstance(node, ast.Name) and node.id == name)
        or (isinstance(node, ast.Attribute) and node.attr == name)
    )


def _values(
    source: str, scope: str, name: str
) -> tuple[list[ast.expr], list[ast.expr]]:
    """그 함수나 (없으면) 모듈에서 그 이름에 넣거나 도는 값들과, 덧붙이는 값들."""
    for where in (scope, ""):
        given: list[ast.expr] = []
        added: list[ast.expr] = []
        for at, node in _scoped(source):
            if at != where:
                continue
            match node:
                case ast.Assign(targets=targets, value=value) if _names(name, *targets):
                    given.append(value)
                case ast.AnnAssign(target=target, value=ast.expr() as value) if _names(
                    name, target
                ):
                    given.append(value)
                case ast.AugAssign(target=target, value=value) if _names(name, target):
                    added.append(value)
                case ast.For(target=target, iter=turned) if _names(name, target):
                    spread = isinstance(turned, ast.Tuple | ast.List)
                    given += turned.elts if spread else [turned]  # type: ignore[attr-defined]
        if given:
            return given, added
    return [], []


def _names(name: str, *targets: ast.expr) -> bool:
    return any(isinstance(one, ast.Name) and one.id == name for one in targets)


def texts(
    source: str, scope: str, sql: ast.expr, seen: frozenset[str] = frozenset()
) -> set[str]:
    """그 식이 낼 수 있는 글자들. 알 수 없는 조각은 ``UNKNOWN`` 이다."""

    def joined(parts: list[ast.expr], *, maybe: bool = False) -> set[str]:
        ends = {""}
        for part in parts:
            more = texts(source, scope, part, seen)
            ends = {e + m for e in ends for m in (more | {""} if maybe else more)}
        return ends

    match sql:
        case ast.Constant(value=str(text)):
            return {text}
        case ast.JoinedStr(values=parts):
            return joined(parts)
        case ast.FormattedValue(value=inner):
            return texts(source, scope, inner, seen)
        case ast.BinOp(left=left, op=ast.Add(), right=right):
            return joined([left, right])
        case ast.Name(id=name) if name not in seen:
            seen = seen | {name}
            given, added = _values(source, scope, name)
            tails = joined(added, maybe=True)
            return {
                head + tail
                for one in given
                for head in texts(source, scope, one, seen)
                for tail in tails
            } or {UNKNOWN}
    return {UNKNOWN}


def gives_rows(source: str, scope: str, sql: ast.expr | None) -> str:
    """그 SQL이 행을 낼 수 있거나 알 수 없는 까닭. 내지 않으면 빈 글자다."""
    found = {UNKNOWN} if sql is None else texts(source, scope, sql)
    if any(UNKNOWN in one for one in found):
        return "모름"
    if any((one.split() or [""])[0].upper() not in WRITES for one in found):
        return "첫 낱말"
    returning = any(re.search(r"\bRETURNING\b", one, re.I) for one in found)
    return "RETURNING" if returning else ""


def execute_sites(
    sources: dict[str, str],
) -> tuple[list[tuple[str, str, ast.expr | None]], int, set[str]]:
    """``Database.execute`` 를 부르는 자리와, 그 이름이 나오는 수와, 다른 받는 쪽."""
    calls: list[tuple[str, str, ast.expr | None]] = []
    named, others = 0, set()
    for path, source in sources.items():
        if path == _DATABASE or "execute" not in source:
            continue
        for scope, node in _scoped(source):
            if isinstance(node, ast.Attribute) and node.attr == "execute":
                named += 1
                receiver = ast.unparse(node.value)
                if receiver.split(".")[-1] not in DATABASES:
                    others.add(receiver)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute"
            ):
                calls.append((path, scope, node.args[0] if node.args else None))
    return calls, named, others


def row_givers(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    return [
        (path, scope, why)
        for path, scope, sql in execute_sites(sources)[0]
        if (why := gives_rows(sources[path], scope, sql))
    ]


def test_only_the_read_only_probe_takes_rows_from_a_cursor() -> None:
    assert cursor_users(_sources()[_DATABASE]) == {PROBE}


def test_the_writes_that_give_rows_hand_over_one_job_that_closes_its_cursor() -> None:
    source = _sources()[_DATABASE]
    assert users(source, "_write_rows") == sorted(RETURNERS * 2)
    assert users(source, "_read_rows") == ["Database._write_rows", "_read_rows_with"]
    [waited] = [
        node.value
        for node in ast.walk(_function(source, "Database._write_rows"))
        if isinstance(node, ast.Await)
    ]
    assert isinstance(waited, ast.Call)
    assert ast.unparse(waited.args[0]) == "_read_rows"
    assert closes_in_finally(source)


def test_execute_is_given_no_sql_that_gives_rows() -> None:
    sources = _sources()
    calls, named, others = execute_sites(sources)
    assert calls and len(calls) == named, "부르지 않고 넘기는 자리가 있다"
    assert others == set()
    assert row_givers(sources) == []


# ── 대조군 ──


def _with(old: str, new: str) -> str:
    source = _sources()[_DATABASE]
    assert source.count(old) == 1, old
    return source.replace(old, new)


def test_control_a_cursor_on_the_event_loop_is_caught() -> None:
    old = "        rows = await call(_read_rows, conn._conn, sql, params, first_only)\n"
    for new in (
        "        async with conn.execute(sql, params) as cursor:\n            pass\n",
        "        rows = await (await conn.execute(sql, params)).fetchall()\n",
        "        made = await conn.execute(sql, params)\n"
        "        rows = [row async for row in made]\n",
    ):
        assert cursor_users(_with(old, new)) == {PROBE, "Database._write_rows"}


def test_control_a_cursor_left_open_is_caught() -> None:
    old = "    finally:\n        cursor.close()\n"
    assert not closes_in_finally(_with(old, "    finally:\n        pass\n"))


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ("await db.execute('INSERT INTO t VALUES (1) RETURNING v')", "RETURNING"),
        ("await db.execute(f'DELETE FROM t {TAIL}')", "RETURNING"),
        ("await db.execute('DELETE FROM t ' + TAIL)", "RETURNING"),
        ("await db.execute(MADE)", "RETURNING"),
        ("await db.execute('select v from t')", "첫 낱말"),
        ("await db.execute('PRAGMA table_info(t)')", "첫 낱말"),
        ("await db.execute(READ)", "첫 낱말"),
        ("await db.execute(sql)", "모름"),
        ("await db.execute(f'DELETE FROM {sql}')", "모름"),
        ("await db.execute(sql=sql)", "모름"),
        ("for one in (SAFE, READ):\n        await db.execute(one)", "첫 낱말"),
        ("for one in sql:\n        await db.execute(one)", "모름"),
        ("made = SAFE\n    made += TAIL\n    await db.execute(made)", "RETURNING"),
        ("await db.execute(SAFE)", ""),
    ],
)
def test_control_sql_that_gives_rows_is_caught(body: str, why: str) -> None:
    source = (
        "TAIL = ' RETURNING v'\nSAFE = 'DELETE FROM t'\nREAD = 'SELECT 1'\n"
        "MADE = 'DELETE FROM t ' + TAIL\n"
        f"async def probe(db, sql):\n    {body}\n"
    )
    found = row_givers({"probe.py": source})
    assert found == ([("probe.py", "probe", why)] if why else [])


def test_control_execute_under_another_name_is_caught() -> None:
    source = "async def probe(conn, db):\n    await conn.execute('SELECT 1')\n"
    assert execute_sites({"probe.py": source})[2] == {"conn"}
    source = "async def probe(db):\n    return db.execute\n"
    calls, named, _ = execute_sites({"probe.py": source})
    assert (len(calls), named) == (0, 1)
