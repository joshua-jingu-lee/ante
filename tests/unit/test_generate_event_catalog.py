"""``scripts/generate_event_catalog.py``의 읽기·스캔·표기·거부·``--check`` 테스트.

읽기와 표기와 「만드는 곳」의 규칙은 가짜 소스로 잠그고, 실제 카탈로그가
런타임의 ``Event`` 하위 클래스와 필드와 독립된 AST 스캔과 같은지를 함께 본다.
"""

from __future__ import annotations

import ast
import dataclasses
import importlib.util
import inspect
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from ante.eventbus import events as runtime_events

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _ROOT / "scripts" / "generate_event_catalog.py"
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"
_CHECK_COMMAND = "python scripts/generate_event_catalog.py --check"
_COMMAND = "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_event_catalog.py"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def gen() -> ModuleType:
    return _load("generate_event_catalog", _SCRIPT_PATH)


_HEAD = (
    "from dataclasses import dataclass, field\n"
    "from typing import ClassVar\n"
    "from uuid import UUID, uuid4\n"
)

_BASE = '''

@dataclass(frozen=True)
class Event:
    """기반."""

    _marker: ClassVar[bool] = False

    event_id: UUID = field(default_factory=uuid4)
    """식별자."""
'''

_SOURCE = (
    _HEAD
    + _BASE
    + '''

@dataclass(frozen=True)
class SampleEvent(Event):
    """견본의 뜻은
    첫 단락이다 | 세로줄.

    둘째 단락은 카탈로그에 들어가지 않는다.
    """

    _requires: ClassVar[bool] = True

    zeta: str = ""
    """소스에서 첫째."""
    count: int = 0
    items: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class OtherEvent(Event):
    """다른 견본."""

    reason: str = ""
'''
)

_MAKERS = {"SampleEvent": ("ante.a", "ante.b"), "OtherEvent": ()}

_EXPECTED_HEADER = (
    "# Ante Event Catalog\n"
    "\n"
    "`src/ante/eventbus/events.py`의 이벤트를 소스에서 읽어 정리한 문서입니다.\n"
    "\n"
    "> 이 문서는 `scripts/generate_event_catalog.py`로 자동 생성됩니다. "
    "직접 편집하지 말고 이벤트의 클래스 독스트링이나 필드 바로 다음 줄의 속성 "
    "독스트링을 수정한 뒤 재생성하세요.\n"
    "\n"
    f"> 생성 명령: `{_COMMAND}`\n"
    f"> Check 명령: `{_COMMAND} --check`\n"
    "\n"
    "대상은 `events.py`의 최상위 클래스 가운데 기반이 `Event` 하나인 것 전부이고, "
    "소스의 순서로 둔다. 뜻은 클래스 독스트링의 첫 단락이다. "
    "만드는 곳은 `src/ante`에서 그 이벤트를 호출해 만드는 모듈이고(`events.py` 제외), "
    "만든다고 발행하는 것은 아니다. "
    "필드의 표는 `ClassVar`를 빼고 소스의 순서로 적으며, "
    "타입과 기본값은 소스의 표기 그대로다. "
    "`default_factory`는 이름이면 호출의 꼴로, 인자 없는 lambda이면 그 몸통으로 "
    "적고, 어느 쪽이든 만들 때마다 새로 계산된다. "
    "설명은 필드 바로 다음 줄의 속성 독스트링이고, 없으면 칸이 빈다.\n"
    "\n"
    "## 모든 이벤트의 공통 필드\n"
    "\n"
    "기반 `Event`의 필드이고, 아래 이벤트마다 되풀이하지 않는다.\n"
    "\n"
    "| 필드 | 타입 | 기본값 | 설명 |\n"
    "|---|---|---|---|\n"
    "| `event_id` | `UUID` | `uuid4()` | 식별자. |\n"
)

