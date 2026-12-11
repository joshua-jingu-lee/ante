#!/usr/bin/env python3
"""Fail when the dict reads of the approval handlers differ from the baseline.

Targets: ``src/ante/approval/handlers.py``, ``src/ante/approval/auto_approve.py``
and ``src/ante/approval/params.py``. A missing target is an error.

A read and its ``<file name>:<function>`` key are those of
``scripts/check_kis_response_reads.py``: this checker loads that script's
``count_reads`` by file path and does not define its own. ``service.py`` is not
a target — its reads are rows and configuration, not request parameters.

The parse entry points of ``params.py`` are the allowed readers of the request
parameters. The functions that read the budget change parameters have no key;
the reads of the other approval types stay in the baseline with their value
until their models land.

The baseline ``scripts/approval_params_reads_baseline.json`` is a sorted flat
JSON object without zero values. Exit 0: the counts equal the baseline. Exit 1:
any count differs (more reads, or fewer — then lower the baseline with
``--write``). Exit 2: a missing target, an unreadable baseline, a KIS
checker that cannot be loaded or any unexpected error.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path

EXIT_OK = 0
EXIT_DIFF = 1
EXIT_ERROR = 2

TARGETS = (
    "src/ante/approval/handlers.py",
    "src/ante/approval/auto_approve.py",
    "src/ante/approval/params.py",
)
BASELINE = "scripts/approval_params_reads_baseline.json"
KIS_CHECKER = Path(__file__).resolve().with_name("check_kis_response_reads.py")


class CheckError(Exception):
    """A failure that is not a count difference."""


def _load_count_reads() -> Callable[[str, str], Counter[str]]:
    spec = importlib.util.spec_from_file_location(
        "_approval_params_kis_reads", KIS_CHECKER
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {KIS_CHECKER}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    count: Callable[[str, str], Counter[str]] = module.count_reads
    return count


def count_reads(source: str, filename: str) -> Counter[str]:
    """Return the reads of one source with the KIS checker's ``count_reads``."""
    return _load_count_reads()(source, filename)


def measure(root: Path) -> dict[str, int]:
    """Return the reads of every target, sorted by key."""
    count = _load_count_reads()
    counts: Counter[str] = Counter()
    for target in TARGETS:
        path = root / target
        if not path.is_file():
            raise CheckError(f"target missing: {target}")
        counts += count(path.read_text(encoding="utf-8"), path.name)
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
            problems.append(f"{key}: {base} -> {now} (매개변수 읽기가 늘었다)")
        elif now < base:
            problems.append(f"{key}: {base} -> {now} (기준선을 내려라: --write)")
    return problems


def run(root: Path, write: bool) -> tuple[int, str]:
    """Measure and compare (or write) the baseline."""
    current = measure(root)
    baseline_path = root / BASELINE
    if write:
        baseline_path.write_text(render(current), encoding="utf-8")
        total = sum(current.values())
        return EXIT_OK, f"approval params reads baseline written: {total}"
    problems = compare(current, _load_baseline(baseline_path))
    if problems:
        return EXIT_DIFF, "approval params reads differ:\n" + "\n".join(problems)
    total = sum(current.values())
    return EXIT_OK, f"approval params reads ok: {total} reads in {len(current)} keys"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check approval handler dict reads against a baseline."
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
        message = f"approval params reads error: {type(exc).__name__}: {exc}"
    stream = sys.stdout if code == EXIT_OK else sys.stderr
    print(message, file=stream)
    return code


if __name__ == "__main__":
    sys.exit(main())
