"""보존 기간이 지난 기록의 정리 — 실제 루프와 실제 배선 (#3822, #3828).

루프는 ``main._retention_cleanup_loop``를 직접 부르고, 배선은 ``_init_core``,
마이그레이션, ``_init_services``, ``_shutdown``, ``main()``을 실제로 부른다. 서버의
소켓과 신호 처리기는 없다.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import ante.core.log as core_log_mod
import ante.eventbus.events as events_mod
import ante.main as main_module
import ante.update.checker as checker_mod
from ante.audit import AuditLogger
from ante.config import Config
from ante.core import clock
from ante.core.database import Database
from ante.db.migrations import run_migrations
from ante.eventbus.events import (
    BotStepCompletedEvent,
    Event,
    ExternalSignalEvent,
    OrderRequestEvent,
)
from ante.eventbus.history import EventHistoryStore
from ante.member.models import Member, MemberRole, MemberType
from tests.conftest import ManualClock

DAY = 86400.0
REAL_SLEEP = asyncio.sleep


async def _until(done: Callable[[], Awaitable[bool]], guard: float = 10.0) -> None:
    async def poll() -> None:
        while not await done():
            await REAL_SLEEP(0.005)

    await asyncio.wait_for(poll(), guard)


async def _add_audit(db: Database, action: str, days_old: float) -> None:
    at = clock.now(UTC) - timedelta(days=days_old)
    await db.execute(
        "INSERT INTO audit_log (member_id, action, resource, detail, ip, created_at)"
        " VALUES (?, ?, '', '', '', ?)",
        ("m", action, at.strftime("%Y-%m-%dT%H:%M:%S")),
    )


async def _add_event(
    store: EventHistoryStore, cls: type[Event], days_old: float, **fields: Any
) -> None:
    if cls._requires_account_id:
        fields.setdefault("account_id", "acc-test")
    at = clock.now(UTC) - timedelta(days=days_old)
    await store.record(cls(timestamp=at, **fields))


async def _event_types(db: Database) -> list[str]:
    rows = await db.fetch_all("SELECT event_type FROM event_log ORDER BY id")
    return [row["event_type"] for row in rows]


async def _actions(db: Database) -> list[str]:
    rows = await db.fetch_all("SELECT action FROM audit_log ORDER BY id")
    return [row["action"] for row in rows]


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "retention.db"))
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


# ── 실제 루프 ────────────────────────────────────────────────────────────────


class _FlakyStore:
    """첫 정리만 실패하는 감사 로그."""

    def __init__(self, inner: AuditLogger, failures: int) -> None:
        self._inner = inner
        self._failures = failures
        self.days: list[int] = []

    async def cleanup(self, retention_days: int) -> int:
        self.days.append(retention_days)
        if len(self.days) <= self._failures:
            raise RuntimeError("temporary")
        return await self._inner.cleanup(retention_days)


@pytest.mark.parametrize("failures", [0, 1], ids=["ok", "first-round-fails"])
async def test_loop_cleans_first_and_then_once_a_day(
    db: Database,
    manual_clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    failures: int,
) -> None:
    """루프는 잠들기 전에 한 번 정리하고, 하루를 자고 다시 정리한다. 한 번의 오류는
    루프를 끝내지 않는다."""
    audit = AuditLogger(db=db)
    await audit.initialize()
    await _add_audit(db, "old", 91)
    await _add_audit(db, "tomorrow", 89.5)
    await _add_audit(db, "recent", 1)
    store = _FlakyStore(audit, failures)
    seen: list[tuple[float, list[str]]] = []

    async def day_passes(delay: float, *_args: Any) -> None:
        seen.append((delay, await _actions(db)))
        if len(seen) == 2:
            raise asyncio.CancelledError
        manual_clock.advance(delay)

    monkeypatch.setattr(main_module.asyncio, "sleep", day_passes)
    with pytest.raises(asyncio.CancelledError):
        await main_module._retention_cleanup_loop("감사 로그", store, 90)

    first = ["old", "tomorrow", "recent"] if failures else ["tomorrow", "recent"]
    assert seen == [(DAY, first), (DAY, ["recent"])]
    assert store.days == [90, 90]


def _event_classes() -> list[type[Event]]:
    """``events.py``에 정의된 이벤트의 전수."""
    return [
        cls
        for _, cls in inspect.getmembers(events_mod, inspect.isclass)
        if issubclass(cls, Event)
        and cls is not Event
        and cls.__module__ == events_mod.__name__
    ]


async def test_loop_keeps_only_order_requests_and_external_signals(
    db: Database, manual_clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """보존 기간이 지난 행은 두 타입만 남고 나머지는 모두 지워진다. 최근의 행은 타입과
    상관없이 남았다가, 하루 뒤의 정리에서 새로 지난 것이 지워진다. 이름은 글자로 본다 —
    클래스의 이름을 바꾸면 이미 저장된 행을 잃는다."""
    kept = {"ExternalSignalEvent", "OrderRequestEvent"}
    store = EventHistoryStore(db=db)
    await store.initialize()
    classes = _event_classes()
    names = [cls.__name__ for cls in classes]
    assert len(names) > 40 and kept < set(names)
    for days_old in (30.5, 29.5, 1):
        for cls in classes:
            await _add_event(store, cls, days_old)
    seen: list[tuple[float, list[str]]] = []

    async def day_passes(delay: float, *_args: Any) -> None:
        seen.append((delay, await _event_types(db)))
        if len(seen) == 2:
            raise asyncio.CancelledError
        manual_clock.advance(delay)

    monkeypatch.setattr(main_module.asyncio, "sleep", day_passes)
    with pytest.raises(asyncio.CancelledError):
        await main_module._retention_cleanup_loop("이벤트 로그", store, 30)

    old = [name for name in names if name in kept]
    assert seen == [(DAY, [*old, *names, *names]), (DAY, [*old, *old, *names])]


# ── 배선 ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(core_log_mod, "setup_logging", lambda config: None)
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path))
    return tmp_path


def _write_config(config_dir: Path, audit_days: int, event_days: int) -> None:
    (config_dir / "system.toml").write_text(
        f"[audit]\nretention_days = {audit_days}\n\n"
        f"[db]\nevent_log_retention_days = {event_days}\n",
        encoding="utf-8",
    )


async def _seed(config_dir: Path) -> None:
    """앞선 실행이 남긴 감사 로그와 이벤트 로그."""
    path = Config.load(config_dir=config_dir).resolve_path("db.path", "db/ante.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    seed = Database(str(path))
    await seed.connect()
    try:
        await AuditLogger(db=seed).initialize()
        await _add_audit(seed, "eight", 8)
        await _add_audit(seed, "six", 6)
        events = EventHistoryStore(db=seed)
        await events.initialize()
        await _add_event(events, OrderRequestEvent, 400, reason="원문")
        await _add_event(events, ExternalSignalEvent, 400, reason="근거")
        await _add_event(events, BotStepCompletedEvent, 8, message="eight")
        await _add_event(events, BotStepCompletedEvent, 6, message="six")
    finally:
        await seed.close()


async def _texts(db: Database) -> list[str]:
    """``_seed``가 넣은 이벤트 가운데 남은 것의 글."""
    rows = await EventHistoryStore(db=db).query(limit=1000)
    payloads = [row["payload"] for row in reversed(rows)]
    texts = [p.get("reason") or p.get("message") for p in payloads]
    return [t for t in texts if t in {"원문", "근거", "eight", "six"}]


@pytest.fixture
async def boot(config_dir: Path) -> AsyncIterator[Callable[[], Awaitable[Any]]]:
    """실제 초기화 함수로 두 정리까지 띄운다. 끝나면 남은 태스크와 DB를 닫는다."""
    built: list[main_module.Services] = []

    async def _boot() -> main_module.Services:
        s = main_module.Services(config=Config.load(config_dir=config_dir))
        built.append(s)
        await main_module._init_core(s)
        assert s.db is not None and s.config is not None
        await run_migrations(s.db, data_path=s.config.data_root())
        await main_module._init_services(s)
        return s

    yield _boot
    for s in built:
        await _end(s.audit_cleanup_task, s.event_log_cleanup_task)
        if s.db is not None:
            await asyncio.wait_for(s.db.close(), 5.0)


async def test_boot_cleans_both_logs_with_the_configured_days(
    config_dir: Path,
    boot: Callable[[], Awaitable[Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """기동 뒤 곧 각자의 설정한 보존 기간으로 정리하고, 종료가 그 태스크들을 끝낸다.
    이벤트 로그의 주문 요청과 외부 시그널은 남는다. 기동 로그가 적용된 일수를 낸다."""
    _write_config(config_dir, 7, 7)
    await _seed(config_dir)
    with caplog.at_level(logging.INFO, logger="ante.main"):
        s = await boot()

    async def cleaned() -> bool:
        return "eight" not in [*await _actions(s.db), *await _texts(s.db)]

    await _until(cleaned)
    assert await _actions(s.db) == ["six"]
    assert await _texts(s.db) == ["원문", "근거", "six"]
    for label in ("감사 로그", "이벤트 로그"):
        started = f"{label} 정리 스케줄러 시작 (보존: 7일, 주기: 24시간)"
        assert caplog.messages.count(started) == 1
    tasks = [s.audit_cleanup_task, s.event_log_cleanup_task]
    for task in tasks:
        assert not task.done()
        assert task.get_coro().cr_frame.f_locals["interval"] == DAY

    await asyncio.wait_for(main_module._shutdown(s), 30.0)

    assert [task.cancelled() for task in tasks] == [True, True]


async def test_boot_reads_each_retention_from_its_own_key(
    config_dir: Path, boot: Callable[[], Awaitable[Any]]
) -> None:
    """한쪽을 꺼도 다른 쪽은 돈다. 이벤트 로그의 일수는 감사 로그의 키와 별개다."""
    _write_config(config_dir, 0, 7)
    await _seed(config_dir)
    s = await boot()

    async def cleaned() -> bool:
        return "eight" not in await _texts(s.db)

    await _until(cleaned)
    assert s.audit_cleanup_task is None
    assert await _actions(s.db) == ["eight", "six"]


async def test_boot_without_the_key_keeps_events_for_30_days(
    config_dir: Path, boot: Callable[[], Awaitable[Any]]
) -> None:
    """키가 없으면 30일이다."""
    s = await boot()

    task = s.event_log_cleanup_task
    assert task.get_coro().cr_frame.f_locals["retention_days"] == 30


@pytest.mark.parametrize("retention_days", [0, -1])
async def test_boot_without_retention_starts_no_cleanup(
    config_dir: Path, boot: Callable[[], Awaitable[Any]], retention_days: int
) -> None:
    """보존 기간이 0 이하이면 정리를 시작하지 않는다."""
    _write_config(config_dir, retention_days, retention_days)
    await _seed(config_dir)

    s = await boot()

    assert s.audit_cleanup_task is None
    assert s.event_log_cleanup_task is None
    assert await _actions(s.db) == ["eight", "six"]
    assert await _texts(s.db) == ["원문", "근거", "eight", "six"]


async def _end(*tasks: asyncio.Task[Any] | None) -> None:
    for task in tasks:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


_STORES = pytest.mark.parametrize(
    ("store_cls", "task_name"),
    [
        (AuditLogger, "audit_cleanup_task"),
        (EventHistoryStore, "event_log_cleanup_task"),
    ],
    ids=["audit", "event-log"],
)


class _Probe:
    """한 저장소의 정리를 붙들고, DB를 닫는 순간에 그것이 끝나 있었는지 적는다."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, store_cls: type) -> None:
        self.started = asyncio.Event()
        self.running = False
        self.running_at_close: list[bool] = []
        original_close = Database.close

        async def held(_store: Any, _days: int) -> int:
            self.running = True
            self.started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.running = False
            return 0

        async def close(database: Database) -> None:
            self.running_at_close.append(self.running)
            await original_close(database)

        monkeypatch.setattr(store_cls, "cleanup", held)
        monkeypatch.setattr(Database, "close", close)


