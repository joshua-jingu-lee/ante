"""서버가 다시 뜰 때 저장된 바라는 상태와 사유로 봇을 세운다 — 기동의 매트릭스 (#3718).

행 M은 이슈 #3718의 「바뀌는 동작의 표」의 행이다. 칸마다 실제 SQLite 파일 하나 위에
관리자를 세워 봇을 그 행의 상황으로 두고, 관리자를 ``stop_all`` 로 닫은 뒤 같은 DB로 새
관리자를 세워 ``restore_bots`` 를 돈다(기동을 흉내 내지 않는다). 기대는 표의 글에서
끌어낸다: 기동 뒤의 상태, 멈춘 사유, 시작의 답, 삭제의 완료. 시간은 관리자에 주입한
가짜 시계뿐이고, 증권사는 취소를 받아 적는 가짜 구독자다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from ante.account.errors import AccountHasActiveBotsError, AccountSuspendedError
from ante.account.models import Account, AccountStatus
from ante.account.service import AccountService
from ante.bot import BotConfig, BotManager, BotStatus
from ante.bot.desired_store import DesiredStore
from ante.bot.exceptions import BotError, BotNotFoundError, BotStateConflict
from ante.bot.lifecycle import Desired, IntentReason, Reason, Stage
from ante.bot.signal_key import SignalKeyManager
from ante.broker.exceptions import APIError
from ante.broker.fill_scheduler import business_date_kst
from ante.contracts.ipc_client_errors import IPCServerNotRunningError
from ante.core import Database, clock
from ante.eventbus import EventBus
from ante.eventbus.events import (
    BotStartedEvent,
    BotStopEvent,
    NotificationEvent,
    OrderCancelEvent,
)
from ante.gateway import APIGateway
from ante.gateway.stop_order import StopOrderManager
from ante.member.models import Member
from ante.strategy import Strategy, StrategyContext, StrategyMeta
from ante.strategy.registry import StrategyRegistry
from ante.strategy.snapshot import StrategySnapshot
from ante.trade.order_tracker import OrderTracker
from ante.treasury import Treasury
from ante.treasury.manager import TreasuryManager
from tests.unit import test_bot_manager_supervised as managed
from tests.unit._bot_supervisor_fakes import ParkedClock, stop_all_waiting
from tests.unit.test_account_suspend_all_blocks_first import _buy, _rule_engine
from tests.unit.test_bot_desired_save import HeldDb
from tests.unit.test_bot_supervised_account import spy_cleanups

ACCT = managed.ACCT
BOT = managed.BOT
OTHER = managed.OTHER
QUICK = 5.0
CLEANUP_TITLE = managed.CLEANUP_TITLE

_SOURCE = """
import asyncio

from ante.strategy import Strategy, StrategyMeta


class Boot_{name}(Strategy):
    meta = StrategyMeta(name="{name}", version="1.0.0", description="boot")

    async def on_step(self, context):
        await asyncio.Event().wait()
        return []
