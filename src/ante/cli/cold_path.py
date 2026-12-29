"""Cold-path runtime guard helpers shared by CLI commands."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from ante.ipc.server import socket_answers_sync

if TYPE_CHECKING:
    from ante.config import Config

ACCOUNT_COLD_PATH_BLOCKED_CODE = "ACCOUNT_STRUCTURAL_CHANGE_REQUIRES_STOPPED_SERVER"
BOT_COLD_PATH_REMOVE_BLOCKED_CODE = "BOT_COLD_PATH_REMOVE_REQUIRES_STOPPED_SERVER"


def is_pid_running(
    pid: int,
    *,
    kill: Callable[[int, int], None] | None = None,
) -> bool:
    """Return True when signal 0 reaches ``pid`` or is refused for permission.

    ``PermissionError`` means the process exists under another account, so it
    counts as running. Any other ``OSError`` counts as stopped. ``kill``
    defaults to ``os.kill`` looked up at call time. ``pid <= 0`` is stopped.
    """
    if pid <= 0:
        return False
    kill_fn = kill or os.kill
    try:
        kill_fn(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


@dataclass(frozen=True)
class ServerState:
    """What the CLI can tell about the server of one ``config_dir``.

    ``proof`` is ``lock=<path>`` or ``socket=<path>`` when the runtime lock is
    held or the socket answers. ``reachable`` means ``pid`` is alive and is not
    this process.
    """

    proof: str | None
    pid: int | None
    reachable: bool

    @property
    def running(self) -> bool:
        """Return True when the lock, the socket or the PID shows a server."""
        return self.proof is not None or self.reachable


def read_server_state(
    config: Config, *, alive: Callable[[int], bool] | None = None
) -> ServerState:
    """Judge the server by the runtime lock first, then by the PID file.

    The socket is asked only when the lock is free and the PID file holds this
    process's own PID. Raises ``OSError`` when the lock or the socket cannot be
    checked. ``alive`` defaults to ``is_pid_running``.
    """
    from ante.main import _runtime_lock_path, read_pid_file, runtime_lock_held

    held = runtime_lock_held(config)
    proof = f"lock={_runtime_lock_path(config)}" if held else None
    pid = read_pid_file(config)
    if pid is None:
        return ServerState(proof, None, False)
    if pid != os.getpid():
        return ServerState(proof, pid, (alive or is_pid_running)(pid))
    if proof is None:
        socket_path = str(config.runtime_socket_path())
        if socket_answers_sync(socket_path):
            proof = f"socket={socket_path}"
    return ServerState(proof, pid, False)


@contextmanager
def runtime_lock() -> Iterator[bool]:
    """Hold the server's runtime lock of the current CLI ``config_dir``.

    Yields ``False`` when another process holds it. Call it after
    ``is_active_runtime``, which reads a held lock as a running server. Raises
    ``OSError`` when the lock file cannot be opened or locked.
    """
    from ante.cli.main import get_config_dir
    from ante.config import Config
    from ante.main import _release_runtime_lock, take_runtime_lock

    fd = take_runtime_lock(Config.load(config_dir=get_config_dir()))
    if fd is None:
        yield False
        return
    try:
        yield True
    finally:
        _release_runtime_lock(fd)


def is_active_runtime(
    *,
    kill: Callable[[int, int], None] | None = None,
) -> bool:
    """Return True when a server is running for the current CLI ``config_dir``.

    A held runtime lock is enough. Without it a live PID also needs the IPC
    socket file or a startup marker with the same PID, and this process's own
    PID needs an answering socket. Raises ``OSError`` when that cannot be told.
    Local imports preserve existing tests that monkeypatch
    ``ante.main.read_pid_file`` and ``ante.cli.commands.ipc_helpers.get_socket_path``.
    """
    from ante.cli.main import get_config_dir
    from ante.config import Config
    from ante.main import _read_starting_marker_pid

    config_dir = get_config_dir()
    config = Config.load(config_dir=config_dir)

    state = read_server_state(config, alive=partial(is_pid_running, kill=kill))
    if state.proof is not None:
        return True
    if not state.reachable:
        return False

    from ante.cli.commands.ipc_helpers import get_socket_path

    try:
        socket_path = get_socket_path(config_dir=config_dir)
    except Exception:
        return False

    if Path(socket_path).exists():
        return True

    return _read_starting_marker_pid(config) == state.pid
