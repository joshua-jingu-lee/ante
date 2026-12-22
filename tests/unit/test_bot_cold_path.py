"""서버가 꺼져 있을 때의 ``bot remove`` — 삭제의 의도만 적고 접수로 답한다 (#3718).

칸마다 실제 SQLite 파일 하나를 두고 서버가 없는 CLI를 그 파일로 돈다. 꺼졌을 때의
삭제는 바라는 상태의 표에 「삭제」를 적을 뿐이다 — 시그널 키, 스냅샷, 예산, ``bots``
의 행은 그대로이고 정리는 다음 기동의 몫이다(기동의 칸은
``tests/unit/test_bot_boot_reconcile.py`` 의 M10들). 칸마다 답과 종료 코드와 출력의
바이트(stdout과 stderr를 합친 것)를 단언한다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner, Result

from ante.core import Database
from ante.member.models import Member

BOT = "bot-1"
_MASTER = Member(
    member_id="test-master",
    type="human",
    role="master",
    org="default",
    name="Test Master",
    status="active",
)
_ACCEPTED = "봇 삭제 접수 — 다음 기동에서 정리: bot-1"
_ACCEPTED_JSON = (
    "{\n"
    '  "status": "ok",\n'
    f'  "message": "{_ACCEPTED}",\n'
    '  "data": {\n'
    '    "bot_id": "bot-1",\n'
    '    "removed": true,\n'
    '    "cold_path": true,\n'
    '    "previous_status": "running",\n'
    '    "signal_key_revoked": false,\n'
    '    "budget_released": 0.0,\n'
    '    "cleanup": {\n'
    '      "cancelled": 0,\n'
    '      "failed": 0,\n'
    '      "lookup_failed": false,\n'
    '      "incomplete": 0,\n'
    '      "steps_failed": 0\n'
    "    }\n"
    "  }\n"
    "}\n"
)
_NOT_FOUND_JSON = (
    '{"status": "error", "code": "BOT_NOT_FOUND", "message": "Bot not found: bot-1"}\n'
)


async def _with_db(path: Path, body: Any) -> Any:
    db = Database(str(path))
    await db.connect()
    try:
        return await body(db)
    finally:
        await asyncio.wait_for(db.close(), timeout=5.0)


def _run(path: Path, body: Any) -> Any:
    return asyncio.run(_with_db(path, body))


def _seed(
    path: Path,
    *,
    status: str = "running",
    account_id: str = "acc-1",
    saved: tuple[str, str, int] | None = None,
) -> None:
    """봇 행 하나와 그 봇의 시그널 키, 예산, 스냅샷(그리고 ``saved`` 면 바라는 상태)."""

    async def body(db: Database) -> None:
        from ante.bot.desired_store import DESIRED_SCHEMA
        from ante.bot.manager import BOT_SCHEMA
        from ante.bot.signal_key import SignalKeyManager
        from ante.eventbus import EventBus
        from ante.treasury.treasury import Treasury

        await db.execute_script(BOT_SCHEMA)
        await db.execute_script(DESIRED_SCHEMA)
        await db.execute(
            "INSERT INTO bots (bot_id, name, strategy_id, account_id, config_json,"
            " status) VALUES (?, ?, ?, ?, ?, ?)",
            (BOT, "테스트봇", "strat", account_id, "{}", status),
        )
        if saved is not None:
            await db.execute(
                "INSERT INTO bot_desired (bot_id, desired, reason, ran, updated_at)"
                " VALUES (?, ?, ?, ?, '2026-01-01')",
                (BOT, *saved),
            )
        keys = SignalKeyManager(db)
        await keys.initialize()
        await keys.generate(BOT)
        treasury = Treasury(db=db, eventbus=EventBus(), account_id="acc-1")
        await treasury.initialize()
        await treasury.set_account_balance(1_000_000)
        await treasury.allocate(BOT, 250_000)

    _run(path, body)
    snapshot = path.parent / "strategies" / ".running" / BOT
    snapshot.mkdir(parents=True)
    (snapshot / "strategy.py").write_text("x = 1\n")


def _state(path: Path) -> dict[str, Any]:
    """꺼졌을 때의 삭제가 건드리면 안 되는 것과 바라는 상태의 행."""

    async def body(db: Database) -> dict[str, Any]:
        bots = await db.fetch_all("SELECT * FROM bots ORDER BY bot_id")
        desired = await db.fetch_one(
            "SELECT desired, reason, ran FROM bot_desired WHERE bot_id = ?", (BOT,)
        )
        keys = await db.fetch_all("SELECT bot_id FROM signal_keys")
        budgets = await db.fetch_all("SELECT bot_id, allocated FROM bot_budgets")
        released = await db.fetch_all(
            "SELECT bot_id FROM treasury_transactions WHERE transaction_type = ?",
            ("release",),
        )
        return {
            "bots": bots,
            "desired": None if desired is None else tuple(desired.values()),
            "keys": keys,
            "budgets": budgets,
            "released": released,
        }

    found: dict[str, Any] = _run(path, body)
    found["snapshot"] = (path.parent / "strategies" / ".running" / BOT).exists()
    return found


@pytest.fixture(autouse=True)
def _offline() -> Iterator[None]:
    with (
        patch(
            "ante.cli.main.authenticate_member",
            side_effect=lambda ctx: ctx.obj.update({"member": _MASTER}),
        ),
        patch("ante.cli.commands.bot.is_active_runtime", return_value=False),
    ):
        yield


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "ante.db"


def _remove(path: Path, mode: str = "json", bot_id: str = BOT) -> Result:
    from ante.cli.main import cli

    @asynccontextmanager
    async def open_db(ctx: Any, **_: Any) -> AsyncIterator[Database]:
        db = Database(str(path))
        await db.connect()
        try:
            yield db
        finally:
            await asyncio.wait_for(db.close(), timeout=5.0)

    args = ["bot", "remove", bot_id, "--yes"]
    with patch("ante.cli.commands.bot.open_cli_db", open_db):
        return CliRunner().invoke(
            cli,
            ["--format", "json", *args] if mode == "json" else args,
            env={"ANTE_MEMBER_TOKEN": "", "ANTE_CONFIG_DIR": str(path.parent)},
            catch_exceptions=False,
        )


def test_offline_remove_records_the_delete_and_touches_nothing_else(
    path: Path,
) -> None:
    """꺼졌을 때의 삭제는 「삭제」를 적고 접수로 답한다 — 키, 스냅샷, 예산, 봇의 행은
    그대로다."""
    _seed(path)
    before = _state(path)

    result = _remove(path)

    assert (result.exit_code, result.output) == (0, _ACCEPTED_JSON)
    after = _state(path)
    assert after["desired"] == ("delete", "command", 0)
    assert {k: v for k, v in after.items() if k != "desired"} == {
        k: v for k, v in before.items() if k != "desired"
    }
    assert after["keys"] == [{"bot_id": BOT}]
    assert after["budgets"] == [{"bot_id": BOT, "allocated": 250_000.0}]
    assert after["released"] == []
    assert after["snapshot"] is True


def test_offline_remove_answers_in_text(path: Path) -> None:
    _seed(path)

    result = _remove(path, "text")

    assert (result.exit_code, result.output) == (0, _ACCEPTED + "\n")


def test_offline_remove_keeps_that_the_bot_has_run(path: Path) -> None:
    """저장된 「돈 적이 있는가」는 꺼졌을 때의 삭제가 지우지 않는다."""
    _seed(path, saved=("run", "command", 1))

    result = _remove(path)

    assert (result.exit_code, result.output) == (0, _ACCEPTED_JSON)
    assert _state(path)["desired"] == ("delete", "command", 1)


def test_offline_remove_of_an_accepted_delete_is_the_same_acceptance(
    path: Path,
) -> None:
    """이미 삭제가 접수된 봇을 다시 꺼진 채 삭제하면 같은 접수다."""
    _seed(path)
    first = _remove(path)
    middle = _state(path)

    again = _remove(path)

    assert (first.exit_code, first.output) == (0, _ACCEPTED_JSON)
    assert (again.exit_code, again.output) == (0, _ACCEPTED_JSON)
    assert _state(path) == middle


def test_offline_remove_of_a_finished_delete_is_bot_not_found(path: Path) -> None:
    _seed(path, status="deleted", saved=("delete", "command", 1))
    before = _state(path)

    result = _remove(path)

    assert (result.exit_code, result.output) == (1, _NOT_FOUND_JSON)
    assert _state(path) == before


def test_offline_remove_of_a_missing_bot_is_bot_not_found(path: Path) -> None:
    _seed(path)
    before = _state(path)

    result = _remove(path, bot_id="bot-9")

    assert result.exit_code == 1
    assert result.output == _NOT_FOUND_JSON.replace("bot-1", "bot-9")
    assert _state(path) == before


def test_offline_remove_of_a_missing_bot_in_text(path: Path) -> None:
    _seed(path)

    result = _remove(path, "text", bot_id="bot-9")

    assert (result.exit_code, result.output) == (
        1,
        "Error: BOT_NOT_FOUND: Bot not found: bot-9\n",
    )


@pytest.mark.parametrize("account_id", ["default", ""])
def test_offline_remove_rejects_an_invalid_account_id_before_writing(
    path: Path, account_id: str
) -> None:
    """Refs #1241 SPLIT-2: 봇 행의 계좌 ID가 형식 밖이면 아무것도 적지 않고 거부한다."""
    _seed(path, account_id=account_id)
    before = _state(path)

    result = _remove(path)

    assert result.exit_code == 1
    assert '"code": "VALIDATION_ERROR"' in result.output
    assert _state(path) == before


def test_a_failed_offline_save_is_an_error_and_writes_nothing(path: Path) -> None:
    """저장이 실패하면 접수로 답하지 않는다 — 오류와 종료 코드 1, 표는 그대로다."""
    from ante.core.database import OperationalError

    _seed(path, saved=("stop", "rule_engine", 1))
    before = _state(path)

    async def fail(*_: Any, **__: Any) -> None:
        raise OperationalError("disk I/O error")

    with patch("ante.bot.desired_store.DesiredStore.save", fail):
        result = _remove(path)

    assert result.exit_code == 1
    assert _ACCEPTED not in result.output
    assert "disk I/O error" in result.output
    assert _state(path) == before
