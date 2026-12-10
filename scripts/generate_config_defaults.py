#!/usr/bin/env python3
"""정적 설정의 기본값 문서 자동 생성/check.

``src/ante/config/defaults.py``의 ``DEFAULTS``에서
docs/architecture/generated/config-defaults.md를 생성한다.

SSOT: ``src/ante/config/defaults.py``
-> docs/architecture/generated/config-defaults.md

사용법:
    python scripts/generate_config_defaults.py
    python scripts/generate_config_defaults.py --output <path>
    python scripts/generate_config_defaults.py --stdout
    python scripts/generate_config_defaults.py --check

    <path> 기본값: docs/architecture/generated/config-defaults.md
"""

from __future__ import annotations

import argparse
import difflib
import importlib.util
import json
import math
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = (
    PROJECT_ROOT / "docs" / "architecture" / "generated" / "config-defaults.md"
)
GENERATE_COMMAND = (
    "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_config_defaults.py"
)
_CODE_MARKS = ("`", "|", "\n", "\r")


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


def _code(text: str) -> str:
    """코드 칸(백틱으로 감싼다). 칸을 깨는 문자는 실패한다."""
    if not text or any(mark in text for mark in _CODE_MARKS):
        raise UnsupportedValueError(f"unsupported code-cell text: {text!r}")
    return f"`{text}`"


def value_text(value: object) -> str:
    """기본값의 표기. 문자열은 JSON 따옴표, 정수·유한 실수는 ``repr``."""
    if type(value) is str:
        if any(mark in value for mark in _CODE_MARKS):
            raise UnsupportedValueError(f"unsupported default: {value!r}")
        return json.dumps(value, ensure_ascii=False)
    if type(value) is int:
        return repr(value)
    if type(value) is float and math.isfinite(value):
        return repr(value)
    raise UnsupportedValueError(f"unsupported default: {value!r}")


# ── Markdown 생성 ────────────────────────────────────────────────────────


def render(defaults: Mapping[str, object]) -> str:
    """기본값 dict에서 문서 전체를 만든다(입력 순서에 의존하지 않는다)."""
    lines = [
        "# Ante Config Defaults",
        "",
        "정적 설정의 기본값(`src/ante/config/defaults.py`의 `DEFAULTS`)을 정리한 "
        "문서입니다.",
        "",
        "> 이 문서는 `scripts/generate_config_defaults.py`로 자동 생성됩니다. "
        "직접 편집하지 말고 `DEFAULTS`를 수정한 뒤 재생성하세요.",
        "",
        f"> 생성 명령: `{GENERATE_COMMAND}`",
        f"> Check 명령: `{GENERATE_COMMAND} --check`",
        "",
        "`DEFAULTS`는 `Config.get`이 `system.toml`에 없는 키에 돌려주는 값이자, "
        "서버 기동 때 동적 설정 DB에 시드하는 값이며, `config list`의 정적 목록이다. "
        "이 표는 키를 읽는 코드가 있는지는 말하지 않는다.",
        "",
        "## 기본값",
        "",
        "| 키 | 기본값 |",
        "|---|---|",
    ]
    for key in sorted(defaults):
        cells = [_code(key), _code(value_text(defaults[key]))]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def render_config_defaults() -> str:
    """실제 ``DEFAULTS``로 문서를 만든다."""
    from ante.config.defaults import DEFAULTS

    return render(DEFAULTS)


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
        description="정적 설정의 기본값 문서 자동 생성/check",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=(
            "출력 파일 경로. 상대 경로는 저장소 루트 기준으로 해석한다 "
            "(기본: docs/architecture/generated/config-defaults.md)"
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

    content = render_config_defaults()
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
