"""증권사의 답을 기다리는 매수가 있는 동안 봇을 멈춰도 그 매수의 예약이 남는다 (#3827).

봇 자신의 스텝이 낸 매수는 정지가 먼저 끊으므로 외부 시그널로 산다. 실전 꼴의 mock
계좌에서 틀의 끼움(``netguard/cancel_gate.py``)이 제출을 붙들고, 그동안 정지가 끝까지
간다. 놓은 뒤에는 계좌의 체결 모드대로 접수되거나 거절된다.

기대의 근거는 스펙 treasury 03의 「취소/실패」다: 정지는 열린 주문과 제출 중인 매수의
예약을 남기고, 제출이 실패하면 실패의 처리가 푼다. 예약에는 계좌의 매수 수수료가 든다.

접수의 칸은 열린 매수를 남긴 채 끝낸다. 공통 판정이 그 매수의 예약을 본다. 값은 모두
모아 두고 데몬을 멈춘 뒤에 단언한다 — 어긋나도 공통 판정이 돌게 하기 위해서다.

알려진 한계: KST 자정을 걸치면 주문 추적기가 열린 매수를 만료로 처리할 수 있다.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.harness import (
    BUY_RATE,
    DaemonHarness,
    StreamCli,
    adopt_strategy,
    set_rates,
    wait_until,
)
from tests.e2e.test_bot_lifecycle_overlap import (
    CLEAN,
    assert_outcome,
    assert_outcome_rejects,
)

STRATEGY_PATH = Path(__file__).resolve().parent / "strategies" / "buy_on_signal.py"
ACCOUNT_ID = "livesubmit"
BOT_ID = "e2e-submit"
SYMBOL = "000001"
PRICE = 10_000
QUANTITY = 3
INITIAL_CASH = 1_000_000
ALLOCATION = 500_000
COST = round(PRICE * QUANTITY * (1 + BUY_RATE), 6)
DELAY_POLLS = 1000
BALANCE_SYNC_SECONDS = 20.0
SUBMIT_SECONDS = 30.0
SETTLE_SECONDS = 15.0
CHANNEL_SECONDS = 20.0
UPDATE_CHECKER_MODULE = "ante.update.checker"

RESERVED = (COST, ALLOCATION - COST)
"예약이 남은 (예약, 가용)."
RELEASED = (0, ALLOCATION)
"예약이 풀린 (예약, 가용)."
HELD = (1, False, 0)
"붙들림: 들어온 제출 하나, 놓지 않음, 추적 기록 없음."
REFUSED_LOG = (
    "ante.gateway.gateway",
    "ERROR",
    rf"주문 제출 실패: [0-9a-f-]{{36}} — Mock 주문 거부: {SYMBOL} buy {QUANTITY}",
)
"거절의 칸이 일부러 내는 오류의 로거, 수준, 문구."


@dataclass(frozen=True)
class Answer:
    """놓은 뒤 증권사의 답과 그 끝: (열린 주문의 수, 거래의 상태), (예약, 가용)."""

    broker_config: tuple[str, ...]
    orders: tuple[int, list[str]]
    funds: tuple[float, float]


ACCEPTED = Answer(
    ("fill_mode=delayed", f"delay_polls={DELAY_POLLS}"), (1, []), RESERVED
)
REFUSED = Answer(("fill_mode=reject",), (0, ["failed"]), RELEASED)


def _create_account(daemon: DaemonHarness, answer: Answer) -> None:
    prices_file = daemon.root / "prices.json"
    prices_file.write_text(
        json.dumps({"prices": {SYMBOL: PRICE}, "default_price": PRICE}),
        encoding="utf-8",
    )
    config = (
        f"prices_file={prices_file}",
        f"initial_cash={INITIAL_CASH}",
        *answer.broker_config,
    )
    daemon.cli(
        "account",
        "create",
        "--broker-type",
        "mock",
        "--account-id",
        ACCOUNT_ID,
        "--name",
        "e2e stop in submission",
        "--trading-mode",
        "live",
        *[arg for item in config for arg in ("--broker-config", item)],
    )


def _account_balance(daemon: DaemonHarness) -> float:
    status = daemon.cli("treasury", "status", "--account", ACCOUNT_ID)
    return float(status["data"]["account_balance"])


def _run_bot(daemon: DaemonHarness, answer: Answer) -> None:
    """실전 꼴의 계좌에서 외부 시그널로만 사는 봇을 띄운다."""
    daemon.allow_mock_live = True
    daemon.order_gate = True
    daemon.init()
    _create_account(daemon, answer)
    set_rates(daemon, ACCOUNT_ID)
    submitted = daemon.cli("strategy", "submit", str(STRATEGY_PATH))
    strategy_id = str(submitted["data"]["strategy_id"])
    daemon.start()
    adopt_strategy(daemon, strategy_id)
    balance = wait_until(
        lambda: _account_balance(daemon),
        lambda value: value == INITIAL_CASH,
        seconds=BALANCE_SYNC_SECONDS,
    )
    assert balance == INITIAL_CASH
    daemon.cli(
        "bot",
        "create",
        "--name",
        "e2e stop in submission",
        "--strategy",
        strategy_id,
        "--account",
        ACCOUNT_ID,
        "--interval",
        "10",
        "--id",
        BOT_ID,
    )
    daemon.cli("treasury", "set-balance", str(INITIAL_CASH), "--account", ACCOUNT_ID)
    daemon.cli("treasury", "allocate", BOT_ID, str(ALLOCATION), "--account", ACCOUNT_ID)
    daemon.cli("bot", "start", BOT_ID)


def buy_signal(quantity: int) -> dict[str, Any]:
    """채널에 보내는 매수 시그널."""
    return {"type": "signal", "symbol": SYMBOL, "side": "buy", "quantity": quantity}


def _submit_and_hold(daemon: DaemonHarness) -> tuple[StreamCli, float]:
    """매수 시그널을 보내고 그 제출이 붙들린 때를 준다.

    받았다는 답은 기다리지 않는다. 발행이 끝나야, 곧 제출이 끝나야 온다.
    """
    key = daemon.cli("bot", "signal-key", BOT_ID)["data"]["signal_key"]
    stream = daemon.open_stream("signal", "connect", "--key", str(key))
    stream.send(buy_signal(QUANTITY))
    entries = wait_until(daemon.order_entries, bool, seconds=SUBMIT_SECONDS)
    assert entries, "제출이 끼움에 들지 않았다"
    return stream, time.monotonic()


def _closed(stream: StreamCli) -> str:
    """데몬이 채널을 닫은 까닭. 그 뒤 CLI가 스스로 0으로 끝나야 한다."""
    line = stream.wait_line(
        lambda line: line["type"] == "closed", seconds=CHANNEL_SECONDS
    )
    stream.finish(timeout=CHANNEL_SECONDS)
    return str(line["reason"])


def _funds(daemon: DaemonHarness) -> tuple[float, float]:
    """봇의 (예약, 가용)."""
    budgets = daemon.cli("treasury", "budgets", "--account", ACCOUNT_ID)["data"]
    (budget,) = [b for b in budgets["budgets"] if b["bot_id"] == BOT_ID]
    return round(float(budget["reserved"]), 6), round(float(budget["available"]), 6)


def _released_by_the_stop(daemon: DaemonHarness) -> int:
    """정지의 회수가 예약을 푼 거래 기록의 수."""
    rows = daemon.cli(
        "treasury", "transactions", "--bot", BOT_ID, "--type", "bot_stopped_release"
    )
    return int(rows["data"]["total"])


def _orders(daemon: DaemonHarness) -> tuple[int, list[str]]:
    """(열린 주문의 수, 거래의 상태)."""
    trades = daemon.cli("trade", "list", "--bot", BOT_ID)["data"]["trades"]
    return daemon.tracked_orders(BOT_ID), [str(t["status"]) for t in trades]


def _held(daemon: DaemonHarness) -> tuple[int, bool, int]:
    tracked = daemon.tracked_orders(BOT_ID, open_only=False)
    return len(daemon.order_entries()), daemon.order_released(), tracked


@pytest.mark.parametrize(
    "answer", [ACCEPTED, REFUSED], ids=["broker-accepts", "broker-refuses"]
)
def test_stopping_a_bot_keeps_the_reservation_of_a_buy_in_submission(
    daemon: DaemonHarness, answer: Answer
) -> None:
    """제출 중에 멈춘 봇의 예약은 남고, 증권사의 답이 온 뒤에야 답대로 정해진다.

    거절의 칸이 푸는 것은 정지의 회수가 아니라 실패의 처리다.
    """
    if answer is REFUSED:
        daemon.expect_log(*REFUSED_LOG)
    _run_bot(daemon, answer)
    stream, since = _submit_and_hold(daemon)
    seen: dict[str, Any] = {"held: funds": _funds(daemon)}

    stopped = daemon.cli("bot", "stop", BOT_ID)["data"]
    stopped_at = time.monotonic()
    seen["stopped: status"] = stopped["bot"]["status"]
    seen["stopped: cleanup"] = stopped["cleanup"]
    seen["stopped: channel closed"] = _closed(stream)
    seen["stopped: funds"] = _funds(daemon)
    seen["stopped: still held"] = _held(daemon)
    held_seconds = time.monotonic() - since
    daemon.release_orders()
    print(f"STOP-IN-SUBMISSION | 붙듦부터 놓음까지 {held_seconds:.1f}초")

    seen["answered: orders"] = wait_until(
        lambda: _orders(daemon), lambda o: o == answer.orders, seconds=SETTLE_SECONDS
    )
    seen["answered: funds"] = wait_until(
        lambda: _funds(daemon), lambda f: f == answer.funds, seconds=SETTLE_SECONDS
    )
    seen["answered: released by the stop"] = _released_by_the_stop(daemon)
    seen["daemon stop"] = daemon.stop()
    print(
        "STOP-IN-SUBMISSION | 정지의 답부터 데몬이 멈출 때까지 "
        f"{time.monotonic() - stopped_at:.1f}초(남은 주문의 첫 취소는 60초 뒤)"
    )

    expected = {
        "held: funds": RESERVED,
        "stopped: status": "stopped",
        "stopped: cleanup": {**CLEAN, "cancelled": 0},
        "stopped: channel closed": "bot_stopped",
        "stopped: funds": RESERVED,
        "stopped: still held": HELD,
        "answered: orders": answer.orders,
        "answered: funds": answer.funds,
        "answered: released by the stop": 0,
        "daemon stop": 0,
    }
    assert_outcome(seen, expected)
    other = REFUSED if answer is ACCEPTED else ACCEPTED
    assert_outcome_rejects(
        seen,
        expected,
        {
            "held: funds": RELEASED,
            "stopped: status": "running",
            "stopped: cleanup": CLEAN,
            "stopped: channel closed": "rotated",
            "stopped: funds": RELEASED,
            "stopped: still held": (1, True, 0),
            "answered: orders": other.orders,
            "answered: funds": other.funds,
            "answered: released by the stop": 1,
            "daemon stop": 1,
        },
    )
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []
