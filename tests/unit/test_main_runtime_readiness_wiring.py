"""main._init_* ↔ RuntimeReadinessRegistry wiring + self-healing 테스트 (#2397).

검증:
- startup 실패→not_ready, broker_ready connect 시점 mark.
- 전역(connected_count==0)+per-account 이중 실패모드 reason.
- 면제 계좌 get_broker 미호출(virtual/test broker-backed skip 회귀).
- catch_up 폴 실패→fill_reconcile_ready=false (R4).
- self-healing: not_ready→회복→재등록(멱등·orphan 없음)→ready, 무기한 재시도,
  전역 barrier clear 미호출 회귀, shutdown cancel.
- observe-only: registry 도입이 주문 동작을 바꾸지 않음(gate reader 부재).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import ante.bot.reconcile_scheduler as scheduler_mod
import ante.broker.fill_scheduler as fill_scheduler_mod
import ante.main as main_module
from ante.account.models import TradingMode
from ante.account.readiness import ReadinessFlag, RuntimeReadinessRegistry
from ante.eventbus.bus import EventBus
from ante.eventbus.events import NotificationEvent


def _account(
    account_id: str,
    *,
    broker_type: str = "kis-domestic",
    trading_mode: TradingMode = TradingMode.LIVE,
    exchange: str = "KRX",
) -> Any:
    return SimpleNamespace(
        account_id=account_id,
        broker_type=broker_type,
        trading_mode=trading_mode,
        exchange=exchange,
        credentials={},
        broker_config={},
    )


class _FakeFillScheduler:
    """FillReconcileScheduler 더블 — catch_up_once/start/stop 추적."""

    instances: list[_FakeFillScheduler] = []

    def __init__(self, **kwargs: Any) -> None:
        self.account_id = kwargs["account_id"]
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        # 클래스 변수로 주입된 catch_up 성공 여부(account_id 별).
        self._succeeded = _FakeFillScheduler.succeed_map.get(self.account_id, True)
        _FakeFillScheduler.instances.append(self)

    succeed_map: dict[str, bool] = {}

    async def catch_up_once(self) -> Any:
        return fill_scheduler_mod.CatchUpResult(succeeded=self._succeeded, applied=0)

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


class _FakeReconcileScheduler:
    """ReconcileScheduler 더블 — start/stop 추적."""

    instances: list[_FakeReconcileScheduler] = []

    def __init__(self, **kwargs: Any) -> None:
        self.account_id = kwargs["broker_account_id"]
        self.started = False
        self.stopped = False
        _FakeReconcileScheduler.instances.append(self)

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


@pytest.fixture(autouse=True)
def _patch_schedulers(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeFillScheduler.instances = []
    _FakeFillScheduler.succeed_map = {}
    _FakeReconcileScheduler.instances = []
    monkeypatch.setattr(
        fill_scheduler_mod, "FillReconcileScheduler", _FakeFillScheduler
    )
    monkeypatch.setattr(scheduler_mod, "ReconcileScheduler", _FakeReconcileScheduler)


def _services(
    *,
    brokers: dict[str, Any] | None = None,
) -> Any:
    """fill/reconcile 등록에 필요한 최소 Services 더블.

    ``brokers`` 는 account_id → broker(또는 raise 할 Exception) 매핑. 기본은
    connect 성공하는 AsyncMock broker.
    """
    s = main_module.Services()
    s.runtime_readiness = RuntimeReadinessRegistry()
    s.order_tracker = object()
    s.fill_applier = object()
    s.trade_service = object()
    s.eventbus = AsyncMock()
    s.instrument_service = object()
    s.bot_manager = object()
    s.position_history = None
    s.api_gateway = None
    s.config = SimpleNamespace(get=lambda key, default=None: default)

    # treasury_manager 더블 — start_sync/stop_sync/set_account_info 추적
    # (self-healing 재sync 는 stop_sync 선행 idempotent replace).
    async def _treasury_stop_sync() -> None:
        return None

    treasury = SimpleNamespace(
        start_sync=lambda **kwargs: None,
        stop_sync=_treasury_stop_sync,
        set_account_info=lambda **kwargs: None,
    )
    s.treasury_manager = SimpleNamespace(get=lambda account_id: treasury)

    broker_map = brokers or {}
    cached: dict[str, Any] = {}

    async def _get_broker(account_id: str) -> Any:
        if account_id in broker_map:
            result = broker_map[account_id]
            if isinstance(result, Exception):
                raise result
            cached[account_id] = result
            return result
        broker = AsyncMock()
        broker.connect = AsyncMock()
        broker.websocket_url = None
        cached[account_id] = broker
        return broker

    async def _get_cached_broker(account_id: str) -> Any:
        return cached.get(account_id)

    account_service = AsyncMock()
    account_service.get_broker = AsyncMock(side_effect=_get_broker)
    account_service.get_cached_broker = AsyncMock(side_effect=_get_cached_broker)
    s.account_service = account_service  # type: ignore[assignment]
    return s


# ── broker_ready: connect 시점 mark / startup 실패 ─────────────────────────


@pytest.mark.asyncio
async def test_register_fill_marks_ready_on_success() -> None:
    """LIVE 계좌 fill 등록 성공 → fill_reconcile_ready=True."""
    s = _services()
    account = _account("live-1")

    ok = await main_module._register_fill_scheduler_for_account(s, account)

    assert ok is True
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.FILL_RECONCILE)
    assert "live-1" in s.fill_schedulers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (None, True),
        ({}, True),
        ({"system.fill_position_fallback_enabled": False}, False),
    ],
    ids=["no_config_defaults_on", "unset_defaults_on", "explicit_off"],
)
async def test_register_fill_fallback_flag_defaults_on_and_can_be_disabled(
    stored: dict[str, Any] | None, expected: bool
) -> None:
    """설정이 없거나 키가 없으면 fallback 을 켜고, 끄는 설정은 그대로 따른다."""
    s = _services()
    if stored is None:
        s.config = None
    else:
        s.config = SimpleNamespace(
            get=lambda key, default=None: stored.get(key, default)
        )

    await main_module._register_fill_scheduler_for_account(s, _account("live-1"))

    assert [i.kwargs["fallback_enabled"] for i in _FakeFillScheduler.instances] == [
        expected
    ]


@pytest.mark.asyncio
async def test_register_fill_get_broker_failure_marks_not_ready() -> None:
    """per-account get_broker 실패 → fill_reconcile_ready=False + reason.

    이중 실패모드 (b): per-account continue 지점 명시 mark.
    """
    s = _services(brokers={"live-1": RuntimeError("EGW00133")})
    account = _account("live-1")

    ok = await main_module._register_fill_scheduler_for_account(s, account)

    assert ok is False
    assert not s.runtime_readiness.is_ready("live-1", ReadinessFlag.FILL_RECONCILE)
    assert (
        s.runtime_readiness.get_reason("live-1", ReadinessFlag.FILL_RECONCILE)
        == "get_broker_failed"
    )
    assert "live-1" not in s.fill_schedulers


@pytest.mark.asyncio
async def test_catch_up_poll_failure_marks_fill_not_ready() -> None:
    """R4: catch_up_once 폴 실패 → start 해도 fill_reconcile_ready=False."""
    s = _services()
    _FakeFillScheduler.succeed_map = {"live-1": False}
    account = _account("live-1")

    ok = await main_module._register_fill_scheduler_for_account(s, account)

    # scheduler 는 start 되지만 readiness 는 false 로 분리.
    assert ok is False
    assert "live-1" in s.fill_schedulers
    assert s.fill_schedulers["live-1"].started is True
    assert not s.runtime_readiness.is_ready("live-1", ReadinessFlag.FILL_RECONCILE)
    assert (
        s.runtime_readiness.get_reason("live-1", ReadinessFlag.FILL_RECONCILE)
        == "catch_up_poll_failed"
    )
    # 폴 실패 계좌는 #1946 barrier 에 추가.
    assert "live-1" in s.fill_catch_up_failed_accounts


@pytest.mark.asyncio
async def test_fill_init_exempts_virtual_without_get_broker() -> None:
    """면제(virtual/test) 계좌는 get_broker 미호출 + no-op ready mark (회귀 락)."""
    s = _services()
    accounts = [
        _account("test", broker_type="test", trading_mode=TradingMode.VIRTUAL),
        _account("kv", broker_type="kis-domestic", trading_mode=TradingMode.VIRTUAL),
        _account("live-1"),
    ]

    await main_module._init_fill_recovery_schedulers(s, accounts)

    # 면제 계좌는 no-op ready, broker-backed 등록 skip.
    assert s.runtime_readiness.is_ready("test", ReadinessFlag.FILL_RECONCILE)
    assert s.runtime_readiness.is_ready("kv", ReadinessFlag.FILL_RECONCILE)
    assert "test" not in s.fill_schedulers
    assert "kv" not in s.fill_schedulers
    # LIVE 계좌만 등록.
    assert "live-1" in s.fill_schedulers
    # 면제 계좌의 get_broker 는 호출되지 않아야 한다(KIS 재노출 차단).
    called_ids = {c.args[0] for c in s.account_service.get_broker.call_args_list}
    assert called_ids == {"live-1"}


# ── 전역 이중 실패모드 (a): connected_count==0 ─────────────────────────────


def test_global_fill_skip_exempt_first() -> None:
    """전역 skip 시 면제 먼저 적용 — virtual no-op ready, LIVE not_ready(reason)."""
    s = _services()
    accounts = [
        _account("test", broker_type="test", trading_mode=TradingMode.VIRTUAL),
        _account("live-1"),
    ]

    main_module._mark_fill_reconcile_global_skip(s, accounts)

    assert s.runtime_readiness.is_ready("test", ReadinessFlag.FILL_RECONCILE)
    assert not s.runtime_readiness.is_ready("live-1", ReadinessFlag.FILL_RECONCILE)
    assert (
        s.runtime_readiness.get_reason("live-1", ReadinessFlag.FILL_RECONCILE)
        == "fill_init_skipped_no_broker"
    )


def test_global_reconcile_skip_exempt_first() -> None:
    """전역 reconcile skip 도 면제 먼저 — virtual no-op ready, LIVE not_ready."""
    s = _services()
    accounts = [
        _account("kv", trading_mode=TradingMode.VIRTUAL),
        _account("live-1"),
    ]

    main_module._mark_reconcile_global_skip(s, accounts)

    assert s.runtime_readiness.is_ready("kv", ReadinessFlag.RECONCILE)
    assert not s.runtime_readiness.is_ready("live-1", ReadinessFlag.RECONCILE)
    assert (
        s.runtime_readiness.get_reason("live-1", ReadinessFlag.RECONCILE)
        == "reconcile_init_skipped_no_broker"
    )


# ── reconcile 등록 ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_register_reconcile_marks_ready() -> None:
    s = _services()
    account = _account("live-1")
    reconciler = object()

    ok = await main_module._register_reconcile_scheduler_for_account(
        s, account, reconciler, 1800
    )

    assert ok is True
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.RECONCILE)
    assert "live-1" in s.reconcile_schedulers


@pytest.mark.asyncio
async def test_register_reconcile_get_broker_failure_marks_not_ready() -> None:
    s = _services(brokers={"live-1": RuntimeError("timeout")})
    account = _account("live-1")

    ok = await main_module._register_reconcile_scheduler_for_account(
        s, account, object(), 1800
    )

    assert ok is False
    assert not s.runtime_readiness.is_ready("live-1", ReadinessFlag.RECONCILE)
    assert (
        s.runtime_readiness.get_reason("live-1", ReadinessFlag.RECONCILE)
        == "get_broker_failed"
    )


# ── treasury_sync (면제 없음 — virtual/live 양쪽 요구) ──────────────────────


@pytest.mark.asyncio
async def test_treasury_sync_marks_ready_virtual_and_live() -> None:
    """treasury_sync_ready: virtual(broker=None)·live 양쪽 시작 성공 시 mark."""
    s = _services()
    accounts = [
        _account("kv", trading_mode=TradingMode.VIRTUAL),
        _account("live-1", trading_mode=TradingMode.LIVE),
    ]

    await main_module._init_treasury_sync(s, accounts)

    assert s.runtime_readiness.is_ready("kv", ReadinessFlag.TREASURY_SYNC)
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.TREASURY_SYNC)


@pytest.mark.asyncio
async def test_treasury_sync_failure_marks_not_ready() -> None:
    """treasury_sync 시작 실패 → treasury_sync_ready=False + reason."""
    s = _services()

    def _raise(account_id: str) -> Any:
        raise RuntimeError("treasury boom")

    s.treasury_manager = SimpleNamespace(get=_raise)
    accounts = [_account("live-1", trading_mode=TradingMode.LIVE)]

    await main_module._init_treasury_sync(s, accounts)

    assert not s.runtime_readiness.is_ready("live-1", ReadinessFlag.TREASURY_SYNC)
    assert (
        s.runtime_readiness.get_reason("live-1", ReadinessFlag.TREASURY_SYNC)
        == "treasury_sync_failed"
    )


# ── self-healing ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_self_healing_recovers_not_ready_account() -> None:
    """not_ready broker → 회복(connect 성공) → broker_ready + 스케줄러 재등록."""
    s = _services()
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")
    account = _account("live-1")

    recovered = await main_module._self_healing_recover_account(s, account)

    assert recovered is True
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.BROKER)
    # 회복 시 fill + reconcile 재등록 + ready 전이.
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.FILL_RECONCILE)
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.RECONCILE)
    assert "live-1" in s.fill_schedulers
    assert "live-1" in s.reconcile_schedulers


@pytest.mark.asyncio
async def test_self_healing_reregister_is_idempotent_no_orphan() -> None:
    """재등록 멱등 — 기존 scheduler task 를 stop 후 교체(orphan 없음)."""
    s = _services()
    account = _account("live-1")
    # 1차 등록.
    await main_module._register_fill_scheduler_for_account(s, account)
    await main_module._register_reconcile_scheduler_for_account(
        s, account, object(), 1800
    )
    first_fill = s.fill_schedulers["live-1"]
    first_reconcile = s.reconcile_schedulers["live-1"]
    # broker 를 not_ready 로 만들고 회복(재등록) 유도.
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")

    await main_module._self_healing_recover_account(s, account)

    # 기존 인스턴스는 stop 되고(orphan 방지) 새 인스턴스로 교체된다.
    assert first_fill.stopped is True
    assert first_reconcile.stopped is True
    assert s.fill_schedulers["live-1"] is not first_fill
    assert s.reconcile_schedulers["live-1"] is not first_reconcile
    # dict 에 항목이 중복되지 않고 1개만 유지.
    assert list(s.fill_schedulers) == ["live-1"]
    assert list(s.reconcile_schedulers) == ["live-1"]


@pytest.mark.asyncio
async def test_self_healing_preserves_other_account_barrier() -> None:
    """per-account 재시도가 전역 fill_catch_up_failed_accounts.clear() 호출 안 함.

    다른 계좌(live-2)의 #1946 barrier 가 보존되어야 한다(전역 clear 회귀 락).
    """
    s = _services()
    # 타 계좌의 barrier 를 사전 설정.
    s.fill_catch_up_failed_accounts.add("live-2")
    account = _account("live-1")
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")

    await main_module._self_healing_recover_account(s, account)

    # live-1 회복(폴 성공)이 live-2 barrier 를 지우지 않아야 한다.
    assert "live-2" in s.fill_catch_up_failed_accounts


@pytest.mark.asyncio
async def test_self_healing_retries_indefinitely_until_recover() -> None:
    """무기한 재시도 — 연속 실패 후 회복 가능해지면 유한시간 내 ready (liveness)."""
    s = main_module.Services()
    s.runtime_readiness = RuntimeReadinessRegistry()
    s.order_tracker = None
    s.fill_applier = None
    s.trade_service = None
    s.eventbus = AsyncMock()
    s.instrument_service = object()
    s.bot_manager = object()
    # 매우 짧은 interval/burst 로 루프를 구동.
    s.config = SimpleNamespace(
        get=lambda key, default=None: {
            "readiness.self_healing_interval_seconds": 0,
            "readiness.self_healing_max_attempts_per_burst": 2,
            # backoff 를 0 으로 무력화 — liveness 검증이 실시간 sleep 에 의존하지
            # 않게 한다(기본 5s backoff 면 폴링 윈도우 초과).
            "readiness.self_healing_backoff_base_seconds": 0,
            "readiness.self_healing_backoff_max_seconds": 0,
        }.get(key, default)
    )

    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")

    # 처음 N회 connect 실패 후 성공하는 broker.
    state = {"fails_left": 3}

    async def _get_broker(account_id: str) -> Any:
        broker = AsyncMock()

        async def _connect() -> None:
            if state["fails_left"] > 0:
                state["fails_left"] -= 1
                raise RuntimeError("EGW00133")

        broker.connect = AsyncMock(side_effect=_connect)
        return broker

    account_service = AsyncMock()
    account_service.get_broker = AsyncMock(side_effect=_get_broker)
    s.account_service = account_service  # type: ignore[assignment]

    account = _account("live-1")
    task = asyncio.create_task(main_module._readiness_self_healing_loop(s, [account]))
    try:
        # 유한시간 내 ready 로 전이해야 한다(liveness invariant).
        for _ in range(200):
            if s.runtime_readiness.is_ready("live-1", ReadinessFlag.BROKER):
                break
            await asyncio.sleep(0)
        assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.BROKER)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_self_healing_loop_cancel_on_shutdown() -> None:
    """shutdown 에서 self-healing loop task 가 cancel 된다."""
    s = _services()
    account = _account("live-1")
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")
    main_module._start_readiness_self_healing(s, [account])
    assert s.readiness_self_healing_task is not None

    # _shutdown 의 cancel 블록과 동일한 패턴으로 검증.
    task = s.readiness_self_healing_task
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert task.cancelled() or task.done()


@pytest.mark.asyncio
async def test_start_self_healing_started_for_virtual_treasury_targets() -> None:
    """Codex P2 회귀: treasury_sync 는 면제 없음(전 계좌 요구)이므로 virtual/test
    전용 구성도 self-healing 대상이다 — 루프를 띄워 treasury 일시 실패를 회복한다.

    (이전 회귀: targets 가 broker 비면제 LIVE 계좌만이라 virtual treasury 실패가
    영구 not_ready 로 고착.)
    """
    s = _services()
    accounts = [
        _account("test", broker_type="test", trading_mode=TradingMode.VIRTUAL),
        _account("kv", trading_mode=TradingMode.VIRTUAL),
    ]
    main_module._start_readiness_self_healing(s, accounts)
    assert s.readiness_self_healing_task is not None
    # cleanup: 띄운 task 취소.
    task = s.readiness_self_healing_task
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def test_start_self_healing_skipped_when_no_accounts() -> None:
    """계좌가 하나도 없으면 self-healing loop 를 띄우지 않는다."""
    s = _services()
    main_module._start_readiness_self_healing(s, [])
    assert s.readiness_self_healing_task is None


@pytest.mark.asyncio
async def test_sync_instruments_retries_exchange_whose_upsert_failed() -> None:
    """한 계좌의 bulk_upsert 가 실패하면 같은 exchange 의 다음 계좌가 다시 적재한다."""
    s = _services()
    accounts = [_account("live-a"), _account("live-b"), _account("live-c")]
    for account in accounts:
        s.runtime_readiness.mark_ready(account.account_id, ReadinessFlag.BROKER)

    async def _get_broker(account_id: str) -> Any:
        broker = AsyncMock()
        broker.get_instruments = AsyncMock(
            return_value=[{"symbol": "005930", "name": "삼성전자"}]
        )
        return broker

    s.account_service.get_broker = AsyncMock(side_effect=_get_broker)
    upserts: list[int] = []

    async def _bulk_upsert(instruments: list[Any]) -> int:
        upserts.append(len(instruments))
        if len(upserts) == 1:
            raise RuntimeError("db locked")
        return len(instruments)

    s.instrument_service = SimpleNamespace(bulk_upsert=_bulk_upsert)

    await main_module._sync_instruments(s, accounts)

    assert upserts == [1, 1]
    called = [c.args[0] for c in s.account_service.get_broker.call_args_list]
    assert called == ["live-a", "live-b"]


@pytest.mark.asyncio
async def test_sync_instruments_skip_log_states_self_healing_does_not_sync(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#3351: 준비되지 않은 실전 계좌의 skip 로그는 자가 회복 위임을 적지 않는다."""
    import logging

    s = _services()
    s.runtime_readiness.mark_ready("live-up", ReadinessFlag.BROKER)
    s.runtime_readiness.mark_not_ready("live-down", ReadinessFlag.BROKER, "conn")
    upserts: list[int] = []

    async def _get_broker(account_id: str) -> Any:
        broker = AsyncMock()
        broker.get_instruments = AsyncMock(
            return_value=[{"symbol": "005930", "name": "삼성전자"}]
        )
        return broker

    async def _bulk_upsert(instruments: list[Any]) -> int:
        upserts.append(len(instruments))
        return len(instruments)

    s.account_service.get_broker = AsyncMock(side_effect=_get_broker)
    s.instrument_service = SimpleNamespace(bulk_upsert=_bulk_upsert)

    with caplog.at_level(logging.INFO, logger="ante.main"):
        await main_module._sync_instruments(
            s,
            [_account("live-down"), _account("live-up", exchange="NYSE")],
        )

    skips = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("종목 동기화 skip")
    ]
    assert len(skips) == 1
    assert "account=live-down" in skips[0]
    assert "self-healing 위임" not in skips[0]
    assert "자가 회복은 종목 마스터를 받지 않는다" in skips[0]
    assert "서버는 기동 때만 받는다" in skips[0]
    called = [c.args[0] for c in s.account_service.get_broker.call_args_list]
    assert called == ["live-up"]
    assert upserts == [1]


def test_init_context_factory_falls_back_to_null_data_provider() -> None:
    """data_provider 가 없으면 빈 결과를 돌려주는 대체 provider 로 factory 를 만든다."""
    s = main_module.Services()
    s.virtual_executor = SimpleNamespace(_gateway=None)
    s.bot_manager = SimpleNamespace(_context_factory=None)
    assert s.data_provider is None

    main_module._init_context_factory(s)

    assert isinstance(s.data_provider, main_module._NullDataProvider)
    factory = s.bot_manager._context_factory
    assert factory is not None
    assert factory._data_provider is s.data_provider
    frame = asyncio.run(s.data_provider.get_ohlcv("005930"))
    assert frame.height == 0


@pytest.mark.asyncio
async def test_start_self_healing_twice_keeps_the_first_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """이미 루프가 떠 있으면 다시 호출해도 새 루프를 띄우지 않는다."""
    started: list[list[str]] = []
    hold = asyncio.Event()

    async def _loop(s: Any, targets: list[Any]) -> None:
        started.append([a.account_id for a in targets])
        await hold.wait()

    monkeypatch.setattr(main_module, "_readiness_self_healing_loop", _loop)
    s = _services()
    main_module._start_readiness_self_healing(s, [_account("live-1")])
    first = s.readiness_self_healing_task
    assert first is not None
    try:
        main_module._start_readiness_self_healing(
            s, [_account("live-1"), _account("live-2")]
        )
        for _ in range(10):
            await asyncio.sleep(0)

        assert s.readiness_self_healing_task is first
        assert started == [["live-1"]]
        current = asyncio.current_task()
        loops = [
            t
            for t in asyncio.all_tasks()
            if t is not current and t.get_name() == "readiness-self-healing"
        ]
        assert loops == [first]
    finally:
        hold.set()
        await asyncio.gather(
            *[
                t
                for t in asyncio.all_tasks()
                if t.get_name() == "readiness-self-healing"
            ],
            return_exceptions=True,
        )


