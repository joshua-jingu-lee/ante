"""종목 파일의 저장이 보호를 거쳐서만 불리는지 잠그는 구조 테스트 (#2526).

``DataGoKrCollector._store_instruments`` 는 읽기, 병합, 쓰기의 실패를 예외로 낸다.
그 예외를 경고로 바꾸는 보호는 ``_update_instruments`` 에만 있으므로, 다른 자리가
직접 부르면 종목 파일의 실패가 다시 주 수집을 멈춘다.

**자리**: ``src/ante`` 의 모든 ``.py`` 에서 ``_store_instruments`` 라는 이름의 속성
접근, 맨 이름, 같은 글자의 문자열 상수(``getattr``)를 모은다. 정의 자체는 세지
않는다. 이름을 조립하는 동적인 접근은 보지 못한다.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"
_TARGET = "_store_instruments"
_GUARDED = (
    "src/ante/feed/pipeline/data_go_kr_collector.py",
    "DataGoKrCollector._update_instruments",
)


def _is_reference(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr == _TARGET
    if isinstance(node, ast.Name):
        return node.id == _TARGET
    return isinstance(node, ast.Constant) and node.value == _TARGET


def _references(node: ast.AST, scope: tuple[str, ...] = ()) -> Iterator[str]:
    """``node`` 아래의 참조마다 그것을 감싼 클래스와 함수의 이름을 낸다."""
    if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
        scope = (*scope, node.name)
    if _is_reference(node):
        yield ".".join(scope)
    for child in ast.iter_child_nodes(node):
        yield from _references(child, scope)


def test_store_instruments_is_called_only_by_the_guard() -> None:
    found = [
        (path.relative_to(_REPO_ROOT).as_posix(), scope)
        for path in sorted(_SRC.rglob("*.py"))
        for scope in _references(ast.parse(path.read_text(encoding="utf-8")))
    ]
    assert found == [_GUARDED], (
        f"{_TARGET}를 부르는 자리는 {_GUARDED[1]} 한 곳이어야 한다. "
        "새 호출자는 _update_instruments를 거쳐야 한다(직접 부르면 종목 파일의 "
        f"실패가 주 수집을 멈춘다): {found}"
    )
