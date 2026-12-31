"""국내의 값으로 대신하는 자리를 까닭과 함께 닫힌 목록으로 잠근다 (#3953).

``src/ante`` 의 AST에서 글자가 꼭 ``KRX``, ``KRW``, ``Asia/Seoul`` 인 상수를 세어
``SITES`` 와 견준다. 목록에 없는 자리도, 쓰이지 않는 행도, 수가 다른 행도 실패다.
없는 계좌의 정의를 부르는 자리, 거래소를 가진 이벤트를 만드는 자리, 계좌의 행을 지우는
문장, 국내의 날짜 함수를 부르는 자리도 잠근다.

보지 않는 것: 이어 붙여 만든 글, 다른 모듈의 상수를 거친 값, 보통 문자열의 SQL의
``DEFAULT``(제품의 ``INSERT`` 가 칸을 적는 것은 ``test_account_pairing_sites`` 와
``test_trade_market_sites`` 가 잠근다).
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

from ante.broker.kis import KISDomesticAdapter
from ante.broker.kis_overseas import KISOverseasAdapter

_SRC = Path(__file__).resolve().parents[3] / "src" / "ante"
DOMESTIC = {"KRX", "KRW", "Asia/Seoul"}
SEOUL = "Asia/Seoul"

type Site = tuple[str, str, str]

SITES: dict[str, dict[Site, int]] = {
    "정의: 국내의 타입의 프리셋, 원화의 글, 종목의 꼴, 거래소의 어휘": {
        ("account/presets.py", "", "KRX"): 1,
        ("account/presets.py", "", "KRW"): 3,
        ("account/presets.py", "", SEOUL): 3,
        ("core/exchange.py", "", "KRX"): 1,
        ("core/exchange.py", "bar_exchange", "KRX"): 1,
        ("core/market_data_vocab.py", "", "KRX"): 1,
        ("core/market_data_vocab.py", "is_krx_symbol", "KRX"): 1,
        ("core/money.py", "money", "KRW"): 1,
        ("core/money.py", "plain_money", "KRW"): 1,
        ("core/time.py", "market_zone", SEOUL): 1,
    },
    "견주기만 한다": {
        (
            "approval/auto_approve.py",
            "AutoApproveEvaluator._should_auto_approve_budget_change",
            "KRW",
        ): 1,
        ("backtest/service.py", "BacktestService._validate_symbols_vocab", "KRX"): 1,
        ("cli/commands/instrument.py", "_refuse_shape", "KRX"): 1,
        ("cli/formatter.py", "currency_table_lines", "KRW"): 1,
        ("data/collector.py", "DataCollector._is_valid_ingress", "KRX"): 1,
        ("feed/injector.py", "FeedInjector._check_symbol", "KRX"): 1,
        ("rule/engine.py", "RuleEngine._on_order_request", "KRX"): 1,
        ("treasury/treasury.py", "Treasury._apply_budget_diff", "KRW"): 1,
    },
    "계좌의 행이 없는 옛 거래. 계좌의 행은 지워지지 않는다": {
        ("account/presets.py", "account_market", "KRX"): 1,
        ("account/presets.py", "account_market", "KRW"): 1,
        ("account/timezone.py", "day_zone", SEOUL): 1,
    },
    "그 칸이 생기기 전의 행": {
        ("broker/fill_scheduler.py", "FillReconcileScheduler._symbol_label", "KRX"): 1,
        (
            "broker/fill_scheduler.py",
            "FillReconcileScheduler._emit_late_ccld_alert",
            "KRX",
        ): 1,
        ("trade/fill_applier.py", "FillApplier._apply_locked", "KRX"): 1,
        ("trade/fill_applier.py", "FillApplier._build_payload", "KRX"): 1,
        ("trade/fill_applier.py", "FillApplier._publish_filled", "KRX"): 1,
        ("trade/performance.py", "PerformanceTracker._row_to_record", "KRX"): 1,
        ("trade/performance.py", "PerformanceTracker._row_to_record", "KRW"): 1,
        ("trade/recorder.py", "TradeRecorder._row_to_record", "KRX"): 1,
        ("trade/recorder.py", "TradeRecorder._row_to_record", "KRW"): 1,
    },
    "생성자와 모델의 기본값. 제품의 배선은 값을 넘긴다": {
        ("account/models.py", "Account", SEOUL): 1,
        ("broker/base.py", "BrokerAdapter.__init__", "KRX"): 1,
        ("broker/base.py", "BrokerAdapter.__init__", "KRW"): 1,
        ("broker/mock.py", "MockBrokerAdapter.__init__", "KRX"): 1,
        ("broker/mock.py", "MockBrokerAdapter.__init__", SEOUL): 1,
        ("broker/test.py", "TestBrokerAdapter.__init__", "KRW"): 1,
        ("rule/base.py", "RuleContext", "KRX"): 1,
        ("rule/base.py", "RuleContext", "KRW"): 1,
        ("rule/base.py", "RuleContext", SEOUL): 1,
        ("rule/global_rules.py", "TradingHoursRule.__init__", SEOUL): 1,
        ("rule/global_rules.py", "TradingHoursRule.validate_config", SEOUL): 1,
        ("trade/daily_report.py", "DailyReportScheduler.__init__", "KRW"): 1,
        ("trade/models.py", "TradeRecord", "KRX"): 1,
        ("trade/models.py", "TradeRecord", "KRW"): 1,
        ("trade/models.py", "PositionSnapshot", "KRX"): 1,
        ("trade/models.py", "DailySummary", "KRW"): 1,
        ("trade/models.py", "WeeklySummary", "KRW"): 1,
        ("trade/models.py", "MonthlySummary", "KRW"): 1,
        ("treasury/treasury.py", "Treasury.__init__", "KRW"): 1,
    },
    "이벤트의 기본값. 제품이 만드는 자리는 모두 넘긴다": {
        ("eventbus/events.py", f"{name}Event", "KRX"): 1
        for name in (
            "OrderRequest",
            "OrderValidated",
            "OrderRejected",
            "OrderApproved",
            "OrderSubmitted",
            "OrderFilled",
            "OrderCancelled",
            "OrderModifyExecuted",
            "OrderFailed",
            "OrderUpdate",
            "ExternalSignal",
        )
    },
    "이벤트에 그 칸이 없을 때. 주문 요청의 이벤트에는 늘 있다": {
        ("rule/engine.py", "_build_safe_rejected_event", "KRX"): 1,
    },
    "제품의 배선은 늘 계좌 서비스를 넘긴다": {
        ("bot/context_factory.py", "StrategyContextFactory._bar_exchange", "KRX"): 1,
    },
    "취소와 정정의 결과. 실전의 길이고 해외의 실전은 잠겨 있다(5B가 닫는다)": {
        ("gateway/gateway.py", "APIGateway._on_order_cancel", "KRX"): 2,
        ("gateway/gateway.py", "APIGateway._on_order_modify", "KRX"): 1,
    },
    "어댑터가 자기 시장을 답한다": {
        ("broker/base.py", "BrokerAdapter.get_instruments", "KRX"): 1,
        ("broker/kis.py", "", "KRX"): 1,
        ("broker/kis.py", "KISBaseAdapter.get_instruments", "KRX"): 1,
        ("broker/kis.py", "KISDomesticAdapter.__init__", "KRX"): 1,
        ("broker/kis.py", "KISDomesticAdapter.__init__", "KRW"): 1,
        ("broker/kis.py", "KISDomesticAdapter.get_instruments", "KRX"): 1,
        ("broker/mock.py", "MockBrokerAdapter.get_instruments", "KRX"): 1,
        ("broker/test.py", "TestBrokerAdapter.get_instruments", "KRX"): 1,
    },
    "사용자가 보는 기본값": {
        ("backtest/config.py", "BacktestConfig", "KRX"): 1,
        ("backtest/data_provider.py", "BacktestDataProvider.__init__", "KRX"): 1,
        ("backtest/executor.py", "BacktestExecutor.__init__", "KRX"): 1,
        ("backtest/result.py", "BacktestTrade", "KRX"): 1,
        ("backtest/service.py", "BacktestService._validate_config", "KRX"): 2,
        ("bot/manager.py", "BotManager._create_bot", "KRX"): 1,
        ("bot/manager.py", "BotManager._prepare_strategy", "KRX"): 1,
        ("cli/commands/backtest.py", "run", "KRX"): 1,
        ("cli/commands/feed.py", "feed_inject", "KRX"): 1,
        ("cli/commands/instrument.py", "", "KRX"): 1,
        ("cli/commands/instrument.py", "instrument_list", "KRX"): 1,
        ("cli/commands/instrument.py", "sync", "KRX"): 1,
        ("strategy/base.py", "StrategyMeta.__init__", "KRX"): 1,
    },
    "사람에게 보이는 시각": {
        ("config/defaults.py", "", SEOUL): 1,
        ("core/log/handlers.py", "_get_kst", SEOUL): 1,
    },
    "국내의 봉과 종목만 보거나 모으는 자리": {
        ("cli/commands/data.py", "data_list._enrich", "KRX"): 1,
        ("data/collector.py", "DataCollector.__init__", "KRX"): 1,
        ("data/store.py", "migrate_parquet_paths", "KRX"): 3,
        **{
            ("data/store.py", f"ParquetStore.{name}", "KRX"): 1
            for name in (
                "_resolve_path",
                "resolve_path",
                "read",
                "write",
                "append",
                "list_symbols",
                "get_date_range",
                "get_row_count",
                "validate",
                "delete_file",
            )
        },
        ("feed/injector.py", "FeedInjector.inject_csv", "KRX"): 1,
        ("feed/injector.py", "FeedInjector.inject_dataframe", "KRX"): 1,
        (
            "feed/pipeline/data_go_kr_collector.py",
            "DataGoKrCollector._store_instruments",
            "KRX",
        ): 1,
        (
            "feed/pipeline/data_go_kr_collector.py",
            "DataGoKrCollector._merge_instruments",
            "KRX",
        ): 2,
    },
    "응답에 통화가 없을 때. 같은 버전의 서버와 자금은 늘 싣는다": {
        # 국내 어댑터와 가짜 증권사의 잔고의 응답은 통화를 싣지 않는다. 그 응답은
        # 원화다. 해외 어댑터는 늘 싣는다(``test_overseas_adapter_sites`` 가 잠근다)
        ("cli/commands/broker.py", "balance", "KRW"): 1,
        ("cli/commands/treasury.py", "set_balance", "KRW"): 1,
        ("cli/commands/treasury.py", "allocate", "KRW"): 1,
        ("cli/commands/treasury.py", "deallocate", "KRW"): 1,
        (
            "notification/telegram_receiver.py",
            "TelegramCommandReceiver._render_account_balance",
            "KRW",
        ): 1,
    },
    "자금의 행이 하나도 없을 때": {
        ("cli/commands/treasury.py", "snapshot", "KRW"): 1,
        (
            "cli/commands/treasury.py",
            "portfolio_value._run_value._collect_values",
            "KRW",
        ): 1,
    },
}

NOBODY: dict[Site, int] = {
    ("account/timezone.py", "StoredDayZones.of", "day_zone(None)"): 1,
    ("cli/commands/treasury.py", "_latest_today", "day_zone(None)"): 1,
    ("trade/recorder.py", "_day_conditions", "day_zone(None)"): 1,
    ("trade/order_tracker.py", "OrderTracker.__init__", "day_zone(None)"): 1,
    ("trade/fill_applier.py", "FillApplier.__init__", "account_market(None)"): 1,
    ("trade/recorder.py", "TradeRecorder.__init__", "account_market(None)"): 1,
}
"없는 계좌의 정의를 부르는 자리. 앞의 셋은 옛 거래, 뒤의 셋은 생성자의 기본값이다."


def _sources() -> dict[str, str]:
    return {
        path.relative_to(_SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(_SRC.rglob("*.py"))
    }


def _scoped(source: str) -> Iterator[tuple[str, ast.AST]]:
    """마디마다 그것을 감싼 정의의 이름. 기본값과 장식은 그 정의의 것이다."""

    def walk(node: ast.AST, scope: tuple[str, ...]) -> Iterator[tuple[str, ast.AST]]:
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                inner = (*scope, child.name)
            yield ".".join(scope), child
            yield from walk(child, inner)

    return walk(ast.parse(source), ())


def _literals(sources: dict[str, str]) -> Counter[Site]:
    return Counter(
        (name, scope, node.value)
        for name, source in sources.items()
        for scope, node in _scoped(source)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value in DOMESTIC
    )


def _nobody(sources: dict[str, str]) -> Counter[Site]:
    return Counter(
        (name, scope, ast.unparse(node))
        for name, source in sources.items()
        for scope, node in _scoped(source)
        if isinstance(node, ast.Call)
        and ast.unparse(node) in ("day_zone(None)", "account_market(None)")
    )


def _events(sources: dict[str, str]) -> set[str]:
    """``exchange`` 의 칸을 가진 이벤트."""
    return {
        kind.name
        for kind in ast.parse(sources["eventbus/events.py"]).body
        if isinstance(kind, ast.ClassDef)
        and any(
            isinstance(field, ast.AnnAssign) and ast.unparse(field.target) == "exchange"
            for field in kind.body
        )
    }


def _made(sources: dict[str, str]) -> list[tuple[str, str, bool]]:
    """그 이벤트를 만드는 자리마다 (파일, 이벤트, 거래소를 넘기는가)."""
    events = _events(sources)
    return [
        (name, kind, any(k.arg == "exchange" for k in node.keywords))
        for name, source in sources.items()
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and (kind := ast.unparse(node.func).rpartition(".")[2]) in events
    ]


def _silent(sources: dict[str, str]) -> list[tuple[str, str]]:
    return [(name, kind) for name, kind, given in _made(sources) if not given]


PAYLOAD = [("trade/fill_outbox.py", "OrderFilledEvent")]
"발행 대기의 내용을 그대로 편다. 그 내용에는 거래소의 칸이 늘 있다."


def _removed(sources: dict[str, str]) -> list[str]:
    said = r"(?i)\b(delete\s+from|drop\s+table(\s+if\s+exists)?)\s+accounts\b"
    return [name for name, source in sources.items() if re.search(said, source)]


def _korean_dates(sources: dict[str, str]) -> set[tuple[str, str]]:
    return {
        (name, scope.partition(".")[0])
        for name, source in sources.items()
        for scope, node in _scoped(source)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).rpartition(".")[2] == "business_date_kst"
    }


def _changed(name: str, old: str, new: str) -> dict[str, str]:
    """실제 소스에서 한 곳만 바꾼 사본."""
    sources = _sources()
    assert sources[name].count(old) == 1, (name, old)
    return {**sources, name: sources[name].replace(old, new)}


def _listed() -> Counter[Site]:
    return sum((Counter(rows) for rows in SITES.values()), Counter())


def _pauses(sources: dict[str, str]) -> list[str]:
    """보고의 스케줄러가 있는지 본 뒤 목록에 적기까지의 기다림."""
    [function] = [
        node
        for node in ast.walk(ast.parse(sources["main.py"]))
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_start_daily_report"
    ]
    nodes = [node for node in ast.walk(function) if hasattr(node, "lineno")]
    held = "s.daily_report_schedulers"
    [seen] = [
        node.lineno
        for node in nodes
        if isinstance(node, ast.Compare) and ast.unparse(node).endswith(f" in {held}")
    ]
    [written] = [
        node.end_lineno
        for node in nodes
        if isinstance(node, ast.Assign)
        and ast.unparse(node.targets[0]).startswith(f"{held}[")
    ]
    waits = ast.Await | ast.AsyncFor | ast.AsyncWith
    return [
        ast.unparse(node)
        for node in nodes
        if isinstance(node, waits) and seen <= node.lineno <= (written or 0)
    ]


def test_nothing_waits_between_the_look_and_the_note_of_a_report() -> None:
    assert _pauses(_sources()) == []


def test_every_domestic_value_is_listed_with_its_reason() -> None:
    assert _literals(_sources()) == _listed()
    assert sum(map(len, SITES.values())) == len(_listed()), "두 까닭에 든 자리"


def test_the_zone_data_comes_with_the_install() -> None:
    """꾸러미가 없는 자리에서도 건너뛰지 않고 의존성을 본다."""
    text = (_SRC.parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    needed = tomllib.loads(text)["project"]["dependencies"]
    assert [one for one in needed if re.match(r"tzdata\b", one)] == ["tzdata"]


def test_nobody_is_korean_only_at_the_listed_places() -> None:
    assert _nobody(_sources()) == NOBODY


def test_every_event_is_given_the_exchange() -> None:
    sources = _sources()
    assert len(_events(sources)) == 11
    assert len(_made(sources)) == 27
    assert _silent(sources) == PAYLOAD
    assert sources["trade/fill_applier.py"].count('"exchange": ') == 2


def test_the_row_of_an_account_is_never_removed() -> None:
    assert _removed(_sources()) == []


def test_the_korean_date_belongs_to_the_domestic_adapter() -> None:
    assert _korean_dates(_sources()) == {("broker/kis.py", KISDomesticAdapter.__name__)}


def test_the_overseas_adapter_takes_no_stop_limit() -> None:
    assert "stop_limit" in KISDomesticAdapter.accepted_order_types({"is_paper": False})
    for paper in (True, False):
        kinds = KISOverseasAdapter.accepted_order_types({"is_paper": paper})
        assert "stop_limit" not in kinds


def test_the_product_gives_the_account_service_to_every_reader() -> None:
    """종목명과 봉의 거래소를 정하는 부품은 계좌 서비스와 함께만 만들어진다."""
    readers = {
        "PositionReconciler": 3,
        "TelegramCommandReceiver": 1,
        "StrategyContextFactory": 1,
    }
    found = Counter(
        (kind, any(k.arg == "account_service" for k in node.keywords))
        for source in _sources().values()
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and (kind := ast.unparse(node.func).rpartition(".")[2]) in readers
    )
    assert found == {(kind, True): count for kind, count in readers.items()}


# ── 대조군: 실제 소스를 한 곳 바꾼 사본 ──


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        (
            "trade/market.py",
            "        return UNKNOWN_MARKET\n",
            '        return Market("KRX", "KRW")\n',
        ),
        (
            "instrument/service.py",
            "def get_name(self, symbol: str, exchange: str)",
            'def get_name(self, symbol: str, exchange: str = "KRX")',
        ),
        (
            "bot/context_factory.py",
            "UNKNOWN_MARKET.exchange\n",
            '"KRX"\n',
        ),
    ],
)
def test_control_a_new_default_is_found(name: str, old: str, new: str) -> None:
    assert _literals(_changed(name, old, new)) != _listed()


def test_control_a_new_answer_for_nobody_is_found() -> None:
    old = "        place = self._facts(account_id)\n        return day_zone_of("
    new = "        day_zone(None)\n" + old
    assert _nobody(_changed("account/service.py", old, new)) != NOBODY


def test_control_a_silent_event_is_found() -> None:
    changed = _changed(
        "bot/signal_channel.py", "            exchange=self._bot.exchange,\n", ""
    )
    assert _silent(changed) == [
        ("bot/signal_channel.py", "ExternalSignalEvent"),
        *PAYLOAD,
    ]


def test_control_a_wait_before_the_note_of_a_report_is_found() -> None:
    old = "    currency = account_market(account).currency\n    treasury = None\n"
    changed = _changed("main.py", old, "    await asyncio.sleep(0)\n" + old)
    assert _pauses(changed) == ["await asyncio.sleep(0)"]


def test_control_a_removed_account_is_found() -> None:
    changed = _changed(
        "account/service.py",
        "        self._remember(account)\n        self._accounts.pop",
        '        await self._db.execute("DELETE FROM accounts")\n'
        "        self._accounts.pop",
    )
    assert _removed(changed) == ["account/service.py"]


def test_control_another_caller_of_the_korean_date_is_found() -> None:
    changed = _changed(
        "trade/order_tracker.py",
        "            return business_date(moment, UTC)\n",
        "            return business_date_kst(moment)\n",
    )
    assert ("trade/order_tracker.py", "OrderTracker") in _korean_dates(changed)
