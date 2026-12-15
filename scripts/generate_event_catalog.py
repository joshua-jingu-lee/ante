#!/usr/bin/env python3
"""이벤트 카탈로그 문서 자동 생성/check.

``src/ante/eventbus/events.py``의 이벤트를 소스(``ast``)에서 읽고, ``src/ante``에서
이벤트를 호출해 만드는 모듈을 찾아 docs/architecture/generated/event-catalog.md를
생성한다. 대상은 최상위 클래스 가운데 기반이 ``Event`` 하나인 것 전부다(목록 없음).
필드의 칸은 ``scripts/generate_dataclass_fields.py``의 읽기와 표기를 그대로 쓴다.

SSOT: src/ante/eventbus/events.py, src/ante의 호출
-> docs/architecture/generated/event-catalog.md

사용법:
    python scripts/generate_event_catalog.py
    python scripts/generate_event_catalog.py --output <path>
    python scripts/generate_event_catalog.py --stdout
    python scripts/generate_event_catalog.py --check

    <path> 기본값: docs/architecture/generated/event-catalog.md
"""

from __future__ import annotations

import argparse
import ast
import difflib
import importlib.util
import inspect
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = (
    PROJECT_ROOT / "docs" / "architecture" / "generated" / "event-catalog.md"
)
GENERATE_COMMAND = (
    "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_event_catalog.py"
)
EVENTS_PATH = "src/ante/eventbus/events.py"
EVENTS_MODULE = "ante.eventbus.events"
SRC_PACKAGE = "src/ante"
BASE_NAME = "Event"
NO_MAKER = "없음"


def _load_fields_module() -> ModuleType:
    name = "generate_dataclass_fields"
    loaded = sys.modules.get(name)
    if loaded is not None:
        return loaded
    path = PROJECT_ROOT / "scripts" / "generate_dataclass_fields.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load field reader: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_fields = _load_fields_module()
UnsupportedValueError = _fields.UnsupportedValueError
FieldRow = _fields.FieldRow


@dataclass(frozen=True)
class EventEntry:
    """카탈로그의 이벤트 하나."""

    name: str
    summary: str
    rows: tuple[FieldRow, ...]


@dataclass(frozen=True)
class Catalog:
    """기반의 필드와 이벤트(소스의 순서)."""

    base_rows: tuple[FieldRow, ...]
    events: tuple[EventEntry, ...]


def _assert_current_worktree_import_path() -> None:
    _fields._assert_current_worktree_import_path()


# ── events.py 읽기 ───────────────────────────────────────────────────────


def _is_classvar(annotation: ast.expr) -> bool:
    head = annotation.value if isinstance(annotation, ast.Subscript) else annotation
    if isinstance(head, ast.Name):
        return head.id == "ClassVar"
    return isinstance(head, ast.Attribute) and head.attr == "ClassVar"


def _rows(source: str, cls: ast.ClassDef, where: str) -> tuple[FieldRow, ...]:
    rows = []
    for index, stmt in enumerate(cls.body):
        if not isinstance(stmt, ast.AnnAssign) or _is_classvar(stmt.annotation):
            continue
        following = cls.body[index + 1] if index + 1 < len(cls.body) else None
        rows.append(_fields.read_field(source, stmt, following, where))
    return tuple(rows)


def _summary(cls: ast.ClassDef, where: str) -> str:
    raw = ast.get_docstring(cls, clean=False)
    if raw is None:
        raise UnsupportedValueError(f"{where}: missing class docstring")
    first = inspect.cleandoc(raw).split("\n\n", 1)[0]
    return str(_fields.fold_docstring(first, where))


def _check_dataclass(cls: ast.ClassDef, where: str) -> None:
    if not any(_fields.is_dataclass_decorator(d) for d in cls.decorator_list):
        raise UnsupportedValueError(f"{where}: not decorated with @dataclass")


def read_catalog(source: str, path: str) -> Catalog:
    """소스에서 기반 ``Event``의 필드와 이벤트를 소스의 순서로 읽는다."""
    tree = ast.parse(source)
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    names = [cls.name for cls in classes]
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if duplicated:
        raise UnsupportedValueError(f"{path}: duplicate class names: {duplicated}")
    bases = [cls for cls in classes if cls.name == BASE_NAME]
    if len(bases) != 1:
        raise UnsupportedValueError(f"{path}: expected one class {BASE_NAME!r}")
    base = bases[0]
    base_where = f"{path}:{BASE_NAME}"
    if base.bases or base.keywords:
        raise UnsupportedValueError(f"{base_where}: base classes are not supported")
    _check_dataclass(base, base_where)
    events = []
    for cls in classes:
        if cls is base:
            continue
        where = f"{path}:{cls.name}"
        only_event = (
            len(cls.bases) == 1
            and isinstance(cls.bases[0], ast.Name)
            and cls.bases[0].id == BASE_NAME
        )
        if not only_event or cls.keywords:
            raise UnsupportedValueError(f"{where}: base must be exactly {BASE_NAME}")
        _check_dataclass(cls, where)
        events.append(
            EventEntry(
                name=cls.name,
                summary=_summary(cls, where),
                rows=_rows(source, cls, where),
            )
        )
    return Catalog(base_rows=_rows(source, base, base_where), events=tuple(events))


# ── 만드는 곳 ────────────────────────────────────────────────────────────


def _module_name(path: str) -> str:
    return ".".join(Path(path).with_suffix("").parts[1:])


def _resolve(node: ast.ImportFrom, module: str) -> str:
    if node.level == 0:
        return node.module or ""
    package = module.split(".")[: -node.level]
    return ".".join([*package, *([node.module] if node.module else [])])


