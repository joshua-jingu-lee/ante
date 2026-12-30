"""체결이 정산을 기다리는 동안 봇을 멈춰도 그 매수의 예약이 남는다 (#3829, #3847).

틀의 끼움(``netguard/cancel_gate.py``)이 체결 이벤트의 발행을 붙들고, 그동안 정지가
끝까지 간다. 붙듦의 자리는 계좌마다 다르다.

- 가상: 봇의 스텝이 낸 매수의 첫 발행이 붙들린다. 정지가 그 스텝을 끊으면 행이
  퍼블리셔로 넘어가 거기서 다시 붙들린다.
- 실전 꼴의 mock: 체결 폴(부팅 뒤 약 60초)이 반영한 전량 체결을 퍼블리셔가 발행하다
  붙들린다. 같은 데몬의 둘째 계좌에서는 여러 주의 매수가 절반만 체결된다. 폴은 계좌마다
  돌고 발행은 하나씩이라, 발행 하나를 붙든 동안 두 계좌의 체결이 모두 기록된다. 그 봇의
  정지는 열린 주문을 취소하고 미체결분만 돌려준다.

기대의 근거는 스펙 treasury 03의 「취소/실패」다: 봇 정지의 회수는 정산의 발행을
기다리는 매수의 예약을, 취소의 반영은 정산을 기다리는 체결분의 예약을 남긴다. 예약은
주문 금액에 계좌의 매수 수수료율을 더한 값이고, 가상 체결도 증권사를 거친 체결도 그
체결분의 값을 그대로 쓴다.

붙든 채 서버까지 멈추는 칸은 가상만 있고 「재시작 뒤의 예약」을 본다: 예약은 DB에 남고
다음 기동의 재전달이 지출로 옮긴다. 멈춘 DB에 공통 판정의 등식을 바로 물어, 정산을
기다리는 예약을 판정이 받아들이는지도 본다(끝의 판정이 볼 때는 정산돼 있다).

값은 모두 모아 두고 데몬을 멈춘 뒤에 단언한다 — 어긋나도 공통 판정이 돌게 하기
위해서다. 알려진 한계: KST 자정을 걸치면 주문 추적기가 체결 앞의 매수를 만료로 처리할
수 있다.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ante.broker.fill_scheduler import DEFAULT_POLL_INTERVAL
from tests.e2e.harness import (
    BUY_RATE,
    DaemonHarness,
    adopt_strategy,
    set_rates,
    wait_until,
)
from tests.e2e.judges import MAIN_LOGGERS, judge_ledger
from tests.e2e.netguard.cancel_gate import HOLD_SECONDS
from tests.e2e.test_bot_lifecycle_overlap import (
    CLEAN,
    assert_outcome,
    assert_outcome_rejects,
)

STRATEGIES_DIR = Path(__file__).resolve().parent / "strategies"
STRATEGY_PATH = STRATEGIES_DIR / "limit_buy_once.py"
BOT_ID = "e2e-settle"
SYMBOL = "000001"
PRICE = 70_000
INITIAL_CASH = 1_000_000
ALLOCATION = 500_000
BALANCE_SYNC_SECONDS = 20.0
SETTLE_SECONDS = 15.0
REDELIVERY = "기동 outbox 재전달"
UPDATE_CHECKER_MODULE = "ante.update.checker"

COST = round(PRICE * (1 + BUY_RATE), 6)
"수수료까지 더한 매수의 예약."
RESERVED = (COST, ALLOCATION - COST, 0)
"예약이 남은 (예약, 가용, 지출)."
RELEASED = (0, ALLOCATION, 0)
"예약이 풀리고 정산되지 않은 (예약, 가용, 지출)."


@dataclass(frozen=True)
class Cell:
    """계좌 하나: 지출, 정지 앞과 뒤에 붙들린 발행의 수, 첫 붙듦까지의 기한.

    ``beside``는 같은 데몬에서 부분 체결되는 둘째 계좌다.
    """

    account_id: str
    live: bool
    spent: float
    entries: tuple[int, int]
    seconds: float
    bot_id: str = BOT_ID
    strategy: Path = STRATEGY_PATH
    fill_mode: str = "immediate"
    beside: Cell | None = None

    @property
    def together(self) -> list[Cell]:
        """한 데몬에 올릴 것 모두."""
        return [self.beside, self] if self.beside else [self]

    @property
    def settled(self) -> tuple[float, float, float]:
        return (0, round(ALLOCATION - self.spent, 6), round(self.spent, 6))

    @property
    def held(self) -> tuple[int, bool, int]:
        """붙들림: 들어온 발행의 수, 놓지 않음, 정산의 거래 기록 없음."""
        return (self.entries[1], False, 0)


VIRTUAL = Cell("test", False, COST, (1, 2), 30.0)
LOT_AMOUNT = 4 * PRICE
LOT_COST = round(LOT_AMOUNT * (1 + BUY_RATE), 6)
PARTIAL = Cell(
    "livepart",
    True,
    round(LOT_AMOUNT / 2 * (1 + BUY_RATE), 6),
    (1, 1),
    0.0,
    bot_id="e2e-settle-part",
    strategy=STRATEGIES_DIR / "limit_buy_lot_once.py",
    fill_mode="partial",
)
LIVE = Cell(
    "livesettle",
    True,
    COST,
    (1, 1),
    DEFAULT_POLL_INTERVAL + 60.0,
    beside=PARTIAL,
)


def _create_live_account(daemon: DaemonHarness, cell: Cell) -> None:
    prices_file = daemon.root / "prices.json"
    prices_file.write_text(
        json.dumps({"prices": {SYMBOL: PRICE}, "default_price": PRICE}),
        encoding="utf-8",
    )
    config = (
        f"prices_file={prices_file}",
        f"initial_cash={INITIAL_CASH}",
        f"fill_mode={cell.fill_mode}",
    )
    daemon.cli(
        "account",
        "create",
        "--broker-type",
        "mock",
        "--account-id",
        cell.account_id,
        "--name",
        "e2e stop before settlement",
        "--trading-mode",
        "live",
        *[arg for item in config for arg in ("--broker-config", item)],
    )


def _account_balance(daemon: DaemonHarness, cell: Cell) -> float:
    status = daemon.cli("treasury", "status", "--account", cell.account_id)
    return float(status["data"]["account_balance"])


def _run_bot(daemon: DaemonHarness, cell: Cell) -> None:
    """지정가로 한 번만 사는 봇을 계좌마다 띄운다."""
    daemon.allow_mock_live = cell.live
    daemon.settle_gate = True
    daemon.init()
    strategies: list[str] = []
    for one in cell.together:
        if one.live:
            _create_live_account(daemon, one)
        set_rates(daemon, one.account_id)
        submitted = daemon.cli("strategy", "submit", str(one.strategy))
        strategies.append(str(submitted["data"]["strategy_id"]))
    daemon.start()
    for one, strategy_id in zip(cell.together, strategies, strict=True):
        _start_bot(daemon, one, strategy_id)


def _start_bot(daemon: DaemonHarness, cell: Cell, strategy_id: str) -> None:
    if cell.live:
        adopt_strategy(daemon, strategy_id)
        balance = wait_until(
            lambda: _account_balance(daemon, cell),
            lambda value: value == INITIAL_CASH,
            seconds=BALANCE_SYNC_SECONDS,
        )
        assert balance == INITIAL_CASH
    account = ("--account", cell.account_id)
    daemon.cli(
        "bot",
        "create",
        "--name",
        "e2e stop before settlement",
        "--strategy",
        strategy_id,
        *account,
        "--interval",
        "10",
        "--id",
        cell.bot_id,
    )
    daemon.cli("treasury", "set-balance", str(INITIAL_CASH), *account)
    daemon.cli("treasury", "allocate", cell.bot_id, str(ALLOCATION), *account)
    daemon.cli("bot", "start", cell.bot_id)


def _held_since(daemon: DaemonHarness, count: int, seconds: float) -> float:
    """붙들린 발행이 ``count``줄이 된 때."""
    entries = wait_until(
        daemon.settle_entries, lambda lines: len(lines) >= count, seconds=seconds
    )
    assert len(entries) == count, f"끼움에 든 발행이 {count}줄이 아니다: {entries}"
    return time.monotonic()


def _funds(daemon: DaemonHarness, cell: Cell) -> tuple[float, float, float]:
    """봇의 (예약, 가용, 지출)."""
    budgets = daemon.cli("treasury", "budgets", "--account", cell.account_id)["data"]
    (budget,) = [b for b in budgets["budgets"] if b["bot_id"] == cell.bot_id]
    return (
        round(float(budget["reserved"]), 6),
        round(float(budget["available"]), 6),
        round(float(budget["spent"]), 6),
    )


def _recorded(daemon: DaemonHarness, kind: str, bot_id: str = BOT_ID) -> int:
    """그 봇의 그 종류의 자금 거래 기록의 수."""
    rows = daemon.cli("treasury", "transactions", "--bot", bot_id, "--type", kind)
    return int(rows["data"]["total"])


def _trades(daemon: DaemonHarness, bot_id: str = BOT_ID) -> list[str]:
    trades = daemon.cli("trade", "list", "--bot", bot_id)["data"]["trades"]
    return [str(t["status"]) for t in trades]


def _held(daemon: DaemonHarness) -> tuple[int, bool, int]:
    fills = _recorded(daemon, "fill")
    return len(daemon.settle_entries()), daemon.settle_released(), fills


def _stop_the_partial(daemon: DaemonHarness, cell: Cell) -> dict[str, Any]:
    """붙든 채 부분 체결의 봇을 멈추고 본 것. 멈춘 뒤의 등식도 바로 묻는다."""
    seen: dict[str, Any] = {
        "partial held: trades": wait_until(
            lambda: _trades(daemon, cell.bot_id), bool, seconds=SETTLE_SECONDS
        ),
        "partial held: funds": _funds(daemon, cell),
    }
    stopped = daemon.cli("bot", "stop", cell.bot_id)["data"]
    seen["partial stopped: cleanup"] = stopped["cleanup"]
    seen["partial stopped: funds"] = _funds(daemon, cell)
    seen["partial stopped: ledger"] = [
        (f.rule, f.detail) for f in judge_ledger(daemon.db_path)
    ]
    return seen


def _settle_the_partial(daemon: DaemonHarness, cell: Cell) -> dict[str, Any]:
    """놓은 뒤 체결분이 지출이 되고, 정지의 회수가 푼 것이 없다."""
    return {
        "partial settled: funds": wait_until(
            lambda: _funds(daemon, cell),
            lambda f: f == cell.settled,
            seconds=SETTLE_SECONDS,
        ),
        "partial settled: released by the stop": _recorded(
            daemon, "bot_stopped_release", cell.bot_id
        ),
    }


def _partial_outcome(cell: Cell) -> tuple[dict[str, Any], dict[str, Any]]:
    """부분 체결의 봇의 기대와, 칸마다의 어긋난 값."""
    whole = (LOT_COST, ALLOCATION - LOT_COST, 0)
    kept = (cell.spent, ALLOCATION - cell.spent, 0)
    expected = {
        "partial held: trades": ["filled"],
        "partial held: funds": whole,
        "partial stopped: cleanup": CLEAN,
        "partial stopped: funds": kept,
        "partial stopped: ledger": [],
        "partial settled: funds": cell.settled,
        "partial settled: released by the stop": 0,
    }
    wrong = {
        "partial held: trades": [],
        "partial held: funds": RELEASED,
        "partial stopped: cleanup": {**CLEAN, "cancelled": 0},
        "partial stopped: funds": RELEASED,
        "partial stopped: ledger": [("R9", "예약 없음 != 예약 있음")],
        "partial settled: funds": kept,
        "partial settled: released by the stop": 1,
    }
    return expected, wrong


@pytest.mark.parametrize("cell", [VIRTUAL, LIVE], ids=["virtual", "mock-live"])
def test_stopping_a_bot_keeps_the_reservation_of_a_buy_before_its_settlement(
    daemon: DaemonHarness, cell: Cell
) -> None:
    """정산 전에 멈춘 봇의 예약은 남아 가용이 커지지 않고, 정산이 지출로 옮긴다."""
    _run_bot(daemon, cell)
    before, after = cell.entries
    since = _held_since(daemon, before, cell.seconds)
    seen: dict[str, Any] = {
        "held: trades": wait_until(
            lambda: _trades(daemon), bool, seconds=SETTLE_SECONDS
        ),
        "held: funds": _funds(daemon, cell),
    }

    stopped = daemon.cli("bot", "stop", BOT_ID)["data"]
    _held_since(daemon, after, SETTLE_SECONDS)
    seen["stopped: status"] = stopped["bot"]["status"]
    seen["stopped: cleanup"] = stopped["cleanup"]
    seen["stopped: funds"] = _funds(daemon, cell)
    seen["stopped: released by the stop"] = _recorded(daemon, "bot_stopped_release")
    more, wrong = _partial_outcome(cell.beside) if cell.beside else ({}, {})
    if cell.beside:
        seen |= _stop_the_partial(daemon, cell.beside)
    seen["stopped: still held"] = _held(daemon)
    held_seconds = time.monotonic() - since
    seen["stopped: within the hold"] = held_seconds < HOLD_SECONDS
    daemon.release_settlements()
    print(f"STOP-BEFORE-SETTLEMENT | 붙듦부터 놓음까지 {held_seconds:.1f}초")

    seen["settled: funds"] = wait_until(
        lambda: _funds(daemon, cell),
        lambda f: f == cell.settled,
        seconds=SETTLE_SECONDS,
    )
    seen["settled: fills"] = _recorded(daemon, "fill")
    seen["settled: released by the stop"] = _recorded(daemon, "bot_stopped_release")
    if cell.beside:
        seen |= _settle_the_partial(daemon, cell.beside)
    seen["daemon stop"] = daemon.stop()

    expected = {
        "held: trades": ["filled"],
        "held: funds": RESERVED,
        "stopped: status": "stopped",
        "stopped: cleanup": {**CLEAN, "cancelled": 0},
        "stopped: funds": RESERVED,
        "stopped: released by the stop": 0,
        "stopped: still held": cell.held,
        "stopped: within the hold": True,
        "settled: funds": cell.settled,
        "settled: fills": 1,
        "settled: released by the stop": 0,
        "daemon stop": 0,
        **more,
    }
    assert_outcome(seen, expected)
    assert_outcome_rejects(
        seen,
        expected,
        {
            "held: trades": [],
            "held: funds": RELEASED,
            "stopped: status": "running",
            "stopped: cleanup": CLEAN,
            "stopped: funds": RELEASED,
            "stopped: released by the stop": 1,
            "stopped: still held": (after, True, 0),
            "stopped: within the hold": False,
            "settled: funds": RESERVED,
            "settled: fills": 0,
            "settled: released by the stop": 1,
            "daemon stop": 1,
            **wrong,
        },
    )
    _assert_no_network(daemon)


def _assert_no_network(daemon: DaemonHarness) -> None:
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []


def _redelivered(daemon: DaemonHarness) -> list[str]:
    """마지막 기동의 재전달의 줄."""
    return [
        record.message
        for record in daemon.last_boot_records()
        if record.logger in MAIN_LOGGERS and record.message.startswith(REDELIVERY)
    ]


def test_a_server_stopped_before_the_settlement_keeps_the_reservation(
    daemon: DaemonHarness,
) -> None:
    """붙든 채 봇과 서버를 멈추면 예약이 남고, 놓고 다시 띄우면 재전달이 정산한다."""
    cell = VIRTUAL
    _run_bot(daemon, cell)
    before, after = cell.entries
    _held_since(daemon, before, cell.seconds)
    daemon.cli("bot", "stop", BOT_ID)
    _held_since(daemon, after, SETTLE_SECONDS)

    seen: dict[str, Any] = {"down: daemon stop": daemon.stop()}
    seen["down: funds"] = _funds(daemon, cell)
    seen["down: still held"] = _held(daemon)
    seen["down: ledger"] = [(f.rule, f.detail) for f in judge_ledger(daemon.db_path)]
    daemon.release_settlements()

    daemon.start()
    seen["booted: redelivered"] = _redelivered(daemon)
    seen["booted: funds"] = _funds(daemon, cell)
    seen["booted: fills"] = _recorded(daemon, "fill")
    seen["booted: released by the stop"] = _recorded(daemon, "bot_stopped_release")
    seen["daemon stop"] = daemon.stop()

    expected = {
        "down: daemon stop": 0,
        "down: funds": RESERVED,
        "down: still held": cell.held,
        "down: ledger": [],
        "booted: redelivered": [f"{REDELIVERY}: 1건"],
        "booted: funds": cell.settled,
        "booted: fills": 1,
        "booted: released by the stop": 0,
        "daemon stop": 0,
    }
    assert_outcome(seen, expected)
    assert_outcome_rejects(
        seen,
        expected,
        {
            "down: daemon stop": 1,
            "down: funds": RELEASED,
            "down: still held": (after, True, 0),
            "down: ledger": [("R4", "추적 없음 != open|partially_filled|expired")],
            "booted: redelivered": [],
            "booted: funds": RESERVED,
            "booted: fills": 0,
            "booted: released by the stop": 1,
            "daemon stop": 1,
        },
    )
    _assert_no_network(daemon)
