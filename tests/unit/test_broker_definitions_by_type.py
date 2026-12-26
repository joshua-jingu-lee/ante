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
from ante.eventbus.events import BalanceSyncedEvent
from ante.rule.defaults import resolve_effective_rules
from ante.rule.engine import RULE_REGISTRY, build_rules
from ante.treasury.treasury import Treasury

REGISTERED = ("kis-domestic", "test", "mock")
UNREGISTERED = ("kis", "kis-overseas", "no-such-broker-3894", "", "KIS-Domestic")
TYPES = (*REGISTERED, *UNREGISTERED)

STORED: tuple[Any, ...] = (
    None,
    [],
    [{"type": "trading_hours", "enabled": False}],
    [{"enabled": True, "type": "trading_hours", "allowed_hours": "10:00-11:00"}],
    [{"type": "position_size", "max_position_percent": 10.0}],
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
    assert len(cells) == 64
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
    assert len(cells) == 256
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
    assert len(cells) == 112
    different = []
    for broker_type, mode, index in cells:
        account, stored = _account(broker_type, mode=mode), STORED[index]
        new = json.dumps(resolve_effective_rules(account, stored))
        old = json.dumps(_old_resolve_effective_rules(account, stored))
        if new != old:
            different.append((broker_type, mode, stored, new, old))
    assert different == []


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
