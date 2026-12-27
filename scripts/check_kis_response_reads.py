#!/usr/bin/env python3
"""Fail when the dict reads of the KIS adapters differ from the baseline.

Targets: ``kis.py``, ``kis_overseas.py`` and ``kis_response.py`` in
``src/ante/broker``. A missing target is an error.

The key of a read is ``<file name>:<function>``. The function is
``Class.method`` for methods and ``name`` for module functions; a nested
function counts toward its outermost enclosing function, and reads outside any
function count toward ``<module>``.

A read is

- a ``.get(...)`` call without keyword arguments whose first argument is a
  string literal, an f-string, a name or an attribute, unless the receiver is a
  name or an attribute whose identifier ends with ``session`` (``session.get`` and
  ``self._session.get`` send requests);
- a loading subscript ``x[...]`` whose key is a string literal, an f-string, a
  name or an attribute, unless it sits in a type annotation (argument and return
  annotations, the annotation of an annotated assignment).

The ``from_payload``, ``from_body`` and ``from_row`` class methods of the
models in ``kis_response.py`` are the allowed entry points for the response
fields.
Reads that are not response reads (adapter configuration, caches, the
instrument master and response headers) stay in the baseline with their value.

The baseline ``scripts/kis_response_reads_baseline.json`` is a sorted flat JSON
object without zero values. Exit 0: the counts equal the baseline. Exit 1: any
count differs (more reads, or fewer — then lower the baseline with
``--write``). Exit 2: a missing target, an unreadable baseline or any
unexpected error.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path

EXIT_OK = 0
EXIT_DIFF = 1
EXIT_ERROR = 2

TARGETS = (
    "src/ante/broker/kis.py",
    "src/ante/broker/kis_overseas.py",
    "src/ante/broker/kis_response.py",
)
BASELINE = "scripts/kis_response_reads_baseline.json"
MODULE_SCOPE = "<module>"


class CheckError(Exception):
    """A failure that is not a count difference."""


def _is_key(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    return isinstance(node, (ast.Name, ast.Attribute, ast.JoinedStr))


def _is_session(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id.endswith("session")
    if isinstance(node, ast.Attribute):
        return node.attr.endswith("session")
    return False


def _is_get_read(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and not node.keywords
        and bool(node.args)
        and _is_key(node.args[0])
        and not _is_session(node.func.value)
    )


def _is_subscript_read(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Subscript)
        and isinstance(node.ctx, ast.Load)
        and _is_key(node.slice)
    )


def _annotations(tree: ast.AST) -> Iterator[ast.expr]:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            for arg in (
                *args.posonlyargs,
                *args.args,
                *args.kwonlyargs,
                *(a for a in (args.vararg, args.kwarg) if a is not None),
            ):
                if arg.annotation is not None:
                    yield arg.annotation
            if node.returns is not None:
                yield node.returns
        elif isinstance(node, ast.AnnAssign):
            yield node.annotation


def _scopes(tree: ast.Module) -> Iterator[tuple[str, ast.AST]]:
    def visit(node: ast.AST, prefix: str) -> Iterator[tuple[str, ast.AST]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield prefix + child.name, child
            elif isinstance(child, ast.ClassDef):
                yield from visit(child, f"{prefix}{child.name}.")
            else:
                yield MODULE_SCOPE, child

    yield from visit(tree, "")


def count_reads(source: str, filename: str) -> Counter[str]:
    """Return the reads of one source keyed by ``<filename>:<function>``."""
    tree = ast.parse(source)
    skipped = {id(node) for ann in _annotations(tree) for node in ast.walk(ann)}
    counts: Counter[str] = Counter()
    for scope, root in _scopes(tree):
        for node in ast.walk(root):
            if id(node) in skipped:
                continue
            if _is_get_read(node) or _is_subscript_read(node):
                counts[f"{filename}:{scope}"] += 1
    return counts


def measure(root: Path) -> dict[str, int]:
    """Return the reads of every target, sorted by key."""
    counts: Counter[str] = Counter()
    for target in TARGETS:
        path = root / target
        if not path.is_file():
            raise CheckError(f"target missing: {target}")
        counts += count_reads(path.read_text(encoding="utf-8"), path.name)
    return {key: counts[key] for key in sorted(counts) if counts[key]}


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
            problems.append(f"{key}: {base} -> {now} (응답 읽기가 늘었다)")
        elif now < base:
            problems.append(f"{key}: {base} -> {now} (기준선을 내려라: --write)")
    return problems


def run(root: Path, write: bool) -> tuple[int, str]:
    """Measure and compare (or write) the baseline."""
    current = measure(root)
    baseline_path = root / BASELINE
    if write:
        baseline_path.write_text(render(current), encoding="utf-8")
        return EXIT_OK, f"kis response reads baseline written: {sum(current.values())}"
    problems = compare(current, _load_baseline(baseline_path))
    if problems:
        return EXIT_DIFF, "kis response reads differ:\n" + "\n".join(problems)
    total = sum(current.values())
    return EXIT_OK, f"kis response reads ok: {total} reads in {len(current)} keys"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check KIS adapter dict reads against a baseline."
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
        message = f"kis response reads error: {type(exc).__name__}: {exc}"
    stream = sys.stdout if code == EXIT_OK else sys.stderr
    print(message, file=stream)
    return code


if __name__ == "__main__":
    sys.exit(main())
