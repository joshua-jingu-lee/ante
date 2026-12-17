"""봇의 정지와 삭제가 서버의 답을 기다리는 시간 (#3656).

``bot stop``은 240초, 서버 실행 중의 ``bot remove``는 360초를 IPC 클라이언트에
넘기고, 다른 명령은 기본 30초다. 두 상수는 수명주기의 최악보다 크다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from ante.bot.config import MAX_STEP_TIMEOUT_SECONDS
from ante.bot.lifecycle import DELETE_PLAN, STOP_PLAN, Reason, reply_budget
from ante.cli.commands import bot as bot_cli
from ante.cli.commands.ipc_helpers import ipc_send
from ante.ipc.client import DEFAULT_TIMEOUT, IPCClient
from ante.ipc.exceptions import IPCTimeoutError
from ante.member.models import Member

_MASTER = Member(
    member_id="test-master",
    type="human",
    role="master",
    org="default",
    name="Test Master",
    status="active",
)

_RESULTS: dict[str, dict[str, Any]] = {
    "bot.start": {"bot": {"bot_id": "bot-1", "status": "running"}},
    "bot.stop": {"bot": {"bot_id": "bot-1", "status": "stopped"}},
    "bot.remove": {"removed": True, "bot_id": "bot-1"},
}


class _FakeClient:
    """받은 기한을 기록하고 명령마다 정해진 성공 응답을 돌려주는 가짜 클라이언트."""

    timeouts: list[tuple[str, float]] = []

    def __init__(self, socket_path: str, timeout: float = DEFAULT_TIMEOUT) -> None:
        self._timeout = timeout

    async def send(
        self, command: str, args: dict[str, Any] | None = None, actor: str = "cli"
    ) -> dict[str, Any]:
        type(self).timeouts.append((command, self._timeout))
        return {"status": "ok", "result": _RESULTS[command]}


@pytest.fixture(autouse=True)
def _wiring() -> Iterator[None]:
    _FakeClient.timeouts = []
    with (
        patch(
            "ante.cli.main.authenticate_member",
            side_effect=lambda ctx: ctx.obj.update({"member": _MASTER}),
        ),
        patch("ante.cli.commands.ipc_helpers.IPCClient", _FakeClient),
        patch(
            "ante.cli.commands.ipc_helpers.get_socket_path",
            MagicMock(return_value="/nonexistent/ante.sock"),
        ),
        patch("ante.cli.commands.bot.is_active_runtime", MagicMock(return_value=True)),
    ):
        yield


@pytest.mark.parametrize(
    ("args", "command", "seconds"),
    [
        (["bot", "stop", "bot-1"], "bot.stop", 240.0),
        (["bot", "remove", "bot-1", "--yes"], "bot.remove", 360.0),
        (["bot", "start", "bot-1"], "bot.start", 30.0),
    ],
)
def test_bot_command_passes_its_reply_deadline(
    args: list[str], command: str, seconds: float
) -> None:
    from ante.cli.main import cli

    result = CliRunner().invoke(cli, args, env={"ANTE_MEMBER_TOKEN": ""})

    assert result.exit_code == 0, result.output
    assert _FakeClient.timeouts == [(command, seconds)]


def test_deadlines_exceed_the_lifecycle_worst_case() -> None:
    stop_worst = reply_budget(STOP_PLAN[Reason.COMMAND], MAX_STEP_TIMEOUT_SECONDS)
    delete_worst = stop_worst + reply_budget(DELETE_PLAN, MAX_STEP_TIMEOUT_SECONDS)

    assert (stop_worst, delete_worst) == (210.0, 330.0)
    assert bot_cli.BOT_STOP_TIMEOUT_SECONDS > stop_worst
    assert bot_cli.BOT_REMOVE_TIMEOUT_SECONDS > delete_worst


def test_ipc_send_default_deadline_is_client_default() -> None:
    asyncio.run(ipc_send("bot.start", {"bot_id": "bot-1"}))

    assert _FakeClient.timeouts == [("bot.start", DEFAULT_TIMEOUT)]


def test_long_deadline_does_not_stretch_the_connect_step(tmp_path: Path) -> None:
    sock = tmp_path / "ante.sock"
    sock.touch()
    waited: list[float] = []

    async def _wait_for(awaitable: Any, timeout: float) -> Any:
        waited.append(timeout)
        awaitable.close()
        raise TimeoutError

    client = IPCClient(socket_path=str(sock), timeout=360.0)
    with (
        patch("ante.ipc.client.asyncio.wait_for", _wait_for),
        pytest.raises(IPCTimeoutError),
    ):
        asyncio.run(client.send("bot.remove", {"bot_id": "bot-1"}))

    assert waited == [DEFAULT_TIMEOUT]
