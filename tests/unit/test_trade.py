"""Trade 모듈 단위 테스트."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from ante.account.errors import InvalidAccountIdError
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
)
from ante.trade.models import (
    PerformanceMetrics,
    PositionSnapshot,
    TradeRecord,
    TradeStatus,
    TradeType,
)
from ante.trade.performance import PerformanceTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.trade.service import TradeService

SEOUL = ZoneInfo("Asia/Seoul")

# ── Fixtures ─────────────────────────────────────────


@pytest.fixture
async def db(tmp_path):
    """테스트용 SQLite DB (Refs #1897: 명시적 close 로 aiosqlite 누수 차단)."""
    db = Database(str(tmp_path / "test.db"))
    await db.connect()
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture
async def position_history(db):
    ph = PositionHistory(db)
    await ph.initialize()
    return ph


@pytest.fixture
async def recorder(db, position_history):
    rec = TradeRecorder(db, position_history)
    await rec.initialize()
    return rec


@pytest.fixture
async def performance(db, recorder):
    return PerformanceTracker(db)


@pytest.fixture
async def service(recorder, position_history, performance):
    return TradeService(recorder, position_history, performance)


@pytest.fixture
def eventbus():
    return EventBus()


@pytest.fixture
async def order_tracker(db):
    from ante.trade.order_tracker import OrderTracker

    t = OrderTracker(db)
    await t.initialize()
    return t


@pytest.fixture
async def fill_applier(db, order_tracker, position_history, eventbus, recorder):
    """#1946: 체결의 durable 적용(trades + positions)은 FillApplier 가 수행한다.

    TradeRecorder._on_filled 는 더 이상 trades/position 을 만들지 않으므로,
    "체결 → trades/positions 반영" 을 검증하는 테스트는 본 fixture 를 통해
    체결을 적용한다.
    """
    from ante.trade.fill_applier import FillApplier

    return FillApplier(
        db=db,
        order_tracker=order_tracker,
        position_history=position_history,
        eventbus=eventbus,
    )


async def _apply_fill(
    applier,
    tracker,
    *,
    order_id: str,
    broker_order_id: str,
    cumulative: float,
    avg_price: float,
    side: str = "buy",
    bot_id: str = "bot1",
    strategy_id: str = "s1",
    symbol: str = "005930",
    account_id: str = "acc-test",
    ordered_qty: float | None = None,
    submitted_date: str = "20260529",
) -> float:
    """OrderTracker seed + FillApplier.apply_cumulative 로 체결을 적용 (#1946)."""
    existing = await tracker.get(order_id)
    if existing is None:
        await tracker.open(
            order_id=order_id,
            account_id=account_id,
            bot_id=bot_id,
            strategy_id=strategy_id,
            broker_order_id=broker_order_id,
            symbol=symbol,
            side=side,
            order_type="market",
            ordered_qty=ordered_qty if ordered_qty is not None else cumulative,
            submitted_date=submitted_date,
        )
    return await applier.apply_cumulative(
        account_id=account_id,
        broker_order_id=broker_order_id,
        observed_cumulative=cumulative,
        avg_price=avg_price,
        submitted_date=submitted_date,
    )


def _make_filled_event(
    *,
    bot_id: str = "bot1",
    strategy_id: str = "s1",
    symbol: str = "005930",
    side: str = "buy",
    quantity: float = 10.0,
    price: float = 50000.0,
    commission: float = 0.0,
    order_type: str = "market",
    reason: str = "test",
    account_id: str = "acc-test",
) -> OrderFilledEvent:
    now = datetime.now(UTC)
    return OrderFilledEvent(
        event_id=uuid4(),
        timestamp=now,
        order_id="ord1",
        broker_order_id="bk1",
        bot_id=bot_id,
        strategy_id=strategy_id,
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=price,
        commission=commission,
        order_type=order_type,
        reason=reason,
        account_id=account_id,
    )


# ── TradeRecorder ────────────────────────────────────


class TestTradeRecorder:
    async def test_trades_schema_requires_account_id_without_default(
        self, db, recorder
    ):
        """fresh trades DDL은 fallback account default를 만들지 않는다."""
        columns = await db.fetch_all("PRAGMA table_info(trades)")
        account_col = next(row for row in columns if row["name"] == "account_id")
        assert account_col["notnull"] == 1
        assert account_col["dflt_value"] is None

    async def test_trades_schema_has_account_index(self, db, recorder):
        """account 단위 거래 조회용 index가 존재한다."""
        indexes = await db.fetch_all(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'index' AND tbl_name = 'trades'"
        )
        assert "idx_trades_account" in {row["name"] for row in indexes}

    async def test_on_filled_does_not_record_trade(self, recorder, db):
        """#1946: TradeRecorder._on_filled 는 trades 를 만들지 않는다.

        fill 의 durable 적용은 FillApplier 단일 권위자가 수행한다(이중 적용 방지).
        TradeRecorder 는 알림만 발행한다.
        """
        event = _make_filled_event()
        await recorder._on_filled(event)

        rows = await db.fetch_all("SELECT * FROM trades")
        assert rows == []

    async def test_on_filled_does_not_update_position(self, recorder, position_history):
        """#1946: TradeRecorder._on_filled 는 position 을 갱신하지 않는다.

        R5 락: fill 경로의 position 갱신은 FillApplier(트랜잭션) 단일 권위자만
        수행하고 TradeRecorder 는 같은 fill 에 position 을 다시 갱신하지 않는다.
        """
        event = _make_filled_event(side="buy", quantity=10, price=50000)
        await recorder._on_filled(event)

        pos = await position_history.get_current(
            "bot1", "005930", account_id="acc-test"
        )
        assert pos["quantity"] == 0  # FillApplier 만 갱신하므로 변화 없음.

    async def test_fill_applier_records_trade_and_position(
        self, fill_applier, order_tracker, db, position_history
    ):
        """#1946: FillApplier 가 trades insert + position 갱신을 단일 권위자로 수행."""
        delta = await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord1",
            broker_order_id="bk1",
            cumulative=10.0,
            avg_price=50000.0,
            side="buy",
        )
        assert delta == 10.0
        rows = await db.fetch_all("SELECT * FROM trades WHERE status = 'filled'")
        assert len(rows) == 1
        assert rows[0]["bot_id"] == "bot1"
        pos = await position_history.get_current(
            "bot1", "005930", account_id="acc-test"
        )
        assert pos["quantity"] == 10.0
        assert pos["avg_entry_price"] == 50000.0

    async def test_on_rejected_records(self, recorder, db):
        """OrderRejectedEvent → 거부 기록."""
        event = OrderRejectedEvent(
            event_id=uuid4(),
            timestamp=datetime.now(UTC),
            order_id="ord1",
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10.0,
            price=50000.0,
            order_type="market",
            reason="rule violation",
            account_id="acc-test",
        )
        await recorder._on_rejected(event)

        rows = await db.fetch_all("SELECT * FROM trades WHERE status = 'rejected'")
        assert len(rows) == 1
        assert rows[0]["reason"] == "rule violation"
        assert rows[0]["order_id"] == "ord1"

    async def test_on_failed_records(self, recorder, db):
        """OrderFailedEvent → 실패 기록."""
        event = OrderFailedEvent(
            event_id=uuid4(),
            timestamp=datetime.now(UTC),
            order_id="ord1",
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10.0,
            price=0.0,
            order_type="market",
            error_message="broker error",
            account_id="acc-test",
        )
        await recorder._on_failed(event)

        rows = await db.fetch_all("SELECT * FROM trades WHERE status = 'failed'")
        assert len(rows) == 1
        assert rows[0]["reason"] == "broker error"
        assert rows[0]["order_id"] == "ord1"

    async def test_on_cancelled_records(self, recorder, db):
        """OrderCancelledEvent → 취소 기록."""
        event = OrderCancelledEvent(
            event_id=uuid4(),
            timestamp=datetime.now(UTC),
            order_id="ord1",
            broker_order_id="bk1",
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10.0,
            price=0.0,
            reason="user cancel",
            account_id="acc-test",
        )
        await recorder._on_cancelled(event)

        rows = await db.fetch_all("SELECT * FROM trades WHERE status = 'cancelled'")
        assert len(rows) == 1

    async def test_duplicate_fill_observation_ignored(
        self, fill_applier, order_tracker, db
    ):
        """#1946: 같은 누적 체결 2회 관측 → trades 1행만 (FillApplier 멱등)."""
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord1",
            broker_order_id="bk1",
            cumulative=10.0,
            avg_price=50000.0,
        )
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord1",
            broker_order_id="bk1",
            cumulative=10.0,
            avg_price=50000.0,
        )
        rows = await db.fetch_all("SELECT * FROM trades WHERE status = 'filled'")
        assert len(rows) == 1

    async def test_get_trades_filter_bot(self, recorder, fill_applier, order_tracker):
        """봇별 거래 조회 (#1946: FillApplier 가 trades 생성)."""
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord1",
            broker_order_id="bk1",
            cumulative=10.0,
            avg_price=50000.0,
            bot_id="bot1",
        )
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord2",
            broker_order_id="bk2",
            cumulative=10.0,
            avg_price=50000.0,
            bot_id="bot2",
        )

        trades = await recorder.get_trades(bot_id="bot1")
        assert len(trades) == 1
        assert trades[0].bot_id == "bot1"

    async def test_get_trades_filter_status(
        self, recorder, fill_applier, order_tracker, db
    ):
        """상태별 거래 조회 (#1946: filled 는 FillApplier, failed 는 TradeRecorder)."""
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord1",
            broker_order_id="bk1",
            cumulative=10.0,
            avg_price=50000.0,
        )

        event = OrderFailedEvent(
            event_id=uuid4(),
            timestamp=datetime.now(UTC),
            order_id="ord2",
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10.0,
            price=0.0,
            order_type="market",
            error_message="err",
            account_id="acc-test",
        )
        await recorder._on_failed(event)

        filled = await recorder.get_trades(status=TradeStatus.FILLED)
        assert len(filled) == 1

        failed = await recorder.get_trades(status=TradeStatus.FAILED)
        assert len(failed) == 1

    async def test_get_trades_pagination_skips_legacy_correctly(self, recorder, db):
        """legacy invalid account_id row 가 SQL 단계에서 제외되어야 페이지네이션이 정확.

        Refs #1240 review (P2-3): 이전 구현은 SQL ``LIMIT/OFFSET`` 으로 행을
        뽑은 뒤 Python 단계에서 invalid account_id row 를 skip 했다. 첫 페이지가
        legacy default row 로 가득 차면 유효 거래가 다음 페이지로 밀려 첫
        페이지가 빈/과소 페이지로 반환됐다. 이제는 SSOT
        ``INVALID_RUNTIME_ACCOUNT_IDS`` 와 빈 문자열/NULL 을 SQL ``WHERE`` 로
        함께 제외해 첫 페이지가 항상 유효 거래로 채워진다.
        """
        # legacy default account_id row 5개를 먼저 가장 최근 timestamp 로 넣는다.
        # SQL 정렬은 ``timestamp DESC`` 이므로 LIMIT 으로 자르면 자연히
        # 첫 페이지가 legacy 만으로 채워졌어야 했다 (SSOT 적용 전 시나리오).
        from datetime import UTC, datetime

        base = datetime.now(UTC)
        for i in range(5):
            await db.execute(
                "INSERT INTO trades "
                "(trade_id, bot_id, strategy_id, symbol, side, quantity, price, "
                " status, order_type, reason, commission, timestamp, order_id, "
                " account_id, currency, exchange) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"legacy-{i}",
                    "bot-legacy",
                    "s1",
                    "005930",
                    "buy",
                    1.0,
                    100.0,
                    "filled",
                    "market",
                    "legacy",
                    0.0,
                    (base + timedelta(seconds=100 + i)).isoformat(),
                    f"ord-legacy-{i}",
                    "default",  # legacy invalid account_id
                    "KRW",
                    "KRX",
                ),
            )

        # 유효한 거래 2개를 더 오래된 timestamp 로 넣는다.
        for i, sym in enumerate(["AAA", "BBB"]):
            await db.execute(
                "INSERT INTO trades "
                "(trade_id, bot_id, strategy_id, symbol, side, quantity, price, "
                " status, order_type, reason, commission, timestamp, order_id, "
                " account_id, currency, exchange) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"valid-{i}",
                    "bot-valid",
                    "s1",
                    sym,
                    "buy",
                    1.0,
                    100.0,
                    "filled",
                    "market",
                    "ok",
                    0.0,
                    (base + timedelta(seconds=i)).isoformat(),
                    f"ord-valid-{i}",
                    "acc-a",
                    "KRW",
                    "KRX",
                ),
            )

        # limit=5, offset=0 첫 페이지: SQL WHERE 로 legacy row 가 이미 빠지므로
        # 유효 거래 2개가 그대로 첫 페이지에 올라온다.
        first_page = await recorder.get_trades(limit=5, offset=0)
        assert len(first_page) == 2
        symbols = sorted(t.symbol for t in first_page)
        assert symbols == ["AAA", "BBB"]
        # 모든 결과의 account_id 는 acc-a 여야 한다 (legacy default 미포함).
        assert all(t.account_id == "acc-a" for t in first_page)

    async def test_save_adjustment(self, recorder, db):
        """대사 보정 이력 기록."""
        await recorder.save_adjustment(
            bot_id="bot1",
            symbol="005930",
            old_quantity=10,
            new_quantity=15,
            reason="broker mismatch",
            account_id="acc-test",
        )

        rows = await db.fetch_all("SELECT * FROM trades WHERE status = 'adjusted'")
        assert len(rows) == 1
        assert rows[0]["quantity"] == 5  # abs(15-10)

    async def test_save_adjustment_stores_side_and_status_text(self, recorder, db):
        """#3625: 보정 행의 side·status 는 enum 바인딩 뒤에도 같은 글자(TEXT)다."""
        await recorder.save_adjustment(
            bot_id="bot1",
            symbol="005930",
            old_quantity=10,
            new_quantity=15,
            reason="broker mismatch",
            account_id="acc-test",
        )

        rows = await db.fetch_all(
            "SELECT side, status, typeof(side) AS ts, typeof(status) AS tst"
            " FROM trades WHERE bot_id = 'bot1'"
        )
        assert [dict(r) for r in rows] == [
            {"side": "adjustment", "status": "adjusted", "ts": "text", "tst": "text"}
        ]

    async def test_save_adjustment_timestamp_isoformat_utc(self, recorder, db):
        """#2371: 보정 행 timestamp 가 UTC-aware isoformat(``T`` 구분 + ``+00:00``).

        save_trade/_save_trade 와 동일하게 ``datetime.now(UTC).isoformat()`` 포맷으로
        저장돼야 한다(과거 SQLite ``datetime('now')`` 공백 구분 포맷 금지). lexical
        비교에서 공백(``0x20``) < ``'T'``(``0x54``) 라 ``--from`` 당일 경계 누락을
        유발하던 회귀를 닫는다.
        """
        before = datetime.now(UTC)
        await recorder.save_adjustment(
            bot_id="bot1",
            symbol="005930",
            old_quantity=10,
            new_quantity=15,
            reason="broker mismatch",
            account_id="acc-test",
        )
        after = datetime.now(UTC)

        rows = await db.fetch_all("SELECT * FROM trades WHERE status = 'adjusted'")
        assert len(rows) == 1
        ts_raw = rows[0]["timestamp"]
        # 공백 구분 포맷 금지: 날짜/시각 구분자가 ``T`` 여야 한다.
        assert " " not in ts_raw, f"공백 구분 포맷 금지, ts={ts_raw!r}"
        assert "T" in ts_raw, f"isoformat ``T`` 구분자가 있어야 한다, ts={ts_raw!r}"
        # UTC-aware suffix.
        assert ts_raw.endswith("+00:00"), f"UTC-aware suffix 필요, ts={ts_raw!r}"
        # round-trip 파싱 가능 + 호출 시각 범위 내.
        parsed = datetime.fromisoformat(ts_raw)
        assert parsed.tzinfo is not None
        assert before <= parsed <= after

    async def test_eventbus_integration_rejected(self, recorder, eventbus, db):
        """EventBus 구독 통합 — 비-fill 상태(rejected)는 TradeRecorder 가 기록."""
        recorder.subscribe(eventbus)

        event = OrderRejectedEvent(
            event_id=uuid4(),
            timestamp=datetime.now(UTC),
            order_id="ord1",
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10.0,
            price=50000.0,
            order_type="market",
            reason="rule violation",
            account_id="acc-test",
        )
        await eventbus.publish(event)

        trades = await recorder.get_trades(status=TradeStatus.REJECTED)
        assert len(trades) == 1

    async def test_eventbus_integration_fill_via_applier(
        self, recorder, fill_applier, order_tracker, eventbus
    ):
        """#1946: FillApplier 가 OrderFilledEvent 발행 → trades 1행 (멱등 경로)."""
        recorder.subscribe(eventbus)
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord1",
            broker_order_id="bk1",
            cumulative=10.0,
            avg_price=50000.0,
        )
        trades = await recorder.get_trades(status=TradeStatus.FILLED)
        assert len(trades) == 1

    async def test_on_filled_buy_notification_includes_cumulative(
        self, recorder, fill_applier, order_tracker, eventbus
    ):
        """매수 알림에 누적 수량, 평단가 포함 (#1946: FillApplier 적용 → 알림)."""
        from ante.eventbus.events import NotificationEvent

        captured: list[NotificationEvent] = []
        eventbus.subscribe(NotificationEvent, lambda e: captured.append(e))
        recorder.subscribe(eventbus)

        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord1",
            broker_order_id="bk1",
            cumulative=10.0,
            avg_price=50000.0,
            side="buy",
        )
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord2",
            broker_order_id="bk2",
            cumulative=20.0,
            avg_price=60000.0,
            side="buy",
        )

        assert len(captured) == 2
        # 2차 매수 알림: 누적 30주, 평단가 = (10*50000+20*60000)/30 ≈ 56667
        msg = captured[1].message
        assert "누적 30주" in msg
        assert "평단가" in msg

    async def test_on_filled_sell_notification_includes_pnl(
        self, recorder, fill_applier, order_tracker, eventbus
    ):
        """매도 알림에 잔여 수량, 평단가, 실현 손익 포함 (#1946)."""
        from ante.eventbus.events import NotificationEvent

        captured: list[NotificationEvent] = []
        eventbus.subscribe(NotificationEvent, lambda e: captured.append(e))
        recorder.subscribe(eventbus)

        # 매수 10주 @ 50,000
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord1",
            broker_order_id="bk1",
            cumulative=10.0,
            avg_price=50000.0,
            side="buy",
        )
        # 매도 5주 @ 60,000 → 실현 손익 = (60000 - 50000) * 5 = 50,000
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord2",
            broker_order_id="bk2",
            cumulative=5.0,
            avg_price=60000.0,
            side="sell",
            ordered_qty=5.0,
        )

        assert len(captured) == 2
        sell_msg = captured[1].message
        assert "잔여 5주" in sell_msg
        assert "평단가" in sell_msg
        assert "실현 손익" in sell_msg
        assert "+50,000원" in sell_msg

    async def test_on_filled_nonempty_key_redelivery_notifies_once(
        self, recorder, fill_applier, order_tracker, eventbus
    ):
        """#1957: 같은 비빈키 fill 재전달 → NotificationEvent 1회만 (effect 멱등).

        trades insert(INSERT OR IGNORE)는 DB-멱등이나 NotificationEvent 재발행은
        effect 비멱등이므로, bounded dedup 으로 재전달 시 알림을 1회만 발행한다.
        """
        from dataclasses import replace as _replace

        from ante.eventbus.events import NotificationEvent

        captured: list[NotificationEvent] = []
        eventbus.subscribe(NotificationEvent, lambda e: captured.append(e))

        # 포지션 seed (알림 메시지가 position 을 읽으므로). _on_filled 는 구독하지
        # 않고(시드 fill 의 자체 알림 배제) eventbus 참조만 주입해 직접 호출한다.
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord1",
            broker_order_id="bk1",
            cumulative=10.0,
            avg_price=50000.0,
            side="buy",
        )
        recorder._eventbus = eventbus

        event = _replace(
            _make_filled_event(side="buy", quantity=10.0, price=50000.0),
            fill_dedup_key="ord1:10.0",
        )
        await recorder._on_filled(event)
        await recorder._on_filled(event)

        assert len(captured) == 1

    async def test_on_filled_empty_key_redelivery_notifies_twice(
        self, recorder, fill_applier, order_tracker, eventbus
    ):
        """#1957: 빈키 fill 재전달 → NotificationEvent 2회 (dedup 비대상)."""
        from ante.eventbus.events import NotificationEvent

        captured: list[NotificationEvent] = []
        eventbus.subscribe(NotificationEvent, lambda e: captured.append(e))

        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord1",
            broker_order_id="bk1",
            cumulative=10.0,
            avg_price=50000.0,
            side="buy",
        )
        recorder._eventbus = eventbus

        event = _make_filled_event(side="buy", quantity=10.0, price=50000.0)
        assert event.fill_dedup_key == ""
        await recorder._on_filled(event)
        await recorder._on_filled(event)

        assert len(captured) == 2


