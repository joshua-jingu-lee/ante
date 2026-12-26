"""OrderTracker 단위 테스트 (#1946).

record_fill 단조·멱등·동시, composite lookup 격리(account/date), EOD 만료.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from ante.core.database import Database, OperationalError
from ante.trade.fill_outbox import FillOutbox, make_fill_dedup_key
from ante.trade.order_tracker import OrderTracker

# ── Fixtures ─────────────────────────────────────────


@pytest.fixture
async def db(tmp_path):
    db = Database(str(tmp_path / "tracker.db"))
    await db.connect()
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture
async def tracker(db):
    t = OrderTracker(db)
    await t.initialize()
    return t


async def _seed(
    tracker: OrderTracker,
    *,
    order_id: str = "ord-1",
    account_id: str = "acct-A",
    broker_order_id: str = "0001",
    submitted_date: str = "20260529",
    ordered_qty: float = 100.0,
    side: str = "buy",
) -> None:
    await tracker.open(
        order_id=order_id,
        account_id=account_id,
        bot_id="bot-1",
        strategy_id="strat-1",
        broker_order_id=broker_order_id,
        symbol="005930",
        side=side,
        order_type="market",
        ordered_qty=ordered_qty,
        submitted_date=submitted_date,
    )


# ── record_fill 단조·멱등 ─────────────────────────────


async def test_record_fill_first_advance(tracker):
    await _seed(tracker)
    # #1949: record_fill 은 RecordFillResult(delta, confirmed_cumulative) 반환.
    result = await tracker.record_fill("ord-1", 40.0, 1000.0)
    assert result.delta == 40.0
    # confirmed_cumulative 는 CAS RETURNING 확정값(= 입력 누적값과 일치).
    assert result.confirmed_cumulative == 40.0
    rec = await tracker.get("ord-1")
    assert rec.recorded_filled_qty == 40.0
    assert rec.status == "partially_filled"


async def test_record_fill_same_cumulative_twice_delta_zero(tracker):
    """같은 누적 2회 → 첫 회만 delta, 둘째는 0 (멱등)."""
    await _seed(tracker)
    first = await tracker.record_fill("ord-1", 40.0, 1000.0)
    second = await tracker.record_fill("ord-1", 40.0, 1000.0)
    assert first.delta == 40.0
    assert second.delta == 0.0
    # no-op 의 confirmed_cumulative 는 직전 확정값(40)을 그대로 반영 → 결정적 키.
    assert second.confirmed_cumulative == 40.0
    rec = await tracker.get("ord-1")
    assert rec.recorded_filled_qty == 40.0


async def test_record_fill_monotonic_increase(tracker):
    """누적 증가 → 정확한 delta (40 → 100: delta 60)."""
    await _seed(tracker)
    await tracker.record_fill("ord-1", 40.0, 1000.0)
    result = await tracker.record_fill("ord-1", 100.0, 1010.0)
    assert result.delta == 60.0
    assert result.confirmed_cumulative == 100.0
    rec = await tracker.get("ord-1")
    assert rec.recorded_filled_qty == 100.0
    # ordered_qty(100) 도달 → filled.
    assert rec.status == "filled"


async def test_record_fill_decrease_is_noop(tracker):
    """관측 역전(누적 감소) → 단조성 유지, no-op."""
    await _seed(tracker)
    await tracker.record_fill("ord-1", 100.0, 1000.0)
    result = await tracker.record_fill("ord-1", 60.0, 990.0)
    assert result.delta == 0.0
    # 역전 no-op 의 확정값은 직전 누적(100) — 재전달 키 결정성 유지.
    assert result.confirmed_cumulative == 100.0
    rec = await tracker.get("ord-1")
    assert rec.recorded_filled_qty == 100.0


async def test_record_fill_unknown_order_returns_zero(tracker):
    result = await tracker.record_fill("does-not-exist", 50.0, 1000.0)
    assert result.delta == 0.0
    assert result.confirmed_cumulative == 0.0


async def test_record_fill_concurrent_no_double(tracker):
    """동시 호출(같은 누적) → 단조성으로 중복 advance 없음.

    FillApplier 의 Lock 없이도 OrderTracker CAS(WHERE recorded < :c) 가 단조성을
    보장하는지 확인한다. 누적 합은 정확히 60.
    """
    await _seed(tracker)
    results = await asyncio.gather(
        tracker.record_fill("ord-1", 60.0, 1000.0),
        tracker.record_fill("ord-1", 60.0, 1000.0),
        tracker.record_fill("ord-1", 60.0, 1000.0),
    )
    # 정확히 한 호출만 delta>0(=60), 나머지는 0.
    positive = [r.delta for r in results if r.delta > 0]
    assert positive == [60.0]
    rec = await tracker.get("ord-1")
    assert rec.recorded_filled_qty == 60.0


# ── composite lookup 격리 ────────────────────────────


async def test_lookup_isolates_by_account(tracker):
    """같은 broker_order_id 라도 account 가 다르면 격리."""
    await _seed(tracker, order_id="ord-A", account_id="acct-A", broker_order_id="X")
    await _seed(tracker, order_id="ord-B", account_id="acct-B", broker_order_id="X")
    assert await tracker.lookup_order_id("acct-A", "X", "20260529") == "ord-A"
    assert await tracker.lookup_order_id("acct-B", "X", "20260529") == "ord-B"


async def test_lookup_isolates_by_date(tracker):
    """같은 account+broker_order_id 라도 영업일이 다르면 격리 (일자 재사용)."""
    await _seed(
        tracker, order_id="ord-old", broker_order_id="0001", submitted_date="20260528"
    )
    # 전날 주문을 종료시킨 뒤, 같은 odno 로 오늘 신규 주문.
    await tracker.mark_terminal("ord-old", "filled")
    await _seed(
        tracker, order_id="ord-new", broker_order_id="0001", submitted_date="20260529"
    )
    assert await tracker.lookup_order_id("acct-A", "0001", "20260529") == "ord-new"
    assert await tracker.lookup_order_id("acct-A", "0001", "20260530") == "ord-new"
    # 종료된 전날 주문은 그날의 관측만 이어 받는다 (#2705 — 같은 영업일 scope).
    assert await tracker.lookup_order_id("acct-A", "0001", "20260528") == "ord-old"


@pytest.mark.parametrize("status", ["cancelled", "rejected", "failed", "filled"])
async def test_lookup_includes_terminal_on_same_day(tracker, status):
    """종결된 행도 같은 영업일의 관측에는 잇는다 (#2705)."""
    await _seed(tracker, order_id="ord-1", broker_order_id="0001")
    assert await tracker.lookup_order_id("acct-A", "0001", "20260529") == "ord-1"
    await tracker.mark_terminal("ord-1", status)
    assert await tracker.lookup_order_id("acct-A", "0001", "20260529") == "ord-1"


async def test_lookup_includes_expired_on_same_day(tracker):
    await _seed(tracker, order_id="ord-1", broker_order_id="0001")
    assert await tracker.expire_stale("acct-A", "20260530") == 1
    assert await tracker.lookup_order_id("acct-A", "0001", "20260529") == "ord-1"


@pytest.mark.parametrize("status", ["cancelled", "expired"])
async def test_lookup_excludes_terminal_on_other_day(tracker, status):
    """종결된 행은 다른 영업일의 관측(odno 재사용)에 잇지 않는다 (#2705)."""
    await _seed(tracker, order_id="ord-1", broker_order_id="0001")
    assert await tracker.lookup_order_id("acct-A", "0001", "20260530") == "ord-1"
    if status == "expired":
        await tracker.expire_stale("acct-A", "20260530")
    else:
        await tracker.mark_terminal("ord-1", status)
    assert await tracker.lookup_order_id("acct-A", "0001", "20260530") is None
    assert await tracker.lookup_order_id("acct-A", "0001", "20260531") is None


async def test_lookup_prefers_same_day_terminal_over_prior_day_open(tracker):
    """D의 열린 행과 D+1의 종결 행이 같은 odno면 D+1 관측은 종결 행에 붙는다."""
    await _seed(
        tracker, order_id="ord-d", broker_order_id="0001", submitted_date="20260528"
    )
    await _seed(
        tracker, order_id="ord-d1", broker_order_id="0001", submitted_date="20260529"
    )
    await tracker.record_fill("ord-d", 10.0, 1000.0)
    await tracker.mark_terminal("ord-d1", "cancelled")
    assert await tracker.lookup_order_id("acct-A", "0001", "20260529") == "ord-d1"
    assert await tracker.lookup_order_id("acct-A", "0001", "20260528") == "ord-d"
    assert await tracker.lookup_order_id("acct-A", "0001", "20260530") == "ord-d"


async def test_lookup_matches_prior_day_open_with_later_observation(tracker):
    """spec §4.1 (I6): 전일 seed 된 non-terminal 주문을 당일 관측(observed_date)
    으로 매핑한다 (``submitted_date <= observed_date``).

    전일 open 이 다운타임 중 체결돼 당일 history(ord_dt) 로 관측될 때, 정확매칭
    이면 누락되어 복구가 실패한다. ``<=`` 완화가 이 케이스를 덮는다.
    """
    await _seed(
        tracker, order_id="ord-prior", broker_order_id="0001", submitted_date="20260528"
    )
    # 당일(또는 이후) 영업일로 관측 — 전일 open 이 매핑돼야 한다.
    assert await tracker.lookup_order_id("acct-A", "0001", "20260529") == "ord-prior"
    assert await tracker.lookup_order_id("acct-A", "0001", "20260528") == "ord-prior"


async def test_lookup_excludes_future_submitted(tracker):
    """``submitted_date > observed_date`` 인(미래 영업일 seed) 주문은 배제한다.

    일자 재사용 격리: 관측 영업일보다 미래에 seed 된 동일 odno 주문이 현재
    관측에 매핑되지 않게 한다.
    """
    await _seed(
        tracker,
        order_id="ord-future",
        broker_order_id="0001",
        submitted_date="20260530",
    )
    assert await tracker.lookup_order_id("acct-A", "0001", "20260529") is None


async def test_lookup_prefers_latest_nonterminal_on_reuse(tracker):
    """같은 odno 의 non-terminal 이 여러 영업일에 동시 존재하면 ``submitted_date``
    최신(MAX) 1건을 결정론적으로 고른다 ("가장 최근 주문 우선").
    """
    await _seed(
        tracker, order_id="ord-old", broker_order_id="0001", submitted_date="20260528"
    )
    await _seed(
        tracker, order_id="ord-new", broker_order_id="0001", submitted_date="20260529"
    )
    # 둘 다 non-terminal·관측일 이하 → 최신(20260529) 우선.
    assert await tracker.lookup_order_id("acct-A", "0001", "20260529") == "ord-new"


# ── open / terminal ──────────────────────────────────


async def test_open_is_idempotent(tracker):
    """같은 order_id seed 2회 → 멱등 (ON CONFLICT DO NOTHING)."""
    await _seed(tracker, order_id="ord-1")
    await tracker.record_fill("ord-1", 30.0, 1000.0)
    # 재제출(중복 OrderSubmittedEvent) — recorded 를 0 으로 리셋하면 안 됨.
    await _seed(tracker, order_id="ord-1")
    rec = await tracker.get("ord-1")
    assert rec.recorded_filled_qty == 30.0


async def test_open_ignores_account_odno_date_conflict_with_new_order_id(tracker):
    """다른 order_id라도 (account, odno, date)가 겹치면 seed는 조용히 무시된다."""
    await _seed(tracker, order_id="ord-1")
    await tracker.record_fill("ord-1", 30.0, 1000.0)
    await _seed(tracker, order_id="ord-2")
    assert await tracker.get("ord-2") is None
    assert (await tracker.get("ord-1")).recorded_filled_qty == 30.0
    assert await tracker.lookup_order_id("acct-A", "0001", "20260529") == "ord-1"
    assert _open_ids(tracker) == ["ord-1"]


async def test_mark_terminal_preserves_filled(tracker):
    """이미 filled 인 주문은 terminal 로 덮어쓰지 않는다."""
    await _seed(tracker, ordered_qty=100.0)
    await tracker.record_fill("ord-1", 100.0, 1000.0)
    assert (await tracker.get("ord-1")).status == "filled"
    await tracker.mark_terminal("ord-1", "cancelled")
    assert (await tracker.get("ord-1")).status == "filled"


async def test_get_raises_a_db_error_and_returns_none_only_for_no_record(tracker, db):
    """읽지 못한 것은 기록이 없는 것과 다르다 — 부르는 쪽이 가를 수 있게 올린다."""
    assert await tracker.get("ord-1") is None
    await db.execute("DROP TABLE order_tracker")
    with pytest.raises(OperationalError):
        await tracker.get("ord-1")


async def test_mark_terminal_rejects_non_terminal_status(tracker):
    await _seed(tracker)
    with pytest.raises(ValueError):
        await tracker.mark_terminal("ord-1", "open")


async def test_get_open_orders_scoped(tracker):
    await _seed(tracker, order_id="ord-1", account_id="acct-A", broker_order_id="1")
    await _seed(tracker, order_id="ord-2", account_id="acct-A", broker_order_id="2")
    await _seed(tracker, order_id="ord-3", account_id="acct-B", broker_order_id="3")
    await tracker.mark_terminal("ord-2", "cancelled")
    open_a = await tracker.get_open_orders("acct-A")
    assert {o.order_id for o in open_a} == {"ord-1"}
    open_b = await tracker.get_open_orders("acct-B")
    assert {o.order_id for o in open_b} == {"ord-3"}


# ── EOD 만료 ─────────────────────────────────────────


async def test_expire_stale(tracker):
    """submitted_date < before_date 인 open → expired."""
    await _seed(
        tracker, order_id="ord-old", broker_order_id="1", submitted_date="20260528"
    )
    await _seed(
        tracker, order_id="ord-today", broker_order_id="2", submitted_date="20260529"
    )
    count = await tracker.expire_stale("acct-A", before_date="20260529")
    assert count == 1
    assert (await tracker.get("ord-old")).status == "expired"
    assert (await tracker.get("ord-today")).status == "open"


async def test_expire_stale_no_open(tracker):
    count = await tracker.expire_stale("acct-A", before_date="20260529")
    assert count == 0


async def test_expire_stale_expires_prior_day_partially_filled(tracker):
    """#2706: 날을 넘긴 부분 체결은 체결분을 남긴 채 만료되고 같은 날의 것은 남는다."""
    await _seed(
        tracker,
        order_id="ord-partial",
        broker_order_id="0001",
        submitted_date="20260528",
        ordered_qty=100.0,
    )
    await tracker.record_fill("ord-partial", 40.0, 1000.0)
    tracker.mirror_fill_to_cache("ord-partial", 40.0, "partially_filled")
    await _seed(
        tracker,
        order_id="ord-today",
        broker_order_id="0002",
        submitted_date="20260529",
    )
    await tracker.record_fill("ord-today", 30.0, 1000.0)
    tracker.mirror_fill_to_cache("ord-today", 30.0, "partially_filled")
    await _seed(
        tracker, order_id="ord-dead", broker_order_id="0003", submitted_date="20260528"
    )

    count = await tracker.expire_stale("acct-A", before_date="20260529")

    assert count == 2
    partial = await tracker.get("ord-partial")
    assert partial is not None
    assert (partial.status, partial.recorded_filled_qty, partial.avg_fill_price) == (
        "expired",
        40.0,
        1000.0,
    )
    today = await tracker.get("ord-today")
    assert today is not None
    assert (today.status, today.recorded_filled_qty) == ("partially_filled", 30.0)
    assert (await tracker.get("ord-dead")).status == "expired"
    assert _open_ids(tracker) == ["ord-today"]


@pytest.fixture
async def outbox(db):
    box = FillOutbox(db)
    await box.initialize()
    return box


@pytest.fixture
async def guarded(db, outbox):
    t = OrderTracker(db, outbox=outbox)
    await t.initialize()
    return t


async def _enqueue_fill(outbox, order_id: str, cumulative: float) -> int:
    key = make_fill_dedup_key(order_id, cumulative)
    await outbox.enqueue(fill_dedup_key=key, payload={"order_id": order_id})
    rows = await outbox.fetch_unpublished()
    return next(int(r["id"]) for r in rows if r["fill_dedup_key"] == key)


async def _prior_day_partial(tracker, order_id: str, broker_order_id: str) -> None:
    await _seed(
        tracker,
        order_id=order_id,
        broker_order_id=broker_order_id,
        submitted_date="20260528",
    )
    await tracker.record_fill(order_id, 40.0, 1000.0)


async def test_expire_stale_holds_order_with_unpublished_fill(guarded, outbox):
    """#2706: 미발행 체결이 있는 주문은 빠지고, 발행 뒤의 폴에서 만료된다."""
    await _prior_day_partial(guarded, "ord-1", "0001")
    row_id = await _enqueue_fill(outbox, "ord-1", 40.0)
    await _seed(
        guarded, order_id="ord-dead", broker_order_id="0002", submitted_date="20260528"
    )

    assert await guarded.expire_stale("acct-A", before_date="20260529") == 1
    assert (await guarded.get("ord-1")).status == "partially_filled"
    assert (await guarded.get("ord-dead")).status == "expired"

    await outbox.mark_published(row_id)
    assert await guarded.expire_stale("acct-A", before_date="20260529") == 1
    held = await guarded.get("ord-1")
    assert (held.status, held.recorded_filled_qty) == ("expired", 40.0)


async def test_expire_stale_hold_matches_only_that_order(guarded, outbox):
    """다른 주문의 미발행 행(앞부분이 같은 ID 포함)은 그 주문을 붙잡지 않는다."""
    await _prior_day_partial(guarded, "ord-1", "0001")
    await _prior_day_partial(guarded, "ord-10", "0002")
    await _prior_day_partial(guarded, "ord", "0003")
    await _prior_day_partial(guarded, "ord:1", "0004")
    await _enqueue_fill(outbox, "ord-10", 40.0)
    await _enqueue_fill(outbox, "ord:1", 40.0)

    assert await guarded.expire_stale("acct-A", before_date="20260529") == 2
    assert (await guarded.get("ord-1")).status == "expired"
    assert (await guarded.get("ord")).status == "expired"
    assert (await guarded.get("ord-10")).status == "partially_filled"
    assert (await guarded.get("ord:1")).status == "partially_filled"


async def test_expire_stale_without_outbox_does_not_hold(tracker, outbox):
    """outbox 가 주입되지 않은 구성(즉시 발행)에서는 미발행 행과 무관하게 만료한다."""
    await _prior_day_partial(tracker, "ord-1", "0001")
    await _enqueue_fill(outbox, "ord-1", 40.0)

    assert await tracker.expire_stale("acct-A", before_date="20260529") == 1
    assert (await tracker.get("ord-1")).status == "expired"


# ── #1948: sync open 캐시 + LIVE get_open_orders 백엔드 ──────


def _open_ids(tracker, account_id="acct-A", bot_id="bot-1"):
    return [
        r.order_id for r in tracker.get_open_orders_for_bot_sync(account_id, bot_id)
    ]


async def test_open_seeds_sync_cache(tracker):
    """open() 후 sync 캐시에 즉시 노출."""
    await _seed(tracker)
    assert _open_ids(tracker) == ["ord-1"]


async def test_duplicate_open_event_single_cache_entry(tracker):
    """중복 OrderSubmittedEvent(open) 2회 → 캐시 단일 entry (blind insert 회귀 락)."""
    await _seed(tracker)
    # 첫 체결로 캐시를 advance.
    await tracker.record_fill("ord-1", 40.0, 1000.0)
    tracker.mirror_fill_to_cache("ord-1", 40.0, "partially_filled")
    # 중복 open 이벤트(ON CONFLICT DO NOTHING — DB 미변경) 재수신.
    await _seed(tracker)
    records = tracker.get_open_orders_for_bot_sync("acct-A", "bot-1")
    assert len(records) == 1
    # 중복 open 이 advance 된 캐시(40)를 blind 하게 0 으로 덮어쓰지 않음.
    assert records[0].recorded_filled_qty == 40.0


async def test_record_fill_alone_does_not_touch_cache(tracker):
    """record_fill 단독 호출은 캐시 미변경 (캐시는 mirror_fill_to_cache 로만)."""
    await _seed(tracker)
    result = await tracker.record_fill("ord-1", 100.0, 1000.0)  # filled
    assert result.delta == 100.0
    assert result.new_status == "filled"
    # record_fill 만으로는 캐시가 그대로 — 여전히 open, recorded=0.
    records = tracker.get_open_orders_for_bot_sync("acct-A", "bot-1")
    assert len(records) == 1
    assert records[0].recorded_filled_qty == 0.0
    assert records[0].status == "open"


async def test_mirror_fill_partial_then_filled_evicts(tracker):
    """mirror_fill_to_cache: partial 은 미러, filled 는 evict."""
    await _seed(tracker)
    # partial 미러.
    await tracker.record_fill("ord-1", 40.0, 1000.0)
    tracker.mirror_fill_to_cache("ord-1", 40.0, "partially_filled")
    recs = tracker.get_open_orders_for_bot_sync("acct-A", "bot-1")
    assert len(recs) == 1
    assert recs[0].recorded_filled_qty == 40.0
    assert recs[0].status == "partially_filled"
    # filled 미러 → evict.
    await tracker.record_fill("ord-1", 100.0, 1010.0)
    tracker.mirror_fill_to_cache("ord-1", 100.0, "filled")
    assert _open_ids(tracker) == []


@pytest.mark.parametrize("new_status", ["partially_filled", "filled"])
async def test_mirror_fill_cache_miss_is_ignored(tracker, new_status):
    """캐시에 없는 주문의 미러는 아무 일도 하지 않는다(빈 캐시 포함)."""
    tracker.mirror_fill_to_cache("ord-missing", 40.0, new_status)
    assert tracker.get_open_orders_for_bot_sync("acct-A", "bot-1") == []

    await _seed(tracker)
    tracker.mirror_fill_to_cache("ord-missing", 40.0, new_status)
    records = tracker.get_open_orders_for_bot_sync("acct-A", "bot-1")
    assert [(r.order_id, r.recorded_filled_qty, r.status) for r in records] == [
        ("ord-1", 0.0, "open")
    ]


async def test_mark_terminal_evicts_cache(tracker):
    """mark_terminal 후 sync 조회에서 제외."""
    await _seed(tracker)
    assert _open_ids(tracker) == ["ord-1"]
    await tracker.mark_terminal("ord-1", "cancelled")
    assert _open_ids(tracker) == []


async def test_expire_stale_evicts_cache(tracker):
    """expire_stale 후 만료 주문 sync 미노출 (batch evict)."""
    await _seed(
        tracker, order_id="ord-old", broker_order_id="0009", submitted_date="20260528"
    )
    await _seed(
        tracker, order_id="ord-new", broker_order_id="0010", submitted_date="20260529"
    )
    assert sorted(_open_ids(tracker)) == ["ord-new", "ord-old"]
    count = await tracker.expire_stale("acct-A", before_date="20260529")
    assert count == 1
    # 만료된 ord-old 는 캐시에서 제거, ord-new 는 유지.
    assert _open_ids(tracker) == ["ord-new"]


async def test_expire_stale_returning_evicts_only_expired_rows(tracker):
    """#1948 회귀: expire_stale 은 RETURNING 으로 실제 만료된 주문만 evict 한다.

    전일 ``open``·``partially_filled`` 는 둘 다 만료돼 캐시에서 빠지고(#2706),
    같은 날의 ``partially_filled`` 는 만료되지 않아 미러값과 함께 남는다.
    """
    await _seed(
        tracker, order_id="ord-open", broker_order_id="0101", submitted_date="20260528"
    )
    await _seed(
        tracker,
        order_id="ord-partial",
        broker_order_id="0102",
        submitted_date="20260528",
        ordered_qty=100.0,
    )
    result = await tracker.record_fill("ord-partial", 40.0, 1000.0)
    assert result.new_status == "partially_filled"
    tracker.mirror_fill_to_cache("ord-partial", 40.0, "partially_filled")
    await _seed(
        tracker,
        order_id="ord-today",
        broker_order_id="0103",
        submitted_date="20260529",
        ordered_qty=100.0,
    )
    await tracker.record_fill("ord-today", 30.0, 1000.0)
    tracker.mirror_fill_to_cache("ord-today", 30.0, "partially_filled")

    assert sorted(_open_ids(tracker)) == ["ord-open", "ord-partial", "ord-today"]

    count = await tracker.expire_stale("acct-A", before_date="20260529")

    assert count == 2
    assert (await tracker.get("ord-open")).status == "expired"
    assert (await tracker.get("ord-partial")).status == "expired"
    assert _open_ids(tracker) == ["ord-today"]
    recs = tracker.get_open_orders_for_bot_sync("acct-A", "bot-1")
    assert len(recs) == 1
    assert recs[0].order_id == "ord-today"
    assert recs[0].recorded_filled_qty == 30.0


async def test_sync_cache_account_bot_scope(tracker):
    """(account_id, bot_id) 스코프 — 타 account/bot 누출 없음."""
    await _seed(tracker, order_id="a1", account_id="acct-A", broker_order_id="0001")
    await _seed(tracker, order_id="b1", account_id="acct-B", broker_order_id="0002")
    # 타-봇 주문(다른 bot_id) 직접 open.
    await tracker.open(
        order_id="other-bot",
        account_id="acct-A",
        bot_id="bot-2",
        strategy_id="s",
        broker_order_id="0003",
        symbol="005930",
        side="buy",
        order_type="market",
        ordered_qty=10.0,
        submitted_date="20260529",
    )
    assert _open_ids(tracker, "acct-A", "bot-1") == ["a1"]
    assert _open_ids(tracker, "acct-B", "bot-1") == ["b1"]
    assert _open_ids(tracker, "acct-A", "bot-2") == ["other-bot"]


async def test_to_open_order_dict_schema(tracker):
    """통일 OpenOrder dict 스키마 + remaining_qty."""
    await _seed(tracker, ordered_qty=100.0)
    await tracker.record_fill("ord-1", 30.0, 1000.0)
    tracker.mirror_fill_to_cache("ord-1", 30.0, "partially_filled")
    recs = tracker.get_open_orders_for_bot_sync("acct-A", "bot-1")
    d = recs[0].to_open_order_dict()
    assert set(d.keys()) == {
        "order_id",
        "symbol",
        "side",
        "ordered_qty",
        "recorded_filled_qty",
        "remaining_qty",
        "status",
        "submitted_at",
        "order_type",
        "stop_price",
        "submitted_date",
    }
    assert "amount" not in d
    assert d["ordered_qty"] == 100.0
    assert d["recorded_filled_qty"] == 30.0
    assert d["remaining_qty"] == 70.0


async def test_warm_open_cache_from_db(db):
    """initialize() 가 DB 의 open/partially_filled 를 캐시에 warm."""
    # 1st tracker 로 DB 에 주문 seed + 부분 체결.
    t1 = OrderTracker(db)
    await t1.initialize()
    await _seed(t1, order_id="ord-open", broker_order_id="0001")
    await _seed(t1, order_id="ord-part", broker_order_id="0002")
    await t1.record_fill("ord-part", 40.0, 1000.0)
    t1.mirror_fill_to_cache("ord-part", 40.0, "partially_filled")
    await _seed(t1, order_id="ord-done", broker_order_id="0003")
    await t1.record_fill("ord-done", 100.0, 1000.0)  # filled (DB)
    t1.mirror_fill_to_cache("ord-done", 100.0, "filled")

    # 새 tracker 가 동일 DB 로 warm — terminal(filled) 제외, open/partial 만.
    t2 = OrderTracker(db)
    await t2.initialize()
    ids = sorted(_open_ids(t2))
    assert ids == ["ord-open", "ord-part"]


# ── 종결 유지·시계·늦은 체결 감시 (#2705) ─────────────


async def _terminal_row(db, order_id="ord-1"):
    row = await db.fetch_one(
        """SELECT status, recorded_filled_qty, avg_fill_price, terminal_at,
                  last_polled_at
             FROM order_tracker WHERE order_id = ?""",
        (order_id,),
    )
    return dict(row)


@pytest.mark.parametrize("status", ["cancelled", "rejected", "failed", "expired"])
async def test_record_fill_keeps_terminal_status_and_time(db, tracker, status, caplog):
    await _seed(tracker, ordered_qty=10.0)
    if status == "expired":
        await tracker.expire_stale("acct-A", "20260530")
    else:
        await tracker.mark_terminal("ord-1", status)
    await db.execute(
        "UPDATE order_tracker SET terminal_at = ? WHERE order_id = ?",
        ("2000-01-01 00:00:00", "ord-1"),
    )
    caplog.set_level("WARNING", logger="ante.trade.order_tracker")
    caplog.clear()
    result = await tracker.record_fill("ord-1", 10.0, 1234.0)
    assert (result.delta, result.confirmed_cumulative, result.new_status) == (
        10.0,
        10.0,
        status,
    )
    row = await _terminal_row(db)
    assert row["status"] == status
    assert row["terminal_at"] == "2000-01-01 00:00:00"
    assert (row["recorded_filled_qty"], row["avg_fill_price"]) == (10.0, 1234.0)
    assert row["last_polled_at"] is not None
    assert [r.levelname for r in caplog.records] == ["WARNING"]


async def test_record_fill_on_filled_row_keeps_terminal_at(db, tracker):
    await _seed(tracker, ordered_qty=10.0)
    await tracker.record_fill("ord-1", 3.0, 1000.0)
    await tracker.mark_terminal("ord-1", "filled")
    await db.execute(
        "UPDATE order_tracker SET terminal_at = ? WHERE order_id = ?",
        ("2000-01-01 00:00:00", "ord-1"),
    )
    result = await tracker.record_fill("ord-1", 5.0, 1000.0)
    assert (result.delta, result.new_status) == (2.0, "filled")
    row = await _terminal_row(db)
    assert (row["status"], row["terminal_at"]) == ("filled", "2000-01-01 00:00:00")


_FIXED = datetime(2026, 5, 29, 15, 30, 5, tzinfo=UTC)


@pytest.mark.parametrize("manual_clock", [_FIXED], indirect=True)
async def test_tracker_times_come_from_clock(db, tracker, manual_clock):
    """``terminal_at``·``last_polled_at`` 은 시계의 UTC 값이다(형식 불변)."""
    await _seed(tracker, order_id="ord-1", broker_order_id="0001")
    await _seed(tracker, order_id="ord-2", broker_order_id="0002")
    await _seed(tracker, order_id="ord-3", broker_order_id="0003", ordered_qty=5.0)
    await tracker.mark_terminal("ord-1", "cancelled")
    await tracker.expire_stale("acct-A", "20260530")
    await tracker.record_fill("ord-3", 5.0, 1000.0)
    rows = {oid: await _terminal_row(db, oid) for oid in ("ord-1", "ord-2", "ord-3")}
    assert {oid: r["terminal_at"] for oid, r in rows.items()} == {
        "ord-1": "2026-05-29 15:30:05",
        "ord-2": "2026-05-29 15:30:05",
        "ord-3": "2026-05-29 15:30:05",
    }
    assert rows["ord-3"]["last_polled_at"] == "2026-05-29 15:30:05"


async def test_late_fill_watch_selects_cancelled_and_expired_with_capacity(db, tracker):
    await _seed(tracker, order_id="c", broker_order_id="0001", ordered_qty=10.0)
    await _seed(tracker, order_id="c-full", broker_order_id="0002", ordered_qty=10.0)
    await _seed(tracker, order_id="r", broker_order_id="0003")
    await _seed(tracker, order_id="f", broker_order_id="0004")
    await _seed(
        tracker, order_id="o", broker_order_id="0005", submitted_date="20260530"
    )
    await _seed(tracker, order_id="p", broker_order_id="0006", ordered_qty=10.0)
    await _seed(
        tracker, order_id="e", broker_order_id="0007", submitted_date="20260528"
    )
    await _seed(tracker, order_id="old", broker_order_id="0008")
    await tracker.record_fill("c-full", 4.0, 1000.0)
    await tracker.mark_terminal("c-full", "cancelled")
    await tracker.record_fill("c-full", 10.0, 1000.0)
    for oid in ("c", "old"):
        await tracker.mark_terminal(oid, "cancelled")
    await tracker.mark_terminal("r", "rejected")
    await tracker.mark_terminal("f", "failed")
    await tracker.record_fill("p", 4.0, 1000.0)
    await tracker.expire_stale("acct-A", "20260529")
    await db.execute(
        "UPDATE order_tracker SET terminal_at = ? WHERE order_id = ?",
        ("2026-05-28 14:59:59", "old"),
    )
    await db.execute(
        "UPDATE order_tracker SET terminal_at = ? WHERE terminal_at IS NOT NULL "
        "AND order_id <> ?",
        ("2026-05-28 15:00:00", "old"),
    )
    watch = await tracker.get_late_fill_watch("acct-A", "2026-05-28 15:00:00")
    assert sorted(r.order_id for r in watch) == ["c", "e"]
    assert await tracker.get_late_fill_watch("acct-B", "2026-05-28 15:00:00") == []
    later = await tracker.get_late_fill_watch("acct-A", "2026-05-28 15:00:01")
    assert later == []
