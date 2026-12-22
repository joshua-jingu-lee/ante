"""CLI의 서버 실행 판정: 실행 잠금, PID 파일, 소켓의 응답 (#3191).

``os.kill`` 은 모두 기록만 하는 모의다. 어떤 프로세스에도 신호를 보내지 않는다.
잠금은 임시 디렉터리의 실제 ``flock``이다. ``flock``은 열린 파일에 붙으므로 같은
프로세스의 다른 기술자가 다른 프로세스의 서버를 대신한다.
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import os
import shutil
import signal
import socket
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner, Result

from ante.cli.main import cli
from ante.config import Config
from ante.member.models import Member, MemberRole, MemberType

_OTHER = 2_147_483_646
_DEAD = 2_147_483_645
_DENIED = 2_147_483_644

_MASTER = Member(
    member_id="server-state-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Server State Master",
    status="active",
    scopes=[],
)


class KillLog:
    """``os.kill`` 의 모의. 부른 것을 적기만 한다."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, int]] = []

    def __call__(self, pid: int, sig: int) -> None:
        self.calls.append((pid, sig))
        if pid == _DEAD:
            raise ProcessLookupError(errno.ESRCH, "No such process")
        if pid == _DENIED:
            raise PermissionError(errno.EPERM, "Operation not permitted")

    @property
    def sent(self) -> list[tuple[int, int]]:
        return [call for call in self.calls if call[1] != 0]


class Env:
    """임시 설정 디렉터리 하나와 그 안의 PID 파일, 잠금 파일, 소켓."""

    def __init__(self, root: Path, sockets: Path) -> None:
        self.root = root
        self.run = root / "run"
        self.run.mkdir(parents=True)
        self.pid_file = self.run / "ante.pid"
        self.lock_file = self.run / "ante.pid.lock"
        self.marker = self.run / ".starting"
        self.socket = sockets / "a.sock"
        self.kill = KillLog()
        (root / "system.toml").write_text(
            f'[runtime]\nsocket_path = "{self.socket}"\n', encoding="utf-8"
        )

    @property
    def config(self) -> Config:
        return Config.load(config_dir=self.root)

    def write_pid(self, kind: str) -> None:
        value = _pid_text(kind)
        if value is None:
            self.pid_file.unlink(missing_ok=True)
        else:
            self.pid_file.write_text(value)


def _pid_text(kind: str) -> str | None:
    return {
        "none": None,
        "self": str(os.getpid()),
        "other": str(_OTHER),
        "dead": str(_DEAD),
        "denied": str(_DENIED),
        "zero": "0",
        "negative": "-1",
        "broken": "not-a-pid",
    }[kind]


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """유닉스 소켓의 경로 길이 제한(macOS 104바이트)보다 짧은 임시 디렉터리."""
    path = Path(tempfile.mkdtemp(prefix="ante-", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path)


@pytest.fixture
def env(
    tmp_path: Path, short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Env]:
    made = Env(tmp_path / "config", short_dir)
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(made.root))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    with patch("os.kill", side_effect=made.kill):
        yield made


@contextmanager
def _flocked(path: Path, mode: int) -> Iterator[None]:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


@contextmanager
def _lock_state(env: Env, kind: str) -> Iterator[None]:
    """잠금의 세 상태: 쥠, 없음, 확인할 수 없음(링크인 잠금 파일)."""
    if kind == "held":
        with _flocked(env.lock_file, fcntl.LOCK_EX):
            yield
    elif kind == "unknown":
        env.lock_file.symlink_to(env.run / "elsewhere")
        try:
            yield
        finally:
            env.lock_file.unlink()
    else:
        yield


@contextmanager
def _listening(path: Path) -> Iterator[None]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))
        server.listen(8)
        try:
            yield
        finally:
            path.unlink(missing_ok=True)


def _leave_stale_socket(path: Path) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))


@contextmanager
def _socket_state(path: Path, kind: str) -> Iterator[None]:
    if kind == "listening":
        with _listening(path):
            yield
        return
    if kind == "stale":
        _leave_stale_socket(path)
    elif kind == "file":
        path.write_bytes(b"not a socket")
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def _set_member(ctx: Any) -> None:
    ctx.obj = ctx.obj or {}
    ctx.obj["member"] = _MASTER


