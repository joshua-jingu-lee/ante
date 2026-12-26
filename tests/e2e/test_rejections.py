"""주문 거절 시나리오: 예산 부족(Treasury), 포지션 크기 규칙과 유형(규칙 엔진)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.e2e.harness import DaemonHarness, wait_until
from tests.e2e.strategies.refused_types_once import ORDERS

STRATEGIES = Path(__file__).resolve().parent / "strategies"
BOT_ID = "e2e-reject"
TYPES_BOT_ID = "e2e-reject-types"
ORDER_AMOUNT = 70000
ACCOUNT_BALANCE = 5000000
SETTLE_SECONDS = 30.0
BUDGET_REJECT_PREFIX = "insufficient_budget"
RULE_REJECT_PREFIX = "Position size would exceed limit"
TYPE_REFUSALS = sorted(
    (
        order_type,
        side,
        f"Order type not accepted by this account: '{order_type}' "
        "(accepted: limit, market)",
    )
    for order_type, side in ORDERS
)
UPDATE_CHECKER_MODULE = "ante.update.checker"


def _submit(daemon: DaemonHarness, name: str) -> str:
    submitted = daemon.cli("strategy", "submit", str(STRATEGIES / name))
    return str(submitted["data"]["strategy_id"])


def _start_bot(
    daemon: DaemonHarness, bot_id: str, strategy_id: str, allocation: int
) -> None:
    daemon.cli(
        "bot",
        "create",
        "--name",
        "e2e reject",
        "--strategy",
        strategy_id,
        "--account",
        "test",
        "--interval",
        "10",
        "--id",
        bot_id,
    )
    daemon.cli("treasury", "allocate", bot_id, str(allocation), "--account", "test")
    started = daemon.cli("bot", "start", bot_id)
    assert started["data"]["bot"]["status"] == "running"
    assert started["data"]["bot"]["trading_mode"] == "virtual"


def _start_daemon(daemon: DaemonHarness) -> None:
    daemon.start()
    daemon.cli("treasury", "set-balance", str(ACCOUNT_BALANCE), "--account", "test")


def _outcome(daemon: DaemonHarness, bot_id: str) -> dict[str, Any]:
    trades = daemon.cli("trade", "list", "--bot", bot_id)["data"]["trades"]
    fills = daemon.cli("treasury", "transactions", "--bot", bot_id, "--type", "fill")
    return {
        "rejected": [t for t in trades if t["status"] == "rejected"],
        "others": [t for t in trades if t["status"] != "rejected"],
        "fills": fills["data"]["total"],
    }


def _settled(daemon: DaemonHarness, bot_id: str, count: int) -> dict[str, Any]:
    """거절이 ``count`` 건이 되거나 다른 거래나 체결이 보일 때까지 기다린다."""
    return wait_until(
        lambda: _outcome(daemon, bot_id),
        lambda o: len(o["rejected"]) >= count or bool(o["others"]) or o["fills"] > 0,
        seconds=SETTLE_SECONDS,
    )


def _reasons(
    daemon: DaemonHarness, rejected: list[dict[str, Any]]
) -> list[tuple[str, str, str]]:
    """거절된 거래마다의 (유형, 방향, 사유)."""
    infos = [daemon.cli("trade", "info", t["trade_id"])["data"] for t in rejected]
    for info in infos:
        assert info["status"] == "rejected", info
        assert info["order_id"], info
        assert info["order_id"] != info["trade_id"], info
    return sorted((i["order_type"], i["side"], i["reason"]) for i in infos)


def _assert_untouched(daemon: DaemonHarness, bot_id: str, allocation: int) -> None:
    """예산이 그대로이고 봇이 계속 돈다."""
    budgets = daemon.cli("treasury", "budgets", "--account", "test")
    (budget,) = [b for b in budgets["data"]["budgets"] if b["bot_id"] == bot_id]
    assert budget["allocated"] == allocation
    assert budget["reserved"] == 0
    assert budget["spent"] == 0

    bot = daemon.cli("bot", "info", bot_id)["data"]
    assert bot["status"] == "running", bot


def _assert_rejected_without_effect(
    daemon: DaemonHarness, bot_id: str, allocation: int, reason_prefix: str
) -> None:
    outcome = _settled(daemon, bot_id, 1)
    assert outcome["fills"] == 0, outcome
    assert outcome["others"] == [], outcome
    assert len(outcome["rejected"]) == 1, outcome
    (row,) = outcome["rejected"]
    assert (row["side"], row["quantity"], row["price"]) == ("buy", 1.0, ORDER_AMOUNT)

    ((order_type, _, reason),) = _reasons(daemon, outcome["rejected"])
    assert order_type == "limit"
    assert reason.startswith(reason_prefix), reason
    _assert_untouched(daemon, bot_id, allocation)


def _assert_types_refused(daemon: DaemonHarness, bot_id: str, allocation: int) -> None:
    """받지 않는 유형의 주문이 저마다 거절의 행으로 남고 예약과 체결이 없다."""
    outcome = _settled(daemon, bot_id, len(TYPE_REFUSALS))
    assert outcome["fills"] == 0, outcome
    assert outcome["others"] == [], outcome
    assert _reasons(daemon, outcome["rejected"]) == TYPE_REFUSALS
    _assert_untouched(daemon, bot_id, allocation)


def _assert_quiet_stop(daemon: DaemonHarness) -> None:
    assert daemon.stop() == 0
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []


def test_budget_shortfall_and_refused_types_reject_orders(
    daemon: DaemonHarness,
) -> None:
    daemon.init()
    limit_buy = _submit(daemon, "limit_buy_once.py")
    refused_types = _submit(daemon, "refused_types_once.py")
    _start_daemon(daemon)
    short, ample = ORDER_AMOUNT // 2, ORDER_AMOUNT * 20
    _start_bot(daemon, BOT_ID, limit_buy, short)
    _start_bot(daemon, TYPES_BOT_ID, refused_types, ample)
    _assert_rejected_without_effect(daemon, BOT_ID, short, BUDGET_REJECT_PREFIX)
    _assert_types_refused(daemon, TYPES_BOT_ID, ample)
    _assert_quiet_stop(daemon)


def test_position_size_rule_rejects_order(daemon: DaemonHarness) -> None:
    daemon.init()
    limit = ORDER_AMOUNT // 2
    updated = daemon.cli(
        "rule",
        "update",
        "position_size",
        "--account",
        "test",
        "--param",
        f"max_position_amount={limit}",
    )
    assert updated["data"]["rule"] == {
        "type": "position_size",
        "enabled": True,
        "params": {"max_position_amount": limit},
    }
    allocation = ORDER_AMOUNT * 20
    limit_buy = _submit(daemon, "limit_buy_once.py")
    _start_daemon(daemon)
    _start_bot(daemon, BOT_ID, limit_buy, allocation)
    _assert_rejected_without_effect(daemon, BOT_ID, allocation, RULE_REJECT_PREFIX)
    _assert_quiet_stop(daemon)