@pytest.mark.asyncio
async def test_self_healing_recover_virtual_retries_treasury_without_get_broker() -> (
    None
):
    """Codex P2 회귀: broker 면제(virtual) 계좌의 회복은 treasury_sync(면제 없음)
    만 재시도하고, broker/fill/reconcile 은 면제(no-op ready)이므로 get_broker
    재노출 없이 skip 한다.

    virtual kis-domestic: broker/fill/reconcile 면제 → active_trading_ready 는
    treasury 만 요구. treasury not_ready → 회복 retry 로 ready 전이 → True.
    """
    s = _services()
    account = _account("kv", trading_mode=TradingMode.VIRTUAL)
    # treasury 만 not_ready(나머지는 면제 → active_trading_ready 가 ready 취급).
    s.runtime_readiness.mark_not_ready(
        "kv", ReadinessFlag.TREASURY_SYNC, "treasury_sync_failed"
    )

    recovered = await main_module._self_healing_recover_account(s, account)

    assert recovered is True
    assert s.runtime_readiness.is_ready("kv", ReadinessFlag.TREASURY_SYNC)
    # 면제 계좌이므로 broker/fill/reconcile 재등록(get_broker) 미발생.
    assert s.account_service.get_broker.await_count == 0
    assert "kv" not in s.fill_schedulers
    assert "kv" not in s.reconcile_schedulers


@pytest.mark.asyncio
async def test_self_healing_recover_disabled_reconcile_marks_ready() -> None:
    """Codex P2 회귀: reconcile.enabled=false 인 비면제(LIVE) 계좌의 회복은
    reconcile_ready 를 ready 로 no-op mark 해 영구 not_ready 고착을 막는다
    (startup 의 disabled no-op ready 와 동일). 회복 완료(active_trading_ready)."""
    s = _services()
    # reconcile 비활성 config.
    s.config = SimpleNamespace(
        get=lambda key, default=None: (
            {"enabled": False} if key == "reconcile" else default
        )
    )
    account = _account("live-1")
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")

    recovered = await main_module._self_healing_recover_account(s, account)

    assert recovered is True
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.BROKER)
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.FILL_RECONCILE)
    # reconcile 비활성 → scheduler 미등록이지만 reconcile_ready 는 no-op ready.
    assert "live-1" not in s.reconcile_schedulers
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.RECONCILE)


@pytest.mark.asyncio
async def test_self_healing_recover_treasury_only_no_scheduler_churn() -> None:
    """Codex P2 attempt-3 회귀: treasury_sync 만 not_ready 인 LIVE 계좌의 회복은
    건강한 fill/reconcile 스케줄러를 재등록(stop/start)하지 않는다(churn 방지).

    broker/fill/reconcile 가 모두 ready 이고 treasury 만 not_ready → recover 는
    treasury 만 재동기화하고, fill/reconcile 인스턴스는 그대로 유지(stop 미호출).
    (이전 회귀: 매 attempt 마다 건강한 스케줄러 stop/재시작 → KIS 호출·폴링 공백.)
    """
    s = _services()
    account = _account("live-1")
    # fill + reconcile 사전 등록(ready).
    await main_module._register_fill_scheduler_for_account(s, account)
    await main_module._register_reconcile_scheduler_for_account(
        s, account, object(), 1800
    )
    first_fill = s.fill_schedulers["live-1"]
    first_reconcile = s.reconcile_schedulers["live-1"]
    # broker ready, treasury 만 not_ready.
    s.runtime_readiness.mark_ready("live-1", ReadinessFlag.BROKER)
    s.runtime_readiness.mark_not_ready(
        "live-1", ReadinessFlag.TREASURY_SYNC, "treasury_sync_failed"
    )

    recovered = await main_module._self_healing_recover_account(s, account)

    assert recovered is True
    # 건강한 fill/reconcile 스케줄러는 churn 되지 않는다(동일 인스턴스·stop 미호출).
    assert s.fill_schedulers["live-1"] is first_fill
    assert s.reconcile_schedulers["live-1"] is first_reconcile
    assert first_fill.stopped is False
    assert first_reconcile.stopped is False
    # treasury 만 재동기화 → ready.
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.TREASURY_SYNC)


@pytest.mark.asyncio
async def test_self_healing_recover_rebinds_schedulers_on_broker_recovery() -> None:
    """broker 가 방금 재연결되면 fill/reconcile 스케줄러를 재등록(rebind)한다 —
    이미 ready 여도 stale broker 핸들 교체를 위해(churn 게이트의 broker_just_recovered
    경로). treasury_only churn 방지와 대칭되는 정상 rebind 경로 회귀 락.

    주의(메타리뷰 P3): "broker not_ready 인데 교체할 기존 스케줄러 존재" 조합은
    startup connect 실패 시 스케줄러가 생성되지 않아 현 PR 에서 production-도달
    불가한 방어 경로다 — 이 테스트는 broker_ready 강등 도입 전까지 인위적 상태로만
    이 분기를 검증한다(broker_just_recovered rebind 정합성 락)."""
    s = _services()
    account = _account("live-1")
    await main_module._register_fill_scheduler_for_account(s, account)
    await main_module._register_reconcile_scheduler_for_account(
        s, account, object(), 1800
    )
    first_fill = s.fill_schedulers["live-1"]
    first_reconcile = s.reconcile_schedulers["live-1"]
    # broker not_ready → 회복 시 broker_just_recovered=True 로 rebind 유도.
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")

    await main_module._self_healing_recover_account(s, account)

    # broker 재연결 → 기존 스케줄러 stop 후 새 인스턴스로 교체.
    assert first_fill.stopped is True
    assert first_reconcile.stopped is True
    assert s.fill_schedulers["live-1"] is not first_fill
    assert s.reconcile_schedulers["live-1"] is not first_reconcile


@pytest.mark.asyncio
async def test_self_healing_loop_survives_recover_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """메타리뷰 P1 회귀: _self_healing_recover_account 가 예기치 못한 예외를 던져도
    background loop 가 사멸하지 않고 다음 계좌/burst 로 계속한다(liveness 방어).

    한 계좌(boom)가 매번 raise 해도 다른 계좌(ok)는 유한시간 내 회복되어야 한다
    (단일 예외가 전 계좌 회복을 멈추면 #2395 영구 not_ready 역회귀).
    """
    s = _services()
    a1 = _account("boom")
    a2 = _account("ok")
    s.runtime_readiness.mark_not_ready("boom", ReadinessFlag.BROKER, "connect_failed")
    s.runtime_readiness.mark_not_ready("ok", ReadinessFlag.BROKER, "connect_failed")
    s.config = SimpleNamespace(
        get=lambda key, default=None: {
            "readiness.self_healing_interval_seconds": 0,
            "readiness.self_healing_max_attempts_per_burst": 1,
            "readiness.self_healing_backoff_base_seconds": 0,
            "readiness.self_healing_backoff_max_seconds": 0,
        }.get(key, default)
    )

    real_recover = main_module._self_healing_recover_account
    calls: list[str] = []

    async def _recover(svc: Any, acc: Any) -> bool:
        calls.append(acc.account_id)
        if acc.account_id == "boom":
            raise RuntimeError("unexpected recover failure")
        return await real_recover(svc, acc)

    monkeypatch.setattr(main_module, "_self_healing_recover_account", _recover)

    task = asyncio.create_task(main_module._readiness_self_healing_loop(s, [a1, a2]))
    try:
        for _ in range(500):
            if s.runtime_readiness.is_ready("ok", ReadinessFlag.BROKER):
                break
            await asyncio.sleep(0)
        # boom 의 반복 예외에도 loop 가 살아 ok 를 회복시킨다.
        assert s.runtime_readiness.is_ready("ok", ReadinessFlag.BROKER)
        assert "boom" in calls and "ok" in calls
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_self_healing_marks_broker_ready_after_dependent_rebind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """메타리뷰 P2 회귀: broker_ready 는 의존 스케줄러 rebind 를 마친 **뒤** mark 한다
    (stale-broker false-ready 창 제거). fill rebind 시점에 BROKER 가 아직 not_ready
    임을 잠근다 — 먼저 mark 하면 rebind await 사이에 active_trading_ready 가 stale
    상태와 함께 True 로 관측될 수 있다.
    """
    s = _services()
    account = _account("live-1")
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")

    observed: dict[str, bool] = {}
    real_register = main_module._register_fill_scheduler_for_account

    async def _spy_register(svc: Any, acc: Any) -> bool:
        observed["broker_ready_during_rebind"] = svc.runtime_readiness.is_ready(
            acc.account_id, ReadinessFlag.BROKER
        )
        return await real_register(svc, acc)

    monkeypatch.setattr(
        main_module, "_register_fill_scheduler_for_account", _spy_register
    )

    await main_module._self_healing_recover_account(s, account)

    # rebind 진행 중에는 broker_ready 가 아직 not_ready(지연 mark).
    assert observed["broker_ready_during_rebind"] is False
    # 회복 완료 후에는 broker_ready 가 ready.
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.BROKER)


@pytest.mark.asyncio
async def test_self_healing_recover_restarts_treasury_on_broker_recovery() -> None:
    """Codex P2 attempt-4 회귀: broker 회복 시 Treasury sync 를 stop 후 재시작해
    stale broker 를 새 broker 로 교체한다.

    Treasury.start_sync 는 실행 중 task 가 있으면 no-op 이므로, _init_treasury_sync
    가 stop_sync 를 선행해야 한다. broker_just_recovered LIVE 경로에서 stop→start
    순서를 잠근다(이전 회귀: start_sync no-op → treasury_sync_ready 만 ready 인데
    잔고 동기화는 stale broker 유지).
    """
    s = _services()
    account = _account("live-1")
    calls: list[str] = []

    async def _stop_sync() -> None:
        calls.append("stop")

    treasury = SimpleNamespace(
        start_sync=lambda **kwargs: calls.append("start"),
        stop_sync=_stop_sync,
        set_account_info=lambda **kwargs: None,
    )
    s.treasury_manager = SimpleNamespace(get=lambda account_id: treasury)
    # broker not_ready → 회복 시 broker_just_recovered=True → treasury 재바인딩.
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")

    await main_module._self_healing_recover_account(s, account)

    # stale broker sync 교체: stop 선행 후 start(no-op 회피).
    assert calls == ["stop", "start"]


@pytest.mark.asyncio
async def test_init_treasury_sync_stops_before_start_idempotent() -> None:
    """_init_treasury_sync 는 stop_sync 선행 후 start_sync 한다(idempotent replace).

    startup 재진입·self-healing 재sync 모두 stale sync 를 새 broker 로 교체하도록
    stop→start 순서를 직접 잠근다(Codex P2 attempt-4).
    """
    s = _services()
    account = _account("live-1")
    calls: list[str] = []

    async def _stop_sync() -> None:
        calls.append("stop")

    treasury = SimpleNamespace(
        start_sync=lambda **kwargs: calls.append("start"),
        stop_sync=_stop_sync,
        set_account_info=lambda **kwargs: None,
    )
    s.treasury_manager = SimpleNamespace(get=lambda account_id: treasury)

    await main_module._init_treasury_sync(s, [account])

    assert calls == ["stop", "start"]
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.TREASURY_SYNC)


