"""main 의 조립 함수(_init_*)가 실제로 만든 배선을 동작으로 확인한다 (#2540 S3).

``assemble`` fixture 를 쓰는 테스트는 실제 ``_init_core`` → ``_init_services`` →
``_init_account`` → ``_init_trading`` → ``_init_gateway`` → ``_restore_bots`` →
``_init_feed`` → ``_init_ipc`` 를 /tmp
아래 임시 config_dir 에서 돌리고 실제 ``_shutdown`` 으로 닫는다. ``_init_core`` 의
경로·Config 재사용을 보는 두 테스트는 ``_init_core`` 만 돈다.

가짜로 두는 것: broker 어댑터(``AccountService._build_broker_adapter``),
``FillReconcileScheduler``(카치업 성공 여부), ``ReconcileScheduler.run_once``(기동
대사 모드 기록), ``FillOutboxPublisher`` 의 주기 드레인 간격(1시간),
``setup_logging``(root 핸들러 보존). kis-domestic 기본 룰(거래시간)은 static
config 로 끈다. 일부 테스트는 그 테스트에서만 조립 함수나 인스턴스 메서드를 원본을
부르는 기록 래퍼로 감싸거나(순서 기록), 세션 판정·현재가 조회·봇 조회를 가짜로
바꾼다.

단언은 조립 결과로 만들어진 객체들의 동작(이벤트, 저장 상태, IPC 응답)과, 제약이
순서일 때 호출 순서로 한다.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import logging
import shutil
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import polars as pl
import pytest

import ante.bot.reconcile_scheduler as scheduler_mod
import ante.broker.fill_scheduler as fill_scheduler_mod
import ante.core.log as core_log_mod
import ante.main as main_module
import ante.notification as notification_mod
import ante.trade as trade_mod
from ante.account import Account, AccountService, TradingMode
from ante.account.readiness import ReadinessFlag
from ante.bot import BotConfig
from ante.bot.exceptions import BotStateConflict
from ante.bot.signal_channel import SignalChannel
from ante.config import Config
from ante.core import clock
from ante.db.migrations import run_migrations
from ante.eventbus.events import (
    BotStoppedEvent,
    NotificationEvent,
    OrderApprovedEvent,
    OrderCancelEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderModifyEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
    OrderSubmittedEvent,
    OrderValidatedEvent,
    StopOrderExpiredEvent,
    StopOrderRegisteredEvent,
    StopOrderTriggeredEvent,
    StreamConnectedEvent,
    StreamDisconnectedEvent,
)
from ante.ipc.client import IPCClient
from ante.notification.base import NotificationAdapter, NotificationLevel
from ante.strategy import Signal, Strategy, StrategyMeta
from ante.strategy.registry import StrategyRegistry
from ante.trade.fill_outbox import FillOutboxPublisher
from tests.conftest import ManualClock

_KST = timezone(timedelta(hours=9))
_CREDS = {"app_key": "k", "app_secret": "s", "account_no": "1234567890"}


def _kis_account(
    account_id: str, *, mode: TradingMode = TradingMode.LIVE, is_paper: bool = True
) -> Account:
    return Account(
        account_id=account_id,
        name=account_id,
        exchange="KRX",
        currency="KRW",
        trading_hours_start="00:00",
        trading_hours_end="23:59",
        trading_mode=mode,
        broker_type="kis-domestic",
        credentials=dict(_CREDS),
        broker_config={"is_paper": is_paper},
        buy_commission_rate=Decimal("0"),
        sell_commission_rate=Decimal("0"),
        market_order_reserve_buffer_rate=Decimal("0"),
    )


class _FakeBroker:
    """BrokerAdapter 더블. 연결·주문·해제를 기록한다."""

    websocket_url: str | None = None
    paper_default: bool | None = True
    quote = 100.0

    def __init__(self, account_id: str, factory: _BrokerFactory) -> None:
        self.account_id = account_id
        self.account_no = "1234567890"
        if type(self).paper_default is not None:
            self.is_paper = type(self).paper_default
        self._factory = factory
        self.placed: list[dict[str, Any]] = []
        self.disconnected = False

    async def connect(self) -> None:
        self._factory.connects += 1
        if self._factory.connect_error is not None:
            raise self._factory.connect_error

    async def disconnect(self) -> None:
        self.disconnected = True

    async def get_instruments(self, exchange: str = "KRX") -> list[dict[str, Any]]:
        return []

    async def get_account_balance(self) -> dict[str, float]:
        return {"cash": 10_000_000.0, "cash_d2": 10_000_000.0}

    async def get_buyable(self, symbol: str, *args: Any, **kwargs: Any) -> Any:
        return {"order_buyable_amount": 10_000_000.0}

    async def get_positions(self) -> list[dict[str, Any]]:
        return []

    async def get_account_positions(self) -> list[dict[str, Any]]:
        return []

    async def get_current_price(self, symbol: str) -> float:
        return type(self).quote

    async def place_order(self, *args: Any, **kwargs: Any) -> str:
        self.placed.append({"args": args, **kwargs})
        return f"BRK-{self.account_id}-{len(self.placed)}"

    async def cancel_order(self, order_id: str) -> bool:
        return True

    async def modify_order(self, order_id: str, **kwargs: Any) -> bool:
        return True


@dataclass
class _BrokerFactory:
    """계좌 하나의 broker 생성기. ``connect_error`` 가 있으면 connect 가 실패한다."""

    account_id: str
    connect_error: BaseException | None = None
    connects: int = 0
    built: list[_FakeBroker] = field(default_factory=list)

    async def build(self) -> _FakeBroker:
        broker = _FakeBroker(self.account_id, self)
        self.built.append(broker)
        return broker


@dataclass
class _Assembly:
    s: main_module.Services
    config_dir: Path
    brokers: dict[str, _BrokerFactory]
    log: list[str]
    reconcile_runs: list[tuple[str, bool]]
    shut_down: bool = False


def _fill_scheduler_cls(log: list[str], fill_succeeds: dict[str, bool]) -> type[Any]:
    class _FillScheduler:
        def __init__(self, **kwargs: Any) -> None:
            self.account_id = kwargs["account_id"]

        async def catch_up_once(self) -> Any:
            log.append(f"fill_catch_up:{self.account_id}")
            return fill_scheduler_mod.CatchUpResult(
                succeeded=fill_succeeds.get(self.account_id, True), applied=0
            )

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    return _FillScheduler


def _reconcile_scheduler_cls(log: list[str], runs: list[tuple[str, bool]]) -> type[Any]:
    class _ReconcileScheduler(scheduler_mod.ReconcileScheduler):
        async def start(self) -> None:
            log.append(f"reconcile_start:{self._broker_account_id}")
            await super().start()

        async def run_once(self, *, skip_external_buy: bool = False) -> list[Any]:
            runs.append((self._broker_account_id, skip_external_buy))
            return []

    return _ReconcileScheduler


class _QuietPublisher(FillOutboxPublisher):
    """주기 드레인 간격을 길게 둔 퍼블리셔. 즉시 발행은 ``notify()`` 로만 일어난다."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs["drain_interval"] = 3600.0
        super().__init__(**kwargs)


class _FakeTelegram(NotificationAdapter):
    """TelegramAdapter 더블. 받은 제목을 기록하고 외부에 보내지 않는다.

    ``blocked`` 이면 ``gate`` 가 열릴 때까지 모든 전송이 막힌다."""

    def __init__(self, *, blocked: bool = False) -> None:
        self.gate = asyncio.Event()
        if not blocked:
            self.gate.set()
        self.titles: list[str] = []

    async def send(self, level: NotificationLevel, message: str) -> bool:
        return True

    async def send_rich(
        self,
        level: NotificationLevel,
        title: str,
        body: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        await self.gate.wait()
        self.titles.append(title)
        return True


AssembleFn = Callable[..., Awaitable[_Assembly]]


@pytest.fixture
async def assemble(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AssembleFn]:
    """실제 _init_* 로 데몬을 조립하는 팩토리. 끝나면 실제 ``_shutdown`` 으로 닫는다."""
    monkeypatch.setattr(core_log_mod, "setup_logging", lambda config: None)
    monkeypatch.setattr(trade_mod, "FillOutboxPublisher", _QuietPublisher)
    built: list[_Assembly] = []

    async def _assemble(
        accounts: list[Account],
        *,
        static: dict[str, Any] | None = None,
        connect_errors: dict[str, BaseException] | None = None,
        fill_succeeds: dict[str, bool] | None = None,
        before_gateway: Callable[[_Assembly], Any] | None = None,
        before_seed: Callable[[AccountService], Awaitable[None]] | None = None,
        telegram: _FakeTelegram | None = None,
    ) -> _Assembly:
        config_dir = Path(tempfile.mkdtemp(prefix="aw", dir="/tmp"))
        cfg_static: dict[str, Any] = {
            "strategy": {"dir": str(config_dir / "strategies")},
            "data": {"path": str(config_dir / "data")},
            # kis-domestic 기본 룰(거래시간)은 벽시계를 본다. 시간에 기대지 않도록 끈다.
            "accounts": {
                a.account_id: {"rules": [{"type": "trading_hours", "enabled": False}]}
                for a in accounts
            },
        }
        cfg_static.update(static or {})
        secrets: dict[str, str] = {}
        if telegram is not None:
            secrets = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "42"}
            monkeypatch.setattr(
                notification_mod, "TelegramAdapter", lambda **kwargs: telegram
            )
        config = Config(static=cfg_static, secrets=secrets, config_dir=config_dir)
        log: list[str] = []
        runs: list[tuple[str, bool]] = []
        succeeds = dict(fill_succeeds or {})
        monkeypatch.setattr(
            fill_scheduler_mod,
            "FillReconcileScheduler",
            _fill_scheduler_cls(log, succeeds),
        )
        monkeypatch.setattr(
            scheduler_mod, "ReconcileScheduler", _reconcile_scheduler_cls(log, runs)
        )
        s = main_module.Services(config=config)
        brokers = {
            a.account_id: _BrokerFactory(
                a.account_id, connect_error=(connect_errors or {}).get(a.account_id)
            )
            for a in accounts
        }
        asm = _Assembly(
            s=s,
            config_dir=config_dir,
            brokers=brokers,
            log=log,
            reconcile_runs=runs,
        )
        built.append(asm)

        await main_module._init_core(s)
        assert s.db is not None and s.eventbus is not None
        await run_migrations(s.db, data_path=config_dir / "data")
        if telegram is not None:
            await main_module._init_notification_service(s)
        seed = AccountService(db=s.db, eventbus=s.eventbus)
        await seed.initialize()
        if before_seed is not None:
            await before_seed(seed)
        for account in accounts:
            await seed.create(account)
        await main_module._init_services(s)
        await main_module._init_account(s)

        async def _build(account_id: str) -> _FakeBroker:
            return await brokers[account_id].build()

        monkeypatch.setattr(s.account_service, "_build_broker_adapter", _build)
        await main_module._init_trading(s)
        if before_gateway is not None:
            prepared = before_gateway(asm)
            if inspect.isawaitable(prepared):
                await prepared
        await main_module._init_gateway(s)
        await main_module._restore_bots(s)
        await main_module._init_feed(s)
        await main_module._init_ipc(s)
        if s.notification_service is not None:
            s.notification_service.release()
        return asm

    yield _assemble

    failures: list[BaseException] = []
    for asm in built:
        try:
            if not asm.shut_down and asm.s.db is not None:
                try:
                    await asyncio.wait_for(main_module._shutdown(asm.s), timeout=30.0)
                except Exception as exc:
                    failures.append(exc)
                    await _force_close(asm.s)
        finally:
            shutil.rmtree(asm.config_dir, ignore_errors=True)
    if failures:
        raise failures[0]


async def _shutdown_in_test(asm: _Assembly) -> None:
    """테스트 본문에서 실제 ``_shutdown`` 을 부른다.

    실패하면 남은 자원을 닫고 다시 던진다."""
    asm.shut_down = True
    try:
        await asyncio.wait_for(main_module._shutdown(asm.s), timeout=30.0)
    except BaseException:
        await _force_close(asm.s)
        raise


async def _best_effort(action: Callable[[], Any]) -> None:
    try:
        result = action()
        if inspect.isawaitable(result):
            await asyncio.wait_for(result, timeout=5.0)
    except BaseException:  # noqa: BLE001 — 정리 실패는 다음 자원 정리를 막지 않는다
        pass


async def _force_close(s: main_module.Services) -> None:
    """``_shutdown`` 이 실패했을 때 남은 태스크·IPC 서버·DB 를 닫는다.

    DB 연결(aiosqlite 스레드)과 IPC 서버가 남으면 pytest 프로세스가 끝나지 않는다.
    """
    for task in (
        s.readiness_self_healing_task,
        s.stop_session_expiry_task,
        s.audit_cleanup_task,
        s.event_log_cleanup_task,
        s.approval_expire_task,
    ):
        if task is not None and not task.done():
            task.cancel()
            await _best_effort(lambda task=task: asyncio.gather(task))
    for scheduler in [*s.reconcile_schedulers.values(), *s.fill_schedulers.values()]:
        await _best_effort(scheduler.stop)
    if s.fill_outbox_publisher is not None:
        await _best_effort(s.fill_outbox_publisher.stop)
    for report_scheduler in s.daily_report_schedulers.values():
        await _best_effort(report_scheduler.stop)
    if s.treasury_manager is not None:
        for treasury in s.treasury_manager.list_all():
            await _best_effort(treasury.stop_sync)
    if s.stop_order_manager is not None:
        await _best_effort(s.stop_order_manager.stop)
    if s.ipc_server is not None:
        await _best_effort(s.ipc_server.stop_accepting)
        await _best_effort(lambda: s.ipc_server.drain_connections(timeout=1.0))
        await _best_effort(s.ipc_server.unlink_socket)
    if s.db is not None:
        await _best_effort(s.db.close)


@dataclass
class _Captured:
    events: list[Any] = field(default_factory=list)

    def of(self, cls: type) -> list[Any]:
        return [e for e in self.events if isinstance(e, cls)]


def _capture(s: main_module.Services, *classes: type) -> _Captured:
    cap = _Captured()
    assert s.eventbus is not None
    for cls in classes:
        # 우선순위가 낮을수록 늦게 불린다. 시스템 핸들러가 모두 끝난 뒤에 기록한다.
        s.eventbus.subscribe(cls, cap.events.append, priority=-1000)
    return cap


class _Resting(Strategy):
    meta = StrategyMeta(name="resting", version="1.0.0", description="x")

    async def on_step(self, context: dict[str, Any]) -> list[Signal]:
        return []


async def _own_bot(asm: _Assembly, account_id: str) -> None:
    """실전 계좌에 ``bot-1`` 을 실제로 만든다 — 게이트웨이는 목록의 봇의 것만 낸다."""
    s = asm.s
    assert s.bot_manager is not None
    if s.bot_manager.get_bot("bot-1") is not None:
        return
    registry = StrategyRegistry(s.db)
    await registry.initialize()
    source = asm.config_dir / "resting.py"
    source.write_text("", encoding="utf-8")
    record = await registry.register(source, _Resting.meta)
    await registry.adopt_via_approval(record.strategy_id)
    config = BotConfig(
        bot_id="bot-1", strategy_id=record.strategy_id, account_id=account_id
    )
    await s.bot_manager.create_bot(config, _Resting)


async def _fund(s: main_module.Services, account_id: str, bot_id: str) -> None:
    """관리자에 없을 수 있는 봇에 예산을 준다(입구의 봇 확인을 거치지 않는 준비)."""
    treasury = s.treasury_manager.get(account_id)
    await treasury.set_account_balance(10_000_000.0)
    await treasury._allocate(bot_id, 1_000_000.0)


def _request(
    account_id: str,
    *,
    bot_id: str = "bot-1",
    order_type: str = "limit",
    price: float | None = 100.0,
    quantity: float = 10.0,
) -> OrderRequestEvent:
    return OrderRequestEvent(
        account_id=account_id,
        bot_id=bot_id,
        strategy_id="strategy-1",
        symbol="005930",
        side="buy",
        quantity=quantity,
        order_type=order_type,
        price=price,
        reason="",
    )


