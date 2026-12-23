"""설치된 ``ante``로 e2e를 도는 이음매 (#3785). 서버와 신호 없이 돈다."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.e2e import harness
from tests.e2e.harness import DaemonHarness, HarnessError

DAEMON_PID = 4242


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[DaemonHarness]:
    """임시 루트만 만든 하네스. ``cleanup``은 신호를 다루므로 부르지 않는다."""
    monkeypatch.delenv("ANTE_E2E_INSTALLED_BIN", raising=False)
    monkeypatch.delenv(harness.RECORD_DIR_ENV, raising=False)
    made = DaemonHarness.create()
    try:
        yield made
    finally:
        made._close_log()
        shutil.rmtree(made.root)


class TestWithoutTheVariable:
    """변수가 없으면 명령줄과 환경이 이음매를 넣기 전과 글자까지 같다."""

    def test_argv(self, env: DaemonHarness) -> None:
        assert env.cli_argv("bot", "list") == [
            sys.executable,
            "-m",
            "ante",
            "--format",
            "json",
            "bot",
            "list",
        ]

    def test_env(self, env: DaemonHarness) -> None:
        expected = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": f"{env.root}/home",
            "ANTE_CONFIG_DIR": f"{env.root}/config",
            "ANTE_TOKEN_FILE": f"{env.root}/no-token",
            "PYTHONPATH": f"{harness.ante_src_dir()}{os.pathsep}{harness.NETGUARD_DIR}",
            "PYTHONDONTWRITEBYTECODE": "1",
            "LC_ALL": "C.UTF-8",
            "PYTHONIOENCODING": "utf-8",
            "ANTE_E2E_NETGUARD_LOG": f"{env.root}/net-attempts.jsonl",
            "ANTE_E2E_NETGUARD_MARKER": f"{env.root}/netguard-pids",
        }
        assert env.env() == expected

        env.allow_mock_live = True
        env.cancel_gate = True
        env.token = "t"
        assert env.env() == expected | {
            "ANTE_E2E_ALLOW_MOCK_LIVE": "1",
            "ANTE_E2E_MOCK_LIVE_MARKER": f"{env.root}/mock-live-pids",
            "ANTE_E2E_CANCEL_GATE_DIR": f"{env.root}/cancel-gate",
            "ANTE_E2E_CANCEL_GATE_MARKER": f"{env.root}/cancel-gate-pids",
            "ANTE_MEMBER_TOKEN": "t",
        }


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``bin/ante``가 있는 가짜 설치 환경. 변수가 그 ``bin``을 가리킨다."""
    root = tmp_path / "wheel-env"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "ante").touch()
    monkeypatch.setenv(harness.INSTALLED_BIN_ENV, str(root / "bin"))
    return root