@pytest.mark.asyncio
async def test_self_healing_burst_backoff_is_exponential_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex P2 회귀(행위): burst 내 attempt 간 backoff 가 base*2^attempt 로
    지수 증가하고 max 로 capped 된다. 마지막 attempt 뒤에는 backoff 하지 않는다.

    asyncio.sleep 을 가로채 실제 대기 없이 duration 시퀀스를 검증한다.
    base=5, max=15, max_per_burst=4 → backoff [5, 10, 15(capped from 20)].
    """
    s = _services(brokers={"live-1": RuntimeError("EGW00133")})
    s.config = SimpleNamespace(
        get=lambda key, default=None: {
            "readiness.self_healing_interval_seconds": 0,
            "readiness.self_healing_max_attempts_per_burst": 4,
            "readiness.self_healing_backoff_base_seconds": 5,
            "readiness.self_healing_backoff_max_seconds": 15,
        }.get(key, default)
    )
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")

    durations: list[float] = []
    real_sleep = asyncio.sleep

    async def _fake_sleep(delay: float) -> None:
        durations.append(delay)
        # backoff 3회(attempt 0,1,2) 수집 후 루프 종료(인터럽트).
        if len(durations) >= 3:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(main_module.asyncio, "sleep", _fake_sleep)
    account = _account("live-1")

    with pytest.raises(asyncio.CancelledError):
        await main_module._readiness_self_healing_loop(s, [account])

    # base*2^0=5, base*2^1=10, min(base*2^2=20, max=15)=15. 마지막 attempt(3)는 skip.
    assert durations[:3] == [5, 10, 15]


def test_self_healing_loop_backs_off_between_attempts() -> None:
    """Codex P2 회귀: burst 내 attempt 간 지수 backoff(토큰 cooldown 정렬).

    소스 계약 락: ``_readiness_self_healing_loop`` 가 backoff base/max 설정을 읽고
    attempt 간 ``asyncio.sleep`` 으로 backoff 한다(즉시 재인증 몰림 방지).
    """
    import pathlib

    main_src = pathlib.Path(main_module.__file__).resolve()
    lines = main_src.read_text(encoding="utf-8").splitlines()
    start = next(
        i
        for i, ln in enumerate(lines)
        if "_readiness_self_healing_loop" in ln
        and ln.lstrip().startswith(("def ", "async def "))
    )
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i].startswith(("def ", "async def "))
        ),
        len(lines),
    )
    body = "\n".join(lines[start:end])
    assert "self_healing_backoff_base_seconds" in body
    assert "self_healing_backoff_max_seconds" in body
    assert "2**attempt" in body or "2 ** attempt" in body


# ── broker_ready connect 시점 mark (init_gateway 발췌 경로) ─────────────────


class _FakeKISStreamClient:
    """KISStreamClient 더블 — 생성 인자를 기록하고 외부에 접속하지 않는다 (#2804)."""

    instances: list[_FakeKISStreamClient] = []
    connect_errors: dict[str, BaseException] = {}

    def __init__(
        self,
        websocket_url: str,
        app_key: str,
        app_secret: str,
        approval_key: str | None = None,
        eventbus: Any = None,
        ping_interval: float = 30.0,
        *,
        account_id: str = "",
    ) -> None:
        self.websocket_url = websocket_url
        self.account_id = account_id
        self.disconnected = False
        self.subscribe_execution_calls = 0
        _FakeKISStreamClient.instances.append(self)

    is_connected = False
    subscribed_symbols: set[str] = set()

    def on_price(self, callback: Any) -> None:
        return None

    def on_execution(self, callback: Any) -> None:
        return None

    async def connect(self) -> None:
        error = _FakeKISStreamClient.connect_errors.get(self.account_id)
        if error is not None:
            raise error

    async def disconnect(self) -> None:
        self.disconnected = True

    async def subscribe_execution(self) -> None:
        self.subscribe_execution_calls += 1

    async def subscribe(self, symbol: str) -> bool:
        return True

    async def unsubscribe(self, symbol: str) -> None:
        return None


def _stub_init_gateway_followups(s: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """_init_gateway connect 루프만 검증하도록 후속 단계·게이트웨이 더블을 깐다."""

    async def _noop(*a: Any, **k: Any) -> None:
        return None

    def _noop_sync(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(main_module, "_sync_instruments", _noop)
    monkeypatch.setattr(main_module, "_init_context_factory", _noop_sync)
    monkeypatch.setattr(main_module, "_init_treasury_sync", _noop)
    monkeypatch.setattr(main_module, "_init_fill_recovery_schedulers", _noop)
    monkeypatch.setattr(main_module, "_init_fill_outbox_publisher", _noop)
    monkeypatch.setattr(main_module, "_init_reconcile_scheduler", _noop)
    monkeypatch.setattr(main_module, "_init_daily_report_scheduler", _noop)
    monkeypatch.setattr(main_module, "_start_readiness_self_healing", _noop_sync)
    monkeypatch.setattr(main_module, "_start_stream_retry", _noop_sync)
    # #2405: _init_gateway 가 create_task 로 띄우는 세션 만료 루프를 중립화한다.
    # 실루프는 ``while True: await asyncio.sleep(60)`` 이라 prod 에선 정상이나,
    # EGW00133 backoff 검증을 위해 asyncio.sleep 을 patch 하는 테스트에서는
    # no-op sleep + check_session_expiry 미보유 더블이 tight spin 을 만든다.
    monkeypatch.setattr(main_module, "_stop_session_expiry_loop", _noop)

    class _FakeStopOrderManager:
        active_orders: list[Any] = []

        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            pass

    class _FakeGateway:
        def __init__(self, **kwargs: Any) -> None:
            from ante.gateway.cache import ResponseCache

            self._cache = ResponseCache()

        def start(self) -> None:
            pass

        def pending_submits(self, bot_id: str) -> list[str]:
            return []

    import ante.broker.kis_stream as kis_stream_mod
    import ante.gateway as gateway_mod
    import ante.gateway.stop_order as stop_order_mod

    _FakeKISStreamClient.instances = []
    _FakeKISStreamClient.connect_errors = {}
    monkeypatch.setattr(gateway_mod, "APIGateway", _FakeGateway)
    monkeypatch.setattr(stop_order_mod, "StopOrderManager", _FakeStopOrderManager)
    monkeypatch.setattr(kis_stream_mod, "KISStreamClient", _FakeKISStreamClient)
    s.treasury_manager = None
    s.performance_tracker = None
    s.trade_recorder = None
    s.position_history = None
    s.fill_outbox_publisher = None
    s.virtual_executor = SimpleNamespace(_gateway=None)
    s.bot_manager = SimpleNamespace(
        _context_factory=None,
        set_stop_order_manager=lambda _manager: None,
        set_pending_submits=lambda _reader: None,
        list_bots=lambda: [],
    )


@pytest.mark.asyncio
async def test_init_gateway_broker_ready_marks(monkeypatch: pytest.MonkeyPatch) -> None:
    """_init_gateway connect 루프: LIVE 성공→broker_ready, virtual→면제 no-op ready,
    LIVE 실패→not_ready + get_broker 미호출(virtual)."""
    s = _services(brokers={"live-fail": RuntimeError("conn refused")})

    accounts = [
        _account("test", broker_type="test", trading_mode=TradingMode.VIRTUAL),
        _account("live-ok"),
        _account("live-fail"),
    ]
    s.account_service.list = AsyncMock(return_value=accounts)
    _stub_init_gateway_followups(s, monkeypatch)

    await main_module._init_gateway(s)

    # virtual/test: 면제 no-op ready, get_broker 미호출(KIS 재노출 차단).
    assert s.runtime_readiness.is_ready("test", ReadinessFlag.BROKER)
    # LIVE 성공: connect 시점 broker_ready.
    assert s.runtime_readiness.is_ready("live-ok", ReadinessFlag.BROKER)
    # LIVE 실패: not_ready + reason.
    assert not s.runtime_readiness.is_ready("live-fail", ReadinessFlag.BROKER)
    assert (
        s.runtime_readiness.get_reason("live-fail", ReadinessFlag.BROKER)
        == "connect_failed"
    )
    # 면제 계좌 broker 는 connect 단계에서 조회되지 않아야 한다.
    connect_ids = {c.args[0] for c in s.account_service.get_broker.call_args_list}
    assert "test" not in connect_ids


# ── #3361: 연결된 증권사 계좌 0 → 종목 동기화 skip 로그 ─────────────────────


def _no_broker_sync_skip_lines(caplog: pytest.LogCaptureFixture) -> list[Any]:
    import logging

    return [
        r
        for r in caplog.records
        if r.name == "ante.main"
        and r.levelno == logging.INFO
        and r.getMessage().startswith("종목 동기화 skip")
        and "연결된 증권사 계좌 없음" in r.getMessage()
    ]


async def _init_gateway_recording_sync(
    accounts: list[Any],
    brokers: dict[str, Any] | None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> list[Any]:
    import logging

    s = _services(brokers=brokers)
    s.account_service.list = AsyncMock(return_value=accounts)
    _stub_init_gateway_followups(s, monkeypatch)
    sync_calls: list[Any] = []

    async def _record_sync(*a: Any, **k: Any) -> None:
        sync_calls.append(a)

    monkeypatch.setattr(main_module, "_sync_instruments", _record_sync)
    with caplog.at_level(logging.INFO, logger="ante.main"):
        await asyncio.wait_for(main_module._init_gateway(s), timeout=10)
    return sync_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("accounts", "brokers"),
    [
        pytest.param([], None, id="no-accounts"),
        pytest.param(
            [_account("kv", broker_type="test", trading_mode=TradingMode.VIRTUAL)],
            None,
            id="virtual-only",
        ),
        pytest.param(
            [_account("live-fail")],
            {"live-fail": RuntimeError("conn refused")},
            id="live-connect-failed",
        ),
    ],
)
async def test_init_gateway_logs_instrument_sync_skip_when_no_broker_connected(
    accounts: list[Any],
    brokers: dict[str, Any] | None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#3361: 연결된 계좌가 0이면 종목 동기화를 부르지 않고 skip INFO 를 남긴다."""
    sync_calls = await _init_gateway_recording_sync(
        accounts, brokers, monkeypatch, caplog
    )

    assert sync_calls == []
    assert len(_no_broker_sync_skip_lines(caplog)) == 1


@pytest.mark.asyncio
async def test_init_gateway_no_instrument_sync_skip_log_when_broker_connected(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#3361 대조군: 실전 계좌 하나가 연결되면 동기화를 1회 부르고 skip 줄은 없다."""
    sync_calls = await _init_gateway_recording_sync(
        [_account("live-ok")], None, monkeypatch, caplog
    )

    assert len(sync_calls) == 1
    assert _no_broker_sync_skip_lines(caplog) == []


# ── #2399 Codex P1: startup get_broker EGW00133 bounded retry 회귀 락 ────────


@pytest.mark.asyncio
async def test_init_gateway_get_broker_egw00133_exhausts_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2399 Codex P1 회귀 락: startup 의 get_broker() 가 (내부 connect 로)
    EGW00133 을 던지면 _init_gateway 가 get_broker 를 **bounded retry**(~60s backoff
    × DEFAULT_MAX_RETRIES_AUTH)한 뒤, 소진 시 not_ready(reason="EGW00133").

    이전엔 retry 가 broker.connect() 만 감싸 get_broker() 가 먼저 raise → retry
    미적용으로 즉시 not_ready 였다. retry 가 get_broker 호출 전체를 감싸야 한다."""
    from ante.broker.exceptions import TokenRateLimitError
    from ante.broker.kis import DEFAULT_MAX_RETRIES_AUTH

    s = _services(brokers={"live-1": TokenRateLimitError("x", error_code="EGW00133")})
    s.account_service.list = AsyncMock(return_value=[_account("live-1")])
    _stub_init_gateway_followups(s, monkeypatch)

    slept: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(main_module.asyncio, "sleep", _fake_sleep)

    await main_module._init_gateway(s)

    # bounded retry: 최초 1 + 재시도 DEFAULT_MAX_RETRIES_AUTH 회 get_broker 호출.
    assert s.account_service.get_broker.await_count == DEFAULT_MAX_RETRIES_AUTH + 1
    # ~60s backoff 가 재시도 횟수만큼 관측(단일 cadence, startup 한 곳).
    assert len(slept) == DEFAULT_MAX_RETRIES_AUTH
    assert all(d == 60 for d in slept)
    # 소진 → not_ready + reason 에 EGW00133 구조적 보존(T6).
    assert not s.runtime_readiness.is_ready("live-1", ReadinessFlag.BROKER)
    assert s.runtime_readiness.get_reason("live-1", ReadinessFlag.BROKER) == "EGW00133"


@pytest.mark.asyncio
async def test_init_gateway_get_broker_egw00133_retry_then_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2399 Codex P1: startup get_broker 가 2번째 attempt 에서 성공하면 broker_ready.

    첫 attempt EGW00133 흡수(~60s backoff 1회) 후 둘째 attempt 에서 get_broker 성공."""
    from ante.broker.exceptions import TokenRateLimitError

    connected_broker = AsyncMock()
    connected_broker.connect = AsyncMock()
    connected_broker.websocket_url = None
    state = {"fails": 1}

    async def _get_broker(account_id: str) -> Any:
        if state["fails"] > 0:
            state["fails"] -= 1
            raise TokenRateLimitError("x", error_code="EGW00133")
        return connected_broker

    s = _services()
    s.account_service.get_broker = AsyncMock(side_effect=_get_broker)
    s.account_service.list = AsyncMock(return_value=[_account("live-1")])
    _stub_init_gateway_followups(s, monkeypatch)

    slept: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(main_module.asyncio, "sleep", _fake_sleep)

    await main_module._init_gateway(s)

    # 1 실패 + 1 성공 = get_broker 2회, backoff 1회.
    assert s.account_service.get_broker.await_count == 2
    assert slept == [60]
    # 둘째 attempt 성공 → broker_ready.
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.BROKER)


# ── #2804: 스트림 연동의 조립 조건과 주소 ──────────────────────────────────


def _ws_broker(url: str | None) -> Any:
    broker = AsyncMock()
    broker.connect = AsyncMock()
    broker.websocket_url = url
    return broker


async def _stop_stream_integrations(s: Any) -> None:
    for integration in list(s.stream_integrations.values()):
        await integration.stop()


def _stream_stage_ids(mock: Any) -> list[str]:
    return [c.args[0] for c in mock.call_args_list]


@pytest.mark.asyncio
async def test_init_gateway_registers_stream_for_live_kis_with_adapter_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2804 (a): LIVE kis-domestic 계좌는 어댑터의 websocket_url로 등록된다."""
    url = "ws://ops.koreainvestment.com:31000"
    s = _services(brokers={"live-1": _ws_broker(url)})
    s.eventbus.subscribe = MagicMock()
    s.account_service.list = AsyncMock(return_value=[_account("live-1")])
    _stub_init_gateway_followups(s, monkeypatch)

    await main_module._init_gateway(s)
    try:
        assert list(s.stream_integrations) == ["live-1"]
        assert [c.websocket_url for c in _FakeKISStreamClient.instances] == [url]
        assert [c.account_id for c in _FakeKISStreamClient.instances] == ["live-1"]
        assert _FakeKISStreamClient.instances[0].subscribe_execution_calls == 0
    finally:
        await _stop_stream_integrations(s)
    assert _FakeKISStreamClient.instances[0].disconnected


@pytest.mark.asyncio
async def test_init_gateway_skips_stream_for_exempt_accounts_without_broker_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2804 (b): 가상·test·mock 계좌는 스트림이 없고 브로커도 조회하지 않는다."""
    s = _services()
    s.eventbus.subscribe = MagicMock()
    accounts = [
        _account("virt-kis", trading_mode=TradingMode.VIRTUAL),
        _account("test", broker_type="test", trading_mode=TradingMode.VIRTUAL),
        _account("mock", broker_type="mock", trading_mode=TradingMode.VIRTUAL),
    ]
    s.account_service.list = AsyncMock(return_value=accounts)
    _stub_init_gateway_followups(s, monkeypatch)

    await main_module._init_gateway(s)

    assert s.stream_integrations == {}
    assert _FakeKISStreamClient.instances == []
    assert s.account_service.get_broker.call_args_list == []
    assert s.account_service.get_cached_broker.call_args_list == []


@pytest.mark.asyncio
async def test_init_gateway_skips_stream_when_adapter_has_no_websocket_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2804 (c): 어댑터의 websocket_url이 None이면 등록하지 않는다."""
    s = _services(brokers={"live-1": _ws_broker(None)})
    s.eventbus.subscribe = MagicMock()
    s.account_service.list = AsyncMock(
        return_value=[_account("live-1", broker_type="test")]
    )
    _stub_init_gateway_followups(s, monkeypatch)

    await main_module._init_gateway(s)

    assert s.stream_integrations == {}
    assert _FakeKISStreamClient.instances == []


@pytest.mark.asyncio
async def test_init_gateway_stream_connect_timeout_leaves_only_that_account_rest(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#2804 (d): 한 계좌의 connect 시간 초과는 그 계좌만 미등록·경고·알림 1건."""
    import logging

    from ante.eventbus.events import NotificationEvent

    s = _services(
        brokers={
            "live-a": _ws_broker("ws://ops.koreainvestment.com:21000"),
            "live-b": _ws_broker("ws://ops.koreainvestment.com:21000"),
        }
    )
    s.eventbus.subscribe = MagicMock()
    s.account_service.list = AsyncMock(
        return_value=[_account("live-a"), _account("live-b")]
    )
    _stub_init_gateway_followups(s, monkeypatch)
    _FakeKISStreamClient.connect_errors = {"live-a": TimeoutError()}

    with caplog.at_level(logging.WARNING, logger="ante.main"):
        await main_module._init_gateway(s)
    try:
        assert list(s.stream_integrations) == ["live-b"]
        failures = [
            r
            for r in caplog.records
            if r.getMessage() == "StreamIntegration 초기화 실패: account=live-a"
        ]
        assert len(failures) == 1
        notifications = [
            c.args[0]
            for c in s.eventbus.publish.await_args_list
            if isinstance(c.args[0], NotificationEvent)
            and c.args[0].title == "실시간 시세 연결 실패"
        ]
        assert len(notifications) == 1
        assert "live-a" in notifications[0].message
        assert "스탑 주문은 발동하지 않" in notifications[0].message
        assert "1분마다 다시 시도" in notifications[0].message
    finally:
        await _stop_stream_integrations(s)


@pytest.mark.asyncio
async def test_init_gateway_not_ready_live_skips_stream_broker_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2804 (e): not_ready LIVE 계좌는 스트림 단계에서 브로커를 조회하지 않는다."""
    s = _services(brokers={"live-down": RuntimeError("conn refused")})
    s.eventbus.subscribe = MagicMock()
    s.account_service.list = AsyncMock(return_value=[_account("live-down")])
    _stub_init_gateway_followups(s, monkeypatch)

    await main_module._init_gateway(s)

    assert not s.runtime_readiness.is_ready("live-down", ReadinessFlag.BROKER)
    assert _stream_stage_ids(s.account_service.get_broker) == ["live-down"]
    assert s.account_service.get_cached_broker.call_args_list == []
    assert s.stream_integrations == {}
    assert _FakeKISStreamClient.instances == []


# ── #2399 Codex P2(attempt 2): 후속 broker-backed init 에서 not_ready 계좌 skip ─


def test_broker_ready_init_accounts_excludes_not_ready_live() -> None:
    """broker not_ready LIVE 계좌는 후속 init 대상에서 제외되고, 후속 flag 가
    mark_not_ready(self-healing 픽업)된다. 면제·broker_ready LIVE 는 유지."""
    s = _services()
    not_ready_live = _account("live-down")
    ready_live = _account("live-ok")
    virtual = _account("kv", trading_mode=TradingMode.VIRTUAL)
    test_acc = _account("test", broker_type="test", trading_mode=TradingMode.VIRTUAL)
    # connect 단계 결과 모사: live-down 만 broker not_ready, live-ok 는 ready.
    s.runtime_readiness.mark_not_ready("live-down", ReadinessFlag.BROKER, "EGW00133")
    s.runtime_readiness.mark_ready("live-ok", ReadinessFlag.BROKER)
    # virtual/test 는 broker 면제(no-op ready).
    s.runtime_readiness.mark_ready("kv", ReadinessFlag.BROKER)
    s.runtime_readiness.mark_ready("test", ReadinessFlag.BROKER)

    kept = main_module._broker_ready_init_accounts(
        s, [not_ready_live, ready_live, virtual, test_acc]
    )

    kept_ids = [a.account_id for a in kept]
    # broker not_ready LIVE 만 제외, 나머지(broker_ready LIVE·virtual·test) 유지.
    assert kept_ids == ["live-ok", "kv", "test"]
    # 제외된 LIVE 의 후속 flag 는 명시 not_ready(self-healing 픽업·fail-closed).
    for flag in (
        ReadinessFlag.TREASURY_SYNC,
        ReadinessFlag.FILL_RECONCILE,
        ReadinessFlag.RECONCILE,
    ):
        assert not s.runtime_readiness.is_ready("live-down", flag)
        assert (
            s.runtime_readiness.get_reason("live-down", flag)
            == "broker_not_ready_startup"
        )


def test_broker_not_ready_live_helper_semantics() -> None:
    """_broker_not_ready_live: broker not_ready LIVE 만 True, virtual/test·
    broker_ready LIVE 는 False. registry 미주입이면 항상 False(기존 동작 보존)."""
    s = _services()
    s.runtime_readiness.mark_not_ready("live-down", ReadinessFlag.BROKER, "EGW00133")
    s.runtime_readiness.mark_ready("live-ok", ReadinessFlag.BROKER)

    assert main_module._broker_not_ready_live(s, _account("live-down")) is True
    assert main_module._broker_not_ready_live(s, _account("live-ok")) is False
    # virtual/test 는 broker 면제 → 항상 False(broker 무관 단계 보존).
    assert (
        main_module._broker_not_ready_live(
            s, _account("kv", trading_mode=TradingMode.VIRTUAL)
        )
        is False
    )
    assert (
        main_module._broker_not_ready_live(
            s, _account("t", broker_type="test", trading_mode=TradingMode.VIRTUAL)
        )
        is False
    )
    # registry 미주입(partial wiring) → False(전 계좌 처리 보존).
    s.runtime_readiness = None
    assert main_module._broker_not_ready_live(s, _account("live-down")) is False


def _stub_init_gateway_infra_only(s: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """treasury/fill/reconcile 는 **실제 실행**하고, 주변 인프라(stream·instruments·
    context·outbox·daily·self-healing)만 noop 으로 깐다. P2 회귀(후속 broker-backed
    init 의 get_broker 추가 호출 여부)를 end-to-end 로 관측하기 위함."""

    async def _noop(*a: Any, **k: Any) -> None:
        return None

    def _noop_sync(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(main_module, "_sync_instruments", _noop)
    monkeypatch.setattr(main_module, "_init_stream_integration", _noop)
    monkeypatch.setattr(main_module, "_init_context_factory", _noop_sync)
    monkeypatch.setattr(main_module, "_init_fill_outbox_publisher", _noop)
    monkeypatch.setattr(main_module, "_init_daily_report_scheduler", _noop)
    monkeypatch.setattr(main_module, "_start_readiness_self_healing", _noop_sync)
    monkeypatch.setattr(main_module, "_start_stream_retry", _noop_sync)
    # #2405: _init_gateway 가 create_task 로 띄우는 세션 만료 루프를 중립화한다.
    # 실루프는 ``while True: await asyncio.sleep(60)`` 이라 prod 에선 정상이나,
    # EGW00133 backoff 검증을 위해 asyncio.sleep 을 patch 하는 테스트에서는
    # no-op sleep + check_session_expiry 미보유 더블이 tight spin 을 만든다.
    monkeypatch.setattr(main_module, "_stop_session_expiry_loop", _noop)

    class _FakeStopOrderManager:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            pass

    class _FakeGateway:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            pass

        def pending_submits(self, bot_id: str) -> list[str]:
            return []

    import ante.gateway as gateway_mod
    import ante.gateway.stop_order as stop_order_mod

    monkeypatch.setattr(gateway_mod, "APIGateway", _FakeGateway)
    monkeypatch.setattr(stop_order_mod, "StopOrderManager", _FakeStopOrderManager)
    s.performance_tracker = None
    s.trade_recorder = None
    s.position_history = None
    s.fill_outbox_publisher = None
    s.virtual_executor = SimpleNamespace(_gateway=None)
    s.bot_manager = SimpleNamespace(
        _context_factory=None,
        set_stop_order_manager=lambda _manager: None,
        set_pending_submits=lambda _reader: None,
    )
    # treasury 는 실제 _init_treasury_sync 가 쓰므로 reserve-price-resolver 주입
    # 블록(_init_gateway 후반)도 통과하도록 더블에 메서드를 추가한다.
    existing_treasury = s.treasury_manager
    s.treasury_manager = SimpleNamespace(
        get=existing_treasury.get,
        set_order_reserve_price_resolver=lambda account_id, resolver: None,
    )


@pytest.mark.asyncio
async def test_init_gateway_not_ready_live_no_extra_get_broker_in_followups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2399 Codex P2(attempt 2) 핵심 회귀 락: startup connect 에서 EGW00133 소진으로
    broker not_ready 가 된 LIVE 계좌는, 후속 broker-backed init(treasury LIVE sync·
    fill recovery·reconcile·stream)에서 ``get_broker`` 를 **추가 호출하지 않는다**.

    startup 전체에서 그 계좌 get_broker 시도는 connect 단계 bounded retry 횟수뿐
    (후속 0). 이전엔 후속 단계가 또 get_broker 를 호출해 EGW00133 1/min 제한을
    재타격했다(T4 단일 cadence 위반).

    connected_count>0 을 만들기 위해 정상 LIVE(live-ok)도 1개 둔다(이게 있어야
    fill/reconcile init 의 connected_count 가드가 통과해 후속 단계가 실행된다).
    """
    from ante.broker.exceptions import TokenRateLimitError
    from ante.broker.kis import DEFAULT_MAX_RETRIES_AUTH

    ok_broker = AsyncMock()
    ok_broker.connect = AsyncMock()

    async def _get_broker(account_id: str) -> Any:
        if account_id == "live-down":
            raise TokenRateLimitError("x", error_code="EGW00133")
        return ok_broker

    s = _services()
    s.account_service.get_broker = AsyncMock(side_effect=_get_broker)
    s.account_service.list = AsyncMock(
        return_value=[_account("live-ok"), _account("live-down")]
    )
    _stub_init_gateway_infra_only(s, monkeypatch)

    slept: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(main_module.asyncio, "sleep", _fake_sleep)

    await main_module._init_gateway(s)

    # live-down get_broker 호출 = connect 단계 bounded retry(1 + MAX_RETRIES)뿐.
    # 후속 단계(treasury/fill/reconcile/stream)는 추가 호출 0(P2 핵심).
    down_calls = [
        c
        for c in s.account_service.get_broker.call_args_list
        if c.args[0] == "live-down"
    ]
    assert len(down_calls) == DEFAULT_MAX_RETRIES_AUTH + 1, (
        f"live-down get_broker 후속 추가 호출 발생(T4 위반): {len(down_calls)}건"
    )
    # backoff 도 단일 cadence(connect 단계)뿐.
    assert len(slept) == DEFAULT_MAX_RETRIES_AUTH
    # live-down 은 broker not_ready 유지 + 후속 flag 도 not_ready(self-healing 위임).
    assert not s.runtime_readiness.is_ready("live-down", ReadinessFlag.BROKER)
    assert not s.runtime_readiness.is_ready("live-down", ReadinessFlag.TREASURY_SYNC)
    assert not s.runtime_readiness.is_ready("live-down", ReadinessFlag.FILL_RECONCILE)
    assert not s.runtime_readiness.is_ready("live-down", ReadinessFlag.RECONCILE)
    # not_ready LIVE 는 broker-backed 스케줄러 미등록(self-healing 이 회복 시 등록).
    assert "live-down" not in s.fill_schedulers
    assert "live-down" not in s.reconcile_schedulers

    # broker_ready 성공 LIVE(live-ok)는 후속 init 정상 처리(skip 아님).
    assert s.runtime_readiness.is_ready("live-ok", ReadinessFlag.BROKER)
    assert s.runtime_readiness.is_ready("live-ok", ReadinessFlag.TREASURY_SYNC)
    assert s.runtime_readiness.is_ready("live-ok", ReadinessFlag.FILL_RECONCILE)
    assert s.runtime_readiness.is_ready("live-ok", ReadinessFlag.RECONCILE)
    assert "live-ok" in s.fill_schedulers
    assert "live-ok" in s.reconcile_schedulers


@pytest.mark.asyncio
async def test_init_gateway_virtual_treasury_unaffected_by_not_ready_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2399 Codex P2: broker not_ready LIVE 계좌가 있어도 virtual 계좌의 treasury
    sync(broker=None)는 영향 없이 계속 처리된다(면제 계좌는 _broker_not_ready_live
    가 항상 False → 후속 init 대상 유지)."""
    from ante.broker.exceptions import TokenRateLimitError

    async def _get_broker(account_id: str) -> Any:
        if account_id == "live-down":
            raise TokenRateLimitError("x", error_code="EGW00133")
        broker = AsyncMock()
        broker.connect = AsyncMock()
        return broker

    s = _services()
    s.account_service.get_broker = AsyncMock(side_effect=_get_broker)
    s.account_service.list = AsyncMock(
        return_value=[
            _account("live-ok"),
            _account("live-down"),
            _account("kv", trading_mode=TradingMode.VIRTUAL),
        ]
    )
    _stub_init_gateway_infra_only(s, monkeypatch)
    monkeypatch.setattr(main_module.asyncio, "sleep", AsyncMock())

    await main_module._init_gateway(s)

    # virtual 계좌 treasury sync 는 정상(broker 무관, not_ready LIVE 영향 없음).
    assert s.runtime_readiness.is_ready("kv", ReadinessFlag.TREASURY_SYNC)
    # virtual 은 broker 면제 get_broker 미호출(treasury VIRTUAL 분기는 broker=None).
    kv_calls = [
        c for c in s.account_service.get_broker.call_args_list if c.args[0] == "kv"
    ]
    assert kv_calls == []


@pytest.mark.asyncio
async def test_init_gateway_not_ready_live_picked_up_by_self_healing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2399 Codex P2: startup 에서 skip 된 not_ready LIVE 계좌를 self-healing 이
    broker 회복 시 픽업해 treasury/fill/reconcile 을 재등록한다(#2398 경로 정합).

    startup 직후 상태(broker/treasury/fill/reconcile 모두 not_ready)에서
    _self_healing_recover_account 를 직접 구동(broker 회복 성공)하면 전 flag 가
    ready 로 전이하고 스케줄러가 등록됨을 잠근다.
    """
    s = _services()  # 기본 get_broker = connect 성공 broker(회복 가능).
    account = _account("live-down")
    # startup skip 결과 상태 재현: 후속 flag 까지 모두 not_ready.
    s.runtime_readiness.mark_not_ready("live-down", ReadinessFlag.BROKER, "EGW00133")
    s.runtime_readiness.mark_not_ready(
        "live-down", ReadinessFlag.TREASURY_SYNC, "broker_not_ready_startup"
    )
    s.runtime_readiness.mark_not_ready(
        "live-down", ReadinessFlag.FILL_RECONCILE, "broker_not_ready_startup"
    )
    s.runtime_readiness.mark_not_ready(
        "live-down", ReadinessFlag.RECONCILE, "broker_not_ready_startup"
    )

    recovered = await main_module._self_healing_recover_account(s, account)

    assert recovered is True
    # broker 회복 → 전 flag ready 전이 + 스케줄러 등록(#2398 재등록 경로).
    assert s.runtime_readiness.is_ready("live-down", ReadinessFlag.BROKER)
    assert s.runtime_readiness.is_ready("live-down", ReadinessFlag.TREASURY_SYNC)
    assert s.runtime_readiness.is_ready("live-down", ReadinessFlag.FILL_RECONCILE)
    assert s.runtime_readiness.is_ready("live-down", ReadinessFlag.RECONCILE)
    assert "live-down" in s.fill_schedulers
    assert "live-down" in s.reconcile_schedulers


# ── #2398 gate reader allowlist + SSOT-위반 금지 ───────────────────────────


def test_gate_reader_allowlist_and_no_ssot_violation() -> None:
    """#2398 active-order gate reader 를 허용 allowlist 로만 한정하고, SSOT
    위반(스케줄러 dict 직접 read / is_ready raw flag 로 active gate 판단)을 금지한다.

    (#2397 의 ``test_observe_only_no_gate_reader_in_consumers`` 를 gate 도입에
    맞춰 전환한 회귀 락.)

    허용 consumer = 3계층(+G9 backstop) gate + gate 헬퍼 SSOT + manager/main
    pass-through:
      - ``account/gate.py`` (gate 헬퍼 SSOT), ``account/readiness.py`` (registry
        정의), ``account/__init__.py`` (re-export)
      - ``rule/engine.py`` (계층1), ``treasury/treasury.py`` (계층2),
        ``gateway/gateway.py`` (계층3), ``bot/providers/virtual.py`` (G9 backstop)
      - ``rule/manager.py``·``treasury/manager.py``·``main.py`` (pass-through)

    금지:
      - 허용 외 consumer 가 ``active_trading_ready`` / ``runtime_readiness`` /
        ``active_trading_blocked`` 를 직접 조회.
      - **어떤 consumer 든** ``fill_schedulers`` / ``reconcile_schedulers`` 를
        직접 read 하여 active gate 판단(registry SSOT 우회 — D-ACC-09 §1).
    """
    import pathlib

    src_root = pathlib.Path(main_module.__file__).resolve().parent

    allowed_readers = {
        src_root / "account" / "gate.py",
        src_root / "account" / "readiness.py",
        src_root / "account" / "__init__.py",
        src_root / "main.py",
        src_root / "rule" / "engine.py",
        src_root / "rule" / "manager.py",
        src_root / "treasury" / "treasury.py",
        src_root / "treasury" / "manager.py",
        src_root / "gateway" / "gateway.py",
        src_root / "bot" / "providers" / "virtual.py",
    }

    reader_tokens = (
        "active_trading_ready",
        "active_trading_blocked",
        "runtime_readiness",
    )
    # SSOT 우회 금지: 스케줄러 dict 를 직접 read 해 active gate 를 판단하는 consumer.
    # registry(account/readiness.py) 와 등록자(main.py) 만 이 dict 들을 만진다.
    scheduler_dict_owners = {
        src_root / "account" / "readiness.py",
        src_root / "main.py",
    }
    scheduler_dict_tokens = ("fill_schedulers", "reconcile_schedulers")

    reader_offenders: list[str] = []
    scheduler_offenders: list[str] = []
    for py in src_root.rglob("*.py"):
        text = py.read_text(encoding="utf-8")
        if py not in allowed_readers and any(t in text for t in reader_tokens):
            reader_offenders.append(str(py.relative_to(src_root)))
        if py not in scheduler_dict_owners and any(
            t in text for t in scheduler_dict_tokens
        ):
            scheduler_offenders.append(str(py.relative_to(src_root)))

    assert reader_offenders == [], (
        "gate reader allowlist 위반 — 허용 외 모듈이 readiness 를 직접 조회한다: "
        f"{reader_offenders}"
    )
    assert scheduler_offenders == [], (
        "SSOT 위반 — consumer 가 스케줄러 dict 를 직접 read 한다(registry 우회): "
        f"{scheduler_offenders}"
    )


def test_main_active_trading_ready_only_in_self_healing() -> None:
    """observe-only — main 은 readiness 를 mark 하고, ``active_trading_ready`` 는
    **self-healing retry-targeting 에만** 쓴다(주문 차단 gate 아님). 주문 경로
    consumer(gateway/rule/treasury) gate 부재는
    ``test_observe_only_no_gate_reader_in_consumers`` 가 잠근다.
    """
    import pathlib

    main_src = pathlib.Path(main_module.__file__).resolve()
    lines = main_src.read_text(encoding="utf-8").splitlines()
    def_idx = [
        i
        for i, ln in enumerate(lines)
        if ln.startswith("def ") or ln.startswith("async def ")
    ]

    def enclosing_def(idx: int) -> str:
        prev = [d for d in def_idx if d <= idx]
        return lines[prev[-1]] if prev else ""

    # ``.active_trading_ready(`` 호출이 있다면 전부 self-healing 함수 내부여야 한다.
    for i, line in enumerate(lines):
        if ".active_trading_ready(" in line:
            enc = enclosing_def(i)
            assert (
                "_self_healing_recover_account" in enc
                or "_readiness_self_healing_loop" in enc
            ), f"active_trading_ready outside self-healing: {enc!r}"


def test_self_healing_loop_targets_non_broker_readiness() -> None:
    """Codex P1 회귀: self-healing pending 필터가 broker_ready 만이 아니라
    active_trading_ready(비면제 전 플래그) 기준이어야, broker 회복 후 fill/
    reconcile/treasury 실패 계좌가 burst 대상에서 빠지지 않는다(영구 차단 방지).

    소스 계약 락: ``_readiness_self_healing_loop`` 의 pending 필터는
    ``active_trading_ready`` 를 호출하고 ``is_ready(.., BROKER)`` 단독으로
    필터하지 않는다.
    """
    import pathlib

    main_src = pathlib.Path(main_module.__file__).resolve()
    lines = main_src.read_text(encoding="utf-8").splitlines()
    start = next(
        i
        for i, ln in enumerate(lines)
        if "_readiness_self_healing_loop" in ln
        and ln.lstrip().startswith(("def ", "async def "))
    )
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i].startswith(("def ", "async def "))
        ),
        len(lines),
    )
    body = "\n".join(lines[start:end])
    assert "active_trading_ready" in body, (
        "self-healing pending 필터가 active_trading_ready 기준이어야 함(Codex P1)"
    )


def test_self_healing_recover_respects_disabled_reconcile() -> None:
    """Codex P2 회귀: self-healing 회복 경로(_self_healing_recover_account)는
    reconcile.enabled=false 를 존중해, 운영자가 끈 reconcile 을 회복 시 다시
    켜지 않는다(reconcile_enabled 분기 + _register_reconcile_scheduler_for_account
    조건부 호출).
    """
    import pathlib

    main_src = pathlib.Path(main_module.__file__).resolve()
    lines = main_src.read_text(encoding="utf-8").splitlines()
    start = next(
        i
        for i, ln in enumerate(lines)
        if "_self_healing_recover_account" in ln
        and ln.lstrip().startswith(("def ", "async def "))
    )
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i].startswith(("def ", "async def "))
        ),
        len(lines),
    )
    body = "\n".join(lines[start:end])
    assert "reconcile_enabled" in body, (
        "회복 경로가 reconcile.enabled 를 존중해야 함(Codex P2)"
    )


