"""ante system — 시스템 제어 커맨드."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import click

from ante.cli.cold_path import is_pid_running, read_server_state
from ante.cli.db_context import open_cli_db
from ante.cli.formatter import CommandResult, format_option
from ante.cli.main import get_formatter
from ante.cli.middleware import get_member_id, require_auth, require_scope
from ante.contracts.cli_errors import (
    AlreadyRunningError,
    PidNotFoundError,
    ProcessNotFoundError,
    ServerPidUnreachableError,
)

if TYPE_CHECKING:
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus

logger = logging.getLogger(__name__)


@click.group()
def system() -> None:
    """시스템 시작·중지·상태 확인."""


def _run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


def _is_process_alive(pid: int) -> bool:
    """프로세스가 살아있는지 확인."""
    return is_pid_running(pid)


@system.command()
@click.option(
    "--config-dir",
    "config_dir",
    type=click.Path(exists=False),
    default=None,
    help="설정 디렉토리 경로",
)
@click.pass_context
@require_auth
@require_scope("system:admin")
def start(ctx: click.Context, config_dir: str | None) -> None:
    """시스템 시작 (포어그라운드)."""
    from pathlib import Path

    from ante.config import Config

    fmt = get_formatter(ctx)

    if config_dir:
        resolver_config_dir: Path | None = Path(config_dir)
    else:
        root_config_dir = ctx.obj.get("config_dir") if ctx.obj else None
        resolver_config_dir = (
            root_config_dir if isinstance(root_config_dir, Path) else None
        )
        if resolver_config_dir is None and root_config_dir:
            resolver_config_dir = Path(root_config_dir)
    config = Config.load(config_dir=resolver_config_dir)

    state = read_server_state(config, alive=_is_process_alive)
    if state.running:
        shown = f"pid={state.pid}" if state.reachable else state.proof
        raise AlreadyRunningError(f"시스템이 이미 실행 중입니다 ({shown})")

    cmd = [sys.executable, "-m", "ante.main"]

    env = os.environ.copy()
    if config_dir:
        env["ANTE_CONFIG_DIR"] = config_dir
    root_config_dir = ctx.obj.get("config_dir")
    if root_config_dir and not config_dir:
        env["ANTE_CONFIG_DIR"] = str(root_config_dir)

    fmt.success("시스템 시작 중...")

    try:
        if fmt.is_json:
            proc = subprocess.run(cmd, env=env, stdout=sys.stderr, stderr=sys.stderr)
        else:
            proc = subprocess.run(cmd, env=env)
        raise SystemExit(proc.returncode)
    except KeyboardInterrupt:
        raise SystemExit(0)


@system.command()
@click.pass_context
@require_auth
@require_scope("system:admin")
def stop(ctx: click.Context) -> CommandResult:
    """시스템 정상 종료 (SIGTERM)."""
    from ante.config import Config
    from ante.main import _remove_pid_file

    config_dir = ctx.obj.get("config_dir") if ctx.obj else None
    config = Config.load(config_dir=config_dir)
    pid_path = config.runtime_pid_path()

    state = read_server_state(config, alive=_is_process_alive)
    pid = state.pid
    if pid is None:
        raise PidNotFoundError(f"PID 파일이 없습니다 ({pid_path})")

    if state.running and not state.reachable:
        raise ServerPidUnreachableError(
            "서버가 실행 중이지만 PID 파일의 값이 이 CLI에서 그 서버를 가리키지 않아 "
            f"종료 시그널을 보내지 않았습니다 (pid={pid}, {state.proof})"
        )

    if not state.running:
        _remove_pid_file(config)
        raise ProcessNotFoundError(
            f"프로세스가 존재하지 않습니다 (pid={pid}). PID 파일을 정리했습니다."
        )

    os.kill(pid, signal.SIGTERM)
    return CommandResult(data={"pid": pid}, message="종료 시그널 전송 완료")


@asynccontextmanager
async def _create_services(
    ctx: click.Context | None = None,
) -> AsyncIterator[tuple[Database, EventBus]]:
    """오프라인/bootstrap 커맨드용 DB/EventBus async context manager."""
    from ante.eventbus.bus import EventBus

    resolved_ctx = ctx if ctx is not None else click.get_current_context(silent=True)
    if resolved_ctx is None:
        raise ValueError(
            "_create_services requires a Click context "
            "(explicit ctx or active click.get_current_context)"
        )

    async with open_cli_db(resolved_ctx) as db:
        eventbus = EventBus()
        yield db, eventbus


@system.command()
@format_option
@click.pass_context
@require_auth
@require_scope("system:read")
def status(ctx: click.Context) -> CommandResult:
    """시스템 상태 표시."""

    async def _run_status() -> dict[str, Any]:
        from ante.account.service import AccountService

        async with _create_services(ctx=ctx) as (db, eventbus):
            account_service = AccountService(db=db, eventbus=eventbus)
            await account_service.initialize()

            from ante.account.models import AccountStatus

            accounts = await account_service.list()
            suspended = [a for a in accounts if a.status == AccountStatus.SUSPENDED]

            row = await db.fetch_one("SELECT count(*) as cnt FROM bots")
            bot_count = row["cnt"] if row else 0

            return {
                "trading_state": "suspended" if suspended else "active",
                "bot_count": bot_count,
            }

    result = _run(_run_status())

    return CommandResult(
        data=result,
        text=lambda: (
            f"  거래 상태  : {result['trading_state']}",
            f"  봇 수     : {result['bot_count']}",
        ),
    )


@system.command()
@click.option("--reason", default="", help="사유")
@click.pass_context
@require_auth
@require_scope("system:admin")
def halt(ctx: click.Context, reason: str) -> CommandResult:
    """킬 스위치 발동 (전체 거래 중지)."""
    from ante.cli.commands.ipc_helpers import ipc_send

    actor = get_member_id(ctx)

    data = _run(
        ipc_send(
            "system.halt",
            {"reason": reason},
            actor=actor,
            required=("accounts_changed",),
        )
    )
    count = data["accounts_changed"]
    return CommandResult(data=data, message=f"시스템 HALTED — {count}개 계좌 거래 중지")


@system.command(name="clear-halt")
@click.option("--reason", default="", help="사유")
@click.pass_context
@require_auth
@require_scope("system:admin")
def clear_halt(ctx: click.Context, reason: str) -> CommandResult:
    """킬 스위치 해제 (전역 정지 해제 — 봇은 자동 재시작되지 않음)."""
    from ante.cli.commands.ipc_helpers import ipc_send

    actor = get_member_id(ctx)

    data = _run(
        ipc_send(
            "system.clear_halt",
            {"reason": reason} if reason else {},
            actor=actor,
            required=("accounts_changed",),
        )
    )
    count = data["accounts_changed"]
    return CommandResult(
        data=data,
        message=(
            f"시스템 정지 해제 — {count}개 계좌 ACTIVE 복구 (봇은 자동 재시작되지 않음)"
        ),
    )
