"""승인된 전략별 규칙이 계좌 범위의 저장값으로 남고 그 계좌의 엔진에 실린다.

실제 조립 함수(``_init_core`` → … → ``_init_approval``)를 임시 설정 디렉터리에서 돌린다.
증권사 어댑터와 체결·대사 스케줄러는 가짜다. 같은 디렉터리로 다시 조립하면 같은 DB를
읽는다(재기동).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import ante.bot.reconcile_scheduler as scheduler_mod
import ante.broker.fill_scheduler as fill_scheduler_mod
import ante.core.log as core_log_mod
import ante.main as main_module
import ante.trade as trade_mod
from ante.account import Account, AccountService, TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.approval.models import ApprovalStatus
from ante.approval.service import ApprovalValidationError
from ante.config import Config
from ante.db.migrations import run_migrations
from ante.eventbus.events import (
    NotificationEvent,
    OrderModifyEvent,
    OrderModifyRejectedEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
    OrderValidatedEvent,
)
from ante.ipc.registry import ConfigUnsupportedKeyError, _handle_config_set
from ante.rule.config_update import update_account_rule_config
from tests.unit.test_main_startup_ordering import (  # noqa: F401
    _BootFailureEnv,
    boot_failure,
)
from tests.unit.test_main_wiring import (
    _BrokerFactory,
    _fill_scheduler_cls,
    _force_close,
    _QuietPublisher,
    _reconcile_scheduler_cls,
)

KEY = "accounts.test.strategy_rules"
OTHER = "kv-a"
BLOCK = [{"type": "position_size", "max_position_amount": 1.0}]
BLOCKED = "Position size would exceed limit"
NOT_READY = "account_not_ready: rules_unavailable"
STRATEGY_TITLE = "전략 규칙을 읽지 못함 — 주문 차단"
DROP_TITLE = "전략 규칙 저장값에서 쓸 수 없는 항목을 버림"
APPLIED_LATER = "저장됐고 재기동 때 적용된다"

_SOURCE = """
from ante.strategy import Strategy, StrategyMeta


class Probe(Strategy):
    meta = StrategyMeta(
        name="probe", version="1.0.0", description="x", exchange="TEST"
    )

    async def on_step(self, context):
        return []
