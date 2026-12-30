#!/usr/bin/env python3
"""Fail when the word count of ``docs/specs`` differs from baseline plus deltas.

Measured files: regular ``docs/specs/**/*.md`` files. Files whose name starts
with ``.`` and symbolic links are not counted. A file is read as UTF-8 and its
word count is ``len(text.split())``: tokens separated by whitespace. Code
blocks, tables, headings and links are counted like any other text.

Counts are kept per key. The key of a file is the first component of its path
relative to ``docs/specs``: the module directory name, or the file name for a
file directly under ``docs/specs``. The baseline
``scripts/spec_word_baseline.json`` maps each key to the word count under it.

A delta file is a regular ``.json`` file directly under
``scripts/spec_word_deltas``: a JSON object from keys to non-zero integers. The
expected count of a key is its baseline value (0 when absent) plus its values in
every delta file. A change adds one delta file of its own, or edits the baseline.
Names starting with ``.`` are ignored there.

``--fold`` runs the same check and, only when it passes, writes the counts to
the baseline and removes the delta files.

Known limits: only word counts are compared, so rewriting text at the same
count within a key passes, and so does text moved out of the measured files
once the baseline is lowered.

Exit 0: the set of keys and every value equal the expected counts. A key that a
delta touches and whose expected count is 0 may have no files.
Exit 1: a key is added or missing, or a value is above or below the expected one.
Exit 2: a spec file is not UTF-8 or cannot be read, the baseline is missing or
is not a JSON object of non-negative integers, a delta file is malformed, or the
delta directory is not a directory or holds anything else.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

BASELINE_PATH = Path("scripts") / "spec_word_baseline.json"
DELTAS_DIR = Path("scripts") / "spec_word_deltas"
SPECS_DIR = Path("docs") / "specs"

EXIT_OK = 0
EXIT_MISMATCH = 1
EXIT_ERROR = 2

DELTA_ADVICE = (
    "Put this in the delta file of this PR, "
    f"{DELTAS_DIR.as_posix()}/<issue or branch>.json (such as 1234-a.json), "
    "added to the values already there; drop a key that becomes 0:"
)
GROWTH_ADVICE = (
    "A positive value goes through branch review (Gate A); removing as many "
    "words under the same key in the same PR avoids it."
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


def parse_delta(text: str, name: str) -> dict[str, int]:
    """Validate delta JSON text; raise ``CheckError`` when it is malformed."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise CheckError(f"{name} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or not data:
        raise CheckError(f"{name} must hold a non-empty JSON object")
    for key, value in data.items():
        if not isinstance(value, int) or isinstance(value, bool) or value == 0:
            raise CheckError(
                f"{name}: {key!r} must be a non-zero integer, got {value!r}"
            )
    return data


def read_deltas(root: Path) -> list[tuple[Path, dict[str, int]]]:
    """Return each delta file under ``root`` with its values, in name order."""
    directory = root / DELTAS_DIR
    if not directory.exists() and not directory.is_symlink():
        return []
    if directory.is_symlink() or not directory.is_dir():
        raise CheckError(f"{DELTAS_DIR.as_posix()} must be a directory")
    deltas: list[tuple[Path, dict[str, int]]] = []
    for path in sorted(directory.iterdir()):
        name = (DELTAS_DIR / path.name).as_posix()
        if path.name.startswith("."):
            continue
        if path.is_symlink() or not path.is_file() or path.suffix != ".json":
            raise CheckError(f"{name} is not a regular .json file")
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise CheckError(f"cannot read {name}: {exc}") from exc
        deltas.append((path, parse_delta(text, name)))
    return deltas


def judge(
    actual: dict[str, int],
    baseline: dict[str, int],
    deltas: Sequence[dict[str, int]] = (),
) -> tuple[int, str]:
    """Return the exit code and message for the measured and expected counts."""
    added: dict[str, int] = {}
    for delta in deltas:
        for key, value in delta.items():
            added[key] = added.get(key, 0) + value
    expected = dict(baseline)
    for key, value in added.items():
        expected[key] = baseline.get(key, 0) + value
        if expected[key] == 0 and key not in actual:
            del expected[key]
    if actual == expected:
        return EXIT_OK, (
            f"spec word budget ok: {sum(actual.values())} words in "
            f"{len(actual)} keys (baseline {BASELINE_PATH.as_posix()}, "
            f"{len(deltas)} delta files)"
        )
    parts = [f"spec word budget failed against {BASELINE_PATH.as_posix()}:"]
    missing: dict[str, int] = {}
    by_hand: list[str] = []
    for key in sorted(set(actual) | set(expected)):
        if key in actual and key in expected and actual[key] == expected[key]:
            continue
        gap = actual.get(key, 0) - expected.get(key, 0)
        got = f"actual {actual[key]}" if key in actual else "no files"
        want = f"baseline {baseline[key]}" if key in baseline else "not in the baseline"
        if key in added:
            want += f", deltas {added[key]:+d}"
        parts.append(f"{key}: {got}, {want} ({gap:+d})")
        if gap:
            missing[key] = gap
        else:
            verb = "Add" if key in actual else "Remove"
            by_hand.append(f"{verb} {key}: 0 in {BASELINE_PATH.as_posix()} by hand.")
    if missing:
        parts.extend([DELTA_ADVICE, json.dumps(missing)])
    if any(gap > 0 for gap in missing.values()):
        parts.append(GROWTH_ADVICE)
    parts.extend(by_hand)
    return EXIT_MISMATCH, "\n".join(parts)


def run(root: Path, *, fold: bool = False) -> tuple[int, str]:
    try:
        baseline = read_baseline(root)
        deltas = read_deltas(root)
        actual = measure(root)
    except CheckError as exc:
        return EXIT_ERROR, str(exc)
    code, message = judge(actual, baseline, [values for _, values in deltas])
    if not fold or code != EXIT_OK:
        return code, message
    text = json.dumps(actual, indent=2, sort_keys=True) + "\n"
    try:
        (root / BASELINE_PATH).write_text(text, encoding="utf-8")
        for path, _ in deltas:
            path.unlink()
    except OSError as exc:
        return EXIT_ERROR, f"cannot fold: {exc}"
    return code, f"folded {len(deltas)} delta files into {BASELINE_PATH.as_posix()}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check docs/specs word counts against the baseline and deltas."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="repository root (default: the checkout containing this script)",
    )
    parser.add_argument(
        "--fold",
        action="store_true",
        help="when the check passes, fold the delta files into the baseline",
    )
    args = parser.parse_args(argv)
    code, message = run(args.root, fold=args.fold)
    stream = sys.stdout if code == EXIT_OK else sys.stderr
    print(message, file=stream)
    return code


if __name__ == "__main__":
    sys.exit(main())