def _invoke(args: list[str], *, mode: str = "json", mocks: Any = ()) -> Result:
    with ExitStack() as stack:
        stack.enter_context(
            patch("ante.cli.main.authenticate_member", side_effect=_set_member)
        )
        for mock in mocks:
            stack.enter_context(mock)
        return CliRunner(mix_stderr=False).invoke(cli, ["--format", mode, *args])


def _code(result: Result) -> str:
    assert result.exit_code == 1, (result.stdout, result.stderr, result.exception)
    body = json.loads(result.stdout)
    assert body["status"] == "error"
    return str(body["code"])


def _start() -> str:
    """``system start`` 의 결과. 서버를 띄우려 했으면 ``pass``."""
    done = MagicMock(returncode=0)
    with patch("ante.cli.commands.system.subprocess.run", return_value=done) as spawned:
        result = _invoke(["system", "start"])
    if result.exit_code == 0:
        spawned.assert_called_once()
        return "pass"
    spawned.assert_not_called()
    return _code(result)


def _stop() -> str:
    """``system stop`` 의 결과. 성공이면 ``sent``."""
    result = _invoke(["system", "stop"])
    return "sent" if result.exit_code == 0 else _code(result)


def _update() -> str:
    """``update --yes`` 의 결과. 실행 판정을 지나 버전을 조회했으면 ``pass``."""
    touched = {
        "ante.db.backup.backup_db": MagicMock(),
        "ante.update.executor.pip_upgrade": MagicMock(),
        "ante.update.executor.snapshot_dependencies": MagicMock(),
        "ante.update.executor.run_post_update_migrations": MagicMock(),
        "ante.update.executor.rollback_update": MagicMock(),
    }
    latest = MagicMock(return_value=None)
    result = _invoke(
        ["update", "--yes"],
        mocks=[
            *(patch(target, mock) for target, mock in touched.items()),
            patch("ante.update.checker.get_current_version", return_value="1.0.0"),
            patch("ante.update.checker.get_latest_version", latest),
        ],
    )
    for mock in touched.values():
        mock.assert_not_called()
    code = _code(result)
    if code == "UPDATE_CHECK_FAILED":
        latest.assert_called_once()
        return "pass"
    latest.assert_not_called()
    return code


def _guard() -> bool | str:
    """cold-path guard의 답. 확인할 수 없으면 ``error``."""
    from ante.cli.cold_path import is_active_runtime

    try:
        return is_active_runtime()
    except OSError:
        return "error"


# ── 바뀌는 동작의 표: 열두 행, 실제 잠금과 실제 소켓 ────────────────────────

_REFUSED = ("ALREADY_RUNNING", "UPDATE_SERVER_RUNNING")
_PASSED = ("pass", "pass")
_ERROR = ("EXECUTION_ERROR", "EXECUTION_ERROR")
_TERM = signal.SIGTERM

# (잠금, PID 파일의 값, 소켓, start와 update, stop, stop이 보낸 신호,
#  stop 뒤 PID 파일이 남는가, guard)
_ROWS = [
    pytest.param(
        "none", "none", "stale", _PASSED, "PID_NOT_FOUND", [], False, False, id="01"
    ),
    pytest.param(
        "none", "self", "stale", _PASSED, "PROCESS_NOT_FOUND", [], False, False, id="02"
    ),
    pytest.param(
        "none",
        "self",
        "listening",
        _REFUSED,
        "SERVER_PID_UNREACHABLE",
        [],
        True,
        True,
        id="03",
    ),
    pytest.param(
        "none",
        "other",
        "stale",
        _REFUSED,
        "sent",
        [(_OTHER, _TERM)],
        True,
        True,
        id="04",
    ),
    pytest.param(
        "none", "dead", "stale", _PASSED, "PROCESS_NOT_FOUND", [], False, False, id="05"
    ),
    pytest.param(
        "none",
        "denied",
        "stale",
        _REFUSED,
        "EXECUTION_ERROR",
        [(_DENIED, _TERM)],
        True,
        True,
        id="06",
    ),
    pytest.param(
        "held", "none", "absent", _REFUSED, "PID_NOT_FOUND", [], False, True, id="07"
    ),
    pytest.param(
        "held",
        "self",
        "absent",
        _REFUSED,
        "SERVER_PID_UNREACHABLE",
        [],
        True,
        True,
        id="08",
    ),
    pytest.param(
        "held",
        "other",
        "absent",
        _REFUSED,
        "sent",
        [(_OTHER, _TERM)],
        True,
        True,
        id="09",
    ),
    pytest.param(
        "held",
        "dead",
        "absent",
        _REFUSED,
        "SERVER_PID_UNREACHABLE",
        [],
        True,
        True,
        id="10",
    ),
    pytest.param(
        "held",
        "denied",
        "absent",
        _REFUSED,
        "EXECUTION_ERROR",
        [(_DENIED, _TERM)],
        True,
        True,
        id="11",
    ),
    *(
        pytest.param(
            "unknown",
            pid,
            "stale",
            _ERROR,
            "EXECUTION_ERROR",
            [],
            pid != "none",
            "error",
            id=f"12-{pid}",
        )
        for pid in ("none", "self", "other", "dead", "denied")
    ),
]


