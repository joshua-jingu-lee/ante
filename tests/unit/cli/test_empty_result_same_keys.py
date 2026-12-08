"""같은 명령은 결과의 유무와 무관하게 같은 키를 낸다 (#2795).

``src/ante/cli/commands`` 의 명령 함수에서 결과가 비었을 때의 분기
(``if not <결과>:``)가 돌려주는 빈 결과용 사전을 모아, 같은 함수가 행이
있을 때 돌려주는 사전과 키를 대조한다. 빈 결과에만 덧붙는 안내 키
``message`` 는 대조에서 뺀다. 옵션으로 모양이 갈리는 분기(``if dry_run:``
등)는 대상이 아니다.
"""

from __future__ import annotations

import ast
from pathlib import Path

COMMANDS_DIR = Path(__file__).resolve().parents[3] / "src" / "ante" / "cli" / "commands"

MIN_TARGET_FUNCTIONS = 14

ARRAY_PATH_FUNCTIONS = {
    ("instrument.py", "instrument_list"),
    ("instrument.py", "search"),
}


def _dict_keys(node: ast.AST | None) -> frozenset[str] | None:
    if not isinstance(node, ast.Dict):
        return None
    keys: set[str] = set()
    for key in node.keys:
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            return None
        keys.add(key.value)
    return frozenset(keys)


def _assigned_dicts(nodes: list[ast.stmt]) -> dict[str, ast.Dict]:
    found: dict[str, ast.Dict] = {}
    for stmt in nodes:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        found[target.id] = node.value
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and isinstance(node.value, ast.Dict)
            ):
                found[node.target.id] = node.value
    return found


def _result_data(node: ast.AST) -> ast.expr | None:
    if not (
        isinstance(node, ast.Return)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "CommandResult"
    ):
        return None
    for keyword in node.value.keywords:
        if keyword.arg == "data":
            return keyword.value
    return None


def _resolve(data: ast.expr, names: dict[str, ast.Dict]) -> frozenset[str] | None:
    if isinstance(data, ast.Name) and data.id in names:
        return _dict_keys(names[data.id])
    return _dict_keys(data)


def _empty_branches(func: ast.FunctionDef) -> list[tuple[ast.If, frozenset[str]]]:
    branches: list[tuple[ast.If, frozenset[str]]] = []
    for node in ast.walk(func):
        if not (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.UnaryOp)
            and isinstance(node.test.op, ast.Not)
        ):
            continue
        names = _assigned_dicts(node.body)
        for stmt in node.body:
            data = _result_data(stmt)
            if data is None:
                continue
            keys = _resolve(data, names)
            if keys is not None:
                branches.append((node, keys))
    return branches


def _row_results(
    func: ast.FunctionDef, excluded: list[ast.If]
) -> list[frozenset[str] | None]:
    skip: set[int] = set()
    for branch in excluded:
        skip.update(id(n) for n in ast.walk(branch))
    names = _assigned_dicts(func.body)
    rows: list[frozenset[str] | None] = []
    for node in ast.walk(func):
        if id(node) in skip:
            continue
        data = _result_data(node)
        if data is not None:
            rows.append(_resolve(data, names))
    return rows


def _command_functions() -> list[tuple[str, ast.FunctionDef]]:
    out: list[tuple[str, ast.FunctionDef]] = []
    for path in sorted(COMMANDS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                out.append((path.name, node))
    return out


def _targets() -> dict[tuple[str, str], tuple[frozenset[str], list]]:
    targets: dict[tuple[str, str], tuple[frozenset[str], list]] = {}
    for filename, func in _command_functions():
        branches = _empty_branches(func)
        if not branches:
            continue
        assert len(branches) == 1, (filename, func.name, "빈 결과 분기가 둘 이상")
        branch, keys = branches[0]
        targets[(filename, func.name)] = (keys, _row_results(func, [branch]))
    return targets


def test_target_count_lower_bound() -> None:
    assert len(_targets()) >= MIN_TARGET_FUNCTIONS


def test_empty_result_keys_match_row_keys() -> None:
    violations: list[str] = []
    for (filename, name), (empty_keys, rows) in sorted(_targets().items()):
        expected = empty_keys - {"message"}
        if not rows:
            violations.append(f"{filename}:{name} 행의 결과가 없다")
        for row_keys in rows:
            if row_keys != expected:
                violations.append(
                    f"{filename}:{name} 빈 결과 {sorted(empty_keys)} "
                    f"/ 행 {sorted(row_keys) if row_keys else row_keys}"
                )
    assert violations == []


def test_array_path_commands_return_no_dict() -> None:
    functions = {(f, fn.name): fn for f, fn in _command_functions()}
    for key in ARRAY_PATH_FUNCTIONS:
        func = functions[key]
        names = _assigned_dicts(func.body)
        for node in ast.walk(func):
            data = _result_data(node)
            if data is not None:
                assert _resolve(data, names) is None, key
