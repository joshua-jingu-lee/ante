"""새 거래의 행이 통화와 거래소를 얻는 자리를 닫힌 목록으로 잠근다 (#3917).

스펙: ``docs/specs/trade/03-01-trade-record.md`` 의 ``currency``. 통화를 넘기지 않아도
행은 기본값 ``KRW`` 로 저장되고 국내에서는 드러나지 않으므로, ``src/ante`` 의 AST에서
쓰는 자리와 배선을 세어 견준다. 목록에 없는 자리도 쓰이지 않는 행도 실패다.

보지 않는 것: ``dataclasses.replace`` 로 바꾼 기록, 실행 중에 이어 붙인 표의 이름.
뒤쪽 대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
import functools
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[3] / "src" / "ante"

PRESETS, ACCOUNTS = "account/presets.py", "account/service.py"
RECORDER, APPLIER = "trade/recorder.py", "trade/fill_applier.py"
READER = "trade/market.py"
PERFORMANCE, MAIN = "trade/performance.py", "main.py"
TRADE_CLI, BOT_CLI = "cli/commands/trade.py", "cli/commands/bot.py"

EVENT = ("market_or_default(self._market, event.account_id).currency", "event.exchange")
STORED = ("row.get('currency', 'KRW')", "row.get('exchange') or 'KRX'")

RECORDS = Counter(
    {
        (RECORDER, "_on_rejected", *EVENT): 1,
        (RECORDER, "_on_failed", *EVENT): 1,
        (RECORDER, "_on_cancelled", *EVENT): 1,
        (RECORDER, "_on_modified", *EVENT): 1,
        (
            APPLIER,
            "_apply_locked",
            "market_or_default(self._market, account_id).currency",
            "record.exchange or 'KRX'",
        ): 1,
        (
            APPLIER,
            "apply_direct_fill",
            "market_or_default(self._market, validated).currency",
            "exchange",
        ): 1,
        # 저장된 행을 읽어 만드는 자리
        (RECORDER, "_row_to_record", *STORED): 1,
        (PERFORMANCE, "_row_to_record", *STORED): 1,
    }
)
"``TradeRecord`` 를 만드는 자리의 (파일, 함수, 통화의 식, 거래소의 식)."

INSERTS = Counter(
    {
        (RECORDER, "_save"): 1,
        (RECORDER, "save_adjustment"): 1,
        (APPLIER, "_save_trade"): 1,
        (APPLIER, "_record_direct"): 1,
    }
)

DEFINITION = Counter(
    {
        (RECORDER, "__init__"): 1,
        (APPLIER, "__init__"): 1,
        # 표시와 문맥의 통화 (#3920)
        (MAIN, "_start_daily_report"): 1,
        ("treasury/manager.py", "create_treasury"): 1,
        ("cli/commands/treasury.py", "_create_treasury"): 1,
        ("bot/manager.py", "_register_supervised"): 1,
        ("rule/engine.py", "_on_order_request"): 1,
        ("rule/engine.py", "_on_order_modify"): 1,
        ("cli/commands/strategy.py", "_perf"): 1,
    }
)
"``account_market`` 을 쓰는 자리. 부품의 둘은 기본값이다."

BODY = {(PRESETS, "account_market"): 1, (ACCOUNTS, "market"): 1}
"그 몸인 ``market_of`` 를 부르는 자리. 계좌 서비스는 기억한 칸으로 묻는다."

QUIET = {(RECORDER, "_on_filled"): "False"}
"못 읽어도 경고하지 않는 하나뿐인 자리. 체결의 알림이고, 경고는 거래의 행이 남긴다."

READ = "market_or_default"
"받은 함수를 부르는 하나뿐인 자리. 예외를 대체로 바꾼다."

WIRED = "s.account_service.market"
WIRING = Counter(
    {
        ("TradeRecorder", MAIN, "_init_trading", WIRED): 1,
        ("FillApplier", MAIN, "_init_trading", WIRED): 1,
        # 읽기만 하는 CLI
        ("TradeRecorder", TRADE_CLI, "_create_trade_service", ""): 1,
        ("TradeRecorder", BOT_CLI, "_run_positions_fallback", ""): 1,
    }
)

WRITES = {"save", "save_adjustment", "correct_position", "subscribe"}
_INSERT = re.compile(r"\bINTO\s+[\"`\[]?trades\b[\"`\]]?\s*(\([^)]*\))?", re.I)


@functools.cache
def _read() -> tuple[tuple[str, str], ...]:
    return tuple(
        (path.relative_to(_SRC).as_posix(), path.read_text(encoding="utf-8"))
        for path in sorted(_SRC.rglob("*.py"))
    )


def _sources() -> dict[str, str]:
    return dict(_read())


@functools.lru_cache(maxsize=1024)
def _nodes(source: str) -> tuple[tuple[str, ast.AST], ...]:
    def walk(node: ast.AST, scope: str) -> Iterator[tuple[str, ast.AST]]:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            scope = node.name
        yield scope, node
        for child in ast.iter_child_nodes(node):
            yield from walk(child, scope)

    return tuple(walk(ast.parse(source), ""))


def _named(source: str, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    [found] = [
        node
        for _, node in _nodes(source)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name == name
    ]
    return found


def _called(node: ast.AST) -> str:
    if not isinstance(node, ast.Call):
        return ""
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return node.func.id if isinstance(node.func, ast.Name) else ""


def _given(call: ast.AST, name: str, source: str = "", scope: str = "") -> str:
    """키워드 인자의 식. 한 번 대입한 지역 이름이면 그 대입의 식이다."""
    assert isinstance(call, ast.Call)
    values = [k.value for k in call.keywords if k.arg == name]
    if not values:
        return ""
    text = ast.unparse(values[0])
    assigned = [
        ast.unparse(node.value)
        for where, node in _nodes(source)
        if where == scope
        and isinstance(node, ast.Assign)
        and [ast.unparse(target) for target in node.targets] == [text]
    ]
    return assigned[0] if len(assigned) == 1 else text


def records(sources: dict[str, str]) -> Counter[tuple[str, str, str, str]]:
    return Counter(
        (
            path,
            scope,
            _given(node, "currency", source, scope),
            _given(node, "exchange", source, scope),
        )
        for path, source in sources.items()
        if "TradeRecord" in source
        for scope, node in _nodes(source)
        if _called(node) == "TradeRecord"
    )


def inserts(sources: dict[str, str]) -> dict[tuple[str, str], list[bool]]:
    """``trades`` 에 넣는 문장마다 두 칸의 이름을 모두 적었는가."""
    out: dict[tuple[str, str], list[bool]] = {}
    for path, source in sources.items():
        if "trades" not in source:
            continue
        for scope, node in _nodes(source):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for match in _INSERT.finditer(node.value):
                    named = set(re.findall(r"\w+", match[1] or ""))
                    out.setdefault((path, scope), []).append(
                        {"currency", "exchange"} <= named
                    )
    return out


def definition_uses(sources: dict[str, str]) -> Counter[tuple[str, str]]:
    return Counter(
        (path, scope)
        for path, source in sources.items()
        if "account_market" in source
        for scope, node in _nodes(source)
        if (isinstance(node, ast.Name) and node.id == "account_market")
        or (isinstance(node, ast.Attribute) and node.attr == "account_market")
    )


def body_uses(sources: dict[str, str]) -> Counter[tuple[str, str]]:
    return Counter(
        (path, scope)
        for path, source in sources.items()
        if "market_of" in source
        for scope, node in _nodes(source)
        if isinstance(node, ast.Call) and _called(node) == "market_of"
    )


def wiring(sources: dict[str, str]) -> Counter[tuple[str, str, str, str]]:
    return Counter(
        (_called(node), path, scope, _given(node, "market"))
        for path, source in sources.items()
        if "TradeRecorder" in source or "FillApplier" in source
        for scope, node in _nodes(source)
        if _called(node) in ("TradeRecorder", "FillApplier")
    )


def bare_reads(sources: dict[str, str]) -> list[tuple[str, str]]:
    """``self._market`` 을 ``READ`` 의 첫 인자가 아닌 데서 읽는 자리."""
    out = []
    for path in (RECORDER, APPLIER):
        passed = {
            id(node.args[0])
            for _, node in _nodes(sources[path])
            if isinstance(node, ast.Call) and _called(node) == READ
        }
        out += [
            (path, scope)
            for scope, node in _nodes(sources[path])
            if isinstance(node, ast.Attribute)
            and node.attr == "_market"
            and isinstance(node.ctx, ast.Load)
            and id(node) not in passed
        ]
    return out


def definition_arguments(sources: dict[str, str]) -> set[str]:
    """``account_market`` 에 넘기는 식."""
    return {
        ast.unparse(node.args[0])
        for source in sources.values()
        if "account_market" in source
        for _, node in _nodes(source)
        if isinstance(node, ast.Call) and _called(node) == "account_market"
    }


def quiet_reads(sources: dict[str, str]) -> dict[tuple[str, str], str]:
    """경고를 끄거나 고르는 ``READ`` 의 호출과 그 값."""
    return {
        (path, scope): _given(node, "warn")
        for path, source in sources.items()
        if READ in source
        for scope, node in _nodes(source)
        if _called(node) == READ and _given(node, "warn")
    }


def renamed(sources: dict[str, str]) -> list[tuple[str, str]]:
    """다른 이름으로 가져와 위의 목록이 보지 못하는 자리."""
    names = {"TradeRecord", "TradeRecorder", "FillApplier", "account_market", READ}
    return [
        (path, alias.name)
        for path, source in sources.items()
        for _, node in _nodes(source)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name in names and alias.asname not in (None, alias.name)
    ]


def reads_before_the_transaction(source: str) -> list[bool]:
    """``_apply_locked`` 가 계좌의 시장을 읽는 자리마다 블록의 밖인가."""
    function = _named(source, "_apply_locked")
    inside = {
        id(inner)
        for node in ast.walk(function)
        if isinstance(node, ast.With | ast.AsyncWith)
        for inner in ast.walk(node)
    }
    return [
        id(node) not in inside for node in ast.walk(function) if _called(node) == READ
    ]


def _changed(path: str, old: str, new: str) -> dict[str, str]:
    sources = _sources()
    assert sources[path].count(old) == 1, old
    return {**sources, path: sources[path].replace(old, new)}


# ── 지금의 소스 ──


def test_every_new_record_is_given_the_currency_of_the_market() -> None:
    assert records(_sources()) == RECORDS
    assert renamed(_sources()) == []


def test_every_insert_names_both_columns() -> None:
    found = inserts(_sources())
    assert Counter({where: len(named) for where, named in found.items()}) == INSERTS
    assert all(all(named) for named in found.values())


def test_the_definition_is_asked_by_the_service_and_the_defaults() -> None:
    assert definition_uses(_sources()) == DEFINITION
    assert definition_arguments(_sources()) == {"account", "None"}
    for path in (RECORDER, APPLIER):
        args = _named(_sources()[path], "__init__").args
        defaults = dict(zip(args.kwonlyargs, args.kw_defaults, strict=True))
        [default] = [v for a, v in defaults.items() if a.arg == "market"]
        assert default is not None
        assert ast.unparse(default) == "lambda _: account_market(None)"


def test_the_body_of_the_definition_is_reached_by_two_callers() -> None:
    assert body_uses(_sources()) == BODY


def test_the_daemon_wires_both_writers_to_the_account_service() -> None:
    assert wiring(_sources()) == WIRING


def test_the_unwired_recorders_never_write() -> None:
    calls = {
        ast.unparse(node.func)
        for path in (TRADE_CLI, BOT_CLI)
        for _, node in _nodes(_sources()[path])
        if isinstance(node, ast.Call) and _called(node) in WRITES
    }
    # 봇의 바라는 상태의 저장이다. 거래의 기록이 아니다
    assert calls == {"DesiredStore(db).save"}


def test_the_market_is_read_without_waiting_and_before_the_transaction() -> None:
    assert isinstance(_named(_sources()[ACCOUNTS], "market"), ast.FunctionDef)
    assert reads_before_the_transaction(_sources()[APPLIER]) == [True]


def test_both_writers_read_the_market_through_the_fallback() -> None:
    assert bare_reads(_sources()) == []


def test_only_the_fill_notice_reads_without_a_warning() -> None:
    assert quiet_reads(_sources()) == QUIET


# ── 대조군 ──

_REJECTED = (
    "            price=event.price or 0.0,\n            status=TradeStatus.REJECTED"
)
_CURRENCY = (
    "            currency=market_or_default(self._market, event.account_id).currency,\n"
)
_LOCAL = "        currency = market_or_default(self._market, account_id).currency\n"


def _handler(new: str) -> dict[str, str]:
    """거부의 처리기 하나에서만 통화의 줄을 바꾼다."""
    sources = _sources()
    before, mark, after = sources[RECORDER].partition(_REJECTED)
    assert mark and _CURRENCY in after
    return {**sources, RECORDER: before + mark + after.replace(_CURRENCY, new, 1)}


@pytest.mark.parametrize(
    "new",
    [
        "",
        "            currency=self._accounts.get_sync(event.account_id).currency,\n",
        '            currency="KRW",\n',
    ],
    ids=["left out", "stored value", "literal"],
)
def test_control_another_currency_is_caught(new: str) -> None:
    [found] = records(_handler(new)) - RECORDS
    assert found[:2] == (RECORDER, "_on_rejected")


def test_control_a_new_record_without_a_currency_is_caught() -> None:
    sources = _sources()
    sources[MAIN] += "\n\ndef _p():\n    TradeRecord(status=1, exchange='KRX')\n"
    assert records(sources) - RECORDS == {(MAIN, "_p", "", "'KRX'"): 1}


@pytest.mark.parametrize("path", [RECORDER, APPLIER])
def test_control_an_insert_without_the_columns_is_caught(path: str) -> None:
    source = _sources()[path]
    cut = re.sub(r"currency,\s+exchange\)", "exchange)", source, count=1)
    assert cut != source
    assert not all(map(all, inserts({**_sources(), path: cut}).values()))


@pytest.mark.parametrize("line", ["recorder", "applier"])
def test_control_one_missing_wire_is_caught(line: str) -> None:
    before = {
        "recorder": "instrument_service=s.instrument_service",
        "applier": "publisher=s.fill_outbox_publisher",
    }[line]
    wire = f"        {before},\n        market={WIRED},\n"
    changed = _changed(MAIN, wire, f"        {before},\n")
    assert wiring(changed) != WIRING


def test_control_a_read_inside_the_transaction_is_caught() -> None:
    moved = _changed(APPLIER, _LOCAL, "")[APPLIER]
    anchor = "                result = await self._tracker.record_fill("
    assert moved.count(anchor) == 1
    moved = moved.replace(anchor, f"        {_LOCAL}{anchor}")
    assert reads_before_the_transaction(moved) == [False]


def test_control_a_definition_asked_elsewhere_is_caught() -> None:
    sources = _sources()
    sources[RECORDER] += "\n\ndef _p(account):\n    return account_market(account)\n"
    assert definition_uses(sources) - DEFINITION == {(RECORDER, "_p"): 1}


def test_control_a_read_without_the_fallback_is_caught() -> None:
    bare = _LOCAL.replace(
        "market_or_default(self._market, account_id)", "self._market(account_id)"
    )
    assert bare_reads(_changed(APPLIER, _LOCAL, bare)) == [(APPLIER, "_apply_locked")]


def test_control_another_quiet_read_is_caught() -> None:
    quiet = _LOCAL.replace("account_id)", "account_id, warn=False)")
    found = quiet_reads(_changed(APPLIER, _LOCAL, quiet))
    assert found == {**QUIET, (APPLIER, "_apply_locked"): "False"}
