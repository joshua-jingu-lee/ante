"""결재 핸들러의 매개변수 dict 읽기 검사기 테스트 (#3547)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load(name: str) -> ModuleType:
    script_path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load checker: {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _load("check_approval_params_reads")
kis_checker = _load("check_kis_response_reads")

_HANDLERS = """
def _exec_x(s, params):
    bot_id = params["bot_id"]
    return s.manager.get(bot_id), params.get("amount")

def build(s):
    return {"x": lambda params: params["bot_id"]}
"""
_AUTO = """
class Evaluator:
    async def judge(self, params):
        return params.get("account_id")
"""
_PARAMS = """
def parse_x(params):
    return params["bot_id"]
"""


def _tree(tmp_path: Path) -> Path:
    approval = tmp_path / "src" / "ante" / "approval"
    approval.mkdir(parents=True)
    for name, text in (
        ("handlers.py", _HANDLERS),
        ("auto_approve.py", _AUTO),
        ("params.py", _PARAMS),
    ):
        (approval / name).write_text(text, encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    return tmp_path


def _write_baseline(root: Path) -> None:
    assert checker.run(root, True)[0] == checker.EXIT_OK


class TestCounting:
    def test_keys_follow_the_kis_definition(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        assert checker.measure(root) == {
            "auto_approve.py:Evaluator.judge": 1,
            "handlers.py:_exec_x": 3,
            "handlers.py:build": 1,
            "params.py:parse_x": 1,
        }

    def test_uses_the_kis_count_and_not_its_own(self) -> None:
        source = (REPO_ROOT / "src" / "ante" / "approval" / "handlers.py").read_text(
            encoding="utf-8"
        )
        assert checker.count_reads(source, "handlers.py") == kis_checker.count_reads(
            source, "handlers.py"
        )
        assert not hasattr(checker, "_is_get_read")

    def test_service_is_not_a_target(self) -> None:
        assert "src/ante/approval/service.py" not in checker.TARGETS
        assert not any(k.startswith("service.py:") for k in checker.measure(REPO_ROOT))


class TestCompare:
    def test_added_read_fails(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        handlers = root / "src" / "ante" / "approval" / "handlers.py"
        handlers.write_text(
            _HANDLERS + "\ndef z(p):\n    return p['k']\n", encoding="utf-8"
        )
        code, message = checker.run(root, False)
        assert code == checker.EXIT_DIFF
        assert "handlers.py:z: 0 -> 1 (매개변수 읽기가 늘었다)" in message

    def test_removed_read_asks_to_lower_the_baseline(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        handlers = root / "src" / "ante" / "approval" / "handlers.py"
        handlers.write_text(
            _HANDLERS.replace('params.get("amount")', "None"), encoding="utf-8"
        )
        code, message = checker.run(root, False)
        assert code == checker.EXIT_DIFF
        assert "handlers.py:_exec_x: 3 -> 2 (기준선을 내려라: --write)" in message

    def test_equal_counts_pass(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        assert checker.run(root, False)[0] == checker.EXIT_OK

    def test_missing_target_is_an_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        (root / "src" / "ante" / "approval" / "handlers.py").unlink()
        assert checker.main(["--root", str(root)]) == checker.EXIT_ERROR
        assert "target missing" in capsys.readouterr().err

    def test_unloadable_kis_checker_is_an_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        root = _tree(tmp_path)
        _write_baseline(root)
        monkeypatch.setattr(checker, "KIS_CHECKER", tmp_path / "missing.py")
        assert checker.main(["--root", str(root)]) == checker.EXIT_ERROR
        assert "approval params reads error" in capsys.readouterr().err

    def test_malformed_baseline_is_an_error(self, tmp_path: Path) -> None:
        root = _tree(tmp_path)
        (root / checker.BASELINE).write_text('{"handlers.py:f": 0}\n', encoding="utf-8")
        assert checker.main(["--root", str(root)]) == checker.EXIT_ERROR


class TestRepository:
    def test_repository_baseline_matches_the_source(self) -> None:
        code, message = checker.run(REPO_ROOT, False)
        assert code == checker.EXIT_OK, message

    def test_budget_change_readers_have_no_key(self) -> None:
        measured = checker.measure(REPO_ROOT)
        for key in (
            "handlers.py:_validate_budget_change",
            "handlers.py:_exec_budget_change",
            "handlers.py:_budget_change_error",
            "auto_approve.py:AutoApproveEvaluator._should_auto_approve_budget_change",
        ):
            assert key not in measured

    def test_account_readers_have_no_key(self) -> None:
        measured = checker.measure(REPO_ROOT)
        for key in (
            "handlers.py:_approval_account_id",
            "auto_approve.py:_extract_bot_create_account_id",
            "auto_approve.py:AutoApproveEvaluator._should_auto_approve_bot_create",
        ):
            assert key not in measured

    def test_strategy_and_rule_readers_have_no_key(self) -> None:
        measured = checker.measure(REPO_ROOT)
        for key in (
            "handlers.py:_exec_strategy_adopt",
            "handlers.py:_exec_strategy_retire",
            "handlers.py:_validate_strategy_adopt",
            "handlers.py:_validate_strategy_retire",
            "handlers.py:_exec_rule_change",
            "handlers.py:_rule_change_target",
            "handlers.py:_validate_rule_change",
        ):
            assert key not in measured

    def test_params_keys_are_the_parse_entry_points(self) -> None:
        keys = [k for k in checker.measure(REPO_ROOT) if k.startswith("params.py:")]
        assert keys == [
            "params.py:account_id_of",
            "params.py:approval_account_id",
            "params.py:parse_bot_create",
            "params.py:parse_bot_strategy",
            "params.py:parse_bot_target",
            "params.py:parse_budget_change",
            "params.py:parse_strategy_ref",
        ]
