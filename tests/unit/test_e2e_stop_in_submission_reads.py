"""제출 중의 정지의 시나리오가 CLI의 실제 출력을 읽는다 (#3827). 서버 없이 돈다.

시나리오의 함수를 그대로 끝까지 부른다. 데몬이 꺼져 있어도 도는 명령은 하네스가 실제
CLI로 돌린다. 데몬이 있어야 하는 명령(``RUNTIME``)과 시그널 채널은 대역이 받고, 데몬이
남길 예약과 추적 기록과 거래의 행은 제품의 서비스로 넣는다. 그래서 판정이 아니라 읽는
자리를 본다. 끝의 하나는 거절의 칸이 적는 로그의 문구를 제품의 로그와 맞춘다.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
import logging
import shutil
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from ante.bot.manager import StopCleanup
from ante.bot.signal_channel import SignalChannel
from ante.broker.mock import MockBrokerAdapter
from ante.contracts.cli_registry import all_contracts
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import OrderFailedEvent, OrderSubmittedEvent
from ante.main import _subscribe_order_tracker
from ante.strategy.registry import StrategyRegistry
from ante.trade.order_tracker import OrderTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.treasury.treasury import Treasury
from tests.e2e import harness
from tests.e2e import test_stop_in_submission as scenario
from tests.e2e.harness import DaemonHarness
from tests.e2e.judges import LogExpectation, parse_log
from tests.e2e.netguard import cancel_gate
from tests.e2e.strategies.buy_on_signal import BuyOnSignal
from tests.unit._budget_overlap_rig import BOT, LIVE, Stack, within

RUNTIME = {
    ("approval", "approve"),
    ("approval", "request"),
    ("bot", "create"),
    ("bot", "signal-key"),
    ("bot", "start"),
    ("bot", "stop"),
    ("treasury", "allocate"),
    ("treasury", "set-balance"),
}
STREAM = ("signal", "connect")
ORDER_ID = "order-1"
ORDER = {
    "account_id": scenario.ACCOUNT_ID,
    "order_id": ORDER_ID,
    "bot_id": scenario.BOT_ID,
    "strategy_id": "e2e_buy_on_signal_v0.1.0",
    "symbol": scenario.SYMBOL,
    "side": "buy",
    "quantity": float(scenario.QUANTITY),
    "price": float(scenario.PRICE),
    "order_type": "limit",
    "exchange": "TEST",
}
each_answer = pytest.mark.parametrize(
    "answer", [scenario.ACCEPTED, scenario.REFUSED], ids=["accepts", "refuses"]
)


@dataclasses.dataclass
class Services:
    """데몬이 남길 행을 쓰는 제품의 서비스."""

    bus: EventBus
    treasury: Treasury
    strategies: StrategyRegistry


class FakeDaemon:
    """데몬이 있어야 하는 명령과 채널의 답. 서비스는 부를 때마다 DB에서 새로 연다."""

    def __init__(self, env: DaemonHarness, *, stop_releases: bool = False) -> None:
        self.env = env
        self.stop_releases = stop_releases
        self.answer = scenario.ACCEPTED
        self.strategy_id = ""

    def run(self, work: Callable[[Services], Awaitable[Any]]) -> None:
        async def _run() -> None:
            db, bus = Database(str(self.env.db_path)), EventBus()
            await db.connect()
            try:
                tracker, positions = OrderTracker(db), PositionHistory(db)
                await tracker.initialize()
                await positions.initialize()
                recorder = TradeRecorder(db, positions)
                await recorder.initialize()
                recorder.subscribe(bus)
                _subscribe_order_tracker(bus, tracker)
                treasury = Treasury(
                    db, bus, account_id=scenario.ACCOUNT_ID, order_tracker=tracker
                )
                await treasury.initialize()
                strategies = StrategyRegistry(db)
                await strategies.initialize()
                await work(Services(bus, treasury, strategies))
            finally:
                await db.close()

        asyncio.run(_run())

    def boot(self) -> float:
        cash = float(scenario.INITIAL_CASH)
        self.run(lambda s: s.treasury.set_account_balance(cash))
        return 0.0

    def request(self, *args: str) -> dict[str, Any]:
        params = args[args.index("--params") + 1]
        self.strategy_id = json.loads(params)["strategy_id"]
        return {"id": "approval-1"}

    def approve(self, *_: str) -> dict[str, Any]:
        self.run(lambda s: s.strategies.adopt_via_approval(self.strategy_id))
        return {}

    def allocate(self, bot_id: str, amount: str, *_: str) -> dict[str, Any]:
        self.run(lambda s: s.treasury.allocate(bot_id, float(amount)))
        return {}

    def stop_bot(self, bot_id: str) -> dict[str, Any]:
        if self.stop_releases:
            self.run(lambda s: s.treasury.reclaim_bot_reservations(bot_id))
        return {"bot": {"status": "stopped"}, "cleanup": StopCleanup().payload()}

    def cli(self, *args: str) -> dict[str, Any]:
        answers: dict[tuple[str, str], Callable[..., dict[str, Any]]] = {
            ("approval", "approve"): self.approve,
            ("approval", "request"): self.request,
            ("bot", "signal-key"): lambda *_: {"signal_key": "k"},
            ("bot", "stop"): self.stop_bot,
            ("treasury", "allocate"): self.allocate,
        }
        answer = answers.get((args[0], args[1]), lambda *_: {})
        return {"status": "ok", "data": answer(*args[2:])}

    def send(self, message: dict[str, Any]) -> None:
        """시그널 하나를 받아 예약을 걸고 끼움에 든 제출로 적는다."""
        assert message["quantity"] == scenario.QUANTITY
        cost = float(scenario.COST)
        self.run(
            lambda s: s.treasury.reserve_for_order(scenario.BOT_ID, ORDER_ID, cost)
        )
        (self.env.order_gate_dir / cancel_gate.ENTERED).write_text("1 buy\n")

    def broker_answers(self) -> None:
        """놓인 제출의 끝: 접수면 추적 기록, 거절이면 실패의 처리."""
        accepted = self.answer is scenario.ACCEPTED
        event = (
            OrderSubmittedEvent(**ORDER, broker_order_id="B1")
            if accepted
            else OrderFailedEvent(**ORDER, error_message="거절")
        )
        self.run(lambda s: s.bus.publish(event))


class FakeStream:
    """정지가 닫은 채널의 줄. 닫힘의 앞에 다른 줄이 하나 있다."""

    LINES = (
        {"type": "order_update", "status": "submitted", "reason": ""},
        {"type": "closed", "reason": "bot_stopped"},
    )

    def __init__(self, fake: FakeDaemon) -> None:
        self.send = fake.send

    def wait_line(
        self, match: Callable[[dict[str, Any]], bool], *, seconds: float
    ) -> dict[str, Any]:
        return next(line for line in self.LINES if match(line))

    def finish(self, *, timeout: float) -> None: ...


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeDaemon]:
    """데몬만 대역인 하네스. ``cleanup``은 신호를 다루므로 부르지 않는다."""
    monkeypatch.delenv(harness.INSTALLED_BIN_ENV, raising=False)
    monkeypatch.delenv(harness.RECORD_DIR_ENV, raising=False)
    made = DaemonHarness.create()
    daemon = FakeDaemon(made)
    real_cli, real_release = made.cli, made.release_orders

    def _cli(*args: str, **kwargs: Any) -> Any:
        return daemon.cli(*args) if args[:2] in RUNTIME else real_cli(*args, **kwargs)

    def _open_stream(*args: str) -> FakeStream:
        assert args[:2] == STREAM
        return FakeStream(daemon)

    def _release() -> None:
        real_release()
        daemon.broker_answers()

    monkeypatch.setattr(made, "cli", _cli)
    monkeypatch.setattr(made, "start", daemon.boot)
    monkeypatch.setattr(made, "stop", lambda: 0)
    monkeypatch.setattr(made, "open_stream", _open_stream)
    monkeypatch.setattr(made, "release_orders", _release)
    for name in ("BALANCE_SYNC_SECONDS", "SUBMIT_SECONDS", "SETTLE_SECONDS"):
        monkeypatch.setattr(scenario, name, 0.0)
    try:
        yield daemon
    finally:
        shutil.rmtree(made.root)


def _run(fake: FakeDaemon, answer: scenario.Answer) -> None:
    """기다림의 기한은 0이다. 행은 첫 읽기의 앞에 이미 있다."""
    fake.answer = answer
    scenario.test_stopping_a_bot_keeps_the_reservation_of_a_buy_in_submission(
        fake.env, answer
    )


def _wrong_cells(error: AssertionError) -> dict[str, tuple[Any, Any]]:
    """끝의 단언이 적은 어긋난 칸마다의 (관측, 기대)."""
    said = str(error).partition("어긋난 칸: ")[2].splitlines()[0]
    return dict(ast.literal_eval(said))


@each_answer
def test_the_scenario_reads_what_the_cli_prints(
    fake: FakeDaemon, answer: scenario.Answer, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(fake, answer)
    assert "STOP-IN-SUBMISSION | 붙듦부터 놓음까지" in capsys.readouterr().out
    expected = [LogExpectation(*scenario.REFUSED_LOG)]
    refused = answer is scenario.REFUSED
    assert fake.env._expected_logs == (expected if refused else [])


def test_a_release_by_the_stop_is_read(fake: FakeDaemon) -> None:
    """정지가 예약을 풀면 그 뒤의 자금과 회수의 거래 기록의 칸이 어긋난다."""
    fake.stop_releases = True
    with pytest.raises(AssertionError) as raised:
        _run(fake, scenario.ACCEPTED)
    kept, gone = scenario.RESERVED, scenario.RELEASED
    assert _wrong_cells(raised.value) == {
        "stopped: funds": (gone, kept),
        "answered: funds": (gone, kept),
        "answered: released by the stop": (1, 0),
    }


def test_a_submission_that_was_not_held_is_noticed(fake: FakeDaemon) -> None:
    """처음부터 놓인 끼움이면 「정지 뒤에도 붙들림」의 칸만 어긋난다."""
    DaemonHarness.release_orders(fake.env)
    with pytest.raises(AssertionError) as raised:
        _run(fake, scenario.ACCEPTED)
    assert _wrong_cells(raised.value) == {
        "stopped: still held": ((1, True, 0), scenario.HELD)
    }


def test_only_what_needs_the_daemon_is_faked() -> None:
    execution = {c.path: c.execution for c in all_contracts()}
    assert {execution[path] for path in RUNTIME} == {"runtime_ipc"}
    assert execution[STREAM] == "long_running"


@pytest.mark.parametrize("more", [0, 1], ids=["that-quantity", "another-quantity"])
async def test_the_refusal_is_logged_as_the_scenario_expects(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, more: int
) -> None:
    """실제 채널과 봇과 게이트웨이와 거절하는 mock 증권사가 남기는 로그다."""
    stack = Stack(tmp_path / "ledger.db", LIVE)
    stack.broker = MockBrokerAdapter({"fill_mode": "reject"})  # type: ignore[assignment]
    stack.desk.strategy = lambda: BuyOnSignal  # type: ignore[method-assign]

    async def _validate(event: Any) -> None:
        validated = stack.validated(
            str(event.event_id), event.side, event.price, event.quantity
        )
        await stack.bus.publish(dataclasses.replace(validated, symbol=event.symbol))

    stack._validate = _validate  # type: ignore[method-assign]
    await stack.open(fund=True)
    try:
        manager = await stack.manage()
        try:
            bot = manager.get_bot(BOT)
            assert bot is not None
            said: list[dict[str, Any]] = []
            channel = SignalChannel(bot, stack.bus, bot._ctx, sink=said.append)
            signal = scenario.buy_signal(scenario.QUANTITY + more)
            await within(channel._handle_message(signal))
        finally:
            await within(manager.stop_all())
    finally:
        await stack.close()
    assert [line["type"] for line in said] == ["ack"]
    form = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    text = "\n".join(form.format(r) for r in caplog.records)
    (record,) = [r for r in parse_log(text) if r.violates]
    assert LogExpectation(*scenario.REFUSED_LOG).accepts(record) is (more == 0)
