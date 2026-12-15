"""결재 이력의 액션이 ``HistoryAction`` 하나에서 오는지 잠그는 구조 테스트 (#3624).

**범위**: 생산의 자리는 ``src/ante/approval/`` 의 모든 ``.py`` 에서 키의 이름이
``"action"`` 인 자리 셋을 본다 — 사전 리터럴의 ``"action"`` 키의 값, 첨자의
대입(``entry["action"] = ...``), ``dict(action=...)`` 의 호출. 키워드 호출은
``dict`` 만 본다: 전이 오류의 ``action`` 인자(``"approve"`` 같은 요청한 동작)는
다른 어휘다. 생산의 값은 ``HistoryAction.X`` 여야 한다.

**비교**: ``src/ante/`` 전체에서 ``x["action"]`` 이나 ``x.get("action")`` 과
비교되는 문자열 상수는 ``HistoryAction`` 의 값이어야 하고, 결재의 모듈 안에서는
문자열 상수와 비교하지 않는다. 결재 상태(``ApprovalStatus``)가 같은 글자를 쓰므로
글자만으로 찾지 않는다.

**대응**: 액션마다 그것을 기록하는 ``ApprovalService`` 의 메서드의 집합이 아래의
``_EXPECTED_RECORDERS`` 와 같다.
"""

from __future__ import annotations

import ast
from pathlib import Path

from ante.approval.models import HistoryAction

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"
_APPROVAL = _SRC / "approval"
_SERVICE = _APPROVAL / "service.py"
_KEY = "action"
_ENUM = "HistoryAction"

_EXPECTED_RECORDERS: dict[str, set[str]] = {
    "CREATED": {"create"},
    "APPROVED": {"approve", "create"},
    "REJECTED": {"reject"},
    "REOPENED": {"reopen"},
    "HELD": {"hold"},
    "RESUMED": {"resume"},
    "CANCELLED": {"cancel"},
    "CANCELLED_INVALID_TYPE": {"cancel_invalid_type_request"},
    "REVIEW_ADDED": {"add_review"},
    "EXPIRED": {"expire_stale"},
    "EXECUTED": {"_execute_approved"},
    "EXECUTION_FAILED": {"_execute_approved"},
    "NO_EXECUTOR": {"_execute_approved"},
}


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _approval_trees() -> list[tuple[Path, ast.Module]]:
    return [(p, _parse(p)) for p in sorted(_APPROVAL.rglob("*.py"))]


def _src_trees() -> list[tuple[Path, ast.Module]]:
    return [(p, _parse(p)) for p in sorted(_SRC.rglob("*.py"))]


def _is_key(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == _KEY


def _is_action_read(node: ast.AST) -> bool:
    if isinstance(node, ast.Subscript):
        return _is_key(node.slice)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return node.func.attr == "get" and bool(node.args) and _is_key(node.args[0])
    return False


def _produced_values(tree: ast.AST) -> list[ast.expr]:
    values: list[ast.expr] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            values.extend(
                v
                for k, v in zip(node.keys, node.values, strict=True)
                if k is not None and _is_key(k)
            )
        elif isinstance(node, ast.Assign):
            if any(
                isinstance(t, ast.Subscript) and _is_key(t.slice) for t in node.targets
            ):
                values.append(node.value)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "dict"
        ):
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


def _compared_constants(tree: ast.Module) -> list[ast.expr]:
    found: list[ast.expr] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        if any(_is_action_read(op) for op in operands):
            found.extend(op for op in operands if not _is_action_read(op))
    return found


def test_produced_action_values_are_enum_members() -> None:
    bad: list[str] = []
    found = 0
    for path, tree in _approval_trees():
        for value in _produced_values(tree):
            found += 1
            name = _member(value)
            if name is None or name not in HistoryAction.__members__:
                bad.append(f"{_where(path, value)} {ast.unparse(value)}")
    assert found, "이력의 액션의 생산 자리를 하나도 찾지 못했다"
    assert not bad, bad


def test_approval_module_does_not_compare_action_with_string_constant() -> None:
    bad = [
        f"{_where(path, op)} {ast.unparse(op)}"
        for path, tree in _approval_trees()
        for op in _compared_constants(tree)
        if isinstance(op, ast.Constant | ast.JoinedStr)
    ]
    assert not bad, bad


def test_compared_action_constants_are_enum_values() -> None:
    values = {member.value for member in HistoryAction}
    bad: list[str] = []
    found = 0
    for path, tree in _src_trees():
        for op in _compared_constants(tree):
            found += 1
            if isinstance(op, ast.JoinedStr) or (
                isinstance(op, ast.Constant) and op.value not in values
            ):
                bad.append(f"{_where(path, op)} {ast.unparse(op)}")
    assert found, "이력의 액션의 비교 자리를 하나도 찾지 못했다"
    assert not bad, bad


def test_produced_members_cover_enum() -> None:
    used = {
        name
        for _, tree in _approval_trees()
        for value in _produced_values(tree)
        if (name := _member(value)) is not None
    }
    expected = set(HistoryAction.__members__)
    assert used == expected, (sorted(used - expected), sorted(expected - used))


def test_each_action_is_recorded_by_expected_methods() -> None:
    tree = _parse(_SERVICE)
    service = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "ApprovalService"
    )
    recorders: dict[str, set[str]] = {}
    for method in service.body:
        if not isinstance(method, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for value in _produced_values(method):
            name = _member(value)
            if name is not None:
                recorders.setdefault(name, set()).add(method.name)
    assert recorders == _EXPECTED_RECORDERS
    assert set(_EXPECTED_RECORDERS) == set(HistoryAction.__members__)
