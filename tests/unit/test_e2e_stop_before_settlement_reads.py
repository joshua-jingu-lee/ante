"""정산 전의 정지의 시나리오가 CLI의 실제 출력을 읽는다 (#3829). 서버 없이 돈다.

시나리오의 함수를 그대로 끝까지 부른다. 데몬이 꺼져 있어도 도는 명령은 하네스가 실제
CLI로 돌린다. 데몬이 있어야 하는 명령(``RUNTIME``)은 대역이 받고, 데몬이 남길 예약과
체결과 정산은 제품의 서비스가 하네스의 DB에 쓴다. 정지는 제품의 예약 회수를 부른다.
끝의 하나는 실제 끼움과 봇 관리자와 퍼블리셔로 붙들리는 발행의 수를 본다.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
import logging
import shutil
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.account.models import TradingMode, commission_rates
from ante.bot.manager import StopCleanup
from ante.bot.providers.virtual import VirtualExecutor
from ante.broker.fill_scheduler import business_date_kst
from ante.contracts.cli_registry import all_contracts
from ante.core import clock
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import (
    OrderCancelledEvent,
    OrderSubmittedEvent,
    OrderValidatedEvent,
)
from ante.main import (
    _account_fees,
    _init_fill_outbox_publisher,
    _subscribe_order_tracker,
)
from ante.strategy.registry import StrategyRegistry
from ante.trade.fill_applier import FillApplier
from ante.trade.fill_outbox import FillOutbox, FillOutboxPublisher
from ante.trade.order_tracker import OrderTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.treasury.treasury import Treasury
from tests.e2e import harness, judges
from tests.e2e import test_stop_before_settlement as scenario
from tests.e2e.harness import DaemonHarness
from tests.e2e.judges import judge_ledger
from tests.e2e.netguard import cancel_gate
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import (
    ALLOCATED,
    BOT,
    LIVE,
    VIRTUAL,
    Stack,
    signal,
    within,
)
from tests.unit._fill_reports import apply_fill
from tests.unit._readiness_gate_helpers import make_account, ready_registry

RUNTIME = {
    ("approval", "approve"),
    ("approval", "request"),
    ("bot", "create"),
    ("bot", "start"),
    ("bot", "stop"),
    ("treasury", "allocate"),
    ("treasury", "set-balance"),
}
ORDER = {
    "order_id": "order-1",
    "bot_id": scenario.BOT_ID,
    "strategy_id": "e2e_limit_buy_once_v0.1.0",
    "symbol": scenario.SYMBOL,
    "side": "buy",
    "quantity": 1.0,
    "price": float(scenario.PRICE),
    "order_type": "limit",
    "exchange": "TEST",
}
LOT = {
    **ORDER,
    "order_id": "order-2",
    "bot_id": scenario.PARTIAL.bot_id,
    "strategy_id": "e2e_limit_buy_lot_once_v0.1.0",
    "quantity": 4.0,
}
ORDERS = {scenario.BOT_ID: (ORDER, 1.0), scenario.PARTIAL.bot_id: (LOT, 2.0)}
"봇마다의 (주문, 체결 수량)."
UNRESERVED = ("R9", "예약 없음 != 예약 있음")
each_cell = pytest.mark.parametrize(
    "cell", [scenario.VIRTUAL, scenario.LIVE], ids=["virtual", "live"]
)


@dataclasses.dataclass
class Services:
    """데몬이 남길 행을 쓰는 제품의 서비스."""

    bus: EventBus
    treasury: Treasury
    strategies: StrategyRegistry
    applier: FillApplier
    publisher: FillOutboxPublisher


def _kind(cell: scenario.Cell) -> dict[str, Any]:
    return {
        "broker_type": "mock" if cell.live else "test",
        "trading_mode": TradingMode.LIVE if cell.live else TradingMode.VIRTUAL,
    }


class FakeDaemon:
    """데몬이 있어야 하는 명령의 답. 서비스는 부를 때마다 DB에서 새로 연다."""

    def __init__(self, env: DaemonHarness, *, reads_waiting: bool = True) -> None:
        self.env = env
        self.reads_waiting = reads_waiting
        self.cell = scenario.VIRTUAL
        self.strategy_id = ""
        self.down = False

    def cell_of(self, bot_id: str) -> scenario.Cell:
        return next(c for c in self.cell.together if c.bot_id == bot_id)

    def run(
        self,
        work: Callable[[Services], Awaitable[Any]],
        cell: scenario.Cell | None = None,
    ) -> None:
        """서비스를 열어 일을 하나 한다. 일이 받는 자금 관리는 그 계좌의 것이다."""

        async def _run() -> None:
            db, bus = Database(str(self.env.db_path)), EventBus()
            await db.connect()
            try:
                await work(await self._services(db, bus, cell or self.cell))
            finally:
                await db.close()

        asyncio.run(_run())

    async def _services(
        self, db: Database, bus: EventBus, cell: scenario.Cell
    ) -> Services:
        outbox, positions = FillOutbox(db), PositionHistory(db)
        tracker = OrderTracker(db, outbox=outbox if self.reads_waiting else None)
        for service in (outbox, tracker, positions):
            await service.initialize()
        recorder = TradeRecorder(db, positions)
        await recorder.initialize()
        recorder.subscribe(bus)
        _subscribe_order_tracker(bus, tracker)
        treasuries = {
            one.account_id: await self._treasury(db, bus, tracker, one)
            for one in self.cell.together
        }
        treasury = treasuries[cell.account_id]
        strategies = StrategyRegistry(db)
        await strategies.initialize()
        publisher = FillOutboxPublisher(outbox=outbox, eventbus=bus)
        account = dataclasses.replace(
            make_account(cell.account_id, **_kind(cell)),
            buy_commission_rate=Decimal(str(harness.BUY_RATE)),
            sell_commission_rate=Decimal(str(harness.SELL_RATE)),
        )
        accounts: Any = SimpleNamespace(
            get=AsyncMock(return_value=account),
            peek_status=lambda _: account.status,
            commission_rates=lambda _: commission_rates(account),
        )
        applier = FillApplier(
            db=db,
            order_tracker=tracker,
            position_history=positions,
            eventbus=bus,
            outbox=outbox,
            publisher=publisher,
            fees=partial(_account_fees, accounts),
        )
        if not cell.live:
            executor = VirtualExecutor(
                bus,
                runtime_readiness=ready_registry(cell.account_id, **_kind(cell)),
                account_service=accounts,
                fill_applier=applier,
            )
            executor.register_bot(scenario.BOT_ID)
            executor.subscribe()
        return Services(bus, treasury, strategies, applier, publisher)

    async def _treasury(
        self, db: Database, bus: EventBus, tracker: OrderTracker, cell: scenario.Cell
    ) -> Treasury:
        kind = _kind(cell)
        treasury = Treasury(
            db,
            bus,
            account_id=cell.account_id,
            buy_commission_rate=harness.BUY_RATE,
            order_tracker=tracker,
            runtime_readiness=ready_registry(cell.account_id, **kind),
        )
        await treasury.initialize()
        return treasury

    def boot(self) -> float:
        """처음이면 잔고를 넣고, 멈췄다 다시 뜬 것이면 제품의 기동의 재전달을 부른다."""
        if self.down:
            self.down = False
            self.run(self._redeliver)
            return 0.0
        cash = float(scenario.INITIAL_CASH)
        for cell in self.cell.together:
            self.run(lambda s: s.treasury.set_account_balance(cash), cell)
        return 0.0

    async def _redeliver(self, s: Services) -> None:
        try:
            await _init_fill_outbox_publisher(
                SimpleNamespace(fill_outbox_publisher=s.publisher)  # type: ignore[arg-type]
            )
        finally:
            await s.publisher.stop()

    def stop(self) -> int:
        self.down = True
        return 0

    def request(self, *args: str) -> dict[str, Any]:
        params = args[args.index("--params") + 1]
        self.strategy_id = json.loads(params)["strategy_id"]
        return {"id": "approval-1"}

    def approve(self, *_: str) -> dict[str, Any]:
        self.run(lambda s: s.strategies.adopt_via_approval(self.strategy_id))
        return {}

    def allocate(self, bot_id: str, amount: str, *_: str) -> dict[str, Any]:
        cell = self.cell_of(bot_id)
        self.run(lambda s: s.treasury.allocate(bot_id, float(amount)), cell)
        return {}

    def _enter(self) -> None:
        """끼움에 든 발행 한 줄. 퍼블리셔는 하나를 붙든 동안 다음 것을 내지 않는다."""
        if self.cell.live and self.env.settle_entries():
            return
        with (self.env.settle_gate_dir / cancel_gate.ENTERED).open("a") as fh:
            fh.write("1 fill\n")

    def start_bot(self, bot_id: str) -> dict[str, Any]:
        """매수 하나가 체결로 기록되고 그 발행이 끼움에 든다."""
        cell = self.cell_of(bot_id)
        self.run(lambda s: self._buy(s, cell), cell)
        self._enter()
        return {}

    async def _buy(self, s: Services, cell: scenario.Cell) -> None:
        fields, filled = ORDERS[cell.bot_id]
        order = {**fields, "account_id": cell.account_id}
        if cell.live:
            price = float(scenario.PRICE)
            amount = price * order["quantity"]
            assert await s.treasury.reserve_for_order(
                cell.bot_id,
                order["order_id"],
                amount + amount * s.treasury.buy_commission_rate,
            )
            await s.bus.publish(OrderSubmittedEvent(**order, broker_order_id="B1"))
            applied = await apply_fill(
                s.applier,
                account_id=cell.account_id,
                broker_order_id="B1",
                observed_cumulative=filled,
                avg_price=price,
                submitted_date=business_date_kst(clock.now(UTC)),
            )
            assert applied == filled
            return

        async def cut(_event: Any) -> None:
            raise RuntimeError("끊긴 발행")

        s.applier.publish_direct = cut  # type: ignore[method-assign]
        await s.bus.publish(OrderValidatedEvent(**order))

    def stop_bot(self, bot_id: str) -> dict[str, Any]:
        """부분 체결로 열려 있는 주문은 취소가 접수되고, 그 뒤 닫힌 예약을 회수한다."""
        cell = self.cell_of(bot_id)
        cancelled = int(cell is scenario.PARTIAL)

        async def stop(s: Services) -> None:
            if cancelled:
                await s.bus.publish(
                    OrderCancelledEvent(
                        account_id=cell.account_id, order_id="order-2", bot_id=bot_id
                    )
                )
            await s.treasury.reclaim_bot_reservations(bot_id)

        self.run(stop, cell)
        if not self.cell.live:
            self._enter()
        cleanup = StopCleanup(cancelled=cancelled).payload()
        return {"bot": {"status": "stopped"}, "cleanup": cleanup}

    def settle(self) -> None:
        """놓인 발행. 멈춰 있으면 다음 기동이 한다."""
        if self.down:
            return
        self.run(lambda s: s.publisher.catch_up_once())

    def cli(self, *args: str) -> dict[str, Any]:
        answers: dict[tuple[str, str], Callable[..., dict[str, Any]]] = {
            ("approval", "approve"): self.approve,
            ("approval", "request"): self.request,
            ("bot", "start"): self.start_bot,
            ("bot", "stop"): self.stop_bot,
            ("treasury", "allocate"): self.allocate,
        }
        answer = answers.get((args[0], args[1]), lambda *_: {})
        return {"status": "ok", "data": answer(*args[2:])}


@pytest.fixture
def fake(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> Iterator[FakeDaemon]:
    """데몬만 대역인 하네스. ``cleanup``은 신호를 다루므로 부르지 않는다."""
    monkeypatch.delenv(harness.INSTALLED_BIN_ENV, raising=False)
    monkeypatch.delenv(harness.RECORD_DIR_ENV, raising=False)
    made = DaemonHarness.create()
    daemon = FakeDaemon(made)
    real_cli, real_release = made.cli, made.release_settlements

    def _cli(*args: str, **kwargs: Any) -> Any:
        return daemon.cli(*args) if args[:2] in RUNTIME else real_cli(*args, **kwargs)

    def _records() -> list[SimpleNamespace]:
        return [
            SimpleNamespace(logger=r.name, message=r.getMessage())
            for r in caplog.records
        ]

    def _release() -> None:
        real_release()
        daemon.settle()

    monkeypatch.setattr(made, "cli", _cli)
    monkeypatch.setattr(made, "start", daemon.boot)
    monkeypatch.setattr(made, "stop", daemon.stop)
    monkeypatch.setattr(made, "last_boot_records", _records)
    caplog.set_level(logging.INFO, logger="ante.main")
    monkeypatch.setattr(made, "release_settlements", _release)
    for name in ("BALANCE_SYNC_SECONDS", "SETTLE_SECONDS"):
        monkeypatch.setattr(scenario, name, 0.0)
    try:
        yield daemon
    finally:
        shutil.rmtree(made.root)


def _run(fake: FakeDaemon, cell: scenario.Cell) -> None:
    """기다림의 기한은 0이다. 행은 첫 읽기의 앞에 이미 있다."""
    fake.cell = cell
    scenario.test_stopping_a_bot_keeps_the_reservation_of_a_buy_before_its_settlement(
        fake.env, dataclasses.replace(cell, seconds=0.0)
    )


def _wrong_cells(error: AssertionError) -> dict[str, tuple[Any, Any]]:
    """끝의 단언이 적은 어긋난 칸마다의 (관측, 기대)."""
    said = str(error).partition("어긋난 칸: ")[2].splitlines()[0]
    return dict(ast.literal_eval(said))


@each_cell
def test_the_scenario_reads_what_the_cli_prints(
    fake: FakeDaemon, cell: scenario.Cell, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(fake, cell)
    assert "STOP-BEFORE-SETTLEMENT | 붙듦부터 놓음까지" in capsys.readouterr().out
    assert judge_ledger(fake.env.db_path) == []


@each_cell
def test_a_release_by_the_stop_is_read(fake: FakeDaemon, cell: scenario.Cell) -> None:
    """회수가 발행 대기를 읽지 않으면 정지 뒤의 자금과 회수의 거래 기록이 어긋난다."""
    fake.reads_waiting = False
    with pytest.raises(AssertionError) as raised:
        _run(fake, cell)
    kept = scenario.PARTIAL.spent
    partial = {
        "partial stopped: funds": (
            scenario.RELEASED,
            (kept, scenario.ALLOCATION - kept, 0),
        ),
        "partial stopped: ledger": ([UNRESERVED] * 2, []),
    }
    assert _wrong_cells(raised.value) == {
        "stopped: funds": (scenario.RELEASED, scenario.RESERVED),
        "stopped: released by the stop": (1, 0),
        "settled: released by the stop": (1, 0),
        **(partial if cell.live else {}),
    }
    assert judge_ledger(fake.env.db_path) == []


def test_a_delivery_that_was_not_held_is_noticed(fake: FakeDaemon) -> None:
    """처음부터 놓인 끼움이면 「정지 뒤에도 붙들림」의 칸만 어긋난다."""
    DaemonHarness.release_settlements(fake.env)
    with pytest.raises(AssertionError) as raised:
        _run(fake, scenario.LIVE)
    assert _wrong_cells(raised.value) == {
        "stopped: still held": ((1, True, 0), scenario.LIVE.held)
    }


def _run_shutdown(fake: FakeDaemon) -> None:
    scenario.test_a_server_stopped_before_the_settlement_keeps_the_reservation(fake.env)


def test_the_shutdown_scenario_reads_what_the_cli_prints(fake: FakeDaemon) -> None:
    _run_shutdown(fake)
    assert judge_ledger(fake.env.db_path) == []


def test_a_release_before_the_shutdown_is_read(fake: FakeDaemon) -> None:
    """회수가 발행 대기를 읽지 않으면 멈춘 뒤의 자금과 회수의 거래 기록이 어긋난다."""
    fake.reads_waiting = False
    with pytest.raises(AssertionError) as raised:
        _run_shutdown(fake)
    assert _wrong_cells(raised.value) == {
        "down: funds": (scenario.RELEASED, scenario.RESERVED),
        "down: ledger": ([UNRESERVED], []),
        "booted: released by the stop": (1, 0),
    }


def test_a_judge_that_refuses_the_reservation_is_noticed(
    fake: FakeDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4가 정산을 기다리는 예약을 받지 않으면 멈춘 DB의 등식의 칸만 어긋난다."""
    old = "WHEN EXISTS ("
    query = judges.LEDGER_QUERIES["R4"]
    assert query.count(old) == 1
    refusing = query.replace(old, "WHEN 0 AND EXISTS (")
    monkeypatch.setitem(judges.LEDGER_QUERIES, "R4", refusing)
    with pytest.raises(AssertionError) as raised:
        _run_shutdown(fake)
    said = ("R4", "추적 없음 != open|partially_filled|expired")
    assert _wrong_cells(raised.value) == {"down: ledger": ([said], [])}


