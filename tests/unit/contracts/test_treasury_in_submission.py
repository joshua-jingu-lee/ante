"""정지의 예약 회수가 기대는 「제출 중」의 표지를 잠그는 구조 테스트 (#3816).

**덮는 범위**: ``src/ante`` 에서 매수를 예약하는 자리는 ``Treasury._approve`` 뿐이고, 그
본문을 부르는 자리는 표지 안에서 기다리는 하나뿐이다.

**지우는 때**: 표지는 승인 이벤트의 발행이 돌아오면 지워진다. 그 이벤트의 구독자는
``EXPECTED_SUBSCRIBERS`` 의 둘이고, 두 처리기와 발행과 추적 기록의 처리기가 일을 다른
태스크로 떼어 내지 않으며 코루틴을 모두 기다린다. 끝까지 기다리는 ``run_to_end`` 는
떼어 냄이 아니다.

**쓰고 읽는 자리**: 표지를 쓰는 자리는 ``_submitting`` 하나이고 ``finally`` 가 지운다.
읽는 자리는 ``_order_still_open`` 의 첫 문장이다(추적기를 읽는 기다림의 앞).

알려진 한계: 이름으로 본다. 다른 클래스의 메서드 안은 ``ROOTS`` 에 적은 것만 본다.
뒤쪽 대조군은 실제 소스를 고쳐 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast

import pytest

from tests.unit.contracts.test_broker_departures import (
    _GATEWAY,
    _MAIN,
    _MANAGER,
    _called,
    _changed,
    _Func,
    _function,
    _sources,
    _walk,
)

_TREASURY = "src/ante/treasury/treasury.py"
_VIRTUAL = "src/ante/bot/providers/virtual.py"
_BUS = "src/ante/eventbus/bus.py"
_TRACKER = "src/ante/trade/order_tracker.py"

EXPECTED_RESERVES = [(_TREASURY, "Treasury._approve")] * 2
EXPECTED_SUBSCRIBERS = [
    (_VIRTUAL, "VirtualExecutor.subscribe", "self._on_order_approved"),
    (_GATEWAY, "APIGateway._subscribe_events", "self._on_order_approved"),
]
EXPECTED_MARKS = [
    ("Treasury.__init__", "self._in_submission"),
    ("Treasury._order_still_open", "self._in_submission"),
    ("Treasury._submitting", "self._in_submission.append(order_id)"),
    ("Treasury._submitting", "self._in_submission.remove(order_id)"),
]
ROOTS = [
    (_TREASURY, "Treasury", "_on_order_validated"),
    (_GATEWAY, "APIGateway", "_on_order_approved"),
    (_VIRTUAL, "VirtualExecutor", "_on_order_approved"),
    (_BUS, "EventBus", "publish"),
    (_TRACKER, "OrderTracker", "open_submitted"),
    (_MAIN, "<module>", "_subscribe_order_tracker"),
]
"발행이 돌아오기 전에 끝나야 하는 일의 시작의 (파일, 클래스, 함수)."
DETACHERS = frozenset(
    {
        "create_task",
        "ensure_future",
        "TaskGroup",
        "start_soon",
        "gather",
        "call_soon",
        "call_later",
        "call_at",
        "call_soon_threadsafe",
        "run_coroutine_threadsafe",
        "run_in_executor",
        "to_thread",
        "Thread",
        "Task",
    }
)
AWAITED = frozenset({"publish", "open_submitted", "open"})


def named(sources: dict[str, str], name: str) -> list[tuple[str, str]]:
    """그 이름의 속성이 부르든 넘기든 나오는 (파일, 함수)."""
    return sorted(
        (path, owner)
        for path, source in sources.items()
        if name in source
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and node.attr == name
    )


def approved_inside_the_mark(sources: dict[str, str]) -> bool:
    """승인의 본문을 부르는 하나뿐인 자리가 표지 안에서 곧바로 기다린다."""
    if named(sources, "_approve") != [(_TREASURY, "Treasury._on_order_validated")]:
        return False
    func = _function(sources[_TREASURY], "Treasury._on_order_validated")
    return [
        ([ast.unparse(i) for i in node.items], [ast.unparse(s) for s in node.body])
        for node in ast.walk(func)
        if isinstance(node, ast.With | ast.AsyncWith)
    ] == [(["self._submitting(event.order_id)"], ["await self._approve(event)"])]


def subscribers(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """승인 이벤트를 구독하는 (파일, 함수, 처리기)."""
    return sorted(
        (path, owner, ast.unparse(node.args[1]))
        for path, source in sources.items()
        if "OrderApprovedEvent" in source
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and _called(node) == "subscribe"
        and ast.unparse(node.args[0]).endswith("OrderApprovedEvent")
    )


def reached(source: str, owner: str, start: str) -> dict[str, ast.AST]:
    """그 함수와, 그것이 거쳐 부르는 같은 클래스의 메서드."""
    functions = {
        node.name: node
        for node, inside in _walk(ast.parse(source))
        if isinstance(node, _Func) and inside == owner
    }
    found: dict[str, ast.AST] = {}
    left = [start]
    while left:
        name = left.pop()
        if name in found or name not in functions:
            continue
        found[name] = functions[name]
        left += [
            node.attr
            for node in ast.walk(functions[name])
            if isinstance(node, ast.Attribute) and ast.unparse(node.value) == "self"
        ]
    return found


def _run_to_end(node: ast.AST) -> list[ast.expr]:
    """``run_to_end`` 에 넘긴 것(그 호출이 아니면 없다)."""
    if isinstance(node, ast.Call) and _called(node) == "run_to_end":
        return node.args
    return []


def detached(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """떼어 내는 이름을 쓰거나 코루틴을 기다리지 않는 (파일, 함수, 글)."""
    found = []
    for path, owner, start in ROOTS:
        functions = reached(sources[path], owner, start)
        assert start in functions
        waits = AWAITED | {
            node.name
            for function in functions.values()
            for node in ast.walk(function)
            if isinstance(node, ast.AsyncFunctionDef)
        }
        for name, function in functions.items():
            awaited = {
                id(inner)
                for node in ast.walk(function)
                if isinstance(node, ast.Await)
                for inner in (node.value, *_run_to_end(node.value))
            }
            for node in ast.walk(function):
                last = getattr(node, "attr", getattr(node, "id", ""))
                if last in DETACHERS or (
                    _called(node) in waits and id(node) not in awaited
                ):
                    found.append((path, name, ast.unparse(node)))
    return found


def marks(sources: dict[str, str]) -> list[tuple[str, str]]:
    """표지의 이름이 나오는 (함수, 쓰임)."""
    found = []
    for path, source in sources.items():
        if "_in_submission" not in source:
            continue
        tree = ast.parse(source)
        parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
        for node, owner in _walk(tree):
            if not isinstance(node, ast.Attribute) or node.attr != "_in_submission":
                continue
            use: ast.AST = node
            while isinstance(parents[use], ast.Attribute | ast.Subscript | ast.Call):
                use = parents[use]
            found.append(
                (owner if path == _TREASURY else f"{path}:{owner}", ast.unparse(use))
            )
    return sorted(found)


def mark_shape(source: str) -> list[str]:
    """표지의 컨텍스트 매니저의 문장들과, 판정의 첫 문장."""
    mark = _function(source, "Treasury._submitting")
    asked = _function(source, "Treasury._order_still_open")
    return [ast.unparse(stmt) for stmt in (*mark.body[1:], asked.body[1])]


EXPECTED_SHAPE = [
    "self._in_submission.append(order_id)",
    "try:\n    yield\nfinally:\n    self._in_submission.remove(order_id)",
    "if order_id in self._in_submission:\n    return True",
]


def test_every_reservation_is_made_inside_the_mark() -> None:
    assert named(_sources(), "reserve_for_order") == EXPECTED_RESERVES
    assert approved_inside_the_mark(_sources())


def test_the_approval_is_handled_before_the_publish_returns() -> None:
    assert subscribers(_sources()) == EXPECTED_SUBSCRIBERS
    assert detached(_sources()) == []


def test_the_walk_reaches_the_submit_and_the_fill() -> None:
    gateway = reached(_sources()[_GATEWAY], "APIGateway", "_on_order_approved")
    assert {"_place", "_prepare_submit", "_publish_submitted"} <= set(gateway)
    virtual = reached(_sources()[_VIRTUAL], "VirtualExecutor", "_on_order_approved")
    assert {"_deliver", "_fail_order"} <= set(virtual)


def test_the_mark_is_written_once_and_read_before_the_tracker() -> None:
    assert marks(_sources()) == EXPECTED_MARKS
    assert mark_shape(_sources()[_TREASURY]) == EXPECTED_SHAPE


# ── 대조군 ──


def test_control_another_reservation_is_caught() -> None:
    sources = _sources()
    sources[_MANAGER] += "\n\nasync def _p(t):\n    await t.reserve_for_order('b')\n"
    assert named(sources, "reserve_for_order") != EXPECTED_RESERVES


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("        with self._submitting(event.order_id):\n", "        if True:\n"),
        (
            "            await self._approve(event)\n",
            "            coro = self._approve(event)\n        await coro\n",
        ),
        (
            "            await self._approve(event)\n",
            "            await self._approve(event)\n" * 2,
        ),
    ],
    ids=["no mark", "awaited outside", "called again"],
)
def test_control_an_approval_outside_the_mark_is_caught(old: str, new: str) -> None:
    assert not approved_inside_the_mark(_changed(_TREASURY, old, new))


def test_control_another_subscriber_is_caught() -> None:
    sources = _sources()
    sources[_MANAGER] += "\n\ndef _p(b, f):\n    b.subscribe(OrderApprovedEvent, f)\n"
    assert subscribers(sources) != EXPECTED_SUBSCRIBERS


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (
            _GATEWAY,
            "                await self._publish_submitted(submitted)\n",
            "                asyncio.create_task(self._publish_submitted(submitted))\n",
        ),
        (
            _GATEWAY,
            "            await self._eventbus.publish(submitted)\n",
            "            asyncio.ensure_future(self._eventbus.publish(submitted))\n",
        ),
        (
            _VIRTUAL,
            "            await applier.publish_direct(",
            "            asyncio.create_task(applier.publish_direct)(",
        ),
        (
            _MAIN,
            "        await order_tracker.open_submitted(event)\n",
            "        spawn(order_tracker.open_submitted(event))\n",
        ),
        (
            _TRACKER,
            "        await self.open(\n",
            "        self.open(\n",
        ),
        (
            _BUS,
            "                result = handler(event)\n",
            "                result = asyncio.ensure_future(handler(event))\n",
        ),
    ],
    ids=["submit", "submitted", "fill", "tracking", "record", "publish"],
)
def test_control_a_detached_step_is_caught(path: str, old: str, new: str) -> None:
    assert detached(_changed(path, old, new)) != []


def test_control_another_write_of_the_mark_is_caught() -> None:
    sources = _sources()
    sources[_MANAGER] += "\n\ndef _p(t):\n    t._in_submission.clear()\n"
    assert marks(sources) != EXPECTED_MARKS


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "        try:\n            yield\n        finally:\n"
            "            self._in_submission.remove(order_id)\n",
            "        yield\n        self._in_submission.remove(order_id)\n",
        ),
        (
            "        if order_id in self._in_submission:\n            return True\n",
            "        await asyncio.sleep(0)\n"
            "        if order_id in self._in_submission:\n            return True\n",
        ),
    ],
    ids=["no finally", "read after a wait"],
)
def test_control_a_leaking_or_late_mark_is_caught(old: str, new: str) -> None:
    edited = _changed(_TREASURY, old, new)
    assert mark_shape(edited[_TREASURY]) != EXPECTED_SHAPE
