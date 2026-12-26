"""판정의 길의 예외를 거부로 끝내는 장치를 소스에서 잠근다 (#3901).

- ``src/ante/rule`` 의 구독은 모두 분류표에 있고, 주문을 판정하는 처리기는 그 장치를
  쓴다.
- 정정의 거부는 한 곳에서만 만든다.
- 넓은 ``except`` 의 자리는 까닭과 함께 적은 목록과 같다.
- 장치가 기대는 사실(누가 그 이벤트를 받는가, 무엇을 먼저 하는가)이 그대로다.

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 붉어지는지 본다.
"""

from __future__ import annotations

import ast
import functools
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest

from ante.rule.engine import RuleEngine

_SRC = Path(__file__).resolve().parents[3] / "src" / "ante"
_ENGINE = "rule/engine.py"
_GATEWAY = "gateway/gateway.py"
_GUARD = "_fails_closed"

VERDICTS = {
    ("OrderRequestEvent", "_on_order_request"): "_refuse_failed_request",
    ("OrderModifyEvent", "_on_order_modify"): "_refuse_failed_modify",
}
"""주문을 판정하는 구독과, 예외를 거부로 끝내는 메서드."""

OTHERS = {
    ("ConfigChangedEvent", "_on_config_changed"): (
        "주문의 판정이 아니다. 새 룰을 끝까지 만든 뒤에만 바꾸므로 실패하면 이전 룰로 "
        "계속 판정한다"
    ),
}

BROAD_EXCEPTS = {
    (_ENGINE, "_await_or_nan"): (1, "조회의 실패를 값이 아닌 수로 바꾼다"),
    (_ENGINE, "_safe_str"): (1, "글의 변환"),
    (_ENGINE, "_safe_repr"): (1, "글의 변환"),
    (_ENGINE, "_safe_order_id"): (2, "글의 변환"),
    (_ENGINE, "_fails_closed.decorate.guarded"): (2, "예외를 거부로, 그 실패는 로그로"),
    (_ENGINE, "RuleEngine._build_rules"): (1, "원인을 남기고 다시 올린다"),
    (_ENGINE, "RuleEngine._sorted_rules"): (1, "원인을 남기고 다시 올린다"),
    (_ENGINE, "RuleEngine._query_treasury_data"): (3, "매수는 거부, 그 밖은 채움"),
    (_ENGINE, "RuleEngine._query_order_symbol_position"): (
        1,
        "매수는 거부, 그 밖은 채움",
    ),
    (_ENGINE, "RuleEngine._resolve_account_meta"): (1, "제 사유로 거부"),
    (_ENGINE, "RuleEngine._tell_refusal"): (1, "거부를 낸 뒤의 알림"),
    (_ENGINE, "RuleEngine._on_order_request"): (1, "계좌의 필드의 기본값"),
    (_ENGINE, "RuleEngine._on_order_modify"): (1, "계좌의 필드의 기본값"),
    (_ENGINE, "RuleEngine._swap_account_rules"): (1, "이전 룰을 그대로 둔다"),
    (_ENGINE, "RuleEngine._reload_strategy_rules"): (1, "이전 룰을 그대로 둔다"),
}
"""``rule/engine.py`` 에서 ``Exception`` 을 받는 자리의 수와 까닭."""

type _Sources = Mapping[str, str]
type _Function = ast.FunctionDef | ast.AsyncFunctionDef