# ── PositionHistory ──────────────────────────────────


class TestPositionHistory:
    async def test_positions_schema_is_account_aware(self, db, position_history):
        """fresh positions DDL은 account fallback 없이 account-aware PK를 갖는다."""
        columns = await db.fetch_all("PRAGMA table_info(positions)")
        account_col = next(row for row in columns if row["name"] == "account_id")
        assert account_col["notnull"] == 1
        assert account_col["dflt_value"] is None

        pk_columns = [
            row["name"]
            for row in sorted(columns, key=lambda row: row["pk"])
            if row["pk"]
        ]
        assert pk_columns == ["account_id", "bot_id", "symbol"]

    async def test_position_history_schema_is_account_aware(self, db, position_history):
        """fresh position_history DDL은 account_id와 account 조회 index를 갖는다."""
        columns = await db.fetch_all("PRAGMA table_info(position_history)")
        account_col = next(row for row in columns if row["name"] == "account_id")
        assert account_col["notnull"] == 1
        assert account_col["dflt_value"] is None

        indexes = await db.fetch_all(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'index' AND tbl_name = 'position_history'"
        )
        assert "idx_position_history_account" in {row["name"] for row in indexes}

    async def test_buy_increases_quantity(self, position_history):
        """매수 시 수량 증가."""
        record = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(record)

        pos = await position_history.get_current("bot1", "005930")
        assert pos["quantity"] == 10
        assert pos["avg_entry_price"] == 50000.0

    async def test_buy_recalculates_avg_price(self, position_history):
        """추가 매수 시 평균 매입가 재계산."""
        record1 = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(record1)

        record2 = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=60000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(record2)

        pos = await position_history.get_current("bot1", "005930")
        assert pos["quantity"] == 20
        assert pos["avg_entry_price"] == 55000.0  # (50000*10 + 60000*10) / 20

    async def test_sell_decreases_quantity(self, position_history):
        """매도 시 수량 감소 + 실현 손익."""
        # 매수
        buy = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(buy)

        # 일부 매도
        sell = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="sell",
            quantity=5,
            price=55000,
            status=TradeStatus.FILLED,
            commission=100,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(sell)

        pos = await position_history.get_current("bot1", "005930")
        assert pos["quantity"] == 5
        assert pos["avg_entry_price"] == 50000.0  # 유지
        # pnl = (55000 - 50000) * 5 - 100 = 24900
        assert pos["realized_pnl"] == pytest.approx(24900.0)

    async def test_full_sell_clears_position(self, position_history):
        """전량 매도 시 포지션 quantity=0, avg_entry_price=0."""
        buy = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(buy)

        sell = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="sell",
            quantity=10,
            price=55000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(sell)

        pos = await position_history.get_current("bot1", "005930")
        assert pos["quantity"] == 0
        assert pos["avg_entry_price"] == 0.0

    async def test_non_filled_ignored(self, position_history):
        """체결 상태가 아닌 기록은 무시."""
        record = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.CANCELLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(record)

        pos = await position_history.get_current("bot1", "005930")
        assert pos["quantity"] == 0

    async def test_get_positions_excludes_closed(self, position_history):
        """기본 조회 시 청산 포지션 제외."""
        buy = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(buy)

        # 다른 종목 매수 후 전량 청산
        buy2 = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="000660",
            side="buy",
            quantity=5,
            price=100000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(buy2)
        sell2 = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="000660",
            side="sell",
            quantity=5,
            price=110000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(sell2)

        positions = await position_history.get_positions("bot1")
        assert len(positions) == 1
        assert positions[0].symbol == "005930"

    async def test_get_positions_include_closed(self, position_history):
        """include_closed=True 시 청산 포지션도 포함."""
        buy = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(buy)
        sell = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="sell",
            quantity=10,
            price=55000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(sell)

        positions = await position_history.get_positions("bot1", include_closed=True)
        assert len(positions) == 1
        assert positions[0].quantity == 0

    async def test_get_all_positions(self, position_history):
        """전체 봇 포지션 조회."""
        for bot in ["bot1", "bot2"]:
            buy = TradeRecord(
                trade_id=uuid4(),
                bot_id=bot,
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=10,
                price=50000,
                status=TradeStatus.FILLED,
                timestamp=datetime.now(UTC),
                account_id="acc-test",
            )
            await position_history.on_trade(buy)

        positions = await position_history.get_all_positions()
        assert len(positions) == 2

    async def test_get_all_positions_filter_by_account_id(self, position_history):
        """``account_id`` 옵션 인자가 주어지면 해당 계좌 포지션만 반환한다.

        #1240 review: 단일 계좌 바인딩된 호출자(Treasury, DailyReportScheduler)
        가 자기 계좌만 보도록 명시 필터를 사용할 수 있어야 한다.
        ``account_id=None`` (기본값) 은 기존 all-account 동작을 유지한다.
        """
        for bot, acc in [("bot-a", "acc-a"), ("bot-b", "acc-b")]:
            buy = TradeRecord(
                trade_id=uuid4(),
                bot_id=bot,
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=10,
                price=50000,
                status=TradeStatus.FILLED,
                timestamp=datetime.now(UTC),
                account_id=acc,
            )
            await position_history.on_trade(buy)

        # 기본(account_id 생략) 은 all-account.
        all_positions = await position_history.get_all_positions()
        assert len(all_positions) == 2

        # acc-a 만 명시.
        only_a = await position_history.get_all_positions(account_id="acc-a")
        assert len(only_a) == 1
        assert only_a[0].account_id == "acc-a"
        assert only_a[0].bot_id == "bot-a"

        # acc-b 만 명시.
        only_b = await position_history.get_all_positions(account_id="acc-b")
        assert len(only_b) == 1
        assert only_b[0].account_id == "acc-b"

        # 존재하지 않는 계좌.
        none = await position_history.get_all_positions(account_id="acc-zzz")
        assert none == []

    async def test_same_bot_symbol_keeps_positions_per_account(self, position_history):
        """동일 bot_id/symbol이라도 account가 다르면 서로 덮어쓰지 않는다."""
        for account_id, quantity, price in [
            ("acc-a", 10, 50000),
            ("acc-b", 3, 70000),
        ]:
            await position_history.on_trade(
                TradeRecord(
                    trade_id=uuid4(),
                    bot_id="bot-shared",
                    strategy_id="s1",
                    symbol="005930",
                    side="buy",
                    quantity=quantity,
                    price=price,
                    status=TradeStatus.FILLED,
                    timestamp=datetime.now(UTC),
                    account_id=account_id,
                )
            )

        pos_a = await position_history.get_current(
            "bot-shared", "005930", account_id="acc-a"
        )
        pos_b = await position_history.get_current(
            "bot-shared", "005930", account_id="acc-b"
        )
        assert pos_a["quantity"] == 10
        assert pos_a["avg_entry_price"] == 50000
        assert pos_b["quantity"] == 3
        assert pos_b["avg_entry_price"] == 70000

        all_positions = await position_history.get_positions("bot-shared")
        assert {p.account_id for p in all_positions} == {"acc-a", "acc-b"}

        only_a = await position_history.get_positions("bot-shared", account_id="acc-a")
        assert len(only_a) == 1
        assert only_a[0].account_id == "acc-a"

    async def test_position_cache_key_includes_account_id(self, position_history):
        """캐시 key가 account를 포함해 동일 symbol의 account별 snapshot을 보존한다."""
        for account_id, quantity in [("acc-a", 10), ("acc-b", 20)]:
            await position_history.force_update(
                bot_id="bot-cache",
                symbol="005930",
                quantity=quantity,
                avg_entry_price=50000,
                account_id=account_id,
            )

        cached_all = position_history.get_positions_sync("bot-cache")
        assert {p.account_id for p in cached_all} == {"acc-a", "acc-b"}

        cached_a = position_history.get_positions_sync("bot-cache", account_id="acc-a")
        assert len(cached_a) == 1
        assert cached_a[0].quantity == 10

    async def test_force_update(self, position_history):
        """Reconciler 강제 포지션 덮어쓰기."""
        await position_history.force_update(
            bot_id="bot1",
            symbol="005930",
            quantity=100,
            avg_entry_price=45000,
            account_id="acc-test",
        )

        pos = await position_history.get_current("bot1", "005930")
        assert pos["quantity"] == 100
        assert pos["avg_entry_price"] == 45000

    async def test_force_update_syncs_cache(self, position_history):
        """force_update() 후 get_positions_sync()가 갱신된 값을 반환."""
        await position_history.force_update(
            bot_id="bot1",
            symbol="005930",
            quantity=50,
            avg_entry_price=60000,
            account_id="acc-test",
        )

        cached = position_history.get_positions_sync("bot1")
        assert len(cached) == 1
        assert cached[0].quantity == 50
        assert cached[0].avg_entry_price == 60000

        # 수량 0으로 갱신하면 캐시에서 제거
        await position_history.force_update(
            bot_id="bot1",
            symbol="005930",
            quantity=0,
            avg_entry_price=0,
            account_id="acc-test",
        )
        assert position_history.get_positions_sync("bot1") == []

    async def test_get_history(self, position_history):
        """포지션 변동 이력 조회."""
        buy = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(buy)
        sell = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="sell",
            quantity=5,
            price=55000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(sell)

        history = await position_history.get_history("bot1", "005930")
        assert len(history) == 2  # buy + sell

    async def test_get_history_filters_by_account_id(self, position_history):
        """position_history 조회가 명시 account_id로 좁혀진다."""
        for account_id in ["acc-a", "acc-b"]:
            await position_history.on_trade(
                TradeRecord(
                    trade_id=uuid4(),
                    bot_id="bot-history",
                    strategy_id="s1",
                    symbol="005930",
                    side="buy",
                    quantity=10,
                    price=50000,
                    status=TradeStatus.FILLED,
                    timestamp=datetime.now(UTC),
                    account_id=account_id,
                )
            )

        all_history = await position_history.get_history("bot-history", "005930")
        assert {row["account_id"] for row in all_history} == {"acc-a", "acc-b"}

        account_history = await position_history.get_history(
            "bot-history", "005930", account_id="acc-a"
        )
        assert len(account_history) == 1
        assert account_history[0]["account_id"] == "acc-a"

    async def test_save_history_writes_account_id(self, position_history, db):
        """체결 이력 INSERT 시 account_id가 schema default 'default'가 아닌
        record.account_id로 저장되어야 한다 (#1240 review P2 회귀)."""
        buy = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-real",
        )
        await position_history.on_trade(buy)

        sell = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="sell",
            quantity=5,
            price=55000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-real",
        )
        await position_history.on_trade(sell)

        rows = await db.fetch_all(
            "SELECT action, account_id FROM position_history"
            " WHERE bot_id = ? ORDER BY id",
            ("bot1",),
        )
        assert len(rows) == 2
        for row in rows:
            assert row["account_id"] == "acc-real", (
                f"position_history.{row['action']} row의 account_id가 "
                f"{row['account_id']!r} (expected 'acc-real')"
            )

    async def test_oversell_clamps_pnl_to_held_quantity(self, position_history):
        """초과 매도 시 PnL은 보유 수량 기준으로 계산 (#769)."""
        # 50주 매수 @ 50000
        buy = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=50,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(buy)

        # 100주 매도 시도 (보유 50주 초과)
        sell = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="sell",
            quantity=100,
            price=55000,
            status=TradeStatus.FILLED,
            commission=0.0,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(sell)

        pos = await position_history.get_current("bot1", "005930")
        # 포지션은 0으로 클램핑
        assert pos["quantity"] == 0
        assert pos["avg_entry_price"] == 0.0
        # PnL은 보유 50주 기준: (55000 - 50000) * 50 = 250000
        # 100주 기준이면 500000이 되므로, 반드시 250000이어야 함
        assert pos["realized_pnl"] == pytest.approx(250000.0)

    async def test_oversell_logs_warning(self, position_history, caplog):
        """초과 매도 시 경고 로그 발행 (#769)."""
        import logging

        buy = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=50,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(buy)

        sell = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="sell",
            quantity=100,
            price=55000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        with caplog.at_level(logging.WARNING, logger="ante.trade.position"):
            await position_history.on_trade(sell)

        assert any("초과 매도 감지" in msg for msg in caplog.messages)

    async def test_oversell_history_records_effective_qty(self, position_history):
        """초과 매도 시 이력에는 유효 수량만 기록 (#769)."""
        buy = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=50,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(buy)

        sell = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="sell",
            quantity=100,
            price=55000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(sell)

        history = await position_history.get_history("bot1", "005930")
        sell_entry = [h for h in history if h["action"] == "sell"][0]
        # 이력의 quantity는 유효 수량(50)이어야 함
        assert sell_entry["quantity"] == 50

    async def test_normal_sell_unaffected(self, position_history):
        """정상 매도는 기존 동작과 동일 (#769 회귀 방지)."""
        buy = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=100,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(buy)

        sell = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="sell",
            quantity=30,
            price=55000,
            status=TradeStatus.FILLED,
            commission=100,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(sell)

        pos = await position_history.get_current("bot1", "005930")
        assert pos["quantity"] == 70
        # pnl = (55000 - 50000) * 30 - 100 = 149900
        assert pos["realized_pnl"] == pytest.approx(149900.0)


