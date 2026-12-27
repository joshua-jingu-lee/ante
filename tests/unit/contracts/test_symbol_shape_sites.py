"""종목의 꼴을 한 정의로만 보는지 잠그는 구조 테스트 (#3938).

- 거래소를 받는 입력의 자리는 ``symbol_fits`` 를 부르고, ``is_krx_symbol`` 을 직접
  부르는 자리는 까닭을 적은 닫힌 목록이다. 쓰이지 않는 행도 실패다.
- 뜻을 모르는 종목의 집합(``unclear``)은 동기화만 읽는다.
- 목록의 모듈을 가져오는 파일은 ``test_overseas_listing_sites.py`` 가 잠근다.

다른 이름으로 가져온 것은 그 이름의 자리로 본다. ``getattr`` 로 얻은 것은 보지 못한다.
대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"
VOCABULARY = "src/ante/core/market_data_vocab.py"
LISTING = "src/ante/broker/kis_overseas_listing.py"

KRX_ONLY = {
    "src/ante/rule/engine.py::_on_order_request": "주문의 판정은 #3938의 범위 밖이다",
    "src/ante/data/collector.py::_is_valid_ingress": "수집기는 KRX 하나다",
    "src/ante/cli/commands/data.py::validate": "KRX의 데이터만 본다",
    "src/ante/feed/pipeline/data_go_kr_collector.py::_filter_invalid_symbols": (
        "공공 데이터는 KRX뿐이다"
    ),
}
"``is_krx_symbol`` 을 직접 부르는 자리와 까닭."

FITS = {
    "src/ante/cli/commands/instrument.py::_refuse_shape",
    "src/ante/cli/commands/feed.py::feed_inject",
    "src/ante/feed/injector.py::_check_symbol",
    "src/ante/cli/commands/backtest.py::run",
    "src/ante/backtest/service.py::_validate_symbols_vocab",
    "src/ante/strategy/validator.py::_validate",
}
"``symbol_fits`` 를 부르는 자리."


def _sources() -> dict[str, str]:
    return {
        str(path.relative_to(_REPO_ROOT)): path.read_text(encoding="utf-8")
        for path in sorted(_SRC.rglob("*.py"))
    }


class _Uses(ast.NodeVisitor):
    def __init__(self, name: str) -> None:
        self.name = name
        self.scope = ["<module>"]
        self.found: set[str] = set()

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815

    def visit_Name(self, node: ast.Name) -> None:
        if node.id == self.name:
            self.found.add(self.scope[-1])

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == self.name:
            self.found.add(self.scope[-1])
        self.generic_visit(node)

    def visit_alias(self, node: ast.alias) -> None:
        if node.name == self.name and node.asname:
            self.found.add(node.asname)


def _users(sources: dict[str, str], name: str, home: str) -> set[str]:
    found: set[str] = set()
    for path, source in sources.items():
        if path != home and name in source:
            uses = _Uses(name)
            uses.visit(ast.parse(source))
            found |= {f"{path}::{scope}" for scope in uses.found}
    return found


def _replaced(sources: dict[str, str], path: str, old: str, new: str) -> dict[str, str]:
    assert old in sources[path], old
    return sources | {path: sources[path].replace(old, new)}


def test_only_the_listed_sites_ask_for_krx_alone() -> None:
    assert _users(_sources(), "is_krx_symbol", VOCABULARY) == set(KRX_ONLY)


def test_every_exchange_taking_input_asks_the_table() -> None:
    assert _users(_sources(), "symbol_fits", VOCABULARY) == FITS


def test_only_the_sync_reads_what_was_unclear() -> None:
    readers = _users(_sources(), "unclear", LISTING)
    assert {site.split("::")[0] for site in readers} == {
        "src/ante/cli/commands/instrument.py"
    }


def test_control_a_site_that_went_back_to_krx_is_seen() -> None:
    for site in FITS:
        path = site.split("::")[0]
        sources = _replaced(_sources(), path, "symbol_fits(", "is_krx_symbol(")
        assert site in _users(sources, "is_krx_symbol", VOCABULARY)
        assert site not in _users(sources, "symbol_fits", VOCABULARY)


def test_control_a_new_file_is_seen() -> None:
    call = "\n\ndef judge(value):\n    return is_krx_symbol(value)\n"
    plain = "from ante.core.market_data_vocab import is_krx_symbol" + call
    module = "from ante.core import market_data_vocab" + call.replace(
        "is_krx", "market_data_vocab.is_krx"
    )
    renamed = "from ante.core.market_data_vocab import is_krx_symbol as same\n"
    for source, scope in ((plain, "judge"), (module, "judge"), (renamed, "same")):
        found = _users({"src/ante/new.py": source}, "is_krx_symbol", VOCABULARY)
        assert found == {f"src/ante/new.py::{scope}"}
