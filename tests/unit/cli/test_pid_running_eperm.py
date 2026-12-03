"""서버 실행 판정이 PID 신호 확인의 권한 오류를 「실행 중」으로 보는지 검증한다.

``os.kill`` 은 모두 모의다. 어떤 프로세스에도 실제 신호를 보내지 않는다.
"""

from __future__ import annotations

import errno
import json
import signal
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from ante.cli.main import cli
from ante.member.models import Member, MemberRole, MemberType

_PID = 2_147_483_646

_MASTER = Member(
    member_id="eperm-test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="EPERM Test Master",
    status="active",
    scopes=[],
)


def _eperm(pid: int, sig: int) -> None:
    raise PermissionError(errno.EPERM, "Operation not permitted")


def _esrch(pid: int, sig: int) -> None:
    raise ProcessLookupError(errno.ESRCH, "No such process")


def _alive(pid: int, sig: int) -> None:
    return None


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """PID 파일과 소켓 파일이 있는 임시 설정 디렉터리."""
    root = tmp_path / "ante-config"
    run = root / "run"
    run.mkdir(parents=True)
    (run / "ante.pid").write_text(str(_PID))
    (run / "ante.sock").write_text("")
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(root))
    monkeypatch.setenv("HOME", str(tmp_path))
    return root


@pytest.fixture
def runner() -> CliRunner:
    """인증을 우회하는 CliRunner."""
    r = CliRunner()
    original_invoke = r.invoke

    def _invoke(cli_cmd, args=None, **kwargs):  # noqa: ANN001, ANN202
        def _set_member(ctx):  # noqa: ANN001, ANN202
            ctx.obj = ctx.obj or {}
            ctx.obj["member"] = _MASTER

        with patch("ante.cli.main.authenticate_member", side_effect=_set_member):
            return original_invoke(cli_cmd, args, **kwargs)

    r.invoke = _invoke  # type: ignore[method-assign]
    return r


def _judge_update() -> bool:
    from ante.cli.commands.update import check_server_running

    return check_server_running()


def _judge_system() -> bool:
    from ante.cli.commands.system import _is_process_alive
    from ante.cli.main import get_config_dir
    from ante.config import Config
    from ante.main import read_pid_file

    pid = read_pid_file(Config.load(config_dir=get_config_dir()))
    return pid is not None and _is_process_alive(pid)


def _judge_cold_path() -> bool:
    from ante.cli.cold_path import is_active_runtime

    return is_active_runtime()


_JUDGES: dict[str, Callable[[], bool]] = {
    "update.check_server_running": _judge_update,
    "system._is_process_alive": _judge_system,
    "cold_path.is_active_runtime": _judge_cold_path,
}


@pytest.mark.parametrize("judge", sorted(_JUDGES))
class TestJudgements:
    """판정 셋 × 신호 확인 결과·PID 파일 상태."""

    def test_permission_error_means_running(self, config_dir: Path, judge: str) -> None:
        with patch("os.kill", side_effect=_eperm) as kill:
            assert _JUDGES[judge]() is True
        kill.assert_called_with(_PID, 0)

    def test_process_lookup_error_means_stopped(
        self, config_dir: Path, judge: str
    ) -> None:
        with patch("os.kill", side_effect=_esrch) as kill:
            assert _JUDGES[judge]() is False
        kill.assert_called_with(_PID, 0)

    def test_signal_success_means_running(self, config_dir: Path, judge: str) -> None:
        with patch("os.kill", side_effect=_alive) as kill:
            assert _JUDGES[judge]() is True
        kill.assert_called_with(_PID, 0)

    def test_missing_pid_file_means_stopped(self, config_dir: Path, judge: str) -> None:
        (config_dir / "run" / "ante.pid").unlink()
        with patch("os.kill", side_effect=_eperm) as kill:
            assert _JUDGES[judge]() is False
        kill.assert_not_called()

    def test_broken_pid_file_means_stopped(self, config_dir: Path, judge: str) -> None:
        (config_dir / "run" / "ante.pid").write_text("not-a-pid")
        with patch("os.kill", side_effect=_eperm) as kill:
            assert _JUDGES[judge]() is False
        kill.assert_not_called()