def _defer_trade(side: str, quantity: float, price: float) -> TradeRecord:
    return TradeRecord(
        trade_id=uuid4(),
        bot_id="bot1",
        strategy_id="s1",
        symbol="005930",
        side=side,
        quantity=quantity,
        price=price,
        status=TradeStatus.FILLED,
        timestamp=datetime.now(UTC),
        account_id="acc-test",
    )


def _cached(position_history) -> list[tuple[str, float, float]]:
    return [
        (p.symbol, p.quantity, p.realized_pnl)
        for p in position_history.get_positions_sync("bot1", account_id="acc-test")
    ]


class TestPositionCacheDeferral:
    """#2819: defer_cache 블록 안의 캐시 반영은 블록이 정상 종료할 때만 적용된다."""

    async def test_cache_untouched_inside_block_and_applied_in_order_on_exit(
        self, position_history
    ):
        with position_history.defer_cache():
            await position_history.on_trade(_defer_trade("buy", 10, 50000))
            await position_history.on_trade(_defer_trade("sell", 4, 55000))
            assert _cached(position_history) == []

        assert _cached(position_history) == [("005930", 6.0, 20000.0)]

    async def test_exception_discards_pending_cache_changes(self, position_history):
        await position_history.on_trade(_defer_trade("buy", 10, 50000))

        with pytest.raises(RuntimeError, match="boom"):
            with position_history.defer_cache():
                await position_history.on_trade(_defer_trade("sell", 10, 55000))
                raise RuntimeError("boom")

        assert _cached(position_history) == [("005930", 10.0, 0.0)]

    async def test_deferral_ends_with_block(self, position_history):
        with pytest.raises(RuntimeError):
            with position_history.defer_cache():
                raise RuntimeError("boom")

        await position_history.on_trade(_defer_trade("buy", 3, 50000))

        assert _cached(position_history) == [("005930", 3.0, 0.0)]

    async def test_nested_defer_is_rejected(self, position_history):
        with position_history.defer_cache():
            with pytest.raises(RuntimeError):
                with position_history.defer_cache():
                    pass
            await position_history.on_trade(_defer_trade("buy", 2, 50000))

        assert _cached(position_history) == [("005930", 2.0, 0.0)]


