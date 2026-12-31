"""해외 어댑터를 가리키는 제품의 파일과 보내는 것이 닫힌 표뿐임을 잠근다 (#3932).

- 해외 어댑터의 모듈이나 클래스를 가리키는 ``src/ante`` 의 파일은 두 레지스트리뿐이다
  (#3954). 가져오기, 이름, 속성, 독스트링이 아닌 글을 본다. 이어 붙여 만든 이름은 보지
  못한다.
- 두 레지스트리와 프리셋에서 이 클래스와 ``kis-overseas`` 의 자리는 하나씩이다.
- 어댑터의 공개 이름은 닫힌 표다. 기반 클래스에 공개 메서드가 늘어도 붉다.
- 증권사로 보내는 자리는 조회의 두 함수(GET)와 신규 주문과 취소의 한 함수(POST)다.
  POST는 주문의 표의 행만 받는다. 취소는 돌려주는 것이 없고 보내기만
  기다린다. 세션에 닿는 곳은 받기에 넘기는 한 줄이다(#3963).
- 조회의 표의 행은 조회 도구(``scripts/probe_kis_overseas.py``)의 같은 이름의 행과 같다.

대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from collections.abc import Mapping
from dataclasses import astuple, replace
from pathlib import Path
from typing import Any

import pytest

from ante.account.presets import BROKER_PRESETS
from ante.account.service import _BROKER_REGISTRY, _register_brokers
from ante.broker import kis, kis_overseas, unfinished_lists
from ante.broker.base import BrokerAdapter
from ante.broker.exceptions import BrokerError
from ante.broker.kis import KISDomesticAdapter
from ante.broker.kis_overseas import (
    KISOverseasAdapter,
    OverseasOrder,
    OverseasQuery,
)
from ante.broker.registry import BROKER_REGISTRY
from tests.unit.kis_overseas_adapter_kit import LIVE, master_replies, overseas
from tests.unit.kis_overseas_master import masters
from tests.unit.kis_overseas_orders import Orders
from tests.unit.kis_overseas_replies import (
    bars_body,
    empty_row,
    holding_row,
    price_body,
)
from tests.unit.kis_overseas_wallet import Wallet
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
    "get_account_balance",
    "get_positions",
    "get_account_positions",
    "get_buyable",
    "get_current_price",
    "get_ohlcv",
    "get_instruments",
    "get_commission_info",
    "normalize_symbol",
    "accepted_order_types",
    "get_order_status",
    "get_pending_orders",
    "get_order_history",
    "prepare_order",
    "disconnect",
    "cancel_ends",
    "refuses_cancel",
    "place_order",
    "cancel_order",
}
REFUSES = {"modify_order"}
INHERITED = {
    "connect",
    "health_check",
    "circuit_breaker",
    "bind_account",
    "tell_incomplete_list",
    "living_orders",
    "ask_living_orders",
    "answer_limit",
    "backfills_from_holdings",
}
LABELS = {
    "broker_id",
    "broker_name",
    "broker_short_name",
    "purchasable_probe_symbol",
    "history_proofs",
    "time_switch",
    "splits_by_time",
}


def _public(cls: type) -> set[str]:
    return {name for name in dir(cls) if not name.startswith("_")}


def test_the_public_names_are_a_closed_table() -> None:
    own = ANSWERS | REFUSES | LABELS
    assert _public(KISOverseasAdapter) == own | INHERITED
    assert {name for name in vars(KISOverseasAdapter) if name[0] != "_"} == own


def test_control_a_new_base_method_is_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BrokerAdapter, "amend", lambda self: None, raising=False)
    assert _public(KISOverseasAdapter) - ANSWERS - REFUSES - LABELS == (
        INHERITED | {"amend"}
    )


def test_nothing_comes_from_the_domestic_adapter() -> None:
    assert not issubclass(KISOverseasAdapter, KISDomesticAdapter)


# ── 보내는 자리 ─────────────────────────────────────────────────────────────

SENDS = {
    f"{CLASS}._get": "self._request",
    f"{CLASS}._get_all": "self._request_paginated",
}
"조회를 보내는 함수와, 그것이 한 번 부르는 공통부의 요청."
SEND_ORDER = f"{CLASS}._send_order"
ORDERS = {
    "BUY": ("/uapi/overseas-stock/v1/trading/order", "TTTT1002U", "VTTT1002U", ""),
    "SELL": ("/uapi/overseas-stock/v1/trading/order", "TTTT1006U", "VTTT1001U", "00"),
    "CANCEL": (
        "/uapi/overseas-stock/v1/trading/order-rvsecncl",
        "TTTT1004U",
        "VTTT1004U",
        "",
    ),
}
"주문의 표의 행: 경로, 실전과 모의투자의 거래 코드, 매도의 칸. 스펙 09의 표다."
_TABLES = ("OverseasQuery", "OverseasOrder")
FETCH = f"{CLASS}._fetch"
_TR_ID = re.compile(r"[A-Z]{3,5}\d{4,}[A-Z]?")
_FORBIDDEN = {
    "post",
    "_send_http",
    "getattr",
    "vars",
    "__dict__",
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
    """모듈의 맨 위에서 이름에 넣은 조회와 주문의 행."""
    return [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and ast.unparse(node.value.func) in _TABLES
    ]


def _order_violations(tree: ast.Module) -> list[str]:
    """주문과 취소를 보내는 자리의 규칙을 어긴 것."""
    found = []
    functions = _functions(tree)
    sender = functions[SEND_ORDER]
    posts = [
        node
        for node in ast.walk(sender)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "self._request"
    ]
    written = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value == "POST"
    ]
    if len(posts) != 1 or [post.args[0] for post in posts] != written:
        found.append("POST를 글자로 쓰는 자리가 하나가 아니다")
    elif [ast.unparse(arg) for arg in posts[0].args[1:]] != [
        "f'{self.base_url}{order.path}'",
        "order.paper_tr_id if self.is_paper else order.live_tr_id",
    ]:
        found.append("주문의 표의 행을 보내지 않는다")
    uses = [
        (where, ast.unparse(node.args[0]))
        for where, function in functions.items()
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "self._send_order"
    ]
    row = "order = BUY if side == 'buy' else SELL"
    if (
        uses != [(f"{CLASS}.place_order", "order"), (f"{CLASS}.cancel_order", "CANCEL")]
        or len(_attributes(tree, "_send_order")) != 2
        or row not in ast.unparse(functions[f"{CLASS}.place_order"])
    ):
        found.append("주문을 보내는 함수를 부르는 자리가 다르다")
    return found


def _violations(source: str) -> list[str]:
    """어댑터의 파일에서 보내는 자리의 규칙을 어긴 것."""
    tree = ast.parse(source)
    functions = _functions(tree)
    found: list[str] = []
    sends = [
        node
        for where, name in SENDS.items()
        for node in ast.walk(functions[where])
        if isinstance(node, ast.Call) and ast.unparse(node.func) == name
    ]
    requests = len(_attributes(tree, "_request.*"))
    if len(sends) != len(SENDS) or requests != len(SENDS) + 1:
        found.append("요청의 함수를 가리키는 자리가 다르다")
    elif any(ast.unparse(send.args[0]) != "'GET'" for send in sends):
        found.append("요청의 방법이 글자 GET이 아니다")
    elif any(
        "{self.base_url}{query.path}" not in ast.unparse(functions[where])
        or "self._tr_id(query)" not in ast.unparse(functions[where])
        for where in SENDS
    ):
        found.append("조회의 표의 행을 보내지 않는다")
    found += _order_violations(tree)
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
        if isinstance(node, ast.Call) and ast.unparse(node.func) in _TABLES
    ]
    if len(built) != len(_rows(tree)):
        found.append("표의 밖에서 조회나 주문의 행을 만든다")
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
        ('            "GET",\n', '            "POST",\n', "글자 GET"),
        (
            '            f"{self.base_url}{query.path}",\n',
            '            f"{self.base_url}{PRICE.path}",\n',
            "조회의 표의 행",
        ),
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
            "표의 밖에서 조회나 주문의 행",
        ),
        (
            _METHOD,
            '    async def x(self):\n        await self._request("POST", "", "")\n\n'
            + _METHOD,
            "POST를 글자로 쓰는 자리",
        ),
        (
            '            "POST",\n',
            "            method,\n",
            "POST를 글자로 쓰는 자리",
        ),
        (
            '            f"{self.base_url}{order.path}",\n',
            '            f"{self.base_url}{PRICE.path}",\n',
            "주문의 표의 행을",
        ),
        (
            "order.paper_tr_id if self.is_paper else order.live_tr_id",
            "order.live_tr_id",
            "주문의 표의 행을",
        ),
        (
            "self._send_order(CANCEL, data, call)",
            "self._send_order(BUY, data, call)",
            "주문을 보내는 함수를 부르는",
        ),
        (
            "order = BUY if side == ",
            "order = SELL if side == ",
            "주문을 보내는 함수를 부르는",
        ),
    ],
    ids=[
        "second-send",
        "send-as-value",
        "post",
        "method-variable",
        "second-post",
        "second-path",
        "session-elsewhere",
        "not-the-session",
        "other-session",
        "getattr",
        "tr-id",
        "path",
        "row-elsewhere",
        "post-elsewhere",
        "post-variable",
        "order-path",
        "order-code",
        "cancel-sends-an-order",
        "row-of-the-other-side",
    ],
)
def test_control_another_way_out_is_seen(old: str, new: str, why: str) -> None:
    changed = _replaced(_sources()[MODULE], old, new)
    assert any(why in item for item in _violations(changed))


def test_the_order_table_is_the_written_three() -> None:
    rows = {
        name: astuple(value)
        for name, value in vars(kis_overseas).items()
        if type(value) is OverseasOrder
    }
    assert rows == ORDERS
    codes = {name: {live, paper} for name, (_, live, paper, _) in rows.items()}
    new = codes["BUY"] | codes["SELL"]
    assert new == kis._OVERSEAS_NEW_ORDER_TR_IDS
    assert new < kis._NEW_ORDER_TR_IDS
    # 취소는 주문의 코드이지만 새 주문은 아니다
    assert new | codes["CANCEL"] == kis._OVERSEAS_ORDER_TR_IDS < kis._ORDER_TR_IDS
    assert not codes["CANCEL"] & kis._NEW_ORDER_TR_IDS


def _cancel_faults(source: str) -> list[str]:
    """취소의 몸이 돌려주는 것과, 보내기 밖의 기다림과, 취소가 쓰는 도우미의 기다림."""
    functions = _functions(ast.parse(source))
    cancel = functions[f"{CLASS}.cancel_order"]
    found = [ast.unparse(n) for n in ast.walk(cancel) if isinstance(n, ast.Return)]
    waits = [n.value for n in ast.walk(cancel) if isinstance(n, ast.Await)]
    found += [
        ast.unparse(value)
        for value in waits
        if ast.unparse(value) != "self._send_order(CANCEL, data, call)"
    ]
    own = [
        node.func.attr
        for node in ast.walk(cancel)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and ast.unparse(node.func.value) == "self"
    ]
    known = {"_ensure_connected", "_known_order", "_account", "_send_order"}
    found += sorted(set(own) - known)
    place = functions[f"{CLASS}._known_order"]
    found += [
        ast.unparse(node)
        for node in ast.walk(place)
        if isinstance(node, ast.Attribute)
        and ast.unparse(node.value) == "self._listing"
        and node.attr != "known"
    ]
    if isinstance(place, ast.AsyncFunctionDef):
        found.append("_known_order")
    return found


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("        raise CancelUnconfirmedError(\n", "        return bool(\n"),
        (
            "        order = self._known_order(order_id)\n",
            "        order = await self.x()\n",
        ),
        ("row = self._listing.known(ante", "row = self._listing.start(ante"),
        (
            "    def _known_order(self, order_id",
            "    async def _known_order(self, order_id",
        ),
    ],
    ids=["returns", "asks", "loads", "waits"],
)
def test_the_cancel_returns_nothing_and_waits_only_for_its_request(
    old: str, new: str
) -> None:
    source = _sources()[MODULE]
    assert _cancel_faults(source) == []
    assert _cancel_faults(_replaced(source, old, new)) != []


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


NAMES = [
    "price",
    "daily",
    "minutes",
    "balance",
    "buyable",
    "fills",
    "open-orders",
]
"조회의 표의 행. 도구의 행과 이름이 같다."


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
    assert [row.name for row in _table()] == NAMES
    assert _differences(_table()) == []


@pytest.mark.parametrize("name", NAMES)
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


@pytest.mark.parametrize("is_paper", [False, True], ids=["live", "paper"])
async def test_the_account_parameters_match_the_probe_tool(is_paper: bool) -> None:
    """보유는 도구의 거래소와 같은 첫 요청이고, 매수 가능 금액은 채운 자리가 같다."""
    rows = {query.name: query for query in _probe().QUERIES}
    wallet = Wallet(is_paper=is_paper)
    await wallet.adapter.get_account_balance()
    given = {
        "account_no": "12345678",
        "product_code": "01",
        "account_exchange": "NASD",
        "symbol": "AAPL",
        "last": "250",
    }
    asked = {name: params for name, params in reversed(wallet.asked)}
    for name in ("balance", "buyable"):
        template = rows[name].params
        assert list(asked[name]) == list(template)
        for key, value in template.items():
            if key not in ("CANO", "ACNT_PRDT_CD"):
                assert asked[name][key] == value.format(**given), key


@pytest.mark.parametrize("is_paper", [False, True], ids=["live", "paper"])
async def test_the_order_parameters_match_the_probe_tool(is_paper: bool) -> None:
    rows = {query.name: query for query in _probe().QUERIES}
    orders = Orders(is_paper=is_paper)
    await orders.adapter.get_order_history("20261201", "20261228")
    await orders.adapter.get_pending_orders()
    given = {
        "cano": "12345678",
        "product": "01",
        "from_date": "20261201",
        "to_date": "20261228",
    }
    fills = rows["fills"]
    expected = fills.paper_params if is_paper else fills.params
    [(_, history), (last, opened)] = orders.asked
    assert history == {k: v.format(**given) for k, v in expected.items()}
    if is_paper:
        days = {"ORD_STRT_DT", "ORD_END_DT"}
        assert last == "inquire-ccnl"
        assert {k: v for k, v in opened.items() if k not in days} == {
            k: v for k, v in history.items() if k not in days
        }
    else:
        template = rows["open-orders"].params
        assert opened == {k: v.format(**given) for k, v in template.items()}


# ── 이어 받는 조회의 최대 건수 ──────────────────────────────────────────────

PAGE_LIMITS = {
    "balance": (100, 20),
    "fills": (20, 15),
    "open-orders": (40, None),
}
"이어 받는 행마다 한 쪽의 최대 건수(실전, 모의투자). 스펙 broker-adapter/09의 표다."


def _page_limits(rows: list[OverseasQuery]) -> dict[str, tuple[int | None, int | None]]:
    return {
        row.name: (row.live_page_limit, row.paper_page_limit)
        for row in rows
        if (row.live_page_limit, row.paper_page_limit) != (None, None)
    }


def test_the_paged_rows_have_the_limits_of_the_spec() -> None:
    assert _page_limits(_table()) == PAGE_LIMITS
    for row in _table():
        if row.name in PAGE_LIMITS:
            assert (row.paper_tr_id is None) is (row.paper_page_limit is None)


@pytest.mark.parametrize("name", PAGE_LIMITS)
def test_control_a_changed_limit_is_seen(name: str) -> None:
    """한쪽을 빼거나 두 환경의 값을 바꾼 행."""
    [row] = [row for row in _table() if row.name == name]
    live, paper = PAGE_LIMITS[name]
    assert _page_limits([row]) == {name: (live, paper)}
    for given in ((None, paper), (paper, live), (live, None if paper else 1)):
        changed = replace(row, live_page_limit=given[0], paper_page_limit=given[1])
        assert _page_limits([changed]) != {name: (live, paper)}


async def test_a_row_without_a_limit_is_not_sent() -> None:
    adapter, wire = overseas()
    with pytest.raises(BrokerError, match="이어 받는 조회가 아닙니다"):
        await adapter._get_all(kis_overseas.PRICE, {}, "output1")
    assert wire.calls == []


# ── 읽는 칸 ─────────────────────────────────────────────────────────────────

RESPONSE = "src/ante/broker/kis_response.py"
MODELS = {
    "KISOverseasHolding": ("balance",),
    "KISOverseasBuyable": ("buyable",),
    "KISOverseasOrderRow": ("fills", "open-orders"),
    "KISOverseasPlace": ("balance",),
}
UNREAD = (
    "frcr_ord_psbl_amt1",
    "ovrs_max_ord_psbl_qty",
    "echm_af_ord_psbl_amt",
    "echm_af_ord_psbl_qty",
    "ord_psbl_frcr_amt",
    "exrt",
)
"통합과 환전 뒤와 환율과 뜻의 설명이 없는 칸. 제품의 어디에도 이름이 없다."


def _read_fields(source: str, model: str) -> set[str]:
    """그 모델이 ``get`` 으로 읽는 칸의 이름."""
    [body] = [
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.ClassDef) and node.name == model
    ]
    return {
        node.args[0].value
        for node in ast.walk(body)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and isinstance(node.args[0], ast.Constant)
    }


def _unknown_fields(source: str) -> set[str]:
    known = _probe().RESPONSE_FIELDS
    return {
        field
        for model, names in MODELS.items()
        for field in _read_fields(source, model)
        - frozenset().union(*(known[name] for name in names))
    }


def test_the_models_read_only_the_fields_of_the_spec() -> None:
    source = _sources()[RESPONSE]
    assert len(_read_fields(source, "KISOverseasHolding")) == 14
    assert len(_read_fields(source, "KISOverseasBuyable")) == 4
    assert len(_read_fields(source, "KISOverseasOrderRow")) == 18
    assert len(_read_fields(source, "KISOverseasPlace")) == 3
    assert _unknown_fields(source) == set()
    changed = _replaced(source, '"ovrs_ord_psbl_amt"', '"ovrs_ord_psbl_amt1"')
    assert _unknown_fields(changed) == {"ovrs_ord_psbl_amt1"}


def _unread_users(sources: Mapping[str, str]) -> set[str]:
    pattern = re.compile(rf"\b(?:{'|'.join(UNREAD)})\b")
    return {path for path, source in sources.items() if pattern.search(source)}


def test_no_product_code_names_an_unread_field() -> None:
    sources = _sources()
    assert _unread_users(sources) == set()
    for field in UNREAD:
        changed = _replaced(sources[RESPONSE], '"ovrs_ord_psbl_amt"', f'"{field}"')
        assert _unread_users({**sources, RESPONSE: changed}) == {RESPONSE}


# ── 합치는 자리 ─────────────────────────────────────────────────────────────

ONE_WAY = {
    "BALANCE": {"_balance"},
    "_balance": {"_holdings", "_read_held"},
    "KISOverseasPlace.from_row": {"_read_held"},
    "_read_held": {"_ask_held"},
    "_ask_held": {"_find_place"},
    "_find_place": {"prepare_order"},
    "_merged": {"_holdings"},
    "from_row": {"_merged", "_order_rows", "_read_held"},
    "KISOverseasHolding.from_row": {"_merged"},
    "KISOverseasOrderRow.from_row": {"_order_rows"},
    "merged": {"_merged"},
    "_holdings": {"get_account_balance", "get_positions", "get_account_positions"},
}
"이름과 그것을 쓰는 메서드의 전부. 보유는 합치는 함수를 지나고 준비는 두 칸만 본다."


def _uses(source: str, table: Mapping[str, set[str]] = ONE_WAY) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {name: set() for name in table}
    for where, function in _functions(ast.parse(source)).items():
        for node in ast.walk(function):
            name = getattr(node, "attr", None) or getattr(node, "id", None)
            whole = ast.unparse(node) if isinstance(node, ast.Attribute) else name
            for used in {name, whole} & found.keys():
                found[str(used)].add(where.split(".")[-1])
    return found


def test_every_holding_goes_through_the_merge() -> None:
    source = _sources()[MODULE]
    assert _uses(source) == ONE_WAY
    raw = '    async def get_positions(self) -> list[dict[str, Any]]:\n        """'
    extra = (
        "    async def _raw(self) -> object:\n"
        '        return await self._get_all(BALANCE, {}, "output1")\n\n'
    )
    assert _uses(_replaced(source, raw, extra + raw)) != ONE_WAY
    changed = _replaced(source, "KISOverseasHolding.merged(rows)", "rows[0]")
    assert _uses(changed) != ONE_WAY
    for ours, other in (
        ("KISOverseasOrderRow.from_row", "KISOverseasHolding.from_row"),
        ("KISOverseasHolding.from_row", "KISOverseasOrderRow.from_row"),
    ):
        assert _uses(_replaced(source, ours, other)) != ONE_WAY


