"""텔레그램 명령의 이름이 명령의 목록 하나에 모였는지 잠그는 구조 테스트 (#3624).

대상 파일은 ``src/ante/notification/telegram_receiver.py`` 하나다.

**비교**: 이름이 ``command`` 인 변수와 ``==``·``!=``·``in``·``not in`` 으로
비교되는 문자열 상수는 목록의 이름과 ``confirm`` 안에 있어야 한다.

**목록 밖의 모음**: 사전 리터럴의 키와 집합·튜플·리스트 리터럴의 원소로
쓰인 명령의 이름(목록과 ``confirm``)은 목록의 정의 밖에 없어야 한다.
같은 글자의 무관한 문자열(``b["status"]`` 같은 첨자의 키)은 보지 않는다.

**도움말**: ``_cmd_help`` 가 돌려주는 문구의 ``/이름`` 의 집합이 목록과 같다.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from ante.notification.telegram_receiver import (
    _DANGEROUS_COMMANDS,
    _TELEGRAM_COMMANDS,
    TelegramCommandReceiver,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SOURCE = _REPO_ROOT / "src" / "ante" / "notification" / "telegram_receiver.py"
_LIST_NAME = "_TELEGRAM_COMMANDS"
_CONFIRM = "confirm"


def _tree() -> ast.Module:
    return ast.parse(_SOURCE.read_text(encoding="utf-8"))


def _names() -> set[str]:
    return {entry.name for entry in _TELEGRAM_COMMANDS}


def _list_definition(tree: ast.Module) -> ast.AST:
    for node in tree.body:
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        if any(isinstance(t, ast.Name) and t.id == _LIST_NAME for t in targets):
            return node
    raise AssertionError(f"{_LIST_NAME} 의 모듈 수준 정의가 없다")


def _str_constants(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Tuple | ast.List | ast.Set):
        return [v for elt in node.elts for v in _str_constants(elt)]
    return []


def _is_command(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "command"


def test_compared_command_constants_are_listed() -> None:
    allowed = _names() | {_CONFIRM}
    compared: set[str] = set()
    for node in ast.walk(_tree()):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        if not any(_is_command(op) for op in operands):
            continue
        for op in operands:
            compared.update(_str_constants(op))
    assert compared, "command 와 비교되는 상수를 하나도 찾지 못했다"
    assert compared <= allowed, sorted(compared - allowed)


def test_no_command_collection_outside_list() -> None:
    tree = _tree()
    inside = {id(n) for n in ast.walk(_list_definition(tree))}
    watched = _names() | {_CONFIRM}
    stray: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if id(node) in inside:
            continue
        values: list[str] = []
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if key is not None:
                    values.extend(_str_constants(key))
        elif isinstance(node, ast.Set | ast.Tuple | ast.List):
            values.extend(_str_constants(node))
        stray.extend((node.lineno, v) for v in values if v in watched)
    assert not stray, stray


def test_help_text_lists_exactly_the_commands() -> None:
    receiver = TelegramCommandReceiver(adapter=object(), allowed_user_ids=[])
    text = receiver._cmd_help([])
    assert set(re.findall(r"/([a-z_]+)", text)) == _names()


def test_dangerous_commands_are_exactly_three() -> None:
    assert {"halt", "clear_halt", "stop"} == _DANGEROUS_COMMANDS
    assert {e.name for e in _TELEGRAM_COMMANDS if e.dangerous} == _DANGEROUS_COMMANDS


def test_names_are_unique() -> None:
    names = [entry.name for entry in _TELEGRAM_COMMANDS]
    assert len(names) == len(set(names))
    assert _CONFIRM not in names


def test_safe_commands_name_a_callable_method() -> None:
    for entry in _TELEGRAM_COMMANDS:
        if entry.dangerous:
            continue
        assert entry.method, entry
        assert callable(getattr(TelegramCommandReceiver, entry.method, None)), entry


def test_dangerous_commands_have_no_method() -> None:
    for entry in _TELEGRAM_COMMANDS:
        if entry.dangerous:
            assert entry.method is None, entry
