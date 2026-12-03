from __future__ import annotations

import os
import sqlite3
import time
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