# ── #2540 S3: 회복 경로·burst 의 잠기지 않은 제약 ───────────────────────────────


def _recording_treasury(s: Any) -> list[dict[str, Any]]:
    """start_sync 호출마다 인자와 그때의 BROKER readiness 를 기록하는 Treasury 더블."""
    starts: list[dict[str, Any]] = []

    async def _stop_sync() -> None:
        return None

    def _start_sync(**kwargs: Any) -> None:
        starts.append(
            {
                **kwargs,
                "broker_ready_at_start": s.runtime_readiness.is_ready(
                    "live-1", ReadinessFlag.BROKER
                ),
            }
        )

    treasury = SimpleNamespace(
        start_sync=_start_sync,
        stop_sync=_stop_sync,
        set_account_info=lambda **kwargs: None,
    )
    s.treasury_manager = SimpleNamespace(get=lambda account_id: treasury)
    return starts


def _live_broker() -> Any:
    async def _noop() -> None:
        return None

    return SimpleNamespace(connect=_noop, account_no="", is_paper=False)


def _mark(s: Any, account_id: str, *ready: ReadinessFlag) -> None:
    for flag in ready:
        s.runtime_readiness.mark_ready(account_id, flag)


@pytest.mark.asyncio
async def test_self_healing_reregisters_fill_when_only_fill_not_ready() -> None:
    """broker 는 ready 이고 fill_reconcile 만 not_ready 여도 회복이 fill 스케줄러를
    다시 등록해 계좌를 ready 로 되돌린다."""
    s = _services()
    account = _account("live-1")
    _mark(
        s,
        "live-1",
        ReadinessFlag.BROKER,
        ReadinessFlag.TREASURY_SYNC,
        ReadinessFlag.RECONCILE,
    )
    s.runtime_readiness.mark_not_ready(
        "live-1", ReadinessFlag.FILL_RECONCILE, "catch_up_poll_failed"
    )

    recovered = await main_module._self_healing_recover_account(s, account)

    assert recovered is True
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.FILL_RECONCILE)
    assert [f.account_id for f in _FakeFillScheduler.instances] == ["live-1"]
    assert _FakeFillScheduler.instances[0].started is True


