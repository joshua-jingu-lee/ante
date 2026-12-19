"""닫히지 않은 DB 연결이 있어도 pytest가 끝나고 실패로 보고되는지를 잠근다 (#3694).

갈고리는 세션의 끝과 인터프리터의 종료에서 듣는다. 그래서 칸마다 하위 pytest
프로세스에 ``-p tests._leak_guard``(또는 루트 conftest)를 싣고 결과를 본다. 하위
프로세스의 그룹은 ``finally``에서 늘 끝낸다(하위가 먼저 끝났어도 남은 손자까지).
"""

from __future__ import annotations

import fcntl
import importlib
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

REPO = Path(__file__).resolve().parents[2]
GUARD_FILE = REPO / "tests" / "_leak_guard.py"
GUARD = ("-p", "tests._leak_guard")
SUBPROCESS_DEADLINE = 30

_LEAK_FAILS = """
from ante.core import Database


async def test_fails_without_closing(tmp_path):
    db = Database(str(tmp_path / "fails.db"))
    await db.connect()
    assert db is None
"""

_LEAK_PASSES = """
from ante.core import Database

_KEPT = []


async def test_passes_but_keeps_it_open(tmp_path):
    db = Database(str(tmp_path / "kept.db"))
    await db.connect()
    _KEPT.append(db)
"""

_NO_LEAK = """
from ante.core import Database


async def test_closes(tmp_path):
    db = Database(str(tmp_path / "closed.db"))
    await db.connect()
    await db.close()
"""

_CLOSED_BUT_STILL_REFERENCED = """
import aiosqlite

_KEPT = []


async def test_closes_and_keeps_the_object(tmp_path):
    conn = await aiosqlite.connect(str(tmp_path / "closed.db"))
    await conn.close()
    _KEPT.append(conn)
"""

_SLOW_WORKER_END = """
import gc
import sys
import threading

import aiosqlite
import aiosqlite.core as core
import pytest

import tests._leak_guard as guard

guard.CLOSED_JOIN_SECONDS = {wait!r}
guard.JOIN_SECONDS = {wait!r}
_WORKER = core._connection_worker_thread
_RELEASE = threading.Event()


def _ends_on_release(tx):
    _WORKER(tx)
    _RELEASE.wait({hold!r})


core._connection_worker_thread = _ends_on_release


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session):
    alive = [
        obj
        for obj in gc.get_objects()
        if isinstance(obj, aiosqlite.Connection)
        and not obj._running
        and obj._thread.is_alive()
    ]
    sys.stderr.write(f"CLOSED_ALIVE {{len(alive)}}\\n")
    if {release_at!r} == "join":
        for obj in alive:
            obj._thread.join = _release_then(obj._thread.join)


def _release_then(join):
    def _join(timeout=None):
        _RELEASE.set()
        join(timeout)

    return _join


def pytest_unconfigure(config):
    _RELEASE.set()
"""

_COUNTS_GUARDS = """
from pathlib import Path


def test_count_guards(request):
    files = [
        Path(plugin.__file__).resolve()
        for plugin in request.config.pluginmanager.get_plugins()
        if getattr(plugin, "__file__", None)
    ]
    print("GUARDS", files.count(Path({guard!r})))
"""

_SHORT_WATCH = """
import tests._leak_guard as guard

guard.LATE_EXIT_SECONDS = 1
"""

_HANGS_ON_A_THREAD = """
import threading

_NEVER = threading.Event()


def test_leaves_a_waiting_thread():
    threading.Thread(target=_NEVER.wait, name="never-ends").start()
"""

_INNER_RUN_KEEPS_THE_OUTER_DB = """
import asyncio

import aiosqlite

pytest_plugins = ["pytester"]


async def test_inner_run_leaves_the_outer_db_open(pytester, tmp_path):
    conn = await aiosqlite.connect(str(tmp_path / "outer.db"))
    try:
        pytester.makepyfile(test_nothing="def test_nothing():\\n    pass\\n")
        inner = pytester.runpytest_inprocess("-p", "tests._leak_guard")
        print("INNER_RET", int(inner.ret))
        await asyncio.wait_for(conn.execute("select 1"), 5)
        print("OUTER_DB_ALIVE")
    finally:
        await asyncio.wait_for(conn.close(), 5)
"""

