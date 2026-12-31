"""하루를 셈하는 자리를 닫힌 목록으로 잠그는 구조 테스트 (#3900, #3915, #3916).

스펙: ``docs/specs/core/core.md`` 「계좌의 하루」. ``src/ante`` 의 AST에서 하루를 셈하는
데 쓰는 것을 세어 ``ALLOWED`` 와 견준다. 목록에 없는 자리도, 쓰이지 않는 행도, 수가
다른 행도 실패다. 독스트링은 뺀다. 집계의 SQL과, 저장된 시간대를 읽는 SQL도 본다.

보지 않는 것: 초나 분으로 적은 차이(``timedelta(seconds=32400)``), 문자열을 잘라 얻은
날짜, ``strftime``, ``import ... as`` 로 바꾼 뒤의 이름의 참조(가져오기 자체는 센다).

뒤쪽 대조군은 실제 소스에 옛 꼴을 더하거나 한 줄을 바꿔 판정이 달라지는지 본다.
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
BROKER_CLOCK = "증권사가 준 한국 시각"
NAMES = "거래 시간의 룰과 이름의 검사"

Site = tuple[str, str, str]

ENGINE, REPORT, TIME = "rule/engine.py", "trade/daily_report.py", "core/time.py"
ACCOUNTS, KIS = "account/service.py", "broker/kis.py"
TRACKER, POLLER = "trade/order_tracker.py", "broker/fill_scheduler.py"
ROWS = "broker/fill_rows.py"
UNANSWERED = "broker/unanswered_orders.py"
FAKE = "broker/mock.py"
OVERSEAS = "broker/kis_overseas.py"
TOTALS, TRADES = "trade/performance.py", "trade/recorder.py"
CURVE, CLI = "report/feedback.py", "cli/commands/"
HANDLERS = ("_on_order_request", "_on_order_modify")

ALLOWED: dict[Site, tuple[int, str]] = {
    # 하루의 정의
    ("core/time.py", "", NINE): (1, THE_DAY),
    ("core/time.py", "read_zone", ZONE): (1, THE_DAY),
    ("core/time.py", "account_zone", KST): (1, THE_DAY),
    ("core/time.py", "market_zone", SEOUL): (1, THE_DAY),
    ("core/time.py", "market_zone", KST): (1, THE_DAY),
    ("core/time.py", "local_date", DATE): (1, THE_DAY),
    # 국내 어댑터
    ("broker/kis.py", "_cache_krx_fwdg_orgno", BUSINESS): (1, DOMESTIC),
    ("broker/kis.py", "cancel_order", BUSINESS): (1, DOMESTIC),
    ("broker/kis.py", "modify_order", BUSINESS): (1, DOMESTIC),
    ("broker/kis.py", "get_order_history", BUSINESS): (1, DOMESTIC),
    ("broker/stop_limit_watch.py", "", NINE): (1, DOMESTIC),
    ("broker/stop_limit_watch.py", "_regular_close", KST): (1, DOMESTIC),
    ("core/time.py", "business_date_kst", KST): (1, DOMESTIC),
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
    (FAKE, "__init__", SEOUL): (1, DEFAULT),
    ("cli/commands/init.py", "", SEOUL): (1, DEFAULT),
    ("config/defaults.py", "", SEOUL): (1, DEFAULT),
    ("rule/base.py", "", SEOUL): (1, DEFAULT),
    # 옛 저장값: 시간대 없이 저장된 검토 시각
    ("report/store.py", "", NINE): (1, OLD_VALUE),
    ("report/store.py", "_read_reviewed_at", KST): (1, OLD_VALUE),
    # 증권사가 준 한국 시각: 해외 분봉의 시각을 UTC로 바꾼다
    ("broker/kis_response.py", "", NINE): (1, BROKER_CLOCK),
    ("broker/kis_response.py", "from_row", KST): (1, BROKER_CLOCK),
    # 거래 시간의 룰과 이름의 검사
    ("rule/global_rules.py", "__init__", SEOUL): (1, NAMES),
    ("rule/global_rules.py", "validate_config", SEOUL): (1, NAMES),
    ("rule/global_rules.py", "evaluate", ZONE): (1, NAMES),
}
"자리마다 (수, 까닭)."

DEFINITION = "account/timezone.py"
ASKED = "self._tracker.day_zone(self._account_id)"
OF_ACCOUNT = "account.broker_type, account.timezone"
OF_ROW = "row['broker_type'], row['timezone']"
OF_DIRECT = "account_service.day_zone(validated_account_id)"
OF_SERVER = "svc.account.day_zone(request.account_id)"
ORIGINS = Counter(
    {
        # 정의: 실제 시장의 타입은 프리셋(``market_zone``), 그 밖은 저장된 값, 계좌가
        # 없으면 한국 시각
        (DEFINITION, "day_zone", "account_zone('Asia/Seoul')"): 1,
        (DEFINITION, "day_zone", f"day_zone_of({OF_ACCOUNT})"): 1,
        (DEFINITION, "day_zone_of", "account_zone(stored)"): 1,
        (DEFINITION, "day_zone_of", "market_zone(preset.timezone)"): 1,
        # 저장된 행: 같은 정의로 풀고, 행이 없으면 계좌가 없는 것과 같다
        (DEFINITION, "read", f"day_zone_of({OF_ROW})"): 1,
        (DEFINITION, "read", f"zone = day_zone_of({OF_ROW})"): 1,
        (DEFINITION, "of", "day_zone(None)"): 1,
        # 집계
        **{
            (TOTALS, scope, text): 1
            for scope in ("trade_day", "calculate")
            for text in (
                "zones.of(account_id)",
                "zone = zones.of(account_id)",
                "stored_date <- zone",
            )
        },
        (TOTALS, "_calculate_sharpe", "stored_date <- zone"): 2,
        (CURVE, "get_equity_curve", "stored_date <- zone"): 1,
        (TIME, "stored_date", "local_date <- zone"): 1,
        (TIME, "day_last", "day_first <- zone"): 1,
        # 거래 목록의 경계와, 돌려준 행의 계좌를 찾는 것
        (TRADES, "_day_edges", "day_first <- zone"): 1,
        (TRADES, "_day_edges", "day_last <- zone"): 1,
        (TRADES, "_day_conditions", "zones.of(account_id)"): 1,
        (TRADES, "_day_conditions", "zones.of(known)"): 1,
        (TRADES, "_day_conditions", "day_zone(None)"): 1,
        (TRADES, "_day_conditions", "_day_edges <- to_day, zones.of(account_id)"): 1,
        (TRADES, "_day_conditions", "_day_edges <- to_day, zones.of(known)"): 1,
        (TRADES, "_day_conditions", "_day_edges <- to_day, day_zone(None)"): 1,
        (TRADES, "_warn_missing_accounts", "zones.of(row['account_id'])"): 1,
        # 자산의 조회의 오늘
        (f"{CLI}treasury.py", "_latest_today", "zones.of(t.account_id)"): 1,
        (f"{CLI}treasury.py", "_latest_today", "day_zone(None)"): 1,
        (
            f"{CLI}treasury.py",
            "_latest_today",
            "local_date <- zones.of(t.account_id)",
        ): 1,
        (f"{CLI}treasury.py", "_latest_today", "local_date <- day_zone(None)"): 1,
        # 주문 이력의 검사: 꺼졌을 때의 CLI와 서버
        **{
            (name, scope, text): 1
            for name, scope, zone in (
                (f"{CLI}broker.py", "_reject_inverted_by_default", OF_DIRECT),
                ("ipc/registry.py", "_handle_broker_order_history", OF_SERVER),
            )
            for text in (zone, f"zone = {zone}", "local_date <- zone")
        },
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
        ("main.py", "_start_daily_report", "day_zone(account)"): 1,
        (
            "main.py",
            "_start_daily_report",
            "DailyReportScheduler <- day_zone(account)",
        ): 1,
        (REPORT, "__init__", "zone = zone"): 1,
        (REPORT, "run_once", "local_date <- self._zone"): 1,
        (REPORT, "run_once", "day_bounds <- self._zone"): 1,
        (REPORT, "_next_run", "local_date <- zone"): 2,
        # 자금의 동기화의 앞에서 하루를 먼저 묻는다
        (
            "main.py",
            "_init_treasury_sync",
            "s.account_service.day_zone(account.account_id)",
        ): 1,
        # 계좌 서비스: 읽은 계좌의 하루, 어댑터의 설정의 마지막 칸
        (
            ACCOUNTS,
            "day_zone",
            "day_zone_of(place.broker_type, place.timezone)",
        ): 1,
        (ACCOUNTS, "_build_broker_adapter", "day_zone(account)"): 1,
        (ACCOUNTS, "_build_broker_adapter", "day_zone: day_zone(account)"): 1,
        # 추적기: 제품의 배선은 하나이고 기본값은 계좌를 읽지 못한 것과 같다
        ("main.py", "_init_trading", "OrderTracker <- s.account_service.day_zone"): 1,
        (TRACKER, "__init__", "day_zone(None)"): 1,
        (TRACKER, "__init__", "zone = day_zone"): 1,
        (TRACKER, "day_zone", "self._day_zone(account_id)"): 1,
        (TRACKER, "_submitted_date", "self.day_zone(event.account_id)"): 1,
        (
            TRACKER,
            "_submitted_date",
            "business_date <- self.day_zone(event.account_id)",
        ): 1,
        # 하루를 얻지 못한 주문의 제출일
        (TRACKER, "_submitted_date", "business_date <- UTC"): 1,
        (TRACKER, "is_past_day", "self.day_zone(record.account_id)"): 1,
        (
            TRACKER,
            "is_past_day",
            "business_date <- self.day_zone(record.account_id)",
        ): 1,
        (TIME, "business_date", "local_date <- zone"): 1,
        # 체결 스케줄러: 폴마다 추적기에게 한 번 묻고 그것을 넘긴다
        (POLLER, "_poll", ASKED): 1,
        (POLLER, "_poll", f"zone = {ASKED}"): 1,
        (POLLER, "_poll", "business_date <- zone"): 1,
        (POLLER, "_poll", "_late_fill_watch_since <- zone"): 2,
        (POLLER, "_poll", "_ask <- zone"): 1,
        (POLLER, "_poll", "_ask_held_day <- zone"): 2,
        (POLLER, "_ask_held_day", "_ask <- zone"): 1,
        (POLLER, "_ask", "read_rows <- zone"): 2,
        # 모르는 주문의 날: 고를 때와 묻기 앞에 묻고, 답은 그 앞의 오늘로 읽는다
        (POLLER, "_ask_unanswered_day", ASKED): 1,
        (POLLER, "_ask_unanswered_day", f"zone = {ASKED}"): 1,
        (POLLER, "_ask_unanswered_day", "_ask <- zone"): 1,
        (POLLER, "_ask_unanswered_day", "business_date <- zone"): 1,
        **{
            (UNANSWERED, "_due", text): count
            for text, count in (
                (ASKED, 1),
                (f"zone = {ASKED}", 1),
                ("business_date <- zone", 2),
            )
        },
        (ROWS, "read_rows", "_normalize_history_date <- zone"): 1,
        (ROWS, "_normalize_history_date", "business_date <- zone"): 1,
        (POLLER, "_late_fill_watch_since", "day_bounds <- zone"): 1,
        # 가짜 증권사: 설정만으로 만든 어댑터의 기본값
        (FAKE, "__init__", "account_zone('Asia/Seoul')"): 1,
        (
            FAKE,
            "__init__",
            "zone = config.get('day_zone', account_zone('Asia/Seoul'))",
        ): 1,
        (FAKE, "_expire_stop_limits", "business_date <- self._day_zone"): 2,
        # 해외 어댑터: 계좌 서비스가 설정에 실어 넘긴 하루다. 조회의 기본 기간의 오늘
        (OVERSEAS, "__init__", "zone = config['day_zone']"): 1,
        (OVERSEAS, "_today", "local_date <- self._day_zone"): 1,
    }
)
"하루의 시간대가 오는 자리. 새 행은 ``day_zone`` 이나 ``StoredDayZones.of`` 에서 온다."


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

    이름에서 시간대를 얻는 호출, 정의를 부르는 호출, 하루의 함수들이 받는 시간대,
    두 스케줄러와 추적기가 받는 시간대, 설정의 ``day_zone`` 칸, ``ZONES`` 의 이름과
    속성에 넣는 값을 본다.
    """
    found: Counter[tuple[str, str, str]] = Counter()
    for name, source in sources.items():
        for scope, node in _walk(ast.parse(source)):
            for text in _origins_of(node):
                found[name, scope, text] += 1
    return found


