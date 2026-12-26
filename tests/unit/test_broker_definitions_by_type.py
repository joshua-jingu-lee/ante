"""준비 면제, 기본 룰, 조회용 종목을 타입의 정의가 정한다 (#3894, D-ACC-09).

앞의 절은 이름으로 정하던 옛 판정을 글자 그대로 옮겨 두고 입력의 조합 전부에서
지금의 코드와 견준다. 옛 판정의 사본은 고치지 않는다.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, call

import pytest

from ante.account.gate import active_trading_blocked, not_ready_reason
from ante.account.models import Account, TradingMode
from ante.account.readiness import (
    ALL_FLAGS,
    ReadinessFlag,
    RuntimeReadinessRegistry,
    is_flag_exempt,
)
from ante.broker.registry import BROKER_REGISTRY
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import BalanceSyncedEvent
from ante.rule.defaults import resolve_effective_rules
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


def _account(broker_type: str, account_id: str = "acc-3894") -> Account:
    return Account(
        account_id=account_id,
        name="정의의 계좌",
        exchange="KRX",
        currency="KRW",
        broker_type=broker_type,
        trading_mode=TradingMode.VIRTUAL,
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
    cells = list(itertools.product(TYPES, range(len(STORED))))
    assert len(cells) == 56
    different = []
    for broker_type, index in cells:
        account, stored = _account(broker_type), STORED[index]
        new = json.dumps(resolve_effective_rules(account, stored))
        old = json.dumps(_old_resolve_effective_rules(account, stored))
        if new != old:
            different.append((broker_type, stored, new, old))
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
