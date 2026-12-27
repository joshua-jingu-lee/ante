"""하루를 셈하는 자리를 닫힌 목록으로 잠그는 구조 테스트 (#3900).

스펙: ``docs/specs/core/core.md`` 「계좌의 하루」. ``src/ante`` 의 AST에서 하루를 셈하는
데 쓰는 것을 세어 ``ALLOWED`` 와 견준다. 목록에 없는 자리도, 쓰이지 않는 행도, 수가
다른 행도 실패다. 독스트링은 뺀다. 까닭이 ``ORDERS`` 나 ``TOTALS`` 인 행은 에픽 #3848의
2단계의 뒤의 하위 이슈가 고치면서 지운다.

보지 않는 것: 초나 분으로 적은 차이(``timedelta(seconds=32400)``), 문자열을 잘라 얻은
날짜, ``strftime``, ``import ... as`` 로 바꾼 뒤의 이름의 참조(가져오기 자체는 센다).

뒤쪽 대조군은 실제 소스에 옛 꼴을 더하거나 한 줄을 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
import functools
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[3] / "src" / "ante"

NINE, SEOUL, SQL = "timedelta(hours=9)", "Asia/Seoul", "+9 hours"
BUSINESS, DATE, ZONE = "business_date_kst()", ".date()", "ZoneInfo()"
KST = "KST"
KST_NAMES = {"KST", "_KST", "kst_date"}
"고정된 한국 시각을 담은 이름과 그것으로 날짜를 얻는 함수."

THE_DAY = "하루의 정의"
DOMESTIC = "국내 어댑터"
PUBLIC_DATA = "국내 공공데이터"
PEOPLE = "사람의 시각"
DEFAULT = "기본값"
OLD_VALUE = "옛 저장값"
NAMES = "거래 시간의 룰과 이름의 검사"
ORDERS = "아직 안 옮김: 주문의 하루"
TOTALS = "아직 안 옮김: 집계와 조회의 하루"

Site = tuple[str, str, str]

ENGINE, REPORT, TIME = "rule/engine.py", "trade/daily_report.py", "core/time.py"
HANDLERS = ("_on_order_request", "_on_order_modify")

ALLOWED: dict[Site, tuple[int, str]] = {
    # 하루의 정의
    ("core/time.py", "", NINE): (1, THE_DAY),
    ("core/time.py", "account_zone", ZONE): (1, THE_DAY),
    ("core/time.py", "account_zone", KST): (2, THE_DAY),
    ("core/time.py", "local_date", DATE): (1, THE_DAY),
    # 국내 어댑터
    ("broker/kis.py", "_cache_krx_fwdg_orgno", BUSINESS): (1, DOMESTIC),
    ("broker/kis.py", "cancel_order", BUSINESS): (1, DOMESTIC),
    ("broker/kis.py", "modify_order", BUSINESS): (1, DOMESTIC),
    ("broker/kis.py", "get_order_history", BUSINESS): (1, DOMESTIC),
    ("broker/stop_limit_watch.py", "", NINE): (1, DOMESTIC),
    ("broker/stop_limit_watch.py", "_regular_close", KST): (1, DOMESTIC),
    # 국내 공공데이터
    ("feed/cli_scheduler.py", "", NINE): (1, PUBLIC_DATA),
    ("feed/cli_scheduler.py", "run_scheduler_loop", KST): (1, PUBLIC_DATA),
    ("feed/pipeline/backfill_runner.py", "", NINE): (1, PUBLIC_DATA),
    ("feed/pipeline/backfill_runner.py", "_last_published_date", DATE): (
        1,
        PUBLIC_DATA,
    ),
    ("feed/pipeline/backfill_runner.py", "_last_published_date", KST): (1, PUBLIC_DATA),
    ("feed/pipeline/backfill_runner.py", "_resolve_dates", KST): (1, PUBLIC_DATA),
    ("feed/pipeline/backfill_runner.py", "_today_kst", DATE): (1, PUBLIC_DATA),
    ("feed/pipeline/backfill_runner.py", "_today_kst", KST): (1, PUBLIC_DATA),
    ("feed/pipeline/dart_collector.py", "", NINE): (1, PUBLIC_DATA),
    ("feed/pipeline/dart_collector.py", "_today_kst", DATE): (1, PUBLIC_DATA),
    ("feed/pipeline/dart_collector.py", "_today_kst", KST): (1, PUBLIC_DATA),
    ("feed/pipeline/orchestrator.py", "_is_trading_paused", NINE): (1, PUBLIC_DATA),
    ("feed/pipeline/scheduler.py", "", NINE): (1, PUBLIC_DATA),
    ("feed/pipeline/scheduler.py", "generate_backfill_dates", DATE): (1, PUBLIC_DATA),
    ("feed/pipeline/scheduler.py", "generate_backfill_dates", KST): (1, PUBLIC_DATA),
    ("feed/pipeline/scheduler.py", "generate_daily_date", DATE): (1, PUBLIC_DATA),
    ("feed/pipeline/scheduler.py", "generate_daily_date", KST): (1, PUBLIC_DATA),
    ("feed/sources/base.py", "", NINE): (1, PUBLIC_DATA),
    ("feed/sources/base.py", "__init__", DATE): (1, PUBLIC_DATA),
    ("feed/sources/base.py", "__init__", KST): (1, PUBLIC_DATA),
    # 사람의 시각: 로그 파일의 날짜, 알림의 무음 시간대, 출력의 시각
    ("core/log/handlers.py", "_get_kst", SEOUL): (1, PEOPLE),
    ("core/log/handlers.py", "_get_kst", KST): (2, PEOPLE),
    ("core/log/handlers.py", "_get_kst", ZONE): (1, PEOPLE),
    ("core/time.py", "kst_clock_texts", DATE): (2, PEOPLE),
    ("core/time.py", "kst_clock_texts", KST): (2, PEOPLE),
    ("notification/service.py", "", NINE): (1, PEOPLE),
    ("notification/service.py", "_should_send", KST): (1, PEOPLE),
    # 기본값
    ("account/models.py", "", SEOUL): (1, DEFAULT),
    ("account/presets.py", "", SEOUL): (3, DEFAULT),
    ("account/timezone.py", "day_zone", SEOUL): (1, DEFAULT),
    ("account/service.py", "", SEOUL): (1, DEFAULT),
    ("cli/commands/init.py", "", SEOUL): (1, DEFAULT),
    ("config/defaults.py", "", SEOUL): (1, DEFAULT),
    (ENGINE, "_on_order_request", SEOUL): (1, DEFAULT),
    (ENGINE, "_on_order_modify", SEOUL): (1, DEFAULT),
    ("rule/base.py", "", SEOUL): (1, DEFAULT),
    # 옛 저장값: 시간대 없이 저장된 검토 시각
    ("report/store.py", "", NINE): (1, OLD_VALUE),
    ("report/store.py", "_read_reviewed_at", KST): (1, OLD_VALUE),
    # 거래 시간의 룰과 이름의 검사
    ("account/timezone.py", "validate_iana_timezone", ZONE): (1, NAMES),
    ("rule/global_rules.py", "__init__", SEOUL): (1, NAMES),
    ("rule/global_rules.py", "validate_config", SEOUL): (1, NAMES),
    ("rule/global_rules.py", "evaluate", ZONE): (1, NAMES),
    # 아직 안 옮김: 주문의 제출일, 체결의 폴링, 만료
    ("broker/fill_scheduler.py", "", NINE): (1, ORDERS),
    ("broker/fill_scheduler.py", "_late_fill_watch_since", KST): (1, ORDERS),
    ("broker/fill_scheduler.py", "_normalize_history_date", BUSINESS): (1, ORDERS),
    ("broker/fill_scheduler.py", "_poll_and_apply", BUSINESS): (1, ORDERS),
    ("broker/mock.py", "_expire_stop_limits", BUSINESS): (2, ORDERS),
    ("core/time.py", "business_date_kst", KST): (1, ORDERS),
    ("trade/order_tracker.py", "open_submitted", BUSINESS): (1, ORDERS),
    # 아직 안 옮김: 성과의 집계, 거래와 자산과 주문 이력의 조회
    ("cli/commands/trade.py", "", KST): (1, TOTALS),
    ("cli/commands/trade.py", "_run_list", KST): (2, TOTALS),
    ("cli/commands/treasury.py", "", NINE): (1, TOTALS),
    ("cli/commands/treasury.py", "_today_kst", DATE): (1, TOTALS),
    ("cli/commands/treasury.py", "_today_kst", KST): (1, TOTALS),
    ("core/time.py", "default_order_history_range", DATE): (1, TOTALS),
    ("core/time.py", "default_order_history_range", KST): (1, TOTALS),
    ("report/feedback.py", "", KST): (1, TOTALS),
    ("report/feedback.py", "get_equity_curve", KST): (1, TOTALS),
    (REPORT, "", NINE): (1, TOTALS),
    ("trade/performance.py", "", SQL): (1, TOTALS),
    ("trade/performance.py", "", KST): (1, TOTALS),
    ("trade/performance.py", "_calculate_sharpe", KST): (2, TOTALS),
    ("trade/performance.py", "calculate", KST): (1, TOTALS),
    ("trade/performance.py", "get_monthly_summary", SQL): (2, TOTALS),
    ("trade/performance.py", "get_weekly_summary", SQL): (1, TOTALS),
    ("trade/performance.py", "kst_date", DATE): (1, TOTALS),
    ("trade/performance.py", "kst_date", KST): (1, TOTALS),
}
"자리마다 (수, 까닭)."

DEFINITION = "account/timezone.py"
ORIGINS = Counter(
    {
        # 정의: 실제 시장의 타입은 프리셋, 그 밖은 저장된 값, 읽지 못했으면 한국 시각
        (DEFINITION, "day_zone", "account_zone('Asia/Seoul')"): 1,
        (DEFINITION, "day_zone", "account_zone(account.timezone)"): 1,
        (DEFINITION, "day_zone", "account_zone(preset.timezone)"): 1,
        # 엔진의 새 주문과 정정
        **{
            (ENGINE, handler, text): 1
            for handler in HANDLERS
            for text in (
                "day_zone(account)",
                "zone = day_zone(account)",
                "local_date <- zone",
            )
        },
        (ENGINE, "_query_daily_realized_pnl", "day_bounds <- zone"): 1,
        # 스케줄러와 그 배선
        ("main.py", "_init_daily_report_scheduler", "day_zone(account)"): 1,
        (
            "main.py",
            "_init_daily_report_scheduler",
            "DailyReportScheduler <- day_zone(account)",
        ): 1,
        (REPORT, "__init__", "zone = zone"): 1,
        (REPORT, "run_once", "local_date <- self._zone"): 1,
        (REPORT, "run_once", "day_bounds <- self._zone"): 1,
        (REPORT, "_next_run", "local_date <- zone"): 2,
    }
)
"하루의 시간대가 오는 자리. 뒤의 하위 이슈는 ``day_zone`` 을 부르는 행만 더한다."


@functools.cache
def _read() -> tuple[tuple[str, str], ...]:
    return tuple(
        (path.relative_to(_SRC).as_posix(), path.read_text(encoding="utf-8"))
        for path in sorted(_SRC.rglob("*.py"))
    )


def _sources() -> dict[str, str]:
    return dict(_read())


def _docstrings(tree: ast.AST) -> set[int]:
    """독스트링과 값으로 쓰이지 않는 문자열."""
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }


def _name(node: ast.AST) -> str:
    """이름이나 속성의 마지막 이름."""
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _of_call(call: ast.Call) -> Iterator[str]:
    called = _name(call.func)
    if called == "timedelta" and any(
        k.arg == "hours" and isinstance(k.value, ast.Constant) and k.value.value == 9
        for k in call.keywords
    ):
        yield NINE
    if called == "business_date_kst":
        yield BUSINESS
    if called == "ZoneInfo":
        yield ZONE
    if (
        called == "date"
        and isinstance(call.func, ast.Attribute)
        and not (call.args or call.keywords)
    ):
        yield DATE


def _kinds(node: ast.AST) -> Iterator[str]:
    """마디 하나가 드러내는 것."""
    if isinstance(node, ast.Call):
        yield from _of_call(node)
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield from (text for text in (SEOUL, SQL) if text in node.value)
    elif isinstance(node, ast.ImportFrom):
        yield from (KST for alias in node.names if alias.name in KST_NAMES)
    elif isinstance(node, ast.Name | ast.Attribute):
        if isinstance(node.ctx, ast.Load) and _name(node) in KST_NAMES:
            yield KST


def _walk(node: ast.AST, scope: str = "") -> Iterator[tuple[str, ast.AST]]:
    """마디마다 (둘러싼 가장 안쪽 함수의 이름, 마디)."""
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        scope = node.name
    yield scope, node
    for child in ast.iter_child_nodes(node):
        yield from _walk(child, scope)


@functools.cache
def _of_source(source: str) -> Counter[tuple[str, str]]:
    """소스 하나의 (함수, 세는 것)과 그 수. 받은 것을 고치지 않는다."""
    tree = ast.parse(source)
    skipped = _docstrings(tree)
    return Counter(
        (scope, kind)
        for scope, node in _walk(tree)
        if id(node) not in skipped
        for kind in _kinds(node)
    )


def day_sites(sources: dict[str, str]) -> Counter[Site]:
    """(파일, 함수, 세는 것)과 그 수. 모듈 수준은 함수가 빈 글이다."""
    found: Counter[Site] = Counter()
    for name, source in sources.items():
        for (scope, kind), count in _of_source(source).items():
            found[name, scope, kind] = count
    return found


def _allowed() -> Counter[Site]:
    return Counter({site: count for site, (count, _) in ALLOWED.items()})


def callers(sources: dict[str, str], name: str, called: str) -> Counter[str]:
    """``name`` 안에서 ``called`` 를 부르는 함수와 그 수."""
    return Counter(
        scope
        for scope, node in _walk(ast.parse(sources[name]))
        if isinstance(node, ast.Call) and _name(node.func) == called
    )


def zone_origins(sources: dict[str, str]) -> Counter[tuple[str, str, str]]:
    """하루의 시간대가 오는 자리마다 (파일, 함수, 식)과 그 수.

    이름에서 시간대를 얻는 호출, 정의를 부르는 호출, 하루의 함수 둘이 받는 시간대,
    스케줄러가 받는 시간대, ``zone`` 이라는 이름과 속성에 넣는 값을 본다.
    """
    found: Counter[tuple[str, str, str]] = Counter()
    for name, source in sources.items():
        for scope, node in _walk(ast.parse(source)):
            for text in _origins_of(node):
                found[name, scope, text] += 1
    return found


def _origins_of(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Call):
        called = _name(node.func)
        if called in ("account_zone", "day_zone"):
            yield ast.unparse(node)
        elif called in ("local_date", "day_bounds"):
            given = [*node.args[1:], *(k.value for k in node.keywords)]
            yield f"{called} <- {', '.join(map(ast.unparse, given))}"
        elif called == "DailyReportScheduler":
            zones = [k.value for k in node.keywords if k.arg == "zone"]
            yield f"{called} <- {', '.join(map(ast.unparse, zones))}"
    elif isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if node.value and any(_name(t) in ("zone", "_zone") for t in targets):
            yield f"zone = {ast.unparse(node.value)}"


def timezone_updates(sources: dict[str, str]) -> Counter[tuple[str, str]]:
    """``timezone`` 을 넘기거나 ``**`` 로 풀어 무엇을 넘기는지 모르는 ``update``."""
    return Counter(
        (name, scope)
        for name, source in sources.items()
        for scope, node in _walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and _name(node.func) == "update"
        and any(k.arg in (None, "timezone") for k in node.keywords)
    )


def timezone_writes(sources: dict[str, str]) -> set[tuple[str, str]]:
    """``x.timezone`` 에 값을 넣는 자리."""
    return {
        (name, scope)
        for name, source in sources.items()
        for scope, node in _walk(ast.parse(source))
        if isinstance(node, ast.Attribute)
        and node.attr == "timezone"
        and isinstance(node.ctx, ast.Store)
    }


def test_the_day_is_computed_only_at_the_listed_sites() -> None:
    assert day_sites(_sources()) == _allowed()


def test_the_report_and_the_engine_use_the_functions_of_the_day() -> None:
    sources = _sources()
    assert callers(sources, ENGINE, "local_date") == dict.fromkeys(HANDLERS, 1)
    assert callers(sources, ENGINE, "day_bounds") == {"_query_daily_realized_pnl": 1}
    assert callers(sources, REPORT, "local_date") == {"run_once": 1, "_next_run": 2}
    assert callers(sources, REPORT, "day_bounds") == {"run_once": 1}


def test_every_zone_of_a_day_comes_from_the_one_definition() -> None:
    assert zone_origins(_sources()) == ORIGINS


def test_only_the_repair_passes_a_timezone_to_update() -> None:
    """기동 때 시간대를 받는 스케줄러와 주문마다 읽는 엔진이 같은 값을 쓰는 까닭이다."""
    assert timezone_updates(_sources()) == {
        ("account/service.py", "repair_timezone"): 1
    }
    assert timezone_writes(_sources()) == set()


# ── 대조군 ───────────────────────────────────────────────────────────────────


def _with(source: str, name: str = "new.py") -> Counter[Site]:
    """``source`` 를 더한 소스에서 목록에 없는 자리."""
    sources = _sources()
    sources[name] = sources.get(name, "") + "\n\n" + source
    return day_sites(sources) - _allowed()


@pytest.mark.parametrize(
    ("source", "kinds"),
    [
        ("_KST = timezone(timedelta(hours=9))", {NINE: 1}),
        ("def f():\n    return clock.now(_KST).date()", {KST: 1, DATE: 1}),
        ("def f(m):\n    now = m\n    return now.date()", {DATE: 1}),
        ("def f():\n    return \"SELECT date(t, '+9 hours')\"", {SQL: 1}),
        ("def f():\n    return f\"date({x}, '+9 hours')\"", {SQL: 1}),
        ("def f(z):\n    return ZoneInfo(z)", {ZONE: 1}),
        ("def f(z):\n    return zoneinfo.ZoneInfo(z)", {ZONE: 1}),
        ("ZONE = 'Asia/Seoul'", {SEOUL: 1}),
        ("def f():\n    return business_date_kst()", {BUSINESS: 1}),
        ("def f(t):\n    return kst_date(t)", {KST: 1}),
        (
            "from ante.trade.daily_report import KST\n\n\n"
            "def f(d):\n    return datetime.combine(d, time.min, tzinfo=KST)",
            {KST: 2},
        ),
        (
            "def f(d):\n    return datetime.combine(d, time.min, tzinfo=dr.KST)",
            {KST: 1},
        ),
    ],
)
def test_control_an_old_form_is_found(source: str, kinds: dict[str, int]) -> None:
    for name in ("new.py", ENGINE, REPORT):
        found: Counter[str] = Counter()
        for (where, _, kind), count in _with(source, name).items():
            assert where == name
            found[kind] += count
        assert found == kinds, name


def test_control_a_docstring_is_not_counted() -> None:
    assert _with('def f():\n    """Asia/Seoul 의 +9 hours."""') == {}


def test_control_an_unused_row_is_found() -> None:
    sources = _sources()
    del sources["report/feedback.py"]
    assert day_sites(sources) != _allowed()


@pytest.mark.parametrize(
    "call",
    [
        "accounts.update(a, timezone=z)",
        "accounts.update(a, **fields)",
        "self.accounts.update(a, name=n, **fields)",
    ],
)
def test_control_another_update_of_the_timezone_is_found(call: str) -> None:
    sources = _sources()
    sources["new.py"] = f"async def f(accounts, a, z, fields):\n    await {call}\n"
    assert timezone_updates(sources)["new.py", "f"] == 1


def test_control_a_write_to_the_timezone_is_found() -> None:
    sources = {"new.py": "def f(account, z):\n    account.timezone = z\n"}
    assert timezone_writes(sources) == {("new.py", "f")}


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        (ENGINE, "zone = day_zone(account)", "zone = account_zone(account_timezone)"),
        ("main.py", "zone=day_zone(account)", "zone=account_zone(account.timezone)"),
        ("main.py", "zone=day_zone(account)", "zone=day_zone(accounts[0])"),
        (REPORT, "self._zone = zone", "self._zone = UTC"),
        (REPORT, "day_bounds(today, self._zone)", "day_bounds(today, UTC)"),
        (DEFINITION, "account_zone(preset.timezone)", "account_zone(account.timezone)"),
    ],
)
def test_control_another_origin_of_the_zone_is_found(
    name: str, old: str, new: str
) -> None:
    sources = _sources()
    assert old in sources[name]
    sources[name] = sources[name].replace(old, new, 1)
    assert zone_origins(sources) != ORIGINS


def test_control_a_new_caller_of_the_day_is_found() -> None:
    sources = _sources()
    sources["new.py"] = (
        "def f(a, m):\n    return local_date(m, account_zone(a.timezone))"
    )
    assert set(zone_origins(sources) - ORIGINS) == {
        ("new.py", "f", "local_date <- account_zone(a.timezone)"),
        ("new.py", "f", "account_zone(a.timezone)"),
    }