# ── PerformanceTracker ───────────────────────────────


def _weekday_sells(count: int) -> list[TradeRecord]:
    """2026-11-02(월)부터 평일마다 한 건씩의 체결 매도."""
    start = datetime(2026, 11, 2, 1, 0, tzinfo=UTC)
    days = [start + timedelta(days=i) for i in range(count * 2)]
    return [
        TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="sell",
            quantity=1,
            price=1000,
            status=TradeStatus.FILLED,
            timestamp=ts,
            account_id="acc-test",
        )
        for ts in days
        if ts.weekday() < 5
    ][:count]


class TestPerformanceTracker:
    async def test_empty_trades_returns_empty_metrics(self, performance):
        """거래 없으면 빈 지표."""
        metrics = await performance.calculate(account_id="acc1", bot_id="nonexistent")
        assert metrics.total_trades == 0
        assert metrics.win_rate == 0.0
        assert metrics.net_pnl == 0.0

    async def test_calculate_with_trades(
        self, fill_applier, order_tracker, performance
    ):
        """수익/손실 거래 혼합 시 성과 계산 (#1946: FillApplier 가 trades 생성)."""
        # 매수 1: 005930 10주 @ 50000
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord1",
            broker_order_id="bk1",
            cumulative=10.0,
            avg_price=50000.0,
            side="buy",
            symbol="005930",
        )
        # 매도 1: 005930 10주 @ 55000 (수익)
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord2",
            broker_order_id="bk2",
            cumulative=10.0,
            avg_price=55000.0,
            side="sell",
            symbol="005930",
            ordered_qty=10.0,
        )
        # 매수 2: 000660 5주 @ 100000
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord3",
            broker_order_id="bk3",
            cumulative=5.0,
            avg_price=100000.0,
            side="buy",
            symbol="000660",
        )
        # 매도 2: 000660 5주 @ 90000 (손실)
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord4",
            broker_order_id="bk4",
            cumulative=5.0,
            avg_price=90000.0,
            side="sell",
            symbol="000660",
            ordered_qty=5.0,
        )

        metrics = await performance.calculate(account_id="acc-test", bot_id="bot1")
        assert metrics.total_trades == 2  # 매도 2건
        assert metrics.winning_trades == 1
        assert metrics.losing_trades == 1
        assert metrics.win_rate == pytest.approx(0.5)

    async def test_mdd_calculation(self, performance):
        """MDD 계산 정확성 — equity curve 기반."""
        budget = 1000.0
        pnl_list = [100, 50, -200, 150, -300]
        rate, amount = performance._calculate_mdd(pnl_list, budget)
        # equity: [1100, 1150, 950, 1100, 800]
        # peak: 1150, trough: 800, drawdown: 350
        assert amount == pytest.approx(350.0)
        assert rate == pytest.approx(350.0 / 1150.0)

    async def test_mdd_empty(self, performance):
        """빈 리스트 MDD = 0."""
        rate, amount = performance._calculate_mdd([], None)
        assert rate == 0.0
        assert amount == 0.0

    async def test_mdd_only_profits(self, performance):
        """수익만 있으면 MDD = 0."""
        rate, amount = performance._calculate_mdd([100, 200, 300], 1000.0)
        assert amount == 0.0

    async def test_mdd_all_loss(self, performance):
        """#2626: 전 구간 손실 — 시작 자본 1000이 첫 고점이다."""
        budget = 1000.0
        pnl_list = [-100, -200, -150]
        rate, amount = performance._calculate_mdd(pnl_list, budget)
        # equity: [1000, 900, 700, 550] → peak 1000, trough 550
        assert amount == pytest.approx(450.0)
        assert rate == pytest.approx(0.45)

    async def test_mdd_no_budget_backward_compat(self, performance):
        """#2626: 시작 자본을 모르면 비율은 None, 금액은 0에서 시작한 곡선."""
        pnl_list = [100, 50, -200, 150, -300]
        rate, amount = performance._calculate_mdd(pnl_list, None)
        # equity (0 시작): [0, 100, 150, -50, 100, -200] → 금액 350
        assert amount == pytest.approx(350.0)
        assert rate is None

    @pytest.mark.parametrize(
        ("capital", "pnl", "expected_rate", "expected_amount"),
        [
            (100.0, [-50, 200], 0.5, 50.0),
            (100.0, [10, -50, 200], 50.0 / 110.0, 50.0),
            (1000.0, [-100, -200, -150], 0.45, 450.0),
            (100.0, [10, -50, 60, -80, 200], 80.0 / 120.0, 80.0),
            (100.0, [-50, 950, -100], 0.5, 100.0),
        ],
    )
    async def test_mdd_uses_starting_capital_and_drawdown_peak(
        self, performance, capital, pnl, expected_rate, expected_amount
    ):
        """#2626: 시작 자본이 첫 고점, 비율의 분모는 그 낙폭의 고점."""
        rate, amount = performance._calculate_mdd([float(p) for p in pnl], capital)
        assert rate == pytest.approx(expected_rate)
        assert amount == pytest.approx(expected_amount)

    @pytest.mark.parametrize("capital", [None, 0.0, -100.0])
    async def test_mdd_unknown_capital_rate_is_none(self, performance, capital):
        """#2626: 시작 자본이 없거나 0 이하면 비율 None, 금액은 0 시작 곡선."""
        rate, amount = performance._calculate_mdd([-100.0, -200.0, 50.0], capital)
        assert rate is None
        assert amount == pytest.approx(300.0)

    async def _two_bot_losses(self, fill_applier, order_tracker):
        """bot1 −500, bot2 −300의 매도 손익을 남긴다(순서와 무관하게 낙폭 800)."""
        for bot_id, sell_price, symbol in (
            ("bot1", 50.0, "000001"),
            ("bot2", 70.0, "000002"),
        ):
            await _apply_fill(
                fill_applier,
                order_tracker,
                order_id=f"{bot_id}-buy",
                broker_order_id=f"{bot_id}-bk-buy",
                cumulative=10.0,
                avg_price=100.0,
                side="buy",
                bot_id=bot_id,
                symbol=symbol,
            )
            await _apply_fill(
                fill_applier,
                order_tracker,
                order_id=f"{bot_id}-sell",
                broker_order_id=f"{bot_id}-bk-sell",
                cumulative=10.0,
                avg_price=sell_price,
                side="sell",
                bot_id=bot_id,
                symbol=symbol,
            )

    async def test_calculate_sums_budgets_of_traded_bots(
        self, fill_applier, order_tracker, performance
    ):
        """#2626: 시작 자본은 성과에 잡힌 거래의 봇들의 할당 예산의 합이다."""
        await self._two_bot_losses(fill_applier, order_tracker)
        metrics = await performance.calculate(
            account_id="acc-test",
            strategy_id="s1",
            allocated_budgets={"bot1": 1000.0, "bot2": 1000.0, "other": 5000.0},
        )
        assert metrics.max_drawdown == pytest.approx(800.0 / 2000.0)
        assert metrics.max_drawdown_amount == pytest.approx(800.0)

    @pytest.mark.parametrize(
        "budgets",
        [None, {}, {"bot1": 1000.0}, {"bot1": -1000.0, "bot2": 0.0}],
    )
    async def test_calculate_rate_none_when_capital_unknown(
        self, fill_applier, order_tracker, performance, budgets
    ):
        """#2626: 예산이 없는 봇이 끼거나 지도가 없으면 비율 None."""
        await self._two_bot_losses(fill_applier, order_tracker)
        metrics = await performance.calculate(
            account_id="acc-test", strategy_id="s1", allocated_budgets=budgets
        )
        assert metrics.max_drawdown is None
        assert metrics.max_drawdown_amount == pytest.approx(800.0)

    async def test_calculate_buy_only_is_zero_without_budgets(
        self, fill_applier, order_tracker, performance
    ):
        """#2626: 매도가 없으면 예산 지도와 무관하게 비율·금액 모두 0.0."""
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="buy-only",
            broker_order_id="bk-buy-only",
            cumulative=10.0,
            avg_price=100.0,
            side="buy",
        )
        metrics = await performance.calculate(account_id="acc-test", bot_id="bot1")
        assert metrics.total_trades == 0
        assert metrics.max_drawdown == 0.0
        assert metrics.max_drawdown_amount == 0.0

    async def test_legacy_budget_row_without_account_gives_none(
        self, db, fill_applier, order_tracker, performance
    ):
        """#2626: 계좌 값이 NULL인 옛 예산 행의 봇은 시작 자본을 알 수 없다."""
        from ante.cli.commands.strategy import _load_allocated_budgets

        await db.execute(
            "CREATE TABLE bot_budgets (bot_id TEXT PRIMARY KEY, "
            "allocated REAL NOT NULL DEFAULT 0.0, account_id TEXT)"
        )
        await db.execute(
            "INSERT INTO bot_budgets (bot_id, allocated, account_id) "
            "VALUES ('bot1', 1000.0, NULL)"
        )
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="legacy-buy",
            broker_order_id="bk-legacy-buy",
            cumulative=10.0,
            avg_price=100.0,
            side="buy",
        )
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="legacy-sell",
            broker_order_id="bk-legacy-sell",
            cumulative=10.0,
            avg_price=50.0,
            side="sell",
        )
        budgets = await _load_allocated_budgets(db, "acc-test")
        assert budgets == {}
        metrics = await performance.calculate(
            account_id="acc-test", strategy_id="s1", allocated_budgets=budgets
        )
        assert metrics.max_drawdown is None
        assert metrics.max_drawdown_amount == pytest.approx(500.0)

    async def test_sharpe_under_30_returns_none(self, performance):
        """30건 미만이면 None."""
        sells = _weekday_sells(2)
        assert (
            performance._calculate_sharpe(
                sells, [100.0, 200.0], sells, 1_000_000.0, SEOUL
            )
            is None
        )

    async def test_sharpe_30_or_more(self, performance):
        """30건 이상이면 샤프 비율 계산."""
        sells = _weekday_sells(30)
        pnl_list = [100.0 + i * 10 for i in range(30)]
        result = performance._calculate_sharpe(
            sells, pnl_list, sells, 1_000_000.0, SEOUL
        )
        assert result is not None
        assert isinstance(result, float)

    async def test_sharpe_zero_std_returns_none(self, performance):
        """모든 날 손익이 0이라 표준편차 0이면 None."""
        sells = _weekday_sells(30)
        pnl_list = [0.0] * 30
        assert (
            performance._calculate_sharpe(sells, pnl_list, sells, 1_000_000.0, SEOUL)
            is None
        )

    async def test_profit_factor_no_loss(
        self, fill_applier, order_tracker, performance
    ):
        """손실 없으면 profit_factor = inf (#1946: FillApplier 경로)."""
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord1",
            broker_order_id="bk1",
            cumulative=10.0,
            avg_price=50000.0,
            side="buy",
            symbol="005930",
        )
        await _apply_fill(
            fill_applier,
            order_tracker,
            order_id="ord2",
            broker_order_id="bk2",
            cumulative=10.0,
            avg_price=55000.0,
            side="sell",
            symbol="005930",
            ordered_qty=10.0,
        )

        metrics = await performance.calculate(account_id="acc-test", bot_id="bot1")
        assert metrics.profit_factor == float("inf")


