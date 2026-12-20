"""봇의 보이는 상태의 집합, 등록의 확인, 표시 함수의 자리를 잠그는 구조 테스트 (#3722).

**손으로 적은 집합**: ``src/ante`` 의 튜플, 집합, 리스트 리터럴 가운데 원소가 둘
이상이고 모두 보이는 상태의 멤버(``BotStatus.<멤버>`` 나 그 값의 문자열)인 것의
(파일, 둘러싼 함수, ``ast.unparse``)가 ``ALLOWED_LITERALS`` 와 같다. 전이 모델의 정의
``DEFINITIONS`` (``NAMED_SHOWN`` 의 집합과 ``SHOWN_PAIRS``)의 값 안은 세지 않는다. 한 식
안에서 그 멤버 둘 이상과 견주는 ``or`` 로 이은 같음의 비교(``==`` 와 ``is``)와
``and`` 로 이은 다름의 비교(``!=`` 와 ``is not``)도 ``ALLOWED_COMPARISONS`` 와 같다.
뜻이 같은 자리는 전이 모델의 이름 붙은 집합을 쓴다. 전이 모델에서 이름이 ``_SHOWN``
으로 끝나는 정의는 ``NAMED_SHOWN`` 의 키와 같다.

**등록의 확인**: ``src/ante`` 에서 ``_is_registered`` 와 ``_require_registered`` 를
부르는 자리의 (파일, 둘러싼 함수, 호출의 글)이 ``EXPECTED_REGISTRATION_CALLS`` 와
같다(더해도 빼도 실패한다, 까닭은 넷째 칸). ``BotManager`` 의 코루틴 전부가 수명주기의
입구 ``LIFECYCLE_ENTRIES``, 그 허용된 부르는 자리, 「그 밖」
``OTHER_COROUTINES`` (까닭은 둘째 칸) 가운데 꼭 하나에 든다(더해도 빼도 실패한다).
이름이 ``_supervised`` 로 끝나는 코루틴은 모두 입구다. 입구의 몸에는 그 호출이 없다.

**표시 함수**: ``src/ante`` 에서 실행기의 ``_show`` 를 부르는 자리가
``EXPECTED_SHOW_CALLS`` 와 같다 — 효과의 적용 하나와, 감독자가 결함으로 닫힐 때 앞의
값과 관계없이 오류를 쓰는 하나다.

알려진 한계: 둘러싼 함수의 이름으로 보므로 입구가 도우미를 거쳐 확인하는 것은 잡지
못한다(배정의 입구 ``_assign_supervised`` 가 편집의 몸 ``_rebind_and_save`` 와 키의
폐기를 거쳐 확인한다). 코루틴이 아닌 메서드는 가르지 않는다(그 안의 확인은 허용 목록의
같음이 잡는다). 손으로 적은 집합의 검사는 ``.value`` 로 쓴 멤버, 별칭으로 import한
enum, 원소가 하나인 리터럴, 멤버와 다른 값이 섞인 리터럴, ``in`` 이 아닌 다른 꼴(예:
``match``)은 세지 않는다. 이름(``Name``)으로 가리킨 집합과 다른 이름으로 감싼 호출,
문자열 안의 이름도 세지 않는다.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

from ante.bot import lifecycle
from ante.bot.config import BotStatus

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = "src/ante"
_LIFECYCLE = "src/ante/bot/lifecycle.py"
_MANAGER = "src/ante/bot/manager.py"
_EXECUTOR = "src/ante/bot/executor.py"
_TREASURY = "src/ante/treasury/treasury.py"

DEFINITIONS = frozenset(
    {(_LIFECYCLE, name) for name in lifecycle.NAMED_SHOWN}
    | {(_LIFECYCLE, "SHOWN_PAIRS")}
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

ALLOWED_COMPARISONS: list[tuple[str, str, str, str]] = []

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
    "initialize",
    "restore_bots",
    "_restore_bot",
    "create_bot",
    "_create_bot",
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
    "_settle_account",
)
"관리자의 수명주기의 입구: 기동, 복원, 생성, 시작, 재개, 정지, 삭제, 배정, 편집, 계좌."

_SWEEP = "계좌 정지의 주문 정리의 도우미 — 봇의 수명주기를 바꾸지 않는다"

OTHER_COROUTINES = {
    "is_bot_id_taken": "조회",
    "_is_deleted_bot_id": "조회",
    "_strategy_meta": "조회",
    "_refuse_suspended_account": "계좌의 상태의 조회",
    "get_signal_key": "키의 조회",
    "validate_signal_key": "키의 대조",
    "_change_in_edit": "편집의 몸 — 기다림 뒤의 확인은 부르는 _rebind_and_save가 한다",
    "_edit_in": "감독자 안에서 편집의 몸을 돌린다 — 확인은 편집의 몸이 한다",
    "_prepare_strategy": "전략의 준비",
    "_rollback_update": "편집의 되돌림",
    "_save_bot_config": "설정의 저장",
    "_notify_cleanup_failure": "알림",
    "_run_suspension_cleanup": _SWEEP,
    "_sweep_round": _SWEEP,
    "_sweep_account": _SWEEP,
    "_notify_sweep": _SWEEP,
    "_request_cancel": _SWEEP,
    "_still_open": _SWEEP,
    "_cancel_outcome": _SWEEP,
}
"입구도 허용된 부르는 자리도 아닌 관리자의 코루틴과 그 까닭."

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
    """노드마다 (노드, 둘러싼 클래스와 함수의 점 이름). 람다 안은 바깥의 이름이다."""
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


def _member_comparands(node: ast.BoolOp) -> int:
    want = (ast.Eq, ast.Is) if isinstance(node.op, ast.Or) else (ast.NotEq, ast.IsNot)
    count = 0
    for value in node.values:
        if (
            isinstance(value, ast.Compare)
            and len(value.ops) == 1
            and isinstance(value.ops[0], want)
        ):
            count += sum(_is_member(side) for side in (value.left, *value.comparators))
    return count


def hand_written_comparisons(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """멤버 둘 이상과 견주는 ``or`` 의 같음과 ``and`` 의 다름의 비교의 자리."""
    found: list[tuple[str, str, str]] = []
    for path, source in sources.items():
        for node, owner in _walk(ast.parse(source), ()):
            if isinstance(node, ast.BoolOp) and _member_comparands(node) >= 2:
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


def manager_coroutines(source: str) -> list[str]:
    """``BotManager`` 의 본문에 바로 있는 코루틴의 이름(정의의 차례)."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef) and node.name == "BotManager":
            return [
                item.name
                for item in node.body
                if isinstance(item, ast.AsyncFunctionDef)
            ]
    return []


