"""테스트가 loopback 밖으로 나가지 못하게 하는 격리 장치의 테스트 (#3940).

장치는 ``tests/conftest.py`` 의 audit hook이다. 막힘을 보는 테스트는 실제로 시도하기
전에 같은 인자의 ``sys.audit`` 로 장치가 던지는지 먼저 본다(``precheck``). 던지지
않으면 거기서 실패하므로, 장치가 빠진 트리에서도 패킷과 질의가 나가지 않는다.
"""

from __future__ import annotations

import _socket
import ast
import asyncio
import os
import re
import socket
import subprocess
import sys
import threading
import urllib.request
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

REPO = Path(__file__).resolve().parents[2]
TARGET = ("192.0.2.1", 443)
TARGET_V6 = ("2001:db8::1", 443)
NAME = "example.invalid"
SECONDS = 1.0
CHILD_DEADLINE = 90
PIP_ARGS = ["-m", "pip", "install", "private-argument"]


def precheck(guard: Any, event: str, *args: Any) -> None:
    """장치가 이 이벤트를 막는지 시도 없이 본다. 여기서 난 기록은 버린다."""
    with guard.expect_blocked_network():
        with pytest.raises(guard.network_violation_type):
            sys.audit(event, *args)


def precheck_name(guard: Any, name: str | bytes = NAME) -> None:
    precheck(guard, "socket.getaddrinfo", name, 443, 0, 0, 0)


def precheck_connect(guard: Any, target: tuple[str, int] = TARGET) -> None:
    family = socket.AF_INET6 if ":" in target[0] else socket.AF_INET
    with socket.socket(family) as sock:
        precheck(guard, "socket.connect", sock, target)


def _blocked(guard: Any, attempt: Callable[[], Any]) -> tuple[str, str, str]:
    """``attempt`` 가 장치의 예외로 막히고 기록을 하나 남기는지 보고 그 기록을 준다."""
    with guard.expect_blocked_network() as records:
        with pytest.raises(guard.network_violation_type):
            attempt()
    assert len(records) == 1, records
    return records[0]


@pytest.mark.parametrize("target", [TARGET, TARGET_V6], ids=["v4", "v6"])
@pytest.mark.parametrize("method", ["connect", "connect_ex", "sendto", "sendmsg"])
def test_an_outside_address_is_blocked(
    config_isolation_guard, method: str, target: tuple[str, int]
) -> None:
    kind = socket.SOCK_DGRAM if method.startswith("send") else socket.SOCK_STREAM
    family = socket.AF_INET6 if ":" in target[0] else socket.AF_INET
    event = "socket.connect" if method == "connect_ex" else f"socket.{method}"
    with socket.socket(family, kind) as sock:
        sock.settimeout(SECONDS)
        calls = {
            "connect": lambda: sock.connect(target),
            "connect_ex": lambda: sock.connect_ex(target),
            "sendto": lambda: sock.sendto(b"x", target),
            "sendmsg": lambda: sock.sendmsg([b"x"], [], 0, target),
        }
        precheck(config_isolation_guard, event, sock, target)
        record = _blocked(config_isolation_guard, calls[method])
    assert record[0] == event
    assert target[0] in record[1]


@pytest.mark.parametrize(
    ("event", "args", "attempt"),
    [
        (
            "socket.getaddrinfo",
            (NAME, 443, 0, 0, 0),
            lambda: socket.getaddrinfo(NAME, 443),
        ),
        (
            "socket.getaddrinfo",
            (NAME.encode(), 443, 0, 0, 0),
            lambda: socket.getaddrinfo(NAME.encode(), 443),
        ),
        ("socket.gethostbyname", (NAME,), lambda: socket.gethostbyname(NAME)),
        ("socket.gethostbyname", (NAME,), lambda: socket.gethostbyname_ex(NAME)),
        (
            "socket.gethostbyaddr",
            (TARGET[0],),
            lambda: socket.gethostbyaddr(TARGET[0]),
        ),
        ("socket.getnameinfo", (TARGET,), lambda: socket.getnameinfo(TARGET, 0)),
    ],
    ids=["name", "bytes", "gethostbyname", "gethostbyname_ex", "byaddr", "nameinfo"],
)
def test_an_outside_name_is_blocked(
    config_isolation_guard,
    event: str,
    args: tuple[Any, ...],
    attempt: Callable[[], Any],
) -> None:
    precheck(config_isolation_guard, event, *args)
    record = _blocked(config_isolation_guard, attempt)
    assert record[0] == event
    assert record[1] in (NAME, TARGET[0])


