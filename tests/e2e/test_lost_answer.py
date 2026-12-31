"""접수되고 답을 잃은 매수가 내역에서 붙어, 체결과 예산이 맞는다 (#3945).

하네스의 끼움(``lose_answers``)이 mock 브로커의 접수를 마친 뒤 그 답만 버린다. 주문은
접수 여부를 모르게 끝나고(실패의 통보, 묶인 예약), 체결 폴링이 증권사의 내역에서 찾아
추적에 붙인다. 규칙은 스펙 broker-adapter 18의 4.7절이다. 같은 장부를 서버 없이 도는
짝은 ``tests/unit/test_e2e_lost_answers.py`` 다.

날을 넘겨도 결과가 같다: 그 날의 주문도 지난 날의 주문도 다음 폴이 그 날의 내역에서
붙인다. 그래서 날짜를 단언하지 않는다.
"""

from __future__ import annotations

import json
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
from tests.e2e.judges import judge_ledger
from tests.e2e.netguard import cancel_gate

STRATEGY_PATH = Path(__file__).resolve().parent / "strategies" / "buy_on_signal.py"
ACCOUNT, BOT_ID, SYMBOL = "lostans", "e2e-lost-answer", "000001"
PRICE, QUANTITY = 10_000, 3
CASH, BUDGET = 3_000_000, 500_000
RESERVED = PRICE * QUANTITY * (1 + BUY_RATE)
SUBMIT_SECONDS = 30.0
ERRORS = (
    ("ante.gateway.gateway", rf"주문 제출 실패: [0-9a-f-]{{36}} — {cancel_gate.LOST}"),
    (
        "ante.broker.unfit_fills",
        r"접수 여부를 모르던 주문을 내역에서 찾아 붙임\n[\s\S]*",
    ),
)
"이 시나리오가 내는 오류 로그의 전부. 붙임의 알림은 로그에 오류로 남는다."
ATTACH_SECONDS = 2 * DEFAULT_POLL_INTERVAL + 60.0


def _budget(daemon: DaemonHarness) -> dict[str, Any]:
    answer = daemon.cli("treasury", "budgets", "--account", ACCOUNT)
    (budget,) = [b for b in answer["data"]["budgets"] if b["bot_id"] == BOT_ID]
    return dict(budget)


def _trades(daemon: DaemonHarness) -> list[tuple[str, float]]:
    trades = daemon.cli("trade", "list", "--bot", BOT_ID)["data"]["trades"]
    return sorted((str(t["status"]), float(t["quantity"])) for t in trades)


def _run_bot(daemon: DaemonHarness) -> None:
    """실전 모드의 mock 계좌와 외부 시그널의 봇 하나."""
    prices = daemon.root / "prices.json"
    prices.write_text(
        json.dumps({"prices": {SYMBOL: PRICE}, "default_price": PRICE}),
        encoding="utf-8",
    )
    config = (f"prices_file={prices}", "fill_mode=immediate", f"initial_cash={CASH}")
    daemon.cli(
        "account", "create", "--broker-type", "mock", "--account-id", ACCOUNT,
        "--name", "e2e lost answer", "--trading-mode", "live",
        *[arg for item in config for arg in ("--broker-config", item)],
    )  # fmt: skip
    set_rates(daemon, ACCOUNT)
    submitted = daemon.cli("strategy", "submit", str(STRATEGY_PATH))
    strategy_id = str(submitted["data"]["strategy_id"])
    daemon.start()
    adopt_strategy(daemon, strategy_id)
    daemon.cli(
        "bot", "create", "--name", "e2e lost answer", "--strategy", strategy_id,
        "--account", ACCOUNT, "--interval", "10", "--id", BOT_ID,
    )  # fmt: skip
    daemon.cli("treasury", "set-balance", str(CASH), "--account", ACCOUNT)
    daemon.cli("treasury", "allocate", BOT_ID, str(BUDGET), "--account", ACCOUNT)
    daemon.cli("bot", "start", BOT_ID)


def test_a_buy_whose_answer_is_lost_is_found_and_settled(
    daemon: DaemonHarness,
) -> None:
    (refused, lost_text), (told, attached_text) = ERRORS
    daemon.expect_log(refused, "ERROR", lost_text)
    daemon.expect_log(told, "ERROR", attached_text)
    daemon.init()
    daemon.allow_mock_live = True
    daemon.lose_answers = True
    _run_bot(daemon)

    key = daemon.cli("bot", "signal-key", BOT_ID)["data"]["signal_key"]
    stream = daemon.open_stream("signal", "connect", "--key", str(key))
    stream.send(
        {"type": "signal", "symbol": SYMBOL, "side": "buy", "quantity": QUANTITY}
    )
    stream.wait_line(lambda line: line["type"] == "ack", seconds=SUBMIT_SECONDS)
    lost = wait_until(daemon.lost_answers, bool, seconds=SUBMIT_SECONDS)
    daemon.keep_answers()
    assert len(lost) == 1, lost

    trades = wait_until(lambda: _trades(daemon), bool, seconds=SUBMIT_SECONDS)
    assert trades[0] == ("failed", float(QUANTITY)), trades

    fill = stream.wait_line(lambda line: line["type"] == "fill", seconds=ATTACH_SECONDS)
    assert (fill["symbol"], fill["side"], fill["quantity"], fill["price"]) == (
        SYMBOL,
        "buy",
        QUANTITY,
        PRICE,
    )
    budget = wait_until(
        lambda: _budget(daemon),
        lambda b: b["spent"] > 0 and b["reserved"] == 0,
        seconds=SUBMIT_SECONDS,
    )
    assert budget["spent"] == pytest.approx(RESERVED), budget
    assert "untracked_reservations" not in budget
    assert _trades(daemon) == [
        ("failed", float(QUANTITY)),
        ("filled", float(QUANTITY)),
    ]
    positions = daemon.cli("bot", "positions", BOT_ID)["data"]["positions"]
    assert [(p["symbol"], p["quantity"]) for p in positions] == [(SYMBOL, QUANTITY)]
    assert daemon.tracked_orders(BOT_ID, open_only=False) == 1
    findings = wait_until(
        lambda: judge_ledger(daemon.db_path),
        lambda found: found == [],
        seconds=ATTACH_SECONDS,
    )
    assert findings == []
    assert len(daemon.lost_answers()) == 1

    daemon.cli("bot", "stop", BOT_ID)
    stream.wait_line(lambda line: line["type"] == "closed", seconds=SUBMIT_SECONDS)
    stream.finish(timeout=SUBMIT_SECONDS)
    assert daemon.stop() == 0
