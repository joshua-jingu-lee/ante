"""Gate A scope decision script tests (#2534)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_review_scope.py"


def _load_scope_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_review_scope", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load scope script: {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


scope = _load_scope_module()


def _git_env() -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.env = _git_env()
        root.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.write("README.md", "# repo\n")
        self.commit("init")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args: str) -> str:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout

    def write(self, rel: str, content: str | bytes) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")

    def commit(self, message: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)

    def mark_base(self) -> None:
        self.base = self.git("rev-parse", "HEAD").strip()

    def check(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--base", self.base, "--head", "HEAD"],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo")


SRC = '''"""Module doc."""

import os


def f(x):
    """Function doc."""
    # inline note
    return os.path.join(x, "a")  # trailing note


class C:
    """Class doc."""

    async def g(self):
        """Async doc."""
        return 1
'''


def _with_src(repo: Repo, content: str = SRC) -> None:
    repo.write("src/ante/m.py", content)
    repo.commit("add src")
    repo.mark_base()


# ── 순수 함수 ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("docs/a.md", True),
        ("docs/sub/x.png", True),
        (".agent/commands/x.md", True),
        ("guide/cli.md", True),
        ("README.md", True),
        ("docs/한글.md", True),
        ("src/ante/README.md", False),
        ("tests/unit/a.md", False),
        (".github/workflows/ci.yml", False),
        (".claude/settings.json", False),
        ("scripts/x.py", False),
        ("pyproject.toml", False),
        ("documents/a.md", False),
    ],
)
def test_is_doc_path(path: str, expected: bool) -> None:
    assert scope.is_doc_path(path) is expected


def test_ast_compare_ignores_comments_and_docstrings() -> None:
    new = SRC.replace('"""Function doc."""', '"""Changed."""').replace(
        "    # inline note\n", ""
    )
    assert scope.ast_identical_without_docstrings(SRC.encode(), new.encode())


def test_ast_compare_detects_token_change() -> None:
    new = SRC.replace('"a"', '"b"')
    assert not scope.ast_identical_without_docstrings(SRC.encode(), new.encode())


def test_ast_compare_syntax_error_is_not_identical() -> None:
    assert not scope.ast_identical_without_docstrings(b"x = 1\n", b"x = (\n")


def test_ast_compare_bytes_and_fstring_are_not_docstrings() -> None:
    old = b'def f():\n    "doc"\n    return 1\n'
    assert not scope.ast_identical_without_docstrings(
        old, b'def f():\n    b"doc"\n    return 1\n'
    )
    assert not scope.ast_identical_without_docstrings(
        old, b'def f():\n    f"doc"\n    return 1\n'
    )


def test_parse_raw_diff_handles_rename_and_non_ascii() -> None:
    raw = (
        b":100644 100644 aaa bbb R090\0docs/old.md\0docs/\xed\x95\x9c.md\0"
        b":000000 100644 000 ccc A\0src/ante/x.py\0"
    )
    changes = scope.parse_raw_diff(raw)
    assert [c.status for c in changes] == ["R", "A"]
    assert changes[0].old_path == "docs/old.md"
    assert changes[0].path == "docs/한.md"
    assert changes[1].path == "src/ante/x.py"


# ── 리뷰 생략 ──────────────────────────────────────────────


def test_docs_only_skips(repo: Repo) -> None:
    repo.write("docs/a.md", "a\n")
    repo.write(".agent/commands/x.md", "x\n")
    repo.write("guide/g.md", "g\n")
    repo.write("README.md", "# changed\n")
    repo.commit("docs")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "verdict: SKIP" in result.stdout


def test_comment_only_change_skips(repo: Repo) -> None:
    _with_src(repo)
    repo.write(
        "src/ante/m.py",
        SRC.replace("    # inline note\n", "").replace("  # trailing note", ""),
    )
    repo.commit("drop comments")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ast-identical\tM\tsrc/ante/m.py" in result.stdout


def test_docstring_only_change_skips(repo: Repo) -> None:
    _with_src(repo)
    repo.write(
        "src/ante/m.py",
        SRC.replace('"""Module doc."""', '"""Other."""')
        .replace('    """Class doc."""\n\n', "")
        .replace('"""Async doc."""', '"""Rewritten\n        across lines."""'),
    )
    repo.commit("docstrings")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr


def test_docs_plus_ast_identical_skips(repo: Repo) -> None:
    _with_src(repo)
    repo.write("src/ante/m.py", SRC.replace("  # trailing note", ""))
    repo.write("docs/a.md", "a\n")
    repo.commit("mixed")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "doc\tA\tdocs/a.md" in result.stdout
    assert "ast-identical\tM\tsrc/ante/m.py" in result.stdout


# ── 리뷰 대상 ──────────────────────────────────────────────


def test_token_change_requires_review(repo: Repo) -> None:
    _with_src(repo)
    repo.write("src/ante/m.py", SRC.replace("return 1", "return 2"))
    repo.commit("token")
    result = repo.check()
    assert result.returncode == 1
    assert "review\tM\tsrc/ante/m.py" in result.stdout


def test_src_file_added_or_deleted_requires_review(repo: Repo) -> None:
    _with_src(repo)
    repo.write("src/ante/new.py", "")
    repo.commit("add")
    assert repo.check().returncode == 1

    repo.git("rm", "-q", "src/ante/new.py")
    repo.commit("drop new")
    repo.mark_base()
    repo.git("rm", "-q", "src/ante/m.py")
    repo.commit("delete")
    result = repo.check()
    assert result.returncode == 1
    assert "review\tD\tsrc/ante/m.py" in result.stdout


def test_tests_change_requires_review(repo: Repo) -> None:
    repo.write("tests/unit/test_x.py", "# only a comment\n")
    repo.write("docs/a.md", "a\n")
    repo.commit("tests")
    assert repo.check().returncode == 1


def test_workflow_change_requires_review(repo: Repo) -> None:
    repo.write(".github/workflows/ci.yml", "name: ci\n")
    repo.commit("wf")
    assert repo.check().returncode == 1


def test_empty_diff_requires_review(repo: Repo) -> None:
    repo.commit("empty")
    result = repo.check()
    assert result.returncode == 1
    assert "empty diff" in result.stdout


def test_rename_doc_to_non_doc_requires_review(repo: Repo) -> None:
    repo.write("docs/moved.md", "line\n" * 20)
    repo.commit("doc")
    repo.mark_base()
    (repo.root / "scripts").mkdir()
    repo.git("mv", "docs/moved.md", "scripts/moved.md")
    repo.commit("rename")
    result = repo.check()
    assert result.returncode == 1
    assert "review\tR\tdocs/moved.md -> scripts/moved.md" in result.stdout


# ── 독스트링 줄 수 ──────────────────────────────────────────────

NO_DOC = "def f():\n    return 1\n"
ONE_LINE = 'def f():\n    """One."""\n    return 1\n'
TWO_LINES = 'def f():\n    """One.\n\n    Two."""\n    return 1\n'


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        pytest.param(NO_DOC, ONE_LINE, False, id="added"),
        pytest.param(ONE_LINE, TWO_LINES, False, id="lengthened"),
        pytest.param(TWO_LINES, ONE_LINE, True, id="shortened"),
        pytest.param(ONE_LINE, NO_DOC, True, id="removed"),
        pytest.param(ONE_LINE, ONE_LINE.replace("One", "Other"), True, id="same"),
        pytest.param(
            '"""M."""\n' + TWO_LINES,
            '"""M.\n\nMore."""\n' + ONE_LINE,
            True,
            id="swap-in-file",
        ),
    ],
)
def test_docstring_lines_not_grown(old: str, new: str, expected: bool) -> None:
    assert scope.docstring_lines_not_grown(old.encode(), new.encode()) is expected


def test_docstring_lines_load_failure_is_not_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scope, "CHECK_COMMENTS_PATH", tmp_path / "missing.py")
    assert not scope.docstring_lines_not_grown(ONE_LINE.encode(), ONE_LINE.encode())
    assert "_check_review_scope_comments" not in sys.modules


def test_docstring_added_to_existing_function_requires_review(repo: Repo) -> None:
    _with_src(repo, NO_DOC)
    repo.write("src/ante/m.py", ONE_LINE)
    repo.commit("add docstring")
    result = repo.check()
    assert result.returncode == 1, result.stdout + result.stderr
    assert "review\tM\tsrc/ante/m.py" in result.stdout


def test_docstring_lengthened_requires_review(repo: Repo) -> None:
    _with_src(repo, ONE_LINE)
    repo.write("src/ante/m.py", TWO_LINES)
    repo.commit("lengthen docstring")
    result = repo.check()
    assert result.returncode == 1, result.stdout + result.stderr
    assert "review\tM\tsrc/ante/m.py" in result.stdout


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(TWO_LINES, ONE_LINE, id="shortened"),
        pytest.param(ONE_LINE, ONE_LINE.replace("One", "Other"), id="content-only"),
    ],
)
def test_docstring_not_lengthened_is_ast_identical(
    repo: Repo, old: str, new: str
) -> None:
    _with_src(repo, old)
    repo.write("src/ante/m.py", new)
    repo.commit("docstring")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ast-identical\tM\tsrc/ante/m.py" in result.stdout


def test_docstring_counter_missing_requires_review(repo: Repo, tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    script = tools / "check_review_scope.py"
    script.write_bytes(SCRIPT.read_bytes())
    (tools / "check_comments.py").write_text(
        "def parse_baseline(text):\n    raise ValueError(text)\n", encoding="utf-8"
    )
    _with_src(repo)
    repo.write("src/ante/m.py", SRC.replace("  # trailing note", ""))
    repo.commit("drop comment")
    result = subprocess.run(
        [sys.executable, str(script), "--base", repo.base, "--head", "HEAD"],
        cwd=repo.root,
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "review\tM\tsrc/ante/m.py" in result.stdout


# ── 경계 ──────────────────────────────────────────────


def test_docstring_replaced_by_pass_requires_review(repo: Repo) -> None:
    _with_src(repo, 'def f():\n    """Only doc."""\n')
    repo.write("src/ante/m.py", "def f():\n    pass\n")
    repo.commit("pass")
    assert repo.check().returncode == 1


@pytest.mark.parametrize("replacement", ['b"""doc"""', 'f"""doc"""'])
def test_docstring_to_bytes_or_fstring_requires_review(
    repo: Repo, replacement: str
) -> None:
    _with_src(repo, 'def f():\n    """doc"""\n    return 1\n')
    repo.write("src/ante/m.py", f"def f():\n    {replacement}\n    return 1\n")
    repo.commit("non-docstring")
    assert repo.check().returncode == 1


def test_mode_only_change_requires_review(repo: Repo) -> None:
    _with_src(repo)
    repo.git("update-index", "--chmod=+x", "src/ante/m.py")
    repo.git("commit", "-q", "-m", "chmod")
    result = repo.check()
    assert result.returncode == 1
    assert "review\tM\tsrc/ante/m.py" in result.stdout


def test_symlink_requires_review(repo: Repo) -> None:
    repo.write("docs/target.md", "t\n")
    repo.commit("target")
    repo.mark_base()
    (repo.root / "docs" / "link.md").symlink_to("target.md")
    repo.commit("symlink")
    result = repo.check()
    assert result.returncode == 1
    assert "review\tA\tdocs/link.md" in result.stdout


def test_non_ascii_doc_path_skips(repo: Repo) -> None:
    repo.write("docs/설계.md", "내용\n")
    repo.commit("hangul")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "doc\tA\tdocs/설계.md" in result.stdout


def test_src_pure_rename_requires_review(repo: Repo) -> None:
    _with_src(repo)
    repo.git("mv", "src/ante/m.py", "src/ante/n.py")
    repo.commit("rename")
    result = repo.check()
    assert result.returncode == 1
    assert "review\tR\tsrc/ante/m.py -> src/ante/n.py" in result.stdout


def test_coding_cookie_change_on_ascii_is_ast_identical(repo: Repo) -> None:
    _with_src(repo, "# -*- coding: utf-8 -*-\nx = 'a'\n")
    repo.write("src/ante/m.py", b"# -*- coding: latin-1 -*-\nx = 'a'\n")
    repo.commit("cookie")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ast-identical\tM\tsrc/ante/m.py" in result.stdout


def test_non_python_src_file_requires_review(repo: Repo) -> None:
    repo.write("src/ante/data.json", "{}\n")
    repo.commit("json")
    repo.mark_base()
    repo.write("src/ante/data.json", '{"a": 1}\n')
    repo.commit("json change")
    assert repo.check().returncode == 1


def test_merge_base_excludes_base_side_changes(repo: Repo) -> None:
    repo.git("switch", "-q", "-c", "feature")
    repo.write("docs/a.md", "a\n")
    repo.commit("feature doc")
    repo.git("switch", "-q", "main")
    repo.write("scripts/x.py", "x = 1\n")
    repo.commit("main moves on")
    main_tip = repo.git("rev-parse", "HEAD").strip()
    repo.git("switch", "-q", "feature")
    repo.base = main_tip
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "scripts/x.py" not in result.stdout


def test_bad_ref_is_undecidable(repo: Repo) -> None:
    repo.base = "no-such-ref"
    result = repo.check()
    assert result.returncode == 2
    assert "verdict: ERROR" in result.stderr


# ── 기준선 감소 ──────────────────────────────────────────────

BASELINE = "scripts/comment_baseline.json"


def _baseline_dict(
    comments: dict[str, int] | None = None,
    history: dict[str, int] | None = None,
    excess: dict[str, int] | None = None,
) -> dict[str, object]:
    return {
        "comments": {"src/ante/a.py": 3, "src/ante/b.py": 2}
        if comments is None
        else comments,
        "docstring_history": {"src/ante/a.py": 1} if history is None else history,
        "docstring_excess": {"src/ante/a.py": 4, "src/ante/b.py": 2}
        if excess is None
        else excess,
    }


def _baseline_json(
    comments: dict[str, int] | None = None,
    history: dict[str, int] | None = None,
    excess: dict[str, int] | None = None,
) -> str:
    return json.dumps(_baseline_dict(comments, history, excess), indent=2)


def _without_excess(text: str) -> str:
    data = json.loads(text)
    del data["docstring_excess"]
    return json.dumps(data, indent=2)


def _with_lines(text: str, lines: int = 10) -> str:
    data = json.loads(text)
    data["docstring_lines"] = lines
    return json.dumps(data, indent=2)


BASE_BASELINE = _baseline_json()
EMPTY_BASELINE = _baseline_json(comments={}, history={}, excess={})
OLD_SHAPE_BASE_BASELINE = _without_excess(BASE_BASELINE)
LINES_SHAPE_BASE_BASELINE = _with_lines(BASE_BASELINE)

BASELINE_CASES = [
    pytest.param(
        _baseline_json(comments={"src/ante/a.py": 1, "src/ante/b.py": 2}),
        True,
        id="decrease",
    ),
    pytest.param(_baseline_json(comments={"src/ante/a.py": 3}), True, id="key-removed"),
    pytest.param(EMPTY_BASELINE, True, id="emptied"),
    pytest.param(BASE_BASELINE + "\n", True, id="values-equal"),
    pytest.param(
        _baseline_json(comments={"src/ante/a.py": 4, "src/ante/b.py": 1}),
        False,
        id="value-increase",
    ),
    pytest.param(
        _baseline_json(history={"src/ante/a.py": 2}), False, id="history-increase"
    ),
    pytest.param(
        _baseline_json(comments={"src/ante/a.py": 1, "src/ante/c.py": 1}),
        False,
        id="new-key",
    ),
    pytest.param(
        _baseline_json(history={"src/ante/b.py": 1}), False, id="new-history-key"
    ),
    pytest.param(
        _with_lines(EMPTY_BASELINE, 0), False, id="head-with-docstring-lines-key"
    ),
    pytest.param(
        _baseline_json(excess={"src/ante/a.py": 1, "src/ante/b.py": 2}),
        True,
        id="excess-decrease",
    ),
    pytest.param(
        _baseline_json(excess={"src/ante/a.py": 4}), True, id="excess-key-removed"
    ),
    pytest.param(
        _baseline_json(excess={"src/ante/a.py": 5, "src/ante/b.py": 1}),
        False,
        id="excess-increase",
    ),
    pytest.param(
        _baseline_json(excess={"src/ante/a.py": 1, "src/ante/c.py": 1}),
        False,
        id="excess-new-key",
    ),
    pytest.param(_without_excess(EMPTY_BASELINE), False, id="head-without-excess-key"),
    pytest.param("{not json", False, id="head-broken-json"),
    pytest.param(
        _baseline_json(comments={"src/ante/a.py": 0}), False, id="head-zero-value"
    ),
    pytest.param(
        json.dumps({"comments": {}, "docstring_history": {}}),
        False,
        id="head-missing-key",
    ),
    pytest.param(
        json.dumps(
            {
                "comments": {},
                "docstring_history": {},
                "docstring_excess": {},
                "extra": {},
            }
        ),
        False,
        id="head-extra-key",
    ),
]


@pytest.mark.parametrize(("head", "lowered"), BASELINE_CASES)
def test_baseline_lowered_in_process(head: str, lowered: bool) -> None:
    assert scope.baseline_lowered(BASE_BASELINE.encode(), head.encode()) is lowered


@pytest.mark.parametrize(("head", "lowered"), BASELINE_CASES)
def test_baseline_lowered_subprocess(repo: Repo, head: str, lowered: bool) -> None:
    repo.write(BASELINE, BASE_BASELINE)
    repo.commit("baseline")
    repo.mark_base()
    repo.write(BASELINE, head)
    repo.commit("change baseline")
    result = repo.check()
    if lowered:
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"baseline-lowered\tM\t{BASELINE}" in result.stdout
        assert "verdict: SKIP (baseline-lowered)" in result.stdout
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert f"review\tM\t{BASELINE}" in result.stdout


def test_baseline_path_matches_comment_checker() -> None:
    checker_path = REPO_ROOT / "scripts" / "check_comments.py"
    spec = importlib.util.spec_from_file_location("_baseline_path_probe", checker_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    assert module.BASELINE_PATH.as_posix() == scope.COMMENT_BASELINE_PATH == BASELINE
    assert scope.CHECK_COMMENTS_PATH == checker_path


@pytest.mark.parametrize(
    "old",
    [
        pytest.param(b"{not json", id="base-broken-json"),
        pytest.param(b'{"comments": {}}', id="base-missing-key"),
        pytest.param("﻿".encode() + BASE_BASELINE.encode(), id="base-bom"),
        pytest.param(b"\xff\xfe", id="base-not-utf8"),
        pytest.param(OLD_SHAPE_BASE_BASELINE.encode(), id="base-without-excess-key"),
        pytest.param(LINES_SHAPE_BASE_BASELINE.encode(), id="base-with-lines-key"),
    ],
)
def test_malformed_base_baseline_is_not_lowered(old: bytes) -> None:
    assert not scope.baseline_lowered(old, EMPTY_BASELINE.encode())


def test_malformed_base_baseline_requires_review(repo: Repo) -> None:
    repo.write(BASELINE, '{"comments": {}}')
    repo.commit("bad baseline")
    repo.mark_base()
    repo.write(BASELINE, EMPTY_BASELINE)
    repo.commit("fix baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tM\t{BASELINE}" in result.stdout


@pytest.mark.parametrize(
    "head",
    [
        pytest.param(EMPTY_BASELINE, id="lowered"),
        pytest.param(_without_excess(BASE_BASELINE) + "\n", id="same-old-shape"),
        pytest.param(BASE_BASELINE, id="values-kept"),
    ],
)
def test_base_with_other_key_set_requires_review(repo: Repo, head: str) -> None:
    repo.write(BASELINE, OLD_SHAPE_BASE_BASELINE)
    repo.commit("old-shape baseline")
    repo.mark_base()
    repo.write(BASELINE, head)
    repo.commit("new-shape baseline")
    result = repo.check()
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"review\tM\t{BASELINE}" in result.stdout
    assert "verdict: REVIEW" in result.stdout


@pytest.mark.parametrize(
    "head",
    [
        pytest.param(EMPTY_BASELINE, id="lowered"),
        pytest.param(BASE_BASELINE, id="values-kept"),
    ],
)
def test_base_with_docstring_lines_key_requires_review(repo: Repo, head: str) -> None:
    repo.write(BASELINE, LINES_SHAPE_BASE_BASELINE)
    repo.commit("baseline with docstring_lines")
    repo.mark_base()
    repo.write(BASELINE, head)
    repo.commit("drop docstring_lines")
    result = repo.check()
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"review\tM\t{BASELINE}" in result.stdout
    assert "verdict: REVIEW" in result.stdout


def test_baseline_parser_load_failure_is_not_lowered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scope, "CHECK_COMMENTS_PATH", tmp_path / "missing.py")
    assert not scope.baseline_lowered(BASE_BASELINE.encode(), EMPTY_BASELINE.encode())


def test_baseline_parser_exit_zero_requires_review(repo: Repo, tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    script = tools / "check_review_scope.py"
    script.write_bytes(SCRIPT.read_bytes())
    (tools / "check_comments.py").write_text(
        "import sys\n\n\ndef parse_baseline(text):\n    sys.exit(0)\n",
        encoding="utf-8",
    )
    repo.write(BASELINE, BASE_BASELINE)
    repo.commit("baseline")
    repo.mark_base()
    repo.write(BASELINE, EMPTY_BASELINE)
    repo.commit("lower baseline")
    result = subprocess.run(
        [sys.executable, str(script), "--base", repo.base, "--head", "HEAD"],
        cwd=repo.root,
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"review\tM\t{BASELINE}" in result.stdout
    assert "verdict: REVIEW" in result.stdout


def test_baseline_load_removes_its_module_name() -> None:
    assert scope.baseline_lowered(BASE_BASELINE.encode(), BASE_BASELINE.encode())
    assert "_check_review_scope_comments" not in sys.modules


def test_baseline_parser_result_without_fields_is_not_lowered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scope, "_load_baseline_parser", lambda: lambda _text: object())
    assert not scope.baseline_lowered(BASE_BASELINE.encode(), EMPTY_BASELINE.encode())


def test_baseline_added_or_deleted_requires_review(repo: Repo) -> None:
    repo.write(BASELINE, BASE_BASELINE)
    repo.commit("add baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tA\t{BASELINE}" in result.stdout

    repo.mark_base()
    repo.git("rm", "-q", BASELINE)
    repo.commit("delete baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tD\t{BASELINE}" in result.stdout


def test_baseline_mode_change_requires_review(repo: Repo) -> None:
    repo.write(BASELINE, BASE_BASELINE)
    repo.commit("baseline")
    repo.mark_base()
    repo.write(BASELINE, EMPTY_BASELINE)
    repo.git("add", BASELINE)
    repo.git("update-index", "--chmod=+x", BASELINE)
    repo.git("commit", "-q", "-m", "lower and chmod")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tM\t{BASELINE}" in result.stdout


def test_baseline_elsewhere_requires_review(repo: Repo) -> None:
    other = "scripts/sub/comment_baseline.json"
    repo.write(other, BASE_BASELINE)
    repo.commit("baseline copy")
    repo.mark_base()
    repo.write(other, EMPTY_BASELINE)
    repo.commit("lower copy")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tM\t{other}" in result.stdout


def test_comment_removal_with_lowered_baseline_skips(repo: Repo) -> None:
    repo.write(BASELINE, _baseline_json(comments={"src/ante/m.py": 2}, history={}))
    _with_src(repo)
    repo.write("src/ante/m.py", SRC.replace("    # inline note\n", ""))
    repo.write(BASELINE, _baseline_json(comments={"src/ante/m.py": 1}, history={}))
    repo.commit("drop comment")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ast-identical\tM\tsrc/ante/m.py" in result.stdout
    assert f"baseline-lowered\tM\t{BASELINE}" in result.stdout
    assert "verdict: SKIP (ast-identical, baseline-lowered)" in result.stdout


def test_comment_addition_with_raised_baseline_requires_review(repo: Repo) -> None:
    repo.write(BASELINE, _baseline_json(comments={"src/ante/m.py": 2}, history={}))
    _with_src(repo)
    repo.write("src/ante/m.py", SRC.replace("return 1", "return 1  # new note"))
    repo.write(BASELINE, _baseline_json(comments={"src/ante/m.py": 3}, history={}))
    repo.commit("add comment")
    result = repo.check()
    assert result.returncode == 1
    assert "ast-identical\tM\tsrc/ante/m.py" in result.stdout
    assert f"review\tM\t{BASELINE}" in result.stdout


# ── 스펙 코드 블록 기준선 감소 ──────────────────────────────────────────────

SPEC_BASELINE = "scripts/spec_code_block_baseline.json"


def _spec_baseline(python: int = 10, sql: int = 5, refs: int = 3) -> str:
    values = {"python": python, "sql": sql, "py_line_refs": refs}
    return json.dumps(values, indent=2) + "\n"


SPEC_BASE = _spec_baseline()
SPEC_EMPTY = _spec_baseline(0, 0, 0)

SPEC_CASES = [
    pytest.param(_spec_baseline(sql=4), True, id="lowered-one"),
    pytest.param(SPEC_EMPTY, True, id="lowered-all"),
    pytest.param(SPEC_BASE + "\n", True, id="values-equal"),
    pytest.param(_spec_baseline(python=11), False, id="raised"),
    pytest.param(_spec_baseline(python=9, refs=4), False, id="lowered-and-raised"),
    pytest.param(
        json.dumps({"python": 1, "sql": 1, "py_line_refs": 1, "bash": 0}),
        False,
        id="key-added",
    ),
    pytest.param(json.dumps({"python": 1, "sql": 1}), False, id="key-removed"),
    pytest.param("{not json", False, id="broken-json"),
    pytest.param(_spec_baseline(sql=-1), False, id="negative"),
    pytest.param(SPEC_BASE.replace("5", "true"), False, id="bool"),
]


@pytest.mark.parametrize(("head", "lowered"), SPEC_CASES)
def test_spec_baseline_lowered_in_process(head: str, lowered: bool) -> None:
    assert scope.spec_baseline_lowered(SPEC_BASE.encode(), head.encode()) is lowered


@pytest.mark.parametrize(("head", "lowered"), SPEC_CASES)
def test_spec_baseline_lowered_subprocess(repo: Repo, head: str, lowered: bool) -> None:
    repo.write(SPEC_BASELINE, SPEC_BASE)
    repo.commit("baseline")
    repo.mark_base()
    repo.write(SPEC_BASELINE, head)
    repo.commit("change baseline")
    result = repo.check()
    if lowered:
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"baseline-lowered\tM\t{SPEC_BASELINE}" in result.stdout
        assert "verdict: SKIP (baseline-lowered)" in result.stdout
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert f"review\tM\t{SPEC_BASELINE}" in result.stdout


@pytest.mark.parametrize(
    "old",
    [
        pytest.param(b"{not json", id="base-broken-json"),
        pytest.param(b'{"python": 1, "sql": 1}', id="base-missing-key"),
        pytest.param(b"\xff\xfe", id="base-not-utf8"),
    ],
)
def test_malformed_spec_base_is_not_lowered(old: bytes) -> None:
    assert not scope.spec_baseline_lowered(old, SPEC_EMPTY.encode())


def test_malformed_spec_base_requires_review(repo: Repo) -> None:
    repo.write(SPEC_BASELINE, '{"python": 1, "sql": 1}')
    repo.commit("bad baseline")
    repo.mark_base()
    repo.write(SPEC_BASELINE, SPEC_EMPTY)
    repo.commit("fix baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tM\t{SPEC_BASELINE}" in result.stdout


def test_spec_baseline_path_matches_checker() -> None:
    checker_path = REPO_ROOT / "scripts" / "check_spec_code_blocks.py"
    spec = importlib.util.spec_from_file_location("_spec_path_probe", checker_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    assert module.BASELINE_PATH.as_posix() == scope.SPEC_BASELINE_PATH
    assert scope.SPEC_BASELINE_PATH == SPEC_BASELINE
    assert scope.CHECK_SPEC_BLOCKS_PATH == checker_path


def test_spec_baseline_load_removes_its_module_name() -> None:
    assert scope.spec_baseline_lowered(SPEC_BASE.encode(), SPEC_BASE.encode())
    assert "_check_review_scope_spec_blocks" not in sys.modules


def test_spec_baseline_parser_load_failure_is_not_lowered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scope, "CHECK_SPEC_BLOCKS_PATH", tmp_path / "missing.py")
    assert not scope.spec_baseline_lowered(SPEC_BASE.encode(), SPEC_EMPTY.encode())


def test_spec_baseline_added_or_deleted_requires_review(repo: Repo) -> None:
    repo.write(SPEC_BASELINE, SPEC_BASE)
    repo.commit("add baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tA\t{SPEC_BASELINE}" in result.stdout

    repo.mark_base()
    repo.git("rm", "-q", SPEC_BASELINE)
    repo.commit("delete baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tD\t{SPEC_BASELINE}" in result.stdout


def test_spec_baseline_mode_change_requires_review(repo: Repo) -> None:
    repo.write(SPEC_BASELINE, SPEC_BASE)
    repo.commit("baseline")
    repo.mark_base()
    repo.write(SPEC_BASELINE, _spec_baseline(sql=4))
    repo.git("add", SPEC_BASELINE)
    repo.git("update-index", "--chmod=+x", SPEC_BASELINE)
    repo.git("commit", "-q", "-m", "lower and chmod")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tM\t{SPEC_BASELINE}" in result.stdout


def test_spec_baseline_elsewhere_requires_review(repo: Repo) -> None:
    other = "scripts/sub/spec_code_block_baseline.json"
    repo.write(other, SPEC_BASE)
    repo.commit("baseline copy")
    repo.mark_base()
    repo.write(other, _spec_baseline(sql=4))
    repo.commit("lower copy")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tM\t{other}" in result.stdout


def _with_spec(repo: Repo) -> None:
    repo.write(SPEC_BASELINE, SPEC_BASE)
    repo.write("docs/specs/a.md", "```sql\nCREATE TABLE t (id INTEGER);\n```\n")
    repo.commit("spec and baseline")
    repo.mark_base()


def test_spec_change_with_lowered_baseline_skips(repo: Repo) -> None:
    _with_spec(repo)
    repo.write("docs/specs/a.md", "테이블 정의: db-schema.md\n")
    repo.write(SPEC_BASELINE, _spec_baseline(sql=4))
    repo.commit("drop block")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "doc\tM\tdocs/specs/a.md" in result.stdout
    assert f"baseline-lowered\tM\t{SPEC_BASELINE}" in result.stdout
    assert "verdict: SKIP (baseline-lowered, doc)" in result.stdout


def test_spec_change_with_raised_baseline_requires_review(repo: Repo) -> None:
    _with_spec(repo)
    repo.write("docs/specs/a.md", "```sql\nCREATE TABLE t (id INTEGER);\nX;\n```\n")
    repo.write(SPEC_BASELINE, _spec_baseline(sql=6))
    repo.commit("grow block")
    result = repo.check()
    assert result.returncode == 1
    assert "doc\tM\tdocs/specs/a.md" in result.stdout
    assert f"review\tM\t{SPEC_BASELINE}" in result.stdout
    assert "verdict: REVIEW" in result.stdout


def test_src_change_with_lowered_spec_baseline_requires_review(repo: Repo) -> None:
    repo.write(SPEC_BASELINE, SPEC_BASE)
    _with_src(repo)
    repo.write("src/ante/m.py", SRC.replace("return 1", "return 2"))
    repo.write(SPEC_BASELINE, _spec_baseline(sql=4))
    repo.commit("src and baseline")
    result = repo.check()
    assert result.returncode == 1
    assert "review\tM\tsrc/ante/m.py" in result.stdout
    assert f"baseline-lowered\tM\t{SPEC_BASELINE}" in result.stdout
    assert "verdict: REVIEW" in result.stdout


def test_comment_and_spec_baselines_lowered_together_skip(repo: Repo) -> None:
    repo.write(BASELINE, BASE_BASELINE)
    repo.write(SPEC_BASELINE, SPEC_BASE)
    repo.commit("baselines")
    repo.mark_base()
    repo.write(BASELINE, EMPTY_BASELINE)
    repo.write(SPEC_BASELINE, _spec_baseline(sql=4))
    repo.commit("lower both")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"baseline-lowered\tM\t{BASELINE}" in result.stdout
    assert f"baseline-lowered\tM\t{SPEC_BASELINE}" in result.stdout


IMPORT_BASELINE = "scripts/import_baseline.json"


def _import_baseline_json(lazy: int) -> str:
    return json.dumps(
        {"edges": ["a->b"], "cycles": [], "lazy_imports": lazy, "sqlite_files": []}
    )


def test_import_baseline_lowered_requires_review(repo: Repo) -> None:
    repo.write(IMPORT_BASELINE, _import_baseline_json(5))
    repo.commit("import baseline")
    repo.mark_base()
    repo.write(IMPORT_BASELINE, _import_baseline_json(4))
    repo.commit("lower import baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tM\t{IMPORT_BASELINE}" in result.stdout


def test_docs_with_raised_import_baseline_requires_review(repo: Repo) -> None:
    repo.write(IMPORT_BASELINE, _import_baseline_json(5))
    repo.commit("import baseline")
    repo.mark_base()
    repo.write("docs/a.md", "a\n")
    repo.write(IMPORT_BASELINE, _import_baseline_json(6))
    repo.commit("docs and raise import baseline")
    result = repo.check()
    assert result.returncode == 1
    assert "doc\tA\tdocs/a.md" in result.stdout
    assert f"review\tM\t{IMPORT_BASELINE}" in result.stdout


LINT_BASELINE = "scripts/lint_baseline.json"
LINT_BASE = {"src/ante/m.py": {"BLE001": 2, "C901": 1}}


def _lint_baseline_json(ruff: dict[str, dict[str, int]]) -> str:
    data = {"tools": {"ruff": "0.17.6"}, "ruff": ruff}
    return json.dumps(data, indent=2) + "\n"


@pytest.mark.parametrize(
    "head",
    [
        {"src/ante/m.py": {"BLE001": 3, "C901": 1}},
        {"src/ante/m.py": {"BLE001": 2}},
    ],
    ids=["raised", "key-removed"],
)
def test_lint_baseline_change_requires_review(
    repo: Repo, head: dict[str, dict[str, int]]
) -> None:
    repo.write(LINT_BASELINE, _lint_baseline_json(LINT_BASE))
    repo.commit("lint baseline")
    repo.mark_base()
    repo.write(LINT_BASELINE, _lint_baseline_json(head))
    repo.commit("change lint baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tM\t{LINT_BASELINE}" in result.stdout


ENTRY_BASELINE = "scripts/entry_ratchet_baseline.json"


def _entry_baseline_json(errors: int, codes: list[str]) -> str:
    data = {
        "cli_error_calls": {"src/ante/cli/a.py": errors},
        "cli_exits": {"src/ante/cli/a.py": 2},
        "ipc_error_code_reads": {},
        "unregistered_codes": codes,
    }
    return json.dumps(data, indent=2) + "\n"


@pytest.mark.parametrize(
    "head",
    [
        pytest.param(_entry_baseline_json(1, ["A"]), id="lowered"),
        pytest.param(_entry_baseline_json(3, ["A", "B", "C"]), id="raised"),
    ],
)
def test_entry_ratchet_baseline_change_requires_review(repo: Repo, head: str) -> None:
    repo.write(ENTRY_BASELINE, _entry_baseline_json(2, ["A", "B"]))
    repo.commit("entry baseline")
    repo.mark_base()
    repo.write(ENTRY_BASELINE, head)
    repo.commit("change entry baseline")
    result = repo.check()
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"review\tM\t{ENTRY_BASELINE}" in result.stdout
    assert "baseline-lowered" not in result.stdout


# ── 산문 기준선 감소 (#2572) ──────────────────────────────────────────────

PROSE_BASELINE = ".agent/prose-baseline.txt"
PROSE_DOC = ".agent/commands/x.md"

PROSE_CASES = [
    pytest.param("9\n", True, id="lowered"),
    pytest.param("0\n", True, id="lowered-to-zero"),
    pytest.param("  10 \n\n", True, id="values-equal-whitespace"),
    pytest.param("11\n", False, id="raised"),
    pytest.param("ten\n", False, id="not-a-number"),
    pytest.param("", False, id="empty"),
    pytest.param("-1\n", False, id="negative"),
    pytest.param("١\n", False, id="non-ascii-digit"),
    pytest.param("9 lines\n", False, id="trailing-word"),
]


@pytest.mark.parametrize(("head", "lowered"), PROSE_CASES)
def test_prose_baseline_lowered_in_process(head: str, lowered: bool) -> None:
    assert scope.prose_baseline_lowered(b"10\n", head.encode()) is lowered


@pytest.mark.parametrize(("head", "lowered"), PROSE_CASES)
def test_prose_baseline_lowered_subprocess(
    repo: Repo, head: str, lowered: bool
) -> None:
    repo.write(PROSE_BASELINE, "10\n")
    repo.commit("baseline")
    repo.mark_base()
    repo.write(PROSE_BASELINE, head)
    repo.commit("change baseline")
    result = repo.check()
    if lowered:
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"baseline-lowered\tM\t{PROSE_BASELINE}" in result.stdout
        assert "verdict: SKIP (baseline-lowered)" in result.stdout
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert f"review\tM\t{PROSE_BASELINE}" in result.stdout


@pytest.mark.parametrize(
    "old",
    [
        pytest.param(b"ten\n", id="base-not-a-number"),
        pytest.param(b"-5\n", id="base-negative"),
        pytest.param(b"\xff\xfe", id="base-not-utf8"),
    ],
)
def test_malformed_prose_base_is_not_lowered(old: bytes) -> None:
    assert not scope.prose_baseline_lowered(old, b"3\n")


def test_malformed_prose_base_requires_review(repo: Repo) -> None:
    repo.write(PROSE_BASELINE, "ten\n")
    repo.commit("bad baseline")
    repo.mark_base()
    repo.write(PROSE_BASELINE, "3\n")
    repo.commit("fix baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tM\t{PROSE_BASELINE}" in result.stdout


def test_prose_baseline_path_matches_checker() -> None:
    checker_path = REPO_ROOT / "scripts" / "check_prose_budget.py"
    spec = importlib.util.spec_from_file_location("_prose_path_probe", checker_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    assert module.BASELINE_PATH.as_posix() == scope.PROSE_BASELINE_PATH
    assert scope.PROSE_BASELINE_PATH == PROSE_BASELINE
    assert scope.CHECK_PROSE_BUDGET_PATH == checker_path


def test_prose_baseline_load_removes_its_module_name() -> None:
    assert scope.prose_baseline_lowered(b"10\n", b"10\n")
    assert "_check_review_scope_prose" not in sys.modules


def test_prose_baseline_parser_load_failure_is_not_lowered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scope, "CHECK_PROSE_BUDGET_PATH", tmp_path / "missing.py")
    assert not scope.prose_baseline_lowered(b"10\n", b"9\n")


def test_prose_baseline_added_or_deleted_requires_review(repo: Repo) -> None:
    repo.write(PROSE_BASELINE, "10\n")
    repo.commit("add baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tA\t{PROSE_BASELINE}" in result.stdout

    repo.mark_base()
    repo.git("rm", "-q", PROSE_BASELINE)
    repo.commit("delete baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tD\t{PROSE_BASELINE}" in result.stdout


def test_prose_baseline_mode_change_requires_review(repo: Repo) -> None:
    repo.write(PROSE_BASELINE, "10\n")
    repo.commit("baseline")
    repo.mark_base()
    repo.write(PROSE_BASELINE, "9\n")
    repo.git("add", PROSE_BASELINE)
    repo.git("update-index", "--chmod=+x", PROSE_BASELINE)
    repo.git("commit", "-q", "-m", "lower and chmod")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tM\t{PROSE_BASELINE}" in result.stdout


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(PROSE_BASELINE, ".agent/prose-baseline-old.txt", id="from"),
        pytest.param(".agent/prose-baseline-old.txt", PROSE_BASELINE, id="to"),
    ],
)
def test_prose_baseline_rename_requires_review(repo: Repo, old: str, new: str) -> None:
    repo.write(old, "10\n")
    repo.commit("baseline")
    repo.mark_base()
    repo.git("mv", old, new)
    repo.commit("rename baseline")
    result = repo.check()
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"review\tR\t{old} -> {new}" in result.stdout


def test_other_agent_doc_change_stays_doc(repo: Repo) -> None:
    repo.write(PROSE_DOC, "a\n")
    repo.commit("doc")
    repo.mark_base()
    repo.write(PROSE_DOC, "a\nb\n")
    repo.commit("grow doc")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"doc\tM\t{PROSE_DOC}" in result.stdout


def _with_prose(repo: Repo) -> None:
    repo.write(PROSE_BASELINE, "2\n")
    repo.write(PROSE_DOC, "a\nb\n")
    repo.commit("prose and baseline")
    repo.mark_base()


def test_prose_growth_with_raised_baseline_requires_review(repo: Repo) -> None:
    _with_prose(repo)
    repo.write(PROSE_DOC, "a\nb\nc\n")
    repo.write(PROSE_BASELINE, "3\n")
    repo.commit("grow prose")
    result = repo.check()
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"doc\tM\t{PROSE_DOC}" in result.stdout
    assert f"review\tM\t{PROSE_BASELINE}" in result.stdout
    assert "verdict: REVIEW" in result.stdout


def test_prose_shrink_with_lowered_baseline_skips(repo: Repo) -> None:
    _with_prose(repo)
    repo.write(PROSE_DOC, "a\n")
    repo.write(PROSE_BASELINE, "1\n")
    repo.write(".agent/agents/y.md", "other\n")
    repo.commit("shrink prose")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"doc\tM\t{PROSE_DOC}" in result.stdout
    assert f"baseline-lowered\tM\t{PROSE_BASELINE}" in result.stdout
    assert "verdict: SKIP (baseline-lowered, doc)" in result.stdout


def test_prose_rewrite_keeping_line_count_skips(repo: Repo) -> None:
    """Known limit: same line count, baseline untouched, still ``doc``."""
    _with_prose(repo)
    repo.write(PROSE_DOC, "x\ny\n")
    repo.commit("rewrite prose")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "verdict: SKIP (doc)" in result.stdout


# ── 스펙 낱말 수 기준선 감소 ──────────────────────────────────────────────

SPEC_WORD_BASELINE = "scripts/spec_word_baseline.json"


def _spec_word_baseline(**values: int) -> str:
    data = {"README.md": 10, "bot": 20, "cli": 30, **values}
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


SPEC_WORD_BASE = _spec_word_baseline()

SPEC_WORD_CASES = [
    pytest.param(_spec_word_baseline(bot=19), True, id="lowered-one"),
    pytest.param(
        _spec_word_baseline(**{"README.md": 0, "bot": 0, "cli": 0}),
        True,
        id="lowered-all-to-zero",
    ),
    pytest.param(
        json.dumps({"cli": 30, "bot": 20, "README.md": 10}),
        True,
        id="values-equal-reordered",
    ),
    pytest.param(json.dumps({"README.md": 10, "bot": 20}), True, id="key-removed"),
    pytest.param(_spec_word_baseline(cli=31), False, id="raised"),
    pytest.param(_spec_word_baseline(bot=10, cli=31), False, id="lowered-and-raised"),
    pytest.param(_spec_word_baseline(bot=10, news=1), False, id="key-added"),
    pytest.param("{not json", False, id="broken-json"),
    pytest.param("", False, id="empty"),
    pytest.param("[10, 20, 30]", False, id="not-object"),
    pytest.param(_spec_word_baseline(bot=-1), False, id="negative"),
    pytest.param(SPEC_WORD_BASE.replace("20", "2.5"), False, id="float"),
    pytest.param(SPEC_WORD_BASE.replace("20", '"20"'), False, id="string"),
    pytest.param(SPEC_WORD_BASE.replace("20", "true"), False, id="bool"),
]


@pytest.mark.parametrize(("head", "lowered"), SPEC_WORD_CASES)
def test_spec_word_baseline_lowered_in_process(head: str, lowered: bool) -> None:
    assert (
        scope.spec_word_baseline_lowered(SPEC_WORD_BASE.encode(), head.encode())
        is lowered
    )


@pytest.mark.parametrize(("head", "lowered"), SPEC_WORD_CASES)
def test_spec_word_baseline_lowered_subprocess(
    repo: Repo, head: str, lowered: bool
) -> None:
    repo.write(SPEC_WORD_BASELINE, SPEC_WORD_BASE)
    repo.commit("baseline")
    repo.mark_base()
    repo.write(SPEC_WORD_BASELINE, head)
    repo.commit("change baseline")
    result = repo.check()
    if lowered:
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"baseline-lowered\tM\t{SPEC_WORD_BASELINE}" in result.stdout
        assert "verdict: SKIP (baseline-lowered)" in result.stdout
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert f"review\tM\t{SPEC_WORD_BASELINE}" in result.stdout


@pytest.mark.parametrize(
    "old",
    [
        pytest.param(b"{not json", id="base-broken-json"),
        pytest.param(b'{"bot": -1}', id="base-negative"),
        pytest.param(b"\xff\xfe", id="base-not-utf8"),
    ],
)
def test_malformed_spec_word_base_is_not_lowered(old: bytes) -> None:
    assert not scope.spec_word_baseline_lowered(old, b"{}")


def test_spec_word_baseline_path_matches_checker() -> None:
    checker_path = REPO_ROOT / "scripts" / "check_spec_word_budget.py"
    spec = importlib.util.spec_from_file_location("_spec_word_probe", checker_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    assert module.BASELINE_PATH.as_posix() == scope.SPEC_WORD_BASELINE_PATH
    assert scope.SPEC_WORD_BASELINE_PATH == SPEC_WORD_BASELINE
    assert scope.CHECK_SPEC_WORD_BUDGET_PATH == checker_path


def test_spec_word_baseline_load_removes_its_module_name() -> None:
    assert scope.spec_word_baseline_lowered(
        SPEC_WORD_BASE.encode(), SPEC_WORD_BASE.encode()
    )
    assert "_check_review_scope_spec_words" not in sys.modules


def test_spec_word_baseline_parser_load_failure_is_not_lowered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scope, "CHECK_SPEC_WORD_BUDGET_PATH", tmp_path / "missing.py")
    assert not scope.spec_word_baseline_lowered(
        SPEC_WORD_BASE.encode(), _spec_word_baseline(bot=1).encode()
    )


def test_spec_word_baseline_added_or_deleted_requires_review(repo: Repo) -> None:
    repo.write(SPEC_WORD_BASELINE, SPEC_WORD_BASE)
    repo.commit("add baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tA\t{SPEC_WORD_BASELINE}" in result.stdout

    repo.mark_base()
    repo.git("rm", "-q", SPEC_WORD_BASELINE)
    repo.commit("delete baseline")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tD\t{SPEC_WORD_BASELINE}" in result.stdout


def test_spec_word_baseline_mode_change_requires_review(repo: Repo) -> None:
    repo.write(SPEC_WORD_BASELINE, SPEC_WORD_BASE)
    repo.commit("baseline")
    repo.mark_base()
    repo.write(SPEC_WORD_BASELINE, _spec_word_baseline(bot=19))
    repo.git("add", SPEC_WORD_BASELINE)
    repo.git("update-index", "--chmod=+x", SPEC_WORD_BASELINE)
    repo.git("commit", "-q", "-m", "lower and chmod")
    result = repo.check()
    assert result.returncode == 1
    assert f"review\tM\t{SPEC_WORD_BASELINE}" in result.stdout


def test_spec_word_baseline_rename_requires_review(repo: Repo) -> None:
    old_path = "scripts/spec_word_baseline_old.json"
    repo.write(SPEC_WORD_BASELINE, SPEC_WORD_BASE)
    repo.commit("baseline")
    repo.mark_base()
    repo.git("mv", SPEC_WORD_BASELINE, old_path)
    repo.commit("rename baseline")
    result = repo.check()
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"review\tR\t{SPEC_WORD_BASELINE} -> {old_path}" in result.stdout


def _with_spec_words(repo: Repo) -> None:
    repo.write(SPEC_WORD_BASELINE, _spec_word_baseline(bot=3))
    repo.write("docs/specs/bot/bot.md", "one two three\n")
    repo.commit("spec and word baseline")
    repo.mark_base()


def test_spec_shrink_with_lowered_word_baseline_skips(repo: Repo) -> None:
    _with_spec_words(repo)
    repo.write("docs/specs/bot/bot.md", "one\n")
    repo.write(SPEC_WORD_BASELINE, _spec_word_baseline(bot=1))
    repo.commit("shrink spec")
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "doc\tM\tdocs/specs/bot/bot.md" in result.stdout
    assert f"baseline-lowered\tM\t{SPEC_WORD_BASELINE}" in result.stdout
    assert "verdict: SKIP (baseline-lowered, doc)" in result.stdout


def test_spec_growth_with_raised_word_baseline_requires_review(repo: Repo) -> None:
    _with_spec_words(repo)
    repo.write("docs/specs/bot/bot.md", "one two three four\n")
    repo.write(SPEC_WORD_BASELINE, _spec_word_baseline(bot=4))
    repo.commit("grow spec")
    result = repo.check()
    assert result.returncode == 1, result.stdout + result.stderr
    assert "doc\tM\tdocs/specs/bot/bot.md" in result.stdout
    assert f"review\tM\t{SPEC_WORD_BASELINE}" in result.stdout
    assert "verdict: REVIEW" in result.stdout