@pytest.mark.parametrize(
    ("lock", "pid", "sock", "gates", "stop", "sent", "kept", "guard"), _ROWS
)
def test_behaviour_table(
    env: Env,
    lock: str,
    pid: str,
    sock: str,
    gates: tuple[str, str],
    stop: str,
    sent: list[tuple[int, int]],
    kept: bool,
    guard: bool | str,
) -> None:
    env.write_pid(pid)
    with _lock_state(env, lock), _socket_state(env.socket, sock):
        assert (_start(), _update()) == gates
        assert _guard() == guard
        assert env.kill.sent == []
        assert _stop() == stop
        assert env.kill.sent == sent
        assert env.pid_file.exists() is kept
        if kept:
            assert env.pid_file.read_text() == _pid_text(pid)


@pytest.mark.parametrize("sock", ["absent", "stale", "file"])
def test_own_pid_without_an_answering_server_is_stopped(env: Env, sock: str) -> None:
    """낡은 PID 파일의 값이 자기 PID여도 응답하는 서버가 없으면 멈춘 것이다."""
    env.write_pid("self")
    with _socket_state(env.socket, sock):
        assert (_start(), _update(), _guard()) == ("pass", "pass", False)
        assert _stop() == "PROCESS_NOT_FOUND"
    assert env.kill.sent == []
    assert not env.pid_file.exists()


@pytest.mark.parametrize("pid", ["other", "denied"])
@pytest.mark.parametrize(
    ("sock", "marker", "expected"),
    [
        ("absent", None, False),
        ("absent", "other-pid", False),
        ("absent", "same-pid", True),
        ("stale", None, True),
        ("file", None, True),
    ],
)
def test_guard_needs_socket_or_marker_without_the_lock(
    env: Env, pid: str, sock: str, marker: str | None, expected: bool
) -> None:
    """잠금이 없고 PID가 살아 있으면 소켓 파일이나 같은 PID의 시작 표식을 본다."""
    env.write_pid(pid)
    if marker is not None:
        same = _pid_text(pid)
        env.marker.write_text(str(same) if marker == "same-pid" else "17")
    with _socket_state(env.socket, sock):
        assert _guard() is expected


@pytest.mark.parametrize("sock", ["absent", "stale", "listening"])
@pytest.mark.parametrize("pid", ["none", "self", "other", "dead", "denied"])
def test_held_lock_refuses_whatever_the_pid_file_says(
    env: Env, pid: str, sock: str
) -> None:
    """잠금을 누가 쥔 동안에는 PID 파일의 값과 무관하게 거부한다."""
    env.write_pid(pid)
    with _flocked(env.lock_file, fcntl.LOCK_EX), _socket_state(env.socket, sock):
        assert _update() == "UPDATE_SERVER_RUNNING"
        assert _start() == "ALREADY_RUNNING"
        assert _guard() is True


# ── 판정의 전수: 잠금 셋, PID 다섯, 소켓의 응답 셋 ──────────────────────────

