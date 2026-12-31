"""계좌 하나의 금액의 글을 실제 부품에서 모으는 틀 (#3920).

``daemon_texts`` 는 서버의 부품(기록기, 일일 보고, 텔레그램, 결재, 자금)이 내는 글이고
``cli_texts`` 는 CLI의 text다. 할당과 회수와 잔고 설정은 실제 IPC 핸들러의 응답을
CLI에 잇는다. DB는 실제 SQLite이고 이벤트의 값과 성과의 셈만 가짜다.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

import ante.main as main_module
from ante.account.models import Account
from ante.account.presets import account_market
from ante.approval.handlers import _validate_budget_change
from ante.cli.commands.treasury import _snapshot_lines, _snapshot_list_lines
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    NotificationEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
    OrderValidatedEvent,
)
from ante.ipc import registry
from ante.ipc import requests as ipc_requests
from ante.notification.telegram_receiver import TelegramCommandReceiver
from ante.strategy.registry import STRATEGY_REGISTRY_SCHEMA
from ante.trade.recorder import TradeRecorder
from ante.treasury.exceptions import TreasuryError
from ante.treasury.manager import TreasuryManager
from ante.treasury.treasury import Treasury
from tests.unit._account_day import ACCT, BOT, STRATEGY, account, load, store, utc
from tests.unit._account_day_totals import Sale, ante, opened, seeded, sell
from tests.unit._readiness_gate_helpers import ready_registry

NOW = utc("2026-07-15T01:00")
DAY = "2026-07-14"


def wallet(
    broker_type: str = "test", currency: str = "KRW", exchange: str = "KRX", **more: Any
) -> Account:
    """시간대가 한국 시각인 계좌. 검사를 지나지 않은 저장의 값을 그대로 준다."""
    given = account(broker_type)
    return replace(given, currency=currency, exchange=exchange, **more)


WON = wallet()
DOLLAR = wallet("mock", "USD", "US")


class _Positions:
    """체결 뒤의 포지션."""

    def __init__(self, avg: float, pnl: float) -> None:
        self.avg, self.pnl = avg, pnl

    async def get_current(self, *_: Any, **__: Any) -> dict[str, Any]:
        return {
            "quantity": 3.0,
            "avg_entry_price": self.avg,
            "realized_pnl": self.pnl,
        }

    async def get_all_positions(self, **_: Any) -> list[Any]:
        return []


def _fill(side: str, price: float) -> OrderFilledEvent:
    return OrderFilledEvent(
        account_id=ACCT,
        order_id=f"{side}-1",
        broker_order_id="b-1",
        bot_id=BOT,
        strategy_id=STRATEGY,
        symbol="000001",
        side=side,
        quantity=2.0,
        price=price,
        order_type="limit",
    )


async def fill_text(
    given: Account, side: str, price: float, avg: float, pnl: float
) -> str:
    """체결 알림의 글."""
    bus, seen = EventBus(), []
    recorder = TradeRecorder(
        None,  # type: ignore[arg-type]
        _Positions(avg, pnl),  # type: ignore[arg-type]
        market=lambda _: account_market(given),
    )
    recorder.subscribe(bus)
    bus.subscribe(NotificationEvent, seen.append)
    await bus.publish(_fill(side, price))
    [notice] = seen
    return str(notice.message)


async def report_text(given: Account, pnl: float) -> str:
    """``main`` 이 조립한 스케줄러의 일일 성과 요약의 글."""
    bus, seen = EventBus(), []
    bus.subscribe(NotificationEvent, seen.append)

    async def accounts() -> list[Account]:
        return [given]

    async def realized(**_: Any) -> float:
        return pnl

    async def trades(**_: Any) -> list[Any]:
        return [SimpleNamespace(side="sell", price=1.0, quantity=1.0)]

    services = main_module.Services(
        eventbus=bus,
        account_service=SimpleNamespace(list=accounts),
        performance_tracker=SimpleNamespace(get_realized_pnl=realized),
        trade_recorder=SimpleNamespace(get_trades=trades),
        position_history=_Positions(0.0, 0.0),
    )
    await main_module._init_daily_report_scheduler(services)
    scheduler = services.daily_report_schedulers[ACCT]
    try:
        await scheduler.run_once(NOW.date())
    finally:
        await scheduler.stop()
    [notice] = seen
    return str(notice.message)


class _Tracker:
    """추적 기록. 만료된 주문의 이름만 안다."""

    def __init__(self) -> None:
        self.expired: set[str] = set()
        self.submissions = SimpleNamespace(left=lambda _: [], unseen=lambda _: False)

    def may_live(self, *_: Any) -> bool:
        return False

    async def get(self, order_id: str) -> Any:
        if order_id in self.expired:
            return SimpleNamespace(status="expired", account_id=ACCT, order_id=order_id)
        return None

    async def awaiting_settlement(self, *_: Any) -> set[str]:
        return set()

    async def awaiting_fills(self, *_: Any) -> list[Any]:
        return []


class _Bots:
    def get_bot(self, _: str) -> Any:
        return SimpleNamespace(config=SimpleNamespace(account_id=ACCT))

    def is_bot_deleting(self, _: str) -> bool:
        return False


class Money:
    """실제 관리자가 만든 자금 하나."""

    def __init__(self, given: Account, db: Database) -> None:
        self.bus, self.tracker = EventBus(), _Tracker()
        self.refused: list[OrderRejectedEvent] = []
        self.bus.subscribe(OrderRejectedEvent, self.refused.append)
        self.manager = TreasuryManager(
            db,
            self.bus,
            order_tracker=self.tracker,  # type: ignore[arg-type]
            runtime_readiness=ready_registry(
                ACCT, broker_type=given.broker_type, trading_mode=given.trading_mode
            ),
        )
        self.db, self.given = db, given
        self.treasury: Treasury

    async def open(self) -> Money:
        t = self.treasury = await self.manager.create_treasury(self.given)
        await t.set_account_balance(10_000.75)
        await t.allocate(BOT, 1_000.25)
        t._purchasable_amount, t._total_evaluation = 9_500.5, 12_345.678
        t._purchase_amount, t._eval_amount = 2_000.25, 1_900.5
        t._total_profit_loss = -99.75

        async def quote(_: str) -> float:
            return 100.75

        t.set_order_reserve_price_resolver(quote)
        return self

    @property
    def deps(self) -> Any:
        return SimpleNamespace(treasury_manager=self.manager, bot_manager=_Bots())

    async def refusal(self, order_type: str) -> str:
        """예산이 모자란 매수의 거부의 사유."""
        self.refused.clear()
        await self.bus.publish(
            OrderValidatedEvent(
                account_id=ACCT,
                order_id=f"big-{order_type}",
                bot_id=BOT,
                strategy_id=STRATEGY,
                symbol="000001",
                side="buy",
                quantity=100.0,
                price=100.755 if order_type == "limit" else None,
                order_type=order_type,
            )
        )
        [event] = self.refused
        assert self.treasury.get_reservations(BOT) == {}
        return event.reason

    async def budget_error(self, target: float) -> str:
        with pytest.raises(TreasuryError) as caught:
            await self.treasury.update_budget(BOT, target)
        return str(caught.value)

    async def late_shortfall(self) -> str:
        """확인을 지난 뒤에 미할당이 줄어 할당이 실패한 글."""
        treasury, real = self.treasury, self.treasury._allocate
        before = treasury._unallocated

        async def allocate(bot_id: str, amount: float) -> Any:
            treasury._unallocated = 1.5
            return await real(bot_id, amount)

        with patch.object(treasury, "_allocate", allocate):
            text = await self.budget_error(1_100.5)
        treasury._unallocated = before
        return text

    async def described(self) -> str:
        """체결의 거래 이력의 설명."""
        await self.bus.publish(_fill("sell", 12.345))
        [row] = await self.db.fetch_all(
            "SELECT description FROM treasury_transactions "
            "WHERE transaction_type = 'fill'"
        )
        return str(row["description"])

    async def released(self, caplog: pytest.LogCaptureFixture, name: str) -> str:
        """예약의 해제와 회수의 로그."""
        assert await self.treasury.reserve_for_order(BOT, name, 12.345)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="ante.treasury.treasury"):
            if name == "stopped":
                await self.treasury.reclaim_bot_reservations(BOT)
            else:
                self.tracker.expired.add(name)
                await self.treasury._release_expired_reservations()
        [text] = [m for m in caplog.messages if "예약 해제:" in m or "예약 회수:" in m]
        return text


@asynccontextmanager
async def money(path: Path, given: Account) -> AsyncIterator[Money]:
    async with opened(path) as db:
        yield await Money(given, db).open()


async def daemon_texts(
    path: Path, given: Account, caplog: pytest.LogCaptureFixture
) -> dict[str, str]:
    """서버의 부품이 내는 글. 이름은 자리다."""
    out = {
        "fill buy": await fill_text(given, "buy", 12.34, 1_234_567.891, 0.0),
        "fill sell": await fill_text(given, "sell", 12.34, 0.1234, 1_234.5),
        "fill loss": await fill_text(given, "sell", 0.1234, 12.34, -99.99),
        "report gain": await report_text(given, 1_250_000.0),
        "report loss": await report_text(given, -99.99),
    }
    async with money(path, given) as made:
        treasury = made.treasury
        out["telegram"] = TelegramCommandReceiver._render_account_balance(
            treasury.get_summary()
        )
        [checked] = _validate_budget_change(
            made.deps,
            {
                "account_id": ACCT,
                "bot_id": BOT,
                "amount": 20_000.5,
                "current": 1_000.25,
            },
        )
        out["approval"] = checked.detail
        out["refused limit"] = await made.refusal("limit")
        out["refused market"] = await made.refusal("market")
        out["budget up"] = await made.budget_error(20_000.5)
        out["budget down"] = await _with_reserve(made)
        out["budget late"] = await made.late_shortfall()
        for name, act in (
            ("allocate error", treasury.allocate),
            ("deallocate error", treasury.deallocate),
        ):
            with pytest.raises(TreasuryError) as caught:
                await act(BOT, 1_234_567.891)
            out[name] = str(caught.value)
        out["log stopped"] = await made.released(caplog, "stopped")
        out["log expired"] = await made.released(caplog, "expired")
        answer = await registry._handle_treasury_set_balance(
            made.deps,
            ipc_requests.TreasurySetBalanceRequest(
                account_id=ACCT, balance=1_234_567.891
            ),
            "cli",
        )
        out["audit"] = answer["_audit_detail"]["detail"]
        out["description"] = await made.described()
    return out


async def _with_reserve(made: Money) -> str:
    """예약이 잡혀 가용이 모자란 감액의 글."""
    assert await made.treasury.reserve_for_order(BOT, "held", 12.345)
    text = await made.budget_error(0.0)
    await made.treasury.release_reservation(BOT, "held")
    return text


# ── CLI ──

SNAPSHOT = {
    "snapshot_date": DAY,
    "total_asset": 1_234_567.891,
    "ante_eval_amount": 1_900.5,
    "ante_purchase_amount": 2_000.25,
    "unallocated": 9_000.5,
    "account_balance": 10_000.75,
    "daily_pnl": -99.99,
    "daily_return": -1.25,
    "unrealized_pnl": 12.34,
    "bot_count": 1,
}


async def add_snapshot(db: Database, account_id: str, **values: Any) -> None:
    row = {"account_id": account_id, **SNAPSHOT, **values}
    row.setdefault("created_at", "2026-07-14 07:00:00")
    await db.execute(
        f"INSERT INTO treasury_daily_snapshots ({', '.join(row)}) "
        f"VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )


async def _handled(where: Path, command: str, args: dict[str, Any]) -> dict[str, Any]:
    """실제 핸들러가 그 DB의 자금으로 답한 것."""
    kinds: dict[str, tuple[Any, Any]] = {
        "treasury.allocate": (
            registry._handle_treasury_allocate,
            ipc_requests.TreasuryAllocateRequest,
        ),
        "treasury.deallocate": (
            registry._handle_treasury_deallocate,
            ipc_requests.TreasuryDeallocateRequest,
        ),
        "treasury.set_balance": (
            registry._handle_treasury_set_balance,
            ipc_requests.TreasurySetBalanceRequest,
        ),
    }
    handler, request = kinds[command]
    db = Database(str(where / "db" / "ante.db"))
    await db.connect()
    try:
        accounts = await load(db)
        manager = TreasuryManager(db, EventBus())
        await manager.initialize_all(await accounts.list())
        services = SimpleNamespace(treasury_manager=manager, bot_manager=_Bots())
        answer = await handler(services, request(**args), "cli")
    finally:
        await db.close()
    return {k: v for k, v in answer.items() if k != "_audit_detail"}


@contextmanager
def server(where: Path, *, running: bool, change: Any = None) -> Iterator[None]:
    """켜진 서버의 자리에 핸들러를 바로 잇는다. 소켓은 열지 않는다."""

    async def ipc_send(command: str, args: dict[str, Any], **_: Any) -> dict[str, Any]:
        assert running, "꺼진 서버에 물었다"
        answer = await _handled(where, command, args)
        return change(answer) if change else answer

    with (
        patch("ante.cli.commands.ipc_helpers.ipc_send", ipc_send),
        patch("ante.cli.cold_path.is_active_runtime", lambda: running),
    ):
        yield


def ledger(tmp_path: Path, *given: Account) -> Path:
    """계좌마다 자금과 스냅샷 하나, 이익과 손실의 매도 하나씩이 있는 설정 디렉터리."""

    async def seed(db: Database) -> None:
        await db.execute_script(STRATEGY_REGISTRY_SCHEMA)
        await db.execute(
            "INSERT INTO strategies (strategy_id, name, version, filepath, "
            "registered_at) VALUES (?, 'alpha', '1.0', 'a.py', ?)",
            (STRATEGY, NOW.isoformat()),
        )
        for one in given:
            await store(db, one)
        manager = TreasuryManager(db, EventBus())
        for one in given:
            treasury = await manager.create_treasury(one)
            await treasury.set_account_balance(10_000.75)
            await treasury.allocate(f"{one.account_id}-bot", 1_000.25)
            await db.execute(
                "UPDATE treasury_state SET purchasable_amount = 9500.5, "
                "total_evaluation = 12345.678 WHERE account_id = ?",
                (one.account_id,),
            )
            await add_snapshot(db, one.account_id)
            await sell(
                db,
                [
                    Sale(f"{DAY}T01:00:00+00:00", one.account_id, pnl, bot_id=BOT)
                    for pnl in (1_234.565, -99.99)
                ],
            )

    return seeded(tmp_path, seed)


COMMANDS: dict[str, list[str]] = {
    "status": ["treasury", "status", "--account", ACCT],
    "snapshot": ["treasury", "snapshot", "--account", ACCT, "--date", DAY],
    "snapshots": [
        *("treasury", "snapshot", "--account", ACCT),
        *("--from", DAY, "--to", DAY),
    ],
    "value": ["treasury", "portfolio", "value", "--account", ACCT],
    "performance": ["strategy", "performance", "alpha", "--account-id", ACCT],
    "allocate": ["treasury", "allocate", f"{ACCT}-bot", "12.345", "--account", ACCT],
    "deallocate": [
        *("treasury", "deallocate", f"{ACCT}-bot", "12.345"),
        *("--account", ACCT),
    ],
    "set balance": ["treasury", "set-balance", "1234567.891", "--account", ACCT],
}


def cli_texts(tmp_path: Path, given: Account) -> dict[str, str]:
    """명령마다의 text. ``set balance off`` 는 서버가 꺼졌을 때다."""
    where = ledger(tmp_path, given)
    out = {}
    with server(where, running=True):
        for name, args in COMMANDS.items():
            result = ante(where, *args, mode="text")
            assert result.exit_code == 0, (name, result.output)
            out[name] = result.stdout
    with server(where, running=False):
        result = ante(where, *COMMANDS["set balance"], mode="text")
        assert result.exit_code == 0, result.output
        out["set balance off"] = result.stdout
    refused = {"allocate": "allocate refused", "deallocate": "deallocate refused"}
    with server(where, running=True, change=lambda a: {**a, "success": False}):
        for name, label in refused.items():
            result = ante(where, *COMMANDS[name], mode="text")
            assert result.exit_code == 1, result.output
            out[label] = result.stderr
    return out


__all__ = [
    "COMMANDS",
    "DAY",
    "DOLLAR",
    "NOW",
    "SNAPSHOT",
    "WON",
    "Money",
    "add_snapshot",
    "cli_texts",
    "daemon_texts",
    "fill_text",
    "ledger",
    "money",
    "report_text",
    "server",
    "wallet",
    "_snapshot_lines",
    "_snapshot_list_lines",
]