def test_local_lookups_pass(config_isolation_guard) -> None:
    numeric = socket.NI_NUMERICHOST | socket.NI_NUMERICSERV
    assert socket.getaddrinfo(None, 80)
    assert socket.getaddrinfo("localhost", 80)
    assert socket.getaddrinfo(b"localhost", 80)
    assert socket.getnameinfo(("127.0.0.1", 80), numeric) == ("127.0.0.1", "80")
    assert config_isolation_guard.records == []


@pytest.mark.parametrize(
    ("host", "passes"),
    [
        ("127.0.0.1", True),
        ("127.8.9.10", True),
        ("::1", True),
        ("localhost", True),
        ("0.0.0.0", False),
        ("10.0.0.1", False),
        ("172.16.0.1", False),
        ("192.168.0.1", False),
        ("169.254.169.254", False),
        ("126.255.255.255", False),
        ("128.0.0.1", False),
        ("8.8.8.8", False),
        ("::", False),
        ("fe80::1%lo0", False),
        ("::ffff:127.0.0.1", True),
        ("::ffff:8.8.8.8", False),
        # 이름은 localhost 하나만 지난다. 다른 꼴은 뜻하고 막는다.
        ("localhost.", False),
        ("LOCALHOST", False),
        ("ip6-localhost", False),
        ("localhost.example.invalid", False),
        ("127.0.0.1.example.invalid", False),
    ],
)
def test_only_loopback_hosts_pass(
    config_isolation_guard, host: str, passes: bool
) -> None:
    """판정의 표. 이벤트만 부르므로 어느 칸도 네트워크에 닿지 않는다."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family) as sock:
        events: list[tuple[Any, ...]] = [
            ("socket.connect", sock, (host, 443)),
            ("socket.sendto", sock, (host, 443)),
            ("socket.sendmsg", sock, (host, 443)),
            ("socket.getaddrinfo", host, 443, 0, 0, 0),
            ("socket.gethostbyname", host),
            ("socket.gethostbyaddr", host),
            ("socket.getnameinfo", (host, 443)),
        ]
        for event in events:
            if passes:
                sys.audit(*event)
            else:
                precheck(config_isolation_guard, *event)
    assert config_isolation_guard.records == []


def test_other_socket_kinds_are_blocked_and_connected_sends_pass(
    config_isolation_guard,
) -> None:
    other = SimpleNamespace(family=-1)
    precheck(config_isolation_guard, "socket.connect", other, (0, 0))
    left, right = socket.socketpair()
    with left, right:
        assert left.sendmsg([b"x"]) == 1
    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        sys.audit("socket.sendmsg", sock, None)
        sock.bind(("0.0.0.0", 0))
    assert config_isolation_guard.records == []


@pytest.mark.parametrize("host", [TARGET[0], NAME], ids=["address", "name"])
async def test_asyncio_is_blocked(config_isolation_guard, host: str) -> None:
    precheck_connect(config_isolation_guard)
    precheck_name(config_isolation_guard)
    with config_isolation_guard.expect_blocked_network() as records:
        with pytest.raises(config_isolation_guard.network_violation_type):
            await asyncio.wait_for(asyncio.open_connection(host, 443), SECONDS)
    assert [host in record[1] for record in records] == [True]


@pytest.mark.parametrize("host", [TARGET[0], NAME], ids=["address", "name"])
async def test_a_real_aiohttp_session_is_blocked(
    config_isolation_guard, host: str
) -> None:
    precheck_connect(config_isolation_guard)
    precheck_name(config_isolation_guard)
    timeout = aiohttp.ClientTimeout(total=SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        with config_isolation_guard.expect_blocked_network() as records:
            with pytest.raises(RuntimeError) as caught:
                await session.get(f"http://{host}/private-path?private=query")
    assert type(caught.value) is config_isolation_guard.network_violation_type
    assert [host in record[1] for record in records] == [True]
    assert "private" not in f"{caught.value}{records}"


def test_urllib_is_blocked(
    config_isolation_guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    # 환경 변수가 없으면 macOS의 시스템 프록시를 읽으므로 모두 비켜 가게 둔다.
    monkeypatch.setenv("no_proxy", "*")
    precheck_connect(config_isolation_guard)
    precheck_name(config_isolation_guard)
    url = f"http://{NAME}/"
    record = _blocked(
        config_isolation_guard,
        lambda: urllib.request.urlopen(url, timeout=SECONDS),
    )
    assert record[1] == NAME


def test_a_swallowed_attempt_in_a_thread_is_recorded(config_isolation_guard) -> None:
    precheck_connect(config_isolation_guard)

    def _attempt() -> None:
        with socket.socket() as sock:
            sock.settimeout(SECONDS)
            try:
                sock.connect(TARGET)
            except Exception:
                pass

    with config_isolation_guard.expect_blocked_network() as records:
        thread = threading.Thread(target=_attempt, name="late-sender")
        thread.start()
        thread.join()
    assert len(records) == 1
    assert "late-sender" in records[0][2]


@pytest.mark.parametrize(
    "argv",
    [
        ["python", *PIP_ARGS],
        ["pip", *PIP_ARGS[2:]],
        ["pip3", *PIP_ARGS[2:]],
        ["pip3.13", *PIP_ARGS[2:]],
        ["python", "-mpip", *PIP_ARGS[2:]],
        ["python", "-Impip", *PIP_ARGS[2:]],
        ["python", "-m", "pip3", *PIP_ARGS[2:]],
        ["env", "pip3", *PIP_ARGS[2:]],
        ["env", "/opt/bin/pip3", "--quiet", *PIP_ARGS[2:]],
        ["pip", "download", "private-argument"],
        ["pip", "wheel", "private-argument"],
    ],
    ids=lambda argv: " ".join(argv[:-1]),  # 인자가 테스트의 이름으로 새지 않게
)
def test_pip_downloads_are_blocked_before_they_start(
    config_isolation_guard, tmp_path: Path, argv: list[str]
) -> None:
    command = [str(tmp_path / argv[0]), *argv[1:]]
    precheck(
        config_isolation_guard, "subprocess.Popen", command[0], command, None, None
    )
    with config_isolation_guard.expect_blocked_network() as records:
        with pytest.raises(config_isolation_guard.network_violation_type) as caught:
            subprocess.run(command, check=False)
    assert len(records) == 1
    assert "private-argument" not in f"{caught.value}{records}"


@pytest.mark.parametrize(
    "argv",
    [
        ["python", "-m", "pip", "freeze"],
        ["python", "-mpip", "freeze"],
        ["pip3", "freeze"],
        ["pipx", "install"],
        ["install", "pip"],
    ],
)
def test_other_commands_pass_the_guard(
    config_isolation_guard, tmp_path: Path, argv: list[str]
) -> None:
    with pytest.raises(FileNotFoundError):
        subprocess.run([str(tmp_path / argv[0]), *argv[1:]], check=False)
    assert config_isolation_guard.records == []


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
async def test_loopback_servers_are_reachable(
    config_isolation_guard, host: str
) -> None:
    async def _reply(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readuntil(b"\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(_reply, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, family=socket.AF_INET), 10
        )
        writer.write(b"\n")
        assert (await asyncio.wait_for(reader.read(), 10)).endswith(b"ok")
        writer.close()
        connector = aiohttp.TCPConnector(family=socket.AF_INET)
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get(f"http://{host}:{port}/") as response:
                assert await response.text() == "ok"
    assert config_isolation_guard.records == []


async def test_unix_sockets_are_reachable(
    config_isolation_guard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _reply(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"ok")
        await writer.drain()
        writer.close()

    monkeypatch.chdir(tmp_path)  # 절대 경로는 유닉스 소켓의 길이 제한을 넘는다
    server = await asyncio.start_unix_server(_reply, "s.sock")
    async with server:
        reader, writer = await asyncio.open_unix_connection("s.sock")
        assert await asyncio.wait_for(reader.read(), 10) == b"ok"
        writer.close()
    assert config_isolation_guard.records == []


def test_replacing_the_socket_functions_does_not_lift_the_guard(
    config_isolation_guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(socket.socket, "connect", lambda *_: None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_: [])
    precheck_connect(config_isolation_guard)
    precheck_name(config_isolation_guard)
    with socket.socket() as sock:
        sock.settimeout(SECONDS)
        _blocked(config_isolation_guard, lambda: _socket.socket.connect(sock, TARGET))
    _blocked(config_isolation_guard, lambda: _socket.getaddrinfo(NAME, 443))


def test_path_records_and_earlier_records_are_kept(
    config_isolation_guard, tmp_path: Path
) -> None:
    guard = config_isolation_guard
    root = tmp_path / "forbidden"
    root.mkdir()
    with guard.expect_violation(root) as paths:
        with guard.expect_blocked_network() as outer:
            with pytest.raises(guard.network_violation_type):
                sys.audit("socket.gethostbyname", NAME)
            with guard.expect_blocked_network() as inner:
                with pytest.raises(guard.violation_type):
                    open(root / "system.toml", "w")  # noqa: SIM115
                with pytest.raises(guard.network_violation_type):
                    sys.audit("socket.gethostbyaddr", NAME)
    assert [record[0] for record in inner] == ["socket.gethostbyaddr"]
    assert [record[0] for record in outer] == ["socket.gethostbyname"]
    assert [record[0] for record in paths] == ["open"]


def test_a_guard_without_forbidden_paths_still_blocks(config_isolation_guard) -> None:
    fresh = type(config_isolation_guard)()
    fresh.active = True
    assert fresh.forbidden_roots == ()
    with pytest.raises(fresh.network_violation_type):
        fresh.hook("socket.getaddrinfo", (NAME, 443, 0, 0, 0))
    assert [record[:2] for record in fresh.take_records()] == [
        ("socket.getaddrinfo", NAME)
    ]


# ── 삼켜진 시도가 하위 pytest를 붉게 하는가 ─────────────────────────────────

_SWALLOWED = """
import socket
import threading

