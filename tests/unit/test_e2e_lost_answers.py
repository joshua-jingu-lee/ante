"""제출의 답을 버리는 끼움과, 그것으로 도는 e2e의 기대 (#3945 V10). 서버 없이 돈다."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ante.broker.exceptions import ORDER_OUTCOME_UNKNOWN, APIError
from ante.broker.mock import MockBrokerAdapter
from ante.core import clock
from ante.eventbus.events import OrderFailedEvent, OrderSubmittedEvent
from tests.e2e import harness
from tests.e2e.harness import DaemonHarness
from tests.e2e.judges import LogExpectation, judge_ledger, parse_log
from tests.e2e.netguard import cancel_gate
from tests.e2e.test_lost_answer import ERRORS
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    LOT,
    SYMBOL,
    Hands,
    signal,
)
from tests.unit._unanswered_rig import DAY

PID = os.getpid()
REMINDER = "주문 접수 여부 미상"
"여섯 시간이 지나야 나는 알림. 시나리오는 몇 분이라 닿지 않는다."


def _broker(tmp_path: Path) -> type[MockBrokerAdapter]:
    """답을 버리는 끼움을 씌운 실제 mock 증권사."""

    class Broker(MockBrokerAdapter):
        place_order = MockBrokerAdapter.place_order

    cancel_gate.install_loss(Broker, tmp_path, str(tmp_path / "pids"))
    return Broker


async def test_the_order_is_accepted_and_only_its_answer_is_lost(
    tmp_path: Path,
) -> None:
    broker = _broker(tmp_path)({"default_price": 1000.0, "initial_cash": 1e6})
    with pytest.raises(APIError) as raised:
        await broker.place_order(SYMBOL, "buy", 3.0)
    assert raised.value.error_code == ORDER_OUTCOME_UNKNOWN
    [row] = await broker.get_order_history()
    lines = (tmp_path / cancel_gate.ENTERED).read_text().splitlines()
    assert lines == [f"{PID} {row['order_id']}"]
    (tmp_path / cancel_gate.RELEASE).touch()
    answer = await broker.place_order(SYMBOL, "buy", 1.0)
    assert answer in {row["order_id"] for row in await broker.get_order_history()}
    assert (tmp_path / cancel_gate.ENTERED).read_text().splitlines() == lines


def test_a_class_without_the_function_leaves_no_marker(tmp_path: Path) -> None:
    with pytest.raises(cancel_gate.CancelGateError):
        cancel_gate.install_loss(type("B", (), {}), tmp_path, str(tmp_path / "pids"))
    assert list(tmp_path.iterdir()) == []


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[DaemonHarness]:
    monkeypatch.delenv(harness.INSTALLED_BIN_ENV, raising=False)
    monkeypatch.delenv(harness.RECORD_DIR_ENV, raising=False)
    made = DaemonHarness.create()
    try:
        yield made
    finally:
        made._close_log()
        shutil.rmtree(made.root, ignore_errors=True)


@pytest.mark.parametrize("on", [False, True])
def test_a_child_loses_answers_only_when_it_is_on(env: DaemonHarness, on: bool) -> None:
    env.lose_answers = on
    code = (
        "import json, os\n"
        "from ante.broker.mock import MockBrokerAdapter as b\n"
        "print(json.dumps([os.getpid(), hasattr(b.place_order, '__wrapped__')]))"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        env=env.env(),
        cwd=env.work_dir,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    pid, wrapped = json.loads(done.stdout)
    assert (wrapped, env.lost_answer_pids()) == (on, {pid} if on else set())
    env.daemon_pid = pid
    env._check_holds()
    env.lose_answers = not on
    with pytest.raises(harness.HarnessError, match="답을 버리는 끼움"):
        env._check_holds()


@pytest.mark.parametrize("nights", [0, 1], ids=["같은 날", "자정을 넘김"])
async def test_the_ledger_of_the_scenario_ends_the_same_over_midnight(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, nights: int
) -> None:
    """실제 mock 증권사의 내역으로 붙는다. 시나리오가 기대하는 장부와 오류 로그다."""
    hands = Hands(tmp_path / "ledger.db")
    manual = hands.clock
    config: dict[str, Any] = {"default_price": 1000.0, "initial_cash": 1e7}
    with clock.use_clock(manual), caplog.at_level(logging.ERROR):
        broker = _broker(tmp_path)(config)
        await broker.connect()
        hands.broker = broker
        desk = await hands.boot()
        try:
            await desk.give(signal("limit"))
            [failed] = desk.seen[OrderFailedEvent]
            assert failed.error_code == ORDER_OUTCOME_UNKNOWN
            assert list(desk.reserved()) == [failed.order_id]
            manual.advance(nights * DAY + 60.0)
            await desk.poll()
            [submitted] = desk.seen[OrderSubmittedEvent]
            number = (tmp_path / cancel_gate.ENTERED).read_text().split()[1]
            assert submitted.broker_order_id == number
            assert desk.reserved() == {}
            await desk.poll()
            rows = await desk.db.fetch_all("SELECT status, quantity FROM trades")
            assert sorted((r["status"], r["quantity"]) for r in rows) == [
                ("failed", LOT),
                ("filled", LOT),
            ]
            assert desk.tracker.submissions.left(ACCOUNT) == []
            assert desk.treasury.get_budget(BOT) is not None
        finally:
            await desk.shut()
    text = "\n".join(
        f"2026-01-01 00:00:00,000 [{r.levelname}] {r.name}: {r.getMessage()}"
        for r in caplog.records
        if r.levelno >= logging.ERROR
    )
    found = [record for record in parse_log(text) if REMINDER not in record.message]
    expected = [LogExpectation(name, "ERROR", pattern) for name, pattern in ERRORS]
    assert len(found) == len(expected)
    assert all(e.accepts(r) for e, r in zip(expected, found, strict=True))
    assert judge_ledger(desk.path) == []
