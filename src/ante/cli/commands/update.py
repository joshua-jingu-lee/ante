"""업데이트 관련 CLI 명령 및 유틸리티."""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import sys
from pathlib import Path

import click

from ante.cli.cold_path import is_pid_running
from ante.cli.formatter import format_option
from ante.cli.main import get_formatter
from ante.contracts.cli_errors import (
    CliConfirmationRequiredError,
    UpdateCheckFailedError,
    UpdateInstallFailedError,
    UpdateInsufficientDiskSpaceError,
    UpdateMigrationFailedError,
    UpdateRollbackFailedError,
    UpdateServerRunningError,
)

logger = logging.getLogger(__name__)

_MIN_FREE_MB = 100


def check_disk_space(db_path: Path) -> tuple[bool, str]:
    """디스크 여유 공간이 업데이트에 충분한지 확인한다.

    필요 공간 = DB 크기 × 2 (백업 + 임시) + 100 MB (pip 다운로드).
    DB 파일이 없으면 100 MB만 확인한다.

    Returns:
        (통과 여부, 안내 메시지) 튜플.
    """
    if db_path.exists():
        db_size = db_path.stat().st_size
        required = db_size * 2 + _MIN_FREE_MB * 1024 * 1024
    else:
        db_size = 0
        required = _MIN_FREE_MB * 1024 * 1024

    free = shutil.disk_usage(
        db_path.parent if db_path.parent.exists() else Path(".")
    ).free

    if free >= required:
        return True, ""

    required_mb = required / (1024 * 1024)
    free_mb = free / (1024 * 1024)
    return False, (
        f"디스크 공간 부족: 필요 {required_mb:.0f}MB, 여유 {free_mb:.0f}MB. "
        "불필요한 파일을 정리한 후 다시 시도하세요."
    )


def check_server_running() -> bool:
    """서버가 실행 중인지 PID 파일로 확인. stale PID는 무시.

    ``--config-dir``로 가리킨 디렉토리의 canonical PID 파일만 본다. 명시적으로
    ``Config.load(config_dir=get_config_dir())``로 인스턴스를 만들어
    ``read_pid_file(config)``에 전달한다 — 0-arg ``read_pid_file()``은
    ``ANTE_CONFIG_DIR`` env/default 폴백을 보므로, 다른 ``config_dir``로 실행 중인
    server runtime을 누락해 update를 server 실행 중에 진행하는 위험이 있다.
    """
    from ante.cli.main import get_config_dir
    from ante.config import Config
    from ante.main import read_pid_file

    config = Config.load(config_dir=get_config_dir())
    pid = read_pid_file(config)
    if pid is None:
        return False
    return is_pid_running(pid, kill=os.kill)


def _pip() -> str:
    """지금 실행 중인 인터프리터를 셸 인용해 ``-m pip`` 명령 머리를 만든다."""
    return f"{shlex.quote(sys.executable)} -m pip"


def _manual_recovery_text(
    current: str,
    rolled_back: bool,
    server_running: bool,
    unknown: Exception | None,
    snapshot_path: Path | None,
    backup_path: Path | None,
    db_path: Path,
    *,
    undecidable: bool = False,
) -> str:
    """마이그레이션 실패 뒤의 수동 복구 안내를 패키지·DB의 실제 결과대로 고른다."""
    head = (
        "서버가 실행 중이라 DB를 복원하지 않았습니다. 서버를 멈춘 뒤 수동 복구:"
        if server_running
        else "자동 롤백 실패. 수동 복구 필요:"
    )
    if unknown is not None:
        head = (
            f"서버 실행 여부를 확인할 수 없어({type(unknown).__name__}: "
            f"{unknown}) DB를 복원하지 않았습니다. "
            "서버가 멈춘 것을 확인한 뒤 수동 복구:"
        )
    package_hint = [f"  {_pip()} install ante=={current}"]
    if server_running and rolled_back:
        head = f"패키지는 이전 버전({current})으로 되돌렸습니다. {head}"
        package_hint = []
    elif server_running:
        head = (
            f"패키지를 이전 버전({current})으로 되돌리지 못했습니다"
            f"(새 버전이 남아 있을 수 있습니다). {head}"
        )
    db = shlex.quote(str(db_path))
    wal, shm = shlex.quote(f"{db_path}-wal"), shlex.quote(f"{db_path}-shm")
    snapshot_hint = (
        [f"  {_pip()} install -r {shlex.quote(str(snapshot_path))}"]
        if snapshot_path
        else []
    )
    if backup_path is not None:
        db_hint = [f"  rm -f {wal} {shm}", f"  cp {shlex.quote(str(backup_path))} {db}"]
    elif undecidable:
        db_hint = [f"DB 경로를 판정할 수 없어 DB를 복원하지 않았습니다: {db_path}"]
    else:
        db_hint = [f"  rm -f {db} {wal} {shm}"]
    return "\n".join([head, *package_hint, *snapshot_hint, *db_hint])