"""


def _other_account() -> Account:
    preset = BROKER_PRESETS["test"]
    return Account(
        account_id=OTHER,
        name=OTHER,
        exchange=preset.exchange,
        currency=preset.currency,
        trading_hours_start=preset.trading_hours_start,
        trading_hours_end=preset.trading_hours_end,
        trading_mode=TradingMode.VIRTUAL,
        broker_type="test",
        credentials={k: "TESTFAKE" for k in preset.required_credentials},
        buy_commission_rate=Decimal("0.00015"),
        sell_commission_rate=Decimal("0.00195"),
        market_order_reserve_buffer_rate=preset.market_order_reserve_buffer_rate,
    )


@dataclass
class _Daemon:
    config_dir: Path
    monkeypatch: pytest.MonkeyPatch
    running: list[main_module.Services] = field(default_factory=list)
    strategy_id: str = ""

    async def start(
        self, *, seed: bool = False, before_trading: Callable[[Any], Any] | None = None
    ) -> main_module.Services:
        static: dict[str, Any] = {
            "strategy": {"dir": str(self.config_dir / "strategies")},
            "data": {"path": str(self.config_dir / "data")},
        }
        config = Config(static=static, secrets={}, config_dir=self.config_dir)
        self.monkeypatch.setattr(
            fill_scheduler_mod, "FillReconcileScheduler", _fill_scheduler_cls([], {})
        )
        self.monkeypatch.setattr(
            scheduler_mod, "ReconcileScheduler", _reconcile_scheduler_cls([], [])
        )
        s = main_module.Services(config=config)
        self.running.append(s)
        await main_module._init_core(s)
        await run_migrations(s.db, data_path=self.config_dir / "data")
        if seed:
            accounts_svc = AccountService(db=s.db, eventbus=s.eventbus)
            await accounts_svc.initialize()
            await accounts_svc.create_default_test_account()
            await accounts_svc.create(_other_account())
        await main_module._init_services(s)
        await main_module._init_account(s)
        brokers = {OTHER: _BrokerFactory(OTHER)}

        async def _build(account_id: str) -> Any:
            return await brokers[account_id].build()

        self.monkeypatch.setattr(s.account_service, "_build_broker_adapter", _build)
        if before_trading is not None:
            prepared = before_trading(s)
            if asyncio.iscoroutine(prepared):
                await prepared
        await main_module._init_trading(s)
        await main_module._init_gateway(s)
        await main_module._restore_bots(s)
        await main_module._init_feed(s)
        await main_module._init_approval(s)
        if not self.strategy_id:
            source = self.config_dir / "probe.py"
            source.write_text(_SOURCE, encoding="utf-8")
            from ante.strategy import StrategyMeta

            record = await s.strategy_registry.register(
                source, StrategyMeta(name="probe", version="1.0.0", description="x")
            )
            self.strategy_id = record.strategy_id
        return s

    async def stop(self, s: main_module.Services) -> None:
        self.running.remove(s)
        try:
            await asyncio.wait_for(main_module._shutdown(s), timeout=30.0)
        except BaseException:
            await _force_close(s)
            raise


@pytest.fixture
async def daemon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[_Daemon]:
    monkeypatch.setattr(core_log_mod, "setup_logging", lambda config: None)
    monkeypatch.setattr(trade_mod, "FillOutboxPublisher", _QuietPublisher)
    d = _Daemon(config_dir=tmp_path / "cfg", monkeypatch=monkeypatch)
    d.config_dir.mkdir()
    yield d
    for s in list(d.running):
        await d.stop(s)


async def _make_bot(
    d: _Daemon, s: main_module.Services, bot_id: str = "bot-1", account_id: str = "test"
) -> None:
    from ante.bot.config import BotConfig
    from ante.strategy.loader import StrategyLoader

    source = d.config_dir / "probe.py"
    await s.bot_manager.create_bot(
        config=BotConfig(
            bot_id=bot_id, strategy_id=d.strategy_id, account_id=account_id
        ),
        strategy_cls=StrategyLoader.load(source),
        source_path=source,
    )
    treasury = s.treasury_manager.get(account_id)
    await treasury.set_account_balance(10_000_000.0)
    await treasury.allocate(bot_id, 1_000_000.0)


def _capture(s: main_module.Services, *classes: type) -> list[Any]:
    events: list[Any] = []
    for cls in classes:
        s.eventbus.subscribe(cls, events.append, priority=-1000)
    return events


async def _order(
    s: main_module.Services, strategy_id: str, account_id: str = "test"
) -> list[str]:
    """주문 하나를 내고 거부 사유들을 돌려준다(통과면 ``[]``)."""
    events = _capture(s, OrderValidatedEvent, OrderRejectedEvent)
    await s.eventbus.publish(
        OrderRequestEvent(
            account_id=account_id,
            bot_id="bot-1",
            strategy_id=strategy_id,
            symbol="005930",
            side="buy",
            quantity=10.0,
            order_type="limit",
            price=100.0,
            reason="",
        )
    )
    reasons = [e.reason for e in events if isinstance(e, OrderRejectedEvent)]
    rule_reasons = [r for r in reasons if BLOCKED in r or NOT_READY in r]
    if not rule_reasons:
        assert any(isinstance(e, OrderValidatedEvent) for e in events), reasons
    return rule_reasons


async def _modify_reasons(s: main_module.Services, strategy_id: str) -> list[str]:
    events = _capture(s, OrderModifyRejectedEvent)
    await s.eventbus.publish(
        OrderModifyEvent(
            account_id="test",
            bot_id="bot-1",
            strategy_id=strategy_id,
            order_id="o-1",
            symbol="005930",
            side="buy",
            quantity=1.0,
            price=100.0,
        )
    )
    return [e.reason for e in events]


async def _approve(
    s: main_module.Services,
    rules: Any,
    *,
    bot_id: str = "bot-1",
    account_id: str = "test",
    skip_validator: bool = False,
) -> Any:
    validators = s.approval_service._validators
    saved = validators.pop("rule_change", None) if skip_validator else None
    try:
        req = await s.approval_service.create(
            type="rule_change",
            requester="agent",
            title="규칙 변경",
            params={"account_id": account_id, "bot_id": bot_id, "rules": rules},
        )
    finally:
        if saved is not None:
            validators["rule_change"] = saved
    await s.approval_service.approve(req.id)
    return await s.approval_service.get(req.id)


def _failed_detail(stored: Any) -> str:
    failed = [h for h in stored.history if h["action"] == "execution_failed"]
    assert len(failed) == 1, stored.history
    return str(failed[0]["detail"])


async def _raw(s: main_module.Services, key: str = KEY) -> str | None:
    row = await s.db.fetch_one("SELECT value FROM dynamic_config WHERE key = ?", (key,))
    return None if row is None else row["value"]


async def _write_raw(s: main_module.Services, raw: str, key: str = KEY) -> None:
    await s.db.execute(
        "INSERT INTO dynamic_config (key, value, category) VALUES (?, ?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, raw, "strategy_rule"),
    )


def _loaded(s: main_module.Services, strategy_id: str, account_id: str = "test"):
    engine = s.rule_engine_manager.get(account_id)
    return [r.config for r in engine._strategy_rules.get(strategy_id, [])]


async def _boot_with_raw(d: _Daemon, raw: str) -> main_module.Services:
    """첫 기동에서 봇을 만들고 저장값을 ``raw``로 바꾼 뒤 같은 DB로 다시 띄운다."""
    s = await d.start(seed=True)
    await _make_bot(d, s)
    await _write_raw(s, raw)
    await d.stop(s)
    s = await d.start()
    await s.bot_manager.start_bot("bot-1")
    treasury = s.treasury_manager.get("test")
    await treasury.set_account_balance(10_000_000.0)
    return s


# ── ① 승인하면 적용된다 ──────────────────────────────────────────────────────


async def test_approved_rule_change_blocks_the_order(daemon: _Daemon) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s)
    assert await _order(s, daemon.strategy_id) == []

    stored = await _approve(s, BLOCK)

    assert stored.status == ApprovalStatus.APPROVED, stored.history
    assert "." in daemon.strategy_id
    assert json.loads(await _raw(s) or "null") == {daemon.strategy_id: BLOCK}
    reasons = await _order(s, daemon.strategy_id)
    assert len(reasons) == 1 and BLOCKED in reasons[0]


# ── ② 봇 정지·시작·재개를 넘는다 ─────────────────────────────────────────────


async def test_rules_survive_bot_stop_start_and_resume(daemon: _Daemon) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s)
    await s.bot_manager.start_bot("bot-1")
    assert (await _approve(s, BLOCK)).status == ApprovalStatus.APPROVED

    await s.bot_manager.stop_bot("bot-1")
    assert _loaded(s, daemon.strategy_id) == BLOCK
    await s.bot_manager.start_bot("bot-1")
    await s.bot_manager.stop_bot("bot-1")
    resume = await s.approval_service.create(
        type="bot_resume", requester="agent", title="재개", params={"bot_id": "bot-1"}
    )
    await s.approval_service.approve(resume.id)

    assert (await s.approval_service.get(resume.id)).status == ApprovalStatus.APPROVED
    reasons = await _order(s, daemon.strategy_id)
    assert len(reasons) == 1 and BLOCKED in reasons[0]


# ── ③ 재기동을 넘는다 ────────────────────────────────────────────────────────


async def test_rules_survive_restart_on_the_same_db(daemon: _Daemon) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s)
    assert (await _approve(s, BLOCK)).status == ApprovalStatus.APPROVED
    await daemon.stop(s)

    s = await daemon.start()
    await s.bot_manager.start_bot("bot-1")
    await s.treasury_manager.get("test").set_account_balance(10_000_000.0)

    assert _loaded(s, daemon.strategy_id) == BLOCK
    reasons = await _order(s, daemon.strategy_id)
    assert len(reasons) == 1 and BLOCKED in reasons[0]
    assert s.rule_engine_manager.strategy_rules_unavailable_accounts() == {}


# ── ④ 다른 계좌의 엔진에는 없다 ──────────────────────────────────────────────


async def test_other_account_engine_does_not_load_the_rules(daemon: _Daemon) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s)
    await _make_bot(daemon, s, bot_id="bot-2", account_id=OTHER)

    assert (await _approve(s, BLOCK)).status == ApprovalStatus.APPROVED

    assert _loaded(s, daemon.strategy_id) == BLOCK
    assert _loaded(s, daemon.strategy_id, OTHER) == []
    other = s.rule_engine_manager.get(OTHER)
    assert other._strategy_rules == {}


# ── ⑤ 생성 단계의 검증 ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "params",
    [
        pytest.param({"account_id": "test", "bot_id": "bot-1", "rules": "x"}, id="str"),
        pytest.param({"account_id": "test", "bot_id": "bot-1", "rules": {}}, id="dict"),
        pytest.param({"account_id": "test", "bot_id": "bot-1"}, id="missing"),
        pytest.param(
            {"account_id": "test", "bot_id": "bot-1", "rules": [5]}, id="non-dict-item"
        ),
        pytest.param(
            {"account_id": "test", "bot_id": "bot-1", "rules": [{"type": "nope"}]},
            id="unknown-type",
        ),
        pytest.param(
            {
                "account_id": "test",
                "bot_id": "bot-1",
                "rules": [{"type": "position_size", "max_position_percent": 2}],
            },
            id="out-of-range",
        ),
        pytest.param(
            {
                "account_id": "test",
                "bot_id": "bot-1",
                "rules": [{"type": "position_size", "priority": "high"}],
            },
            id="str-priority",
        ),
        pytest.param({"account_id": "test", "bot_id": "zz", "rules": []}, id="no-bot"),
        pytest.param(
            {"account_id": "nope", "bot_id": "bot-1", "rules": []}, id="no-eng"
        ),
    ],
)
async def test_malformed_request_is_refused_at_creation(
    daemon: _Daemon, params: dict[str, Any]
) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s)

    with pytest.raises(ApprovalValidationError):
        await s.approval_service.create(
            type="rule_change", requester="agent", title="규칙 변경", params=params
        )

    rows = await s.db.fetch_all("SELECT id FROM approvals WHERE type = 'rule_change'")
    assert rows == []
    assert await _raw(s) is None


async def test_empty_list_is_created_and_clears_the_strategy(daemon: _Daemon) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s)
    assert (await _approve(s, BLOCK)).status == ApprovalStatus.APPROVED

    stored = await _approve(s, [])

    assert stored.status == ApprovalStatus.APPROVED, stored.history
    assert _loaded(s, daemon.strategy_id) == []
    assert await _order(s, daemon.strategy_id) == []


# ── ⑥ 실행 단계의 검사 ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "rules",
    [
        pytest.param("x", id="str"),
        pytest.param([{"type": "nope"}], id="unknown-type"),
        pytest.param(
            [{"type": "position_size", "max_position_percent": float("nan")}],
            id="nan",
        ),
    ],
)
async def test_unvalidated_request_fails_execution_and_keeps_state(
    daemon: _Daemon, rules: Any
) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s)
    assert (await _approve(s, BLOCK)).status == ApprovalStatus.APPROVED
    before = await _raw(s)

    stored = await _approve(s, rules, skip_validator=True)

    assert stored.status == ApprovalStatus.EXECUTION_FAILED
    assert _failed_detail(stored)
    assert await _raw(s) == before
    assert _loaded(s, daemon.strategy_id) == BLOCK


# ── ⑦ 다른 계좌의 봇 ────────────────────────────────────────────────────────


async def test_bot_of_another_account_is_refused(daemon: _Daemon) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s, bot_id="bot-2", account_id=OTHER)

    with pytest.raises(ApprovalValidationError):
        await s.approval_service.create(
            type="rule_change",
            requester="agent",
            title="규칙 변경",
            params={"account_id": "test", "bot_id": "bot-2", "rules": BLOCK},
        )
    stored = await _approve(s, BLOCK, bot_id="bot-2", skip_validator=True)

    assert stored.status == ApprovalStatus.EXECUTION_FAILED
    assert await _raw(s) is None
    assert await _raw(s, f"accounts.{OTHER}.strategy_rules") is None
    assert s.rule_engine_manager.get("test")._strategy_rules == {}


# ── ⑧ 점이 든 전략 ID ────────────────────────────────────────────────────────


async def test_dotted_strategy_id_is_kept_whole(daemon: _Daemon) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s)
    assert daemon.strategy_id.count(".") >= 2

    assert (await _approve(s, BLOCK)).status == ApprovalStatus.APPROVED

    engine = s.rule_engine_manager.get("test")
    assert list(engine._strategy_rules) == [daemon.strategy_id]
    assert list(json.loads(await _raw(s) or "{}")) == [daemon.strategy_id]


# ── ⑨ config set의 가드 ──────────────────────────────────────────────────────


@pytest.mark.parametrize("category", ["strategy_rule", "user"])
async def test_config_set_refuses_the_strategy_rules_key(
    daemon: _Daemon, category: str
) -> None:
    from ante.ipc.requests import ConfigSetRequest

    s = await daemon.start(seed=True)
    svc = type("Svc", (), {"dynamic_config": s.dynamic_config})()
    request = ConfigSetRequest(key=KEY, value="{}", category=category)

    with pytest.raises(ConfigUnsupportedKeyError):
        await _handle_config_set(svc, request, "agent")

    assert await _raw(s) is None


# ── ⑩ 기동 때 읽지 못하면 그 계좌만 막는다 ───────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "cause"),
    [
        pytest.param("[1]", "not_dict", id="list"),
        pytest.param('"x"', "not_dict", id="str"),
        pytest.param("{bad", "read_error", id="bad-json"),
        pytest.param('{"s": [{"type": "x", "v": NaN}]}', "read_error", id="nan"),
        pytest.param('{"s": [{"type": "nope"}]}', "invalid_item", id="unknown"),
        pytest.param('{"s": 5}', "invalid_item", id="not-list"),
    ],
)
async def test_unreadable_store_blocks_only_that_account(
    daemon: _Daemon, raw: str, cause: str
) -> None:
    s = await _boot_with_raw(daemon, raw)

    assert await _order(s, daemon.strategy_id) == [NOT_READY]
    assert await _modify_reasons(s, daemon.strategy_id) == [NOT_READY]
    assert s.rule_engine_manager.strategy_rules_unavailable_accounts() == {
        "test": cause
    }
    assert s.rule_engine_manager.rules_unavailable_accounts() == {}
    await s.treasury_manager.get(OTHER).set_account_balance(10_000_000.0)
    assert await _order(s, daemon.strategy_id, OTHER) == []

    notices = _capture(s, NotificationEvent)
    await main_module._notify_rules_unavailable(s)
    await main_module._notify_strategy_rules_unavailable(s)
    titles = [e.title for e in notices]
    assert titles == [STRATEGY_TITLE]
    assert "rule_change" in notices[0].message
    assert "config history" in notices[0].message


# ── ⑪ 계좌 규칙의 재저장은 전략 규칙의 차단을 풀지 않는다 ─────────────────────


async def test_account_rule_resave_does_not_release_strategy_block(
    daemon: _Daemon,
) -> None:
    s = await _boot_with_raw(daemon, "[1]")

    await update_account_rule_config(
        account_service=s.account_service,
        dynamic_config=s.dynamic_config,
        account_id="test",
        rule_type="daily_loss_limit",
        params={"max_daily_loss_percent": 0.5},
        changed_by="test",
    )

    assert await _order(s, daemon.strategy_id) == [NOT_READY]
    assert s.rule_engine_manager.strategy_rules_unavailable_accounts() == {
        "test": "not_dict"
    }


# ── ⑫·⑬ 원인별 해제 ─────────────────────────────────────────────────────────


async def _boot_with_broken_account_rules(
    d: _Daemon, strategy_raw: str | None
) -> main_module.Services:
    s = await d.start(seed=True)
    await _make_bot(d, s)
    await s.db.execute(
        "INSERT INTO dynamic_config (key, value, category) VALUES (?, ?, ?)",
        ("accounts.test.rules", '"broken"', "rule"),
    )
    if strategy_raw is not None:
        await _write_raw(s, strategy_raw)
    await d.stop(s)
    s = await d.start()
    await s.bot_manager.start_bot("bot-1")
    await s.treasury_manager.get("test").set_account_balance(10_000_000.0)
    return s


async def test_strategy_reload_does_not_release_account_block(
    daemon: _Daemon,
) -> None:
    s = await _boot_with_broken_account_rules(daemon, None)
    assert s.rule_engine_manager.rules_unavailable_accounts() == {"test": "not_list"}

    stored = await _approve(s, BLOCK)

    assert stored.status == ApprovalStatus.APPROVED, stored.history
    assert _loaded(s, daemon.strategy_id) == BLOCK
    assert await _order(s, daemon.strategy_id) == [NOT_READY]
    assert s.rule_engine_manager.rules_unavailable_accounts() == {"test": "not_list"}


async def test_both_causes_must_be_released(daemon: _Daemon) -> None:
    s = await _boot_with_broken_account_rules(daemon, "[1]")
    manager = s.rule_engine_manager
    assert manager.rules_unavailable_accounts() == {"test": "not_list"}

    await update_account_rule_config(
        account_service=s.account_service,
        dynamic_config=s.dynamic_config,
        account_id="test",
        rule_type="daily_loss_limit",
        params={"max_daily_loss_percent": 0.5},
        changed_by="test",
    )
    assert manager.rules_unavailable_accounts() == {}
    assert await _order(s, daemon.strategy_id) == [NOT_READY]
    assert manager.strategy_rules_unavailable_accounts() == {"test": "not_dict"}

    assert (await _approve(s, [])).status == ApprovalStatus.APPROVED
    assert manager.strategy_rules_unavailable_accounts() == {}
    assert await _order(s, daemon.strategy_id) == []


# ── ⑭·⑲ 막힌 계좌가 결재 한 번으로 풀린다 ───────────────────────────────────


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            '{"other_v1.0.0": [{"type": "nope", "secret": 424242}],'
            ' "kept_v2.0": [{"type": "position_size", "max_position_percent": 0.5}]}',
            id="invalid-item",
        ),
        pytest.param(
            '{"other_v1.0.0": [{"type": "position_size", "priority": "x"}],'
            ' "kept_v2.0": [{"type": "position_size", "max_position_percent": 0.5}]}',
            id="str-priority",
        ),
        pytest.param('{"other_v1.0.0": 424242}', id="not-list"),
    ],
)
async def test_blocked_account_is_released_by_one_approval(
    daemon: _Daemon, raw: str, caplog: pytest.LogCaptureFixture
) -> None:
    s = await _boot_with_raw(daemon, raw)
    assert await _order(s, daemon.strategy_id) == [NOT_READY]
    notices = _capture(s, NotificationEvent)
    caplog.set_level(logging.WARNING)

    stored = await _approve(s, BLOCK)

    assert stored.status == ApprovalStatus.APPROVED, stored.history
    assert s.rule_engine_manager.strategy_rules_unavailable_accounts() == {}
    saved = json.loads(await _raw(s) or "{}")
    assert saved.get("other_v1.0.0", []) == []
    assert saved[daemon.strategy_id] == BLOCK
    if "kept_v2.0" in raw:
        assert saved["kept_v2.0"] == [
            {"type": "position_size", "max_position_percent": 0.5}
        ]
    drops = [e for e in notices if e.title == DROP_TITLE]
    assert len(drops) == 1
    assert "config history" in drops[0].message
    logged = [r.getMessage() for r in caplog.records if "버림" in r.getMessage()]
    assert logged and all("424242" not in m for m in logged)
    assert all("424242" not in e.message for e in notices)
    assert "424242" not in json.dumps(stored.history)
    reasons = await _order(s, daemon.strategy_id)
    assert len(reasons) == 1 and BLOCKED in reasons[0]


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("{bad", id="bad-json"),
        pytest.param('{"s": [{"type": "x", "v": NaN}]}', id="nan"),
        pytest.param("[1]", id="not-dict"),
    ],
)
async def test_broken_row_is_replaced_by_one_approval(
    daemon: _Daemon, raw: str
) -> None:
    s = await _boot_with_raw(daemon, raw)
    assert await _order(s, daemon.strategy_id) == [NOT_READY]
    notices = _capture(s, NotificationEvent)

    stored = await _approve(s, BLOCK)

    assert stored.status == ApprovalStatus.APPROVED, stored.history
    assert json.loads(await _raw(s) or "null") == {daemon.strategy_id: BLOCK}
    assert [e.title for e in notices].count(DROP_TITLE) == 1
    assert s.rule_engine_manager.strategy_rules_unavailable_accounts() == {}
    reasons = await _order(s, daemon.strategy_id)
    assert len(reasons) == 1 and BLOCKED in reasons[0]


# ── ⑮ 저장 뒤 엔진이 싣지 못하면 실행 실패 ───────────────────────────────────


async def test_load_check_failure_keeps_store_and_says_so(
    daemon: _Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s)
    engine = s.rule_engine_manager.get("test")
    notices = _capture(s, NotificationEvent)

    def _broken(value: Any) -> None:
        raise RuntimeError("reload handler broken")

    monkeypatch.setattr(engine, "apply_stored_strategy_rules", _broken)
    stored = await _approve(s, BLOCK)

    assert stored.status == ApprovalStatus.EXECUTION_FAILED
    assert APPLIED_LATER in _failed_detail(stored)
    assert json.loads(await _raw(s) or "null") == {daemon.strategy_id: BLOCK}
    assert engine._strategy_rules == {}
    alerts = [e for e in notices if e.level == "error" and "전략 규칙" in e.title]
    assert len(alerts) == 1
    assert APPLIED_LATER in alerts[0].message


async def test_blocked_account_stays_blocked_and_fails_when_not_reloaded(
    daemon: _Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = await _boot_with_raw(daemon, "[1]")
    engine = s.rule_engine_manager.get("test")

    def _broken(value: Any) -> None:
        raise RuntimeError("reload handler broken")

    monkeypatch.setattr(engine, "apply_stored_strategy_rules", _broken)
    stored = await _approve(s, [])

    assert stored.status == ApprovalStatus.EXECUTION_FAILED
    assert APPLIED_LATER in _failed_detail(stored)
    assert json.loads(await _raw(s) or "null") == {daemon.strategy_id: []}
    assert await _order(s, daemon.strategy_id) == [NOT_READY]


# ── ⑰ 입력 순서와 우선순위 순서가 달라도 성공 ─────────────────────────────────


async def test_out_of_priority_order_is_approved(daemon: _Daemon) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s)
    rules = [
        {"type": "position_size", "max_position_amount": 1.0, "priority": 9},
        {"type": "trade_frequency", "priority": 1},
    ]

    stored = await _approve(s, rules)

    assert stored.status == ApprovalStatus.APPROVED, stored.history
    assert _loaded(s, daemon.strategy_id) == [rules[1], rules[0]]


# ── ⑱ 저장값 읽기의 DB 오류 ─────────────────────────────────────────────────


async def test_store_read_error_fails_without_writing(
    daemon: _Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s)
    kept = {"type": "position_size", "max_position_percent": 0.5}
    await s.dynamic_config.set(
        KEY, {"kept_v2.0": [kept]}, category="strategy_rule", changed_by="test"
    )
    before = await _raw(s)
    engine = s.rule_engine_manager.get("test")
    loaded = dict(engine._strategy_rules)
    original = s.dynamic_config.read

    failures: list[str] = []

    async def _failing(key: str) -> Any:
        if key == KEY and not failures:
            failures.append(key)
            raise RuntimeError("database is locked")
        return await original(key)

    monkeypatch.setattr(s.dynamic_config, "read", _failing)
    stored = await _approve(s, BLOCK)

    assert failures == [KEY]
    assert stored.status == ApprovalStatus.EXECUTION_FAILED
    assert await _raw(s) == before
    assert engine._strategy_rules == loaded


# ── ⑯ 계좌 규칙 무회귀 ───────────────────────────────────────────────────────


async def test_account_rules_are_untouched(daemon: _Daemon) -> None:
    s = await daemon.start(seed=True)
    await _make_bot(daemon, s)
    await update_account_rule_config(
        account_service=s.account_service,
        dynamic_config=s.dynamic_config,
        account_id="test",
        rule_type="daily_loss_limit",
        params={"max_daily_loss_percent": 0.5},
        changed_by="test",
    )
    engine = s.rule_engine_manager.get("test")
    rules_before = list(engine._account_rules)
    raw_before = await _raw(s, "accounts.test.rules")

    await _approve(s, BLOCK)

    assert engine._account_rules == rules_before
    assert await _raw(s, "accounts.test.rules") == raw_before
    assert s.rule_engine_manager.rules_unavailable_accounts() == {}


# ── 알림의 호출과 문구 ───────────────────────────────────────────────────────


async def test_boot_failure_sends_strategy_rules_notice(
    boot_failure: _BootFailureEnv,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ante.rule.manager import RuleEngineManager

    monkeypatch.setattr(
        RuleEngineManager,
        "strategy_rules_unavailable_accounts",
        lambda self: {"test": "invalid_item"},
    )
    with pytest.raises(OSError) as excinfo:
        await boot_failure.run_main()

    assert excinfo.value is boot_failure.boot_error
    assert STRATEGY_TITLE in boot_failure.adapters[0].titles


async def test_read_error_notice_separates_query_error_and_broken_value() -> None:
    from types import SimpleNamespace

    from ante.eventbus.bus import EventBus

    bus = EventBus()
    notices: list[Any] = []
    bus.subscribe(NotificationEvent, notices.append, priority=-1000)
    s = SimpleNamespace(
        eventbus=bus,
        rule_engine_manager=SimpleNamespace(
            strategy_rules_unavailable_accounts=lambda: {"acc": "read_error"}
        ),
    )

    await main_module._notify_strategy_rules_unavailable(s)

    assert len(notices) == 1
    message = notices[0].message
    assert "조회 오류였다면 저장값은 멀쩡할 수 있으며 재기동으로 풀릴 수" in message
    assert "해석할 수 없는 값은 재기동으로 풀리지 않고" in message


@pytest.mark.parametrize(
    ("blocked", "expected", "absent"),
    [
        (True, "이 계좌는 계속 주문이 막혀 있습니다.", "이전 전략 규칙으로 계속 검증"),
        (False, "이전 전략 규칙으로 계속 검증합니다.", "계속 주문이 막혀"),
    ],
)
async def test_strategy_reload_failure_notice_states_the_block(
    blocked: bool, expected: str, absent: str
) -> None:
    from ante.eventbus.bus import EventBus
    from ante.eventbus.events import ConfigChangedEvent
    from ante.rule.engine import RuleEngine

    bus = EventBus()
    engine = RuleEngine(eventbus=bus, account_id="acc")
    engine.start()
    if blocked:
        engine.mark_strategy_rules_unavailable("not_dict")
    notices: list[Any] = []
    bus.subscribe(NotificationEvent, notices.append, priority=-1000)

    await bus.publish(
        ConfigChangedEvent(
            category="strategy_rule",
            key="accounts.acc.strategy_rules",
            new_value=json.dumps({"s": [{"type": "nope"}]}),
        )
    )

    assert len(notices) == 1
    assert expected in notices[0].message
    assert absent not in notices[0].message
    assert engine.rules_unavailable is blocked