ZONES = ("zone", "_zone", "_day_zone")
BY_POSITION = {
    "local_date",
    "stored_date",
    "day_bounds",
    "day_first",
    "day_last",
    "_day_edges",
    "business_date",
    "_normalize_history_date",
    "_late_fill_watch_since",
}
"둘째 인자부터 시간대인 함수."
BY_KEYWORD = {
    "DailyReportScheduler": "zone",
    "OrderTracker": "day_zone",
}
"시간대를 받는 이름 있는 인자."
BY_LAST = {"read_rows", "_ask", "_ask_held_day"}
"마지막 인자가 시간대인 함수."


def _origins_of(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Call):
        called = _name(node.func)
        if called in (
            "account_zone",
            "market_zone",
            "day_zone",
            "_day_zone",
            "day_zone_of",
            "of",
        ):
            yield ast.unparse(node)
        elif called in BY_POSITION:
            given = [*node.args[1:], *(k.value for k in node.keywords)]
            yield f"{called} <- {', '.join(map(ast.unparse, given))}"
        elif called in BY_LAST:
            yield f"{called} <- {ast.unparse(node.args[-1])}"
        elif called in BY_KEYWORD:
            zones = [k.value for k in node.keywords if k.arg == BY_KEYWORD[called]]
            yield f"{called} <- {', '.join(map(ast.unparse, zones))}"
    elif isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values, strict=True):
            if isinstance(key, ast.Constant) and key.value == "day_zone":
                yield f"day_zone: {ast.unparse(value)}"
    elif isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if node.value and any(_name(t) in ZONES for t in targets):
            yield f"zone = {ast.unparse(node.value)}"