class TestSharedJudgement:
    """공통 판정 함수와 모의 신호 함수의 연결."""

    @pytest.mark.parametrize(
        ("kill", "expected"),
        [(_eperm, True), (_esrch, False), (_alive, True)],
    )
    def test_is_pid_running(self, kill: Callable[[int, int], None], expected: bool):
        from ante.cli.cold_path import is_pid_running

        with patch("os.kill", side_effect=kill):
            assert is_pid_running(_PID) is expected

    def test_system_module_kill_patch_reaches_judgement(self) -> None:
        from ante.cli.commands.system import _is_process_alive

        with patch("ante.cli.commands.system.os.kill", side_effect=_eperm) as kill:
            assert _is_process_alive(_PID) is True
        kill.assert_called_once_with(_PID, 0)


class TestCommandsUnderPermissionError:
    """권한 오류일 때 각 명령이 실행 중인 서버를 건드리지 않는다."""

    def test_system_start_refuses_and_does_not_spawn(
        self, config_dir: Path, runner: CliRunner
    ) -> None:
        with (
            patch("os.kill", side_effect=_eperm),
            patch("ante.cli.commands.system.subprocess.run") as run,
        ):
            result = runner.invoke(cli, ["--format", "json", "system", "start"])

        assert result.exit_code == 1
        assert json.loads(result.output)["code"] == "ALREADY_RUNNING"
        run.assert_not_called()

    def test_system_stop_keeps_pid_file(
        self, config_dir: Path, runner: CliRunner
    ) -> None:
        with patch("os.kill", side_effect=_eperm) as kill:
            result = runner.invoke(cli, ["--format", "json", "system", "stop"])

        assert result.exit_code == 1
        assert json.loads(result.output)["code"] == "EXECUTION_ERROR"
        assert (config_dir / "run" / "ante.pid").read_text() == str(_PID)
        assert kill.call_args_list[-1].args == (_PID, signal.SIGTERM)

    def test_update_refuses_when_server_running_under_eperm(
        self, config_dir: Path, runner: CliRunner
    ) -> None:
        with (
            patch("os.kill", side_effect=_eperm),
            patch("ante.update.checker.get_current_version", return_value="1.0.0"),
            patch(
                "ante.update.checker.get_latest_version", return_value="2.0.0"
            ) as latest,
            patch(
                "ante.cli.commands.update.check_disk_space", return_value=(True, "")
            ) as disk,
            patch("ante.db.backup.backup_db") as backup,
            patch(
                "ante.update.executor.snapshot_dependencies", return_value=None
            ) as snapshot,
            patch("ante.update.executor.pip_upgrade") as pip_upgrade,
            patch(
                "ante.update.executor.run_post_update_migrations", return_value=True
            ) as migrate,
            patch("ante.update.executor.rollback_update", return_value=True) as rb,
        ):
            result = runner.invoke(cli, ["--format", "json", "update", "--yes"])

        for mock in (latest, disk, backup, snapshot, pip_upgrade, migrate, rb):
            mock.assert_not_called()
        assert result.exit_code == 1
        assert json.loads(result.output)["code"] == "UPDATE_SERVER_RUNNING"
        pip_upgrade.assert_not_called()

    def test_update_rollback_does_not_restore_db(
        self, config_dir: Path, runner: CliRunner
    ) -> None:
        stopped_then_eperm = [
            ProcessLookupError(errno.ESRCH, "No such process"),
            PermissionError(errno.EPERM, "Operation not permitted"),
        ]
        with (
            patch("os.kill", side_effect=stopped_then_eperm),
            patch("ante.update.checker.get_current_version", return_value="1.0.0"),
            patch("ante.update.checker.get_latest_version", return_value="2.0.0"),
            patch("ante.update.executor.pip_upgrade", return_value=True),
            patch(
                "ante.update.executor.run_post_update_migrations", return_value=False
            ),
            patch("ante.update.executor.rollback_update", return_value=True) as rb,
            patch("ante.update.executor.snapshot_dependencies", return_value=None),
            patch("ante.cli.commands.update.check_disk_space", return_value=(True, "")),
            patch("ante.cli.main.get_data_path", return_value="data/"),
            patch(
                "ante.cli.main.get_db_path",
                return_value=str(config_dir / "db" / "ante.db"),
            ),
        ):
            result = runner.invoke(cli, ["update", "--yes"])

        assert result.exit_code == 1
        rb.assert_called_once()
        assert rb.call_args[0][1] is None
        assert rb.call_args.kwargs.get("created_db") is None
        assert "DB를 복원하지 않았습니다" in result.output

    @pytest.mark.parametrize(
        ("kill_effects", "pid_effects", "expected"),
        [
            (
                [
                    ProcessLookupError(errno.ESRCH, "No such process"),
                    OverflowError("Python int too large to convert to C long"),
                ],
                None,
                "OverflowError: Python int too large to convert to C long",
            ),
            (
                [ProcessLookupError(errno.ESRCH, "No such process")],
                [_PID, IsADirectoryError(errno.EISDIR, "Is a directory")],
                "IsADirectoryError: [Errno 21] Is a directory",
            ),
        ],
        ids=["kill_overflow", "pid_file_is_directory"],
    )
    def test_update_rollback_unknown_state_does_not_restore_db(
        self,
        config_dir: Path,
        runner: CliRunner,
        kill_effects: list[BaseException],
        pid_effects: list[object] | None,
        expected: str,
    ) -> None:
        """Refs #3195 — 실제 판정 경로의 예외도 실행 중으로 보고 롤백한다."""
        kill = MagicMock(side_effect=kill_effects)
        guards = {"subprocess.run": MagicMock(), "subprocess.Popen": MagicMock()}
        with ExitStack() as stack:
            for target, guard in guards.items():
                stack.enter_context(patch(target, guard))
            stack.enter_context(patch("os.kill", kill))
            if pid_effects is not None:
                stack.enter_context(
                    patch("ante.main.read_pid_file", side_effect=pid_effects)
                )
            for target, value in {
                "ante.update.checker.get_current_version": "1.0.0",
                "ante.update.checker.get_latest_version": "2.0.0",
                "ante.update.executor.pip_upgrade": True,
                "ante.update.executor.run_post_update_migrations": False,
                "ante.update.executor.snapshot_dependencies": None,
                "ante.cli.commands.update.check_disk_space": (True, ""),
                "ante.cli.main.get_data_path": "data/",
                "ante.cli.main.get_db_path": str(config_dir / "db" / "ante.db"),
            }.items():
                stack.enter_context(patch(target, return_value=value))
            rb = stack.enter_context(
                patch("ante.update.executor.rollback_update", return_value=True)
            )
            result = runner.invoke(cli, ["update", "--yes"])

        for target, guard in guards.items():
            assert not guard.called, f"{target} called"
        assert kill.call_count == len(kill_effects)
        assert all(c.args[1] == 0 for c in kill.call_args_list)
        assert result.exit_code == 1
        rb.assert_called_once()
        assert rb.call_args[0][1] is None
        assert rb.call_args.kwargs.get("created_db") is None
        assert f"서버 실행 여부를 확인할 수 없어({expected}" in result.output
        assert "EXECUTION_ERROR" not in result.output

    def test_bot_remove_delegates_to_ipc(
        self, config_dir: Path, runner: CliRunner
    ) -> None:
        client = AsyncMock()
        client.send.return_value = {
            "id": "req-1",
            "status": "ok",
            "result": {"bot_id": "bot-abc", "removed": True},
        }
        with (
            patch("os.kill", side_effect=_eperm),
            patch(
                "ante.cli.commands.ipc_helpers.IPCClient", return_value=client
            ) as ipc_cls,
            patch(
                "ante.cli.commands.bot._run_bot_remove_cold_path",
                new=AsyncMock(return_value={"removed": True, "cold_path": True}),
            ) as cold,
        ):
            result = runner.invoke(cli, ["bot", "remove", "bot-abc", "--yes"])

        assert result.exit_code == 0, result.output
        cold.assert_not_called()
        ipc_cls.assert_called_once()
        assert client.send.call_args[0][0] == "bot.remove"
