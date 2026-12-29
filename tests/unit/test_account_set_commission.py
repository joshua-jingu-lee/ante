"""계좌의 수수료율을 고치는 명령과 그 확인 (#3962).

명령은 ``CliRunner`` 로 실제 임시 DB와 임시 설정에 돌린다. 바꿔 끼우는 것은 멤버의
인증뿐이다. 서버를 대신하는 다른 프로세스는 실행 잠금을 잡는 함수만 부른다. 잠금과
설정의 자리는 모두 ``tmp_path`` 아래이고, 픽스처가 그것을 먼저 단언한다.
"""

from __future__ import annotations

import ast
import asyncio
import errno
import fcntl
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator, Coroutine, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner, Result

import ante.main as main_module
from ante.account.crypto import decrypt_credentials
from ante.account.errors import AccountAlreadySuspendedError, AccountError
from ante.account.models import Account, AccountStatus, TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.account.service import AccountService
from ante.audit import AuditLogger
from ante.bot.exceptions import BotNotFoundError
from ante.cli import cold_path
from ante.cli.commands import account as account_cli
from ante.cli.main import cli
from ante.config import Config
from ante.core import clock
from ante.core.database import Database, OperationalError
from ante.db.migrations import run_migrations
from ante.eventbus import EventBus
from ante.eventbus.events import AccountActivatedEvent, OrderApprovedEvent
from ante.member.models import Member, MemberRole, MemberType
from ante.trade.order_tracker import ORDER_TRACKER_SCHEMA
from ante.treasury.treasury import TREASURY_SCHEMA
from tests.unit._leftover_rig import relisted, restored
from tests.unit._stop_limit_rig import ACCOUNT as DESK
from tests.unit._stop_limit_rig import BOT as DESK_BOT
from tests.unit._stop_limit_rig import Desk, Hands, signal, within
from tests.unit._virtual_fee_rig import QUOTE, Book

_SRC = Path(main_module.__file__).parent
ACC = "acc-1"
BUY, SELL = "buy_commission_rate", "sell_commission_rate"
STORED = {BUY: 0.00015, SELL: 0.00195}
CREDENTIALS = {"app_key": "k", "app_secret": "s", "account_no": "5012-01"}
RUNNING = "ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER"
RESERVED = "ACCOUNT_HAS_OPEN_RESERVATIONS"
MISSING = "CLI_MISSING_REQUIRED_INPUT"
ALREADY = "시스템이 이미 실행 중입니다 (lock={})"

# 서버를 대신하는 프로세스: 잠금을 잡는 함수만 부르고, 바깥 기한에 스스로 끝난다.
_SERVER = """
import os, sys, threading
from pathlib import Path
timer = threading.Timer(60, lambda: os._exit(3))
timer.daemon = True
timer.start()
import ante.main as main
from ante.config import Config
fd = main._acquire_runtime_lock(Config.load(config_dir=Path(sys.argv[1])))
print("held", flush=True)
sys.stdin.read()
main._release_runtime_lock(fd)
"""


def _member(*scopes: str, master: bool = False) -> Member:
    return Member(
        member_id="m-1",
        type=MemberType.HUMAN if master else MemberType.AGENT,
        role=MemberRole.MASTER if master else MemberRole.DEFAULT,
        org="default",
        name="m",
        status="active",
        scopes=list(scopes),
    )


