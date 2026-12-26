"""계좌와 증권사 타입의 짝의 검사가 기대는 사실을 잠그는 구조 테스트 (#3895).

- 짝을 견주는 함수는 프리셋만 읽는다. 가상 전용의 집합도 증권사 타입의 이름도 읽지
  않는다(e2e 하네스가 그 집합을 바꿔 끼운다).
- ``accounts`` 표에 거래소나 통화나 시간대를 쓰는 문장은 생성의 ``INSERT`` 와 수정의
  ``UPDATE`` 둘뿐이고, 두 메서드가 짝을 견주는 함수를 지난다. 스키마가 붙은 이름,
  ``+`` 로 이은 글, 끼워 넣은 표와 칸의 이름까지 본다. 동사와 표 이름이 서로 다른
  식에 있는 문장(``join``, 변수에 든 동사)과, ``%`` 나 ``format`` 으로 끼운 이름 가운데
  ``%(t)s``, ``{t!r}``, ``{a.b}`` 의 꼴은 보지 못한다.
- 거래소의 값을 셋 이상 글자로 적은 집합이나 목록은 어휘의 파일 밖에 없다.

뒤쪽 대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
import functools
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

from ante.account.presets import BROKER_PRESETS
from ante.core.exchange import CANONICAL_EXCHANGES

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"
_SERVICE = "src/ante/account/service.py"
_VOCABULARY = "src/ante/core/exchange.py"

COMPARE = "_broker_mismatches"
REJECT = "_reject_broker_mismatch"

READS = {"BROKER_PRESETS", "getattr"}
"짝을 견주는 함수가 읽는, 자기 것이 아닌 이름."

WRITERS = Counter(
    {
        (_SERVICE, "AccountService._persist_account", "INSERT INTO"): 1,
        (_SERVICE, "AccountService.update", "UPDATE"): 1,
    }
)
"``accounts`` 의 세 칸을 쓰는 문장의 (파일, 메서드, 동사)와 그 수."

_WRITE = re.compile(
    r"\b(INSERT(?: OR \w+)? INTO|REPLACE INTO|UPDATE(?: OR \w+)?)\s+"
    r"(?:[\"`\[]?\w+[\"`\]]?\s*\.\s*)?[\"`\[]?(?:accounts\b|\ufffd|%s|\{\w*\})[\"`\]]?",
    re.I,
)
_COLUMN = re.compile(r"\b(exchange|currency|timezone)\b", re.I)
_HOLE = "\N{REPLACEMENT CHARACTER}"
_SLOT = re.compile(rf"{_HOLE}|%s|\{{\w*\}}")


@functools.cache
def _read() -> tuple[tuple[str, str], ...]:
    return tuple(
        (str(path.relative_to(_REPO_ROOT)), path.read_text(encoding="utf-8"))
        for path in sorted(_SRC.rglob("*.py"))
    )


def _sources() -> dict[str, str]:
    return dict(_read())


def _walk(node: ast.AST, scope: str = "") -> Iterator[tuple[str, ast.AST]]:
    """노드마다 (둘러싼 함수, 노드). 한 글로 읽은 식의 조각은 따로 내지 않는다."""
    if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
        scope = f"{scope}.{node.name}" if scope else node.name
    yield scope, node
    if not isinstance(node, ast.Constant) and _text(node) is not None:
        return
    for child in ast.iter_child_nodes(node):
        yield from _walk(child, scope)


def _text(node: ast.AST) -> str | None:
    """문자열의 글. ``+`` 로 이은 것도 읽고 모르는 자리는 ``_HOLE`` 로 둔다."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            str(v.value) if isinstance(v, ast.Constant) else _HOLE for v in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left), _text(node.right)
        if left is None and right is None:
            return None
        return (_HOLE if left is None else left) + (_HOLE if right is None else right)
    return None


def account_writes(sources: dict[str, str]) -> Counter[tuple[str, str, str]]:
    """``accounts`` 의 세 칸을 쓰는 문장. 칸을 끼워 넣는 문장도 센다."""
    out: Counter[tuple[str, str, str]] = Counter()
    for name, source in sources.items():
        for scope, node in _walk(ast.parse(source)):
            text = _text(node)
            if text is None:
                continue
            for match in _WRITE.finditer(text):
                rest = text[match.end() :]
                verb = " ".join(match[1].upper().split())
                unlisted = verb != "UPDATE" and not rest.lstrip().startswith("(")
                if _COLUMN.search(rest) or _SLOT.search(rest) or unlisted:
                    out[(name, scope, verb)] += 1
                elif not rest.strip():
                    out[(name, scope, verb)] += 1
    return out


def _function(source: str, qualified: str) -> ast.AST:
    for scope, node in _walk(ast.parse(source)):
        if scope == qualified and isinstance(
            node, ast.FunctionDef | ast.AsyncFunctionDef
        ):
            return node
    raise AssertionError(f"함수가 없다: {qualified}")


def _calls(node: ast.AST) -> set[str]:
    return {
        n.func.id
        for n in ast.walk(node)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }


def outside_reads(source: str) -> set[str]:
    """짝을 견주는 함수가 읽는, 인자도 지역 이름도 아닌 이름."""
    function = _function(source, COMPARE)
    assert isinstance(function, ast.FunctionDef)
    names = [
        n for part in function.body for n in ast.walk(part) if isinstance(n, ast.Name)
    ]
    own = {a.arg for a in ast.walk(function.args) if isinstance(a, ast.arg)}
    own |= {n.id for n in names if isinstance(n.ctx, ast.Store)}
    return {n.id for n in names} - own


def named_types(source: str) -> set[str]:
    """짝을 견주는 함수에 글자로 적힌 증권사 타입."""
    return {
        n.value
        for n in ast.walk(_function(source, COMPARE))
        if isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and n.value in BROKER_PRESETS
    }


def copied_vocabularies(sources: dict[str, str]) -> list[tuple[str, int]]:
    """거래소의 값을 셋 이상 글자로 적은 집합과 목록과 사전의 자리."""
    out = []
    for name, source in sources.items():
        if name == _VOCABULARY:
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Set | ast.List | ast.Tuple):
                items: list[ast.expr | None] = list(node.elts)
            elif isinstance(node, ast.Dict):
                items = list(node.keys)
            else:
                continue
            values = {i.value for i in items if isinstance(i, ast.Constant)}
            if len(values & CANONICAL_EXCHANGES) >= 3:
                out.append((name, node.lineno))
    return out


def _changed(old: str, new: str, name: str = _SERVICE) -> dict[str, str]:
    sources = _sources()
    assert sources[name].count(old) == 1, old
    return {**sources, name: sources[name].replace(old, new)}


def test_the_comparison_reads_only_the_presets() -> None:
    source = _sources()[_SERVICE]
    assert outside_reads(source) <= READS
    assert "BROKER_PRESETS" in outside_reads(source)
    assert named_types(source) == set()


def test_only_create_and_update_write_the_three_columns() -> None:
    assert account_writes(_sources()) == WRITERS


@pytest.mark.parametrize("method", sorted(scope for _, scope, _ in WRITERS))
def test_both_writers_pass_the_comparison(method: str) -> None:
    source = _sources()[_SERVICE]
    assert REJECT in _calls(_function(source, method))
    assert COMPARE in _calls(_function(source, REJECT))


def test_the_vocabulary_is_not_copied() -> None:
    assert copied_vocabularies(_sources()) == []


_PRESET_LINE = "    preset = BROKER_PRESETS.get(broker_type)\n    if preset is None or"


@pytest.mark.parametrize(
    "line",
    [
        "    if broker_type in VIRTUAL_ONLY_BROKER_TYPES:\n        return {}\n",
        "    if _is_virtual(broker_type):\n        return {}\n",
    ],
    ids=["the-set", "through-a-helper"],
)
def test_control_reading_the_virtual_only_set(line: str) -> None:
    changed = _changed(_PRESET_LINE, line + _PRESET_LINE)[_SERVICE]
    assert not outside_reads(changed) <= READS


def test_control_naming_a_type() -> None:
    line = '    if broker_type != "kis-domestic":\n        return {}\n'
    changed = _changed(_PRESET_LINE, line + _PRESET_LINE)[_SERVICE]
    assert named_types(changed) == {"kis-domestic"}


@pytest.mark.parametrize(
    "statement",
    [
        '"UPDATE accounts SET timezone=? WHERE account_id=?"',
        'f"UPDATE accounts SET {column}=? WHERE account_id=?"',
        '"INSERT OR REPLACE INTO accounts (account_id, currency) VALUES (?, ?)"',
        '"INSERT INTO accounts VALUES (?, ?)"',
        '"UPDATE main.accounts SET timezone=?"',
        '\'UPDATE "main"."accounts" SET timezone=?\'',
        '"UPDATE " + "accounts SET timezone=?"',
        '"UPDATE accounts SET " + column',
        'f"UPDATE {column} SET timezone=?"',
        '"UPDATE %s SET timezone=?" % column',
        '"UPDATE {} SET timezone=?".format(column)',
        '" ".join(["UPDATE accounts", column])',
    ],
    ids=[
        "update",
        "column-in-a-hole",
        "replace",
        "no-column-list",
        "schema",
        "quoted-schema",
        "joined-with-plus",
        "column-joined",
        "table-in-a-hole",
        "percent",
        "format",
        "nothing-after-the-table",
    ],
)
def test_control_another_writer(statement: str) -> None:
    anchor = "    async def _is_deleted_in_db("
    method = (
        "    async def _sneak(self, column: str) -> None:\n"
        f"        await self._db.execute({statement}, ())\n\n"
    )
    extra = account_writes(_changed(anchor, method + anchor)) - WRITERS
    assert [scope for _, scope, _ in extra] == ["AccountService._sneak"]


def test_control_a_copied_vocabulary() -> None:
    name = "src/ante/data/store.py"
    source = _sources()[name]
    sources = {
        **_sources(),
        name: source + '\n_OLD = {"KRX", "NYSE", "NASDAQ", "AMEX", "TEST"}\n',
    }
    assert [n for n, _ in copied_vocabularies(sources)] == [name]