@pytest.mark.asyncio
async def test_self_healing_reregisters_reconcile_when_only_reconcile_not_ready() -> (
    None
):
    """broker 는 ready 이고 reconcile 만 not_ready 여도 회복이 reconcile 스케줄러를
    다시 등록해 계좌를 ready 로 되돌린다."""
    s = _services()
    account = _account("live-1")
    _mark(
        s,
        "live-1",
        ReadinessFlag.BROKER,
        ReadinessFlag.TREASURY_SYNC,
        ReadinessFlag.FILL_RECONCILE,
    )
    s.runtime_readiness.mark_not_ready(
        "live-1", ReadinessFlag.RECONCILE, "scheduler_start_failed"
    )

    recovered = await main_module._self_healing_recover_account(s, account)

    assert recovered is True
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.RECONCILE)
    assert [r.account_id for r in _FakeReconcileScheduler.instances] == ["live-1"]
    assert _FakeReconcileScheduler.instances[0].started is True
    assert _FakeFillScheduler.instances == []


@pytest.mark.asyncio
async def test_self_healing_resyncs_ready_treasury_on_broker_recovery() -> None:
    """treasury_sync 가 ready 여도 broker 가 방금 회복되면 새 broker 로 재동기화한다."""
    broker = _live_broker()
    s = _services(brokers={"live-1": broker})
    starts = _recording_treasury(s)
    account = _account("live-1")
    _mark(
        s,
        "live-1",
        ReadinessFlag.TREASURY_SYNC,
        ReadinessFlag.FILL_RECONCILE,
        ReadinessFlag.RECONCILE,
    )
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")

    await main_module._self_healing_recover_account(s, account)

    assert [start["broker"] for start in starts] == [broker]
    assert starts[0]["trading_mode"] == "live"