def _dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        head = _dotted(node.value)
        return None if head is None else f"{head}.{node.attr}"
    return None


def constructed_events(source: str, path: str, names: Iterable[str]) -> set[str]:
    """한 모듈이 호출해 만드는 이벤트의 이름(모듈 수준·함수 안의 import 모두)."""
    events = frozenset(names)
    module = _module_name(path)
    tree = ast.parse(source)
    direct: dict[str, str] = {}
    module_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            origin = _resolve(node, module)
            for alias in node.names:
                local = alias.asname or alias.name
                if origin == EVENTS_MODULE and alias.name in events:
                    direct[local] = alias.name
                elif f"{origin}.{alias.name}" == EVENTS_MODULE:
                    module_aliases.add(local)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == EVENTS_MODULE:
                    module_aliases.add(alias.asname or alias.name)
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in direct:
            found.add(direct[func.id])
        elif (
            isinstance(func, ast.Attribute)
            and func.attr in events
            and _dotted(func.value) in module_aliases
        ):
            found.add(func.attr)
    return found


def scan_makers(
    sources: Mapping[str, str], names: Iterable[str]
) -> dict[str, tuple[str, ...]]:
    """이벤트마다 그것을 호출해 만드는 모듈(정렬, ``events.py`` 제외)."""
    events = frozenset(names)
    makers: dict[str, set[str]] = {name: set() for name in events}
    for path in sorted(sources):
        if path == EVENTS_PATH:
            continue
        for name in constructed_events(sources[path], path, events):
            makers[name].add(_module_name(path))
    return {name: tuple(sorted(modules)) for name, modules in makers.items()}


def read_sources() -> dict[str, str]:
    """``src/ante``의 모든 모듈의 소스(저장소 루트 기준 경로)."""
    root = PROJECT_ROOT / SRC_PACKAGE
    return {
        path.relative_to(PROJECT_ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*.py"))
    }


def collect_catalog() -> Catalog:
    """저장소의 ``events.py``를 읽는다."""
    source = (PROJECT_ROOT / EVENTS_PATH).read_text(encoding="utf-8")
    return read_catalog(source, EVENTS_PATH)


# ── Markdown 생성 ────────────────────────────────────────────────────────

_TABLE_HEAD = ["| 필드 | 타입 | 기본값 | 설명 |", "|---|---|---|---|"]


def _makers_text(modules: tuple[str, ...]) -> str:
    if not modules:
        return NO_MAKER
    return ", ".join(f"`{module}`" for module in modules)


def render(catalog: Catalog, makers: Mapping[str, tuple[str, ...]]) -> str:
    """문서 전체를 만든다. ``makers``는 이벤트마다 있어야 한다."""
    missing = sorted(e.name for e in catalog.events if e.name not in makers)
    if missing:
        raise UnsupportedValueError(f"makers missing for events: {missing}")
    lines = [
        "# Ante Event Catalog",
        "",
        f"`{EVENTS_PATH}`의 이벤트를 소스에서 읽어 정리한 문서입니다.",
        "",
        "> 이 문서는 `scripts/generate_event_catalog.py`로 자동 생성됩니다. "
        "직접 편집하지 말고 이벤트의 클래스 독스트링이나 필드 바로 다음 줄의 속성 "
        "독스트링을 수정한 뒤 재생성하세요.",
        "",
        f"> 생성 명령: `{GENERATE_COMMAND}`",
        f"> Check 명령: `{GENERATE_COMMAND} --check`",
        "",
        f"대상은 `events.py`의 최상위 클래스 가운데 기반이 `{BASE_NAME}` 하나인 것 "
        "전부이고, 소스의 순서로 둔다. 뜻은 클래스 독스트링의 첫 단락이다. "
        f"만드는 곳은 `{SRC_PACKAGE}`에서 그 이벤트를 호출해 만드는 모듈이고"
        "(`events.py` 제외), 만든다고 발행하는 것은 아니다. "
        "필드의 표는 `ClassVar`를 빼고 소스의 순서로 적으며, "
        "타입과 기본값은 소스의 표기 그대로다. "
        "`default_factory`는 이름이면 호출의 꼴로, 인자 없는 lambda이면 그 몸통으로 "
        "적고, 어느 쪽이든 만들 때마다 새로 계산된다. "
        "설명은 필드 바로 다음 줄의 속성 독스트링이고, 없으면 칸이 빈다.",
        "",
        "## 모든 이벤트의 공통 필드",
        "",
        f"기반 `{BASE_NAME}`의 필드이고, 아래 이벤트마다 되풀이하지 않는다.",
        "",
        *_TABLE_HEAD,
        *(_fields.render_row(row) for row in catalog.base_rows),
    ]
    for entry in catalog.events:
        lines += [
            "",
            f"## {entry.name}",
            "",
            entry.summary.replace("|", "\\|"),
            "",
            f"- 만드는 곳: {_makers_text(makers[entry.name])}",
            "",
            *_TABLE_HEAD,
            *(_fields.render_row(row) for row in entry.rows),
        ]
    return "\n".join(lines) + "\n"


def render_event_catalog() -> str:
    """저장소의 소스로 문서를 만든다."""
    catalog = collect_catalog()
    makers = scan_makers(read_sources(), [entry.name for entry in catalog.events])
    return render(catalog, makers)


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
    parser = argparse.ArgumentParser(description="이벤트 카탈로그 문서 자동 생성/check")
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=(
            "출력 파일 경로. 상대 경로는 저장소 루트 기준으로 해석한다 "
            "(기본: docs/architecture/generated/event-catalog.md)"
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

    try:
        content = render_event_catalog()
    except UnsupportedValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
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