_EXPECTED_BODY = (
    "\n## SampleEvent\n"
    "\n"
    "견본의 뜻은 첫 단락이다 \\| 세로줄.\n"
    "\n"
    "- 만드는 곳: `ante.a`, `ante.b`\n"
    "\n"
    "| 필드 | 타입 | 기본값 | 설명 |\n"
    "|---|---|---|---|\n"
    '| `zeta` | `str` | `""` | 소스에서 첫째. |\n'
    "| `count` | `int` | `0` |  |\n"
    "| `items` | `list[str]` | `list()` |  |\n"
    "\n## OtherEvent\n"
    "\n"
    "다른 견본.\n"
    "\n"
    "- 만드는 곳: 없음\n"
    "\n"
    "| 필드 | 타입 | 기본값 | 설명 |\n"
    "|---|---|---|---|\n"
    '| `reason` | `str` | `""` |  |\n'
)


# ── 읽기와 표기 ──────────────────────────────────────────────────────────


def test_reads_events_in_source_order(gen: ModuleType) -> None:
    catalog = gen.read_catalog(_SOURCE, "src/sample.py")
    assert [row.name for row in catalog.base_rows] == ["event_id"]
    assert [entry.name for entry in catalog.events] == ["SampleEvent", "OtherEvent"]
    first = catalog.events[0]
    assert [row.name for row in first.rows] == ["zeta", "count", "items"]
    assert first.summary == "견본의 뜻은 첫 단락이다 | 세로줄."


def test_render_bytes_are_fixed(gen: ModuleType) -> None:
    catalog = gen.read_catalog(_SOURCE, "src/sample.py")
    assert gen.render(catalog, _MAKERS) == _EXPECTED_HEADER + _EXPECTED_BODY


def test_render_requires_makers_for_every_event(gen: ModuleType) -> None:
    catalog = gen.read_catalog(_SOURCE, "src/sample.py")
    with pytest.raises(gen.UnsupportedValueError):
        gen.render(catalog, {"SampleEvent": ()})


_CLASS_ERRORS = {
    "other_base": '@dataclass\nclass X(Other):\n    """뜻."""\n',
    "two_bases": '@dataclass\nclass X(Event, Other):\n    """뜻."""\n',
    "attr_base": '@dataclass\nclass X(mod.Event):\n    """뜻."""\n',
    "metaclass": '@dataclass\nclass X(Event, metaclass=M):\n    """뜻."""\n',
    "no_base": '@dataclass\nclass X:\n    """뜻."""\n',
    "not_dataclass": 'class X(Event):\n    """뜻."""\n',
    "no_docstring": "@dataclass\nclass X(Event):\n    x: int = 0\n",
    "initvar": (
        '@dataclass\nclass X(Event):\n    """뜻."""\n\n    x: InitVar[int] = 0\n'
    ),
    "kw_only": (
        '@dataclass\nclass X(Event):\n    """뜻."""\n\n    _: KW_ONLY\n    x: int = 0\n'
    ),
    "string_annotation": (
        '@dataclass\nclass X(Event):\n    """뜻."""\n\n    x: "int" = 0\n'
    ),
    "angle_bracket": '@dataclass\nclass X(Event):\n    """값은 <b>굵다</b>."""\n',
    "duplicate": ('@dataclass\nclass SampleEvent(Event):\n    """같은 이름."""\n'),
}


@pytest.mark.parametrize("case", sorted(_CLASS_ERRORS))
def test_class_errors(gen: ModuleType, case: str) -> None:
    source = (
        "from dataclasses import InitVar, KW_ONLY\n"
        + _SOURCE
        + "\n\n"
        + _CLASS_ERRORS[case]
    )
    with pytest.raises(gen.UnsupportedValueError):
        gen.read_catalog(source, "src/sample.py")


def test_missing_base_fails(gen: ModuleType) -> None:
    source = _HEAD + '\n\n@dataclass\nclass X:\n    """뜻."""\n'
    with pytest.raises(gen.UnsupportedValueError):
        gen.read_catalog(source, "src/sample.py")


