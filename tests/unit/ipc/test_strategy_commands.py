"""strategy.set_status의 IPC 응답·서비스 호출·감사 기록 특성 테스트 (#2683 ①).

서비스는 실제 ``StrategyRegistry.update_status``다. 저장소 조회(``get``)와 DB만
대역이라, 핸들러가 열거형이 아닌 값을 넘기면 서비스의 ``.value``에서 응답이 바뀐다.
"""

from __future__ import annotations

import typing
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.core.registry import ServiceRegistry
from ante.ipc.registry import CommandRegistry, register_all_handlers
from ante.ipc.requests import StrategySetStatusRequest
from ante.ipc.server import IPCServer, IPCServerState
from ante.strategy.registry import StrategyRecord, StrategyRegistry, StrategyStatus
from tests.unit.ipc.validation_messages import validation_message

ACTOR = "ops-lead"
UPDATE_SQL = (
    "UPDATE strategies SET status = ? "
    "WHERE strategy_id = ? AND status = ? RETURNING strategy_id"
)


class _Registry(StrategyRegistry):
    def __init__(self, db: Any, current: StrategyStatus) -> None:
        super().__init__(db)
        self.gets: list[str] = []
        self._record = StrategyRecord(
            strategy_id="s-9",
            name="demo",
            version="1.0.0",
            filepath="strategies/demo.py",
            status=current,
            registered_at=datetime(2026, 11, 1, tzinfo=UTC),
        )

    async def get(self, strategy_id: str) -> StrategyRecord | None:
        self.gets.append(strategy_id)
        return self._record


class _Harness:
    def __init__(self, current: StrategyStatus, *, raw_row: Any = None) -> None:
        self.db = MagicMock()
        self.db.execute = AsyncMock(return_value=None)
        self.db.execute_fetch_one = AsyncMock(return_value={"strategy_id": "s-9"})
        self.db.fetch_one = AsyncMock(return_value=raw_row)
        self.strategy_registry: StrategyRegistry = (
            _Registry(self.db, current)
            if raw_row is None
            else StrategyRegistry(self.db)
        )
        self.audit_logger = MagicMock()
        self.audit_logger.log = AsyncMock(return_value=None)
        registry = CommandRegistry()
        register_all_handlers(registry)
        services = ServiceRegistry(
            account=MagicMock(),
            bot_manager=MagicMock(),
            treasury_manager=MagicMock(),
            dynamic_config=MagicMock(),
            approval=MagicMock(),
            reconciler=MagicMock(),
            eventbus=MagicMock(),
            strategy_registry=self.strategy_registry,
            audit_logger=self.audit_logger,
        )
        self.server = IPCServer("/tmp/unused.sock", services, registry)
        self.server._state = IPCServerState.RUNNING

    async def send(self, args: Any) -> dict:
        return await self.server._dispatch(
            {
                "id": "req-1",
                "command": "strategy.set_status",
                "args": args,
                "actor": ACTOR,
            }
        )


@pytest.mark.asyncio
async def test_set_status_updates_the_registry_and_audits() -> None:
    harness = _Harness(StrategyStatus.REGISTERED)
    response = await harness.send({"strategy_id": "s-9", "status": "archived"})
    assert response == {
        "id": "req-1",
        "status": "ok",
        "result": {"strategy_id": "s-9", "status": "archived"},
    }
    assert harness.strategy_registry.gets == ["s-9"]
    harness.db.execute_fetch_one.assert_awaited_once_with(
        UPDATE_SQL, ("archived", "s-9", "registered")
    )
    harness.db.execute.assert_not_awaited()
    harness.audit_logger.log.assert_awaited_once_with(
        member_id="ops-lead",
        action="strategy.set_status",
        resource="strategy:s-9",
        detail="status=archived",
        ip="",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "target", "message"),
    [
        (
            StrategyStatus.ARCHIVED,
            "archived",
            "전환 불가: archived → archived (허용: )",
        ),
        (
            StrategyStatus.ARCHIVED,
            "registered",
            "전환 불가: archived → registered (허용: )",
        ),
        (
            StrategyStatus.ADOPTED,
            "registered",
            "전환 불가: adopted → registered (허용: archived)",
        ),
    ],
    ids=["archived-archived", "archived-registered", "adopted-registered"],
)
async def test_set_status_transition_reject_keeps_the_service_message(
    current: StrategyStatus, target: str, message: str
) -> None:
    harness = _Harness(current)
    response = await harness.send({"strategy_id": "s-9", "status": target})
    assert response == {
        "id": "req-1",
        "status": "error",
        "error": {
            "code": "STRATEGY_INVALID_STATUS_TRANSITION",
            "message": message,
        },
    }
    harness.db.execute.assert_not_awaited()
    harness.db.execute_fetch_one.assert_not_awaited()
    harness.audit_logger.log.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_status_on_a_corrupt_row_is_not_a_transition_reject() -> None:
    row = {
        "strategy_id": "s-9",
        "name": "demo",
        "version": "1.0.0",
        "filepath": "strategies/demo.py",
        "status": "weird",
        "registered_at": "2026-11-01T00:00:00+00:00",
        "description": "",
        "validation_warnings": "[]",
    }
    harness = _Harness(StrategyStatus.REGISTERED, raw_row=row)
    response = await harness.send({"strategy_id": "s-9", "status": "archived"})
    assert response["status"] == "error"
    assert response["error"]["code"] != "STRATEGY_INVALID_STATUS_TRANSITION"
    assert "weird" in response["error"]["message"]
    harness.db.fetch_one.assert_awaited_once()
    harness.db.execute.assert_not_awaited()
    harness.db.execute_fetch_one.assert_not_awaited()
    harness.audit_logger.log.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "current", [StrategyStatus.REGISTERED, StrategyStatus.ARCHIVED]
)
async def test_set_status_refuses_adoption(current: StrategyStatus) -> None:
    harness = _Harness(current)
    response = await harness.send({"strategy_id": "s-9", "status": "adopted"})
    assert response == {
        "id": "req-1",
        "status": "error",
        "error": {
            "code": "STRATEGY_INVALID_STATUS_TRANSITION",
            "message": (
                "전략 채택은 strategy_adopt 결재로만 할 수 있습니다: s-9 "
                f"({current.value})"
            ),
        },
    }
    harness.db.execute.assert_not_awaited()
    harness.db.execute_fetch_one.assert_not_awaited()
    harness.audit_logger.log.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_status_outside_the_status_values() -> None:
    harness = _Harness(StrategyStatus.REGISTERED)
    response = await harness.send({"strategy_id": "s-9", "status": "bogus"})
    assert response == {
        "id": "req-1",
        "status": "error",
        "error": {
            "code": "VALIDATION_ERROR",
            "message": validation_message(
                "strategy.set_status", ("status", "literal_error")
            ),
        },
    }
    assert harness.strategy_registry.gets == []
    harness.audit_logger.log.assert_not_awaited()


def test_status_literal_is_the_strategy_status_values() -> None:
    members = typing.get_args(
        StrategySetStatusRequest.model_fields["status"].annotation
    )
    assert len(members) == len(set(members)) > 0
    assert set(members) == {status.value for status in StrategyStatus}
