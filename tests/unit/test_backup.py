from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from ante.db.backup import _cleanup_old_backups, backup_db

DAY = 86400.0


@pytest.fixture()
def wal_db(tmp_path: Path) -> Path:
    """WAL 모드가 활성화된 테스트 DB를 생성한다."""
    db_path = tmp_path / "ante.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items (name) VALUES ('alpha')")
    conn.execute("INSERT INTO items (name) VALUES ('beta')")
    conn.commit()
    conn.close()
    return db_path


class TestBackupIntegrity:
    """TC-1: WAL 모드 DB 백업 정합성."""

    def test_wal_backup_data_matches(self, wal_db: Path) -> None:
        bak_path = backup_db(wal_db, "001")

        conn = sqlite3.connect(str(bak_path))
        rows = conn.execute("SELECT name FROM items ORDER BY id").fetchall()
        conn.close()

        assert rows == [("alpha",), ("beta",)]


class TestNoWalShm:
    """TC-2: 백업 경로에 -wal, -shm 파일이 없어야 한다."""

    def test_no_wal_shm_files(self, wal_db: Path) -> None:
        bak_path = backup_db(wal_db, "001")

        assert not Path(f"{bak_path}-wal").exists()
        assert not Path(f"{bak_path}-shm").exists()


class TestBackupFileName:
    """TC-3: 백업 파일명 형식 검증."""

    def test_filename_pattern(self, wal_db: Path) -> None:
        bak_path = backup_db(wal_db, "002")

        assert bak_path.name == "ante.db.bak.v002"


class TestOldBackupCleanup:
    """TC-4: 오래된 백업 자동 삭제 — 4개 백업 후 최근 3개만 유지."""

    def test_keeps_only_max_backups(self, wal_db: Path) -> None:
        for i in range(4):
            backup_db(wal_db, f"00{i + 1}")
            time.sleep(0.05)  # mtime 차이 보장

        pattern = f"{wal_db.name}.bak.v*"
        remaining = sorted(wal_db.parent.glob(pattern))

        assert len(remaining) == 3
        assert not (wal_db.parent / "ante.db.bak.v001").exists()


def _reference_mtime(tmp_path: Path) -> float:
    probe = tmp_path / "probe"
    probe.write_bytes(b"")
    return probe.stat().st_mtime


def _make_backup(db_path: Path, version: str, mtime: float) -> Path:
    path = db_path.parent / f"{db_path.name}.bak.v{version}"
    path.write_bytes(b"old")
    os.utime(path, (mtime, mtime))
    return path


def _remaining(db_path: Path) -> set[str]:
    return {p.name for p in db_path.parent.glob(f"{db_path.name}.bak.v*")}


class TestCleanupWithFutureMtime:
    """#3245: 다른 백업의 수정 시각이 미래여도 방금 만든 백업은 지워지지 않는다."""

    def test_returned_backup_exists_when_others_are_in_future(
        self, wal_db: Path
    ) -> None:
        now = _reference_mtime(wal_db.parent)
        for version in ("0.1.0", "0.2.0", "0.3.0"):
            _make_backup(wal_db, version, now + DAY)

        bak_path = backup_db(wal_db, "0.4.0")

        assert bak_path.exists()

    def test_future_backups_are_not_deleted(self, wal_db: Path) -> None:
        now = _reference_mtime(wal_db.parent)
        for version in ("0.1.0", "0.2.0", "0.3.0"):
            _make_backup(wal_db, version, now + DAY)

        backup_db(wal_db, "0.4.0")

        assert _remaining(wal_db) == {
            "ante.db.bak.v0.1.0",
            "ante.db.bak.v0.2.0",
            "ante.db.bak.v0.3.0",
            "ante.db.bak.v0.4.0",
        }

    def test_update_then_migration_backups_both_survive(self, wal_db: Path) -> None:
        now = _reference_mtime(wal_db.parent)
        for version in ("0.1.0", "0.2.0", "0.3.0"):
            _make_backup(wal_db, version, now + DAY)

        update_backup = backup_db(wal_db, "0.4.0")
        migration_backup = backup_db(wal_db, "0.5.0")

        assert update_backup.exists()
        assert migration_backup.exists()
        assert {
            "ante.db.bak.v0.1.0",
            "ante.db.bak.v0.2.0",
            "ante.db.bak.v0.3.0",
        } <= _remaining(wal_db)

    def test_past_backups_keep_latest_three(self, wal_db: Path) -> None:
        now = _reference_mtime(wal_db.parent)
        _make_backup(wal_db, "0.1.0", now - 3 * DAY)
        _make_backup(wal_db, "0.2.0", now - 2 * DAY)
        _make_backup(wal_db, "0.3.0", now - DAY)

        backup_db(wal_db, "0.4.0")

        assert _remaining(wal_db) == {
            "ante.db.bak.v0.2.0",
            "ante.db.bak.v0.3.0",
            "ante.db.bak.v0.4.0",
        }

    def test_same_mtime_backup_is_neither_deleted_nor_counted(
        self, wal_db: Path
    ) -> None:
        now = _reference_mtime(wal_db.parent)
        newest = _make_backup(wal_db, "0.5.0", now)
        tie = _make_backup(wal_db, "0.4.0", now)
        newest_stat = newest.stat()
        os.utime(tie, ns=(newest_stat.st_atime_ns, newest_stat.st_mtime_ns))
        _make_backup(wal_db, "0.1.0", now - 3 * DAY)
        _make_backup(wal_db, "0.2.0", now - 2 * DAY)
        _make_backup(wal_db, "0.3.0", now - DAY)

        _cleanup_old_backups(wal_db, newest)

        assert _remaining(wal_db) == {
            "ante.db.bak.v0.2.0",
            "ante.db.bak.v0.3.0",
            "ante.db.bak.v0.4.0",
            "ante.db.bak.v0.5.0",
        }