async def _wait_for(predicate: Callable[[], bool], *, guard: float = 10.0) -> None:
    """``predicate`` 가 참이 될 때까지 이벤트 루프에 양보한다(행 방지 상한만 둔다)."""

    async def _poll() -> None:
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(_poll(), timeout=guard)


# ── 같은 인스턴스 주입 ────────────────────────────────────────────────────────


async def test_live_order_passes_every_gate_main_marked_ready(
    assemble: AssembleFn,
) -> None:
    """main 이 ready 로 표시한 LIVE 계좌의 주문은 RuleEngine·Treasury·APIGateway
    게이트를 모두 지나 broker 에 접수된다."""
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    assert s.runtime_readiness.active_trading_ready(
        "live-a", broker_type="kis-domestic", trading_mode=TradingMode.LIVE
    )
    await _own_bot(asm, "live-a")
    await _fund(s, "live-a", "bot-1")
    cap = _capture(s, OrderSubmittedEvent, OrderRejectedEvent, OrderFailedEvent)

    await s.eventbus.publish(_request("live-a"))

    assert cap.of(OrderRejectedEvent) == []
    assert cap.of(OrderFailedEvent) == []
    assert [e.account_id for e in cap.of(OrderSubmittedEvent)] == ["live-a"]
    placed = [b for b in asm.brokers["live-a"].built if b.placed]
    assert len(placed) == 1


async def test_assembled_gateway_refuses_the_order_of_an_unlisted_bot(
    assemble: AssembleFn,
) -> None:
    """조립된 게이트웨이는 관리자의 목록에 없는 봇의 주문과 스탑을 내지 않고, 있는
    봇의 것은 낸다(봇의 관문의 배선)."""
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    await _fund(s, "live-a", "bot-1")
    cap = _capture(s, OrderSubmittedEvent, OrderFailedEvent)

    await s.eventbus.publish(_request("live-a"))
    await s.eventbus.publish(_approved_stop_sell("live-a"))

    assert [e.error_code for e in cap.of(OrderFailedEvent)] == ["bot_deleted"] * 2
    assert [b for b in asm.brokers["live-a"].built if b.placed] == []
    assert s.stop_order_manager.active_orders == []
    treasury = s.treasury_manager.get("live-a")
    assert treasury.get_reservations("bot-1") == {}

    await _own_bot(asm, "live-a")
    await s.eventbus.publish(_request("live-a"))
    await s.eventbus.publish(_approved_stop_sell("live-a"))

    assert len(cap.of(OrderFailedEvent)) == 2
    assert len(cap.of(OrderSubmittedEvent)) == 1
    assert len(s.stop_order_manager.active_orders) == 1


