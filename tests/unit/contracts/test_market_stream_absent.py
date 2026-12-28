"""실시간 시세 연동이 없음을 잠근다 (#3870).

스톱지정가의 발동은 증권사가 판정하고 체결은 주기 조회가 맡으므로 연동을 걷어 냈다.

- **이름**: 연동과 그것만 쓰던 것의 이름이 ``src/ante`` 의 글에 없다(독스트링 포함).
  온 낱말로 견주므로 이름이 닮은 ``cb_exempt_timeout`` 은 걸리지 않는다.
- **시세의 입구**: 스탑 관리자에 시세를 넣거나 그 폴링의 종목을 묻는 자리가 없다.
- **알림**: 연결 실패, 끊김, 복구의 제목이 소스와 알림 스펙에 없고, 거래 준비 회복은
  둘 다에 있다.
- **접속**: 웹소켓의 패키지, 연결 호출, 주소가 없다.
- **체결의 입구**: 추적기의 누적을 올리는 길은 ``FillApplier.apply_cumulative`` 하나이고
  부르는 자리는 주기 조회의 둘이다.

뒤쪽의 대조군은 실제 소스의 사본에 하나씩 되살려 본다.
"""

from __future__ import annotations

import ast
import functools
import re
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_SRC = _ROOT / "src" / "ante"
_NOTIFICATION = _ROOT / "docs" / "specs" / "notification" / "notification.md"

_REMOVED = frozenset(
    {
        "KISApprovalResponse",
        "KISStreamClient",
        "STREAM_RETRY_INTERVAL_SECONDS",
        "StreamConnectedEvent",
        "StreamDisconnectedEvent",
        "StreamIntegration",
        "apply_stream_increment",
        "cb_exempt",
        "kis_stream",
        "stream_down_since",
        "stream_integration",
        "stream_integrations",
        "stream_retry_task",
        "websocket_url",
    }
)
_PRICE_INPUTS = frozenset({"on_price_update", "fallback_poll_symbols"})
_REMOVED_TITLES = ("실시간 시세 연결 실패", "실시간 시세 끊김", "실시간 시세 복구")
_KEPT_TITLE = "계좌 거래 준비 회복"
_SOCKET_WORDS = frozenset({"websocket", "websockets", "ws_connect"})
_SOCKET_URL = re.compile(r"\bwss?://")

_CHAIN = {
    "record_fill": ["trade/fill_applier.py:FillApplier._apply_locked"],
    "_apply_locked": ["trade/fill_applier.py:FillApplier._apply_whole"],
    "_apply_whole": ["trade/fill_applier.py:FillApplier.apply_cumulative"],
    "apply_cumulative": [
        "broker/fill_scheduler.py:FillReconcileScheduler._apply_position_fallback",
        "broker/fill_scheduler.py:FillReconcileScheduler._poll_and_apply",
    ],
}
_RAISES = re.compile(r"SET\b[^;]*?\brecorded_filled_qty\s*=", re.I | re.S)

type _Sources = dict[str, str]
type _Pairs = list[tuple[str, str]]


