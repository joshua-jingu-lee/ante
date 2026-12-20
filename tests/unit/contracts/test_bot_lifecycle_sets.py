"""봇의 보이는 상태의 집합, 등록의 확인, 표시 함수의 자리를 잠그는 구조 테스트 (#3722).

**손으로 적은 집합**: ``src/ante`` 의 튜플, 집합, 리스트 리터럴 가운데 원소가 둘
이상이고 모두 보이는 상태의 멤버(``BotStatus.<멤버>`` 나 그 값의 문자열)인 것의
(파일, 둘러싼 함수, ``ast.unparse``)가 ``ALLOWED_LITERALS`` 와 같다. 전이 모델의 정의
``DEFINITIONS`` (이름 붙은 집합 셋과 ``SHOWN_PAIRS``)의 값 안은 세지 않는다. 뜻이 같은
자리는 전이 모델의 이름 붙은 집합을 쓴다.

**등록의 확인**: ``src/ante`` 에서 ``_is_registered`` 와 ``_require_registered`` 를
부르는 자리의 (파일, 둘러싼 함수, 호출의 글)이 ``EXPECTED_REGISTRATION_CALLS`` 와
같다(더해도 빼도 실패한다, 까닭은 넷째 칸). 수명주기의 동작의 입구
``LIFECYCLE_ENTRIES`` 의 몸에는 그 호출이 없다.

**표시 함수**: ``src/ante`` 에서 실행기의 ``_show`` 를 부르는 자리가
``EXPECTED_SHOW_CALLS`` 와 같다 — 효과의 적용 하나와, 감독자가 결함으로 닫힐 때 앞의
값과 관계없이 오류를 쓰는 하나다.

알려진 한계: 둘러싼 함수의 이름으로 보므로 입구가 도우미를 거쳐 확인하는 것은 잡지
못한다(배정의 입구 ``_assign_supervised`` 가 편집의 몸 ``_rebind_and_save`` 와 키의
폐기를 거쳐 확인한다). 이름(``Name``)으로 가리킨 집합과 다른 이름으로 감싼 호출,
문자열 안의 이름은 세지 않는다.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

from ante.bot.config import BotStatus

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = "src/ante"
_LIFECYCLE = "src/ante/bot/lifecycle.py"
_MANAGER = "src/ante/bot/manager.py"
_EXECUTOR = "src/ante/bot/executor.py"
_TREASURY = "src/ante/treasury/treasury.py"

DEFINITIONS = frozenset(
    {
        (_LIFECYCLE, "ALIVE_SHOWN"),
        (_LIFECYCLE, "RESTING_SHOWN"),
        (_LIFECYCLE, "STOPPABLE_SHOWN"),
        (_LIFECYCLE, "SHOWN_PAIRS"),
    }
)

ALLOWED_LITERALS = [
    (
        _TREASURY,
        "Treasury._check_bot_stopped",
        "('stopped', 'created', 'error')",
        "자금 관리는 봇의 상태를 문자열로 받는다 — 전이 모델을 import하면 봇에서 자금"
        " 관리로의 간선과 맞서 새 순환이 생긴다",
    ),
]

_REGISTRATION = frozenset({"_is_registered", "_require_registered"})
_EDIT = "편집의 몸 — 기다림 뒤에 같은 봇인가를 다시 본다"
_KEY = "키의 폐기와 재발급 — 기다림 뒤에 같은 봇인가를 다시 본다"
_DELETING = "「삭제로 가는가」의 판정 — 목록에서 빠졌으면 삭제로 간다"

EXPECTED_REGISTRATION_CALLS = [
    (_MANAGER, "BotManager._update_in_edit", "self._require_registered(bot)", _EDIT),
    (_MANAGER, "BotManager._update_in_edit", "self._require_registered(bot)", _EDIT),
    (_MANAGER, "BotManager._rebind_and_save", "self._require_registered(bot)", _EDIT),
    (
        _MANAGER,
        "BotManager._revoke_key_unless_receiving",
        "self._is_registered(bot)",
        _KEY,
    ),
    (
        _MANAGER,
        "BotManager._revoke_stale_key_before_receiving",
        "self._is_registered(bot)",
        _KEY,
    ),
    (_MANAGER, "BotManager.rotate_signal_key", "self._require_registered(bot)", _KEY),
    (_MANAGER, "BotManager.rotate_signal_key", "self._require_registered(bot)", _KEY),
    (_MANAGER, "BotManager.is_bot_deleting", "self._is_registered(bot)", _DELETING),
    (
        _MANAGER,
        "BotManager._register_supervised",
        "self._is_registered(bot)",
        _DELETING,
    ),
    (
        _MANAGER,
        "BotManager._require_registered",
        "self._is_registered(bot)",
        "도우미 — 등록이 아니면 예외로 바꾼다",
    ),
]

LIFECYCLE_ENTRIES = (
    "start_bot",
    "resume_bot",
    "stop_bot",
    "delete_bot",
    "remove_bot",
    "assign_strategy",
    "change_strategy",
    "update_bot",
    "stop_all",
    "_run_supervised",
    "_stop_supervised",
    "_delete_supervised",
    "_assign_supervised",
    "_edit_supervised",
    "_update_supervised",
    "_stop_all_supervised",
    "_on_stop_request_supervised",
    "_on_account_suspended_supervised",
    "_on_account_activated_supervised",
)
"관리자의 수명주기의 입구: 시작, 재개, 정지, 삭제, 배정, 편집의 공개 함수와 감독의 몸."

EXPECTED_SHOW_CALLS = [
    (_EXECUTOR, "BotEffects.apply", "self._show(effect.after)"),
    (_EXECUTOR, "BotEffects.fail_closed", "self._show(BotStatus.ERROR)"),
]

_MEMBER_NAMES = frozenset(BotStatus.__members__)
_MEMBER_VALUES = frozenset(status.value for status in BotStatus)
_Scope = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def _read(path: str) -> str:
    return (_REPO_ROOT / path).read_text(encoding="utf-8")


def _src_sources() -> dict[str, str]:
    return {
        path.relative_to(_REPO_ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted((_REPO_ROOT / _SRC).rglob("*.py"))
        if "__pycache__" not in path.parts
    }


def _walk(node: ast.AST, owner: tuple[str, ...]) -> Iterator[tuple[ast.AST, str]]:
    """노드마다 (노드, 둘러싼 클래스와 함수의 점 이름)을 낸다. 람다는 건너뛴다."""
    for child in ast.iter_child_nodes(node):
        inner = (*owner, child.name) if isinstance(child, _Scope) else owner
        yield child, ".".join(owner) or "<module>"
        yield from _walk(child, inner)


def _is_member(node: ast.expr) -> bool:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return node.value.id == "BotStatus" and node.attr in _MEMBER_NAMES
    return isinstance(node, ast.Constant) and node.value in _MEMBER_VALUES


def _definition_values(path: str, tree: ast.Module) -> set[int]:
    excluded: set[int] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        else:
            continue
        if isinstance(target, ast.Name) and (path, target.id) in DEFINITIONS:
            excluded.update(id(node) for node in ast.walk(value))
    return excluded


def hand_written_sets(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for path, source in sources.items():
        tree = ast.parse(source)
        excluded = _definition_values(path, tree)
        for node, owner in _walk(tree, ()):
            if not isinstance(node, ast.Tuple | ast.Set | ast.List):
                continue
            if id(node) in excluded or len(node.elts) < 2:
                continue
            if all(_is_member(elt) for elt in node.elts):
                found.append((path, owner, ast.unparse(node)))
    return sorted(found)


def defined_names(source: str) -> set[str]:
    names: set[str] = set()
    for stmt in ast.parse(source).body:
        if isinstance(stmt, ast.Assign):
            names.update(t.id for t in stmt.targets if isinstance(t, ast.Name))
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            names.add(stmt.target.id)
    return names


def calls_of(
    sources: dict[str, str], names: frozenset[str]
) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for path, source in sources.items():
        for node, owner in _walk(ast.parse(source), ()):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in names
            ):
                found.append((path, owner, ast.unparse(node)))
    return sorted(found)


def entry_calls(source: str, entries: tuple[str, ...]) -> dict[str, list[str]]:
    """입구마다 몸(안의 함수와 람다 포함)에 있는 등록의 확인의 글."""
    found: dict[str, list[str]] = {}
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ClassDef) or node.name != "BotManager":
            continue
        for item in node.body:
            if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                if item.name in entries:
                    found[item.name] = [
                        ast.unparse(call)
                        for call in ast.walk(item)
                        if isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Attribute)
                        and call.func.attr in _REGISTRATION
                    ]
    return found


def _expected_registration() -> list[tuple[str, str, str]]:
    return sorted((p, o, t) for p, o, t, _ in EXPECTED_REGISTRATION_CALLS)


# ── 실제 트리 ────────────────────────────────────────────────────


def test_no_hand_written_shown_set_outside_the_allowed_sites() -> None:
    assert all(reason for *_, reason in ALLOWED_LITERALS)
    expected = sorted((p, o, t) for p, o, t, _ in ALLOWED_LITERALS)
    assert hand_written_sets(_src_sources()) == expected


def test_excluded_definitions_exist_in_the_lifecycle_model() -> None:
    names = {name for path, name in DEFINITIONS if path == _LIFECYCLE}
    assert names <= defined_names(_read(_LIFECYCLE))


def test_registration_checks_are_the_listed_sites() -> None:
    assert all(reason for *_, reason in EXPECTED_REGISTRATION_CALLS)
    assert calls_of(_src_sources(), _REGISTRATION) == _expected_registration()


def test_lifecycle_entries_do_not_check_registration() -> None:
    found = entry_calls(_read(_MANAGER), LIFECYCLE_ENTRIES)
    assert sorted(found) == sorted(LIFECYCLE_ENTRIES)
    assert found == {name: [] for name in LIFECYCLE_ENTRIES}


def test_show_is_called_from_the_listed_sites() -> None:
    assert calls_of(_src_sources(), frozenset({"_show"})) == EXPECTED_SHOW_CALLS


# ── 대조군 ───────────────────────────────────────────────────────


def _replace_once(source: str, old: str, new: str) -> str:
    assert source.count(old) == 1, old
    return source.replace(old, new)


def test_control_hand_written_set_is_caught() -> None:
    sources = _src_sources()
    sources[_MANAGER] += (
        "\n\ndef _probe(bot: object) -> bool:\n"
        "    return bot in {BotStatus.STOPPED, BotStatus.ERROR}\n"
    )
    assert (
        _MANAGER,
        "_probe",
        "{BotStatus.STOPPED, BotStatus.ERROR}",
    ) in hand_written_sets(sources)


def test_control_hand_written_strings_are_caught() -> None:
    sources = {_MANAGER: "X = ['running', 'stopping']\n"}
    assert hand_written_sets(sources) == [
        (_MANAGER, "<module>", "['running', 'stopping']")
    ]


def test_control_set_outside_the_definitions_is_caught() -> None:
    sources = {_LIFECYCLE: "OTHER = frozenset({BotStatus.CREATED, BotStatus.ERROR})\n"}
    assert hand_written_sets(sources) == [
        (_LIFECYCLE, "<module>", "{BotStatus.CREATED, BotStatus.ERROR}")
    ]


def test_control_registration_check_in_an_entry_is_caught() -> None:
    source = _read(_MANAGER)
    tree = ast.parse(source)
    start = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "start_bot"
    )
    lines = source.splitlines(keepends=True)
    first = start.body[0]
    indent = " " * first.col_offset
    lines.insert(first.lineno - 1, f"{indent}self._is_registered(self._bots[bot_id])\n")
    mutated = "".join(lines)
    assert entry_calls(mutated, LIFECYCLE_ENTRIES)["start_bot"] == [
        "self._is_registered(self._bots[bot_id])"
    ]
    assert calls_of({_MANAGER: mutated}, _REGISTRATION) != _expected_registration()


def test_control_removed_registration_check_is_caught() -> None:
    source = _replace_once(
        _read(_MANAGER),
        "        return bot is not None and not self._is_registered(bot)\n",
        "        return bot is not None\n",
    )
    assert calls_of({_MANAGER: source}, _REGISTRATION) != _expected_registration()


def test_control_third_show_call_is_caught() -> None:
    source = _read(_EXECUTOR) + (
        "\n\nclass _Probe:\n"
        "    def _p(self) -> None:\n"
        "        self._show(BotStatus.STOPPED)\n"
    )
    assert calls_of({_EXECUTOR: source}, frozenset({"_show"})) == sorted(
        [
            *EXPECTED_SHOW_CALLS,
            (_EXECUTOR, "_Probe._p", "self._show(BotStatus.STOPPED)"),
        ]
    )


def test_control_fail_closed_showing_stopped_is_caught() -> None:
    source = _replace_once(
        _read(_EXECUTOR),
        "        self._show(BotStatus.ERROR)\n",
        "        self._show(BotStatus.STOPPED)\n",
    )
    assert calls_of({_EXECUTOR: source}, frozenset({"_show"})) != EXPECTED_SHOW_CALLS
