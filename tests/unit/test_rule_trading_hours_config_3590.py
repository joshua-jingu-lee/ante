"""#3590 거래 시간 규칙의 설정은 검사와 생성과 평가가 하나의 해석을 쓴다.

형식 밖의 값의 부류는 이슈의 번호로만 가리킨다. 값은 테스트의 몸에만 둔다.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, tzinfo
from typing import Any

import pytest

from ante.core import clock
from ante.core.database import Database
from ante.main import _notify_rules_unavailable
from ante.rule.base import RuleContext, RuleResult
from ante.rule.config_update import (
    store_strategy_rule_config,
    update_account_rule_config,
)
from ante.rule.engine import RuleEngine, build_rules, build_strategy_rules
from ante.rule.exceptions import RuleConfigError
from ante.rule.global_rules import TradingHoursRule
from tests.unit.test_rule_load_broken_value import (
    KEY1,
    _Captured,
    _changed,
    _rule_types,
    _services,
    _World,
)

FIXED_ERRORS = {
    "allowed_hours must be 'HH:MM-HH:MM' format",
    "allowed_hours start must not be later than its end",
    "timezone must be a string",
}

REJECTED = [
    pytest.param("allowed_hours", [900, True, ["09:00", "15:30"], {"a": 1}], id="cls1"),
    pytest.param("allowed_hours", [0, False, None, [], {}], id="cls2"),
    pytest.param("allowed_hours", ["09:00-12:00-15:30", "09:00--15:30"], id="cls3"),
    pytest.param("allowed_hours", ["09:00Z-15:30Z", "09:00+09:00-15:30"], id="cls4"),
    pytest.param("allowed_hours", ["15:30-09:00"], id="cls6"),
    pytest.param("timezone", [123, ["Asia/Seoul"]], id="cls8"),
]
ACCEPTED = [
    pytest.param(["09:00:00-15:30:00", "0900-1530", "T09:00-T15:30"], id="cls5"),
    pytest.param([""], id="cls7"),
]
PROBES = [
    time(0, 0),
    time(8, 59, 59, 999999),
    time(9, 0),
    time(12, 0),
    time(15, 30),
    time(15, 30, 0, 1),
    time(23, 59, 59, 999999),
]


class _FixedClock:
    def __init__(self, at: datetime) -> None:
        self._at = at

    def now(self, tz: tzinfo | None) -> datetime:
        return self._at.astimezone(tz or UTC)

    def monotonic(self) -> float:
        return 1000.0


def _cfg(key: str, value: Any) -> dict[str, Any]:
    return {"type": "trading_hours", key: value}


def _judge(rule: TradingHoursRule, now: time, **fields: Any) -> RuleResult:
    context = RuleContext(
        account_id="acc-3590", metadata={"current_time": now}, **fields
    )
    return rule.evaluate(context).result


def _judgments(rule: TradingHoursRule) -> list[RuleResult]:
    return [_judge(rule, now) for now in PROBES]


@pytest.mark.parametrize(("key", "values"), REJECTED)
def test_rejected_class_fails_check_and_creation(key: str, values: list[Any]) -> None:
    for value in values:
        config = _cfg(key, value)
        errors = TradingHoursRule.config_errors(config)
        assert errors, value
        assert set(errors) <= FIXED_ERRORS
        with pytest.raises(RuleConfigError) as created:
            RuleEngine._create_rule(config)
        with pytest.raises(RuleConfigError):
            TradingHoursRule("trading_hours", config)
        for shown in (*errors, str(created.value)):
            assert repr(value) not in shown
            if isinstance(value, str):
                assert value not in shown


@pytest.mark.parametrize("values", ACCEPTED)
def test_accepted_class_keeps_the_same_meaning(values: list[str]) -> None:
    plain = TradingHoursRule("trading_hours", _cfg("allowed_hours", "09:00-15:30"))
    for value in values:
        config = _cfg("allowed_hours", value)
        assert TradingHoursRule.config_errors(config) == []
        rule = RuleEngine._create_rule(config)
        assert isinstance(rule, TradingHoursRule)
        assert _judgments(rule) == _judgments(plain)


def test_wellformed_config_judges_at_its_boundaries() -> None:
    rule = TradingHoursRule("trading_hours", _cfg("allowed_hours", " 10:00 - 14:00 "))
    context = RuleContext(account_id="acc-3590", metadata={"current_time": time(9, 0)})

    rejected = rule.evaluate(context)

    assert rejected.result == RuleResult.REJECT
    assert rejected.metadata["allowed_hours"] == "10:00-14:00"
    assert rejected.message.endswith("(allowed: 10:00-14:00)")
    assert _judge(rule, time(10, 0)) == RuleResult.PASS
    assert _judge(rule, time(14, 0)) == RuleResult.PASS
    assert _judge(rule, time(14, 0, 0, 1)) == RuleResult.REJECT


def test_account_hours_other_than_default_ignore_the_config() -> None:
    rule = TradingHoursRule("trading_hours", _cfg("allowed_hours", "10:00-14:00"))
    fields = {"trading_hours_start": "08:00", "trading_hours_end": "16:00"}

    assert _judge(rule, time(8, 30), **fields) == RuleResult.PASS
    assert _judge(rule, time(16, 0, 0, 1), **fields) == RuleResult.REJECT


def test_evaluation_reads_the_value_parsed_at_creation() -> None:
    rule = TradingHoursRule("trading_hours", _cfg("allowed_hours", "10:00-14:00"))
    rule.config["allowed_hours"] = 900
    rule.config["timezone"] = 123

    assert _judge(rule, time(12, 0)) == RuleResult.PASS
    assert _judge(rule, time(9, 0)) == RuleResult.REJECT
    noon_in_seoul = datetime(2026, 1, 5, 3, 0, tzinfo=UTC)
    with clock.use_clock(_FixedClock(noon_in_seoul)):
        unzoned = rule.evaluate(RuleContext(account_id="acc-3590", timezone=""))
    assert unzoned.result == RuleResult.PASS
    assert "reject_code" not in unzoned.metadata


# ── 저장하는 길 ──────────────────────────────────────────────────────────────

BAD_ITEM = {"type": "trading_hours", "allowed_hours": "09:00-12:00-15:30"}


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "t.db"))
    await database.connect()
    yield database
    await database.close()


async def _update_hours(world: _World, value: Any) -> dict[str, Any]:
    return await update_account_rule_config(
        account_service=world.account_service,
        dynamic_config=world.dyn,
        account_id="acc1",
        rule_type="trading_hours",
        params={"allowed_hours": value},
        changed_by="test",
    )


async def test_rule_update_refuses_and_stores_nothing(db) -> None:
    world = _World(db)
    await world.dyn.initialize()

    with pytest.raises(ValueError, match="HH:MM-HH:MM"):
        await _update_hours(world, BAD_ITEM["allowed_hours"])

    assert (
        await db.fetch_one("SELECT value FROM dynamic_config WHERE key=?", (KEY1,))
        is None
    )


async def test_strategy_rule_check_and_store_refuse(db) -> None:
    world = _World(db)
    await world.store_rules()
    manager = await world.start()

    assert manager.strategy_rules_error("acc1", [BAD_ITEM]) is not None
    ok = {"type": "trading_hours", "allowed_hours": "09:00:00-15:30:00"}
    assert manager.strategy_rules_error("acc1", [ok]) is None
    with pytest.raises(RuleConfigError):
        await store_strategy_rule_config(
            dynamic_config=world.dyn,
            account_id="acc1",
            strategy_id="s1",
            rules=[BAD_ITEM],
            changed_by="test",
            build_strategy_rules=build_strategy_rules,
            build_rules=build_rules,
            snapshot=lambda: ([], None),
        )
    assert await world.dyn.get("accounts.acc1.strategy_rules", None) is None


async def _stored_world(db: Database, item: dict[str, Any]) -> _World:
    world = _World(db)
    await world.store_rules()
    await world.dyn.set(KEY1, [item], category="rule", changed_by="test")
    await world.start()
    return world


async def test_stored_rejected_value_blocks_then_rule_update_releases(db) -> None:
    world = await _stored_world(db, BAD_ITEM)
    manager = world.manager
    assert manager is not None
    cap = _Captured(world.bus)
    assert manager.rules_unavailable_accounts() == {"acc1": "invalid_item"}

    await _notify_rules_unavailable(_services(manager, world.bus))
    assert [n.level for n in cap.notifications] == ["error"]
    assert "acc1" in cap.notifications[0].message
    assert BAD_ITEM["allowed_hours"] not in cap.notifications[0].message

    await _update_hours(world, "09:00-15:30")

    engine = manager.get("acc1")
    assert engine.rules_unavailable is False
    assert "trading_hours" in _rule_types(engine)


@pytest.mark.parametrize("values", ACCEPTED)
async def test_stored_accepted_value_is_not_blocked(db, values: list[str]) -> None:
    for value in values:
        world = await _stored_world(
            db, {"type": "trading_hours", "allowed_hours": value}
        )
        manager = world.manager
        assert manager is not None
        assert manager.rules_unavailable_accounts() == {}
        assert "trading_hours" in _rule_types(manager.get("acc1"))


async def test_reload_with_rejected_value_keeps_previous_rules(db) -> None:
    world = _World(db)
    await world.store_rules()
    manager = await world.start()
    engine = manager.get("acc1")
    before = list(engine._account_rules)
    cap = _Captured(world.bus)

    await engine._on_config_changed(_changed("rule", KEY1, [BAD_ITEM]))

    assert all(a is b for a, b in zip(engine._account_rules, before, strict=True))
    assert engine.rules_unavailable is False
    assert [n.level for n in cap.notifications] == ["error"]
