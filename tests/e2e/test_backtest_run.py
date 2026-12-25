"""데몬이 떠 있는 동안 백테스트를 돌리고 그 이력을 읽는다 (#3800).

일봉 몇 줄을 넣고 종목을 준다. 데이터가 0행이면 백테스트가 도는 것에 뜻이 없다.
백테스트는 전략의 거래소가 아니라 ``--exchange``(기본값 ``KRX``)의 데이터를 읽고,
``feed inject``도 ``KRX``에 쓴다. 그래서 거래소가 ``TEST``인 전략을 그대로 쓴다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.e2e.harness import DaemonHarness
from tests.e2e.test_bot_lifecycle_overlap import assert_outcome, assert_outcome_rejects

STRATEGY_PATH = Path(__file__).resolve().parent / "strategies" / "market_buy.py"
STRATEGY_NAME = "e2e_market_buy"
SYMBOL = "000001"
BARS = """date,open,high,low,close,volume
2026-01-05,10000,10100,9900,10000,1000
2026-01-06,10000,10300,9950,10200,1100
2026-01-07,10200,10400,10100,10300,1200
"""
ROWS = 3
RUN_SECONDS = 60.0
UPDATE_CHECKER_MODULE = "ante.update.checker"


def _finish(daemon: DaemonHarness) -> None:
    assert daemon.stop() == 0
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []


def test_a_backtest_runs_beside_a_live_daemon(daemon: DaemonHarness) -> None:
    """백테스트가 넣은 데이터로 거래를 내고 이력에 남는다. 데몬의 거래에는 섞이지
    않는다."""
    daemon.init()
    daemon.start()
    bars = daemon.root / "bars.csv"
    bars.write_text(BARS, encoding="utf-8")
    injected = daemon.cli("feed", "inject", str(bars), "--symbol", SYMBOL)
    running = daemon.spawn_cli(
        "backtest",
        "run",
        str(STRATEGY_PATH),
        "--start",
        "2026-01-01",
        "--end",
        "2026-01-31",
        "--symbols",
        SYMBOL,
    )
    result = running.result(timeout=RUN_SECONDS).payload["data"]
    history = daemon.cli("backtest", "history", STRATEGY_NAME)["data"]["runs"]
    seen: dict[str, Any] = {
        "injected rows": injected["rows"],
        "read rows": [(d["symbol"], d["row_count"]) for d in result["datasets"]],
        "trades": result["total_trades"],
        "history": [(run["run_id"], run["total_trades"]) for run in history],
        "daemon trades": daemon.cli("trade", "list")["data"]["trades"],
    }
    expected = {
        "injected rows": ROWS,
        "read rows": [(SYMBOL, ROWS)],
        "trades": 1,
        "history": [(result["run_id"], 1)],
        "daemon trades": [],
    }
    assert_outcome(seen, expected)
    assert_outcome_rejects(
        seen,
        expected,
        {
            "injected rows": 0,
            "read rows": [(SYMBOL, 0)],
            "trades": 0,
            "history": [],
            "daemon trades": [{}],
        },
    )
    _finish(daemon)
