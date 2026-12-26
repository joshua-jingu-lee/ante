"""받는 주문 유형의 정의가 기대는 사실을 소스에서 잠근다 (#3853, D-025).

- 받는 유형을 적은 자리는 어댑터 셋과 가상 계좌의 정의뿐이고, 등록된 어댑터마다
  자기 정의가 있다.
- 유형을 ``"stop"`` 과 견주는 자리는 뒤 단계가 지울 둘뿐이다.
- 검증 이벤트는 규칙 엔진이 유형을 본 뒤에만 내고, 승인 이벤트는 자금만 낸다.

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 실패하는지 본다.
"""

from __future__ import annotations

import ast
import functools
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from ante.account import service as account_service
from ante.broker.base import BrokerAdapter
from ante.broker.kis import _ORD_DVSN, KISBaseAdapter, KISDomesticAdapter
from ante.broker.registry import BROKER_REGISTRY

_SRC = Path(__file__).resolve().parents[3] / "src" / "ante"
_DEFINITION = "accepted_order_types"

NOT_SUBMITTED_YET = {"stop_limit"}
"정의는 받지만 어댑터가 아직 직접 내지 않는 유형. #3844의 S2a가 지운다."

STOP_SITES = {
    ("gateway/gateway.py", "APIGateway._on_order_approved"),
    ("treasury/treasury.py", "Treasury._approve"),
}
DEFINITION_SITES = {
    ("broker/kis.py", "KISDomesticAdapter.accepted_order_types"),
    ("broker/mock.py", "MockBrokerAdapter.accepted_order_types"),
    ("broker/order_types.py", ""),
    ("broker/test.py", "TestBrokerAdapter.accepted_order_types"),
}

type _Sources = Mapping[str, str]
type _Site = tuple[str, str]


@functools.cache
def _sources() -> dict[str, str]:
    return {
        path.relative_to(_SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(_SRC.rglob("*.py"))
    }


def _walk(node: ast.AST, owner: str = "") -> Iterator[tuple[str, ast.AST]]:
    """노드마다 그것을 담은 클래스와 함수의 이름을 붙인다."""
    for child in ast.iter_child_nodes(node):
        yield owner, child
        name = getattr(child, "name", None)
        scope = isinstance(
            child, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ) and isinstance(name, str)
        inner = f"{owner}.{name}".lstrip(".") if scope else owner
        yield from _walk(child, inner)


def _nodes(sources: _Sources) -> Iterator[tuple[_Site, ast.AST]]:
    for path, text in sources.items():
        for owner, node in _walk(ast.parse(text)):
            yield (path, owner), node


def _texts(node: ast.AST) -> set[str]:
    """노드가 문자열이거나 모음의 리터럴이면 그 안의 문자열."""
    parts = node.elts if isinstance(node, ast.Set | ast.Tuple | ast.List) else [node]
    return {
        p.value
        for p in parts
        if isinstance(p, ast.Constant) and isinstance(p.value, str)
    }


def _named(node: ast.AST) -> str:
    return str(getattr(node, "attr", getattr(node, "id", "")))


def stop_sites(sources: _Sources) -> set[_Site]:
    """유형을 ``"stop"`` 과 견주거나, ``"stop"`` 이 든 유형의 모음을 둔 자리."""
    found: set[_Site] = set()
    for site, node in _nodes(sources):
        if isinstance(node, ast.Compare):
            sides = [node.left, *node.comparators]
            typed = any(_named(side).endswith("order_type") for side in sides)
            if typed and any("stop" in _texts(side) for side in sides):
                found.add(site)
        elif isinstance(node, ast.Match) and _named(node.subject) == "order_type":
            found.add(site)
        elif {"stop", "stop_limit"} <= _texts(node):
            found.add(site)
    return found


def definition_sites(sources: _Sources) -> set[_Site]:
    """시장가와 지정가를 함께 담은 유형의 모음을 둔 자리."""
    return {
        site for site, node in _nodes(sources) if {"market", "limit"} <= _texts(node)
    }


def undefined(registry: Mapping[str, type]) -> set[str]:
    """자기 클래스에 정의가 없는(물려받은) 어댑터의 이름."""
    return {name for name, cls in registry.items() if _DEFINITION not in vars(cls)}


def builders(sources: _Sources, event: str) -> set[_Site]:
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call) and _named(node.func) == event
    }


