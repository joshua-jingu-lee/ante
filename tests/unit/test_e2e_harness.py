"""e2e 하네스의 자기 검사: 제한 시간, 정리, CLI 판정, 네트워크 가드, 세션 판정."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType

import pytest

from tests.e2e import harness
from tests.e2e.harness import (
    CliCallError,
    DaemonHarness,
    E2ETimeoutError,
    group_alive,
    report_outcome,
    run_json_command,
    session_failure_reason,
    terminate_process_group,
    time_limit,
)

Spawn = Callable[[str], subprocess.Popen[str]]


@pytest.fixture
def restore_alarm() -> Iterator[None]:
    previous = signal.getsignal(signal.SIGALRM)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@pytest.fixture
def spawn() -> Iterator[Spawn]:
    """새 세션에서 파이썬 코드를 띄우고 ``ready`` 줄을 기다린다. 남은 그룹은 끝낸다."""
    procs: list[subprocess.Popen[str]] = []

    def _spawn(code: str) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [sys.executable, "-c", textwrap.dedent(code)],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        procs.append(proc)
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        return proc

    yield _spawn
    for proc in procs:
        if group_alive(proc.pid):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        if proc.stdout is not None:
            proc.stdout.close()


_SLEEPER = """
    import time
    print("ready", flush=True)
    time.sleep(60)
"""

_SLOW_ON_SIGTERM = """
    import signal, sys, time
    signal.signal(signal.SIGTERM, lambda *_: (time.sleep(0.6), sys.exit(0)))
    print("ready", flush=True)
    time.sleep(60)
