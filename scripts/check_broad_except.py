#!/usr/bin/env python3
"""Fail when the broad ``except`` handlers of ``src/`` differ from the baseline.

Targets: every ``.py`` file under ``src/`` outside ``__pycache__``. A missing
``src/`` is an error.

A handler is broad when it names no type (a bare ``except:``), when its type is
a name or an attribute whose identifier is ``Exception`` or ``BaseException``,
or when it is a tuple with such an element. Handlers of ``try`` and ``try*``
count alike, wherever they sit (module level, classes, nested functions), and a
handler that re-raises counts too. Unlike ``BLE001`` of the lint ratchet, this
check exempts no handler. A broad type reached through another name (an alias,
a module-level tuple constant, a starred element) is not counted, and
``contextlib.suppress(Exception)`` is not an ``except`` handler.

The key of a count is the repository-relative path of the file
(``src/ante/x.py``). The baseline ``scripts/broad_except_baseline.json`` is a
sorted flat JSON object without zero values. Exit 0: the counts equal the
baseline. Exit 1: any count differs (more handlers, or fewer — then lower the
baseline with ``--write``). Exit 2: a missing ``src/``, an unparsable source,
an unreadable baseline or any unexpected error.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections.abc import Sequence
from pathlib import Path

EXIT_OK = 0
EXIT_DIFF = 1
EXIT_ERROR = 2

SOURCE = "src"
BASELINE = "scripts/broad_except_baseline.json"
BROAD_NAMES = frozenset({"Exception", "BaseException"})


class CheckError(Exception):
    """A failure that is not a count difference."""


def _is_broad_type(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id in BROAD_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in BROAD_NAMES
    if isinstance(node, ast.Tuple):
        return any(_is_broad_type(element) for element in node.elts)
    return False


def _is_broad(handler: ast.ExceptHandler) -> bool:
    return handler.type is None or _is_broad_type(handler.type)


def count_handlers(source: str, filename: str = "<unknown>") -> int:
    """Return the number of broad handlers in one source."""
    tree = ast.parse(source, filename=filename)
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler) and _is_broad(node)
    )


def measure(root: Path) -> dict[str, int]:
    """Return the broad handlers of every file under ``src/``, sorted by key."""
    source_root = root / SOURCE
    if not source_root.is_dir():
        raise CheckError(f"source missing: {SOURCE}")
    counts: dict[str, int] = {}
    for path in sorted(source_root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        key = path.relative_to(root).as_posix()
        try:
            count = count_handlers(path.read_text(encoding="utf-8"), key)
        except SyntaxError as exc:
            raise CheckError(f"source unparsable: {key}: {exc}") from exc
        if count:
            counts[key] = count
    return counts


def render(counts: dict[str, int]) -> str:
    """Render the baseline text: one key per line, sorted."""
    lines = [f"  {json.dumps(k)}: {v}" for k, v in sorted(counts.items())]
    return "{\n" + ",\n".join(lines) + "\n}\n"


def _load_baseline(path: Path) -> dict[str, int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CheckError(f"baseline unreadable: {exc}") from exc
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and type(v) is int and v > 0 for k, v in data.items()
    ):
        raise CheckError("baseline must map keys to positive integers")
    return data


def compare(current: dict[str, int], baseline: dict[str, int]) -> list[str]:
    """Return one line per key whose count differs."""
    problems: list[str] = []
    for key in sorted(set(current) | set(baseline)):
        now, base = current.get(key, 0), baseline.get(key, 0)
        if now > base:
            problems.append(f"{key}: {base} -> {now} (넓은 except가 늘었다)")
        elif now < base:
            problems.append(f"{key}: {base} -> {now} (기준선을 내려라: --write)")
    return problems


def run(root: Path, write: bool) -> tuple[int, str]:
    """Measure and compare (or write) the baseline."""
    current = measure(root)
    baseline_path = root / BASELINE
    if write:
        baseline_path.write_text(render(current), encoding="utf-8")
        return EXIT_OK, f"broad except baseline written: {sum(current.values())}"
    problems = compare(current, _load_baseline(baseline_path))
    if problems:
        return EXIT_DIFF, "broad except handlers differ:\n" + "\n".join(problems)
    total = sum(current.values())
    return EXIT_OK, f"broad except ok: {total} handlers in {len(current)} files"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check the broad except handlers of src/ against a baseline."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="repository root (default: the checkout containing this script)",
    )
    parser.add_argument("--write", action="store_true", help="rewrite the baseline")
    args = parser.parse_args(argv)
    try:
        code, message = run(args.root, args.write)
    except Exception as exc:
        code = EXIT_ERROR
        message = f"broad except error: {type(exc).__name__}: {exc}"
    stream = sys.stdout if code == EXIT_OK else sys.stderr
    print(message, file=stream)
    return code


if __name__ == "__main__":
    sys.exit(main())