"""

_MASTER = Member(
    member_id="test-master",
    type="human",
    role="master",
    org="default",
    name="Test Master",
    status="active",
)


class Factory:
    """컨텍스트 팩토리 대역: 만든 봇의 ID를 적는다."""

    def __init__(self) -> None:
        self.created: list[str] = []

    def create(self, config: BotConfig) -> StrategyContext:
        self.created.append(config.bot_id)
        return StrategyContext(
            bot_id=config.bot_id,
            data_provider=managed.FakeDataProvider(),
            portfolio=managed.FakePortfolioView(),
            order_view=managed.FakeOrderView(),
        )


class LostAtExit(HeldDb):
    """붙든 쓰기를 놓을 때 DB에 쓰지 않는다 — 프로세스가 끝나 닿지 못한 쓰기."""

    lost = False

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        if self.only is None or params[:1] == (self.only,):
            self.entered += 1
            if self.holds:
                await self.holds.pop(0).wait()
                if self.lost:
                    return
        await self.db.execute(sql, params)


class Server:
    """한 번의 서버: 같은 DB 위의 새 버스, 추적기, 스탑 관리자, 계좌, 예산, 관리자.

    ``broker_down`` 이면 취소를 받아 적기만 하고 주문을 닫지 않는다(증권사에 연결되지
    않은 기동). ``cancel_gate`` 가 있으면 그 관문이 열릴 때까지 취소가 멈추고, 닫는
    중에 열린 취소는 주문을 닫지 않는다.
    """

    def __init__(self, db: Database, *, broker_down: bool = False) -> None:
        self.db = db
        self.bus = EventBus()
        self.clock = ParkedClock()
        self.tracker = OrderTracker(db=db)
        self.stops = StopOrderManager(eventbus=self.bus)
        self.treasuries = TreasuryManager(db=db, eventbus=self.bus)
        self.accounts = AccountService(db=db, eventbus=self.bus)
        self.factory = Factory()
        self.broker_down = broker_down
        self.cancel_gate: asyncio.Event | None = None
        self.cancel_seen: list[str] = []
        self.log: list[Any] = []
        self.pending: list[asyncio.Future[Any]] = []
        self.held: LostAtExit | None = None
        self.closing = False
        self.closed = False

    async def open(self) -> None:
        await self.accounts.initialize()
        await self.tracker.initialize()
        self.stops.start()
        self.treasury = Treasury(
            db=self.db, eventbus=self.bus, account_id=ACCT, order_tracker=self.tracker
        )
        await self.treasury.initialize()
        self.treasuries._treasuries[ACCT] = self.treasury
        self.manager = BotManager(
            eventbus=self.bus,
            db=self.db,
            context_factory=self.factory,  # type: ignore[arg-type]
            account_service=self.accounts,
            treasury_manager=self.treasuries,
            order_tracker=self.tracker,
            sleep=self.clock.sleep,
        )
        self.manager.set_stop_order_manager(self.stops)
        self.registered: list[tuple[str, BotStatus, BotStatus]] = []
        register = self.manager._register_supervised

        def recorded(*args: Any) -> Any:
            bot = register(*args)
            shown = self.manager._supervisors[bot.bot_id].state.shown
            self.registered.append((bot.bot_id, bot.status, shown))
            return bot

        self.manager._register_supervised = recorded  # type: ignore[method-assign]
        await self.manager.initialize()
        for kind in (NotificationEvent, OrderCancelEvent, BotStartedEvent):
            self.bus.subscribe(kind, self._record)
        self.bus.subscribe(OrderCancelEvent, self._cancel)

    async def _record(self, event: object) -> None:
        self.log.append(event)

    async def _cancel(self, event: OrderCancelEvent) -> None:
        self.cancel_seen.append(event.order_id)
        if self.cancel_gate is not None:
            await self.cancel_gate.wait()
        if not self.broker_down and not self.closing:
            await self.tracker.mark_terminal(event.order_id, "cancelled")

    def notes(self, title: str) -> list[NotificationEvent]:
        return [
            e for e in self.log if isinstance(e, NotificationEvent) and e.title == title
        ]

    def started(self) -> list[BotStartedEvent]:
        return [e for e in self.log if isinstance(e, BotStartedEvent)]

    def sup(self, bot_id: str = BOT) -> Any:
        return self.manager._supervisors[bot_id]

    def hold_saves(self, bot_id: str = BOT) -> LostAtExit:
        """그 봇의 바라는 상태의 쓰기를 붙들 수 있게 한다(봇을 만들기 전에 부른다).

        닫을 때 놓인 붙든 쓰기는 DB에 닿지 않는다.
        """
        self.held = LostAtExit(self.db, only=bot_id)
        self.manager._desired = DesiredStore(self.held)  # type: ignore[arg-type]
        return self.held

    async def create(
        self, strategy: type[Strategy], strategy_id: str, bot_id: str = BOT, **kw: Any
    ) -> None:
        values = {
            "step_timeout_seconds": managed.RUN_TIMEOUT,
            "restart_cooldown_seconds": managed.COOLDOWN,
            "max_restart_attempts": 2,
            **kw,
        }
        config = BotConfig(
            bot_id=bot_id, strategy_id=strategy_id, account_id=ACCT, **values
        )
        await asyncio.wait_for(
            self.manager.create_bot(config, strategy, self.factory.create(config)),
            QUICK,
        )

    async def start(self, bot_id: str = BOT, *, running: bool = True) -> None:
        """시작의 답을 받는다. ``running`` 이면 실행 중이 될 때까지 기다린다."""
        await asyncio.wait_for(self.manager.start_bot(bot_id), QUICK)
        if running:
            await until(lambda: self.sup(bot_id).state.stage is Stage.RUNNING)

    async def seed(self, order_id: str, bot_id: str = BOT) -> None:
        await self.tracker.open(
            order_id=order_id,
            account_id=ACCT,
            bot_id=bot_id,
            strategy_id=f"s-{bot_id}",
            broker_order_id=f"bk-{order_id}",
            symbol="005930",
            side="buy",
            order_type="limit",
            ordered_qty=10,
            submitted_date=business_date_kst(clock.now(UTC)),
            order_price=10_000.0,
        )

    async def settled(self, bot_id: str = BOT) -> None:
        """앞선 사건(기동의 효과 포함)을 감독자가 모두 넘겼다는 닻."""
        assert await asyncio.wait_for(self.sup(bot_id).edit(_noop), QUICK) is None

    def _release(self) -> None:
        self.closing = True
        if self.cancel_gate is not None:
            self.cancel_gate.set()
        if self.held is not None:
            self.held.lost = True
            self.held.release()
        for strategy in managed.Swallow.made:
            strategy.release.set()

    async def cut(
        self, fire: Callable[[], None], closing: asyncio.Future[Any] | None = None
    ) -> None:
        """상한이 남은 정리를 끊게 닫는다. ``fire`` 는 칸이 준 상한의 깨움이다."""
        if closing is None:
            closing = asyncio.ensure_future(self.manager.stop_all())

        async def drive() -> None:
            while not closing.done():
                self.clock.wake_others()
                if any(kind == "cap" for _, kind in self.clock.describe()):
                    fire()
                await asyncio.sleep(0)

        try:
            await asyncio.wait_for(drive(), QUICK)
            closing.result()
        finally:
            await self._finish()

    async def close(self) -> None:
        """붙든 것을 모두 놓고 닫는다. 정리가 실패해도 스탑 관리자를 멈춘다."""
        if self.closed:
            return
        try:
            self._release()
            await stop_all_waiting(self.manager, self.clock)
        finally:
            await self._finish()

    async def _finish(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self._release()
            if self.pending:
                await asyncio.wait_for(
                    asyncio.gather(*self.pending, return_exceptions=True), QUICK
                )
        finally:
            await self.stops.stop()


async def _noop() -> None:
    """앞선 사건을 다 넘긴 뒤 쉼임을 알리는 빈 편집."""


async def until(condition: Callable[[], object], seconds: float = QUICK) -> None:
    """조건이 참이 될 때까지 차례를 넘긴다. 실제 시간의 상한을 넘으면 실패."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not condition():
        if loop.time() > end:
            raise AssertionError(f"{seconds}초 안에 조건이 서지 않았다")
        await asyncio.sleep(0)


class Boots:
    """같은 DB 파일 위의 서버들. 다음 서버를 세우기 전에 앞의 서버를 닫는다."""

    def __init__(self, tmp_path: Path, db: Database) -> None:
        self.tmp_path = tmp_path
        self.path = tmp_path / "boot.db"
        self.db = db
        self.servers: list[Server] = []
        self.strategies: dict[str, Path] = {}

    @property
    def now(self) -> Server:
        return self.servers[-1]

    async def first(self) -> Server:
        server = await self._open()
        await server.accounts.create(
            Account(
                account_id=ACCT,
                name="계좌",
                exchange="KRX",
                currency="KRW",
                broker_type="test",
                status=AccountStatus.ACTIVE,
                credentials={"app_key": "test", "app_secret": "test"},
            )
        )
        return server

    async def register(self, name: str) -> str:
        """등록된 전략 파일 하나(기동이 이 파일에서 전략을 불러온다)."""
        folder = self.tmp_path / "strategies"
        folder.mkdir(exist_ok=True)
        path = folder / f"{name}.py"
        path.write_text(_SOURCE.format(name=name), "utf-8")
        registry = StrategyRegistry(self.db)
        await registry.initialize()
        record = await registry.register(
            path, StrategyMeta(name=name, version="1.0.0", description="boot")
        )
        self.strategies[record.strategy_id] = path
        return record.strategy_id

    async def _open(self, **kw: Any) -> Server:
        server = Server(self.db, **kw)
        self.servers.append(server)
        await server.open()
        return server

    async def restart(
        self,
        *,
        cut: Callable[[], None] | None = None,
        before_boot: Callable[[Server], Any] | None = None,
    ) -> Server:
        """지금의 서버를 닫고(``cut`` 이 있으면 그것으로 상한을 깨워 끊게) 새 서버를
        세워 기동한다."""
        managed.Calls.starts = managed.Calls.stops = managed.Calls.steps = 0
        if cut is not None:
            await self.now.cut(cut)
        else:
            await self.now.close()
        return await self.boot(before_boot=before_boot)

    async def boot(
        self, *, before_boot: Callable[[Server], Any] | None = None, **kw: Any
    ) -> Server:
        server = await self._open(**kw)
        if before_boot is not None:
            before_boot(server)
        await asyncio.wait_for(server.manager.restore_bots(), QUICK)
        for bot_id, status, shown in server.registered:
            assert status is shown, f"{bot_id}: 봇 {status}, 감독자 {shown}"
        return server

    async def row(self, bot_id: str = BOT) -> tuple[str, str, int] | None:
        found = await self.db.fetch_one(
            "SELECT desired, reason, ran FROM bot_desired WHERE bot_id = ?", (bot_id,)
        )
        if found is None:
            return None
        return (found["desired"], found["reason"], found["ran"])

    async def bots_status(self, bot_id: str = BOT) -> str | None:
        found = await self.db.fetch_one(
            "SELECT status FROM bots WHERE bot_id = ?", (bot_id,)
        )
        return None if found is None else found["status"]


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    managed.Calls.starts = managed.Calls.stops = managed.Calls.steps = 0
    managed.Swallow.made = []


