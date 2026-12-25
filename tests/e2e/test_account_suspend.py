"""계좌 하나의 정지는 그 계좌의 거래만 멈추고, 재기동 뒤에도 남는다 (#3800).

스텝마다 한 주를 사는 봇을 계좌 둘에서 돌린다. 기대의 근거는 스펙 account 04와 05다.
정지와 활성화의 뒤에 오는 상태 변경은 결과를 값으로 받아 끝에서 한 번에 단언한다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.e2e.harness import DaemonHarness, wait_until
from tests.e2e.test_bot_lifecycle_overlap import assert_outcome, assert_outcome_rejects

STRATEGY_PATH = (
    Path(__file__).resolve().parent / "strategies" / "limit_buy_each_step.py"
)
SUSPENDED = "test"
OTHER = "mockother"
BOTS = {SUSPENDED: "e2e-suspended", OTHER: "e2e-other"}
BUDGET = 1_000_000
INTERVAL_SECONDS = 10
FIRST_FILL_SECONDS = 2.0 * INTERVAL_SECONDS
NEXT_FILLS_SECONDS = 4.0 * INTERVAL_SECONDS
STATE_SECONDS = 10.0
REFUSED = "ACCOUNT_SUSPENDED"
UPDATE_CHECKER_MODULE = "ante.update.checker"


def _create_other_account(daemon: DaemonHarness) -> None:
    daemon.cli(
        "account",
        "create",
        "--broker-type",
        "mock",
        "--account-id",
        OTHER,
        "--name",
        "e2e other",
        "--trading-mode",
        "virtual",
    )


def _create_bot(daemon: DaemonHarness, account_id: str, strategy_id: str) -> None:
    bot_id = BOTS[account_id]
    daemon.cli(
        "bot",
        "create",
        "--name",
        bot_id,
        "--strategy",
        strategy_id,
        "--account",
        account_id,
        "--interval",
        str(INTERVAL_SECONDS),
        "--id",
        bot_id,
    )
    daemon.cli("treasury", "set-balance", str(BUDGET), "--account", account_id)
    daemon.cli("treasury", "allocate", bot_id, str(BUDGET), "--account", account_id)


def _account_status(daemon: DaemonHarness, account_id: str) -> str:
    return str(daemon.cli("account", "info", account_id)["data"]["status"])


def _bot_state(daemon: DaemonHarness, account_id: str) -> tuple[str, str | None]:
    info = daemon.cli("bot", "info", BOTS[account_id])["data"]
    return str(info["status"]), info["stop_reason"]


def _fills(daemon: DaemonHarness, account_id: str) -> int:
    fills = daemon.cli(
        "treasury", "transactions", "--bot", BOTS[account_id], "--type", "fill"
    )
    return int(fills["data"]["total"])


def _new_fills(
    daemon: DaemonHarness, account_id: str, since: int, wanted: int, seconds: float
) -> bool:
    """``since``의 뒤로 ``wanted``건이 더 체결되기를 기한까지 기다린 결과."""
    total = wait_until(
        lambda: _fills(daemon, account_id),
        lambda count: count >= since + wanted,
        seconds=seconds,
    )
    return total >= since + wanted


def _start_bot(
    daemon: DaemonHarness, account_id: str, *, expect_failure: bool = False
) -> str:
    return daemon.outcome(
        "bot", "start", BOTS[account_id], expect_failure=expect_failure
    )


def _finish(daemon: DaemonHarness) -> None:
    assert daemon.stop() == 0
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []


def test_a_suspended_account_stops_trading_and_the_other_goes_on(
    daemon: DaemonHarness,
) -> None:
    """한 계좌를 정지하면 그 계좌의 체결만 멈추고 봇의 시작이 거부된다. 정지는 재기동
    뒤에도 남는다. 활성화는 봇을 시작하지 않고, 그 뒤의 시작은 새 체결을 낸다.

    「체결이 없다」는 다른 계좌의 체결을 닻으로 삼는다. 정지의 뒤에는 다른 봇의 체결
    두 건(그 사이에 한 간격이 온전히 지난다), 활성화의 뒤에는 다른 봇이 시작하자마자
    내는 체결 한 건이다.
    """
    daemon.init()
    _create_other_account(daemon)
    submitted = daemon.cli("strategy", "submit", str(STRATEGY_PATH))
    daemon.start()
    for account_id in BOTS:
        _create_bot(daemon, account_id, str(submitted["data"]["strategy_id"]))
    # 정지할 계좌의 봇을 먼저 시작한다. 그래야 닻의 간격 안에 그 봇의 스텝이 먼저 온다.
    seen: dict[str, Any] = {
        f"running: start {name}": _start_bot(daemon, account_id)
        for name, account_id in (("suspended", SUSPENDED), ("other", OTHER))
    }
    seen["running: fills"] = _new_fills(daemon, SUSPENDED, 0, 1, FIRST_FILL_SECONDS)
    seen["running: other fills"] = _new_fills(daemon, OTHER, 0, 1, FIRST_FILL_SECONDS)

    seen["suspend"] = daemon.outcome("account", "suspend", SUSPENDED, "--reason", "e2e")
    seen["suspended: account"] = _account_status(daemon, SUSPENDED)
    seen["suspended: other account"] = _account_status(daemon, OTHER)
    seen["suspended: bot"] = wait_until(
        lambda: _bot_state(daemon, SUSPENDED),
        lambda state: state[0] == "stopped",
        seconds=STATE_SECONDS,
    )
    before, other_before = _fills(daemon, SUSPENDED), _fills(daemon, OTHER)
    seen["suspended: other fills"] = _new_fills(
        daemon, OTHER, other_before, 2, NEXT_FILLS_SECONDS
    )
    seen["suspended: new fills"] = _fills(daemon, SUSPENDED) - before
    seen["suspended: start"] = _start_bot(daemon, SUSPENDED, expect_failure=True)
    daemon.cli("bot", "stop", BOTS[OTHER])

    daemon.restart()
    seen["restarted: account"] = _account_status(daemon, SUSPENDED)
    seen["restarted: start"] = _start_bot(daemon, SUSPENDED, expect_failure=True)

    before, other_before = _fills(daemon, SUSPENDED), _fills(daemon, OTHER)
    seen["activate"] = daemon.outcome("account", "activate", SUSPENDED)
    seen["activated: account"] = _account_status(daemon, SUSPENDED)
    seen["activated: other start"] = _start_bot(daemon, OTHER)
    seen["activated: other fills"] = _new_fills(
        daemon, OTHER, other_before, 1, FIRST_FILL_SECONDS
    )
    seen["activated: bot"] = _bot_state(daemon, SUSPENDED)[0]
    seen["activated: new fills"] = _fills(daemon, SUSPENDED) - before
    before = _fills(daemon, SUSPENDED)
    seen["activated: start"] = _start_bot(daemon, SUSPENDED)
    seen["activated: fills after start"] = _new_fills(
        daemon, SUSPENDED, before, 1, FIRST_FILL_SECONDS
    )

    expected = {
        "running: start suspended": "ok",
        "running: start other": "ok",
        "running: fills": True,
        "running: other fills": True,
        "suspend": "ok",
        "suspended: account": "suspended",
        "suspended: other account": "active",
        "suspended: bot": ("stopped", "account_suspended"),
        "suspended: other fills": True,
        "suspended: new fills": 0,
        "suspended: start": REFUSED,
        "restarted: account": "suspended",
        "restarted: start": REFUSED,
        "activate": "ok",
        "activated: account": "active",
        "activated: other start": "ok",
        "activated: other fills": True,
        "activated: bot": "stopped",
        "activated: new fills": 0,
        "activated: start": "ok",
        "activated: fills after start": True,
    }
    assert_outcome(seen, expected)
    assert_outcome_rejects(
        seen,
        expected,
        {
            "running: start suspended": REFUSED,
            "running: start other": REFUSED,
            "running: fills": False,
            "running: other fills": False,
            "suspend": "ACCOUNT_ALREADY_SUSPENDED",
            "suspended: account": "active",
            "suspended: other account": "suspended",
            "suspended: bot": ("running", None),
            "suspended: other fills": False,
            "suspended: new fills": 1,
            "suspended: start": "ok",
            "restarted: account": "active",
            "restarted: start": "ok",
            "activate": "ACCOUNT_NOT_FOUND",
            "activated: account": "suspended",
            "activated: other start": REFUSED,
            "activated: other fills": False,
            "activated: bot": "running",
            "activated: new fills": 1,
            "activated: start": REFUSED,
            "activated: fills after start": False,
        },
    )
    for bot_id in BOTS.values():
        daemon.cli("bot", "stop", bot_id)
    _finish(daemon)