# ── TradeService ─────────────────────────────────────


class TestTradeService:
    async def test_get_summary(self, service, recorder):
        """get_summary — 포지션 + 성과 + 최근 거래."""
        await recorder._on_filled(
            _make_filled_event(side="buy", quantity=10, price=50000)
        )

        summary = await service.get_summary("bot1", account_id="acc-default")
        assert "positions" in summary
        assert "performance" in summary
        assert "recent_trades" in summary

    async def test_correct_position(self, service, position_history):
        """포지션 강제 보정."""
        # 기존 포지션 생성
        buy = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(buy)

        result = await service.correct_position(
            bot_id="bot1",
            symbol="005930",
            quantity=15,
            avg_price=48000,
            reason="broker mismatch",
            account_id="acc-test",
        )

        assert result["old_quantity"] == 10
        assert result["new_quantity"] == 15
        assert result["new_avg_price"] == 48000

        # 보정 후 포지션 확인
        pos = await position_history.get_current("bot1", "005930")
        assert pos["quantity"] == 15

    async def test_insert_adjustment(self, service, recorder):
        """누락 체결 보정 추가."""
        fill = {
            "symbol": "005930",
            "side": "buy",
            "quantity": 5,
            "price": 50000,
        }
        await service.insert_adjustment(
            bot_id="bot1",
            strategy_id="s1",
            fill=fill,
            reason="missed fill",
            account_id="acc-test",
        )

        trades = await recorder.get_trades(bot_id="bot1")
        assert len(trades) == 1
        assert trades[0].status == TradeStatus.ADJUSTED

    async def test_get_positions_delegates(self, service, position_history):
        """포지션 조회 위임."""
        buy = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            timestamp=datetime.now(UTC),
            account_id="acc-test",
        )
        await position_history.on_trade(buy)

        positions = await service.get_positions("bot1")
        assert len(positions) == 1
        assert isinstance(positions[0], PositionSnapshot)

    async def test_get_performance_delegates(self, service):
        """성과 조회 위임."""
        metrics = await service.get_performance(account_id="acc-default", bot_id="bot1")
        assert isinstance(metrics, PerformanceMetrics)