@pytest.fixture
async def boots(tmp_path: Path) -> AsyncIterator[Boots]:
    db = Database(str(tmp_path / "boot.db"))
    await db.connect()
    made = Boots(tmp_path, db)
    try:
        yield made
    finally:
        try:
            for server in made.servers:
                if not server.closed:
                    try:
                        await server.close()
                    except Exception:
                        await server._finish()
        finally:
            await asyncio.wait_for(db.close(), QUICK)


def _info(server: Server, bot_id: str = BOT) -> dict[str, Any]:
    bot = server.manager.get_bot(bot_id)
    assert bot is not None, f"{bot_id}가 목록에 없다"
    return bot.get_info()


def _shown(server: Server, bot_id: str = BOT) -> tuple[str, str | None]:
    info = _info(server, bot_id)
    return info["status"], info["stop_reason"]


async def _running(
    boots: Boots, strategy: type[Strategy] = managed.Idle, **kw: Any
) -> Server:
    """시작한 봇 하나. 곧 실패하는 전략이면 실행 중을 기다리지 않는다."""
    server = await boots.first()
    await server.create(strategy, await boots.register("s1"), **kw)
    await server.start(running=strategy is managed.Idle)
    return server


async def _delete_cut_by_shutdown(boots: Boots, *, ran: bool = False) -> Server:
    """삭제의 열린 주문 취소 단계에서 서버 종료의 상한이 삭제를 끊는다."""
    server = await boots.first()
    await server.create(managed.Idle, await boots.register("s1"))
    if ran:
        await server.start()
    await server.seed("ord-1")
    server.cancel_gate = asyncio.Event()
    server.pending.append(asyncio.ensure_future(server.manager.delete_bot(BOT)))
    await until(lambda: server.cancel_seen == ["ord-1"])
    return server


async def test_m1_a_bot_that_never_ran_comes_back_created(boots: Boots) -> None:
    server = await boots.first()
    await server.create(managed.Idle, await boots.register("s1"))

    after = await boots.restart()
    await after.settled()

    assert _shown(after) == ("created", None)
    assert after.started() == []
    await after.start()
    assert after.sup().state.stage is Stage.RUNNING


async def test_m2_a_running_bot_comes_back_stopped_for_server_restart(
    boots: Boots,
) -> None:
    await _running(boots)

    after = await boots.restart()
    await after.settled()

    assert _shown(after) == ("stopped", "server_restart")
    assert after.sup().state.stage is Stage.IDLE
    assert after.manager.get_bot(BOT)._run.task is None
    assert managed.Calls.starts == 0
    assert after.started() == []
    assert _info(after)["stopped_at"] is None
    assert await boots.row() == ("stop", "server_restart", 1)


async def test_m3_a_bot_in_restart_wait_comes_back_stopped_without_its_count(
    boots: Boots,
) -> None:
    server = await _running(boots, managed.FailOnce)
    await until(lambda: server.sup().state.stage is Stage.RESTART_WAIT)
    assert _info(server)["status"] == "error"

    after = await boots.restart()
    await after.settled()

    assert _shown(after) == ("stopped", "server_restart")
    assert after.manager.get_restart_count(BOT) == 0
    assert _info(after)["error_message"] is None
    assert managed.Calls.starts == 0


@pytest.mark.parametrize(
    "reason",
    [
        IntentReason.COMMAND,
        IntentReason.APPROVAL,
        IntentReason.TELEGRAM,
        IntentReason.RULE_ENGINE,
    ],
)
async def test_m4_a_bot_stopped_by_a_person_or_a_rule_keeps_its_reason(
    boots: Boots, reason: IntentReason
) -> None:
    server = await _running(boots)
    await asyncio.wait_for(server.manager.stop_bot(BOT, reason=reason), QUICK)
    assert _shown(server) == ("stopped", reason.value)

    after = await boots.restart()
    await after.settled()

    assert _shown(after) == ("stopped", reason.value)
    assert managed.Calls.starts == 0


async def test_m5_a_bot_stopped_by_exhausted_restarts_keeps_its_reason(
    boots: Boots,
) -> None:
    server = await _running(boots, managed.Failing, auto_restart=False)
    await until(lambda: _shown(server) == ("stopped", "restart_exhausted"))

    after = await boots.restart()
    await after.settled()

    assert _shown(after) == ("stopped", "restart_exhausted")


async def test_m6_a_bot_stopped_by_account_suspension_still_refuses_to_start(
    boots: Boots,
) -> None:
    server = await _running(boots)
    await asyncio.wait_for(server.accounts.suspend(ACCT, "t", "t"), QUICK)
    await until(lambda: _shown(server) == ("stopped", "account_suspended"))

    after = await boots.restart()
    await after.settled()

    assert _shown(after) == ("stopped", "account_suspended")
    with pytest.raises(AccountSuspendedError):
        await asyncio.wait_for(after.manager.start_bot(BOT), QUICK)
    assert managed.Calls.starts == 0


