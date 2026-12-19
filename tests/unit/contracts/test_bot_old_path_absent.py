"""봇 관리자에 옛 길(감독자 이전의 길)의 이름이 없는지 잠그는 구조 테스트 (#3705).

**옛 이름**: ``src/ante/bot/manager.py`` 에서 ``OLD_MANAGER_NAMES`` 의 이름이 함수와
클래스의 정의, 대입의 대상, 이름(``Name``), 속성(``Attribute``)으로 0이다. 옛 갈래와
처리기와 정리와 재시작, 표지, 모듈 수준의 문맥 변수와 상수, 생성자의 속성이다.

**인자 ``supervised``**: ``src/ante`` 와 ``tests`` 의 파이썬 파일에서 이름이
``supervised`` 인 키워드 인자(``ast.keyword``)와 매개변수(``ast.arg``)가 0이다.

뒤쪽 대조군은 실제 소스에 옛 이름이나 인자를 하나 되살려 판정이 달라지는지 본다.

알려진 한계: 문자열 안의 이름(``getattr(self, "...")``), 다른 파일의 같은 이름
(``lifecycle`` 의 전이 함수 ``_on_account_suspended``), ``**kwargs`` 로 넘긴 인자는
세지 않는다.
"""

from __future__ import annotations

import ast
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MANAGER = "src/ante/bot/manager.py"
_MAIN = "src/ante/main.py"
_ROOTS = ("src/ante", "tests")

OLD_MANAGER_NAMES = frozenset(
    {
        "load_from_db",
        "_wait_stop_finished",
        "_liquidate_positions",
        "_refuse_unfinished_delete",
        "_cancel_restart_tasks",
        "_on_bot_stop_request",
        "_on_account_suspended",
        "_suspend_bot",
        "_on_account_activated",
        "_on_bot_started",
        "_reclaim_on_stopped",
        "_on_bot_stopped",
        "_cleanup_stopped",
        "_on_bot_error",
        "_cancel_bot_orders",
        "_expire_bot_orders",
        "_cancel_open_orders",
        "_restart_after_cooldown",
        "_account_allows_restart",
        "_schedule_restart_reset",
        "_reset_restart_count_after",
        "_on_restart_exhausted",
        "_restart_counts",
        "_restart_tasks",
        "_restart_reset_tasks",
        "_deleting_bots",
        "_unfinished_deletes",
        "_last_cleanup",
        "_suspending_bot_ids",
        "_supervised",
        "_trade_service",
        "_cleanup_interrupted",
        "_suppressed_stop_bot_id",
        "_supervised_edit",
        "_DELETE_CLEANS_STATUSES",
        "_STOP_WAIT_SECONDS",
    }
)


def _read(path: str) -> str:
    return (_REPO_ROOT / path).read_text(encoding="utf-8")


def _python_sources() -> dict[str, str]:
    return {
        path.relative_to(_REPO_ROOT).as_posix(): path.read_text(encoding="utf-8")
        for root in _ROOTS
        for path in sorted((_REPO_ROOT / root).rglob("*.py"))
    }


def _names(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            found.append((node.lineno, node.name))
        elif isinstance(node, ast.Name):
            found.append((node.lineno, node.id))
        elif isinstance(node, ast.Attribute):
            found.append((node.lineno, node.attr))
    return found


def old_names_in_manager(source: str) -> list[str]:
    names = {name for _, name in _names(ast.parse(source))}
    return sorted(names & OLD_MANAGER_NAMES)


def supervised_arguments(sources: dict[str, str]) -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    for path, source in sources.items():
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.keyword) and node.arg == "supervised":
                found.append((path, node.value.lineno, "keyword"))
            elif isinstance(node, ast.arg) and node.arg == "supervised":
                found.append((path, node.lineno, "parameter"))
    return sorted(found)


# ── 실제 트리 ────────────────────────────────────────────────────


def test_manager_has_no_old_path_names():
    assert old_names_in_manager(_read(_MANAGER)) == []


def test_no_supervised_argument_in_src_or_tests():
    assert supervised_arguments(_python_sources()) == []


# ── 대조군 ───────────────────────────────────────────────────────


def _replace_once(source: str, old: str, new: str) -> str:
    assert source.count(old) == 1, old
    return source.replace(old, new)


def test_control_revived_marker_is_caught():
    source = _replace_once(
        _read(_MANAGER),
        "        self._bots: dict[str, Bot] = {}\n",
        "        self._bots: dict[str, Bot] = {}\n"
        "        self._deleting_bots: set[Bot] = set()\n",
    )
    assert old_names_in_manager(source) == ["_deleting_bots"]


def test_control_revived_module_name_is_caught():
    source = _read(_MANAGER) + "\n_STOP_WAIT_SECONDS = 10.0\n"
    assert old_names_in_manager(source) == ["_STOP_WAIT_SECONDS"]


def test_control_revived_method_is_caught():
    source = _read(_MANAGER) + (
        "\n\nclass _Probe:\n"
        "    async def _on_bot_error(self, event: object) -> None:\n"
        "        return None\n"
    )
    assert old_names_in_manager(source) == ["_on_bot_error"]


def test_control_supervised_keyword_in_main_is_caught():
    sources = _python_sources()
    sources[_MAIN] = _replace_once(
        sources[_MAIN],
        "        order_tracker=s.order_tracker,\n    )\n    await s.bot_manager",
        "        order_tracker=s.order_tracker,\n"
        "        supervised=True,\n    )\n    await s.bot_manager",
    )
    found = supervised_arguments(sources)
    assert [(path, kind) for path, _, kind in found] == [(_MAIN, "keyword")]


def test_control_supervised_parameter_is_caught():
    probe = "tests/unit/probe.py"
    sources = {probe: "def make(*, supervised: bool = True):\n    pass\n"}
    assert supervised_arguments(sources) == [(probe, 1, "parameter")]
