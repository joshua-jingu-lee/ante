"""강제 종료의 주입과 그 틀 (#3792). 서버와 신호 없이 돈다."""

from __future__ import annotations

import ast
import asyncio
import inspect
import os
import shutil
import signal
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.e2e import harness
from tests.e2e.harness import DaemonHarness, HarnessError, check_killed, is_ready
from tests.e2e.netguard import kill_gate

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
        with pytest.raises(HarnessError, match="준비 전에 끝났다"):
            env.start()


# ── 주입 ────────────────────────────────────────────────────────────────


class _Kill:
    """신호를 보내지 않고 받은 인자만 적는 가짜 신호 함수."""

    def __init__(self) -> None:
        self.sent: list[tuple[int, int]] = []

    def __call__(self, pid: int, signum: int) -> None:
        self.sent.append((pid, signum))


def _chain() -> type:
    """붙드는 곳과 자리 하나가 있는 가짜 클래스. 테스트마다 새로 만든다."""

    class Chain:
        def __init__(self) -> None:
            self.calls: list[tuple[str, int]] = []

        async def enter(self, value: int) -> int:
            self.calls.append(("enter", value))
            return value

        async def site(self, *, value: int) -> int:
            self.calls.append(("site", value))
            return value

        def plain(self) -> None: ...

    return Chain


def _install(cls: type, gate_dir: Path, kill: kill_gate.Kill, **options: Any) -> None:
    given = {"hold": (cls, "enter"), "target": (cls, "site"), **options}
    kill_gate.install("record", gate_dir, kill=kill, **given)


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


class TestGate:
    def test_holds_until_released_then_kills_before_the_site(
        self, tmp_path: Path
    ) -> None:
        cls, me = _chain(), os.getpid()
        chain = cls()
        kills: list[Any] = []

        def _kill(pid: int, signum: int) -> None:
            lines = _lines(tmp_path / kill_gate.KILLED)
            kills.append((pid, signum, list(chain.calls), lines))

        _install(cls, tmp_path, _kill, hold_seconds=30.0)

        async def _run() -> None:
            task = asyncio.create_task(chain.enter(1))
            try:
                async with asyncio.timeout(10):
                    while not (tmp_path / kill_gate.HELD).exists():
                        await asyncio.sleep(0.01)
                    await asyncio.sleep(kill_gate.POLL_SECONDS * 3)
                assert chain.calls == []
            finally:
                (tmp_path / kill_gate.RELEASE).touch()
                assert await asyncio.wait_for(task, 10) == 1
            assert await chain.site(value=2) == 2

        asyncio.run(_run())
        assert kills == [(me, signal.SIGKILL, [("enter", 1)], [f"{me} record"])]
        assert _lines(tmp_path / kill_gate.HELD) == [str(me)]
        assert not (tmp_path / kill_gate.EXPIRED).exists()

    def test_after_its_own_deadline_it_never_kills(self, tmp_path: Path) -> None:
        """기한이 지나면 표지를 남기고 원래의 길로 간다. 뒤늦게 놓아도 죽지 않는다."""
        cls, kill = _chain(), _Kill()
        _install(cls, tmp_path, kill, hold_seconds=0.0)
        chain = cls()

        async def _run() -> None:
            await asyncio.wait_for(chain.enter(1), 10)
            await chain.site(value=2)
            (tmp_path / kill_gate.RELEASE).touch()
            await chain.site(value=3)

        asyncio.run(_run())
        assert chain.calls == [("enter", 1), ("site", 2), ("site", 3)]
        assert _lines(tmp_path / kill_gate.EXPIRED) == [str(os.getpid())]
        assert kill.sent == []
        assert not (tmp_path / kill_gate.KILLED).exists()

    def test_the_site_before_the_release_does_not_kill(self, tmp_path: Path) -> None:
        cls, kill = _chain(), _Kill()
        _install(cls, tmp_path, kill)
        chain = cls()
        asyncio.run(chain.site(value=1))
        assert (kill.sent, chain.calls) == ([], [("site", 1)])

    def test_the_pid_is_left_after_both_are_wrapped(self, tmp_path: Path) -> None:
        cls, kill = _chain(), _Kill()
        before = dict(cls.__dict__)
        _install(cls, tmp_path, kill)
        assert _lines(tmp_path / kill_gate.PIDS) == [str(os.getpid())]
        for name in ("enter", "site"):
            assert cls.__dict__[name].__wrapped__ is before[name]
        assert kill.sent == []

    @pytest.mark.parametrize("where", ["hold", "target"])
    @pytest.mark.parametrize("name", ["gone", "plain", "inherited"])
    def test_a_target_it_cannot_wrap_leaves_no_pid(
        self, tmp_path: Path, where: str, name: str
    ) -> None:
        cls, kill = _chain(), _Kill()
        bad = (
            (type("Child", (cls,), {}), "site") if name == "inherited" else (cls, name)
        )
        before = dict(cls.__dict__)
        with pytest.raises(kill_gate.KillGateError):
            _install(cls, tmp_path, kill, **{where: bad})
        assert list(tmp_path.iterdir()) == []
        assert {n: cls.__dict__[n] for n in ("enter", "site")} == {
            n: before[n] for n in ("enter", "site")
        }


