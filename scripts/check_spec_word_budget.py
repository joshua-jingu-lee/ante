#!/usr/bin/env python3
"""Fail when the word count of ``docs/specs`` differs from the baseline.

Measured files: regular ``docs/specs/**/*.md`` files. Files whose name starts
with ``.`` and symbolic links are not counted. A file is read as UTF-8 and its
word count is ``len(text.split())``: tokens separated by whitespace. Code
blocks, tables, headings and links are counted like any other text.

Counts are kept per key. The key of a file is the first component of its path
relative to ``docs/specs``: the module directory name, or the file name for a
file directly under ``docs/specs``. The baseline
``scripts/spec_word_baseline.json`` maps each key to the word count under it.

Known limits: only word counts are compared, so rewriting text at the same
count within a key passes, and so does text moved out of the measured files
once the baseline is lowered.

Exit 0: the set of keys and every value equal the baseline.
Exit 1: a key is added or missing, or a value is above or below the baseline.
Exit 2: a spec file is not UTF-8 or cannot be read, or the baseline is
missing or is not a JSON object of non-negative integers.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

BASELINE_PATH = Path("scripts") / "spec_word_baseline.json"
SPECS_DIR = Path("docs") / "specs"

EXIT_OK = 0
EXIT_MISMATCH = 1
EXIT_ERROR = 2

GROWTH_ADVICE = (
    "To add words, remove as many words elsewhere in docs/specs in the same "
    f"PR, or write the new value to {BASELINE_PATH.as_posix()}; a change that "
    "raises a baseline value or adds a key goes through branch review (Gate A)."
)


class CheckError(RuntimeError):
    """Raised when a spec file or the baseline cannot be judged."""


def target_files(root: Path) -> list[Path]:
    """Return the measured files under ``root`` in a stable order."""
    found: list[Path] = []
    for path in (root / SPECS_DIR).glob("**/*.md"):
        if path.name.startswith(".") or path.is_symlink() or not path.is_file():
            continue
        found.append(path)
    return sorted(found)


def measure(root: Path) -> dict[str, int]:
    """Return the word count of the measured files per key."""
    counts: dict[str, int] = {}
    specs = root / SPECS_DIR
    for path in target_files(root):
        rel = path.relative_to(specs)
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CheckError(f"{rel.as_posix()} is not UTF-8: {exc}") from exc
        except OSError as exc:
            raise CheckError(f"cannot read {rel.as_posix()}: {exc}") from exc
        key = rel.parts[0]
        counts[key] = counts.get(key, 0) + len(text.split())
    return counts


def parse_baseline(text: str) -> dict[str, int]:
    """Validate baseline JSON text; raise ``CheckError`` when it is malformed."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CheckError(f"{BASELINE_PATH} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CheckError(f"{BASELINE_PATH} must hold a JSON object")
    values: dict[str, int] = {}
    for key, value in data.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise CheckError(
                f"{BASELINE_PATH}: {key!r} must be a non-negative integer, "
                f"got {value!r}"
            )
        values[key] = value
    return values


def read_baseline(root: Path) -> dict[str, int]:
    path = root / BASELINE_PATH
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise CheckError(f"baseline file not found: {BASELINE_PATH}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise CheckError(f"cannot read {BASELINE_PATH}: {exc}") from exc
    return parse_baseline(text)


def judge(actual: dict[str, int], baseline: dict[str, int]) -> tuple[int, str]:
    """Return the exit code and message for the measured and baseline counts."""
    if actual == baseline:
        return EXIT_OK, (
            f"spec word budget ok: {sum(actual.values())} words in "
            f"{len(actual)} keys (baseline {BASELINE_PATH.as_posix()})"
        )
    parts = [f"spec word budget failed against {BASELINE_PATH.as_posix()}:"]
    grew = False
    lower: list[str] = []
    for key in sorted(set(actual) | set(baseline)):
        if key not in baseline:
            parts.append(
                f"{key}: actual {actual[key]}, not in the baseline (+{actual[key]})"
            )
            grew = True
        elif key not in actual:
            parts.append(
                f"{key}: no files, baseline {baseline[key]} (-{baseline[key]})"
            )
            lower.append(f"Remove {key} from {BASELINE_PATH.as_posix()}.")
        elif actual[key] != baseline[key]:
            got, want = actual[key], baseline[key]
            parts.append(f"{key}: actual {got}, baseline {want} ({got - want:+d})")
            if got > want:
                grew = True
            else:
                lower.append(f"Write {got} to {key} in {BASELINE_PATH.as_posix()}.")
    if grew:
        parts.append(GROWTH_ADVICE)
    parts.extend(lower)
    return EXIT_MISMATCH, "\n".join(parts)


def run(root: Path) -> tuple[int, str]:
    try:
        baseline = read_baseline(root)
        actual = measure(root)
    except CheckError as exc:
        return EXIT_ERROR, str(exc)
    return judge(actual, baseline)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check the docs/specs word count per key against the baseline."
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
