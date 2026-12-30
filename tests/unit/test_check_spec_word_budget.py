"""Spec word budget check tests (#3542)."""

from __future__ import annotations

import importlib.util
import itertools
import json
import os
import subprocess
import sys
from collections.abc import Callable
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
        "Put this in the delta file of this PR, "
        "scripts/spec_word_deltas/<issue or branch>.json (such as 1234-a.json), "
        "added to the values already there; drop a key that becomes 0:\n"
        '{"cli": 2}\n'
        "A positive value goes through branch review (Gate A); removing as many "
        "words under the same key in the same PR avoids it.\n"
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
    assert "bot: actual 3, baseline 6 (-3)" in message
    assert '\n{"README.md": -1, "bot": -3}\n' in message
    assert "Write" not in message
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
    assert '\n{"cli": -5}\n' in message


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


# ── 증감 파일 ──────────────────────────────────────────────

DELTAS = Path("scripts") / "spec_word_deltas"


def _set_delta(root: Path, name: str, content: str | dict[str, int]) -> Path:
    path = root / DELTAS / name
    path.parent.mkdir(parents=True, exist_ok=True)
    text = content if isinstance(content, str) else json.dumps(content)
    path.write_text(text, encoding="utf-8")
    return path


def test_actual_must_equal_baseline_plus_deltas(tmp_path: Path) -> None:
    """None은 기준선에 키가 없거나 스펙 파일이 없음을 뜻한다."""
    splits = [(), (2,), (-3,), (-4,), (5, -2), (3, -3), (1, 1, -5)]
    cells = passed = 0
    for base, deltas, actual in itertools.product(
        (None, 0, 3), splits, (None, 0, 2, 3, 5, 6)
    ):
        root = tmp_path / str(cells)
        cells += 1
        _write(root, "cli/cli.md", _words(5))
        if actual is not None:
            _write(root, "bot/bot.md", _words(actual))
        _set_baseline(root, {"cli": 5} | ({} if base is None else {"bot": base}))
        for index, value in enumerate(deltas):
            _set_delta(root, f"{index}.json", {"bot": value})

        total = (base or 0) + sum(deltas)
        if not deltas:
            matches = actual == base
        elif actual is None:
            matches = total == 0
        else:
            matches = actual == total
        passed += matches

        code, message = budget.run(root)

        cell = (base, deltas, actual)
        assert code == (0 if matches else 1), (cell, message)
        gap = (actual or 0) - total
        if gap:
            assert json.dumps({"bot": gap}) in message.splitlines(), (cell, message)
            assert ("Gate A" in message) is (gap > 0), (cell, message)
            _set_delta(root, "fix.json", {"bot": gap})
            assert budget.run(root)[0] == 0, (cell, message)
        elif not matches:
            assert "scripts/spec_word_baseline.json by hand" in message, cell
    assert (cells, passed) == (126, 18)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "[1]",
        "{}",
        '{"bot": 0}',
        '{"bot": 1, "cli": 0}',
        '{"bot": 1.0}',
        '{"bot": "1"}',
        '{"bot": true}',
        '{"bot": +1}',
        pytest.param('{"bot": ' + "9" * 5000 + "}", id="too-many-digits"),
    ],
)
def test_malformed_delta_exits_2(tmp_path: Path, capsys: Capsys, content: str) -> None:
    _set_baseline(tmp_path, _make_tree(tmp_path))
    _set_delta(tmp_path, "a.json", content)

    code, message = _run(tmp_path, capsys)

    assert code == 2
    assert "scripts/spec_word_deltas/a.json" in message


def test_unexpected_delta_entries_exit_2(tmp_path: Path, capsys: Capsys) -> None:
    """기준선의 내용은 증감 파일로도 옳아서, 링크를 따라가면 2가 아니라 1이 된다."""
    shapes: dict[str, Callable[[Path], object]] = {
        "subdirectory": lambda d: (d / "a.json").mkdir(parents=True),
        "other suffix": lambda d: _set_delta(d.parents[1], "a.txt", {"bot": 1}),
        "file link": lambda d: (
            d.mkdir(),
            (d / "a.json").symlink_to(d.parent / "spec_word_baseline.json"),
        ),
        "not UTF-8": lambda d: (d.mkdir(), (d / "a.json").write_bytes(b"\xff\xfe")),
        "directory link": lambda d: (
            (d.parent / "empty").mkdir(),
            d.symlink_to(d.parent / "empty"),
        ),
        "dangling directory link": lambda d: d.symlink_to(d.parent / "missing"),
        "directory is a file": lambda d: d.write_text(""),
    }
    for name, make in shapes.items():
        root = tmp_path / name
        _set_baseline(root, _make_tree(root))
        make(root / DELTAS)

        code, message = _run(root, capsys)

        assert (code, "scripts/spec_word_deltas" in message) == (2, True), name


