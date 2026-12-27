"""준비 면제, 기본 룰, 조회용 종목을 타입의 정의가 정한다 (#3894, D-ACC-09).

앞의 절은 이름으로 정하던 옛 판정을 글자 그대로 옮겨 두고 입력의 조합 전부에서
지금의 코드와 견준다. 옛 판정의 사본은 고치지 않는다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, call

import pytest

from ante import main as main_module
from ante.account.errors import (
    AccountReconcileNotApplicableError,
    InvalidBrokerTypeError,
)
from ante.account.gate import active_trading_blocked, not_ready_reason
from ante.account.models import Account, BrokerPreset, TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.account.readiness import (
    ALL_FLAGS,
    ReadinessFlag,
    RuntimeReadinessRegistry,
    is_flag_exempt,
)
from ante.account.service import AccountService
from ante.broker.registry import BROKER_REGISTRY
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import BalanceSyncedEvent, ConfigChangedEvent
from ante.rule.base import Rule
from ante.rule.config_update import account_rules_config_key
from ante.rule.defaults import resolve_effective_rules
from ante.rule.engine import RULE_REGISTRY, build_rules
from ante.rule.manager import RuleEngineManager
from ante.treasury.treasury import Treasury

REGISTERED = ("kis-domestic", "test", "mock")
UNREGISTERED = (
    "kis",
    "kis-overseas",
    "no-such-broker-3894",
    "",
    "KIS-Domestic",
    " test",
    "kis-domestic ",
    "mock-3894",
)
TYPES = (*REGISTERED, *UNREGISTERED)

STORED: tuple[Any, ...] = (
    None,
    [],
    [{"type": "trading_hours", "enabled": False}],
    [{"enabled": True, "type": "trading_hours", "allowed_hours": "10:00-11:00"}],
    [{"type": "position_size", "max_position_percent": 0.1}],
    ["trading_hours", {"type": "daily_loss_limit"}],
    [
        {"type": "trading_hours", "priority": 1},
        {"type": "trading_hours", "priority": 2},
    ],
)


# ── 옛 판정의 사본 ───────────────────────────────────────


def _old_is_flag_exempt(
    flag: ReadinessFlag, *, broker_type: str, trading_mode: TradingMode
) -> bool:
    if flag is ReadinessFlag.TREASURY_SYNC:
        return False

    return trading_mode == TradingMode.VIRTUAL and broker_type in {
        "test",
        "kis-domestic",
        "mock",
    }


_OLD_DEFAULT_RULES: dict[str, list[dict[str, Any]]] = {
    "kis-domestic": [{"type": "trading_hours", "enabled": True}],
    "test": [],
}


def _old_resolve_effective_rules(
    account: Account, stored_rules: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    defaults = _OLD_DEFAULT_RULES.get(account.broker_type, [])
    overrides = stored_rules or []
    override_types = {r.get("type") for r in overrides if isinstance(r, dict)}
    result: list[dict[str, Any]] = []
    for d in defaults:
        if d.get("type") not in override_types:
            result.append(d)
    result.extend(overrides)
    return result


# ── 앞뒤의 비교 ──────────────────────────────────────────


def _account(
    broker_type: str,
    account_id: str = "acc-3894",
    mode: TradingMode = TradingMode.VIRTUAL,
) -> Account:
    return Account(
        account_id=account_id,
        name="정의의 계좌",
        exchange="KRX",
        currency="KRW",
        broker_type=broker_type,
        trading_mode=mode,
    )


def test_exemption_equals_the_old_judgement_everywhere() -> None:
    cells = list(itertools.product(ALL_FLAGS, TYPES, TradingMode))
    assert len(cells) == 88
    different = [
        (flag, broker_type, mode)
        for flag, broker_type, mode in cells
        if is_flag_exempt(flag, broker_type=broker_type, trading_mode=mode)
        is not _old_is_flag_exempt(flag, broker_type=broker_type, trading_mode=mode)
    ]
    assert different == []


def test_trading_readiness_equals_the_old_judgement_everywhere() -> None:
    marks = list(itertools.product((False, True), repeat=len(ALL_FLAGS)))
    cells = list(itertools.product(marks, TYPES, TradingMode))
    assert len(cells) == 352
    different = []
    for ready, broker_type, mode in cells:
        registry = RuntimeReadinessRegistry()
        for flag, is_ready in zip(ALL_FLAGS, ready, strict=True):
            if is_ready:
                registry.mark_ready("acc", flag)
        missing = [
            flag.value
            for flag, is_ready in zip(ALL_FLAGS, ready, strict=True)
            if not is_ready
            and not _old_is_flag_exempt(
                flag, broker_type=broker_type, trading_mode=mode
            )
        ]
        pair: dict[str, Any] = {"broker_type": broker_type, "trading_mode": mode}
        reason = "account_not_ready"
        if missing:
            reason += f": {', '.join(missing)}"
        actual = (
            registry.active_trading_ready("acc", **pair),
            active_trading_blocked(registry, "acc", **pair),
            not_ready_reason(registry, "acc", **pair),
        )
        if actual != (not missing, bool(missing), reason):
            different.append((ready, broker_type, mode, actual))
    assert different == []


def test_effective_rules_equal_the_old_merge_everywhere() -> None:
    cells = list(itertools.product(TYPES, TradingMode, range(len(STORED))))
    assert len(cells) == 154
    different = []
    for broker_type, mode, index in cells:
        account, stored = _account(broker_type, mode=mode), STORED[index]
        new = json.dumps(resolve_effective_rules(account, stored))
        old = json.dumps(_old_resolve_effective_rules(account, stored))
        if new != old:
            different.append((broker_type, mode, stored, new, old))
    assert different == []


type _Shape = list[tuple[str, bool, str]]


def _shape(rules: list[Rule]) -> _Shape:
    return [(type(r).__name__, r.enabled, json.dumps(r.config)) for r in rules]


def _old_shape(account: Account, stored: Any) -> _Shape | None:
    """옛 병합으로 만든 룰. 만들지 못하는 저장값이면 ``None``."""
    try:
        return _shape(build_rules(_old_resolve_effective_rules(account, stored)))
    except Exception:
        return None


async def test_boot_and_reload_carry_the_old_merge_everywhere() -> None:
    """기동과 재적재가 엔진에 남기는 룰. 만들지 못하면 기동은 막고 재적재는 지킨다."""
    key = account_rules_config_key("acc-3894")
    before = [{"type": "trading_hours", "enabled": False}]
    cells = list(itertools.product(TYPES, TradingMode, range(len(STORED))))
    assert len(cells) == 154
    different = []
    reloaded = {}
    for broker_type, mode, index in cells:
        account, stored = _account(broker_type, mode=mode), STORED[index]
        built = _old_shape(account, stored)

        booted = RuleEngineManager(EventBus(), AsyncMock())
        await booted.initialize_all([account], config={key: stored} if stored else {})
        engine = booted.get(account.account_id)
        boot = None if engine.rules_unavailable else _shape(engine._account_rules)

        bus = EventBus()
        running = RuleEngineManager(bus, AsyncMock())
        await running.initialize_all([account], config={key: before})
        await bus.publish(
            ConfigChangedEvent(category="rule", key=key, new_value=json.dumps(stored))
        )
        reload = _shape(running.get(account.account_id)._account_rules)
        reloaded[broker_type, mode, index] = reload
        kept = built is None or stored is None
        expected = _old_shape(account, before) if kept else built

        if (boot, reload) != (built, expected):
            different.append((broker_type, mode, stored, boot, reload))
    assert different == []
    default = ("TradingHoursRule", True)
    for mode in TradingMode:
        assert [r[:2] for r in reloaded["kis-domestic", mode, 1]] == [default]
        other = [r[:2] for r in reloaded["kis-domestic", mode, 4]]
        assert other == [default, ("PositionSizeRule", True)]


def test_main_exemption_equals_the_old_judgement_everywhere() -> None:
    cells = list(itertools.product(ALL_FLAGS, TYPES, TradingMode))
    different = [
        (flag, broker_type, mode)
        for flag, broker_type, mode in cells
        if main_module._flag_exempt_for_account(flag, _account(broker_type, mode=mode))
        is not _old_is_flag_exempt(flag, broker_type=broker_type, trading_mode=mode)
    ]
    assert different == []


@pytest.mark.parametrize("mode", list(TradingMode))
@pytest.mark.parametrize("broker_type", TYPES)
@pytest.mark.parametrize(
    "missing",
    [ReadinessFlag.BROKER, ReadinessFlag.FILL_RECONCILE, ReadinessFlag.RECONCILE],
)
async def test_self_healing_attempts_what_the_old_judgement_required(
    monkeypatch: pytest.MonkeyPatch,
    missing: ReadinessFlag,
    broker_type: str,
    mode: TradingMode,
) -> None:
    """플래그 하나만 준비되지 않은 계좌의 회복. 면제가 아니면 그 일을 시도한다."""
    account = _account(broker_type, mode=mode)
    registry = RuntimeReadinessRegistry()
    for flag in ALL_FLAGS:
        if flag is not missing:
            registry.mark_ready(account.account_id, flag)
    services: Any = SimpleNamespace(
        runtime_readiness=registry,
        account_service=AsyncMock(),
        fill_applier=object(),
        order_tracker=object(),
        trade_service=object(),
        config=None,
        performance_tracker=None,
    )
    fill, reconcile, notified = AsyncMock(), AsyncMock(), AsyncMock()
    prefix = "ante.main."
    monkeypatch.setattr(prefix + "_register_fill_scheduler_for_account", fill)
    monkeypatch.setattr(prefix + "_register_reconcile_scheduler_for_account", reconcile)
    monkeypatch.setattr(prefix + "_init_treasury_sync", AsyncMock())
    monkeypatch.setattr(prefix + "_notify_readiness_recovered", notified)
    monkeypatch.setattr(prefix + "_build_reconciler", lambda _s: object())

    ready = await main_module._self_healing_recover_account(services, account)

    attempts = {
        ReadinessFlag.BROKER: services.account_service.get_broker,
        ReadinessFlag.FILL_RECONCILE: fill,
        ReadinessFlag.RECONCILE: reconcile,
    }
    exempt = _old_is_flag_exempt(missing, broker_type=broker_type, trading_mode=mode)
    assert attempts[missing].await_count == (0 if exempt else 1)
    if exempt:
        assert ready is True
        notified.assert_awaited_once()


@pytest.mark.parametrize(("broker_type", "symbol"), [("test", "000001"), ("mock", "1")])
async def test_virtual_only_adapters_ignore_the_history_period(
    broker_type: str, symbol: str
) -> None:
    adapter = BROKER_REGISTRY[broker_type]({})
    await adapter.connect()
    try:
        order_id = await adapter.place_order(symbol, "buy", 1)
        everything = await adapter.get_order_history()
        assert [row["order_id"] for row in everything] == [order_id]
        for period in (("19000101", "19000102"), ("29990101", "29990102")):
            assert await adapter.get_order_history(*period) == everything
    finally:
        await adapter.disconnect()


# ── 조회용 종목 ──────────────────────────────────────────


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "ante.db"))
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def synced() -> list[BalanceSyncedEvent]:
    return []


@pytest.fixture
async def treasury(
    db: Database, synced: list[BalanceSyncedEvent]
) -> AsyncIterator[Treasury]:
    bus = EventBus()
    bus.subscribe(BalanceSyncedEvent, synced.append)
    t = Treasury(db=db, eventbus=bus, account_id="acc-3894")
    await t.initialize()
    yield t
    await t.stop_sync()


def _history() -> Any:
    history = AsyncMock()
    history.get_all_positions.return_value = []
    return history


def _offline(adapter: Any) -> Any:
    """증권사로 나가는 조회 셋을 대역으로 바꾼다."""
    adapter.get_account_balance = AsyncMock(
        return_value={"cash": 100.0, "cash_d2": 100.0, "total_assets": 100.0}
    )
    adapter.get_buyable = AsyncMock(return_value={"order_buyable_amount": 70.0})
    adapter.get_positions = AsyncMock(return_value=[])
    return adapter


@pytest.mark.parametrize("broker_type", REGISTERED)
async def test_registered_adapters_ask_with_the_same_single_symbol(
    treasury: Treasury, synced: list[BalanceSyncedEvent], broker_type: str
) -> None:
    config = {"app_key": "k", "app_secret": "s", "account_no": "12345678-01"}
    adapter = _offline(BROKER_REGISTRY[broker_type](config))

    await treasury._do_sync(adapter, _history())

    assert adapter.get_buyable.await_args_list == [call("005930")]
    assert [e.purchasable_amount for e in synced] == [70.0]


async def test_the_adapter_decides_the_symbol_asked(
    treasury: Treasury, synced: list[BalanceSyncedEvent]
) -> None:
    adapter = _offline(SimpleNamespace(purchasable_probe_symbol="PROBE-3894"))

    await treasury._do_sync(adapter, _history())

    assert adapter.get_buyable.await_args_list == [call("PROBE-3894")]
    assert [e.purchasable_amount for e in synced] == [70.0]


async def test_an_adapter_without_a_symbol_keeps_the_previous_amount(
    treasury: Treasury,
    synced: list[BalanceSyncedEvent],
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _offline(SimpleNamespace())
    treasury._purchasable_amount = 7_777.0

    treasury.start_sync(adapter, _history(), interval_seconds=0)
    async with asyncio.timeout(5):
        while adapter.get_account_balance.await_count < 2:
            await asyncio.sleep(0)
    await treasury.stop_sync()

    failures = [r for r in caplog.records if "잔고 동기화 실패" in r.getMessage()]
    assert failures
    assert failures[0].exc_info is not None
    assert failures[0].exc_info[0] is AttributeError
    adapter.get_buyable.assert_not_awaited()
    assert treasury._purchasable_amount == 7_777.0
    assert synced == []


# ── 프리셋이 정한다 ──────────────────────────────────────


NEW_TYPE = "new-broker-3894"


def test_a_new_preset_brings_its_exemption_and_default_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preset = dataclasses.replace(
        BROKER_PRESETS["kis-domestic"],
        default_rule_types=("trading_hours", "daily_loss_limit"),
    )
    monkeypatch.setitem(BROKER_PRESETS, NEW_TYPE, preset)

    exempt = {
        mode: {
            f
            for f in ALL_FLAGS
            if is_flag_exempt(f, broker_type=NEW_TYPE, trading_mode=mode)
        }
        for mode in TradingMode
    }

    assert exempt == {
        TradingMode.VIRTUAL: set(ALL_FLAGS) - {ReadinessFlag.TREASURY_SYNC},
        TradingMode.LIVE: set(),
    }
    assert resolve_effective_rules(_account(NEW_TYPE), None) == [
        {"type": "trading_hours", "enabled": True},
        {"type": "daily_loss_limit", "enabled": True},
    ]


@pytest.mark.parametrize("broker_type", REGISTERED)
def test_without_its_preset_a_type_has_no_exemption_and_no_default_rule(
    monkeypatch: pytest.MonkeyPatch, broker_type: str
) -> None:
    monkeypatch.delitem(BROKER_PRESETS, broker_type)

    for flag, mode in itertools.product(ALL_FLAGS, TradingMode):
        assert not is_flag_exempt(flag, broker_type=broker_type, trading_mode=mode)
    assert resolve_effective_rules(_account(broker_type), None) == []


def test_every_default_rule_type_can_be_built() -> None:
    names = [n for p in BROKER_PRESETS.values() for n in p.default_rule_types]
    assert names
    assert set(names) <= set(RULE_REGISTRY)
    for broker_type, preset in BROKER_PRESETS.items():
        rules = build_rules(resolve_effective_rules(_account(broker_type), None))
        assert sorted(type(r).__name__ for r in rules) == sorted(
            RULE_REGISTRY[n].__name__ for n in preset.default_rule_types
        )


def test_a_preset_must_say_its_default_rules() -> None:
    preset = BROKER_PRESETS["kis-domestic"]
    values = {f.name: getattr(preset, f.name) for f in dataclasses.fields(preset)}
    assert BrokerPreset(**values) == preset
    del values["default_rule_types"]
    with pytest.raises(TypeError, match="default_rule_types"):
        BrokerPreset(**values)


def test_changing_one_result_leaves_the_next_account_alone() -> None:
    first = resolve_effective_rules(_account("kis-domestic"), None)
    first[0]["enabled"] = False
    first.clear()

    assert resolve_effective_rules(_account("kis-domestic", "acc-2"), None) == [
        {"type": "trading_hours", "enabled": True}
    ]
    assert BROKER_PRESETS["kis-domestic"].default_rule_types == ("trading_hours",)


async def test_an_old_virtual_type_passes_the_reconcile_check_but_has_no_adapter(
    db: Database,
) -> None:
    service = AccountService(db=db, eventbus=EventBus())
    await service.initialize()
    account = _account("kis-domestic")
    account.credentials = {"app_key": "k", "app_secret": "s", "account_no": "1-01"}
    await service.create(account)
    with pytest.raises(AccountReconcileNotApplicableError):
        await service.ensure_reconcile_applicable(account.account_id)
    await db.execute(
        "UPDATE accounts SET broker_type = ? WHERE account_id = ?",
        ("no-such-broker-3894", account.account_id),
    )
    restarted = AccountService(db=db, eventbus=EventBus())
    await restarted.initialize()

    await restarted.ensure_reconcile_applicable(account.account_id)
    with pytest.raises(InvalidBrokerTypeError):
        await restarted.get_broker(account.account_id)
