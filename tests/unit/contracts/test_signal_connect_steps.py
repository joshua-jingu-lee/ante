"""시그널 채널의 연결이 기대는 사실을 잠그는 구조 테스트 (#3756).

연결은 키를 판정한 걸음에서 채널을 등록한다. 그래서 키의 변경, 삭제, 정지는 판정의
앞이거나 등록의 뒤다. ``FACTS`` 의 줄마다 함수 하나의 기다림(``await``,
``async with`` 의 시작과 끝, ``async for``, ``yield``)과 지켜볼 호출과 속성이 소스의
차례로 그 값과 같다. 기다림의 자리가 더해지거나 차례가 바뀌면 그 줄이 실패한다.

채널의 핸들을 만드는 자리, 등록부에 넣는 자리, 키를 폐기하는 자리도 센다. 키를 쓰는
문장과 ``rotate`` 를 부르는 자리는 ``test_state_assignments_bot`` 이, 상태 머신의
채널을 닫는 전이는 ``test_bot_lifecycle_exhaustive`` 가 잠근다.

알려진 한계: 이름으로 본다. ``getattr`` 로 부르거나 다른 이름으로 묶은 호출은 세지
않고, 지켜보지 않는 동기 호출은 적지 않는다.
"""

from __future__ import annotations

import ast
import functools
from pathlib import Path
from typing import NamedTuple

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"
_HANDLER = "src/ante/ipc/registry.py"
_KEYS = "src/ante/bot/signal_key.py"
_CHANNELS = "src/ante/bot/signal_channel_registry.py"
_MANAGER = "src/ante/bot/manager.py"
_EXECUTOR = "src/ante/bot/executor.py"
_SUPERVISOR = "src/ante/bot/supervisor.py"
_DATABASE = "src/ante/core/database.py"

type _Func = ast.FunctionDef | ast.AsyncFunctionDef


class Fact(NamedTuple):
    """함수 하나의 기다림과 지켜볼 이름의 차례."""

    path: str
    function: str
    watched: frozenset[str]
    steps: list[str]


FACTS = {
    "connect": Fact(
        _HANDLER,
        "_handle_signal_connect",
        frozenset(
            {
                "svc.bot_manager.get_bot",
                "bot.status",
                "bot.strategy.meta.accepts_external_signals",
                "reg.register",
                "reg.unregister",
            }
        ),
        [
            "await svc.bot_manager.validate_signal_key",
            "svc.bot_manager.get_bot",
            "bot.status",
            "bot.strategy.meta.accepts_external_signals",
            "reg.register",
            "await audit_logger.log",
            "reg.unregister",
        ],
    ),
    "rotate": Fact(
        _MANAGER,
        "BotManager.rotate_signal_key",
        frozenset({"reg.close_bot"}),
        [
            "await self._strategy_meta",
            "await self._signal_key_manager.rotate",
            "reg.close_bot",
        ],
    ),
    "manager-validate": Fact(
        _MANAGER,
        "BotManager.validate_signal_key",
        frozenset(),
        ["await self._signal_key_manager.validate_key"],
    ),
    "key-validate": Fact(
        _KEYS,
        "SignalKeyManager.validate_key",
        frozenset(),
        ["await self._db.execute_fetch_one"],
    ),
    "key-rotate": Fact(
        _KEYS,
        "SignalKeyManager.rotate",
        frozenset(),
        [
            "async with self._db.transaction",
            "await self._db.execute",
            "await self._db.execute",
            "end self._db.transaction",
        ],
    ),
    "database-read": Fact(
        _DATABASE,
        "Database.execute_fetch_one",
        frozenset({"self._get_writer", "self._get_reader"}),
        [
            "self._get_writer",
            "await self._write_rows",
            "async with self._write_lock",
            "await self._write_rows",
            "await conn.commit",
            "await self._best_effort_rollback",
            "end self._write_lock",
        ],
    ),
    "database-write-rows": Fact(
        _DATABASE,
        "Database._write_rows",
        frozenset({"conn._execute", "self._get_reader"}),
        ["conn._execute", "await call"],
    ),
    "database-transaction": Fact(
        _DATABASE,
        "Database.transaction",
        frozenset({"self._get_writer", "self._get_reader"}),
        [
            "self._get_writer",
            "async with self._write_lock",
            "await conn.execute",
            "yield",
            "await conn.execute",
            "await conn.execute",
            "end self._write_lock",
        ],
    ),
    "supervisor-dispatch": Fact(
        _SUPERVISOR,
        "BotSupervisor._dispatch",
        frozenset(),
        ["await self._hand_step", "await self._effect"],
    ),
    "supervisor-effect": Fact(
        _SUPERVISOR, "BotSupervisor._effect", frozenset(), ["await self._apply"]
    ),
    "supervisor-apply": Fact(
        _SUPERVISOR,
        "BotSupervisor._apply",
        frozenset(),
        ["await self._executor.apply"],
    ),
    "executor-apply": Fact(
        _EXECUTOR,
        "BotEffects.apply",
        frozenset({"self._show", "self._close_channel"}),
        [
            "await self._drop_now",
            "self._show",
            "await self._save_desired",
            "await self._publish",
            "await self._notify",
            "self._close_channel",
        ],
    ),
}