@pytest.mark.deadline_fact("cap", "종료의 상한이 지시된 정지의 남은 정리를 끊는 칸이다")
@pytest.mark.deadline_fact("step", "상한이 끊은 정리의 단계가 버려진다")
async def test_m7_a_stop_cut_by_shutdown_keeps_its_reason_and_is_not_resumed(
    boots: Boots,
) -> None:
    server = await _running(boots)
    await server.seed("ord-1")
    server.cancel_gate = asyncio.Event()
    server.pending.append(asyncio.ensure_future(server.manager.stop_bot(BOT)))
    await until(lambda: server.cancel_seen == ["ord-1"])

    after = await boots.restart(cut=lambda: boots.now.clock.fire_cap())
    await after.settled()

    assert _shown(after) == ("stopped", "command")
    assert after.cancel_seen == []
    record = await after.tracker.get("ord-1")
    assert record is not None and record.status == "open"


@pytest.mark.deadline_fact("cap", "종료의 상한이 삭제의 정리를 끊는 칸이다")
@pytest.mark.deadline_fact("step", "상한이 끊은 삭제의 단계가 버려진다")
async def test_m8_boot_goes_on_with_a_delete_cut_by_shutdown(boots: Boots) -> None:
    await _delete_cut_by_shutdown(boots, ran=True)

    gate = asyncio.Event()

    def held(server: Server) -> None:
        server.cancel_gate = gate

    after = await boots.restart(
        cut=lambda: boots.now.clock.fire_cap(), before_boot=held
    )
    await until(lambda: after.cancel_seen == ["ord-1"])

    assert _shown(after) == ("stopped", None)
    assert [b["bot_id"] for b in after.manager.list_bots()] == [BOT]
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(after.manager.start_bot(BOT), QUICK)
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(after.manager.stop_bot(BOT), QUICK)
    gate.set()
    await until(lambda: after.manager.get_bot(BOT) is None)

    assert await boots.bots_status() == "deleted"
    assert after.notes(CLEANUP_TITLE) == []
    record = await after.tracker.get("ord-1")
    assert record is not None and record.status == "cancelled"


@pytest.mark.deadline_fact("cap", "종료의 상한이 삭제의 정리를 끊는 칸이다")
@pytest.mark.deadline_fact("step", "상한이 끊은 삭제의 단계가 버려진다")
async def test_m8b_boot_without_the_broker_stalls_the_delete_and_keeps_the_budget(
    boots: Boots,
) -> None:
    """증권사에 연결되지 않은 기동: 취소의 실패가 「봇 정리 미완」으로 나가고 삭제는
    멈추며, 그 주문은 추적기에서 열린 채, 예산은 봇에 남는다(#3744)."""
    server = await _delete_cut_by_shutdown(boots)
    await server.treasury.set_account_balance(10_000.0)
    await server.treasury.allocate(BOT, 1_000.0)
    await boots.now.cut(lambda: boots.now.clock.fire_cap())

    after = await boots.boot(broker_down=True)
    await until(lambda: after.sup().state.stage is Stage.DELETE_STALLED)

    assert after.cancel_seen == ["ord-1"]
    assert after.manager.get_bot(BOT) is not None
    assert await boots.bots_status() != "deleted"
    budget = after.treasury.get_budget(BOT)
    assert budget is not None and budget.allocated == 1_000.0
    (note,) = after.notes(CLEANUP_TITLE)
    assert "실패 1건" in note.message
    assert "삭제가 멈춤 — 다시 삭제하세요" in note.message
    record = await after.tracker.get("ord-1")
    assert record is not None and record.status == "open"


async def test_m9_a_stalled_delete_is_retried_by_each_boot(boots: Boots) -> None:
    server = await boots.first()
    await server.create(managed.Idle, await boots.register("s1"))

    def refuse(target: Server) -> None:
        async def fail(bot_id: str) -> float:
            raise RuntimeError("환수 실패")

        target.treasury.release_budget = fail  # type: ignore[method-assign]

    refuse(server)
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(server.manager.delete_bot(BOT), QUICK)
    assert server.sup().state.stage is Stage.DELETE_STALLED

    again = await boots.restart(before_boot=refuse)
    await until(lambda: again.sup().state.stage is Stage.DELETE_STALLED)
    (note,) = again.notes(CLEANUP_TITLE)
    assert "삭제가 멈춤 — 다시 삭제하세요" in note.message
    assert await boots.bots_status() == "created"
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(again.manager.start_bot(BOT), QUICK)

    done = await boots.restart()
    await until(lambda: done.manager.get_bot(BOT) is None)
    assert await boots.bots_status() == "deleted"


async def test_m9b_a_delete_again_saves_the_intent_a_failed_save_lost(
    boots: Boots,
) -> None:
    """다시 삭제가 삭제의 의도를 다시 저장하고 다음 기동이 그 삭제를 잇는다(#3755)."""
    server = await boots.first()
    await server.create(managed.Idle, await boots.register("s1"))
    await server.start()
    await asyncio.wait_for(server.manager.stop_bot(BOT), QUICK)
    await server.seed("ord-1")
    server.broker_down = True
    store, tried = server.manager._desired, []
    save = store.save

    async def first_fails(*args: Any, **kw: Any) -> None:
        tried.append(args)
        if len(tried) == 1:
            raise RuntimeError("저장 실패")
        await save(*args, **kw)

    store.save = first_fails  # type: ignore[method-assign]
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(server.manager.delete_bot(BOT), QUICK)
    assert await boots.row() == ("stop", "command", 1)
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(server.manager.delete_bot(BOT), QUICK)
    assert await boots.row() == ("delete", "command", 1)

    after = await boots.restart()
    await until(lambda: after.manager.get_bot(BOT) is None)
    assert after.cancel_seen == ["ord-1"]
    assert await boots.bots_status() == "deleted"


async def test_m12_a_row_saved_before_this_stage_comes_back_created(
    boots: Boots,
) -> None:
    """앞 버전이 남긴 행: 바라는 상태의 행이 없고 ``bots.status`` 만 남았다."""
    server = await boots.first()
    await server.create(managed.Idle, await boots.register("s1"))
    await boots.db.execute("UPDATE bots SET status = 'running'")

    after = await boots.restart()
    await after.settled()

    assert _shown(after) == ("created", None)


