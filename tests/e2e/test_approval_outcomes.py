"""승인되어 실행된 결재만 예산을 바꾼다 (#3800).

거절, 철회, 실행 실패, 실행 실패의 거절은 예산을 그대로 둔다. 봇은 만들기만 하고
시작하지 않는다. 기대의 근거는 스펙 approval 06의 상태 흐름과 treasury 03이다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests.e2e.harness import DaemonHarness
from tests.e2e.test_bot_lifecycle_overlap import assert_outcome, assert_outcome_rejects

STRATEGY_PATH = Path(__file__).resolve().parent / "strategies" / "limit_buy_once.py"
BOT_ID = "e2e-approval"
CONFLICT = "APPROVAL_STATUS_CONFLICT"
REFUSED = "EXECUTION_ERROR"
UPDATE_CHECKER_MODULE = "ante.update.checker"


def _params(amount: int) -> str:
    return json.dumps({"account_id": "test", "bot_id": BOT_ID, "amount": amount})


def _request(daemon: DaemonHarness, amount: int) -> str:
    """그 금액의 예산 변경을 올리고 결재의 id를 준다."""
    requested = daemon.cli(
        "approval",
        "request",
        "--type",
        "budget_change",
        "--title",
        "e2e budget",
        "--params",
        _params(amount),
    )
    return str(requested["data"]["id"])


def _state(daemon: DaemonHarness, approval_id: str) -> tuple[str, float]:
    """결재의 상태와 봇의 예산. 예산의 행이 없으면 0이다."""
    status = daemon.cli("approval", "info", approval_id)["data"]["status"]
    budgets = daemon.cli("treasury", "budgets", "--account", "test")["data"]["budgets"]
    return status, sum(b["allocated"] for b in budgets if b["bot_id"] == BOT_ID)


def _unknown(daemon: DaemonHarness) -> list[tuple[str, str]]:
    """유형이 목록 밖인 결재의 id와 상태."""
    listed = daemon.cli("approval", "audit-types")["data"]["approvals"]
    return [(row["id"], row["status"]) for row in listed]


def _expect_refusals(daemon: DaemonHarness) -> None:
    """실행 실패 하나와 정상의 거부 셋. 서버가 모두 오류로 남긴다."""
    daemon.expect_log(
        "ante.approval.service",
        "ERROR",
        r"결재 실행 실패: [0-9a-f-]{36} \(budget_change\)",
        traceback=True,
        exception="InsufficientFundsError",
    )
    # 철회된 결재와 abandoned인 결재의 승인.
    daemon.expect_log(
        "ante.ipc.server",
        "ERROR",
        r"IPC 커맨드 실행 오류: approval\.approve",
        times=2,
        traceback=True,
        exception=f"ApprovalStatusConflictError({CONFLICT})",
    )
    daemon.expect_log(
        "ante.ipc.server",
        "ERROR",
        r"IPC 커맨드 실행 오류: approval\.reopen",
        traceback=True,
        exception="ValueError",
    )


def test_only_an_approved_request_changes_the_budget(daemon: DaemonHarness) -> None:
    """막힌 승인마다 같은 길이 열려 있었음을 끝의 같은 내용의 새 결재가 보인다."""
    daemon.init()
    submitted = daemon.cli("strategy", "submit", str(STRATEGY_PATH))
    unknown = daemon.add_unknown_approval()
    _expect_refusals(daemon)
    daemon.start()
    daemon.cli(
        "bot",
        "create",
        "--name",
        "e2e approval",
        "--strategy",
        submitted["data"]["strategy_id"],
        "--account",
        "test",
        "--interval",
        "10",
        "--id",
        BOT_ID,
    )
    daemon.cli("treasury", "set-balance", "100000", "--account", "test")
    seen: dict[str, Any] = {}

    first = _request(daemon, 10000)
    seen["reject"] = daemon.outcome("approval", "reject", first, "--reason", "e2e")
    seen["rejected"] = _state(daemon, first)
    seen["reopen"] = daemon.outcome(
        "approval", "reopen", first, "--params", _params(20000)
    )
    seen["approve reopened"] = daemon.outcome("approval", "approve", first)
    seen["reopened"] = _state(daemon, first)

    second = _request(daemon, 30000)
    seen["cancel"] = daemon.outcome("approval", "cancel", second)
    seen["approve cancelled"] = daemon.outcome(
        "approval", "approve", second, expect_failure=True
    )
    seen["cancelled"] = _state(daemon, second)

    # 미배정(80,000)보다 크다. 요청은 경고만 남기고 실행이 실패한다.
    third = _request(daemon, 150000)
    seen["approve unaffordable"] = daemon.outcome("approval", "approve", third)
    seen["failed"] = _state(daemon, third)
    seen["reject failed"] = daemon.outcome("approval", "reject", third)
    daemon.cli("treasury", "set-balance", "500000", "--account", "test")
    seen["reopen abandoned"] = daemon.outcome(
        "approval", "reopen", third, expect_failure=True
    )
    seen["approve abandoned"] = daemon.outcome(
        "approval", "approve", third, expect_failure=True
    )
    seen["abandoned"] = _state(daemon, third)
    again = _request(daemon, 150000)
    seen["approve again"] = daemon.outcome("approval", "approve", again)
    seen["again"] = _state(daemon, again)

    seen["unknown before"] = _unknown(daemon)
    seen["cancel-invalid"] = daemon.outcome("approval", "cancel-invalid", unknown)
    seen["unknown after"] = _unknown(daemon)

    expected: dict[str, Any] = {
        "reject": "ok",
        "rejected": ("rejected", 0),
        "reopen": "ok",
        "approve reopened": "ok",
        "reopened": ("approved", 20000),
        "cancel": "ok",
        "approve cancelled": CONFLICT,
        "cancelled": ("cancelled", 20000),
        "approve unaffordable": "ok",
        "failed": ("execution_failed", 20000),
        "reject failed": "ok",
        "reopen abandoned": REFUSED,
        "approve abandoned": CONFLICT,
        "abandoned": ("abandoned", 20000),
        "approve again": "ok",
        "again": ("approved", 150000),
        "unknown before": [(unknown, "pending")],
        "cancel-invalid": "ok",
        "unknown after": [(unknown, "cancelled")],
    }
    assert_outcome(seen, expected)
    assert_outcome_rejects(
        seen,
        expected,
        {
            "reject": CONFLICT,
            "rejected": ("rejected", 10000),
            "reopen": REFUSED,
            "approve reopened": CONFLICT,
            "reopened": ("approved", 10000),
            "cancel": REFUSED,
            "approve cancelled": "ok",
            "cancelled": ("cancelled", 30000),
            "approve unaffordable": CONFLICT,
            "failed": ("approved", 150000),
            "reject failed": CONFLICT,
            "reopen abandoned": "ok",
            "approve abandoned": "ok",
            "abandoned": ("rejected", 20000),
            "approve again": CONFLICT,
            "again": ("approved", 20000),
            "unknown before": [],
            "cancel-invalid": REFUSED,
            "unknown after": [(unknown, "pending")],
        },
    )
    assert daemon.stop() == 0
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []
