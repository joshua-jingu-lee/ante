#!/usr/bin/env python3
"""Fail when a relative link in ``docs/specs`` points at a file git does not track.

Checked files: regular ``docs/specs/**/*.md`` files. Files whose name starts
with ``.`` and symbolic links are skipped. A file is read as UTF-8 and every
inline link ``](target)`` outside a code fence is examined. A code fence opens
with a line of three or more backticks or tildes (up to three spaces of indent)
and closes with a line of at least as many of the same character.

The target is the text up to the first whitespace inside the parentheses. A
target that is empty, starts with ``#`` or ``/``, or starts with a URL scheme
(``https:``, ``mailto:`` and the like) is skipped. Otherwise the ``#`` anchor
is removed, and a path that does not end in ``.md`` is skipped. The remaining
path is resolved against the directory of the linking file and must be a file
listed by ``git ls-files`` at the root: an untracked file counts as missing.

Known limits: anchors are not checked, and reference-style links
(``[text][label]``) are not read.

Exit 0: every checked link points at a tracked file.
Exit 1: one or more links do not; each is printed as ``file:line: target``.
Exit 2: a spec file is not UTF-8 or cannot be read, or git cannot list the
tracked files at the root.
"""

from __future__ import annotations

import argparse
import posixpath
import re
import subprocess
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

SPECS_DIR = Path("docs") / "specs"
GIT = "git"

EXIT_OK = 0
EXIT_BROKEN = 1
EXIT_ERROR = 2

LINK = re.compile(r"\]\(([^)]*)\)")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


class CheckError(RuntimeError):
    """Raised when a spec file or the tracked file list cannot be read."""


def target_files(root: Path) -> list[Path]:
    """Return the checked files under ``root`` in a stable order."""
    found: list[Path] = []
    for path in (root / SPECS_DIR).glob("**/*.md"):
        if path.name.startswith(".") or path.is_symlink() or not path.is_file():
            continue
        found.append(path)
    return sorted(found)


def tracked_files(root: Path) -> set[str]:
    """Return the paths git tracks at ``root``, relative to ``root``."""
    try:
        result = subprocess.run(
            [GIT, "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise CheckError(f"cannot run git: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise CheckError(f"git ls-files failed at {root}: {detail}")
    return {p for p in result.stdout.decode("utf-8").split("\0") if p}


def links_outside_fences(text: str) -> Iterator[tuple[int, str]]:
    """Yield ``(line number, target)`` for each inline link outside code fences."""
    fence: str | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        match = FENCE.match(line)
        if fence is None:
            if match:
                fence = match.group(1)
                continue
        else:
            if match and match.group(1)[0] == fence[0]:
                if len(match.group(1)) >= len(fence) and not line.strip(" `~"):
                    fence = None
            continue
        for link in LINK.finditer(line):
            parts = link.group(1).split()
            yield number, parts[0] if parts else ""


def checked_path(source: str, target: str) -> str | None:
    """Return the root-relative path a target must name, or None when skipped."""
    if not target or target.startswith(("#", "/")) or SCHEME.match(target):
        return None
    path = target.split("#", 1)[0]
    if not path.endswith(".md"):
        return None
    return posixpath.normpath(posixpath.join(posixpath.dirname(source), path))


def broken_links(root: Path) -> list[tuple[str, int, str]]:
    """Return ``(file, line, target)`` for each link to an untracked path."""
    tracked = tracked_files(root)
    broken: list[tuple[str, int, str]] = []
    for path in target_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CheckError(f"{rel} is not UTF-8: {exc}") from exc
        except OSError as exc:
            raise CheckError(f"cannot read {rel}: {exc}") from exc
        for number, target in links_outside_fences(text):
            resolved = checked_path(rel, target)
            if resolved is not None and resolved not in tracked:
                broken.append((rel, number, target))
    return broken


def run(root: Path) -> tuple[int, str]:
    try:
        broken = broken_links(root)
    except CheckError as exc:
        return EXIT_ERROR, str(exc)
    if not broken:
        return EXIT_OK, f"spec link check ok: {len(target_files(root))} files"
    lines = [f"spec link check failed: {len(broken)} links to files git does not track"]
    lines.extend(f"{rel}:{number}: {target}" for rel, number, target in broken)
    return EXIT_BROKEN, "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check that relative .md links in docs/specs name tracked files."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="repository root (default: the checkout containing this script)",
    )
    args = parser.parse_args(argv)
    code, message = run(args.root)
    stream = sys.stdout if code == EXIT_OK else sys.stderr
    print(message, file=stream)
    return code


if __name__ == "__main__":
    sys.exit(main())