@pytest.mark.deadline_fact("cap", "종료의 상한이 삭제의 정리를 끊는 칸이다")
@pytest.mark.deadline_fact("step", "상한이 끊은 삭제의 단계가 버려진다")
async def test_m13_boot_goes_on_with_a_delete_whose_strategy_cannot_load(
    boots: Boots,
) -> None:
    await _delete_cut_by_shutdown(boots)
    for path in boots.strategies.values():
        path.unlink()

    after = await boots.restart(cut=lambda: boots.now.clock.fire_cap())
    await until(lambda: after.manager.get_bot(BOT) is None)

    assert after.factory.created == [BOT]
    assert await boots.bots_status() == "deleted"


async def test_one_unreadable_saved_row_does_not_stop_the_other_rows(
    boots: Boots,
) -> None:
    """기동의 새 조회: 저장된 행 하나를 읽지 못하면 그 행만 건너뛴다."""
    server = await boots.first()
    await server.create(managed.Idle, await boots.register("s1"))
    await server.create(managed.Idle, await boots.register("s2"), bot_id=OTHER)
    await server.start()
    await asyncio.wait_for(server.manager.stop_bot(BOT), QUICK)
    await boots.db.execute(
        "UPDATE bot_desired SET reason = 'nope' WHERE bot_id = ?", (BOT,)
    )

    after = await boots.restart()

    assert after.manager.get_bot(BOT) is None
    assert _shown(after, OTHER) == ("created", None)


async def test_boot_does_not_wait_for_a_resumed_delete(boots: Boots) -> None:
    """기동은 이어 가는 삭제의 끝을 기다리지 않는다 — 감독자의 태스크에 맡긴다."""
    server = await boots.first()
    await server.create(managed.Idle, await boots.register("s1"))
    await DesiredStore(boots.db).save(BOT, Desired.DELETE, Reason.COMMAND, ran=False)
    await server.seed("ord-1")
    await server.close()
    gate = asyncio.Event()

    def held(target: Server) -> None:
        target.cancel_gate = gate

    after = await boots.boot(before_boot=held)

    assert after.manager.get_bot(BOT) is not None
    await until(lambda: after.cancel_seen == ["ord-1"])
    gate.set()
    await until(lambda: after.manager.get_bot(BOT) is None)


@pytest.mark.deadline_fact("cap", "종료의 상한이 종료 중의 정지의 저장을 끊는 칸이다")
async def test_m15_a_stop_save_cut_by_shutdown_shows_server_restart(
    boots: Boots,
) -> None:
    server = await boots.first()
    held = server.hold_saves()
    await server.create(managed.Swallow, await boots.register("s1"))
    await server.start()
    await until(lambda: held.entered == 1)
    assert await boots.row() == ("run", "command", 1)
    held.hold()
    closing = asyncio.ensure_future(server.manager.stop_all())
    server.pending.append(closing)
    await until(lambda: server.sup().state.shutting_down)
    event = BotStopEvent(account_id=ACCT, bot_id=BOT, reason="rule")
    server.pending.append(asyncio.ensure_future(server.bus.publish(event)))
    await until(lambda: held.entered == 2)
    await server.cut(lambda: server.clock.fire_cap(), closing)

    after = await boots.boot()
    await after.settled()

    assert _shown(after) == ("stopped", "server_restart")


def _cli(path: Path, args: list[str]) -> Any:
    """서버가 없는 CLI를 그 DB 파일로 돈다(스레드 안의 새 이벤트 루프)."""
    from ante.cli.main import cli

    @asynccontextmanager
    async def open_db(ctx: Any, **_: Any) -> AsyncIterator[Database]:
        db = Database(str(path))
        await db.connect()
        try:
            yield db
        finally:
            await asyncio.wait_for(db.close(), QUICK)

    async def not_running(*_: Any, **__: Any) -> Any:
        raise IPCServerNotRunningError("not running")

    with (
        patch(
            "ante.cli.main.authenticate_member",
            side_effect=lambda ctx: ctx.obj.update({"member": _MASTER}),
        ),
        patch("ante.cli.commands.bot.open_cli_db", open_db),
        patch("ante.cli.commands.ipc_helpers.ipc_send", not_running),
        patch("ante.cli.commands.bot.is_active_runtime", return_value=False),
    ):
        return CliRunner(mix_stderr=False).invoke(
            cli,
            ["--format", "json", *args],
            env={"ANTE_MEMBER_TOKEN": "", "ANTE_CONFIG_DIR": str(path.parent)},
            catch_exceptions=False,
        )


@pytest.mark.deadline_fact("cap", "종료의 상한이 삭제의 정리를 끊는 칸이다")
@pytest.mark.deadline_fact("step", "상한이 끊은 삭제의 단계가 버려진다")
async def test_m14_offline_list_and_info_read_the_saved_values(boots: Boots) -> None:
    """꺼져 있을 때의 목록과 정보: 저장된 바라는 상태로 상태와 사유를 채운다.

    삭제가 적힌 봇은 켜져 있을 때의 삭제 중인 봇처럼 목록에 남고 사유는 ``null``,
    삭제가 끝난 봇만 보이지 않는다.
    """
    server = await boots.first()
    ids = {name: await boots.register(name) for name in ("s1", "s2", "s3", "s4")}
    await server.create(managed.Idle, ids["s1"], bot_id="fresh")
    await server.create(managed.Idle, ids["s2"], bot_id="ruled")
    await server.start("ruled")
    await asyncio.wait_for(
        server.manager.stop_bot("ruled", reason=IntentReason.RULE_ENGINE), QUICK
    )
    await server.create(managed.Idle, ids["s3"], bot_id="gone")
    await asyncio.wait_for(server.manager.delete_bot("gone"), QUICK)
    await server.create(managed.Idle, ids["s4"], bot_id="alive")
    await server.start("alive")
    await server.create(managed.Idle, ids["s1"], bot_id="deleting")
    await server.start("deleting")
    await asyncio.wait_for(server.manager.stop_bot("deleting"), QUICK)
    await server.seed("ord-1", bot_id="deleting")
    server.cancel_gate = asyncio.Event()
    server.pending.append(asyncio.ensure_future(server.manager.delete_bot("deleting")))
    await until(lambda: server.cancel_seen == ["ord-1"])
    await server.cut(lambda: server.clock.fire_cap())

    listed = await asyncio.to_thread(_cli, boots.path, ["bot", "list"])
    assert listed.exit_code == 0, listed.output
    bots = {b["bot_id"]: b for b in json.loads(listed.stdout)["data"]["bots"]}
    assert {k: (b["status"], b["stop_reason"]) for k, b in bots.items()} == {
        "fresh": ("created", None),
        "ruled": ("stopped", "rule_engine"),
        "alive": ("stopped", "server_restart"),
        "deleting": ("stopped", None),
    }
    info = await asyncio.to_thread(_cli, boots.path, ["bot", "info", "ruled"])
    assert info.exit_code == 0, info.output
    data = json.loads(info.stdout)["data"]
    assert (data["status"], data["stop_reason"]) == ("stopped", "rule_engine")
    gone = await asyncio.to_thread(_cli, boots.path, ["bot", "info", "gone"])
    assert gone.exit_code == 1
    assert "BOT_NOT_FOUND" in gone.stdout + gone.stderr

    after = await boots.boot()
    await until(lambda: after.manager.get_bot("deleting") is None)
    for bot_id in ("fresh", "ruled", "alive"):
        await after.settled(bot_id)
        assert _shown(after, bot_id) == (
            bots[bot_id]["status"],
            bots[bot_id]["stop_reason"],
        )