@_STORES
async def test_shutdown_ends_the_cleanup_before_closing_the_db(
    config_dir: Path,
    boot: Callable[[], Awaitable[Any]],
    monkeypatch: pytest.MonkeyPatch,
    store_cls: type,
    task_name: str,
) -> None:
    probe = _Probe(monkeypatch, store_cls)
    s = await boot()
    assert getattr(s, task_name) is not None
    await asyncio.wait_for(probe.started.wait(), 10.0)

    await asyncio.wait_for(main_module._shutdown(s), 30.0)

    assert probe.running_at_close == [False]


@_STORES
async def test_failed_boot_ends_the_cleanup_before_closing_the_db(
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    store_cls: type,
    task_name: str,
) -> None:
    """기동이 정리의 도중에 실패해도 정리를 거둔 뒤에 DB를 닫고, 원래 오류를 올린다."""
    probe = _Probe(monkeypatch, store_cls)
    seen: list[main_module.Services] = []

    async def no_update_check() -> None:
        return None

    async def failing_init_account(s: main_module.Services) -> None:
        seen.append(s)
        await asyncio.wait_for(probe.started.wait(), 10.0)
        raise RuntimeError("boot failed")

    monkeypatch.setattr(checker_mod, "check_update_on_startup", no_update_check)
    monkeypatch.setattr(main_module, "_init_account", failing_init_account)
    monkeypatch.setattr(
        main_module, "_LEGACY_PID_FALLBACK", config_dir / "legacy" / "ante.pid"
    )
    try:
        with pytest.raises(RuntimeError, match="boot failed"):
            await asyncio.wait_for(main_module.main(), 30.0)
        assert probe.running_at_close == [False]
        (s,) = seen
        assert getattr(s, task_name).cancelled()
    finally:
        for s in seen:
            await _end(s.audit_cleanup_task, s.event_log_cleanup_task)