class TestWithTheVariable:
    def test_argv_is_the_installed_entry_point(
        self, env: DaemonHarness, installed: Path
    ) -> None:
        assert env.cli_argv("bot", "list") == [
            str(installed / "bin" / "ante"),
            "--format",
            "json",
            "bot",
            "list",
        ]

    def test_env_differs_only_in_the_path_and_the_origin_log(
        self, env: DaemonHarness, installed: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with_variable = env.env()
        monkeypatch.delenv(harness.INSTALLED_BIN_ENV)
        assert with_variable == env.env() | {
            "PYTHONPATH": str(harness.NETGUARD_DIR),
            harness.ORIGIN_LOG_ENV: f"{env.root}/ante-origins.jsonl",
        }

    def test_a_relative_directory_is_made_absolute(
        self, env: DaemonHarness, installed: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(installed.parent)
        monkeypatch.setenv(harness.INSTALLED_BIN_ENV, "wheel-env/bin")
        assert Path(env.cli_argv()[0]).is_absolute()
        assert Path(env.cli_argv()[0]).samefile(installed / "bin" / "ante")

    @pytest.mark.parametrize("value", ["", "missing", "without-ante"])
    def test_an_empty_value_or_a_missing_entry_point_stops(
        self,
        env: DaemonHarness,
        installed: Path,
        monkeypatch: pytest.MonkeyPatch,
        value: str,
    ) -> None:
        """현재 디렉터리에 ``ante``가 있어도 빈 값은 그것으로 풀리지 않는다."""
        monkeypatch.chdir(installed / "bin")
        Path("without-ante").mkdir()
        monkeypatch.setenv(harness.INSTALLED_BIN_ENV, value)
        with pytest.raises(HarnessError, match=harness.INSTALLED_BIN_ENV):
            env.cli_argv("bot", "list")
        with pytest.raises(HarnessError, match=harness.INSTALLED_BIN_ENV):
            env.env()


class _FakeDaemon:
    """프로세스 없이 준비 파일만 만드는 데몬의 대역."""

    def __init__(self, env: DaemonHarness) -> None:
        env.socket_path.parent.mkdir(exist_ok=True)
        env.socket_path.touch()
        env.pid_path.write_text(str(DAEMON_PID), encoding="utf-8")

    def poll(self) -> None:
        return None


Write = Callable[[int, Path | None], None]


class TestOriginCheck:
    """``start``는 하위 프로세스가 적은 ``ante``의 자리를 설치된 환경과 견준다."""

    @pytest.fixture
    def spawned(
        self, env: DaemonHarness, monkeypatch: pytest.MonkeyPatch
    ) -> list[list[str]]:
        """띄운 데몬의 명령줄. 하위 프로세스를 띄우는 자리는 모두 대역이다."""
        calls: list[list[str]] = []

        def _popen(argv: list[str], **kwargs: Any) -> _FakeDaemon:
            calls.append(argv)
            return _FakeDaemon(env)

        fake = SimpleNamespace(
            Popen=_popen, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT
        )
        monkeypatch.setattr(harness, "subprocess", fake)
        monkeypatch.setattr(env, "cli", lambda *args, **kwargs: {})
        env.token = "t"
        return calls

    @pytest.fixture
    def write(self, env: DaemonHarness) -> Write:
        def _write(pid: int, origin: Path | None) -> None:
            entry = {"pid": pid, "origin": None if origin is None else str(origin)}
            with open(env.origin_log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")

        return _write

    @pytest.fixture
    def inside(self, installed: Path) -> Path:
        return installed / "lib" / "site-packages" / "ante" / "__init__.py"

    def test_installed_origins_pass(
        self,
        env: DaemonHarness,
        spawned: list[list[str]],
        write: Write,
        inside: Path,
        installed: Path,
    ) -> None:
        write(1, inside)
        write(DAEMON_PID, inside)
        env.start()
        assert spawned == [
            [str(installed / "bin" / "ante"), "--format", "json", "system", "start"]
        ]

    def test_no_line_before_the_daemon_stops_without_spawning(
        self, env: DaemonHarness, spawned: list[list[str]], installed: Path
    ) -> None:
        with pytest.raises(HarnessError, match="적힌 줄이 없다"):
            env.start()
        assert spawned == []

    @pytest.mark.parametrize("origin", [harness.REPO_ROOT / "src/ante", None])
    def test_an_origin_outside_stops_without_spawning(
        self,
        env: DaemonHarness,
        spawned: list[list[str]],
        write: Write,
        inside: Path,
        origin: Path | None,
    ) -> None:
        write(1, inside)
        write(2, origin)
        with pytest.raises(HarnessError, match="설치된 환경의 밖"):
            env.start()
        assert spawned == []

    def test_a_neighbour_with_the_same_prefix_is_outside(
        self,
        env: DaemonHarness,
        spawned: list[list[str]],
        write: Write,
        installed: Path,
    ) -> None:
        write(1, Path(f"{installed}2") / "lib" / "ante" / "__init__.py")
        with pytest.raises(HarnessError, match="설치된 환경의 밖"):
            env.start()
        assert spawned == []

    def test_a_link_to_the_repository_is_outside(
        self,
        env: DaemonHarness,
        spawned: list[list[str]],
        write: Write,
        installed: Path,
    ) -> None:
        link = installed / "ante"
        link.symlink_to(harness.REPO_ROOT / "src" / "ante", target_is_directory=True)
        write(1, link / "__init__.py")
        with pytest.raises(HarnessError, match="설치된 환경의 밖"):
            env.start()
        assert spawned == []

    def test_an_environment_behind_a_link_passes(
        self,
        env: DaemonHarness,
        spawned: list[list[str]],
        write: Write,
        inside: Path,
        installed: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        link = installed.parent / "link"
        link.symlink_to(installed, target_is_directory=True)
        monkeypatch.setenv(harness.INSTALLED_BIN_ENV, str(link / "bin"))
        write(DAEMON_PID, inside)
        env.start()
        assert len(spawned) == 1

    @pytest.mark.parametrize("line", ['{"pid": 2, "ori', '{"pid": 2}', "[]"])
    def test_a_broken_line_stops_and_is_shown(
        self,
        env: DaemonHarness,
        spawned: list[list[str]],
        write: Write,
        inside: Path,
        line: str,
    ) -> None:
        write(1, inside)
        with open(env.origin_log_path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        with pytest.raises(HarnessError, match="2번째 줄이 깨졌다") as caught:
            env.start()
        assert repr(line) in str(caught.value)
        assert spawned == []

    def test_no_line_of_the_daemon_fails(
        self, env: DaemonHarness, spawned: list[list[str]], write: Write, inside: Path
    ) -> None:
        write(1, inside)
        with pytest.raises(HarnessError, match=f"데몬.*{DAEMON_PID}"):
            env.start()
        assert len(spawned) == 1

    def test_a_daemon_from_the_repository_fails(
        self,
        env: DaemonHarness,
        spawned: list[list[str]],
        write: Write,
        inside: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """앞의 확인을 지난 뒤 데몬의 줄만 저장소의 ``src``를 가리킨다."""
        write(1, inside)
        repo = harness.REPO_ROOT / "src/ante/__init__.py"
        monkeypatch.setattr(env, "cli", lambda *args, **kwargs: write(DAEMON_PID, repo))
        with pytest.raises(HarnessError, match="설치된 환경의 밖"):
            env.start()
        assert len(spawned) == 1

    def test_without_the_variable_nothing_is_checked(
        self, env: DaemonHarness, spawned: list[list[str]]
    ) -> None:
        env.start()
        assert spawned == [env.cli_argv("system", "start")]


class TestGuardWritesTheOrigin:
    """``sitecustomize.py``가 뜰 때 pid와 ``ante``가 풀리는 자리를 적는다."""

    def _probe(self, env: DaemonHarness, package: Path) -> int:
        (package / "ante").mkdir(parents=True)
        (package / "ante" / "__init__.py").write_text("raise RuntimeError\n")
        child = env.env()
        child["PYTHONPATH"] = os.pathsep.join([str(package), child["PYTHONPATH"]])
        proc = subprocess.run(
            [sys.executable, "-c", "import os; print(os.getpid())"],
            env=child,
            cwd=env.work_dir,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        assert proc.stderr == ""
        pid = int(proc.stdout)
        assert env.guarded_pids() == {pid}
        return pid

    def test_with_the_variable(
        self, env: DaemonHarness, installed: Path, tmp_path: Path
    ) -> None:
        package = tmp_path / "package"
        pid = self._probe(env, package)
        lines = env.origin_log_path.read_text(encoding="utf-8").splitlines()
        assert [json.loads(line) for line in lines] == [
            {"pid": pid, "origin": str(package / "ante" / "__init__.py")}
        ]

    def test_without_the_variable(self, env: DaemonHarness, tmp_path: Path) -> None:
        self._probe(env, tmp_path / "package")
        assert not env.origin_log_path.exists()
