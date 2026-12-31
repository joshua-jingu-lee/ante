"""주문의 하루의 테스트가 함께 쓰는 틀 (#3915).

``old_*`` 는 고치기 전의 산식을 글자 그대로 옮긴 사본이고 제품의 함수를 부르지 않는다.
``Daemon`` 은 ``main`` 의 ``_init_account``, ``_init_trading``,
``_register_fill_scheduler_for_account`` 가 조립한 실제 부품과 실제 게이트웨이와 실제
DB다. 증권사와 시계와 폴의 차례만 가짜다. 주문은 규칙 엔진을 지난 자리에서 넣는다 —
거래 시간의 룰은 저장된 시간대로 판정해 계좌마다 결과가 다르다.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

import ante.account.service as service_module
import ante.main as main_module
from ante.account.models import Account, TradingMode
from ante.account.readiness import ALL_FLAGS
from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.broker.mock import MockBrokerAdapter
from ante.config import Config, DynamicConfigService
from ante.core import clock
from ante.core.database import Database
from ante.core.fill_report import FillReport
from ante.eventbus import EventBus
from ante.eventbus.events import (
    NotificationEvent,
    OrderCancelEvent,
    OrderFailedEvent,
    OrderRejectedEvent,
    OrderSubmittedEvent,
    OrderValidatedEvent,
)
from ante.gateway import APIGateway
from ante.gateway.rate_limiter import RateLimitConfig
from ante.instrument import InstrumentService
from ante.trade.order_tracker import NumberedOrder, OrderTracker, OrderTrackerRecord
from tests.unit._account_day import ACCT, BOT, SEOUL, STRATEGY, account, load, store

# ── 고치기 전의 산식 ──

OLD_KST = timezone(timedelta(hours=9))


def old_business_date(moment: datetime) -> str:
    return moment.astimezone(OLD_KST).strftime("%Y%m%d")


def old_history_date(raw: str) -> str:
    if re.fullmatch(r"\d{8}", raw):
        return raw
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return old_business_date(dt)


def old_watch_since(today: str, last_success: str | None) -> str:
    start = datetime.strptime(today, "%Y%m%d").replace(tzinfo=OLD_KST)
    if last_success != today:
        start -= timedelta(days=1)
    return start.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


# ── 증권사 ──


class Wire(MockBrokerAdapter):
    """물은 두 날짜를 적는 가짜 증권사.

    ``rows`` 가 ``None`` 이면 실제 ``mock`` 의 주문과 이력이다. 목록이면 주문은 번호만
    받고 이력은 그 목록이다. ``fail`` 이면 이력의 조회가 실패한다.
    """

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        self.rows: list[dict[str, Any]] | None = None
        self.asked: list[tuple[str | None, str | None]] = []
        self.fail = False
        self.count = 0

    async def place_order(self, *args: Any, **kwargs: Any) -> str:
        if self.rows is None:
            return await super().place_order(*args, **kwargs)
        self.count += 1
        return f"{self.count:07d}"

    async def cancel_order(self, order_id: str, **kwargs: Any) -> bool:
        return self.rows is not None or await super().cancel_order(order_id, **kwargs)

    async def get_order_history(
        self, from_date: str | None = None, to_date: str | None = None
    ) -> list[dict[str, Any]]:
        self.asked.append((from_date, to_date))
        if self.fail:
            raise ConnectionError("no answer")
        if self.rows is None:
            return await super().get_order_history(from_date, to_date)
        return list(self.rows)


class Scripted(Wire):
    """이력을 처음부터 목록으로 주는 증권사. 기동의 폴은 ``started_with`` 를 받는다."""

    started_with: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        self.rows = list(self.started_with)


def row(
    record: OrderTrackerRecord, filled: float, timestamp: str, **more: Any
) -> dict[str, Any]:
    """그 주문의 이력의 행."""
    return {
        "order_id": record.broker_order_id,
        "symbol": record.symbol,
        "side": record.side,
        "quantity": record.ordered_qty,
        "filled_quantity": filled,
        "price": 100.0,
        "timestamp": timestamp,
        "original_order_id": "",
        "stop_price": record.stop_price,
        "rejected_quantity": 0.0,
        "cancelled": False,
        **more,
    }


# ── 조립 ──


def live(
    account_id: str = ACCT,
    broker_type: str = "kis-domestic",
    zone: str = SEOUL,
    **broker_config: Any,
) -> Account:
    """실전 계좌. 가짜 증권사의 것은 테스트에서만 만들 수 있다."""
    given = account(broker_type, zone)
    given.account_id, given.trading_mode = account_id, TradingMode.LIVE
    given.broker_config = broker_config
    if broker_type == "kis-domestic":
        given.exchange, given.currency = "KRX", "KRW"
    return given


UNCOMPARED = {"trade_id", "currency", "exchange", "created_at", "updated_at"}


class Daemon:
    def __init__(self, services: Any, gateway: APIGateway) -> None:
        self.services, self.gateway = services, gateway
        self.bus: EventBus = services.eventbus
        self.tracker: OrderTracker = services.order_tracker
        self.notices: list[NotificationEvent] = []
        self.refused: list[Any] = []
        self.count: Counter[str] = Counter()
        self.bus.subscribe(NotificationEvent, self.notices.append, priority=-1000)
        for kind in (OrderRejectedEvent, OrderFailedEvent):
            self.bus.subscribe(kind, self.refused.append, priority=-1000)

    def treasury(self, account_id: str = ACCT) -> Any:
        return self.services.treasury_manager.get(account_id)

    def scheduler(self, account_id: str = ACCT) -> FillReconcileScheduler:
        return self.services.fill_schedulers[account_id]

    def broker(self, account_id: str = ACCT) -> Wire:
        return self.scheduler(account_id)._broker  # type: ignore[return-value]

    async def submit(
        self,
        account_id: str = ACCT,
        qty: float = 10.0,
        *,
        side: str = "buy",
        order_type: str = "limit",
        stop_price: float | None = None,
    ) -> OrderTrackerRecord:
        """검증된 주문을 넣고 추적기에 적힌 행을 준다."""
        self.count[account_id] += 1
        order_id = f"{account_id}-{self.count[account_id]}"
        await self.bus.publish(
            OrderValidatedEvent(
                account_id=account_id,
                order_id=order_id,
                bot_id=BOT,
                strategy_id=STRATEGY,
                symbol="000001",
                side=side,
                quantity=qty,
                price=100.0,
                order_type=order_type,
                stop_price=stop_price,
            )
        )
        assert self.refused == []
        return await self.read(order_id)

    async def cancel(self, record: OrderTrackerRecord) -> None:
        await self.bus.publish(
            OrderCancelEvent(
                account_id=record.account_id,
                order_id=record.order_id,
                bot_id=BOT,
                strategy_id=STRATEGY,
                reason="test",
            )
        )
        assert (await self.read(record.order_id)).status == "cancelled"

    async def read(self, order_id: str) -> OrderTrackerRecord:
        record = await self.tracker.get(order_id)
        assert record is not None
        return record

    async def poll(self, account_id: str = ACCT) -> list[tuple[str | None, str | None]]:
        """폴, 체결의 발행, 다음 잔고 동기화의 회수. 증권사에 물은 날짜들을 준다."""
        asked = self.broker(account_id).asked
        before = len(asked)
        await self.scheduler(account_id)._poll_and_apply()
        await self.services.fill_outbox_publisher.catch_up_once()
        await self.treasury(account_id)._release_expired_reservations()
        return asked[before:]

    async def books(self, account_id: str = ACCT) -> dict[str, Any]:
        """주문의 행과 체결과 보유와 예산. 계좌의 이름과 DB의 시계의 칸은 뺀다."""
        db, budget = self.services.db, self.treasury(account_id).get_budget(BOT)
        rows = {}
        for table, by in (
            ("order_tracker", "rowid"),
            ("trades", "timestamp, quantity"),
            ("positions", "symbol"),
        ):
            rows[table] = [
                {
                    k: v.replace(account_id, "") if isinstance(v, str) else v
                    for k, v in dict(r).items()
                    if k not in UNCOMPARED
                }
                for r in await db.fetch_all(
                    f"SELECT * FROM {table} WHERE account_id = ? ORDER BY {by}",
                    (account_id,),
                )
            ]
        return {
            **rows,
            "budget": (budget.available, budget.reserved, budget.spent),
            "reserved": {
                k.replace(account_id, ""): v
                for k, v in self.treasury(account_id).get_reservations(BOT).items()
            },
        }


@asynccontextmanager
async def daemon(
    path: Path, monkeypatch: pytest.MonkeyPatch, *given: Account
) -> AsyncIterator[Daemon]:
    """계좌를 검사 없이 저장하고 제품의 배선으로 띄운다. 계좌가 없으면 있는 DB다."""
    service_module._register_brokers()
    monkeypatch.setattr(
        service_module, "VIRTUAL_ONLY_BROKER_TYPES", frozenset({"test"})
    )
    for broker_type, wire in (("kis-domestic", Scripted), ("mock", Wire)):
        monkeypatch.setitem(service_module._BROKER_REGISTRY, broker_type, wire)
    db = Database(str(path))
    await db.connect()
    services = main_module.Services(
        config=Config(static={}, secrets={}, config_dir=path.parent),
        db=db,
        eventbus=EventBus(),
        instrument_service=InstrumentService(db),
    )
    try:
        await load(db)
        for one in given:
            await store(db, one)
        await services.instrument_service.initialize()
        services.dynamic_config = DynamicConfigService(db, services.eventbus)
        await services.dynamic_config.initialize()
        await main_module._init_account(services)
        await main_module._init_trading(services)
        accounts = await services.account_service.list()
        gateway = APIGateway(
            services.account_service,
            services.eventbus,
            RateLimitConfig(max_requests=1_000_000, window_seconds=1),
            order_tracker=services.order_tracker,
            runtime_readiness=services.runtime_readiness,
        )
        gateway.start()
        made = Daemon(services, gateway)
        for left in await db.fetch_all("SELECT account_id FROM order_tracker"):
            made.count[left["account_id"]] += 1
        for one in accounts:
            for flag in ALL_FLAGS:
                services.runtime_readiness.mark_ready(one.account_id, flag)
            treasury = made.treasury(one.account_id)
            treasury.set_bot_status_checker(lambda _: "stopped")
            if treasury.get_budget(BOT) is None:
                await treasury.set_account_balance(1_000_000.0)
                await treasury.allocate(BOT, 1_000_000.0)
            if one.trading_mode is TradingMode.LIVE:
                assert await main_module._register_fill_scheduler_for_account(
                    services, one
                )
                await made.scheduler(one.account_id).stop()
        yield made
    finally:
        for scheduler in services.fill_schedulers.values():
            await scheduler.stop()
        if services.bot_manager is not None:
            await services.bot_manager.stop_all()
        await db.close()


# ── DB 없이 도는 폴 ──


def submitted(
    account_id: str, order_id: str, number: str, **more: Any
) -> OrderSubmittedEvent:
    return OrderSubmittedEvent(
        account_id=account_id,
        order_id=order_id,
        bot_id=BOT,
        strategy_id="s1",
        broker_order_id=number,
        symbol="000001",
        side="buy",
        quantity=10.0,
        order_type="limit",
        price=100.0,
        **more,
    )


class AnyDay(str):
    """어느 날과도 같은 날."""

    def __eq__(self, other: object) -> bool:
        return other != ""

    def __hash__(self) -> int:
        return 0


class NoRows(OrderTracker):
    """DB 없이 넘겨받은 날짜만 적는 추적기. 열린 스톱지정가 하나를 늘 답한다."""

    open_date = "20240101"

    def __init__(self, **day: Any) -> None:
        super().__init__(None, **day)  # type: ignore[arg-type]
        self.dates: list[str] = []
        self.since: list[str] = []
        self.before: list[str] = []

    async def open(self, *, submitted_date: str, **_: Any) -> None:
        self.dates.append(submitted_date)

    async def get_open_orders(self, account_id: str) -> Any:
        return [
            SimpleNamespace(
                order_id="o",
                symbol="000001",
                broker_order_id="7",
                submitted_date=self.open_date,
                order_type="stop_limit",
                number_unknown=False,
                is_open=True,
            )
        ]

    async def get_late_fill_watch(self, account_id: str, terminal_since: str) -> Any:
        self.since.append(terminal_since)
        return []

    async def orders_by_number(self, account_id: str, number: str) -> Any:
        """모르는 번호의 행이 모두 그 날의 지정가 주문에 닿는다."""
        order: Any = SimpleNamespace(
            order_id="any",
            symbol="000001",
            side="buy",
            order_type="limit",
            ordered_qty=10.0,
            is_open=False,
            is_whole=lambda _: False,
        )
        return [NumberedOrder(order, AnyDay(), True)]

    async def expire_stale(
        self, account_id: str, before_date: str, only: None = None
    ) -> int:
        self.before.append(before_date)
        return 0


class Polled:
    """이력의 행마다 체결의 반영과 스톱지정가의 감시가 받은 날짜를 적는 폴."""

    history_proofs = None

    def __init__(self, tracker: NoRows) -> None:
        self.tracker = tracker
        self.asked: list[Any] = []
        self.applied: list[str] = []
        self.watched: list[str] = []
        self.rows: list[dict[str, Any]] = []
        self.scheduler = self.fresh()

    def fresh(self) -> FillReconcileScheduler:
        """성공한 폴이 아직 없는 스케줄러."""
        made = FillReconcileScheduler(
            broker=self,  # type: ignore[arg-type]
            order_tracker=self.tracker,
            fill_applier=self,  # type: ignore[arg-type]
            account_id=ACCT,
        )
        made._stop_limit_watch = self  # type: ignore[assignment]
        return made

    held: tuple[Any, ...] = ()

    async def get_order_history(self, from_date: str, to_date: str) -> Any:
        self.asked.append((from_date, to_date))
        return self.rows

    async def apply_cumulative(self, *, report: FillReport, **_: Any) -> float:
        self.applied.append(report.date)
        return 0.0

    def suspects(self, poll: Any) -> list[Any]:
        self.watched.extend(r.date for r in poll.rows)
        return []

    def judge(self, poll: Any, unknown: Any) -> None:
        """판정하지 않는다."""


def at(manual: Any, moment: datetime) -> None:
    """시계를 그 시각으로 옮긴다."""
    manual.advance((moment - clock.now(UTC)).total_seconds())