# (잠금, PID, 소켓의 응답): (start, update, stop, 신호를 받는 PID, PID 파일이 남는가,
#                          guard, 소켓을 확인했는가)
_AR = "ALREADY_RUNNING"
_UR = "UPDATE_SERVER_RUNNING"
_EE = "EXECUTION_ERROR"
_NOPID = "PID_NOT_FOUND"
_NOPROC = "PROCESS_NOT_FOUND"
_UNREACH = "SERVER_PID_UNREACHABLE"
_MATRIX: dict[tuple[str, str, str], tuple[Any, ...]] = {
    ("none", "none", "yes"): ("pass", "pass", _NOPID, None, False, False, False),
    ("none", "none", "no"): ("pass", "pass", _NOPID, None, False, False, False),
    ("none", "none", "error"): ("pass", "pass", _NOPID, None, False, False, False),
    ("none", "self", "yes"): (_AR, _UR, _UNREACH, None, True, True, True),
    ("none", "self", "no"): ("pass", "pass", _NOPROC, None, False, False, True),
    ("none", "self", "error"): (_EE, _EE, _EE, None, True, "error", True),
    ("none", "other", "yes"): (_AR, _UR, "sent", _OTHER, True, True, False),
    ("none", "other", "no"): (_AR, _UR, "sent", _OTHER, True, True, False),
    ("none", "other", "error"): (_AR, _UR, "sent", _OTHER, True, True, False),
    ("none", "dead", "yes"): ("pass", "pass", _NOPROC, None, False, False, False),
    ("none", "dead", "no"): ("pass", "pass", _NOPROC, None, False, False, False),
    ("none", "dead", "error"): ("pass", "pass", _NOPROC, None, False, False, False),
    ("none", "denied", "yes"): (_AR, _UR, _EE, _DENIED, True, True, False),
    ("none", "denied", "no"): (_AR, _UR, _EE, _DENIED, True, True, False),
    ("none", "denied", "error"): (_AR, _UR, _EE, _DENIED, True, True, False),
    ("held", "none", "yes"): (_AR, _UR, _NOPID, None, False, True, False),
    ("held", "none", "no"): (_AR, _UR, _NOPID, None, False, True, False),
    ("held", "none", "error"): (_AR, _UR, _NOPID, None, False, True, False),
    ("held", "self", "yes"): (_AR, _UR, _UNREACH, None, True, True, False),
    ("held", "self", "no"): (_AR, _UR, _UNREACH, None, True, True, False),
    ("held", "self", "error"): (_AR, _UR, _UNREACH, None, True, True, False),
    ("held", "other", "yes"): (_AR, _UR, "sent", _OTHER, True, True, False),
    ("held", "other", "no"): (_AR, _UR, "sent", _OTHER, True, True, False),
    ("held", "other", "error"): (_AR, _UR, "sent", _OTHER, True, True, False),
    ("held", "dead", "yes"): (_AR, _UR, _UNREACH, None, True, True, False),
    ("held", "dead", "no"): (_AR, _UR, _UNREACH, None, True, True, False),
    ("held", "dead", "error"): (_AR, _UR, _UNREACH, None, True, True, False),
    ("held", "denied", "yes"): (_AR, _UR, _EE, _DENIED, True, True, False),
    ("held", "denied", "no"): (_AR, _UR, _EE, _DENIED, True, True, False),
    ("held", "denied", "error"): (_AR, _UR, _EE, _DENIED, True, True, False),
    ("unknown", "none", "yes"): (_EE, _EE, _EE, None, False, "error", False),
    ("unknown", "none", "no"): (_EE, _EE, _EE, None, False, "error", False),
    ("unknown", "none", "error"): (_EE, _EE, _EE, None, False, "error", False),
    ("unknown", "self", "yes"): (_EE, _EE, _EE, None, True, "error", False),
    ("unknown", "self", "no"): (_EE, _EE, _EE, None, True, "error", False),
    ("unknown", "self", "error"): (_EE, _EE, _EE, None, True, "error", False),
    ("unknown", "other", "yes"): (_EE, _EE, _EE, None, True, "error", False),
    ("unknown", "other", "no"): (_EE, _EE, _EE, None, True, "error", False),
    ("unknown", "other", "error"): (_EE, _EE, _EE, None, True, "error", False),
    ("unknown", "dead", "yes"): (_EE, _EE, _EE, None, True, "error", False),
    ("unknown", "dead", "no"): (_EE, _EE, _EE, None, True, "error", False),
    ("unknown", "dead", "error"): (_EE, _EE, _EE, None, True, "error", False),
    ("unknown", "denied", "yes"): (_EE, _EE, _EE, None, True, "error", False),
    ("unknown", "denied", "no"): (_EE, _EE, _EE, None, True, "error", False),
    ("unknown", "denied", "error"): (_EE, _EE, _EE, None, True, "error", False),
}

_LOCKS = ("none", "held", "unknown")
_PIDS = ("none", "self", "other", "dead", "denied")
_ANSWERS = ("yes", "no", "error")


def _probe(answer: str) -> MagicMock:
    if answer == "error":
        return MagicMock(side_effect=PermissionError(errno.EACCES, "denied", "/s"))
    return MagicMock(return_value=answer == "yes")