def test_base_with_a_base_fails(gen: ModuleType) -> None:
    source = _SOURCE.replace("class Event:", "class Event(Root):")
    with pytest.raises(gen.UnsupportedValueError):
        gen.read_catalog(source, "src/sample.py")


# ── 만드는 곳 ────────────────────────────────────────────────────────────

_NAMES = frozenset({"SampleEvent", "OtherEvent"})

_MODULE_IMPORT = """
from ante.eventbus.events import SampleEvent


def make():
    return SampleEvent(zeta="a")
"""

_LOCAL_IMPORT = """
def make():
    from ante.eventbus.events import OtherEvent

    return OtherEvent()
"""

_ATTRIBUTE = """
from ante.eventbus import events


def make():
    return events.SampleEvent()
"""

_NOT_A_CALL = """
from ante.eventbus.events import OtherEvent, SampleEvent


def handle(event: SampleEvent) -> bool:
    return isinstance(event, OtherEvent)
"""

_UNRELATED = """
from elsewhere import SampleEvent


def make():
    return SampleEvent()
"""


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (_MODULE_IMPORT, {"SampleEvent"}),
        (_LOCAL_IMPORT, {"OtherEvent"}),
        (_ATTRIBUTE, {"SampleEvent"}),
        (_NOT_A_CALL, set()),
        (_UNRELATED, set()),
    ],
    ids=["module_import", "local_import", "attribute", "not_a_call", "unrelated"],
)
def test_constructed_events_forms(
    gen: ModuleType, source: str, expected: set[str]
) -> None:
    assert gen.constructed_events(source, "src/ante/x.py", _NAMES) == expected


def test_scan_makers_sorts_modules_and_skips_events_module(gen: ModuleType) -> None:
    sources = {
        "src/ante/z/late.py": _MODULE_IMPORT,
        "src/ante/a/early.py": _MODULE_IMPORT + _LOCAL_IMPORT,
        "src/ante/eventbus/events.py": _MODULE_IMPORT,
    }
    assert gen.scan_makers(sources, _NAMES) == {
        "SampleEvent": ("ante.a.early", "ante.z.late"),
        "OtherEvent": ("ante.a.early",),
    }


# ── 실제 카탈로그 ────────────────────────────────────────────────────────


def _runtime_event_classes() -> dict[str, type]:
    return {
        name: cls
        for name, cls in vars(runtime_events).items()
        if inspect.isclass(cls)
        and cls.__module__ == runtime_events.__name__
        and cls.__bases__ == (runtime_events.Event,)
    }


def test_catalog_events_match_runtime_subclasses(gen: ModuleType) -> None:
    catalog = gen.collect_catalog()
    runtime = _runtime_event_classes()
    assert {entry.name for entry in catalog.events} == set(runtime)
    defined = {
        name
        for name, cls in vars(runtime_events).items()
        if inspect.isclass(cls) and cls.__module__ == runtime_events.__name__
    }
    assert defined == set(runtime) | {"Event"}


def test_catalog_fields_match_runtime_fields(gen: ModuleType) -> None:
    catalog = gen.collect_catalog()
    base = [f.name for f in dataclasses.fields(runtime_events.Event)]
    assert [row.name for row in catalog.base_rows] == base
    runtime = _runtime_event_classes()
    for entry in catalog.events:
        fields = [
            f for f in dataclasses.fields(runtime[entry.name]) if f.name not in base
        ]
        assert [row.name for row in entry.rows] == [f.name for f in fields]
        for row, f in zip(entry.rows, fields, strict=True):
            if f.default is not dataclasses.MISSING:
                assert ast.literal_eval(row.default) == f.default, (entry.name, row)
            else:
                assert f.default_factory is not dataclasses.MISSING