@pytest.mark.asyncio
async def test_self_healing_keeps_ready_treasury_without_broker_recovery() -> None:
    """broker 가 계속 ready 였고 treasury_sync 도 ready 면, 다른 플래그를 회복하는
    동안 treasury 를 다시 동기화하지 않는다."""
    s = _services(brokers={"live-1": _live_broker()})
    starts = _recording_treasury(s)
    account = _account("live-1")
    _mark(
        s,
        "live-1",
        ReadinessFlag.BROKER,
        ReadinessFlag.TREASURY_SYNC,
        ReadinessFlag.RECONCILE,
    )
    s.runtime_readiness.mark_not_ready(
        "live-1", ReadinessFlag.FILL_RECONCILE, "catch_up_poll_failed"
    )

    recovered = await main_module._self_healing_recover_account(s, account)

    assert recovered is True
    assert [f.account_id for f in _FakeFillScheduler.instances] == ["live-1"]
    assert starts == []


@pytest.mark.asyncio
async def test_self_healing_marks_broker_ready_after_treasury_resync() -> None:
    """broker 회복 때 treasury 재동기화가 도는 동안 broker_ready 는 아직 not_ready
    이고, 재동기화가 끝난 뒤에 ready 가 된다."""
    s = _services(brokers={"live-1": _live_broker()})
    starts = _recording_treasury(s)
    account = _account("live-1")
    _mark(
        s,
        "live-1",
        ReadinessFlag.TREASURY_SYNC,
        ReadinessFlag.FILL_RECONCILE,
        ReadinessFlag.RECONCILE,
    )
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")

    await main_module._self_healing_recover_account(s, account)

    assert [start["broker_ready_at_start"] for start in starts] == [False]
    assert s.runtime_readiness.is_ready("live-1", ReadinessFlag.BROKER)


def _burst_config(*, interval: int, attempts: int) -> Any:
    values = {
        "readiness.self_healing_interval_seconds": interval,
        "readiness.self_healing_max_attempts_per_burst": attempts,
        "readiness.self_healing_backoff_base_seconds": 5,
        "readiness.self_healing_backoff_max_seconds": 60,
    }
    return SimpleNamespace(get=lambda key, default=None: values.get(key, default))


def _sleep_until_interval(
    monkeypatch: pytest.MonkeyPatch, interval: int, *, bursts: int = 1
) -> list[float]:
    """asyncio.sleep 을 기록하는 가짜로 바꾼다. 실제로 이벤트 루프에 양보하고,
    burst 사이 대기(``interval``)를 ``bursts`` 번째 만나면 루프를 끝낸다."""
    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def _fake_sleep(delay: float) -> None:
        delays.append(delay)
        if delays.count(interval) >= bursts:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(main_module.asyncio, "sleep", _fake_sleep)
    return delays


