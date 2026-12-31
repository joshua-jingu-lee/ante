#!/usr/bin/env python3
"""Git 파일 트리 기반 project-structure.md 생성/check.

Ante의 Agent용 프로젝트 구조 INDEX를 생성한다.
기존 generated 문서의 경로별 설명을 재사용해 curated 설명을 보존하고,
현재 Git 추적/비무시 파일 트리에 없는 stale path는 출력하지 않는다.
한 디렉터리의 자식은 디렉터리 먼저, 그다음 파일, 각각 이름순(대소문자 무시)으로
정렬하며, 기존 문서의 줄 순서는 읽지 않는다. `tests/` 절은 디렉터리까지만 싣는다.
스펙 낱말 수 증감 파일의 디렉터리는 싣지 않는다.
"""

from __future__ import annotations

import argparse
import difflib
import importlib.util
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TextIO

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = (
    PROJECT_ROOT / "docs" / "architecture" / "generated" / "project-structure.md"
)
KST = timezone(timedelta(hours=9))
COMMENT_COLUMN = 38


@dataclass(frozen=True)
class Section:
    title: str
    base_path: str
    root_label: str
    recursive: bool = True
    show_files: bool = True


@dataclass
class TreeNode:
    name: str
    path: str
    is_dir: bool
    children: dict[str, TreeNode] = field(default_factory=dict)


SECTIONS: tuple[Section, ...] = (
    Section("최상위 구조", "", "ante/", recursive=False),
    Section("src/ante/ — Python 백엔드", "src/ante", "src/ante/"),
    Section("tests/ — 테스트", "tests", "tests/", show_files=False),
    Section("deploy/ — 서비스 배포", "deploy", "deploy/"),
    Section("strategies/ — 전략 템플릿과 예제", "strategies", "strategies/"),
    Section("scripts/ — 설치·운영·문서 생성 스크립트", "scripts", "scripts/"),
    Section("docs/ — 설계 문서", "docs", "docs/"),
    Section("guide/ — 사용자·운용 가이드", "guide", "guide/"),
    Section("frontend/ — React 대시보드", "frontend/src", "frontend/src/"),
)

ROOT_ENTRIES: tuple[str, ...] = (
    "src/ante",
    "tests",
    "frontend",
    "guide",
    "docs",
    "deploy",
    "scripts",
    "strategies",
    "config",
    ".agent",
    ".claude",
    ".github",
    "Dockerfile",
    "docker-compose.yml",
    "AGENTS.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "README.md",
    "CLAUDE.md",
    "LICENSE",
    "SECURITY.md",
)

