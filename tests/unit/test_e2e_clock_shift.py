"""시계를 옮기는 끼움과 그 틀 (#3826). 서버와 신호 없이 돈다."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import tomllib
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.core import clock
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.treasury.treasury import Treasury
from tests.e2e import harness
from tests.e2e.harness import DaemonHarness, HarnessError
from tests.e2e.netguard import clock_shift

KST = timezone(timedelta(hours=9))
SHIFT = 100_000.25
SLACK = timedelta(seconds=30)
PID, NEXT_PID = 910001, 910002


@pytest.fixture
def restored() -> Iterator[None]:
    """끼움이 바꾼 전역 시계를 되돌린다."""
    before = clock.current_clock()
    try:
        yield
    finally:
        clock.set_clock(before)


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


class TestClock:
    @pytest.mark.parametrize("tz", [UTC, KST, None], ids=["utc", "kst", "naive"])
    def test_now_moves_by_the_shift(self, tz: timezone | None) -> None:
        moved = clock_shift.ShiftedClock(SHIFT).now(tz)
        assert moved.tzinfo is tz
        expected = datetime.now(tz) + timedelta(seconds=SHIFT)
        assert abs(moved - expected) < SLACK

    def test_monotonic_does_not_move(self) -> None:
        before = clock.SystemClock().monotonic()
        value = clock_shift.ShiftedClock(SHIFT).monotonic()
        assert before <= value <= clock.SystemClock().monotonic()

    def test_install_moves_the_product_clock_and_leaves_the_pid(
        self, restored: None, tmp_path: Path
    ) -> None:
        marker = tmp_path / "pids"
        clock_shift.install(SHIFT, marker, set_clock=clock.set_clock)
        assert clock.now(UTC) - datetime.now(UTC) > timedelta(seconds=SHIFT) - SLACK
        assert _lines(marker) == [f"{os.getpid()} {SHIFT!r}"]

    def test_a_failed_install_leaves_no_pid(self, tmp_path: Path) -> None:
        def _broken(new: object) -> None:
            raise RuntimeError("set_clock")

        with pytest.raises(RuntimeError):
            clock_shift.install(SHIFT, tmp_path / "pids", set_clock=_broken)
        assert list(tmp_path.iterdir()) == []

    def test_a_shift_that_is_not_a_number_leaves_no_pid(self, tmp_path: Path) -> None:
        installed: list[object] = []
        with pytest.raises(ValueError):
            clock_shift.install(
                float("nan"), tmp_path / "pids", set_clock=installed.append
            )
        assert (installed, list(tmp_path.iterdir())) == ([], [])

    def test_importing_the_module_installs_nothing(self) -> None:
        assert clock_shift.SHIFT_ENV not in os.environ
        assert type(clock.current_clock()) is clock.SystemClock

    def test_the_guard_reads_the_same_variable(self) -> None:
        source = (harness.NETGUARD_DIR / "sitecustomize.py").read_text(encoding="utf-8")
        assert f'CLOCK_SHIFT_ENV = "{clock_shift.SHIFT_ENV}"' in source


# ── 틀 ──────────────────────────────────────────────────────────────────


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[DaemonHarness]:
    """임시 루트만 만든 하네스. ``cleanup``은 신호를 다루므로 부르지 않는다."""
    monkeypatch.delenv(harness.INSTALLED_BIN_ENV, raising=False)
    monkeypatch.delenv(harness.RECORD_DIR_ENV, raising=False)
    made = DaemonHarness.create()
    try:
        yield made
    finally:
        made._close_log()
        shutil.rmtree(made.root)


Boot = Callable[..., dict[str, str]]


@pytest.fixture
def boot(env: DaemonHarness, monkeypatch: pytest.MonkeyPatch) -> Boot:
    """곧바로 준비되는 데몬의 대역을 ``start``로 띄우고 그 데몬이 받은 환경을 준다.

    ``marks``는 표지에 적힐 줄이다. 주지 않으면 받은 환경의 끼움이 실린 것처럼 적는다.
    """
    env.token = "t"
    env.socket_path.parent.mkdir()
    monkeypatch.setattr(env, "cli", lambda *args, **kwargs: {})

    def _boot(pid: int, *, marks: list[str] | None = None) -> dict[str, str]:
        given: dict[str, str] = {}

        def _popen(argv: list[str], **kwargs: Any) -> SimpleNamespace:
            given.update(kwargs["env"])
            shift = given.get(clock_shift.SHIFT_ENV)
            lines = marks
            if lines is None:
                lines = [] if shift is None else [f"{pid} {shift}"]
            with open(env.clock_marker_path, "a", encoding="utf-8") as fh:
                fh.writelines(line + "\n" for line in lines)
            env.pid_path.write_text(str(pid))
            env.socket_path.touch()
            return SimpleNamespace(poll=lambda: None)

        fake = SimpleNamespace(
            Popen=_popen, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT
        )
        monkeypatch.setattr(harness, "subprocess", fake)
        env.start()
        return given

    return _boot


def _ended(env: DaemonHarness) -> None:
    env.proc = SimpleNamespace(poll=lambda: 0)  # type: ignore[assignment]


def _in(hours: float) -> datetime:
    return datetime.now(KST) + timedelta(hours=hours)


class TestEnv:
    def test_without_a_clock_nothing_is_added(self, env: DaemonHarness) -> None:
        before = env.env()
        assert not {clock_shift.SHIFT_ENV, clock_shift.MARKER_ENV} & before.keys()
        env.set_clock(_in(1))
        after = env.env()
        shift = float(after.pop(clock_shift.SHIFT_ENV))
        assert after == before | {clock_shift.MARKER_ENV: str(env.clock_marker_path)}
        assert abs(shift - 3600) < SLACK.total_seconds()

    def test_a_child_of_that_environment_sees_the_moved_clock(
        self, env: DaemonHarness
    ) -> None:
        """CLI와 데몬이 받는 환경 그대로 파이썬을 띄운다(서버는 없다)."""
        at = _in(48)
        env.set_clock(at)
        code = """
            import json, os
            from datetime import UTC
            from ante.core import clock
            print(json.dumps([os.getpid(), clock.now(UTC).isoformat()]))
        """
        proc = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(code)],
            env=env.env(),
            cwd=env.work_dir,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        pid, seen = json.loads(proc.stdout)
        assert timedelta(0) <= datetime.fromisoformat(seen) - at < timedelta(minutes=2)
        assert env.clock_pids() == env.guarded_pids() == {pid}
        assert "sitecustomize" not in proc.stderr

    def test_now_is_the_time_the_children_see(self, env: DaemonHarness) -> None:
        assert abs(env.now() - datetime.now(UTC)) < SLACK
        at = _in(48)
        env.set_clock(at)
        assert timedelta(0) <= env.now() - at < SLACK


class TestStart:
    def test_the_next_boot_carries_the_new_shift(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        shifts = []
        for hours, pid in ((1, PID), (2, NEXT_PID)):
            env.set_clock(_in(hours))
            given = boot(pid)
            assert given == env.env()
            shifts.append(float(given[clock_shift.SHIFT_ENV]))
            _ended(env)
        assert abs(shifts[1] - shifts[0] - 3600) < SLACK.total_seconds()
        assert env.clock_pids() == {PID, NEXT_PID}

    def test_without_a_clock_the_daemon_starts_unmoved(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        assert clock_shift.SHIFT_ENV not in boot(PID)

    @pytest.mark.parametrize(
        ("marks", "message"),
        [
            ([], "실리지 않았다"),
            ([f"{NEXT_PID} 3600.0"], "실리지 않았다"),
            ([f"{PID} 1.0"], "차이가 다르다"),
        ],
        ids=["none", "another-pid", "another-shift"],
    )
    def test_a_daemon_without_that_clock_fails_the_start(
        self, env: DaemonHarness, boot: Boot, marks: list[str], message: str
    ) -> None:
        env.set_clock(_in(1))
        with pytest.raises(HarnessError, match=message):
            boot(PID, marks=marks)

    def test_a_clock_nobody_set_fails_the_start(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        with pytest.raises(HarnessError, match="정하지 않은 시계"):
            boot(PID, marks=[f"{PID} 3600.0"])


class TestWhileUp:
    def test_the_clock_and_the_rows_wait_for_the_daemon_to_end(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        env.set_clock(_in(1))
        boot(PID)
        before = env.env()
        with pytest.raises(HarnessError, match="떠 있는 동안"):
            env.set_clock(_in(2))
        with pytest.raises(HarnessError, match="떠 있는 동안"):
            env.add_snapshot("test", date(2026, 1, 2), 1.0)
        assert env.env() == before
        assert not env.db_path.exists()


def test_add_snapshot_inserts_a_row_the_product_reads(env: DaemonHarness) -> None:
    """제품이 만든 표에 넣고 제품의 조회로 읽는다."""
    env.db_path.parent.mkdir()

    async def _with_treasury(day: str) -> dict[str, Any] | None:
        db = Database(str(env.db_path))
        await db.connect()
        try:
            treasury = Treasury(db=db, eventbus=EventBus(), account_id="test")
            await treasury.initialize()
            return await treasury.get_daily_snapshot(day)
        finally:
            await db.close()

    assert asyncio.run(_with_treasury("2026-01-02")) is None
    env.add_snapshot("test", date(2026, 1, 2), 10_000_000)
    row = asyncio.run(_with_treasury("2026-01-02"))
    assert row is not None
    assert row["total_asset"] == 10_000_000


def test_add_snapshot_does_not_create_a_database(env: DaemonHarness) -> None:
    with pytest.raises(sqlite3.OperationalError):
        env.add_snapshot("test", date(2026, 1, 2), 1.0)
    assert not env.db_path.exists()


# ── 휠의 경계 ───────────────────────────────────────────────────────────


class TestWheel:
    """배포되는 것은 ``src/ante``뿐이고 그 안에 e2e의 끼움이 없다."""

    def test_the_wheel_is_built_from_the_package_only(self) -> None:
        text = (harness.REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        build = tomllib.loads(text)["tool"]["hatch"]["build"]
        assert build == {"targets": {"wheel": {"packages": ["src/ante"]}}}

    def test_the_package_has_no_injection(self) -> None:
        names = {path.name for path in harness.NETGUARD_DIR.glob("*.py")}
        assert {"sitecustomize.py", "clock_shift.py"} <= names
        sources = sorted((harness.REPO_ROOT / "src").rglob("*.py"))
        assert sources
        assert [p.name for p in sources if p.name in names] == []
        marked = [p.name for p in sources if b"ANTE_E2E_" in p.read_bytes()]
        assert marked == []