# ── Models ───────────────────────────────────────────


class TestModels:
    def test_trade_type_values(self):
        """TradeType 값."""
        assert TradeType.BUY == "buy"
        assert TradeType.SELL == "sell"
        assert TradeType.ADJUSTMENT.value == "adjustment"

    def test_trade_status_values(self):
        """TradeStatus 값."""
        assert TradeStatus.FILLED == "filled"
        assert TradeStatus.CANCELLED == "cancelled"
        assert TradeStatus.REJECTED == "rejected"
        assert TradeStatus.FAILED == "failed"
        assert TradeStatus.ADJUSTED == "adjusted"

    def test_performance_metrics_defaults(self):
        """PerformanceMetrics 기본값."""
        m = PerformanceMetrics()
        assert m.total_trades == 0
        assert m.sharpe_ratio is None
        assert m.first_trade_at is None


# ── Account ID 관련 테스트 ──────────────────────────


class TestAccountIdFields:
    """#563: TradeRecord, PositionSnapshot에 account_id, currency 필드 추가."""

    def test_trade_record_with_account(self):
        """account_id, currency 필드 포함 TradeRecord 생성."""
        record = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            account_id="my-account",
            currency="USD",
        )
        assert record.account_id == "my-account"
        assert record.currency == "USD"

    def test_trade_record_default_values(self):
        """account_id는 명시값으로 보존되고 currency는 'KRW'가 기본값이다."""
        record = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            account_id="acc-test",
        )
        assert record.account_id == "acc-test"
        assert record.currency == "KRW"

    def test_position_snapshot_with_account(self):
        """account_id 필드 포함 PositionSnapshot 생성."""
        snapshot = PositionSnapshot(
            bot_id="bot1",
            symbol="005930",
            quantity=10,
            avg_entry_price=50000,
            account_id="my-account",
        )
        assert snapshot.account_id == "my-account"

    def test_position_snapshot_default_account(self):
        """PositionSnapshot account_id는 명시값으로 보존된다."""
        snapshot = PositionSnapshot(
            bot_id="bot1",
            symbol="005930",
            quantity=10,
            avg_entry_price=50000,
            account_id="acc-test",
        )
        assert snapshot.account_id == "acc-test"