class TestMissingSourceDb:
    """TC-5: 원본 DB 미존재 시 오류."""

    def test_raises_on_missing_db(self, tmp_path: Path) -> None:
        missing = tmp_path / "nonexistent.db"

        with pytest.raises(Exception):
            backup_db(missing, "001")


def _listing(directory: Path) -> set[str]:
    return {p.name for p in directory.iterdir()}


def _touch(directory: Path, name: str, mtime: float) -> Path:
    path = directory / name
    path.write_bytes(b"x")
    os.utime(path, (mtime, mtime))
    return path


def _workdir(tmp_path: Path) -> tuple[Path, float]:
    now = _reference_mtime(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    return work, now


class TestCleanupCountsOnlyRealBackups:
    """#3259: 부속 파일은 백업으로 세지도 지우지도 않는다."""

    def test_sidecars_beside_older_backup_do_not_take_slots(
        self, tmp_path: Path
    ) -> None:
        work, now = _workdir(tmp_path)
        _touch(work, "ante.db.bak.v1.0.0", now - 3 * DAY)
        _touch(work, "ante.db.bak.v1.0.0-wal", now - 2 * DAY)
        _touch(work, "ante.db.bak.v1.0.0-shm", now - 2 * DAY + 1)
        newest = _touch(work, "ante.db.bak.v1.1.0", now)

        _cleanup_old_backups(work / "ante.db", newest)

        assert _listing(work) == {
            "ante.db.bak.v1.0.0",
            "ante.db.bak.v1.0.0-wal",
            "ante.db.bak.v1.0.0-shm",
            "ante.db.bak.v1.1.0",
        }

    def test_backup_db_keeps_three_real_backups_beside_wal(self, wal_db: Path) -> None:
        now = _reference_mtime(wal_db.parent)
        (wal_db.parent / "probe").unlink()
        _make_backup(wal_db, "1.0", now - 4 * DAY)
        _make_backup(wal_db, "1.1", now - 3 * DAY)
        _touch(wal_db.parent, "ante.db.bak.v1.1-wal", now - 3 * DAY + 1)
        _make_backup(wal_db, "1.2", now - 2 * DAY)

        backup_db(wal_db, "1.3")

        assert _listing(wal_db.parent) == {
            "ante.db",
            "ante.db.bak.v1.1",
            "ante.db.bak.v1.1-wal",
            "ante.db.bak.v1.2",
            "ante.db.bak.v1.3",
        }

    def test_oldest_sidecar_is_not_deleted_in_place_of_backup(
        self, tmp_path: Path
    ) -> None:
        work, now = _workdir(tmp_path)
        _touch(work, "ante.db.bak.v0.0.9-wal", now - 5 * DAY)
        _touch(work, "ante.db.bak.v0.1", now - 4 * DAY)
        _touch(work, "ante.db.bak.v0.2", now - 3 * DAY)
        _touch(work, "ante.db.bak.v0.3", now - 2 * DAY)
        newest = _touch(work, "ante.db.bak.v0.4", now)

        _cleanup_old_backups(work / "ante.db", newest)

        assert _listing(work) == {
            "ante.db.bak.v0.0.9-wal",
            "ante.db.bak.v0.2",
            "ante.db.bak.v0.3",
            "ante.db.bak.v0.4",
        }

    @pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
    def test_single_sidecar_is_not_counted(self, tmp_path: Path, suffix: str) -> None:
        work, now = _workdir(tmp_path)
        _touch(work, "ante.db.bak.v1.0", now - 3 * DAY)
        _touch(work, f"ante.db.bak.v1.0{suffix}", now - 2 * DAY)
        _touch(work, "ante.db.bak.v1.1", now - DAY)
        newest = _touch(work, "ante.db.bak.v1.2", now)

        _cleanup_old_backups(work / "ante.db", newest)

        assert _listing(work) == {
            "ante.db.bak.v1.0",
            f"ante.db.bak.v1.0{suffix}",
            "ante.db.bak.v1.1",
            "ante.db.bak.v1.2",
        }

    def test_hyphenated_version_is_a_backup(self, tmp_path: Path) -> None:
        work, now = _workdir(tmp_path)
        _touch(work, "ante.db.bak.v1.0.0-rc1", now - 4 * DAY)
        _touch(work, "ante.db.bak.v1.0.0", now - 3 * DAY)
        _touch(work, "ante.db.bak.v1.0.1", now - 2 * DAY)
        newest = _touch(work, "ante.db.bak.v1.1.0", now)

        _cleanup_old_backups(work / "ante.db", newest)

        assert _listing(work) == {
            "ante.db.bak.v1.0.0",
            "ante.db.bak.v1.0.1",
            "ante.db.bak.v1.1.0",
        }


class TestCleanupMatchesLiteralName:
    """#3259: DB 파일 이름은 glob 패턴이 아니라 리터럴로 비교한다."""

    def test_bracket_name_cleans_own_backups_only(self, tmp_path: Path) -> None:
        work, now = _workdir(tmp_path)
        _touch(work, "an1.db.bak.v1", now - 10 * DAY)
        for i in range(1, 5):
            _touch(work, f"an[1].db.bak.v{i}", now - (5 - i) * DAY)
        newest = _touch(work, "an[1].db.bak.v5", now)

        _cleanup_old_backups(work / "an[1].db", newest)

        assert _listing(work) == {
            "an1.db.bak.v1",
            "an[1].db.bak.v3",
            "an[1].db.bak.v4",
            "an[1].db.bak.v5",
        }

    @pytest.mark.parametrize("db_name", ["a[b].db", "a?.db", "a*.db"])
    def test_glob_char_name_keeps_other_db_backups(
        self, tmp_path: Path, db_name: str
    ) -> None:
        work, now = _workdir(tmp_path)
        for i in range(1, 4):
            _touch(work, f"ab.db.bak.v{i}", now - (4 - i) * DAY)
        newest = _touch(work, f"{db_name}.bak.v9", now)

        _cleanup_old_backups(work / db_name, newest)

        assert _listing(work) == {
            "ab.db.bak.v1",
            "ab.db.bak.v2",
            "ab.db.bak.v3",
            f"{db_name}.bak.v9",
        }

    def test_prefix_boundary(self, tmp_path: Path) -> None:
        work, now = _workdir(tmp_path)
        others = {"ab.db.bak.v1", "a.db2.bak.v1", "xa.db.bak.v1", "A.DB.bak.v1"}
        for name in others:
            _touch(work, name, now - 10 * DAY)
        _touch(work, "a.db.bak.v0.1", now - 3 * DAY)
        _touch(work, "a.db.bak.v0.2", now - 2 * DAY)
        _touch(work, "a.db.bak.v0.3", now - DAY)
        newest = _touch(work, "a.db.bak.v0.4", now)

        _cleanup_old_backups(work / "a.db", newest)

        assert _listing(work) == others | {
            "a.db.bak.v0.2",
            "a.db.bak.v0.3",
            "a.db.bak.v0.4",
        }


def _backups(db_path: Path) -> set[str]:
    prefix = f"{db_path.name}.bak.v"
    return {p.name for p in db_path.parent.iterdir() if p.name.startswith(prefix)}


def _fail_unlink(
    monkeypatch: pytest.MonkeyPatch, target: Path, exc: OSError, *, vanish: bool
) -> None:
    original = Path.unlink

    def fake(self: Path, missing_ok: bool = False) -> None:
        if self == target:
            if vanish:
                original(self)
            raise exc
        original(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fake)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "ante.db.backup" and r.levelno >= logging.WARNING
    ]