from tests.unit.test_network_isolation_guard import SECONDS, TARGET, precheck_connect


def swallowed_attempt():
    with socket.socket() as sock:
        sock.settimeout(SECONDS)
        try:
            sock.connect(TARGET)
        except Exception:
            pass


def test_swallows(config_isolation_guard):
    precheck_connect(config_isolation_guard)
    if {attempts}:
        thread = threading.Thread(target=swallowed_attempt, name="late-sender")
        thread.start()
        thread.join()
"""

_SWALLOWED_AFTER_THE_TESTS = """
import socket

import pytest

from tests.unit.test_network_isolation_guard import SECONDS, TARGET, precheck_connect


@pytest.fixture(scope="session")
def closes_late(config_isolation_guard):
    precheck_connect(config_isolation_guard)
    yield
    with socket.socket() as sock:
        sock.settimeout(SECONDS)
        try:
            sock.connect(TARGET)
        except Exception:
            pass


def test_uses_it(closes_late):
    pass
"""

WORKERS = pytest.mark.parametrize(
    "workers", [("-p", "no:xdist"), ("-n", "2")], ids=["single", "xdist"]
)


def _run_child(root: Path, source: str, *args: str) -> tuple[int, str, str]:
    """이 저장소의 ``tests/conftest.py`` 를 실은 하위 pytest로 ``source`` 를 돈다."""
    (root / "pytest.ini").write_text("[pytest]\nasyncio_mode = auto\n", "utf-8")
    (root / "test_child.py").write_text(source, "utf-8")
    inherited = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    paths = [*filter(None, inherited), REPO / "tests", REPO, REPO / "src"]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, paths)))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    done = subprocess.run(
        [
            *(sys.executable, "-m", "pytest", "-p", "no:cacheprovider"),
            *("-p", "conftest", "--rootdir", str(root), "-q", *args),
            str(root / "test_child.py"),
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=CHILD_DEADLINE,
        check=False,
    )
    return done.returncode, done.stdout, done.stderr


@WORKERS
def test_a_swallowed_attempt_fails_its_test(
    tmp_path: Path, workers: tuple[str, ...]
) -> None:
    ret, out, err = _run_child(tmp_path, _SWALLOWED.format(attempts=True), *workers)

    assert ret == pytest.ExitCode.TESTS_FAILED, out + err
    assert "1 passed, 1 error" in out
    assert "테스트 격리 위반" in out
    assert "가짜를 빠뜨렸다" in out
    assert "192.0.2.1:443" in out
    assert "test_child.py::test_swallows" in out
    assert "late-sender" in out
    assert "앞선 테스트의 것일 수 있다" in out


@WORKERS
def test_the_same_child_without_the_attempt_passes(
    tmp_path: Path, workers: tuple[str, ...]
) -> None:
    ret, out, err = _run_child(tmp_path, _SWALLOWED.format(attempts=False), *workers)

    assert ret == pytest.ExitCode.OK, out + err
    assert "1 passed" in out
    assert "격리 위반" not in out + err


@WORKERS
def test_a_swallowed_attempt_after_the_tests_fails_the_session(
    tmp_path: Path, workers: tuple[str, ...]
) -> None:
    ret, out, err = _run_child(tmp_path, _SWALLOWED_AFTER_THE_TESTS, *workers)

    assert ret == pytest.ExitCode.TESTS_FAILED, out + err
    assert "1 passed" in out
    assert "error" not in out
    assert "테스트 격리 위반" in err
    assert "192.0.2.1:443" in err


# ── 끄는 길과 한계를 잠근다 ────────────────────────────────────────────────

_CONFTEST = "tests/conftest.py"
_PATH_GUARD_TESTS = "tests/unit/test_config_dir_isolation_guard.py"
_THIS = "tests/unit/test_network_isolation_guard.py"
_ONLY_CONFTEST = {_CONFTEST, _THIS}  # 이 파일에는 아래의 표와 심은 짝이 있다
SILENCING_NAMES = {
    "config_isolation_guard": {_CONFTEST, _PATH_GUARD_TESTS, _THIS},
    "active": _ONLY_CONFTEST,
    "take_records": _ONLY_CONFTEST,
    "expect_blocked_network": _ONLY_CONFTEST,
    # 가드와 그 상태
    "_GUARD": _ONLY_CONFTEST,
    "_GUARD_STATE": _ONLY_CONFTEST,
    "_COLLECTED_WORKER_VIOLATIONS": _ONLY_CONFTEST,
    "_ConfigIsolationGuard": _ONLY_CONFTEST,
    "_install_config_isolation": _ONLY_CONFTEST,
    "_uninstall_config_isolation": _ONLY_CONFTEST,
    "_isolate_config_dir": _ONLY_CONFTEST,
    # 네트워크의 판정
    "_NETWORK_EVENTS": _ONLY_CONFTEST,
    "_SOCKET_EVENTS": _ONLY_CONFTEST,
    "_LOOKUP_EVENTS": _ONLY_CONFTEST,
    "_PIP_DOWNLOADS": _ONLY_CONFTEST,
    "_check_network": _ONLY_CONFTEST,
    "_outside_target": _ONLY_CONFTEST,
    "_host_text": _ONLY_CONFTEST,
    "_is_loopback_host": _ONLY_CONFTEST,
    "_pip_download_command": _ONLY_CONFTEST,
    "_is_pip_word": _ONLY_CONFTEST,
}


def _takes_the_guard_object(source: str) -> bool:
    """conftest의 ``_GUARD`` 를 들여오거나 속성이나 글로 꺼내면 참이다.

    같은 이름의 자기 상수를 쓰는 파일이 있어 맨이름 ``_GUARD`` 는 세지 않는다.
    """
    if "_GUARD" not in source:
        return False
    for node in ast.walk(ast.parse(source)):
        text = getattr(node, "value", None)
        if (
            getattr(node, "attr", None) == "_GUARD"
            or (isinstance(node, ast.alias) and node.name == "_GUARD")
            or (isinstance(text, str) and re.search(r"\b_GUARD\b", text))
        ):
            return True
    return False


def _silencing_users(sources: dict[str, str]) -> dict[str, set[str]]:
    """이름마다 그 이름을 쓰는 파일. 흔한 이름 ``active`` 는 가드에 닿는 파일만 센다."""
    users: dict[str, set[str]] = {name: set() for name in SILENCING_NAMES}
    for path, source in sources.items():
        takes = path == _CONFTEST or _takes_the_guard_object(source)
        for name in SILENCING_NAMES:
            if name == "_GUARD":
                used = takes
            elif name == "active" and not takes:
                used = "config_isolation_guard" in source and "active" in source
            else:
                used = re.search(rf"\b{name}\b", source) is not None
            if used:
                users[name].add(path)
    return users


def test_the_names_that_can_silence_the_guard_are_a_closed_list() -> None:
    sources = {
        path.relative_to(REPO).as_posix(): path.read_text("utf-8")
        for path in (REPO / "tests").rglob("*.py")
    }
    assert len(sources) > 100
    assert _silencing_users(sources) == SILENCING_NAMES


@pytest.mark.parametrize(
    ("source", "names"),
    [
        (
            "def test_x(config_isolation_guard):\n"
            "    config_isolation_guard.active = False\n",
            {"config_isolation_guard", "active"},
        ),
        (
            "from tests.conftest import _GUARD\n_GUARD.active = False\n",
            {"_GUARD", "active"},
        ),
        ("import conftest\nconftest._GUARD.records.clear()\n", {"_GUARD"}),
        (
            "getattr(conftest, '_GUARD').take_records()\n",
            {"_GUARD", "take_records"},
        ),
        ("monkeypatch.setattr('tests.conftest._GUARD.x', 0)\n", {"_GUARD"}),
        (
            "monkeypatch.setattr(conftest, '_outside_target', lambda *_: None)\n",
            {"_outside_target"},
        ),
        (
            "conftest._ConfigIsolationGuard.hook = lambda *_: None\n",
            {"_ConfigIsolationGuard"},
        ),
        ("_GUARD = 1.0\nactive = _GUARD\n", set()),
    ],
)
def test_a_planted_silencer_is_counted(source: str, names: set[str]) -> None:
    users = _silencing_users({"tests/unit/test_planted.py": source})
    assert {name for name, paths in users.items() if paths} == names


_RAW_NAME_PROBE = """
import socket
import sys

