"""테스트 세션의 두 갈고리(#3694)를 잠근다: 닫히지 않은 DB 연결과 봇의 상한·기한의 경고.

닫히지 않은 DB 연결이 있어도 pytest가 끝나고 실패로 보고되는지를 본다.

갈고리는 세션의 끝과 인터프리터의 종료에서 듣는다. 그래서 칸마다 하위 pytest
프로세스에 ``-p tests._leak_guard``(또는 루트 conftest)를 싣고 결과를 본다. 하위
프로세스의 그룹은 ``finally``에서 늘 끝낸다(하위가 먼저 끝났어도 남은 손자까지).

봇의 경고의 검사는 같은 프로세스의 안쪽 실행(``pytester.inline_run``)에 바깥이 실은
검사의 모듈을 넘겨 본다. 안쪽 실행이 낸 경고는 안쪽의 칸이 받는다.
"""

from __future__ import annotations

import ast
import fcntl
import importlib
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import aiosqlite
import pytest

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parents[2]
GUARD_FILE = REPO / "tests" / "_leak_guard.py"
GUARD = ("-p", "tests._leak_guard")
SUBPROCESS_DEADLINE = 30
CHECK_FILE = REPO / "tests" / "_bot_deadline_check.py"
CHECK = ("-p", "tests._bot_deadline_check")
BOT_SRC = REPO / "src" / "ante" / "bot"
FAKES_FILE = REPO / "tests" / "unit" / "_bot_supervisor_fakes.py"

EXPECTED_PHRASES = {
    "봇 종료 — 상한 %s초 안에 끝나지 않은 태스크 %d개: %s": "cap",
    "봇 종료 — 상한 안에 가라앉지 않은 봇이 있다": "cap",
    "봇 종료 — 상한 안에 끝나지 않은 정리를 두고 돌아간다": "cap",
    "봇 정리 단계 버림: %s %s": "step",
    "봇 편집 버림: %s": "step",
    "봇 편집이 기한을 넘김: %s": "step",
    "봇 스탑 주문 만료가 기한을 넘김: %s": "step",
    "봇 닫힌 채 멈춤의 %s가 기한을 넘김: %s": "step",
}
DEADLINE_WORDS = re.compile("상한|기한|단계 버림|편집 버림")
WAKERS = {"fire_cap": "cap", "wake_including_deadlines": "step"}
INNER_ARGS = ("-p", "no:cacheprovider", "-p", "no:asyncio")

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


