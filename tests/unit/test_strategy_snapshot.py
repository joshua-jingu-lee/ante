"""StrategySnapshot 단위 테스트."""

import logging
import shutil
from pathlib import Path

import pytest

from ante.strategy.loader import StrategyLoader
from ante.strategy.snapshot import StrategySnapshot

_PROBE = """
from ante.strategy import Strategy, StrategyMeta


class Probe(Strategy):
    meta = StrategyMeta(name="probe", version="1.0.0", description="probe")
    X = {x}

    async def on_step(self, context):
        return []
"""


@pytest.fixture
def strategies_dir(tmp_path):
    """임시 strategies 디렉토리."""
    d = tmp_path / "strategies"
    d.mkdir()
    return d


@pytest.fixture
def snapshot(strategies_dir):
    return StrategySnapshot(strategies_dir)


@pytest.fixture
def strategy_file(strategies_dir):
    """테스트용 전략 파일."""
    f = strategies_dir / "my_strategy.py"
    f.write_text("class MyStrategy: pass\n")
    return f


def test_create_copies_file(snapshot, strategy_file):
    """스냅샷 생성 시 파일이 복사된다."""
    result = snapshot.create("bot-1", strategy_file)

    assert result.exists()
    assert result.name == "my_strategy.py"
    assert result.read_text() == strategy_file.read_text()
    assert ".running" in str(result)
    assert "bot-1" in str(result)


def test_create_preserves_original(snapshot, strategy_file):
    """스냅샷 생성 후 원본은 그대로 유지된다."""
    snapshot.create("bot-1", strategy_file)
    assert strategy_file.exists()
    assert strategy_file.read_text() == "class MyStrategy: pass\n"


def test_snapshot_isolated_from_original_change(snapshot, strategy_file):
    """스냅샷 생성 후 원본 수정이 스냅샷에 영향 주지 않음."""
    snapshot_path = snapshot.create("bot-1", strategy_file)

    # 원본 수정
    strategy_file.write_text("class ModifiedStrategy: pass\n")

    assert snapshot_path.read_text() == "class MyStrategy: pass\n"


def test_cleanup_removes_bot_dir(snapshot, strategy_file):
    """cleanup 시 봇의 스냅샷 디렉토리가 삭제된다."""
    snapshot_path = snapshot.create("bot-1", strategy_file)
    bot_dir = snapshot_path.parent

    snapshot.cleanup("bot-1")

    assert not bot_dir.exists()


def test_cleanup_nonexistent_bot(snapshot):
    """존재하지 않는 봇 cleanup은 에러 없이 통과."""
    snapshot.cleanup("nonexistent")  # 에러 없이 통과


def test_cleanup_all(snapshot, strategy_file):
    """cleanup_all은 모든 봇 스냅샷을 정리한다."""
    snapshot.create("bot-1", strategy_file)
    snapshot.create("bot-2", strategy_file)

    count = snapshot.cleanup_all()

    assert count == 2
    running_dir = snapshot._running_dir
    # .running 디렉토리 자체는 남아있지만 하위 봇 디렉토리는 없음
    remaining = list(running_dir.iterdir()) if running_dir.exists() else []
    assert len(remaining) == 0


def test_cleanup_all_empty(snapshot):
    """스냅샷이 없으면 cleanup_all은 0 반환."""
    count = snapshot.cleanup_all()
    assert count == 0


def test_get_snapshot_path(snapshot, strategy_file):
    """스냅샷 경로 조회."""
    expected = snapshot.create("bot-1", strategy_file)
    result = snapshot.get_snapshot_path("bot-1")
    assert result == expected


def test_get_snapshot_path_nonexistent(snapshot):
    """존재하지 않는 봇은 None 반환."""
    assert snapshot.get_snapshot_path("nonexistent") is None


def test_multiple_bots_isolated(snapshot, strategy_file):
    """서로 다른 봇의 스냅샷은 독립적이다."""
    path1 = snapshot.create("bot-1", strategy_file)
    path2 = snapshot.create("bot-2", strategy_file)

    assert path1 != path2
    assert path1.parent != path2.parent

    snapshot.cleanup("bot-1")
    assert not path1.exists()
    assert path2.exists()


_REAL_RMTREE = shutil.rmtree