ORDERS_ONE_WAY = {
    "FILLS": {"_fills"},
    "OPEN_ORDERS": {"_open_orders"},
    "_fills": {"get_order_history", "_open_orders", "cancel_ends"},
    "_matched": {"get_order_history", "_open_orders", "cancel_ends"},
    "_order_rows": {"_matched", "cancel_ends", "_note_rows"},
    "_listed_orders": {"_fills", "_open_orders"},
    "_note_rows": {"_listed_orders"},
    "_note": {"_note_rows"},
    "_known_today": {"_note", "_known_order", "place_order", "_of_another_time"},
    "_known_order": {"cancel_order"},
    "_sorted_out": {"_matched"},
    "_of_another_time": {"_matched", "_note"},
    "same_minute": {"_note", "_of_another_time"},
    "_folded": {"_sorted_out"},
    "_row_flaw": {"_folded", "_note_rows", "_matched"},
    "_open_orders": {"get_order_status", "get_pending_orders"},
    "unfinished": {"_matched"},
    "finished": {"_matched"},
    "HISTORY_MISMATCH": {"get_order_history", "cancel_ends"},
    "OPEN_ORDERS_MISMATCH": {"_open_orders"},
}
"""두 조회의 행은 접고 가르는 한 함수를 지나서만 나가고, 셈도 거기서만 한다.

셈의 열쇠는 이름을 적은 둘이다."""