SYNC = [
    (_CHANNELS, "ChannelHandle.close"),
    (_CHANNELS, "SignalChannelRegistry.bump_generation"),
    (_CHANNELS, "SignalChannelRegistry.close_bot"),
    (_CHANNELS, "SignalChannelRegistry.register"),
    (_CHANNELS, "SignalChannelRegistry.unregister"),
    (_EXECUTOR, "BotEffects._close_channel"),
    (_EXECUTOR, "BotEffects._state"),
    (_EXECUTOR, "BotEffects._show"),
]
"기다릴 수 없는 함수: 등록, 채널 닫기, 상태의 표시."

EXPECTED_HANDLES = [(_HANDLER, "_handle_signal_connect")]
EXPECTED_SLOTS = [(_CHANNELS, "SignalChannelRegistry.register")]
EXPECTED_REVOKES = [
    (_EXECUTOR, "BotEffects._detach", "ports.signal_keys.revoke"),
    (
        _MANAGER,
        "BotManager._revoke_key_unless_receiving",
        "self._signal_key_manager.revoke",
    ),
    (
        _MANAGER,
        "BotManager._revoke_stale_key_before_receiving",
        "self._signal_key_manager.revoke",
    ),
]
MEMBER_REVOKES = [
    ("src/ante/cli/commands/member.py", "service.revoke"),
    (_HANDLER, "member.revoke"),
]
"멤버의 폐기: 이름만 같고 시그널 키와 관계없다."


@functools.cache
def _read() -> tuple[tuple[str, str], ...]:
    return tuple(
        (path.relative_to(_REPO_ROOT).as_posix(), path.read_text(encoding="utf-8"))
        for path in sorted(_SRC.rglob("*.py"))
    )


def _sources() -> dict[str, str]:
    return dict(_read())