def made_with(
    sources: dict[str, str], called: str
) -> dict[tuple[str, str], list[str | None]]:
    """``called`` 를 부르는 자리마다 넘긴 이름 있는 인자. 위치 인자가 있으면 센다."""
    return {
        (name, scope): [*("*" for _ in node.args), *(k.arg for k in node.keywords)]
        for name, source in sources.items()
        for scope, node in _walk(ast.parse(source))
        if isinstance(node, ast.Call) and _name(node.func) == called
    }


def adapter_config(sources: dict[str, str]) -> list[str]:
    """어댑터의 설정의 칸을 적힌 차례로. ``**`` 로 푼 것은 그 식이다."""
    [config] = [
        node.value
        for scope, node in _walk(ast.parse(sources[ACCOUNTS]))
        if scope == "_build_broker_adapter"
        and isinstance(node, ast.AnnAssign)
        and isinstance(node.value, ast.Dict)
    ]
    return [
        ast.literal_eval(key) if key is not None else f"**{ast.unparse(value)}"
        for key, value in zip(config.keys, config.values, strict=True)
    ]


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


def test_the_orders_use_the_functions_of_the_day() -> None:
    sources = _sources()
    dated = {
        name: found
        for name in sources
        if (found := callers(sources, name, "business_date"))
    }
    assert dated == {
        TRACKER: {"_submitted_date": 2, "is_past_day": 1},
        POLLER: {"_poll": 1, "_ask_unanswered_day": 1},
        UNANSWERED: {"_due": 2},
        ROWS: {"_normalize_history_date": 1},
        FAKE: {"_expire_stop_limits": 2},
    }
    assert callers(sources, ROWS, "_normalize_history_date") == {"read_rows": 1}
    assert callers(sources, POLLER, "read_rows") == {"_ask": 2}
    assert callers(sources, POLLER, "day_zone") == {
        "_poll": 1,
        "_ask_unanswered_day": 1,
    }
    assert callers(sources, POLLER, "account_zone") == {}