DEFAULT_DESCRIPTIONS: dict[str, str] = {
    ".agent": "에이전트 정의/명령/스킬",
    ".claude": "Claude Code 설정 + .agent 호환 링크",
    ".github": "GitHub 워크플로/이슈 템플릿/로컬 인증 파일",
    "AGENTS.md": "개발 Agent 마스터 가이드",
    "CHANGELOG.md": "변경 이력",
    "CLAUDE.md": "Claude Code 호환 가이드",
    "CONTRIBUTING.md": "외부 기여 계약",
    "Dockerfile": "프로덕션 Docker 이미지",
    "LICENSE": "라이선스",
    "README.md": "프로젝트 개요",
    "SECURITY.md": "보안 취약점 신고 정책",
    "config": "런타임 설정 예시와 의존성 스냅샷",
    "deploy": "서비스 배포 파일 (systemd, launchd)",
    "docker-compose.yml": "프로덕션 Docker Compose",
    "docs": "설계 문서",
    "docs/architecture/generated/bot-lifecycle.md": "봇 수명주기의 전이 모델 요약",
    "docs/architecture/generated/bot-outbound.md": "봇에서 나가는 것의 판정의 표",
    "docs/architecture/generated/cli-execution.md": "CLI 명령의 실행 분류 목록",
    "docs/architecture/generated/config-defaults.md": "정적 설정의 기본값 목록",
    "docs/architecture/generated/dataclass-fields.md": "dataclass의 필드의 표",
    "docs/architecture/generated/error-codes.md": "에러 코드와 예외 매핑 목록",
    "docs/architecture/generated/event-catalog.md": "이벤트와 필드와 만드는 곳",
    "docs/architecture/generated/ipc-commands.md": "IPC 명령과 요청 모델 목록",
    "frontend": "React 대시보드 (Vite + TypeScript)",
    "guide": "사용자·운용 가이드 문서",
    "scripts": "설치·운영·문서 생성 스크립트",
    "scripts/check_import_path.py": "현재 worktree import sanity check",
    "scripts/generate_bot_lifecycle.py": "봇 수명주기 문서 자동 생성",
    "scripts/generate_bot_outbound.py": "봇에서 나가는 것의 표 문서 자동 생성",
    "scripts/generate_cli_execution.py": "CLI 실행 분류 문서 자동 생성",
    "scripts/generate_config_defaults.py": "설정의 기본값 문서 자동 생성",
    "scripts/generate_dataclass_fields.py": "dataclass의 필드의 표 문서 자동 생성",
    "scripts/generate_db_schema.py": "DB 스키마 문서 자동 생성",
    "scripts/generate_error_codes.py": "에러 코드 문서 자동 생성",
    "scripts/generate_event_catalog.py": "이벤트 카탈로그 문서 자동 생성",
    "scripts/generate_ipc_commands.py": "IPC 명령 문서 자동 생성",
    "scripts/generate_project_structure.py": "프로젝트 구조 Agent INDEX 생성/check",
    "scripts/inspect_kis_overseas.py": "해외 통장의 점검의 절차와 읽고 보내는 명령",
    "scripts/kis_overseas_drafts.py": "해외 통장의 점검의 읽기에서 끌어낸 요지의 초안",
    "scripts/kis_overseas_proofs.py": "해외 통장의 점검의 판정과 기록의 꼴과 잠금",
    "scripts/probe_kis_overseas.py": "해외 주식의 실제 응답을 받는 읽기 전용 조회",
    "src/ante": "Python 백엔드 패키지",
    "src/ante/cli/commands/approval.py": (
        "ante approval approve/audit-types/cancel/cancel-invalid/info/list/"
        "reject/reopen/request/review"
    ),
    "src/ante/cli/commands/backtest.py": "ante backtest history/run",
    "src/ante/cli/commands/bot.py": (
        "ante bot create/info/list/positions/remove/signal-key/start/stop/status"
    ),
    "src/ante/cli/commands/broker.py": "ante broker balance/positions/reconcile/status",
    "src/ante/cli/commands/config.py": "ante config get/history/set",
    "src/ante/cli/commands/data.py": "ante data list/schema/storage/validate",
    "src/ante/cli/commands/notification.py": (
        "알림 CLI (public leaf 없음 — 텔레그램 이관)"
    ),
    "src/ante/cli/commands/report.py": (
        "ante report schema/submit/list/performance/view"
    ),
    "src/ante/cli/commands/rule.py": "ante rule info/list",
    "src/ante/cli/commands/strategy.py": (
        "ante strategy validate/submit/list/info/performance"
    ),
    "src/ante/cli/commands/system.py": "ante system clear-halt/halt/start/status/stop",
    "src/ante/cli/commands/trade.py": "ante trade info/list",
    "src/ante/cli/commands/treasury.py": (
        "ante treasury allocate/deallocate/snapshot/status"
    ),
    "src/ante/web/routes/notifications.py": (
        "알림 API (stub, 이력 조회 삭제·텔레그램 이관)"
    ),
    "strategies": "전략 템플릿과 예제",
    "tests": "단위·통합 테스트",
}


TREE_LINE_RE = re.compile(
    r"^(?P<prefix>[│ ]*)(?:├|└)── (?P<name>.*?)(?:\s+#\s*(?P<comment>.*))?$"
)
GENERATED_AT_RE = re.compile(r"^> 마지막 생성 시점: (?P<value>.+)$", re.MULTILINE)


def _load_script(name: str):
    path = PROJECT_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load script: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _assert_current_worktree_import_path() -> None:
    guard = _load_script("check_import_path")
    try:
        guard.check_import_path(PROJECT_ROOT)
    except guard.ImportPathCheckError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc


def _run_git_ls_files() -> list[str]:
    """Git이 추적하거나 무시하지 않는 파일 목록을 반환한다."""
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=PROJECT_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return sorted(line for line in result.stdout.splitlines() if line)


def spec_word_deltas_dir() -> str:
    """스펙 낱말 수 검사기가 읽는 증감 파일의 디렉터리를 반환한다."""
    return _load_script("check_spec_word_budget").DELTAS_DIR.as_posix()


def _section_base_from_title(title: str) -> str:
    if title == "최상위 구조":
        return ""
    return title.split(" — ", maxsplit=1)[0].rstrip("/")