def _allowed_owners() -> set[str]:
    return {
        owner.removeprefix("BotManager.")
        for path, owner, _, _ in EXPECTED_REGISTRATION_CALLS
        if path == _MANAGER
    }


def classification_problems(source: str) -> list[str]:
    """코루틴마다 입구, 허용된 자리, 그 밖 가운데 꼭 하나에 드는지 본다."""
    actual = manager_coroutines(source)
    groups = {
        "입구": set(LIFECYCLE_ENTRIES),
        "허용된 자리": _allowed_owners() & set(actual),
        "그 밖": set(OTHER_COROUTINES),
    }
    problems = [
        f"{name}: {[g for g, names in groups.items() if name in names]}"
        for name in actual
        if sum(name in names for names in groups.values()) != 1
    ]
    stale = set().union(*groups.values()) - set(actual)
    problems += [f"{name}: 관리자에 없다" for name in sorted(stale)]
    problems += [
        f"{name}: 감독의 몸인데 입구가 아니다"
        for name in actual
        if name.endswith("_supervised") and name not in LIFECYCLE_ENTRIES
    ]
    return problems


def _expected_registration() -> list[tuple[str, str, str]]:
    return sorted((p, o, t) for p, o, t, _ in EXPECTED_REGISTRATION_CALLS)