def guard_rmtree(monkeypatch, root: Path, failing: set[str]) -> list[Path]:
    """임시 디렉터리 밖 삭제는 실패, ``failing`` 이름의 디렉터리는 권한 오류."""
    calls: list[Path] = []

    def fake(path, *args, **kwargs):
        target = Path(path)
        assert target.resolve().is_relative_to(root.resolve()), target
        calls.append(target)
        if target.name in failing:
            raise PermissionError(13, "Permission denied", str(target))
        return _REAL_RMTREE(target, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", fake)
    return calls


def _fail_check(monkeypatch, method: str, bad: Path) -> None:
    """``bad`` 경로에서만 ``Path.<method>`` 가 권한 오류를 낸다."""
    real = getattr(Path, method)

    def fake(self, *args, **kwargs):
        if self == bad:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, fake)


def _records(caplog, level: int) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.levelno == level and r.name == "ante.strategy.snapshot"
    ]


class TestCleanupToleratesOSError:
    """#3263 — 정리의 운영체제 오류는 경고 뒤 진행한다."""

    def test_cleanup_rmtree_failure_warns_once(
        self, snapshot, strategy_file, tmp_path, monkeypatch, caplog
    ):
        bot_dir = snapshot.create("bot-a", strategy_file).parent
        guard_rmtree(monkeypatch, tmp_path, {"bot-a"})

        with caplog.at_level(logging.DEBUG, logger="ante.strategy.snapshot"):
            snapshot.cleanup("bot-a")

        warned = _records(caplog, logging.WARNING)
        assert len(warned) == 1
        assert str(bot_dir) in warned[0].getMessage()
        assert "Permission denied" in warned[0].getMessage()
        assert warned[0].exc_info is None
        assert any(r.exc_info for r in _records(caplog, logging.DEBUG))
        assert bot_dir.exists()

    def test_cleanup_exists_check_failure_warns(
        self, snapshot, strategy_file, tmp_path, monkeypatch, caplog
    ):
        bot_dir = snapshot.create("bot-a", strategy_file).parent
        calls = guard_rmtree(monkeypatch, tmp_path, set())
        _fail_check(monkeypatch, "exists", bot_dir)

        with caplog.at_level(logging.WARNING, logger="ante.strategy.snapshot"):
            snapshot.cleanup("bot-a")

        warned = _records(caplog, logging.WARNING)
        assert len(warned) == 1
        assert str(bot_dir) in warned[0].getMessage()
        assert warned[0].exc_info is None
        assert calls == []

    @pytest.mark.parametrize(("bad", "good"), [("bot-a", "bot-b"), ("bot-b", "bot-a")])
    def test_cleanup_all_continues_past_rmtree_failure(
        self, snapshot, strategy_file, tmp_path, monkeypatch, caplog, bad, good
    ):
        bad_dir = snapshot.create(bad, strategy_file).parent
        good_dir = snapshot.create(good, strategy_file).parent
        guard_rmtree(monkeypatch, tmp_path, {bad})

        with caplog.at_level(logging.DEBUG, logger="ante.strategy.snapshot"):
            count = snapshot.cleanup_all()

        assert count == 1
        assert bad_dir.exists()
        assert not good_dir.exists()
        warned = _records(caplog, logging.WARNING)
        assert len(warned) == 1
        assert str(bad_dir) in warned[0].getMessage()
        assert warned[0].exc_info is None
        assert any(r.exc_info for r in _records(caplog, logging.DEBUG))

    @pytest.mark.parametrize(("bad", "good"), [("bot-a", "bot-b"), ("bot-b", "bot-a")])
    def test_cleanup_all_continues_past_is_dir_failure(
        self, snapshot, strategy_file, tmp_path, monkeypatch, caplog, bad, good
    ):
        bad_dir = snapshot.create(bad, strategy_file).parent
        good_dir = snapshot.create(good, strategy_file).parent
        guard_rmtree(monkeypatch, tmp_path, set())
        _fail_check(monkeypatch, "is_dir", bad_dir)

        with caplog.at_level(logging.WARNING, logger="ante.strategy.snapshot"):
            count = snapshot.cleanup_all()

        assert count == 1
        assert bad_dir.exists()
        assert not good_dir.exists()
        warned = _records(caplog, logging.WARNING)
        assert len(warned) == 1
        assert str(bad_dir) in warned[0].getMessage()

    def test_cleanup_all_listing_failure_still_raises(
        self, snapshot, strategy_file, tmp_path, monkeypatch
    ):
        snapshot.create("bot-a", strategy_file)
        calls = guard_rmtree(monkeypatch, tmp_path, set())

        def boom(self):
            raise PermissionError(13, "Permission denied", str(self))

        monkeypatch.setattr(Path, "iterdir", boom)

        with pytest.raises(PermissionError):
            snapshot.cleanup_all()
        assert calls == []

    def test_create_after_failed_cleanup_uses_new_source(
        self, snapshot, strategies_dir, tmp_path, monkeypatch
    ):
        source = strategies_dir / "probe.py"
        source.write_text(_PROBE.format(x=1), "utf-8")
        snapshot.create("bot-a", source)
        guard_rmtree(monkeypatch, tmp_path, {"bot-a"})
        snapshot.cleanup("bot-a")
        monkeypatch.undo()

        source.write_text(_PROBE.format(x=2), "utf-8")
        path = snapshot.create("bot-a", source)

        assert path.read_text("utf-8") == _PROBE.format(x=2)
        assert [p.name for p in path.parent.iterdir()] == ["probe.py"]
        assert StrategyLoader.load(path).X == 2


