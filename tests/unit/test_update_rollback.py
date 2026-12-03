"""마이그레이션 실패 시 자동 롤백 단위 테스트."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import shlex
import sqlite3
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner, Result

from ante.cli.commands.update import _manual_recovery_text
from ante.cli.main import cli
from ante.config import ConfigError
from ante.db.backup import backup_db
from ante.update.executor import rollback_update


@pytest.fixture()
def runner() -> CliRunner:
    """인증 우회 CliRunner.

    #1404: ``AuthenticatedGroup`` leaf wrapper가 토큰을 강제하므로 master
    멤버 stub을 ``ctx.obj["member"]``에 채워야 한다.
    """
    from ante.member.models import Member, MemberRole, MemberType

    _master = Member(
        member_id="rollback-test-master",
        type=MemberType.HUMAN,
        role=MemberRole.MASTER,
        org="default",
        name="Rollback Test Master",
        status="active",
        scopes=[],
    )

    r = CliRunner()
    original_invoke = r.invoke

    def _invoke_with_auth(cli_cmd, args=None, **kwargs):  # noqa: ANN001, ANN202
        with patch("ante.cli.main.authenticate_member") as mock_auth:

            def _set_member(ctx):  # noqa: ANN001
                ctx.ensure_object(dict)
                ctx.obj["member"] = _master

            mock_auth.side_effect = _set_member
            return original_invoke(cli_cmd, args, **kwargs)

    r.invoke = _invoke_with_auth
    return r


# ---------------------------------------------------------------------------
# rollback_update 함수 직접 테스트
# ---------------------------------------------------------------------------


class TestRollbackUpdate:
    """rollback_update 함수 단위 테스트."""

    def test_pip_downgrade_called(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """pip 다운그레이드 명령이 올바르게 호출된다."""
        monkeypatch.chdir(tmp_path)
        backup = tmp_path / "ante.db.bak.v1.0.0"
        backup.write_text("backup-data")

        with (
            patch("ante.update.executor.subprocess.run") as mock_run,
            patch("ante.update.executor.shutil.copy2"),
        ):
            mock_run.return_value = MagicMock(returncode=0)
            result = rollback_update("1.0.0", backup)

        assert result is True
        call_args = mock_run.call_args_list[0]
        cmd = call_args[0][0]
        assert "ante==1.0.0" in cmd

    def test_db_restored_from_backup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """백업 파일이 있으면 DB가 복원된다."""
        monkeypatch.chdir(tmp_path)
        backup = tmp_path / "ante.db.bak.v1.0.0"
        backup.write_text("backup-data")

        with (
            patch("ante.update.executor.subprocess.run") as mock_run,
            patch("ante.update.executor.shutil.copy2") as mock_copy,
        ):
            mock_run.return_value = MagicMock(returncode=0)
            result = rollback_update("1.0.0", backup)

        assert result is True
        mock_copy.assert_called_once()
        assert str(backup) == mock_copy.call_args[0][0]

    def test_pip_rollback_failure_returns_false(self) -> None:
        """pip 롤백이 실패하면 False를 반환한다."""
        with patch("ante.update.executor.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stderr="error")
            result = rollback_update("1.0.0")

        assert result is False

    def test_missing_backup_file_returns_false(self, tmp_path: Path) -> None:
        """백업 파일이 존재하지 않으면 False를 반환한다."""
        missing_backup = tmp_path / "nonexistent.bak"

        with patch("ante.update.executor.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            result = rollback_update("1.0.0", missing_backup)

        assert result is False

    def test_no_backup_path_skips_db_restore(self) -> None:
        """backup_path가 None이면 DB 복원을 건너뛴다."""
        with (
            patch("ante.update.executor.subprocess.run") as mock_run,
            patch("ante.update.executor.shutil.copy2") as mock_copy,
        ):
            mock_run.return_value = MagicMock(returncode=0)
            result = rollback_update("1.0.0", None)

        assert result is True
        mock_copy.assert_not_called()

    def test_db_path_argument_controls_restore_target(self, tmp_path: Path) -> None:
        """Codex 10차 review Finding 2 — db_path 인자가 복원 대상 경로를 결정한다.

        과거 `rollback_update` 는 `Path("db/ante.db")` 를 CWD 기준으로
        하드코딩해 config_dir 기반 DB 경로와 다른 파일을 복원했다.
        호출자가 `get_db_path(ctx)` 결과를 `db_path` 인자로 넘기면
        그 경로를 정확히 덮어써야 한다.
        """
        backup = tmp_path / "ante.db.bak.v1.0.0"
        backup.write_text("backup-data")
        custom_db = tmp_path / "custom" / "ante.db"
        custom_db.parent.mkdir(parents=True)
        custom_db.write_text("old")

        with patch("ante.update.executor.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            result = rollback_update("1.0.0", backup, db_path=str(custom_db))

        assert result is True
        assert custom_db.read_text() == "backup-data", (
            "db_path 로 전달한 경로가 복원 대상이어야 합니다"
        )


_COPY_ERRORS = {
    "permission": PermissionError(13, "Permission denied"),
    "disk_full": OSError(errno.ENOSPC, "No space left on device"),
    "vanished": FileNotFoundError(2, "No such file or directory"),
}


class TestRollbackRestoreOSError:
    """Refs #3210 — DB 복원의 운영체제 오류는 롤백 실패(False)로 돌려준다."""

    _LOGGER = "ante.update.executor"

    def _files(self, tmp_path: Path) -> tuple[Path, Path]:
        backup = tmp_path / "ante.db.bak.v1.0.0"
        backup.write_text("backup-data")
        target = tmp_path / "ante.db"
        target.write_text("migrated")
        return backup, target

    @pytest.mark.parametrize("kind", sorted(_COPY_ERRORS))
    def test_copy_os_error_returns_false(self, tmp_path: Path, kind: str) -> None:
        """복사가 OS 오류를 내면 예외 없이 False이고 패키지 롤백은 한 번이다."""
        backup, target = self._files(tmp_path)
        with (
            patch("ante.update.executor.subprocess.run") as mock_run,
            patch("ante.update.executor.shutil.copy2", side_effect=_COPY_ERRORS[kind]),
        ):
            mock_run.return_value = MagicMock(returncode=0)
            result = rollback_update("1.0.0", backup, db_path=str(target))

        assert result is False
        mock_run.assert_called_once()
        assert "ante==1.0.0" in mock_run.call_args[0][0]
        assert backup.read_text() == "backup-data"

    def test_exists_os_error_returns_false(self, tmp_path: Path) -> None:
        """백업의 존재 확인이 OS 오류를 내도 False다."""
        backup, target = self._files(tmp_path)
        real_exists = Path.exists

        def _exists(self: Path, *args: object, **kwargs: object) -> bool:
            if self == backup:
                raise PermissionError(13, "Permission denied", str(backup))
            return real_exists(self, *args, **kwargs)  # type: ignore[arg-type]

        with (
            patch("ante.update.executor.subprocess.run") as mock_run,
            patch("ante.update.executor.shutil.copy2") as mock_copy,
            patch.object(Path, "exists", _exists),
        ):
            mock_run.return_value = MagicMock(returncode=0)
            result = rollback_update("1.0.0", backup, db_path=str(target))

        assert result is False
        mock_run.assert_called_once()
        mock_copy.assert_not_called()

    @pytest.mark.parametrize(
        "exc", [KeyboardInterrupt(), RuntimeError("bug")], ids=["interrupt", "bug"]
    )
    def test_non_os_error_propagates(self, tmp_path: Path, exc: BaseException) -> None:
        """OS 오류가 아닌 예외는 삼키지 않는다."""
        backup, target = self._files(tmp_path)
        with (
            patch("ante.update.executor.subprocess.run") as mock_run,
            patch("ante.update.executor.shutil.copy2", side_effect=exc),
        ):
            mock_run.return_value = MagicMock(returncode=0)
            with pytest.raises(type(exc)):
                rollback_update("1.0.0", backup, db_path=str(target))

    def test_logs_one_warning_without_traceback(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """경고는 트레이스백 없이 한 줄, 원인 트레이스백은 debug에 남는다."""
        backup, target = self._files(tmp_path)
        caplog.set_level(logging.DEBUG, logger=self._LOGGER)
        with (
            patch("ante.update.executor.subprocess.run") as mock_run,
            patch(
                "ante.update.executor.shutil.copy2",
                side_effect=_COPY_ERRORS["disk_full"],
            ),
        ):
            mock_run.return_value = MagicMock(returncode=0)
            rollback_update("1.0.0", backup, db_path=str(target))

        records = [r for r in caplog.records if r.name == self._LOGGER]
        warnings = [r for r in records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1
        assert warnings[0].exc_info is None
        message = warnings[0].getMessage()
        assert str(backup) in message
        assert str(target) in message
        assert "No space left on device" in message
        assert any(r.levelno == logging.DEBUG and r.exc_info for r in records)


_CRASHING_MIGRATION = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("BEGIN")
conn.execute("INSERT INTO t(v) VALUES ('migrated-1')")
conn.execute("CREATE TABLE new_tbl(x INTEGER)")
conn.execute("COMMIT")
conn.execute("BEGIN")
conn.execute("INSERT INTO t(v) VALUES ('migrated-2')")
os._exit(1)
"""

_SIDECARS = ("-wal", "-shm")


def _sidecars(db: Path) -> list[Path]:
    return [Path(f"{db}{suffix}") for suffix in _SIDECARS]


def _snapshot(db: Path) -> tuple[int, str, list[str], str]:
    conn = sqlite3.connect(str(db))
    try:
        count = conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        last = conn.execute("SELECT v FROM t ORDER BY rowid DESC LIMIT 1").fetchone()[0]
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()
    return count, last, tables, integrity


class TestRollbackRestoreWalSidecars:
    """Refs #3214 — 복원은 대상 DB의 -wal·-shm을 복사 전에 지운다."""

    _LOGGER = "ante.update.executor"

    def _wal_db(self, tmp_path: Path) -> tuple[Path, Path]:
        db = tmp_path / "db" / "ante.db"
        db.parent.mkdir()
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE t(v TEXT)")
            conn.executemany(
                "INSERT INTO t(v) VALUES (?)", [(f"orig-{i}",) for i in range(200)]
            )
            conn.commit()
        finally:
            conn.close()
        backup = backup_db(db, "1.0.0")
        return db, backup

    def _crash_migration(self, db: Path) -> None:
        proc = subprocess.run(
            [sys.executable, "-c", _CRASHING_MIGRATION, str(db)],
            capture_output=True,
            timeout=60,
        )
        assert proc.returncode == 1
        assert all(p.exists() for p in _sidecars(db))

    def _rollback(self, backup: Path | None, db: Path) -> bool:
        with patch("ante.update.executor.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            return rollback_update("1.0.0", backup, db_path=str(db))

    def test_crashed_migration_wal_is_not_replayed(self, tmp_path: Path) -> None:
        """정리 없이 끝난 마이그레이션의 WAL이 복원한 DB에 적용되지 않는다."""
        db, backup = self._wal_db(tmp_path)
        expected = _snapshot(backup)
        assert expected == (200, "orig-199", ["t"], "ok")
        self._crash_migration(db)

        assert self._rollback(backup, db) is True
        sidecars_before_reopen = [p.exists() for p in _sidecars(db)]
        assert _snapshot(db) == expected
        assert sidecars_before_reopen == [False, False]

    def test_restores_without_sidecars(self, tmp_path: Path) -> None:
        """부속 파일이 처음부터 없으면 지금처럼 복원한다."""
        db, backup = self._wal_db(tmp_path)
        assert not any(p.exists() for p in _sidecars(db))

        assert self._rollback(backup, db) is True
        assert db.read_bytes() == backup.read_bytes()

    def test_unlink_os_error_returns_false_before_copy(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """삭제가 OS 오류를 내면 복사 없이 False이고 경고는 기존 한 줄이다."""
        db, backup = self._wal_db(tmp_path)
        self._crash_migration(db)
        before = db.read_bytes()
        wal = _sidecars(db)[0]
        real_unlink = Path.unlink

        def _unlink(self: Path, *args: object, **kwargs: object) -> None:
            if self == wal:
                raise PermissionError(13, "Permission denied", str(wal))
            real_unlink(self, *args, **kwargs)  # type: ignore[arg-type]

        caplog.set_level(logging.DEBUG, logger=self._LOGGER)
        with patch.object(Path, "unlink", _unlink):
            result = self._rollback(backup, db)

        assert result is False
        assert db.read_bytes() == before
        assert wal.exists()
        warnings = [
            r
            for r in caplog.records
            if r.name == self._LOGGER and r.levelno >= logging.WARNING
        ]
        assert len(warnings) == 1
        assert warnings[0].getMessage().startswith("DB 복원 실패: ")
        assert "Permission denied" in warnings[0].getMessage()

    def test_copy_os_error_after_unlink_returns_false(self, tmp_path: Path) -> None:
        """부속 파일을 지운 뒤 복사가 실패하면 False다."""
        db, backup = self._wal_db(tmp_path)
        self._crash_migration(db)
        with patch(
            "ante.update.executor.shutil.copy2",
            side_effect=OSError(errno.ENOSPC, "No space left on device"),
        ):
            result = self._rollback(backup, db)

        assert result is False
        assert not any(p.exists() for p in _sidecars(db))

    @pytest.mark.parametrize("case", ["missing_backup", "no_backup_path"])
    def test_sidecars_untouched_without_restore(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
    ) -> None:
        """복원하지 않으면(백업 없음·서버 실행 중·판정 불가) 부속 파일을 둔다."""
        monkeypatch.chdir(tmp_path)
        db = tmp_path / "db" / "ante.db"
        db.parent.mkdir()
        db.write_text("migrated")
        for sidecar in _sidecars(db):
            sidecar.write_text(f"keep{sidecar.name}")
        backup = None if case == "no_backup_path" else tmp_path / "missing.bak"

        with patch("ante.update.executor.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            result = rollback_update("1.0.0", backup, db_path=str(db))
            default_result = rollback_update("1.0.0", backup)

        assert result is (case == "no_backup_path")
        assert default_result is result
        assert db.read_text() == "migrated"
        assert [p.read_text() for p in _sidecars(db)] == [
            f"keep{p.name}" for p in _sidecars(db)
        ]


# ---------------------------------------------------------------------------
# CLI 통합: 마이그레이션 실패 시 롤백 호출
# ---------------------------------------------------------------------------


class TestUpdateMigrationFailureRollback:
    """ante update 명령에서 마이그레이션 실패 시 롤백이 호출되는지 테스트."""

    def _make_patches(
        self,
        *,
        migration_ok: bool = False,
        rollback_ok: bool = True,
        db_exists: bool = True,
    ) -> list:
        """공통 패치를 반환한다."""
        return [
            patch("ante.cli.commands.update.check_server_running", return_value=False),
            patch("ante.update.checker.get_current_version", return_value="1.0.0"),
            patch("ante.update.checker.get_latest_version", return_value="2.0.0"),
            patch("ante.update.executor.pip_upgrade", return_value=True),
            patch(
                "ante.update.executor.run_post_update_migrations",
                return_value=migration_ok,
            ),
            patch(
                "ante.update.executor.rollback_update",
                return_value=rollback_ok,
            ),
            patch("pathlib.Path.exists", return_value=db_exists),
            patch("ante.db.backup.backup_db"),
            patch("ante.cli.commands.update.check_disk_space", return_value=(True, "")),
            patch("ante.update.executor.snapshot_dependencies", return_value=None),
            # `pathlib.Path.exists` 가 항상 True 를 돌려주는 시나리오에서는
            # `Config.load()` 가 실재하지 않는 system.toml 을 열려다 IOError 가
            # 난다. update 흐름이 호출하는 get_data_path / get_db_path 를 직접
            # mocking 해 Config.load() 경로를 우회한다 (#1158: get_db_path 도
            # Config.resolve_path 를 거치므로 같은 mock 가드가 필요하다).
            patch("ante.cli.main.get_data_path", return_value="data/"),
            patch("ante.cli.main.get_db_path", return_value="db/ante.db"),
        ]

    def test_migration_failure_triggers_rollback(self, runner: CliRunner) -> None:
        """마이그레이션 실패 시 rollback_update가 호출된다."""
        patches = self._make_patches(migration_ok=False, rollback_ok=True)
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5] as mock_rollback,
            patches[6],
            patches[7],
            patches[8],
            patches[9],
            patches[10],
            patches[11],
        ):
            result = runner.invoke(cli, ["update", "-y"])

        assert result.exit_code == 1
        mock_rollback.assert_called_once()
        assert "롤백 완료: 이전 버전(1.0.0)으로 복원됨" in result.output

    def test_migration_failure_rollback_fails_shows_manual(
        self, runner: CliRunner
    ) -> None:
        """롤백도 실패하면 수동 복구 안내를 출력한다."""
        patches = self._make_patches(migration_ok=False, rollback_ok=False)
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            patches[8],
            patches[9],
            patches[10],
            patches[11],
        ):
            result = runner.invoke(cli, ["update", "-y"])

        assert result.exit_code == 1
        assert "자동 롤백 실패" in result.output
        assert "pip install ante==1.0.0" in result.output

    def test_migration_success_no_rollback(self, runner: CliRunner) -> None:
        """마이그레이션 성공 시 롤백이 호출되지 않는다."""
        patches = self._make_patches(migration_ok=True)
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5] as mock_rollback,
            patches[6],
            patches[7],
            patches[8],
            patches[9],
            patches[10],
            patches[11],
        ):
            result = runner.invoke(cli, ["update", "-y"])

        assert result.exit_code == 0
        mock_rollback.assert_not_called()
        assert "업데이트 완료" in result.output

    # ---------------------------------------------------------------------
    # #1921: envelope code SCREAMING_SNAKE 회귀
    #
    # error-taxonomy.md §명명 규칙 1·2 는 안정 코드 모양을
    # SCREAMING_SNAKE_CASE + 도메인 prefix(`UPDATE_*`)로 normative lock 한다.
    # #1911(#1922 mirror) 패턴에 맞춰, migration 실패/롤백 실패 경로의 JSON
    # envelope `code` 가 SCREAMING_SNAKE 정합값을 그대로 emit 하는지 검증한다.
    # 회귀: 과거 lowercase `migration_failed` / `rollback_failed` 로 표출되어
    # taxonomy 명명 규칙을 위반했다.
    # ---------------------------------------------------------------------

    def test_migration_failure_rollback_success_emits_update_migration_failed(
        self, runner: CliRunner
    ) -> None:
        """#1921: 마이그레이션 실패 + 롤백 성공 → ``UPDATE_MIGRATION_FAILED``."""
        patches = self._make_patches(migration_ok=False, rollback_ok=True)
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            patches[8],
            patches[9],
            patches[10],
            patches[11],
        ):
            result = runner.invoke(cli, ["--format", "json", "update", "-y"])

        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["code"] == "UPDATE_MIGRATION_FAILED"

    def test_migration_failure_rollback_failure_emits_update_rollback_failed(
        self, runner: CliRunner
    ) -> None:
        """#1921: 마이그레이션 실패 + 롤백 실패 → ``UPDATE_ROLLBACK_FAILED``."""
        patches = self._make_patches(migration_ok=False, rollback_ok=False)
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            patches[8],
            patches[9],
            patches[10],
            patches[11],
        ):
            result = runner.invoke(cli, ["--format", "json", "update", "-y"])

        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["code"] == "UPDATE_ROLLBACK_FAILED"


