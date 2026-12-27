"""테스트의 조건 대기가 헛돌지 않는지 잠그는 구조 테스트 (#3974).

``tests/`` 의 모든 ``.py`` 에서 본문의 await가 모두 0초의 쉼인 ``while`` 을 찾는다.
그런 대기는 이벤트 루프의 스레드가 GIL을 되풀이해 쥐어 같은 프로세스의 DB 스레드를
굶길 수 있다. 조건 대기는 ``tests.unit._async_test_utils.until`` 을 쓴다. 0초의 쉼은
부르는 이름이 아니라 인자로 알아본다(별명도 센다).

알려진 한계: 0을 담은 변수로 쉬는 것, 0초만 쉬는 함수를 거쳐 부르는 것, 끝없는
``for`` (``itertools.count()``)로 도는 것은 잡지 못한다.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TESTS = _REPO_ROOT / "tests"
_MIN_FILES = 500
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_WAITS = (ast.Await, ast.AsyncFor, ast.AsyncWith)

# (파일, 함수) -> 그대로 두는 까닭. 쉬어도 되는 조건 대기는 여기에 넣지 않는다.
_EXCEPTIONS: dict[tuple[str, str], str] = {
    ("tests/unit/kis_overseas_wire.py", "_Response.iter_chunked"): (
        "기다림이 아니라 조각마다 차례를 한 번 넘기는 가짜 응답이다"
    ),
    (
        "tests/unit/test_bot_outbound_table.py",
        "test_an_entrance_in_the_middle_of_the_batch_sends_every_drawn_cancel.enter",
    ): "막는 수가 오른 직후, 감독자가 의도를 처리하기 전의 막힘을 본다",
    (
        "tests/unit/test_bot_restart.py",
        "_passing_running.spin",
    ): "다음 실패 앞에 잠깐 서는 RUNNING을 본다",
    (
        "tests/unit/test_bot_supervised_gateway.py",
        "test_cancelled_sweep_leaves_no_registry_entry",
    ): "등록부에 정리가 잠깐 있는 때를 본다",
    (
        "tests/unit/test_notification_rate_limit_wait.py",
        "_until",
    ): "작업자의 대기가 끝나기 전의 차례에 다음 알림을 넣는다",
    (
        "tests/unit/test_treasury_reservation_restart.py",
        "test_failed_reclaim_keeps_sync_and_retries_next_round",
    ): "다음 바퀴가 예약을 풀기 전의 상태를 본다",
    (
        "tests/unit/test_unfinished_lists_unchanged.py",
        "test_ten_minutes_after_a_boot_send_the_same_requests.order_meanwhile",
    ): "폴의 몇 번째 요청 바로 뒤에 주문을 세운다 — 쉬면 폴이 먼저 끝나기도 한다",
}


def _own_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """``node`` 와 그 아래. 안에서 정의한 함수의 본문은 들어가지 않는다."""
    if isinstance(node, (*_SCOPES, ast.Lambda)):
        return
    yield node
    for child in ast.iter_child_nodes(node):
        yield from _own_nodes(child)


def _is_zero_sleep(node: ast.AST) -> bool:
    if not isinstance(node, ast.Await) or not isinstance(node.value, ast.Call):
        return False
    call = node.value
    delays = call.args[:1] or [k.value for k in call.keywords if k.arg == "delay"]
    return any(
        isinstance(delay, ast.Constant)
        and type(delay.value) in (int, float)
        and delay.value == 0
        for delay in delays
    )


def _spins(loop: ast.While) -> bool:
    waits = [
        node
        for statement in loop.body
        for node in _own_nodes(statement)
        if isinstance(node, _WAITS)
    ]
    return bool(waits) and all(map(_is_zero_sleep, waits))


def spinning_waits(source: str) -> list[tuple[str, int]]:
    """헛도는 ``while`` 의 (감싸는 이름, 줄)."""
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        if isinstance(node, _SCOPES):
            scope = (*scope, node.name)
        if isinstance(node, ast.While) and _spins(node):
            found.append((".".join(scope), node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(ast.parse(source), ())
    return found


def test_no_test_waits_by_spinning() -> None:
    files = sorted(_TESTS.rglob("*.py"))
    assert len(files) > _MIN_FILES
    sites = [
        (path.relative_to(_REPO_ROOT).as_posix(), scope, line)
        for path in files
        for scope, line in spinning_waits(path.read_text(encoding="utf-8"))
    ]
    spinning = [
        f"{path}:{line} {scope}"
        for path, scope, line in sites
        if (path, scope) not in _EXCEPTIONS
    ]
    assert spinning == [], "tests.unit._async_test_utils.until 을 쓴다"
    found = sorted((path, scope) for path, scope, _ in sites)
    assert found == sorted(_EXCEPTIONS), "예외 표의 자리는 하나씩이고 모두 있어야 한다"
    assert all(reason.strip() for reason in _EXCEPTIONS.values())


@pytest.mark.parametrize(
    "body",
    [
        "while not ready():\n        await asyncio.sleep(0)",
        "while not ready():\n        await _real_sleep(0)",
        "while not ready():\n        await asyncio.sleep(delay=0.0)",
        "while True:\n        if ready():\n            return\n"
        "        await asyncio.sleep(0)",
        "while not ready():\n        clock.wake_others()\n        await real(0)",
    ],
    ids=["bare", "alias", "keyword", "while_true", "calls_something_else"],
)
def test_a_spinning_wait_is_found(body: str) -> None:
    source = f"async def wait():\n    {body}\n"
    assert spinning_waits(source) == [("wait", 2)]


@pytest.mark.parametrize(
    "body",
    [
        "while not ready():\n        await _real_sleep(0.001)",
        "while not ready():\n        await event.wait()",
        "while not ready():\n        await step()\n        await asyncio.sleep(0)",
        "for _ in range(3):\n        await asyncio.sleep(0)",
        "while not ready():\n        async def later():\n"
        "            await asyncio.sleep(0)\n        start(later)",
    ],
    ids=["real_sleep", "event", "waits_for_work", "counted_turns", "inner_function"],
)
def test_other_loops_are_not_spinning_waits(body: str) -> None:
    assert spinning_waits(f"async def wait():\n    {body}\n") == []
