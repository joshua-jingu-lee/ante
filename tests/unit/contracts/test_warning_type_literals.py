"""경고의 종류가 ``WarningType`` 하나에서 오는지 잠그는 구조 테스트 (#3624).

대상 파일은 ``src/ante/data/`` 와 ``src/ante/feed/`` 의 모든 ``.py`` 다
(정본의 모듈 ``src/ante/data/warning_types.py`` 는 뺀다).

**자리**: 키의 이름이 ``"type"`` 인 경고의 자리 넷을 본다 — 사전 리터럴의
``"type"`` 키의 값, 첨자의 대입(``w["type"] = ...``), 키워드 호출
(``dict(type=...)``), 비교(``w["type"] == ...``, ``w.get("type") == ...``)의
상대. 생산의 자리(앞의 셋)의 값은 ``WarningType.X`` 여야 하고(문자열 상수도
f-string 같은 동적인 값도 안 된다), 비교의 상대는 문자열 상수가 아니어야 한다.

**값의 글자**: 대상 파일에 ``WarningType`` 의 값과 같은 글자의 문자열 상수가
없다(버킷의 상수 같은 다른 모양의 사본을 잡는다). 다른 키의 같은 글자는 지금
대상 파일에 없어서 이 범위로 거짓 양성이 나지 않는다.

**집합**: 생산에 쓰인 멤버의 집합은 ``UNTYPED`` 를 뺀 enum 전부와 같다.
"""

from __future__ import annotations

import ast
from pathlib import Path

from ante.data.warning_types import WarningType

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"
_CANON = _SRC / "data" / "warning_types.py"
_KEY = "type"
_ENUM = "WarningType"


def _sources() -> list[Path]:
    files = sorted((_SRC / "data").rglob("*.py")) + sorted(
        (_SRC / "feed").rglob("*.py")
    )
    return [p for p in files if p != _CANON]


def _trees() -> list[tuple[Path, ast.Module]]:
    return [(p, ast.parse(p.read_text(encoding="utf-8"))) for p in _sources()]


def _is_type_key(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == _KEY


def _is_type_read(node: ast.AST) -> bool:
    if isinstance(node, ast.Subscript):
        return _is_type_key(node.slice)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return (
            node.func.attr == "get" and bool(node.args) and _is_type_key(node.args[0])
        )
    return False


def _produced_values(tree: ast.Module) -> list[ast.expr]:
    values: list[ast.expr] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            values.extend(
                v
                for k, v in zip(node.keys, node.values, strict=True)
                if k is not None and _is_type_key(k)
            )
        elif isinstance(node, ast.Assign):
            if any(
                isinstance(t, ast.Subscript) and _is_type_key(t.slice)
                for t in node.targets
            ):
                values.append(node.value)
        elif isinstance(node, ast.Call):
            values.extend(kw.value for kw in node.keywords if kw.arg == _KEY)
    return values


def _member(node: ast.expr) -> str | None:
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == _ENUM
    ):
        return node.attr
    return None


def _where(path: Path, node: ast.AST) -> str:
    return f"{path.relative_to(_REPO_ROOT)}:{getattr(node, 'lineno', '?')}"


def test_produced_type_values_are_enum_members() -> None:
    bad: list[str] = []
    found = 0
    for path, tree in _trees():
        for value in _produced_values(tree):
            found += 1
            name = _member(value)
            if name is None or name not in WarningType.__members__:
                bad.append(f"{_where(path, value)} {ast.unparse(value)}")
    assert found, "경고의 생산 자리를 하나도 찾지 못했다"
    assert not bad, bad


def test_compared_type_values_are_not_string_constants() -> None:
    bad: list[str] = []
    found = 0
    for path, tree in _trees():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            operands = [node.left, *node.comparators]
            if not any(_is_type_read(op) for op in operands):
                continue
            found += 1
            bad.extend(
                f"{_where(path, op)} {ast.unparse(op)}"
                for op in operands
                if isinstance(op, ast.Constant | ast.JoinedStr)
            )
    assert found, "경고의 종류의 비교 자리를 하나도 찾지 못했다"
    assert not bad, bad


def test_no_string_constant_spells_a_warning_type() -> None:
    values = {member.value for member in WarningType}
    bad = [
        f"{_where(path, node)} {node.value!r}"
        for path, tree in _trees()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value in values
    ]
    assert not bad, bad


def test_produced_members_cover_enum_except_untyped() -> None:
    used = {
        name
        for _, tree in _trees()
        for value in _produced_values(tree)
        if (name := _member(value)) is not None
    }
    expected = {m.name for m in WarningType} - {WarningType.UNTYPED.name}
    assert used == expected, (sorted(used - expected), sorted(expected - used))