async def test_assembled_delete_stalls_while_an_order_is_being_submitted(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """조립된 서버에서 제출 중인 주문이 있는 봇의 삭제는 예산을 두고 멈춘다(장부의
    배선)."""
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    await _own_bot(asm, "live-a")
    await _fund(s, "live-a", "bot-1")
    gate, sent = asyncio.Event(), asyncio.Event()

    async def slow(*_args: Any, **_kwargs: Any) -> str:
        sent.set()
        await gate.wait()
        return "BRK-1"

    monkeypatch.setattr(_FakeBroker, "place_order", slow)
    asked = asyncio.ensure_future(s.eventbus.publish(_request("live-a")))
    try:
        await asyncio.wait_for(sent.wait(), 10)
        with pytest.raises(BotStateConflict):
            await asyncio.wait_for(s.bot_manager.delete_bot("bot-1"), 10)
        budget = s.treasury_manager.get("live-a").get_budget("bot-1")
        assert budget is not None and budget.allocated == 1_000_000.0
        assert s.bot_manager.get_bot("bot-1") is not None
    finally:
        gate.set()
        await asyncio.wait_for(asked, 10)


async def test_assembled_bus_ends_a_submit_between_the_records_and_the_bots(
    assemble: AssembleFn,
) -> None:
    """조립된 버스는 제출의 끝을 자금과 기록과 추적기, 게이트웨이의 장부, 봇의 차례로
    알린다."""
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    await _own_bot(asm, "live-a")

    def order(kind: Any) -> list[str]:
        names = [h.__qualname__ for _, h in s.eventbus.get_handlers(kind)]
        return [name.rsplit("<locals>.", 1)[-1] for name in names]

    ledger, bot = "APIGateway._on_submit_told", "Bot.on_order_update"
    assert order(OrderSubmittedEvent) == ["_on_submitted", ledger, bot]
    failed = order(OrderFailedEvent)
    assert failed[-4:] == ["TradeRecorder._on_failed", "_on_terminal", ledger, bot]
    assert set(failed[:-4]) == {"Treasury._on_order_failed"}


async def test_assembled_bus_hands_an_approval_to_two_handlers(
    assemble: AssembleFn,
) -> None:
    """#3816: 조립하고 봇을 등록한 뒤 승인 이벤트의 구독자는 가상 실행기와 게이트웨이
    둘이다(정지의 예약 회수가 이 둘이 끝까지 처리한다는 사실에 기댄다)."""
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    await _own_bot(asm, "live-a")
    handlers = [h for _, h in s.eventbus.get_handlers(OrderApprovedEvent)]
    assert handlers == [
        s.virtual_executor._on_order_approved,
        s.api_gateway._on_order_approved,
    ]


async def test_virtual_order_fills_when_main_marked_ready(
    assemble: AssembleFn,
) -> None:
    """main 이 ready 로 표시한 가상 계좌의 주문은 VirtualExecutor 의 backstop 을
    지나 가상 체결된다."""
    asm = await assemble([])
    s = asm.s
    assert s.runtime_readiness.active_trading_ready(
        "test", broker_type="test", trading_mode=TradingMode.VIRTUAL
    )
    await _fund(s, "test", "bot-1")
    s.virtual_executor.register_bot("bot-1")
    cap = _capture(s, OrderFilledEvent, OrderRejectedEvent, OrderFailedEvent)

    await s.eventbus.publish(_request("test"))

    assert cap.of(OrderRejectedEvent) == []
    assert cap.of(OrderFailedEvent) == []
    assert [e.account_id for e in cap.of(OrderFilledEvent)] == ["test"]


async def test_virtual_fill_is_recorded_through_main_fill_applier(
    assemble: AssembleFn,
) -> None:
    """main 은 VirtualExecutor 에 같은 FillApplier 를 주입하고, 가상 체결은 발행 전에
    trades 와 positions 에 기록된다(#2611)."""
    asm = await assemble([])
    s = asm.s
    assert s.fill_applier is not None
    assert s.virtual_executor._fill_applier is s.fill_applier
    await _fund(s, "test", "bot-1")
    s.virtual_executor.register_bot("bot-1")
    cap = _capture(s, OrderFilledEvent, OrderFailedEvent)

    await s.eventbus.publish(_request("test"))

    assert cap.of(OrderFailedEvent) == []
    (filled,) = cap.of(OrderFilledEvent)
    trades = await s.db.fetch_all(
        "SELECT order_id, account_id, status FROM trades WHERE bot_id = ?", ("bot-1",)
    )
    assert trades == [
        {"order_id": filled.order_id, "account_id": "test", "status": "filled"}
    ]
    positions = await s.db.fetch_all(
        "SELECT account_id, quantity FROM positions WHERE bot_id = ?", ("bot-1",)
    )
    assert positions == [{"account_id": "test", "quantity": 10.0}]


async def test_order_tracker_holds_the_fill_outbox_given_to_fill_applier(
    assemble: AssembleFn,
) -> None:
    """main 은 추적기에 체결 반영기와 같은 outbox 를 주입한다(#2706 만료 가드)."""
    asm = await assemble([])
    s = asm.s
    assert s.fill_outbox is not None
    assert s.order_tracker._outbox is s.fill_outbox
    assert s.fill_applier._outbox is s.fill_outbox


async def test_live_order_of_leaked_virtual_registration_is_only_submitted(
    assemble: AssembleFn,
) -> None:
    """가상 실행기의 등록이 남은 봇 ID라도 실전 계좌의 주문은 가상으로 체결되지 않고
    증권사에만 접수된다."""
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    assert s.virtual_executor._account_service is s.account_service
    await _own_bot(asm, "live-a")
    await _fund(s, "live-a", "bot-1")
    s.virtual_executor.register_bot("bot-1")
    cap = _capture(
        s, OrderSubmittedEvent, OrderFilledEvent, OrderRejectedEvent, OrderFailedEvent
    )

    await s.eventbus.publish(_request("live-a"))

    assert cap.of(OrderRejectedEvent) == []
    assert cap.of(OrderFailedEvent) == []
    assert cap.of(OrderFilledEvent) == []
    assert [e.account_id for e in cap.of(OrderSubmittedEvent)] == ["live-a"]
    placed = [b for b in asm.brokers["live-a"].built if b.placed]
    assert len(placed) == 1


async def _submit_live_buy(
    asm: _Assembly, account_id: str, *, quantity: float = 10.0
) -> OrderSubmittedEvent:
    """LIVE 계좌에 지정가 매수 1건을 게이트 전 구간으로 흘려 broker 접수까지 보낸다."""
    s = asm.s
    await _own_bot(asm, account_id)
    await _fund(s, account_id, "bot-1")
    cap = _capture(s, OrderSubmittedEvent, OrderRejectedEvent, OrderFailedEvent)
    await s.eventbus.publish(_request(account_id, quantity=quantity))
    submitted = cap.of(OrderSubmittedEvent)
    assert len(submitted) == 1, cap.events
    return submitted[0]


async def _apply_fill(
    asm: _Assembly,
    submitted: OrderSubmittedEvent,
    cumulative: float,
    *,
    avg_price: float = 100.0,
) -> float:
    s = asm.s
    record = await s.order_tracker.get(submitted.order_id)
    assert record is not None
    return await s.fill_applier.apply_cumulative(
        account_id=submitted.account_id,
        broker_order_id=submitted.broker_order_id,
        observed_cumulative=cumulative,
        avg_price=avg_price,
        submitted_date=record.submitted_date,
    )


# ── _init_trading 의 배선 ─────────────────────────────────────────────────────


async def test_order_submitted_event_opens_tracked_order(
    assemble: AssembleFn,
) -> None:
    """broker 접수 이벤트가 OrderTracker 에 열린 주문으로 남는다(구독 배선)."""
    asm = await assemble([_kis_account("live-a")])

    submitted = await _submit_live_buy(asm, "live-a")

    open_orders = await asm.s.order_tracker.get_open_orders("live-a")
    assert [o.order_id for o in open_orders] == [submitted.order_id]
    assert open_orders[0].broker_order_id == submitted.broker_order_id


async def test_gateway_holds_assembled_order_tracker(assemble: AssembleFn) -> None:
    """게이트웨이는 조립의 추적기를 쥔다 — 응답 뒤 끊긴 제출의 기록에 쓴다(#3406)."""
    asm = await assemble([_kis_account("live-a")])

    assert asm.s.api_gateway is not None
    assert asm.s.order_tracker is not None
    assert asm.s.api_gateway._order_tracker is asm.s.order_tracker


async def test_fill_is_committed_to_outbox(assemble: AssembleFn) -> None:
    """FillApplier 가 적용한 체결은 fill_outbox 에 한 행으로 커밋된다."""
    asm = await assemble([_kis_account("live-a")])
    submitted = await _submit_live_buy(asm, "live-a")
    before = await asm.s.db.fetch_one("SELECT COUNT(*) AS n FROM fill_outbox")
    assert before is not None and before["n"] == 0

    applied = await _apply_fill(asm, submitted, 10.0)

    assert applied == 10.0
    after = await asm.s.db.fetch_one("SELECT COUNT(*) AS n FROM fill_outbox")
    assert after is not None and after["n"] == 1


async def test_fill_event_is_published_on_enqueue_without_waiting_for_drain(
    assemble: AssembleFn,
) -> None:
    """outbox 에 커밋된 체결은 주기 드레인(여기서는 1시간)을 기다리지 않고
    바로 OrderFilledEvent 로 발행된다(퍼블리셔 통지 배선)."""
    asm = await assemble([_kis_account("live-a")])
    submitted = await _submit_live_buy(asm, "live-a")
    cap = _capture(asm.s, OrderFilledEvent)

    await _apply_fill(asm, submitted, 10.0)
    await _wait_for(lambda: bool(cap.of(OrderFilledEvent)), guard=5.0)

    assert {e.order_id for e in cap.of(OrderFilledEvent)} == {submitted.order_id}


async def test_partial_buy_fill_keeps_reservation_for_unfilled_quantity(
    assemble: AssembleFn,
) -> None:
    """부분체결이면 Treasury 는 미체결 수량의 예약을 남겨 둔다(OrderTracker 주입)."""
    asm = await assemble([_kis_account("live-a")])
    submitted = await _submit_live_buy(asm, "live-a", quantity=10.0)
    treasury = asm.s.treasury_manager.get("live-a")
    budget = treasury.get_budget("bot-1")
    assert budget is not None and budget.reserved == 1000.0
    cap = _capture(asm.s, OrderFilledEvent)

    await _apply_fill(asm, submitted, 4.0)
    await _wait_for(lambda: bool(cap.of(OrderFilledEvent)), guard=5.0)

    budget = treasury.get_budget("bot-1")
    assert budget is not None
    assert budget.reserved == 600.0
    assert budget.spent == 400.0

    # 나머지가 예약보다 싸게 체결돼 전량 체결(terminal)이 되면 남은 예약이 회수된다.
    # 발행은 at-least-once 라 같은 체결이 두 번 올 수 있으므로 누적 10주 체결의
    # 도착을 키로 기다린다.
    await _apply_fill(asm, submitted, 10.0, avg_price=90.0)
    await _wait_for(
        lambda: any(
            e.fill_dedup_key.endswith(":10.0") for e in cap.of(OrderFilledEvent)
        ),
        guard=5.0,
    )
    budget = treasury.get_budget("bot-1")
    assert budget is not None
    assert budget.reserved == 0.0
    assert 400.0 < budget.spent < 1000.0


async def test_ipc_bot_positions_reports_filled_position(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """IPC bot.positions 는 체결로 생긴 봇 포지션을 돌려준다(ServiceRegistry 의
    trade_service 배선)."""
    asm = await assemble([_kis_account("live-a")])
    submitted = await _submit_live_buy(asm, "live-a")
    cap = _capture(asm.s, OrderFilledEvent)
    await _apply_fill(asm, submitted, 10.0)
    await _wait_for(lambda: bool(cap.of(OrderFilledEvent)), guard=5.0)
    bot = SimpleNamespace(config=SimpleNamespace(account_id="live-a"))
    monkeypatch.setattr(
        asm.s.bot_manager,
        "get_bot",
        lambda bot_id: bot if bot_id == "bot-1" else None,
    )

    client = IPCClient(str(asm.s.config.runtime_socket_path()), timeout=5.0)
    response = await client.send("bot.positions", {"bot_id": "bot-1"})

    assert response["status"] == "ok", response
    positions = response["result"]["positions"]
    assert [(p["symbol"], p["quantity"]) for p in positions] == [("005930", 10.0)]


async def test_ipc_service_registry_carries_the_static_config_loaded_by_main(
    assemble: AssembleFn,
) -> None:
    """IPC rule.update 가 기동이 읽은 같은 정적 설정의 seed 를 읽도록 넘긴다(#3043)."""
    asm = await assemble([])
    assert asm.s.ipc_server is not None
    assert asm.s.ipc_server._service_registry.config is asm.s.config


async def test_ipc_signal_connect_channel_is_closed_by_bot_manager(
    assemble: AssembleFn,
) -> None:
    """IPC signal.connect 로 연 채널은 main 이 보관한 레지스트리에 있고, 같은 봇의
    두 번째 connect 는 거부되며, 봇의 실제 정지(감독자의 효과)가 그 채널을 닫는다."""
    asm = await assemble([], before_gateway=_seed_signal_bot_row)
    s = asm.s
    key = await s.bot_manager.rotate_signal_key("bot-1")
    await asyncio.wait_for(s.bot_manager.start_bot("bot-1"), 10)

    response = await _signal_connect(asm, key)
    assert response["status"] == "ok", response
    session_id = response["result"]["session_id"]
    handle = s.signal_channel_registry.get("bot-1", session_id)
    assert handle is not None
    assert handle.closed is False
    second = await _signal_connect(asm, key)
    assert second["status"] == "error"
    assert second["error"]["code"] == "BOT_SIGNAL_CHANNEL_BUSY"

    await asyncio.wait_for(s.bot_manager.stop_bot("bot-1"), 10)

    assert handle.closed is True
    assert handle.close_reason == "bot_stopped"


async def test_account_suspension_has_one_subscriber_that_does_not_wait(
    assemble: AssembleFn,
) -> None:
    """#3654: 조립 뒤 계좌 정지 이벤트의 구독자는 봇 관리자 하나이고, 계좌의 정지는
    봇의 정지를 기다리지 않고 돌아온다(가라앉기는 관리자의 뒤의 태스크가 기다린다)."""
    from ante.eventbus.events import AccountSuspendedEvent

    asm = await assemble([], before_gateway=_seed_signal_bot_row)
    s = asm.s
    handlers = [h for _, h in s.eventbus.get_handlers(AccountSuspendedEvent)]
    assert handlers == [s.bot_manager._on_account_suspended_supervised]
    await asyncio.wait_for(s.bot_manager.start_bot("bot-1"), 10)

    await asyncio.wait_for(
        s.account_service.suspend("test", reason="점검", suspended_by="test"), 10
    )

    [settle] = list(s.bot_manager._settling)
    assert not settle.done()
    await asyncio.wait_for(settle, 10)
    bot = s.bot_manager.get_bot("bot-1")
    assert bot is not None and bot.status.value == "stopped"
    assert bot.get_info()["stop_reason"] == "account_suspended"


async def test_assembled_stop_reclaims_the_reservations_once(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3654: 조립 뒤 봇 정지의 예약 회수는 정지의 단계 한 번이다(봇 정지 이벤트의
    구독자에 Treasury 와 봇 관리자가 없다)."""
    asm = await assemble([], before_gateway=_seed_signal_bot_row)
    s = asm.s
    owners = {
        type(getattr(h, "__self__", h)).__name__
        for _, h in s.eventbus.get_handlers(BotStoppedEvent)
    }
    assert owners & {"Treasury", "BotManager"} == set()
    treasury = s.treasury_manager.get("test")
    calls: list[str] = []
    real = treasury.reclaim_bot_reservations

    async def counted(bot_id: str) -> Any:
        calls.append(bot_id)
        return await real(bot_id)

    monkeypatch.setattr(treasury, "reclaim_bot_reservations", counted)
    await asyncio.wait_for(s.bot_manager.start_bot("bot-1"), 10)
    await asyncio.wait_for(s.bot_manager.stop_bot("bot-1"), 10)
    assert calls == ["bot-1"]


async def test_shutdown_sweeps_signal_channel_opened_over_ipc(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """종료 sweep 은 IPC 로 연 시그널 채널을 'draining' 으로 닫는다."""
    asm = await assemble([])
    _running_signal_bot(asm, monkeypatch)
    response = await _signal_connect(asm)
    assert response["status"] == "ok", response
    handle = asm.s.signal_channel_registry.get(
        "bot-1", response["result"]["session_id"]
    )
    assert handle is not None

    await _shutdown_in_test(asm)

    assert handle.closed is True
    assert handle.close_reason == "draining"


def _running_signal_bot(asm: _Assembly, monkeypatch: pytest.MonkeyPatch) -> None:
    """외부 시그널을 받는 RUNNING 봇 하나를 BotManager 조회에 보이게 한다."""
    from ante.bot.config import BotStatus

    bot = SimpleNamespace(
        status=BotStatus.RUNNING,
        strategy=SimpleNamespace(meta=SimpleNamespace(accepts_external_signals=True)),
        config=SimpleNamespace(account_id="test"),
    )

    async def _validate(key: str) -> str | None:
        return "bot-1" if key == "signal-key" else None

    monkeypatch.setattr(asm.s.bot_manager, "validate_signal_key", _validate)
    monkeypatch.setattr(
        asm.s.bot_manager,
        "get_bot",
        lambda bot_id: bot if bot_id == "bot-1" else None,
    )


async def _signal_connect(asm: _Assembly, key: str = "signal-key") -> dict[str, Any]:
    response: dict[str, Any] = await asm.s.ipc_server._dispatch(
        {
            "id": "c1",
            "command": "signal.connect",
            "args": {"key": key},
            "actor": "agent",
        }
    )
    return response


async def test_stop_order_held_by_gateway_expires_in_session_expiry_loop(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """APIGateway 로 등록된 스탑 주문이 세션 만료 루프의 sweep 에서 만료된다."""
    from ante.gateway.stop_order import StopOrderManager

    session_open = {"value": True}
    monkeypatch.setattr(
        StopOrderManager,
        "_is_session_type_active_now",
        lambda self, session_type, now: session_open["value"],
    )
    real_loop = main_module._stop_session_expiry_loop
    sweeps: list[Any] = []

    async def _loop_without_wait(manager: Any, interval: float = 60.0) -> None:
        sweeps.append(manager)
        await real_loop(manager, interval=0.0)

    monkeypatch.setattr(main_module, "_stop_session_expiry_loop", _loop_without_wait)
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    await _own_bot(asm, "live-a")
    cap = _capture(s, StopOrderExpiredEvent)

    await s.eventbus.publish(
        OrderApprovedEvent(
            account_id="live-a",
            order_id="stop-1",
            bot_id="bot-1",
            strategy_id="strategy-1",
            symbol="005930",
            side="buy",
            quantity=1.0,
            order_type="stop",
            stop_price=200.0,
        )
    )
    await s.stop_order_manager.on_price_update(
        "005930", 100.0, account_id="live-a", is_exchange_tick=True
    )
    assert cap.of(StopOrderExpiredEvent) == []
    session_open["value"] = False
    await _wait_for(lambda: bool(cap.of(StopOrderExpiredEvent)), guard=5.0)

    assert len(sweeps) == 1
    expired = cap.of(StopOrderExpiredEvent)
    assert [(e.account_id, e.reason) for e in expired] == [("live-a", "session_ended")]


async def test_market_buy_reserve_uses_price_of_own_account(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """시장가 매수의 예약액은 주문 계좌의 현재가로 계산된다(계좌별 resolver 주입)."""
    asm = await assemble(
        [
            _kis_account("kv-a", mode=TradingMode.VIRTUAL),
            _kis_account("kv-b", mode=TradingMode.VIRTUAL),
        ]
    )
    s = asm.s
    quotes = {"kv-a": 100.0, "kv-b": 300.0}
    asked: list[tuple[str, str]] = []

    async def _price(symbol: str, *, account_id: str) -> float:
        asked.append((symbol, account_id))
        return quotes[account_id]

    monkeypatch.setattr(s.api_gateway, "get_current_price", _price)
    await _fund(s, "kv-a", "bot-1")
    cap = _capture(s, OrderApprovedEvent, OrderRejectedEvent)

    await s.eventbus.publish(
        _request("kv-a", order_type="market", price=None, quantity=10.0)
    )

    assert cap.of(OrderRejectedEvent) == []
    approved = cap.of(OrderApprovedEvent)
    assert [e.reserved_amount for e in approved] == [1000.0]
    assert ("005930", "kv-a") in asked
    assert all(account_id == "kv-a" for _, account_id in asked)


async def test_rule_quote_injection_survives_treasury_key_error(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Treasury 쪽 주입이 KeyError여도 규칙 엔진은 시세 조회를 받는다(#3097)."""

    def _missing(account_id: str, resolver: Any) -> None:
        raise KeyError(account_id)

    def _break_treasury_injection(asm: _Assembly) -> None:
        monkeypatch.setattr(
            asm.s.treasury_manager, "set_order_reserve_price_resolver", _missing
        )

    asm = await assemble(
        [_kis_account("kv-a", mode=TradingMode.VIRTUAL)],
        before_gateway=_break_treasury_injection,
    )
    s = asm.s
    asked: list[str] = []

    async def _price(symbol: str, *, account_id: str) -> float:
        asked.append(account_id)
        return 100.0

    monkeypatch.setattr(s.api_gateway, "get_current_price", _price)
    await _fund(s, "kv-a", "bot-1")
    cap = _capture(s, OrderValidatedEvent, OrderRejectedEvent)

    await s.eventbus.publish(
        _request("kv-a", order_type="market", price=None, quantity=10.0)
    )

    assert len(cap.of(OrderValidatedEvent)) == 1
    assert asked == ["kv-a"]
    assert [e.reason for e in cap.of(OrderRejectedEvent)] == [
        "market_buy_quote_unavailable: resolver not configured"
    ]


# ── 부팅 때 봇 복원 (#2813) ───────────────────────────────────────────────────

_RESTORE_SOURCE = """
from ante.strategy import Strategy, StrategyMeta


class Restored(Strategy):
    meta = StrategyMeta(
        name="restored", version="1.0.0", description="x", exchange="TEST"
    )

    async def on_step(self, context):
        return []
"""


_SIGNAL_SOURCE = _RESTORE_SOURCE.replace(
    'exchange="TEST"', 'exchange="TEST", accepts_external_signals=True'
)


async def _seed_signal_bot_row(asm: _Assembly) -> None:
    """외부 시그널을 받는 전략의 봇 행 ``bot-1`` 하나(기동이 생성됨으로 복원한다)."""
    from ante.strategy import StrategyMeta
    from ante.strategy.registry import StrategyRegistry

    source = asm.config_dir / "signal.py"
    source.write_text(_SIGNAL_SOURCE, encoding="utf-8")
    registry = StrategyRegistry(asm.s.db)
    await registry.initialize()
    record = await registry.register(
        source,
        StrategyMeta(
            name="restored",
            version="1.0.0",
            description="x",
            accepts_external_signals=True,
        ),
    )
    await asm.s.db.execute(
        "INSERT INTO bots (bot_id, name, strategy_id, account_id, config_json,"
        " status) VALUES ('bot-1', 'bot-1', ?, 'test', '{}', 'created')",
        (record.strategy_id,),
    )


async def _seed_bot_row(asm: _Assembly) -> None:
    from ante.strategy import StrategyMeta
    from ante.strategy.registry import StrategyRegistry

    source = asm.config_dir / "restored.py"
    source.write_text(_RESTORE_SOURCE, encoding="utf-8")
    registry = StrategyRegistry(asm.s.db)
    await registry.initialize()
    record = await registry.register(
        source, StrategyMeta(name="restored", version="1.0.0", description="x")
    )
    await asm.s.db.execute(
        "INSERT INTO bots (bot_id, name, strategy_id, account_id, config_json,"
        " status) VALUES ('b1', 'b1', ?, 'test', '{}', 'running')",
        (record.strategy_id,),
    )


async def test_bots_in_db_are_restored_as_created_before_ipc(
    assemble: AssembleFn,
) -> None:
    """조립 경로가 DB의 봇을 IPC 앞에서 ``created`` 로 복원한다."""
    asm = await assemble([], before_gateway=_seed_bot_row)

    client = IPCClient(str(asm.s.config.runtime_socket_path()), timeout=5.0)
    response = await client.send("bot.info", {"bot_id": "b1"})

    assert response["status"] == "ok", response
    assert response["result"]["bot"]["status"] == "created"
    assert asm.s.bot_manager.get_bot("b1").strategy is None


async def test_restore_step_is_noop_without_bot_manager() -> None:
    """봇 관리자가 없으면 복원 단계는 아무것도 하지 않는다."""
    await main_module._restore_bots(main_module.Services())


# ── 컨텍스트 팩토리의 시세 저장소 (#3120) ─────────────────────────────────────


def _daily_bars(n: int = 5) -> pl.DataFrame:
    timestamps = pl.Series(
        "timestamp", [datetime(2026, 3, 2 + i) for i in range(n)]
    ).dt.replace_time_zone("UTC")
    return pl.DataFrame(
        {
            "timestamp": timestamps,
            "symbol": ["005930"] * n,
            "open": [50000.0 + i for i in range(n)],
            "high": [50100.0 + i for i in range(n)],
            "low": [49900.0 + i for i in range(n)],
            "close": [50050.0 + i for i in range(n)],
            "volume": [1000 + i for i in range(n)],
            "source": ["test"] * n,
        }
    )


async def test_context_factory_holds_the_daemon_parquet_store(
    assemble: AssembleFn,
) -> None:
    """조립된 컨텍스트 팩토리는 데몬이 만든 바로 그 ParquetStore 를 든다."""
    asm = await assemble([])
    s = asm.s

    assert s.parquet_store is not None
    assert s.bot_manager._context_factory._parquet_store is s.parquet_store


@pytest.mark.parametrize(
    ("accounts", "account_id"),
    [([_kis_account("live-a")], "live-a"), ([], "test")],
    ids=["live", "virtual"],
)
async def test_new_bot_context_reads_bars_stored_in_daemon_parquet_store(
    assemble: AssembleFn, accounts: list[Account], account_id: str
) -> None:
    """새로 만든 봇의 컨텍스트는 저장소에 써 둔 일봉을 돌려준다(실전·가상)."""
    from ante.bot.config import BotConfig

    asm = await assemble(accounts)
    s = asm.s
    s.parquet_store.write("005930", "1d", _daily_bars())

    ctx = s.bot_manager._context_factory.create(
        BotConfig(bot_id="bot-ohlcv", strategy_id="s1", account_id=account_id)
    )
    ohlcv = await ctx.get_ohlcv("005930", "1d", limit=10)

    assert ohlcv.height == 5
    assert ohlcv["close"].to_list() == _daily_bars()["close"].to_list()


async def test_restored_bot_context_reads_bars_stored_in_daemon_parquet_store(
    assemble: AssembleFn,
) -> None:
    """부팅 때 복원된 봇의 컨텍스트도 저장소에 써 둔 일봉을 돌려준다."""
    asm = await assemble([], before_gateway=_seed_bot_row)
    s = asm.s
    s.parquet_store.write("005930", "1d", _daily_bars())

    ctx = s.bot_manager.get_bot("b1")._ctx
    ohlcv = await ctx.get_ohlcv("005930", "1d", limit=10)

    assert ohlcv.height == 5


async def test_init_core_store_reads_empty_before_data_dir_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_init_core`` 가 만든 저장소는 데이터 디렉터리가 없을 때 빈 결과를 읽는다."""
    monkeypatch.setattr(core_log_mod, "setup_logging", lambda config: None)
    data_dir = tmp_path / "data"
    config = Config(
        static={"data": {"path": str(data_dir)}}, secrets={}, config_dir=tmp_path
    )
    s = main_module.Services(config=config)
    try:
        await main_module._init_core(s)

        assert not data_dir.exists()
        assert s.parquet_store.read("005930", "1d", limit=10).is_empty()
    finally:
        if s.db is not None:
            await s.db.close()


# ── _init_core·_init_ipc 의 경로 ─────────────────────────────────────────────


async def test_init_core_places_relative_db_path_under_config_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """상대 db.path 는 cwd 가 아니라 config_dir 기준으로 풀려, cold-path CLI 가
    보는 DB 와 같은 파일을 연다."""
    import click

    from ante.cli.main import cli, get_db_path

    monkeypatch.setattr(core_log_mod, "setup_logging", lambda config: None)
    monkeypatch.delenv("ANTE_CONFIG_DIR", raising=False)
    config_dir = tmp_path / "config"
    elsewhere = tmp_path / "cwd"
    config_dir.mkdir()
    elsewhere.mkdir()
    (config_dir / "system.toml").write_text('[db]\npath = "var/ante.db"\n')
    monkeypatch.chdir(elsewhere)
    s = main_module.Services(config=Config.load(config_dir=config_dir))

    await main_module._init_core(s)
    try:
        cli_db = get_db_path(click.Context(cli, obj={"config_dir": config_dir}))
        assert cli_db == str(config_dir / "var" / "ante.db")
        assert Path(cli_db).exists()
        assert not (elsewhere / "var").exists()
    finally:
        assert s.db is not None
        await s.db.close()


async def test_init_core_reuses_config_loaded_by_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """_init_core 는 이미 로드된 Config 를 다시 읽지 않고 그 설정으로 DB 를 연다."""
    monkeypatch.setattr(core_log_mod, "setup_logging", lambda config: None)
    loaded_dir = tmp_path / "loaded"
    env_dir = tmp_path / "env"
    loaded_dir.mkdir()
    env_dir.mkdir()
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(env_dir))
    db_file = loaded_dir / "custom.db"
    config = Config(
        static={"db": {"path": str(db_file)}}, secrets={}, config_dir=loaded_dir
    )
    s = main_module.Services(config=config)

    await main_module._init_core(s)
    try:
        assert db_file.exists()
        assert not (env_dir / "db").exists()
        assert s.config is config
    finally:
        assert s.db is not None
        await s.db.close()


async def test_ipc_server_listens_on_runtime_socket_path(
    assemble: AssembleFn,
) -> None:
    """IPC 서버는 기본값 ``<config_dir>/run/ante.sock`` 에서 요청을 받고, CLI 의
    소켓 resolver 도 같은 경로를 낸다."""
    from ante.cli.commands.ipc_helpers import get_socket_path

    asm = await assemble([])
    socket_path = get_socket_path(asm.config_dir)
    assert socket_path == str(asm.config_dir / "run" / "ante.sock")

    client = IPCClient(socket_path, timeout=5.0)
    response = await client.send("bot.positions", {"bot_id": "missing"})

    assert response["status"] == "error"
    assert response["error"]["code"] == "BOT_NOT_FOUND"


async def test_ipc_server_listens_on_overridden_socket_path(
    assemble: AssembleFn,
) -> None:
    """``[runtime] socket_path`` override 가 있으면 IPC 서버는 그 경로에서 요청을
    받고, CLI 의 소켓 resolver 도 같은 경로를 낸다."""
    from ante.cli.commands.ipc_helpers import get_socket_path

    asm = await assemble([], static={"runtime": {"socket_path": "sock/alt.sock"}})
    (asm.config_dir / "system.toml").write_text(
        '[runtime]\nsocket_path = "sock/alt.sock"\n'
    )
    socket_path = get_socket_path(asm.config_dir)
    assert socket_path == str(asm.config_dir / "sock" / "alt.sock")
    assert not (asm.config_dir / "run" / "ante.sock").exists()

    client = IPCClient(socket_path, timeout=5.0)
    response = await client.send("bot.positions", {"bot_id": "missing"})

    assert response["error"]["code"] == "BOT_NOT_FOUND"


# ── _init_gateway 의 스트림 연동 (#2804) ──────────────────────────────────────


class _RecordingStreamClient:
    """KISStreamClient 더블. 생성 인자와 해제를 기록하고 외부에 접속하지 않는다."""

    instances: list[_RecordingStreamClient] = []

    def __init__(self, websocket_url: str, *args: Any, **kwargs: Any) -> None:
        self.websocket_url = websocket_url
        self.account_id = kwargs.get("account_id", "")
        self.disconnected = False
        _RecordingStreamClient.instances.append(self)

    is_connected = False
    subscribed_symbols: set[str] = set()

    def on_price(self, callback: Any) -> None:
        return None

    def on_execution(self, callback: Any) -> None:
        return None

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        self.disconnected = True

    async def subscribe_execution(self) -> None:
        return None

    async def subscribe(self, symbol: str) -> bool:
        return True

    async def unsubscribe(self, symbol: str) -> None:
        return None


async def test_live_account_stream_is_registered_and_closed_on_shutdown(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LIVE kis-domestic 계좌는 어댑터의 URL로 스트림이 등록되고 종료가 해제한다.

    가상 계좌에는 스트림이 없다."""
    import ante.broker.kis_stream as kis_stream_mod

    url = "ws://ops.koreainvestment.com:31000"
    _RecordingStreamClient.instances = []
    monkeypatch.setattr(kis_stream_mod, "KISStreamClient", _RecordingStreamClient)
    monkeypatch.setattr(_FakeBroker, "websocket_url", url)
    asm = await assemble(
        [_kis_account("live-a"), _kis_account("virt-a", mode=TradingMode.VIRTUAL)]
    )

    assert list(asm.s.stream_integrations) == ["live-a"]
    clients = _RecordingStreamClient.instances
    assert [(c.account_id, c.websocket_url) for c in clients] == [("live-a", url)]

    await _shutdown_in_test(asm)

    assert _RecordingStreamClient.instances[0].disconnected


async def test_assembled_stream_does_not_poll_gateway_after_disconnect(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """조립된 스트림 연동은 끊김 뒤에도 REST 폴링을 시작하지 않는다 (#2804).

    폴링은 주문과 같은 계좌별 호출 한도를 써서 주문을 늦추므로 켜지 않는다."""
    import ante.broker.kis_stream as kis_stream_mod
    from ante.eventbus.events import StreamDisconnectedEvent

    _RecordingStreamClient.instances = []
    monkeypatch.setattr(kis_stream_mod, "KISStreamClient", _RecordingStreamClient)
    monkeypatch.setattr(
        _FakeBroker, "websocket_url", "ws://ops.koreainvestment.com:31000"
    )
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    assert s.api_gateway is not None
    price_calls: list[str] = []

    async def _price(symbol: str, *, account_id: str) -> float:
        price_calls.append(symbol)
        return 100.0

    monkeypatch.setattr(s.api_gateway, "get_current_price", _price)
    await s.eventbus.publish(
        OrderApprovedEvent(
            account_id="live-a",
            order_id="stop-1",
            bot_id="bot-1",
            strategy_id="strategy-1",
            symbol="005930",
            side="sell",
            quantity=1.0,
            order_type="stop",
            stop_price=50.0,
        )
    )
    integration = s.stream_integrations["live-a"]

    await s.eventbus.publish(
        StreamDisconnectedEvent(account_id="live-a", broker="kis", reason="test")
    )
    for _ in range(20):
        await asyncio.sleep(0)

    assert price_calls == []
    assert integration._fallback_task is None
    assert not integration.is_fallback_active


# ── _init_gateway 의 기동 순서와 readiness ────────────────────────────────────


async def test_reconcile_starts_only_after_every_fill_catch_up(
    assemble: AssembleFn,
) -> None:
    """모든 계좌의 체결 카치업이 끝난 뒤에야 ReconcileScheduler 가 시작한다."""
    asm = await assemble([_kis_account("live-a"), _kis_account("live-b")])

    catch_ups = [i for i, e in enumerate(asm.log) if e.startswith("fill_catch_up:")]
    starts = [i for i, e in enumerate(asm.log) if e.startswith("reconcile_start:")]
    assert len(catch_ups) == 2 and len(starts) == 2, asm.log
    assert max(catch_ups) < min(starts), asm.log


async def test_startup_reconcile_defers_external_buy_per_failed_catch_up(
    assemble: AssembleFn,
) -> None:
    """체결 카치업에 실패한 계좌마다 기동 대사가 외부 매수 분류를 미루고,
    성공한 계좌는 미루지 않는다(다른 계좌의 실패 표시는 지워지지 않는다)."""
    asm = await assemble(
        [_kis_account("live-a"), _kis_account("live-b"), _kis_account("live-c")],
        fill_succeeds={"live-a": False, "live-b": False, "live-c": True},
    )

    first_runs: dict[str, bool] = {}
    for account_id, skip in asm.reconcile_runs:
        first_runs.setdefault(account_id, skip)
    assert first_runs == {"live-a": True, "live-b": True, "live-c": False}


async def test_global_fill_skip_marks_exempt_ready_and_live_not_ready(
    assemble: AssembleFn,
) -> None:
    """연결된 broker 가 없어 체결 복구를 통째로 건너뛰면, 면제 계좌는 ready 로,
    LIVE 계좌는 사유와 함께 not_ready 로 표시된다."""
    asm = await assemble(
        [_kis_account("live-a"), _kis_account("kv-a", mode=TradingMode.VIRTUAL)],
        connect_errors={"live-a": RuntimeError("connect refused")},
    )
    readiness = asm.s.runtime_readiness

    assert readiness.is_ready("kv-a", ReadinessFlag.FILL_RECONCILE)
    assert not readiness.is_ready("live-a", ReadinessFlag.FILL_RECONCILE)
    assert (
        readiness.get_reason("live-a", ReadinessFlag.FILL_RECONCILE)
        == "fill_init_skipped_no_broker"
    )


async def test_outbox_rows_left_unpublished_are_redelivered_without_broker(
    assemble: AssembleFn,
) -> None:
    """연결된 broker 가 없어도 기동 시 미발행 outbox 행이 재전달되고, 이미 구독된
    시스템 소비자(TradeRecorder 의 체결 알림)가 그 이벤트를 받는다."""
    seen: list[OrderFilledEvent] = []
    notes: list[NotificationEvent] = []

    async def _seed(asm: _Assembly) -> None:
        assert asm.s.eventbus is not None
        asm.s.eventbus.subscribe(OrderFilledEvent, seen.append, priority=-1000)
        asm.s.eventbus.subscribe(NotificationEvent, notes.append, priority=-1000)
        await asm.s.fill_outbox.enqueue(
            fill_dedup_key="seed-order:1.0",
            payload={
                "account_id": "test",
                "order_id": "seed-order",
                "broker_order_id": "BRK-seed",
                "bot_id": "bot-1",
                "strategy_id": "strategy-1",
                "symbol": "005930",
                "side": "buy",
                "quantity": 1.0,
                "price": 100.0,
            },
        )

    await assemble([], before_gateway=_seed)

    assert [e.order_id for e in seen] == ["seed-order"]
    fill_notes = [n for n in notes if n.category == "trade"]
    assert [n.title for n in fill_notes] == ["체결 완료 (매수)"]
    assert "bot-1" in fill_notes[0].message


async def test_outbox_publisher_redelivers_before_starting_drain_loop(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """퍼블리셔는 기동 재전달을 마친 뒤에 주기 드레인 루프를 시작한다."""
    calls: list[str] = []

    def _record(asm: _Assembly) -> None:
        publisher = asm.s.fill_outbox_publisher
        real_catch_up = publisher.catch_up_once
        real_start = publisher.start

        async def _catch_up() -> int:
            calls.append("catch_up_once")
            return await real_catch_up()

        async def _start() -> None:
            calls.append("start")
            await real_start()

        monkeypatch.setattr(publisher, "catch_up_once", _catch_up)
        monkeypatch.setattr(publisher, "start", _start)

    await assemble([], before_gateway=_record)

    assert calls == ["catch_up_once", "start"]


async def test_self_healing_starts_after_every_startup_init_step(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """self-healing 루프는 treasury·체결 복구·outbox·대사 기동이 모두 끝난 뒤에
    시작한다."""
    order: list[str] = []

    def _after(name: str) -> None:
        real = getattr(main_module, name)

        async def _wrapped(*args: Any, **kwargs: Any) -> Any:
            result = await real(*args, **kwargs)
            order.append(name)
            return result

        monkeypatch.setattr(main_module, name, _wrapped)

    for name in (
        "_init_treasury_sync",
        "_init_fill_recovery_schedulers",
        "_init_fill_outbox_publisher",
        "_init_reconcile_scheduler",
    ):
        _after(name)
    real_start = main_module._start_readiness_self_healing

    def _start(s: Any, accounts: list[Any]) -> None:
        order.append("_start_readiness_self_healing")
        real_start(s, accounts)

    monkeypatch.setattr(main_module, "_start_readiness_self_healing", _start)

    asm = await assemble([_kis_account("live-a")])

    assert asm.s.readiness_self_healing_task is not None
    assert "_start_readiness_self_healing" in order, order
    started_at = order.index("_start_readiness_self_healing")
    for step in (
        "_init_treasury_sync",
        "_init_fill_recovery_schedulers",
        "_init_fill_outbox_publisher",
        "_init_reconcile_scheduler",
    ):
        assert step in order[:started_at], (step, order)


async def test_account_down_at_startup_recovers_after_broker_returns(
    assemble: AssembleFn,
) -> None:
    """기동 때 연결에 실패한 LIVE 계좌는 broker 가 돌아오면 self-healing 이
    ready 로 되돌린다."""
    asm = await assemble(
        [_kis_account("live-a")],
        static={
            "readiness": {
                "self_healing_interval_seconds": 0.01,
                "self_healing_backoff_base_seconds": 0.01,
                "self_healing_backoff_max_seconds": 0.01,
            }
        },
        connect_errors={"live-a": RuntimeError("connect refused")},
    )
    readiness = asm.s.runtime_readiness
    assert not readiness.is_ready("live-a", ReadinessFlag.BROKER)
    down = asm.brokers["live-a"]
    connects_at_startup = down.connects
    # 내려가 있는 동안 루프가 다시 연결을 시도한다.
    await _wait_for(lambda: down.connects > connects_at_startup)
    assert not readiness.is_ready("live-a", ReadinessFlag.BROKER)

    down.connect_error = None
    await _wait_for(
        lambda: readiness.active_trading_ready(
            "live-a", broker_type="kis-domestic", trading_mode=TradingMode.LIVE
        )
    )

    assert readiness.is_ready("live-a", ReadinessFlag.BROKER)


async def test_reconcile_disabled_lets_orders_through_on_every_account(
    assemble: AssembleFn,
) -> None:
    """reconcile.enabled=false 면 기동이 전 계좌의 reconcile 요구를 면제해, 기동이
    끝난 시점부터 모든 LIVE 계좌의 주문이 게이트를 지난다.

    self-healing 도 not_ready 인 reconcile 을 ready 로 바꾸지만, 앞 계좌(live-a)가
    내려가 있고 backoff 가 1시간이면 루프는 그 계좌에서 기다린다. 그 동안 뒤 계좌
    (live-b, live-c)의 주문은 기동의 표시로만 통과한다.
    """
    asm = await assemble(
        [_kis_account("live-a"), _kis_account("live-b"), _kis_account("live-c")],
        static={
            "reconcile": {"enabled": False},
            "readiness": {
                "self_healing_interval_seconds": 3600,
                "self_healing_backoff_base_seconds": 3600,
                "self_healing_backoff_max_seconds": 3600,
            },
        },
        connect_errors={"live-a": RuntimeError("connect refused")},
    )
    assert [a.account_id for a in await asm.s.account_service.list()] == [
        "live-a",
        "live-b",
        "live-c",
    ]
    # 기동의 connect 1회 뒤 self-healing 이 live-a 를 한 번 더 시도하고 backoff 에
    # 들어갈 때까지 기다린다.
    down = asm.brokers["live-a"]
    await _wait_for(lambda: down.connects >= 2)

    assert asm.reconcile_runs == []
    # 내려간 계좌(live-a)도 reconcile 요구는 면제된다(그 계좌 주문은 broker 로 막힌다).
    readiness = asm.s.runtime_readiness
    assert readiness.is_ready("live-a", ReadinessFlag.RECONCILE)
    assert not readiness.is_ready("live-a", ReadinessFlag.BROKER)
    for account_id in ("live-b", "live-c"):
        submitted = await _submit_live_buy(asm, account_id)
        assert submitted.account_id == account_id


# ── _shutdown 의 정리 순서 ────────────────────────────────────────────────────


async def test_shutdown_stops_stop_order_manager_between_ipc_gate_and_bots(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """종료 때 StopOrderManager.stop() 은 IPC 새 연결 차단 뒤, 봇 전체 중지 앞이다."""
    asm = await assemble([])
    s = asm.s
    order: list[str] = []

    def _track(obj: Any, name: str) -> None:
        real = getattr(obj, name)

        async def _wrapped(*args: Any, **kwargs: Any) -> Any:
            order.append(name)
            return await real(*args, **kwargs)

        monkeypatch.setattr(obj, name, _wrapped)

    _track(s.ipc_server, "stop_accepting")
    _track(s.stop_order_manager, "stop")
    _track(s.bot_manager, "stop_all")

    await _shutdown_in_test(asm)

    assert order == ["stop_accepting", "stop", "stop_all"]


async def test_shutdown_disconnects_only_already_connected_brokers(
    assemble: AssembleFn,
) -> None:
    """종료는 이미 연결된 broker 만 끊고, 연결되지 않았던 계좌에는 새로 연결하지
    않는다."""
    asm = await assemble(
        [_kis_account("live-a"), _kis_account("live-b")],
        static={
            "readiness": {
                "self_healing_interval_seconds": 3600,
                "self_healing_backoff_base_seconds": 3600,
                "self_healing_backoff_max_seconds": 3600,
            }
        },
        connect_errors={"live-b": RuntimeError("connect refused")},
    )
    connected = asm.brokers["live-a"].built
    assert len(connected) == 1
    down = asm.brokers["live-b"]
    down.connect_error = None
    connects_before = down.connects

    await _shutdown_in_test(asm)

    assert connected[0].disconnected is True
    assert down.connects == connects_before


async def test_shutdown_stops_fill_outbox_publisher(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """종료는 FillOutboxPublisher 를 멈춘다(graceful stop 을 shutdown 이 맡는다)."""
    asm = await assemble([])
    s = asm.s
    stops: list[bool] = []
    real_stop = s.fill_outbox_publisher.stop

    async def _stop() -> None:
        stops.append(True)
        await real_stop()

    monkeypatch.setattr(s.fill_outbox_publisher, "stop", _stop)

    await _shutdown_in_test(asm)

    assert stops == [True]


async def test_ipc_bot_status_enriches_positions(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """IPC bot.status 는 trade_service 로 봇 포지션을 보강한다."""
    asm = await assemble([_kis_account("live-a")])
    submitted = await _submit_live_buy(asm, "live-a")
    cap = _capture(asm.s, OrderFilledEvent)
    await _apply_fill(asm, submitted, 10.0)
    await _wait_for(lambda: bool(cap.of(OrderFilledEvent)), guard=5.0)
    bot = SimpleNamespace(
        bot_id="bot-1",
        config=SimpleNamespace(account_id="live-a"),
        get_info=lambda: {
            "bot_id": "bot-1",
            "strategy_id": "strategy-1",
            "account_id": "live-a",
        },
    )
    monkeypatch.setattr(
        asm.s.bot_manager,
        "get_bot",
        lambda bot_id: bot if bot_id == "bot-1" else None,
    )

    client = IPCClient(str(asm.s.config.runtime_socket_path()), timeout=5.0)
    response = await client.send("bot.status", {"bot_id": "bot-1"})

    assert response["status"] == "ok", response
    positions = response["result"]["bot"]["positions"]
    assert [(p["symbol"], p["quantity"]) for p in positions] == [("005930", 10.0)]


# ── 계좌마다 일일 보고 (#3089) ────────────────────────────────────────────────


async def _seed_test_account(seed: AccountService) -> None:
    await seed.create_default_test_account()


async def _seed_suspended_test_account(seed: AccountService) -> None:
    await seed.create_default_test_account()
    await seed.suspend("test", reason="#3089", suspended_by="test")


async def _snapshot_rows(s: main_module.Services) -> dict[str, int]:
    rows = await s.db.fetch_all(
        "SELECT account_id, COUNT(*) AS n FROM treasury_daily_snapshots"
        " GROUP BY account_id"
    )
    return {r["account_id"]: r["n"] for r in rows}


@pytest.mark.parametrize(
    ("before_seed", "kis_a_suspended", "expected_order"),
    [
        (_seed_suspended_test_account, False, ["test", "kis-a", "kis-b"]),
        (_seed_test_account, False, ["test", "kis-a", "kis-b"]),
        (None, True, ["kis-a", "kis-b"]),
    ],
    ids=["test_first_suspended", "test_first_active", "kis_first_suspended"],
)
async def test_every_account_gets_its_own_daily_report_and_snapshot(
    assemble: AssembleFn,
    before_seed: Callable[[AccountService], Awaitable[None]] | None,
    kis_a_suspended: bool,
    expected_order: list[str],
) -> None:
    """삭제되지 않은 계좌마다 스케줄러가 하나씩 생기고, 보고 한 바퀴 뒤 계좌마다
    스냅샷이 1행 생긴다. 첫 계좌가 test·정지 계좌여도 다른 계좌를 막지 않는다."""

    async def _seed(seed: AccountService) -> None:
        if before_seed is not None:
            await before_seed(seed)

    asm = await assemble(
        [_kis_account("kis-a"), _kis_account("kis-b")], before_seed=_seed
    )
    s = asm.s
    if kis_a_suspended:
        await s.account_service.suspend("kis-a", reason="#3089", suspended_by="t")
    assert [a.account_id for a in await s.account_service.list()] == expected_order

    assert list(s.daily_report_schedulers) == expected_order
    for account_id, scheduler in s.daily_report_schedulers.items():
        assert scheduler._account_id == account_id
        assert scheduler._task.get_name() == f"daily-report-scheduler:{account_id}"
    assert await _snapshot_rows(s) == {}

    for scheduler in s.daily_report_schedulers.values():
        await scheduler.run_once(target_date=date(2026, 3, 19))

    assert await _snapshot_rows(s) == dict.fromkeys(expected_order, 1)


async def test_second_account_daily_loss_limit_judges_with_its_own_snapshot(
    assemble: AssembleFn,
) -> None:
    """둘째 계좌의 일일 손실 한도가 그 계좌의 전일 스냅샷(일일 보고가 기록한 분모)으로
    판정해 주문을 거부한다. 날짜는 규칙 엔진과 같은 기준(고정한 시계의 KST 오늘)이다."""
    rules = [
        {"type": "trading_hours", "enabled": False},
        {"type": "daily_loss_limit", "max_daily_loss_percent": 0.05},
    ]
    asm = await assemble(
        [_kis_account("kis-a"), _kis_account("kis-b")],
        static={"accounts": {"kis-a": {"rules": rules}, "kis-b": {"rules": rules}}},
    )
    s = asm.s
    await _fund(s, "kis-b", "bot-1")
    manual = ManualClock(datetime(2026, 3, 20, 3, 0, tzinfo=UTC))
    with clock.use_clock(manual):
        yesterday = clock.now(_KST).date() - timedelta(days=1)
        for scheduler in s.daily_report_schedulers.values():
            await scheduler.run_once(target_date=yesterday)
        await s.db.execute(
            "INSERT INTO position_history (bot_id, symbol, action, quantity, price,"
            " pnl, timestamp, account_id) VALUES (?, ?, 'sell', ?, ?, ?, ?, ?)",
            (
                "bot-1",
                "005930",
                10.0,
                100.0,
                -1_000_000.0,
                clock.now(UTC).isoformat(),
                "kis-b",
            ),
        )
        cap = _capture(s, OrderRejectedEvent, OrderSubmittedEvent)

        await s.eventbus.publish(_request("kis-b"))

    assert cap.of(OrderSubmittedEvent) == []
    (rejected,) = cap.of(OrderRejectedEvent)
    assert rejected.account_id == "kis-b"
    assert "Daily loss limit" in rejected.reason


async def test_shutdown_stops_every_daily_report_scheduler_even_if_one_fails(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """실제 ``_shutdown`` 이 모든 계좌의 스케줄러를 멈춘다. 한 스케줄러의 종료가
    예외여도 나머지는 멈춘다."""
    asm = await assemble([_kis_account("kis-a"), _kis_account("kis-b")])
    schedulers = dict(asm.s.daily_report_schedulers)
    first = schedulers["kis-a"]
    real_stop = first.stop

    async def _failing_stop() -> None:
        await real_stop()
        raise RuntimeError("stop failed (#3089)")

    monkeypatch.setattr(first, "stop", _failing_stop)

    await _shutdown_in_test(asm)

    assert list(schedulers) == ["kis-a", "kis-b"]
    assert [sch._task for sch in schedulers.values()] == [None, None]
    assert asm.s.daily_report_schedulers == {}


async def test_one_account_report_failure_does_not_block_other_accounts(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """한 계좌의 보고가 예외로 끝나도 다른 계좌의 보고·스냅샷은 생긴다."""
    asm = await assemble([_kis_account("kis-a"), _kis_account("kis-b")])
    s = asm.s

    async def _broken(snapshot_date: str) -> dict[str, Any] | None:
        raise RuntimeError("snapshot read failed (#3089)")

    monkeypatch.setattr(s.treasury_manager.get("kis-a"), "get_daily_snapshot", _broken)
    results: dict[str, Any] = {}
    for account_id, scheduler in s.daily_report_schedulers.items():
        try:
            results[account_id] = await scheduler.run_once(
                target_date=date(2026, 3, 19)
            )
        except RuntimeError as exc:
            results[account_id] = str(exc)

    assert results == {"kis-a": "snapshot read failed (#3089)", "kis-b": False}
    assert await _snapshot_rows(s) == {"kis-b": 1}


async def test_broken_trading_hours_end_skips_only_that_account(
    assemble: AssembleFn, caplog: pytest.LogCaptureFixture
) -> None:
    """한 계좌의 거래 시간 종료가 깨져 있으면 조립은 예외 없이 끝나고, 그 계좌만
    스케줄러 없이 넘어간다. 건너뛴 계좌 ID 는 ERROR 로그에 남는다."""
    broken = _kis_account("kis-a")
    broken.trading_hours_end = "broken"
    with caplog.at_level(logging.ERROR, logger="ante.main"):
        asm = await assemble([broken, _kis_account("kis-b")])

    assert list(asm.s.daily_report_schedulers) == ["kis-b"]
    errors = [
        r
        for r in caplog.records
        if r.name == "ante.main" and r.levelno >= logging.ERROR
    ]
    assert any("kis-a" in r.getMessage() for r in errors), [
        r.getMessage() for r in errors
    ]


async def test_daily_report_scheduler_assembly_with_no_accounts() -> None:
    """삭제되지 않은 계좌가 없으면 스케줄러는 0개이고 예외가 없다(서비스 직접 구성 —
    ``assemble`` 은 첫 부팅 경로가 test 계좌를 만들어 0개를 만들 수 없다)."""
    from ante.core import Database
    from ante.eventbus import EventBus

    with tempfile.TemporaryDirectory(prefix="aw", dir="/tmp") as tmp:
        db = Database(str(Path(tmp) / "t.db"))
        await db.connect()
        try:
            bus = EventBus()
            accounts = AccountService(db=db, eventbus=bus)
            await accounts.initialize()
            s = main_module.Services(
                db=db, eventbus=bus, config=Config(static={}, secrets={})
            )
            s.account_service = accounts

            await main_module._init_daily_report_scheduler(s)

            assert await accounts.list() == []
            assert s.daily_report_schedulers == {}
        finally:
            await db.close()


# ── 기동 중 알림이 텔레그램에 닿는다 (#3109) ─────────────────────────────────


async def test_startup_broker_connect_failure_reaches_telegram(
    assemble: AssembleFn,
) -> None:
    """LIVE 계좌의 브로커 연결 실패로 기동하면 해제 뒤 「Broker 연결 실패」가 닿는다."""
    telegram = _FakeTelegram()
    await assemble(
        [_kis_account("live-a")],
        connect_errors={"live-a": RuntimeError("connect refused")},
        telegram=telegram,
    )

    await _wait_for(lambda: "Broker 연결 실패" in telegram.titles)


async def test_startup_stream_init_failure_reaches_telegram(
    assemble: AssembleFn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """실시간 시세 연동 초기화가 실패하면 해제 뒤 「실시간 시세 연결 실패」가 닿는다."""

    async def _fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("stream down")

    monkeypatch.setattr(main_module, "_init_stream_integration", _fail)
    monkeypatch.setattr(_FakeBroker, "websocket_url", "ws://stream.invalid:1")
    telegram = _FakeTelegram()
    await assemble([_kis_account("live-a")], telegram=telegram)

    await _wait_for(lambda: "실시간 시세 연결 실패" in telegram.titles)


async def test_startup_treasury_sync_failure_reaches_telegram(
    assemble: AssembleFn,
) -> None:
    """Treasury 동기화 시작 실패 뒤 해제하면 「Treasury 잔고 동기화 실패」가 닿는다."""

    def _break_sync(asm: _Assembly) -> None:
        treasury = asm.s.treasury_manager.get("live-a")

        def _raise(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("sync down")

        treasury.start_sync = _raise

    telegram = _FakeTelegram()
    await assemble(
        [_kis_account("live-a")], before_gateway=_break_sync, telegram=telegram
    )

    await _wait_for(lambda: "Treasury 잔고 동기화 실패" in telegram.titles)


async def test_blocked_telegram_does_not_delay_startup(
    assemble: AssembleFn,
) -> None:
    """텔레그램 전송이 막혀 있어도 기동이 끝나 IPC 서버가 뜨고, 알림은 쌓여 있다가
    전송이 풀리면 나간다."""
    telegram = _FakeTelegram(blocked=True)
    asm = await asyncio.wait_for(
        assemble(
            [_kis_account("live-a")],
            connect_errors={"live-a": RuntimeError("connect refused")},
            telegram=telegram,
        ),
        timeout=15.0,
    )

    assert asm.s.ipc_server is not None
    assert telegram.titles == []

    telegram.gate.set()
    await _wait_for(lambda: "Broker 연결 실패" in telegram.titles)


# ── 기동 때 서지 못한 실시간 시세 연동의 재시도 (#3337) ───────────────────────


class _RetryStreamClient:
    """KISStreamClient 더블. ``fail`` 이 참인 동안 접속이 실패한다(외부 접속 없음)."""

    instances: list[_RetryStreamClient] = []
    fail = False
    connect_calls = 0

    def __init__(self, websocket_url: str, *args: Any, **kwargs: Any) -> None:
        self.account_id = kwargs.get("account_id", "")
        self.price_callbacks: list[Any] = []
        self.on_execution_calls = 0
        self.subscribe_execution_calls = 0
        self.symbols: set[str] = set()
        self.is_connected = False
        _RetryStreamClient.instances.append(self)

    @property
    def subscribed_symbols(self) -> set[str]:
        return set(self.symbols)

    def on_price(self, callback: Any) -> None:
        self.price_callbacks.append(callback)

    def on_execution(self, callback: Any) -> None:
        self.on_execution_calls += 1

    async def connect(self) -> None:
        _RetryStreamClient.connect_calls += 1
        if _RetryStreamClient.fail:
            raise RuntimeError("접속 승인 키 요청 실패 (가짜)")
        self.is_connected = True

    async def disconnect(self) -> None:
        self.is_connected = False

    async def subscribe_execution(self) -> None:
        self.subscribe_execution_calls += 1

    async def subscribe(self, symbol: str) -> bool:
        self.symbols.add(symbol)
        return True

    async def unsubscribe(self, symbol: str) -> None:
        self.symbols.discard(symbol)

    async def tick(self, symbol: str, price: float) -> None:
        for callback in self.price_callbacks:
            await callback(symbol, price)


_HEAL_FAST = {
    "readiness": {
        "self_healing_interval_seconds": 0.01,
        "self_healing_backoff_base_seconds": 0.01,
        "self_healing_backoff_max_seconds": 0.01,
    }
}


@pytest.fixture
def retry_stream(monkeypatch: pytest.MonkeyPatch) -> type[_RetryStreamClient]:
    """가짜 스트림을 깔고 재시도 간격을 0으로, 세션 판정을 정규장 안으로 둔다."""
    import ante.broker.kis_stream as kis_stream_mod
    from ante.gateway.stop_order import StopOrderManager

    _RetryStreamClient.instances = []
    _RetryStreamClient.fail = False
    _RetryStreamClient.connect_calls = 0
    monkeypatch.setattr(kis_stream_mod, "KISStreamClient", _RetryStreamClient)
    monkeypatch.setattr(
        _FakeBroker, "websocket_url", "ws://ops.koreainvestment.com:31000"
    )
    monkeypatch.setattr(
        main_module, "STREAM_RETRY_INTERVAL_SECONDS", 0.0, raising=False
    )
    monkeypatch.setattr(
        StopOrderManager,
        "_is_session_type_active_now",
        lambda self, session_type, now: True,
    )
    return _RetryStreamClient


async def _became(predicate: Callable[[], bool], *, guard: float = 5.0) -> bool:
    """``predicate`` 가 ``guard`` 초 안에 참이 되면 참."""
    try:
        await _wait_for(predicate, guard=guard)
    except TimeoutError:
        return False
    return True


def _stream_owners_on_bus(s: main_module.Services) -> dict[int, dict[type, int]]:
    """이벤트 버스에 걸린 StreamIntegration 인스턴스별·이벤트 종류별 처리기 수."""
    from ante.gateway.stream_integration import StreamIntegration

    assert s.eventbus is not None
    owners: dict[int, dict[type, int]] = {}
    for event_type, handlers in s.eventbus._handlers.items():
        for _, handler in handlers:
            owner = getattr(handler, "__self__", None)
            if isinstance(owner, StreamIntegration):
                per_type = owners.setdefault(id(owner), {})
                per_type[event_type] = per_type.get(event_type, 0) + 1
    return owners


def _stream_notes(notes: list[NotificationEvent]) -> list[NotificationEvent]:
    return [n for n in notes if n.title == "실시간 시세 연결 실패"]


def _collect_notes(notes: list[NotificationEvent]) -> Callable[[_Assembly], None]:
    def _hook(asm: _Assembly) -> None:
        assert asm.s.eventbus is not None
        asm.s.eventbus.subscribe(NotificationEvent, notes.append, priority=-1000)

    return _hook


def _approved_stop_sell(account_id: str) -> OrderApprovedEvent:
    return OrderApprovedEvent(
        account_id=account_id,
        order_id="stop-1",
        bot_id="bot-1",
        strategy_id="strategy-1",
        symbol="005930",
        side="sell",
        quantity=1.0,
        order_type="stop",
        stop_price=95.0,
    )


async def test_stream_failed_at_startup_is_rebuilt_and_its_stop_triggers_on_tick(
    assemble: AssembleFn, retry_stream: type[_RetryStreamClient]
) -> None:
    """기동 때 접속이 실패한 계좌는 재시도가 연동을 세우고, 그 계좌의 스탑 주문이
    그 연동의 틱으로 세션 진입 표지를 얻고 발동한다."""
    retry_stream.fail = True
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    assert s.stream_integrations == {}
    retry_stream.fail = False

    assert await _became(lambda: "live-a" in s.stream_integrations)
    integration = s.stream_integrations["live-a"]
    client = integration._stream
    await _own_bot(asm, "live-a")
    cap = _capture(s, StopOrderTriggeredEvent)
    await s.eventbus.publish(_approved_stop_sell("live-a"))
    order = next(iter(s.stop_order_manager._orders.values()))
    assert order.entered_session is False

    await client.tick("005930", 100.0)
    assert order.entered_session is True
    assert cap.of(StopOrderTriggeredEvent) == []
    await client.tick("005930", 90.0)

    assert [e.account_id for e in cap.of(StopOrderTriggeredEvent)] == ["live-a"]


async def test_stream_is_built_after_broker_self_heals(
    assemble: AssembleFn, retry_stream: type[_RetryStreamClient]
) -> None:
    """기동 때 증권사 연결이 실패한 계좌는 회복 전에는 연동을 만들지 않고, 자가
    회복 뒤 재시도가 연동을 세운다."""
    asm = await assemble(
        [_kis_account("live-a")],
        static=_HEAL_FAST,
        connect_errors={"live-a": RuntimeError("connect refused")},
    )
    s = asm.s
    down = asm.brokers["live-a"]
    startup_connects = down.connects
    assert await _became(lambda: down.connects > startup_connects + 2)
    assert retry_stream.instances == []
    assert s.stream_integrations == {}

    down.connect_error = None

    assert await _became(lambda: "live-a" in s.stream_integrations)
    assert len(retry_stream.instances) == 1


async def test_repeated_stream_failures_leave_no_handler_and_success_leaves_one(
    assemble: AssembleFn,
    retry_stream: type[_RetryStreamClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """실패가 이어지는 동안 재시도 태스크는 살아 있고 이벤트 버스에 연동의 처리기가
    없다. 성공하면 계좌에 연동 하나가 이벤트 종류마다 처리기 하나로 걸리고, 그
    연동은 체결 통보를 구독하지 않으며 끊김 뒤에도 폴링하지 않는다. 재시도는
    증권사 어댑터를 새로 조회하지 않는다."""
    retry_stream.fail = True
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    broker_lookups: list[str] = []
    real_get_broker = s.account_service.get_broker

    async def _get_broker(account_id: str) -> Any:
        broker_lookups.append(account_id)
        return await real_get_broker(account_id)

    monkeypatch.setattr(s.account_service, "get_broker", _get_broker)

    assert await _became(lambda: retry_stream.connect_calls >= 4)
    task = getattr(s, "stream_retry_task", None)
    assert task is not None and not task.done()
    assert s.stream_integrations == {}
    assert _stream_owners_on_bus(s) == {}

    retry_stream.fail = False
    assert await _became(lambda: "live-a" in s.stream_integrations)
    for _ in range(50):
        await asyncio.sleep(0)

    integration = s.stream_integrations["live-a"]
    owners = _stream_owners_on_bus(s)
    assert list(owners) == [id(integration)]
    assert len(owners[id(integration)]) == 7
    assert set(owners[id(integration)].values()) == {1}
    assert broker_lookups == []
    client = integration._stream
    assert client.subscribe_execution_calls == 0
    assert client.on_execution_calls == 0
    assert integration._gateway is None
    await s.eventbus.publish(
        StreamDisconnectedEvent(account_id="live-a", broker="kis", reason="test")
    )
    assert integration.is_fallback_active is False


def _outage_notes(notes: list[NotificationEvent]) -> list[NotificationEvent]:
    return [n for n in notes if n.title == "실시간 시세 끊김"]


async def test_live_account_stream_polls_while_disconnected_and_triggers_stop(
    assemble: AssembleFn,
    retry_stream: type[_RetryStreamClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """실전 계좌의 연동은 게이트웨이를 받아, 끊긴 동안 폴링의 가격으로 오늘 확인된
    세션의 매도 스탑을 발동하고 끊김을 한 번 알린다."""
    monkeypatch.setattr(_FakeBroker, "paper_default", False)
    notes: list[NotificationEvent] = []
    asm = await assemble([_kis_account("live-a")], before_gateway=_collect_notes(notes))
    s = asm.s
    integration = s.stream_integrations["live-a"]
    assert integration._gateway is s.api_gateway
    await _own_bot(asm, "live-a")
    cap = _capture(s, StopOrderTriggeredEvent)
    await s.eventbus.publish(_approved_stop_sell("live-a"))
    await integration._stream.tick("000660", 50.0)
    assert cap.of(StopOrderTriggeredEvent) == []
    monkeypatch.setattr(_FakeBroker, "quote", 90.0)

    for _ in range(2):
        await s.eventbus.publish(
            StreamDisconnectedEvent(account_id="live-a", broker="kis", reason="t")
        )

    assert await _became(lambda: bool(cap.of(StopOrderTriggeredEvent)))
    assert [e.account_id for e in cap.of(StopOrderTriggeredEvent)] == ["live-a"]
    assert len(_outage_notes(notes)) == 1


async def test_live_account_stream_rebuilt_by_retry_gets_gateway(
    assemble: AssembleFn,
    retry_stream: type[_RetryStreamClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """재시도가 세운 실전 계좌의 연동도 게이트웨이를 받는다."""
    monkeypatch.setattr(_FakeBroker, "paper_default", False)
    retry_stream.fail = True
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    assert s.stream_integrations == {}
    retry_stream.fail = False

    assert await _became(lambda: "live-a" in s.stream_integrations)
    assert s.stream_integrations["live-a"]._gateway is s.api_gateway


async def test_adapter_without_paper_flag_gets_no_gateway(
    assemble: AssembleFn,
    retry_stream: type[_RetryStreamClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``is_paper`` 를 내지 않는 어댑터의 연동은 게이트웨이를 받지 않는다."""
    monkeypatch.setattr(_FakeBroker, "paper_default", None)
    asm = await assemble([_kis_account("live-a")])
    broker = asm.brokers["live-a"].built[-1]
    assert not hasattr(broker, "is_paper")

    assert asm.s.stream_integrations["live-a"]._gateway is None


async def test_paper_account_stream_alerts_disconnect_once_without_polling(
    assemble: AssembleFn, retry_stream: type[_RetryStreamClient]
) -> None:
    """모의 계좌의 연동은 게이트웨이를 받지 않고, 끊김을 알림으로 한 번 알린다."""
    notes: list[NotificationEvent] = []
    asm = await assemble([_kis_account("live-a")], before_gateway=_collect_notes(notes))
    s = asm.s
    integration = s.stream_integrations["live-a"]
    assert integration._gateway is None

    for _ in range(2):
        await s.eventbus.publish(
            StreamDisconnectedEvent(account_id="live-a", broker="kis", reason="t")
        )

    assert integration.is_fallback_active is False
    outages = _outage_notes(notes)
    assert len(outages) == 1
    assert outages[0].level == "warning"
    assert "스탑 주문은 발동하지 않습니다" in outages[0].message


async def test_shutdown_ends_stream_retry_before_stopping_integrations(
    assemble: AssembleFn,
    retry_stream: type[_RetryStreamClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """종료는 재시도 태스크를 끝낸 뒤에 연동을 멈춘다."""
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    task = getattr(s, "stream_retry_task", None)
    assert task is not None
    integration = s.stream_integrations["live-a"]
    real_stop = integration.stop
    seen: list[bool] = []

    async def _stop() -> None:
        seen.append(task.done())
        await real_stop()

    monkeypatch.setattr(integration, "stop", _stop)

    await _shutdown_in_test(asm)

    assert task.done()
    assert seen == [True]


async def test_stream_failure_alert_is_sent_once_per_account_with_stop_impact(
    assemble: AssembleFn, retry_stream: type[_RetryStreamClient]
) -> None:
    """접속 실패의 길과 증권사 미준비의 길은 각각 「실시간 시세 연결 실패」를 한 번
    내고, 문구에 스탑 주문의 영향을 적는다. 재시도의 실패는 알림을 더하지 않는다."""
    notes: list[NotificationEvent] = []
    retry_stream.fail = True
    asm = await assemble(
        [_kis_account("live-a"), _kis_account("live-b")],
        static=_HEAL_FAST,
        connect_errors={"live-b": RuntimeError("connect refused")},
        before_gateway=_collect_notes(notes),
    )
    down = asm.brokers["live-b"]
    startup_connects = down.connects
    assert await _became(lambda: retry_stream.connect_calls >= 4)
    assert await _became(lambda: down.connects > startup_connects + 2)

    alerts = _stream_notes(notes)
    by_account = {
        account_id: [n.message for n in alerts if account_id in n.message]
        for account_id in ("live-a", "live-b")
    }
    assert len(alerts) == 2
    assert len(by_account["live-a"]) == 1
    assert len(by_account["live-b"]) == 1
    for message in (by_account["live-a"][0], by_account["live-b"][0]):
        assert "스탑 주문은 발동하지 않" in message
    assert "1분마다 다시 시도" in by_account["live-a"][0]
    assert "증권사 연결이 회복된 뒤 1분마다 다시 시도" in by_account["live-b"][0]


def _recovery_notes(notes: list[NotificationEvent]) -> list[NotificationEvent]:
    return [n for n in notes if n.title == "실시간 시세 복구"]


def _stream_event(kind: type[Any], account_id: str = "live-a") -> Any:
    extra = {"reason": "t"} if kind is StreamDisconnectedEvent else {"url": "ws://t"}
    return kind(account_id=account_id, broker="kis", **extra)


@pytest.mark.parametrize("broker_down", [False, True])
async def test_stream_failed_at_startup_reports_recovery_after_60s_hold(
    manual_clock: ManualClock,
    assemble: AssembleFn,
    retry_stream: type[_RetryStreamClient],
    broker_down: bool,
) -> None:
    """「연결 실패」를 알린 계좌는 등록이나 연결만으로는 복구를 알리지 않고, 연결이
    60초 유지되면 한 번 알린다. 끊긴 때는 「연결 실패」의 시각이다."""
    notes: list[NotificationEvent] = []
    retry_stream.fail = not broker_down
    asm = await assemble(
        [_kis_account("live-a")],
        static=_HEAL_FAST,
        connect_errors=(
            {"live-a": RuntimeError("connect refused")} if broker_down else {}
        ),
        before_gateway=_collect_notes(notes),
    )
    s = asm.s
    assert len(_stream_notes(notes)) == 1
    assert s.stream_integrations == {}

    manual_clock.advance(100)
    retry_stream.fail = False
    asm.brokers["live-a"].connect_error = None
    assert await _became(lambda: "live-a" in s.stream_integrations)
    integration = s.stream_integrations["live-a"]
    manual_clock.advance(25)
    await integration._notify_recovery()
    assert _recovery_notes(notes) == []

    await s.eventbus.publish(_stream_event(StreamConnectedEvent))
    await integration._notify_recovery()
    manual_clock.advance(59)
    await integration._notify_recovery()
    assert _recovery_notes(notes) == []

    manual_clock.advance(1)
    await integration._notify_recovery()
    await integration._notify_recovery()

    assert [n.message for n in _recovery_notes(notes)] == [
        "계좌 live-a의 실시간 시세가 12:00:00에 끊긴 뒤 12:02:05에 다시 연결돼 "
        "1분 이상 유지되고 있습니다. 끊겨 있던 시간은 모두 2분 5초입니다."
    ]
    assert _outage_notes(notes) == []


async def test_rebuilt_stream_failing_first_reports_outage_then_recovery(
    manual_clock: ManualClock,
    assemble: AssembleFn,
    retry_stream: type[_RetryStreamClient],
) -> None:
    """다시 세운 연동의 첫 접속이 실패하면 끊김은 그 시각으로 한 번 알리고, 뒤의
    복구는 「연결 실패」의 시각부터 센다."""
    notes: list[NotificationEvent] = []
    retry_stream.fail = True
    asm = await assemble([_kis_account("live-a")], before_gateway=_collect_notes(notes))
    s = asm.s
    retry_stream.fail = False
    assert await _became(lambda: "live-a" in s.stream_integrations)
    integration = s.stream_integrations["live-a"]

    manual_clock.advance(90)
    await s.eventbus.publish(_stream_event(StreamDisconnectedEvent))
    manual_clock.advance(30)
    await s.eventbus.publish(_stream_event(StreamDisconnectedEvent))
    await s.eventbus.publish(_stream_event(StreamConnectedEvent))
    manual_clock.advance(60)
    await integration._notify_recovery()

    [outage] = _outage_notes(notes)
    assert outage.message.startswith(
        "계좌 live-a의 실시간 시세 연결이 12:01:30에 끊겼습니다."
    )
    [recovery] = _recovery_notes(notes)
    assert "12:00:00에 끊긴 뒤 12:02:00에 다시 연결돼" in recovery.message
    assert "모두 2분입니다." in recovery.message


async def test_stream_started_at_boot_sends_no_recovery_for_first_connection(
    manual_clock: ManualClock,
    assemble: AssembleFn,
    retry_stream: type[_RetryStreamClient],
) -> None:
    """정상 기동한 계좌의 첫 연결은 60초 유지돼도 복구를 알리지 않는다."""
    notes: list[NotificationEvent] = []
    asm = await assemble([_kis_account("live-a")], before_gateway=_collect_notes(notes))
    integration = asm.s.stream_integrations["live-a"]
    await asm.s.eventbus.publish(_stream_event(StreamConnectedEvent))
    manual_clock.advance(60)
    await integration._notify_recovery()

    assert _recovery_notes(notes) == []


async def test_registered_stream_is_not_rebuilt_by_retry(
    assemble: AssembleFn,
    retry_stream: type[_RetryStreamClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """정상 기동한 계좌의 연동은 재시도가 다시 만들지 않고 증권사를 조회하지 않는다."""
    notes: list[NotificationEvent] = []
    asm = await assemble([_kis_account("live-a")], before_gateway=_collect_notes(notes))
    s = asm.s
    integration = s.stream_integrations["live-a"]
    broker_lookups: list[str] = []
    real_get_broker = s.account_service.get_broker

    async def _get_broker(account_id: str) -> Any:
        broker_lookups.append(account_id)
        return await real_get_broker(account_id)

    monkeypatch.setattr(s.account_service, "get_broker", _get_broker)

    for _ in range(200):
        await asyncio.sleep(0)

    assert len(retry_stream.instances) == 1
    assert s.stream_integrations == {"live-a": integration}
    assert list(_stream_owners_on_bus(s)) == [id(integration)]
    assert broker_lookups == []
    assert _stream_notes(notes) == []


async def test_boot_wires_every_treasury_to_check_budget_targets(
    assemble: AssembleFn,
) -> None:
    """기동은 Treasury마다 봇의 확인을 잇는다: 관리자에 없는 봇의 예산 수정은 거부."""
    from ante.bot.exceptions import BotNotFoundError

    asm = await assemble([_kis_account("kis-a"), _kis_account("kis-b")])
    for account_id in ("kis-a", "kis-b"):
        treasury = asm.s.treasury_manager.get(account_id)
        await treasury.set_account_balance(10_000_000.0)
        with pytest.raises(BotNotFoundError):
            await asyncio.wait_for(treasury.update_budget("bot-ghost", 0.0), 5)
        with pytest.raises(BotNotFoundError):
            await asyncio.wait_for(treasury.allocate("bot-ghost", 1.0), 5)
        assert treasury.get_budget("bot-ghost") is None
        assert treasury.unallocated == pytest.approx(10_000_000.0)


# ── 「계좌 거래 준비 회복」 알림 (#3818) ──────────────────────────────────────

_BROKER_DOWN = {"live-a": RuntimeError("connect refused")}
_READY_TITLE = "계좌 거래 준비 회복"
_READY_TAIL = (
    "킬 스위치나 거래 규칙으로 막힌 주문, 실시간 시세의 끊김은 이것으로 "
    "풀리지 않습니다."
)
_BROKER_ENDED = "끝난 문제: Broker 연결 실패. 증권사에 다시 연결했습니다."
_SYNC_ENDED = (
    "끝난 문제: Treasury 잔고 동기화 실패. 잔고 동기화를 다시 시작했습니다. "
    "첫 결과는 아직 확인하지 않았습니다."
)


class _RecoveryRun:
    """기동의 문제와 자가 회복의 시도를 하나씩 밀며 알림을 모은다.

    ``sync_down`` 이 참인 동안 모든 계좌의 잔고 동기화 시작이 실패한다.
    """

    def __init__(self) -> None:
        self.notes: list[NotificationEvent] = []
        self.ready_at_notice: list[bool] = []
        self.streams_at_notice: list[list[str]] = []
        self.sync_down = False
        self.asm: _Assembly

    @property
    def s(self) -> main_module.Services:
        return self.asm.s

    def before_gateway(self, asm: _Assembly) -> None:
        self.asm = asm
        assert asm.s.eventbus is not None
        asm.s.eventbus.subscribe(NotificationEvent, self._on_note, priority=-1000)
        for treasury in asm.s.treasury_manager.list_all():
            treasury.start_sync = self._guarded(treasury.start_sync)

    def _guarded(self, start: Callable[..., None]) -> Callable[..., None]:
        def _start_sync(*args: Any, **kwargs: Any) -> None:
            if self.sync_down:
                raise RuntimeError("sync down")
            start(*args, **kwargs)

        return _start_sync

    def _on_note(self, note: NotificationEvent) -> None:
        self.notes.append(note)
        if note.title == _READY_TITLE:
            self.ready_at_notice.append(self.ready("live-a"))
            self.streams_at_notice.append(list(self.s.stream_integrations))

    def ready(self, account_id: str, mode: TradingMode = TradingMode.LIVE) -> bool:
        return self.s.runtime_readiness.active_trading_ready(
            account_id, broker_type="kis-domestic", trading_mode=mode
        )

    def of(self, title: str) -> list[NotificationEvent]:
        return [n for n in self.notes if n.title == title]

    @property
    def bodies(self) -> list[str]:
        return [n.message for n in self.of(_READY_TITLE)]

    def broker_returns(self, account_id: str = "live-a") -> None:
        self.asm.brokers[account_id].connect_error = None

    async def attempt(self, account_id: str = "live-a") -> bool:
        account = await self.s.account_service.get(account_id)
        return await main_module._self_healing_recover_account(self.s, account)


@pytest.fixture
def recovery(monkeypatch: pytest.MonkeyPatch) -> _RecoveryRun:
    """자가 회복의 루프를 띄우지 않는다. 시도는 ``attempt`` 로만 일어난다."""
    monkeypatch.setattr(
        main_module, "_start_readiness_self_healing", lambda s, accounts: None
    )
    return _RecoveryRun()


def _fail_fill(monkeypatch: pytest.MonkeyPatch, down: dict[str, bool]) -> None:
    class _Fill:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def catch_up_once(self) -> Any:
            return fill_scheduler_mod.CatchUpResult(
                succeeded=not down["value"], applied=0
            )

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    monkeypatch.setattr(fill_scheduler_mod, "FillReconcileScheduler", _Fill)


def _fail_reconcile(monkeypatch: pytest.MonkeyPatch, down: dict[str, bool]) -> None:
    base = scheduler_mod.ReconcileScheduler

    class _Reconcile(base):  # type: ignore[misc, valid-type]
        async def start(self) -> None:
            if down["value"]:
                raise RuntimeError("reconcile down")
            await super().start()

    monkeypatch.setattr(scheduler_mod, "ReconcileScheduler", _Reconcile)


async def test_broker_back_with_sync_failing_once_notifies_only_after_sync_starts(
    assemble: AssembleFn,
    retry_stream: type[_RetryStreamClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """실제 루프: 증권사만 돌아오고 동기화가 한 번 실패한 시도에서는 알리지 않고,
    다음 시도에서 한 번 알린다. 준비가 서는 곳은 자가 회복의 함수 안뿐이고 그때 시세
    연동은 아직이다."""
    monkeypatch.setattr(main_module, "STREAM_RETRY_INTERVAL_SECONDS", 3600.0)
    run = _RecoveryRun()
    results: list[tuple[bool, bool, int]] = []
    became_ready: list[tuple[bool, list[str]]] = []
    inside = False
    real_recover = main_module._self_healing_recover_account

    async def _recover(s: main_module.Services, account: Account) -> bool:
        nonlocal inside
        inside = True
        try:
            recovered = await real_recover(s, account)
        finally:
            inside = False
        broker_ready = s.runtime_readiness.is_ready("live-a", ReadinessFlag.BROKER)
        results.append((broker_ready, recovered, len(run.bodies)))
        if broker_ready:
            run.sync_down = False
        return recovered

    def _hook(asm: _Assembly) -> None:
        run.before_gateway(asm)
        real_mark = asm.s.runtime_readiness.mark_ready

        def _mark(account_id: str, flag: ReadinessFlag) -> None:
            before = run.ready("live-a")
            real_mark(account_id, flag)
            if run.ready("live-a") and not before:
                became_ready.append((inside, list(asm.s.stream_integrations)))

        monkeypatch.setattr(asm.s.runtime_readiness, "mark_ready", _mark)

    monkeypatch.setattr(main_module, "_self_healing_recover_account", _recover)
    await assemble(
        [_kis_account("live-a")],
        static=_HEAL_FAST,
        connect_errors=_BROKER_DOWN,
        before_gateway=_hook,
    )
    assert len(run.of("Broker 연결 실패")) == 1
    run.sync_down = True
    run.broker_returns()

    await _wait_for(lambda: any(recovered for _, recovered, _ in results))

    assert became_ready == [(True, [])]
    assert [r for r in results if r[0]] == [(True, False, 0), (True, True, 1)]
    assert len(run.of("Treasury 잔고 동기화 실패")) == 1


async def test_broker_failure_ends_with_one_ready_notice(
    manual_clock: ManualClock, assemble: AssembleFn, recovery: _RecoveryRun
) -> None:
    """Broker 연결 실패만 알린 계좌: 한 건이고, 알림이 나갈 때 준비는 참이다."""
    await assemble(
        [_kis_account("live-a")],
        connect_errors=_BROKER_DOWN,
        before_gateway=recovery.before_gateway,
    )
    manual_clock.advance(100)
    assert await recovery.attempt() is False
    assert recovery.bodies == []
    manual_clock.advance(25)
    recovery.broker_returns()

    assert await recovery.attempt() is True
    assert await recovery.attempt() is True

    [note] = recovery.of(_READY_TITLE)
    assert (note.level, note.category) == ("info", "system")
    assert note.message == "\n".join(
        [
            "계좌 live-a의 거래 준비가 12:02:05에 돌아왔습니다. 문제를 처음 알린 "
            "시각은 12:00:00이고, 걸린 시간은 2분 5초입니다.",
            _BROKER_ENDED,
            _READY_TAIL,
        ]
    )
    assert recovery.ready_at_notice == [True]


async def test_virtual_sync_failure_ends_with_one_ready_notice(
    manual_clock: ManualClock, assemble: AssembleFn, recovery: _RecoveryRun
) -> None:
    """가상 계좌의 동기화 실패만 알렸으면 본문은 그 문제만 싣는다."""
    recovery.sync_down = True
    await assemble(
        [_kis_account("kv-a", mode=TradingMode.VIRTUAL)],
        before_gateway=recovery.before_gateway,
    )
    manual_clock.advance(60)
    recovery.sync_down = False

    assert await recovery.attempt("kv-a") is True

    assert recovery.bodies == [
        "\n".join(
            [
                "계좌 kv-a의 거래 준비가 12:01:00에 돌아왔습니다. 문제를 처음 알린 "
                "시각은 12:00:00이고, 걸린 시간은 1분입니다.",
                _SYNC_ENDED,
                _READY_TAIL,
            ]
        )
    ]


async def test_both_failures_end_with_one_notice_from_the_earliest(
    manual_clock: ManualClock, assemble: AssembleFn, recovery: _RecoveryRun
) -> None:
    """둘 다 알렸으면 한 건에 두 줄이 표의 순서로 들고, 시각은 이른 쪽이다."""
    await assemble(
        [_kis_account("live-a")],
        connect_errors=_BROKER_DOWN,
        before_gateway=recovery.before_gateway,
    )
    manual_clock.advance(100)
    recovery.broker_returns()
    recovery.sync_down = True
    assert await recovery.attempt() is False
    assert recovery.bodies == []
    manual_clock.advance(25)
    recovery.sync_down = False

    assert await recovery.attempt() is True

    assert recovery.bodies == [
        "\n".join(
            [
                "계좌 live-a의 거래 준비가 12:02:05에 돌아왔습니다. 문제를 처음 알린 "
                "시각은 12:00:00이고, 걸린 시간은 2분 5초입니다.",
                _BROKER_ENDED,
                _SYNC_ENDED,
                _READY_TAIL,
            ]
        )
    ]


@pytest.mark.parametrize(
    "flag",
    [
        ReadinessFlag.TREASURY_SYNC,
        ReadinessFlag.FILL_RECONCILE,
        ReadinessFlag.RECONCILE,
    ],
)
async def test_no_ready_notice_while_another_flag_is_down(
    assemble: AssembleFn,
    recovery: _RecoveryRun,
    monkeypatch: pytest.MonkeyPatch,
    flag: ReadinessFlag,
) -> None:
    """증권사가 돌아와도 나머지 준비 하나가 실패하는 동안은 0건, 성공하면 한 건이다."""
    await assemble(
        [_kis_account("live-a")],
        connect_errors=_BROKER_DOWN,
        before_gateway=recovery.before_gateway,
    )
    down = {"value": True}
    recovery.sync_down = flag is ReadinessFlag.TREASURY_SYNC
    if flag is ReadinessFlag.FILL_RECONCILE:
        _fail_fill(monkeypatch, down)
    if flag is ReadinessFlag.RECONCILE:
        _fail_reconcile(monkeypatch, down)
    recovery.broker_returns()

    for _ in range(2):
        assert await recovery.attempt() is False
        assert recovery.s.runtime_readiness.not_ready_flags("live-a") == [flag]
        assert recovery.bodies == []

    down["value"] = False
    recovery.sync_down = False
    assert await recovery.attempt() is True
    assert len(recovery.bodies) == 1
    assert recovery.ready_at_notice == [True]


async def test_no_ready_notice_without_a_problem_notice(
    assemble: AssembleFn, recovery: _RecoveryRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    """멀쩡한 계좌와 체결 복구만 실패한 계좌의 회복은 알리지 않는다. 그 사이의 주문은
    「주문 차단」만 낸다. 옆 계좌의 문제는 그 계좌의 회복에만 실린다."""
    await assemble(
        [_kis_account("live-a"), _kis_account("live-b"), _kis_account("live-c")],
        connect_errors=_BROKER_DOWN,
        fill_succeeds={"live-b": False},
        before_gateway=recovery.before_gateway,
    )
    assert recovery.ready("live-c")
    assert await recovery.attempt("live-c") is True
    assert not recovery.ready("live-b")
    await _own_bot(recovery.asm, "live-b")
    await _fund(recovery.s, "live-b", "bot-1")
    await recovery.s.eventbus.publish(_request("live-b"))
    [blocked] = recovery.of("주문 차단: account not_ready")
    assert "(사유: account_not_ready: fill_reconcile_ready)" in blocked.message

    _fail_fill(monkeypatch, {"value": False})
    assert await recovery.attempt("live-b") is True
    assert recovery.bodies == []

    recovery.broker_returns()
    assert await recovery.attempt("live-a") is True
    [body] = recovery.bodies
    assert body.startswith("계좌 live-a의 ")


async def test_blocked_buy_goes_through_after_the_ready_notice(
    assemble: AssembleFn, recovery: _RecoveryRun
) -> None:
    """회복 전의 매수는 준비의 플래그를 사유로 거부되고, 회복 알림 뒤에는 제출된다."""
    await assemble(
        [_kis_account("live-a")],
        connect_errors=_BROKER_DOWN,
        before_gateway=recovery.before_gateway,
    )
    recovery.broker_returns()
    recovery.sync_down = True
    assert await recovery.attempt() is False
    await _own_bot(recovery.asm, "live-a")
    await _fund(recovery.s, "live-a", "bot-1")
    cap = _capture(recovery.s, OrderSubmittedEvent, OrderRejectedEvent)
    await recovery.s.eventbus.publish(_request("live-a"))
    assert [e.reason for e in cap.of(OrderRejectedEvent)] == [
        "account_not_ready: treasury_sync_ready"
    ]
    [blocked] = recovery.of("주문 차단: account not_ready")
    assert "(사유: account_not_ready: treasury_sync_ready)" in blocked.message
    assert cap.of(OrderSubmittedEvent) == []
    assert recovery.bodies == []

    recovery.sync_down = False
    assert await recovery.attempt() is True
    assert len(recovery.bodies) == 1
    submitted = await _submit_live_buy(recovery.asm, "live-a")
    assert submitted.account_id == "live-a"


@pytest.mark.parametrize(
    ("block", "reason"),
    [
        ("kill_switch", "account_suspended"),
        ("rules", "account_not_ready: rules_unavailable"),
    ],
)
async def test_ready_notice_does_not_lift_kill_switch_or_rule_block(
    assemble: AssembleFn, recovery: _RecoveryRun, block: str, reason: str
) -> None:
    """정지된 계좌와 규칙으로 막힌 계좌도 준비의 회복을 알리지만 매수는 거부된다."""
    await assemble(
        [_kis_account("live-a")],
        connect_errors=_BROKER_DOWN,
        before_gateway=recovery.before_gateway,
    )
    await _own_bot(recovery.asm, "live-a")
    await _fund(recovery.s, "live-a", "bot-1")
    if block == "kill_switch":
        await recovery.s.account_service.suspend("live-a", reason="t", suspended_by="t")
    else:
        recovery.s.rule_engine_manager.get("live-a").mark_rules_unavailable("not_dict")
    recovery.broker_returns()

    assert await recovery.attempt() is True

    [body] = recovery.bodies
    assert body.splitlines()[-1] == _READY_TAIL
    cap = _capture(recovery.s, OrderSubmittedEvent, OrderRejectedEvent)
    await recovery.s.eventbus.publish(_request("live-a"))
    assert [e.reason for e in cap.of(OrderRejectedEvent)] == [reason]
    assert cap.of(OrderSubmittedEvent) == []


async def test_sync_failure_is_announced_per_failed_start_and_keeps_first_time(
    manual_clock: ManualClock, assemble: AssembleFn, recovery: _RecoveryRun
) -> None:
    """증권사가 준비된 계좌: 기동과 두 시도의 실패가 세 건이고 처음의 시각을 지킨다."""
    recovery.sync_down = True
    await assemble([_kis_account("live-a")], before_gateway=recovery.before_gateway)
    assert len(recovery.of("Treasury 잔고 동기화 실패")) == 1
    for count in (2, 3):
        manual_clock.advance(30)
        assert await recovery.attempt() is False
        assert len(recovery.of("Treasury 잔고 동기화 실패")) == count
    manual_clock.advance(30)
    recovery.sync_down = False

    assert await recovery.attempt() is True

    [body] = recovery.bodies
    assert body.splitlines()[0] == (
        "계좌 live-a의 거래 준비가 12:01:30에 돌아왔습니다. 문제를 처음 알린 시각은 "
        "12:00:00이고, 걸린 시간은 1분 30초입니다."
    )


async def test_sync_failure_is_not_announced_while_broker_is_down(
    assemble: AssembleFn, recovery: _RecoveryRun
) -> None:
    """기동에 증권사가 끊긴 계좌: 동기화에 닿지 않은 동안은 없고, 증권사가 돌아온
    시도와 그다음 시도의 실패가 두 건이다."""
    recovery.sync_down = True
    await assemble(
        [_kis_account("live-a")],
        connect_errors=_BROKER_DOWN,
        before_gateway=recovery.before_gateway,
    )
    assert await recovery.attempt() is False
    assert recovery.of("Treasury 잔고 동기화 실패") == []
    recovery.broker_returns()
    for count in (1, 2):
        assert await recovery.attempt() is False
        assert len(recovery.of("Treasury 잔고 동기화 실패")) == count


@pytest.mark.parametrize(
    "manual_clock", [datetime(2026, 1, 2, 23, 59, tzinfo=_KST)], indirect=True
)
async def test_ready_notice_across_midnight_carries_dates(
    manual_clock: ManualClock, assemble: AssembleFn, recovery: _RecoveryRun
) -> None:
    """처음 알린 날과 돌아온 날이 다르면 두 시각에 날짜가 든다."""
    await assemble(
        [_kis_account("live-a")],
        connect_errors=_BROKER_DOWN,
        before_gateway=recovery.before_gateway,
    )
    manual_clock.advance(120)
    recovery.broker_returns()

    assert await recovery.attempt() is True

    [body] = recovery.bodies
    assert body.splitlines()[0] == (
        "계좌 live-a의 거래 준비가 01-03 00:01:00에 돌아왔습니다. 문제를 처음 알린 "
        "시각은 01-02 23:59:00이고, 걸린 시간은 2분입니다."
    )


async def test_first_sync_result_is_not_part_of_the_ready_notice(
    assemble: AssembleFn,
    recovery: _RecoveryRun,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """회복 뒤 첫 잔고 조회가 실패해도 준비는 참이고 알림은 늘지 않는다. 본문은 첫
    결과를 확인하지 않았다고 적는다."""

    async def _down(self: _FakeBroker) -> dict[str, float]:
        raise RuntimeError("balance down")

    recovery.sync_down = True
    await assemble([_kis_account("live-a")], before_gateway=recovery.before_gateway)
    monkeypatch.setattr(_FakeBroker, "get_account_balance", _down)
    recovery.sync_down = False
    caplog.clear()

    assert await recovery.attempt() is True
    before = len(recovery.notes)
    await _wait_for(lambda: "잔고 동기화 실패 -- 이전 값 유지" in caplog.text)

    assert "첫 결과는 아직 확인하지 않았습니다." in recovery.bodies[0]
    assert recovery.ready("live-a")
    assert len(recovery.notes) == before


async def test_ready_notice_precedes_the_stream_of_a_broker_down_account(
    assemble: AssembleFn,
    retry_stream: type[_RetryStreamClient],
    recovery: _RecoveryRun,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """기동에 증권사가 끊긴 계좌의 회복 알림이 나갈 때 시세 연동은 아직 서지 않았고
    「실시간 시세 복구」도 나가지 않았다. 연동은 그 뒤의 재시도가 세운다. 본문은
    끊김이 풀리지 않는다고 적는다."""
    monkeypatch.setattr(main_module, "STREAM_RETRY_INTERVAL_SECONDS", 3600.0)
    await assemble(
        [_kis_account("live-a")],
        connect_errors=_BROKER_DOWN,
        before_gateway=recovery.before_gateway,
    )
    assert len(recovery.of("실시간 시세 연결 실패")) == 1
    recovery.broker_returns()

    assert await recovery.attempt() is True

    assert recovery.streams_at_notice == [[]]
    assert recovery.of("실시간 시세 복구") == []
    assert "실시간 시세의 끊김은 이것으로 풀리지 않습니다." in recovery.bodies[0]
    account = await recovery.s.account_service.get("live-a")
    await main_module._retry_stream_integrations(recovery.s, [account])
    assert list(recovery.s.stream_integrations) == ["live-a"]


# ── 이벤트 로그의 보존과 사유의 원문 (#3828) ──────────────────────────────────

_REASON = '5일선 돌파: "거래량" 2.3배\n둘째 줄'


async def _logged(s: main_module.Services, event_type: str) -> list[dict[str, Any]]:
    """이벤트 로그에 저장된 그 타입의 행을 저장된 차례로 돌려준다."""
    rows = await s.event_history.query(event_type=event_type, limit=1000)
    return list(reversed(rows))


async def _trade_rows(s: main_module.Services, status: str) -> list[dict[str, Any]]:
    return await s.db.fetch_all(
        "SELECT trade_id, order_id, reason FROM trades WHERE status = ?", (status,)
    )


async def _clean_after_retention(s: main_module.Services, clk: ManualClock) -> None:
    clk.advance(31 * 86400)
    await s.event_history.cleanup(30)


async def _reasons_of(s: main_module.Services, order_id: str) -> list[str]:
    """거래 행의 ``order_id``와 ``event_id``가 같은 주문 요청의 사유."""
    return [
        row["payload"]["reason"]
        for row in await _logged(s, "OrderRequestEvent")
        if row["event_id"] == order_id
    ]


@pytest.mark.parametrize("account_id", ["test", "live-a"], ids=["virtual", "live"])
async def test_reason_of_a_filled_order_is_readable_after_retention(
    assemble: AssembleFn, manual_clock: ManualClock, account_id: str
) -> None:
    """보존 기간이 지나 정리된 뒤에도 체결의 거래 행의 ``order_id``로 사유의 원문을
    읽는다. 체결의 이벤트는 지워진다. 실전은 증권사 접수, 추적, 체결의 반영을 지난다."""
    live = account_id == "live-a"
    asm = await assemble([_kis_account("live-a")] if live else [])
    s = asm.s
    if live:
        await _own_bot(asm, account_id)
    else:
        s.virtual_executor.register_bot("bot-1")
    await _fund(s, account_id, "bot-1")
    cap = _capture(s, OrderSubmittedEvent, OrderFilledEvent)
    request = replace(_request(account_id), reason=_REASON)

    await s.eventbus.publish(request)
    if live:
        (submitted,) = cap.of(OrderSubmittedEvent)
        assert await _apply_fill(asm, submitted, 10.0) == 10.0
        await _wait_for(lambda: bool(cap.of(OrderFilledEvent)))

    (trade,) = await _trade_rows(s, "filled")
    assert trade["order_id"] == str(request.event_id)
    assert await _reasons_of(s, trade["order_id"]) == [_REASON]
    assert await _logged(s, "OrderFilledEvent") != []

    await _clean_after_retention(s, manual_clock)

    assert await _reasons_of(s, trade["order_id"]) == [_REASON]
    assert await _logged(s, "OrderFilledEvent") == []


@pytest.mark.parametrize("status", ["cancelled", "modified"])
async def test_cancel_and_modify_rows_lead_to_the_request_after_retention(
    assemble: AssembleFn, manual_clock: ManualClock, status: str
) -> None:
    """취소와 정정의 거래 행도 ``order_id``가 원래의 주문 요청의 ID이고, 그 행에는
    취소와 정정의 사유가 든다."""
    asm = await assemble([_kis_account("live-a")])
    s = asm.s
    await _own_bot(asm, "live-a")
    await _fund(s, "live-a", "bot-1")
    request = replace(_request("live-a"), reason=_REASON)
    await s.eventbus.publish(request)
    common = {
        "account_id": "live-a",
        "bot_id": "bot-1",
        "strategy_id": "strategy-1",
        "order_id": str(request.event_id),
        "reason": "마음을 바꿈",
    }

    if status == "cancelled":
        await s.eventbus.publish(OrderCancelEvent(**common))
    else:
        await s.eventbus.publish(OrderModifyEvent(**common, quantity=10.0, price=90.0))

    (trade,) = await _trade_rows(s, status)
    assert trade["order_id"] == str(request.event_id)
    assert trade["reason"] == "마음을 바꿈"

    await _clean_after_retention(s, manual_clock)

    assert await _reasons_of(s, trade["order_id"]) == [_REASON]


async def _down(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("broker down")


@dataclass(frozen=True)
class _Refusal:
    """거부나 실패로 끝나는 주문 하나. ``reason``은 뜻한 자리를 지났음을 보인다."""

    account_id: str
    status: str
    reason: str
    funded: bool = True
    small_limit: bool = False
    order: dict[str, Any] = field(default_factory=dict)


_REFUSALS = {
    "live-rule": _Refusal(
        "live-a", "rejected", "Position size would exceed limit", small_limit=True
    ),
    "live-treasury": _Refusal("live-a", "rejected", "insufficient_budget", False),
    "live-submit": _Refusal("live-a", "failed", "broker down"),
    "live-stop-register": _Refusal(
        "live-a",
        "failed",
        "StopOrderManager stopped",
        order={"order_type": "stop_limit", "price": 205.0, "stop_price": 200.0},
    ),
    "virtual-type": _Refusal(
        "test",
        "rejected",
        "Order type not accepted by this account: 'stop_limit'",
        order={"order_type": "stop_limit", "price": 205.0, "stop_price": 200.0},
    ),
    "virtual-rule": _Refusal(
        "test", "rejected", "Position size would exceed limit", small_limit=True
    ),
    "virtual-no-price": _Refusal(
        "test",
        "failed",
        "virtual_market_price_unavailable",
        order={"order_type": "market", "price": None, "side": "sell"},
    ),
}
_REFUSED_EVENT = {"rejected": "OrderRejectedEvent", "failed": "OrderFailedEvent"}


@pytest.mark.parametrize("name", _REFUSALS)
async def test_refused_order_leads_to_the_request_after_retention(
    assemble: AssembleFn,
    manual_clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    """#3837: 거부와 실패의 거래 행도 ``order_id``가 원래의 주문 요청의 ID다. 보존
    기간이 지나 거부와 실패의 이벤트가 지워진 뒤에도 그 행에서 사유의 원문을 읽는다."""
    case = _REFUSALS[name]
    live = case.account_id == "live-a"
    rules: list[dict[str, Any]] = [{"type": "trading_hours", "enabled": False}]
    if case.small_limit:
        rules.append({"type": "position_size", "max_position_amount": 1.0})
    asm = await assemble(
        [_kis_account("live-a", is_paper=False)] if live else [],
        static={"accounts": {case.account_id: {"rules": rules}}},
    )
    s = asm.s
    if live:
        await _own_bot(asm, "live-a")
    else:
        s.virtual_executor.register_bot("bot-1")
    if case.funded:
        await _fund(s, case.account_id, "bot-1")
    monkeypatch.setattr(_FakeBroker, "place_order", _down)
    monkeypatch.setattr(s.api_gateway, "get_current_price", _down)
    if name == "live-stop-register":
        await s.stop_order_manager.stop()
    request = replace(_request(case.account_id), reason=_REASON, **case.order)

    await s.eventbus.publish(request)

    (trade,) = await _trade_rows(s, case.status)
    assert trade["reason"].startswith(case.reason)
    assert trade["order_id"] == str(request.event_id)
    (refused,) = await _logged(s, _REFUSED_EVENT[case.status])
    assert refused["event_id"] == trade["trade_id"]

    await _clean_after_retention(s, manual_clock)

    assert await _logged(s, _REFUSED_EVENT[case.status]) == []
    assert await _reasons_of(s, trade["order_id"]) == [_REASON]


async def test_refused_triggered_stop_leads_to_its_own_request(
    assemble: AssembleFn,
    manual_clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3837: 발동된 스탑의 주문이 실패하면 거래 행의 ``order_id``는 발동이 낸 새
    요청이고, 그 요청의 사유는 스탑 ID다."""
    from ante.gateway.stop_order import StopOrderManager

    monkeypatch.setattr(
        StopOrderManager,
        "_is_session_type_active_now",
        lambda self, session_type, now: True,
    )
    monkeypatch.setattr(_FakeBroker, "place_order", _down)
    asm = await assemble([_kis_account("live-a", is_paper=False)])
    s = asm.s
    await _own_bot(asm, "live-a")
    await _fund(s, "live-a", "bot-1")
    cap = _capture(s, StopOrderRegisteredEvent)
    request = replace(
        _request("live-a", order_type="stop_limit", price=205.0),
        stop_price=200.0,
        reason=_REASON,
    )
    await s.eventbus.publish(request)
    (registered,) = cap.of(StopOrderRegisteredEvent)

    await s.stop_order_manager.on_price_update("005930", 201.0, account_id="live-a")

    (trade,) = await _trade_rows(s, "failed")
    assert trade["reason"].startswith("broker down")
    await _clean_after_retention(s, manual_clock)

    assert trade["order_id"] != str(request.event_id)
    assert await _reasons_of(s, trade["order_id"]) == [
        f"stop_triggered: {registered.stop_order_id}"
    ]


async def test_triggered_stop_keeps_both_requests_after_retention(
    assemble: AssembleFn,
    manual_clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """발동된 스탑 주문의 요청의 사유는 스탑 ID이고, 전략의 원문은 등록 때의 요청에
    있다. 둘은 남고 스탑 ID와 등록의 짝을 적은 이벤트는 지워진다."""
    from ante.gateway.stop_order import StopOrderManager

    monkeypatch.setattr(
        StopOrderManager,
        "_is_session_type_active_now",
        lambda self, session_type, now: True,
    )
    asm = await assemble([_kis_account("live-a", is_paper=False)])
    s = asm.s
    await _own_bot(asm, "live-a")
    await _fund(s, "live-a", "bot-1")
    cap = _capture(s, StopOrderRegisteredEvent, OrderSubmittedEvent)
    request = replace(
        _request("live-a", order_type="stop_limit", price=205.0),
        stop_price=200.0,
        reason=_REASON,
    )
    await s.eventbus.publish(request)
    (registered,) = cap.of(StopOrderRegisteredEvent)

    await s.stop_order_manager.on_price_update("005930", 201.0, account_id="live-a")

    (submitted,) = cap.of(OrderSubmittedEvent)
    both = [
        (str(request.event_id), _REASON),
        (submitted.order_id, f"stop_triggered: {registered.stop_order_id}"),
    ]

    async def requests() -> list[tuple[str, str]]:
        return [
            (row["event_id"], row["payload"]["reason"])
            for row in await _logged(s, "OrderRequestEvent")
        ]

    assert await requests() == both
    assert len(await _logged(s, "StopOrderRegisteredEvent")) == 1

    await _clean_after_retention(s, manual_clock)

    assert await requests() == both
    assert await _logged(s, "StopOrderRegisteredEvent") == []


async def test_external_signal_text_is_kept_after_retention(
    assemble: AssembleFn, manual_clock: ManualClock
) -> None:
    """외부 시그널의 근거, 신뢰도, 부가 정보의 원문은 보존 기간 뒤에도 남는다."""
    asm = await assemble([], before_gateway=_seed_signal_bot_row)
    s = asm.s
    bot = s.bot_manager.get_bot("bot-1")
    channel = SignalChannel(
        bot=bot,
        eventbus=s.eventbus,
        ctx=SimpleNamespace(),
        output_stream=io.StringIO(),
    )
    extra = {"source": "뉴스", "scores": [0.25, 3], "note": {"본문": _REASON}}

    await channel._handle_signal(
        {
            "type": "signal",
            "symbol": "005930",
            "side": "buy",
            "reason": _REASON,
            "confidence": 0.87,
            **extra,
        }
    )
    await _clean_after_retention(s, manual_clock)

    (row,) = await _logged(s, "ExternalSignalEvent")
    assert row["payload"]["reason"] == _REASON
    assert float(row["payload"]["confidence"]) == 0.87
    assert row["payload"]["metadata"] == extra