def _escaping_ids(tmp_path: Path, running: Path) -> list[str]:
    """기준 디렉터리 바로 아래가 아닌 봇 ID. 가리키는 곳은 모두 ``tmp_path`` 안."""
    ids = ["", ".", "..", "../x", "../../victim", "a/b", "a/", str(tmp_path / "abs")]
    for bot_id in ids:
        assert (running / bot_id).resolve().is_relative_to(tmp_path.resolve())
    return ids


class TestPathContainment:
    """#3270 — ``.running/`` 바로 아래가 아닌 경로에는 쓰지도 지우지도 않는다."""

    @pytest.fixture
    def deep(self, tmp_path):
        root = tmp_path / "a" / "b" / "c" / "strategies"
        root.mkdir(parents=True)
        source = root / "s.py"
        source.write_text("x = 1\n", "utf-8")
        victim = tmp_path / "a" / "b" / "c" / "victim"
        victim.mkdir()
        (victim / "keep.txt").write_text("keep", "utf-8")
        (tmp_path / "abs").mkdir()
        (tmp_path / "abs" / "keep.txt").write_text("keep", "utf-8")
        return StrategySnapshot(root), root, source

    def _tree(self, tmp_path: Path) -> list[str]:
        return sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))

    def test_create_refuses_and_writes_nothing(self, deep, tmp_path, monkeypatch):
        snapshot, root, source = deep
        guard_rmtree(monkeypatch, tmp_path, set())
        before = self._tree(tmp_path)
        for bot_id in _escaping_ids(tmp_path, root / ".running"):
            with pytest.raises(ValueError, match="바로 아래"):
                snapshot.create(bot_id, source)
        assert self._tree(tmp_path) == before

    def test_cleanup_deletes_nothing_and_warns(
        self, deep, tmp_path, monkeypatch, caplog
    ):
        snapshot, root, source = deep
        snapshot.create("bot-a", source)
        calls = guard_rmtree(monkeypatch, tmp_path, set())
        before = self._tree(tmp_path)
        ids = _escaping_ids(tmp_path, root / ".running")
        with caplog.at_level(logging.DEBUG, logger="ante.strategy.snapshot"):
            for bot_id in ids:
                snapshot.cleanup(bot_id)
        assert calls == []
        assert self._tree(tmp_path) == before
        warned = _records(caplog, logging.WARNING)
        assert [r.args[0] for r in warned] == ids
        assert all(r.exc_info is None for r in caplog.records)

    def test_get_snapshot_path_is_none(self, deep, tmp_path):
        snapshot, root, source = deep
        (root / ".running").mkdir()
        (root / ".running" / "s.py").write_text("x = 1\n", "utf-8")
        (root / "x").mkdir()
        (root / "x" / "s.py").write_text("x = 1\n", "utf-8")
        for bot_id in _escaping_ids(tmp_path, root / ".running"):
            assert snapshot.get_snapshot_path(bot_id) is None

    @pytest.mark.parametrize("bot_id", ["a.b", "..a", "봇", "bot-1", "a..b"])
    def test_names_directly_below_still_work(self, deep, tmp_path, bot_id):
        snapshot, root, source = deep
        path = snapshot.create(bot_id, source)
        assert path == root / ".running" / bot_id / "s.py"
        assert snapshot.get_snapshot_path(bot_id) == path
        snapshot.cleanup(bot_id)
        assert not path.parent.exists()
        assert (root / ".running").is_dir()