def _independent_makers() -> dict[str, set[str]]:
    names = set(_runtime_event_classes())
    found: dict[str, set[str]] = {name: set() for name in names}
    src = _ROOT / "src"
    for path in (src / "ante").rglob("*.py"):
        if path == src / "ante" / "eventbus" / "events.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported: set[str] = set()
        module_names: set[str] = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "ante.eventbus.events"
            ):
                imported |= {alias.asname or alias.name for alias in node.names}
            if isinstance(node, ast.ImportFrom) and node.module == "ante.eventbus":
                module_names |= {
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "events"
                }
        module = ".".join(path.relative_to(src).with_suffix("").parts)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name) and func.id in imported & names:
                found[func.id].add(module)
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in module_names
                and func.attr in names
            ):
                found[func.attr].add(module)
    return found


def test_makers_match_independent_scan(gen: ModuleType) -> None:
    makers = gen.scan_makers(gen.read_sources(), frozenset(_runtime_event_classes()))
    expected = _independent_makers()
    assert {name: set(modules) for name, modules in makers.items()} == expected
    assert expected["OrderFilledEvent"]


def test_committed_document_is_current(gen: ModuleType) -> None:
    committed = gen.DEFAULT_OUTPUT.read_text(encoding="utf-8")
    assert gen.render_event_catalog() == committed
    headings = [line for line in committed.splitlines() if line.startswith("## ")]
    assert len(headings) == len(_runtime_event_classes()) + 1


def test_render_is_deterministic(gen: ModuleType) -> None:
    assert gen.render_event_catalog() == gen.render_event_catalog()


# ── 실행 ────────────────────────────────────────────────────────────────


def _run(
    *args: str, home: Path, cwd: Path = _ROOT, hashseed: str = "0"
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["ANTE_CONFIG_DIR"] = str(home / "ante-config")
    env["PYTHONPATH"] = str(_ROOT / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONHASHSEED"] = hashseed
    return subprocess.run(
        [sys.executable, str(_SCRIPT_PATH), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_output_is_byte_identical_across_hash_seed_and_cwd(
    gen: ModuleType, tmp_path: Path
) -> None:
    first = _run("--stdout", home=tmp_path, hashseed="0")
    second = _run("--stdout", home=tmp_path, cwd=tmp_path, hashseed="12345")
    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    assert first.stdout == second.stdout
    assert first.stdout == gen.render_event_catalog()


def test_check_exit_codes(tmp_path: Path) -> None:
    output = tmp_path / "event-catalog.md"
    assert _run("--output", str(output), home=tmp_path).returncode == 0
    assert _run("--check", "--output", str(output), home=tmp_path).returncode == 0
    text = output.read_text(encoding="utf-8")
    output.write_text(text + "| `extra` | `int` | `0` |  |\n", encoding="utf-8")
    stale = _run("--check", "--output", str(output), home=tmp_path)
    assert stale.returncode == 1
    assert "is stale." in stale.stdout
    assert f"Run: {_COMMAND}" in stale.stdout
    missing = _run("--check", "--output", str(tmp_path / "absent.md"), home=tmp_path)
    assert missing.returncode == 1


def test_check_and_stdout_are_exclusive(tmp_path: Path) -> None:
    result = _run("--check", "--stdout", home=tmp_path)
    assert result.returncode == 2
    assert "cannot be used together" in result.stderr


def test_main_returns_nonzero_on_unsupported_source(
    gen: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def broken() -> str:
        raise gen.UnsupportedValueError("broken")

    monkeypatch.setattr(gen, "_assert_current_worktree_import_path", lambda: None)
    monkeypatch.setattr(gen, "render_event_catalog", broken)
    assert gen.main(["--output", str(tmp_path / "out.md")]) == 1
    assert not (tmp_path / "out.md").exists()


def test_ci_lint_job_runs_the_check() -> None:
    workflow = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
    runs = [
        str(step.get("run", ""))
        for step in workflow["jobs"]["lint"]["steps"]
        if step.get("name") == "Generated artifact sync check"
    ]
    assert len(runs) == 1
    assert _CHECK_COMMAND in runs[0].splitlines()