@contextmanager
def _probed(answer: str) -> Iterator[MagicMock]:
    probe = _probe(answer)
    with patch("ante.cli.cold_path.socket_answers_sync", probe):
        yield probe


def test_matrix_covers_every_combination() -> None:
    assert set(_MATRIX) == {
        (lock, pid, answer) for lock in _LOCKS for pid in _PIDS for answer in _ANSWERS
    }
    assert len(_MATRIX) == 45


@pytest.mark.parametrize("cell", list(_MATRIX), ids="-".join)
def test_judgement_matrix(env: Env, cell: tuple[str, str, str]) -> None:
    """모든 칸의 네 자리의 결과. 소켓 파일은 늘 있다(guard의 덧댄 조건은 따로 본다)."""
    lock, pid, answer = cell
    start, update, stop, target, kept, guard, probes = _MATRIX[cell]
    env.write_pid(pid)
    env.socket.write_bytes(b"")
    with _lock_state(env, lock), _probed(answer) as probe:
        for judge, expected in ((_start, start), (_update, update), (_guard, guard)):
            probe.reset_mock()
            assert judge() == expected
            assert probe.called is probes
        assert env.kill.sent == []
        probe.reset_mock()
        assert _stop() == stop
        assert probe.called is probes
    assert env.kill.sent == ([(target, _TERM)] if target is not None else [])
    assert env.pid_file.exists() is kept


@pytest.mark.parametrize("lock", _LOCKS)
@pytest.mark.parametrize("pid", [*_PIDS, "zero", "negative", "broken"])
def test_invariants_hold_for_every_combination(env: Env, lock: str, pid: str) -> None:
    """잠금을 쥐면 통과가 없고, 신호는 살아 있는 다른 PID에만 간다."""
    for answer in _ANSWERS:
        env.write_pid(pid)
        with _lock_state(env, lock), _probed(answer):
            results = (_start(), _update(), _guard())
            stop = _stop()
        if lock != "none":
            assert "pass" not in results
            assert results[2] is not False
            assert stop != "PROCESS_NOT_FOUND"
            assert env.pid_file.exists() is (pid != "none")
    assert {target for target, _ in env.kill.calls} <= {_OTHER, _DEAD, _DENIED}
    assert {target for target, _ in env.kill.sent} <= {_OTHER, _DENIED}


def test_lock_is_read_before_the_pid_file(env: Env) -> None:
    """탐침 직후에 기동한 서버를 PID로 잡도록 잠금을 먼저 읽는다."""
    import ante.main as main_module
    from ante.cli.cold_path import read_server_state

    order: list[str] = []
    held, read = main_module.runtime_lock_held, main_module.read_pid_file

    def _held(config: Config) -> bool:
        order.append("lock")
        return held(config)

    def _read(config: Config | None = None) -> int | None:
        order.append("pid")
        return read(config)

    with (
        patch("ante.main.runtime_lock_held", _held),
        patch("ante.main.read_pid_file", _read),
    ):
        read_server_state(env.config)
    assert order == ["lock", "pid"]


def test_guard_judges_inside_a_running_event_loop(env: Env) -> None:
    """guard의 호출부 대부분은 이미 도는 이벤트 루프 안이다."""
    env.write_pid("self")

    async def _judge() -> bool | str:
        return _guard()

    with _socket_state(env.socket, "listening"):
        assert asyncio.run(_judge()) is True
    with _socket_state(env.socket, "stale"):
        assert asyncio.run(_judge()) is False


# ── 잠금의 탐침 ─────────────────────────────────────────────────────────────


def _held(env: Env) -> bool:
    from ante.main import runtime_lock_held

    return runtime_lock_held(env.config)


def test_probe_sees_an_exclusive_lock_until_it_is_released(env: Env) -> None:
    with _flocked(env.lock_file, fcntl.LOCK_EX):
        assert _held(env) is True
    assert _held(env) is False


def test_probe_ignores_another_shared_lock(env: Env) -> None:
    with _flocked(env.lock_file, fcntl.LOCK_SH):
        assert _held(env) is False


def test_probe_sees_the_lock_the_server_takes(env: Env) -> None:
    from ante.main import _acquire_runtime_lock, _release_runtime_lock

    fd = _acquire_runtime_lock(env.config)
    try:
        assert _held(env) is True
    finally:
        _release_runtime_lock(fd)
    assert _held(env) is False