def test_the_korean_business_date_is_called_only_by_the_domestic_adapter() -> None:
    sources = _sources()
    found = {
        name: count
        for name in sources
        if (count := callers(sources, name, "business_date_kst").total())
    }
    assert found == {KIS: 4}


_ACCOUNT_ZONE_SQL = re.compile(
    r"\bSELECT\b(?P<columns>.*?)\bFROM\s+accounts\b", re.I | re.S
)


def stored_zone_reads(sources: dict[str, str]) -> Counter[tuple[str, str]]:
    """``accounts`` 에서 ``timezone`` 을 이름으로 고르는 문장의 (파일, 함수)와 그 수.

    한 글로 적힌 것만 본다. ``SELECT *`` 는 ``Account`` 를 만드는 길이라 세지 않는다.
    """
    return Counter(
        (name, scope)
        for name, source in sources.items()
        for scope, node in _walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        for found in _ACCOUNT_ZONE_SQL.finditer(node.value)
        if re.search(r"\btimezone\b", found["columns"], re.I)
    )


def bare_times(source: str) -> list[str]:
    """집계의 소스에서 ``trade_day`` 의 밖에 나오는 ``t.timestamp`` 의 글."""
    tree = ast.parse(source)
    skipped = _docstrings(tree)
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in skipped
        and "t.timestamp"
        in node.value.replace("trade_day(t.timestamp, t.account_id)", "")
    ]