def test_only_what_needs_the_daemon_is_faked() -> None:
    execution = {c.path: c.execution for c in all_contracts()}
    assert {execution[path] for path in RUNTIME} == {"runtime_ipc"}


@pytest.mark.parametrize(
    ("mode", "cell"),
    [(VIRTUAL, scenario.VIRTUAL), (LIVE, scenario.LIVE)],
    ids=["virtual", "live"],
)
async def test_the_gate_holds_as_many_deliveries_as_the_scenario_expects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, cell: scenario.Cell
) -> None:
    """정지 앞과 뒤에 끼움에 든 발행의 수. 붙든 동안 예약이 남고 놓으면 정산된다."""
    gate = tmp_path / "gate"
    gate.mkdir()
    (targets,) = [t for name, _, t in cancel_gate.GATES if "SETTLE" in name]
    for owner in (FillOutboxPublisher, FillApplier):
        for _, cls, name in targets:
            if owner.__name__ == cls:
                monkeypatch.setattr(owner, name, owner.__dict__[name])
    cancel_gate.install_all(targets, gate, None)

    def entered() -> int:
        path = gate / cancel_gate.ENTERED
        return len(path.read_text().splitlines()) if path.exists() else 0

    price = float(scenario.PRICE)
    stack = await Stack(tmp_path / "ledger.db", mode).open(fund=True)
    try:
        manager = await stack.manage()
        await stack.publisher.start()
        stack.desk.signals = [signal("buy", price)]
        stack.desk.gate.set()
        if mode == LIVE:
            await until(lambda: stack.tracker._open_cache, "주문이 추적된다")
            await stack.fill_open()
        before, after = cell.entries
        await until(lambda: entered() == before, "첫 발행이 붙들렸다")
        held = stack.treasury.get_reservations(BOT)
        assert len(held) == 1
        await within(manager.stop_bot(BOT))
        await until(lambda: entered() == after, "정지 뒤의 발행이 붙들렸다")
        assert stack.treasury.get_reservations(BOT) == held
        (gate / cancel_gate.RELEASE).touch()
        await until(lambda: not stack.treasury.get_reservations(BOT), "정산됐다")
        assert entered() == after
        assert stack.treasury.get_available(BOT) == pytest.approx(
            ALLOCATED - cell.spent
        )
    finally:
        (gate / cancel_gate.RELEASE).touch()
        try:
            if stack.manager is not None:
                await within(stack.manager.stop_all())
        finally:
            await stack.close()
