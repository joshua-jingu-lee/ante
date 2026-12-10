"""Spec relative link check tests (#3545)."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_links() -> ModuleType:
    script_path = REPO_ROOT / "scripts" / "check_spec_links.py"
    spec = importlib.util.spec_from_file_location("check_spec_links", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load spec link check: {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


links = _load_links()

Capsys = pytest.CaptureFixture[str]


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _repo(root: Path, files: dict[str, str]) -> None:
    _git(root, "init", "-q")
    for rel, text in files.items():
        _write(root, rel, text)
    _git(root, "add", "-A")


def _run(root: Path, capsys: Capsys) -> tuple[int, str]:
    code = links.main(["--root", str(root)])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def test_broken_links_fail_with_file_line_and_target(
    tmp_path: Path, capsys: Capsys
) -> None:
    _repo(
        tmp_path,
        {
            "docs/specs/README.md": "# Specs\n\n[bot](bot/README.md)\n",
            "docs/specs/bot/README.md": (
                "# Bot\n\nsee [gone](gone.md#top) and [up](../missing.md)\n"
            ),
        },
    )

    code, output = _run(tmp_path, capsys)

    assert code == 1
    assert output == (
        "spec link check failed: 2 links to files git does not track\n"
        "docs/specs/bot/README.md:3: gone.md#top\n"
        "docs/specs/bot/README.md:3: ../missing.md\n"
    )


def test_tracked_targets_pass(tmp_path: Path, capsys: Capsys) -> None:
    _repo(
        tmp_path,
        {
            "docs/specs/README.md": (
                "[bot](bot/README.md) and [deep](bot/detail/deep.md)\n"
                "| doc | note |\n"
                "| --- | --- |\n"
                "| [arch](../architecture/map.md) | [cli](cli/cli.md) |\n"
            ),
            "docs/specs/bot/README.md": "[root](../README.md)\n",
            "docs/specs/bot/detail/deep.md": "[sibling](../../cli/cli.md)\n",
            "docs/specs/cli/cli.md": "[self](cli.md)\n",
            "docs/architecture/map.md": "map\n",
        },
    )

    code, output = _run(tmp_path, capsys)

    assert code == 0, output


def test_untracked_target_fails(tmp_path: Path, capsys: Capsys) -> None:
    _repo(tmp_path, {"docs/specs/README.md": "[idea](../temp/idea.md)\n"})
    _write(tmp_path, "docs/temp/idea.md", "local only\n")

    code, output = _run(tmp_path, capsys)

    assert code == 1
    assert "docs/specs/README.md:1: ../temp/idea.md" in output


def test_anchor_is_removed_before_lookup(tmp_path: Path, capsys: Capsys) -> None:
    _repo(
        tmp_path,
        {
            "docs/specs/README.md": "[a](a.md#section) [b](a.md#다른-절)\n",
            "docs/specs/a.md": "# A\n",
        },
    )

    code, output = _run(tmp_path, capsys)

    assert code == 0, output


def test_anchor_only_external_and_mailto_are_skipped(
    tmp_path: Path, capsys: Capsys
) -> None:
    _repo(
        tmp_path,
        {
            "docs/specs/README.md": (
                "[top](#top) [web](https://example.com/x.md) "
                "[plain](http://example.com/y.md) [mail](mailto:a@example.com)\n"
            ),
        },
    )

    code, output = _run(tmp_path, capsys)

    assert code == 0, output


def test_links_inside_code_fences_are_skipped(tmp_path: Path, capsys: Capsys) -> None:
    _repo(
        tmp_path,
        {
            "docs/specs/README.md": (
                "```markdown\n"
                "[gone](gone.md)\n"
                "```\n"
                "~~~\n"
                "[also gone](also.md)\n"
                "~~~\n"
                "[after](after.md)\n"
            ),
        },
    )

    code, output = _run(tmp_path, capsys)

    assert code == 1
    assert "gone.md" not in output
    assert "also.md" not in output
    assert "docs/specs/README.md:7: after.md" in output


def test_non_markdown_targets_are_not_checked(tmp_path: Path, capsys: Capsys) -> None:
    _repo(
        tmp_path,
        {"docs/specs/README.md": "[src](../../src/missing.py) [img](a.png)\n"},
    )

    code, output = _run(tmp_path, capsys)

    assert code == 0, output


def test_unreadable_spec_file_is_an_error(tmp_path: Path, capsys: Capsys) -> None:
    _repo(tmp_path, {"docs/specs/README.md": "ok\n"})
    (tmp_path / "docs" / "specs" / "bad.md").write_bytes(b"\xff\xfe broken\n")

    code, output = _run(tmp_path, capsys)

    assert code == 2
    assert "bad.md" in output


def test_git_unavailable_is_an_error(
    tmp_path: Path, capsys: Capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path, {"docs/specs/README.md": "[a](a.md)\n", "docs/specs/a.md": ""})
    monkeypatch.setattr(links, "GIT", str(tmp_path / "no-such-git"))

    code, _ = _run(tmp_path, capsys)

    assert code == 2


def test_not_a_git_checkout_is_an_error(
    tmp_path: Path, capsys: Capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    _write(tmp_path, "docs/specs/README.md", "[a](a.md)\n")
    _write(tmp_path, "docs/specs/a.md", "")

    code, _ = _run(tmp_path, capsys)

    assert code == 2


def test_repository_specs_have_no_broken_links(capsys: Capsys) -> None:
    code, output = _run(REPO_ROOT, capsys)

    assert code == 0, output