# ── 정리 뒤의 `bot logs` ─────────────────────────────────────────────────────


def test_bot_logs_shows_only_steps_left_by_the_cleanup(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """보존 기간이 지나 정리된 스텝은 ``bot logs``에 나오지 않고 ``total``도 준다."""
    from ante.cli.main import cli

    async def prepare() -> None:
        path = Config.load(config_dir=config_dir).resolve_path("db.path", "db/ante.db")
        path.parent.mkdir(parents=True, exist_ok=True)
        database = Database(str(path))
        await database.connect()
        try:
            await database.execute_script(
                "CREATE TABLE bots (bot_id TEXT PRIMARY KEY, status TEXT);"
                "INSERT INTO bots VALUES ('bot-1', 'created');"
            )
            store = EventHistoryStore(db=database)
            await store.initialize()
            for days_old, text in ((31, "old"), (29, "recent")):
                await _add_event(
                    store,
                    BotStepCompletedEvent,
                    days_old,
                    bot_id="bot-1",
                    result="success",
                    message=text,
                )
            await store.cleanup(30)
        finally:
            await database.close()

    asyncio.run(prepare())
    member = Member(
        member_id="m",
        type=MemberType.HUMAN,
        role=MemberRole.MASTER,
        org="default",
        name="m",
        status="active",
        scopes=[],
    )
    monkeypatch.setattr(
        "ante.cli.main.authenticate_member",
        lambda ctx: ctx.obj.update({"member": member}),
    )

    result = CliRunner().invoke(cli, ["--format", "json", "bot", "logs", "bot-1"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert [row["message"] for row in data["logs"]] == ["recent"]
    assert data["total"] == 1
