"""준비 면제, 기본 룰, 조회용 종목이 증권사의 이름에 기대지 않음을 잠근다 (#3894).

- **이름**: 규칙 엔진과 자금과 준비 상태의 코드에 프리셋의 키와 같은 문자열, 숫자 여섯
  자리의 문자열, ``VIRTUAL_ONLY_BROKER_TYPES`` 를 읽는 자리가 없다. 독스트링의 글은
  온전히 그 문자열일 때만 걸린다.
- **조회용 종목**: 등록된 어댑터마다 자기 클래스에 값이 있고 기반 클래스에는 없다.
  ``get_buyable`` 을 정의한 클래스는(테스트의 가짜도) 그 값을 가지거나 물려받는다.

알려진 한계: 이름을 실행 중에 이어 붙여 만드는 것은 보지 못한다. 물려받음은 클래스의
이름으로 따라가며, 이름은 같은 파일에서 먼저, 없으면 소스에서 찾는다.
"""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from ante.account.presets import BROKER_PRESETS
from ante.broker.base import BrokerAdapter
from ante.broker.kis import KISBaseAdapter
from ante.broker.registry import BROKER_REGISTRY
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _named,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

PROBE = "purchasable_probe_symbol"
VIRTUAL_ONLY = "VIRTUAL_ONLY_BROKER_TYPES"
SCOPE = ("rule/", "treasury/", "account/readiness.py", "account/gate.py")

ALLOWED: dict[tuple[_Site, str], str] = {
    (("treasury/treasury.py", "Treasury.__init__"), "test"): (
        "`broker_type` 인자를 주지 않은 생성의 기본값이다. 판정이 아니다."
    ),
}

_TESTS = Path(__file__).resolve().parents[2]


# ── 이름 ─────────────────────────────────────────────────


def name_sites(sources: _Sources) -> list[tuple[_Site, str]]:
    """범위 안에서 타입의 이름, 종목 코드, 가상 전용 집합에 기대는 자리."""
    scoped = {p: t for p, t in sources.items() if p.startswith(SCOPE)}
    found: list[tuple[_Site, str]] = []
    for site, node in _nodes(scoped):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in BROKER_PRESETS or re.fullmatch(r"\d{6}", node.value):
                found.append((site, node.value))
        elif isinstance(node, ast.alias) and node.name == VIRTUAL_ONLY:
            found.append((site, VIRTUAL_ONLY))
        elif isinstance(node, ast.Name | ast.Attribute) and (
            _named(node) == VIRTUAL_ONLY
        ):
            found.append((site, VIRTUAL_ONLY))
    return sorted(found)


def test_the_scope_reads_the_expected_files() -> None:
    paths = {p for p in _sources() if p.startswith(SCOPE)}
    assert {
        "rule/defaults.py",
        "rule/engine.py",
        "rule/manager.py",
        "treasury/treasury.py",
        "treasury/manager.py",
        "account/readiness.py",
        "account/gate.py",
    } <= paths


def test_no_judgement_leans_on_a_broker_name() -> None:
    assert name_sites(_sources()) == sorted(ALLOWED)


_ANCHOR = "from __future__ import annotations\n"


@pytest.mark.parametrize(
    ("path", "added", "caught"),
    [
        pytest.param(
            "account/readiness.py",
            '_EXEMPT = {"test", "kis-domestic", "mock"}\n',
            {"test", "kis-domestic", "mock"},
            id="old-name-set",
        ),
        pytest.param(
            "rule/defaults.py",
            '_DEFAULT_RULES_BY_BROKER_TYPE = {"kis-domestic": ["trading_hours"]}\n',
            {"kis-domestic"},
            id="old-rule-table",
        ),
        pytest.param(
            "treasury/treasury.py",
            '_PURCHASABLE_PROBE_SYMBOL = "005930"\n',
            {"005930"},
            id="old-probe-constant",
        ),
        pytest.param(
            "rule/defaults.py",
            f"from ante.account.presets import {VIRTUAL_ONLY}\n",
            {VIRTUAL_ONLY},
            id="virtual-only-import",
        ),
        pytest.param(
            "account/gate.py",
            f"from ante.account import presets\n_V = presets.{VIRTUAL_ONLY}\n",
            {VIRTUAL_ONLY},
            id="virtual-only-attribute",
        ),
    ],
)
def test_control_a_returned_name_is_caught(
    path: str, added: str, caught: set[str]
) -> None:
    changed = _changed(path, _ANCHOR, _ANCHOR + added)
    extra = set(name_sites(changed)) - set(ALLOWED)
    assert extra == {((path, ""), word) for word in caught}


