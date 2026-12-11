#!/usr/bin/env python3
"""CLI 계약 레지스트리 기반 실행 분류 문서 자동 생성/check.

``src/ante/contracts/cli_registry.py``의 ``all_contracts()``에서
docs/architecture/generated/cli-execution.md를 생성한다.

SSOT: ``src/ante/contracts/cli_registry.py``
-> docs/architecture/generated/cli-execution.md

사용법:
    python scripts/generate_cli_execution.py
    python scripts/generate_cli_execution.py --output <path>
    python scripts/generate_cli_execution.py --stdout
    python scripts/generate_cli_execution.py --check

    <path> 기본값: docs/architecture/generated/cli-execution.md
"""

from __future__ import annotations

import argparse
import difflib
import importlib.util
import sys
import typing
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = (
    PROJECT_ROOT / "docs" / "architecture" / "generated" / "cli-execution.md"
)
GENERATE_COMMAND = (
    "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_cli_execution.py"
)
_CODE_MARKS = ("`", "|", "\n", "\r")
_NO_IPC = "—"


class UnsupportedValueError(ValueError):
    """생성기가 표기 규칙을 모르는 값."""


def _load_import_guard() -> Any:
    guard_path = PROJECT_ROOT / "scripts" / "check_import_path.py"
    spec = importlib.util.spec_from_file_location("check_import_path", guard_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load import guard: {guard_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _assert_current_worktree_import_path() -> None:
    guard = _load_import_guard()
    try:
        guard.check_import_path(PROJECT_ROOT)
    except guard.ImportPathCheckError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc


# ── 칸 표기 ──────────────────────────────────────────────────────────────


def _plain(text: str) -> str:
    """코드 칸에 넣을 글자. 칸을 깨는 문자나 빈 글자는 실패한다."""
    if not isinstance(text, str) or not text:
        raise UnsupportedValueError(f"unsupported code-cell text: {text!r}")
    if any(mark in text for mark in _CODE_MARKS):
        raise UnsupportedValueError(f"unsupported code-cell text: {text!r}")
    return text


def _path_text(path: tuple[str, ...]) -> str:
    """명령 경로의 표기(``ante`` 접두와 조각을 공백으로 잇는다)."""
    if not path:
        raise UnsupportedValueError(f"unsupported command path: {path!r}")
    return "ante " + " ".join(_plain(segment) for segment in path)


def _execution_classes() -> tuple[str, ...]:
    from ante.contracts.cli_registry import ExecutionClass

    return typing.get_args(ExecutionClass)


# ── Markdown 생성 ────────────────────────────────────────────────────────


def render(contracts: Iterable[Any]) -> str:
    """계약들에서 문서 전체를 만든다(입력 순서에 의존하지 않는다)."""
    classes = _execution_classes()
    rows: dict[tuple[str, ...], list[str]] = {}
    for contract in contracts:
        path = tuple(contract.path)
        if path in rows:
            raise UnsupportedValueError(f"duplicate command path: {path!r}")
        if contract.execution not in classes:
            raise UnsupportedValueError(
                f"unsupported execution class: {contract.execution!r}"
            )
        ipc = contract.ipc_command
        ipc_cell = _NO_IPC if ipc is None else f"`{_plain(ipc)}`"
        rows[path] = [f"`{_path_text(path)}`", f"`{contract.execution}`", ipc_cell]
    counts = Counter(row[1].strip("`") for row in rows.values())
    summary = " / ".join(f"`{value}` **{counts.get(value, 0)}**" for value in classes)
    lines = [
        "# Ante CLI Execution",
        "",
        "CLI 계약 레지스트리(`src/ante/contracts/cli_registry.py`)에 등록된 명령의 "
        "실행 분류와 IPC 명령을 정리한 문서입니다.",
        "",
        "> 이 문서는 `scripts/generate_cli_execution.py`로 자동 생성됩니다. "
        "직접 편집하지 말고 CLI 계약을 수정한 뒤 재생성하세요.",
        "",
        f"> 생성 명령: `{GENERATE_COMMAND}`",
        f"> Check 명령: `{GENERATE_COMMAND} --check`",
        "",
        f"- 명령: **{len(rows)}**개 ({summary})",
        "",
        "실행 분류의 뜻은 [cli/03-commands.md](../../specs/cli/03-commands.md)에, "
        "IPC 명령의 대상 서비스는 [IPC 명령](ipc-commands.md)에 있습니다. "
        "CLI 계약 레지스트리에 없는 명령은 이 표에 없습니다.",
        "",
        "## 명령",
        "",
        "| 명령 | 실행 분류 | IPC 명령 |",
        "|---|---|---|",
    ]
    for path in sorted(rows):
        lines.append("| " + " | ".join(rows[path]) + " |")
    return "\n".join(lines) + "\n"


def render_cli_execution() -> str:
    """실제 CLI 계약 레지스트리로 문서를 만든다."""
    from ante.contracts.cli_registry import all_contracts

    return render(all_contracts())


# ── check ────────────────────────────────────────────────────────────────


def _display_path(output_path: Path) -> Path:
    try:
        return output_path.relative_to(PROJECT_ROOT)
    except ValueError:
        return output_path


def _check_output(output_path: Path, content: str) -> int:
    current = output_path.read_text(encoding="utf-8") if output_path.exists() else ""
    rel_output = _display_path(output_path)
    if current == content:
        print(f"{rel_output} is up to date.")
        return 0
    print(f"{rel_output} is stale.")
    print(f"Run: {GENERATE_COMMAND}")
    print()
    diff = list(
        difflib.unified_diff(
            current.splitlines(),
            content.splitlines(),
            fromfile=f"a/{rel_output}",
            tofile=f"b/{rel_output}",
            lineterm="",
        )
    )
    max_lines = 120
    for line in diff[:max_lines]:
        print(line)
    if len(diff) > max_lines:
        print(f"... diff truncated ({len(diff) - max_lines} more lines)")
    return 1


def main(argv: list[str] | None = None) -> int:
    """스크립트 진입점."""
    parser = argparse.ArgumentParser(
        description="CLI 실행 분류 문서 자동 생성/check",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=(
            "출력 파일 경로. 상대 경로는 저장소 루트 기준으로 해석한다 "
            "(기본: docs/architecture/generated/cli-execution.md)"
        ),
    )
    parser.add_argument(
        "--stdout",
        action="store_true",
        help="파일 대신 stdout으로 출력",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="파일을 수정하지 않고 generated 문서가 최신인지 확인",
    )
    args = parser.parse_args(argv)
    _assert_current_worktree_import_path()

    output_path = args.output
    if not output_path.is_absolute():
        output_path = PROJECT_ROOT / output_path

    if args.stdout and args.check:
        parser.error("--stdout and --check cannot be used together")

    content = render_cli_execution()
    if args.stdout:
        sys.stdout.write(content)
        return 0
    if args.check:
        return _check_output(output_path, content)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")
    print(f"Generated {_display_path(output_path)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