def test_probe_does_not_create_the_lock_file(env: Env) -> None:
    before = sorted(p.name for p in env.run.iterdir())
    assert _held(env) is False
    assert sorted(p.name for p in env.run.iterdir()) == before == []


def test_probe_without_the_run_directory_is_not_held(env: Env) -> None:
    env.run.rmdir()
    assert _held(env) is False
    assert not env.run.exists()


def test_server_can_take_the_lock_right_after_a_probe(env: Env) -> None:
    """탐침은 기술자를 닫는다 — 뒤이은 서버의 배타 잠금이 걸린다."""
    from ante.main import _acquire_runtime_lock, _release_runtime_lock

    opened: list[int] = []
    real_open = os.open

    def _open(*args: Any, **kwargs: Any) -> int:
        fd = real_open(*args, **kwargs)
        if str(args[0]) == str(env.lock_file):
            opened.append(fd)
        return fd

    env.lock_file.touch(mode=0o600)
    with patch("ante.main.os.open", _open):
        assert _held(env) is False
        with _flocked(env.lock_file, fcntl.LOCK_EX):
            assert _held(env) is True
    probes = [opened[0], opened[-1]]
    for fd in probes:
        with pytest.raises(OSError) as info:
            fcntl.fcntl(fd, fcntl.F_GETFD)
        assert info.value.errno == errno.EBADF
    _release_runtime_lock(_acquire_runtime_lock(env.config))


def test_probe_does_not_block_on_a_fifo(env: Env) -> None:
    os.mkfifo(env.lock_file)
    with patch("ante.main.fcntl.flock") as flock:
        assert _held(env) is False
    flock.assert_called_once()
    assert stat.S_ISFIFO(env.lock_file.stat().st_mode)


def _raising(exc: OSError) -> Callable[..., Any]:
    def _raise(*args: Any, **kwargs: Any) -> Any:
        raise exc

    return _raise


@pytest.mark.parametrize(
    ("target", "exc", "kind"),
    [
        (
            "os.open",
            PermissionError(errno.EACCES, "Permission denied"),
            PermissionError,
        ),
        ("fcntl.flock", OSError(errno.ENOLCK, "No locks available"), OSError),
        ("fcntl.flock", FileNotFoundError(errno.ENOENT, "gone"), FileNotFoundError),
    ],
    ids=["open-eacces", "flock-enolck", "flock-enoent"],
)
def test_probe_raises_with_the_path_when_it_cannot_tell(
    env: Env, target: str, exc: OSError, kind: type[OSError]
) -> None:
    env.lock_file.touch()
    with patch(f"ante.main.{target}", _raising(exc)), pytest.raises(OSError) as info:
        _held(env)
    assert type(info.value) is kind
    assert str(info.value) == f"[Errno {exc.errno}] {exc.strerror}: '{env.lock_file}'"
    assert info.value.__cause__ is exc


def test_probe_does_not_follow_a_link(env: Env) -> None:
    target = env.run / "elsewhere"
    env.lock_file.symlink_to(target)
    with pytest.raises(OSError) as info:
        _held(env)
    assert info.value.errno == errno.ELOOP
    assert str(env.lock_file) in str(info.value)
    assert not target.exists()


# ── 소켓의 확인: 비동기판과 같은 답 ─────────────────────────────────────────


async def _never(*args: Any, **kwargs: Any) -> Any:
    await asyncio.Event().wait()


def _answers(path: str) -> bool | OSError:
    from ante.ipc.server import socket_answers_sync

    try:
        return socket_answers_sync(path)
    except OSError as exc:
        return exc