def test_control_an_unused_allowance_fails() -> None:
    changed = _changed(
        "treasury/treasury.py", 'broker_type: str = "test",', "broker_type: str,"
    )
    assert name_sites(changed) != sorted(ALLOWED)


# ── 조회용 종목 ──────────────────────────────────────────


def without_own_symbol(registry: Mapping[str, type]) -> set[str]:
    """자기 클래스에 비어 있지 않은 조회용 종목이 없는 어댑터의 이름."""
    return {
        name
        for name, cls in registry.items()
        if not isinstance(vars(cls).get(PROBE), str) or not vars(cls)[PROBE].strip()
    }


def test_registered_adapters_own_their_symbol_and_the_bases_have_none() -> None:
    assert without_own_symbol(BROKER_REGISTRY) == set()
    assert not hasattr(BrokerAdapter, PROBE)
    assert not hasattr(KISBaseAdapter, PROBE)
    assert PROBE in BrokerAdapter.__annotations__


def test_control_an_inherited_or_empty_symbol_is_caught() -> None:
    parent = type("Parent", (), {PROBE: "005930"})
    child = type("Child", (parent,), {})
    empty = type("Empty", (parent,), {PROBE: " "})
    assert without_own_symbol({"p": parent, "c": child, "e": empty}) == {"c", "e"}


@functools.cache
def _test_sources() -> dict[str, str]:
    return {
        f"tests/{path.relative_to(_TESTS).as_posix()}": path.read_text(encoding="utf-8")
        for path in sorted(_TESTS.rglob("*.py"))
        if "get_buyable" in path.read_text(encoding="utf-8")
    }


def _classes(text: str) -> Iterator[ast.ClassDef]:
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.ClassDef):
            yield node


def _gives_symbol(cls: ast.ClassDef) -> bool:
    for node in cls.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        if any(_named(t) == PROBE for t in targets):
            return True
    return False


def _answers_buyable(cls: ast.ClassDef) -> bool:
    """추상이 아닌 ``get_buyable`` 을 정의한 클래스인가."""
    return any(
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name == "get_buyable"
        and not any(_named(d) == "abstractmethod" for d in node.decorator_list)
        for node in cls.body
    )


def buyable_classes(files: _Sources) -> dict[tuple[str, str, int], bool]:
    """``get_buyable`` 을 정의한 클래스마다 조회용 종목을 가지거나 물려받는가."""
    shared = {
        c.name: c
        for text in _sources().values()
        if PROBE in text or "get_buyable" in text
        for c in _classes(text)
    }
    found: dict[tuple[str, str, int], bool] = {}
    for path, text in files.items():
        classes = list(_classes(text))
        known = {**shared, **{c.name: c for c in classes}}

        def has(cls: ast.ClassDef, seen: frozenset[str] = frozenset()) -> bool:
            if _gives_symbol(cls):
                return True
            bases = {_named(b) for b in cls.bases} - seen - {cls.name}
            return any(
                has(known[b], seen | {cls.name})  # noqa: B023
                for b in bases
                if b in known  # noqa: B023
            )

        for cls in classes:
            if _answers_buyable(cls):
                found[(path, cls.name, cls.lineno)] = has(cls)
    return found


def test_every_class_that_answers_buyable_has_a_symbol() -> None:
    in_source = buyable_classes(_sources())
    in_tests = buyable_classes(_test_sources())
    assert {name for _, name, _ in in_source} == {
        "KISDomesticAdapter",
        "KISOverseasAdapter",
        "MockBrokerAdapter",
        "TestBrokerAdapter",
    }
    assert len(in_tests) >= 13
    missing = [key for key, ok in {**in_source, **in_tests}.items() if not ok]
    assert missing == []


_CONTROL = """
class Bare:
    async def get_buyable(self, symbol): ...
class Declared:
    purchasable_probe_symbol: str
    async def get_buyable(self, symbol): ...
class OverBase(KISBaseAdapter):
    async def get_buyable(self, symbol): ...
class Own:
    purchasable_probe_symbol = "1"
    async def get_buyable(self, symbol): ...
class Child(Own):
    async def get_buyable(self, symbol): ...
class OverMock(MockBrokerAdapter):
    async def get_buyable(self, symbol): ...
class Unrelated: ...
"""


def test_control_a_fake_without_a_symbol_is_caught() -> None:
    found = buyable_classes({"tests/control.py": _CONTROL})
    assert {name: ok for (_, name, _), ok in found.items()} == {
        "Bare": False,
        "Declared": False,
        "OverBase": False,
        "Own": True,
        "Child": True,
        "OverMock": True,
    }
