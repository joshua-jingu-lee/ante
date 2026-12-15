"""넓은 except 검사기 테스트 (#3641)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_checker() -> ModuleType:
    script_path = REPO_ROOT / "scripts" / "check_broad_except.py"
    spec = importlib.util.spec_from_file_location("check_broad_except", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load checker: {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _load_checker()

_BROAD = """
import builtins

try:
    pass
except Exception:
    pass


class A:
    def f(self):
        try:
            pass
        except BaseException:
            raise

        def inner():
            try:
                pass
            except (ValueError, Exception):
                return None

        return inner


def g():
    try:
        pass
    except:
        pass
    try:
        pass
    except builtins.Exception as exc:
        raise RuntimeError() from exc
"""
_NARROW = """
def h():
    try:
        pass
    except ValueError:
        pass
    except (KeyError, OSError):
        raise
"""
_OTHER = """
try:
    pass
except Exception:
    pass
"""


def _tree(tmp_path: Path, broad: str = _BROAD) -> Path:
    pkg = tmp_path / "src" / "ante" / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "broad.py").write_text(broad, encoding="utf-8")
    (pkg / "narrow.py").write_text(_NARROW, encoding="utf-8")
    cache = pkg / "__pycache__"
    cache.mkdir()
    (cache / "broad.py").write_text(_OTHER, encoding="utf-8")
    for outside in ("tests", "scripts"):
        (tmp_path / outside).mkdir()
        (tmp_path / outside / "other.py").write_text(_OTHER, encoding="utf-8")
    return tmp_path


def _write_baseline(root: Path) -> None:
    assert checker.run(root, True)[0] == checker.EXIT_OK


class TestCounting:
    def test_counts_every_broad_handler_by_file(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        assert checker.measure(root) == {"src/ante/pkg/broad.py": 5}

    def test_star_handlers_count(self) -> None:
        source = "try:\n    pass\nexcept* Exception:\n    pass\n"
        assert checker.count_handlers(source) == 1

    def test_baseline_is_sorted_one_key_per_line(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        (root / "src" / "ante" / "a.py").write_text(_OTHER, encoding="utf-8")
        _write_baseline(root)
        first = (root / checker.BASELINE).read_text(encoding="utf-8")
        lines = first.splitlines()
        body = lines[1:-1]
        assert lines[0] == "{" and lines[-1] == "}"
        assert len(body) == 2 and body == sorted(body)
        _write_baseline(root)
        assert (root / checker.BASELINE).read_text(encoding="utf-8") == first


class TestCompare:
    def test_equal_counts_pass(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        assert checker.run(root, False)[0] == checker.EXIT_OK

    def test_added_handler_fails(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        path = root / "src" / "ante" / "pkg" / "broad.py"
        path.write_text(_BROAD + _OTHER, encoding="utf-8")
        code, message = checker.run(root, False)
        assert code == checker.EXIT_DIFF
        assert "src/ante/pkg/broad.py: 5 -> 6" in message

    def test_new_file_counts_as_an_increase(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        (root / "src" / "ante" / "new.py").write_text(_OTHER, encoding="utf-8")
        code, message = checker.run(root, False)
        assert code == checker.EXIT_DIFF
        assert "src/ante/new.py: 0 -> 1" in message

    def test_removed_handler_asks_to_lower_the_baseline(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        path = root / "src" / "ante" / "pkg" / "broad.py"
        path.write_text(_BROAD.replace("except:", "except ValueError:"), "utf-8")
        code, message = checker.run(root, False)
        assert code == checker.EXIT_DIFF
        assert "src/ante/pkg/broad.py: 5 -> 4 (기준선을 내려라: --write)" in message


class TestErrors:
    def test_missing_baseline_is_an_error(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        assert checker.main(["--root", str(root)]) == checker.EXIT_ERROR

    @pytest.mark.parametrize(
        "text", ["not json", '["a"]', '{"src/ante/a.py": 0}', '{"src/ante/a.py": 1.0}']
    )
    def test_malformed_baseline_is_an_error(self, tmp_path: Path, text: str) -> None:
        root = _tree(tmp_path)
        (root / checker.BASELINE).write_text(text, encoding="utf-8")
        assert checker.main(["--root", str(root)]) == checker.EXIT_ERROR

    def test_missing_source_is_an_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "scripts").mkdir()
        assert checker.main(["--root", str(tmp_path)]) == checker.EXIT_ERROR
        assert "source missing" in capsys.readouterr().err

    def test_syntax_error_is_an_error(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        (root / "src" / "ante" / "bad.py").write_text("def (:\n", encoding="utf-8")
        assert checker.main(["--root", str(root)]) == checker.EXIT_ERROR