def _bot_warnings() -> dict[str, str]:
    """``src/ante/bot`` 의 ``logger.warning`` 의 첫 인자(문자열)와 그 자리."""
    found: dict[str, str] = {}
    for path in sorted(BOT_SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "warning"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "logger"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                continue
            found[node.args[0].value] = f"{path.relative_to(REPO)}:{node.lineno}"
    return found


def _check(request: pytest.FixtureRequest) -> ModuleType:
    """이 세션에 실린 검사의 모듈(이름이 아니라 파일로 찾는다)."""
    for plugin in request.config.pluginmanager.get_plugins():
        file = getattr(plugin, "__file__", None)
        if file and Path(file).resolve() == CHECK_FILE:
            assert isinstance(plugin, ModuleType)
            return plugin
    raise AssertionError(f"검사가 실리지 않았다: {CHECK_FILE}")


def _phases(reprec: Any) -> dict[tuple[str, str], str]:
    reports = reprec.getreports("pytest_runtest_logreport")
    return {(r.nodeid.split("::")[-1], r.when): r.outcome for r in reports}


def test_the_check_catches_exactly_the_cap_and_step_warnings_of_ante_bot(
    request: pytest.FixtureRequest,
) -> None:
    """검사가 잡는 문구가 ``src/ante/bot`` 의 상한과 기한의 경고 여덟과 같다."""
    found = _bot_warnings()
    deadline = {t for t in found if DEADLINE_WORDS.search(t)}

    assert len(found) > len(EXPECTED_PHRASES), "경고를 읽지 못했다"
    assert sorted(set(EXPECTED_PHRASES) - set(found)) == []
    assert sorted(deadline - set(EXPECTED_PHRASES)) == []
    assert dict(_check(request).PHRASES) == EXPECTED_PHRASES


_PHRASE_CELLS = """
import logging

import pytest

LOG = logging.getLogger("ante.bot.manager")
PHRASE = {phrase!r}
ARGS = {args!r}


@pytest.fixture
def late():
    yield
    LOG.warning(PHRASE, *ARGS)


def test_unmarked():
    LOG.warning(PHRASE, *ARGS)


@pytest.mark.deadline_fact({kind!r}, "그 사실을 시험한다")
def test_marked():
    LOG.warning(PHRASE, *ARGS)


@pytest.mark.deadline_fact({other!r}, "다른 종류의 사실")
def test_marked_with_the_other_kind():
    LOG.warning(PHRASE, *ARGS)


@pytest.mark.deadline_fact({other!r}, "다른 종류의 사실")
@pytest.mark.deadline_fact({kind!r}, "그 사실도 시험한다")
def test_marked_with_both_kinds():
    LOG.warning(PHRASE, *ARGS)


def test_in_a_fixture_teardown(late):
    pass


def test_below_warning_is_not_counted():
    LOG.info(PHRASE, *ARGS)


def test_another_logger_is_not_counted():
    logging.getLogger("ante.cli").warning(PHRASE, *ARGS)


def test_quiet():
    pass
"""


@pytest.mark.parametrize(
    "phrase",
    list(EXPECTED_PHRASES),
    ids=[f"{kind}-{i}" for i, kind in enumerate(EXPECTED_PHRASES.values())],
)
def test_each_phrase_fails_an_unmarked_or_wrongly_marked_cell(
    pytester: pytest.Pytester, request: pytest.FixtureRequest, phrase: str
) -> None:
    kind = EXPECTED_PHRASES[phrase]
    other = "step" if kind == "cap" else "cap"
    args = tuple(1 for _ in range(phrase.count("%")))
    source = _PHRASE_CELLS.format(phrase=phrase, args=args, kind=kind, other=other)
    pytester.makepyfile(test_inner=source)

    reprec = pytester.inline_run(*INNER_ARGS, plugins=[_check(request)])

    phases = _phases(reprec)
    failed = {name for (name, _), out in phases.items() if out == "failed"}
    assert ("test_quiet", "teardown") in phases
    assert failed == {
        "test_unmarked",
        "test_marked_with_the_other_kind",
        "test_in_a_fixture_teardown",
    }
    assert all(
        phases[(name, "teardown")] == "failed" and phases[(name, "call")] == "passed"
        for name in failed
    )
    [report] = [
        r
        for r in reprec.getreports("pytest_runtest_logreport")
        if r.nodeid.endswith("::test_unmarked") and r.when == "teardown"
    ]
    assert phrase.split("%")[0].strip() in report.longreprtext
    assert kind in report.longreprtext


_BAD_MARKS = """
import pytest


@pytest.mark.deadline_fact("cap")
def test_without_a_reason():
    pass


@pytest.mark.deadline_fact("sleep", "그런 종류는 없다")
def test_with_an_unknown_kind():
    pass


@pytest.mark.deadline_fact("step", "")
def test_with_an_empty_reason():
    pass


@pytest.mark.deadline_fact("step", "까닭", "남는 인자")
def test_with_an_extra_argument():
    pass


@pytest.mark.deadline_fact("step", "까닭")
def test_with_a_good_mark():
    pass
"""


def test_a_mark_needs_a_known_kind_and_a_reason(
    pytester: pytest.Pytester, request: pytest.FixtureRequest
) -> None:
    pytester.makepyfile(test_inner=_BAD_MARKS)

    reprec = pytester.inline_run(*INNER_ARGS, plugins=[_check(request)])

    phases = _phases(reprec)
    setups = {name: out for (name, when), out in phases.items() if when == "setup"}
    assert setups == {
        "test_without_a_reason": "failed",
        "test_with_an_unknown_kind": "failed",
        "test_with_an_empty_reason": "failed",
        "test_with_an_extra_argument": "failed",
        "test_with_a_good_mark": "passed",
    }


_BLINDED = """
import logging

import pytest

ROOT = logging.getLogger("ante.bot")
CHILD = logging.getLogger("ante.bot.manager")


@pytest.fixture
def restore():
    yield
    logging.disable(logging.NOTSET)
    for logger in (ROOT, CHILD):
        logger.setLevel(logging.NOTSET)
        logger.propagate = True
        logger.disabled = False


@pytest.mark.deadline_fact("step", "표지가 있어도 볼 수 없으면 오류다")
def test_blinded(restore):
    {blind}
    CHILD.warning("봇 편집 버림: %s", "bot-1")


def test_quiet():
    pass
"""


def _blinded_phases(
    pytester: pytest.Pytester, request: pytest.FixtureRequest, blind: str
) -> tuple[dict[tuple[str, str], str], str]:
    pytester.makepyfile(test_inner=_BLINDED.format(blind=blind))
    reprec = pytester.inline_run(*INNER_ARGS, plugins=[_check(request)])
    [report] = [
        r
        for r in reprec.getreports("pytest_runtest_logreport")
        if r.nodeid.endswith("::test_blinded") and r.when == "teardown"
    ]
    return _phases(reprec), report.longreprtext


@pytest.mark.parametrize(
    "blind",
    [
        "ROOT.setLevel(logging.ERROR)",
        "CHILD.setLevel(logging.ERROR)",
        "logging.disable(logging.WARNING)",
    ],
    ids=["bot-level", "child-level", "logging-disable"],
)
def test_a_cell_that_raises_the_bot_log_level_fails(
    pytester: pytest.Pytester, request: pytest.FixtureRequest, blind: str
) -> None:
    """봇의 로거가 경고를 내보내지 못하게 수준을 올린 칸은 오류다(검사가 볼 수 없다)."""
    phases, text = _blinded_phases(pytester, request, blind)

    assert phases[("test_quiet", "teardown")] == "passed"
    assert phases[("test_blinded", "call")] == "passed"
    assert phases[("test_blinded", "teardown")] == "failed"
    assert "볼 수 없게 됐다" in text


@pytest.mark.parametrize(
    "blind",
    ["CHILD.propagate = False", "CHILD.disabled = True", "ROOT.disabled = True"],
    ids=["child-propagate", "child-disabled", "bot-disabled"],
)
def test_a_cell_that_cuts_off_a_bot_logger_fails(
    pytester: pytest.Pytester, request: pytest.FixtureRequest, blind: str
) -> None:
    """봇의 로거의 전파를 끄거나 로거를 끈 칸은 오류다(검사가 볼 수 없다)."""
    phases, text = _blinded_phases(pytester, request, blind)

    assert phases[("test_quiet", "teardown")] == "passed"
    assert phases[("test_blinded", "call")] == "passed"
    assert phases[("test_blinded", "teardown")] == "failed"
    assert "볼 수 없게 됐다" in text


Owner = ast.FunctionDef | ast.AsyncFunctionDef


def _enclosing_tests(tree: ast.Module) -> dict[int, Owner]:
    """줄마다 그 줄을 품은 ``test_`` 함수(모듈의 함수나 클래스의 메서드)."""
    owners: dict[int, Owner] = {}
    tops: list[ast.stmt] = list(tree.body)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            tops.extend(node.body)
    for node in tops:
        if isinstance(node, Owner) and node.name.startswith("test_"):
            for line in range(node.lineno, (node.end_lineno or node.lineno) + 1):
                owners[line] = node
    return owners


def _marked_kinds(func: Owner) -> set[str]:
    kinds: set[str] = set()
    for decorator in func.decorator_list:
        if (
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr == "deadline_fact"
            and decorator.args
            and isinstance(decorator.args[0], ast.Constant)
        ):
            kinds.add(str(decorator.args[0].value))
    return kinds


def test_the_deadline_wakers_are_called_only_in_tests_marked_with_their_kind() -> None:
    """``fire_cap`` 은 상한의, ``wake_including_deadlines`` 는 기한의 표지가 붙은
    테스트 함수 안에서만 불린다(틀이나 도우미가 부르면 그 경고가 가려진다)."""
    defined = {
        node.name
        for node in ast.walk(ast.parse(FAKES_FILE.read_text("utf-8")))
        if isinstance(node, ast.FunctionDef)
    }
    assert set(WAKERS) <= defined
    calls = 0
    wrong: list[str] = []
    for path in sorted((REPO / "tests").rglob("*.py")):
        source = path.read_text("utf-8")
        if not any(name in source for name in WAKERS):
            continue
        tree = ast.parse(source)
        owners = _enclosing_tests(tree)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in WAKERS
            ):
                continue
            calls += 1
            owner = owners.get(node.lineno)
            if owner is None or WAKERS[node.func.attr] not in _marked_kinds(owner):
                wrong.append(f"{path.relative_to(REPO)}:{node.lineno}")
    assert calls > 0
    assert wrong == []


@pytest.mark.parametrize(
    ("args", "expected"),
    [((), 1), (CHECK, 1), (("-p", "no:ante_deadline_check"), 0)],
    ids=["conftest", "conftest-and-p", "disabled"],
)
def test_the_root_conftest_registers_the_deadline_check_once(
    tmp_path: Path, args: tuple[str, ...], expected: int
) -> None:
    source = _COUNTS_GUARDS.format(guard=str(CHECK_FILE))
    (tmp_path / "test_count.py").write_text(source, "utf-8")

    outcome = _run(tmp_path, "-s", "-p", "no:xdist", *args, conftest=True)

    assert outcome.ret == pytest.ExitCode.OK, outcome.out
    assert f"GUARDS {expected}" in outcome.out