def _assert_one_plain_warning(caplog: pytest.LogCaptureFixture, path: Path) -> None:
    records = _warnings(caplog)
    assert len(records) == 1
    assert str(path) in records[0].getMessage()
    assert records[0].exc_info is None


def _four_old_backups(db_path: Path) -> tuple[Path, float]:
    now = _reference_mtime(db_path.parent)
    oldest = _make_backup(db_path, "0.1", now - 4 * DAY)
    for i, version in enumerate(("0.2", "0.3", "0.4"), start=1):
        _make_backup(db_path, version, now - (4 - i) * DAY)
    return oldest, now


class TestCleanupToleratesOsError:
    """#3260: 오래된 백업 하나의 운영체제 오류가 백업을 실패로 만들지 않는다."""

    @pytest.mark.parametrize(
        ("exc", "vanish"),
        [
            (PermissionError(13, "Permission denied"), False),
            (FileNotFoundError(2, "No such file or directory"), True),
        ],
    )
    def test_unlink_failure_skips_and_continues(
        self,
        wal_db: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        exc: OSError,
        vanish: bool,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="ante.db.backup")
        oldest, _ = _four_old_backups(wal_db)
        _fail_unlink(monkeypatch, oldest, exc, vanish=vanish)

        bak_path = backup_db(wal_db, "0.5")

        assert bak_path == wal_db.parent / "ante.db.bak.v0.5"
        kept = {"ante.db.bak.v0.3", "ante.db.bak.v0.4", "ante.db.bak.v0.5"}
        expected = kept if vanish else kept | {"ante.db.bak.v0.1"}
        assert _backups(wal_db) == expected
        _assert_one_plain_warning(caplog, oldest)

    def test_backup_named_directory_is_skipped(
        self, wal_db: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        oldest, now = _four_old_backups(wal_db)
        oldest.unlink()
        oldest.mkdir()
        os.utime(oldest, (now - 10 * DAY, now - 10 * DAY))

        bak_path = backup_db(wal_db, "0.5")

        assert bak_path.exists()
        assert oldest.is_dir()
        assert _backups(wal_db) == {
            "ante.db.bak.v0.1",
            "ante.db.bak.v0.3",
            "ante.db.bak.v0.4",
            "ante.db.bak.v0.5",
        }
        _assert_one_plain_warning(caplog, oldest)

    def test_unreadable_mtime_is_neither_counted_nor_deleted(
        self, wal_db: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _four_old_backups(wal_db)
        link = wal_db.parent / "ante.db.bak.v0.0-dangling"
        link.symlink_to(wal_db.parent / "missing-target")

        bak_path = backup_db(wal_db, "0.5")

        assert bak_path.exists()
        assert link.is_symlink()
        assert _backups(wal_db) == {
            "ante.db.bak.v0.0-dangling",
            "ante.db.bak.v0.3",
            "ante.db.bak.v0.4",
            "ante.db.bak.v0.5",
        }
        _assert_one_plain_warning(caplog, link)

    def test_newest_stat_failure_still_raises(
        self,
        wal_db: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _four_old_backups(wal_db)
        newest = wal_db.parent / "ante.db.bak.v0.5"
        original = Path.stat

        def fake(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if self == newest:
                raise FileNotFoundError(2, "No such file or directory")
            return original(self, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(Path, "stat", fake)

        with pytest.raises(OSError):
            backup_db(wal_db, "0.5")

        monkeypatch.undo()
        assert _backups(wal_db) == {
            "ante.db.bak.v0.1",
            "ante.db.bak.v0.2",
            "ante.db.bak.v0.3",
            "ante.db.bak.v0.4",
            "ante.db.bak.v0.5",
        }
        assert _warnings(caplog) == []

    def test_listing_failure_still_raises(
        self, wal_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _four_old_backups(wal_db)
        directory = wal_db.parent
        original = Path.iterdir

        def fake(self: Path) -> Iterator[Path]:
            if self == directory:
                raise PermissionError(13, "Permission denied")
            return original(self)

        monkeypatch.setattr(Path, "iterdir", fake)

        with pytest.raises(OSError):
            backup_db(wal_db, "0.5")

        monkeypatch.undo()
        assert _backups(wal_db) == {
            "ante.db.bak.v0.1",
            "ante.db.bak.v0.2",
            "ante.db.bak.v0.3",
            "ante.db.bak.v0.4",
            "ante.db.bak.v0.5",
        }
