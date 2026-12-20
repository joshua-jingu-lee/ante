"""세션의 끝에 닫히지 않은 DB 연결을 멈추고 세션을 실패로 만드는 플러그인 (#3694).

aiosqlite의 일꾼 스레드는 데몬이 아니어서, 남으면 인터프리터의 종료가 그 스레드를
끝없이 기다린다. 그래서 세션의 끝(``pytest_sessionfinish``)에서 일꾼이 살아 있는
연결을 찾아 멈추고 DB의 경로를 적는다. 이미 닫힌 연결은 일꾼이 끝나기를
``CLOSED_JOIN_SECONDS``까지 기다린 뒤에도 살아 있을 때만 센다. 병렬 실행의
일꾼은 그 목록을 ``workeroutput``으로 조종자에게 넘기고, 조종자가 모아 적고
세션을 실패로 만든다.

그래도 종료가 다른 스레드를 기다리며 멈추면, 인터프리터가 스레드를 기다리기 시작할
때 건 감시가 ``LATE_EXIT_SECONDS`` 뒤에 스택을 덤프하고 종료 코드 1로 끝낸다. 감시는
스레드의 기다림을 마친 정상의 종료에서 풀린다. 감시의 첫 출력을 쓸 수 없으면 다음
출력으로 건다. 같은 프로세스에서 pytest를 다시 부르는 안쪽 실행(pytester)에서는
갈고리가 아무것도 하지 않는다 — 연결을 찾는 일이 프로세스 전체를 보기 때문이다.

루트 conftest가 이 파일을 경로로 읽어 ``ante_leak_guard``로 등록한다
(``-p no:ante_leak_guard``로 끈다). 하위 프로세스는 ``-p tests._leak_guard``로 싣는다.
"""

from __future__ import annotations

import atexit
import faulthandler
import gc
import inspect
import os
import sys
import threading
from typing import Any

import _pytest.main
import aiosqlite
import pytest

LATE_EXIT_SECONDS = 60
JOIN_SECONDS = 5
CLOSED_JOIN_SECONDS = 5
WORKER_KEY = "ante_leaked_db_connections"
_FROM_WORKERS: list[str] = []
_WATCH_REGISTERED = False


def db_path(conn: aiosqlite.Connection) -> str:
    """연결을 만든 ``aiosqlite.connect``의 DB 인자를 읽는다(없으면 연결의 repr)."""
    try:
        found = inspect.getclosurevars(conn._connector).nonlocals.get("database")
    except (AttributeError, TypeError, ValueError):
        found = None
    return repr(conn) if found is None else str(found)


def holds_the_exit(conn: aiosqlite.Connection) -> bool:
    """일꾼이 살아 있으면 참이다. 닫힌 연결은 일꾼의 끝을 잠깐 기다린 뒤에 본다.

    ``close()``는 멈춤의 결과까지 기다리고 돌아오지만, 일꾼은 그 뒤에 루프를
    빠져나가는 중이라 닫은 직후에 잠깐 살아 있다. 닫혔음은 ``stop()``이 내리는
    ``_running``으로 안다(살아 있는 연결에서 없으면 ``AttributeError``).
    """
    if not conn._thread.is_alive():
        return False
    if not conn._running:
        conn._thread.join(CLOSED_JOIN_SECONDS)
    return conn._thread.is_alive()


def _open_connections() -> list[aiosqlite.Connection]:
    return [
        obj
        for obj in gc.get_objects()
        if issubclass(type(obj), aiosqlite.Connection) and holds_the_exit(obj)
    ]


def stop_leaked() -> list[str]:
    """일꾼이 살아 있는 연결을 멈추고 기다린 뒤 그 DB 경로의 목록을 낸다."""
    leaked = _open_connections()
    paths = [db_path(conn) for conn in leaked]
    for conn in leaked:
        conn.stop()
    for conn in leaked:
        conn._thread.join(JOIN_SECONDS)
    return paths


def nested_run() -> bool:
    """같은 프로세스의 바깥 pytest 세션 안에서 도는 안쪽 실행이면 참이다."""
    session_code = _pytest.main.wrap_session.__code__
    frame = sys._getframe()
    sessions = 0
    while frame is not None:
        sessions += frame.f_code is session_code
        frame = frame.f_back
    return sessions > 1


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: Any) -> None:
    output = getattr(node, "workeroutput", None) or {}
    _FROM_WORKERS.extend(output.get(WORKER_KEY, []))


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if nested_run():
        return
    paths = stop_leaked()
    config = session.config
    if hasattr(config, "workerinput"):
        config.workeroutput[WORKER_KEY] = paths
        return
    paths = _FROM_WORKERS + paths
    _FROM_WORKERS.clear()
    if not paths:
        return
    lines = ["", f"닫히지 않은 DB 연결 {len(paths)}개를 세션의 끝에서 멈췄다 (#3694):"]
    lines += [f"  {path}" for path in paths]
    sys.stderr.write("\n".join(lines) + "\n")
    if session.exitstatus == 0:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def _arm_watch() -> None:
    """감시를 건다. 출력을 쓸 수 없으면 다음 출력으로, 끝에는 버리는 출력으로 건다."""
    for stream in (sys.__stderr__, sys.stderr, 2):
        try:
            faulthandler.dump_traceback_later(LATE_EXIT_SECONDS, exit=True, file=stream)
            return
        except (AttributeError, OSError, TypeError, ValueError):
            continue
    sink = os.open(os.devnull, os.O_WRONLY)
    faulthandler.dump_traceback_later(LATE_EXIT_SECONDS, exit=True, file=sink)


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config: pytest.Config) -> None:
    global _WATCH_REGISTERED
    if _WATCH_REGISTERED or nested_run():
        return
    _WATCH_REGISTERED = True
    threading._register_atexit(_arm_watch)  # type: ignore[attr-defined]
    atexit.register(faulthandler.cancel_dump_traceback_later)
