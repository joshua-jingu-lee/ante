"""체결 반영 통합·회귀 테스트 (#1946 / #1945 직격).

- 재기동 카치업 + barrier: fill 복구 → position reconcile 순서로 reconciler
  무오분류("외부 매수" 미발생).
- #1945 paper 시나리오: 폴로 체결 복구 → positions 정확 → 반복 buy/외부매수
  오분류/반복 sell 미발생.
- EOD 만료.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ante.bot.reconcile_scheduler import ReconcileScheduler
from ante.broker import fill_scheduler as fill_scheduler_module
from ante.broker.fill_scheduler import FillReconcileScheduler, business_date_kst
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    OrderFilledEvent,
    OrderSubmittedEvent,
    PositionMismatchEvent,
)
from ante.trade.fill_applier import FillApplier
from ante.trade.order_tracker import OrderTracker
from ante.trade.performance import PerformanceTracker
from ante.trade.position import PositionHistory
from ante.trade.reconciler import PositionReconciler
from ante.trade.recorder import TradeRecorder
from ante.trade.service import TradeService
from tests.unit._fill_reports import apply_fill

ACCT = "acct-paper"
BOT = "bot-1"
STRAT = "strat-1"
SYMBOL = "005930"
# 실행 시각과 무관하게 같은 기준 시각에서 날짜를 만든다(#2669). 모든 테스트가
# 이 시각의 manual_clock 위에서 돈다(운영 코드의 business_date_kst()도 이 시각).
_AT = datetime(2026, 1, 2, 3, 0, 0, tzinfo=UTC)
DATE = business_date_kst(_AT)

pytestmark = pytest.mark.parametrize("manual_clock", [_AT], indirect=True)


@pytest.fixture(autouse=True)
def _fixed_clock(manual_clock):
    """모듈의 모든 테스트를 ``_AT`` 고정 시계 위에서 돌린다."""
    return manual_clock


class FakeBroker:
    history_proofs = None

    def __init__(self, history=None, positions=None) -> None:
        self._history = history or []
        self._positions = positions or []
        self.history_calls = 0

    async def get_order_history(self, from_date=None, to_date=None):
        self.history_calls += 1
        return list(self._history)

    async def get_account_positions(self):
        return list(self._positions)


@pytest.fixture(autouse=True)
def _fast_catch_up_backoff(monkeypatch):
    """카치업 backoff 를 0 으로 줄여 폴-실패 재시도 통합 테스트를 빠르게 한다."""
    monkeypatch.setattr(fill_scheduler_module, "CATCH_UP_BACKOFF_BASE", 0.0)


@pytest.fixture
async def db(tmp_path):
    db = Database(str(tmp_path / "integ.db"))
    await db.connect()
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture
def eventbus():
    return EventBus()


@pytest.fixture
async def stack(db, eventbus):
    """OrderTracker + FillApplier + TradeRecorder + reconciler 전체 스택."""
    ph = PositionHistory(db)
    await ph.initialize()
    rec = TradeRecorder(db, ph)
    await rec.initialize()
    rec.subscribe(eventbus)
    perf = PerformanceTracker(db)
    service = TradeService(rec, ph, perf)
    tracker = OrderTracker(db)
    await tracker.initialize()
    applier = FillApplier(
        db=db, order_tracker=tracker, position_history=ph, eventbus=eventbus
    )
    reconciler = PositionReconciler(trade_service=service, eventbus=eventbus)
    # #2351: order_tracker 주입 reconciler — sell-side self-check 통합 검증용
    # (운영 배선과 동형: main.py 의 두 배선 경로는 항상 OrderTracker 를 주입한다).
    reconciler_with_tracker = PositionReconciler(
        trade_service=service, eventbus=eventbus, order_tracker=tracker
    )
    return {
        "ph": ph,
        "tracker": tracker,
        "applier": applier,
        "reconciler": reconciler,
        "reconciler_with_tracker": reconciler_with_tracker,
        "service": service,
    }


async def _submit(eventbus, tracker, *, order_id, broker_order_id, qty, side="buy"):
    """OrderSubmittedEvent 발행 경로를 흉내내 tracker seed."""
    await tracker.open(
        order_id=order_id,
        account_id=ACCT,
        bot_id=BOT,
        strategy_id=STRAT,
        broker_order_id=broker_order_id,
        symbol=SYMBOL,
        side=side,
        order_type="market",
        ordered_qty=qty,
        submitted_date=DATE,
    )


def _hist(broker_order_id, cumulative, price, side="buy"):
    return {
        "order_id": broker_order_id,
        "symbol": SYMBOL,
        "side": side,
        "quantity": cumulative,
        "filled_quantity": cumulative,
        "price": price,
        "status": "filled",
        "timestamp": DATE,
    }


# ── barrier: fill 복구 선행 → reconciler 무오분류 ─────


async def test_barrier_fill_before_reconcile_no_misclassification(stack, eventbus):
    """fill 복구가 position reconcile 보다 선행하면, reconciler 가 ante 체결을
    "외부 매수" 로 오분류하지 않는다.

    시나리오: paper 주문 100주 제출 → 다운타임 중 체결 →
    재기동 카치업이 먼저 100주 복구 → 이후 reconcile 은 내부=브로커=100 →
    불일치 없음(PositionMismatchEvent 미발행).
    """
    mismatches: list[PositionMismatchEvent] = []

    async def _mh(e):
        if isinstance(e, PositionMismatchEvent):
            mismatches.append(e)

    eventbus.subscribe(PositionMismatchEvent, _mh)

    await _submit(
        eventbus, stack["tracker"], order_id="ord-1", broker_order_id="0001", qty=100.0
    )

    broker = FakeBroker(
        history=[_hist("0001", 100.0, 70000.0)],
        positions=[{"symbol": SYMBOL, "quantity": 100.0, "avg_price": 70000.0}],
    )

    # 1) 기동 카치업 (barrier — reconcile 보다 먼저 await).
    fill_sched = FillReconcileScheduler(
        broker=broker,  # type: ignore[arg-type]
        order_tracker=stack["tracker"],
        fill_applier=stack["applier"],
        account_id=ACCT,
    )
    result = await fill_sched.catch_up_once()
    assert result.succeeded is True
    assert result.applied == 1

    pos = await stack["ph"].get_current(BOT, SYMBOL, account_id=ACCT)
    assert pos["quantity"] == 100.0

    # 2) 이제 reconcile — 내부=100=브로커 → 불일치 없음.
    corrections = await stack["reconciler"].reconcile(
        bot_id=BOT,
        broker_positions=await broker.get_account_positions(),
        account_id=ACCT,
    )
    assert corrections == []
    assert mismatches == []  # "외부 매수" 오분류 미발생.


async def test_without_barrier_reconcile_would_misclassify(stack, eventbus):
    """대조군: fill 복구 전에 reconcile 하면 "외부 매수" 로 오분류한다.

    barrier 의 필요성을 명시적으로 락한다 (#1945 근본 원인 재현).
    """
    mismatches: list[PositionMismatchEvent] = []

    async def _mh(e):
        if isinstance(e, PositionMismatchEvent):
            mismatches.append(e)

    eventbus.subscribe(PositionMismatchEvent, _mh)

    await _submit(
        eventbus, stack["tracker"], order_id="ord-1", broker_order_id="0001", qty=100.0
    )

    broker = FakeBroker(
        positions=[{"symbol": SYMBOL, "quantity": 100.0, "avg_price": 70000.0}],
    )
    # fill 복구 없이 곧장 reconcile → 내부=0, 브로커=100 → 외부 매수.
    corrections = await stack["reconciler"].reconcile(
        bot_id=BOT,
        broker_positions=await broker.get_account_positions(),
        account_id=ACCT,
    )
    assert len(corrections) == 1
    assert len(mismatches) == 1
    assert mismatches[0].reason == "외부 매수"


# ── Finding 1: catch_up 실패 → reconcile external-buy 미실행 (barrier 유지) ──


async def test_catch_up_failure_skips_reconcile_external_buy(stack, eventbus):
    """startup 카치업이 get_order_history 실패면, reconcile external-buy 보정이
    실행되지 않는다 (barrier 유지, #1946 Finding 1).

    시나리오: ante 가 100주 주문(추적 seed) → 다운타임 중 체결 → 재기동.
    startup 폴이 CB/rate/network 로 실패(succeeded=False) → 미복구 체결이 남아
    internal=0 인데 broker=100. 이때 external-buy 분류를 진행하면 "외부 매수" 로
    오분류된다. skip_external_buy 로 그 보정·이벤트가 억제돼야 한다.
    """
    mismatches: list[PositionMismatchEvent] = []
    corrections_events: list = []

    async def _mh(e):
        if isinstance(e, PositionMismatchEvent):
            mismatches.append(e)

    eventbus.subscribe(PositionMismatchEvent, _mh)

    await _submit(
        eventbus, stack["tracker"], order_id="ord-1", broker_order_id="0001", qty=100.0
    )

    class BoomBroker:
        """폴은 실패, 잔고는 미복구 체결 100주 노출."""

        history_proofs = None

        async def get_order_history(self, from_date=None, to_date=None):
            raise RuntimeError("circuit open")

        async def get_account_positions(self):
            return [{"symbol": SYMBOL, "quantity": 100.0, "avg_price": 70000.0}]

    broker = BoomBroker()

    # 1) 기동 카치업 — 폴 실패 → succeeded=False.
    fill_sched = FillReconcileScheduler(
        broker=broker,  # type: ignore[arg-type]
        order_tracker=stack["tracker"],
        fill_applier=stack["applier"],
        account_id=ACCT,
    )
    result = await fill_sched.catch_up_once()
    assert result.succeeded is False  # 폴 미성공 — barrier 가 external-buy 연기.

    # internal 포지션은 미복구 상태(0).
    pos = await stack["ph"].get_current(BOT, SYMBOL, account_id=ACCT)
    assert pos["quantity"] == 0.0

    # 2) barrier: catch_up 미성공이므로 reconcile 은 external-buy 분류를 건너뛴다.
    corrections = await stack["reconciler"].reconcile(
        bot_id=BOT,
        broker_positions=await broker.get_account_positions(),
        account_id=ACCT,
        skip_external_buy=True,
    )
    corrections_events.extend(corrections)
    # external-buy 보정·오분류 미발생 (barrier 유지).
    assert corrections == []
    assert mismatches == []


async def test_catch_up_failure_then_recovery_reconcile_normal(stack, eventbus):
    """대조: skip 은 external-buy 만. 폴 복구 후(또는 skip=False) 정상 처리.

    같은 미복구 상태라도 skip_external_buy=False 면 "외부 매수" 분류가 진행된다
    (barrier 해제 후 정상 동작 — 영구 억제가 아님을 락).
    """
    mismatches: list[PositionMismatchEvent] = []

    async def _mh(e):
        if isinstance(e, PositionMismatchEvent):
            mismatches.append(e)

    eventbus.subscribe(PositionMismatchEvent, _mh)

    await _submit(
        eventbus, stack["tracker"], order_id="ord-1", broker_order_id="0001", qty=100.0
    )
    broker = FakeBroker(
        positions=[{"symbol": SYMBOL, "quantity": 100.0, "avg_price": 70000.0}],
    )
    # skip 해제 → external-buy 정상 분류 (barrier 만 1회 억제, 이후 정상).
    corrections = await stack["reconciler"].reconcile(
        bot_id=BOT,
        broker_positions=await broker.get_account_positions(),
        account_id=ACCT,
        skip_external_buy=False,
    )
    assert len(corrections) == 1
    assert len(mismatches) == 1
    assert mismatches[0].reason == "외부 매수"


async def test_reconcile_scheduler_initial_skip_then_periodic_normal(stack, eventbus):
    """ReconcileScheduler(skip_initial_external_buy=True): 기동 1회만 external-buy
    억제, 이후 주기 대사는 정상 처리 (#1946 Finding 1 barrier 수명).
    """
    from unittest.mock import MagicMock

    mismatches: list[PositionMismatchEvent] = []

    async def _mh(e):
        if isinstance(e, PositionMismatchEvent):
            mismatches.append(e)

    eventbus.subscribe(PositionMismatchEvent, _mh)

    await _submit(
        eventbus, stack["tracker"], order_id="ord-1", broker_order_id="0001", qty=100.0
    )
    broker = FakeBroker(
        positions=[{"symbol": SYMBOL, "quantity": 100.0, "avg_price": 70000.0}],
    )
    bot_manager = MagicMock()
    bot_manager.list_bots = MagicMock(
        return_value=[{"bot_id": BOT, "status": "running", "account_id": ACCT}]
    )

    sched = ReconcileScheduler(
        reconciler=stack["reconciler"],
        broker=broker,  # type: ignore[arg-type]
        bot_manager=bot_manager,
        eventbus=eventbus,
        broker_account_id=ACCT,
        interval_seconds=1800,
        skip_initial_external_buy=True,
    )

    # 기동 즉시 대사 (run_once with skip) — external-buy 억제.
    initial = await sched.run_once(skip_external_buy=True)
    assert initial == []
    assert mismatches == []  # barrier — 기동엔 external-buy 분류 안 함.

    # 이후 주기 대사 (skip 없음) — 정상 external-buy 분류.
    periodic = await sched.run_once()
    assert len(periodic) == 1
    assert len(mismatches) == 1
    assert mismatches[0].reason == "외부 매수"


# ── 같은 누적의 두 번 관측 → 포지션 1회만 ──────────────


async def test_applied_cumulative_and_poll_position_applied_once(stack, eventbus):
    """submit → 이미 반영된 누적을 폴이 다시 관측 → 포지션 1회만."""
    filled: list[OrderFilledEvent] = []

    async def _fh(e):
        if isinstance(e, OrderFilledEvent):
            filled.append(e)

    eventbus.subscribe(OrderFilledEvent, _fh)

    await _submit(
        eventbus, stack["tracker"], order_id="ord-1", broker_order_id="0001", qty=50.0
    )

    # 누적 50 반영.
    await apply_fill(
        stack["applier"],
        account_id=ACCT,
        broker_order_id="0001",
        observed_cumulative=50.0,
        avg_price=70000.0,
        submitted_date=DATE,
    )
    # 폴: 같은 누적 50 관측.
    broker = FakeBroker(history=[_hist("0001", 50.0, 70000.0)])
    fill_sched = FillReconcileScheduler(
        broker=broker,  # type: ignore[arg-type]
        order_tracker=stack["tracker"],
        fill_applier=stack["applier"],
        account_id=ACCT,
    )
    await fill_sched.catch_up_once()

    pos = await stack["ph"].get_current(BOT, SYMBOL, account_id=ACCT)
    assert pos["quantity"] == 50.0  # 100 이면 이중계상 회귀.
    assert len(filled) == 1


# ── #1945 회귀: paper 폴 체결 복구 → positions 정확 ──


async def test_1945_regression_paper_poll_recovery(stack, eventbus):
    """#1945 직격: paper 계좌에서 폴로 체결을 복구하면,
    positions 가 정확해지고 반복 buy/외부매수 오분류/반복 sell 연쇄가 발생하지
    않는다.

    1) buy 100 제출 → 폴 복구 → positions=100, 외부매수 오분류 없음.
    2) 같은 종목 보유가 인지되므로 전략은 (포지션 0 으로 오인한) 반복 buy 를
       하지 않는다 (positions=100 노출).
    3) sell 100 제출 → 폴 복구 → positions=0, 정확.
    """
    mismatches: list[PositionMismatchEvent] = []

    async def _mh(e):
        if isinstance(e, PositionMismatchEvent):
            mismatches.append(e)

    eventbus.subscribe(PositionMismatchEvent, _mh)

    # 1) buy 100 복구.
    await _submit(
        eventbus,
        stack["tracker"],
        order_id="ord-buy",
        broker_order_id="0001",
        qty=100.0,
        side="buy",
    )
    broker = FakeBroker(
        history=[_hist("0001", 100.0, 70000.0, side="buy")],
        positions=[{"symbol": SYMBOL, "quantity": 100.0, "avg_price": 70000.0}],
    )
    fill_sched = FillReconcileScheduler(
        broker=broker,  # type: ignore[arg-type]
        order_tracker=stack["tracker"],
        fill_applier=stack["applier"],
        account_id=ACCT,
    )
    await fill_sched.catch_up_once()

    pos = await stack["ph"].get_current(BOT, SYMBOL, account_id=ACCT)
    assert pos["quantity"] == 100.0  # positions 정확 — 0 고정(원인) 아님.

    # reconcile 도 무오분류.
    await stack["reconciler"].reconcile(
        bot_id=BOT,
        broker_positions=await broker.get_account_positions(),
        account_id=ACCT,
    )
    assert mismatches == []  # 외부매수 오분류 미발생.

    # 전략이 보는 포지션 = 100 (반복 buy 의 전제인 "0 보유 오인" 제거).
    snapshots = await stack["ph"].get_positions(BOT, account_id=ACCT)
    assert any(s.symbol == SYMBOL and s.quantity == 100.0 for s in snapshots)

    # 2) sell 100 복구 → positions=0.
    await _submit(
        eventbus,
        stack["tracker"],
        order_id="ord-sell",
        broker_order_id="0002",
        qty=100.0,
        side="sell",
    )
    broker._history = [_hist("0002", 100.0, 71000.0, side="sell")]
    broker._positions = []
    await fill_sched.catch_up_once()

    pos2 = await stack["ph"].get_current(BOT, SYMBOL, account_id=ACCT)
    assert pos2["quantity"] == 0.0  # 정확히 청산.


# ── #2351: sell-side self detect-only → ccld 단일 차감(이중 차감 없음) ──


async def test_2351_self_sell_detect_only_then_ccld_single_decrement(stack, eventbus):
    """#2351 통합: 모의 ccld 지연창의 self 매도가 reconciler 에서 detect-only 로
    분류(보정 skip)된 뒤, ccld 가 그 매도를 적용해도 **이중 차감 없이** FillApplier
    경로로 **정확히 1회만** 차감된다.

    시나리오:
    1) buy 100 복구 → positions=100(내부=브로커 일치).
    2) ante 가 sell 100 self 제출(추적 seed) → 잔고는 즉시 0 으로 감소하나 ccld 는
       당일 0건(모의 지연) → 내부 매도 미반영(positions 여전히 100).
    3) reconcile(order_tracker 주입): deficit 100 == sell capacity 100 → self_submitted
       detect-only. correct_position(force-write down) 미호출 → positions 100 유지.
    4) ccld 가 sell 100 을 반환 → FillApplier 가 매도 1회 적용 → positions=0.
       reconciler 가 force-write 하지 않았으므로 이중 차감(음수/0 중복)이 없다.
    """
    mismatches: list[PositionMismatchEvent] = []
    fills: list[OrderFilledEvent] = []

    async def _mh(e):
        if isinstance(e, PositionMismatchEvent):
            mismatches.append(e)

    async def _fh(e):
        if isinstance(e, OrderFilledEvent):
            fills.append(e)

    eventbus.subscribe(PositionMismatchEvent, _mh)
    eventbus.subscribe(OrderFilledEvent, _fh)

    # 1) buy 100 복구 → positions=100.
    await _submit(
        eventbus,
        stack["tracker"],
        order_id="ord-buy",
        broker_order_id="0001",
        qty=100.0,
    )
    broker = FakeBroker(
        history=[_hist("0001", 100.0, 70000.0, side="buy")],
        positions=[{"symbol": SYMBOL, "quantity": 100.0, "avg_price": 70000.0}],
    )
    fill_sched = FillReconcileScheduler(
        broker=broker,  # type: ignore[arg-type]
        order_tracker=stack["tracker"],
        fill_applier=stack["applier"],
        account_id=ACCT,
    )
    await fill_sched.catch_up_once()
    assert (await stack["ph"].get_current(BOT, SYMBOL, account_id=ACCT))[
        "quantity"
    ] == 100.0

    # 2) ante sell 100 self 제출(추적 seed). 잔고는 즉시 0, ccld 는 당일 0건.
    await _submit(
        eventbus,
        stack["tracker"],
        order_id="ord-sell",
        broker_order_id="0002",
        qty=100.0,
        side="sell",
    )
    broker._history = []  # 모의 ccld 당일 0건(매도 미반영).
    broker._positions = []  # 잔고는 매도 즉시 반영 → 0.

    # 3) reconcile(order_tracker 주입): deficit 100 <= sell capacity 100 → self
    #    detect-only. force-write down 미발생 → positions 100 유지.
    corrections = await stack["reconciler_with_tracker"].reconcile(
        bot_id=BOT,
        broker_positions=await broker.get_account_positions(),
        account_id=ACCT,
    )
    assert corrections == []  # 보정 skip(외부 청산 force-write 아님).
    assert len(mismatches) == 1
    assert mismatches[0].reason == "ante 미반영 체결"
    # 내부 포지션은 reconciler 가 손대지 않아 100 유지(복구는 ccld 백스톱 위임).
    assert (await stack["ph"].get_current(BOT, SYMBOL, account_id=ACCT))[
        "quantity"
    ] == 100.0

    # 4) ccld 가 sell 100 을 반환 → FillApplier 가 매도를 1회 적용 → positions=0.
    broker._history = [_hist("0002", 100.0, 71000.0, side="sell")]
    await fill_sched.catch_up_once()

    pos = await stack["ph"].get_current(BOT, SYMBOL, account_id=ACCT)
    assert pos["quantity"] == 0.0  # 정확히 1회 차감 — 이중 차감 없음(음수/잔류 없음).
    # 매도 체결 이벤트는 ccld 경로로 정확히 1회 발행(sell delta=100).
    sell_fills = [f for f in fills if f.order_id == "ord-sell"]
    assert len(sell_fills) == 1
    assert sell_fills[0].quantity == 100.0


# ── EOD 만료 ─────────────────────────────────────────


async def test_eod_expiry_terminal(stack):
    """EOD 경과한 open 주문 → expired (무한 폴 방지)."""
    tracker = stack["tracker"]
    await tracker.open(
        order_id="ord-stale",
        account_id=ACCT,
        bot_id=BOT,
        strategy_id=STRAT,
        broker_order_id="0001",
        symbol=SYMBOL,
        side="buy",
        order_type="market",
        ordered_qty=10.0,
        submitted_date="20260101",
    )
    count = await tracker.expire_stale(ACCT, before_date=DATE)
    assert count == 1
    assert (await tracker.get("ord-stale")).status == "expired"
    # 만료 후 open 목록에서 빠져 폴 대상이 아니다.
    assert await tracker.get_open_orders(ACCT) == []


async def test_scheduler_poll_first_then_expires_stale_no_more_poll(
    stack, manual_clock
):
    """poll-first: 폴 사이클이 EOD 지난 open 을 **폴(복구 시도) 후** expire 해,
    그 다음 사이클부턴 get_order_history 를 호출하지 않는다 (무한 폴 방지하되
    복구 우선). 메타리뷰: expire 를 폴 앞에 두면 다운타임 체결분 복구 실패 회귀.
    """
    tracker = stack["tracker"]
    await tracker.open(
        order_id="ord-stale",
        account_id=ACCT,
        bot_id=BOT,
        strategy_id=STRAT,
        broker_order_id="0001",
        symbol=SYMBOL,
        side="buy",
        order_type="market",
        ordered_qty=10.0,
        submitted_date="20200101",  # EOD 한참 경과.
    )
    broker = FakeBroker(history=[])  # 체결 없음 → genuinely-dead.

    sched = FillReconcileScheduler(
        broker=broker,  # type: ignore[arg-type]
        order_tracker=tracker,
        fill_applier=stack["applier"],
        account_id=ACCT,
    )
    # 폴 사이클 1회 — 만료 전 open 을 먼저 폴(복구 시도) → 1콜, 체결 없으니 0건,
    # 그 후 genuinely-dead open 을 expired 로 종료.
    result = await sched.catch_up_once()
    assert result.succeeded is True
    assert result.applied == 0
    assert broker.history_calls == 1  # poll-first — 복구 시도가 먼저.
    assert (await tracker.get("ord-stale")).status == "expired"

    # 다음 사이클: open 은 비었지만 오늘 만료된 행은 늦은 체결 감시 대상이다(#2705).
    await sched.catch_up_once()
    assert broker.history_calls == 2

    # 감시 창(종결 날짜가 오늘·어제)이 지나면 더는 폴 안 됨 (무한 폴 없음).
    manual_clock.advance(86400)
    await sched.catch_up_once()
    asked = broker.history_calls
    manual_clock.advance(86400)
    await sched.catch_up_once()
    await sched.catch_up_once()
    assert broker.history_calls == asked == 3


async def test_prior_day_downtime_fill_recovered_before_expire_no_misclass(
    stack, eventbus
):
    """#1946 메타리뷰 직격 (I1·I2·I3·I7·I8): 전일 open 이 다운타임 중 체결됐을 때,
    catch_up 이 expire **전** poll 로 복구하고 reconcile external-buy 오분류가
    없어야 한다.

    회귀 시나리오 (attempt-2 가 expire→poll 순으로 깨뜨린 케이스):
    - 전일(submitted_date < today) open 100주 + 같은 영업일 history 체결 100주.
    - 메타리뷰 이전 결함: expire 가 폴 앞이라 전일 open 이 먼저 expired → 폴 0콜
      → applied=0, succeeded=True → barrier 가 external-buy 차단을 안 해 미복구
      체결(internal=0, broker=100)을 "외부 매수" 로 오분류.
    - poll-first: 만료 전 open 을 폴해 100주 복구(succeeded=True, applied>0) →
      internal=broker=100 → reconcile 무오분류.
    """
    mismatches: list[PositionMismatchEvent] = []

    async def _mh(e):
        if isinstance(e, PositionMismatchEvent):
            mismatches.append(e)

    eventbus.subscribe(PositionMismatchEvent, _mh)

    # 전일 영업일(어제 KST) — DATE 보다 엄격히 과거.
    yesterday = business_date_kst(_AT - timedelta(days=1))
    assert yesterday < DATE

    tracker = stack["tracker"]
    await tracker.open(
        order_id="ord-prior",
        account_id=ACCT,
        bot_id=BOT,
        strategy_id=STRAT,
        broker_order_id="0001",
        symbol=SYMBOL,
        side="buy",
        order_type="market",
        ordered_qty=100.0,
        submitted_date=yesterday,
    )
    # 다운타임 중 체결 — history 는 전일 주문일자(ord_dt)로 100주 체결을 보고.
    hist = _hist("0001", 100.0, 70000.0)
    hist["timestamp"] = yesterday
    broker = FakeBroker(
        history=[hist],
        positions=[{"symbol": SYMBOL, "quantity": 100.0, "avg_price": 70000.0}],
    )

    fill_sched = FillReconcileScheduler(
        broker=broker,  # type: ignore[arg-type]
        order_tracker=tracker,
        fill_applier=stack["applier"],
        account_id=ACCT,
    )
    # 1) 기동 카치업 — expire **전** poll 로 전일 체결 복구.
    result = await fill_sched.catch_up_once()
    assert result.succeeded is True
    assert result.applied == 1  # "expire 로 0콜" 이 아니라 실제 복구 (I3).
    assert broker.history_calls == 1

    # 복구로 주문이 filled 전이 → expire 대상에서 자동 제외 (I2). external 아님.
    assert (await tracker.get("ord-prior")).status == "filled"
    pos = await stack["ph"].get_current(BOT, SYMBOL, account_id=ACCT)
    assert pos["quantity"] == 100.0

    # 2) barrier: catch_up succeeded=True 이고 internal=broker=100 → 무오분류.
    corrections = await stack["reconciler"].reconcile(
        bot_id=BOT,
        broker_positions=await broker.get_account_positions(),
        account_id=ACCT,
    )
    assert corrections == []
    assert mismatches == []  # 전일 다운타임 체결을 "외부 매수" 로 오분류하지 않음.


async def test_prior_day_open_no_fill_expires_after_poll(stack):
    """대조 (I2 경계): 전일 open 인데 다운타임 체결이 **없으면** poll 후
    genuinely-dead 로 expire 된다 (복구할 게 없는 진짜 미체결만 만료).
    """
    yesterday = business_date_kst(_AT - timedelta(days=1))
    tracker = stack["tracker"]
    await tracker.open(
        order_id="ord-prior-dead",
        account_id=ACCT,
        bot_id=BOT,
        strategy_id=STRAT,
        broker_order_id="0009",
        symbol=SYMBOL,
        side="buy",
        order_type="market",
        ordered_qty=100.0,
        submitted_date=yesterday,
    )
    broker = FakeBroker(history=[])  # 체결 없음.
    fill_sched = FillReconcileScheduler(
        broker=broker,  # type: ignore[arg-type]
        order_tracker=tracker,
        fill_applier=stack["applier"],
        account_id=ACCT,
    )
    result = await fill_sched.catch_up_once()
    assert result.succeeded is True
    assert result.applied == 0
    assert broker.history_calls == 1  # poll-first: 복구 시도가 먼저.
    # 복구할 체결이 없는 genuinely-dead open → expired.
    assert (await tracker.get("ord-prior-dead")).status == "expired"
    pos = await stack["ph"].get_current(BOT, SYMBOL, account_id=ACCT)
    assert pos["quantity"] == 0.0


# ── OrderSubmittedEvent 구독 경로 (main 배선 검증) ───


async def test_submitted_event_seeds_tracker(db, eventbus):
    """OrderSubmittedEvent → OrderTracker.open seed (main._subscribe_order_tracker)."""
    from ante.main import _subscribe_order_tracker

    tracker = OrderTracker(db)
    await tracker.initialize()
    _subscribe_order_tracker(eventbus, tracker)

    await eventbus.publish(
        OrderSubmittedEvent(
            account_id=ACCT,
            order_id="ord-1",
            bot_id=BOT,
            strategy_id=STRAT,
            broker_order_id="0001",
            symbol=SYMBOL,
            side="buy",
            quantity=100.0,
            order_type="market",
        )
    )
    rec = await tracker.get("ord-1")
    assert rec is not None
    assert rec.broker_order_id == "0001"
    assert rec.ordered_qty == 100.0
    assert rec.status == "open"


async def test_terminal_event_marks_tracker(db, eventbus):
    """OrderCancelledEvent → mark_terminal."""
    from ante.eventbus.events import OrderCancelledEvent
    from ante.main import _subscribe_order_tracker

    tracker = OrderTracker(db)
    await tracker.initialize()
    _subscribe_order_tracker(eventbus, tracker)

    await eventbus.publish(
        OrderSubmittedEvent(
            account_id=ACCT,
            order_id="ord-1",
            bot_id=BOT,
            strategy_id=STRAT,
            broker_order_id="0001",
            symbol=SYMBOL,
            side="buy",
            quantity=100.0,
            order_type="market",
        )
    )
    await eventbus.publish(
        OrderCancelledEvent(
            account_id=ACCT,
            order_id="ord-1",
            bot_id=BOT,
            strategy_id=STRAT,
            symbol=SYMBOL,
            side="buy",
            quantity=100.0,
            reason="user cancel",
        )
    )
    assert (await tracker.get("ord-1")).status == "cancelled"