def _answers_async(path: str) -> bool | OSError:
    from ante.ipc.server import socket_answers

    try:
        return asyncio.run(socket_answers(path))
    except OSError as exc:
        return exc


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("listening", True), ("stale", False), ("file", False), ("absent", False)],
)
def test_sync_and_async_probe_agree_on_real_sockets(
    env: Env, kind: str, expected: bool
) -> None:
    with _socket_state(env.socket, kind):
        assert _answers(str(env.socket)) is expected
        assert _answers_async(str(env.socket)) is expected


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (TimeoutError("timed out"), True),
        (ConnectionRefusedError(errno.ECONNREFUSED, "refused"), False),
        (FileNotFoundError(errno.ENOENT, "none"), False),
        (OSError(errno.ENOTSOCK, "not a socket"), False),
        (PermissionError(errno.EACCES, "denied"), errno.EACCES),
        (OSError(errno.EIO, "io"), errno.EIO),
        (OSError("AF_UNIX path too long"), None),
    ],
    ids=["timeout", "refused", "absent", "not-socket", "eacces", "eio", "too-long"],
)
def test_sync_and_async_probe_classify_the_same_errors(
    raised: OSError, expected: bool | int | None
) -> None:
    fake = MagicMock()
    fake.__enter__.return_value = fake
    fake.connect.side_effect = raised
    with patch("ante.ipc.server.socket.socket", return_value=fake):
        sync = _answers("/ante-test/a.sock")
    with patch("ante.ipc.server.asyncio.open_unix_connection", _raising(raised)):
        async_ = _answers_async("/ante-test/a.sock")
    if isinstance(expected, bool):
        assert sync is async_ is expected
        return
    assert isinstance(sync, OSError) and isinstance(async_, OSError)
    assert type(sync) is type(async_)
    assert sync.errno == async_.errno == expected
    assert "/ante-test/a.sock" in str(sync)
    assert sync.__cause__ is raised


def test_full_backlog_counts_as_an_answer() -> None:
    fake = MagicMock()
    fake.__enter__.return_value = fake
    fake.connect.side_effect = BlockingIOError(errno.EAGAIN, "try again")
    with patch("ante.ipc.server.socket.socket", return_value=fake):
        assert _answers("/ante-test/a.sock") is True


def test_sync_and_async_probe_share_the_time_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """시간 제한은 부를 때 읽는다. 끝나지 않는 접속은 응답이 있는 것이다."""
    monkeypatch.setattr("ante.ipc.server._SOCKET_PROBE_SECONDS", 0.02)
    fake = MagicMock()
    fake.__enter__.return_value = fake
    with patch("ante.ipc.server.socket.socket", return_value=fake):
        assert _answers("/ante-test/a.sock") is True
    fake.settimeout.assert_called_once_with(0.02)
    with patch("ante.ipc.server.asyncio.open_unix_connection", _never):
        assert _answers_async("/ante-test/a.sock") is True


@pytest.mark.parametrize("raised", [None, *(OSError(e, "x") for e in (13, 61))])
def test_sync_probe_closes_its_socket(env: Env, raised: OSError | None) -> None:
    made: list[socket.socket] = []

    class _Tracked(socket.socket):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            made.append(self)

        def connect(self, address: Any) -> None:
            if raised is not None:
                raise raised

    with patch("ante.ipc.server.socket.socket", _Tracked):
        _answers(str(env.socket))
    assert [s.fileno() for s in made] == [-1]


def test_too_long_socket_path_is_unknown_and_names_the_path(env: Env) -> None:
    """너무 긴 경로의 오류에는 ``errno`` 가 없다. 문구에 경로를 붙인다."""
    long_path = env.root / ("s" * 120)
    (env.root / "system.toml").write_text(
        f'[runtime]\nsocket_path = "{long_path}"\n', encoding="utf-8"
    )
    env.write_pid("self")
    result = _invoke(["system", "stop"])
    assert _code(result) == "EXECUTION_ERROR"
    message = json.loads(result.stdout)["message"]
    assert message.endswith(f": '{long_path}'")
    assert "None" not in message
    assert env.kill.sent == []
    assert env.pid_file.exists()


# ── 출력의 바이트와 명령의 끝까지 ───────────────────────────────────────────


def _assert_error(args: list[str], code: str, message: str) -> None:
    result = _invoke(args)
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {
        "status": "error",
        "code": code,
        "message": message,
    }
    assert result.stderr == ""
    result = _invoke(args, mode="text")
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == f"Error: {code}: {message}\n"


def _unreachable(pid: int, proof: str) -> str:
    return (
        "서버가 실행 중이지만 PID 파일의 값이 이 CLI에서 그 서버를 가리키지 않아 "
        f"종료 시그널을 보내지 않았습니다 (pid={pid}, {proof})"
    )


@pytest.mark.parametrize(
    ("pid", "value"), [("self", os.getpid), ("dead", lambda: _DEAD)]
)
def test_stop_output_when_the_lock_is_held(
    env: Env, pid: str, value: Callable[[], int]
) -> None:
    env.write_pid(pid)
    with _flocked(env.lock_file, fcntl.LOCK_EX):
        _assert_error(
            ["system", "stop"],
            "SERVER_PID_UNREACHABLE",
            _unreachable(value(), f"lock={env.lock_file}"),
        )
    assert env.pid_file.exists()
    assert env.kill.sent == []


