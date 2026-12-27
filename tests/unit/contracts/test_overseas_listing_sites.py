"""미국의 거래소 코드와 표기의 변환이 한 모듈에만 있음을 잠그는 구조 테스트 (#3923).

- 증권사의 거래소 코드와 마스터 파일의 이름은 ``src/ante`` 에서 새 모듈에만 글자로
  있다. ``NYSE`` 와 ``AMEX`` 는 거래소 어휘의 파일에도 있다. 이어 붙여 만든 글은 보지
  못한다.
- ``/`` 를 점으로 바꾸는 ``replace`` 도 새 모듈에만 있다. 다른 꼴의 변환은 보지 못한다.
- 새 모듈의 이름은 해외 어댑터와 종목의 명령에만 나온다. 국내의 길은 더하지 못한다.
- 새 모듈이 가져오는 Ante의 이름은 예외와 ``ante.core`` 뿐이다.

대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"
MODULE = "src/ante/broker/kis_overseas_listing.py"
VOCABULARY = "src/ante/core/exchange.py"
DOMESTIC = "src/ante/broker/kis.py"

WORDS = {
    "NASD": {MODULE},
    "NAS": {MODULE},
    "NYS": {MODULE},
    "AMS": {MODULE},
    "mst.cod": {MODULE},
    "NYSE": {MODULE, VOCABULARY},
    "AMEX": {MODULE, VOCABULARY},
}
"낱말과 그것이 있는 파일의 전부."

IMPORTERS = {
    "src/ante/broker/kis_overseas.py",
    "src/ante/cli/commands/instrument.py",
}
"새 모듈을 쓰는 제품의 파일."

NEVER = {DOMESTIC, "src/ante/broker/registry.py", "src/ante/broker/__init__.py"}
"국내의 길이라 ``IMPORTERS`` 에 더하지 못하는 파일."


def _sources() -> dict[str, str]:
    return {
        str(path.relative_to(_REPO_ROOT)): path.read_text(encoding="utf-8")
        for path in sorted(_SRC.rglob("*.py"))
    }


def _holders(sources: dict[str, str], word: str) -> set[str]:
    pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])")
    if word == "mst.cod":
        pattern = re.compile(re.escape(word))
    return {path for path, source in sources.items() if pattern.search(source)}


def _importers(sources: dict[str, str]) -> set[str]:
    name = Path(MODULE).stem
    return {
        path for path, source in sources.items() if path != MODULE and name in source
    }


def _converters(sources: dict[str, str]) -> set[str]:
    pattern = re.compile(r"""\.replace\(\s*["']/["'],\s*["']\.["']""")
    return {path for path, source in sources.items() if pattern.search(source)}


def _ante_imports(source: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            found.add("." * node.level + (node.module or ""))
    return {name for name in found if name.startswith((".", "ante"))}


def _foreign(source: str) -> set[str]:
    return {
        name
        for name in _ante_imports(source)
        if name not in {"ante.broker.exceptions", "ante.core"}
        and not name.startswith("ante.core.")
    }


@pytest.mark.parametrize("word", WORDS)
def test_exchange_codes_live_in_one_module(word: str) -> None:
    assert _holders(_sources(), word) == WORDS[word]


def test_the_spelling_is_converted_in_one_module() -> None:
    assert _converters(_sources()) == {MODULE}


def test_control_conversion_in_the_domestic_adapter_is_seen() -> None:
    sources = _sources()
    sources[DOMESTIC] += '\nSYMBOL = "BRK/B".replace("/", ".")\n'
    assert _converters(sources) == {MODULE, DOMESTIC}


def test_only_the_adapter_and_the_command_use_the_listing() -> None:
    assert _importers(_sources()) == IMPORTERS


def test_domestic_paths_can_never_be_importers() -> None:
    assert not IMPORTERS & NEVER
    assert set(_sources()) >= NEVER


def test_the_listing_leans_only_on_exceptions_and_core() -> None:
    source = _sources()[MODULE]
    assert "ante.broker.exceptions" in _ante_imports(source)
    assert _foreign(source) == set()


@pytest.mark.parametrize("word", WORDS)
def test_control_code_in_the_domestic_adapter_is_seen(word: str) -> None:
    sources = _sources()
    sources[DOMESTIC] += f'\nCODE = "{word}"\n'
    assert _holders(sources, word) == WORDS[word] | {DOMESTIC}


@pytest.mark.parametrize(
    "line",
    [
        "from ante.broker.kis_overseas_listing import US_EXCHANGES",
        "from ante.broker import kis_overseas_listing",
        "from .kis_overseas_listing import US_EXCHANGES",
    ],
)
def test_control_domestic_import_is_seen(line: str) -> None:
    sources = _sources()
    sources[DOMESTIC] += f"\n{line}\n"
    assert _importers(sources) == IMPORTERS | {DOMESTIC}


@pytest.mark.parametrize(
    ("line", "name"),
    [
        ("from ante.broker.kis import KISDomesticAdapter", "ante.broker.kis"),
        ("import ante.broker.kis", "ante.broker.kis"),
        ("from .kis import KISDomesticAdapter", ".kis"),
        ("from ante.broker import kis", "ante.broker"),
    ],
)
def test_control_foreign_import_is_seen(line: str, name: str) -> None:
    source = _sources()[MODULE] + f"\n{line}\n"
    assert _foreign(source) == {name}