_STDERR_CLOSED = """
import sys

import tests._leak_guard as guard

guard.LATE_EXIT_SECONDS = 1
_closed = open(__file__, encoding="utf-8")
_closed.close()
sys.__stderr__ = _closed
"""

_LEAVES_A_GRANDCHILD = """
import subprocess
import sys
import time
from pathlib import Path

HOLD = (
    "import fcntl, pathlib, sys, time\\n"
    "f = open(sys.argv[1], 'w')\\n"
    "fcntl.flock(f, fcntl.LOCK_EX)\\n"
    "pathlib.Path(sys.argv[1] + '.ready').touch()\\n"
    "time.sleep(15)\\n"
)


def test_leaves_a_grandchild():
    lock = {lock!r}
    subprocess.Popen(
        [sys.executable, "-c", HOLD, lock],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ready = Path(lock + ".ready")
    end = time.monotonic() + 10
    while not ready.exists():
        assert time.monotonic() < end, "손자 프로세스가 잠금을 쥐지 못했다"
        time.sleep(0.05)
"""

_INNER_RUN_THEN_OUTLIVES_THE_WATCH = """
import time

pytest_plugins = ["pytester"]


def test_inner_run_does_not_arm_the_watch(pytester):
    pytester.makepyfile(test_nothing="def test_nothing():\\n    pass\\n")
    assert pytester.runpytest_inprocess("-p", "tests._leak_guard").ret == 0
    time.sleep(2)
"""


@dataclass(frozen=True)
class Outcome:
    ret: int
    out: str
    err: str


def _run(root: Path, *args: str, conftest: bool = False) -> Outcome:
    """Run pytest in ``root`` as a child that cannot outlive ``SUBPROCESS_DEADLINE``."""
    (root / "pytest.ini").write_text("[pytest]\nasyncio_mode = auto\n", "utf-8")
    paths = [str(REPO), str(REPO / "src")]
    if conftest:
        paths.insert(0, str(REPO / "tests"))
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(paths))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider"]
    if conftest:
        command += ["-p", "conftest"]
    proc = subprocess.Popen(
        [*command, "--rootdir", str(root), "-q", *args],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=SUBPROCESS_DEADLINE)
    finally:
        _end_group(proc)
    return Outcome(proc.returncode, out, err)