def validated_before_the_check(sources: _Sources) -> bool:
    """규칙 엔진이 유형을 보기 전에 검증 이벤트를 만드는지."""
    owner = ("rule/engine.py", "RuleEngine._on_order_request")
    lines: dict[str, list[int]] = {"_refuses_order_type": [], "OrderValidatedEvent": []}
    for site, node in _nodes({owner[0]: sources[owner[0]]}):
        if site == owner and isinstance(node, ast.Call):
            lines.get(_named(node.func), []).append(node.lineno)
    (check,) = lines["_refuses_order_type"]
    return not lines["OrderValidatedEvent"] or min(lines["OrderValidatedEvent"]) < check


def paper_reads(sources: _Sources) -> set[_Site]:
    """어댑터의 모듈에서 설정의 ``is_paper`` 를 읽는 자리."""
    return {
        site
        for site, node in _nodes(sources)
        if site[0].startswith("broker/")
        and isinstance(node, ast.Call)
        and _named(node.func) == "get"
        and node.args
        and "is_paper" in _texts(node.args[0])
    }


def test_every_registered_adapter_has_its_own_definition() -> None:
    account_service._register_brokers()
    assert account_service._BROKER_REGISTRY == BROKER_REGISTRY
    assert undefined(BROKER_REGISTRY) == set()
    assert _DEFINITION not in vars(KISBaseAdapter)
    assert BrokerAdapter.accepted_order_types({}) == frozenset()


def test_the_definition_and_the_broker_codes_have_the_same_types() -> None:
    accepted = KISDomesticAdapter.accepted_order_types({"is_paper": False})
    assert accepted - NOT_SUBMITTED_YET == set(_ORD_DVSN)
    assert NOT_SUBMITTED_YET <= accepted


def test_the_accepted_types_are_written_only_in_the_definitions() -> None:
    assert definition_sites(_sources()) == DEFINITION_SITES


def test_stop_is_compared_only_where_a_later_step_removes_it() -> None:
    assert stop_sites(_sources()) == STOP_SITES


def test_an_order_is_validated_and_approved_only_behind_the_check() -> None:
    sources = _sources()
    engine = ("rule/engine.py", "RuleEngine._on_order_request")
    assert builders(sources, "OrderValidatedEvent") == {engine}
    assert {path for path, _ in builders(sources, "OrderApprovedEvent")} == {
        "treasury/treasury.py"
    }
    assert not validated_before_the_check(sources)


def test_paper_is_read_in_one_place() -> None:
    assert paper_reads(_sources()) == {("broker/kis.py", "reads_paper")}


# ── 대조군 ──


def _changed(path: str, old: str, new: str) -> dict[str, str]:
    text = _sources()[path]
    assert text.count(old) == 1, (path, old)
    return {**_sources(), path: text.replace(old, new)}


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (
            "rule/engine.py",
            'if event.order_type == "stop_limit" and',
            'if event.order_type in ("stop", "stop_limit") and',
        ),
        (
            "broker/kis.py",
            'if order_type == "stop_limit":',
            'if order_type == "stop":',
        ),
        (
            "backtest/executor.py",
            '        elif order_type == "stop_limit":',
            '        elif order_type == "stop":\n            return True\n'
            '        elif order_type == "stop_limit":',
        ),
        (
            "rule/engine.py",
            "_NOTIFY_VALUE_MAX = 200\n",
            '_NOTIFY_VALUE_MAX = 200\n_STOPS = frozenset({"stop", "stop_limit"})\n',
        ),
    ],
)
def test_a_revived_stop_is_found(path: str, old: str, new: str) -> None:
    extra = stop_sites(_changed(path, old, new)) - STOP_SITES
    assert {site[0] for site in extra} == {path}


def test_a_second_definition_is_found() -> None:
    changed = _changed(
        "rule/engine.py",
        "_NOTIFY_VALUE_MAX = 200\n",
        '_NOTIFY_VALUE_MAX = 200\n_TYPES = frozenset({"market", "limit"})\n',
    )
    assert definition_sites(changed) - DEFINITION_SITES == {("rule/engine.py", "")}


def test_an_inherited_definition_is_found() -> None:
    class Overseas(KISDomesticAdapter):
        pass

    assert undefined({**BROKER_REGISTRY, "kis-overseas": Overseas}) == {"kis-overseas"}


def test_a_validation_before_the_check_is_found() -> None:
    line = "            accepted = account_order_types("
    changed = _changed(
        "rule/engine.py", line, f"            OrderValidatedEvent()\n{line}"
    )
    assert validated_before_the_check(changed)


def test_a_second_reading_of_paper_is_found() -> None:
    changed = _changed(
        "broker/kis.py",
        "        if reads_paper(broker_config):",
        '        if broker_config.get("is_paper"):',
    )
    assert len(paper_reads(changed)) == 2
