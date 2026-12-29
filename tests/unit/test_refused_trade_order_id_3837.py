"""거부와 실패의 거래 행의 ``order_id`` (#3837).

스펙: `docs/specs/trade/03-01-trade-record.md`의 `reason` 필드의 문단. v0.13.0까지
저장된 행은 채우지 않는다는 것, `trade info`의 출력, 그리고 그 칸만 다른 DB들에서
거래를 읽는 조회와 판정이 같다는 것을 본다.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from ante.bot.providers.live import LiveTradeHistoryView
from ante.core import clock
from ante.core.database import Database
from ante.core.time import account_zone
from ante.db.migrations import run_migrations
from ante.eventbus.bus import EventBus
from ante.eventbus.events import (
    DailyReportEvent,
    NotificationEvent,
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderModifyExecutedEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
)
from ante.eventbus.history import EventHistoryStore
from ante.member.models import Member
from ante.report.feedback import PerformanceFeedback
from ante.trade.daily_report import DailyReportScheduler
from ante.trade.fill_applier import FillApplier
from ante.trade.fill_outbox import FillOutbox, make_fill_dedup_key
from ante.trade.order_tracker import OrderTracker
from ante.trade.performance import PerformanceTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.trade.service import TradeService
from ante.treasury.treasury import Treasury
from tests.conftest import ManualClock
from tests.e2e.judges import LEDGER_QUERIES
from tests.unit._fill_reports import apply_fill
from tests.unit.test_rule_trade_frequency_3099 import (
    ACCT,
    BOT,
    NOW,
    SYMBOL,
    _TFStack,
)

_COMMON: dict[str, Any] = {
    "account_id": "acc-1",
    "bot_id": "bot-1",
    "strategy_id": "s1",
    "symbol": "005930",
    "side": "buy",
    "quantity": 1.0,
}
_REFUSED = ("failed", "rejected")
KST = timezone(timedelta(hours=9))
_MASTER = Member(
    member_id="test-master",
    type="human",
    role="master",
    org="default",
    name="Test Master",
    status="active",
)


@pytest.fixture(autouse=True)
def _bypass_auth() -> Iterator[None]:
    with patch(
        "ante.cli.main.authenticate_member",
        side_effect=lambda ctx: ctx.obj.update({"member": _MASTER}),
    ):
        yield


def _cli(config_dir: Path, *args: str, as_json: bool = True) -> str:
    from ante.cli.main import cli

    head = ["--config-dir", str(config_dir), *(["--format", "json"] * as_json)]
    result = CliRunner().invoke(
        cli, [*head, *args], env={"ANTE_MEMBER_TOKEN": ""}, catch_exceptions=False
    )
    assert result.exit_code == 0, result.output
    return result.output


def _refuse(order_id: str) -> tuple[OrderRejectedEvent, OrderFailedEvent]:
    return (
        OrderRejectedEvent(
            **_COMMON,
            order_id=order_id,
            order_type="limit",
            price=100.0,
            reason="한도 초과",
        ),
        OrderFailedEvent(
            **_COMMON,
            order_id=order_id,
            order_type="limit",
            error_message="증권사 거부",
        ),
    )


# ── 옛 행은 채우지 않는다 ─────────────────────────────────────────────────


async def _upgrade_over_old_rows(
    path: Path, manual: ManualClock
) -> tuple[dict[str, str], dict[str, str], str]:
    """옛 거부와 실패의 행이 있는 DB를 올린 뒤 새 거부와 실패를 기록한다.

    (옛 행의 상태별 ID, 새 행의 상태별 ID, 새 요청의 ID)를 돌려준다. 이벤트의 정리의
    앞과 뒤에 옛 행의 짝이 되는 이벤트가 있는지도 여기서 본다.
    """
    db = Database(str(path))
    await db.connect()
    try:
        recorder = TradeRecorder(db, PositionHistory(db))
        history = EventHistoryStore(db)
        await recorder.initialize()
        await history.initialize()
        old_request = OrderRequestEvent(**_COMMON, order_type="limit", price=100.0)
        old = dict(
            zip(("rejected", "failed"), _refuse(str(old_request.event_id)), strict=True)
        )
        await history.record(old_request)
        for status, event in old.items():
            await history.record(event)
            await db.execute(
                "INSERT INTO trades (trade_id, bot_id, strategy_id, symbol, side,"
                " quantity, price, status, timestamp, order_id, account_id)"
                " VALUES (?, 'bot-1', 's1', '005930', 'buy', 1.0, 0.0, ?, ?, NULL,"
                " 'acc-1')",
                (str(event.event_id), status, event.timestamp.isoformat()),
            )

        assert await run_migrations(db) != []
        await recorder.initialize()
        bus = EventBus()
        bus.use(history.record)
        recorder.subscribe(bus)
        request = OrderRequestEvent(**_COMMON, order_type="limit", price=100.0)
        await bus.publish(request)
        new = dict(
            zip(("rejected", "failed"), _refuse(str(request.event_id)), strict=True)
        )
        for event in new.values():
            await bus.publish(event)

        async def linked(status: str) -> list[str]:
            """옛 행의 ``trade_id``와 같은 ID의 이벤트가 가리키는 요청."""
            rows = await history.query(limit=100)
            trade_id = str(old[status].event_id)
            return [r["payload"]["order_id"] for r in rows if r["event_id"] == trade_id]

        for status in _REFUSED:
            assert await linked(status) == [str(old_request.event_id)]
        manual.advance(31 * 86400)
        await history.cleanup(30)
        for status in _REFUSED:
            assert await linked(status) == []
        kept = await history.query(event_type="OrderRequestEvent")
        assert {r["event_id"] for r in kept} == {
            str(old_request.event_id),
            str(request.event_id),
        }
    finally:
        await db.close()
    return (
        {k: str(v.event_id) for k, v in old.items()},
        {k: str(v.event_id) for k, v in new.items()},
        str(request.event_id),
    )


def test_old_rows_stay_empty_and_trade_info_shows_both(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    """올린 뒤에도 옛 행의 ``order_id``는 비어 있고 새 행만 요청의 ID다.
    ``trade info``의 JSON은 옛 행에서 ``null``, 새 행에서 그 문자열이고 키와 그
    차례는 같다."""
    path = tmp_path / "db" / "ante.db"
    path.parent.mkdir()

    old, new, request_id = asyncio.run(_upgrade_over_old_rows(path, manual_clock))

    with closing(sqlite3.connect(path)) as conn:
        stored = dict(conn.execute("SELECT trade_id, order_id FROM trades"))
    assert stored == {
        **dict.fromkeys(old.values()),
        **dict.fromkeys(new.values(), request_id),
    }
    for status in _REFUSED:
        before = json.loads(_cli(tmp_path, "trade", "info", old[status]))["data"]
        after = json.loads(_cli(tmp_path, "trade", "info", new[status]))["data"]
        assert (before["status"], after["status"]) == (status, status)
        assert (before["order_id"], after["order_id"]) == (None, request_id)
        assert list(before) == list(after)


# ── 그 칸만 다른 DB들의 조회와 판정 ───────────────────────────────────────

_FILLED_ORDER = "o-buy"
_WAITING_ORDER = "o-waiting"
_VARIANTS: dict[str, dict[str, str | None]] = {
    "empty": {"rejected": None, "failed": None},
    "request": {"rejected": "req-rejected", "failed": "req-failed"},
    "same-as-fill": {"rejected": _FILLED_ORDER, "failed": _FILLED_ORDER},
    "same-as-waiting": {"rejected": _WAITING_ORDER, "failed": _WAITING_ORDER},
}


async def _seed(path: Path) -> None:
    """체결 셋, 취소, 정정, 대사 보정, 거부, 실패의 행과 자금의 장부를 만든다.

    대사 보정은 다른 종목에 둔다(같은 종목이면 보유의 등식이 그 종목을 건너뛴다).
    정산을 기다리는 체결은 다른 봇에 둔다(같은 봇이면 정산의 등식이 그 봇을 건너뛴다).
    거래의 조회가 세는 것을 바꾸지 않게 그 체결의 거래 행은 만들지 않는다.
    """
    db = Database(str(path))
    await db.connect()
    try:
        history = PositionHistory(db)
        await history.initialize()
        recorder = TradeRecorder(db, history)
        await recorder.initialize()
        outbox = FillOutbox(db)
        await outbox.initialize()
        tracker = OrderTracker(db, outbox=outbox)
        await tracker.initialize()
        bus = EventBus()
        treasury = Treasury(db, bus, account_id="acc-1", order_tracker=tracker)
        await treasury.initialize()
        applier = FillApplier(
            db=db, order_tracker=tracker, position_history=history, eventbus=bus
        )
        for order_id, side, quantity in (
            (_FILLED_ORDER, "buy", 3.0),
            ("o-sell", "sell", 1.0),
            ("o-open", "buy", 1.0),
        ):
            await tracker.open(
                order_id=order_id,
                account_id="acc-1",
                bot_id="bot-1",
                strategy_id="s1",
                broker_order_id=f"B-{order_id}",
                symbol="005930",
                side=side,
                order_type="limit",
                ordered_qty=quantity,
                submitted_date="20260102",
            )
        for order_id, cumulative, price in (
            (_FILLED_ORDER, 1.0, 100.0),
            (_FILLED_ORDER, 3.0, 100.0),
            ("o-sell", 1.0, 120.0),
        ):
            await apply_fill(
                applier,
                account_id="acc-1",
                broker_order_id=f"B-{order_id}",
                observed_cumulative=cumulative,
                avg_price=price,
                submitted_date="20260102",
            )
        await recorder._on_cancelled(
            OrderCancelledEvent(**_COMMON, order_id="o-cancel", reason="취소")
        )
        await recorder._on_modified(
            OrderModifyExecutedEvent(**_COMMON, order_id="o-modify", price=90.0)
        )
        await recorder.save_adjustment(
            "bot-1", "000660", 1.0, 2.0, "보정", account_id="acc-1"
        )
        rejected, failed = _refuse("")
        await recorder._on_rejected(rejected)
        await recorder._on_failed(failed)
        await db.execute(
            "INSERT INTO bot_budgets (bot_id, account_id, allocated, available,"
            " reserved, spent, returned)"
            " VALUES ('bot-1', 'acc-1', 1000.0, 720.0, 100.0, 300.0, 120.0)"
        )
        await db.execute(
            "INSERT INTO treasury_transactions (bot_id, account_id, transaction_type,"
            " amount) VALUES ('bot-1', 'acc-1', 'allocate', 1000.0)"
        )
        await db.execute(
            "INSERT INTO treasury_reservations (order_id, bot_id, account_id,"
            " remaining) VALUES ('o-open', 'bot-1', 'acc-1', 100.0)"
        )
        await _add_waiting_fill(db, outbox)
    finally:
        await db.close()


async def _add_waiting_fill(db: Database, outbox: FillOutbox) -> None:
    """둘째 봇의 정산을 기다리는 매수 체결과 그 예약. 등식 R9가 보는 행이다."""
    async with db.transaction():
        await db.execute(
            "INSERT INTO bot_budgets (bot_id, account_id, allocated, available,"
            " reserved, spent, returned)"
            " VALUES ('bot-2', 'acc-1', 500.0, 400.0, 100.0, 0.0, 0.0)"
        )
        await db.execute(
            "INSERT INTO treasury_transactions (bot_id, account_id, transaction_type,"
            " amount) VALUES ('bot-2', 'acc-1', 'allocate', 500.0)"
        )
        await db.execute(
            "INSERT INTO treasury_reservations (order_id, bot_id, account_id,"
            " remaining) VALUES (?, 'bot-2', 'acc-1', 100.0)",
            (_WAITING_ORDER,),
        )
        key = make_fill_dedup_key(_WAITING_ORDER, 1.0)
        fill = {
            "account_id": "acc-1",
            "bot_id": "bot-2",
            "order_id": _WAITING_ORDER,
            "side": "buy",
            "fill_dedup_key": key,
        }
        await outbox.enqueue(fill_dedup_key=key, payload=fill)


async def _read(path: Path, at: datetime) -> dict[str, Any]:
    """거래 행을 읽는 제품의 조회 전부의 결과."""
    db = Database(str(path))
    await db.connect()
    try:
        positions = PositionHistory(db)
        await positions.initialize()
        recorder = TradeRecorder(db, positions)
        performance = PerformanceTracker(db)
        service = TradeService(recorder, positions, performance)
        bot = SimpleNamespace(config=SimpleNamespace(account_id="acc-1"))
        feedback = PerformanceFeedback(
            service,
            SimpleNamespace(get_bot=lambda _bot_id: bot),  # type: ignore[arg-type]
        )
        bus = EventBus()
        reports: list[DailyReportEvent] = []
        notes: list[NotificationEvent] = []
        bus.subscribe(DailyReportEvent, reports.append)
        bus.subscribe(NotificationEvent, notes.append)
        await DailyReportScheduler(
            performance,
            recorder,
            positions,
            bus,
            account_id="acc-1",
            zone=account_zone("Asia/Seoul"),
        ).run_once(at.astimezone(KST).date())
        since = at - timedelta(hours=1)
        summary = await service.get_summary("bot-1", "acc-1")
        return {
            "orders_strategy": await service.count_filled_orders(
                account_id="acc-1", since=since, strategy_id="s1"
            ),
            "orders_account": await service.count_filled_orders(
                account_id="acc-1", since=since
            ),
            "performance": await service.get_performance("acc-1", bot_id="bot-1"),
            "daily": await performance.get_daily_summary(account_id="acc-1"),
            "weekly": await performance.get_weekly_summary(account_id="acc-1"),
            "monthly": await performance.get_monthly_summary(account_id="acc-1"),
            "report": [
                (r.report_date, r.trade_count, r.has_trades, r.net_trade_amount)
                for r in reports
            ],
            "report_note": [n.message for n in notes],
            "equity": await feedback.get_equity_curve("bot-1", 1000.0, zone=KST),
            "feedback_history": await feedback.get_trade_history("bot-1"),
            "strategy_history": await LiveTradeHistoryView(
                recorder, "acc-1"
            ).get_trade_history("bot-1"),
            "summary_performance": summary["performance"],
            "summary_positions": summary["positions"],
            "summary_recent": [
                (t.trade_id, t.status, t.reason) for t in summary["recent_trades"]
            ],
        }
    finally:
        await db.close()


@pytest.fixture
def variants(tmp_path: Path, manual_clock: ManualClock) -> dict[str, Path]:
    """거부와 실패의 행의 ``order_id``만 다른 DB 넷의 설정 디렉터리."""
    template = tmp_path / "template.db"
    asyncio.run(_seed(template))
    made: dict[str, Path] = {}
    for name, order_ids in _VARIANTS.items():
        path = tmp_path / name / "db" / "ante.db"
        path.parent.mkdir(parents=True)
        shutil.copy(template, path)
        with closing(sqlite3.connect(path)) as conn:
            for status, order_id in order_ids.items():
                changed = conn.execute(
                    "UPDATE trades SET order_id = ? WHERE status = ?",
                    (order_id, status),
                )
                assert changed.rowcount == 1
            conn.commit()
        made[name] = tmp_path / name
    return made


def _rows(config_dir: Path, query: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(config_dir / "db" / "ante.db")) as conn:
        return conn.execute(query).fetchall()


def test_variants_differ_only_in_the_refused_rows(variants: dict[str, Path]) -> None:
    """견주는 DB의 전제: 상태 여섯의 행이 다 있고, 다른 것은 그 칸뿐이며, 대사 보정의
    행의 ``order_id``는 비어 있다."""
    seen = {
        name: dict(
            _rows(
                path,
                "SELECT status, group_concat(DISTINCT order_id) FROM trades"
                " WHERE status != 'filled' GROUP BY status",
            )
        )
        for name, path in variants.items()
    }
    same = {"adjusted": None, "cancelled": "o-cancel", "modified": "o-modify"}
    assert seen == {name: {**same, **_VARIANTS[name]} for name in _VARIANTS}
    others = "SELECT * FROM trades WHERE status NOT IN ('rejected', 'failed')"
    assert len(_rows(variants["empty"], others)) == 6
    assert (
        _rows(variants["empty"], others)
        == _rows(variants["request"], others)
        == _rows(variants["same-as-fill"], others)
        == _rows(variants["same-as-waiting"], others)
    )


def test_trade_queries_do_not_depend_on_the_refused_order_id(
    variants: dict[str, Path], manual_clock: ManualClock
) -> None:
    at = manual_clock.now(UTC)
    read = {
        name: asyncio.run(_read(path / "db" / "ante.db", at))
        for name, path in variants.items()
    }

    base = read["empty"]
    assert [key for key, value in base.items() if not value] == []
    assert (base["orders_strategy"], base["orders_account"]) == (2, 2)
    assert base["report"] == [("2026-01-02", 3, True, 180.0)]
    assert base["performance"].total_trades == 1
    for history in ("feedback_history", "strategy_history"):
        assert {row["status"] for row in base[history]} >= set(_REFUSED)
    assert read["request"] == base
    assert read["same-as-fill"] == base
    assert read["same-as-waiting"] == base


@pytest.mark.parametrize("as_json", [True, False], ids=["json", "text"])
def test_trade_list_does_not_depend_on_the_refused_order_id(
    variants: dict[str, Path], as_json: bool
) -> None:
    shown = {
        name: _cli(path, "trade", "list", as_json=as_json)
        for name, path in variants.items()
    }

    base = shown["empty"]
    assert all(status in base for status in (*_REFUSED, "filled"))
    assert shown == dict.fromkeys(_VARIANTS, base)


@pytest.mark.parametrize("rule", [r for r in LEDGER_QUERIES if r != "R10"])
def test_ledger_equations_do_not_depend_on_the_refused_order_id(
    variants: dict[str, Path], rule: str
) -> None:
    """e2e의 공통 판정의 등식마다 행 전체를 견준다. 행이 있고 등식이 서는 장부다.

    R10은 어긋날 때만 행이 있어 뺀다."""
    rows = {
        name: _rows(path, LEDGER_QUERIES[rule] + " ORDER BY 1")
        for name, path in variants.items()
    }

    base = rows["empty"]
    assert base != []
    assert [row for row in base if row[1] != row[2]] == []
    assert rows == dict.fromkeys(_VARIANTS, base)


# ── 거래 빈도 규칙 ────────────────────────────────────────────────────────


@pytest.mark.parametrize("order_id", ["req-1", "o-1"], ids=["own", "same-as-fill"])
async def test_refused_rows_do_not_move_the_trade_frequency_rule(
    tmp_path: Path, order_id: str
) -> None:
    """``order_id``가 든 거부와 실패의 행이 있어도 거래 빈도 규칙은 체결된 주문만 센다.
    체결 하나는 한도 2에 닿지 않고, 둘째 체결 뒤에 닿는다."""
    with clock.use_clock(ManualClock(NOW)):
        db = Database(str(tmp_path / "frequency.db"))
        await db.connect()
        try:
            stack = _TFStack(db)
            await stack.start()
            stack.strategy_tf(2)
            await stack.fill(NOW - timedelta(minutes=5), order_id="o-1")
            common = {**_COMMON, "account_id": ACCT, "bot_id": BOT, "symbol": SYMBOL}
            for number in range(3):
                own = order_id if order_id == "o-1" else f"{order_id}-{number}"
                await stack.recorder._on_rejected(
                    OrderRejectedEvent(**common, order_id=own, reason="r")
                )
                await stack.recorder._on_failed(
                    OrderFailedEvent(**common, order_id=own, error_message="f")
                )
            stored = await db.fetch_all(
                "SELECT order_id FROM trades WHERE status IN ('rejected', 'failed')"
            )
            assert len(stored) == 6
            assert all(row["order_id"].startswith(order_id) for row in stored)

            await stack.order()
            assert [e.reason for e in stack.rejected] == []
            assert len(stack.validated) == 1

            await stack.fill(NOW - timedelta(minutes=4), order_id="o-2")
            await stack.order()
            assert [e.reason for e in stack.rejected] == [
                "Trade frequency limit exceeded: 2 >= 2"
            ]
        finally:
            await db.close()