def test_every_order_goes_through_the_fold_and_the_count() -> None:
    source = _sources()[MODULE]
    assert _uses(source, ORDERS_ONE_WAY) == ORDERS_ONE_WAY
    raw = "    async def get_pending_orders(self)"
    extra = (
        "    async def _raw(self) -> object:\n"
        '        return await self._fills("", "")\n\n'
    )
    count = (
        "    async def _clear(self) -> None:\n"
        '        await self._unfinished_lists.finished("inquire-ccnl")\n\n'
    )
    for more in (extra, count):
        changed = _replaced(source, raw, more + raw)
        assert _uses(changed, ORDERS_ONE_WAY) != ORDERS_ONE_WAY


def test_the_two_counts_have_a_name_in_the_alert() -> None:
    keys = {
        value
        for name, value in vars(kis_overseas).items()
        if name.endswith("_MISMATCH")
    }
    assert keys == {"order-history-mismatch", "open-orders-mismatch"}
    paths = {row.path.rsplit("/", 1)[-1] for row in _table() if row.name in PAGE_LIMITS}
    assert keys | paths <= unfinished_lists._QUERIES.keys()
    without = {
        name: row
        for name, row in unfinished_lists._QUERIES.items()
        if name != "order-history-mismatch"
    }
    assert not keys <= without.keys()


