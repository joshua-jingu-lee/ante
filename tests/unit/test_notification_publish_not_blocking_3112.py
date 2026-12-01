"""알림 발행자가 텔레그램 전송을 기다리지 않는지 잠근다 (#3112).

전송을 신호로 막아 둔 가짜 어댑터를 실제 ``NotificationService`` 에 붙이고,
전체 정지·규칙 거부·체결 재전달이 막힌 전송과 상관없이 끝나는지 본다.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import pytest_asyncio

from ante.account.models import Account
from ante.account.service import AccountService
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import (
    AccountSuspendedEvent,
    BotStopEvent,
    NotificationEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
)
from ante.notification.base import NotificationAdapter, NotificationLevel
from ante.notification.service import NotificationService
from ante.rule import RuleEngine
from ante.rule.base import (
    Rule,
    RuleAction,
    RuleContext,
    RuleEvaluation,
    RuleResult,
)
from ante.trade.fill_applier import FillApplier
from ante.trade.fill_outbox import FillOutbox, FillOutboxPublisher
from ante.trade.order_tracker import OrderTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from tests.unit._readiness_gate_helpers import ready_registry
from tests.unit._rule_engine_helpers import StubTreasury

_KILL_SWITCH_TITLE = "거래 상태 변경 (킬 스위치)"
_GUARD = 1.0


class _BlockedAdapter(NotificationAdapter):
    """모든 전송을 ``gate`` 가 열릴 때까지 막고, 보낸 (제목, 본문)을 기록한다."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.started: list[str] = []
        self.delivered: list[tuple[str, str]] = []

    async def send(self, level: NotificationLevel, message: str) -> bool:
        return True

    async def send_rich(
        self,
        level: NotificationLevel,
        title: str,
        body: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        self.started.append(title)
        await self.gate.wait()
        self.delivered.append((title, body))
        return True


async def _until(predicate, *, guard: float = 5.0) -> None:
    async def _poll() -> None:
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(_poll(), timeout=guard)


def _notifier(bus: EventBus) -> tuple[NotificationService, _BlockedAdapter]:
    adapter = _BlockedAdapter()
    svc = NotificationService(adapter=adapter, eventbus=bus)
    svc.subscribe()
    return svc, adapter


async def _drained(svc: NotificationService) -> None:
    await _until(
        lambda: (
            not svc._critical
            and not svc._queue
            and (svc._drain_task is None or svc._drain_task.done())
        )
    )


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "publish_not_blocking.db"))
    await database.connect()
    yield database
    await database.close()


def _account(account_id: str) -> Account:
    return Account(
        account_id=account_id,
        name="테스트",
        exchange="TEST",
        currency="KRW",
        broker_type="test",
        credentials={"app_key": "test", "app_secret": "test"},
    )


async def _db_status(db: Database, account_id: str) -> str:
    row = await db.fetch_one(
        "SELECT status FROM accounts WHERE account_id = ?", (account_id,)
    )
    assert row is not None
    return row["status"]


@pytest.mark.asyncio
async def test_suspend_all_does_not_wait_for_blocked_notifications(db):
    """막힌 전송 중에도 전체 정지가 모든 계좌를 DB에 기록하고 정지 이벤트를 낸다."""
    bus = EventBus()
    service = AccountService(db, bus)
    await service.initialize()
    accounts = ("acct-a", "acct-b", "acct-c")
    for account_id in accounts:
        await service.create(_account(account_id))
    notifier, adapter = _notifier(bus)

    cleanup_started: list[str] = []

    async def on_suspended(event: AccountSuspendedEvent) -> None:
        await bus.publish(
            NotificationEvent(level="info", title="봇 중지", message=event.account_id)
        )
        cleanup_started.append(event.account_id)

    bus.subscribe(AccountSuspendedEvent, on_suspended)

    results = await asyncio.wait_for(
        service.suspend_all(reason="킬 스위치", suspended_by="admin"),
        timeout=_GUARD,
    )

    assert [r["status"] for r in results] == ["suspended"] * 3
    for account_id in accounts:
        assert await _db_status(db, account_id) == "suspended"
    assert cleanup_started == list(accounts)
    assert adapter.started == [_KILL_SWITCH_TITLE]
    assert adapter.delivered == []

    adapter.gate.set()
    await _drained(notifier)
    kill = [body for title, body in adapter.delivered if title == _KILL_SWITCH_TITLE]
    assert len(kill) == 3
    assert [next(a for a in accounts if a in body) for body in kill] == list(accounts)
    assert [title for title, _ in adapter.delivered] == (
        [_KILL_SWITCH_TITLE] * 3 + ["봇 중지"] * 3
    )