class TestAccountIdDbMigration:
    """#563: DB 마이그레이션으로 account_id, currency 컬럼 추가."""

    async def test_trades_migration_adds_columns(self, db, recorder):
        """trades 테이블에 account_id, currency 컬럼 존재 확인."""
        columns = await db.fetch_all("PRAGMA table_info(trades)")
        col_names = {row["name"] for row in columns}
        assert "account_id" in col_names
        assert "currency" in col_names

    async def test_positions_migration_adds_column(self, db, position_history):
        """positions 테이블에 account_id 컬럼 존재 확인."""
        columns = await db.fetch_all("PRAGMA table_info(positions)")
        col_names = {row["name"] for row in columns}
        assert "account_id" in col_names

    async def test_trade_record_saved_with_account_id(self, recorder, db):
        """account_id, currency가 DB에 저장되는지 확인."""
        record = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            account_id="acct-kr",
            currency="KRW",
            timestamp=datetime.now(UTC),
        )
        await recorder.save(record)

        rows = await db.fetch_all("SELECT * FROM trades")
        assert len(rows) == 1
        assert rows[0]["account_id"] == "acct-kr"
        assert rows[0]["currency"] == "KRW"

    async def test_trade_record_read_with_account_id(self, recorder):
        """조회한 TradeRecord에 account_id, currency가 포함되는지 확인."""
        record = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            account_id="acct-kr",
            currency="USD",
            timestamp=datetime.now(UTC),
        )
        await recorder.save(record)

        trades = await recorder.get_trades(bot_id="bot1")
        assert len(trades) == 1
        assert trades[0].account_id == "acct-kr"
        assert trades[0].currency == "USD"

    async def test_get_trades_filter_by_account_id(self, recorder):
        """account_id로 거래 필터링."""
        for acct in ("acct-1", "acct-2"):
            record = TradeRecord(
                trade_id=uuid4(),
                bot_id="bot1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=10,
                price=50000,
                status=TradeStatus.FILLED,
                account_id=acct,
                timestamp=datetime.now(UTC),
            )
            await recorder.save(record)

        trades = await recorder.get_trades(account_id="acct-1")
        assert len(trades) == 1
        assert trades[0].account_id == "acct-1"

    async def test_get_trades_filter_already_supported_does_not_break(self, recorder):
        """기존 read 경로(account 생략) 가 여전히 all-account 반환.

        #1240 review: SPLIT-1 의 단일 계좌 바인딩 호출자에 account_id 필터를
        명시 추가했을 때, account 생략 경로의 user-facing default 정책은
        그대로(=all-account) 유지되어야 한다 (#1218 영역 분리).
        """
        for acct in ("acct-1", "acct-2"):
            record = TradeRecord(
                trade_id=uuid4(),
                bot_id="bot1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=10,
                price=50000,
                status=TradeStatus.FILLED,
                account_id=acct,
                timestamp=datetime.now(UTC),
            )
            await recorder.save(record)

        # account_id 생략 → all-account.
        trades = await recorder.get_trades()
        assert len(trades) == 2
        assert {t.account_id for t in trades} == {"acct-1", "acct-2"}

    async def test_get_trades_rejects_invalid_account_filter(self, recorder):
        """명시 account filter의 fallback 값은 all-account로 해석하지 않는다."""
        with pytest.raises(InvalidAccountIdError, match="account_id"):
            await recorder.get_trades(account_id="")

    async def test_save_rejects_invalid_account_id_at_write_boundary(self, recorder):
        """TradeRecord 생성 우회를 하더라도 recorder write boundary가 막는다."""
        record = object.__new__(TradeRecord)
        record.trade_id = uuid4()
        record.bot_id = "bot1"
        record.strategy_id = "s1"
        record.symbol = "005930"
        record.side = "buy"
        record.quantity = 10.0
        record.price = 50000.0
        record.status = TradeStatus.FILLED
        record.order_type = "market"
        record.reason = "test"
        record.commission = 0.0
        record.timestamp = datetime.now(UTC)
        record.order_id = "ord-invalid"
        record.exchange = "KRX"
        record.account_id = "default"
        record.currency = "KRW"

        with pytest.raises(InvalidAccountIdError, match="account_id"):
            await recorder.save(record)

    async def test_position_saved_with_account_id(self, position_history):
        """포지션 갱신 시 account_id가 DB에 저장되는지 확인."""
        record = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            account_id="acct-kr",
            timestamp=datetime.now(UTC),
        )
        await position_history.on_trade(record)

        positions = await position_history.get_positions("bot1")
        assert len(positions) == 1
        assert positions[0].account_id == "acct-kr"

    async def test_position_cache_has_account_id(self, position_history):
        """인메모리 캐시에도 account_id가 반영되는지 확인."""
        record = TradeRecord(
            trade_id=uuid4(),
            bot_id="bot1",
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=10,
            price=50000,
            status=TradeStatus.FILLED,
            account_id="acct-us",
            timestamp=datetime.now(UTC),
        )
        await position_history.on_trade(record)

        cached = position_history.get_positions_sync("bot1")
        assert len(cached) == 1
        assert cached[0].account_id == "acct-us"


# ── #1217: legacy account_id 처리 / correct_position 사전 검증 ──


class TestWarmCacheLegacyAccountId:
    """#1217: 기존 DB의 invalid account_id row를 warm_cache가 skip해야 한다."""

    async def test_warm_cache_skips_invalid_account_id_row(
        self, db, position_history, caplog
    ):
        """positions 테이블에 'default' account_id row가 있어도 부팅 실패하지 않는다."""
        import logging

        # legacy 'default' row를 직접 삽입 (정상 경로로는 만들 수 없음)
        await db.execute(
            "INSERT INTO positions "
            "(bot_id, symbol, quantity, avg_entry_price, "
            "realized_pnl, account_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("legacy-bot", "005930", 5.0, 10000.0, 0.0, "default"),
        )
        # 정상 row도 함께 삽입하여 skip 외 row는 정상 적재되는지 검증
        await db.execute(
            "INSERT INTO positions "
            "(bot_id, symbol, quantity, avg_entry_price, "
            "realized_pnl, account_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("ok-bot", "005931", 3.0, 20000.0, 0.0, "acc-test"),
        )

        with caplog.at_level(logging.WARNING, logger="ante.trade.position"):
            await position_history._warm_cache()

        # legacy bot은 캐시에 적재되지 않음
        assert position_history.get_positions_sync("legacy-bot") == []
        # 정상 bot은 적재됨
        ok_positions = position_history.get_positions_sync("ok-bot")
        assert len(ok_positions) == 1
        assert ok_positions[0].account_id == "acc-test"

        # warning 로그가 기록되어야 함
        assert any("invalid account_id" in record.message for record in caplog.records)


class TestCorrectPositionAccountIdValidation:
    """#1217: correct_position 진입 시 account_id 사전 검증."""

    async def test_correct_position_rejects_invalid_account_id(
        self, service, position_history
    ):
        """invalid account_id ('default') 입력 시 InvalidAccountIdError raise."""
        from ante.account.errors import InvalidAccountIdError

        with pytest.raises(InvalidAccountIdError):
            await service.correct_position(
                bot_id="bot1",
                symbol="005930",
                quantity=5,
                account_id="default",
            )

    async def test_correct_position_rejects_empty_account_id(
        self, service, position_history
    ):
        """빈 account_id도 거부."""
        from ante.account.errors import InvalidAccountIdError

        with pytest.raises(InvalidAccountIdError):
            await service.correct_position(
                bot_id="bot1",
                symbol="005930",
                quantity=5,
                account_id="",
            )

    async def test_correct_position_invalid_account_id_does_not_touch_db(
        self, service, position_history, db
    ):
        """invalid account_id는 force_update commit 전에 차단되어 DB 변경이 없다."""
        from ante.account.errors import InvalidAccountIdError

        with pytest.raises(InvalidAccountIdError):
            await service.correct_position(
                bot_id="bot-x",
                symbol="005932",
                quantity=99,
                account_id="default",
            )

        rows = await db.fetch_all(
            "SELECT * FROM positions WHERE bot_id = ? AND symbol = ?",
            ("bot-x", "005932"),
        )
        assert rows == []