class TestUpdateMigrationFailureServerRunning:
    """Refs #3162 — 실패 분기에서 서버가 살아 있으면 DB 백업을 덮어쓰지 않는다."""

    _SERVER_STATES = {
        "started_during_update": ([False, True], []),
        "unknown_permission": (
            [False, PermissionError(13, "Permission denied", "run/ante.pid")],
            [],
        ),
        "unknown_is_a_directory": (
            [False, IsADirectoryError(21, "Is a directory", "run/ante.pid")],
            [],
        ),
        "unknown_not_a_directory": (
            [False, NotADirectoryError(20, "Not a directory", "run/ante.pid")],
            [],
        ),
        "unknown_overflow": (
            [False, OverflowError("Python int too large to convert to C long")],
            [],
        ),
        "unknown_config_error": ([False, ConfigError("system.toml 파싱 실패")], []),
    }

    def _invoke(
        self, runner: CliRunner, server: object, args: list[str]
    ) -> tuple[object, MagicMock]:
        target = "ante.cli.commands.update.check_server_running"
        server_patch = (
            patch(target, side_effect=server)
            if isinstance(server, list)
            else patch(target, return_value=server)
        )
        patches = TestUpdateMigrationFailureRollback()._make_patches(
            migration_ok=False, rollback_ok=True
        )
        with ExitStack() as stack:
            stack.enter_context(server_patch)
            mocks = [stack.enter_context(p) for p in patches[1:]]
            result = runner.invoke(cli, args)
        return result, mocks[4]

    @pytest.mark.parametrize("state", sorted(_SERVER_STATES))
    def test_running_server_skips_db_restore(
        self, runner: CliRunner, state: str
    ) -> None:
        """서버가 살아 있으면 백업 경로 없이 롤백하고 롤백 완료로 보고하지 않는다."""
        server, extra = self._SERVER_STATES[state]
        result, mock_rollback = self._invoke(runner, server, ["update", "-y", *extra])

        assert result.exit_code == 1
        mock_rollback.assert_called_once()
        assert mock_rollback.call_args[0][1] is None
        assert "롤백 완료" not in result.output
        assert "DB를 복원하지 않았습니다" in result.output
        assert "패키지는 이전 버전(1.0.0)으로 되돌렸습니다" in result.output
        assert "pip install ante==1.0.0" not in result.output
        assert "  cp " in result.output

    @pytest.mark.parametrize("state", sorted(_SERVER_STATES))
    def test_running_server_json_code_is_rollback_failed(
        self, runner: CliRunner, state: str
    ) -> None:
        """JSON 모드의 오류 코드는 기존 ``UPDATE_ROLLBACK_FAILED`` 그대로다."""
        server, extra = self._SERVER_STATES[state]
        result, mock_rollback = self._invoke(
            runner, server, ["--format", "json", "update", "-y", *extra]
        )

        assert result.exit_code == 1
        assert mock_rollback.call_args[0][1] is None
        assert json.loads(result.output)["code"] == "UPDATE_ROLLBACK_FAILED"

    def test_stopped_server_restores_db_as_before(self, runner: CliRunner) -> None:
        """서버가 멈춰 있으면 지금처럼 백업 경로를 넘겨 복원한다."""
        result, mock_rollback = self._invoke(runner, False, ["update", "-y"])

        assert result.exit_code == 1
        assert mock_rollback.call_args[0][1] == Path("db") / "ante.db.bak.v1.0.0"
        assert "롤백 완료" in result.output
        assert "DB를 복원하지 않았습니다" not in result.output