class TestTable:
    @pytest.mark.parametrize(
        "spec",
        [kill_gate.HOLD, *kill_gate.SITES.values()],
        ids=["hold", *kill_gate.SITES],
    )
    def test_names_are_defined_on_the_product_class(
        self, spec: tuple[str, str, str]
    ) -> None:
        """이름이 바뀌거나 부모로 옮겨 가면 주입이 감싸지 못한다."""
        cls, name = kill_gate.resolve(spec)
        assert inspect.iscoroutinefunction(cls.__dict__.get(name))

    def test_importing_the_module_installs_nothing(self) -> None:
        assert kill_gate.GATE_ENV not in os.environ
        for spec in (kill_gate.HOLD, *kill_gate.SITES.values()):
            cls, name = kill_gate.resolve(spec)
            assert not hasattr(cls.__dict__[name], "__wrapped__")

    def test_the_guard_reads_the_same_variable(self) -> None:
        source = (harness.NETGUARD_DIR / "sitecustomize.py").read_text(encoding="utf-8")
        assert f'KILL_GATE_ENV = "{kill_gate.GATE_ENV}"' in source


def test_only_the_installation_passes_the_real_signal() -> None:
    """``os.kill``은 환경 변수가 있을 때 도는 끝의 설치에만 있고 기본값이 아니다."""
    tree = ast.parse(Path(kill_gate.__file__).read_text(encoding="utf-8"))
    *rest, last = tree.body

    def _uses(nodes: list[ast.stmt]) -> int:
        return sum(
            isinstance(n, ast.Attribute) and ast.unparse(n) in ("os.kill", "os.killpg")
            for node in nodes
            for n in ast.walk(node)
        )

    assert isinstance(last, ast.If)
    assert ast.unparse(last.test) == "os.environ.get(GATE_ENV)"
    assert (_uses(rest), _uses(last.body)) == (0, 1)
    for function in (kill_gate.install, kill_gate._wrap_site):
        parameter = inspect.signature(function).parameters["kill"]
        assert parameter.default is inspect.Parameter.empty


# ── 틀 ──────────────────────────────────────────────────────────────────

GOOD = {
    "pid": NEW_PID,
    "site": "record",
    "killed": [f"{NEW_PID} record"],
    "expired": False,
    "returncode": 247,
}


class TestCheckKilled:
    def test_all_conditions_hold(self) -> None:
        check_killed(**GOOD)

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"expired": True}, "기한이 놓기 전에 지나"),
            ({"killed": []}, "하나가 아니다"),
            ({"killed": GOOD["killed"] * 2}, "하나가 아니다"),
            ({"killed": [f"{OLD_PID} record"]}, "하나가 아니다"),
            ({"killed": [f"{NEW_PID} mark"]}, "하나가 아니다"),
            ({"returncode": None}, "끝나지 않았다"),
            ({"returncode": 0}, "0으로 끝났다"),
        ],
        ids=["expired", "none", "twice", "pid", "site", "alive", "exit-zero"],
    )
    def test_each_condition_alone_fails(
        self, change: dict[str, Any], message: str
    ) -> None:
        with pytest.raises(HarnessError, match=message):
            check_killed(**{**GOOD, **change})