class TestPositionReadLegacyAccountId:
    """#1217: get_positions / get_all_positions read 경로도 legacy row skip."""

    async def test_get_positions_skips_legacy_invalid_account_id(
        self, db, position_history, caplog
    ):
        """get_positions가 invalid account_id row를 skip하고 정상 row만 반환한다."""
        import logging

        # legacy 'default' row + 정상 row 동일 봇에 삽입
        await db.execute(
            "INSERT INTO positions "
            "(bot_id, symbol, quantity, avg_entry_price, "
            "realized_pnl, account_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("mixed-bot", "005930", 5.0, 10000.0, 0.0, "default"),
        )
        await db.execute(
            "INSERT INTO positions "
            "(bot_id, symbol, quantity, avg_entry_price, "
            "realized_pnl, account_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("mixed-bot", "005931", 3.0, 20000.0, 0.0, "acc-test"),
        )

        with caplog.at_level(logging.WARNING, logger="ante.trade.position"):
            positions = await position_history.get_positions("mixed-bot")

        # InvalidAccountIdError가 raise되지 않아야 함, 정상 row만 반환
        assert len(positions) == 1
        assert positions[0].symbol == "005931"
        assert positions[0].account_id == "acc-test"
        # warning 로그가 기록되어야 함
        assert any(
            "invalid account_id" in record.message and "get_positions" in record.message
            for record in caplog.records
        )

    async def test_get_positions_include_closed_skips_legacy(
        self, db, position_history, caplog
    ):
        """include_closed=True 경로도 legacy row를 skip한다."""
        import logging

        await db.execute(
            "INSERT INTO positions "
            "(bot_id, symbol, quantity, avg_entry_price, "
            "realized_pnl, account_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("closed-bot", "005930", 0.0, 10000.0, 100.0, "default"),
        )
        await db.execute(
            "INSERT INTO positions "
            "(bot_id, symbol, quantity, avg_entry_price, "
            "realized_pnl, account_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("closed-bot", "005931", 0.0, 20000.0, 50.0, "acc-test"),
        )

        with caplog.at_level(logging.WARNING, logger="ante.trade.position"):
            positions = await position_history.get_positions(
                "closed-bot", include_closed=True
            )

        assert len(positions) == 1
        assert positions[0].symbol == "005931"

    async def test_get_all_positions_skips_legacy_invalid_account_id(
        self, db, position_history, caplog
    ):
        """get_all_positions가 invalid account_id row를 skip하고 정상 row만 반환한다."""
        import logging

        await db.execute(
            "INSERT INTO positions "
            "(bot_id, symbol, quantity, avg_entry_price, "
            "realized_pnl, account_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("legacy-bot-a", "005930", 5.0, 10000.0, 0.0, "default"),
        )
        await db.execute(
            "INSERT INTO positions "
            "(bot_id, symbol, quantity, avg_entry_price, "
            "realized_pnl, account_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("ok-bot-b", "005931", 3.0, 20000.0, 0.0, "acc-test"),
        )

        with caplog.at_level(logging.WARNING, logger="ante.trade.position"):
            positions = await position_history.get_all_positions()

        assert len(positions) == 1
        assert positions[0].bot_id == "ok-bot-b"
        assert positions[0].account_id == "acc-test"
        assert any(
            "invalid account_id" in record.message
            and "get_all_positions" in record.message
            for record in caplog.records
        )


class TestTradeReadLegacyAccountId:
    """#1217: get_trades / DailyReport read 경로도 legacy row skip."""

    @staticmethod
    async def _insert_legacy_trade(
        db,
        *,
        trade_id: str,
        bot_id: str = "legacy-bot",
        symbol: str = "005930",
        side: str = "buy",
        quantity: float = 1.0,
        price: float = 10000.0,
        status: str = "filled",
        timestamp: str | None = None,
        account_id: str = "default",
    ) -> None:
        ts = timestamp or datetime.now(UTC).isoformat()
        await db.execute(
            """INSERT INTO trades
               (trade_id, bot_id, strategy_id, symbol, side, quantity, price,
                status, order_type, reason, commission, timestamp, order_id,
                account_id, currency, exchange)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                trade_id,
                bot_id,
                "s-legacy",
                symbol,
                side,
                quantity,
                price,
                status,
                "market",
                "legacy",
                0.0,
                ts,
                None,
                account_id,
                "KRW",
                "KRX",
            ),
        )

    async def test_get_trades_skips_legacy_invalid_account_id(
        self, recorder, db, caplog
    ):
        """get_trades가 legacy 'default' account_id row를 skip한다.

        Refs #1240 review (P2-3): 이제 SQL ``WHERE`` 단계에서 legacy
        invalid account_id row 가 제외된다. 따라서 row 가 ``_row_to_record``
        까지 도달해 warning 을 남기는 일은 없다 (페이지네이션 underflow
        방지). 결과의 정확성 (정상 row 만 반환) 은 그대로 유지된다.
        """
        import logging

        legacy_id = str(uuid4())
        valid_id = str(uuid4())

        # legacy 'default' row + 정상 row 혼재 삽입
        await self._insert_legacy_trade(
            db,
            trade_id=legacy_id,
            bot_id="legacy-bot",
            account_id="default",
        )
        await self._insert_legacy_trade(
            db,
            trade_id=valid_id,
            bot_id="ok-bot",
            account_id="acc-test",
        )

        with caplog.at_level(logging.WARNING, logger="ante.trade.recorder"):
            trades = await recorder.get_trades()

        # InvalidAccountIdError가 raise되지 않아야 함, 정상 row만 반환
        assert len(trades) == 1
        assert trades[0].bot_id == "ok-bot"
        assert trades[0].account_id == "acc-test"

    async def test_get_trades_skips_pattern_invalid_account_id_row(self, recorder, db):
        """SQL 필터를 통과한 형식 위반 account_id row도 조회를 깨지 않고 빠진다."""
        await self._insert_legacy_trade(
            db,
            trade_id=str(uuid4()),
            bot_id="bad-bot",
            account_id="a!",
            timestamp="2026-05-29T01:00:00+00:00",
        )
        await self._insert_legacy_trade(
            db,
            trade_id=str(uuid4()),
            bot_id="ok-bot",
            account_id="acc-test",
            timestamp="2026-05-29T00:00:00+00:00",
        )

        trades = await recorder.get_trades()

        assert [(t.bot_id, t.account_id) for t in trades] == [("ok-bot", "acc-test")]

    async def test_get_trades_account_id_filter_does_not_raise_on_default(
        self, recorder, db
    ):
        """account_id=None 호출도 legacy default row 있을 때 raise 없이 동작.

        Refs #1240 review (P2-3): SQL ``WHERE`` 에서 legacy default row 가
        제외되므로 빈 결과만 반환되고 raise 도 발생하지 않는다.
        """
        await self._insert_legacy_trade(
            db,
            trade_id=str(uuid4()),
            account_id="default",
        )

        trades = await recorder.get_trades(account_id=None)

        assert trades == []

    async def test_performance_get_filled_trades_skips_legacy(
        self, performance, db, caplog
    ):
        """PerformanceTracker._get_filled_trades 경유 (metrics 등) 도 skip."""
        import logging

        legacy_id = str(uuid4())
        valid_id = str(uuid4())
        ts = datetime.now(UTC).isoformat()

        # legacy 'default' row + 정상 row 혼재
        await TestTradeReadLegacyAccountId._insert_legacy_trade(
            db,
            trade_id=legacy_id,
            bot_id="legacy-bot",
            side="sell",
            account_id="default",
            timestamp=ts,
        )
        await TestTradeReadLegacyAccountId._insert_legacy_trade(
            db,
            trade_id=valid_id,
            bot_id="ok-bot",
            side="sell",
            account_id="acc-test",
            timestamp=ts,
        )

        # 1) account_id='acc-test' 필터: SQL 단계에서 default 제외, 정상 1건 반환
        with caplog.at_level(logging.WARNING, logger="ante.trade.performance"):
            valid_trades = await performance._get_filled_trades(account_id="acc-test")
        assert len(valid_trades) == 1
        assert valid_trades[0].account_id == "acc-test"

        # 2) account_id='default' 필터: SQL 매칭은 되지만 모델 변환에서 skip
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="ante.trade.performance"):
            legacy_trades = await performance._get_filled_trades(account_id="default")
        assert legacy_trades == []
        assert any(
            "invalid account_id" in record.message
            and "_get_filled_trades" in record.message
            for record in caplog.records
        )
