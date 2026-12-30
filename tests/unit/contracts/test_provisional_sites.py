"""보유를 읽는 자리마다 잠정인가 장부인가를 잠근다 (#3945 S2, 스펙 trade/03-07).

- 잠정 보유를 읽는 자리는 전략의 보기와 매도의 실현 손익과 그 옮김과 대사뿐이다.
- 보유를 읽는 함수를 부르는 자리는 아래의 표가 전부이고, 스펙의 표의 한 줄에 든다. 새
  자리는 어느 줄인지 정해야 초록이다.
- 체결을 옮기는 자리는 하나이고, 체결의 트랜잭션의 뒤다.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)
from tests.unit.contracts.test_rested_sites import READS, ROUND, called

SPEC = Path(__file__).parents[3] / "docs/specs/trade/03-07-position-reconciler.md"
TITLE = "## 쉬는 동안의 잠정 보유 (#3945)"
STRATEGY, PNL, RULE = "전략", "매도의 실현 손익", "규칙 엔진"
SHOWN, MONEY, BOOKS = "`ante bot positions`", "자금의 동기화", "대사, 보정"
PASS, MARKET, REPLAY = "넘겨주기만 한다", "증권사에 묻는다", "백테스트의 것이다"
SERVICE, APPLIER = "trade/service.py", "trade/fill_applier.py"
TREASURY, REGISTRY = "treasury/treasury.py", "ipc/registry.py"
FALLBACK = (
    "broker/fill_scheduler.py",
    "FillReconcileScheduler._apply_position_fallback",
)
SYNC = (TREASURY, "Treasury._do_sync")
VIEW, SOLD, MOVED = READS
READERS: dict[str, dict[_Site, str]] = {
    "get_positions": {
        ("backtest/context.py", "BacktestStrategyContext.get_positions"): REPLAY,
        ("backtest/executor.py", "BacktestExecutor.run"): REPLAY,
        ("bot/bot.py", "Bot._supervised_step"): STRATEGY,
        ("bot/info.py", "enrich_bot_info"): SHOWN,
        ("bot/signal_channel.py", "SignalChannel._handle_query"): STRATEGY,
        FALLBACK: MARKET,
        ("broker/mock.py", "MockBrokerAdapter.get_account_positions"): MARKET,
        ("broker/test.py", "TestBrokerAdapter.get_account_positions"): MARKET,
        ("cli/commands/bot.py", "bot_positions._run_positions_fallback"): SHOWN,
        ("cli/commands/broker.py", "positions._run_positions"): MARKET,
        ("gateway/gateway.py", "APIGateway.get_positions"): MARKET,
        (REGISTRY, "_handle_bot_positions"): SHOWN,
        (REGISTRY, "_handle_broker_positions"): MARKET,
        (
            "notification/telegram_receiver.py",
            "TelegramCommandReceiver._cmd_stop",
        ): STRATEGY,
        ("report/feedback.py", "PerformanceFeedback.get_bot_performance"): SHOWN,
        ("rule/engine.py", "RuleEngine._check_unrecovered_buy_guard"): RULE,
        ("rule/engine.py", "RuleEngine._query_order_symbol_position"): RULE,
        ("strategy/context.py", "StrategyContext.get_positions"): STRATEGY,
        ROUND: BOOKS,
        (SERVICE, "TradeService.get_positions"): PASS,
        (SERVICE, "TradeService.get_summary"): SHOWN,
        SYNC: MARKET,
    },
    "get_positions_sync": {
        ("approval/handlers.py", "_validate_bot_delete"): MONEY,
        VIEW: STRATEGY,
    },
    "get_all_positions": {
        FALLBACK: BOOKS,
        ("cli/commands/broker.py", "reconcile._run_reconcile"): BOOKS,
        ("trade/daily_report.py", "DailyReportScheduler.run_once"): SHOWN,
        (ROUND[0], "PositionReconciler.compute_account_diff"): BOOKS,
        (SERVICE, "TradeService.get_all_positions"): PASS,
        SYNC: MONEY,
        (TREASURY, "Treasury._do_sync_virtual"): MONEY,
    },
    "get_current": {
        (APPLIER, "FillApplier._record_direct"): MONEY,
        ("trade/recorder.py", "TradeRecorder._on_filled"): SHOWN,
        (SERVICE, "TradeService.correct_position"): BOOKS,
    },
    "held_symbols_sync": {(TREASURY, "Treasury._external_eval_now"): MONEY},
    "on_trade": {SOLD: PNL, (APPLIER, "FillApplier._record_direct"): MONEY},
}
"보유를 읽는 함수마다 부르는 자리와, 그 자리가 드는 스펙의 표의 줄(의 첫 말)."
OUTSIDE = {PASS, MARKET, REPLAY}
"장부의 보유를 읽는 것이 아니어서 스펙의 표에 없는 까닭."
APART = ("broker/unfit_fills.py", "broker/fill_scheduler.py")
"이름이 같은 다른 것(보류된 체결과 주문)을 쓰는 파일."
HOLDERS = {
    VIEW,
    SOLD,
    MOVED,
    ROUND,
    (ROUND[0], "PositionReconciler._provisional"),
    ("trade/order_tracker.py", "OrderTracker.rest"),
    ("trade/order_tracker.py", "OrderTracker.renew"),
}


def rows() -> list[tuple[str, str]]:
    """스펙의 표의 줄마다의 읽는 쪽과, 쉬는 동안 읽는 것."""
    text = SPEC.read_text(encoding="utf-8").split(TITLE)[1].split("\n## ")[0]
    table = text.split("| 보유를 읽는 쪽 | 쉬는 동안 |\n")[1].split("\n\n")[0]
    lines = [line.strip("| ").split(" | ") for line in table.splitlines()[1:]]
    found = [(who, what) for who, what in lines]
    assert len(found) == 6
    return found


def test_every_reader_has_a_row_of_the_table() -> None:
    sources = _sources()
    for name, sites in READERS.items():
        assert set(called(sources, name)) == set(sites), name
    used = {row for sites in READERS.values() for row in sites.values()} - OUTSIDE
    named = [who for who, _ in rows()]
    assert {who for who in named for row in used if who.startswith(row)} == set(named)
    assert len(used) == len(named)


def test_only_the_strategy_and_the_realized_result_read_the_provisional() -> None:
    found = {who: what.startswith("잠정") for who, what in rows()}
    assert [who for who, is_ in found.items() if is_] == [
        who for who in found if who.startswith((STRATEGY, PNL))
    ]


def holders(sources: _Sources) -> set[_Site]:
    """표지의 잠정 보유의 칸을 읽거나 적는 자리."""
    return {
        site
        for site, node in _nodes(sources)
        if site[0] not in APART
        and isinstance(node, ast.Attribute)
        and node.attr == "held"
        and "outbox" not in ast.unparse(node.value)
    }


def test_the_provisional_is_touched_only_in_the_listed_places() -> None:
    assert holders(_sources()) == HOLDERS
    line = '        held_qty = position["quantity"]\n'.replace("        ", " " * 12)
    more = _changed("trade/position.py", line, line + " " * 12 + "_ = record.held\n")
    assert holders(more) != HOLDERS


def after_the_commit(sources: _Sources) -> bool:
    """체결을 잠정 보유로 옮기는 한 자리가 트랜잭션을 연 문장의 뒤인가."""
    if called(sources, "mirror_rested") != [SOLD]:
        return False
    [found] = [
        node
        for site, node in _nodes({APPLIER: sources[APPLIER]})
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_apply_locked"
    ]
    text = [ast.unparse(s) for s in found.body]
    [opened] = [i for i, s in enumerate(text) if "self._db.transaction()" in s]
    moved = [i for i, s in enumerate(text) if "mirror_rested" in s]
    return moved == [i for i in moved if i > opened] and len(moved) == 1


def test_a_fill_is_moved_once_and_after_the_commit() -> None:
    assert after_the_commit(_sources())
    line = "        self._tracker.mirror_rested(trade)\n"
    put = " " * 16 + "await self._save_trade(trade)\n"
    gone = _changed(APPLIER, line, "")
    assert not after_the_commit(gone)
    early = gone[APPLIER].replace(put, put + " " * 8 + line)
    assert not after_the_commit({**gone, APPLIER: early})


def test_the_live_view_of_a_bot_reads_the_tracker() -> None:
    [made] = [
        ast.unparse(node)
        for site, node in _nodes(_sources())
        if site[0] == "bot/context_factory.py"
        and isinstance(node, ast.Call)
        and ast.unparse(node.func) == "LivePortfolioView"
    ]
    assert "order_tracker=self._order_tracker" in made