def test_stop_output_when_the_socket_answers(env: Env) -> None:
    env.write_pid("self")
    with _socket_state(env.socket, "listening"):
        _assert_error(
            ["system", "stop"],
            "SERVER_PID_UNREACHABLE",
            _unreachable(os.getpid(), f"socket={env.socket}"),
        )
    assert env.pid_file.exists()
    assert env.kill.sent == []


@pytest.mark.parametrize(
    ("lock", "pid", "sock", "detail"),
    [
        ("none", "other", "absent", "pid={other}"),
        ("held", "other", "absent", "pid={other}"),
        ("held", "none", "absent", "lock={lock}"),
        ("held", "self", "absent", "lock={lock}"),
        ("held", "dead", "absent", "lock={lock}"),
        ("none", "self", "listening", "socket={sock}"),
    ],
)
def test_start_output(env: Env, lock: str, pid: str, sock: str, detail: str) -> None:
    env.write_pid(pid)
    shown = detail.format(other=_OTHER, lock=env.lock_file, sock=env.socket)
    with (
        _lock_state(env, lock),
        _socket_state(env.socket, sock),
        patch("ante.cli.commands.system.subprocess.run") as spawned,
    ):
        _assert_error(
            ["system", "start"],
            "ALREADY_RUNNING",
            f"시스템이 이미 실행 중입니다 ({shown})",
        )
    spawned.assert_not_called()


_UNKNOWN_COMMANDS = [
    pytest.param(
        [
            "rule",
            "update",
            "daily_loss_limit",
            "--account",
            "acc9",
            "--param",
            "max_loss_pct=3",
        ],
        "ante.cli.commands.rule._create_rule_engine",
        "RULE_UPDATE_ERROR",
        id="rule-update",
    ),
    pytest.param(
        ["strategy", "set-status", "demo_v1.0.0", "--status", "archived"],
        "ante.cli.commands.strategy._create_registry",
        "STRATEGY_ERROR",
        id="strategy-set-status",
    ),
    pytest.param(
        ["account", "delete", "acct-9", "--yes"],
        "ante.cli.commands.account._create_account_service",
        "EXECUTION_ERROR",
        id="account-delete",
    ),
]


@pytest.mark.parametrize(("args", "service", "code"), _UNKNOWN_COMMANDS)
def test_commands_refuse_when_the_lock_cannot_be_checked(
    env: Env, args: list[str], service: str, code: str
) -> None:
    """확인할 수 없으면 서비스도 IPC도 부르지 않고 끝난다."""
    direct, sent, opened = MagicMock(), AsyncMock(), MagicMock()
    with _lock_state(env, "unknown"):
        result = _invoke(
            args,
            mocks=[
                patch(service, direct),
                patch("ante.cli.commands.ipc_helpers.ipc_send", sent),
                patch("ante.cli.db_context.open_cli_db", opened),
            ],
        )
    assert _code(result) == code
    assert str(env.lock_file) in json.loads(result.stdout)["message"]
    for mock in (direct, sent, opened):
        mock.assert_not_called()


def test_account_delete_is_refused_while_the_lock_is_held(env: Env) -> None:
    direct = MagicMock()
    with _flocked(env.lock_file, fcntl.LOCK_EX):
        result = _invoke(
            ["account", "delete", "acct-9", "--yes"],
            mocks=[patch("ante.cli.commands.account._create_account_service", direct)],
        )
    assert _code(result) == "ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER"
    direct.assert_not_called()


def test_bot_remove_goes_to_ipc_while_the_lock_is_held(env: Env) -> None:
    sent = AsyncMock(return_value={"removed": True, "bot_id": "bot-9"})
    direct = AsyncMock()
    with _flocked(env.lock_file, fcntl.LOCK_EX):
        _invoke(
            ["bot", "remove", "bot-9", "--yes"],
            mocks=[
                patch("ante.cli.commands.ipc_helpers.ipc_send", sent),
                patch("ante.cli.commands.bot._run_bot_remove_cold_path", direct),
            ],
        )
    sent.assert_awaited_once()
    assert sent.await_args is not None
    assert sent.await_args.args[0] == "bot.remove"
    direct.assert_not_called()
