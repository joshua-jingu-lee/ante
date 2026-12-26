"""준비의 플래그를 내리는 자리를 잠그는 구조 테스트 (#3818).

「계좌 거래 준비 회복」 알림이 기동마다 계좌당 많아야 한 번인 것은, 필요한 플래그가
모두 선 뒤에 플래그를 내리는 길이 없기 때문이다. 내리는 자리가 기동과 자가 회복에만
있다는 사실을 두 집합으로 본다. 거슬러 올라가기는 ``main.py`` 안에서 하고 진입 함수
``main`` 에서 멈춘다.

뒤쪽 대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[3] / "src" / "ante"
_MAIN = _SRC / "main.py"
_ENTRY = "main"
_MARK = "_mark_runtime_not_ready"

MARKERS = {
    "_mark_fill_reconcile_global_skip",
    "_mark_reconcile_global_skip",
    "_broker_ready_init_accounts",
    "_init_gateway",
    "_register_fill_scheduler_for_account",
    "_register_reconcile_scheduler_for_account",
    "_self_healing_recover_account",
    "_init_treasury_sync",
}
"플래그를 내리는 함수."

REACHING = {
    "_init_fill_recovery_schedulers",
    "_init_reconcile_scheduler",
    "_readiness_self_healing_loop",
    "_start_readiness_self_healing",
    "main",
}
"그 함수들에 닿는 나머지 함수. 기동과 자가 회복의 길뿐이다."


def _users(source: str) -> dict[str, set[str]]:
    """이름마다 그 이름을 읽는 최상위 정의(없으면 ``<module>``)."""
    users: dict[str, set[str]] = {}
    for top in ast.parse(source).body:
        owner = getattr(top, "name", "<module>")
        for node in ast.walk(top):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                users.setdefault(node.id, set()).add(owner)
    return users


def _reaching(source: str) -> set[str]:
    users = _users(source)
    seen: set[str] = set()
    pending = [_MARK]
    while pending:
        name = pending.pop()
        if name == _ENTRY:
            continue
        for owner in users.get(name, set()) - seen:
            seen.add(owner)
            pending.append(owner)
    return seen


def _with_function(body: str) -> str:
    """``main.py`` 의 소스에 ``body`` 를 부르는 새 함수 ``_other`` 를 더한다."""
    source = _MAIN.read_text(encoding="utf-8")
    return f"{source}\n\nasync def _other(s: Services) -> None:\n    {body}\n"


def test_only_one_function_lowers_a_flag_directly() -> None:
    sites = []
    for path in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for top in ast.walk(tree):
            if not isinstance(top, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            sites += [
                (path.relative_to(_SRC).as_posix(), top.name)
                for node in ast.walk(top)
                if isinstance(node, ast.Attribute) and node.attr == "mark_not_ready"
            ]
    assert sites == [("main.py", _MARK)]


def test_flags_are_lowered_only_on_the_boot_and_self_healing_paths() -> None:
    source = _MAIN.read_text(encoding="utf-8")
    assert _users(source)[_MARK] == MARKERS
    assert _reaching(source) == MARKERS | REACHING


def test_control_a_new_function_lowering_a_flag_is_seen() -> None:
    source = _with_function(f'{_MARK}(s, "a", ReadinessFlag.BROKER, "x")')
    assert _users(source)[_MARK] - MARKERS == {"_other"}


def test_control_calling_a_marker_from_elsewhere_is_seen() -> None:
    source = _with_function("await _init_treasury_sync(s, [])")
    assert _users(source)[_MARK] == MARKERS
    assert _reaching(source) - MARKERS - REACHING == {"_other"}
