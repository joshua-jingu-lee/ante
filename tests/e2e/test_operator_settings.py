"""회수한 예산, 바꾼 규칙과 설정, 보관한 전략이 도는 데몬에 곧바로 닿는다 (#3800).

예산과 규칙의 효과는 봇이 시작하자마자 내는 주문 하나의 결과로 본다. 기대의 근거는
스펙 treasury 03, rule-engine 09, config 01이다. 회수의 뒤에 오는 상태 변경은 결과를
값으로 받아 끝에서 한 번에 단언한다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.e2e.harness import DaemonHarness, wait_until
from tests.e2e.test_bot_lifecycle_overlap import assert_outcome, assert_outcome_rejects

STRATEGIES_DIR = Path(__file__).resolve().parent / "strategies"
BOT_ID = "e2e-settings"
ORDER_PRICE = 10_000
BALANCE = 1_000_000
LEFT = ORDER_PRICE // 2
RECLAIMED = BALANCE - LEFT
ORDER_SECONDS = 20.0
LOG_SECONDS = 5.0
NO_BUDGET = "insufficient_budget"
OVER_LIMIT = "Position size would exceed limit"
NO_ORDER = "no order"
UPDATE_CHECKER_MODULE = "ante.update.checker"


def _create_bot(daemon: DaemonHarness, strategy_id: str) -> None:
    daemon.cli(
        "bot",
        "create",
        "--name",
        "e2e settings",
        "--strategy",
        strategy_id,
        "--account",
        "test",
        "--interval",
        "10",
        "--id",
        BOT_ID,
    )


def _submit(daemon: DaemonHarness, name: str) -> str:
    submitted = daemon.cli("strategy", "submit", str(STRATEGIES_DIR / name))
    return str(submitted["data"]["strategy_id"])


def _budget(daemon: DaemonHarness, command: str, amount: int) -> str:
    return daemon.outcome("treasury", command, BOT_ID, str(amount), "--account", "test")


def _funds(daemon: DaemonHarness) -> tuple[float, float]:
    """(봇의 할당액, 계좌의 미배정)."""
    budgets = daemon.cli("treasury", "budgets", "--account", "test")["data"]["budgets"]
    (budget,) = [b for b in budgets if b["bot_id"] == BOT_ID]
    status = daemon.cli("treasury", "status", "--account", "test")["data"]
    return float(budget["allocated"]), float(status["unallocated"])


def _limit_position(daemon: DaemonHarness, amount: int) -> str:
    """금액의 한도를 바꾼다. 비율은 기본값이 0.10이라 함께 풀어 둔다."""
    return daemon.outcome(
        "rule",
        "update",
        "position_size",
        "--account",
        "test",
        "--param",
        f"max_position_amount={amount}",
        "--param",
        "max_position_percent=1",
    )


def _trades(daemon: DaemonHarness) -> list[dict[str, Any]]:
    """봇의 거래. 새것부터 온다."""
    return list(daemon.cli("trade", "list", "--bot", BOT_ID)["data"]["trades"])


def _run_until_order(daemon: DaemonHarness) -> tuple[str, str]:
    """봇을 시작해 첫 주문이 끝나면 멈춘다. (시작의 결과, 그 주문의 결과)를 준다.

    주문의 결과는 체결이면 ``filled``, 거절이면 까닭의 앞부분이다. 체결이든 거절이든
    먼저 보이면 기다림을 끝낸다.
    """
    known = {t["trade_id"] for t in _trades(daemon)}
    started = daemon.outcome("bot", "start", BOT_ID)
    if started != "ok":
        return started, NO_ORDER
    new = wait_until(
        lambda: [t for t in _trades(daemon) if t["trade_id"] not in known],
        bool,
        seconds=ORDER_SECONDS,
    )
    daemon.cli("bot", "stop", BOT_ID)
    if not new:
        return started, NO_ORDER
    first = new[-1]
    if first["status"] != "rejected":
        return started, str(first["status"])
    reason = daemon.cli("trade", "info", first["trade_id"])["data"]["reason"]
    return started, str(reason).partition(":")[0]


def _debug_lines(daemon: DaemonHarness) -> int:
    return sum(r.level == "DEBUG" for r in daemon.last_boot_records())


def _set_log_level(daemon: DaemonHarness, level: str) -> str:
    return daemon.outcome("config", "set", "system.log_level", level)


def _archived(daemon: DaemonHarness) -> list[str]:
    listed = daemon.cli("strategy", "list", "--status", "archived")["data"]
    return [str(s["strategy_id"]) for s in listed["strategies"]]


def _finish(daemon: DaemonHarness) -> None:
    assert daemon.stop() == 0
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []


def test_reclaimed_budget_and_changed_settings_reach_the_next_order(
    daemon: DaemonHarness,
) -> None:
    """회수하면 다음 주문이 예산 부족으로, 규칙을 조이면 규칙으로 거절된다. 다시
    할당하거나 규칙을 풀면 같은 주문이 체결된다. 조인 규칙은 재기동 뒤에도 남는다.

    로그 수준은 모든 재기동의 뒤에 바꾸고 곧바로 되돌린다. DEBUG의 구간에 트레이스백이
    붙은 줄이 있으면 공통 판정에 걸리므로 구간을 좁게 둔다. 정상의 기동에서 그런 줄이
    나오는 것을 확인한 것은 아니다.
    """
    daemon.init()
    strategy_id = _submit(daemon, "limit_buy_each_step.py")
    retired_id = _submit(daemon, "limit_buy_once.py")
    daemon.start()
    _create_bot(daemon, strategy_id)
    daemon.cli("treasury", "set-balance", str(BALANCE), "--account", "test")
    seen: dict[str, Any] = {"allocate": _budget(daemon, "allocate", BALANCE)}
    seen["allocated: funds"] = _funds(daemon)

    seen["reclaim"] = _budget(daemon, "deallocate", RECLAIMED)
    seen["reclaimed: funds"] = _funds(daemon)
    seen["reclaimed: order"] = _run_until_order(daemon)
    seen["allocate again"] = _budget(daemon, "allocate", RECLAIMED)
    seen["allocated again: funds"] = _funds(daemon)
    seen["allocated again: order"] = _run_until_order(daemon)

    seen["tighten"] = _limit_position(daemon, LEFT)
    seen["tightened: order"] = _run_until_order(daemon)
    daemon.restart()
    seen["tightened: order after restart"] = _run_until_order(daemon)
    seen["loosen"] = _limit_position(daemon, BALANCE)
    seen["loosened: order"] = _run_until_order(daemon)

    seen["log level: lines before"] = _debug_lines(daemon)
    seen["log level: debug"] = _set_log_level(daemon, "DEBUG")
    seen["log level: lines"] = (
        wait_until(lambda: _debug_lines(daemon), bool, seconds=LOG_SECONDS) > 0
    )
    seen["log level: info"] = _set_log_level(daemon, "INFO")
    lines = _debug_lines(daemon)

    # 데몬이 DB에 쓰는 명령이라, DEBUG가 남아 있으면 새 DEBUG의 줄이 나온다.
    seen["archive"] = daemon.outcome(
        "strategy", "set-status", retired_id, "--status", "archived"
    )
    seen["log level: lines after"] = _debug_lines(daemon) - lines
    seen["archived"] = _archived(daemon)

    expected = {
        "allocate": "ok",
        "allocated: funds": (BALANCE, 0),
        "reclaim": "ok",
        "reclaimed: funds": (LEFT, RECLAIMED),
        "reclaimed: order": ("ok", NO_BUDGET),
        "allocate again": "ok",
        "allocated again: funds": (BALANCE, 0),
        "allocated again: order": ("ok", "filled"),
        "tighten": "ok",
        "tightened: order": ("ok", OVER_LIMIT),
        "tightened: order after restart": ("ok", OVER_LIMIT),
        "loosen": "ok",
        "loosened: order": ("ok", "filled"),
        "log level: lines before": 0,
        "log level: debug": "ok",
        "log level: lines": True,
        "log level: info": "ok",
        "archive": "ok",
        "log level: lines after": 0,
        "archived": [retired_id],
    }
    assert_outcome(seen, expected)
    assert_outcome_rejects(
        seen,
        expected,
        {
            "allocate": "TREASURY_INSUFFICIENT_BALANCE",
            "allocated: funds": (0, BALANCE),
            "reclaim": "TREASURY_BOT_NOT_STOPPED",
            "reclaimed: funds": (BALANCE, 0),
            "reclaimed: order": ("ok", "filled"),
            "allocate again": "TREASURY_INSUFFICIENT_BALANCE",
            "allocated again: funds": (LEFT, RECLAIMED),
            "allocated again: order": ("ok", NO_BUDGET),
            "tighten": "VALIDATION_ERROR",
            "tightened: order": ("ok", "filled"),
            "tightened: order after restart": ("ok", "filled"),
            "loosen": "VALIDATION_ERROR",
            "loosened: order": ("ok", OVER_LIMIT),
            "log level: lines before": 1,
            "log level: debug": "VALIDATION_ERROR",
            "log level: lines": False,
            "log level: info": "VALIDATION_ERROR",
            "archive": "STRATEGY_NOT_FOUND",
            "log level: lines after": 1,
            "archived": [],
        },
    )
    _finish(daemon)