@functools.cache
def _read() -> _Sources:
    return {
        path.relative_to(_SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(_SRC.rglob("*.py"))
    }


def _words(sources: _Sources, wanted: frozenset[str]) -> _Pairs:
    """``wanted`` 의 낱말이 나오는 (파일, 낱말). 파일의 이름도 본다."""
    return sorted(
        (path, word)
        for path, source in sources.items()
        for word in set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", f"{path}\n{source}"))
        if word in wanted
    )


def _owned(tree: ast.AST, owner: str = "") -> Iterator[tuple[ast.AST, str]]:
    """노드마다 그것을 담은 클래스와 함수의 이름을 붙인다."""
    for child in ast.iter_child_nodes(tree):
        inner = owner
        if isinstance(child, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            inner = f"{owner}.{child.name}".lstrip(".")
        yield child, owner
        yield from _owned(child, inner)


def _taken(sources: _Sources, wanted: frozenset[str]) -> _Pairs:
    """``wanted`` 의 이름을 속성이나 ``getattr`` 의 글로 꺼내는 (자리, 이름)."""
    found = []
    for path, source in sources.items():
        for node, owner in _owned(ast.parse(source)):
            name = None
            if isinstance(node, ast.Attribute):
                name = node.attr
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                name = node.value
            if name in wanted:
                found.append((f"{path}:{owner}", str(name)))
    return sorted(found)


def _titles(text: str) -> list[str]:
    return [title for title in _REMOVED_TITLES if title in text]


def _sockets(sources: _Sources) -> _Pairs:
    urls = [(path, "url") for path, text in sources.items() if _SOCKET_URL.search(text)]
    return sorted(_words(sources, _SOCKET_WORDS) + urls)


def _dependencies(pyproject: str) -> list[str]:
    """실행과 선택 의존성의 이름 가운데 웹소켓의 패키지."""
    project = tomllib.loads(pyproject)["project"]
    groups = [project["dependencies"], *project["optional-dependencies"].values()]
    names = [re.split(r"[^A-Za-z0-9_-]", line)[0] for group in groups for line in group]
    assert "aiohttp" in names
    return [name for name in names if name.lower().startswith("websocket")]


def _fill_inputs(sources: _Sources) -> dict[str, list[str]]:
    return {
        name: [site for site, _ in _taken(sources, frozenset({name}))]
        for name in _CHAIN
    }


def _raising_sql(sources: _Sources) -> list[str]:
    """추적기의 누적을 고치는 SQL이 든 함수."""
    return sorted(
        f"{path}:{owner}"
        for path, source in sources.items()
        for node, owner in _owned(ast.parse(source))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _RAISES.search(node.value)
    )


# ── 지금의 소스 ──────────────────────────────────────────────────────────


def test_removed_names_are_nowhere() -> None:
    assert _words(_read(), _REMOVED) == []


def test_nobody_feeds_a_price_to_the_stop_manager() -> None:
    assert _taken(_read(), _PRICE_INPUTS) == []


def test_stream_notices_are_gone_and_the_ready_notice_stays() -> None:
    spec = _NOTIFICATION.read_text(encoding="utf-8")
    source = "\n".join(_read().values())
    assert (_titles(source), _titles(spec)) == ([], [])
    assert _KEPT_TITLE in source
    assert _KEPT_TITLE in spec


def test_nothing_opens_a_websocket() -> None:
    assert _sockets(_read()) == []
    pyproject = (_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert _dependencies(pyproject) == []


def test_fills_enter_only_through_the_poll() -> None:
    assert _fill_inputs(_read()) == _CHAIN
    assert _raising_sql(_read()) == ["trade/order_tracker.py:OrderTracker.record_fill"]


# ── 대조군: 하나씩 되살리면 걸린다 ──────────────────────────────────────


def _with(added: str) -> _Sources:
    """``main.py`` 의 사본 끝에 ``added`` 를 붙인다."""
    return {"main.py": _read()["main.py"] + added}


_SHAPES = {
    "docstring": '\n\ndef _back() -> None:\n    """``{}`` 를 본다."""\n',
    "attribute": "\n\ndef _back(x: object) -> object:\n    return x.{}\n",
    "getattr": '\n\ndef _back(x: object) -> object:\n    return getattr(x, "{}")\n',
    "def": "\n\ndef {}() -> None:\n    return None\n",
    "argument": "\n\ndef _back({}: object) -> None:\n    return None\n",
    "from": "\n\nfrom ante.broker import {}\n",
    "import": "\n\nimport ante.{} as other\n",
}


@pytest.mark.parametrize("word", sorted(_REMOVED))
def test_control_each_removed_name(word: str) -> None:
    for shape in _SHAPES.values():
        assert ("main.py", word) in _words(_with(shape.format(word)), _REMOVED)


def test_control_removed_module_file() -> None:
    found = _words({"broker/kis_stream.py": '"""x."""\n'}, _REMOVED)
    assert found == [("broker/kis_stream.py", "kis_stream")]


def test_control_similar_name_passes() -> None:
    kis = _read()["broker/kis.py"]
    assert "cb_exempt_timeout" in kis
    assert _words({"broker/kis.py": kis}, _REMOVED) == []


@pytest.mark.parametrize(
    "body",
    [
        "    await x.stop_order_manager.{}('005930')\n",
        "    feed = x.stops.{}\n    await feed('005930')\n",
        "    await getattr(x, '{}')('005930')\n",
    ],
)
@pytest.mark.parametrize("name", sorted(_PRICE_INPUTS))
def test_control_price_inputs(name: str, body: str) -> None:
    added = "\n\nasync def _back(x: object) -> None:\n" + body.format(name)
    assert _taken(_with(added), _PRICE_INPUTS) == [("main.py:_back", name)]


@pytest.mark.parametrize("title", _REMOVED_TITLES)
def test_control_titles(title: str) -> None:
    assert title in _titles(f"| {title} (기동 시) | core (main) | ERROR | system |")


@pytest.mark.parametrize(
    ("added", "found"),
    [
        ("\nimport websockets\n", ("main.py", "websockets")),
        ("\nfrom websockets.client import connect\n", ("main.py", "websockets")),
        ("\nX = session.ws_connect\n", ("main.py", "ws_connect")),
        ('\nX = "ws://ops.example.invalid:1"\n', ("main.py", "url")),
        ('\nX = "wss://ops.example.invalid:1"\n', ("main.py", "url")),
    ],
)
def test_control_sockets(added: str, found: tuple[str, str]) -> None:
    assert _sockets(_with(added)) == [found]


@pytest.mark.parametrize(
    "tables",
    [
        '["aiohttp", "websockets>=13.0"]\noptional-dependencies = {}',
        '["aiohttp"]\noptional-dependencies = { x = ["websockets"] }',
    ],
)
def test_control_dependency(tables: str) -> None:
    assert _dependencies(f"[project]\ndependencies = {tables}\n") == ["websockets"]


@pytest.mark.parametrize("name", sorted(_CHAIN))
def test_control_another_fill_input(name: str) -> None:
    added = f"\n\nasync def _back(x: object) -> None:\n    await x.{name}()\n"
    assert _fill_inputs(_with(added))[name] == ["main.py:_back"]


def test_control_another_raising_sql() -> None:
    added = (
        "\n\nasync def _back(db: object) -> None:\n"
        '    await db.execute("UPDATE order_tracker SET recorded_filled_qty = 1")\n'
    )
    assert _raising_sql(_with(added)) == ["main.py:_back"]