class TestUpdateMigrationFailureServerUnknown:
    """Refs #3195 — 실패 분기의 재판정이 예외면 실행 중으로 보고 롤백한다."""

    _UNKNOWN = PermissionError(13, "Permission denied", "run/ante.pid")

    def _invoke(
        self, runner: CliRunner, second: BaseException, args: list[str]
    ) -> tuple[object, MagicMock, dict[str, MagicMock]]:
        guards = {
            "subprocess.run": MagicMock(),
            "subprocess.Popen": MagicMock(),
            "os.kill": MagicMock(),
        }
        patches = TestUpdateMigrationFailureRollback()._make_patches(
            migration_ok=False, rollback_ok=True
        )
        with ExitStack() as stack:
            for target, guard in guards.items():
                stack.enter_context(patch(target, guard))
            stack.enter_context(
                patch(
                    "ante.cli.commands.update.check_server_running",
                    side_effect=[False, second],
                )
            )
            mocks = [stack.enter_context(p) for p in patches[1:]]
            try:
                result: object = runner.invoke(cli, args)
            except asyncio.CancelledError as exc:
                result = exc
        return result, mocks[4], guards

    @staticmethod
    def _assert_guards_untouched(guards: dict[str, MagicMock]) -> None:
        for target, guard in guards.items():
            assert not guard.called, f"{target} called"

    def test_unknown_state_keeps_original_failure_visible(
        self, runner: CliRunner
    ) -> None:
        """판정 불가를 사실대로 알리고 원래의 실패와 롤백 코드가 남는다."""
        result, mock_rollback, guards = self._invoke(
            runner, self._UNKNOWN, ["update", "-y"]
        )

        self._assert_guards_untouched(guards)
        assert result.exit_code == 1
        mock_rollback.assert_called_once()
        assert mock_rollback.call_args[0][1] is None
        assert "마이그레이션 실패. 자동 롤백 시도 중" in result.output
        assert (
            "서버 실행 여부를 확인할 수 없어(PermissionError: [Errno 13] "
            "Permission denied: 'run/ante.pid') DB를 복원하지 않았습니다."
        ) in result.output
        assert "서버가 실행 중이라" not in result.output
        assert "UPDATE_ROLLBACK_FAILED" in result.output
        assert "EXECUTION_ERROR" not in result.output

    def test_unknown_state_logs_below_warning(
        self, runner: CliRunner, caplog: pytest.LogCaptureFixture
    ) -> None:
        """판정 예외는 debug로만 남고 WARNING 이상은 사용자 stderr로 새지 않는다."""
        caplog.set_level(logging.DEBUG, logger="ante.cli.commands.update")
        result, mock_rollback, guards = self._invoke(
            runner, self._UNKNOWN, ["update", "-y"]
        )

        self._assert_guards_untouched(guards)
        assert result.exit_code == 1
        mock_rollback.assert_called_once()
        records = [r for r in caplog.records if r.name == "ante.cli.commands.update"]
        assert [r for r in records if r.levelno >= logging.WARNING] == []
        assert any(r.levelno == logging.DEBUG and r.exc_info for r in records)
        assert "Traceback" not in result.output

    @pytest.mark.parametrize(
        "interrupt", [KeyboardInterrupt(), asyncio.CancelledError()]
    )
    def test_interrupt_is_not_swallowed(
        self, runner: CliRunner, interrupt: BaseException
    ) -> None:
        """취소·키보드 인터럽트는 판정 불가로 삼키지 않는다."""
        result, mock_rollback, guards = self._invoke(
            runner, interrupt, ["update", "-y"]
        )

        self._assert_guards_untouched(guards)
        assert result is interrupt or result.exit_code != 0
        mock_rollback.assert_not_called()


