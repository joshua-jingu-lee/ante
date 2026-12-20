"""봇의 바라는 상태를 쓰는 자리가 하나로 모였는지 잠그는 구조 테스트 (#3718).

**쓰기**: ``src/ante`` 의 문자열 상수 가운데 ``bot_desired`` 를 담은 것은 저장 모듈
(``src/ante/bot/desired_store.py``)에만 있다. 그 모듈에서 DB의 쓰기 메서드
(``execute``, ``execute_fetch_one``, ``execute_fetch_all``, ``execute_script``,
``transaction``)를 부르는 곳은 ``DesiredStore.save`` 안의 하나뿐이다 — 쓰기가 문장
하나라야 기한에 버린 쓰기도 쓰기의 잠금을 한 번만 잡아 차례를 지킨다.

**표**: ``src/ante`` 에서 ``bot_desired`` 를 만드는 문장(``CREATE TABLE``)은 저장 모듈의
``DESIRED_SCHEMA`` 하나다(관리자의 ``initialize`` 가 실행한다).

**처리**: ``src/ante`` 에서 전이 모델(``bot/lifecycle.py``) 밖의 ``SaveDesired`` 를
처리하는 자리(``case SaveDesired()`` 나 ``isinstance(…, SaveDesired)``)는 실행기의
``BotEffects.apply`` 하나다.

뒤쪽 대조군은 실제 소스에 쓰기를 하나 더하거나 처리를 하나 더해 판정이 달라지는지
본다.
"""

from __future__ import annotations

import ast
import functools
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"
_STORE = "src/ante/bot/desired_store.py"
_LIFECYCLE = "src/ante/bot/lifecycle.py"
_TABLE = "bot_desired"
_WRITERS = frozenset(
    {
        "execute",
        "execute_fetch_one",
        "execute_fetch_all",
        "execute_script",
        "transaction",
    }
)


@functools.cache
def _read() -> tuple[tuple[str, str], ...]:
    return tuple(
        (str(path.relative_to(_REPO_ROOT)), path.read_text(encoding="utf-8"))
        for path in sorted(_SRC.rglob("*.py"))
    )


def _sources() -> dict[str, str]:
    return dict(_read())


def _scoped(tree: ast.AST) -> list[tuple[str, ast.AST]]:
    """노드마다 (둘러싼 함수의 ``클래스.함수`` 이름, 노드)."""
    found: list[tuple[str, ast.AST]] = []

    def walk(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                inner = f"{scope}.{child.name}" if scope else child.name
            found.append((inner, child))
            walk(child, inner)

    walk(tree, "")
    return found


def table_strings(sources: dict[str, str]) -> set[str]:
    """``bot_desired`` 를 담은 문자열 상수가 있는 파일."""
    return {
        name
        for name, text in sources.items()
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _TABLE in node.value
    }


def writer_calls(text: str) -> list[str]:
    """DB의 쓰기 메서드를 부르는 곳의 둘러싼 함수."""
    return [
        scope
        for scope, node in _scoped(ast.parse(text))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _WRITERS
    ]


def creates_table(sources: dict[str, str]) -> set[str]:
    """``bot_desired`` 를 만드는 문장이 있는 파일."""
    return {
        name
        for name, text in sources.items()
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "CREATE TABLE" in " ".join(node.value.upper().split())
        and _TABLE.upper() in node.value.upper()
    }


def save_handlers(sources: dict[str, str]) -> list[tuple[str, str]]:
    """전이 모델 밖에서 ``SaveDesired`` 를 처리하는 (파일, 둘러싼 함수)."""
    found: list[tuple[str, str]] = []
    for name, text in sources.items():
        if name == _LIFECYCLE:
            continue
        for scope, node in _scoped(ast.parse(text)):
            if isinstance(node, ast.MatchClass):
                cls = node.cls
                if isinstance(cls, ast.Name) and cls.id == "SaveDesired":
                    found.append((name, scope))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "isinstance"
                and any(
                    isinstance(n, ast.Name) and n.id == "SaveDesired"
                    for arg in node.args[1:]
                    for n in ast.walk(arg)
                )
            ):
                found.append((name, scope))
    return found


def test_only_the_store_module_names_the_table() -> None:
    assert table_strings(_sources()) == {_STORE}


def test_the_store_writes_once_inside_save() -> None:
    assert writer_calls(_sources()[_STORE]) == ["DesiredStore.save"]


def test_only_the_store_module_creates_the_table() -> None:
    assert creates_table(_sources()) == {_STORE}


def test_save_desired_is_handled_in_the_executor_apply_only() -> None:
    assert save_handlers(_sources()) == [
        ("src/ante/bot/executor.py", "BotEffects.apply")
    ]


def test_control_a_second_write_in_the_store_is_caught() -> None:
    text = _sources()[_STORE]
    extra = text + (
        "\n\nasync def _clear(db):\n"
        "    await db.execute('DELETE FROM bot_desired WHERE bot_id = ?', ('x',))\n"
    )
    assert writer_calls(extra) == ["DesiredStore.save", "_clear"]
    split = text.replace(
        "await self._db.execute(",
        "await self._db.execute('SELECT 1')\n        await self._db.execute(",
    )
    assert writer_calls(split) == ["DesiredStore.save", "DesiredStore.save"]


def test_control_the_table_named_or_made_elsewhere_is_caught() -> None:
    sources = _sources()
    sources["src/ante/bot/manager.py"] += (
        '\n\nX = "CREATE TABLE IF NOT EXISTS bot_desired (bot_id TEXT)"\n'
    )
    assert table_strings(sources) == {_STORE, "src/ante/bot/manager.py"}
    assert creates_table(sources) == {_STORE, "src/ante/bot/manager.py"}


def test_control_a_second_handler_is_caught() -> None:
    sources = _sources()
    sources["src/ante/bot/supervisor.py"] += (
        "\n\ndef _peek(effect):\n    return isinstance(effect, (SaveDesired, int))\n"
    )
    assert save_handlers(sources) == [
        ("src/ante/bot/executor.py", "BotEffects.apply"),
        ("src/ante/bot/supervisor.py", "_peek"),
    ]
