"""거부, 실패의 이벤트의 ``order_id``가 주문 요청의 ``event_id``라는 것의 잠금 (#3837).

거부와 실패의 거래 행은 이벤트의 ``order_id``를 그대로 저장한다. 그 값이 요청의 ID인
까닭은 사슬이다: 규칙 엔진이 받은 요청의 ``event_id``를 거부와 검증의 이벤트에 싣고,
그 뒤의 자리(자금, 게이트웨이, 가상 실행기)는 받은 ``order_id``를 그대로 옮긴다.
드문 가지는 실행으로 다 지날 수 없으므로 만드는 자리를 AST로 모두 모아 본다.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

import pytest

from tests.unit.contracts.helpers import _iter_python_files, _parse_module

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC_ROOT = _REPO_ROOT / "src" / "ante"

_BUILDER = "_build_safe_rejected_event"
_COPIED = "event.order_id"
_CHAIN = {
    "OrderValidatedEvent": "str(event.event_id)",
    "OrderApprovedEvent": _COPIED,
    "OrderRejectedEvent": _COPIED,
    "OrderFailedEvent": _COPIED,
}
_BUILDER_VALUE = "_safe_order_id(getattr(event, 'event_id', ''))"
_FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


def _called(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def _calls(
    node: ast.AST, functions: tuple[_FunctionNode, ...] = ()
) -> Iterable[tuple[ast.Call, tuple[_FunctionNode, ...]]]:
    """호출과, 그것을 감싸는 함수들(바깥부터)."""
    for child in ast.iter_child_nodes(node):
        inner = (*functions, child) if isinstance(child, _FunctionNode) else functions
        if isinstance(child, ast.Call):
            yield child, functions
        yield from _calls(child, inner)


def _rebinds_event(function: _FunctionNode) -> bool:
    return any(
        isinstance(node, ast.Name)
        and node.id == "event"
        and not isinstance(node.ctx, ast.Load)
        for node in ast.walk(function)
    )


def _event_is_the_received_one(functions: tuple[_FunctionNode, ...]) -> bool:
    """``event``가 감싸는 함수의 인자이고 그 함수들에서 다시 묶이지 않는다."""
    named = [
        f
        for f in functions
        if "event" in {a.arg for a in (*f.args.args, *f.args.kwonlyargs)}
    ]
    return bool(named) and not any(_rebinds_event(f) for f in functions)


def _handover_violations(path: str, module: ast.Module) -> tuple[int, list[str]]:
    """이벤트를 만드는 함수까지 ``event``를 넘겨받는 자리의 수와, 다른 것을 넘기는 자리.

    만드는 함수와 그것을 부르는 함수를 모듈 안에서 거슬러 모은다. 빌더는 따로 본다.
    """
    calls = [(_called(call), call, functions) for call, functions in _calls(module)]
    carriers: set[str] = set()
    reached = {*_CHAIN, _BUILDER}
    while (
        grown := {f.name for name, _, fs in calls if name in reached for f in fs}
        - reached
    ):
        carriers |= grown
        reached |= grown
    places = {
        f.name: [a.arg for a in f.args.args if a.arg != "self"].index("event")
        for f in ast.walk(module)
        if isinstance(f, _FunctionNode)
        and f.name in carriers
        and "event" in {a.arg for a in f.args.args}
    }
    count = 0
    wrong: list[str] = []
    for name, call, functions in calls:
        if name not in places:
            continue
        count += 1
        given = {k.arg: ast.unparse(k.value) for k in call.keywords}.get("event")
        if given is None and len(call.args) > places[name]:
            given = ast.unparse(call.args[places[name]])
        if given != "event" or not _event_is_the_received_one(functions):
            wrong.append(f"{path}:{call.lineno} {name}")
    return count, wrong


def _violations(modules: dict[str, ast.Module]) -> tuple[Counter[str], list[str]]:
    """(이름별로 모은 자리의 수, 사슬을 어기는 자리)."""
    seen: Counter[str] = Counter()
    wrong: list[str] = []
    for path, module in modules.items():
        for call, functions in _calls(module):
            name = _called(call)
            if name not in _CHAIN and name != _BUILDER:
                continue
            seen[name] += 1
            keywords = {k.arg: ast.unparse(k.value) for k in call.keywords}
            if name == _BUILDER:
                ok = keywords.get("event") == "event"
            elif functions and functions[-1].name == _BUILDER:
                ok = keywords.get("order_id") == _BUILDER_VALUE
            else:
                ok = keywords.get("order_id") == _CHAIN[name]
            if (
                not ok
                or None in keywords
                or call.args
                or not _event_is_the_received_one(functions)
            ):
                wrong.append(f"{path}:{call.lineno} {name}")
    return seen, wrong


@pytest.fixture(scope="module")
def modules() -> dict[str, ast.Module]:
    """이벤트나 빌더의 이름이 글자로 나오는 모듈만 읽는다(나머지에는 볼 것이 없다)."""
    names = (*_CHAIN, _BUILDER)
    parsed = {
        path.relative_to(_REPO_ROOT).as_posix(): _parse_module(path)
        for path in _iter_python_files(_SRC_ROOT)
        if any(name in path.read_text(encoding="utf-8") for name in names)
    }
    assert None not in parsed.values()
    return {path: module for path, module in parsed.items() if module is not None}


def test_every_refusal_carries_the_request_id(modules: dict[str, ast.Module]) -> None:
    seen, wrong = _violations(modules)

    assert wrong == []
    assert set(seen) == {*_CHAIN, _BUILDER}


def test_every_helper_is_handed_the_received_event(
    modules: dict[str, ast.Module],
) -> None:
    """만드는 함수를 부르는 자리(가상의 실패, 게이트웨이의 실패, 규칙의 유형과 가격의
    거부, 자금의 승인)도 받은 이벤트를 넘긴다."""
    found = {
        path: _handover_violations(path, module) for path, module in modules.items()
    }

    assert [item for _, wrong in found.values() for item in wrong] == []
    assert {path for path, (count, _) in found.items() if count} == {
        "src/ante/bot/providers/virtual.py",
        "src/ante/gateway/gateway.py",
        "src/ante/rule/engine.py",
        "src/ante/treasury/treasury.py",
    }


def test_order_events_are_not_made_under_another_name(
    modules: dict[str, ast.Module],
) -> None:
    """위의 수집은 이름으로 한다. 별명으로 들이거나 하위 클래스로 만들지 않는다."""
    names = {*_CHAIN, _BUILDER}
    aliased = [
        f"{path}:{node.lineno}"
        for path, module in modules.items()
        for node in ast.walk(module)
        if (
            isinstance(node, ast.ImportFrom)
            and any(
                a.name in names and a.asname not in (None, a.name) for a in node.names
            )
        )
        or (
            isinstance(node, ast.ClassDef)
            and any(isinstance(b, ast.Name) and b.id in names for b in node.bases)
        )
        or (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Name)
            and node.value.id in names
        )
    ]
    assert aliased == []


@pytest.mark.parametrize(
    ("body", "ok"),
    [
        ("OrderApprovedEvent(order_id=event.order_id)", True),
        ("OrderValidatedEvent(order_id=str(event.event_id))", True),
        ("_build_safe_rejected_event(event=event)", True),
        ("events.OrderFailedEvent(order_id=event.order_id)", True),
        ("OrderApprovedEvent(order_id=event.event_id)", False),
        ("OrderValidatedEvent(order_id=event.order_id)", False),
        ("OrderRejectedEvent(reason='r')", False),
        ("OrderFailedEvent(order_id=str(uuid4()))", False),
        ("OrderFailedEvent(**payload)", False),
        ("OrderFailedEvent(order_id=event.order_id, **payload)", False),
        ("_build_safe_rejected_event(event=other)", False),
        ("[event := other, OrderFailedEvent(order_id=event.order_id)]", False),
    ],
)
def test_control_cases(body: str, ok: bool) -> None:
    """대조군: 어기는 모양은 잡고 바른 모양은 지나간다."""
    source = f"async def handler(self, event):\n    {body}\n"
    seen, wrong = _violations({"x.py": ast.parse(source)})
    assert sum(seen.values()) == 1
    assert (wrong == []) is ok


def test_control_event_that_is_not_an_argument() -> None:
    source = "def f(other):\n    OrderFailedEvent(order_id=event.order_id)\n"
    assert _violations({"x.py": ast.parse(source)})[1] == ["x.py:2 OrderFailedEvent"]


@pytest.mark.parametrize(
    ("given", "ok"), [("event", True), ("event=event", True), ("other", False)]
)
def test_control_handover(given: str, ok: bool) -> None:
    source = (
        "async def fail(self, event):\n"
        "    OrderFailedEvent(order_id=event.order_id)\n"
        "async def deliver(self, event):\n"
        f"    await self.fail({given})\n"
        "async def handler(self, event):\n"
        "    await self.deliver(event)\n"
    )
    count, wrong = _handover_violations("x.py", ast.parse(source))
    assert count == 2
    assert wrong == ([] if ok else ["x.py:4 fail"])
