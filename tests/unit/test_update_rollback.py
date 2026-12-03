"""마이그레이션 실패 시 자동 롤백 단위 테스트."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import sqlite3
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner, Result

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
