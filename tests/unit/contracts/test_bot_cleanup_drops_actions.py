"""봇 정리가 스탑 관리자를 모르고 대기 액션만 버림을 소스에서 잠근다 (#3871).

- **스탑**: ``bot/`` 은 스탑 관리자를 들여오지도 부르지도 않고, 봇의 스탑을 만료시키는
  ``expire_for_bot`` 을 꺼내는 자리는 소스 전체에 없다. 봇 관리자에 스탑 관리자를 넘기는
  주입 함수의 이름도 없다.
- **기다림**: 버림과 그 본체에는 기다림이 없다. 즉시 버림에 기한이 없는 근거다.
- **버림**: 대기 액션을 정리로서 버리는 ``_drop_actions`` 를 꺼내는 자리는 셋이다(단계,
  단계 밖, 닫힌 채 멈춤).

알려진 한계: 이름을 실행 중에 이어 붙여 꺼내는 것은 보지 못한다.
"""

from __future__ import annotations

import ast

import pytest

from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

EXECUTOR = "bot/executor.py"
EXPIRE = "expire_for_bot"
INJECTION = "set_stop_order_manager"
MANAGER_NAMES = {"StopOrder", "StopOrderManager", "stop_order_manager", "stop_orders"}
MANAGER_NAMES |= {f"_{name}" for name in MANAGER_NAMES}
MODULE = "ante.gateway.stop_order"
DROPS = [
    (EXECUTOR, "BotEffects._clean_once"),
    (EXECUTOR, "BotEffects._drop_now"),
    (EXECUTOR, "BotEffects._step_effect"),
]


def _names(node: ast.AST) -> set[str]:
    """노드가 스스로 적는 이름: 이름, 속성, 인자, 들여오기, 문자열 상수."""
    if isinstance(node, ast.ImportFrom):
        module = node.module or ""
        return {module, *(a.name for a in node.names)} | {
            f"{module}.{a.name}" for a in node.names
        }
    if isinstance(node, ast.Import):
        return {a.name for a in node.names}
    if isinstance(node, ast.Constant):
        return {node.value} if isinstance(node.value, str) else set()
    found = (getattr(node, key, None) for key in ("id", "attr", "arg", "name"))
    return {name for name in found if isinstance(name, str)}


def takes(sources: _Sources, names: set[str]) -> list[_Site]:
    """그 이름을 적는 자리(정의한 함수의 이름은 그 바깥의 자리로 센다)."""
    return sorted({site for site, node in _nodes(sources) if _names(node) & names})


def cleanup_stops(sources: _Sources) -> list[_Site]:
    """봇 정리가 스탑에 닿는 자리."""
    bots = {path: text for path, text in sources.items() if path.startswith("bot/")}
    known = takes(bots, {*MANAGER_NAMES, MODULE, EXPIRE, INJECTION})
    outside = {p: t for p, t in sources.items() if p != "gateway/stop_order.py"}
    return sorted({*known, *takes(outside, {EXPIRE, INJECTION})})


def drops(sources: _Sources) -> list[_Site]:
    """``_drop_actions`` 를 꺼내는 자리."""
    return sorted(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Attribute | ast.Constant)
        and "_drop_actions" in _names(node)
    )


def test_the_bot_cleanup_never_reaches_a_stop() -> None:
    assert cleanup_stops(_sources()) == []


def test_the_actions_are_dropped_from_three_places() -> None:
    assert drops(_sources()) == DROPS


CONTEXT = "strategy/context.py"
BODIES = [(EXECUTOR, "_drop_actions"), (CONTEXT, "_drain_actions")]
CALLS = {
    "len",
    "logger.warning",
    "self._bot._ctx._drain_actions",
    "self._pending_actions.clear",
    "self._pending_actions.copy",
}
WAITS = (ast.Await, ast.AsyncFor, ast.AsyncWith, ast.Yield, ast.YieldFrom)


def waits(sources: _Sources) -> list[str]:
    """버림과 그 본체가 기다리는 자리와, 아는 동기 호출 밖의 호출."""
    found = []
    for path, name in BODIES:
        [body] = [
            node
            for node in ast.walk(ast.parse(sources[path]))
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name == name
        ]
        for node in ast.walk(body):
            if isinstance(node, WAITS) or getattr(node, "is_async", 0):
                found.append(f"{name}: {type(node).__name__}")
            elif isinstance(node, ast.Call) and ast.unparse(node.func) not in CALLS:
                found.append(f"{name}: {ast.unparse(node.func)}")
    return found


def test_the_drop_waits_for_nothing() -> None:
    assert waits(_sources()) == []


# ── 대조군 ──

_DROP = "        dropped = self._bot._ctx._drain_actions()\n        if dropped:\n"
_OWNER = (EXECUTOR, "BotEffects._drop_actions")


@pytest.mark.parametrize(
    "line",
    [
        "await self._ports.stops.expire_for_bot(self._bot.bot_id, 'bot_stopped')",
        "call = self._ports.stops.expire_for_bot",
        "await getattr(self._ports.stops, 'expire_for_bot')('b', 'r')",
        "from ante.gateway.stop_order import StopOrderManager as Aka",
        "from ante.gateway import StopOrderManager",
        "from ante.gateway import stop_order",
        "import ante.gateway.stop_order as held",
        "held = self._ports.stop_orders",
        "self._ports = BotPorts(self._bus, stop_orders=None)",
    ],
)
def test_control_a_stop_in_the_cleanup_is_found(line: str) -> None:
    changed = _changed(EXECUTOR, _DROP, f"        {line}\n{_DROP}")
    assert cleanup_stops(changed) == [_OWNER]


def test_control_an_injection_in_the_assembly_is_found() -> None:
    line = "    s.stop_order_manager = stop_order_manager\n"
    back = "    s.bot_manager.set_stop_order_manager(stop_order_manager)\n"
    changed = _changed("main.py", line, line + back)
    assert cleanup_stops(changed) == [("main.py", "_init_gateway")]


@pytest.mark.parametrize(
    "line", ["await self._drop_actions()", "await getattr(self, '_drop_actions')()"]
)
def test_control_a_fourth_drop_is_found(line: str) -> None:
    line = f"        {line}\n"
    head = '        """그 계좌의 Treasury에서 봇의 닫힌 주문의 예약을 회수한다."""\n'
    changed = _changed(EXECUTOR, head, head + line)
    assert drops(changed) == sorted([*DROPS, (EXECUTOR, "BotEffects._reclaim")])


def test_control_a_lost_drop_is_found() -> None:
    line = "                await self._drop_actions()\n"
    changed = _changed(EXECUTOR, line, "                pass\n")
    assert drops(changed) == DROPS[:2]


@pytest.mark.parametrize(
    ("line", "seen"),
    [
        ("await asyncio.sleep(0)", ["Await", "asyncio.sleep"]),
        ("async with self._lock: pass", ["AsyncWith"]),
        ("async for _ in self._bot: pass", ["AsyncFor"]),
        ("self._bot.block()", ["self._bot.block"]),
    ],
)
def test_control_a_wait_in_the_drop_is_found(line: str, seen: list[str]) -> None:
    changed = _changed(EXECUTOR, _DROP, f"        {line}\n{_DROP}")
    assert waits(changed) == [f"_drop_actions: {what}" for what in seen]


def test_control_a_wait_in_the_drain_is_found() -> None:
    line = "        actions = self._pending_actions.copy()\n"
    changed = _changed(CONTEXT, line, line + "        time.sleep(1)\n")
    assert waits(changed) == ["_drain_actions: time.sleep"]