class _Always(Rule):
    """생성 인자로 고른 결과와 조치를 늘 낸다."""

    def __init__(self, rule_id: str, result: RuleResult, action: RuleAction) -> None:
        super().__init__(rule_id, {})
        self._result = result
        self._action = action

    def evaluate(self, context: RuleContext) -> RuleEvaluation:
        return RuleEvaluation(
            rule_id=self.rule_id,
            rule_name=self.name,
            result=self._result,
            action=self._action,
            message="always",
        )


@pytest.mark.asyncio
async def test_rule_rejection_notice_does_not_block_signal_publish(db):
    """규칙 거부의 NOTIFY가 막혀도 봇의 신호 발행이 돌아오고 STOP_BOT이 나간다."""
    bus = EventBus()
    service = AccountService(db, bus)
    await service.initialize()
    await service.create(_account("acct-a"))
    account = await service.get("acct-a")
    engine = RuleEngine(
        eventbus=bus,
        account_id="acct-a",
        account_service=service,
        treasury=StubTreasury(),
        account=account,
        runtime_readiness=ready_registry(
            "acct-a",
            broker_type=account.broker_type,
            trading_mode=account.trading_mode,
        ),
    )
    engine.start()
    engine.add_account_rule(_Always("notify", RuleResult.WARN, RuleAction.NOTIFY))
    engine.add_account_rule(_Always("stop", RuleResult.BLOCK, RuleAction.STOP_BOT))
    notifier, adapter = _notifier(bus)
    rejected: list[OrderRejectedEvent] = []
    stops: list[BotStopEvent] = []
    bus.subscribe(OrderRejectedEvent, rejected.append)
    bus.subscribe(BotStopEvent, stops.append)

    for bot_id in ("bot-a", "bot-b"):
        await asyncio.wait_for(
            bus.publish(
                OrderRequestEvent(
                    account_id="acct-a",
                    bot_id=bot_id,
                    strategy_id="s1",
                    symbol="005930",
                    side="buy",
                    quantity=1.0,
                    order_type="limit",
                    price=50000.0,
                )
            ),
            timeout=_GUARD,
        )

    assert len(rejected) == 2
    assert [s.bot_id for s in stops] == ["bot-a", "bot-b"]
    assert adapter.delivered == []

    adapter.gate.set()
    await _drained(notifier)
    assert len(adapter.delivered) == 2


@pytest.mark.asyncio
async def test_fill_redelivery_does_not_wait_for_fill_notifications(db):
    """체결 재전달 두 건이 막힌 체결 알림과 상관없이 뒤 구독자까지 닿는다."""
    position_history = PositionHistory(db)
    await position_history.initialize()
    tracker = OrderTracker(db)
    await tracker.initialize()
    outbox = FillOutbox(db)
    await outbox.initialize()
    recorder = TradeRecorder(db, position_history)
    await recorder.initialize()

    bus = EventBus()
    recorder.subscribe(bus)
    notifier, adapter = _notifier(bus)
    after_recorder: list[OrderFilledEvent] = []
    bus.subscribe(OrderFilledEvent, after_recorder.append, priority=0)

    applier = FillApplier(
        db=db,
        order_tracker=tracker,
        position_history=position_history,
        eventbus=bus,
        outbox=outbox,
        publisher=None,
    )
    for order_id, broker_order_id, price in (
        ("ord-1", "0001", 1000.0),
        ("ord-2", "0002", 2000.0),
    ):
        await tracker.open(
            order_id=order_id,
            account_id="acct-a",
            bot_id="bot-1",
            strategy_id="strat-1",
            broker_order_id=broker_order_id,
            symbol="005930",
            side="buy",
            order_type="market",
            ordered_qty=10.0,
            submitted_date="20260529",
        )
        await applier.apply_cumulative(
            account_id="acct-a",
            broker_order_id=broker_order_id,
            observed_cumulative=10.0,
            avg_price=price,
            submitted_date="20260529",
        )

    publisher = FillOutboxPublisher(outbox=outbox, eventbus=bus)
    redelivered = await asyncio.wait_for(publisher.catch_up_once(), timeout=_GUARD)

    assert redelivered == 2
    assert [e.order_id for e in after_recorder] == ["ord-1", "ord-2"]
    assert adapter.delivered == []

    adapter.gate.set()
    await _drained(notifier)
    assert [title for title, _ in adapter.delivered] == ["체결 완료 (매수)"] * 2
