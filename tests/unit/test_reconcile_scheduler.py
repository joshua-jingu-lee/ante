"""ReconcileScheduler 단위 테스트.

#2118 재설계: scheduler.run_once 는 account 별로 묶어 **봇 귀속 ambiguity(status
무관 봇 count)** 와 **correction 실행 범위(running 봇)** 를 분리한다.
- 1봇-total + running → 기존 reconcile 보정(skip_external_buy 적용).
- 1봇-total + stopped/error → reconcile(dry_run=True) detect-only (lifecycle 범위 보존).
- 2+봇 → detect_account_level (correct_position 미호출).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.bot.reconcile_scheduler import ReconcileScheduler
from ante.trade.order_tracker import Began

# ── Fixtures ─────────────────────────────────────────


@pytest.fixture
def reconciler():
    mock = AsyncMock(asks=MagicMock(return_value=Began()))
    mock.reconcile = AsyncMock(return_value=[])
    mock.detect_account_level = AsyncMock(return_value=[])
    return mock


@pytest.fixture
def broker():
    mock = AsyncMock()
    mock.get_account_positions = AsyncMock(
        return_value=[
            {"symbol": "005930", "quantity": 100, "avg_price": 50000},
        ]
    )
    return mock


@pytest.fixture
def bot_manager():
    """기본 fixture — acc-test 단일봇(running). 1봇-total + running → 보정 경로."""
    mock = MagicMock()
    mock.list_bots = MagicMock(
        return_value=[
            {"bot_id": "bot-1", "status": "running", "account_id": "acc-test"},
        ]
    )
    return mock


@pytest.fixture
def eventbus():
    from ante.eventbus.bus import EventBus

    return EventBus()


@pytest.fixture
def scheduler(reconciler, broker, bot_manager, eventbus):
    return ReconcileScheduler(
        reconciler=reconciler,
        broker=broker,
        bot_manager=bot_manager,
        eventbus=eventbus,
        broker_account_id="acc-test",
        interval_seconds=0.1,  # 빠른 테스트용
    )


# ── run_once 테스트 ──────────────────────────────────


class TestRunOnce:
    async def test_single_running_bot_corrects(self, scheduler, reconciler, broker):
        """1봇-total + running → 기존 reconcile 보정(dry_run=False)."""
        await scheduler.run_once()

        assert reconciler.reconcile.call_count == 1
        call_args = reconciler.reconcile.call_args
        assert call_args.kwargs["bot_id"] == "bot-1"
        assert call_args.kwargs["dry_run"] is False
        reconciler.detect_account_level.assert_not_called()

    async def test_passes_broker_positions(self, scheduler, reconciler, broker):
        """브로커 포지션을 reconciler에 전달한다."""
        await scheduler.run_once()

        call_args = reconciler.reconcile.call_args
        assert call_args.kwargs["broker_positions"] == [
            {"symbol": "005930", "quantity": 100, "avg_price": 50000},
        ]

    async def test_returns_all_corrections(self, scheduler, reconciler):
        """보정 내역을 반환한다 (1봇-running 경로)."""
        reconciler.reconcile.return_value = [
            {"symbol": "005930", "old_quantity": 50, "new_quantity": 100}
        ]

        result = await scheduler.run_once()

        assert len(result) == 1
        assert result[0]["symbol"] == "005930"

    async def test_single_stopped_bot_detect_only(
        self, scheduler, bot_manager, reconciler, broker
    ):
        """1봇-total 이지만 stopped → correction 미실행(dry_run=True).

        #2118 v4: status-agnostic count(=1) 로 ambiguity 는 단일봇이지만,
        correction 실행은 running 봇으로 한정해 stopped/error 단일봇을
        scheduler 가 자동 보정하지 않는다(lifecycle 범위 보존).
        """
        bot_manager.list_bots.return_value = [
            {"bot_id": "bot-1", "status": "stopped", "account_id": "acc-test"},
        ]

        result = await scheduler.run_once()

        # 단일봇이므로 detect_account_level 가 아니라 reconcile(dry_run=True) 경로.
        assert reconciler.reconcile.call_count == 1
        assert reconciler.reconcile.call_args.kwargs["dry_run"] is True
        reconciler.detect_account_level.assert_not_called()
        # dry_run 은 보정 0 → 누적 보정 없음.
        assert result == []
        # 브로커는 봇이 있으므로 조회된다(과거: active 봇 없으면 미조회였음).
        broker.get_account_positions.assert_called_once()

    async def test_multi_bot_detect_only(
        self, scheduler, bot_manager, reconciler, broker
    ):
        """2+봇 → detect_account_level (correct_position 미호출, #2118)."""
        bot_manager.list_bots.return_value = [
            {"bot_id": "bot-1", "status": "running", "account_id": "acc-test"},
            {"bot_id": "bot-2", "status": "running", "account_id": "acc-test"},
        ]

        result = await scheduler.run_once()

        reconciler.reconcile.assert_not_called()
        reconciler.detect_account_level.assert_called_once()
        call = reconciler.detect_account_level.call_args
        assert call.kwargs["account_id"] == "acc-test"
        # detect-only 는 보정 0건.
        assert result == []

    async def test_multi_bot_one_running_still_detect_only(
        self, scheduler, bot_manager, reconciler
    ):
        """2+봇이면 일부만 running 이어도 detect-only (귀속 ambiguous)."""
        bot_manager.list_bots.return_value = [
            {"bot_id": "bot-1", "status": "running", "account_id": "acc-test"},
            {"bot_id": "bot-2", "status": "stopped", "account_id": "acc-test"},
        ]

        await scheduler.run_once()

        reconciler.reconcile.assert_not_called()
        reconciler.detect_account_level.assert_called_once()

    async def test_no_bots_for_account(self, scheduler, bot_manager, broker):
        """계좌에 봇이 없으면 브로커 조회 없이 종료한다."""
        bot_manager.list_bots.return_value = []

        result = await scheduler.run_once()

        assert result == []
        broker.get_account_positions.assert_not_called()

    async def test_broker_failure_returns_empty(self, scheduler, broker, reconciler):
        """브로커 조회 실패 시 빈 리스트를 반환한다."""
        broker.get_account_positions.side_effect = ConnectionError("연결 실패")

        result = await scheduler.run_once()

        assert result == []
        reconciler.reconcile.assert_not_called()
        reconciler.detect_account_level.assert_not_called()

    async def test_single_bot_reconcile_failure_swallowed(self, scheduler, reconciler):
        """단일봇 reconcile 실패가 run_once 를 깨뜨리지 않는다."""
        reconciler.reconcile.side_effect = Exception("bot-1 실패")

        result = await scheduler.run_once()

        assert result == []
        assert reconciler.reconcile.call_count == 1

    async def test_detect_account_level_failure_swallowed(
        self, scheduler, bot_manager, reconciler
    ):
        """2+봇 detect_account_level 실패가 run_once 를 깨뜨리지 않는다."""
        bot_manager.list_bots.return_value = [
            {"bot_id": "bot-1", "status": "running", "account_id": "acc-test"},
            {"bot_id": "bot-2", "status": "running", "account_id": "acc-test"},
        ]
        reconciler.detect_account_level.side_effect = Exception("탐지 실패")

        result = await scheduler.run_once()

        assert result == []
        reconciler.detect_account_level.assert_called_once()


# ── start/stop 테스트 ────────────────────────────────


class TestStartStop:
    async def test_start_runs_initial_reconcile(self, scheduler, reconciler):
        """start() 시 즉시 1회 대사를 수행한다 (단일봇-running → reconcile)."""
        await scheduler.start()
        try:
            assert reconciler.reconcile.call_count == 1
        finally:
            await scheduler.stop()

    async def test_start_passes_skip_external_buy_to_initial_reconcile(
        self, reconciler, broker, bot_manager, eventbus
    ):
        """skip_initial_external_buy=True 면 기동 즉시 대사(1봇-running)에
        skip_external_buy=True 를 전달한다 (#1946 Finding 1 barrier).
        """
        sched = ReconcileScheduler(
            reconciler=reconciler,
            broker=broker,
            bot_manager=bot_manager,
            eventbus=eventbus,
            broker_account_id="acc-test",
            interval_seconds=1800,
            skip_initial_external_buy=True,
        )
        await sched.start()
        try:
            assert reconciler.reconcile.call_count == 1
            assert reconciler.reconcile.call_args.kwargs["skip_external_buy"] is True
        finally:
            await sched.stop()

    async def test_start_default_does_not_skip_external_buy(
        self, scheduler, reconciler
    ):
        """기본(skip_initial_external_buy=False)은 기동 대사에서도 skip 안 함."""
        await scheduler.start()
        try:
            assert reconciler.reconcile.call_args.kwargs["skip_external_buy"] is False
        finally:
            await scheduler.stop()

    async def test_periodic_reconcile_does_not_skip_external_buy(
        self, reconciler, broker, bot_manager, eventbus
    ):
        """기동에만 skip — 이후 주기 루프 대사는 skip_external_buy=False (barrier
        는 1회성). fill 폴 루프가 복구를 진행하므로 정상 처리한다.
        """
        sched = ReconcileScheduler(
            reconciler=reconciler,
            broker=broker,
            bot_manager=bot_manager,
            eventbus=eventbus,
            broker_account_id="acc-test",
            interval_seconds=0.05,
            skip_initial_external_buy=True,
        )
        await sched.start()
        await asyncio.sleep(0.18)  # 주기 루프 몇 회 돌게.
        await sched.stop()

        calls = reconciler.reconcile.call_args_list
        assert len(calls) >= 2
        # 첫 호출(기동)만 skip=True, 나머지(주기)는 모두 skip=False.
        assert calls[0].kwargs["skip_external_buy"] is True
        assert all(c.kwargs["skip_external_buy"] is False for c in calls[1:])

    async def test_stop_cancels_task(self, scheduler):
        """stop() 시 스케줄러 태스크가 취소된다."""
        await scheduler.start()

        assert scheduler._task is not None
        assert not scheduler._task.done()

        await scheduler.stop()

        assert scheduler._task is None

    async def test_periodic_loop(self, scheduler, reconciler):
        """주기적으로 대사가 반복 실행된다 (단일봇-running → reconcile)."""
        await scheduler.start()

        # 짧은 대기로 주기 실행 확인 (interval=0.1s)
        await asyncio.sleep(0.35)
        await scheduler.stop()

        # 시작 시 1회 + 루프 최소 2~3회
        assert reconciler.reconcile.call_count >= 3

    async def test_double_start_ignored(self, scheduler, reconciler):
        """이미 실행 중인데 다시 start() 하면 무시된다."""
        await scheduler.start()
        initial_count = reconciler.reconcile.call_count

        await scheduler.start()  # 두 번째 호출 — 무시돼야 함

        # run_once()가 다시 호출되지 않아야 한다
        assert reconciler.reconcile.call_count == initial_count
        await scheduler.stop()

    async def test_stop_without_start(self, scheduler):
        """start() 없이 stop() 해도 오류 없음."""
        await scheduler.stop()  # 예외 없이 완료


# ── #2679 start() 겹침·시작 중 정지 가드 ────────────────


def _live_loops() -> list[asyncio.Task]:
    return [
        t
        for t in asyncio.all_tasks()
        if t.get_name() == "reconcile-scheduler" and not t.done()
    ]


async def _cancel_live_loops() -> None:
    for t in _live_loops():
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass


class TestStartGuard:
    """초기 대사(await) 동안의 겹친 start()·stop()이 루프를 남기지 않는다 (#2679)."""

    @pytest.fixture
    def gate(self, reconciler):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _blocking_reconcile(**kwargs):
            entered.set()
            await release.wait()
            return []

        reconciler.reconcile.side_effect = _blocking_reconcile
        return entered, release

    @pytest.fixture
    def slow_scheduler(self, reconciler, broker, bot_manager, eventbus):
        return ReconcileScheduler(
            reconciler=reconciler,
            broker=broker,
            bot_manager=bot_manager,
            eventbus=eventbus,
            broker_account_id="acc-test",
            interval_seconds=3600,
        )

    async def test_overlapping_start_creates_single_loop(
        self, slow_scheduler, reconciler, gate
    ):
        entered, release = gate
        try:
            first = asyncio.create_task(slow_scheduler.start())
            await entered.wait()
            second = asyncio.create_task(slow_scheduler.start())
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(first, second)

            assert len(_live_loops()) == 1
            assert reconciler.reconcile.call_count == 1

            await slow_scheduler.stop()
            assert _live_loops() == []
        finally:
            await _cancel_live_loops()

    async def test_stop_during_start_leaves_no_loop_and_allows_restart(
        self, slow_scheduler, gate
    ):
        entered, release = gate
        try:
            starting = asyncio.create_task(slow_scheduler.start())
            await entered.wait()
            await slow_scheduler.stop()
            release.set()
            await starting

            assert _live_loops() == []

            await slow_scheduler.start()
            assert len(_live_loops()) == 1

            await slow_scheduler.stop()
            assert _live_loops() == []
        finally:
            await _cancel_live_loops()

    async def test_start_failure_releases_guard(
        self, slow_scheduler, reconciler, bot_manager
    ):
        bots = bot_manager.list_bots.return_value
        bot_manager.list_bots.side_effect = RuntimeError("boom")
        try:
            with pytest.raises(RuntimeError, match="boom"):
                await slow_scheduler.start()
            assert _live_loops() == []

            bot_manager.list_bots.side_effect = None
            bot_manager.list_bots.return_value = bots
            await slow_scheduler.start()

            assert reconciler.reconcile.call_count == 1
            assert len(_live_loops()) == 1
            await slow_scheduler.stop()
        finally:
            await _cancel_live_loops()

    async def test_cancelled_start_releases_guard(
        self, slow_scheduler, reconciler, gate
    ):
        entered, release = gate
        try:
            starting = asyncio.create_task(slow_scheduler.start())
            await entered.wait()
            starting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await starting
            assert _live_loops() == []

            release.set()
            await slow_scheduler.start()

            assert reconciler.reconcile.call_count == 2
            assert len(_live_loops()) == 1
            await slow_scheduler.stop()
        finally:
            await _cancel_live_loops()


# ── 설정 테스트 ──────────────────────────────────────


class TestConfiguration:
    def test_default_interval(self, reconciler, broker, bot_manager, eventbus):
        """기본 간격은 1800초(30분)이다."""
        from ante.bot.reconcile_scheduler import DEFAULT_INTERVAL_SECONDS

        sched = ReconcileScheduler(
            reconciler=reconciler,
            broker=broker,
            bot_manager=bot_manager,
            eventbus=eventbus,
            broker_account_id="acc-test",
        )
        assert sched._interval == DEFAULT_INTERVAL_SECONDS
        assert DEFAULT_INTERVAL_SECONDS == 1800

    def test_custom_interval(self, reconciler, broker, bot_manager, eventbus):
        """interval_seconds로 주기를 변경할 수 있다."""
        sched = ReconcileScheduler(
            reconciler=reconciler,
            broker=broker,
            bot_manager=bot_manager,
            eventbus=eventbus,
            broker_account_id="acc-test",
            interval_seconds=600,
        )
        assert sched._interval == 600

    def test_skip_initial_external_buy_defaults_false(
        self, reconciler, broker, bot_manager, eventbus
    ):
        """skip_initial_external_buy 기본값은 False (#1946)."""
        sched = ReconcileScheduler(
            reconciler=reconciler,
            broker=broker,
            bot_manager=bot_manager,
            eventbus=eventbus,
            broker_account_id="acc-test",
        )
        assert sched._skip_initial_external_buy is False

    def test_requires_broker_account_id(
        self, reconciler, broker, bot_manager, eventbus
    ):
        """broker_account_id가 비어있으면 생성에 실패한다."""
        with pytest.raises(ValueError, match="broker_account_id"):
            ReconcileScheduler(
                reconciler=reconciler,
                broker=broker,
                bot_manager=bot_manager,
                eventbus=eventbus,
                broker_account_id="",
            )


# ── SPLIT-1 multi-account 가드 회귀 테스트 ──────────────


class TestBrokerAccountScoping:
    """ReconcileScheduler가 자기 broker_account_id에 일치하는 봇만
    대사 대상으로 삼는지 확인한다 (SPLIT-1 가드).
    """

    async def test_scheduler_skips_bot_from_other_account(
        self, reconciler, broker, bot_manager, eventbus, caplog
    ):
        """scheduler가 acc-A 바인딩일 때 acc-B 봇은 대사 대상이 아니다.

        acc-A 봇은 단일봇-running 이므로 reconcile(보정) 경로를 탄다. acc-B
        봇은 다른 계좌라 skip + WARNING.
        """
        import logging

        bot_manager.list_bots.return_value = [
            {"bot_id": "bot-a", "status": "running", "account_id": "acc-A"},
            {"bot_id": "bot-b", "status": "running", "account_id": "acc-B"},
        ]
        sched = ReconcileScheduler(
            reconciler=reconciler,
            broker=broker,
            bot_manager=bot_manager,
            eventbus=eventbus,
            broker_account_id="acc-A",
            interval_seconds=0.1,
        )

        with caplog.at_level(logging.WARNING, logger=ReconcileScheduler.__module__):
            await sched.run_once()

        # acc-A 단일봇만 reconcile 호출 — acc-B 봇은 count 에서 제외.
        assert reconciler.reconcile.call_count == 1
        call_args = reconciler.reconcile.call_args
        assert call_args.kwargs["bot_id"] == "bot-a"
        assert call_args.kwargs["account_id"] == "acc-A"
        reconciler.detect_account_level.assert_not_called()

        # 미일치 봇에 대한 WARNING 로그
        skip_logs = [
            rec
            for rec in caplog.records
            if rec.levelno == logging.WARNING
            and "bot-b" in rec.getMessage()
            and "acc-B" in rec.getMessage()
        ]
        assert skip_logs, (
            "scheduler가 미일치 봇(bot-b/acc-B)에 대해 WARNING을 남겨야 한다"
        )
        assert any("acc-A" in rec.getMessage() for rec in skip_logs), (
            "WARNING 메시지에 scheduler의 broker_account_id(acc-A)가 포함돼야 한다"
        )
        assert {rec.name for rec in skip_logs} == {ReconcileScheduler.__module__}
        for rec in skip_logs:
            message = rec.getMessage()
            assert "SPLIT-3" not in message
            assert "bot-b" in message
            assert "acc-B" in message
            assert "acc-A" in message

    async def test_scheduler_other_account_bots_excluded_from_count(
        self, reconciler, broker, bot_manager, eventbus
    ):
        """다른 계좌 봇은 ambiguity count 에서 제외된다.

        acc-A 봇 2개(다중봇) + acc-B 봇 1개. scheduler 가 acc-A 바인딩이면
        acc-A 봇만 count(=2) → detect-only. acc-B 봇은 count 에 포함되지 않는다.
        """
        bot_manager.list_bots.return_value = [
            {"bot_id": "bot-a1", "status": "running", "account_id": "acc-A"},
            {"bot_id": "bot-a2", "status": "running", "account_id": "acc-A"},
            {"bot_id": "bot-b", "status": "running", "account_id": "acc-B"},
        ]
        sched = ReconcileScheduler(
            reconciler=reconciler,
            broker=broker,
            bot_manager=bot_manager,
            eventbus=eventbus,
            broker_account_id="acc-A",
            interval_seconds=0.1,
        )

        await sched.run_once()

        # acc-A 다중봇 → detect-only (correct_position 미호출).
        reconciler.reconcile.assert_not_called()
        reconciler.detect_account_level.assert_called_once()
        assert reconciler.detect_account_level.call_args.kwargs["account_id"] == "acc-A"

    async def test_account_id_missing_bot_skipped(
        self, reconciler, broker, bot_manager, eventbus, caplog
    ):
        """account_id 누락 봇은 count 에서 제외(WARNING)된다."""
        import logging

        bot_manager.list_bots.return_value = [
            {"bot_id": "bot-1", "status": "running", "account_id": "acc-test"},
            {"bot_id": "bot-orphan", "status": "running", "account_id": None},
        ]
        sched = ReconcileScheduler(
            reconciler=reconciler,
            broker=broker,
            bot_manager=bot_manager,
            eventbus=eventbus,
            broker_account_id="acc-test",
            interval_seconds=0.1,
        )

        with caplog.at_level(logging.WARNING, logger=ReconcileScheduler.__module__):
            await sched.run_once()

        # orphan 제외 → acc-test 단일봇 → reconcile 보정.
        assert reconciler.reconcile.call_count == 1
        assert reconciler.reconcile.call_args.kwargs["bot_id"] == "bot-1"
        reconciler.detect_account_level.assert_not_called()
        orphan_logs = [
            rec for rec in caplog.records if "bot-orphan" in rec.getMessage()
        ]
        assert orphan_logs
        assert {rec.name for rec in orphan_logs} == {ReconcileScheduler.__module__}


# ── #2352: 단일봇+running 라우팅에서 미귀속 보유 carryover 제외 (real reconciler) ──


class TestUnattributedHoldingRouting:
    """단일봇+running 보정 경로에서 미귀속 보유(carryover)가 corrections 에
    포함되지 않음을 **실제** PositionReconciler 로 검증한다(#2352).

    scheduler 라우팅(bot_count==1 && running → reconcile(dry_run=False))은
    무변경이며, detect-only 정책은 reconcile() 내부 분류에서 처리된다. 2+봇
    detect_account_level 경로는 무변경 회귀로 함께 고정한다.
    """

    @pytest.fixture
    async def real_db(self, tmp_path):
        from ante.core.database import Database

        database = Database(str(tmp_path / "sched.db"))
        await database.connect()
        yield database
        await database.close()

    @pytest.fixture
    async def real_reconciler(self, real_db, eventbus):
        from ante.trade.order_tracker import OrderTracker
        from ante.trade.performance import PerformanceTracker
        from ante.trade.position import PositionHistory
        from ante.trade.reconciler import PositionReconciler
        from ante.trade.recorder import TradeRecorder
        from ante.trade.service import TradeService

        ph = PositionHistory(real_db)
        await ph.initialize()
        rec = TradeRecorder(real_db, ph)
        await rec.initialize()
        ot = OrderTracker(real_db)
        await ot.initialize()
        perf = PerformanceTracker(real_db)
        service = TradeService(rec, ph, perf)
        return PositionReconciler(
            trade_service=service,
            eventbus=eventbus,
            order_tracker=ot,
        )

    async def test_single_running_bot_carryover_excluded_from_corrections(
        self, real_reconciler, broker, bot_manager, eventbus
    ):
        """단일봇+running: 미거래 carryover(069500)가 corrections 에 미포함.

        broker 가 069500 2주 보유(내부 0, 추적 open buy 전무)를 보고하나,
        scheduler 의 dry_run=False 보정 경로에서도 미귀속 보유는 force-write 되지
        않는다.
        """
        broker.get_account_positions.return_value = [
            {"symbol": "069500", "quantity": 2, "avg_price": 30000},
        ]
        bot_manager.list_bots.return_value = [
            {"bot_id": "bot-1", "status": "running", "account_id": "acc-test"},
        ]
        sched = ReconcileScheduler(
            reconciler=real_reconciler,
            broker=broker,
            bot_manager=bot_manager,
            eventbus=eventbus,
            broker_account_id="acc-test",
            interval_seconds=0.1,
        )

        corrections = await sched.run_once()

        # 미귀속 보유 → 보정 0건(force-write 없음).
        assert corrections == []

    async def test_multi_bot_detect_account_level_unchanged(
        self, real_reconciler, broker, bot_manager, eventbus
    ):
        """2+봇 → detect_account_level 경로 무변경(보정 0, account 알림만)."""
        notif_events: list = []
        from ante.eventbus.events import NotificationEvent

        eventbus.subscribe(NotificationEvent, lambda e: notif_events.append(e))

        broker.get_account_positions.return_value = [
            {"symbol": "069500", "quantity": 2, "avg_price": 30000},
        ]
        bot_manager.list_bots.return_value = [
            {"bot_id": "bot-1", "status": "running", "account_id": "acc-test"},
            {"bot_id": "bot-2", "status": "running", "account_id": "acc-test"},
        ]
        sched = ReconcileScheduler(
            reconciler=real_reconciler,
            broker=broker,
            bot_manager=bot_manager,
            eventbus=eventbus,
            broker_account_id="acc-test",
            interval_seconds=0.1,
        )

        corrections = await sched.run_once()

        # 2+봇 detect-only — 보정 0건, account-scoped NotificationEvent 발행.
        assert corrections == []
        assert len(notif_events) == 1
        assert notif_events[0].category == "broker"


# ── #3286: 로그 줄이 계좌를 싣는다 ──


def _bots_for(*pairs: tuple[str, str]) -> MagicMock:
    mock = MagicMock()
    mock.list_bots = MagicMock(
        return_value=[
            {"bot_id": bot_id, "status": "running", "account_id": account_id}
            for bot_id, account_id in pairs
        ]
    )
    return mock


class TestLogsCarryAccount:
    """계좌도 봇도 싣지 않던 여덟 줄이 스케줄러의 계좌를 싣는다 (#3286)."""

    _LOGGER = ReconcileScheduler.__module__

    @staticmethod
    def _template(msg: str) -> str:
        return msg.replace("account=%s, ", "").replace(" (account=%s)", "")

    def _make(self, reconciler, broker, bot_manager, eventbus, account_id):
        return ReconcileScheduler(
            reconciler=reconciler,
            broker=broker,
            bot_manager=bot_manager,
            eventbus=eventbus,
            broker_account_id=account_id,
            interval_seconds=60,
        )

    async def _run_loop_once(self, sched):
        original_sleep = asyncio.sleep
        calls = 0

        async def fake_sleep(delay, *args, **kwargs):
            nonlocal calls
            if delay <= 0:
                return await original_sleep(delay, *args, **kwargs)
            calls += 1
            if calls > 1:
                raise asyncio.CancelledError

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("ante.bot.reconcile_scheduler.asyncio.sleep", fake_sleep)
            with pytest.raises(asyncio.CancelledError):
                await sched._loop()

    async def test_broker_failure_record_names_only_its_account(
        self, caplog, reconciler, broker, eventbus
    ):
        """계좌 둘 중 하나의 브로커 조회가 실패하면 실패 레코드는 그 계좌만 싣는다."""
        bots = _bots_for(("bot-a", "acc-A"), ("bot-b", "acc-B"))
        failing = AsyncMock()
        failing.get_account_positions = AsyncMock(
            side_effect=ConnectionError("연결 실패")
        )
        sched_a = self._make(reconciler, broker, bots, eventbus, "acc-A")
        sched_b = self._make(reconciler, failing, bots, eventbus, "acc-B")

        caplog.set_level("DEBUG", logger=self._LOGGER)
        await sched_a.run_once()
        await sched_b.run_once()

        failures = [
            r
            for r in caplog.records
            if r.name == self._LOGGER
            and self._template(r.msg) == "대사 중 브로커 포지션 조회 실패"
        ]
        assert len(failures) == 1
        message = failures[0].getMessage()
        assert "account=acc-B" in message
        assert "acc-A" not in message
        assert failures[0].levelname == "ERROR"
        assert failures[0].exc_info is not None

    async def test_every_unattributed_line_carries_the_account(
        self, caplog, reconciler, broker, eventbus
    ):
        """나머지 일곱 줄이 각각 나타나고 모두 계좌를 싣는다."""
        expected = {
            ("WARNING", "ReconcileScheduler 이미 실행 중"): 1,
            ("INFO", "ReconcileScheduler 시작 (주기: %d초)"): 2,
            ("INFO", "ReconcileScheduler 시작 중 정지 요청 — 루프를 만들지 않음"): 1,
            ("INFO", "ReconcileScheduler 종료"): 1,
            ("INFO", "주기 대사 완료: 계좌 봇 %d개, 보정 %d건"): 1,
            ("DEBUG", "주기 대사 완료: 계좌 봇 %d개, 보정 없음"): 1,
            ("ERROR", "ReconcileScheduler 루프 오류"): 1,
        }
        sched = self._make(
            reconciler, broker, _bots_for(("bot-x", "acc-x")), eventbus, "acc-x"
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _blocking_reconcile(**kwargs):
            entered.set()
            await release.wait()
            return []

        caplog.set_level("DEBUG", logger=self._LOGGER)
        try:
            reconciler.reconcile.side_effect = _blocking_reconcile
            starting = asyncio.create_task(sched.start())
            await entered.wait()
            await sched.stop()
            release.set()
            await starting

            reconciler.reconcile.side_effect = None
            reconciler.reconcile.return_value = [
                {"symbol": "005930", "old_quantity": 50, "new_quantity": 100}
            ]
            await sched.start()
            await sched.start()
            await sched.stop()
        finally:
            await _cancel_live_loops()

        failing_bots = _bots_for(("bot-x", "acc-x"))
        failing_bots.list_bots.side_effect = RuntimeError("boom")
        looping = self._make(reconciler, broker, failing_bots, eventbus, "acc-x")
        await self._run_loop_once(looping)

        records = [r for r in caplog.records if r.name == self._LOGGER]
        for (level, template), count in expected.items():
            matched = [
                r
                for r in records
                if r.levelname == level and self._template(r.msg) == template
            ]
            assert len(matched) == count, (level, template)
            for rec in matched:
                assert "account=acc-x" in rec.getMessage(), rec.getMessage()
                if level == "ERROR":
                    assert rec.exc_info is not None


# ── #2673: 스케줄러의 자리 ──


class TestSchedulerLocation:
    def test_module_path(self):
        assert ReconcileScheduler.__module__ == "ante.bot.reconcile_scheduler"

    def test_old_module_is_gone(self):
        import importlib

        with pytest.raises(ModuleNotFoundError):
            importlib.import_module("ante.broker.scheduler")

    def test_broker_package_does_not_export_scheduler(self):
        import ante.broker

        assert not hasattr(ante.broker, "ReconcileScheduler")
        assert "ReconcileScheduler" not in ante.broker.__all__
