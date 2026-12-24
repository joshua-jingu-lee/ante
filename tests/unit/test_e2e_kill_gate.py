"""강제 종료의 주입과 그 틀 (#3792). 서버와 신호 없이 돈다."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from tests.e2e import harness
from tests.e2e.harness import DaemonHarness, is_ready

OLD_PID, NEW_PID = 910001, 910002


@pytest.mark.parametrize(
    ("before", "now", "starting", "sock", "ready"),
    [
        (None, "2", False, True, True),
        ("1", "2", False, True, True),
        ("", "2", False, True, True),
        ("1", "1", False, True, False),
        (None, "", False, True, False),
        ("1", "", False, True, False),
        ("1", None, False, True, False),
        (None, None, False, True, False),
        ("1", "2", True, True, False),
        ("1", "2", False, False, False),
    ],
    ids=[
        "first-boot",
        "after-a-kill",
        "empty-before",
        "still-the-dead-pid",
        "first-boot-empty",
        "after-a-kill-empty",
        "after-a-kill-gone",
        "no-pid-file",
        "starting",
        "no-socket",
    ],
)
def test_is_ready(
    before: str | None, now: str | None, starting: bool, sock: bool, ready: bool
) -> None:
    assert is_ready(before, now, starting=starting, sock=sock) is ready


class _FakeDaemon:
    """프로세스 없는 데몬의 대역. ``poll``마다 대본의 한 걸음을 밟는다."""

    def __init__(self, *steps: Callable[[], int | None]) -> None:
        self.steps = list(steps)
        self.returncode: int | None = None
        self.kwargs: dict[str, Any] = {}

    def poll(self) -> int | None:
        if self.returncode is None and self.steps:
            self.returncode = self.steps.pop(0)()
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        while self.steps and self.poll() is None:
            pass
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fake", timeout or 0)
        return self.returncode


Play = Callable[..., _FakeDaemon]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[DaemonHarness]:
    """임시 루트만 만든 하네스. ``cleanup``은 신호를 다루므로 부르지 않는다."""
    monkeypatch.delenv(harness.INSTALLED_BIN_ENV, raising=False)
    monkeypatch.delenv(harness.RECORD_DIR_ENV, raising=False)
    made = DaemonHarness.create()
    made.token = "t"
    made.socket_path.parent.mkdir()
    monkeypatch.setattr(made, "cli", lambda *args, **kwargs: {})
    try:
        yield made
    finally:
        made._close_log()
        shutil.rmtree(made.root)


@pytest.fixture
def play(env: DaemonHarness, monkeypatch: pytest.MonkeyPatch) -> Play:
    """다음 ``system start``가 띄울 대역을 정한다."""

    def _play(*steps: Callable[[], int | None]) -> _FakeDaemon:
        fake = _FakeDaemon(*steps)

        def _popen(argv: list[str], **kwargs: Any) -> _FakeDaemon:
            assert argv[-2:] == ["system", "start"]
            fake.kwargs = kwargs
            return fake

        module = SimpleNamespace(
            Popen=_popen,
            DEVNULL=subprocess.DEVNULL,
            STDOUT=subprocess.STDOUT,
            TimeoutExpired=subprocess.TimeoutExpired,
        )
        monkeypatch.setattr(harness, "subprocess", module)
        return fake

    monkeypatch.setattr(harness, "POLL_SECONDS", 0.001)
    return _play


def _boots(env: DaemonHarness, pid: int) -> Callable[[], None]:
    """PID 파일과 소켓을 만드는 한 걸음."""

    def _step() -> None:
        env.pid_path.write_text(str(pid))
        env.socket_path.touch()

    return _step


def _nothing() -> None:
    return None


class TestStartAfterAKill:
    """강제 종료가 남긴 PID 파일과 소켓을 새 데몬의 준비로 읽지 않는다."""

    def test_start_waits_for_the_new_pid(self, env: DaemonHarness, play: Play) -> None:
        _boots(env, OLD_PID)()
        fake = play(_nothing, _nothing, _boots(env, NEW_PID))
        env.start()
        assert env.daemon_pid == NEW_PID
        assert fake.steps == []

    def test_a_new_daemon_that_dies_is_not_ready(
        self, env: DaemonHarness, play: Play
    ) -> None:
        _boots(env, OLD_PID)()
        play(_nothing, lambda: 1)
        with pytest.raises(harness.HarnessError, match="준비 전에 끝났다"):
            env.start()