class TestUpdateRestoreCopyOSError:
    """Refs #3210 — 복사 OS 오류는 실행 오류가 아니라 롤백 실패로 끝난다."""

    @pytest.fixture()
    def split_runner(self, runner: CliRunner) -> CliRunner:
        runner.mix_stderr = False
        return runner

    def _invoke(
        self,
        runner: CliRunner,
        tmp_path: Path,
        exc: OSError,
        args: list[str],
        fault: str = "copy",
    ) -> tuple[Result, Path, Path, dict[str, MagicMock]]:
        db_path = tmp_path / "db" / "ante.db"
        db_path.parent.mkdir()
        db_path.write_text("migrated")
        backup = db_path.parent / "ante.db.bak.v1.0.0"
        backup.write_text("backup-data")
        wal = Path(f"{db_path}-wal")
        wal.write_text("wal")
        real_unlink = Path.unlink

        def _unlink(self: Path, *a: object, **kw: object) -> None:
            if self == wal:
                raise exc
            real_unlink(self, *a, **kw)  # type: ignore[arg-type]

        fault_patch = (
            patch.object(Path, "unlink", _unlink)
            if fault == "unlink"
            else patch("ante.update.executor.shutil.copy2", side_effect=exc)
        )
        guards = {
            "ante.update.executor.subprocess.run": MagicMock(
                return_value=MagicMock(returncode=0)
            ),
            "subprocess.Popen": MagicMock(),
            "os.kill": MagicMock(),
        }
        cli_patches = [
            patch("ante.cli.commands.update.check_server_running", return_value=False),
            patch("ante.update.checker.get_current_version", return_value="1.0.0"),
            patch("ante.update.checker.get_latest_version", return_value="2.0.0"),
            patch("ante.update.executor.pip_upgrade", return_value=True),
            patch(
                "ante.update.executor.run_post_update_migrations", return_value=False
            ),
            patch("ante.db.backup.backup_db"),
            patch("ante.cli.commands.update.check_disk_space", return_value=(True, "")),
            patch("ante.update.executor.snapshot_dependencies", return_value=None),
            patch("ante.cli.main.get_data_path", return_value=str(tmp_path / "data")),
            patch("ante.cli.main.get_db_path", return_value=str(db_path)),
            fault_patch,
        ]
        with ExitStack() as stack:
            for target, guard in guards.items():
                stack.enter_context(patch(target, guard))
            for p in cli_patches:
                stack.enter_context(p)
            result = runner.invoke(cli, args)
        return result, backup, db_path, guards

    @staticmethod
    def _assert_rollback_once(guards: dict[str, MagicMock]) -> None:
        run = guards["ante.update.executor.subprocess.run"]
        run.assert_called_once()
        assert "ante==1.0.0" in run.call_args[0][0]
        assert not guards["subprocess.Popen"].called
        assert not guards["os.kill"].called

    @pytest.mark.parametrize("fault", ["copy", "unlink"])
    @pytest.mark.parametrize("kind", sorted(_COPY_ERRORS))
    def test_text_shows_manual_recovery(
        self, split_runner: CliRunner, tmp_path: Path, kind: str, fault: str
    ) -> None:
        """텍스트 모드는 수동 복구 안내와 롤백 실패 코드로 끝난다."""
        result, backup, db_path, guards = self._invoke(
            split_runner, tmp_path, _COPY_ERRORS[kind], ["update", "-y"], fault
        )

        self._assert_rollback_once(guards)
        assert result.exit_code == 1
        assert "자동 롤백 실패. 수동 복구 필요:" in result.stderr
        assert (
            f"  rm -f {db_path}-wal {db_path}-shm\n  cp {backup} {db_path}\n"
            in result.stderr
        )
        both = result.stdout + result.stderr
        assert "Error: UPDATE_ROLLBACK_FAILED" in both
        assert "EXECUTION_ERROR" not in both
        assert "Traceback" not in both
        assert backup.read_text() == "backup-data"

    @pytest.mark.parametrize("fault", ["copy", "unlink"])
    @pytest.mark.parametrize("kind", sorted(_COPY_ERRORS))
    def test_json_code_is_rollback_failed(
        self, split_runner: CliRunner, tmp_path: Path, kind: str, fault: str
    ) -> None:
        """JSON 모드는 stdout 한 줄의 롤백 실패 봉투로 끝난다."""
        result, backup, _db_path, guards = self._invoke(
            split_runner,
            tmp_path,
            _COPY_ERRORS[kind],
            ["--format", "json", "update", "-y"],
            fault,
        )

        self._assert_rollback_once(guards)
        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["code"] == "UPDATE_ROLLBACK_FAILED"
        assert payload["message"] == "마이그레이션 실패. 자동 롤백 실패."
        both = result.stdout + result.stderr
        assert "EXECUTION_ERROR" not in both
        assert "Traceback" not in both
        assert backup.read_text() == "backup-data"


