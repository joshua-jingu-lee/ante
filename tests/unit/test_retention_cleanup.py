"""보존 기간이 지난 기록의 정리 — 실제 루프와 실제 배선 (#3822).

루프는 ``main._retention_cleanup_loop``를 직접 부르고, 배선은 ``_init_core``,
마이그레이션, ``_init_services``, ``_shutdown``, ``main()``을 실제로 부른다. 서버의
소켓과 신호 처리기는 없다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

import pytest

import ante.core.log as core_log_mod
import ante.main as main_module
import ante.update.checker as checker_mod
from ante.audit import AuditLogger
from ante.config import Config
from ante.core import clock
from ante.core.database import Database
from ante.db.migrations import run_migrations
from ante.eventbus.history import EventHistoryStore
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


# ── 배선 ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(core_log_mod, "setup_logging", lambda config: None)
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path))
    return tmp_path


def _write_config(config_dir: Path, retention_days: int) -> None:
    (config_dir / "system.toml").write_text(
        f"[audit]\nretention_days = {retention_days}\n", encoding="utf-8"
    )


async def _seed(config_dir: Path) -> None:
    """앞선 실행이 남긴 감사 로그 셋과 이벤트 로그 하나."""
    path = Config.load(config_dir=config_dir).resolve_path("db.path", "db/ante.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    seed = Database(str(path))
    await seed.connect()
    try:
        await AuditLogger(db=seed).initialize()
        await _add_audit(seed, "eight", 8)
        await _add_audit(seed, "six", 6)
        await EventHistoryStore(db=seed).initialize()
        at = (clock.now(UTC) - timedelta(days=400)).isoformat()
        await seed.execute(
            "INSERT INTO event_log (event_id, event_type, timestamp, payload)"
            " VALUES ('e-old', 'OrderRequestEvent', ?, '{}')",
            (at,),
        )
    finally:
        await seed.close()


@pytest.fixture
async def boot(config_dir: Path) -> AsyncIterator[Callable[[], Awaitable[Any]]]:
    """실제 초기화 함수로 감사 로그까지 띄운다. 끝나면 남은 태스크와 DB를 닫는다."""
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
        task = s.audit_cleanup_task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if s.db is not None:
            await asyncio.wait_for(s.db.close(), 5.0)


async def test_boot_cleans_the_audit_log_with_the_configured_days(
    config_dir: Path, boot: Callable[[], Awaitable[Any]]
) -> None:
    """기동 뒤 곧 설정한 보존 기간으로 정리하고, 종료가 그 태스크를 끝낸다. 이벤트
    로그는 정리하지 않는다."""
    _write_config(config_dir, 7)
    await _seed(config_dir)
    s = await boot()

    async def cleaned() -> bool:
        return "eight" not in await _actions(s.db)

    await _until(cleaned)
    assert await _actions(s.db) == ["six"]
    kept = await s.db.fetch_all("SELECT id FROM event_log WHERE event_id = 'e-old'")
    assert len(kept) == 1
    task = s.audit_cleanup_task
    assert not task.done()
    assert task.get_coro().cr_frame.f_locals["interval"] == DAY

    await asyncio.wait_for(main_module._shutdown(s), 30.0)

    assert task.cancelled()


@pytest.mark.parametrize("retention_days", [0, -1])
async def test_boot_without_retention_starts_no_cleanup(
    config_dir: Path, boot: Callable[[], Awaitable[Any]], retention_days: int
) -> None:
    """보존 기간이 0 이하이면 정리를 시작하지 않는다."""
    _write_config(config_dir, retention_days)
    await _seed(config_dir)

    s = await boot()

    assert s.audit_cleanup_task is None
    assert await _actions(s.db) == ["eight", "six"]


class _Probe:
    """정리를 붙들고, DB를 닫는 순간에 그 정리가 끝나 있었는지 적는다."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.started = asyncio.Event()
        self.running = False
        self.running_at_close: list[bool] = []
        original_close = Database.close

        async def held(_audit: AuditLogger, _days: int) -> int:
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

        monkeypatch.setattr(AuditLogger, "cleanup", held)
        monkeypatch.setattr(Database, "close", close)


async def test_shutdown_ends_the_cleanup_before_closing_the_db(
    config_dir: Path,
    boot: Callable[[], Awaitable[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = await boot()
    task = s.audit_cleanup_task
    probe = _Probe(monkeypatch)
    # 첫 정리는 이미 태스크에 실려 있다: 새로 띄워 붙든다.
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    s.audit_cleanup_task = asyncio.create_task(
        main_module._retention_cleanup_loop("감사 로그", s.audit_logger, 90)
    )
    await asyncio.wait_for(probe.started.wait(), 10.0)

    await asyncio.wait_for(main_module._shutdown(s), 30.0)

    assert probe.running_at_close == [False]


async def test_failed_boot_ends_the_cleanup_before_closing_the_db(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """기동이 정리의 도중에 실패해도 정리를 거둔 뒤에 DB를 닫고, 원래 오류를 올린다."""
    probe = _Probe(monkeypatch)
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
        assert s.audit_cleanup_task is not None
        assert s.audit_cleanup_task.cancelled()
    finally:
        for s in seen:
            if s.audit_cleanup_task is not None:
                s.audit_cleanup_task.cancel()
                await asyncio.gather(s.audit_cleanup_task, return_exceptions=True)