@pytest.fixture
def armed(env: DaemonHarness, play: Play) -> Play:
    """주입을 켜고 띄운 대역. 준비 뒤의 걸음을 받는다."""

    def _armed(*steps: Callable[[], int | None]) -> _FakeDaemon:
        def _ready() -> None:
            _boots(env, NEW_PID)()
            _write(env, kill_gate.PIDS, NEW_PID)

        fake = play(_ready, *steps)
        env.start(kill_at="record")
        return fake

    return _armed


def _write(env: DaemonHarness, name: str, *line: object) -> None:
    with open(env.kill_gate_dir / name, "a", encoding="utf-8") as fh:
        fh.write(" ".join(map(str, line)) + "\n")


class TestHarness:
    def test_only_that_boot_carries_the_injection(
        self, env: DaemonHarness, armed: Play, play: Play
    ) -> None:
        fake = armed()
        added = {
            kill_gate.GATE_ENV: str(env.kill_gate_dir),
            kill_gate.SITE_ENV: "record",
        }
        assert fake.kwargs["env"] == env.env() | added
        assert not added.keys() & env.env().keys()
        fake.returncode = 247
        again = play(_boots(env, NEW_PID + 1))
        env.start()
        assert again.kwargs["env"] == env.env()

    def test_a_daemon_without_the_injection_fails_the_start(
        self, env: DaemonHarness, play: Play
    ) -> None:
        def _ready() -> None:
            _boots(env, NEW_PID)()
            _write(env, kill_gate.PIDS, OLD_PID)

        play(_ready)
        with pytest.raises(HarnessError, match="실리지 않았다"):
            env.start(kill_at="record")

    def test_a_restarted_daemon_with_the_injection_fails_the_start(
        self, env: DaemonHarness, armed: Play, play: Play
    ) -> None:
        armed().returncode = 247
        _write(env, kill_gate.PIDS, NEW_PID + 1)
        play(_boots(env, NEW_PID + 1))
        with pytest.raises(HarnessError, match="켜지 않은"):
            env.start()

    def test_unknown_site_and_second_injection_stop_without_spawning(
        self, env: DaemonHarness, armed: Play
    ) -> None:
        with pytest.raises(HarnessError, match="모르는"):
            env.start(kill_at="nowhere")
        armed().returncode = 247
        spawned = len(env._spawned)
        with pytest.raises(HarnessError, match="한 번만"):
            env.start(kill_at="record")
        assert len(env._spawned) == spawned == 1

    def test_wait_killed_releases_the_held_daemon_and_records_the_kill(
        self, env: DaemonHarness, armed: Play, tmp_path: Path
    ) -> None:
        env.recorder = harness.RunRecorder(env.root, tmp_path)
        released: list[bool] = []

        def _held() -> None:
            released.append((env.kill_gate_dir / kill_gate.RELEASE).exists())
            _write(env, kill_gate.HELD, NEW_PID)

        def _dies() -> int:
            released.append((env.kill_gate_dir / kill_gate.RELEASE).exists())
            _write(env, kill_gate.KILLED, NEW_PID, "record")
            return 247

        armed(_nothing, _held, _dies)
        env.wait_killed()
        assert released == [False, True]
        assert [step["kind"] for step in env.recorder.steps] == ["start", "kill"]
        with pytest.raises(HarnessError, match="켜고 띄운 데몬이 없다"):
            env.wait_killed()

    @pytest.mark.parametrize(
        ("after", "message"),
        [
            (lambda env: None, "죽은 자리의 줄이"),
            (lambda env: _write(env, kill_gate.EXPIRED, NEW_PID), "놓기 전에 지나"),
        ],
        ids=["alive", "expired"],
    )
    def test_a_daemon_that_goes_on_fails_and_is_not_recorded(
        self,
        env: DaemonHarness,
        armed: Play,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        after: Callable[[DaemonHarness], None],
        message: str,
    ) -> None:
        monkeypatch.setattr(harness, "KILL_WAIT_SECONDS", 0.2)
        env.recorder = harness.RunRecorder(env.root, tmp_path)
        armed(lambda: _write(env, kill_gate.HELD, NEW_PID), lambda: after(env))
        with pytest.raises(HarnessError, match=message):
            env.wait_killed()
        assert [step["kind"] for step in env.recorder.steps] == ["start"]

    @pytest.mark.parametrize("returncode", [None, 0, 1])
    def test_a_daemon_that_is_never_held_fails(
        self,
        env: DaemonHarness,
        armed: Play,
        monkeypatch: pytest.MonkeyPatch,
        returncode: int | None,
    ) -> None:
        monkeypatch.setattr(harness, "KILL_HELD_SECONDS", 0.2)
        armed(lambda: returncode)
        with pytest.raises(HarnessError, match="붙들리지 않았다"):
            env.wait_killed()
        assert not (env.kill_gate_dir / kill_gate.RELEASE).exists()

    def test_wait_killed_needs_the_injection(
        self, env: DaemonHarness, play: Play
    ) -> None:
        play(_boots(env, NEW_PID))
        env.start()
        with pytest.raises(HarnessError, match="켜고 띄운 데몬이 없다"):
            env.wait_killed()

    def test_start_failing_returns_the_exit_code_and_stays_not_ready(
        self, env: DaemonHarness, play: Play, tmp_path: Path
    ) -> None:
        env.recorder = harness.RunRecorder(env.root, tmp_path)
        play(_nothing, lambda: 1)
        assert env.start_failing() == 1
        assert [boot.ready for boot in env._boots] == [False]
        (step,) = env.recorder.steps
        assert (step["kind"], step["ok"]) == ("start", False)

    def test_start_failing_refuses_a_boot_that_goes_on(
        self, env: DaemonHarness, play: Play
    ) -> None:
        play(_boots(env, NEW_PID))
        with pytest.raises(HarnessError, match="안에 끝나지 않았다"):
            env.start_failing()

    def test_last_boot_records_leave_the_earlier_boot_out(
        self, env: DaemonHarness, play: Play
    ) -> None:
        for pid, text in ((OLD_PID, "앞"), (NEW_PID, "뒤")):
            fake = play(_boots(env, pid))
            env.start()
            assert env._log_file is not None
            line = f"2026-12-23 08:03:44,705 [INFO] a: {text}\n"
            env._log_file.write(line.encode())
            env._log_file.flush()
            fake.returncode = 0
        assert [r.message for r in env.last_boot_records()] == ["뒤"]


