"""받는 주문 유형의 정의가 기대는 사실을 소스에서 잠근다 (#3853, D-025).

- 받는 유형을 적은 자리는 어댑터 셋과 가상 계좌의 정의뿐이고, 등록된 어댑터마다
  자기 정의가 있다.
- 계좌의 답을 읽는 자리는 규칙 엔진과 가상 실행기뿐이고, 가상 계좌의 집합은 그
  답을 셈하는 함수만 읽는다(#3925).
- 유형을 ``"stop"`` 과 견주는 자리는 없다(#3867).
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
from ante.account.models import TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.broker.base import BrokerAdapter
from ante.broker.kis import _ORD_DVSN, KISBaseAdapter, KISDomesticAdapter
from ante.broker.order_types import account_order_types
from ante.broker.registry import BROKER_REGISTRY

_SRC = Path(__file__).resolve().parents[3] / "src" / "ante"
_DEFINITION = "accepted_order_types"

STOP_SITES: set[tuple[str, str]] = set()
DEFINITION_SITES = {
    ("broker/kis.py", "KISDomesticAdapter.accepted_order_types"),
    ("broker/mock.py", "MockBrokerAdapter.accepted_order_types"),
    ("broker/order_types.py", ""),
    ("broker/test.py", "TestBrokerAdapter.accepted_order_types"),
}

_ENGINE = ("rule/engine.py", "RuleEngine._on_order_request")
_EXECUTOR = ("bot/providers/virtual.py", "VirtualExecutor._on_order_approved")
_ANSWER = ("broker/order_types.py", "account_order_types")
READERS = {
    "accepted_order_types": {
        _ANSWER,
        ("broker/kis.py", "KISDomesticAdapter._build_order_data"),
        ("broker/kis_overseas.py", "KISOverseasAdapter.place_order"),
        ("broker/mock.py", "MockBrokerAdapter.place_order"),
        ("broker/test.py", "TestBrokerAdapter.place_order"),
    },
    "account_order_types": {(_ENGINE[0], ""), _ENGINE, (_EXECUTOR[0], ""), _EXECUTOR},
    "_VIRTUAL_FILLABLE": {_ANSWER},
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


def _renamed(nodes: list[tuple[_Site, ast.AST]], suffix: str) -> set[tuple[_Site, str]]:
    """이름이 ``suffix`` 로 끝나는 값을 옮겨 담은 (자리, 새 이름)."""
    found: set[tuple[_Site, str]] = set()
    for site, node in nodes:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and node.value:
            targets, value = [node.target], node.value
        else:
            continue
        if _named(value).endswith(suffix):
            found |= {(site, t.id) for t in targets if isinstance(t, ast.Name)}
    return found


def stop_sites(sources: _Sources) -> set[_Site]:
    """유형을 ``"stop"`` 과 견주거나, ``"stop"`` 이 든 유형의 모음을 둔 자리.

    유형은 이름이 ``order_type`` 으로 끝나는 값과, 같은 함수에서 그것을 옮겨 담은
    이름이다. 함수의 밖으로 넘긴 값은 보지 않는다(그 동작은 전수 표가 본다).
    """
    found: set[_Site] = set()
    nodes = list(_nodes(sources))
    renamed = _renamed(nodes, "order_type")
    for site, node in nodes:
        if isinstance(node, ast.Compare):
            sides = [node.left, *node.comparators]
            typed = any(
                _named(side).endswith("order_type") or (site, _named(side)) in renamed
                for side in sides
            )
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


def readers(sources: _Sources, name: str) -> set[_Site]:
    """``name`` 을 읽거나 들여오는 자리. 별명의 들여오기, 속성, 글자 그대로도 센다."""
    return {
        site
        for site, node in _nodes(sources)
        if (isinstance(node, ast.Name | ast.Attribute) and _read(node) == name)
        or (isinstance(node, ast.ImportFrom) and name in {a.name for a in node.names})
        or name in _texts(node)
    }


def _read(node: ast.Name | ast.Attribute) -> str:
    return _named(node) if isinstance(node.ctx, ast.Load) else ""


def without_limit() -> set[str]:
    """등록됐거나 프리셋이 있는데 실전이나 가상의 답에 지정가가 없는 타입."""
    return {
        name
        for name in {*BROKER_REGISTRY, *BROKER_PRESETS}
        for mode in TradingMode
        if "limit" not in account_order_types(name, {}, mode)
    }


def undefined(registry: Mapping[str, type]) -> set[str]:
    """자기 클래스에 정의가 없는(물려받은) 어댑터의 이름."""
    return {name for name, cls in registry.items() if _DEFINITION not in vars(cls)}


def builders(sources: _Sources, event: str) -> set[_Site]:
    """이벤트를 만드는 자리. 같은 파일에서 별명으로 들여오거나 옮겨 담은 것도 센다."""
    nodes = list(_nodes(sources))
    names = {(site[0], name) for site, name in _renamed(nodes, event)}
    for site, node in nodes:
        if isinstance(node, ast.ImportFrom):
            names |= {
                (site[0], a.asname or a.name) for a in node.names if a.name == event
            }
    return {
        site
        for site, node in nodes
        if isinstance(node, ast.Call)
        and (_named(node.func) == event or (site[0], _named(node.func)) in names)
    }


def direct_submits(sources: _Sources) -> set[_Site]:
    """규칙과 자금을 지나지 않는 제출의 옛 이름 ``submit_order`` 를 꺼내 쓰는 자리.

    그 메서드는 지웠다(#2998). 다시 생기지 않는지 속성의 이름만 본다.
    """
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Attribute) and node.attr == "submit_order"
    }


def stop_registrations(sources: _Sources) -> set[_Site]:
    """스탑을 등록하는 자리.

    ``register`` 는 전략, 멤버, 명령의 등록에도 쓰는 이름이라, 부르는 쪽의 이름에
    ``stop`` 이 들거나 ``stop_price`` 를 넘기는 것만 센다.
    """
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "register"
        and (
            "stop" in _named(node.func.value)
            or any(k.arg == "stop_price" for k in node.keywords)
        )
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
    assert accepted == set(_ORD_DVSN)


def test_the_accepted_types_are_written_only_in_the_definitions() -> None:
    assert definition_sites(_sources()) == DEFINITION_SITES


@pytest.mark.parametrize("name", READERS)
def test_the_answer_has_one_source_and_two_readers(name: str) -> None:
    assert readers(_sources(), name) == READERS[name]


def test_every_type_takes_a_limit_order() -> None:
    assert without_limit() == set()


def test_stop_is_compared_nowhere() -> None:
    assert stop_sites(_sources()) == STOP_SITES


def test_an_order_is_validated_and_approved_only_behind_the_check() -> None:
    sources = _sources()
    engine = ("rule/engine.py", "RuleEngine._on_order_request")
    assert builders(sources, "OrderValidatedEvent") == {engine}
    assert {path for path, _ in builders(sources, "OrderApprovedEvent")} == {
        "treasury/treasury.py"
    }
    assert not validated_before_the_check(sources)


def test_no_order_goes_around_the_rules_and_the_budget() -> None:
    sources = _sources()
    assert direct_submits(sources) == set()
    assert stop_registrations(sources) == set()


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
            'elif order_type == "stop_limit":',
            'elif order_type == "stop":',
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


@pytest.mark.parametrize("line", ["kind = event.order_type", "kind: str = order_type"])
def test_a_stop_compared_under_another_name_is_found(line: str) -> None:
    source = f"def f(event, order_type):\n    {line}\n    return kind == 'stop'\n"
    other = "def f(command):\n    kind = command.name\n    return kind == 'stop'\n"
    assert stop_sites({"a.py": source, "b.py": other}) == {("a.py", "f")}


_LIVE = "bot/providers/live.py"


def _with_function(body: str) -> dict[str, str]:
    """실전 봇의 모듈 끝에 우회로 하나를 더한 사본."""
    return {
        **_sources(),
        _LIVE: _sources()[_LIVE] + f"\n\nasync def _sneak(x):\n{body}",
    }


@pytest.mark.parametrize("event", ["OrderApprovedEvent", "OrderValidatedEvent"])
@pytest.mark.parametrize(
    "body",
    [
        "    from ante.eventbus.events import {0}\n    await x.publish({0}())\n",
        "    from ante.eventbus.events import {0} as Aka\n    await x.publish(Aka())\n",
        "    from ante.eventbus import events\n    await x.publish(events.{0}())\n",
        "    from ante.eventbus import events\n    made = events.{0}\n    made()\n",
    ],
    ids=["plain", "alias", "module", "assigned"],
)
def test_a_new_place_that_makes_the_event_is_found(event: str, body: str) -> None:
    extra = builders(_with_function(body.format(event)), event)
    assert extra - builders(_sources(), event) == {(_LIVE, "_sneak")}


@pytest.mark.parametrize(
    "body", ["    await x.submit_order()\n", "    f = x.submit_order\n"]
)
def test_a_direct_submit_is_found(body: str) -> None:
    assert direct_submits(_with_function(body)) == {(_LIVE, "_sneak")}


@pytest.mark.parametrize(
    ("body", "seen"),
    [
        ("    await x.stops.register(1)\n", True),
        ("    await x._stop_order_manager.register(1)\n", True),
        ("    await x.manager.register(stop_price=1)\n", True),
        ("    await x.registry.register(1)\n", False),
    ],
)
def test_a_direct_stop_registration_is_found(body: str, seen: bool) -> None:
    extra = stop_registrations(_with_function(body)) - stop_registrations(_sources())
    assert extra == ({(_LIVE, "_sneak")} if seen else set())


def test_a_second_definition_is_found() -> None:
    changed = _changed(
        "rule/engine.py",
        "_NOTIFY_VALUE_MAX = 200\n",
        '_NOTIFY_VALUE_MAX = 200\n_TYPES = frozenset({"market", "limit"})\n',
    )
    assert definition_sites(changed) - DEFINITION_SITES == {("rule/engine.py", "")}


def test_a_set_written_again_in_the_executor_is_found() -> None:
    changed = _changed(
        _EXECUTOR[0],
        "        if accepted is not None and not (",
        '        accepted = frozenset({"market", "limit"})\n'
        "        if accepted is not None and not (",
    )
    assert definition_sites(changed) - DEFINITION_SITES == {_EXECUTOR}


@pytest.mark.parametrize(
    ("line", "place"),
    [
        ("from ante.broker.order_types import _VIRTUAL_FILLABLE\n", ""),
        ("from ante.broker.order_types import _VIRTUAL_FILLABLE as TYPES\n", ""),
        (
            "\n\ndef _sneak(order_types):\n    return order_types._VIRTUAL_FILLABLE\n",
            "_sneak",
        ),
        (
            "\n\ndef _sneak(m):\n    return getattr(m, '_VIRTUAL_FILLABLE')\n",
            "_sneak",
        ),
    ],
    ids=["import", "alias", "attribute", "getattr"],
)
def test_the_virtual_set_read_outside_is_found(line: str, place: str) -> None:
    path = _EXECUTOR[0]
    changed = {**_sources(), path: _sources()[path] + line}
    extra = readers(changed, "_VIRTUAL_FILLABLE") - READERS["_VIRTUAL_FILLABLE"]
    assert extra == {(path, place)}


def test_the_engine_reading_the_adapter_is_found() -> None:
    changed = _changed(
        _ENGINE[0],
        "accepted = account_order_types(broker_type, broker_config, trading_mode)",
        "accepted = get_broker_class(broker_type).accepted_order_types(broker_config)",
    )
    assert readers(changed, _DEFINITION) - READERS[_DEFINITION] == {_ENGINE}
    assert _ENGINE not in readers(changed, "account_order_types")


@pytest.mark.parametrize("place", ["registry", "preset"])
def test_a_type_that_takes_nothing_is_found(
    monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    if place == "registry":
        monkeypatch.setitem(BROKER_REGISTRY, "empty", BrokerAdapter)
    else:
        monkeypatch.setitem(BROKER_PRESETS, "empty", BROKER_PRESETS["test"])
    assert without_limit() == {"empty"}


def test_an_inherited_definition_is_found() -> None:
    class Overseas(KISDomesticAdapter):
        pass

    assert undefined({**BROKER_REGISTRY, "kis-overseas": Overseas}) == {"kis-overseas"}


def test_a_validation_before_the_check_is_found() -> None:
    line = "        accepted = account_order_types("
    changed = _changed("rule/engine.py", line, f"        OrderValidatedEvent()\n{line}")
    assert validated_before_the_check(changed)


def test_a_second_reading_of_paper_is_found() -> None:
    changed = _changed(
        "broker/kis.py",
        "        if reads_paper(broker_config):",
        '        if broker_config.get("is_paper"):',
    )
    assert len(paper_reads(changed)) == 2