_DB_NAMES = ("", "-wal", "-shm")


def _db_files(db: Path) -> list[Path]:
    return [Path(f"{db}{suffix}") for suffix in _DB_NAMES]


class TestRollbackCreatedDb:
    """Refs #3215 — ``created_db``는 백업이 없을 때만 그 경로의 세 이름을 지운다."""

    _LOGGER = "ante.update.executor"

    def _created(self, tmp_path: Path) -> Path:
        db = tmp_path / "db" / "ante.db"
        db.parent.mkdir()
        for path in _db_files(db):
            path.write_text(f"new{path.name}")
        return db

    def _others(self, db: Path) -> list[Path]:
        others = [
            db.parent / "ante.db.bak.v2.0.0",
            Path(f"{db}-journal"),
            db.parent / "sentinel",
        ]
        for path in others:
            path.write_text(f"keep{path.name}")
        return others

    def _rollback(self, pip_rc: int = 0, **kwargs: object) -> bool:
        with patch("ante.update.executor.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=pip_rc, stderr="")
            return rollback_update("1.0.0", **kwargs)  # type: ignore[arg-type]

    def test_default_deletes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``created_db``가 없으면 대체 경로(``db/ante.db``)도 지우지 않는다."""
        monkeypatch.chdir(tmp_path)
        db = self._created(tmp_path)

        assert self._rollback() is True
        assert self._rollback(backup_path=None, db_path=str(db)) is True
        assert [p.read_text() for p in _db_files(db)] == [
            f"new{p.name}" for p in _db_files(db)
        ]

    def test_deletes_exactly_three_names(self, tmp_path: Path) -> None:
        """본체와 -wal·-shm만 지우고 같은 디렉터리의 다른 파일은 둔다."""
        db = self._created(tmp_path)
        others = self._others(db)

        assert self._rollback(db_path=str(db), created_db=db) is True
        assert [p.exists() for p in _db_files(db)] == [False, False, False]
        assert [p.read_text() for p in others] == [f"keep{p.name}" for p in others]

    def test_nothing_to_delete_is_success(self, tmp_path: Path) -> None:
        """지울 것이 없으면 성공이다."""
        db = tmp_path / "db" / "ante.db"
        assert self._rollback(db_path=str(db), created_db=db) is True

    def test_pip_failure_still_deletes(self, tmp_path: Path) -> None:
        """패키지 롤백이 실패해도 지울 수 있는 것은 지우고 False다."""
        db = self._created(tmp_path)
        assert self._rollback(1, db_path=str(db), created_db=db) is False
        assert not any(p.exists() for p in _db_files(db))

    def test_sidecar_unlink_error_keeps_body(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """-wal 삭제가 실패하면 본체가 남고 False, 경고는 트레이스백 없이 한 줄이다."""
        db = self._created(tmp_path)
        wal = Path(f"{db}-wal")
        real_unlink = Path.unlink

        def _unlink(self: Path, *args: object, **kwargs: object) -> None:
            if self == wal:
                raise PermissionError(13, "Permission denied", str(wal))
            real_unlink(self, *args, **kwargs)  # type: ignore[arg-type]

        caplog.set_level(logging.DEBUG, logger=self._LOGGER)
        with patch.object(Path, "unlink", _unlink):
            result = self._rollback(db_path=str(db), created_db=db)

        assert result is False
        assert db.read_text() == "newante.db"
        assert wal.exists()
        records = [r for r in caplog.records if r.name == self._LOGGER]
        warnings = [r for r in records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1
        assert warnings[0].exc_info is None
        assert str(db) in warnings[0].getMessage()
        assert "Permission denied" in warnings[0].getMessage()
        assert any(r.levelno == logging.DEBUG and r.exc_info for r in records)

    def test_non_os_error_propagates(self, tmp_path: Path) -> None:
        """OS 오류가 아닌 예외는 삼키지 않는다."""
        db = self._created(tmp_path)
        with (
            patch.object(Path, "unlink", side_effect=RuntimeError("bug")),
            pytest.raises(RuntimeError),
        ):
            self._rollback(db_path=str(db), created_db=db)

    def test_backup_and_created_db_together_restores_only(self, tmp_path: Path) -> None:
        """두 인자가 함께 오면 복원만 하고 지울 경로의 세 파일은 그대로다."""
        target = tmp_path / "target.db"
        target.write_text("migrated")
        backup = tmp_path / "target.db.bak.v1.0.0"
        backup.write_text("backup-data")
        db = self._created(tmp_path)

        result = self._rollback(backup_path=backup, db_path=str(target), created_db=db)

        assert result is True
        assert target.read_text() == "backup-data"
        assert [p.read_text() for p in _db_files(db)] == [
            f"new{p.name}" for p in _db_files(db)
        ]


_DELETE_LINE = "  rm -f {db} {db}-wal {db}-shm\n"
_UNDECIDABLE = "DB 경로를 판정할 수 없어 DB를 복원하지 않았습니다: "


class TestUpdateAbsentDbRollback:
    """Refs #3215 — 업데이트 전 DB 경로가 비어 있었으면 롤백은 새 DB를 지운다."""

    @pytest.fixture()
    def split_runner(self, runner: CliRunner) -> CliRunner:
        runner.mix_stderr = False
        return runner

    def _invoke(
        self,
        runner: CliRunner,
        db: Path,
        args: list[str],
        *,
        server: list[object] | None = None,
        pip_rc: int = 0,
        create: bool = True,
        extra: list[object] | None = None,
    ) -> tuple[Result, dict[str, MagicMock]]:
        def _migrate(*_a: object, **_kw: object) -> bool:
            if create:
                for path in _db_files(db):
                    path.write_text(f"migrated{path.name}")
            return False

        mocks = {
            "ante.update.executor.subprocess.run": MagicMock(
                return_value=MagicMock(returncode=pip_rc, stderr="")
            ),
            "subprocess.Popen": MagicMock(),
            "os.kill": MagicMock(),
            "ante.db.backup.backup_db": MagicMock(),
            "ante.update.executor.rollback_update": MagicMock(wraps=rollback_update),
        }
        values = {
            "ante.update.checker.get_current_version": "1.0.0",
            "ante.update.checker.get_latest_version": "2.0.0",
            "ante.update.executor.pip_upgrade": True,
            "ante.cli.commands.update.check_disk_space": (True, ""),
            "ante.update.executor.snapshot_dependencies": None,
            "ante.cli.main.get_data_path": str(db.parent.parent / "data"),
            "ante.cli.main.get_db_path": str(db),
        }
        with ExitStack() as stack:
            for target, mock in mocks.items():
                stack.enter_context(patch(target, mock))
            for target, value in values.items():
                stack.enter_context(patch(target, return_value=value))
            stack.enter_context(
                patch(
                    "ante.cli.commands.update.check_server_running",
                    side_effect=server or [False, False],
                )
            )
            stack.enter_context(
                patch(
                    "ante.update.executor.run_post_update_migrations",
                    side_effect=_migrate,
                )
            )
            for p in extra or []:
                stack.enter_context(p)  # type: ignore[call-overload]
            result = runner.invoke(cli, args)
        assert not mocks["subprocess.Popen"].called
        assert not mocks["os.kill"].called
        return result, mocks

    @staticmethod
    def _db(tmp_path: Path) -> Path:
        db = tmp_path / "db" / "ante.db"
        db.parent.mkdir()
        (db.parent / "sentinel").write_text("keep")
        return db

    @pytest.mark.parametrize("create", [True, False], ids=["created", "nothing"])
    def test_stopped_rollback_done_and_files_gone(
        self, split_runner: CliRunner, tmp_path: Path, create: bool
    ) -> None:
        """멈춤 + 패키지 성공 + 지우기 성공 → 롤백 완료, 세 파일 없음."""
        db = self._db(tmp_path)
        result, mocks = self._invoke(split_runner, db, ["update", "-y"], create=create)

        assert result.exit_code == 1
        mocks["ante.db.backup.backup_db"].assert_not_called()
        assert "롤백 완료: 이전 버전(1.0.0)으로 복원됨" in result.stdout
        assert "Error: UPDATE_MIGRATION_FAILED" in result.stderr
        assert "  cp " not in result.stderr
        assert not any(p.exists() for p in _db_files(db))
        assert (db.parent / "sentinel").read_text() == "keep"
        rollback = mocks["ante.update.executor.rollback_update"]
        assert rollback.call_args[0][1] is None
        assert rollback.call_args.kwargs["created_db"] == db
        run = mocks["ante.update.executor.subprocess.run"]
        run.assert_called_once()
        assert "ante==1.0.0" in run.call_args[0][0]

    def test_stopped_json_code_is_migration_failed(
        self, split_runner: CliRunner, tmp_path: Path
    ) -> None:
        """JSON 모드는 ``UPDATE_MIGRATION_FAILED`` 봉투로 끝난다."""
        db = self._db(tmp_path)
        result, _ = self._invoke(split_runner, db, ["--format", "json", "update", "-y"])

        assert result.exit_code == 1
        assert json.loads(result.stdout) == {
            "status": "error",
            "code": "UPDATE_MIGRATION_FAILED",
            "message": "마이그레이션 실패. 롤백 완료.",
        }
        assert not any(p.exists() for p in _db_files(db))

    @pytest.mark.parametrize("mode", ["text", "json"])
    def test_delete_failure_is_rollback_failed(
        self,
        split_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mode: str,
    ) -> None:
        """본체 삭제가 실패하면 롤백 실패와 DB 삭제 안내로 끝난다."""
        monkeypatch.setattr(sys, "executable", "/venv/bin/python")
        db = self._db(tmp_path)
        real_unlink = Path.unlink

        def _unlink(self: Path, *a: object, **kw: object) -> None:
            if self == db:
                raise PermissionError(13, "Permission denied", str(db))
            real_unlink(self, *a, **kw)  # type: ignore[arg-type]

        result, _ = self._invoke(
            split_runner,
            db,
            ["--format", mode, "update", "-y"],
            extra=[patch.object(Path, "unlink", _unlink)],
        )

        assert result.exit_code == 1
        both = result.stdout + result.stderr
        assert "Traceback" not in both
        assert "EXECUTION_ERROR" not in both
        assert db.exists()
        assert not Path(f"{db}-wal").exists()
        if mode == "json":
            assert json.loads(result.stdout)["code"] == "UPDATE_ROLLBACK_FAILED"
            return
        assert "자동 롤백 실패. 수동 복구 필요:" in result.stderr
        assert "  /venv/bin/python -m pip install ante==1.0.0\n" in result.stderr
        assert _DELETE_LINE.format(db=db) in result.stderr
        assert "  cp " not in result.stderr
        assert "Error: UPDATE_ROLLBACK_FAILED" in result.stderr

    def test_pip_failure_is_rollback_failed_and_deletes(
        self, split_runner: CliRunner, tmp_path: Path
    ) -> None:
        """패키지 롤백이 실패하면 롤백 실패이고 파일은 지운다."""
        db = self._db(tmp_path)
        result, _ = self._invoke(split_runner, db, ["update", "-y"], pip_rc=1)

        assert result.exit_code == 1
        assert "Error: UPDATE_ROLLBACK_FAILED" in result.stderr
        assert _DELETE_LINE.format(db=db) in result.stderr
        assert "  cp " not in result.stderr
        assert not any(p.exists() for p in _db_files(db))

    @pytest.mark.parametrize(
        "second",
        [True, PermissionError(13, "Permission denied", "run/ante.pid")],
        ids=["running", "unknown"],
    )
    def test_server_running_or_unknown_keeps_files(
        self, split_runner: CliRunner, tmp_path: Path, second: object
    ) -> None:
        """서버 실행 중·판정 불가면 지우지 않고 DB 삭제 안내를 낸다."""
        db = self._db(tmp_path)
        result, mocks = self._invoke(
            split_runner, db, ["update", "-y"], server=[False, second]
        )

        assert result.exit_code == 1
        assert [p.read_text() for p in _db_files(db)] == [
            f"migrated{p.name}" for p in _db_files(db)
        ]
        rollback = mocks["ante.update.executor.rollback_update"]
        assert rollback.call_args[0][1] is None
        assert rollback.call_args.kwargs.get("created_db") is None
        assert "DB를 복원하지 않았습니다" in result.stderr
        assert _DELETE_LINE.format(db=db) in result.stderr
        assert "  cp " not in result.stderr
        assert "Error: UPDATE_ROLLBACK_FAILED" in result.stderr

    @pytest.mark.parametrize("shape", ["broken_symlink", "parent_is_file"])
    def test_undecidable_path_leaves_db_untouched(
        self, split_runner: CliRunner, tmp_path: Path, shape: str
    ) -> None:
        """판정할 수 없는 경로는 복원도 삭제도 하지 않고 그 사실을 한 줄로 알린다."""
        if shape == "broken_symlink":
            db = self._db(tmp_path)
            db.symlink_to(tmp_path / "elsewhere" / "target.db")
            for side in (f"{db}-wal", f"{db}-shm"):
                Path(side).write_text("marker")
        else:
            (tmp_path / "db").write_text("a file, not a directory")
            db = tmp_path / "db" / "ante.db"
        result, mocks = self._invoke(split_runner, db, ["update", "-y"], create=False)

        assert result.exit_code == 1
        if shape == "broken_symlink":
            assert db.is_symlink()
            assert Path(f"{db}-wal").read_text() == "marker"
            assert Path(f"{db}-shm").read_text() == "marker"
        else:
            assert (tmp_path / "db").read_text() == "a file, not a directory"
        rollback = mocks["ante.update.executor.rollback_update"]
        assert rollback.call_args[0][1] is None
        assert rollback.call_args.kwargs.get("created_db") is None
        assert "자동 롤백 실패. 수동 복구 필요:" in result.stderr
        assert f"{_UNDECIDABLE}{db}\n" in result.stderr
        assert "  cp " not in result.stderr
        assert f"  rm -f {db}-wal" not in result.stderr
        assert _DELETE_LINE.format(db=db) not in result.stderr
        assert "Error: UPDATE_ROLLBACK_FAILED" in result.stderr
        assert "롤백 완료" not in result.stdout

    @pytest.mark.parametrize("stale", [True, False], ids=["stale", "no_stale"])
    @pytest.mark.parametrize("mode", ["text", "json"])
    def test_broken_symlink_ignores_stale_backup(
        self, split_runner: CliRunner, tmp_path: Path, mode: str, stale: bool
    ) -> None:
        """끊어진 링크면 같은 이름의 오래된 백업으로 링크 대상을 덮어쓰지 않는다."""
        db = self._db(tmp_path)
        (tmp_path / "elsewhere").mkdir()
        target = tmp_path / "elsewhere" / "target.db"
        db.symlink_to(target)
        old = db.parent / "ante.db.bak.v1.0.0"
        if stale:
            old.write_text("STALE")
        for side in (f"{db}-wal", f"{db}-shm"):
            Path(side).write_text("marker")
        result, mocks = self._invoke(
            split_runner, db, ["--format", mode, "update", "-y"], create=False
        )

        assert result.exit_code == 1
        assert not target.exists()
        assert db.is_symlink()
        assert (old.read_text() == "STALE") if stale else (not old.exists())
        assert Path(f"{db}-wal").read_text() == "marker"
        assert Path(f"{db}-shm").read_text() == "marker"
        mocks["ante.db.backup.backup_db"].assert_not_called()
        if mode == "json":
            assert json.loads(result.stdout) == {
                "status": "error",
                "code": "UPDATE_ROLLBACK_FAILED",
                "message": "마이그레이션 실패. 자동 롤백 실패.",
            }
            return
        assert "롤백 완료" not in result.stdout
        assert f"{_UNDECIDABLE}{db}\n" in result.stderr
        assert "  cp " not in result.stderr
        assert "Error: UPDATE_ROLLBACK_FAILED" in result.stderr

    @pytest.mark.parametrize(
        "second",
        [True, PermissionError(13, "Permission denied", "run/ante.pid")],
        ids=["running", "unknown"],
    )
    def test_undecidable_server_running_or_unknown(
        self, split_runner: CliRunner, tmp_path: Path, second: object
    ) -> None:
        """판정할 수 없는 경로는 서버 실행 중·판정 불가에서도 새 한 줄을 낸다."""
        db = self._db(tmp_path)
        db.symlink_to(tmp_path / "elsewhere" / "target.db")
        result, mocks = self._invoke(
            split_runner, db, ["update", "-y"], server=[False, second], create=False
        )

        assert result.exit_code == 1
        rollback = mocks["ante.update.executor.rollback_update"]
        assert rollback.call_args[0][1] is None
        assert rollback.call_args.kwargs.get("created_db") is None
        assert "DB를 복원하지 않았습니다. " in result.stderr
        assert f"{_UNDECIDABLE}{db}\n" in result.stderr
        assert "  cp " not in result.stderr
        assert _DELETE_LINE.format(db=db) not in result.stderr
        assert "Error: UPDATE_ROLLBACK_FAILED" in result.stderr

    @pytest.mark.parametrize("server", [False, True], ids=["stopped", "running"])
    def test_existing_db_unchanged(
        self, split_runner: CliRunner, tmp_path: Path, server: bool
    ) -> None:
        """DB가 있었으면 지금처럼 백업에서 복원하고 DB 삭제 안내는 나오지 않는다."""
        db = self._db(tmp_path)
        db.write_text("original")
        backup = db.parent / "ante.db.bak.v1.0.0"
        backup.write_text("original")
        result, mocks = self._invoke(
            split_runner, db, ["update", "-y"], server=[False, server]
        )

        mocks["ante.db.backup.backup_db"].assert_called_once_with(db, "1.0.0")
        rollback = mocks["ante.update.executor.rollback_update"]
        assert rollback.call_args.kwargs.get("created_db") is None
        assert _DELETE_LINE.format(db=db) not in result.stderr
        assert result.exit_code == 1
        if server:
            assert rollback.call_args[0][1] is None
            assert f"  rm -f {db}-wal {db}-shm\n  cp {backup} {db}\n" in (result.stderr)
            assert db.read_text() == "migratedante.db"
        else:
            assert rollback.call_args[0][1] == backup
            assert "롤백 완료: 이전 버전(1.0.0)으로 복원됨" in result.stdout
            assert db.read_text() == "original"
            assert not Path(f"{db}-wal").exists()


_HEAD = "자동 롤백 실패. 수동 복구 필요:"
_PY = "/venv/bin/python"
_ODD_PYTHONS = ("/x/My venv/bin/python", "/x/it's/bin/python")
_ODD_DIRS = (
    "/x/My Ante",
    "/x/설정",
    "/x/it's",
    "/x/$HOME",
    "/x/`id`",
    "/x/a;b",
    "/x/a\nb",
    "~/ante",
)


def _commands(text: str) -> list[list[str]]:
    """안내의 머리말 뒤를 따옴표가 닫히는 줄 단위로 모아 명령마다 쪼갠다."""
    out: list[list[str]] = []
    pending = ""
    for line in text.split("\n")[1:]:
        pending = f"{pending}\n{line}" if pending else line
        try:
            out.append(shlex.split(pending))
        except ValueError:
            continue
        pending = ""
    assert pending == ""
    return out


class TestManualRecoveryQuotesPaths:
    """Refs #3226 — 수동 복구 안내의 경로는 붙여 넣어도 한 인자로 남는다."""

    @pytest.fixture(autouse=True)
    def _python(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "executable", _PY)

    @staticmethod
    def _paths(base: str) -> tuple[str, str, str]:
        db = f"{base}/db/ante.db"
        return db, f"{base}/db/ante.db.bak.v1.0.0", f"{base}/db/pip_freeze_v1.0.0.txt"

    @pytest.mark.parametrize("with_backup", [True, False], ids=["backup", "absent"])
    @pytest.mark.parametrize("base", _ODD_DIRS)
    def test_each_path_is_one_argument(self, base: str, with_backup: bool) -> None:
        """줄마다 쪼갠 결과가 의도한 인자 목록과 같고 전체가 셸 인용 꼴이다."""
        db, bak, snap = self._paths(base)
        text = _manual_recovery_text(
            "1.0.0",
            False,
            False,
            None,
            Path(snap),
            Path(bak) if with_backup else None,
            Path(db),
        )
        db_cmds = (
            [["rm", "-f", f"{db}-wal", f"{db}-shm"], ["cp", bak, db]]
            if with_backup
            else [["rm", "-f", db, f"{db}-wal", f"{db}-shm"]]
        )
        expected = [
            [_PY, "-m", "pip", "install", "ante==1.0.0"],
            [_PY, "-m", "pip", "install", "-r", snap],
            *db_cmds,
        ]
        assert _commands(text) == expected
        assert text == "\n".join([_HEAD, *("  " + shlex.join(cmd) for cmd in expected)])

    @pytest.mark.parametrize("python", _ODD_PYTHONS)
    def test_interpreter_is_one_argument(
        self, monkeypatch: pytest.MonkeyPatch, python: str
    ) -> None:
        """Refs #3239 — 패키지 줄 둘의 첫 인자는 인용한 인터프리터 경로 하나다."""
        monkeypatch.setattr(sys, "executable", python)
        db, bak, snap = self._paths("/x/My Ante")
        text = _manual_recovery_text(
            "1.0.0", False, False, None, Path(snap), Path(bak), Path(db)
        )
        lines = text.split("\n")
        assert [shlex.split(line) for line in lines[1:3]] == [
            [python, "-m", "pip", "install", "ante==1.0.0"],
            [python, "-m", "pip", "install", "-r", snap],
        ]
        assert lines[1] == f"  {shlex.quote(python)} -m pip install ante==1.0.0"

    def test_space_path_literal(self) -> None:
        """공백이 든 경로는 작은따옴표로 감싼 꼴로 나온다."""
        db, bak, snap = self._paths("/x/My Ante")
        text = _manual_recovery_text(
            "1.0.0", False, False, None, Path(snap), Path(bak), Path(db)
        )
        assert text == (
            "자동 롤백 실패. 수동 복구 필요:\n"
            f"  {_PY} -m pip install ante==1.0.0\n"
            f"  {_PY} -m pip install -r '/x/My Ante/db/pip_freeze_v1.0.0.txt'\n"
            "  rm -f '/x/My Ante/db/ante.db-wal' '/x/My Ante/db/ante.db-shm'\n"
            "  cp '/x/My Ante/db/ante.db.bak.v1.0.0' '/x/My Ante/db/ante.db'"
        )

    def test_single_quote_path_literal(self) -> None:
        """작은따옴표가 든 경로는 따옴표를 끊고 잇는 꼴로 나온다."""
        db, _bak, _snap = self._paths("/x/it's")
        text = _manual_recovery_text("1.0.0", False, False, None, None, None, Path(db))
        assert text == (
            "자동 롤백 실패. 수동 복구 필요:\n"
            f"  {_PY} -m pip install ante==1.0.0\n"
            "  rm -f '/x/it'\"'\"'s/db/ante.db' '/x/it'\"'\"'s/db/ante.db-wal'"
            " '/x/it'\"'\"'s/db/ante.db-shm'"
        )

    def test_undecidable_line_replaces_db_commands(self) -> None:
        """판정할 수 없으면 DB 명령 줄 대신 인용 없는 문장 한 줄을 낸다."""
        db, _bak, _snap = self._paths("/x/My Ante")
        text = _manual_recovery_text(
            "1.0.0", False, False, None, None, None, Path(db), undecidable=True
        )
        assert text == (
            "자동 롤백 실패. 수동 복구 필요:\n"
            f"  {_PY} -m pip install ante==1.0.0\n"
            "DB 경로를 판정할 수 없어 DB를 복원하지 않았습니다: /x/My Ante/db/ante.db"
        )

    def test_plain_ascii_path_unchanged(self) -> None:
        """공백 없는 ASCII 경로의 안내는 인용 전과 글자 그대로 같다."""
        db, bak, snap = self._paths("/home/u/.config/ante")
        text = _manual_recovery_text(
            "1.0.0", False, False, None, Path(snap), Path(bak), Path(db)
        )
        assert text == (
            "자동 롤백 실패. 수동 복구 필요:\n"
            f"  {_PY} -m pip install ante==1.0.0\n"
            f"  {_PY} -m pip install -r /home/u/.config/ante/db/pip_freeze_v1.0.0.txt\n"
            "  rm -f /home/u/.config/ante/db/ante.db-wal"
            " /home/u/.config/ante/db/ante.db-shm\n"
            "  cp /home/u/.config/ante/db/ante.db.bak.v1.0.0"
            " /home/u/.config/ante/db/ante.db"
        )


class TestUpdateGuidanceQuotesPaths:
    """Refs #3226 — ``ante update``의 텍스트 안내는 공백·따옴표 경로를 인용한다."""

    @pytest.fixture(autouse=True)
    def _python(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "executable", _PY)

    @pytest.fixture()
    def split_runner(self, runner: CliRunner) -> CliRunner:
        runner.mix_stderr = False
        return runner

    def _invoke(
        self, runner: CliRunner, base: Path, args: list[str], *, copy_fails: bool
    ) -> tuple[Result, Path, Path, Path]:
        db = base / "db" / "ante.db"
        db.parent.mkdir(parents=True)
        db.write_text("migrated")
        backup = db.parent / "ante.db.bak.v1.0.0"
        backup.write_text("backup-data")
        snap = db.parent / "pip_freeze_v1.0.0.txt"
        patches = [
            patch(
                "ante.update.executor.subprocess.run",
                MagicMock(return_value=MagicMock(returncode=0)),
            ),
            patch("subprocess.Popen", MagicMock()),
            patch("os.kill", MagicMock()),
            patch("ante.cli.commands.update.check_server_running", return_value=False),
            patch("ante.update.checker.get_current_version", return_value="1.0.0"),
            patch("ante.update.checker.get_latest_version", return_value="2.0.0"),
            patch("ante.update.executor.pip_upgrade", return_value=True),
            patch(
                "ante.update.executor.run_post_update_migrations", return_value=False
            ),
            patch("ante.db.backup.backup_db"),
            patch("ante.cli.commands.update.check_disk_space", return_value=(True, "")),
            patch("ante.update.executor.snapshot_dependencies", return_value=snap),
            patch("ante.cli.main.get_data_path", return_value=str(base / "data")),
            patch("ante.cli.main.get_db_path", return_value=str(db)),
        ]
        if copy_fails:
            patches.append(
                patch(
                    "ante.update.executor.shutil.copy2",
                    side_effect=PermissionError("denied"),
                )
            )
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            result = runner.invoke(cli, args)
        return result, db, backup, snap

    @pytest.mark.parametrize("name", ["My Ante", "설정 디렉터리", "it's ante"])
    def test_rollback_failed_lines(
        self, split_runner: CliRunner, tmp_path: Path, name: str
    ) -> None:
        """롤백 실패의 pip·rm·cp 줄은 경로마다 한 인자로 쪼개진다."""
        result, db, backup, snap = self._invoke(
            split_runner, tmp_path / name, ["update", "-y"], copy_fails=True
        )

        assert result.exit_code == 1
        guide = result.stderr[result.stderr.index(_HEAD) :].split("\nError:")[0]
        assert _commands(guide.rstrip("\n")) == [
            [_PY, "-m", "pip", "install", "ante==1.0.0"],
            [_PY, "-m", "pip", "install", "-r", str(snap)],
            ["rm", "-f", f"{db}-wal", f"{db}-shm"],
            ["cp", str(backup), str(db)],
        ]

    @pytest.mark.parametrize("name", ["My Ante", "설정 디렉터리", "it's ante"])
    def test_rollback_succeeded_line(
        self, split_runner: CliRunner, tmp_path: Path, name: str
    ) -> None:
        """롤백 성공의 의존성 복원 줄은 스냅샷 경로를 한 인자로 준다."""
        result, _db, _backup, snap = self._invoke(
            split_runner, tmp_path / name, ["update", "-y"], copy_fails=False
        )

        assert result.exit_code == 1
        prefix = "의존성 복원: "
        lines = [ln for ln in result.stdout.splitlines() if ln.startswith(prefix)]
        assert len(lines) == 1
        assert shlex.split(lines[0][len(prefix) :]) == [
            _PY,
            "-m",
            "pip",
            "install",
            "-r",
            str(snap),
        ]

    @pytest.mark.parametrize("python", _ODD_PYTHONS)
    def test_interpreter_is_one_argument(
        self,
        split_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        python: str,
    ) -> None:
        """Refs #3239 — CLI 안내 세 줄의 첫 인자는 인용한 인터프리터 경로 하나다."""
        monkeypatch.setattr(sys, "executable", python)
        failed, _db, _backup, snap = self._invoke(
            split_runner, tmp_path / "failed", ["update", "-y"], copy_fails=True
        )
        done, _db, _backup, done_snap = self._invoke(
            split_runner, tmp_path / "done", ["update", "-y"], copy_fails=False
        )

        guide = failed.stderr[failed.stderr.index(_HEAD) :].split("\nError:")[0]
        assert _commands(guide.rstrip("\n"))[:2] == [
            [python, "-m", "pip", "install", "ante==1.0.0"],
            [python, "-m", "pip", "install", "-r", str(snap)],
        ]
        prefix = "의존성 복원: "
        lines = [ln for ln in done.stdout.splitlines() if ln.startswith(prefix)]
        assert [shlex.split(ln[len(prefix) :]) for ln in lines] == [
            [python, "-m", "pip", "install", "-r", str(done_snap)]
        ]

    @pytest.mark.parametrize("copy_fails", [True, False])
    def test_json_envelope_has_no_path(
        self, split_runner: CliRunner, tmp_path: Path, copy_fails: bool
    ) -> None:
        """JSON 봉투는 경로 없이 같은 코드로 끝난다."""
        result, _db, _backup, _snap = self._invoke(
            split_runner,
            tmp_path / "My Ante",
            ["--format", "json", "update", "-y"],
            copy_fails=copy_fails,
        )

        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["code"] == (
            "UPDATE_ROLLBACK_FAILED" if copy_fails else "UPDATE_MIGRATION_FAILED"
        )
        assert "My Ante" not in result.stdout + result.stderr