def test_the_definition_is_reached_by_three_callers() -> None:
    sources = _sources()
    found = {
        (name, scope): count
        for name in sources
        for scope, count in callers(sources, name, "day_zone_of").items()
    }
    assert found == {
        (DEFINITION, "day_zone"): 1,
        (DEFINITION, "read"): 1,
        (ACCOUNTS, "day_zone"): 1,
    }


def test_the_stored_timezone_is_selected_only_for_the_definition() -> None:
    assert stored_zone_reads(_sources()) == {
        (DEFINITION, "read"): 1,
        # 삭제된 계좌의 시장과 하루의 재료
        (ACCOUNTS, "initialize"): 1,
    }


def test_the_summaries_read_the_time_only_through_the_day() -> None:
    source = _sources()[TOTALS]
    assert bare_times(source) == []
    assert source.count("{_DAY}") == 8


def test_the_tracker_is_made_once_with_the_day_of_the_account_service() -> None:
    assert made_with(_sources(), "OrderTracker") == {
        ("main.py", "_init_trading"): [
            "db",
            "outbox",
            "day_zone",
            "refunded",
            "may_revive",
        ]
    }


def test_two_places_make_the_submitted_event_and_the_clock_dates_it() -> None:
    """시각을 넘기지 않으므로 늘 시간대가 있는 시각이다. 뒤의 것은 추적한 뒤에 낸다."""
    made = made_with(_sources(), "OrderSubmittedEvent")
    assert set(made) == {
        ("gateway/gateway.py", "_on_order_approved"),
        (UNANSWERED, "_tell_attached"),
    }
    for given in made.values():
        assert not {"timestamp", None, "*"} & set(given)


def test_the_day_is_the_last_field_of_the_adapter_config() -> None:
    """``broker_config`` 의 같은 이름의 칸이 덮지 못한다."""
    fields = adapter_config(_sources())
    assert fields[-2:] == ["**account.broker_config", "day_zone"]
    assert "timezone" not in fields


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
    del sources[KIS]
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
        (DEFINITION, "market_zone(preset.timezone)", "account_zone(stored)"),
        (
            DEFINITION,
            'day_zone_of(row["broker_type"], row["timezone"])',
            'account_zone(row["timezone"])',
        ),
        (TOTALS, "zone = zones.of(account_id)", "zone = account_zone('Asia/Seoul')"),
        (TRADES, "zones.of(known)", "account_zone(known)"),
        (f"{CLI}treasury.py", "zones.of(t.account_id)", "UTC"),
        ("ipc/registry.py", OF_SERVER, "day_zone(None)"),
        (
            "main.py",
            "day_zone=s.account_service.day_zone",
            "day_zone=lambda _: account_zone(s.timezone)",
        ),
        ("main.py", "        day_zone=s.account_service.day_zone,\n", ""),
        (
            ACCOUNTS,
            '"day_zone": day_zone(account)',
            '"day_zone": account_zone(account.timezone)',
        ),
        (
            ACCOUNTS,
            "return day_zone_of(place.broker_type, place.timezone)",
            "return account_zone(place.timezone)",
        ),
        (POLLER, ASKED, "account_zone('Asia/Seoul')"),
        (POLLER, "business_date(started, zone)", "business_date(started, UTC)"),
        (TRACKER, "self._day_zone = day_zone", "self._day_zone = lambda _: UTC"),
        (FAKE, "order.created_at, self._day_zone", "order.created_at, UTC"),
    ],
)
def test_control_another_origin_of_the_zone_is_found(
    name: str, old: str, new: str
) -> None:
    sources = _sources()
    assert old in sources[name]
    sources[name] = sources[name].replace(old, new, 1)
    assert zone_origins(sources) != ORIGINS