events = []
sys.addaudithook(
    lambda event, args: events.append(event)
    if event.startswith("socket.") and event not in ("socket.__new__", "socket.bind")
    else None
)
with socket.socket() as server:
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]
    with socket.socket() as sock:
        sock.settimeout(5)
        sock.connect(("localhost", port))
    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        sock.sendto(b"x", ("localhost", port))
print(*events)
"""


def test_a_raw_connect_by_name_shows_no_lookup_event() -> None:
    """이름을 그대로 준 ``connect`` 와 ``sendto`` 는 이름 풀이의 이벤트를 내지 않는다.

    장치는 연결을 막지만 이름의 질의는 막지 못한다. 그래서 ``src/`` 의 날것의 소켓
    호출을 아래의 닫힌 목록으로 잠근다. 이 테스트가 붉어지면 그 한계가 사라진 것이다.
    """
    done = subprocess.run(
        [sys.executable, "-c", _RAW_NAME_PROBE],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["socket.connect", "socket.sendto"]


_RAW_METHODS = {"connect", "connect_ex", "sendto", "sendmsg"}


def _raw_socket_calls(source: str) -> list[str] | None:
    """소켓 모듈을 싣는 파일의 날것의 소켓 호출. 싣지 않으면 ``None`` 이다."""
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            imported.add(node.module or "")
    if not imported & {"socket", "_socket"}:
        return None
    return [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _RAW_METHODS
    ]


def test_src_calls_a_raw_socket_only_for_the_unix_probe() -> None:
    found = {}
    for path in (REPO / "src").rglob("*.py"):
        calls = _raw_socket_calls(path.read_text("utf-8"))
        if calls is not None:
            found[path.relative_to(REPO / "src/ante").as_posix()] = calls
    assert found == {"ipc/server.py": ["probe.connect(path)"]}
    server = (REPO / "src/ante/ipc/server.py").read_text("utf-8")
    assert "with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:" in server
    assert server.count("socket.socket(") == 1


@pytest.mark.parametrize(
    "imports", ["import socket", "import socket as s", "from socket import socket"]
)
def test_a_planted_raw_connect_by_name_is_found(imports: str) -> None:
    source = f"{imports}\n\ndef f(sock):\n    sock.connect(('example.invalid', 443))\n"
    assert _raw_socket_calls(source) == ["sock.connect(('example.invalid', 443))"]
