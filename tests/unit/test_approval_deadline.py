"""결재의 기한 — 기한이 지난 요청은 만료 처리를 기다리지 않고 승인되지 않는다 (#3822).

승인의 길마다 전용 칸이 있다: 서비스, IPC, CLI, 텔레그램의 버튼, 실행에 실패한 결재의
재승인, 요청을 만들 때의 전결. 시계는 ``manual_clock``이고 만료의 주기는 실제 루프
(``main._approval_expire_loop``)를 부른다.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

import ante.main as main_module
from ante.approval.auto_approve import AutoApproveConfig, AutoApproveEvaluator
from ante.approval.errors import ApprovalStatusConflictError
from ante.approval.models import ApprovalRequest, ApprovalStatus
from ante.approval.service import ApprovalService
from ante.cli.main import cli
from ante.core.database import Database
from ante.core.registry import ServiceRegistry
from ante.eventbus.bus import EventBus
from ante.eventbus.events import ApprovalResolvedEvent, NotificationEvent
from ante.ipc.client import IPCClient
from ante.ipc.registry import CommandRegistry, register_all_handlers
from ante.ipc.server import IPCServer
from ante.member.models import Member, MemberRole, MemberType
from ante.notification.telegram_receiver import TelegramCommandReceiver
from tests.conftest import DEFAULT_MANUAL_CLOCK_AT, ManualClock

HOUR = 3600.0
DEADLINE = (DEFAULT_MANUAL_CLOCK_AT + timedelta(hours=1)).isoformat()
MASTER = Member(
    member_id="master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Master",
    status="active",
    scopes=["approval:read", "approval:write", "approval:admin"],
)


@dataclass
class _Env:
    db: Database
    svc: ApprovalService
    clock: ManualClock
    executed: list[dict[str, Any]] = field(default_factory=list)
    resolved: list[tuple[str, str, str]] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    failure: Exception | None = None

    async def create(self, expires_at: str = DEADLINE, title: str = "t") -> str:
        request = await self.svc.create(
            "bot_stop",
            "agent",
            title,
            params={"bot_id": "b1"},
            expires_at=expires_at,
        )
        return request.id

    async def failed(self, expires_at: str = DEADLINE) -> str:
        """기한 안에 승인했지만 실행에 실패한 결재."""
        approval_id = await self.create(expires_at)
        self.failure = RuntimeError("boom")
        request = await self.svc.approve(approval_id, "cli")
        self.failure = None
        assert request.status == ApprovalStatus.EXECUTION_FAILED
        self.forget()
        return approval_id

    def forget(self) -> None:
        for seen in (self.executed, self.resolved, self.notices):
            seen.clear()

    async def stored(self, approval_id: str) -> ApprovalRequest:
        request = await self.svc.get(approval_id)
        assert request is not None
        return request

    async def outcome(self, approval_id: str) -> dict[str, Any]:
        """ID를 지운 저장된 상태와 생성 뒤의 이력, 이벤트, 알림."""
        request = await self.stored(approval_id)
        return {
            "status": str(request.status),
            "resolved": (request.resolved_at, request.resolved_by),
            "history": request.history[1:],
            "events": [e[1:] for e in self.resolved if e[0] == approval_id],
            "notices": [
                n.replace(approval_id, "<id>") for n in self.notices if approval_id in n
            ],
        }


@pytest.fixture
async def env(tmp_path: Path, manual_clock: ManualClock) -> AsyncIterator[_Env]:
    db = Database(str(tmp_path / "approval.db"))
    await db.connect()
    try:
        bus = EventBus()

        async def execute(params: dict[str, Any]) -> None:
            built.executed.append(params)
            if built.failure is not None:
                raise built.failure

        async def on_resolved(event: ApprovalResolvedEvent) -> None:
            built.resolved.append(
                (event.approval_id, str(event.resolution), event.resolved_by)
            )

        async def on_notice(event: NotificationEvent) -> None:
            if event.title == "결재 처리 완료":
                built.notices.append(event.message)

        bus.subscribe(ApprovalResolvedEvent, on_resolved)
        bus.subscribe(NotificationEvent, on_notice)
        svc = ApprovalService(
            db=db,
            eventbus=bus,
            executors={"bot_stop": execute},
            auto_approve_evaluator=AutoApproveEvaluator(
                AutoApproveConfig(enabled=False)
            ),
        )
        await svc.initialize()
        built = _Env(db=db, svc=svc, clock=manual_clock)
        yield built
    finally:
        await db.close()


# ── 승인의 길 ────────────────────────────────────────────────────────────────

Approve = Callable[[str], Awaitable[str]]


@dataclass
class _Lane:
    """승인의 길 하나. ``approve``는 그 길의 답의 문구를 돌려준다."""

    name: str
    approve: Approve


def _registry(svc: ApprovalService) -> ServiceRegistry:
    audit = MagicMock()
    audit.log = AsyncMock(return_value=None)
    return ServiceRegistry(
        account=MagicMock(),
        bot_manager=MagicMock(),
        treasury_manager=MagicMock(),
        dynamic_config=MagicMock(),
        approval=svc,
        reconciler=MagicMock(),
        eventbus=MagicMock(),
        member_service=MagicMock(),
        audit_logger=audit,
    )


@pytest.fixture
async def ipc_socket(env: _Env) -> AsyncIterator[str]:
    """실제 IPC 핸들러를 단 소켓(같은 프로세스 안)."""
    root = Path(tempfile.mkdtemp(prefix="ad", dir="/tmp"))
    commands = CommandRegistry()
    register_all_handlers(commands)
    server = IPCServer(str(root / "t.sock"), _registry(env.svc), commands)
    try:
        await server.start()
        yield server.socket_path
    finally:
        try:
            await server.stop()
        finally:
            shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
async def receiver(env: _Env) -> AsyncIterator[TelegramCommandReceiver]:
    adapter = MagicMock()
    adapter.answer_callback_query = AsyncMock(return_value=True)
    built = TelegramCommandReceiver(
        adapter=adapter, allowed_user_ids=[1], approval_service=env.svc
    )
    built._reply = AsyncMock()  # type: ignore[method-assign]
    try:
        yield built
    finally:
        await built.stop()


@pytest.fixture(params=["service", "ipc", "cli", "telegram"])
def lane(
    request: pytest.FixtureRequest,
    env: _Env,
    ipc_socket: str,
    receiver: TelegramCommandReceiver,
    monkeypatch: pytest.MonkeyPatch,
) -> _Lane:
    async def by_service(approval_id: str) -> str:
        try:
            await env.svc.approve(approval_id, "someone")
        except ApprovalStatusConflictError as exc:
            return str(exc)
        return "ok"

    async def by_ipc(approval_id: str) -> str:
        client = IPCClient(ipc_socket, timeout=10.0)
        reply = await client.send("approval.approve", {"id": approval_id}, "someone")
        if reply["status"] == "ok":
            return "ok"
        assert reply["error"]["code"] == "APPROVAL_STATUS_CONFLICT"
        return str(reply["error"]["message"])

    async def by_cli(approval_id: str) -> str:
        result = await asyncio.to_thread(
            CliRunner().invoke,
            cli,
            ["--format", "json", "approval", "approve", approval_id],
        )
        payload = json.loads(result.stdout or result.output)
        if payload["status"] == "ok":
            assert result.exit_code == 0
            return "ok"
        assert result.exit_code == 1
        assert payload["code"] == "APPROVAL_STATUS_CONFLICT"
        return str(payload["message"])

    async def by_telegram(approval_id: str) -> str:
        await receiver._handle_callback_query(
            {
                "id": "cb",
                "from": {"id": 1},
                "message": {"chat": {"id": 7}},
                "data": f"approve:{approval_id}",
            }
        )
        await asyncio.wait_for(receiver._jobs.join(), 10.0)
        text = str(receiver._reply.call_args.args[1])  # type: ignore[attr-defined]
        return "ok" if text.startswith("✅ 결재 승인 완료") else text

    def as_master(ctx: Any) -> None:
        ctx.obj = ctx.obj or {}
        ctx.obj["member"] = MASTER

    monkeypatch.setattr("ante.cli.main.authenticate_member", as_master)
    monkeypatch.setattr(
        "ante.cli.commands.ipc_helpers.get_socket_path", lambda **_kw: ipc_socket
    )
    lanes = {
        "service": by_service,
        "ipc": by_ipc,
        "cli": by_cli,
        "telegram": by_telegram,
    }
    return _Lane(request.param, lanes[request.param])


async def test_overdue_approve_ends_like_an_expiry_that_ran_first(
    env: _Env, lane: _Lane
) -> None:
    """기한이 지난 승인은 거부되고, 답과 상태와 이력과 이벤트가 만료가 먼저 끝난 뒤의
    승인과 같다. 만료의 알림은 처리자가 system이라 텔레그램의 승인에서도 나간다."""
    swept = await env.create()
    env.clock.advance(HOUR + 1)
    assert await env.svc.expire_stale() == 1
    expected_answer = (await lane.approve(swept)).replace(swept, "<id>")
    expected = await env.outcome(swept)
    late = await env.create()

    answer = (await lane.approve(late)).replace(late, "<id>")

    assert env.executed == []
    assert answer == expected_answer
    assert await env.outcome(late) == expected
    assert expected["status"] == "expired"
    assert expected["events"] == [("expired", "system")]
    assert [h["action"] for h in expected["history"]] == ["expired"]
    (notice,) = expected["notices"]
    assert "처리자: `system`" in notice
    assert "'expired' 에서 'approve' 작업을 수행할 수 없습니다." in answer


@pytest.mark.parametrize("waited", [0.0, HOUR], ids=["early", "at-the-deadline"])
async def test_approve_inside_the_deadline_still_runs(
    env: _Env, lane: _Lane, waited: float
) -> None:
    """기한이 남았거나 기한과 같은 시각의 승인은 실행된다."""
    approval_id = await env.create()
    env.clock.advance(waited)

    assert await lane.approve(approval_id) == "ok"

    assert env.executed == [{"bot_id": "b1"}]
    assert (await env.stored(approval_id)).status == "approved"


async def test_approve_without_a_deadline_still_runs(env: _Env, lane: _Lane) -> None:
    approval_id = await env.create(expires_at="")
    env.clock.advance(1000 * HOUR)

    assert await lane.approve(approval_id) == "ok"
    assert env.executed == [{"bot_id": "b1"}]


async def test_overdue_approve_expires_only_that_request(env: _Env) -> None:
    """승인 한 번은 밀린 다른 만료를 처리하지 않는다."""
    first, second = await env.create(), await env.create()
    env.clock.advance(HOUR + 1)

    with pytest.raises(ApprovalStatusConflictError):
        await env.svc.approve(first)

    assert (await env.stored(first)).status == "expired"
    assert (await env.stored(second)).status == "pending"
    assert [e[0] for e in env.resolved] == [first]


@pytest.mark.parametrize("winner", ["approved", "execution_failed", "pending"])
async def test_overdue_approve_that_loses_the_expiry_is_still_refused(
    env: _Env, winner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """만료 처리에서 져도, 다시 읽은 상태가 승인할 수 있는 상태여도 실행하지 않는다."""
    approval_id = await env.create()
    env.clock.advance(HOUR + 1)
    original = env.db.execute_fetch_one
    lost: list[str] = []

    async def losing(sql: str, params: tuple[Any, ...] = ()) -> Any:
        if not lost:
            lost.append(sql)
            await env.db.execute(
                "UPDATE approvals SET status = ? WHERE id = ?", (winner, approval_id)
            )
            return None
        return await original(sql, params)

    monkeypatch.setattr(env.db, "execute_fetch_one", losing)

    with pytest.raises(ApprovalStatusConflictError) as refused:
        await env.svc.approve(approval_id)

    assert len(lost) == 1
    assert refused.value.current_status == winner
    assert env.executed == []
    assert (await env.stored(approval_id)).status == winner


# ── 실행에 실패한 결재의 재승인 ──────────────────────────────────────────────


async def test_overdue_reapprove_of_a_failed_request_is_refused_and_kept(
    env: _Env, lane: _Lane
) -> None:
    """기한이 지난 재승인은 거부되고 상태와 이력은 그대로다."""
    approval_id = await env.failed()
    before = await env.stored(approval_id)
    env.clock.advance(HOUR + 1)

    answer = await lane.approve(approval_id)

    assert env.executed == []
    assert await env.stored(approval_id) == before
    assert env.resolved == []
    if lane.name == "telegram":
        assert answer == f"ℹ️ 만료된 결재입니다\nID: {approval_id}"
    else:
        assert answer == (
            f"결재 '{approval_id}' 의 만료 기한이 지나 승인할 수 없습니다. "
            "거절하거나 철회한 뒤 새 결재를 올리세요."
        )


async def test_reapprove_of_a_failed_request_inside_the_deadline_runs(
    env: _Env, lane: _Lane
) -> None:
    approval_id = await env.failed()

    assert await lane.approve(approval_id) == "ok"

    assert env.executed == [{"bot_id": "b1"}]
    assert (await env.stored(approval_id)).status == "approved"


@pytest.mark.parametrize("ending", ["abandoned", "cancelled"])
async def test_overdue_failed_request_can_be_ended(env: _Env, ending: str) -> None:
    """기한이 지난 실행 실패의 결재는 거절과 철회로 끝낼 수 있다."""
    approval_id = await env.failed()
    env.clock.advance(HOUR + 1)

    if ending == "abandoned":
        await env.svc.reject(approval_id)
    else:
        await env.svc.cancel(approval_id, "agent")

    assert (await env.stored(approval_id)).status == ending


async def test_overdue_resumed_request_is_refused(env: _Env) -> None:
    """보류를 거쳐도 기한은 그대로라, 보류를 푼 뒤의 승인도 거부된다."""
    approval_id = await env.create()
    await env.svc.hold(approval_id)
    env.clock.advance(HOUR + 1)
    await env.svc.resume(approval_id)

    with pytest.raises(ApprovalStatusConflictError):
        await env.svc.approve(approval_id)

    assert env.executed == []
    assert (await env.stored(approval_id)).status == "expired"


# ── 전결 ─────────────────────────────────────────────────────────────────────


async def test_overdue_request_is_not_auto_approved(env: _Env) -> None:
    """이미 기한이 지난 요청은 전결하지 않고, 만료 처리가 거둔다."""
    env.svc._auto_approve.config = AutoApproveConfig(enabled=True)
    env.clock.advance(HOUR + 1)

    approval_id = await env.create()

    assert env.executed == []
    assert (await env.stored(approval_id)).status == "pending"
    assert await env.svc.expire_stale() == 1
    assert (await env.stored(approval_id)).status == "expired"


@pytest.mark.parametrize("expires_at", [DEADLINE, ""], ids=["left", "none"])
async def test_request_inside_the_deadline_is_auto_approved(
    env: _Env, expires_at: str
) -> None:
    env.svc._auto_approve.config = AutoApproveConfig(enabled=True)

    approval_id = await env.create(expires_at)

    assert env.executed == [{"bot_id": "b1"}]
    stored = await env.stored(approval_id)
    assert (stored.status, stored.resolved_by) == ("approved", "system:auto_approve")


# ── 만료의 실제 루프 ─────────────────────────────────────────────────────────


async def _until(done: Callable[[], Awaitable[bool]], guard: float = 10.0) -> None:
    async def poll() -> None:
        while not await done():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(poll(), guard)


async def test_expire_loop_expires_overdue_requests_and_survives_an_error(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """실제 루프가 기한이 지난 요청만 만료로 바꾸고, 한 번의 오류 뒤에도 돈다."""
    overdue = await env.create()
    left = await env.create((DEFAULT_MANUAL_CLOCK_AT + timedelta(days=9)).isoformat())
    open_ended = await env.create("")
    env.clock.advance(HOUR + 1)
    original = env.svc.expire_stale
    calls: list[int] = []

    async def flaky() -> int:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("temporary")
        return await original()

    monkeypatch.setattr(env.svc, "expire_stale", flaky)
    loop = asyncio.create_task(main_module._approval_expire_loop(env.svc, 0.001))
    try:

        async def expired() -> bool:
            return (await env.stored(overdue)).status == "expired" and len(calls) >= 3

        await _until(expired)
        assert (await env.stored(left)).status == "pending"
        assert (await env.stored(open_ended)).status == "pending"
        assert not loop.done()
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