def _changed(name: str, old: str, new: str) -> dict[str, str]:
    sources = _sources()
    assert old in sources[name]
    sources[name] = sources[name].replace(old, new, 1)
    return sources


def test_control_another_caller_of_the_definition_is_found() -> None:
    sources = _sources()
    sources["new.py"] = "def f(row):\n    return day_zone_of(row['a'], row['b'])\n"
    assert callers(sources, "new.py", "day_zone_of") == {"f": 1}
    assert zone_origins(sources) != ORIGINS


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT account_id, timezone FROM accounts",
        "SELECT a.timezone\\nFROM accounts a WHERE a.account_id = ?",
    ],
)
def test_control_another_read_of_the_stored_timezone_is_found(sql: str) -> None:
    sources = {"new.py": f'def f(db):\n    return db.fetch_all("{sql}")\n'}
    assert stored_zone_reads(sources) == {("new.py", "f"): 1}


def test_control_a_summary_that_reads_the_time_is_found() -> None:
    old = "date({_DAY}, 'weekday 0') AS week_end"
    source = _changed(TOTALS, old, "date(t.timestamp) AS week_end")[TOTALS]
    assert len(bare_times(source)) == 1


def test_control_the_korean_date_of_a_submit_is_found() -> None:
    sources = _changed(
        TRACKER, "return business_date(moment, self", "return (moment, self"
    )
    sources[TRACKER] += "\n\ndef f(e):\n    return business_date_kst(e.timestamp)\n"
    assert set(day_sites(sources) - _allowed()) == {(TRACKER, "f", BUSINESS)}
    assert callers(sources, TRACKER, "business_date") == {
        "_submitted_date": 1,
        "is_past_day": 1,
    }
    assert callers(sources, TRACKER, "business_date_kst") == {"f": 1}


def test_control_the_rows_that_read_another_zone_are_found() -> None:
    """체결의 반영과 스톱지정가의 감시가 함께 쓰는 행의 날짜의 시간대만 바꾼다."""
    old = '_normalize_history_date(item.get("timestamp"), zone)'
    for new in (old.replace("zone", "UTC"), old.replace(", zone", "")):
        assert set(ORIGINS - zone_origins(_changed(ROWS, old, new))) == {
            (ROWS, "read_rows", "_normalize_history_date <- zone")
        }


def test_control_the_order_of_the_adapter_config_is_found() -> None:
    line = '            "day_zone": day_zone(account),\n'
    spread = "            **account.broker_config,\n"
    sources = _changed(ACCOUNTS, spread + line, line + spread)
    assert adapter_config(sources)[-1] == "**account.broker_config"
    assert zone_origins(sources) == ORIGINS


def test_control_another_tracker_or_a_dated_event_is_found() -> None:
    sources = _sources()
    sources["new.py"] = (
        "def f(db, t):\n    OrderSubmittedEvent(timestamp=t)\n"
        "    return OrderTracker(db)\n"
    )
    assert made_with(sources, "OrderTracker")["new.py", "f"] == ["*"]
    assert made_with(sources, "OrderSubmittedEvent")["new.py", "f"] == ["timestamp"]


def test_control_a_new_caller_of_the_day_is_found() -> None:
    sources = _sources()
    sources["new.py"] = (
        "def f(a, m):\n    return local_date(m, account_zone(a.timezone))"
    )
    assert set(zone_origins(sources) - ORIGINS) == {
        ("new.py", "f", "local_date <- account_zone(a.timezone)"),
        ("new.py", "f", "account_zone(a.timezone)"),
    }