@pytest.mark.asyncio
async def test_self_healing_egw00133_ends_burst_after_one_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EGW00133 이면 그 계좌의 burst 를 끊어(backoff 없이) burst 당 connect 시도가
    1회이고, 다음 burst 에서 다시 시도한다."""
    from ante.broker.exceptions import TokenRateLimitError

    s = _services(brokers={"live-1": TokenRateLimitError("x", error_code="EGW00133")})
    s.config = _burst_config(interval=77, attempts=5)
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "EGW00133")
    delays = _sleep_until_interval(monkeypatch, 77, bursts=2)

    with pytest.raises(asyncio.CancelledError):
        await main_module._readiness_self_healing_loop(s, [_account("live-1")])

    assert s.account_service.get_broker.await_count == 2
    assert delays == [77, 77]


@pytest.mark.asyncio
async def test_self_healing_burst_skips_backoff_after_last_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """burst 안 attempt 사이에만 backoff 를 두고, 마지막 attempt 뒤에는 바로 burst
    사이 대기로 넘어간다."""
    s = _services(brokers={"live-1": RuntimeError("connect refused")})
    s.config = _burst_config(interval=77, attempts=3)
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")
    delays = _sleep_until_interval(monkeypatch, 77)

    with pytest.raises(asyncio.CancelledError):
        await main_module._readiness_self_healing_loop(s, [_account("live-1")])

    assert s.account_service.get_broker.await_count == 3
    assert delays == [5, 10, 77]


@pytest.mark.asyncio
async def test_init_treasury_sync_binds_each_virtual_resolver_to_its_account() -> None:
    """가상 계좌마다 만든 price resolver 는 루프가 끝난 뒤에도 자기 계좌로 조회한다."""
    s = _services()
    resolvers: dict[str, Any] = {}

    def _treasury(account_id: str) -> Any:
        async def _stop_sync() -> None:
            return None

        def _start_sync(**kwargs: Any) -> None:
            resolvers[account_id] = kwargs["price_resolver"]

        return SimpleNamespace(
            start_sync=_start_sync,
            stop_sync=_stop_sync,
            set_account_info=lambda **kwargs: None,
        )

    treasuries = {account_id: _treasury(account_id) for account_id in ("kv-1", "kv-2")}
    s.treasury_manager = SimpleNamespace(get=lambda account_id: treasuries[account_id])
    asked: list[str] = []

    async def _price(symbol: str, *, account_id: str) -> float:
        asked.append(account_id)
        return 1.0

    s.api_gateway = SimpleNamespace(get_current_price=_price)
    accounts = [
        _account("kv-1", trading_mode=TradingMode.VIRTUAL),
        _account("kv-2", trading_mode=TradingMode.VIRTUAL),
    ]

    await main_module._init_treasury_sync(s, accounts)
    await resolvers["kv-1"]("005930")
    await resolvers["kv-2"]("005930")

    assert asked == ["kv-1", "kv-2"]


# ── reconcile 주기 기동 검사 ↔ 읽는 자리의 켜짐 판정 일치 ─────────────────


_NOT_READ = object()

_RECONCILE_SECTIONS: list[object] = [
    5,
    "on",
    [],
    {},
    {"interval_seconds": 0},
    {"interval_seconds": None},
    {"interval_seconds": "60"},
    {"enabled": True},
    {"enabled": True, "interval_seconds": 0},
    {"enabled": "false", "interval_seconds": 0},
    {"enabled": "yes", "interval_seconds": 0},
    {"enabled": 1, "interval_seconds": -5},
    {"enabled": False, "interval_seconds": 0},
    {"enabled": False, "interval_seconds": "abc"},
    {"enabled": 0, "interval_seconds": 0},
    {"enabled": "", "interval_seconds": 0},
    {"enabled": None, "interval_seconds": 0},
    {"enabled": False},
    {"enabled": True, "interval_seconds": 60},
]


def _reconcile_services(
    monkeypatch: pytest.MonkeyPatch, section: object
) -> tuple[Any, Any, list[Any]]:
    from ante.config.config import Config

    s = _services()
    s.config = Config(static={"reconcile": section}, secrets={})
    account = _account("live-1")
    s.account_service.list = AsyncMock(return_value=[account])
    s.runtime_readiness.mark_ready("live-1", ReadinessFlag.BROKER)
    seen: list[Any] = []

    async def _register(
        _s: Any, _account: Any, _reconciler: Any, interval: Any
    ) -> bool:
        seen.append(interval)
        return True

    monkeypatch.setattr(
        main_module, "_register_reconcile_scheduler_for_account", _register
    )
    return s, account, seen


async def _interval_read_at_startup(
    monkeypatch: pytest.MonkeyPatch, section: object
) -> object:
    s, _unused, seen = _reconcile_services(monkeypatch, section)
    await main_module._init_reconcile_scheduler(s)
    return seen[0] if seen else _NOT_READ


async def _interval_read_at_self_healing(
    monkeypatch: pytest.MonkeyPatch, section: object
) -> object:
    s, account, seen = _reconcile_services(monkeypatch, section)
    _mark(s, "live-1", ReadinessFlag.FILL_RECONCILE, ReadinessFlag.TREASURY_SYNC)
    await main_module._self_healing_recover_account(s, account)
    return seen[0] if seen else _NOT_READ


@pytest.mark.asyncio
@pytest.mark.parametrize("section", _RECONCILE_SECTIONS, ids=repr)
async def test_reconcile_interval_validation_matches_both_reading_sites(
    monkeypatch: pytest.MonkeyPatch, section: object
) -> None:
    """기동 검사가 reconcile.interval_seconds 를 거부하는 설정은 기동·자가 복구가
    그 값을 실제로 읽고 그 값이 불량인 설정과 한 칸도 어긋나지 않는다."""
    from ante.config.config import Config, _is_positive_finite_number
    from ante.config.exceptions import ConfigError

    at_startup = await _interval_read_at_startup(monkeypatch, section)
    at_self_healing = await _interval_read_at_self_healing(monkeypatch, section)
    assert at_startup is at_self_healing or at_startup == at_self_healing

    try:
        Config(static={"reconcile": section}, secrets={}).validate()
    except ConfigError as exc:
        rejected = "reconcile.interval_seconds" in str(exc)
    else:
        rejected = False

    read_bad_value = at_startup is not _NOT_READ and not _is_positive_finite_number(
        at_startup
    )
    assert rejected is read_bad_value, (section, at_startup)


# ── 자가 복구 루프는 초 단위 값을 자르지 않는다 ──────────────────────────


def _record_sleeps(monkeypatch: pytest.MonkeyPatch, *, limit: int) -> list[float]:
    """asyncio.sleep 을 기록하는 가짜로 바꾸고 ``limit`` 번째 호출에서 루프를 끝낸다."""
    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def _fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) >= limit:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(main_module.asyncio, "sleep", _fake_sleep)
    return delays


@pytest.mark.asyncio
async def test_self_healing_sub_second_interval_waits_when_all_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """모든 계좌가 준비된 평시에 0.5초 주기는 0.5초를 기다린다(0으로 잘려 바쁜
    반복이 되지 않는다)."""
    from ante.config.config import Config

    s = _services()
    s.config = Config(
        static={"readiness": {"self_healing_interval_seconds": 0.5}}, secrets={}
    )
    s.runtime_readiness = SimpleNamespace(active_trading_ready=lambda *a, **k: True)
    delays = _record_sleeps(monkeypatch, limit=3)

    with pytest.raises(asyncio.CancelledError):
        await main_module._readiness_self_healing_loop(s, [_account("live-1")])

    assert delays == [0.5, 0.5, 0.5]


@pytest.mark.asyncio
async def test_self_healing_sub_second_backoff_is_not_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """버스트 안의 1초 미만 백오프와 주기도 그대로 기다린다."""
    from ante.config.config import Config

    s = _services(brokers={"live-1": RuntimeError("connect refused")})
    s.config = Config(
        static={
            "readiness": {
                "self_healing_interval_seconds": 0.5,
                "self_healing_backoff_base_seconds": 0.25,
                "self_healing_backoff_max_seconds": 0.75,
                "self_healing_max_attempts_per_burst": 3,
            }
        },
        secrets={},
    )
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")
    delays = _record_sleeps(monkeypatch, limit=3)

    with pytest.raises(asyncio.CancelledError):
        await main_module._readiness_self_healing_loop(s, [_account("live-1")])

    assert s.account_service.get_broker.await_count == 3
    assert delays == [0.25, 0.5, 0.5]


@pytest.mark.asyncio
async def test_self_healing_default_config_waits_are_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """기본 설정의 대기 순서(백오프 5·10·20·40, 주기 60)는 그대로다."""
    from ante.config.config import Config

    s = _services(brokers={"live-1": RuntimeError("connect refused")})
    s.config = Config(static={}, secrets={})
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "connect_failed")
    delays = _record_sleeps(monkeypatch, limit=5)

    with pytest.raises(asyncio.CancelledError):
        await main_module._readiness_self_healing_loop(s, [_account("live-1")])

    assert s.account_service.get_broker.await_count == 5
    assert delays == [5, 10, 20, 40, 60]
    assert all(type(d) is int for d in delays)


# ── #3337: 시세 연동 재시도의 대상과 태스크 ─────────────────────────────────


def _retry_services(monkeypatch: pytest.MonkeyPatch) -> Any:
    import ante.broker.kis_stream as kis_stream_mod
    from ante.eventbus.bus import EventBus
    from ante.gateway.cache import ResponseCache

    s = _services(brokers={"live-1": _ws_broker("ws://ops.koreainvestment.com:31000")})
    s.eventbus = EventBus()
    s.api_gateway = SimpleNamespace(_cache=ResponseCache())
    _FakeKISStreamClient.instances = []
    _FakeKISStreamClient.connect_errors = {}
    monkeypatch.setattr(kis_stream_mod, "KISStreamClient", _FakeKISStreamClient)
    return s


@pytest.mark.asyncio
async def test_stream_retry_skips_account_whose_broker_is_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """캐시된 어댑터가 있어도 증권사가 준비되지 않은 계좌는 재시도가 연동을 만들지
    않고, 준비되면 만든다."""
    s = _retry_services(monkeypatch)
    await s.account_service.get_broker("live-1")
    s.runtime_readiness.mark_not_ready("live-1", ReadinessFlag.BROKER, "reconnect")

    await main_module._retry_stream_integrations(s, [_account("live-1")])

    assert _FakeKISStreamClient.instances == []
    assert s.stream_integrations == {}

    s.runtime_readiness.mark_ready("live-1", ReadinessFlag.BROKER)
    await main_module._retry_stream_integrations(s, [_account("live-1")])
    try:
        assert list(s.stream_integrations) == ["live-1"]
        assert len(_FakeKISStreamClient.instances) == 1
    finally:
        await _stop_stream_integrations(s)


@pytest.mark.asyncio
async def test_stream_retry_skips_account_without_cached_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """캐시된 어댑터가 없으면 재시도는 어댑터를 만들지 않고 건너뛴다."""
    s = _retry_services(monkeypatch)
    s.runtime_readiness.mark_ready("live-1", ReadinessFlag.BROKER)

    await main_module._retry_stream_integrations(s, [_account("live-1")])

    assert s.account_service.get_broker.await_count == 0
    assert _FakeKISStreamClient.instances == []
    assert s.stream_integrations == {}


@pytest.mark.asyncio
async def test_stream_retry_task_starts_once_and_only_for_non_exempt_accounts() -> None:
    """재시도 태스크는 비면제 계좌가 있을 때만 뜨고, 떠 있으면 다시 띄우지 않는다."""
    s = _services()
    virtual = _account("kv", trading_mode=TradingMode.VIRTUAL)

    main_module._start_stream_retry(s, [virtual])
    assert s.stream_retry_task is None

    main_module._start_stream_retry(s, [virtual, _account("live-1")])
    task = s.stream_retry_task
    try:
        assert task is not None
        assert task.get_name() == "stream-integration-retry"
        main_module._start_stream_retry(s, [_account("live-1")])
        assert s.stream_retry_task is task
    finally:
        assert task is not None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_start_account_stream_empty_approval_key_is_a_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kis_stream_external_guard: Any,
) -> None:
    """#3418: 200인데 접속키가 빈 응답은 시작 실패다(거짓, 미등록)."""
    import json
    import logging

    import aiohttp

    from ante.broker.kis_stream import KISStreamClient
    from ante.gateway.cache import ResponseCache
    from tests.unit.test_kis_undecodable_body import MARKER, _Session

    body = json.dumps({"approval_key": "", "echo": MARKER}).encode()
    monkeypatch.setattr(
        aiohttp,
        "ClientSession",
        lambda *a, **k: _Session(200, body, "application/json"),
    )
    monkeypatch.setattr(
        KISStreamClient,
        "_get_approval_key",
        kis_stream_external_guard.original_get_approval_key,
    )
    s = _services(brokers={"live-1": _ws_broker("ws://ops.koreainvestment.com:31000")})
    s.eventbus.subscribe = MagicMock()
    s.eventbus.unsubscribe = MagicMock()
    s.api_gateway = SimpleNamespace(_cache=ResponseCache())
    await s.account_service.get_broker("live-1")

    with caplog.at_level(logging.WARNING, logger="ante.main"):
        started = await main_module._start_account_stream(s, _account("live-1"), None)
    try:
        assert started is False
        assert s.stream_integrations == {}
        assert "WebSocket 접속키 발급 실패: HTTP 200: 응답 본문 생략" in caplog.text
        assert MARKER not in caplog.text
    finally:
        await _stop_stream_integrations(s)


# ── #3818: 회복 알림의 기억은 그 기동의 것이다 ────────────────────────────────


async def test_restart_forgets_problems_announced_before() -> None:
    """앞 기동이 알린 문제에는 새 기동의 회복 알림이 없고, 앞 기동의 회복은 알린다."""

    def _boot() -> tuple[Any, list[str]]:
        s = _services()
        s.eventbus = EventBus()
        titles: list[str] = []
        s.eventbus.subscribe(NotificationEvent, lambda e: titles.append(e.title))
        s.runtime_readiness.mark_ready("live-1", ReadinessFlag.BROKER)
        return s, titles

    account = _account("live-1")
    old, old_titles = _boot()
    working = old.treasury_manager
    old.treasury_manager = SimpleNamespace(get=MagicMock(side_effect=KeyError))
    await main_module._init_treasury_sync(old, [account])
    assert old_titles == ["Treasury 잔고 동기화 실패"]

    new, new_titles = _boot()
    assert await main_module._self_healing_recover_account(new, account) is True
    assert new_titles == []

    old.treasury_manager = working
    assert await main_module._self_healing_recover_account(old, account) is True
    assert old_titles == ["Treasury 잔고 동기화 실패", "계좌 거래 준비 회복"]
