"""다시 띄운 뒤의 대사의 자리를 잠근다 (#3945 PR 3c-1, 스펙 trade/03-07).

- ``main`` 의 차례에서 봇의 복원의 바로 뒤이고, 텔레그램의 수신과 IPC의 앞이다.
- 까닭이 있는 계좌에서만, 제한 시간 안에서 주기 대사의 한 회를 부른다.
- 멈춘 봇의 표지를 세우라고 하는 쪽은 주기 대사뿐이다. 보기만 하는 명령은 주지 않는다.
"""

from __future__ import annotations

import ast

import ante.main as main_module
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Sources,
    _sources,
)
from tests.unit.contracts.test_rested_sites import PERIODIC, called

MAIN = "main.py"
BOOT = (MAIN, "_rest_restored")
RESTORE, REST = "_restore_bots", "_rest_restored"
HEARD = ("_init_telegram_receiver", "_init_ipc")
LINE = "                await {}(s)\n"


def steps(sources: _Sources) -> list[str]:
    """``main`` 이 서비스를 넘겨 기다리는 함수의 차례."""
    found = [
        (node.lineno, ast.unparse(node.value.func))
        for site, node in _nodes({MAIN: sources[MAIN]})
        if site == (MAIN, "main")
        and isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and [ast.unparse(a) for a in node.value.args] == ["s"]
    ]
    return [name for _, name in sorted(found)]


def in_order(sources: _Sources) -> bool:
    names = steps(sources)
    if [names.count(name) for name in (RESTORE, REST, *HEARD)] != [1] * 4:
        return False
    at = names.index(REST)
    return names[at - 1] == RESTORE and all(at < names.index(h) for h in HEARD)


def test_the_round_is_between_the_restore_and_the_first_command() -> None:
    assert in_order(_sources())
    assert called(_sources(), REST) == [(MAIN, "main")]


def test_control_another_place_is_found() -> None:
    rest = LINE.format(REST)
    gone = _changed(MAIN, rest, "")
    assert not in_order(gone)
    for name, late in ((RESTORE, False), *((h, True) for h in HEARD)):
        line = LINE.format(name)
        moved = gone[MAIN].replace(line, line + rest if late else rest + line)
        assert moved.count(rest) == 1
        assert not in_order({**gone, MAIN: moved}), name


def guards(sources: _Sources) -> list[str]:
    """주기 대사의 한 회를 부르는 문장을 감싼 조건과 제한."""
    [made] = [
        node
        for site, node in _nodes({MAIN: sources[MAIN]})
        if isinstance(node, ast.AsyncFunctionDef) and node.name == REST
    ]
    found = []
    for node in ast.walk(made):
        if "run_once" not in ast.unparse(node):
            continue
        if isinstance(node, ast.If):
            found.append(ast.unparse(node.test))
        if isinstance(node, ast.Await):
            found.append(ast.unparse(node.value))
    return found


def test_only_a_doubted_account_is_asked_and_only_for_so_long() -> None:
    expected = [
        "s.order_tracker.may_rest(account_id)",
        "asyncio.wait_for(scheduler.run_once(), RESTART_RECONCILE_SECONDS)",
    ]
    assert guards(_sources()) == expected
    assert called(_sources(), "may_rest") == [BOOT]
    line = "        if s.order_tracker.may_rest(account_id):\n"
    assert guards(_changed(MAIN, line, "        if True:\n")) != expected


def test_the_limit_is_one_number() -> None:
    """계좌마다의 제한이라, 답이 없는 계좌의 수만큼 기동이 늦는다."""
    assert main_module.RESTART_RECONCILE_SECONDS == 30.0
    used = [
        site
        for site, node in _nodes(_sources())
        if isinstance(node, ast.Name) and node.id == "RESTART_RECONCILE_SECONDS"
    ]
    assert used.count(BOOT) == 1
    assert {path for path, _ in used} == {MAIN}


def test_only_the_periodic_round_marks_for_a_stopped_bot() -> None:
    given = [
        (site, ast.unparse(node.value))
        for site, node in _nodes(_sources())
        if isinstance(node, ast.keyword) and node.arg == "rest_stopped"
    ]
    assert given == [(PERIODIC, "not is_running")]
