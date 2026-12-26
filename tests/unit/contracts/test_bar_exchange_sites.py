"""봉을 읽고 쓰는 자리가 거래소를 넘긴다는 것을 잠그는 구조 테스트 (#3899).

- 저장소의 ``read``, ``write``, ``append``, ``resolve_path``, ``_resolve_path`` 를
  부르는 자리는 ``exchange`` 를 이름으로 넘긴다. 넘기지 않는 자리는 ``DOMESTIC`` 의
  표뿐이다. 저장소로 보는 것은 이름이 ``STORES`` 인 변수와 속성이고, 저장소 자신의
  파일의 자기 호출은 뺀다.
- 주입기의 두 메서드와 게이트웨이의 봉 조회를 부르는 자리도 ``exchange`` 를 넘긴다.
- ``LiveDataProvider`` 를 만드는 자리는 컨텍스트 팩토리의 한 메서드뿐이고
  ``bar_exchange`` 를 부르는 자리도 그 팩토리뿐이다.
- ``PositionReconciler`` 를 만드는 자리는 모두 ``account_service`` 를 넘긴다.

보지 않는 것: 저장소의 ``list_symbols``, ``get_date_range``, ``get_row_count``,
``validate``, ``delete_file`` (``data`` 명령과 보존 정리만 부르고 ``KRX`` 만 본다),
다른 이름의 변수에 담긴 저장소, 함수를 값으로 꺼내 부르는 자리.

뒤쪽 대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
import functools
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"

STORE_FILE = "data/store.py"
STORES = {"store", "_store", "parquet_store", "_parquet_store"}
STORE_METHODS = {"read", "write", "append", "resolve_path", "_resolve_path"}
INJECTS = {"inject_csv", "inject_dataframe"}

FACTORY = "bot/context_factory.py"
PROVIDER = "gateway/data_provider.py"
COMMAND = "cli/commands/feed.py"

DOMESTIC = Counter(
    {
        # 국내 공공데이터의 수집
        ("feed/pipeline/data_go_kr_collector.py", "_store_ohlcv", "write"): 1,
        ("feed/pipeline/data_go_kr_collector.py", "_store_fundamental", "write"): 1,
        # 국내 공시의 수집
        ("feed/pipeline/dart_collector.py", "_normalize_and_store", "write"): 1,
        # 국내 재무의 지표
        ("feed/pipeline/indicator_calculator.py", "_compute_symbol", "read"): 1,
        ("feed/pipeline/indicator_calculator.py", "_compute_symbol", "write"): 1,
        # ``data`` 명령은 ``KRX`` 만 본다
        ("data/datasets.py", "get_dataset_detail", "resolve_path"): 1,
        ("data/datasets.py", "get_dataset_detail", "read"): 1,
        ("data/datasets.py", "delete_dataset", "resolve_path"): 1,
        # 보존 정리는 ``KRX`` 만 본다
        ("data/retention.py", "_delete_expired_files", "_resolve_path"): 1,
    }
)
"거래소를 넘기지 않아도 되는 (파일, 함수, 메서드)와 그 수."

Site = tuple[str, str, str]


@functools.cache
def _read() -> tuple[tuple[str, str], ...]:
    return tuple(
        (path.relative_to(_SRC).as_posix(), path.read_text(encoding="utf-8"))
        for path in sorted(_SRC.rglob("*.py"))
    )


def _sources() -> dict[str, str]:
    return dict(_read())


def _calls(node: ast.AST, scope: str = "") -> Iterator[tuple[str, ast.Call]]:
    """호출마다 (둘러싼 가장 안쪽 함수의 이름, 호출)."""
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        scope = node.name
    if isinstance(node, ast.Call):
        yield scope, node
    for child in ast.iter_child_nodes(node):
        yield from _calls(child, scope)


def _name(node: ast.AST) -> str:
    """이름이나 속성의 마지막 이름."""
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _is_bar_call(name: str, call: ast.Call) -> bool:
    """거래소를 넘겨야 하는 호출인가."""
    if not isinstance(call.func, ast.Attribute):
        return False
    method, owner = call.func.attr, _name(call.func.value)
    if method in INJECTS:
        return True
    if method == "get_ohlcv":
        return owner in {"_gateway", "gateway", "api_gateway", "_api_gateway"}
    return name != STORE_FILE and method in STORE_METHODS and owner in STORES


def bar_calls(sources: dict[str, str], *, passing: bool) -> Counter[Site]:
    """거래소를 이름으로 넘기는(``passing``) 자리나 넘기지 않는 자리."""
    return Counter(
        (name, scope, _name(call.func))
        for name, source in sources.items()
        for scope, call in _calls(ast.parse(source))
        if _is_bar_call(name, call)
        and any(k.arg == "exchange" for k in call.keywords) is passing
    )


def callers(sources: dict[str, str], called: str) -> Counter[tuple[str, str]]:
    """``called`` 를 부르는 (파일, 함수)와 그 수."""
    return Counter(
        (name, scope)
        for name, source in sources.items()
        for scope, call in _calls(ast.parse(source))
        if _name(call.func) == called
    )


def reconcilers_without_accounts(sources: dict[str, str]) -> set[str]:
    return {
        scope
        for source in sources.values()
        for scope, call in _calls(ast.parse(source))
        if _name(call.func) == "PositionReconciler"
        and not any(k.arg == "account_service" for k in call.keywords)
    }


def test_only_the_domestic_sites_omit_the_exchange() -> None:
    assert bar_calls(_sources(), passing=False) == DOMESTIC


def test_the_paths_of_this_contract_pass_the_exchange() -> None:
    """이름이 바뀌어 판정이 자리를 놓치면 여기서 드러난다."""
    passing = bar_calls(_sources(), passing=True)
    assert {
        (PROVIDER, "get_ohlcv", "read"),
        (PROVIDER, "get_ohlcv", "get_ohlcv"),
        (COMMAND, "feed_inject", "inject_csv"),
        (COMMAND, "feed_inject", "resolve_path"),
        ("feed/injector.py", "inject_csv", "write"),
        ("feed/injector.py", "inject_dataframe", "write"),
        ("data/collector.py", "_flush", "append"),
        ("backtest/data_provider.py", "load", "read"),
        ("backtest/data_provider.py", "load", "resolve_path"),
    } <= set(passing)


def test_the_provider_is_built_in_one_place_with_bar_exchange() -> None:
    built = callers(_sources(), "LiveDataProvider")
    assert built == {(FACTORY, "_build_data_provider"): 1}
    assert callers(_sources(), "bar_exchange") == {(FACTORY, "_bar_exchange"): 1}
    (provider,) = (
        call
        for _, call in _calls(ast.parse(_sources()[FACTORY]))
        if _name(call.func) == "LiveDataProvider"
    )
    (given,) = (k.value for k in provider.keywords if k.arg == "exchange")
    assert isinstance(given, ast.Call) and _name(given.func) == "_bar_exchange"


def test_every_reconciler_gets_the_account_service() -> None:
    assert callers(_sources(), "PositionReconciler") == {
        ("main.py", "_init_reconcile_scheduler"): 1,
        ("main.py", "_build_reconciler"): 1,
        ("main.py", "_init_ipc"): 1,
    }
    assert reconcilers_without_accounts(_sources()) == set()


# ── 대조군 ───────────────────────────────────────────────────────────────────


def _changed(name: str, old: str, new: str, nth: int = 0) -> dict[str, str]:
    """``name`` 의 ``old`` 의 ``nth`` 번째를 ``new`` 로 바꾼 소스."""
    sources = _sources()
    parts = sources[name].split(old)
    assert len(parts) > nth + 1, old
    sources[name] = old.join(parts[: nth + 1]) + new + old.join(parts[nth + 1 :])
    return sources


@pytest.mark.parametrize(
    ("name", "old", "site"),
    [
        (PROVIDER, ", exchange=self._exchange", (PROVIDER, "get_ohlcv", "read")),
        (
            PROVIDER,
            "            exchange=self._exchange,\n",
            (PROVIDER, "get_ohlcv", "get_ohlcv"),
        ),
        (
            COMMAND,
            "            exchange=exchange,\n",
            (COMMAND, "feed_inject", "inject_csv"),
        ),
        (
            "feed/injector.py",
            ", exchange=exchange",
            ("feed/injector.py", "inject_csv", "write"),
        ),
    ],
    ids=["store", "gateway", "command", "injector"],
)
def test_control_a_dropped_argument_is_found(name: str, old: str, site: Site) -> None:
    dropped = bar_calls(_changed(name, old, ""), passing=False) - DOMESTIC
    assert dropped == {site: 1}


@pytest.mark.parametrize("method", sorted(STORE_METHODS))
@pytest.mark.parametrize("owner", ["store", "self._store", "s.parquet_store"])
def test_control_a_new_call_is_found(owner: str, method: str) -> None:
    sources = _sources()
    sources["new.py"] = f"def peek(self, s, store):\n    {owner}.{method}('A', '1d')\n"
    found = bar_calls(sources, passing=False) - DOMESTIC
    assert found == {("new.py", "peek", method): 1}


def test_control_an_unused_row_is_found() -> None:
    sources = _sources()
    del sources["data/retention.py"]
    assert bar_calls(sources, passing=False) != DOMESTIC


@pytest.mark.parametrize("nth", range(3))
def test_control_a_reconciler_without_accounts_is_found(nth: int) -> None:
    argument = "        account_service=s.account_service,\n    )"
    head = "instrument_service=s.instrument_service,\n"
    sources = _changed("main.py", head + argument, head + "    )", nth)
    assert len(reconcilers_without_accounts(sources)) == 1
