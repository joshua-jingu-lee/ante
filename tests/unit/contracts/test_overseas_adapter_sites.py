"""해외 어댑터를 가리키는 제품의 파일과 보내는 것이 닫힌 표뿐임을 잠근다 (#3932).

- 해외 어댑터의 모듈이나 클래스를 가리키는 ``src/ante`` 의 파일은 두 레지스트리뿐이다
  (#3954). 가져오기, 이름, 속성, 독스트링이 아닌 글을 본다. 이어 붙여 만든 이름은 보지
  못한다.
- 두 레지스트리와 프리셋에서 이 클래스와 ``kis-overseas`` 의 자리는 하나씩이다.
- 어댑터의 공개 이름은 닫힌 표다. 기반 클래스에 공개 메서드가 늘어도 붉다.
- 증권사로 보내는 자리는 한 함수이고 GET이다. 세션에 닿는 곳은 받기에 넘기는 한 줄이다.
- 조회의 표의 행은 조회 도구(``scripts/probe_kis_overseas.py``)의 같은 이름의 행과 같다.

대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ante.account.presets import BROKER_PRESETS
from ante.account.service import _BROKER_REGISTRY, _register_brokers
from ante.broker import kis_overseas
from ante.broker.base import BrokerAdapter
from ante.broker.kis import KISDomesticAdapter
from ante.broker.kis_overseas import KISOverseasAdapter, OverseasQuery
from ante.broker.registry import BROKER_REGISTRY
from tests.unit.kis_overseas_adapter_kit import LIVE, master_replies, overseas
from tests.unit.kis_overseas_master import masters
from tests.unit.kis_overseas_replies import bars_body, price_body
from tests.unit.kis_overseas_wire import Reply

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"
MODULE = "src/ante/broker/kis_overseas.py"
REGISTRY = "src/ante/broker/registry.py"
SERVICE = "src/ante/account/service.py"
CLASS = "KISOverseasAdapter"

USERS = {REGISTRY, SERVICE}
"해외 어댑터를 가리키는 제품의 파일."


def _sources() -> dict[str, str]:
    return {
        str(path.relative_to(_REPO_ROOT)): path.read_text(encoding="utf-8")
        for path in sorted(_SRC.rglob("*.py"))
    }


def _docstrings(tree: ast.AST) -> set[int]:
    """독스트링과 홀로 선 글의 노드."""
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }


def _words(tree: ast.AST) -> set[str]:
    """가져오기, 이름, 속성, 독스트링이 아닌 글에 나온 글자들."""
    skipped = _docstrings(tree)
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.alias):
            found |= {node.name, node.asname or ""}
        elif isinstance(node, ast.ImportFrom):
            found.add(node.module or "")
        elif isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in skipped:
                found.add(node.value)
    return found


_TARGET = re.compile(rf"\bkis_overseas\b|{CLASS}")


def _users(sources: Mapping[str, str]) -> set[str]:
    return {
        path
        for path, source in sources.items()
        if path != MODULE
        and _TARGET.search(source)
        and any(_TARGET.search(word) for word in _words(ast.parse(source)))
    }


def _replaced(source: str, old: str, new: str) -> str:
    assert source.count(old) >= 1, old
    return source.replace(old, new, 1)


# ── 만드는 길 ───────────────────────────────────────────────────────────────


def test_only_the_two_registries_reach_the_adapter() -> None:
    sources = _sources()
    assert MODULE in sources
    assert _users(sources) == USERS


@pytest.mark.parametrize(
    "path",
    ["src/ante/main.py", "src/ante/gateway/gateway.py", "src/ante/broker/__init__.py"],
)
@pytest.mark.parametrize(
    "line",
    [
        "from ante.broker.kis_overseas import KISOverseasAdapter",
        "from ante.broker import kis_overseas",
        "from .kis_overseas import KISOverseasAdapter as Other",
        "import ante.broker.kis_overseas",
        'import importlib; importlib.import_module("ante.broker.kis_overseas")',
        'NAME = "KISOverseasAdapter"',
        "OTHER = broker.KISOverseasAdapter",
    ],
    ids=["class", "module", "relative", "plain", "dynamic", "text", "attribute"],
)
def test_control_a_use_is_seen(path: str, line: str) -> None:
    sources = _sources()
    sources[path] += f"\n{line}\n"
    assert _users(sources) == USERS | {path}


def _registered(*tables: Mapping[str, Any]) -> list[str]:
    """해외 어댑터를 가리키는 열쇠들."""
    return [
        key
        for table in tables
        for key, value in table.items()
        if "overseas" in key
        or (isinstance(value, type) and issubclass(value, KISOverseasAdapter))
    ]


def test_the_adapter_is_registered_under_one_name() -> None:
    _register_brokers()
    for table in (BROKER_REGISTRY, _BROKER_REGISTRY, BROKER_PRESETS):
        assert _registered(table) == ["kis-overseas"]


def test_control_a_registration_is_seen() -> None:
    child = type("Child", (KISOverseasAdapter,), {})
    assert _registered({**BROKER_REGISTRY, "other": child}) == ["kis-overseas", "other"]
    preset = next(iter(BROKER_PRESETS.values()))
    assert _registered({**BROKER_PRESETS, "overseas-2": preset}) == [
        "kis-overseas",
        "overseas-2",
    ]


# ── 공개 이름 ───────────────────────────────────────────────────────────────

ANSWERS = {
    "get_current_price",
    "get_ohlcv",
    "get_instruments",
    "get_commission_info",
    "normalize_symbol",
    "accepted_order_types",
}
REFUSES = {"place_order", "cancel_order", "modify_order"}
MISSING = {
    "get_account_balance",
    "get_positions",
    "get_account_positions",
    "get_buyable",
    "get_order_status",
    "get_pending_orders",
    "get_order_history",
}
INHERITED = {
    "connect",
    "disconnect",
    "health_check",
    "circuit_breaker",
    "bind_account",
    "tell_incomplete_list",
}
LABELS = {
    "broker_id",
    "broker_name",
    "broker_short_name",
    "purchasable_probe_symbol",
}


def _public(cls: type) -> set[str]:
    return {name for name in dir(cls) if not name.startswith("_")}


def test_the_public_names_are_a_closed_table() -> None:
    own = ANSWERS | REFUSES | MISSING | LABELS
    assert _public(KISOverseasAdapter) == own | INHERITED
    assert {name for name in vars(KISOverseasAdapter) if name[0] != "_"} == own


def test_control_a_new_base_method_is_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BrokerAdapter, "amend", lambda self: None, raising=False)
    assert _public(KISOverseasAdapter) - ANSWERS - REFUSES - MISSING - LABELS == (
        INHERITED | {"amend"}
    )


def test_nothing_comes_from_the_domestic_adapter() -> None:
    assert not issubclass(KISOverseasAdapter, KISDomesticAdapter)


# ── 보내는 자리 ─────────────────────────────────────────────────────────────

SEND = f"{CLASS}._get"
FETCH = f"{CLASS}._fetch"
_TR_ID = re.compile(r"[A-Z]{3,5}\d{4,}[A-Z]?")
_FORBIDDEN = {
    "post",
    "_send_http",
    "getattr",
    "vars",
    "__dict__",
    "POST",
    "ClientSession",
}


def _functions(tree: ast.Module) -> dict[str, ast.AST]:
    found: dict[str, ast.AST] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    found[f"{node.name}.{item.name}"] = item
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = node
    return found


def _attributes(tree: ast.AST, pattern: str) -> list[ast.Attribute]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and re.fullmatch(pattern, node.attr)
    ]


def _rows(tree: ast.Module) -> list[ast.Call]:
    """모듈의 맨 위에서 이름에 넣은 조회의 행."""
    return [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and ast.unparse(node.value.func) == "OverseasQuery"
    ]


def _violations(source: str) -> list[str]:
    """어댑터의 파일에서 보내는 자리의 규칙을 어긴 것."""
    tree = ast.parse(source)
    functions = _functions(tree)
    found: list[str] = []
    sends = [
        node
        for node in ast.walk(functions[SEND])
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "self._request"
    ]
    if len(sends) != 1 or len(_attributes(tree, "_request.*")) != 1:
        found.append("요청의 함수를 가리키는 자리가 다르다")
    elif ast.unparse(sends[0].args[0]) != "'GET'":
        found.append("요청의 방법이 글자 GET이 아니다")
    sessions = [
        ast.unparse(node)
        for node in ast.walk(functions[FETCH])
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "download"
    ]
    if sessions != ["download(self._session, url)"]:
        found.append("받기에 세션을 넘기는 줄이 다르다")
    if len(_attributes(tree, ".*session.*")) != 1:
        found.append("세션에 닿는 자리가 더 있다")
    if _words(tree) & _FORBIDDEN:
        found.append("보내는 다른 길의 이름이 있다")
    rows = {id(node) for row in _rows(tree) for node in ast.walk(row)}
    skipped = _docstrings(tree)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in rows | skipped
            and (_TR_ID.fullmatch(node.value) or re.search("/uapi|http", node.value))
        ):
            found.append(f"표의 밖의 경로나 거래 코드: {node.value}")
    built = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "OverseasQuery"
    ]
    if len(built) != len(_rows(tree)):
        found.append("표의 밖에서 조회의 행을 만든다")
    return found


def test_only_the_table_is_sent() -> None:
    assert _violations(_sources()[MODULE]) == []


_METHOD = "    def get_commission_info(self)"


@pytest.mark.parametrize(
    ("old", "new", "why"),
    [
        (
            _METHOD,
            '    async def x(self):\n        await self._request("GET", "", "")\n\n'
            + _METHOD,
            "요청의 함수",
        ),
        (
            _METHOD,
            "    def x(self):\n        return self._request_with_cont\n\n" + _METHOD,
            "요청의 함수",
        ),
        ('"GET"', '"POST"', "글자 GET"),
        ('"GET"', "query.name", "글자 GET"),
        (
            _METHOD,
            "    def x(self):\n        return self._session\n\n" + _METHOD,
            "세션에 닿는",
        ),
        ("download(self._session, url)", "download(self, url)", "받기에 세션"),
        (
            _METHOD,
            "    async def x(self, s):\n        await s.post(1)\n\n" + _METHOD,
            "다른 길",
        ),
        (
            _METHOD,
            '    def x(self):\n        return getattr(self, "a")\n\n' + _METHOD,
            "다른 길",
        ),
        (
            _METHOD,
            '    def x(self):\n        return "TTTT1002U"\n\n' + _METHOD,
            "표의 밖의 경로나 거래 코드: TTTT1002U",
        ),
        (
            _METHOD,
            '    def x(self):\n        return "/uapi/order"\n\n' + _METHOD,
            "표의 밖의 경로나 거래 코드: /uapi/order",
        ),
        (
            _METHOD,
            '    def x(self):\n        return OverseasQuery("a", "b", "c", None)\n\n'
            + _METHOD,
            "표의 밖에서 조회의 행",
        ),
    ],
    ids=[
        "second-send",
        "send-as-value",
        "post",
        "method-variable",
        "session-elsewhere",
        "not-the-session",
        "other-session",
        "getattr",
        "tr-id",
        "path",
        "row-elsewhere",
    ],
)
def test_control_another_way_out_is_seen(old: str, new: str, why: str) -> None:
    changed = _replaced(_sources()[MODULE], old, new)
    assert any(why in item for item in _violations(changed))


# ── 조회 도구와의 대조 ──────────────────────────────────────────────────────


def _probe() -> Any:
    script = _REPO_ROOT / "scripts" / "probe_kis_overseas.py"
    spec = importlib.util.spec_from_file_location("_probe_for_adapter", script)
    assert spec is not None and spec.loader is not None
    probe = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = probe
    try:
        spec.loader.exec_module(probe)
    finally:
        del sys.modules[spec.name]
    return probe


def _differences(rows: list[OverseasQuery]) -> list[str]:
    known = {query.name: query for query in _probe().QUERIES}
    return [
        row.name
        for row in rows
        if row.name not in known
        or (row.path, row.live_tr_id, row.paper_tr_id)
        != (
            known[row.name].path,
            known[row.name].live_tr_id,
            known[row.name].paper_tr_id,
        )
    ]


def _table() -> list[OverseasQuery]:
    return [
        value for value in vars(kis_overseas).values() if type(value) is OverseasQuery
    ]


def test_the_table_matches_the_probe_tool() -> None:
    assert [row.name for row in _table()] == ["price", "daily", "minutes"]
    assert _differences(_table()) == []


@pytest.mark.parametrize("name", ["price", "daily", "minutes"])
@pytest.mark.parametrize(
    "change",
    [
        {"path": "/uapi/overseas-price/v1/quotations/prices"},
        {"live_tr_id": "HHDFS00000301"},
        {"paper_tr_id": "other"},
        {"name": "prices"},
    ],
)
def test_control_a_changed_row_is_seen(name: str, change: dict[str, Any]) -> None:
    [row] = [row for row in _table() if row.name == name]
    if "paper_tr_id" in change:
        change = {"paper_tr_id": None if row.paper_tr_id else "HHDFS00000301"}
    changed = replace(row, **change)
    assert _differences([changed]) == [changed.name]


async def test_the_price_parameters_match_the_probe_tool() -> None:
    [row] = [query for query in _probe().QUERIES if query.name == "price"]
    adapter, wire = overseas(
        {
            **master_replies(masters()),
            f"{LIVE}{row.path}": Reply.of(price_body(rsym="")),
        }
    )
    await adapter.get_current_price("KO")
    sent = wire.calls[-1][2]["params"]
    assert sent == {
        name: value.format(exchange="NYS", symbol="KO")
        for name, value in row.params.items()
    }


@pytest.mark.parametrize(
    ("name", "timeframe", "differs"),
    [("daily", "1d", {"MODP": "1"}), ("minutes", "5m", {})],
)
async def test_the_bar_parameters_match_the_probe_tool(
    name: str, timeframe: str, differs: dict[str, str]
) -> None:
    """일봉만 다르다: 도구는 공개 자료와 견주려고 수정주가 미반영으로 묻는다."""
    [row] = [query for query in _probe().QUERIES if query.name == name]
    adapter, wire = overseas(
        {
            **master_replies(masters()),
            f"{LIVE}{row.path}": Reply.of(bars_body(name, [])),
        }
    )
    assert await adapter.get_ohlcv("KO", timeframe) == []
    asked = {
        key: value.format(exchange="NYS", symbol="KO")
        for key, value in row.params.items()
    }
    assert wire.calls[-1][2]["params"] == {**asked, **differs}


_BUILDERS = {"tests/unit/kis_overseas_replies.py"}
"해외 조회의 고정 자료를 읽는 자리. 응답의 꼴이 바뀌면 여기만 고친다."


def test_the_recorded_replies_are_read_in_one_place() -> None:
    word = '"kis_' + 'overseas"'
    found = {
        str(path.relative_to(_REPO_ROOT))
        for path in sorted((_REPO_ROOT / "tests").rglob("*.py"))
        if word in path.read_text(encoding="utf-8")
    }
    assert found == _BUILDERS


def _literal_codes(source: str) -> set[str]:
    """어댑터의 파일에 글자로 적힌 거래소 코드."""
    codes = {"NAS", "NYS", "AMS", "BAQ", "BAY", "BAA", "NASD", "NYSE", "AMEX"}
    return {word for word in _words(ast.parse(source)) if word in codes}


def test_exchange_codes_come_only_from_the_listing() -> None:
    source = _sources()[MODULE]
    assert _literal_codes(source) == set()
    assert (
        source.count('"EXCD"') == source.count('"EXCD": row.exchange.quote_code') == 1
    )
    assert _literal_codes(_replaced(source, '"US"', '"NAS"')) == {"NAS"}
