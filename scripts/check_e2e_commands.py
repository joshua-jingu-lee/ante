#!/usr/bin/env python3
"""Fail when the CLI commands no e2e scenario drives through a live daemon change.

Input: the directory of e2e run records the harness writes when
``ANTE_E2E_RECORD_DIR`` is set (CI artifact ``e2e-records``). Targets: every
command of the CLI registry whose execution class is ``runtime_ipc`` or
``long_running``.

A command is reached when a call of it succeeds while the daemon is up. Steps
are in recording order (a ``spawn_cli`` call is recorded when its result is
read): the daemon is up from a ``start`` step whose ``ok`` is true until a
successful ``system stop`` or a ``kill`` step (the harness killed it). A
``cli`` step succeeds when its ``failed`` is exactly ``False``. A successful
``start`` step reaches
``system start``. The command of a call is the longest registered prefix of
its ``args``; a call without one is not counted.

One success is enough: options, branches and the content of the answer are not
looked at. A daemon that dies without a ``system stop`` or ``kill`` step is
only noticed when the same record starts it again (exit 2).

The baseline ``scripts/e2e_command_baseline.json`` maps each execution class
to the sorted names of its unreached commands. Exit 0: the names equal the
baseline. Exit 1: any name was added or removed. Exit 2: no record, an
unreadable record or one of another shape, a scenario that did not pass, a
start while the daemon is up, a kill while it is down, ``ante`` imported from
another checkout, a bad baseline or any unexpected error.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

EXIT_OK = 0
EXIT_DIFF = 1
EXIT_ERROR = 2

BASELINE = "scripts/e2e_command_baseline.json"
CLASSES = ("long_running", "runtime_ipc")
START = ("system", "start")
STOP = ("system", "stop")

CommandPath = tuple[str, ...]
Names = dict[str, list[str]]


class CheckError(Exception):
    """A failure that is not a difference from the baseline."""


def _load_sibling(name: str) -> ModuleType:
    path = Path(__file__).with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise CheckError(f"cannot load {path.name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_registry(root: Path) -> dict[CommandPath, str]:
    """Return the execution class of every registered command of this checkout."""
    _load_sibling("check_import_path").check_import_path(root)
    from ante.contracts.cli_registry import all_contracts

    return {contract.path: contract.execution for contract in all_contracts()}


def command_of(
    args: Sequence[str], registry: Iterable[CommandPath]
) -> CommandPath | None:
    """Return the longest registered path that is a prefix of ``args``."""
    known = set(registry)
    for size in range(len(args), 0, -1):
        if tuple(args[:size]) in known:
            return tuple(args[:size])
    return None


def _flag(step: Mapping[str, Any], key: str, where: str) -> bool:
    value = step.get(key)
    if not isinstance(value, bool):
        raise CheckError(f"{where}: {key!r}가 불리언이 아니거나 없다")
    return value


def _args(step: Mapping[str, Any], where: str) -> list[str]:
    value = step.get("args")
    if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
        raise CheckError(f"{where}: 'args'가 문자열의 목록이 아니다")
    return value


def reached_in(
    record: Mapping[str, Any], registry: Iterable[CommandPath]
) -> set[CommandPath]:
    """Return the commands that succeeded in one record while the daemon was up."""
    known = set(registry)
    nodeid = record["nodeid"]
    if record.get("outcome") != "passed":
        raise CheckError(f"{nodeid}: 통과하지 않은 시나리오({record.get('outcome')!r})")
    reached: set[CommandPath] = set()
    up = False
    for index, step in enumerate(record["steps"], start=1):
        where = f"{nodeid} 항목 {index}"
        kind = step.get("kind")
        if kind == "start":
            if up:
                raise CheckError(
                    f"{where}: 성공한 system stop이나 kill 없이 다시 start가 나온다"
                    " — 데몬이 기록 없이 죽었다"
                )
            up = _flag(step, "ok", where)
            if up:
                reached.add(START)
        elif kind == "kill":
            if not up:
                raise CheckError(f"{where}: 떠 있지 않은 데몬의 kill이 나온다")
            up = False
        elif kind == "cli":
            args = _args(step, where)
            failed = _flag(step, "failed", where)
            command = command_of(args, known)
            if failed or command is None or not up:
                continue
            reached.add(command)
            if command == STOP:
                up = False
        else:
            raise CheckError(f"{where}: 모르는 kind {kind!r}")
    return reached


def reached_commands(
    record_dir: Path, registry: Iterable[CommandPath]
) -> set[CommandPath]:
    """Return the commands any record of the directory reached."""
    if not record_dir.is_dir():
        raise CheckError("기록 디렉터리가 없다")
    records, broken = _load_sibling("render_e2e_records").load_records(record_dir)
    if broken:
        raise CheckError(f"읽지 못한 기록: {', '.join(broken)}")
    if not records:
        raise CheckError("기록이 없다(기록 디렉터리가 비어 있다)")
    known = set(registry)
    return set().union(*(reached_in(record, known) for record in records))


def unreached(registry: Mapping[CommandPath, str], reached: set[CommandPath]) -> Names:
    """Return the sorted names of the unreached target commands of each class."""
    return {
        cls: sorted(
            " ".join(path)
            for path, execution in registry.items()
            if execution == cls and path not in reached
        )
        for cls in CLASSES
    }


def render(names: Names) -> str:
    """Render the baseline text: one name per line, sorted."""
    ordered = {cls: sorted(names[cls]) for cls in CLASSES}
    return json.dumps(ordered, ensure_ascii=False, indent=2) + "\n"


def load_baseline(path: Path) -> Names:
    """Read the baseline and check its shape."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CheckError(f"baseline unreadable: {exc}") from exc
    if not isinstance(data, dict) or set(data) != set(CLASSES):
        raise CheckError(f"기준선의 키는 {', '.join(CLASSES)}여야 한다")
    for cls, names in data.items():
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise CheckError(f"기준선의 {cls}가 이름의 목록이 아니다")
        if names != sorted(set(names)):
            raise CheckError(f"기준선의 {cls}가 정렬돼 있지 않거나 이름이 겹친다")
    return data