@pytest.mark.deadline_fact("cap", "종료의 상한이 시작의 저장을 끊는 칸이다")
async def test_a_start_whose_save_is_cut_by_shutdown(boots: Boots) -> None:
    """지금의 동작: 「봇 시작」이 나간 뒤 시작의 저장을 기다리는 중에 종료가 감독자를
    닫으면 시작의 호출자는 실패의 답을 받고, 저장이 닿지 않은 봇은 다시 뜬 뒤
    생성됨이다.
    """
    server = await boots.first()
    held = server.hold_saves()
    await server.create(managed.Idle, await boots.register("s1"))
    held.hold()
    starting = asyncio.ensure_future(server.manager.start_bot(BOT))
    server.pending.append(starting)
    await until(lambda: held.entered == 1)
    assert len(server.started()) == 1
    await server.cut(lambda: server.clock.fire_cap())

    assert isinstance(starting.exception(), BotError)
    assert "종료 중" in str(starting.exception())
    after = await boots.boot()
    await after.settled()
    assert _shown(after) == ("created", None)
    assert managed.Calls.starts == 1


async def test_m16_a_bot_removed_by_the_old_offline_delete_stays_gone(
    boots: Boots,
) -> None:
    """앞 버전의 꺼진 채 삭제로 ``deleted`` 가 된 봇은 저장된 바라는 상태가 남아도
    되살아나지 않는다(그 삭제는 ``bots.status`` 만 ``deleted`` 로 남겼다)."""
    server = await _running(boots)
    await asyncio.wait_for(server.manager.stop_bot(BOT), QUICK)
    await server.close()
    await boots.db.execute(
        "UPDATE bots SET status = 'deleted' WHERE bot_id = ?", (BOT,)
    )
    assert await boots.row() == ("stop", "command", 1)

    after = await boots.boot()

    assert after.manager.get_bot(BOT) is None
    assert after.manager.list_bots() == []
    assert await boots.bots_status() == "deleted"


_ACCEPTED = f"봇 삭제 접수 — 다음 기동에서 정리: {BOT}"
_NO_CLEANUP = {
    "cancelled": 0,
    "failed": 0,
    "lookup_failed": False,
    "incomplete": 0,
    "steps_failed": 0,
}


async def _remove_offline(boots: Boots) -> dict[str, Any]:
    """서버가 없는 ``bot remove`` 의 접수. 그 JSON의 ``data`` 를 돌려준다."""
    removed = await asyncio.to_thread(_cli, boots.path, ["bot", "remove", BOT, "--yes"])
    assert removed.exit_code == 0, removed.output
    out = json.loads(removed.stdout)
    assert out["message"] == _ACCEPTED
    return dict(out["data"])


async def _budget(boots: Boots) -> list[dict[str, Any]]:
    return await boots.db.fetch_all(
        "SELECT bot_id, allocated FROM bot_budgets WHERE bot_id = ?", (BOT,)
    )


async def test_m10_an_offline_delete_is_accepted_and_the_next_boot_deletes(
    boots: Boots,
) -> None:
    """꺼진 동안의 삭제는 의도만 적는다 — 주문의 취소도 예산의 환수도 ``bots.status``
    의 쓰기도 없다. 다음 기동이 켜졌을 때의 삭제의 단계를 모두 밟는다(취소가 환수보다
    먼저)."""
    server = await _running(boots)
    await server.treasury.set_account_balance(1_000_000)
    await server.treasury.allocate(BOT, 250_000)
    await server.seed("ord-1")
    await server.close()
    keys = SignalKeyManager(boots.db)
    await keys.initialize()
    await keys.generate(BOT)
    snapshot = boots.tmp_path / "strategies" / ".running" / BOT
    snapshot.mkdir(parents=True)
    bots_row = await boots.db.fetch_one("SELECT * FROM bots WHERE bot_id = ?", (BOT,))
    assert await boots.row() == ("run", "command", 1)

    data = await _remove_offline(boots)

    assert (data["signal_key_revoked"], data["budget_released"]) == (False, 0.0)
    assert data["cleanup"] == _NO_CLEANUP
    assert await boots.row() == ("delete", "command", 1)
    assert (
        await boots.db.fetch_one("SELECT * FROM bots WHERE bot_id = ?", (BOT,))
        == bots_row
    )
    record = await server.tracker.get("ord-1")
    assert record is not None and record.status == "open"
    assert await _budget(boots) == [{"bot_id": BOT, "allocated": 250_000.0}]
    assert await keys.get_key(BOT) is not None
    assert snapshot.is_dir()
    listed = await asyncio.to_thread(_cli, boots.path, ["bot", "list"])
    (bot,) = json.loads(listed.stdout)["data"]["bots"]
    assert (bot["bot_id"], bot["status"], bot["stop_reason"]) == (BOT, "stopped", None)
    seen_at_refund: list[list[str]] = []

    def watch_refund(target: Server) -> None:
        target.manager._signal_key_manager = keys
        target.manager._snapshot = StrategySnapshot(boots.tmp_path / "strategies")
        release = target.treasury.release_budget

        async def watched(bot_id: str) -> float:
            seen_at_refund.append(list(target.cancel_seen))
            return await release(bot_id)

        target.treasury.release_budget = watched  # type: ignore[method-assign]

    after = await boots.boot(before_boot=watch_refund)
    await until(lambda: after.manager.get_bot(BOT) is None)

    assert after.cancel_seen == ["ord-1"]
    assert seen_at_refund == [["ord-1"]]
    record = await after.tracker.get("ord-1")
    assert record is not None and record.status == "cancelled"
    assert await _budget(boots) == []
    assert await keys.get_key(BOT) is None
    assert not snapshot.exists()
    assert await boots.bots_status() == "deleted"


