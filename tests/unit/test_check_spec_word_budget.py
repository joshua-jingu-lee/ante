"""Spec word budget check tests (#3542)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_budget() -> ModuleType:
    script_path = REPO_ROOT / "scripts" / "check_spec_word_budget.py"
    spec = importlib.util.spec_from_file_location("check_spec_word_budget", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load spec word budget check: {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


budget = _load_budget()

Capsys = pytest.CaptureFixture[str]


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / "docs" / "specs" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _words(count: int) -> str:
    return " ".join("w" for _ in range(count)) + "\n"


def _make_tree(root: Path) -> dict[str, int]:
    _write(root, "README.md", _words(3))
    _write(root, "bot/bot.md", _words(4))
    _write(root, "bot/detail/deep.md", _words(2))
    _write(root, "cli/cli.md", _words(5))
    return {"README.md": 3, "bot": 6, "cli": 5}


def _set_baseline(root: Path, values: dict[str, int]) -> None:
    path = root / "scripts" / "spec_word_baseline.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values, indent=2, sort_keys=True) + "\n", "utf-8")


def _set_raw_baseline(root: Path, text: str) -> None:
    path = root / "scripts" / "spec_word_baseline.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run(root: Path, capsys: Capsys) -> tuple[int, str]:
    code = budget.main(["--root", str(root)])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def test_equal_baseline_passes(tmp_path: Path, capsys: Capsys) -> None:
    _set_baseline(tmp_path, _make_tree(tmp_path))

    code, _ = _run(tmp_path, capsys)

    assert code == 0


def test_grown_module_fails_with_both_ways(tmp_path: Path, capsys: Capsys) -> None:
    _set_baseline(tmp_path, _make_tree(tmp_path))
    _write(tmp_path, "cli/cli.md", _words(7))

    code, message = _run(tmp_path, capsys)

    assert code == 1
    assert message == (
        "spec word budget failed against scripts/spec_word_baseline.json:\n"
        "cli: actual 7, baseline 5 (+2)\n"
        "To add words, remove as many words elsewhere in docs/specs in the same "
        "PR, or write the new value to scripts/spec_word_baseline.json; a change "
        "that raises a baseline value or adds a key goes through branch review "
        "(Gate A).\n"
    )


def test_shrunk_module_fails_and_names_the_value(
    tmp_path: Path, capsys: Capsys
) -> None:
    _set_baseline(tmp_path, _make_tree(tmp_path))
    _write(tmp_path, "bot/bot.md", _words(1))
    _write(tmp_path, "README.md", _words(2))

    code, message = _run(tmp_path, capsys)

    assert code == 1
    assert "README.md: actual 2, baseline 3 (-1)" in message
    assert "Write 2 to README.md in scripts/spec_word_baseline.json." in message
    assert "bot: actual 3, baseline 6 (-3)" in message
    assert "Write 3 to bot in scripts/spec_word_baseline.json." in message
    assert "Gate A" not in message


def test_shrunk_module_with_lowered_baseline_passes(
    tmp_path: Path, capsys: Capsys
) -> None:
    values = _make_tree(tmp_path)
    _write(tmp_path, "bot/bot.md", _words(1))
    _set_baseline(tmp_path, {**values, "bot": 3})

    code, _ = _run(tmp_path, capsys)

    assert code == 0


def test_new_module_fails_even_when_total_matches(
    tmp_path: Path, capsys: Capsys
) -> None:
    values = _make_tree(tmp_path)
    _write(tmp_path, "cli/cli.md", _words(1))
    _write(tmp_path, "news/news.md", _words(4))
    _set_baseline(tmp_path, values)

    code, message = _run(tmp_path, capsys)

    assert code == 1
    assert "news: actual 4, not in the baseline (+4)" in message
    assert "Gate A" in message


def test_new_module_alone_fails(tmp_path: Path, capsys: Capsys) -> None:
    _set_baseline(tmp_path, _make_tree(tmp_path))
    _write(tmp_path, "news/news.md", _words(4))

    code, message = _run(tmp_path, capsys)

    assert code == 1
    assert "news: actual 4, not in the baseline (+4)" in message


def test_module_whose_files_are_gone_fails(tmp_path: Path, capsys: Capsys) -> None:
    values = _make_tree(tmp_path)
    (tmp_path / "docs" / "specs" / "cli" / "cli.md").unlink()
    _set_baseline(tmp_path, values)

    code, message = _run(tmp_path, capsys)

    assert code == 1
    assert "cli: no files, baseline 5 (-5)" in message
    assert "Remove cli from scripts/spec_word_baseline.json." in message


def test_module_whose_files_are_gone_passes_without_the_key(
    tmp_path: Path, capsys: Capsys
) -> None:
    values = _make_tree(tmp_path)
    (tmp_path / "docs" / "specs" / "cli" / "cli.md").unlink()
    del values["cli"]
    _set_baseline(tmp_path, values)

    code, _ = _run(tmp_path, capsys)

    assert code == 0


def test_top_level_file_is_its_own_key(tmp_path: Path) -> None:
    _write(tmp_path, "README.md", _words(3))
    _write(tmp_path, "glossary.md", _words(2))

    assert budget.measure(tmp_path) == {"README.md": 3, "glossary.md": 2}


def test_two_branches_on_different_modules_merge_to_a_matching_baseline(
    tmp_path: Path, capsys: Capsys
) -> None:
    values = _make_tree(tmp_path)
    _write(tmp_path, "bot/bot.md", _words(2))
    _write(tmp_path, "cli/cli.md", _words(1))
    branch_a = {**values, "bot": 4}
    branch_b = {**values, "cli": 1}
    merged = {**branch_a, "cli": branch_b["cli"]}
    _set_baseline(tmp_path, merged)

    code, _ = _run(tmp_path, capsys)

    assert code == 0
    assert sum(budget.measure(tmp_path).values()) == sum(merged.values())


def test_missing_baseline_exits_2(tmp_path: Path, capsys: Capsys) -> None:
    _make_tree(tmp_path)

    code, message = _run(tmp_path, capsys)

    assert code == 2
    assert "spec_word_baseline.json" in message


@pytest.mark.parametrize(
    "content",
    [
        "",
        "abc\n",
        "[1, 2]\n",
        '{"bot": -1}\n',
        '{"bot": 1.5}\n',
        '{"bot": "6"}\n',
        '{"bot": true}\n',
        '{"bot": null}\n',
    ],
)
def test_malformed_baseline_exits_2(
    tmp_path: Path, capsys: Capsys, content: str
) -> None:
    _make_tree(tmp_path)
    _set_raw_baseline(tmp_path, content)

    code, _ = _run(tmp_path, capsys)

    assert code == 2


def test_parse_baseline_returns_the_mapping() -> None:
    assert budget.parse_baseline('{"a": 0, "b": 12}\n') == {"a": 0, "b": 12}


def test_non_utf8_spec_exits_2(tmp_path: Path, capsys: Capsys) -> None:
    values = _make_tree(tmp_path)
    _set_baseline(tmp_path, values)
    (tmp_path / "docs" / "specs" / "bot" / "bad.md").write_bytes(b"\xff\xfe word\n")

    code, message = _run(tmp_path, capsys)

    assert code == 2
    assert "bot/bad.md" in message


def test_files_outside_targets_are_ignored(tmp_path: Path) -> None:
    values = _make_tree(tmp_path)
    _write(tmp_path, "bot/notes.txt", _words(10))
    _write(tmp_path, ".hidden.md", _words(10))
    _write(tmp_path, "bot/.hidden.md", _words(10))
    other = tmp_path / "docs" / "architecture" / "x.md"
    other.parent.mkdir(parents=True)
    other.write_text(_words(10), encoding="utf-8")
    (tmp_path / "docs" / "specs" / "cli" / "link.md").symlink_to(
        tmp_path / "docs" / "specs" / "bot" / "bot.md"
    )
    (tmp_path / "docs" / "specs" / "outside.md").symlink_to(other)

    assert budget.measure(tmp_path) == values


def test_words_inside_code_blocks_and_tables_are_counted(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "bot/bot.md",
        "# Title here\n\n| a | b |\n|---|---|\n\n```python\nx = 1\n```\n",
    )

    assert budget.measure(tmp_path) == {"bot": 3 + 5 + 1 + 1 + 3 + 1}


def test_crlf_and_empty_files(tmp_path: Path) -> None:
    _write(tmp_path, "bot/crlf.md", "one two\r\nthree\r\n")
    _write(tmp_path, "bot/empty.md", "")
    _write(tmp_path, "cli/empty.md", "")

    assert budget.measure(tmp_path) == {"bot": 3, "cli": 0}


def test_baseline_path_is_under_scripts() -> None:
    assert budget.BASELINE_PATH == Path("scripts") / "spec_word_baseline.json"
