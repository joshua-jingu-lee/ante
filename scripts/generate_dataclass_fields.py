#!/usr/bin/env python3
"""dataclass의 필드의 표 문서 자동 생성/check.

``TARGETS``의 dataclass를 소스(``ast``)에서 읽어
docs/architecture/generated/dataclass-fields.md를 생성한다. 설명의 칸은 필드의
바로 다음 줄의 속성 독스트링이다(런타임 객체에 남지 않으므로 소스를 읽는다).
독스트링의 여러 줄은 앞뒤의 공백을 걷고 늘 공백 하나로 잇는다.

SSOT: ``TARGETS``의 dataclass 소스
-> docs/architecture/generated/dataclass-fields.md

사용법:
    python scripts/generate_dataclass_fields.py
    python scripts/generate_dataclass_fields.py --output <path>
    python scripts/generate_dataclass_fields.py --stdout
    python scripts/generate_dataclass_fields.py --check

    <path> 기본값: docs/architecture/generated/dataclass-fields.md

대상을 더하려면 ``TARGETS``에 ``(저장소 루트 기준 경로, 클래스 이름)``을 더한다.
"""

from __future__ import annotations

import argparse
import ast
import difflib
import importlib.util
import inspect
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = (
    PROJECT_ROOT / "docs" / "architecture" / "generated" / "dataclass-fields.md"
)
GENERATE_COMMAND = (
    "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_dataclass_fields.py"
)

TARGETS: tuple[tuple[str, str], ...] = (
    ("src/ante/gateway/stop_order.py", "StopOrder"),
    ("src/ante/backtest/result.py", "BacktestResult"),
    ("src/ante/backtest/config.py", "BacktestConfig"),
    ("src/ante/backtest/result.py", "BacktestTrade"),
    ("src/ante/report/models.py", "StrategyReport"),
    ("src/ante/trade/models.py", "PerformanceMetrics"),
    ("src/ante/trade/models.py", "TradeRecord"),
    ("src/ante/account/models.py", "Account"),
    ("src/ante/bot/config.py", "BotConfig"),
    ("src/ante/strategy/registry.py", "StrategyRecord"),
    ("src/ante/rule/base.py", "RuleContext"),
    ("src/ante/strategy/base.py", "Signal"),
    ("src/ante/strategy/base.py", "OrderAction"),
    ("src/ante/trade/models.py", "PositionSnapshot"),
    ("src/ante/treasury/models.py", "BotBudget"),
    ("src/ante/gateway/queue.py", "APIRequest"),
    ("src/ante/backtest/config.py", "DatasetInfo"),
    ("src/ante/rule/base.py", "RuleEvaluation"),
    ("src/ante/trade/models.py", "MonthlySummary"),
    ("src/ante/trade/models.py", "WeeklySummary"),
    ("src/ante/trade/models.py", "DailySummary"),
    ("src/ante/rule/base.py", "EvaluationResult"),
    ("src/ante/strategy/validator.py", "ValidationResult"),
)

NO_DEFAULT = "—"
_PSEUDO_FIELDS = frozenset({"ClassVar", "InitVar", "KW_ONLY"})


class UnsupportedValueError(ValueError):
    """생성기가 읽거나 표기하는 규칙을 모르는 소스."""


@dataclass(frozen=True)
class FieldRow:
    """표의 한 행(필드)."""

    name: str
    type: str
    default: str
    doc: str | None


@dataclass(frozen=True)
class ClassTable:
    """한 dataclass의 절."""

    name: str
    path: str
    line: int
    rows: tuple[FieldRow, ...]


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


# ── 소스 읽기 ────────────────────────────────────────────────────────────


def _segment(source: str, node: ast.AST, where: str) -> str:
    text = ast.get_source_segment(source, node)
    if text is None:
        raise UnsupportedValueError(f"{where}: cannot read source segment")
    if "\n" in text or "\r" in text or "`" in text:
        raise UnsupportedValueError(f"{where}: unsupported source text {text!r}")
    return text


def _has_future_annotations(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )


def _dotted_tail(node: ast.expr) -> str | None:
    """``x`` 또는 ``a.x``의 ``x``. 그 밖의 꼴은 ``None``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def is_dataclass_decorator(node: ast.expr) -> bool:
    """``@dataclass``·``@dataclasses.dataclass``(호출의 꼴 포함)인지."""
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Name):
        return target.id == "dataclass"
    return (
        isinstance(target, ast.Attribute)
        and target.attr == "dataclass"
        and isinstance(target.value, ast.Name)
        and target.value.id == "dataclasses"
    )


def _is_field_call(node: ast.expr) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "field"
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "field"
        and isinstance(func.value, ast.Name)
        and func.value.id == "dataclasses"
    )


def _type_text(source: str, annotation: ast.expr, where: str) -> str:
    if isinstance(annotation, ast.Constant):
        raise UnsupportedValueError(f"{where}: string annotation")
    head = annotation.value if isinstance(annotation, ast.Subscript) else annotation
    if _dotted_tail(head) in _PSEUDO_FIELDS:
        raise UnsupportedValueError(f"{where}: ClassVar, InitVar or KW_ONLY")
    return _segment(source, annotation, where)


def _factory_text(source: str, factory: ast.expr, where: str) -> str:
    if isinstance(factory, (ast.Name, ast.Attribute)):
        return _segment(source, factory, where) + "()"
    if isinstance(factory, ast.Lambda):
        args = factory.args
        if (
            args.posonlyargs
            or args.args
            or args.vararg
            or args.kwonlyargs
            or args.kwarg
        ):
            raise UnsupportedValueError(f"{where}: default_factory lambda with args")
        return _segment(source, factory.body, where)
    raise UnsupportedValueError(f"{where}: unsupported default_factory")


def _default_text(source: str, value: ast.expr | None, where: str) -> str:
    if value is None:
        return NO_DEFAULT
    if not _is_field_call(value):
        return _segment(source, value, where)
    assert isinstance(value, ast.Call)
    if value.args:
        raise UnsupportedValueError(f"{where}: positional argument to field()")
    keywords = {kw.arg: kw.value for kw in value.keywords}
    if None in keywords:
        raise UnsupportedValueError(f"{where}: ** argument to field()")
    if "default" in keywords:
        return _segment(source, keywords["default"], where)
    if "default_factory" in keywords:
        return _factory_text(source, keywords["default_factory"], where)
    init = keywords.get("init")
    if isinstance(init, ast.Constant) and init.value is False:
        raise UnsupportedValueError(f"{where}: init=False without a default")
    return NO_DEFAULT


def _doc_text(node: ast.stmt | None, where: str) -> str | None:
    if not isinstance(node, ast.Expr):
        return None
    value = node.value
    if isinstance(value, ast.JoinedStr) or (
        isinstance(value, ast.Constant) and isinstance(value.value, bytes)
    ):
        raise UnsupportedValueError(f"{where}: docstring is not a plain string")
    if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
        return None
    return fold_docstring(value.value, where)


def fold_docstring(raw: str, where: str) -> str:
    """독스트링을 한 칸의 글로 접고 표기의 규칙(빈 글, 백틱의 짝, ``<``)을 검사한다."""
    lines = inspect.cleandoc(raw).splitlines()
    text = " ".join(line.strip() for line in lines if line.strip())
    if not text:
        raise UnsupportedValueError(f"{where}: empty attribute docstring")
    if text.count("`") % 2:
        raise UnsupportedValueError(f"{where}: unbalanced backticks in docstring")
    if any("<" in prose for prose in text.split("`")[::2]):
        raise UnsupportedValueError(f"{where}: '<' outside code spans in docstring")
    return text


def read_field(
    source: str, stmt: ast.AnnAssign, following: ast.stmt | None, where: str
) -> FieldRow:
    """주석 있는 대입 한 문장과 그 바로 다음 문장(속성 독스트링)에서 한 행을 읽는다."""
    if not isinstance(stmt.target, ast.Name):
        raise UnsupportedValueError(f"{where}: unsupported annotated target")
    field_where = f"{where}.{stmt.target.id}"
    return FieldRow(
        name=stmt.target.id,
        type=_type_text(source, stmt.annotation, field_where),
        default=_default_text(source, stmt.value, field_where),
        doc=_doc_text(following, field_where),
    )


def _find_class(tree: ast.Module, class_name: str, path: str) -> ast.ClassDef:
    found = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == class_name
    ]
    if len(found) != 1:
        raise UnsupportedValueError(
            f"{path}: expected one top-level class {class_name!r}, found {len(found)}"
        )
    return found[0]


def read_class(source: str, path: str, class_name: str) -> ClassTable:
    """소스에서 한 dataclass의 필드를 소스의 순서로 읽는다."""
    where = f"{path}:{class_name}"
    tree = ast.parse(source)
    if not _has_future_annotations(tree):
        raise UnsupportedValueError(
            f"{path}: module lacks 'from __future__ import annotations'"
        )
    cls = _find_class(tree, class_name, path)
    if not any(is_dataclass_decorator(d) for d in cls.decorator_list):
        raise UnsupportedValueError(f"{where}: not decorated with @dataclass")
    if cls.bases or cls.keywords:
        raise UnsupportedValueError(f"{where}: base classes are not supported")
    rows: list[FieldRow] = []
    body = cls.body
    for index, stmt in enumerate(body):
        if not isinstance(stmt, ast.AnnAssign):
            continue
        following = body[index + 1] if index + 1 < len(body) else None
        rows.append(read_field(source, stmt, following, where))
    return ClassTable(name=class_name, path=path, line=cls.lineno, rows=tuple(rows))


def collect(targets: Sequence[tuple[str, str]] | None = None) -> list[ClassTable]:
    """대상(기본 ``TARGETS``)을 저장소에서 읽는다."""
    chosen = TARGETS if targets is None else targets
    tables = []
    for path, class_name in chosen:
        source = (PROJECT_ROOT / path).read_text(encoding="utf-8")
        tables.append(read_class(source, path, class_name))
    return tables


# ── Markdown 생성 ────────────────────────────────────────────────────────


def _code(text: str) -> str:
    return "`" + text.replace("|", "\\|") + "`"


def render_row(row: FieldRow) -> str:
    """표의 한 행(필드, 타입, 기본값, 설명)의 Markdown."""
    default = NO_DEFAULT if row.default == NO_DEFAULT else _code(row.default)
    doc = "" if row.doc is None else row.doc.replace("|", "\\|")
    return f"| {_code(row.name)} | {_code(row.type)} | {default} | {doc} |"


def render(tables: Sequence[ClassTable]) -> str:
    """절을 (경로, 정의 줄)의 순서로 둔 문서 전체를 만든다."""
    names = [table.name for table in tables]
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if duplicated:
        raise UnsupportedValueError(f"duplicate class names: {duplicated}")
    lines = [
        "# Ante Dataclass Fields",
        "",
        "대상 dataclass의 필드를 소스에서 읽어 정리한 문서입니다.",
        "",
        "> 이 문서는 `scripts/generate_dataclass_fields.py`로 자동 생성됩니다. "
        "직접 편집하지 말고 dataclass의 필드나 필드 바로 다음 줄의 속성 독스트링을 "
        "수정한 뒤 재생성하세요.",
        "",
        f"> 생성 명령: `{GENERATE_COMMAND}`",
        f"> Check 명령: `{GENERATE_COMMAND} --check`",
        "",
        "필드는 소스의 순서다. 타입과 기본값은 소스의 표기 그대로다. "
        f"기본값이 {NO_DEFAULT}인 필드는 만들 때 넘겨야 한다. "
        "`default_factory`는 이름이면 호출의 꼴로, 인자 없는 lambda이면 그 몸통으로 "
        "적고, 어느 쪽이든 만들 때마다 새로 계산된다. "
        "설명은 필드 바로 다음 줄의 속성 독스트링이고, 없으면 칸이 빈다.",
    ]
    for table in sorted(tables, key=lambda t: (t.path, t.line)):
        lines += [
            "",
            f"## {table.name}",
            "",
            f"> 소스: `{table.path}`",
            "",
            "| 필드 | 타입 | 기본값 | 설명 |",
            "|---|---|---|---|",
        ]
        lines += [render_row(row) for row in table.rows]
    return "\n".join(lines) + "\n"


def render_dataclass_fields() -> str:
    """``TARGETS``로 문서를 만든다."""
    return render(collect())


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
        description="dataclass의 필드의 표 문서 자동 생성/check",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=(
            "출력 파일 경로. 상대 경로는 저장소 루트 기준으로 해석한다 "
            "(기본: docs/architecture/generated/dataclass-fields.md)"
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
        content = render_dataclass_fields()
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