async def test_m10d_an_accepted_delete_of_a_bot_whose_config_cannot_be_read(
    boots: Boots,
) -> None:
    """설정을 읽을 수 없어 기동이 건너뛰는 봇도 꺼진 채 삭제를 접수하면 다음 기동이
    지우고 예산을 환수한다. 삭제가 적히지 않은 같은 꼴의 봇은 지금대로 건너뛴다."""
    server = await boots.first()
    await server.create(managed.Idle, await boots.register("s1"))
    await server.create(managed.Idle, await boots.register("s2"), bot_id=OTHER)
    await server.treasury.set_account_balance(1_000_000)
    await server.treasury.allocate(BOT, 250_000)
    await server.close()
    await boots.db.execute("UPDATE bots SET config_json = 'not json'")

    await _remove_offline(boots)
    after = await boots.boot()
    await until(lambda: after.manager.get_bot(BOT) is None)

    assert await boots.bots_status() == "deleted"
    assert await _budget(boots) == []
    assert after.manager.get_bot(OTHER) is None
    assert await boots.bots_status(OTHER) == "created"
    assert after.factory.created == [BOT]


@pytest.mark.parametrize("broken", [False, True], ids=["config", "broken_config"])
async def test_m10e_a_delete_continued_at_boot_answers_deleting_from_the_start(
    boots: Boots, broken: bool
) -> None:
    """기동이 잇는 삭제의 봇은 복원된 때부터 삭제가 끝난 뒤까지 「삭제로 감」이다."""
    server = await _running(boots)
    await server.seed("ord-1")
    await server.close()
    await _remove_offline(boots)
    if broken:
        await boots.db.execute("UPDATE bots SET config_json = 'not json'")
    gate = asyncio.Event()
    seen: list[bool] = []

    def held(target: Server) -> None:
        target.cancel_gate = gate
        register = target.manager._register_new_bot

        def watched(*args: Any) -> Any:
            bot = register(*args)
            seen.append(target.manager.is_bot_deleting(BOT))
            return bot

        target.manager._register_new_bot = watched  # type: ignore[method-assign]

    after = await boots.boot(before_boot=held)
    assert seen == [True]
    await until(lambda: after.cancel_seen == ["ord-1"])
    bot = after.manager.get_bot(BOT)
    assert bot is not None and bot.deleting
    assert after.manager.is_bot_deleting(BOT)
    gate.set()
    await until(lambda: BOT not in after.manager._supervisors)
    assert after.manager.get_bot(BOT) is None
    assert bot.deleting


async def test_m10b_after_the_acceptance_a_delete_is_the_same_and_start_stop_refuse(
    boots: Boots,
) -> None:
    """접수 뒤 다시 꺼진 채 삭제하면 같은 접수다. 꺼져 있을 때의 시작과 정지는 서버가
    없다는 답이고, 다음 기동이 이어 가는 삭제 동안의 시작과 정지는 ``BOT_NOT_FOUND``,
    삭제는 같은 삭제의 답이다."""
    server = await _running(boots)
    await server.seed("ord-1")
    await server.close()
    first = await _remove_offline(boots)
    row = await boots.row()

    again = await _remove_offline(boots)

    assert again == first
    assert await boots.row() == row == ("delete", "command", 1)
    for verb in ("start", "stop"):
        offline = await asyncio.to_thread(_cli, boots.path, ["bot", verb, BOT])
        assert offline.exit_code == 1
        assert "IPC_SERVER_NOT_RUNNING" in offline.stdout
    gate = asyncio.Event()

    def held(target: Server) -> None:
        target.cancel_gate = gate

    after = await boots.boot(before_boot=held)
    await until(lambda: after.cancel_seen == ["ord-1"])
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(after.manager.start_bot(BOT), QUICK)
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(after.manager.stop_bot(BOT), QUICK)
    deleting = asyncio.ensure_future(after.manager.delete_bot(BOT))
    after.pending.append(deleting)
    await until(lambda: len(after.sup().state.waiters) == 1)
    gate.set()

    cleanup = await asyncio.wait_for(deleting, QUICK)
    assert cleanup.cancelled == 1
    assert after.manager.get_bot(BOT) is None
    assert await boots.bots_status() == "deleted"


async def test_m10c_an_account_with_an_accepted_delete_cannot_be_deleted_offline(
    boots: Boots,
) -> None:
    """접수된 삭제의 봇은 그 계좌의 꺼진 채 삭제를 막는다 — 서버를 한 번 띄워 봇의
    삭제를 끝낸 뒤에야 계좌를 지운다."""
    server = await boots.first()
    await server.create(managed.Idle, await boots.register("s1"))
    await server.close()
    await _remove_offline(boots)
    accounts = AccountService(db=boots.db, eventbus=EventBus())
    await accounts.initialize()

    with pytest.raises(AccountHasActiveBotsError):
        await accounts.delete(ACCT, "test")

    after = await boots.boot()
    await until(lambda: after.manager.get_bot(BOT) is None)
    await after.close()
    await accounts.delete(ACCT, "test")
    assert (await accounts.get(ACCT)).status is AccountStatus.DELETED


# ── #3720: 정지된 계좌의 주문 정리를 기동이 한 번 띄운다 ──

SWEEP_TITLE = "계좌 정지 — 주문 정리 결과"


async def _suspended_with_an_order(boots: Boots) -> Server:
    """정지된 계좌의 봇 하나. 그 정지의 정리가 끝난 뒤 열린 주문 ``ord-1`` 이 남는다."""
    server = await boots.first()
    await server.create(managed.Idle, await boots.register("s1"))
    await asyncio.wait_for(server.accounts.suspend(ACCT, "t", "t"), QUICK)
    await until(lambda: server.sup().state.account_suspended)
    await until(
        lambda: (
            server.manager._settling == set()
            and server.manager._suspension_cleanups == {}
        )
    )
    await server.seed("ord-1")
    return server