# ── 실제 트리 ────────────────────────────────────────────────────


def test_no_hand_written_shown_set_outside_the_allowed_sites() -> None:
    assert all(reason for *_, reason in ALLOWED_LITERALS)
    expected = sorted((p, o, t) for p, o, t, _ in ALLOWED_LITERALS)
    assert hand_written_sets(_src_sources()) == expected


def test_no_hand_written_shown_comparison_outside_the_allowed_sites() -> None:
    assert all(reason for *_, reason in ALLOWED_COMPARISONS)
    expected = sorted((p, o, t) for p, o, t, _ in ALLOWED_COMPARISONS)
    assert hand_written_comparisons(_src_sources()) == expected


def test_excluded_definitions_exist_in_the_lifecycle_model() -> None:
    names = {name for path, name in DEFINITIONS if path == _LIFECYCLE}
    defined = defined_names(_read(_LIFECYCLE))
    assert names <= defined
    shown = {n for n in defined if n.endswith("_SHOWN")} - {"NAMED_SHOWN"}
    assert shown == set(lifecycle.NAMED_SHOWN)


def test_registration_checks_are_the_listed_sites() -> None:
    assert all(reason for *_, reason in EXPECTED_REGISTRATION_CALLS)
    assert calls_of(_src_sources(), _REGISTRATION) == _expected_registration()


def test_every_manager_coroutine_is_classified() -> None:
    assert all(OTHER_COROUTINES.values())
    assert classification_problems(_read(_MANAGER)) == []


def test_public_coroutines_are_entries_or_listed() -> None:
    public = {n for n in manager_coroutines(_read(_MANAGER)) if not n.startswith("_")}
    entries = public & set(LIFECYCLE_ENTRIES)
    others = public & (set(OTHER_COROUTINES) | _allowed_owners())
    assert entries | others == public
    assert not entries & others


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


def test_control_or_comparison_is_caught() -> None:
    sources = {
        _MANAGER: "def f(s):\n"
        "    return s == BotStatus.RUNNING or s == BotStatus.STOPPING\n"
        "def g(s):\n"
        "    return s != 'created' and s != 'stopped'\n"
        "def h(s):\n"
        "    return s == BotStatus.RUNNING or s is None\n"
        "def i(s):\n"
        "    return s is BotStatus.RUNNING or s is BotStatus.STOPPING\n"
        "def j(s):\n"
        "    return s is not BotStatus.CREATED and s is not BotStatus.STOPPED\n"
    }
    assert hand_written_comparisons(sources) == [
        (_MANAGER, "f", "s == BotStatus.RUNNING or s == BotStatus.STOPPING"),
        (_MANAGER, "g", "s != 'created' and s != 'stopped'"),
        (_MANAGER, "i", "s is BotStatus.RUNNING or s is BotStatus.STOPPING"),
        (_MANAGER, "j", "s is not BotStatus.CREATED and s is not BotStatus.STOPPED"),
    ]


def test_control_new_public_coroutine_is_caught() -> None:
    source = _replace_once(
        _read(_MANAGER),
        "    async def start_bot(self, bot_id: str) -> None:\n",
        "    async def probe_bot(self, bot_id: str) -> None:\n"
        "        return None\n\n"
        "    async def start_bot(self, bot_id: str) -> None:\n",
    )
    assert classification_problems(source) == ["probe_bot: []"]


def test_control_new_supervised_body_is_caught() -> None:
    source = _replace_once(
        _read(_MANAGER),
        "    async def start_bot(self, bot_id: str) -> None:\n",
        "    async def _probe_supervised(self, bot_id: str) -> None:\n"
        "        return None\n\n"
        "    async def start_bot(self, bot_id: str) -> None:\n",
    )
    assert classification_problems(source) == [
        "_probe_supervised: []",
        "_probe_supervised: 감독의 몸인데 입구가 아니다",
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
