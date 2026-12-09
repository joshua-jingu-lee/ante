"""서버가 꺼진 ``strategy set-status`` 가 손상된 전략 행을 분류하는 칸 (#3476).

실제 ``StrategyRegistry`` 와 임시 DB 위에서 돈다. 손상된 행의 값 오류는 상태
전이 충돌이 아니라 이 명령의 미분류 코드 ``STRATEGY_ERROR`` 로 나가고, 행은
바뀌지 않는다. 허용되지 않은 전이와 채택 목표의 칸은 수정 전의 출력 그대로다.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner, Result

from ante.cli.main import cli
from ante.core import Database
from ante.member.models import Member, MemberRole, MemberType
from ante.strategy.registry import StrategyRegistry

_MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=[],
)

_ID = "demo_v1"
_BROKEN_JSON = (
    "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"
)


def _set_master(ctx: click.Context) -> None:
    ctx.obj = ctx.obj or {}
    ctx.obj["member"] = _MASTER


async def _seed(db_path: Path, column: str | None, value: str | None) -> None:
    database = Database(str(db_path))
    await database.connect()
    try:
        registry = StrategyRegistry(database)
        await registry.initialize()
        await database.execute(
            "INSERT INTO strategies (strategy_id, name, version, filepath, status, "
            "registered_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                _ID,
                "demo",
                "1.0.0",
                "strategies/demo.py",
                "registered",
                "2026-11-01T00:00:00+00:00",
            ),
        )
        if column is not None:
            await database.execute(
                f"UPDATE strategies SET {column} = ? WHERE strategy_id = ?",
                (value, _ID),
            )
    finally:
        await database.close()


def _row(db_path: Path) -> tuple[object, ...]:
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM strategies WHERE strategy_id = ?", (_ID,)
        ).fetchone()
    assert row is not None
    return tuple(row)


def _invoke(db_path: Path, mode: str, status: str) -> Result:
    with (
        patch("ante.cli.main.get_db_path", return_value=str(db_path)),
        patch("ante.cli.cold_path.is_active_runtime", return_value=False),
        patch("ante.cli.main.authenticate_member", side_effect=_set_master),
    ):
        return CliRunner(mix_stderr=False).invoke(
            cli,
            ["--format", mode, "strategy", "set-status", _ID, "--status", status],
        )


def _assert_exit(result: Result, mode: str, code: str, message: str) -> None:
    assert result.exit_code == 1, (result.stdout, result.stderr)
    if mode == "json":
        assert json.loads(result.stdout) == {
            "status": "error",
            "code": code,
            "message": message,
        }
        assert result.stderr == ""
    else:
        assert result.stdout == ""
        assert result.stderr.splitlines() == [f"Error: {code}: {message}"]


@pytest.mark.parametrize("mode", ["json", "text"])
@pytest.mark.parametrize(
    ("column", "value", "message"),
    [
        pytest.param(
            "status", "weird", "'weird' is not a valid StrategyStatus", id="status"
        ),
        pytest.param(
            "registered_at",
            "not-a-date",
            "Invalid isoformat string: 'not-a-date'",
            id="registered-at",
        ),
        pytest.param("validation_warnings", "{broken", _BROKEN_JSON, id="warnings"),
        pytest.param("risks", "{broken", _BROKEN_JSON, id="risks"),
    ],
)
def test_corrupt_row_is_unclassified(
    tmp_path: Path, mode: str, column: str, value: str, message: str
) -> None:
    db_path = tmp_path / "strategy.db"
    asyncio.run(_seed(db_path, column, value))
    before = _row(db_path)

    result = _invoke(db_path, mode, "archived")

    _assert_exit(result, mode, "STRATEGY_ERROR", message)
    assert _row(db_path) == before


@pytest.mark.parametrize("mode", ["json", "text"])
@pytest.mark.parametrize(
    ("column", "value", "status", "message"),
    [
        pytest.param(
            "status",
            "archived",
            "archived",
            "전환 불가: archived → archived (허용: )",
            id="transition",
        ),
        pytest.param(
            None,
            None,
            "adopted",
            "전략 채택은 strategy_adopt 결재로만 할 수 있습니다: demo_v1 (registered)",
            id="adoption",
        ),
    ],
)
def test_transition_errors_keep_output(
    tmp_path: Path,
    mode: str,
    column: str | None,
    value: str | None,
    status: str,
    message: str,
) -> None:
    db_path = tmp_path / "strategy.db"
    asyncio.run(_seed(db_path, column, value))
    before = _row(db_path)

    result = _invoke(db_path, mode, status)

    _assert_exit(result, mode, "STRATEGY_INVALID_STATUS_TRANSITION", message)
    assert _row(db_path) == before