"""

_PARENT_WITH_STUBBORN_CHILD = """
    import subprocess, sys, time
    child = subprocess.Popen([sys.executable, "-c", (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
        "print('ready', flush=True); time.sleep(60)"
    )], stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == "ready"
    print("ready", flush=True)
    time.sleep(60)
"""


class TestTimeLimit:
    def test_fires_at_deadline_and_disarms(self, restore_alarm: None) -> None:
        previous = signal.getsignal(signal.SIGALRM)
        started = time.monotonic()
        with pytest.raises(E2ETimeoutError), time_limit(0.2):
            time.sleep(5)
        assert time.monotonic() - started < 2
        assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
        assert signal.getsignal(signal.SIGALRM) is previous

    def test_disarms_on_normal_exit(self, restore_alarm: None) -> None:
        with time_limit(30):
            pass
        assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)

    def test_cleanup_runs_after_timeout(
        self, restore_alarm: None, spawn: Spawn
    ) -> None:
        env = DaemonHarness.create()
        env.proc = spawn(_SLEEPER)
        pgid = env.proc.pid
        with pytest.raises(E2ETimeoutError):
            try:
                with time_limit(0.3):
                    env.proc.wait()
            finally:
                env.cleanup()
        assert not group_alive(pgid)
        assert not env.root.exists()

    def test_cleanup_is_not_cut_by_a_pending_timer(
        self, restore_alarm: None, spawn: Spawn
    ) -> None:
        env = DaemonHarness.create()
        env.proc = spawn(_SLOW_ON_SIGTERM)
        pgid = env.proc.pid

        def _raise(signum: int, frame: object) -> None:
            raise E2ETimeoutError("timer leaked into cleanup")

        signal.signal(signal.SIGALRM, _raise)
        signal.setitimer(signal.ITIMER_REAL, 0.1)
        env.cleanup()
        time.sleep(0.2)
        assert not group_alive(pgid)
        assert not env.root.exists()


class TestTerminateProcessGroup:
    def test_empty_group(self, spawn: Spawn) -> None:
        proc = spawn(_SLEEPER)
        proc.kill()
        proc.wait()
        assert terminate_process_group(proc.pid, reap=proc.poll) == "gone"

    def test_sigterm_is_enough(self, spawn: Spawn) -> None:
        proc = spawn(_SLEEPER)
        assert terminate_process_group(proc.pid, reap=proc.poll) == "sigterm"
        assert not group_alive(proc.pid)

    def test_group_ignoring_sigterm_gets_sigkill(self, spawn: Spawn) -> None:
        proc = spawn(_PARENT_WITH_STUBBORN_CHILD)
        used = terminate_process_group(proc.pid, reap=proc.poll, term_seconds=0.5)
        assert used == "sigkill"
        assert not group_alive(proc.pid)
        assert proc.returncode == -signal.SIGTERM

    def test_unreaped_zombie_keeps_group_until_reaped(self, spawn: Spawn) -> None:
        proc = spawn(_SLEEPER)
        os.kill(proc.pid, signal.SIGKILL)
        time.sleep(0.3)
        assert group_alive(proc.pid)
        assert terminate_process_group(proc.pid, reap=proc.poll) == "gone"
        assert proc.returncode == -signal.SIGKILL
        assert not group_alive(proc.pid)


def _emit(tmp_path: Path, payload: object, code: int, **kwargs: bool) -> object:
    script = f"import sys; print({json.dumps(json.dumps(payload))}); sys.exit({code})"
    return run_json_command(
        [sys.executable, "-c", script],
        env={"PATH": os.environ.get("PATH", "")},
        cwd=tmp_path,
        **kwargs,
    )


class TestRunJsonCommand:
    def test_exit_zero_with_status_error_fails(self, tmp_path: Path) -> None:
        with pytest.raises(CliCallError, match="returncode: 0"):
            _emit(tmp_path, {"status": "error", "code": "X"}, 0)

    def test_exit_one_without_status_fails(self, tmp_path: Path) -> None:
        with pytest.raises(CliCallError, match="returncode: 1"):
            _emit(tmp_path, {"submitted": False}, 1)

    def test_exit_zero_without_status_passes(self, tmp_path: Path) -> None:
        result = _emit(tmp_path, {"token": "t"}, 0)
        assert isinstance(result, harness.CliResult)
        assert result.payload == {"token": "t"}

    def test_exit_zero_with_status_ok_passes(self, tmp_path: Path) -> None:
        result = _emit(tmp_path, {"status": "ok", "data": {}}, 0)
        assert isinstance(result, harness.CliResult)
        assert result.failed is False

    def test_expected_failure(self, tmp_path: Path) -> None:
        result = _emit(tmp_path, {"submitted": False}, 1, expect_failure=True)
        assert isinstance(result, harness.CliResult)
        assert result.returncode == 1
        with pytest.raises(CliCallError, match="실패가 기대됐지만"):
            _emit(tmp_path, {"token": "t"}, 0, expect_failure=True)

    def test_non_json_stdout_fails(self, tmp_path: Path) -> None:
        with pytest.raises(CliCallError, match="JSON"):
            run_json_command(
                [sys.executable, "-c", "print('not json')"],
                env={"PATH": os.environ.get("PATH", "")},
                cwd=tmp_path,
            )


_GUARD_PROBE = """
    import os, socket, tempfile
    print(os.getpid())
    for attempt in (
        lambda: socket.create_connection(("127.0.0.1", 9), timeout=1),
        lambda: socket.socket(socket.AF_INET).connect(("127.0.0.1", 9)),
        lambda: socket.getaddrinfo("example.invalid", 443),
    ):
        try:
            attempt()
        except OSError as exc:
            print("blocked", "netguard" in str(exc))
        else:
            print("allowed")
    d = tempfile.mkdtemp(dir="/tmp")
    path = os.path.join(d, "s")
    server = socket.socket(socket.AF_UNIX)
    server.bind(path)
    server.listen(1)
    client = socket.socket(socket.AF_UNIX)
    client.connect(path)
    print("unix ok")
    client.close(); server.close(); os.unlink(path); os.rmdir(d)
"""


def test_netguard_blocks_and_records_inet(tmp_path: Path) -> None:
    log = tmp_path / "net.jsonl"
    marker = tmp_path / "pids"
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_GUARD_PROBE)],
        env={
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(harness.NETGUARD_DIR),
            "PYTHONDONTWRITEBYTECODE": "1",
            harness.NETGUARD_LOG_ENV: str(log),
            harness.NETGUARD_MARKER_ENV: str(marker),
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    pid, *results = proc.stdout.split("\n")
    assert results[:4] == ["blocked True"] * 3 + ["unix ok"]
    assert marker.read_text().split() == [pid]
    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["kind"] for r in records] == [
        "create_connection",
        "connect",
        "getaddrinfo",
    ]
    assert {r["pid"] for r in records} == {int(pid)}
    assert all("__main__" in r["modules"] for r in records)
    assert "sitecustomize" not in records[0]["modules"]


class TestDaemonHarnessEnv:
    def test_env_is_built_fresh(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANTE_DB_ENCRYPTION_KEY", "parent-key")
        monkeypatch.setenv("ANTE_E2E_SENTINEL", "1")
        env = DaemonHarness.create()
        try:
            child = env.env()
            assert "ANTE_DB_ENCRYPTION_KEY" not in child
            assert "ANTE_E2E_SENTINEL" not in child
            for key in ("HOME", "ANTE_CONFIG_DIR", "ANTE_TOKEN_FILE"):
                assert Path(child[key]).is_relative_to(env.root)
            src, guard = child["PYTHONPATH"].split(os.pathsep)
            assert (Path(src) / "ante" / "__init__.py").is_file()
            assert Path(guard) == harness.NETGUARD_DIR
            assert str(env.root).startswith("/tmp/ante-e2e-")
        finally:
            env.cleanup()
        assert not env.root.exists()


_MOCK_LIVE_PROBE = """
    import json, os
    from ante.account import presets, service
    from ante.account.errors import InvalidBrokerTypeError
    from ante.account.models import Account, TradingMode
    def rejects(broker_type):
        account = Account(
            account_id="probe", name="probe", exchange="TEST", currency="KRW",
            trading_mode=TradingMode.LIVE, broker_type=broker_type,
        )
        try:
            service._reject_virtual_only_broker_in_live(account)
        except InvalidBrokerTypeError:
            return True
        return False
    print(json.dumps({
        "pid": os.getpid(),
        "rejected": rejects("mock"),
        "test_rejected": rejects("test"),
        "presets": sorted(presets.VIRTUAL_ONLY_BROKER_TYPES),
        "service": sorted(service.VIRTUAL_ONLY_BROKER_TYPES),
    }))
"""


class TestMockLiveInjection:
    """하네스의 환경으로 띄운 하위 프로세스에서 ``(mock, live)`` 판정이 바뀌는가."""

    @pytest.fixture
    def env(self) -> Iterator[DaemonHarness]:
        env = DaemonHarness.create()
        try:
            yield env
        finally:
            env.cleanup()

    def _probe(self, env: DaemonHarness) -> tuple[dict[str, object], str]:
        proc = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(_MOCK_LIVE_PROBE)],
            env=env.env(),
            cwd=env.work_dir,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return json.loads(proc.stdout), proc.stderr

    def test_flag_is_off_by_default(self, env: DaemonHarness) -> None:
        child = env.env()
        assert harness.MOCK_LIVE_ENV not in child
        assert harness.MOCK_LIVE_MARKER_ENV not in child
        env.allow_mock_live = True
        child = env.env()
        assert child[harness.MOCK_LIVE_ENV] == "1"
        assert Path(child[harness.MOCK_LIVE_MARKER_ENV]).is_relative_to(env.root)
        assert child["PYTHONPATH"].count(os.pathsep) == 1

    def test_without_flag_product_still_rejects(self, env: DaemonHarness) -> None:
        result, stderr = self._probe(env)
        from ante.account.presets import VIRTUAL_ONLY_BROKER_TYPES

        assert result["rejected"] is True
        assert result["test_rejected"] is True
        assert result["service"] == sorted(VIRTUAL_ONLY_BROKER_TYPES)
        assert env.mock_live_pids() == set()
        assert "sitecustomize" not in stderr

    def test_with_flag_judgment_opens_only_mock(self, env: DaemonHarness) -> None:
        from ante.account.presets import VIRTUAL_ONLY_BROKER_TYPES

        env.allow_mock_live = True
        result, stderr = self._probe(env)
        assert result["rejected"] is False
        assert result["test_rejected"] is True
        expected = sorted(VIRTUAL_ONLY_BROKER_TYPES - {"mock"})
        assert result["presets"] == expected
        assert result["service"] == expected
        assert env.mock_live_pids() == {result["pid"]}
        assert "sitecustomize" not in stderr
        assert "Warning" not in stderr


_FAKE_DAEMON = """
    import os, pathlib, subprocess, sys, time
    run = pathlib.Path(sys.argv[1])
    print("boot", os.getpid(), flush=True)
    if (run / "leak").exists():
        (run / "leak").unlink()
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    (run / "ante.pid").write_text(str(os.getpid()))
    (run / "ante.sock").write_text("")
    while not (run / "stop").exists():
        if (run / "die").exists():
            (run / "die").unlink()
            sys.exit(9)
        time.sleep(0.02)
    for name in ("stop", "ante.sock", "ante.pid"):
        (run / name).unlink()
    print("bye", os.getpid(), flush=True)
    code = run / "exit-code"
    sys.exit(int(code.read_text()) if code.exists() else 0)
"""


@pytest.fixture
def fake_daemon(monkeypatch: pytest.MonkeyPatch) -> Iterator[DaemonHarness]:
    """``system start``·``system stop``을 가짜 데몬으로 바꾼 하네스."""
    env = DaemonHarness.create()
    run_dir = env.socket_path.parent
    run_dir.mkdir()
    env.token = "t"

    def _argv(*args: str) -> list[str]:
        return [sys.executable, "-c", textwrap.dedent(_FAKE_DAEMON), str(run_dir)]

    def _cli(*args: str, expect_failure: bool = False) -> dict[str, object]:
        if args == ("system", "stop"):
            (run_dir / "stop").touch()
        return {}

    monkeypatch.setattr(env, "cli_argv", _argv)
    monkeypatch.setattr(env, "cli", _cli)
    try:
        yield env
    finally:
        env.cleanup()


class TestRestart:
    def test_restart_appends_log_and_closes_previous_handle(
        self, fake_daemon: DaemonHarness
    ) -> None:
        fake_daemon.start()
        first_pid = fake_daemon.daemon_pid
        first_log = fake_daemon._log_file
        assert first_log is not None

        fake_daemon.restart()

        assert first_log.closed
        assert fake_daemon._log_file is not None
        assert fake_daemon._log_file is not first_log
        assert not fake_daemon._log_file.closed
        second_pid = fake_daemon.daemon_pid
        assert second_pid != first_pid
        assert fake_daemon.stop() == 0
        lines = fake_daemon.daemon_log_path.read_text().split("\n")
        assert lines[:4] == [
            f"boot {first_pid}",
            f"bye {first_pid}",
            f"boot {second_pid}",
            f"bye {second_pid}",
        ]

    def test_start_after_a_death_waits_for_the_new_pid(
        self, fake_daemon: DaemonHarness
    ) -> None:
        """앞의 데몬이 소켓과 PID 파일을 남기고 끝나도 새 데몬의 PID를 읽는다."""
        fake_daemon.start()
        first_pid = fake_daemon.daemon_pid
        assert fake_daemon.proc is not None
        (fake_daemon.socket_path.parent / "die").touch()
        assert fake_daemon.proc.wait(timeout=30) == 9
        assert fake_daemon.socket_path.exists()
        assert fake_daemon.pid_path.read_text() == str(first_pid)

        fake_daemon.start()

        assert fake_daemon.daemon_pid == fake_daemon.proc.pid != first_pid
        assert fake_daemon.stop() == 0

    def test_fresh_start_truncates_log(self, fake_daemon: DaemonHarness) -> None:
        fake_daemon.daemon_log_path.write_text("stale\n")
        fake_daemon.start()
        assert fake_daemon.stop() == 0
        assert "stale" not in fake_daemon.daemon_log_path.read_text()

    def test_start_refuses_while_previous_wrapper_runs(
        self, fake_daemon: DaemonHarness
    ) -> None:
        fake_daemon.start()
        with pytest.raises(harness.HarnessError, match="아직 끝나지 않았다"):
            fake_daemon.start()
        assert fake_daemon.stop() == 0

    def test_cleanup_empties_every_spawned_group(
        self, fake_daemon: DaemonHarness
    ) -> None:
        (fake_daemon.socket_path.parent / "leak").touch()
        fake_daemon.start()
        assert fake_daemon.proc is not None
        first_pgid = fake_daemon.proc.pid
        fake_daemon.restart()
        assert group_alive(first_pgid)
        fake_daemon.cleanup()
        assert not group_alive(first_pgid)

    def test_restart_does_not_start_after_failed_stop(
        self, fake_daemon: DaemonHarness
    ) -> None:
        (fake_daemon.socket_path.parent / "exit-code").write_text("3")
        fake_daemon.start()
        first = fake_daemon.proc
        with pytest.raises(harness.HarnessError, match="3로 끝났다"):
            fake_daemon.restart()
        assert fake_daemon.proc is first
        assert not fake_daemon.socket_path.exists()
        assert fake_daemon.daemon_log_path.read_text().count("boot") == 1


class TestWaitUntil:
    def test_returns_first_value_that_is_done(self) -> None:
        values = iter([1, 2, 3, 4])
        assert (
            harness.wait_until(
                lambda: next(values), lambda v: v >= 3, seconds=5, interval=0
            )
            == 3
        )

    def test_returns_last_value_at_deadline(self) -> None:
        started = time.monotonic()
        value = harness.wait_until(
            lambda: 0, lambda v: False, seconds=0.2, interval=0.05
        )
        assert value == 0
        assert 0.2 <= time.monotonic() - started < 2


E2E = "tests/e2e/test_virtual_round_trip.py::test_a"
E2E_B = "tests/e2e/test_virtual_round_trip.py::test_b"
UNIT = "tests/unit/test_x.py::test_a"


class TestSessionFailureReason:
    @pytest.mark.parametrize(
        "results",
        [
            [(E2E, "skipped")],
            [(E2E, "failed")],
            [(E2E, "setup-or-teardown-passed")],
            [(E2E, "passed"), (E2E_B, "xfailed")],
            [(E2E, "passed"), (E2E_B, "xpassed")],
            [(E2E, "passed"), (E2E_B, "skipped")],
        ],
    )
    def test_fails(self, results: list[tuple[str, str]]) -> None:
        assert session_failure_reason(results) is not None

    @pytest.mark.parametrize(
        "results",
        [
            [],
            [(UNIT, "skipped")],
            [(UNIT, "xfailed"), (UNIT, "passed")],
            [(E2E, "setup-or-teardown-passed"), (E2E, "passed"), (UNIT, "skipped")],
        ],
    )
    def test_passes(self, results: list[tuple[str, str]]) -> None:
        assert session_failure_reason(results) is None


E2E_DIR = Path(__file__).resolve().parents[1] / "e2e"
SMOKE_TEST_NAME = "test_boot_and_stop"
MIN_SCENARIOS = 5


def _daemon_scenarios(e2e_dir: Path) -> list[str]:
    """``daemon`` fixture를 인자로 받는 모듈 최상위 테스트 함수(스모크 제외)."""
    found: list[str] = []
    for path in sorted(e2e_dir.glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if not node.name.startswith("test_") or node.name == SMOKE_TEST_NAME:
                continue
            args = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            if any(a.arg == "daemon" for a in args):
                found.append(f"{path.name}::{node.name}")
    return found


class TestScenarioCount:
    def test_e2e_has_at_least_five_scenarios(self) -> None:
        found = _daemon_scenarios(E2E_DIR)
        assert len(found) >= MIN_SCENARIOS, (
            f"데몬 시나리오가 {len(found)}개로 {MIN_SCENARIOS}개보다 적다: {found}"
        )

    def test_counter_skips_smoke_and_non_daemon_tests(self, tmp_path: Path) -> None:
        (tmp_path / "test_a.py").write_text(
            textwrap.dedent(
                """
                def test_boot_and_stop(daemon): ...
                def test_one(daemon): ...
                async def test_two(tmp_path, daemon): ...
                def test_no_daemon(tmp_path): ...
                def helper(daemon): ...
                class TestX:
                    def test_method(self, daemon): ...
                """
            ),
            encoding="utf-8",
        )
        (tmp_path / "other.py").write_text("def test_x(daemon): ...\n")
        assert _daemon_scenarios(tmp_path) == [
            "test_a.py::test_one",
            "test_a.py::test_two",
        ]


@pytest.mark.parametrize(
    ("when", "passed", "skipped", "wasxfail", "expected"),
    [
        ("call", True, False, False, "passed"),
        ("setup", True, False, False, "setup-or-teardown-passed"),
        ("call", False, False, False, "failed"),
        ("setup", False, True, False, "skipped"),
        ("call", False, True, True, "xfailed"),
        ("call", True, False, True, "xpassed"),
    ],
)
def test_report_outcome(
    when: str, passed: bool, skipped: bool, wasxfail: bool, expected: str
) -> None:
    assert report_outcome(when, passed, skipped, wasxfail) == expected


def _load_cancel_gate() -> ModuleType:
    """끼움 모듈을 이 프로세스에 싣는다(환경 변수가 없어 감싸기는 하지 않는다)."""
    spec = importlib.util.spec_from_file_location(
        "e2e_cancel_gate_under_test", harness.NETGUARD_DIR / "cancel_gate.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeAdapter:
    """취소를 받은 차례를 적는 가짜 증권사."""

    def __init__(self) -> None:
        self.cancelled: list[str] = []

    async def cancel_order(self, order_id: str) -> bool:
        self.cancelled.append(order_id)
        return True


class _NoCancelAdapter:
    """취소 함수의 이름이 바뀐 가짜 증권사."""

    async def cancel(self, order_id: str) -> bool:
        return True


def _fake_adapter_class() -> type[_FakeAdapter]:
    """테스트마다 새 클래스(감싸기가 다른 테스트로 새지 않게)."""
    return type(
        "FakeAdapter", (_FakeAdapter,), {"cancel_order": _FakeAdapter.cancel_order}
    )


async def _wait_for_file(path: Path, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not path.exists():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.01)
    return True


class TestCancelGate:
    """붙듦의 끼움: 들어온 취소를 적고, 풀리거나 기한이 지나면 원래의 함수를 부른다."""

    def test_records_entry_and_holds_until_release(self, tmp_path: Path) -> None:
        gate = _load_cancel_gate()
        cls = _fake_adapter_class()
        gate.install(cls, tmp_path, None, hold_seconds=30.0)
        adapter = cls()

        async def _scenario() -> None:
            task = asyncio.create_task(adapter.cancel_order("o-1"))
            try:
                assert await _wait_for_file(tmp_path / gate.ENTERED, 5.0)
                await asyncio.sleep(0.2)
                assert not task.done()
                assert adapter.cancelled == []
                (tmp_path / gate.RELEASE).touch()
                assert await asyncio.wait_for(task, timeout=5.0) is True
            finally:
                (tmp_path / gate.RELEASE).touch()
                await asyncio.wait_for(task, timeout=5.0)

        asyncio.run(_scenario())
        assert adapter.cancelled == ["o-1"]
        lines = (tmp_path / gate.ENTERED).read_text(encoding="utf-8").splitlines()
        assert lines == [f"{os.getpid()} o-1"]

    def test_released_gate_stays_open(self, tmp_path: Path) -> None:
        gate = _load_cancel_gate()
        cls = _fake_adapter_class()
        gate.install(cls, tmp_path, None, hold_seconds=30.0)
        (tmp_path / gate.RELEASE).touch()
        adapter = cls()

        async def _twice() -> list[bool]:
            first = await asyncio.wait_for(adapter.cancel_order("a"), timeout=5.0)
            second = await asyncio.wait_for(adapter.cancel_order("b"), timeout=5.0)
            return [first, second]

        assert asyncio.run(_twice()) == [True, True]
        assert adapter.cancelled == ["a", "b"]
        entered = (tmp_path / gate.ENTERED).read_text(encoding="utf-8").splitlines()
        assert len(entered) == 2

    def test_calls_original_after_own_deadline(self, tmp_path: Path) -> None:
        gate = _load_cancel_gate()
        cls = _fake_adapter_class()
        gate.install(cls, tmp_path, None, hold_seconds=0.3)
        adapter = cls()
        started = time.monotonic()
        result = asyncio.run(asyncio.wait_for(adapter.cancel_order("o-2"), 10.0))
        elapsed = time.monotonic() - started
        assert result is True
        assert adapter.cancelled == ["o-2"]
        assert 0.3 <= elapsed < 5.0
        assert not (tmp_path / gate.RELEASE).exists()

    def test_marker_is_written_only_after_wrapping(self, tmp_path: Path) -> None:
        gate = _load_cancel_gate()
        cls = _fake_adapter_class()
        original = cls.__dict__["cancel_order"]
        marker = tmp_path / "pids"
        gate.install(cls, tmp_path, str(marker))
        assert cls.__dict__["cancel_order"] is not original
        assert cls.__dict__["cancel_order"].__wrapped__ is original
        assert marker.read_text(encoding="utf-8").split() == [str(os.getpid())]

    def test_missing_cancel_function_leaves_no_marker(self, tmp_path: Path) -> None:
        gate = _load_cancel_gate()
        marker = tmp_path / "pids"
        with pytest.raises(gate.CancelGateError):
            gate.install(_NoCancelAdapter, tmp_path, str(marker))
        assert not marker.exists()
        assert not hasattr(_NoCancelAdapter, "cancel_order")

    def test_inherited_cancel_function_is_not_wrapped(self, tmp_path: Path) -> None:
        gate = _load_cancel_gate()
        marker = tmp_path / "pids"
        child = type("Child", (_FakeAdapter,), {})
        with pytest.raises(gate.CancelGateError):
            gate.install(child, tmp_path, str(marker))
        assert not marker.exists()
        assert "cancel_order" not in child.__dict__


_CANCEL_GATE_PROBE = """
    import json, os
    from ante.broker.mock import MockBrokerAdapter
    wrapped = getattr(MockBrokerAdapter.cancel_order, "__wrapped__", None)
    print(json.dumps({"pid": os.getpid(), "wrapped": wrapped is not None}))
"""


class TestCancelGateInjection:
    """하네스의 환경으로 띄운 하위 프로세스에 붙듦의 끼움이 실리는가."""

    @pytest.fixture
    def env(self) -> Iterator[DaemonHarness]:
        env = DaemonHarness.create()
        try:
            yield env
        finally:
            env.cleanup()

    def _probe(self, env: DaemonHarness) -> tuple[dict[str, object], str]:
        proc = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(_CANCEL_GATE_PROBE)],
            env=env.env(),
            cwd=env.work_dir,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return json.loads(proc.stdout), proc.stderr

    def test_flag_is_off_by_default(self, env: DaemonHarness) -> None:
        child = env.env()
        assert harness.CANCEL_GATE_ENV not in child
        assert harness.CANCEL_GATE_MARKER_ENV not in child
        env.cancel_gate = True
        child = env.env()
        assert Path(child[harness.CANCEL_GATE_ENV]) == env.cancel_gate_dir
        assert env.cancel_gate_dir.is_relative_to(env.root)
        assert Path(child[harness.CANCEL_GATE_MARKER_ENV]).is_relative_to(env.root)
        assert child["PYTHONPATH"].count(os.pathsep) == 1

    def test_without_flag_cancel_is_not_wrapped(self, env: DaemonHarness) -> None:
        result, stderr = self._probe(env)
        assert result["wrapped"] is False
        assert env.cancel_gate_pids() == set()
        assert "sitecustomize" not in stderr

    def test_with_flag_cancel_is_wrapped_and_marked(self, env: DaemonHarness) -> None:
        env.cancel_gate = True
        result, stderr = self._probe(env)
        assert result["wrapped"] is True
        assert env.cancel_gate_pids() == {result["pid"]}
        assert env.cancel_entries() == []
        assert "sitecustomize" not in stderr
        assert "Warning" not in stderr

    def test_release_is_idempotent(self, env: DaemonHarness) -> None:
        env.cancel_gate = True
        assert not env.cancel_released()
        env.release_cancels()
        env.release_cancels()
        assert env.cancel_released()


_FAKE_CLI_OK = """
    import json
    print(json.dumps({"status": "ok", "data": {"n": 1}}))
"""

_FAKE_CLI_ERROR = """
    import json, sys
    print(json.dumps({"status": "error", "code": "BOT_STATE_CONFLICT"}))
    sys.exit(1)
"""

_FAKE_CLI_HELD = """
    import pathlib, signal, sys, time
    gate = pathlib.Path(sys.argv[1])
    seen = pathlib.Path(sys.argv[2])
    def _on_term(*_):
        seen.write_text(str((gate / "release").exists()))
        sys.exit(0)
    signal.signal(signal.SIGTERM, _on_term)
    (gate / "ready").touch()
    time.sleep(60)
"""


def _fake_cli(
    monkeypatch: pytest.MonkeyPatch, env: DaemonHarness, code: str, *extra: str
) -> None:
    def _argv(*args: str) -> list[str]:
        return [sys.executable, "-c", textwrap.dedent(code), *extra]

    monkeypatch.setattr(env, "cli_argv", _argv)


class TestSpawnCli:
    """기다리지 않고 띄운 CLI: 판정은 ``run_json_command``와 같고 정리가 끝낸다."""

    @pytest.fixture
    def env(self) -> Iterator[DaemonHarness]:
        env = DaemonHarness.create()
        try:
            yield env
        finally:
            env.cleanup()

    def test_result_judges_success(
        self, env: DaemonHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _fake_cli(monkeypatch, env, _FAKE_CLI_OK)
        pending = env.spawn_cli("bot", "stop", "x")
        result = pending.result(timeout=30)
        assert result.payload == {"status": "ok", "data": {"n": 1}}
        assert not pending.alive()
        assert pending.proc in env._spawned

    def test_result_judges_failure(
        self, env: DaemonHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _fake_cli(monkeypatch, env, _FAKE_CLI_ERROR)
        with pytest.raises(CliCallError, match="returncode: 1"):
            env.spawn_cli("bot", "start", "x").result(timeout=30)
        failed = env.spawn_cli("bot", "start", "x").result(
            expect_failure=True, timeout=30
        )
        assert failed.payload["code"] == "BOT_STATE_CONFLICT"

    def test_cleanup_releases_the_gate_before_ending_the_group(
        self, env: DaemonHarness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        env.cancel_gate = True
        env.cancel_gate_dir.mkdir(exist_ok=True)
        seen = tmp_path / "release-seen"
        _fake_cli(monkeypatch, env, _FAKE_CLI_HELD, str(env.cancel_gate_dir), str(seen))
        pending = env.spawn_cli("bot", "stop", "x")
        ready = harness.wait_until(
            lambda: (env.cancel_gate_dir / "ready").exists(),
            bool,
            seconds=30,
            interval=0.05,
        )
        assert ready
        assert pending.alive()
        pgid = pending.proc.pid
        env.cleanup()
        assert not group_alive(pgid)
        assert seen.read_text() == "True"


class _FakeProc:
    """끝난 것으로 보이는 가짜 프로세스(신호를 받지 않는다)."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self.returncode = 0

    def poll(self) -> int:
        return 0

    def wait(self, timeout: float | None = None) -> int:
        return 0


class TestCleanupRunsOnce:
    """정리를 두 번 불러도 한 번만 일한다: 거둔 그룹에 다시 신호를 보내지 않는다."""

    def test_second_cleanup_signals_nothing_and_touches_no_files(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        terminated: list[int] = []
        removed: list[Path] = []
        real_rmtree = harness.shutil.rmtree

        def _terminate(pgid: int, **_: object) -> str:
            terminated.append(pgid)
            return "gone"

        def _rmtree(path: Path, *args: object, **kwargs: object) -> None:
            removed.append(Path(path))
            real_rmtree(path)

        monkeypatch.setattr(harness, "terminate_process_group", _terminate)
        monkeypatch.setattr(harness.shutil, "rmtree", _rmtree)
        env = DaemonHarness.create()
        env.cancel_gate = True
        first, second = _FakeProc(910001), _FakeProc(910002)
        env._spawned = [first, second]
        env.proc = first
        env.cleanup()
        assert terminated == [910001, 910002]
        assert removed == [env.root]
        env.cleanup()
        assert terminated == [910001, 910002]
        assert removed == [env.root]
        assert not env.root.exists()


_HELD = {
    "entries": ["1 o-1"],
    "released": False,
    "stop_alive": True,
    "status": "stopping",
}


class TestCheckHeld:
    """겹침의 판정은 네 조건을 저마다 본다: 하나만 거짓이어도 그 조건을 말한다."""

    def test_all_conditions_hold(self) -> None:
        harness.check_held(**_HELD, where="w")

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"entries": []}, "한 줄이 아니다"),
            ({"entries": ["1 o-1", "1 o-1"]}, "한 줄이 아니다"),
            ({"released": True}, "붙듦이 이미 풀렸다"),
            ({"stop_alive": False}, "정지의 CLI가 이미 끝났다"),
            ({"status": "stopped"}, "봇이 정지 중이 아니다"),
        ],
        ids=["no-entry", "two-entries", "released", "stop-ended", "not-stopping"],
    )
    def test_each_condition_alone_fails(
        self, change: dict[str, object], message: str
    ) -> None:
        with pytest.raises(AssertionError, match=message) as caught:
            harness.check_held(**{**_HELD, **change}, where="where-mark")
        assert "where-mark" in str(caught.value)