@functools.cache
def _sources() -> dict[str, str]:
    return {
        path.relative_to(_SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(_SRC.rglob("*.py"))
    }


@functools.cache
def _parsed(text: str) -> ast.Module:
    return ast.parse(text)


def _walk(node: ast.AST, owner: str = "") -> Iterator[tuple[str, ast.AST]]:
    """노드마다 그것을 담은 클래스와 함수의 이름을 붙인다."""
    for child in ast.iter_child_nodes(node):
        yield owner, child
        inner = owner
        if isinstance(child, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            inner = f"{owner}.{child.name}".lstrip(".")
        yield from _walk(child, inner)


def _nodes(sources: _Sources, start: str = "") -> Iterator[tuple[str, str, ast.AST]]:
    for path, text in sources.items():
        if path.startswith(start):
            for owner, node in _walk(_parsed(text)):
                yield path, owner, node


def _name(node: ast.AST | None) -> str:
    return str(getattr(node, "attr", getattr(node, "id", "")))


def _function(sources: _Sources, path: str, name: str) -> _Function:
    [found] = [
        node
        for _, _, node in _nodes({path: sources[path]})
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name == name
    ]
    return found


def _body(function: _Function) -> list[ast.stmt]:
    """독스트링과 함수 안의 import를 뺀 몸."""
    return [
        statement
        for statement in function.body
        if not isinstance(statement, ast.Import | ast.ImportFrom)
        and not (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
        )
    ]


def subscriptions(
    sources: _Sources, start: str = ""
) -> dict[tuple[str, str, str], int]:
    """(파일, 이벤트, 처리기)마다 구독의 순위."""
    found = {}
    for path, _, node in _nodes(sources, start):
        if isinstance(node, ast.Call) and _name(node.func) == "subscribe":
            if len(node.args) < 2:
                continue
            priority = [k.value for k in node.keywords if k.arg == "priority"]
            priority += node.args[2:]
            rank = ast.literal_eval(priority[0]) if _literal(priority) else 0
            found[path, _name(node.args[0]), _name(node.args[1])] = rank
    return found


def _literal(nodes: list[ast.expr]) -> bool:
    return bool(nodes) and isinstance(nodes[0], ast.Constant)


def unclassified(sources: _Sources) -> set[tuple[str, str]]:
    """규칙 모듈의 구독 가운데 분류표와 다른 것."""
    here = {(event, handler) for _, event, handler in subscriptions(sources, "rule/")}
    return here ^ (VERDICTS.keys() | OTHERS.keys())


def unguarded(sources: _Sources) -> set[str]:
    """그 장치를 맨 바깥에 쓰지 않는 판정의 처리기."""
    found = set()
    for (_, handler), refusal in VERDICTS.items():
        decorators = _function(sources, _ENGINE, handler).decorator_list
        if [ast.unparse(d) for d in decorators] != [f"{_GUARD}({refusal})"]:
            found.add(handler)
    return found


def modify_refusal_sites(sources: _Sources) -> set[tuple[str, str]]:
    """규칙 모듈에서 정정의 거부의 이벤트를 만드는 자리."""
    return {
        (path, owner)
        for path, owner, node in _nodes(sources, "rule/")
        if isinstance(node, ast.Call) and _name(node.func) == "OrderModifyRejectedEvent"
    }


def broad_excepts(sources: _Sources) -> Counter[tuple[str, str]]:
    """엔진의 파일에서 ``Exception`` 이나 그보다 넓은 것을 받는 자리."""
    found: Counter[tuple[str, str]] = Counter()
    for path, owner, node in _nodes(sources, _ENGINE):
        if isinstance(node, ast.ExceptHandler):
            kinds = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
            if any(_name(kind) in ("", "Exception", "BaseException") for kind in kinds):
                found[path, owner] += 1
    return found


def claims(sources: _Sources) -> set[tuple[str, str, str]]:
    """정정을 더 나가지 않게 하는 표시를 다루는 자리와 그 문장."""
    return {
        (path, owner, ast.unparse(node))
        for path, owner, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and any(
            isinstance(arg, ast.Constant) and arg.value == "_consumed"
            for arg in node.args
        )
    }


def disorders(sources: _Sources) -> list[str]:
    """장치가 기대는 차례 가운데 서지 않는 것."""
    found = []
    first = _body(_function(sources, _ENGINE, "_reject_modify"))[0]
    if ast.unparse(first) != "_consume(event)":
        found.append("거부의 확정이 거부의 발행보다 먼저가 아니다")
    first = _body(_function(sources, _ENGINE, "_refuse_failed_modify"))[0]
    if ast.unparse(first) != "decided = _consume(event)":
        found.append("예외를 받은 뒤의 첫 문장이 거부의 확정이 아니다")
    guarded = _body(_function(sources, _ENGINE, "guarded"))
    if len(guarded) != 1 or not isinstance(guarded[0], ast.Try):
        return [*found, "장치가 처리기를 통째로 감싸지 않는다"]
    [handler] = guarded[0].handlers
    if _name(handler.type) != "Exception":
        found.append("장치가 받는 것이 Exception이 아니다")
    inner = handler.body[0]
    if not isinstance(inner, ast.Try) or [ast.unparse(s) for s in inner.body] != [
        "await refuse(self, event, exc)"
    ]:
        found.append("예외를 받은 뒤의 첫 문장이 거부가 아니다")
    asked = _body(_function(sources, _GATEWAY, "_on_order_modify"))
    before = [s for s in asked if not isinstance(s, ast.FunctionDef)][:2]
    if [ast.unparse(s) for s in before] != [
        "if not isinstance(event, OrderModifyEvent):\n    return",
        "if getattr(event, '_consumed', False):\n    return",
    ]:
        found.append("다음 단계가 거부된 정정인지를 먼저 보지 않는다")
    return found


# ── 지금의 소스 ──


def test_every_subscription_of_the_rules_is_classified() -> None:
    assert unclassified(_sources()) == set()


def test_every_verdict_ends_an_exception_in_a_refusal() -> None:
    assert unguarded(_sources()) == set()


def test_the_guard_keeps_the_names_of_the_handlers() -> None:
    """로그와 계약 테스트가 처리기의 이름으로 자리를 찾는다."""
    for _, handler in VERDICTS:
        method = getattr(RuleEngine, handler)
        assert method.__qualname__ == f"RuleEngine.{handler}"
        assert method.__doc__


def test_a_modify_is_refused_in_one_place() -> None:
    assert modify_refusal_sites(_sources()) == {(_ENGINE, "RuleEngine._reject_modify")}


def test_the_broad_excepts_are_the_listed_ones() -> None:
    listed = {site: count for site, (count, _) in BROAD_EXCEPTS.items()}
    assert dict(broad_excepts(_sources())) == listed


def test_the_order_events_have_no_other_receiver() -> None:
    """판정을 받을 이벤트를 규칙보다 먼저 받거나 규칙 없이 받는 곳이 없다."""
    found = {
        (event, path, handler): rank
        for (path, event, handler), rank in subscriptions(_sources()).items()
        if event in ("OrderRequestEvent", "OrderModifyEvent")
    }
    assert found == {
        ("OrderRequestEvent", _ENGINE, "_on_order_request"): 100,
        ("OrderModifyEvent", _ENGINE, "_on_order_modify"): 100,
        ("OrderModifyEvent", _GATEWAY, "_on_order_modify"): 50,
    }


def test_the_modify_event_is_named_only_by_its_sender_and_receivers() -> None:
    """이름을 변수에 담아 구독하는 곳이 생기면 위의 검사가 보지 못한다."""
    named = {
        path
        for path, _, node in _nodes(_sources())
        if isinstance(node, ast.Name | ast.Attribute | ast.alias)
        and "OrderModifyEvent" in (_name(node), getattr(node, "name", ""))
    }
    assert named == {"bot/bot.py", _GATEWAY, _ENGINE}


def test_a_refused_modify_is_never_released() -> None:
    assert claims(_sources()) == {
        (_ENGINE, "_consume", "getattr(event, '_consumed', False)"),
        (_ENGINE, "_consume", "object.__setattr__(event, '_consumed', True)"),
        (
            _GATEWAY,
            "APIGateway._on_order_modify",
            "getattr(event, '_consumed', False)",
        ),
    }


def test_the_refusal_comes_first() -> None:
    assert disorders(_sources()) == []


# ── 대조군 ──


def _changed(path: str, old: str, new: str) -> dict[str, str]:
    text = _sources()[path]
    assert text.count(old) == 1, (path, old, text.count(old))
    return {**_sources(), path: text.replace(old, new)}


@pytest.mark.parametrize("refusal", list(VERDICTS.values()))
def test_a_handler_without_the_guard_is_found(refusal: str) -> None:
    changed = _changed(_ENGINE, f"    @{_GUARD}({refusal})\n", "")
    assert len(unguarded(changed)) == 1


def test_a_new_subscription_is_found() -> None:
    line = "self._eventbus.subscribe(ConfigChangedEvent, self._on_config_changed)\n"
    new = "        self._eventbus.subscribe(OrderCancelEvent, self._on_order_cancel)\n"
    changed = _changed(_ENGINE, line, line + new)
    assert unclassified(changed) == {("OrderCancelEvent", "_on_order_cancel")}


def test_a_new_subscription_in_another_file_is_found() -> None:
    text = _sources()["rule/manager.py"]
    extra = "\n\ndef _sneak(bus, x):\n    bus.subscribe(OrderModifyEvent, x.peek)\n"
    changed = {**_sources(), "rule/manager.py": text + extra}
    assert unclassified(changed) == {("OrderModifyEvent", "peek")}


@pytest.mark.parametrize(
    "kind", ["Exception", "BaseException", "(ValueError, Exception)"]
)
def test_a_new_broad_except_is_found(kind: str) -> None:
    line = "            record = await self._order_tracker.get(event.order_id)\n"
    swallowed = (
        "            try:\n"
        "                record = await self._order_tracker.get(event.order_id)\n"
        f"            except {kind}:\n"
        "                record = None\n"
    )
    found = broad_excepts(_changed(_ENGINE, line, swallowed))
    assert found - broad_excepts(_sources()) == Counter(
        {(_ENGINE, "RuleEngine._on_order_modify"): 1}
    )


def _published_first(text: str) -> str:
    """거부를 낸 뒤에야 확정한다."""
    start = text.index("        _consume(event)\n")
    end = text.index("\n    @", start)
    moved = text[start:end].removeprefix("        _consume(event)\n")
    return f"{text[:start]}{moved.rstrip()}\n        _consume(event)\n{text[end:]}"


def _logged_first(text: str) -> str:
    """예외를 받아 로그부터 남긴다."""
    line = "        decided = _consume(event)\n"
    return text.replace(line, f'        logger.error("정정")\n{line}')


def _swallows_cancellation(text: str) -> str:
    return text.replace(
        "            except Exception as exc:\n                try:",
        "            except BaseException as exc:\n                try:",
    )


@pytest.mark.parametrize(
    "change", [_published_first, _logged_first, _swallows_cancellation]
)
def test_a_refusal_that_comes_later_is_found(change: Callable[[str], str]) -> None:
    text = _sources()[_ENGINE]
    changed = change(text)
    assert changed != text
    assert len(disorders({**_sources(), _ENGINE: changed})) == 1


def test_a_next_stage_that_does_not_ask_is_found() -> None:
    line = 'if getattr(event, "_consumed", False):\n            return\n'
    assert len(disorders(_changed(_GATEWAY, line, "pass\n"))) == 1
