"""봇 상태를 쓰는 자리가 실행기의 표시로 모였는지 잠그는 구조 테스트 (#2699, #3705).

**상태 대입**: ``src/ante/bot/bot.py``·``src/ante/bot/manager.py``·
``src/ante/bot/executor.py`` 에서 대상이 ``.status`` 속성인 ``Assign``/``AnnAssign``/
``AugAssign`` (대상은 튜플·리스트·``Starred`` 안까지 펼친다)의 (파일, 둘러싼 함수,
값의 ``ast.unparse``)가 리터럴 목록 2개와 같다. 생성자의 초기값 1개, 감독자의
실행기의 표시(``ShowStatus``, 닫힌 채 멈춤도 이것을 부른다) 1개다.
``src/ante`` 의 다른 파일에서 대상이 속성이고 값이 ``BotStatus.<멤버>`` 이거나
``BotStatus(...)`` 호출인 대입은 0이다.

**옛 전이 함수**: ``src/ante/bot/`` 안에서 ``_transition_status`` 와
``_require_transition`` 의 정의와 호출은 0이다. 다른 모듈의 같은 이름 함수(계좌·
멤버·결재)는 그 모듈의 구조 테스트가 잠근다.

**봇 상태 SQL**: ``src/ante`` 의 문자열 상수를 공백을 정규화하고 대문자로 바꿔
읽는다. ``UPDATE bots`` 를 담고 ``SET`` 절(``SET`` 과 ``WHERE`` 사이, 쉼표로 나눈
각 항의 ``=`` 왼쪽)에 ``status`` 가 있는 것은 실행기의 ``BotEffects._save_deleted``
안의 1개뿐이고, ``status`` 항의 오른쪽이 ``?`` 다. 서버가 꺼져 있을 때의 삭제
(``src/ante/cli/commands/bot.py`` 의 ``_run_bot_remove_cold_path``)에는 ``bots`` 의
쓰기가 없다 — 바라는 상태의 저장소로만 쓴다(#3718). ``INSERT [OR …] INTO bots``·
``REPLACE INTO bots`` 를 담은 것은 ``BotManager._save_bot_config`` 안의 1개뿐이고,
열 목록과 ``DO UPDATE SET`` 절에 ``status`` 가 없다.

**봇의 행을 고치거나 지우는 SQL** (#3748): 같은 문자열 상수에서 ``UPDATE [OR …] bots``
의 자리는 고치는 열과 관계없이 ``BotEffects._save_deleted`` 안의 1개뿐이고, ``DELETE
FROM bots`` 는 0이다. 삭제된 행을 고치지 않는 조건은 ``_save_bot_config`` 의 문장에만
있으므로, 다른 쓰기가 더해지면 삭제된 행을 고치는 길이 다시 열린다.

**시그널 키를 만들고 지우는 자리** (#3748): 같은 문자열 상수에서 ``signal_keys`` 의
삽입은 ``SignalKeyManager`` 의 ``generate`` 와 ``rotate`` 에, 삭제는 ``rotate`` 와
``revoke`` 에 하나씩이고 갱신은 0이다. ``ON CONFLICT … DO UPDATE`` 가 든 삽입은 삽입으로
센다. ``src/ante`` 에서 이름이 ``generate`` 나 ``rotate`` 인 속성은 부르든 넘기든 받는
쪽의 이름과 관계없이 모두 세어 ``EXPECTED_KEY_ISSUES`` 와 같다(키의 것은 생성의 자동
발급과 재발급 하나씩, 남은 하나는 보고서의 생성기다). 키의 폐기는 등록을 확인하지
않으므로, 키를 만드는 다른 길이 더해지면 삭제된 봇에 키가 남는 길이 다시 열린다.

파일마다의 트리와 문자열 상수는 소스의 글자로 캐시한다 — 대조군이 바꿔 넣은 소스는
글자가 달라 다시 읽는다. 캐시한 것은 읽기만 하고, 이 파일의 테스트가 끝나면 비운다.

뒤쪽 대조군은 목록마다 실제 소스에 자리를 하나 더하거나 빼서 판정이 달라지는지
본다.

알려진 한계: ``setattr``, ``__dict__`` 쓰기, ``tests/`` 안의 ``status`` 직접
대입(여러 테스트가 픽스처로 쓴다), 테이블 기본값(``DEFAULT 'created'``), 상태
리터럴을 읽는 SQL은 세지 않는다. SQL의 검사는 문자열 상수를 하나씩 본다. f-string과
``+`` 로 이어 붙인 SQL은 조각마다 보므로, 동사와 표의 이름이 한 조각에 있으면 세고
갈라져 있으면(``f"UPDATE {table}"``) 세지 않는다. 키를 만드는 자리의 검사는
``getattr`` 로 이름을 문자열로 준 것을 세지 않는다. 다른 표를 고치면서 ``bots`` 를
읽기만 하는 문장은 봇의 행의 쓰기가 아니라 세지 않는다. ``status`` 의 검사는
다음도 세지 않는다.

- 열의 이름이 다른 조각에 있는 SQL
- ``UPDATE OR <conflict> bots`` (고치는 자리의 검사는 센다)
- ``SET`` 안의 서브쿼리와 행 값 대입(``SET (a, status) = …``)
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from functools import cache
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"
_BOT = "src/ante/bot/bot.py"
_MANAGER = "src/ante/bot/manager.py"
_OFFLINE = "src/ante/cli/commands/bot.py"
_OFFLINE_DELETE = "_run_bot_remove_cold_path"
_EXECUTOR = "src/ante/bot/executor.py"
_KEYS = "src/ante/bot/signal_key.py"
_FEED = "src/ante/feed/pipeline/orchestrator.py"
_RECONCILE = "src/ante/bot/reconcile_scheduler.py"
_BOT_PACKAGE = "src/ante/bot/"
_TRANSITION_FUNCS = frozenset({"_transition_status", "_require_transition"})


def _table(name: str) -> str:
    """동사 뒤의 표의 이름. 따옴표와 스키마를 붙인 꼴도 맞는다."""
    quote = r"[\"'`\[\]]?"
    schema = rf"(?:{quote}\w+{quote}\s*\.\s*)?"
    return rf"\b\s*{schema}{quote}{name}\b(?!{quote}\s*\.){quote}"


def _change(name: str) -> re.Pattern[str]:
    return re.compile(rf"\bUPDATE(?:\s+OR\s+\w+)?{_table(name)}")


def _delete(name: str) -> re.Pattern[str]:
    return re.compile(rf"\bDELETE\s+FROM{_table(name)}")


def _insert(name: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:INSERT(?:\s+OR\s+\w+)?|REPLACE)\s+INTO{_table(name)}")


_UPDATE_BOTS = re.compile(rf"\bUPDATE{_table('BOTS')}")
_CHANGE_BOTS = _change("BOTS")
_DELETE_BOTS = _delete("BOTS")
_INSERT_BOTS = _insert("BOTS")
_CHANGE_KEYS = _change("SIGNAL_KEYS")
_DELETE_KEYS = _delete("SIGNAL_KEYS")
_INSERT_KEYS = _insert("SIGNAL_KEYS")
_KEY_ISSUERS = frozenset({"generate", "rotate"})

EXPECTED_STATUS_ASSIGNMENTS = [
    (_BOT, "__init__", "status"),
    (_EXECUTOR, "_show", "after"),
]

EXPECTED_STATUS_UPDATES = [
    (_EXECUTOR, "BotEffects._save_deleted"),
]

EXPECTED_UPDATES = [
    (_EXECUTOR, "BotEffects._save_deleted"),
]

EXPECTED_DELETES: list[tuple[str, str]] = []

EXPECTED_INSERTS = [(_MANAGER, "BotManager._save_bot_config")]

EXPECTED_KEY_INSERTS = [
    (_KEYS, "SignalKeyManager.generate"),
    (_KEYS, "SignalKeyManager.rotate"),
]

EXPECTED_KEY_DELETES = [
    (_KEYS, "SignalKeyManager.revoke"),
    (_KEYS, "SignalKeyManager.rotate"),
]

EXPECTED_KEY_UPDATES: list[tuple[str, str]] = []

EXPECTED_KEY_ISSUES = [
    (_MANAGER, "BotManager._create_bot", "self._signal_key_manager.generate"),
    (_MANAGER, "BotManager.rotate_signal_key", "self._signal_key_manager.rotate"),
    (_FEED, "FeedOrchestrator._save_report", "generator.generate"),
]


def _real_sources() -> dict[str, str]:
    return {
        path.relative_to(_REPO_ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(_SRC.rglob("*.py"))
    }


def _owners(tree: ast.Module) -> dict[int, str]:
    owner: dict[int, str] = {}

    def visit(node: ast.AST, chain: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            inner = chain
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                inner = (*chain, child.name)
            owner[id(child)] = ".".join(chain) or "<module>"
            visit(child, inner)

    visit(tree, ())
    return owner


@cache
def _parsed(source: str) -> tuple[ast.Module, dict[int, str]]:
    tree = ast.parse(source)
    return tree, _owners(tree)


@pytest.fixture(scope="module", autouse=True)
def _drop_the_cache() -> Iterator[None]:
    yield
    _parsed.cache_clear()
    _constants.cache_clear()


def _leaf(owner: str) -> str:
    return owner.rsplit(".", 1)[-1]


def _flatten_targets(target: ast.expr) -> list[ast.expr]:
    if isinstance(target, ast.Tuple | ast.List):
        out: list[ast.expr] = []
        for elt in target.elts:
            out.extend(_flatten_targets(elt))
        return out
    if isinstance(target, ast.Starred):
        return _flatten_targets(target.value)
    return [target]


def _assignments(tree: ast.Module) -> list[ast.Assign | ast.AnnAssign | ast.AugAssign]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign)
    ]


def _targets(node: ast.Assign | ast.AnnAssign | ast.AugAssign) -> list[ast.expr]:
    raw = node.targets if isinstance(node, ast.Assign) else [node.target]
    return [t for target in raw for t in _flatten_targets(target)]


def status_assignments(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for path in (_BOT, _MANAGER, _EXECUTOR):
        tree, owner = _parsed(sources[path])
        for node in _assignments(tree):
            if any(
                isinstance(t, ast.Attribute) and t.attr == "status"
                for t in _targets(node)
            ):
                value = ast.unparse(node.value) if node.value is not None else ""
                found.append((path, _leaf(owner[id(node)]), value))
    return sorted(found)


def _is_bot_status_value(value: ast.expr | None) -> bool:
    if isinstance(value, ast.Call):
        value = value.func
        return isinstance(value, ast.Name) and value.id == "BotStatus"
    return (
        isinstance(value, ast.Attribute)
        and isinstance(value.value, ast.Name)
        and value.value.id == "BotStatus"
    )


def bot_status_values_elsewhere(sources: dict[str, str]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for path, source in sources.items():
        if path in (_BOT, _MANAGER, _EXECUTOR):
            continue
        tree, _ = _parsed(source)
        for node in _assignments(tree):
            if any(isinstance(t, ast.Attribute) for t in _targets(node)) and (
                _is_bot_status_value(node.value)
            ):
                found.append((path, ast.unparse(node)))
    return sorted(found)


def _callee_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ast.unparse(func)


def _bot_module_sources(sources: dict[str, str]) -> dict[str, str]:
    return {p: s for p, s in sources.items() if p.startswith(_BOT_PACKAGE)}


def transition_calls(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for path, source in _bot_module_sources(sources).items():
        tree, owner = _parsed(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _callee_name(node) in _TRANSITION_FUNCS:
                second = ast.unparse(node.args[1]) if len(node.args) > 1 else ""
                found.append((path, _leaf(owner[id(node)]), second))
    return sorted(found)


def transition_function_definitions(
    sources: dict[str, str],
) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for path, source in _bot_module_sources(sources).items():
        tree, owner = _parsed(source)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
                and node.name in _TRANSITION_FUNCS
            ):
                found.append((path, owner[id(node)], node.name))
    return sorted(found)


def _normalized(text: str) -> str:
    return " ".join(text.split()).upper()


def _set_terms(sql: str) -> dict[str, str]:
    match = re.search(r"\bSET\b(.*?)(?:\bWHERE\b|$)", sql)
    if match is None:
        return {}
    terms: dict[str, str] = {}
    for item in match.group(1).split(","):
        if "=" in item:
            left, right = item.split("=", 1)
            terms[left.strip()] = right.strip()
    return terms


@cache
def _constants(source: str) -> tuple[tuple[str, str], ...]:
    """문자열 상수마다 (둘러싼 함수, 정규화한 글)."""
    tree, owner = _parsed(source)
    return tuple(
        (owner[id(node)], _normalized(node.value))
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


def _sql_constants(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    return [
        (path, owner, text)
        for path, source in sources.items()
        for owner, text in _constants(source)
    ]


def _status_update_sql(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    return sorted(
        (path, owner, sql)
        for path, owner, sql in _sql_constants(sources)
        if _UPDATE_BOTS.search(sql) and "STATUS" in _set_terms(sql)
    )


def status_updates(sources: dict[str, str]) -> list[tuple[str, str]]:
    return [(path, owner) for path, owner, _ in _status_update_sql(sources)]


def status_update_values(sources: dict[str, str]) -> list[str]:
    return [_set_terms(sql)["STATUS"] for _, _, sql in _status_update_sql(sources)]


def _sites(sources: dict[str, str], pattern: re.Pattern[str]) -> list[tuple[str, str]]:
    """그 꼴이 든 자리. 한 상수에 여러 번 들면 그만큼 센다."""
    return sorted(
        (path, owner)
        for path, owner, sql in _sql_constants(sources)
        for _ in pattern.finditer(sql)
    )


def bot_updates(sources: dict[str, str]) -> list[tuple[str, str]]:
    return _sites(sources, _CHANGE_BOTS)


def bot_deletes(sources: dict[str, str]) -> list[tuple[str, str]]:
    return _sites(sources, _DELETE_BOTS)


def key_issues(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """이름이 ``generate`` 나 ``rotate`` 인 속성의 자리(부르든 넘기든)."""
    found: list[tuple[str, str, str]] = []
    for path, source in sources.items():
        tree, owner = _parsed(source)
        found.extend(
            (path, owner[id(node)], ast.unparse(node))
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and node.attr in _KEY_ISSUERS
        )
    return sorted(found)


def _insert_sql(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    return sorted(
        (path, owner, sql)
        for path, owner, sql in _sql_constants(sources)
        if _INSERT_BOTS.search(sql)
    )


def bot_inserts(sources: dict[str, str]) -> list[tuple[str, str]]:
    return [(path, owner) for path, owner, _ in _insert_sql(sources)]


def insert_columns(sources: dict[str, str]) -> list[tuple[set[str], set[str]]]:
    found: list[tuple[set[str], set[str]]] = []
    for _, _, sql in _insert_sql(sources):
        listed = re.search(rf"\bINTO{_table('BOTS')}\s*\(([^)]*)\)", sql)
        columns = {c.strip() for c in listed.group(1).split(",")} if listed else set()
        found.append((columns, set(_set_terms(sql))))
    return found


# ── 실제 트리 ────────────────────────────────────────────────────


def test_old_transition_functions_are_not_defined_in_the_bot_package():
    assert transition_function_definitions(_real_sources()) == []


def test_status_is_assigned_only_at_known_sites():
    assert status_assignments(_real_sources()) == EXPECTED_STATUS_ASSIGNMENTS


def test_bot_status_values_are_not_assigned_elsewhere():
    assert bot_status_values_elsewhere(_real_sources()) == []


def test_old_transition_functions_are_not_called_in_the_bot_package():
    assert transition_calls(_real_sources()) == []


def test_bot_status_is_updated_only_in_delete_paths_with_a_parameter():
    sources = _real_sources()
    assert status_updates(sources) == EXPECTED_STATUS_UPDATES
    assert status_update_values(sources) == ["?"]


def test_bots_rows_are_updated_only_in_save_deleted_and_never_deleted():
    sources = _real_sources()
    assert bot_updates(sources) == EXPECTED_UPDATES
    assert bot_deletes(sources) == EXPECTED_DELETES


def test_signal_keys_are_written_only_in_the_key_manager():
    sources = _real_sources()
    assert _sites(sources, _INSERT_KEYS) == EXPECTED_KEY_INSERTS
    assert _sites(sources, _DELETE_KEYS) == EXPECTED_KEY_DELETES
    assert _sites(sources, _CHANGE_KEYS) == EXPECTED_KEY_UPDATES


def test_keys_are_issued_only_by_the_creation_and_the_rotation():
    assert key_issues(_real_sources()) == EXPECTED_KEY_ISSUES


def _offline_bots_writes(sources: dict[str, str]) -> list[str]:
    """꺼졌을 때의 삭제 함수 안의 ``bots`` 를 쓰는 SQL(``UPDATE``·``INSERT``·
    ``REPLACE``·``DELETE``)."""
    tree, _ = _parsed(sources[_OFFLINE])
    (func,) = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == _OFFLINE_DELETE
    ]
    writes = re.compile(
        r"\b(?:UPDATE|INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|DELETE\s+FROM)"
        + _table("BOTS")
    )
    return [
        node.value
        for node in ast.walk(func)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and writes.search(" ".join(node.value.upper().split()))
    ]


def test_the_offline_delete_writes_no_bots_row():
    """꺼졌을 때의 삭제는 ``bots.status`` 를 쓰지 않는다(바라는 상태만 적는다)."""
    assert _offline_bots_writes(_real_sources()) == []


def test_bots_are_inserted_only_in_save_bot_config_without_status():
    sources = _real_sources()
    assert bot_inserts(sources) == EXPECTED_INSERTS
    ((columns, update_columns),) = insert_columns(sources)
    assert columns == {"BOT_ID", "NAME", "STRATEGY_ID", "ACCOUNT_ID", "CONFIG_JSON"}
    assert "STATUS" not in update_columns
    assert "CONFIG_JSON" in update_columns


# ── 대조군 ───────────────────────────────────────────────────────


def _replace_once(source: str, old: str, new: str) -> str:
    assert source.count(old) == 1, old
    return source.replace(old, new)


def _with(path: str, old: str, new: str) -> dict[str, str]:
    sources = _real_sources()
    sources[path] = _replace_once(sources[path], old, new)
    return sources


def test_control_extra_status_assignment_is_caught():
    sources = _with(
        _MANAGER,
        "            del self._bots[bot.bot_id]\n",
        "            del self._bots[bot.bot_id]\n"
        "            bot.status = BotStatus.DELETED\n",
    )
    found = status_assignments(sources)
    assert len(found) == len(EXPECTED_STATUS_ASSIGNMENTS) + 1
    assert (_MANAGER, "_forget", "BotStatus.DELETED") in found


def test_control_tuple_status_assignment_is_caught():
    sources = _with(
        _BOT,
        "        self._bound_strategy_id = strategy_id\n",
        "        self._bound_strategy_id = strategy_id\n"
        "        self.status, x = BotStatus.STOPPING, 1\n",
    )
    assert (_BOT, "rebind_strategy", "(BotStatus.STOPPING, 1)") in status_assignments(
        sources
    )


def test_control_missing_status_assignment_is_caught():
    sources = _with(
        _EXECUTOR,
        "        self._bot.status = after\n",
        "        pass\n",
    )
    found = status_assignments(sources)
    assert len(found) == len(EXPECTED_STATUS_ASSIGNMENTS) - 1
    assert (_EXECUTOR, "_show", "after") not in found


def test_control_bot_status_value_elsewhere_is_caught():
    sources = _with(
        _RECONCILE,
        "logger = logging.getLogger(__name__)\n",
        "logger = logging.getLogger(__name__)\n"
        "logger.status = BotStatus.STOPPED\n"
        "logger.restored = BotStatus('stopped')\n",
    )
    assert bot_status_values_elsewhere(sources) == [
        (_RECONCILE, "logger.restored = BotStatus('stopped')"),
        (_RECONCILE, "logger.status = BotStatus.STOPPED"),
    ]


@pytest.mark.parametrize("name", sorted(_TRANSITION_FUNCS))
def test_control_extra_transition_call_is_caught(name: str):
    sources = _with(
        _MANAGER,
        "            del self._bots[bot.bot_id]\n",
        "            del self._bots[bot.bot_id]\n"
        f"            {name}(bot, BotStatus.RUNNING)\n",
    )
    assert transition_calls(sources) == [(_MANAGER, "_forget", "BotStatus.RUNNING")]


def test_control_revived_module_transition_function_is_caught():
    sources = _real_sources()
    sources[_BOT] += (
        "\n\ndef _transition_status(bot: Bot, target: BotStatus) -> BotStatus:\n"
        "    bot.status = target\n"
        "    return target\n"
    )
    assert transition_function_definitions(sources) == [
        (_BOT, "<module>", "_transition_status")
    ]
    assert (_BOT, "_transition_status", "target") in status_assignments(sources)


def test_control_transition_function_as_method_is_caught():
    sources = _with(
        _BOT,
        "    def __init__(\n        self,\n        config: BotConfig,\n",
        "    def _require_transition(self, target: BotStatus) -> None:\n"
        "        pass\n\n"
        "    def __init__(\n        self,\n        config: BotConfig,\n",
    )
    assert (_BOT, "Bot", "_require_transition") in transition_function_definitions(
        sources
    )


def test_control_literal_status_update_is_caught():
    sources = _with(
        _EXECUTOR,
        "UPDATE bots SET status = ?, updated_at",
        "UPDATE bots SET status = 'deleted', updated_at",
    )
    assert status_updates(sources) == EXPECTED_STATUS_UPDATES
    assert status_update_values(sources) == ["'DELETED'"]


def test_control_a_status_write_in_the_offline_delete_is_caught():
    sources = _with(
        _OFFLINE,
        "        await DesiredStore(db).save(",
        '        await db.execute("UPDATE bots SET status = ? WHERE bot_id = ?", ())\n'
        "        await DesiredStore(db).save(",
    )
    assert len(_offline_bots_writes(sources)) == 1
    assert status_updates(sources) == [
        (_EXECUTOR, "BotEffects._save_deleted"),
        (_OFFLINE, _OFFLINE_DELETE),
    ]


def test_control_extra_status_update_is_caught():
    sources = _with(
        _MANAGER,
        "            \"SELECT 1 FROM bots WHERE bot_id = ? AND status = 'deleted'\",\n",
        '            "update   bots set name = ?,status = ? WHERE bot_id = ?",\n',
    )
    assert status_updates(sources) == [
        (_EXECUTOR, "BotEffects._save_deleted"),
        (_MANAGER, "BotManager._is_deleted_bot_id"),
    ]


@pytest.mark.parametrize(
    ("sql", "updates", "deletes"),
    [
        ("UPDATE bots SET name = ? WHERE bot_id = ?", 1, 0),
        ("update or ignore\\n  bots set name = ?", 1, 0),
        ("DELETE FROM bots WHERE bot_id = ?", 0, 1),
        ("UPDATE main.bots SET name = ?", 1, 0),
        ("UPDATE [bots] SET name = ?", 1, 0),
        ("DELETE FROM 'main' . `bots`", 0, 1),
        ("UPDATE bots_copy SET name = ?", 0, 0),
        ("UPDATE bots.other SET name = ?", 0, 0),
        ("DELETE FROM old_bots", 0, 0),
    ],
)
def test_control_extra_bots_row_write_is_caught(sql: str, updates: int, deletes: int):
    sources = _real_sources()
    sources[_RECONCILE] += f'\n\ndef _probe(db):\n    db.execute("{sql}")\n'
    added = (_RECONCILE, "_probe")
    assert bot_updates(sources) == sorted([*EXPECTED_UPDATES, *[added] * updates])
    assert bot_deletes(sources) == [*EXPECTED_DELETES, *[added] * deletes]
    assert status_updates(sources) == EXPECTED_STATUS_UPDATES


@pytest.mark.parametrize("name", ["bots", "signal_keys"])
@pytest.mark.parametrize("form", ['"{}"', "main.{}", 'main."{}"', '"main"."{}"'])
def test_control_quoted_and_qualified_names_are_caught(form: str, name: str):
    table = form.format(name)
    source = (
        f"A = 'INSERT INTO {table} (bot_id) VALUES (?)'\n"
        f"B = 'UPDATE {table} SET bot_id = ?'\n"
        f"C = 'DELETE FROM {table}'\n"
    )
    for pattern in (_insert, _change, _delete):
        found = _sites({_RECONCILE: source}, pattern(name.upper()))
        assert found == [(_RECONCILE, "<module>")]


@pytest.mark.parametrize(
    ("sql", "inserts", "deletes", "updates"),
    [
        ("INSERT INTO signal_keys (key_id, bot_id) VALUES (?, ?)", 1, 0, 0),
        ("insert or ignore into signal_keys VALUES (?, ?, ?)", 1, 0, 0),
        ("REPLACE INTO signal_keys VALUES (?, ?, ?)", 1, 0, 0),
        ("INSERT INTO signal_keys ON CONFLICT DO UPDATE SET bot_id = ?", 1, 0, 0),
        ("DELETE FROM signal_keys", 0, 1, 0),
        ("UPDATE signal_keys SET bot_id = ?", 0, 0, 1),
        ("INSERT INTO signal_keys_copy VALUES (?)", 0, 0, 0),
    ],
)
def test_control_extra_signal_key_write_is_caught(
    sql: str, inserts: int, deletes: int, updates: int
):
    sources = {
        _KEYS: _real_sources()[_KEYS],
        _RECONCILE: f'def _probe(db):\n    db.execute("{sql}")\n',
    }
    added = [(_RECONCILE, "_probe")]
    assert _sites(sources, _INSERT_KEYS) == sorted(
        EXPECTED_KEY_INSERTS + added * inserts
    )
    assert _sites(sources, _DELETE_KEYS) == sorted(
        EXPECTED_KEY_DELETES + added * deletes
    )
    assert _sites(sources, _CHANGE_KEYS) == EXPECTED_KEY_UPDATES + added * updates


def test_control_missing_signal_key_write_is_caught():
    sources = _with(
        _KEYS,
        "DELETE FROM signal_keys WHERE bot_id = ? RETURNING key_id",
        "DELETE FROM signal_keys_copy WHERE bot_id = ? RETURNING key_id",
    )
    assert _sites(sources, _DELETE_KEYS) == [(_KEYS, "SignalKeyManager.rotate")]


@pytest.mark.parametrize(
    "line", ["await keys.generate(bot_id)", "issue = self._any.rotate"]
)
def test_control_extra_key_issue_is_caught(line: str):
    sources = _with(
        _MANAGER,
        '        logger.info("전략 교체: bot=%s strategy=%s", bot_id, strategy_id)\n',
        f"        {line}\n",
    )
    extra = set(key_issues({_MANAGER: sources[_MANAGER]})) - set(EXPECTED_KEY_ISSUES)
    assert [owner for _, owner, _ in extra] == ["BotManager._change_in_edit"]


def test_control_missing_bots_update_is_caught():
    sources = _with(_EXECUTOR, "UPDATE bots SET status", "UPDATE bots_copy SET status")
    assert bot_updates(sources) == []


def test_control_missing_status_update_is_caught():
    sources = _with(
        _EXECUTOR,
        "UPDATE bots SET status = ?, updated_at",
        "UPDATE bots SET updated_at",
    )
    assert status_updates(sources) == []


def test_control_extra_insert_is_caught():
    sources = _with(
        _OFFLINE,
        '            "SELECT account_id, status FROM bots WHERE bot_id = ?'
        ' AND status != ?",\n',
        '            "INSERT OR REPLACE INTO bots (bot_id) VALUES (?)"\n'
        '            "SELECT account_id, status FROM bots WHERE bot_id = ?'
        ' AND status != ?",\n',
    )
    assert bot_inserts(sources) == [
        (_MANAGER, "BotManager._save_bot_config"),
        (_OFFLINE, _OFFLINE_DELETE),
    ]


def test_control_extra_executor_status_assignment_is_caught():
    sources = _with(
        _EXECUTOR,
        "        self._bot.status = after\n",
        "        self._bot.status = after\n"
        "        self._bot.status = BotStatus.RUNNING\n",
    )
    assert (_EXECUTOR, "_show", "BotStatus.RUNNING") in status_assignments(sources)
    assert bot_status_values_elsewhere(sources) == []


def test_control_missing_insert_is_caught():
    sources = _with(
        _MANAGER,
        '            """INSERT INTO bots\n',
        '            """INSERT INTO bots_copy\n',
    )
    assert bot_inserts(sources) == []


def test_control_status_in_insert_columns_is_caught():
    sources = _with(
        _MANAGER,
        "               (bot_id, name, strategy_id, account_id, config_json)\n",
        "               (bot_id, name, strategy_id, account_id, config_json, status)\n",
    )
    ((columns, _),) = insert_columns(sources)
    assert "STATUS" in columns


def test_control_status_in_insert_update_is_caught():
    sources = _with(
        _MANAGER,
        "                 config_json = excluded.config_json,\n",
        "                 config_json = excluded.config_json,\n"
        "                 status = excluded.status,\n",
    )
    ((_, update_columns),) = insert_columns(sources)
    assert "STATUS" in update_columns