@functools.cache
def _scoped(source: str) -> tuple[tuple[str, ast.AST], ...]:
    """노드마다 (둘러싼 함수의 ``클래스.함수`` 이름, 노드)."""
    found: list[tuple[str, ast.AST]] = []

    def walk(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                inner = f"{scope}.{child.name}" if scope else child.name
            found.append((inner, child))
            walk(child, inner)

    walk(ast.parse(source), "")
    return tuple(found)


def _function(source: str, name: str) -> _Func:
    [found] = [
        node
        for scope, node in _scoped(source)
        if scope == name and isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    return found


def _name(node: ast.expr) -> str:
    return ast.unparse(node.func if isinstance(node, ast.Call) else node)


def steps(source: str, function: str, watched: frozenset[str]) -> list[str]:
    """함수 안의 기다림과 지켜볼 이름을 소스의 차례로 낸다(같은 이름의 연속은 하나)."""
    found: list[tuple[tuple[int, int], str]] = []
    for node in ast.walk(_function(source, function)):
        if isinstance(node, ast.AsyncWith):
            for item in node.items:
                name = _name(item.context_expr)
                found.append(((node.lineno, node.col_offset), f"async with {name}"))
                assert node.end_lineno is not None and node.end_col_offset is not None
                found.append(((node.end_lineno, node.end_col_offset), f"end {name}"))
        elif isinstance(node, ast.AsyncFor):
            found.append(((node.lineno, node.col_offset), "async for"))
        elif isinstance(node, ast.comprehension) and node.is_async:
            found.append(((node.iter.lineno, node.iter.col_offset), "async for"))
        elif isinstance(node, ast.Await):
            at = (node.lineno, node.col_offset)
            found.append((at, f"await {_name(node.value)}"))
        elif isinstance(node, ast.Yield | ast.YieldFrom):
            found.append(((node.lineno, node.col_offset), "yield"))
        elif isinstance(node, ast.Attribute) and ast.unparse(node) in watched:
            found.append(((node.lineno, node.col_offset), ast.unparse(node)))
    names: list[str] = []
    for _, name in sorted(found):
        if name not in watched or names[-1:] != [name]:
            names.append(name)
    return names


def handle_sites(sources: dict[str, str]) -> list[tuple[str, str]]:
    """``ChannelHandle`` 을 부르는 (파일, 둘러싼 함수)."""
    return [
        (path, scope)
        for path, source in sources.items()
        if "ChannelHandle" in source
        for scope, node in _scoped(source)
        if isinstance(node, ast.Call) and _name(node).split(".")[-1] == "ChannelHandle"
    ]


def slot_sites(sources: dict[str, str]) -> list[tuple[str, str]]:
    """등록부의 ``_sessions`` 에 항목을 넣는 (파일, 둘러싼 함수)."""
    return [
        (path, scope)
        for path, source in sources.items()
        if "_sessions" in source
        for scope, node in _scoped(source)
        if isinstance(node, ast.Subscript)
        and isinstance(node.ctx, ast.Store)
        and _name(node.value).split(".")[-1] == "_sessions"
    ]


def revoke_sites(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """멤버의 폐기 밖에서 이름이 ``revoke`` 인 속성의 (파일, 둘러싼 함수, 이름)."""
    return sorted(
        (path, scope, ast.unparse(node))
        for path, source in sources.items()
        if "revoke" in source
        for scope, node in _scoped(source)
        if isinstance(node, ast.Attribute)
        and node.attr == "revoke"
        and (path, ast.unparse(node)) not in MEMBER_REVOKES
    )


@pytest.mark.parametrize("name", FACTS)
def test_the_steps_of_the_function_are_literal(name: str) -> None:
    fact = FACTS[name]
    source = _sources()[fact.path]
    assert steps(source, fact.function, fact.watched) == fact.steps


@pytest.mark.parametrize(("path", "function"), SYNC, ids=[name for _, name in SYNC])
def test_the_function_cannot_wait(path: str, function: str) -> None:
    assert isinstance(_function(_sources()[path], function), ast.FunctionDef)


def test_only_the_connect_handler_makes_and_registers_a_handle() -> None:
    sources = _sources()
    assert handle_sites(sources) == EXPECTED_HANDLES
    assert slot_sites(sources) == EXPECTED_SLOTS


def test_keys_are_revoked_only_by_the_two_switches_and_the_delete() -> None:
    assert revoke_sites(_sources()) == EXPECTED_REVOKES


# ── 대조군 ───────────────────────────────────────────────────────


def _with(path: str, old: str, new: str) -> dict[str, str]:
    sources = _sources()
    assert sources[path].count(old) == 1, old
    return {**sources, path: sources[path].replace(old, new)}


_WAIT = "await asyncio.sleep(0)\n"
_BROKEN = {
    "connect": ("    session_id = uuid4().hex\n", "    session_id = uuid4().hex\n    "),
    "rotate": (
        "        new_key = await self._signal_key_manager.rotate(bot_id)\n",
        "        new_key = await self._signal_key_manager.rotate(bot_id)\n        ",
    ),
    "key-rotate": (
        '        logger.info("시그널 키 재발급: bot=%s", bot_id)\n',
        '        logger.info("시그널 키 재발급: bot=%s", bot_id)\n        ',
    ),
    "supervisor-effect": (
        "                self._answer(effect)\n            case _:\n",
        "                self._answer(effect)\n            case _:\n                ",
    ),
    "executor-apply": (
        "                self._close_channel(effect.reason.value)\n",
        "                self._close_channel(effect.reason.value)\n                ",
    ),
}


@pytest.mark.parametrize("name", _BROKEN)
def test_control_an_added_wait_is_caught(name: str) -> None:
    fact = FACTS[name]
    old, new = _BROKEN[name]
    source = _with(fact.path, old, new + _WAIT)[fact.path]
    got = steps(source, fact.function, fact.watched)
    assert got != fact.steps
    assert [s for s in got if s != "await asyncio.sleep"] == fact.steps


def test_control_a_read_outside_the_write_line_is_caught() -> None:
    fact = FACTS["key-validate"]
    old = 'await self._db.execute_fetch_one(\n            "SELECT'
    new = 'await self._db.fetch_one(\n            "SELECT'
    source = _with(_KEYS, old, new)[_KEYS]
    assert steps(source, fact.function, fact.watched) == ["await self._db.fetch_one"]


def test_control_another_handle_slot_or_revoke_is_caught() -> None:
    probe = (
        "def _probe(reg, keys):\n"
        "    reg._sessions['b'] = {'s': ChannelHandle('s', 'b')}\n"
        "    return keys.revoke\n"
    )
    sources = {"probe.py": probe}
    assert handle_sites(sources) == [("probe.py", "_probe")]
    assert slot_sites(sources) == [("probe.py", "_probe")]
    assert revoke_sites(sources) == [("probe.py", "_probe", "keys.revoke")]