def _parse_existing_doc(
    path: Path,
) -> tuple[dict[str, str], str | None]:
    """기존 generated 문서에서 경로별 설명을 읽는다."""
    if not path.exists():
        return {}, None

    text = path.read_text(encoding="utf-8")
    comments: dict[str, str] = {}
    generated_at = _extract_generated_at(text)

    current_base = ""
    in_fence = False
    stack: list[str] = []

    for line in text.splitlines():
        if line.startswith("## "):
            current_base = _section_base_from_title(line.removeprefix("## ").strip())
            continue

        if line == "```":
            in_fence = not in_fence
            stack = []
            continue

        if not in_fence:
            continue

        match = TREE_LINE_RE.match(line)
        if match is None:
            continue

        depth = len(match.group("prefix")) // 4
        raw_name = match.group("name").rstrip()
        name = raw_name.rstrip("/")
        is_dir = raw_name.endswith("/")
        stack = stack[:depth]

        parts = [part for part in (current_base, *stack, name) if part]
        rel_path = "/".join(parts)

        comment = match.group("comment")
        if comment:
            comments[rel_path] = comment.rstrip()

        if is_dir:
            stack.append(name)

    return comments, generated_at


def _extract_generated_at(text: str) -> str | None:
    match = GENERATED_AT_RE.search(text)
    if match is None:
        return None
    return match.group("value")


def _path_exists(path: str, files: list[str]) -> bool:
    prefix = f"{path}/"
    return path in files or any(file_path.startswith(prefix) for file_path in files)


def _build_tree(base_path: str, files: list[str]) -> TreeNode:
    root = TreeNode(
        name=base_path.rsplit("/", maxsplit=1)[-1],
        path=base_path,
        is_dir=True,
    )
    prefix = f"{base_path}/" if base_path else ""
    base_parts = [part for part in base_path.split("/") if part]

    for file_path in files:
        if prefix and not file_path.startswith(prefix):
            continue
        if not prefix and "/" not in file_path:
            continue

        relative = file_path.removeprefix(prefix)
        parts = [part for part in relative.split("/") if part]
        if not parts:
            continue

        node = root
        for index, part in enumerate(parts):
            rel_path = "/".join((*base_parts, *parts[: index + 1]))
            is_dir = index < len(parts) - 1
            child = node.children.get(part)
            if child is None:
                child = TreeNode(name=part, path=rel_path, is_dir=is_dir)
                node.children[part] = child
            elif is_dir:
                child.is_dir = True
            node = child

    return root


def _drop_files(node: TreeNode) -> None:
    """디렉터리 노드만 남긴다(연결 기호가 남은 자식 기준으로 계산되게)."""
    node.children = {
        name: child for name, child in node.children.items() if child.is_dir
    }
    for child in node.children.values():
        _drop_files(child)


def _sort_children(nodes: dict[str, TreeNode]) -> list[TreeNode]:
    return sorted(
        nodes.values(),
        key=lambda node: (
            0 if node.is_dir else 1,
            node.name.lower(),
        ),
    )


def _format_tree(
    root: TreeNode,
    comments: dict[str, str],
) -> list[str]:
    lines = [root.path + "/" if root.path else "ante/"]
    children = _sort_children(root.children)
    for index, child in enumerate(children):
        lines.extend(
            _format_node(
                child,
                prefix="",
                is_last=index == len(children) - 1,
                comments=comments,
            )
        )
    return lines


def _format_node(
    node: TreeNode,
    prefix: str,
    is_last: bool,
    comments: dict[str, str],
) -> list[str]:
    connector = "└── " if is_last else "├── "
    display_name = f"{node.name}/" if node.is_dir else node.name
    line = _append_comment(
        f"{prefix}{connector}{display_name}",
        _comment_for(node.path, comments),
    )
    lines = [line]

    if node.is_dir and node.children:
        child_prefix = prefix + ("    " if is_last else "│   ")
        children = _sort_children(node.children)
        for index, child in enumerate(children):
            lines.extend(
                _format_node(
                    child,
                    prefix=child_prefix,
                    is_last=index == len(children) - 1,
                    comments=comments,
                )
            )

    return lines