def _nothing_at(path: Path) -> bool:
    """링크를 따라가지 않는 확인이 「파일 없음」일 때만 참이다."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


@click.command()
@click.option("--check", is_flag=True, help="업데이트 가능 여부만 확인")
@click.option(
    "--version", "target_version", default=None, help="특정 버전으로 업데이트"
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="실제 업데이트 실행 확인 (위험 명령). 누락 시 prompt 없이 에러로 실패",
)
@format_option
@click.pass_context
def update(
    ctx: click.Context,
    check: bool,
    target_version: str | None,
    yes: bool,
) -> None:
    """ante를 최신 버전으로 업데이트합니다.

    게이트 평가 우선순위 (SSOT: docs/specs/cli/02-design-decisions.md
    "위험 명령 확인 방식"):
    ``--check`` → ``--yes`` confirmation(``CLI_CONFIRMATION_REQUIRED``)
    → server-running(``UPDATE_SERVER_RUNNING``) → 실제 update.

    `--check`은 PyPI 버전 조회만 수행하는 dry-run이다 (`--yes`/server-running
    무관, 최우선). `--check`이 아닌 실제 업데이트 실행은 `--yes`가 반드시
    필요하며, 누락 시 prompt 없이 ``CLI_CONFIRMATION_REQUIRED`` 에러로
    종료한다. `--yes` 게이트는 server 상태 검사와 PyPI 조회 **앞에**
    평가하므로, 서버 실행/네트워크 느림·실패 환경에서도 `--yes` 누락
    호출은 server-running 안내나 PyPI 실패가 아닌 동일한 구조화 에러
    코드로 거절된다.
    """
    from ante.update.checker import (
        get_current_version,
        get_latest_version,
        is_update_available,
    )

    fmt = get_formatter(ctx)

    current = get_current_version()

    if check:
        if not fmt.is_json:
            click.echo(f"현재 버전: {current}")
        latest = get_latest_version()
        if latest is None:
            raise UpdateCheckFailedError("PyPI 버전 확인 실패")
        available = is_update_available(current, latest)
        if fmt.is_json:
            fmt.output(
                {
                    "current_version": current,
                    "latest_version": latest,
                    "update_available": available,
                }
            )
        elif available:
            click.echo(f"업데이트 가능: {current} → {latest}")
        else:
            click.echo("이미 최신 버전입니다")
        return

    if not yes:
        raise CliConfirmationRequiredError(
            f"업데이트 실행에는 --yes가 필요합니다 (현재 {current}). "
            "재실행: ante update --yes"
        )

    if check_server_running():
        raise UpdateServerRunningError("서버가 실행 중입니다. 먼저 서버를 중지하세요.")

    if not fmt.is_json:
        click.echo(f"현재 버전: {current}")

    latest = target_version or get_latest_version()
    if latest is None:
        raise UpdateCheckFailedError("PyPI 버전 확인 실패")

    if not target_version and not is_update_available(current, latest):
        if fmt.is_json:
            fmt.output(
                {
                    "current_version": current,
                    "latest_version": latest,
                    "update_available": False,
                }
            )
        else:
            click.echo("이미 최신 버전입니다")
        return

    from ante.cli.main import get_data_path, get_db_path

    db_path = Path(get_db_path(ctx))
    data_path = get_data_path(ctx)
    ok, msg = check_disk_space(db_path)
    if not ok:
        raise UpdateInsufficientDiskSpaceError(msg)

    from ante.db.backup import backup_db
    from ante.update.executor import (
        pip_upgrade,
        rollback_update,
        run_post_update_migrations,
        snapshot_dependencies,
    )

    existed = db_path.exists()
    absent = not existed and _nothing_at(db_path)
    if existed:
        if not fmt.is_json:
            click.echo("DB 백업 중...")
        backup_db(db_path, current)

    if not fmt.is_json:
        click.echo("의존성 스냅샷 저장 중...")
    snapshot_path = snapshot_dependencies(current, db_dir=db_path.parent)
    if snapshot_path:
        if not fmt.is_json:
            click.echo(f"스냅샷 저장 완료: {snapshot_path}")
    else:
        if not fmt.is_json:
            click.echo("의존성 스냅샷 저장 실패 (계속 진행)", err=True)

    if not fmt.is_json:
        click.echo(f"업데이트 중: {current} → {latest}...")
    if not pip_upgrade(target_version):
        raise UpdateInstallFailedError("업데이트 실패")

    if not fmt.is_json:
        click.echo("DB 마이그레이션 실행 중...")
    if not run_post_update_migrations(str(db_path), data_path=data_path):
        if not fmt.is_json:
            click.echo("마이그레이션 실패. 자동 롤백 시도 중...", err=True)
        backup_path = db_path.parent / f"{db_path.name}.bak.v{current}"
        unknown: Exception | None = None
        try:
            server_running = check_server_running()
        except Exception as exc:
            logger.debug("롤백 전 서버 실행 판정 실패", exc_info=True)
            server_running, unknown = True, exc
        restore_from = backup_path if existed and not server_running else None
        created_db = db_path if absent and not server_running else None
        rolled_back = rollback_update(
            current, restore_from, str(db_path), created_db=created_db
        )
        if rolled_back and not server_running and (existed or absent):
            if not fmt.is_json:
                click.echo(f"롤백 완료: 이전 버전({current})으로 복원됨")
                if snapshot_path:
                    snapshot = shlex.quote(str(snapshot_path))
                    click.echo(f"의존성 복원: {_pip()} install -r {snapshot}")
            raise UpdateMigrationFailedError("마이그레이션 실패. 롤백 완료.")
        if not fmt.is_json:
            click.echo(
                _manual_recovery_text(
                    current,
                    rolled_back,
                    server_running,
                    unknown,
                    snapshot_path,
                    backup_path if existed else None,
                    db_path,
                    undecidable=not (existed or absent),
                ),
                err=True,
            )
        raise UpdateRollbackFailedError("마이그레이션 실패. 자동 롤백 실패.")

    if fmt.is_json:
        fmt.success(
            "업데이트 완료",
            {
                "previous_version": current,
                "current_version": latest,
            },
        )
    else:
        click.echo(f"업데이트 완료: {latest}")