def test_dot_names_and_an_empty_directory_are_ignored(
    tmp_path: Path, capsys: Capsys
) -> None:
    _set_baseline(tmp_path, _make_tree(tmp_path))
    _set_delta(tmp_path, ".DS_Store", "junk")
    _set_delta(tmp_path, ".hidden.json", {"bot": 4})

    assert _run(tmp_path, capsys)[0] == 0
    assert budget.read_deltas(tmp_path) == []


def test_fold_keeps_the_budget_and_removes_the_deltas(
    tmp_path: Path, capsys: Capsys
) -> None:
    values = _make_tree(tmp_path)
    _write(tmp_path, "news/news.md", _words(4))
    (tmp_path / "docs" / "specs" / "cli" / "cli.md").unlink()
    _set_baseline(tmp_path, {**values, "bot": 5})
    _set_delta(tmp_path, "a.json", {"bot": 3, "news": 4})
    _set_delta(tmp_path, "b.json", {"bot": -2, "cli": -5})
    assert _run(tmp_path, capsys)[0] == 0
    assert budget.main(["--root", str(tmp_path), "--fold"]) == 0

    folded = (tmp_path / budget.BASELINE_PATH).read_text(encoding="utf-8")
    assert folded == '{\n  "README.md": 3,\n  "bot": 6,\n  "news": 4\n}\n'
    assert list((tmp_path / DELTAS).iterdir()) == []
    assert _run(tmp_path, capsys)[0] == 0


@pytest.mark.parametrize(
    ("content", "expected"), [('{"bot": 1}', 1), ('{"bot": 0}', 2)]
)
def test_fold_writes_nothing_when_the_check_fails(
    tmp_path: Path, content: str, expected: int
) -> None:
    _set_baseline(tmp_path, _make_tree(tmp_path))
    _set_delta(tmp_path, "a.json", content)
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    before = [path.read_bytes() for path in files]

    assert budget.main(["--root", str(tmp_path), "--fold"]) == expected
    assert [path.read_bytes() for path in files] == before


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    return subprocess.run(
        [*git, *args], cwd=root, env=env, capture_output=True, text=True
    )


@pytest.mark.parametrize(
    ("first", "second"),
    [("delta", "delta"), ("baseline", "delta"), ("baseline", "baseline")],
)
def test_two_branches_on_the_same_module_merge(
    tmp_path: Path, capsys: Capsys, first: str, second: str
) -> None:
    def commit(branch: str, lines: list[str], baseline: int) -> None:
        _write(tmp_path, "bot/bot.md", "".join(lines))
        _set_baseline(tmp_path, {"bot": baseline})
        assert _run(tmp_path, capsys)[0] == 0
        _git(tmp_path, "add", "-A")
        assert _git(tmp_path, "commit", "-q", "-m", branch).returncode == 0

    lines = [f"line {index}\n" for index in range(20)]
    assert _git(tmp_path, "init", "-q", "-b", "main").returncode == 0
    commit("main", lines, 40)
    a = ("a", first, ["one more word here\n", *lines[1:]], 2)
    b = ("b", second, [*lines[:-1], "short\n"], -1)
    for branch, way, edit, change in (a, b):
        assert _git(tmp_path, "checkout", "-q", "-b", branch, "main").returncode == 0
        if way == "delta":
            _set_delta(tmp_path, f"{branch}.json", {"bot": change})
        commit(branch, edit, 40 if way == "delta" else 40 + change)

    merged = _git(tmp_path, "merge", "-q", "--no-edit", "a")

    if second == "baseline":
        assert "CONFLICT" in merged.stdout
        return
    assert merged.returncode == 0, merged.stdout + merged.stderr
    assert budget.measure(tmp_path) == {"bot": 41}
    assert _run(tmp_path, capsys)[0] == 0