def _added_hint() -> str:
    return (
        "늘었다(+): 둘 가운데 하나를 한다.\n"
        "  1. 데몬이 떠 있는 동안 성공하는 호출을 시나리오(tests/e2e/)에 더한다.\n"
        f"  2. 이 이름을 기준선({BASELINE})의 그 분류에 손으로 더한다"
        "(정렬된 자리에).\n"
        "  시나리오가 이미 부르는 명령이면 e2e 단계의 출력에서 RecordWarning"
        "(버려진 기록)을 본다."
    )


def _removed_hint() -> str:
    run_id = os.environ.get("GITHUB_RUN_ID") or "<이 CI 실행의 번호>"
    return (
        "줄었다(-): 이 실행의 산출물을 새 빈 디렉터리에 받아 기준선을 다시 쓰고"
        " 커밋한다(산출물은 3일 동안 남는다).\n"
        "  records=$(mktemp -d)\n"
        f'  gh run download {run_id} -n e2e-records -D "$records"\n'
        "  PYTHONPATH=$PWD/src python scripts/check_e2e_commands.py"
        ' "$records" --write'
    )


def compare(
    current: Names, baseline: Names, registry: Mapping[CommandPath, str]
) -> list[str]:
    """Return one line per differing name, then what to do about it."""
    added: list[str] = []
    removed: list[str] = []
    for cls in CLASSES:
        targets = {" ".join(p) for p, execution in registry.items() if execution == cls}
        for name in sorted(set(current[cls]) - set(baseline[cls])):
            added.append(f"+ {cls}: {name} (데몬이 떠 있는 동안 성공한 호출이 없다)")
        for name in sorted(set(baseline[cls]) - set(current[cls])):
            why = (
                "이제 데몬을 거친다"
                if name in targets
                else "레지스트리의 이 분류에 없다"
            )
            removed.append(f"- {cls}: {name} ({why})")
    lines = added + removed
    if added:
        lines.append(_added_hint())
    if removed:
        lines.append(_removed_hint())
    if added and removed:
        lines.append("  --write는 늘어난 이름도 적는다 — 늘어난 것을 먼저 정한다.")
    return lines


def run(record_dir: Path, root: Path, write: bool) -> tuple[int, str]:
    """Count and compare (or write) the baseline."""
    registry = load_registry(root)
    current = unreached(registry, reached_commands(record_dir, registry))
    counts = ", ".join(f"{cls} {len(current[cls])}" for cls in CLASSES)
    baseline_path = root / BASELINE
    if write:
        baseline_path.write_text(render(current), encoding="utf-8")
        return EXIT_OK, f"e2e command baseline written: unreached {counts}"
    problems = compare(current, load_baseline(baseline_path), registry)
    if problems:
        return EXIT_DIFF, "e2e command map differs:\n" + "\n".join(problems)
    return EXIT_OK, f"e2e command map ok: unreached {counts}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check the commands no e2e scenario drives through a live daemon."
    )
    parser.add_argument("record_dir", type=Path, help="directory of e2e run records")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="repository root (default: the checkout containing this script)",
    )
    parser.add_argument("--write", action="store_true", help="rewrite the baseline")
    args = parser.parse_args(argv)
    try:
        code, message = run(args.record_dir, args.root, args.write)
    except Exception as exc:
        code = EXIT_ERROR
        message = f"e2e command map error: {type(exc).__name__}: {exc}"
    stream = sys.stdout if code == EXIT_OK else sys.stderr
    print(message, file=stream)
    return code


if __name__ == "__main__":
    sys.exit(main())
