"""실전 계좌의 미할당 산식 (#3092).

실전 계좌의 미할당은 D+2 예수금(``cash_d2``)에서 모든 봇의 가용과 예약의 합을 뺀
값이다. 봇의 체결은 미할당을 바꾸지 않는다. ``cash_d2``를 판단할 수 없으면 미할당을
유지하고 계좌 잔고를 맞춰 저장한다. 가상 계좌는 계좌 잔고에서 할당 합을 뺀 값이다.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from ante.account.models import TradingMode
from ante.broker.kis import KISDomesticAdapter
from ante.broker.mock import MockBrokerAdapter
from ante.broker.test import TestBrokerAdapter as FakeTickBroker
from ante.contracts.ipc_client_errors import IPCServerNotRunningError
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import OrderFilledEvent
from ante.member.models import Member
from ante.treasury import Treasury
from ante.treasury.exceptions import TreasuryInsufficientUnallocatedError

ACCOUNT = "acc-live"
SYMBOL = "005930"
BUY_RATE = 0.00015
SELL_RATE = 0.00195
CASH = 10_000_000.0
HALF = 5_000_000.0
QTY = 100.0
PRICE = 20_000.0
TOL = 1e-6


@pytest.fixture
async def db(tmp_path) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "treasury.db"))
    await database.connect()
    yield database
    await database.close()


class D2Broker:
    """가짜 증권사 — ``cash_d2``는 체결 즉시 바뀐다.

    ``cash``는 ``cash_on_fill``이면 체결 즉시, 아니면 ``settle()`` 때 바뀐다.
    """

    purchasable_probe_symbol = "005930"

    def __init__(self, cash: float = CASH, *, cash_on_fill: bool = True) -> None:
        self.cash = cash
        self.cash_on_fill = cash_on_fill
        self.cash_d2: object = cash
        self.d2_mode = "value"
        self.unsettled = 0.0
        self.quantity = 0.0
        self.avg_price = 0.0
        self.current_price = PRICE

    def fill_buy(self, quantity: float, price: float, commission: float) -> None:
        cost = quantity * price + commission
        self.cash_d2 = float(self.cash_d2) - cost  # type: ignore[arg-type]
        self.unsettled -= cost
        if self.cash_on_fill:
            self.settle()
        self.avg_price = price
        self.quantity += quantity

    def fill_sell(self, quantity: float, price: float, commission: float) -> None:
        proceeds = quantity * price - commission
        self.cash_d2 = float(self.cash_d2) + proceeds  # type: ignore[arg-type]
        self.unsettled += proceeds
        if self.cash_on_fill:
            self.settle()
        self.quantity -= quantity
        self.current_price = price

    def settle(self) -> None:
        self.cash += self.unsettled
        self.unsettled = 0.0

    async def get_account_balance(self) -> dict[str, Any]:
        eval_amount = self.quantity * self.current_price
        data: dict[str, Any] = {"cash": self.cash}
        if self.d2_mode == "value":
            data["cash_d2"] = self.cash_d2
        elif self.d2_mode != "missing":
            data["cash_d2"] = {"zero": 0.0, "empty": "", "nan": float("nan")}[
                self.d2_mode
            ]
        data.update(
            {
                "total_assets": float(self.cash_d2) + eval_amount,  # type: ignore[arg-type]
                "purchase_amount": self.quantity * self.avg_price,
                "eval_amount": eval_amount,
                "total_profit_loss": 0.0,
                "substitute_amount": 0.0,
            }
        )
        return data

    async def get_buyable(self, symbol: str) -> dict[str, float]:
        return {"order_buyable_amount": float(self.cash_d2)}  # type: ignore[arg-type]

    async def get_positions(self) -> list[dict[str, Any]]:
        if self.quantity <= 0:
            return []
        return [
            {
                "symbol": SYMBOL,
                "quantity": self.quantity,
                "avg_price": self.avg_price,
                "current_price": self.current_price,
                "eval_amount": self.quantity * self.current_price,
            }
        ]


class History:
    """Ante가 소유한 포지션 — 외부 종목 분리를 0으로 둔다."""

    def __init__(self, broker: D2Broker) -> None:
        self._broker = broker

    async def get_all_positions(self, account_id: str) -> list[SimpleNamespace]:
        if self._broker.quantity <= 0:
            return []
        return [SimpleNamespace(symbol=SYMBOL)]


class Harness:
    def __init__(self, db: Database, mode: TradingMode, cash_on_fill: bool) -> None:
        self.db = db
        self.mode = mode
        self.broker = D2Broker(cash_on_fill=cash_on_fill)
        self.history = History(self.broker)
        self.bus = EventBus()
        self.treasury: Treasury
        self._seq = 0

    async def open(self) -> Treasury:
        self.bus = EventBus()
        self.treasury = Treasury(
            self.db,
            self.bus,
            account_id=ACCOUNT,
            buy_commission_rate=BUY_RATE,
            sell_commission_rate=SELL_RATE,
            trading_mode=self.mode,
        )
        await self.treasury.initialize()
        return self.treasury

    async def sync(self) -> None:
        await self.treasury._do_sync(self.broker, self.history)  # type: ignore[arg-type]

    def _order_id(self) -> str:
        self._seq += 1
        return f"ord-{self._seq}"

    async def place_buy(self, bot_id: str, quantity: float, price: float) -> str:
        order_id = self._order_id()
        amount = quantity * price * (1 + BUY_RATE)
        assert await self.treasury.reserve_for_order(bot_id, order_id, amount)
        return order_id

    async def fill(
        self, bot_id: str, order_id: str, side: str, quantity: float, price: float
    ) -> None:
        rate = BUY_RATE if side == "buy" else SELL_RATE
        commission = quantity * price * rate
        if side == "buy":
            self.broker.fill_buy(quantity, price, commission)
        else:
            self.broker.fill_sell(quantity, price, commission)
        await self.bus.publish(
            OrderFilledEvent(
                account_id=ACCOUNT,
                order_id=order_id,
                broker_order_id=f"b-{order_id}",
                bot_id=bot_id,
                strategy_id="s1",
                symbol=SYMBOL,
                side=side,
                quantity=quantity,
                price=price,
                commission=commission,
                order_type="limit",
            )
        )

    async def buy(self, bot_id: str, quantity: float = QTY, price: float = PRICE):
        await self.fill(
            bot_id,
            await self.place_buy(bot_id, quantity, price),
            "buy",
            quantity,
            price,
        )

    async def sell(self, bot_id: str, quantity: float = QTY, price: float = PRICE):
        await self.fill(bot_id, self._order_id(), "sell", quantity, price)

    def held(self) -> float:
        return sum(b.available + b.reserved for b in self.treasury.list_budgets())


async def _funded(
    db: Database,
    mode: TradingMode = TradingMode.LIVE,
    *bots: tuple[str, float],
    cash_on_fill: bool = True,
) -> Harness:
    h = Harness(db, mode, cash_on_fill)
    await h.open()
    if mode == TradingMode.LIVE:
        await h.sync()
    else:
        await h.treasury.set_account_balance(CASH)
    for bot_id, amount in bots or (("bot1", HALF),):
        await h.treasury.allocate(bot_id, amount)
    return h


# ── 세 시점: 매수 뒤·DB 복원 뒤·매도 뒤 ─────────────────────

both_cash_timings = pytest.mark.parametrize(
    "cash_on_fill", [True, False], ids=["cash-on-fill", "cash-on-settle"]
)


@both_cash_timings
async def test_buy_fill_then_sync_keeps_unallocated(
    db: Database, cash_on_fill: bool
) -> None:
    h = await _funded(db, cash_on_fill=cash_on_fill)
    await h.buy("bot1")
    await h.sync()

    assert h.broker.cash_d2 == pytest.approx(7_999_700.0)
    assert h.treasury.account_balance == pytest.approx(7_999_700.0)
    assert h.treasury.unallocated == pytest.approx(HALF, abs=TOL)
    assert h.treasury.get_available("bot1") == pytest.approx(2_999_700.0)


@both_cash_timings
async def test_restore_after_buy_keeps_unallocated(
    db: Database, cash_on_fill: bool
) -> None:
    h = await _funded(db, cash_on_fill=cash_on_fill)
    await h.buy("bot1")
    await h.sync()

    await h.open()
    assert h.treasury.unallocated == pytest.approx(HALF, abs=TOL)


@both_cash_timings
@pytest.mark.parametrize("sell_price", [20_000.0, 22_000.0])
async def test_sell_after_buy_keeps_unallocated(
    db: Database, sell_price: float, cash_on_fill: bool
) -> None:
    h = await _funded(db, cash_on_fill=cash_on_fill)
    await h.buy("bot1")
    await h.sync()
    await h.sell("bot1", price=sell_price)
    await h.sync()

    assert h.treasury.unallocated == pytest.approx(HALF, abs=TOL)


@both_cash_timings
async def test_realized_profit_is_not_allocatable(
    db: Database, cash_on_fill: bool
) -> None:
    h = await _funded(db, cash_on_fill=cash_on_fill)
    await h.buy("bot1")
    await h.sync()
    await h.sell("bot1", price=22_000.0)
    await h.sync()

    assert h.broker.cash_d2 == pytest.approx(10_195_410.0)
    assert h.treasury.get_available("bot1") == pytest.approx(5_195_410.0)
    with pytest.raises(TreasuryInsufficientUnallocatedError):
        await h.treasury.allocate("bot3", 5_195_410.0)
    await h.treasury.allocate("bot3", HALF)
    assert h.treasury.unallocated == pytest.approx(0.0, abs=TOL)


async def test_settlement_day_cash_does_not_move_unallocated(db: Database) -> None:
    h = await _funded(db, cash_on_fill=False)
    await h.buy("bot1")
    await h.sync()
    assert h.broker.cash == CASH
    h.broker.settle()
    await h.sync()

    assert h.broker.cash == pytest.approx(7_999_700.0)
    assert h.treasury.unallocated == pytest.approx(HALF, abs=TOL)


# ── 전액 배정 ──────────────────────────────────


@both_cash_timings
async def test_full_allocation_stays_zero(db: Database, cash_on_fill: bool) -> None:
    h = await _funded(
        db, TradingMode.LIVE, ("bot1", HALF), ("bot2", HALF), cash_on_fill=cash_on_fill
    )
    await h.buy("bot1")
    await h.sync()
    assert h.treasury.unallocated == pytest.approx(0.0, abs=TOL)

    await h.treasury.save_daily_snapshot("2026-12-09")
    snapshot = await h.treasury.get_daily_snapshot("2026-12-09")
    assert snapshot is not None
    assert snapshot["total_asset"] == pytest.approx(2_000_000.0, abs=TOL)

    await h.sell("bot1")
    await h.sync()
    assert h.treasury.unallocated == pytest.approx(0.0, abs=TOL)
    assert h.treasury.unallocated > -1.0


# ── 미체결 주문 ─────────────────────────────────


@pytest.mark.parametrize("broker_holds_open_order", [False, True])
async def test_open_buy_order_is_subtracted(
    db: Database, broker_holds_open_order: bool
) -> None:
    h = await _funded(db)
    order_id = await h.place_buy("bot1", 50.0, PRICE)
    reserved = 50.0 * PRICE * (1 + BUY_RATE)
    if broker_holds_open_order:
        h.broker.cash_d2 = CASH - reserved
    await h.sync()

    expected = HALF - reserved if broker_holds_open_order else HALF
    assert h.treasury.unallocated == pytest.approx(expected, abs=TOL)
    assert h.treasury.get_reservations("bot1") == {order_id: pytest.approx(reserved)}


# ── 판단 불가 ──────────────────────────────────


@pytest.mark.parametrize("d2_mode", ["missing", "zero", "empty", "nan"])
async def test_undecidable_sync_keeps_unallocated_and_aligns_balance(
    db: Database, d2_mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    h = await _funded(db)
    h.broker.d2_mode = d2_mode
    await h.buy("bot1")
    with caplog.at_level(logging.WARNING, logger="ante.treasury.treasury"):
        await h.sync()

    assert h.treasury.unallocated == pytest.approx(HALF, abs=TOL)
    assert h.treasury.account_balance == pytest.approx(HALF + h.held(), abs=TOL)
    assert any("cash_d2" in r.getMessage() for r in caplog.records)


async def test_undecidable_fill_undecidable_restart_does_not_grow(
    db: Database,
) -> None:
    h = await _funded(db)
    h.broker.d2_mode = "missing"
    await h.sync()
    await h.buy("bot1")
    await h.sync()
    before = h.treasury.unallocated

    await h.open()
    assert before == pytest.approx(HALF, abs=TOL)
    assert h.treasury.unallocated == pytest.approx(before, abs=TOL)


async def test_negative_cash_d2_is_taken_and_blocks_allocation(db: Database) -> None:
    h = await _funded(db)
    h.broker.cash_d2 = -100_000.0
    await h.sync()

    assert h.treasury.account_balance == -100_000.0
    assert h.treasury.unallocated == pytest.approx(-100_000.0 - HALF)
    with pytest.raises(TreasuryInsufficientUnallocatedError):
        await h.treasury.allocate("bot2", 1.0)


async def test_sync_does_not_touch_bot_budget(db: Database) -> None:
    h = await _funded(db)
    await h.buy("bot1")
    budget = h.treasury.get_budget_sync("bot1")
    assert budget is not None
    before = (budget.allocated, budget.available, budget.reserved, budget.spent)
    await h.sync()
    assert (budget.allocated, budget.available, budget.reserved, budget.spent) == (
        before
    )


# ── 봇 삭제의 환수 ─────────────────────────────


def _failing_delete(db: Database):
    original = db.execute

    async def wrapper(sql: str, *args: Any, **kwargs: Any) -> Any:
        if sql.startswith("DELETE FROM bot_budgets"):
            raise RuntimeError("io")
        return await original(sql, *args, **kwargs)

    return wrapper


async def test_release_budget_returns_cash_share_in_live(db: Database) -> None:
    h = await _funded(db)
    await h.buy("bot1")
    await h.sync()

    assert await h.treasury.release_budget("bot1") == HALF
    assert h.treasury.unallocated == pytest.approx(HALF + 2_999_700.0, abs=TOL)
    await h.sync()
    assert h.treasury.unallocated == pytest.approx(7_999_700.0, abs=TOL)


async def test_release_budget_credits_available_and_reserved_in_live(
    db: Database,
) -> None:
    h = await _funded(db)
    await h.place_buy("bot1", 50.0, PRICE)
    budget = h.treasury.get_budget_sync("bot1")
    assert budget is not None
    assert budget.reserved > 0
    held = budget.available + budget.reserved
    before = h.treasury.unallocated

    assert await h.treasury.release_budget("bot1") == HALF
    assert h.treasury.unallocated == pytest.approx(before + held, abs=TOL)


async def test_failed_release_budget_reverts_same_amount_in_live(
    db: Database,
) -> None:
    h = await _funded(db)
    await h.buy("bot1")
    await h.sync()
    before = h.treasury.unallocated

    with (
        patch.object(db, "execute", _failing_delete(db)),
        pytest.raises(RuntimeError),
    ):
        await h.treasury.release_budget("bot1")

    assert h.treasury.unallocated == pytest.approx(before, abs=TOL)
    assert h.treasury.get_budget_sync("bot1") is not None


# ── 가상 계좌 ──────────────────────────────────


async def test_virtual_keeps_allocated_formula(db: Database) -> None:
    h = await _funded(db, TradingMode.VIRTUAL)
    await h.buy("bot1")

    assert h.treasury.unallocated == pytest.approx(HALF, abs=TOL)
    await h.treasury.set_account_balance(CASH)
    assert h.treasury.unallocated == pytest.approx(HALF, abs=TOL)
    await h.open()
    assert h.treasury.unallocated == pytest.approx(HALF, abs=TOL)
    await h.treasury.sync_balance({"cash": 8_000_000.0, "cash_d2": 1.0})
    assert h.treasury.account_balance == 8_000_000.0
    assert h.treasury.unallocated == pytest.approx(3_000_000.0, abs=TOL)
    assert await h.treasury.release_budget("bot1") == HALF
    assert h.treasury.unallocated == pytest.approx(8_000_000.0, abs=TOL)


async def test_live_set_account_balance_uses_cash_share(db: Database) -> None:
    h = await _funded(db)
    await h.buy("bot1")
    await h.treasury.set_account_balance(7_999_700.0)
    assert h.treasury.unallocated == pytest.approx(HALF, abs=TOL)


# ── 어댑터의 새 키 ─────────────────────────────


def _kis_with_output2(output2: list[dict[str, Any]]) -> KISDomesticAdapter:
    adapter = KISDomesticAdapter(
        config={
            "app_key": "fake-key",
            "app_secret": "fake-secret",
            "account_no": "0000000001",
            "is_paper": True,
        }
    )
    adapter._request = AsyncMock(return_value={"output2": output2})  # type: ignore[method-assign]
    return adapter


_OUTPUT2_BASE = {
    "dnca_tot_amt": "10000000",
    "tot_evlu_amt": "10000000",
    "pchs_amt_smtl_amt": "0",
    "evlu_amt_smtl_amt": "0",
    "evlu_pfls_smtl_amt": "0",
    "psbl_sbst_amt": "0",
}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("7999700", 7_999_700.0),
        ("0", 0.0),
        ("-100000", -100_000.0),
        ("12.5", 12.5),
    ],
)
async def test_kis_balance_reports_cash_d2(raw: str, expected: float) -> None:
    adapter = _kis_with_output2([{**_OUTPUT2_BASE, "prvs_rcdl_excc_amt": raw}])
    balance = await adapter.get_account_balance()
    assert balance["cash_d2"] == expected
    assert balance["cash"] == 10_000_000.0


@pytest.mark.parametrize("raw", [None, "", "  ", "abc", "nan", "inf", "-inf", "1e400"])
async def test_kis_balance_omits_undecidable_cash_d2(raw: str | None) -> None:
    row = dict(_OUTPUT2_BASE)
    if raw is not None:
        row["prvs_rcdl_excc_amt"] = raw
    adapter = _kis_with_output2([row])
    balance = await adapter.get_account_balance()
    assert "cash_d2" not in balance
    assert balance["cash"] == 10_000_000.0


async def test_kis_balance_with_empty_output2_is_a_parse_error() -> None:
    with pytest.raises(json.JSONDecodeError) as exc_info:
        await _kis_with_output2([]).get_account_balance()
    assert type(exc_info.value) is json.JSONDecodeError


async def test_live_sync_with_empty_output2_keeps_the_previous_values(
    db: Database,
) -> None:
    h = await _funded(db)
    before = h.treasury.get_summary()
    synced_at = h.treasury.last_synced_at
    with pytest.raises(json.JSONDecodeError):
        await h.treasury._do_sync(_kis_with_output2([]), h.history)  # type: ignore[arg-type]
    assert h.treasury.get_summary() == before
    assert h.treasury.last_synced_at == synced_at


async def test_mock_adapter_cash_d2_tracks_cash() -> None:
    adapter = MockBrokerAdapter({"fill_mode": "immediate", "initial_cash": CASH})
    await adapter.connect()
    before = await adapter.get_account_balance()
    assert before["cash_d2"] == before["cash"] == CASH
    await adapter.place_order(SYMBOL, "buy", 10, order_type="limit", price=PRICE)
    after = await adapter.get_account_balance()
    assert after["cash"] < CASH
    assert after["cash_d2"] == after["cash"]


async def test_test_adapter_cash_d2_tracks_cash() -> None:
    adapter = FakeTickBroker({"initial_cash": CASH, "seed": 1})
    await adapter.connect()
    before = await adapter.get_account_balance()
    assert before["cash_d2"] == before["cash"] == CASH
    await adapter.place_order("000001", "buy", 10)
    after = await adapter.get_account_balance()
    assert after["cash"] < CASH
    assert after["cash_d2"] == after["cash"]


# ── CLI ───────────────────────────────────────

_MASTER = Member(
    member_id="test-master",
    type="human",
    role="master",
    org="default",
    name="Test Master",
    status="active",
)


@pytest.fixture
def _bypass_auth() -> Iterator[None]:
    with patch(
        "ante.cli.main.authenticate_member",
        side_effect=lambda ctx: ctx.obj.update({"member": _MASTER}),
    ):
        yield


@pytest.mark.usefixtures("_bypass_auth")
def test_broker_balance_output_has_cash_d2() -> None:
    from ante.cli.main import cli

    adapter = _kis_with_output2([{**_OUTPUT2_BASE, "prvs_rcdl_excc_amt": "7999700"}])
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "ante.cli.commands.ipc_helpers.ipc_send",
                new=AsyncMock(side_effect=IPCServerNotRunningError("not running")),
            )
        )
        stack.enter_context(
            patch(
                "ante.cli.commands.broker._get_broker",
                new=AsyncMock(return_value=(adapter, AsyncMock())),
            )
        )
        result = CliRunner().invoke(
            cli,
            ["--format", "json", "broker", "balance", "--account", "acc-1"],
            env={"ANTE_MEMBER_TOKEN": ""},
            catch_exceptions=False,
        )
    data = json.loads(result.output)["data"]
    assert data["cash"] == 10_000_000.0
    assert data["cash_d2"] == 7_999_700.0
    assert list(data)[:2] == ["cash", "cash_d2"]


async def test_cli_cold_treasury_restores_with_account_trading_mode(
    db: Database,
) -> None:
    from ante.cli.commands.treasury import _create_treasury

    h = await _funded(db)
    await h.buy("bot1")
    await h.sync()

    @asynccontextmanager
    async def _open(_ctx: object) -> AsyncIterator[Database]:
        yield db

    account = SimpleNamespace(
        account_id=ACCOUNT,
        broker_type="kis-domestic",
        exchange="KRX",
        currency="KRW",
        buy_commission_rate=BUY_RATE,
        sell_commission_rate=SELL_RATE,
        trading_mode=TradingMode.LIVE,
    )
    service = MagicMock()
    service.initialize = AsyncMock()
    service.get = AsyncMock(return_value=account)
    ctx = click.Context(click.Command("status"))
    with (
        patch("ante.cli.commands.treasury.open_cli_db", new=_open),
        patch("ante.account.service.AccountService", return_value=service),
    ):
        async with _create_treasury(ACCOUNT, ctx=ctx) as (treasury, _):
            assert treasury.unallocated == pytest.approx(HALF, abs=TOL)
