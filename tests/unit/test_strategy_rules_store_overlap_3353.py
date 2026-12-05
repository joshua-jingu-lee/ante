"""#3353 전략 규칙 저장의 적재 확인은 저장 lock 안에서 한다."""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from ante.config.dynamic import DynamicConfigService
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import NotificationEvent
from ante.rule.config_update import strategy_rules_config_key
from ante.rule.exceptions import RuleError
from ante.rule.manager import RuleEngineManager

ACCOUNT = "acc"
STRATEGY = "s1"
KEY = strategy_rules_config_key(ACCOUNT)
DROP_TITLE = "전략 규칙 저장값에서 쓸 수 없는 항목을 버림"
RELOAD_TITLE = "전략 규칙을 다시 읽지 못함 — 이전 규칙 유지"
APPLIED_LATER = "저장됐고 재기동 때 적용된다"
DROP_LOG = "전략 규칙 저장값에서 쓸 수 없는 항목을 버림"
RELOAD_LOG = "전략 룰 재로드 실패"
RULES_A = [{"type": "position_size", "max_position_amount": 1.0}]
RULES_B = [{"type": "position_size", "max_position_amount": 2.0}]
UNWRITABLE = {"s2": [{"type": "nope"}]}


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "t.db"))
    await database.connect()
    yield database
    await database.close()


class _World:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.bus = EventBus()
        self.dyn = DynamicConfigService(db, self.bus)
        self.manager = RuleEngineManager(eventbus=self.bus, account_service=MagicMock())
        self.engine = self.manager.create_engine(ACCOUNT)
        self.notices: list[NotificationEvent] = []
        self.bus.subscribe(NotificationEvent, self.notices.append)

    async def start(self, stored: Any) -> None:
        await self.dyn.initialize()
        await self.db.execute(
            "INSERT INTO dynamic_config (key, value, category) VALUES (?, ?, ?)",
            (KEY, json.dumps(stored), "strategy_rule"),
        )

    async def store(self, rules: list[Any]) -> None:
        await self.manager.store_strategy_rules(
            dynamic_config=self.dyn,
            account_id=ACCOUNT,
            strategy_id=STRATEGY,
            rules=rules,
            changed_by="test",
        )

    async def stored(self) -> Any:
        row = await self.db.fetch_one(
            "SELECT value FROM dynamic_config WHERE key = ?", (KEY,)
        )
        return json.loads(row["value"])


def _messages(caplog: pytest.LogCaptureFixture, text: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if text in r.getMessage()]


async def test_overlapping_store_with_dropped_item_succeeds_for_both(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    world = _World(db)
    await world.start(UNWRITABLE)
    outcome: dict[str, Any] = {}

    async def _store_b_during_drop_notice(event: NotificationEvent) -> None:
        if event.title != DROP_TITLE or "b" in outcome:
            return
        try:
            await world.store(RULES_B)
        except Exception as exc:
            outcome["b"] = exc
        else:
            outcome["b"] = None

    world.bus.subscribe(NotificationEvent, _store_b_during_drop_notice)
    caplog.set_level(logging.WARNING)

    await world.store(RULES_A)

    assert outcome == {"b": None}
    assert await world.stored() == {"s2": [], STRATEGY: RULES_B}
    assert world.engine.strategy_rule_configs(STRATEGY) == [
        {"type": "position_size", "max_position_amount": 2.0}
    ]
    assert world.engine.strategy_rules_unavailable_cause is None
    assert [e.title for e in world.notices] == [DROP_TITLE]
    assert len(_messages(caplog, DROP_LOG)) == 1


async def test_engine_reload_failure_with_dropped_item_still_fails(
    db: Database, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(db)
    await world.start(UNWRITABLE)

    def _broken(value: Any) -> None:
        raise RuntimeError("reload handler broken")

    monkeypatch.setattr(world.engine, "apply_stored_strategy_rules", _broken)
    caplog.set_level(logging.WARNING)

    with pytest.raises(RuleError, match=APPLIED_LATER):
        await world.store(RULES_A)

    assert await world.stored() == {"s2": [], STRATEGY: RULES_A}
    assert world.engine.strategy_rule_configs(STRATEGY) == []
    assert [(e.level, e.title) for e in world.notices] == [
        ("error", RELOAD_TITLE),
        ("warning", DROP_TITLE),
    ]
    logged = [
        r.getMessage()
        for r in caplog.records
        if RELOAD_LOG in r.getMessage() or DROP_LOG in r.getMessage()
    ]
    assert len(logged) == 2
    assert RELOAD_LOG in logged[0]
    assert DROP_LOG in logged[1]


async def test_blocked_strategy_rules_stay_blocked_and_fail(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(db)
    await world.start({STRATEGY: []})
    world.engine.mark_strategy_rules_unavailable("not_dict")

    def _broken(value: Any) -> None:
        raise RuntimeError("reload handler broken")

    monkeypatch.setattr(world.engine, "apply_stored_strategy_rules", _broken)

    with pytest.raises(RuleError, match=APPLIED_LATER):
        await world.store(RULES_A)

    assert world.engine.strategy_rules_unavailable_cause == "not_dict"
    assert await world.stored() == {STRATEGY: RULES_A}
    assert [(e.level, e.title) for e in world.notices] == [("error", RELOAD_TITLE)]