def _format_root_tree(
    files: list[str],
    comments: dict[str, str],
) -> list[str]:
    entries = [entry for entry in ROOT_ENTRIES if _path_exists(entry, files)]
    lines = ["ante/"]
    for index, entry in enumerate(entries):
        is_last = index == len(entries) - 1
        connector = "└── " if is_last else "├── "
        is_dir = any(file_path.startswith(f"{entry}/") for file_path in files)
        display_name = f"{entry}/" if is_dir else entry
        lines.append(
            _append_comment(
                f"{connector}{display_name}",
                _comment_for(entry, comments),
            )
        )
    return lines


def _comment_for(path: str, comments: dict[str, str]) -> str | None:
    return comments.get(path) or DEFAULT_DESCRIPTIONS.get(path)


def _append_comment(line: str, comment: str | None) -> str:
    if not comment:
        return line
    spacing = max(1, COMMENT_COLUMN - len(line))
    return f"{line}{' ' * spacing}# {comment}"


def _write_section(
    out: TextIO,
    section: Section,
    files: list[str],
    comments: dict[str, str],
) -> None:
    out.write(f"## {section.title}\n\n")
    out.write("```\n")

    if section.recursive:
        tree = _build_tree(section.base_path, files)
        if not section.show_files:
            _drop_files(tree)
        lines = _format_tree(tree, comments)
    else:
        lines = _format_root_tree(files, comments)

    out.write("\n".join(lines))
    out.write("\n```\n\n")


def _render_markdown(
    files: list[str],
    comments: dict[str, str],
    generated_at: str,
) -> str:
    from io import StringIO

    out = StringIO()
    out.write("# Ante 프로젝트 디렉토리 구조\n\n")
    out.write("> 역할: Agent용 프로젝트 구조 INDEX의 단일 SSOT입니다.\n")
    out.write(
        "> 생성 명령: "
        "`PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_project_structure.py`\n"
    )
    out.write(
        "> Check 명령: "
        "`PYTHONPATH=$PWD/src .venv/bin/python "
        "scripts/generate_project_structure.py --check`\n"
    )
    out.write(
        "> 생성 기준: 현재 Git 추적/비무시 파일 트리 "
        "(`git ls-files --cached --others --exclude-standard`)\n"
    )
    out.write(f"> 마지막 생성 시점: {generated_at}\n\n")

    for section in SECTIONS:
        if section.base_path and not _path_exists(section.base_path, files):
            continue
        _write_section(out, section, files, comments)

    return out.getvalue().rstrip() + "\n"


def generate(output_path: Path, *, generated_at: str | None = None) -> str:
    comments, _existing_generated_at = _parse_existing_doc(output_path)
    deltas = f"{spec_word_deltas_dir()}/"
    files = [path for path in _run_git_ls_files() if not path.startswith(deltas)]
    generated_at = generated_at or _today_kst()
    return _render_markdown(files, comments, generated_at)


def _today_kst() -> str:
    return datetime.now(tz=KST).strftime("%Y-%m-%d (KST)")


def _write_output(output_path: Path, content: str) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")


def _check_output(output_path: Path, content: str) -> int:
    current = output_path.read_text(encoding="utf-8") if output_path.exists() else ""
    if current == content:
        print(f"{output_path.relative_to(PROJECT_ROOT)} is up to date.")
        return 0

    rel_output = output_path.relative_to(PROJECT_ROOT)
    print(f"{rel_output} is stale.")
    print(
        "Run: "
        "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_project_structure.py"
    )
    print()
    _print_diff_summary(current, content, rel_output)
    return 1


def _print_diff_summary(current: str, expected: str, rel_output: Path) -> None:
    diff = list(
        difflib.unified_diff(
            current.splitlines(),
            expected.splitlines(),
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


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Git 파일 트리 기반 project-structure.md 생성/check",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="생성할 project-structure.md 경로",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="파일을 수정하지 않고 generated 문서가 최신인지 확인",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _assert_current_worktree_import_path()
    args = parse_args(argv or sys.argv[1:])
    output_path = args.output
    if not output_path.is_absolute():
        output_path = PROJECT_ROOT / output_path

    generated_at = _existing_or_today(output_path) if args.check else None
    content = generate(output_path, generated_at=generated_at)

    if args.check:
        return _check_output(output_path, content)

    _write_output(output_path, content)
    print(f"Generated {output_path.relative_to(PROJECT_ROOT)}")
    return 0


def _existing_or_today(output_path: Path) -> str:
    if output_path.exists():
        existing = _extract_generated_at(output_path.read_text(encoding="utf-8"))
        if existing:
            return existing
    return _today_kst()


if __name__ == "__main__":
    raise SystemExit(main())