def _end_group(proc: subprocess.Popen[str]) -> None:
    """하위 프로세스가 끝났어도 그 그룹에 남은 프로세스까지 끝낸다."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    if proc.returncode is None:
        proc.communicate()


def _lock_is_free(path: Path, seconds: float) -> bool:
    """``seconds`` 안에 ``path`` 의 배타 잠금을 얻으면 참이다(쥔 프로세스가 끝났다)."""
    end = time.monotonic() + seconds
    with path.open("a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.monotonic() >= end:
                    return False
                time.sleep(0.05)
                continue
            fcntl.flock(handle, fcntl.LOCK_UN)
            return True


def test_a_failed_test_that_leaves_the_db_open_ends_and_names_the_db(
    tmp_path: Path,
) -> None:
    (tmp_path / "test_leak.py").write_text(_LEAK_FAILS, "utf-8")

    outcome = _run(tmp_path, *GUARD)

    assert outcome.ret == pytest.ExitCode.TESTS_FAILED
    assert "닫히지 않은 DB 연결 2개" in outcome.err
    assert "fails.db" in outcome.err


def test_a_passing_test_that_keeps_the_db_open_fails_the_session(
    tmp_path: Path,
) -> None:
    (tmp_path / "test_leak.py").write_text(_LEAK_PASSES, "utf-8")

    outcome = _run(tmp_path, *GUARD)

    assert "1 passed" in outcome.out
    assert outcome.ret == pytest.ExitCode.TESTS_FAILED
    assert "kept.db" in outcome.err


def test_the_controller_reports_a_leak_found_in_a_worker(tmp_path: Path) -> None:
    (tmp_path / "test_leak.py").write_text(_LEAK_PASSES, "utf-8")

    outcome = _run(tmp_path, *GUARD, "-n", "2")

    assert "1 passed" in outcome.out
    assert outcome.ret == pytest.ExitCode.TESTS_FAILED
    assert "닫히지 않은 DB 연결 2개" in outcome.err
    assert "kept.db" in outcome.err


def test_a_session_without_a_leak_passes(tmp_path: Path) -> None:
    (tmp_path / "test_clean.py").write_text(_NO_LEAK, "utf-8")

    outcome = _run(tmp_path, *GUARD)

    assert "1 passed" in outcome.out
    assert outcome.ret == pytest.ExitCode.OK
    assert "닫히지 않은" not in outcome.err


def test_a_closed_db_whose_worker_ends_just_after_the_session_passes(
    tmp_path: Path,
) -> None:
    """닫은 연결의 일꾼이 세션의 끝보다 조금 늦게 끝나도 누수가 아니다.

    임시 conftest의 tryfirst ``pytest_sessionfinish``가 「닫혔지만 살아 있다」를 적고,
    일꾼은 갈고리(trylast)가 그 스레드를 ``join``할 때에야 풀린다.
    """
    conftest = _SLOW_WORKER_END.format(wait=5, hold=20, release_at="join")
    (tmp_path / "conftest.py").write_text(conftest, "utf-8")
    (tmp_path / "test_clean.py").write_text(_CLOSED_BUT_STILL_REFERENCED, "utf-8")

    outcome = _run(tmp_path, *GUARD, "-p", "no:xdist")

    assert "1 passed" in outcome.out
    assert "CLOSED_ALIVE 1" in outcome.err
    assert outcome.ret == pytest.ExitCode.OK, outcome.err
    assert "닫히지 않은" not in outcome.err


def test_a_closed_db_whose_worker_outlives_the_wait_fails_the_session(
    tmp_path: Path,
) -> None:
    """닫았는데 일꾼이 기다림의 기한 안에 끝나지 않으면 종료를 막으므로 누수다.

    일꾼은 갈고리가 판정한 뒤의 ``pytest_unconfigure``에서야 풀린다.
    """
    conftest = _SLOW_WORKER_END.format(wait=0.2, hold=20, release_at="unconfigure")
    (tmp_path / "conftest.py").write_text(conftest, "utf-8")
    (tmp_path / "test_clean.py").write_text(_CLOSED_BUT_STILL_REFERENCED, "utf-8")

    outcome = _run(tmp_path, *GUARD, "-p", "no:xdist")

    assert "1 passed" in outcome.out
    assert "CLOSED_ALIVE 1" in outcome.err
    assert outcome.ret == pytest.ExitCode.TESTS_FAILED
    assert "닫히지 않은 DB 연결 1개" in outcome.err
    assert "closed.db" in outcome.err


@pytest.mark.parametrize(
    ("args", "expected"),
    [((), 1), (GUARD, 1), (("-p", "no:ante_leak_guard"), 0)],
    ids=["conftest", "conftest-and-p", "disabled"],
)
def test_the_root_conftest_registers_the_guard_once(
    tmp_path: Path, args: tuple[str, ...], expected: int
) -> None:
    source = _COUNTS_GUARDS.format(guard=str(GUARD_FILE))
    (tmp_path / "test_count.py").write_text(source, "utf-8")

    outcome = _run(tmp_path, "-s", "-p", "no:xdist", *args, conftest=True)

    assert outcome.ret == pytest.ExitCode.OK, outcome.out
    assert f"GUARDS {expected}" in outcome.out


def test_the_private_aiosqlite_attributes_the_guard_reads_exist(
    tmp_path: Path,
) -> None:
    """aiosqlite의 판이 바뀌어 갈고리가 조용히 듣지 않게 되면 빨강이다."""
    guard = importlib.import_module("tests._leak_guard")
    path = tmp_path / "unstarted.db"
    conn = aiosqlite.connect(str(path))

    assert isinstance(conn._thread, threading.Thread)
    assert not conn._thread.is_alive()
    assert conn._running is True
    assert guard.db_path(conn) == str(path)


def test_the_guard_fails_loudly_without_the_closed_attribute(tmp_path: Path) -> None:
    """살아 있는 연결에서 닫혔음을 아는 속성이 사라지면 예외로 드러난다."""
    guard = importlib.import_module("tests._leak_guard")
    conn = aiosqlite.connect(str(tmp_path / "unstarted.db"))
    release = threading.Event()
    conn._thread = threading.Thread(target=release.wait, args=(SUBPROCESS_DEADLINE,))
    del conn._running
    conn._thread.start()
    try:
        with pytest.raises(AttributeError, match="_running"):
            guard.holds_the_exit(conn)
    finally:
        release.set()
        conn._thread.join(SUBPROCESS_DEADLINE)


def test_the_watch_ends_an_exit_that_waits_on_a_thread(tmp_path: Path) -> None:
    (tmp_path / "conftest.py").write_text(_SHORT_WATCH, "utf-8")
    (tmp_path / "test_hang.py").write_text(_HANGS_ON_A_THREAD, "utf-8")

    outcome = _run(tmp_path, *GUARD, "-p", "no:xdist")

    assert "1 passed" in outcome.out
    assert outcome.ret == 1
    assert "Timeout (0:00:01)!" in outcome.err


def test_an_inner_in_process_run_does_not_cut_the_outer_process(
    tmp_path: Path,
) -> None:
    (tmp_path / "conftest.py").write_text(_SHORT_WATCH, "utf-8")
    (tmp_path / "test_outer.py").write_text(_INNER_RUN_THEN_OUTLIVES_THE_WATCH, "utf-8")

    outcome = _run(tmp_path, *GUARD, "-p", "no:xdist")

    assert "1 passed" in outcome.out
    assert outcome.ret == pytest.ExitCode.OK
    assert "Timeout" not in outcome.err


def test_an_inner_in_process_run_leaves_the_outer_db_alone(tmp_path: Path) -> None:
    """안쪽 실행에 실린 갈고리는 아무것도 하지 않는다(바깥의 연결을 멈추지 않는다)."""
    (tmp_path / "test_outer.py").write_text(_INNER_RUN_KEEPS_THE_OUTER_DB, "utf-8")

    outcome = _run(tmp_path, *GUARD, "-p", "no:xdist", "-s")

    assert "INNER_RET 0" in outcome.out, outcome.out
    assert "OUTER_DB_ALIVE" in outcome.out, outcome.out
    assert outcome.ret == pytest.ExitCode.OK, outcome.out


def test_the_watch_still_ends_the_exit_when_the_first_stream_is_unusable(
    tmp_path: Path,
) -> None:
    """감시를 거는 자리의 첫 출력이 닫혀 있어도 감시가 빠지지 않는다."""
    (tmp_path / "conftest.py").write_text(_STDERR_CLOSED, "utf-8")
    (tmp_path / "test_hang.py").write_text(_HANGS_ON_A_THREAD, "utf-8")

    outcome = _run(tmp_path, *GUARD, "-p", "no:xdist")

    assert "1 passed" in outcome.out
    assert outcome.ret == 1
    assert "Timeout (0:00:01)!" in outcome.err


def test_the_db_path_falls_back_to_the_repr_on_an_empty_closure(
    tmp_path: Path,
) -> None:
    """연결을 만든 함수의 닫힘이 비어 있어도 경로의 읽기가 갈고리를 멈추지 않는다."""
    guard = importlib.import_module("tests._leak_guard")
    conn = aiosqlite.connect(str(tmp_path / "unstarted.db"))

    def _empty_cell() -> Any:
        def connector() -> Any:
            return database

        return connector
        database = None  # noqa: F841 — 닿지 않는 대입이 빈 닫힘을 만든다

    conn._connector = _empty_cell()

    assert guard.db_path(conn) == repr(conn)


def test_the_child_group_is_ended_even_after_the_child_exits(tmp_path: Path) -> None:
    """하위 pytest가 끝난 뒤에도 그 그룹에 남은 손자 프로세스를 끝낸다."""
    lock = tmp_path / "grandchild.lock"
    source = _LEAVES_A_GRANDCHILD.format(lock=str(lock))
    (tmp_path / "test_grandchild.py").write_text(source, "utf-8")

    outcome = _run(tmp_path, "-p", "no:xdist")

    assert "1 passed" in outcome.out, outcome.out
    assert _lock_is_free(lock, 5.0), "끝난 하위 pytest의 그룹에 손자가 남았다"