def _spied(found: list[list[tuple[str, list[Any]]]]) -> Callable[[Server], None]:
    """기동 앞에 새 서버의 계좌 정리를 띄우는 호출을 적게 한다(``found`` 에 목록)."""

    def spy(server: Server) -> None:
        found.append(spy_cleanups(server.manager))

    return spy


def _held_expiry(server: Server, gate: asyncio.Event, entered: list[str]) -> None:
    """새 서버의 스탑 만료를 ``gate`` 가 열릴 때까지 붙든다(들어온 봇을 적는다)."""
    real = server.stops.expire_for_bot

    async def held(bot_id: str, reason: str) -> list[Any]:
        entered.append(bot_id)
        await gate.wait()
        return await real(bot_id, reason)

    server.stops.expire_for_bot = held  # type: ignore[method-assign]


async def test_a_new_buy_is_refused_on_a_suspended_account_before_the_boot_sweep(
    boots: Boots,
) -> None:
    """손실 통제의 불변식: 정지된 계좌로 다시 뜬 서버에서 정리가 돌기 전에도 그 계좌의
    새 매수가 규칙 엔진과 게이트웨이에서 ``account_suspended`` 로 거부된다."""
    await _suspended_with_an_order(boots)

    def held(server: Server) -> None:
        server.cancel_gate = asyncio.Event()

    after = await boots.restart(before_boot=held)

    engine, rejected, validated = await _rule_engine(after.accounts, ACCT)
    await engine._on_order_request(_buy(ACCT))
    assert [e.reason for e in rejected] == ["account_suspended"]
    assert validated == []
    gateway = APIGateway(account_service=after.accounts, eventbus=EventBus())
    with pytest.raises(APIError) as refused:
        await gateway._readiness_gate(ACCT, side="buy")
    assert refused.value.error_code == "account_suspended"
    record = await after.tracker.get("ord-1")
    assert record is not None and record.status == "open"


async def test_a_sweep_cut_by_shutdown_is_run_again_by_the_boot(
    boots: Boots,
) -> None:
    """표 1행: 정지된 계좌의 정리가 증권사의 취소를 기다리는 중에 서버가 내려가면 다시
    뜬 서버가 그 계좌의 열린 주문을 취소하고 결과 알림을 한 건 낸다."""
    server = await _running(boots)
    await server.seed("ord-1")
    server.cancel_gate = asyncio.Event()
    await asyncio.wait_for(server.accounts.suspend(ACCT, "t", "t"), QUICK)
    await until(lambda: server.cancel_seen == ["ord-1"])

    after = await boots.restart()
    await until(lambda: len(after.notes(SWEEP_TITLE)) == 1)

    assert after.cancel_seen == ["ord-1"]
    record = await after.tracker.get("ord-1")
    assert record is not None and record.status == "cancelled"


async def test_m6_the_boot_sweep_of_a_suspended_account_without_orders_is_silent(
    boots: Boots,
) -> None:
    """표 1행: 열린 주문이 없는 정지 계좌로 다시 뜨면 정리는 한 번 돌고 알림이 없다."""
    server = await _running(boots)
    await asyncio.wait_for(server.accounts.suspend(ACCT, "t", "t"), QUICK)
    await until(lambda: _shown(server) == ("stopped", "account_suspended"))
    found: list[list[tuple[str, list[Any]]]] = []

    after = await boots.restart(before_boot=_spied(found))
    [calls] = found
    await until(lambda: calls != [] and after.manager._suspension_cleanups == {})

    assert calls == [(ACCT, [])]
    assert after.notes(SWEEP_TITLE) == []


async def test_the_boot_sweep_runs_once_after_the_bots_settle_without_waiting(
    boots: Boots,
) -> None:
    """손실 통제의 불변식: 기동은 봇의 가라앉기도 증권사의 취소도 기다리지 않고, 정리는
    그 계좌의 봇이 가라앉은 뒤 한 번 돈다."""
    await _suspended_with_an_order(boots)
    gate = asyncio.Event()
    entered: list[str] = []
    found: list[list[tuple[str, list[Any]]]] = []

    def held(server: Server) -> None:
        server.cancel_gate = asyncio.Event()
        _held_expiry(server, gate, entered)
        _spied(found)(server)

    after = await boots.restart(before_boot=held)
    [calls] = found
    try:
        await until(lambda: entered == [BOT])
        assert after.sup().blocking
        assert len(after.manager._settling) == 1
        assert calls == []
        gate.set()
        await until(lambda: after.cancel_seen == ["ord-1"])
        assert calls == [(ACCT, [])]
        assert after.manager._left_stops == {}
    finally:
        gate.set()
        assert after.cancel_gate is not None
        after.cancel_gate.set()
    await until(lambda: after.manager._suspension_cleanups == {})
    assert calls == [(ACCT, [])]
    assert len(after.notes(SWEEP_TITLE)) == 1


async def test_shutdown_cancels_a_boot_sweep_waiting_for_the_broker(
    boots: Boots,
) -> None:
    """서버 종료가 증권사의 취소를 기다리는 기동의 정리 태스크를 취소한다."""
    await _suspended_with_an_order(boots)

    def held(server: Server) -> None:
        server.cancel_gate = asyncio.Event()

    after = await boots.restart(before_boot=held)
    await until(lambda: after.cancel_seen == ["ord-1"])
    cleanup = after.manager._suspension_cleanups[ACCT]
    try:
        await stop_all_waiting(after.manager, after.clock)
    finally:
        await after._finish()

    assert cleanup.cancelled()
    assert after.manager._settling == set()
    assert after.manager._suspension_cleanups == {}
    assert after.notes(SWEEP_TITLE) == []


async def test_the_boot_sweeps_a_suspended_account_without_any_bot(
    boots: Boots,
) -> None:
    """정한 것 1: 봇이 없는 정지 계좌도 기동이 정리한다 — 어느 봇에도 없는 주문이
    정리의 몫이다."""
    server = await boots.first()
    await asyncio.wait_for(server.accounts.suspend(ACCT, "t", "t"), QUICK)
    await until(
        lambda: (
            server.manager._settling == set()
            and server.manager._suspension_cleanups == {}
        )
    )
    await server.seed("ord-left", "bot-gone")

    after = await boots.restart()
    try:
        await until(lambda: len(after.notes(SWEEP_TITLE)) == 1)
        assert after.manager.list_bots() == []
        assert after.cancel_seen == ["ord-left"]
        record = await after.tracker.get("ord-left")
        assert record is not None and record.status == "cancelled"
    finally:
        await after.close()
