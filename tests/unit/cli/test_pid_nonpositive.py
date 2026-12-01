"""PID 파일의 값이 0·음수이면 깨진 PID 파일과 같이 다루는지 검증한다.

``os.kill`` 은 모두 호출을 기록하는 모의다. 신호 0을 포함해 실제 신호를 보내지 않는다.
"""

from __future__ import annotations

import json
import signal
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from ante.cli.main import cli
from ante.member.models import Member, MemberRole, MemberType

_PID = 2_147_483_646

_NONPOSITIVE = ["0", "-0", "-1", "-12345"]

_MASTER = Member(
    member_id="nonpositive-test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Nonpositive PID Test Master",
    status="active",
    scopes=[],
)


class _Recorder:
    """호출을 기록하고 신호 확인을 성공으로 흉내 내는 모의 신호 함수."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, int]] = []

    def __call__(self, pid: int, sig: int) -> None:
        self.calls.append((pid, sig))


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """소켓 파일이 있는 임시 설정 디렉터리(PID 파일은 테스트가 쓴다)."""
    root = tmp_path / "ante-config"
    run = root / "run"
    run.mkdir(parents=True)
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


def _write_pid(config_dir: Path, text: str) -> Path:
    path = config_dir / "run" / "ante.pid"
    path.write_text(text)
    return path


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


class TestSharedJudgement:
    """공통 판정 함수는 0·음수에서 신호 함수를 부르지 않고 「멈춤」이다."""

    @pytest.mark.parametrize("pid", [0, -1, -12345])
    def test_injected_kill_not_called(self, pid: int) -> None:
        from ante.cli.cold_path import is_pid_running

        rec = _Recorder()
        with patch("os.kill", side_effect=_Recorder()) as os_kill:
            assert is_pid_running(pid, kill=rec) is False
        assert rec.calls == []
        os_kill.assert_not_called()

    @pytest.mark.parametrize("pid", [0, -1, -12345])
    def test_default_kill_not_called(self, pid: int) -> None:
        from ante.cli.cold_path import is_pid_running

        rec = _Recorder()
        with patch("os.kill", side_effect=rec):
            assert is_pid_running(pid) is False
        assert rec.calls == []

    def test_positive_pid_still_signals(self) -> None:
        from ante.cli.cold_path import is_pid_running

        rec = _Recorder()
        assert is_pid_running(_PID, kill=rec) is True
        assert rec.calls == [(_PID, 0)]


@pytest.mark.parametrize("judge", sorted(_JUDGES))
@pytest.mark.parametrize("text", _NONPOSITIVE)
def test_judgements_see_stopped(config_dir: Path, judge: str, text: str) -> None:
    _write_pid(config_dir, text)
    rec = _Recorder()
    with patch("os.kill", side_effect=rec):
        assert _JUDGES[judge]() is False
    assert rec.calls == []


class TestSystemStop:
    """서버 정지는 0·음수의 PID 파일에 어떤 신호도 보내지 않는다."""

    @pytest.mark.parametrize("text", _NONPOSITIVE)
    def test_no_signal_and_pid_not_found(
        self, config_dir: Path, runner: CliRunner, text: str
    ) -> None:
        pid_file = _write_pid(config_dir, text)
        rec = _Recorder()
        with patch("os.kill", side_effect=rec):
            result = runner.invoke(cli, ["--format", "json", "system", "stop"])

        assert rec.calls == []
        assert result.exit_code == 1
        assert json.loads(result.output)["code"] == "PID_NOT_FOUND"
        assert pid_file.read_text() == text

    def test_positive_pid_unchanged(self, config_dir: Path, runner: CliRunner) -> None:
        _write_pid(config_dir, str(_PID))
        rec = _Recorder()
        with patch("os.kill", side_effect=rec):
            result = runner.invoke(cli, ["--format", "json", "system", "stop"])

        assert result.exit_code == 0, result.output
        assert rec.calls == [(_PID, 0), (_PID, signal.SIGTERM)]


class TestSystemStart:
    """서버 시작은 0·음수의 PID 파일을 「멈춤」으로 보고 새로 띄운다."""

    @pytest.mark.parametrize("text", _NONPOSITIVE)
    def test_spawns(self, config_dir: Path, runner: CliRunner, text: str) -> None:
        _write_pid(config_dir, text)
        rec = _Recorder()
        proc = MagicMock(returncode=0)
        with (
            patch("os.kill", side_effect=rec),
            patch("ante.cli.commands.system.subprocess.run", return_value=proc) as run,
        ):
            result = runner.invoke(cli, ["--format", "json", "system", "start"])

        assert rec.calls == []
        assert result.exit_code == 0, result.output
        run.assert_called_once()