class Env:
    """임시 설정 하나와 그 DB."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.db_path = root / "db" / "ante.db"
        self.member = _member(master=True)

    @property
    def config(self) -> Config:
        return Config.load(config_dir=self.root)

    @property
    def lock(self) -> Path:
        return main_module._runtime_lock_path(self.config)

    @property
    def held(self) -> bool:
        return main_module.runtime_lock_held(self.config)

    def cli(self, *args: str, fmt: str = "json") -> Result:
        with patch(
            "ante.cli.main.authenticate_member",
            side_effect=lambda ctx: ctx.obj.update({"member": self.member}),
        ):
            return CliRunner(mix_stderr=False).invoke(
                cli,
                ["--config-dir", str(self.root), "--format", fmt, "account", *args],
            )

    def set(self, *args: str, fmt: str = "json", account: str = ACC) -> Result:
        return self.cli("set-commission", account, *args, fmt=fmt)

    def info(self, account: str = ACC) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.cli("info", account).stdout)["data"]
        return data

    def sql(self, statement: str, *params: Any) -> list[dict[str, Any]]:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(statement, params)]

    def row(self, account: str = ACC) -> dict[str, Any]:
        (row,) = self.sql("SELECT * FROM accounts WHERE account_id = ?", account)
        return row

    def rates(self, account: str = ACC) -> dict[str, float]:
        return {name: self.row(account)[name] for name in STORED}

    def audits(self) -> list[tuple[str, str, str, str]]:
        found = self.sql("SELECT name FROM sqlite_master WHERE name = 'audit_log'")
        if not found:
            return []
        names = ("member_id", "action", "resource", "detail")
        rows = self.sql("SELECT * FROM audit_log ORDER BY id")
        return [tuple(row[name] for name in names) for row in rows]  # type: ignore[misc]

    def server(self) -> subprocess.Popen[str]:
        """실행 잠금을 잡으려는 다른 프로세스."""
        return subprocess.Popen(
            [sys.executable, "-c", _SERVER, str(self.root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def boot(self) -> tuple[int, str, str]:
        """서버를 띄웠다 바로 끝낸다. 종료 코드와 출력."""
        process = self.server()
        out, err = process.communicate("", timeout=90)
        return process.returncode, out, err

    @contextmanager
    def running(self) -> Iterator[None]:
        """그 안에서 다른 프로세스가 실행 잠금을 쥐고 있다."""
        process = self.server()
        assert process.stdout is not None
        try:
            assert process.stdout.readline() == "held\n"
            yield
        finally:
            process.communicate("", timeout=90)
        assert process.returncode == 0


def _account(account_id: str = ACC, **over: Any) -> Account:
    given: dict[str, Any] = {
        "name": account_id,
        "exchange": "KRX",
        "currency": "KRW",
        "trading_mode": TradingMode.VIRTUAL,
        "broker_type": "kis-domestic",
        "credentials": dict(CREDENTIALS),
        "broker_config": {"is_paper": True},
        BUY: Decimal(str(STORED[BUY])),
        SELL: Decimal(str(STORED[SELL])),
        "market_order_reserve_buffer_rate": Decimal("0.005"),
    }
    return Account(account_id=account_id, **{**given, **over})


@asynccontextmanager
async def opened(path: Path) -> AsyncIterator[tuple[Database, AccountService]]:
    db = Database(str(path))
    await db.connect()
    try:
        service = AccountService(db, EventBus())
        await service.initialize()
        yield db, service
    finally:
        await db.close()


async def _seed(path: Path) -> None:
    async with opened(path) as (db, service):
        await db.execute_script(TREASURY_SCHEMA)
        await db.execute_script(ORDER_TRACKER_SCHEMA)
        for account_id in (ACC, "acc-2"):
            await service.create(_account(account_id))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    made = Env(tmp_path / "config")
    (made.root / "db").mkdir(parents=True)
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(made.root))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert made.lock.is_relative_to(tmp_path), made.lock
    assert Path(made.config.runtime_socket_path()).is_relative_to(tmp_path)
    asyncio.run(_seed(made.db_path))
    return made


def _code(result: Result) -> str:
    return str(json.loads(result.stdout)["code"])


def _reserve(env: Env, order_id: str = "o-1", account: str = ACC) -> None:
    env.sql(
        "INSERT INTO treasury_reservations (order_id, bot_id, account_id, remaining) "
        "VALUES (?, 'bot-1', ?, 100.0)",
        order_id,
        account,
    )


# ── C1 명령의 값 ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--buy-rate", "0.00014"], {BUY: 0.00014}),
        (["--sell-rate", "0.00214"], {SELL: 0.00214}),
        (["--buy-rate", "0.00001", "--sell-rate", "0.3"], {BUY: 1e-05, SELL: 0.3}),
        (["--buy-rate", "0", "--sell-rate", "-0"], {BUY: 0.0, SELL: 0.0}),
        (["--sell-rate", "0.999999"], {SELL: 0.999999}),
    ],
    ids=["buy", "sell", "both", "zero", "near-one"],
)
def test_only_the_given_rates_change(
    env: Env, args: list[str], expected: dict[str, float]
) -> None:
    before = env.row()
    result = env.set(*args)
    assert result.exit_code == 0, (result.stdout, result.exception)

    after = env.row()
    assert {name: after[name] for name in STORED} == {**STORED, **expected}
    changing = {*STORED, "credentials", "updated_at"}
    assert {k: v for k, v in after.items() if k not in changing} == {
        k: v for k, v in before.items() if k not in changing
    }
    assert decrypt_credentials(after["credentials"]) == CREDENTIALS
    assert env.row("acc-2")[BUY] == STORED[BUY]

    info = env.info()
    assert json.loads(result.stdout)["data"] == {
        "account_id": ACC,
        BUY: info[BUY],
        SELL: info[SELL],
        "previous": {BUY: "0.00015", SELL: "0.00195"},
    }


@pytest.mark.parametrize("option", ["--buy-rate", "--sell-rate"])
@pytest.mark.parametrize("value", ["1", "-0.1", "20", "abc", "nan", "inf", "-inf"])
def test_a_value_out_of_range_is_a_usage_error(
    env: Env, option: str, value: str
) -> None:
    before = env.row()
    result = env.set(option, value)
    assert (result.exit_code, _code(result)) == (1, "CLI_USAGE_ERROR")
    assert env.set(option, value, fmt="text").exit_code == 2
    assert env.row() == before
    assert not env.lock.exists()


def test_no_rate_at_all_is_refused(env: Env) -> None:
    before = env.row()
    result = env.set()
    assert (result.exit_code, _code(result)) == (1, MISSING)
    assert env.row() == before


def test_the_text_shows_exact_percents(env: Env) -> None:
    result = env.set("--buy-rate", "0.2", "--sell-rate", "0.002140527", fmt="text")
    assert result.exit_code == 0, result.stderr
    assert result.stdout == (
        f'계좌 "{ACC}" 수수료율 변경 완료\n'
        "  매수 수수료: 0.015% → 20%\n"
        "  매도 수수료: 0.195% → 0.2140527%\n"
    )


# ── C2 누가, 언제 ────────────────────────────────────────


def test_the_scope_decides_who_may_change(env: Env) -> None:
    before = env.row()
    env.member = _member("account:read")
    result = env.set("--buy-rate", "0")
    assert (result.exit_code, _code(result)) == (1, "permission_denied")
    assert env.row() == before
    env.member = _member("account:write")
    assert env.set("--buy-rate", "0").exit_code == 0
    assert env.rates()[BUY] == 0.0


def test_an_unknown_or_deleted_account_is_refused(env: Env) -> None:
    result = env.set("--buy-rate", "0", account="nobody")
    assert (result.exit_code, _code(result)) == (1, "ACCOUNT_NOT_FOUND")
    result = env.set("--buy-rate", "0", account="bad_id")
    assert (result.exit_code, _code(result)) == (1, "VALIDATION_ERROR")

    env.sql("UPDATE accounts SET status = 'deleted' WHERE account_id = ?", ACC)
    before = env.row()
    result = env.set("--buy-rate", "0")
    assert (result.exit_code, _code(result)) == (1, "ACCOUNT_DELETED")
    assert env.row() == before


def test_a_suspended_account_can_be_changed(env: Env) -> None:
    env.sql("UPDATE accounts SET status = 'suspended' WHERE account_id = ?", ACC)
    assert env.set("--buy-rate", "0").exit_code == 0
    assert (env.rates()[BUY], env.row()["status"]) == (0.0, "suspended")


def test_a_running_server_refuses_the_command(env: Env) -> None:
    before = env.row()
    with env.running():
        for fmt in ("json", "text"):
            result = env.set("--buy-rate", "0", fmt=fmt)
            assert result.exit_code == 1
            assert RUNNING in result.stdout + result.stderr
    assert env.row() == before
    assert env.set("--buy-rate", "0").exit_code == 0


def test_a_server_that_starts_after_the_guard_refuses_the_command(env: Env) -> None:
    """가드가 지난 뒤에 뜬 서버: 잠금을 잡지 못해 DB를 열지 않고 끝난다."""
    before = env.row()
    guard = account_cli._assert_no_active_runtime
    with _Late(env, guard) as late:
        with (
            patch.object(account_cli, "_assert_no_active_runtime", late.guard),
            patch.object(account_cli, "open_cli_db", side_effect=AssertionError),
        ):
            result = env.set("--buy-rate", "0")
    assert (result.exit_code, _code(result)) == (1, RUNNING)
    assert env.row() == before


class _Late:
    """가드를 부른 뒤에 다른 프로세스가 잠금을 쥔다."""

    def __init__(self, env: Env, guard: Any) -> None:
        self._guard, self._running = guard, env.running()
        self._started = False

    def __enter__(self) -> _Late:
        return self

    def guard(self) -> None:
        self._guard()
        self._running.__enter__()
        self._started = True

    def __exit__(self, *exc: Any) -> None:
        assert self._started
        self._running.__exit__(None, None, None)


def test_a_server_cannot_start_between_the_check_and_the_save(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """확인의 뒤, 저장의 앞에서 다른 프로세스를 띄운다."""
    check = AccountService._reject_open_reservations
    boots: list[tuple[int, str, str]] = []

    async def then_boot(self: AccountService, account: Account, rate: Any) -> None:
        await check(self, account, rate)
        assert env.rates() == STORED
        boots.append(env.boot())

    monkeypatch.setattr(AccountService, "_reject_open_reservations", then_boot)
    assert env.set("--buy-rate", "0").exit_code == 0
    ((code, out, err),) = boots
    assert (code, out) == (1, "")
    assert ALREADY.format(env.lock) in err
    assert env.rates()[BUY] == 0.0
    assert env.boot()[:2] == (0, "held\n")


def test_the_lock_is_held_from_the_open_to_the_audit(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, bool]] = []
    execute, log, close = Database.execute, AuditLogger.log, Database.close
    connect = Database.connect

    async def opening(self: Database) -> None:
        seen.append(("open", env.held))
        await connect(self)

    async def saving(self: Database, sql: str, params: Any = ()) -> None:
        if sql.startswith("UPDATE accounts SET\n"):
            seen.append(("save", env.held))
        await execute(self, sql, params)

    async def logging_(self: AuditLogger, **given: Any) -> None:
        seen.append(("audit", env.held))
        await log(self, **given)

    async def closing_(self: Database) -> None:
        await close(self)
        seen.append(("closed", env.held))

    monkeypatch.setattr(Database, "connect", opening)
    monkeypatch.setattr(Database, "execute", saving)
    monkeypatch.setattr(AuditLogger, "log", logging_)
    monkeypatch.setattr(Database, "close", closing_)
    assert env.set("--buy-rate", "0").exit_code == 0
    assert [name for name, _ in seen] == [
        *("open", "save", "closed"),
        *("open", "audit", "closed"),
    ]
    assert all(held for _, held in seen)
    assert env.held is False


@pytest.mark.parametrize("ending", ["done", "refused", "error", "cancelled"])
def test_the_lock_is_released_however_the_command_ends(
    env: Env, ending: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    reached: list[bool] = []

    async def fail(self: AccountService, account: Account, rate: Any) -> None:
        reached.append(env.held)
        if ending == "error":
            raise RuntimeError("boom")
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        await asyncio.sleep(0)

    if ending == "refused":
        _reserve(env)
    if ending in ("error", "cancelled"):
        monkeypatch.setattr(AccountService, "_reject_open_reservations", fail)
    before = env.row()
    if ending == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            env.set("--buy-rate", "0")
    else:
        assert env.set("--buy-rate", "0").exit_code == (0 if ending == "done" else 1)
    assert reached == ([True] if ending in ("error", "cancelled") else [])
    assert (env.row() == before) is (ending != "done")
    assert env.held is False
    fd = main_module._acquire_runtime_lock(env.config)
    main_module._release_runtime_lock(fd)


def test_a_missing_lock_file_is_made_and_one_that_cannot_be_opened_is_refused(
    env: Env,
) -> None:
    assert not env.lock.parent.exists()
    assert env.set("--buy-rate", "0").exit_code == 0
    assert env.lock.is_file()

    before = env.row()
    env.lock.unlink()
    env.lock.symlink_to(env.root / "elsewhere")
    assert env.set("--buy-rate", "0.001").exit_code == 1
    assert not (env.root / "elsewhere").exists()
    env.lock.unlink()

    real = os.open

    def refuse(path: Any, flags: int, *rest: Any, **named: Any) -> int:
        if str(path) == str(env.lock) and flags & os.O_CREAT:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real(path, flags, *rest, **named)

    with patch("ante.main.os.open", refuse):
        result = env.set("--buy-rate", "0.001")
    assert result.exit_code == 1
    assert str(env.lock) in json.loads(result.stdout)["message"]
    assert env.row() == before


def test_the_other_commands_read_the_held_lock_as_a_server(env: Env) -> None:
    """명령이 쥔 동안의 다른 CLI와, 다른 CLI가 살피는 순간의 이 명령."""
    guard = account_cli._assert_no_active_runtime
    with patch("ante.cli.main.get_config_dir", return_value=env.root):
        with cold_path.runtime_lock() as held:
            assert held is True
            assert cold_path.is_active_runtime() is True
            assert _code(env.cli("delete", "acc-2", "--yes")) == RUNNING
        assert cold_path.is_active_runtime() is False

    fds: list[int] = []

    def probing() -> None:
        guard()
        fds.append(os.open(env.lock, os.O_RDONLY))
        fcntl.flock(fds[0], fcntl.LOCK_SH | fcntl.LOCK_NB)

    try:
        with patch.object(account_cli, "_assert_no_active_runtime", probing):
            assert _code(env.set("--buy-rate", "0")) == RUNNING
    finally:
        for fd in fds:
            os.close(fd)
    assert env.set("--buy-rate", "0").exit_code == 0


def test_one_command_holds_the_lock_outside_the_server() -> None:
    """실행 잠금을 배타로 잡는 자리의 닫힌 목록."""
    names = {"take_runtime_lock", "_acquire_runtime_lock", "runtime_lock"}
    calls = sorted(
        (path.relative_to(_SRC).as_posix(), ast.unparse(node.func).split(".")[-1])
        for path in _SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] in names
    )
    assert calls == [
        ("cli/cold_path.py", "take_runtime_lock"),
        ("cli/commands/account.py", "runtime_lock"),
        ("main.py", "_acquire_runtime_lock"),
        ("main.py", "take_runtime_lock"),
    ]


class TestServerLock:
    """서버가 잠금을 잡는 함수: 잡는 법, 실패의 로그, 종료 코드."""

    def test_a_second_server_ends_with_one(
        self, env: Env, caplog: pytest.LogCaptureFixture
    ) -> None:
        fd = main_module._acquire_runtime_lock(env.config)
        try:
            assert env.lock.stat().st_mode & 0o777 == 0o600
            with pytest.raises(SystemExit) as ended:
                main_module._acquire_runtime_lock(env.config)
        finally:
            main_module._release_runtime_lock(fd)
        assert ended.value.code == 1
        assert [
            (r.name, r.levelno, r.getMessage())
            for r in caplog.records
            if r.levelno >= logging.WARNING
        ] == [("ante.main", logging.ERROR, ALREADY.format(env.lock))]

    def test_a_free_lock_leaves_no_log(
        self, env: Env, caplog: pytest.LogCaptureFixture
    ) -> None:
        for _ in range(2):
            main_module._release_runtime_lock(
                main_module._acquire_runtime_lock(env.config)
            )
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    @pytest.mark.parametrize("target", ["os.open", "fcntl.flock"])
    def test_an_error_is_raised_as_it_is(self, env: Env, target: str) -> None:
        error = OSError(errno.EIO, "I/O error")
        opened: list[int] = []
        real = os.open

        def record(*args: Any, **named: Any) -> int:
            opened.append(real(*args, **named))
            return opened[-1]

        with patch("ante.main.os.open", record):
            with patch(f"ante.main.{target}", side_effect=error):
                with pytest.raises(OSError) as raised:
                    main_module._acquire_runtime_lock(env.config)
        assert raised.value is error
        for fd in opened:
            with pytest.raises(OSError):
                fcntl.fcntl(fd, fcntl.F_GETFD)


# ── C3 예약과 체결의 요율이 같다 ─────────────────────────

RESERVATIONS = {
    "open": ("open", 0.0, 100.0),
    "partial": ("partially_filled", 1.0, 40.0),
    "settling": ("filled", 2.0, 100.0),
    "untracked": (None, 0.0, 100.0),
    "nothing-left": ("partially_filled", 1.0, 0.0),
}
CHANGES = {
    "another-buy": {BUY: Decimal("0.0003")},
    "same-buy": {BUY: Decimal("0.00015")},
    "sell-only": {SELL: Decimal("0.0025")},
    "command-sell-only": {BUY: Decimal("0.00015"), SELL: Decimal("0.0025")},
}


async def _hold(db: Database, kind: str, account_id: str = ACC) -> None:
    status, filled, remaining = RESERVATIONS[kind]
    if status is not None:
        await db.execute(
            "INSERT INTO order_tracker (order_id, account_id, bot_id, strategy_id, "
            "broker_order_id, symbol, side, ordered_qty, recorded_filled_qty, status, "
            "submitted_date) VALUES (?, ?, 'bot-1', 's', ?, '005930', 'buy', 2.0, ?, "
            "?, '20261229')",
            (f"o-{kind}", account_id, f"b-{kind}", filled, status),
        )
    await db.execute(
        "INSERT INTO treasury_reservations (order_id, bot_id, account_id, remaining) "
        "VALUES (?, 'bot-1', ?, ?)",
        (f"o-{kind}", account_id, remaining),
    )


@pytest.mark.parametrize("kind", RESERVATIONS)
@pytest.mark.parametrize("change", CHANGES)
async def test_only_another_buy_rate_is_refused(
    env: Env, kind: str, change: str
) -> None:
    fields = CHANGES[change]
    async with opened(env.db_path) as (db, service):
        await _hold(db, kind)
        before = env.row()
        if change == "another-buy":
            with pytest.raises(AccountError) as refused:
                await service.update(ACC, **fields)
            assert getattr(refused.value, "code", "") == RESERVED
            assert env.row() == before
            assert (await service.get(ACC)).buy_commission_rate == Decimal("0.00015")
            await db.execute("DELETE FROM treasury_reservations")
        await service.update(ACC, **fields)
        assert env.rates() == {**STORED, **{k: float(v) for k, v in fields.items()}}


async def test_another_account_and_an_old_database_do_not_block(env: Env) -> None:
    async with opened(env.db_path) as (db, service):
        await _hold(db, "open", "acc-2")
        await service.update(ACC, buy_commission_rate=Decimal("0.0003"))
        await db.execute("DROP TABLE treasury_reservations")
        await service.update(ACC, buy_commission_rate=Decimal("0.0004"))
    assert env.rates()[BUY] == 0.0004


async def test_a_failed_read_stores_nothing(env: Env) -> None:
    async with opened(env.db_path) as (db, service):
        await db.execute("DROP TABLE treasury_reservations")
        await db.execute("CREATE TABLE treasury_reservations (order_id TEXT)")
        before = env.row()
        with pytest.raises(OperationalError, match="no such column"):
            await service.update(ACC, buy_commission_rate=Decimal("0.0003"))
        assert env.row() == before


async def test_the_check_and_the_save_are_one_transaction(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    inside: list[bool] = []
    async with opened(env.db_path) as (db, service):
        read, execute = db.execute_fetch_all, db.execute

        async def reading(sql: str, params: Any = ()) -> Any:
            inside.append(db._in_transaction)
            return await read(sql, params)

        async def saving(sql: str, params: Any = ()) -> None:
            inside.append(db._in_transaction)
            await execute(sql, params)

        monkeypatch.setattr(db, "execute_fetch_all", reading)
        monkeypatch.setattr(db, "execute", saving)
        await service.update(ACC, buy_commission_rate=Decimal("0.0003"))
    assert inside == [True, True]


def test_the_command_says_which_bots_hold_the_money(env: Env) -> None:
    _reserve(env, "o-1")
    _reserve(env, "o-2")
    before = env.row()
    result = env.set("--buy-rate", "0", "--sell-rate", "0")
    assert (result.exit_code, _code(result)) == (1, RESERVED)
    message = json.loads(result.stdout)["message"]
    assert "2개" in message and "bot-1" in message
    assert re.findall(r"ante (\w+ \w+)", message) == GUIDE
    for step in ("suspend", "activate"):
        assert re.search(rf"ante account {step} {ACC}\b", message)
    assert "이미 정지된 계좌면" in message and "거래를 이으려면" in message
    assert env.row() == before
    assert env.set("--sell-rate", "0").exit_code == 0
    assert env.rates() == {**STORED, SELL: 0.0}


FIRST = ["account suspend"]
SECOND = ["account activate", "bot start", "bot stop"]
RESUMED = ["system start", "account activate"]
GUIDE = [
    *("system start", *FIRST, "system stop", *RESUMED),
    *("system start", *SECOND, "system stop"),
]
"오류의 글이 이르는 명령의 차례. 첫 줄의 끝은 거래를 잇는 것, 둘째 줄은 또 거부될 때다."


async def _left_by_a_shutdown(hands: Hands, left: str) -> None:
    """봇이 돌던 채 서버를 꺼서 매수의 예약을 남긴다."""
    async with opened(hands.path) as (_, service):
        await service.create(_account(DESK, trading_mode=TradingMode.LIVE))
    desk = await hands.boot()
    await desk.give(signal("limit"))
    if left == "partial":
        hands.exchange.fill(4.0)
        await desk.poll()
    if left == "unsettled":
        hands.exchange.fill(10.0)
        await within(desk.poller._poll_and_apply())


BOOT_ONLY = ["system start"]
"이미 정지된 계좌: 서버를 띄우기만 한다."


async def _booted_while_suspended(desk: Desk) -> None:
    """정지로 저장된 계좌의 기동. 다시 낸 정지는 거부되고, 복원의 끝이 정리를 띄운다."""
    async with opened(desk.path) as (db, service):
        await db.execute(
            "UPDATE accounts SET status = 'suspended' WHERE account_id = ?", (DESK,)
        )
        account = await service.get(DESK)
        account.status = AccountStatus.SUSPENDED
        with pytest.raises(AccountAlreadySuspendedError):
            await service.suspend(DESK, "t", "t")
    desk.account.status = AccountStatus.SUSPENDED
    manager = desk.manager
    assert manager is not None
    manager._account_service = desk.accounts
    await within(manager.restore_bots())
    await desk.swept()


async def _served(hands: Hands, steps: list[str], listed: bool) -> None:
    """서버를 다시 띄워 ``steps`` 를 밟는다."""
    desk = await (relisted if listed else restored)(hands)
    await within(desk.publisher.catch_up_once())
    manager = desk.manager
    assert manager is not None and (DESK_BOT in manager._bots) is listed
    if steps == BOOT_ONLY:
        await _booted_while_suspended(desk)
        return
    if "account activate" in steps:
        desk.account.status = AccountStatus.SUSPENDED
    for step in steps:
        if step == "account suspend":
            await desk.suspend()
        elif step == "account activate":
            desk.account.status = AccountStatus.ACTIVE
            await desk.bus.publish(
                AccountActivatedEvent(account_id=DESK, activated_by="t")
            )
        elif listed:
            act = manager.start_bot if step == "bot start" else manager.stop_bot
            await within(act(DESK_BOT))
        else:
            with pytest.raises(BotNotFoundError):
                await manager.stop_bot(DESK_BOT)


def _until_off(hands: Hands, work: Coroutine[Any, Any, None]) -> None:
    """서버가 도는 동안의 일을 하고, 실패해도 서버를 끈다."""

    async def run() -> None:
        with clock.use_clock(hands.clock):
            try:
                await work
            finally:
                for desk in reversed(hands.opened):
                    if desk.db._writer is not None:
                        await desk.shut()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("left", "listed", "rounds", "rows", "cancels"),
    [
        ("open", True, [FIRST], [0], 1),
        ("partial", True, [FIRST], [0], 1),
        ("untracked", True, [FIRST, SECOND], [1, 0], 0),
        ("unsettled", True, [FIRST, SECOND], [1, 0], 0),
        ("open", False, [FIRST], [0], 1),
        ("partial", False, [FIRST], [0], 1),
        ("untracked", False, [FIRST, SECOND], [1, 1], 0),
        ("unsettled", False, [FIRST, SECOND], [1, 1], 0),
        ("open", True, [BOOT_ONLY], [0], 1),
        ("open", True, [SECOND], [0], 1),
        ("open", True, [["bot stop"]], [1], 0),
        ("untracked", True, [["bot stop"]], [1], 0),
        ("unsettled", True, [["bot stop"]], [1], 0),
    ],
)
def test_the_told_steps_release_the_money_of_a_restored_bot(
    env: Env,
    left: str,
    listed: bool,
    rounds: list[list[str]],
    rows: list[int],
    cancels: int,
) -> None:
    """글의 차례를 다시 띄운 서버에서 밟고, 서버를 끌 때마다 명령을 다시 낸다.

    목록에 없는 봇의 열린 주문이 없는 예약은 끝까지 남는다. 그때도 매도는 된다.
    """
    hands = Hands(env.db_path)
    _until_off(hands, _left_by_a_shutdown(hands, left))
    if left == "untracked":
        env.sql("DELETE FROM order_tracker")
    if left == "unsettled":
        env.sql("DELETE FROM fill_outbox")

    def held() -> int:
        return len(env.sql("SELECT * FROM treasury_reservations"))

    assert held() == 1
    for steps, expected in zip(rounds, rows, strict=True):
        result = env.set("--buy-rate", "0.0004", account=DESK)
        assert (result.exit_code, _code(result)) == (1, RESERVED)
        _until_off(hands, _served(hands, steps, listed))
        assert held() == expected
    assert len(hands.exchange.cancel_bodies) == cancels

    result = env.set("--buy-rate", "0.0004", account=DESK)
    if rows[-1]:
        assert (result.exit_code, _code(result)) == (1, RESERVED)
        assert env.set("--sell-rate", "0.002", account=DESK).exit_code == 0
        assert (env.row(DESK)[BUY], env.row(DESK)[SELL]) == (STORED[BUY], 0.002)
    else:
        assert result.exit_code == 0, result.stdout
        assert env.row(DESK)[BUY] == 0.0004


@pytest.mark.parametrize("stored", [-0.1, 1.5, float("inf")])
def test_an_unusable_buy_rate_can_be_fixed(env: Env, stored: float) -> None:
    env.sql(f"UPDATE accounts SET {BUY} = ? WHERE account_id = ?", stored, ACC)
    _reserve(env)
    assert env.set("--buy-rate", "0.00014").exit_code == 0
    assert env.rates() == {**STORED, BUY: 0.00014}


@pytest.mark.parametrize("broken", [SELL, BUY])
@pytest.mark.parametrize("stored", [-0.1, 1.0, float("inf")])
def test_a_broken_other_rate_needs_both(env: Env, broken: str, stored: float) -> None:
    env.sql(f"UPDATE accounts SET {broken} = ? WHERE account_id = ?", stored, ACC)
    before = env.row()
    given = "--buy-rate" if broken == SELL else "--sell-rate"
    result = env.set(given, "0.001")
    assert (result.exit_code, _code(result)) == (1, MISSING)
    assert env.row() == before
    assert env.set("--buy-rate", "0.001", "--sell-rate", "0.002").exit_code == 0
    assert env.rates() == {BUY: 0.001, SELL: 0.002}


# ── C4 다음 기동부터 쓰인다 ──────────────────────────────


async def _booted(env: Env) -> dict[str, float]:
    """그 DB로 새로 만든 자금 관리, 어댑터, 가상 체결이 쓴 매수 요율."""
    async with opened(env.db_path) as (db, service):
        account = await service.get(ACC)
        adapter = await service._build_broker_adapter(ACC)
        made = await Book(db, account).open(10_000_000.0)
        reserved: list[float] = []

        def at_approval(event: OrderApprovedEvent) -> None:
            reserved.append(made.funds["reserved"])

        made.bus.subscribe(OrderApprovedEvent, at_approval, priority=1000)
        await made.send("buy", 10.0, QUOTE)
        (commission,) = await made.commissions()
        cost = 10.0 * QUOTE
        assert made.funds["reserved"] == 0.0
        assert made.funds["spent"] == pytest.approx(cost + commission, abs=1e-6)
        return {
            "treasury": made.treasury.buy_commission_rate,
            "adapter": adapter.config[BUY],
            "reserved": round(reserved[0] / cost - 1, 12),
            "filled": round(commission / cost, 12),
        }


def test_the_new_rate_is_used_everywhere_after_the_next_start(env: Env) -> None:
    assert env.set("--buy-rate", "0.0004").exit_code == 0
    used = asyncio.run(_booted(env))
    assert used == dict.fromkeys(("treasury", "adapter", "reserved", "filled"), 0.0004)


# ── C5 감사 기록 ─────────────────────────────────────────


def test_one_audit_is_left_only_when_a_rate_changed(env: Env) -> None:
    _reserve(env)
    assert env.set("--buy-rate", "0").exit_code == 1
    assert env.set("--buy-rate", "0.00015").exit_code == 0
    assert env.audits() == []
    assert env.set("--buy-rate", "0.00015", "--sell-rate", "0.002").exit_code == 0
    env.sql("DELETE FROM treasury_reservations")
    assert env.set("--buy-rate", "0", "--sell-rate", "0").exit_code == 0
    who = ("m-1", "account.commission.update", f"account:{ACC}")
    assert env.audits() == [
        (*who, f"{SELL}: 0.00195 -> 0.002"),
        (*who, f"{BUY}: 0.00015 -> 0.0, {SELL}: 0.002 -> 0.0"),
    ]


@pytest.mark.parametrize("failing", ["open", "initialize", "log"])
def test_a_failed_audit_does_not_undo_the_answer(
    env: Env,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    """감사의 어느 걸음이 실패해도 답은 성공이고 잠금은 풀린다."""
    connect, held = Database.connect, []

    async def fail(self: Any, **given: Any) -> None:
        if failing == "open" and env.rates() == STORED:
            await connect(self)
            return
        held.append(env.held)
        raise OperationalError("disk I/O error")

    if failing == "open":
        monkeypatch.setattr(Database, "connect", fail)
    else:
        monkeypatch.setattr(AuditLogger, failing, fail)
    result = env.set("--buy-rate", "0")
    assert result.exit_code == 0
    assert json.loads(result.stdout)["data"][BUY] == "0.0"
    assert env.rates()[BUY] == 0.0
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and ACC in errors[0].getMessage()
    assert env.audits() == []
    assert (held, env.held) == ([True], False)


# ── C6 스스로 갱신되지 않는다 ────────────────────────────


async def test_nothing_else_moves_the_stored_rates(env: Env, tmp_path: Path) -> None:
    """다시 띄움, 모든 이행, ``is_paper`` 의 이관, 다른 칸의 수정."""
    env.sql("UPDATE accounts SET broker_config = '{}' WHERE account_id = ?", ACC)
    async with opened(env.db_path) as (db, service):
        assert await run_migrations(db, data_path=tmp_path / "data")
    async with opened(env.db_path) as (_, service):
        await main_module._migrate_is_paper_to_broker_config(
            SimpleNamespace(  # type: ignore[arg-type]
                config={"broker.is_paper": True}, account_service=service
            )
        )
        await service.update(ACC, name="새 이름")
    row = env.row()
    assert (row["name"], json.loads(row["broker_config"])) == (
        "새 이름",
        {"is_paper": True},
    )
    assert env.rates() == STORED
    async with opened(env.db_path) as (_, service):
        account = await service.get(ACC)
    assert (account.status, account.buy_commission_rate) == (
        AccountStatus.ACTIVE,
        Decimal("0.00015"),
    )


# ── P1, P2 새 계좌의 요율은 0이고 0도 그대로다 ───────────

NEW = "new-1"
ZEROS = {BUY: 0.0, SELL: 0.0}


def _create(env: Env, kind: str, fmt: str = "json") -> Result:
    keys = BROKER_PRESETS[kind].required_credentials
    result = env.cli(
        *("create", "--broker-type", kind, "--account-id", NEW, "--name", NEW),
        *("--trading-mode", "virtual", *(f"--credential={key}=x" for key in keys)),
        fmt=fmt,
    )
    assert result.exit_code == 0, result.output
    return result


@pytest.mark.parametrize("kind", sorted(BROKER_PRESETS))
def test_a_new_account_has_no_rate_and_says_so(env: Env, kind: str) -> None:
    """만든 답과 조회의 요율이 같은 글의 0이고, 있던 계좌의 요율은 그대로다."""
    created = json.loads(_create(env, kind).stdout)["data"]
    info = env.info(NEW)
    zeros = {BUY: "0.0", SELL: "0.0"}
    assert {name: created[name] for name in zeros} == zeros
    assert {name: info[name] for name in zeros} == zeros
    assert (env.rates(NEW), env.rates()) == (ZEROS, STORED)

    done = env.set("--buy-rate", "0.0003", "--sell-rate", "0.002", account=NEW)
    assert done.exit_code == 0, done.output
    assert (env.rates(NEW), env.rates()) == ({BUY: 0.0003, SELL: 0.002}, STORED)


def test_the_text_of_a_new_account_names_the_command(env: Env) -> None:
    text = _create(env, "mock", fmt="text").stdout
    assert text.splitlines() == [
        f'계좌 "{NEW}" 생성 완료 (TEST / KRW / mock)',
        "  매수 수수료: 0%",
        "  매도 수수료: 0%",
        "  수수료율은 서버를 멈춘 때 ante account set-commission으로 고친다",
    ]
    assert env.cli("info", NEW, fmt="text").stdout.count(": 0.000%") == 3


@pytest.mark.parametrize("kind", sorted(BROKER_PRESETS))
async def test_a_stored_zero_stays_zero(env: Env, tmp_path: Path, kind: str) -> None:
    """모든 이행과 두 번의 띄움(``is_paper`` 의 이관 포함)을 지난다."""
    (env.root / "system.toml").write_text("[broker]\nis_paper = true\n")
    await asyncio.to_thread(_create, env, kind)
    async with opened(env.db_path) as (db, _):
        assert "009_0.15.0" in await run_migrations(db, data_path=tmp_path / "data")
    for _ in range(2):
        await _boot_account(env)
    moved = {"is_paper": True} if kind == "kis-domestic" else {}
    assert json.loads(env.row(NEW)["broker_config"]) == moved
    assert (env.rates(NEW), env.rates()) == (ZEROS, STORED)


# ── 다른 부르는 자리: 저장이 트랜잭션 안이어도 전과 같다 ──


async def _boot_account(env: Env) -> None:
    """서버의 기동이 계좌를 싣고 ``is_paper`` 를 옮기는 걸음."""
    db = Database(str(env.db_path))
    await db.connect()
    try:
        services = main_module.Services()
        services.db, services.eventbus = db, EventBus()
        services.config = env.config
        await main_module._init_account(services)
    finally:
        await db.close()


NEW_KEYS = {"app_key": "k2", "app_secret": "s2", "account_no": "5012-02"}
CALLERS: dict[str, tuple[dict[str, str], dict[str, Any]]] = {
    "is-paper": ({"broker_config": "{}"}, {"broker_config": '{"is_paper": true}'}),
    "set-credentials": ({}, {"credentials": NEW_KEYS}),
    "repair-timezone": ({"timezone": "Not/AZone"}, {"timezone": "Asia/Seoul"}),
}
FAILURES = {
    "none": "",
    "statement": """
        CREATE TRIGGER broken AFTER UPDATE ON accounts
        BEGIN SELECT RAISE(ABORT, 'broken save'); END;
    """,
    "commit": """
        CREATE TABLE parent (id INTEGER PRIMARY KEY);
        CREATE TABLE child (
            id INTEGER REFERENCES parent (id) DEFERRABLE INITIALLY DEFERRED
        );
        CREATE TRIGGER broken AFTER UPDATE ON accounts
        BEGIN INSERT INTO child VALUES (1); END;
    """,
}


def _call(env: Env, caller: str) -> bool:
    """그 자리를 지난다. 성공했는가."""
    if caller == "is-paper":
        try:
            asyncio.run(_boot_account(env))
        except sqlite3.Error:
            return False
        return True
    if caller == "repair-timezone":
        return env.cli("repair-timezone", ACC, "Asia/Seoul").exit_code == 0
    pairs = [x for k, v in NEW_KEYS.items() for x in ("--credential", f"{k}={v}")]
    return env.cli("set-credentials", ACC, *pairs).exit_code == 0


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("caller", CALLERS)
def test_the_other_callers_of_update_store_as_before(
    env: Env, caller: str, failure: str
) -> None:
    """예약이 남아 있어도 된다. 저장이나 커밋이 실패하면 행이 글자까지 그대로다."""
    given, expected = CALLERS[caller]
    (env.root / "system.toml").write_text("[broker]\nis_paper = true\n")
    for name, value in given.items():
        env.sql(f"UPDATE accounts SET {name} = ? WHERE account_id = ?", value, ACC)
    _reserve(env)
    before = env.row()
    if failure != "none":
        with closing(sqlite3.connect(env.db_path)) as conn:
            conn.executescript(FAILURES[failure])
        assert _call(env, caller) is False
        assert env.row() == before
        env.sql("DROP TRIGGER broken")
    assert _call(env, caller) is True

    after = env.row()
    for row in (before, after):
        row["credentials"] = decrypt_credentials(row["credentials"])
        del row["updated_at"]
    assert after == {**before, **expected}
