"""읽은 값으로 판정하는 자리가 방금 커밋된 값을 본다 (#3764 — 손실 통제와 자금의 한도).

끝마다 전용 칸을 둔다: 체결의 포지션 반영, 삭제의 환수 앞의 확인, 정지의 열린 주문,
규칙의 저장, 지운 ID의 재사용, 환수의 횟수, 가상 계좌의 매도 한도, 폐기된 토큰. 판정의
재료를 읽는 자리 여덟은 호출자를 직접 부른다.

칸은 두 꼴로 돈다. ``now`` 는 지금의 읽기의 끝을 단언하고, ``old`` 는 고치기 전의
읽기에서 해로운 끝이 나는 것을 단언하는 대조다(대조가 없으면 ``now`` 의 초록은 증거가
아니다).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest

from ante.account.models import TradingMode
from ante.bot.exceptions import BotAlreadyExistsError, BotError
from ante.config import DynamicConfigService
from ante.core import Database
from ante.eventbus import EventBus
from ante.member.service import MemberService
from ante.rule.config_update import update_account_rule_config
from ante.strategy.registry import StrategyRegistry
from ante.trade.fill_applier import FillApplier, InsufficientHoldingsError
from ante.trade.fill_outbox import FillOutbox
from ante.trade.order_tracker import OrderTracker
from ante.trade.performance import PerformanceTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.treasury import Treasury
from tests.unit._async_test_utils import hooks_done
from tests.unit._fill_reports import apply_fill
from tests.unit.test_bot_delete_pending_submit import FOLLOW, SIDES, SubmitRig
from tests.unit.test_bot_delete_refund_stall import BALANCE, BUDGET
from tests.unit.test_bot_manager_supervised import ACCT, BOT, Calls, fill
from tests.unit.test_database_read_freshness import overlapped, use_old_reads
from tests.unit.test_treasury_save_failure import ACCOUNT, _boot

SYMBOL = "005930"
DAY = "20261223"
AT = datetime(2026, 12, 23, 1, tzinfo=UTC)
WAIT = 10.0


@pytest.fixture(autouse=True)
def _reset() -> None:
    Calls.starts = Calls.stops = Calls.steps = 0


@pytest.fixture(params=["old", "now"])
def old(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    """고치기 전의 읽기로 도는 대조인가."""
    if request.param == "old":
        use_old_reads(monkeypatch)
        return True
    return False


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    made = Database(str(tmp_path / "outcomes.db"))
    await made.connect()
    try:
        yield made
    finally:
        await asyncio.wait_for(made.close(), WAIT)


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[SubmitRig]:
    base = Database(str(tmp_path / "rig.db"))
    await base.connect()
    made = SubmitRig(base, tmp_path)
    try:
        await made.setup()
        yield made
    finally:
        await made.close()


# ── 체결과 보유 ──


async def _applier(db: Database) -> tuple[FillApplier, PositionHistory]:
    positions, tracker = PositionHistory(db), OrderTracker(db)
    await positions.initialize()
    await tracker.initialize()
    await TradeRecorder(db, positions).initialize()
    for n in (1, 2):
        await tracker.open(
            order_id=f"o{n}",
            account_id=ACCT,
            bot_id=BOT,
            strategy_id="s",
            broker_order_id=f"b{n}",
            symbol=SYMBOL,
            side="buy",
            order_type="limit",
            ordered_qty=10,
            submitted_date=DAY,
        )
    made = FillApplier(
        db=db, order_tracker=tracker, position_history=positions, eventbus=EventBus()
    )
    return made, positions


async def test_two_fills_in_a_row_are_both_in_the_position(
    db: Database, old: bool
) -> None:
    applier, positions = await _applier(db)

    async def apply(broker_order_id: str) -> float:
        return await apply_fill(
            applier,
            account_id=ACCT,
            broker_order_id=broker_order_id,
            observed_cumulative=10,
            avg_price=1_000.0,
            submitted_date=DAY,
        )

    async with overlapped(db):
        assert [await apply("b1"), await apply("b2")] == [10, 10]
    held = 10 if old else 20
    row = await positions.get_current(BOT, SYMBOL, account_id=ACCT)
    [cached] = positions.get_positions_sync(BOT, account_id=ACCT)
    assert await db.fetch_one("SELECT SUM(quantity) AS q FROM trades") == {"q": 20}
    assert (row["quantity"], cached.quantity) == (held, held)
    assert [await apply("b1"), await apply("b2")] == [0, 0]
    row = await positions.get_current(BOT, SYMBOL, account_id=ACCT)
    assert row["quantity"] == held


async def test_a_virtual_sell_beyond_the_holding_is_refused(
    db: Database, old: bool
) -> None:
    applier, _ = await _applier(db)

    async def deal(order_id: str, side: str) -> bool:
        return await applier.apply_direct_fill(
            account_id=ACCT,
            order_id=order_id,
            bot_id=BOT,
            strategy_id="s",
            symbol="V",
            side=side,
            quantity=10.0,
            price=100.0,
            commission=0.0,
            order_type="market",
            exchange="KRX",
            timestamp=AT,
        )

    assert await deal("v1", "buy")
    async with overlapped(db):
        assert await deal("v2", "sell")
        if old:
            assert await deal("v3", "sell")
        else:
            with pytest.raises(InsufficientHoldingsError):
                await deal("v3", "sell")
    sold = await db.fetch_one(
        "SELECT SUM(quantity) AS q FROM trades WHERE side = 'sell'"
    )
    assert sold == {"q": 20 if old else 10}


# ── 삭제와 정지 ──


@pytest.mark.parametrize("side", SIDES)
async def test_the_delete_finds_the_order_before_the_refund(
    rig: SubmitRig, old: bool, side: str
) -> None:
    await rig.rested(FOLLOW[side])
    async with overlapped(rig.db):
        await rig.in_flight(rig.bus.publish(fill()))
        await rig.answer()
        assert rig.pending() == []
        await rig.delete()
    assert rig.manager.get_bot(BOT) is None
    assert rig.treasury.get_budget(BOT) is None
    if old:
        assert len(await rig.left()) == 1
        assert rig.broker.cancelled == []
    else:
        await rig.assert_deleted()
        assert rig.broker.cancelled == ["bk-1"]


async def test_the_stop_cancels_the_open_buy_before_freeing_its_reservation(
    rig: SubmitRig, old: bool
) -> None:
    await rig.running(FOLLOW["buy"])
    async with overlapped(rig.db):
        await rig.bus.publish(fill())
        await hooks_done(rig.manager)
        assert len(rig.treasury.get_reservations(BOT)) == 1
        cleanup = await asyncio.wait_for(rig.manager.stop_bot(BOT), WAIT)
    assert rig.treasury.get_reservations(BOT) == {}
    assert len(await rig.left()) == int(old)
    assert rig.broker.cancelled == ([] if old else ["bk-1"])
    assert cleanup.cancelled == int(not old)


async def test_a_deleted_id_is_not_reused(rig: SubmitRig, old: bool) -> None:
    await rig.create()
    async with overlapped(rig.db):
        await rig.delete()
        if old:
            await rig.create()
        else:
            with pytest.raises(BotAlreadyExistsError):
                await rig.create()
    row = await rig.db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (BOT,))
    assert row == {"status": "deleted"}
    assert (rig.manager.get_bot(BOT) is not None) is old


# ── 자금과 규칙 ──


@pytest.mark.parametrize("mode", list(TradingMode))
async def test_a_budget_is_refunded_once(
    db: Database, old: bool, mode: TradingMode
) -> None:
    treasury = await _boot(db, mode)
    await treasury.set_account_balance(1_000.0)
    await treasury.allocate(BOT, 400.0)
    async with overlapped(db):
        given = [await treasury.release_budget(BOT) for _ in range(2)]
    extra = 400.0 if old else 0.0
    assert given == [400.0, extra]
    # 가상의 미할당은 산식이라 두 번의 환수가 값을 부풀리지 않는다 (#3944).
    credited = extra if mode is TradingMode.LIVE else 0.0
    assert treasury.unallocated == 1_000.0 + credited


async def test_the_delete_again_refunds_nothing_more(
    rig: SubmitRig, old: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    await rig.rested()
    real, failed = rig.gated.execute, []

    async def once(sql: str, params: Any = ()) -> Any:
        if sql.startswith("UPDATE bots SET status") and not failed:
            failed.append(sql)
            raise OSError("disk")
        return await real(sql, params)

    monkeypatch.setattr(rig.gated, "execute", once)
    async with overlapped(rig.db):
        with pytest.raises(BotError):
            await rig.delete()
        assert rig.treasury.unallocated == pytest.approx(BALANCE)
        await rig.delete()
    assert rig.manager.get_bot(BOT) is None
    extra = BUDGET if old else 0.0
    assert rig.treasury.unallocated == pytest.approx(BALANCE + extra)


async def test_two_rule_saves_in_a_row_are_both_stored(db: Database, old: bool) -> None:
    async def get(_account_id: str) -> object:
        return object()

    config = DynamicConfigService(db, EventBus())
    await config.initialize()

    async def put(kind: str, **params: float) -> None:
        await update_account_rule_config(
            account_service=SimpleNamespace(get=get),
            dynamic_config=config,
            account_id=ACCT,
            rule_type=kind,
            params=params,
            changed_by="t",
        )

    async with overlapped(db):
        await put("daily_loss_limit", max_daily_loss_percent=0.02)
        await put("total_exposure_limit", max_exposure_percent=0.3)
    stored = {r["type"] for r in await config.get(f"accounts.{ACCT}.rules")}
    lost = {"daily_loss_limit"} if old else set()
    assert stored == {"daily_loss_limit", "total_exposure_limit"} - lost


async def test_a_revoked_token_is_refused(db: Database, old: bool) -> None:
    members = MemberService(db=db, eventbus=EventBus())
    await members.initialize()
    await members.bootstrap_master("boss", "pw-123456", name="b")
    _, token = await members.register(
        "a1", "agent", name="n", scopes=[], registered_by="boss"
    )
    async with overlapped(db):
        await members.revoke("a1", revoked_by="boss")
        if old:
            assert (await members.authenticate(token)).status == "active"
        else:
            with pytest.raises(PermissionError):
                await members.authenticate(token)


# ── 판정의 재료를 읽는 자리 ──


class Readers(NamedTuple):
    """실제 DB 위의 읽는 쪽들."""

    orders: OrderTracker
    outbox: FillOutbox
    positions: PositionHistory
    performance: PerformanceTracker
    treasury: Treasury
    strategies: StrategyRegistry


class Site(NamedTuple):
    """쓰는 문장과 그 값, 읽는 호출. 쓰기의 앞에는 빈 값을 읽는다."""

    sql: str
    params: tuple[Any, ...]
    read: Callable[[Readers], Awaitable[Any]]


_POSITION = "INSERT INTO positions(bot_id, symbol, quantity, account_id)"

SITES = {
    "open_orders_for": Site(
        "INSERT INTO order_tracker(order_id, account_id, bot_id, strategy_id,"
        " broker_order_id, symbol, side, order_type, ordered_qty, status,"
        " submitted_date, submitted_at)"
        " VALUES ('o', ?, ?, 's', 'b', ?, 'buy', 'limit', 10, 'open', ?, ?)",
        (ACCOUNT, BOT, SYMBOL, DAY, AT.isoformat()),
        lambda r: r.orders.get_open_orders_for(ACCOUNT, BOT, SYMBOL, "buy"),
    ),
    "unpublished_order_ids": Site(
        "INSERT INTO fill_outbox(fill_dedup_key, payload) VALUES ('o:1', '{}')",
        (),
        lambda r: r.outbox.unpublished_order_ids(),
    ),
    "positions": Site(
        f"{_POSITION} VALUES (?, ?, 5, ?)",
        (BOT, SYMBOL, ACCOUNT),
        lambda r: r.positions.get_positions(BOT, account_id=ACCOUNT),
    ),
    "all_positions": Site(
        f"{_POSITION} VALUES (?, ?, 5, ?)",
        (BOT, SYMBOL, ACCOUNT),
        lambda r: r.positions.get_all_positions(account_id=ACCOUNT),
    ),
    "realized_pnl": Site(
        "INSERT INTO position_history(bot_id, symbol, action, quantity, price, pnl,"
        " timestamp, account_id) VALUES (?, ?, 'sell', 1, 1, -9, ?, ?)",
        (BOT, SYMBOL, AT.isoformat(), ACCOUNT),
        lambda r: r.performance.get_realized_pnl(
            account_id=ACCOUNT,
            start=AT - timedelta(hours=1),
            end=AT + timedelta(hours=1),
        ),
    ),
    "filled_orders": Site(
        "INSERT INTO trades(trade_id, bot_id, strategy_id, symbol, side, quantity,"
        " price, status, timestamp, account_id, order_id)"
        " VALUES ('t', ?, 's', ?, 'buy', 1, 1, 'filled', ?, ?, 'o')",
        (BOT, SYMBOL, AT.isoformat(), ACCOUNT),
        lambda r: r.performance.count_filled_orders(
            account_id=ACCOUNT, since=AT - timedelta(hours=1)
        ),
    ),
    "prev_day_snapshot": Site(
        "INSERT INTO treasury_daily_snapshots(account_id, snapshot_date, total_asset)"
        " VALUES (?, '2026-12-22', 1)",
        (ACCOUNT,),
        lambda r: r.treasury.get_prev_day_snapshot("2026-12-23"),
    ),
    "strategy": Site(
        "INSERT INTO strategies(strategy_id, name, version, filepath, registered_at)"
        " VALUES ('s', 'n', '1', 'f', ?)",
        (AT.isoformat(),),
        lambda r: r.strategies.get("s"),
    ),
}


@pytest.mark.parametrize("name", SITES)
async def test_the_site_reads_the_commit(db: Database, old: bool, name: str) -> None:
    positions = PositionHistory(db)
    readers = Readers(
        OrderTracker(db),
        FillOutbox(db),
        positions,
        PerformanceTracker(db),
        await _boot(db, TradingMode.LIVE),
        StrategyRegistry(db),
    )
    for part in (readers.orders, readers.outbox, positions, readers.strategies):
        await part.initialize()
    await TradeRecorder(db, positions).initialize()
    site = SITES[name]
    assert not bool(await site.read(readers))
    async with overlapped(db):
        await db.execute(site.sql, site.params)
        assert bool(await site.read(readers)) is not old
    assert bool(await site.read(readers))