# ── 잔고의 통화 ─────────────────────────────────────────────────────────────


def _balances_without_currency(source: str) -> list[str]:
    """잔고의 메서드가 돌려주는 식 가운데 확인한 통화를 싣지 않는 것."""
    method = _functions(ast.parse(source))[f"{CLASS}.get_account_balance"]
    returned = [node for node in ast.walk(method) if isinstance(node, ast.Return)]
    assert returned
    return [
        ast.unparse(node)
        for node in returned
        if not isinstance(node.value, ast.Dict)
        or ("'currency'", "cash.currency")
        not in [
            (ast.unparse(key), ast.unparse(value))
            for key, value in zip(node.value.keys, node.value.values, strict=True)
            if key is not None
        ]
    ]


async def test_every_overseas_balance_carries_its_currency() -> None:
    """통화가 빠지면 ``broker balance`` 가 달러를 원화로 보인다."""
    source = _sources()[MODULE]
    assert _balances_without_currency(source) == []
    line = '            "currency": cash.currency,\n'
    assert _balances_without_currency(_replaced(source, line, ""))
    start = "        held = (await self._holdings()).values()\n"
    early = "        if not self.config:\n            return {}\n"
    assert _balances_without_currency(_replaced(source, start, early + start))
    for is_paper in (False, True):
        for rows in ([], [empty_row()], [holding_row()]):
            for cash in ("0", "-5", "1000.00"):
                wallet = Wallet(rows, is_paper=is_paper)
                wallet.output["ovrs_ord_psbl_amt"] = cash
                balance = await wallet.adapter.get_account_balance()
                assert balance["currency"] == "USD"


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