class TestDeadDb:
    def test_copy_shows_what_was_committed_and_leaves_the_original(
        self, env: DaemonHarness, play: Play
    ) -> None:
        fake = play(_boots(env, NEW_PID))
        env.start()
        env.db_path.parent.mkdir()
        with closing(sqlite3.connect(env.db_path, isolation_level=None)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE t (n)")
            conn.execute("INSERT INTO t VALUES (1)")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO t VALUES (2)")
            with pytest.raises(HarnessError, match="끝난 데몬이 없다"):
                env.dead_db()
            fake.returncode = 247
            files = sorted(env.db_path.parent.iterdir())
            before = {p.name: p.read_bytes() for p in files}
            copy = env.dead_db()
            uri = f"file:{copy}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as dead:
                assert dead.execute("SELECT n FROM t").fetchall() == [(1,)]
            assert {p.name: p.read_bytes() for p in files} == before

    def test_a_database_without_its_wal_is_refused(
        self, env: DaemonHarness, play: Play
    ) -> None:
        """강제 종료는 WAL을 남긴다. 없으면 깨끗이 닫힌 DB를 본 것이다."""
        play(_boots(env, NEW_PID))
        env.start()
        env.proc.returncode = 247  # type: ignore[union-attr, misc]
        env.db_path.parent.mkdir()
        env.db_path.touch()
        with pytest.raises(FileNotFoundError):
            env.dead_db()
