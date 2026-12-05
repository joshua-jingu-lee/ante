"""#3346 계좌 규칙 저장값의 읽기가 데이터베이스 오류로 실패하면 저장하지 않는다.

그 읽기의 오류는 그대로 올라간다. 저장값을 해석할 수 없거나 목록이 아니어서
통째로 다시 쓸 때는 값 없이 경고 로그를 남기고, 저장값 없음·빈 목록은 그대로다.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from ante.core.database import Database
from ante.eventbus.events import ConfigChangedEvent, NotificationEvent
from ante.rule.config_update import update_account_rule_config
from tests.unit.test_rule_config_keys_2583 import KEY1, _World
from tests.unit.test_rule_update_daemon_seed_3043 import _dispatch

LOGGER = "ante.rule.config_update"
READ_SQL = "SELECT value FROM dynamic_config WHERE key = ?"
WRITE_SQL = "INSERT INTO dynamic_config ("
FAULT = "injected read failure"
DAILY = {"type": "daily_loss_limit", "enabled": True, "max_daily_loss_percent": 0.03}
EXPOSURE = {
    "type": "total_exposure_limit",
    "enabled": True,
    "max_exposure_percent": 0.5,
}
POSITION = {"type": "position_size", "enabled": True, "max_position_percent": 0.1}
UPDATED = {"type": "position_size", "enabled": True, "max_position_percent": 0.2}
SEED_DAILY = {
    "type": "daily_loss_limit",
    "enabled": True,
    "max_daily_loss_percent": 0.05,
}
SEEDS = [
    pytest.param(None, id="no-seed"),
    pytest.param([SEED_DAILY], id="seed"),
]
UNREADABLE = [
    pytest.param("{", "{", id="bad-json"),
    pytest.param(
        '[{"type": "daily_loss_limit", "max_daily_loss_percent": NaN}]',
        "NaN",
        id="nan",
    ),
    pytest.param('"off"', "off", id="str"),
    pytest.param("{}", "{}", id="dict"),
    pytest.param("null", "null", id="null"),
]


class _Seed:
    def __init__(self, rules: list[dict[str, Any]] | None) -> None:
        self._rules = rules

    def get(self, key: str, default: Any = None) -> Any:
        if self._rules is None or key != KEY1:
            return default
        return [dict(item) for item in self._rules]


def _fail_first(world: _World, sql_prefix: str) -> list[int]:
    real = world.db.fetch_one if sql_prefix == READ_SQL else world.db.execute
    calls: list[int] = []

    async def faulty(sql: str, params: tuple[Any, ...] = ()) -> Any:
        if sql.strip().startswith(sql_prefix) and KEY1 in params and not calls:
            calls.append(1)
            raise sqlite3.OperationalError(FAULT)
        return await real(sql, params)

    if sql_prefix == READ_SQL:
        world.db.fetch_one = faulty  # type: ignore[method-assign]
    else:
        world.db.execute = faulty  # type: ignore[method-assign]
    return calls


async def _update(
    world: _World, seed: list[dict[str, Any]] | None, *, eventbus: Any = None
) -> dict[str, Any]:
    return await update_account_rule_config(
        account_service=world.account_service,
        dynamic_config=world.dyn,
        account_id="acc1",
        rule_type="position_size",
        params={"max_position_percent": 0.2},
        changed_by="test",
        config=_Seed(seed),
        eventbus=eventbus,
    )


async def _raw(world: _World) -> str | None:
    return await world.raw()


async def _put_raw(world: _World, raw: str) -> None:
    await world.db.execute(
        "INSERT INTO dynamic_config (key, value, category) VALUES (?, ?, 'rule')",
        (KEY1, raw),
    )


def _events(world: _World) -> tuple[list[ConfigChangedEvent], list[NotificationEvent]]:
    changes: list[ConfigChangedEvent] = []
    notes: list[NotificationEvent] = []

    async def on_change(event: Any) -> None:
        changes.append(event)

    async def on_note(event: Any) -> None:
        notes.append(event)

    world.bus.subscribe(ConfigChangedEvent, on_change)
    world.bus.subscribe(NotificationEvent, on_note)
    return changes, notes


def _engine_configs(world: _World) -> list[dict[str, Any]]:
    return sorted(
        (dict(r.config) for r in world.engine()._account_rules),
        key=lambda c: str(c["type"]),
    )


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING
    ]


@pytest.fixture
async def world(tmp_path: Path):
    database = Database(str(tmp_path / "t.db"))
    await database.connect()
    w = _World(database)
    await w.dyn.initialize()
    yield w
    await database.close()


async def _store_three(world: _World) -> None:
    await world.store_raw("acc1", [dict(DAILY), dict(EXPOSURE), dict(POSITION)])


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", SEEDS)
async def test_read_error_stores_nothing_and_raises(
    world: _World, seed: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    await _store_three(world)
    await world.start()
    before_raw = await _raw(world)
    before_engine = _engine_configs(world)
    before_history = len(await world.dyn.get_history(KEY1))
    changes, notes = _events(world)
    calls = _fail_first(world, READ_SQL)

    with pytest.raises(sqlite3.OperationalError, match=FAULT):
        await _update(world, seed, eventbus=world.bus)

    assert calls == [1]
    assert await _raw(world) == before_raw
    assert _engine_configs(world) == before_engine
    assert len(await world.dyn.get_history(KEY1)) == before_history
    assert changes == []
    assert notes == []
    assert _warnings(caplog) == []


@pytest.mark.asyncio
async def test_read_error_releases_the_account_lock(world: _World) -> None:
    await _store_three(world)
    calls = _fail_first(world, READ_SQL)
    with contextlib.suppress(sqlite3.OperationalError):
        await _update(world, None)
    assert calls == [1]

    result = await asyncio.wait_for(_update(world, None), 5)

    assert result["dropped_items"] == []
    assert UPDATED in json.loads(await _raw(world) or "null")


@pytest.mark.asyncio
async def test_ipc_read_error_is_the_existing_execution_error(world: _World) -> None:
    await _store_three(world)
    before_raw = await _raw(world)
    _fail_first(world, READ_SQL)

    response = await _dispatch(
        world,
        None,
        {
            "account_id": "acc1",
            "rule_type": "position_size",
            "params": {"max_position_percent": 0.2},
        },
    )

    assert response["status"] == "error", response
    assert response["error"] == {"code": "EXECUTION_ERROR", "message": FAULT}
    assert await _raw(world) == before_raw


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize(("raw", "fragment"), UNREADABLE)
async def test_rewriting_an_unusable_value_warns_once_without_the_value(
    world: _World,
    seed: Any,
    raw: str,
    fragment: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    await _put_raw(world, raw)
    _, notes = _events(world)

    result = await _update(world, seed, eventbus=world.bus)

    assert json.loads(await _raw(world) or "null") == (seed or []) + [UPDATED]
    assert result["dropped_items"] == []
    assert notes == []
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    record = warnings[0]
    message = record.getMessage()
    assert "acc1" in message
    assert KEY1 in message
    assert fragment not in message
    assert record.exc_info is None


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("raw", [None, "[]"], ids=["absent", "empty-list"])
async def test_absent_or_empty_value_is_unchanged_and_silent(
    world: _World,
    seed: Any,
    raw: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    if raw is not None:
        await _put_raw(world, raw)
    _, notes = _events(world)

    result = await _update(world, seed, eventbus=world.bus)

    assert json.loads(await _raw(world) or "null") == (seed or []) + [UPDATED]
    assert result["dropped_items"] == []
    assert notes == []
    assert _warnings(caplog) == []


@pytest.mark.asyncio
async def test_failed_write_of_an_unusable_value_does_not_warn(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    await _put_raw(world, '"off"')
    _fail_first(world, WRITE_SQL)

    with pytest.raises(sqlite3.OperationalError, match=FAULT):
        await _update(world, None)

    assert await _raw(world) == '"off"'
    assert _warnings(caplog) == []
