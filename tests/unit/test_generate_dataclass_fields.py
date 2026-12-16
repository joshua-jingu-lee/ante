"""``scripts/generate_dataclass_fields.py``의 읽기·표기·오류·``--check`` 테스트.

읽기와 표기의 규칙은 가짜 소스로 잠그고, 실제 대상이 런타임의
``dataclasses.fields()``와 같은지와 커밋된 문서가 최신인지를 함께 본다.
"""

from __future__ import annotations

import ast
import dataclasses
import importlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _ROOT / "scripts" / "generate_dataclass_fields.py"
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"
_CHECK_COMMAND = "python scripts/generate_dataclass_fields.py --check"
_COMMAND = "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_dataclass_fields.py"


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
    return _load("generate_dataclass_fields", _SCRIPT_PATH)


_HEAD = (
    "from __future__ import annotations\n\nfrom dataclasses import dataclass, field\n"
)

_SOURCE = (
    _HEAD
    + '''

@dataclass
class Sample:
    """클래스 독스트링은 필드가 아니다."""

    zeta: str
    """마지막 글자의 필드지만 소스에서 첫째다."""
    alpha: float | None
    count: int = 10_000_000
    name: str = "KRX"
    """여러 줄의 설명은
    한 칸으로 접힌다 | 세로줄은 이스케이프한다."""
    items: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=lambda: ["data/"])
    limit: float = field(default=0.5, repr=False)
    hidden: bool = field(default=False, init=False)
    plain = 3
    "주석 없는 대입의 문자열은 무시한다."

    @property
    def doubled(self) -> int:
        """프로퍼티는 필드가 아니다."""
        return self.count * 2

    def method(self) -> None:
        """메서드는 필드가 아니다."""
'''
)

_EXPECTED_ROWS = [
    "| `zeta` | `str` | — | 마지막 글자의 필드지만 소스에서 첫째다. |",
    "| `alpha` | `float \\| None` | — |  |",
    "| `count` | `int` | `10_000_000` |  |",
    '| `name` | `str` | `"KRX"` | 여러 줄의 설명은 한 칸으로 접힌다 \\| '
    "세로줄은 이스케이프한다. |",
    "| `items` | `list[str]` | `list()` |  |",
    '| `paths` | `list[str]` | `["data/"]` |  |',
    "| `limit` | `float` | `0.5` |  |",
    "| `hidden` | `bool` | `False` |  |",
]

_EXPECTED_HEADER = (
    "# Ante Dataclass Fields\n"
    "\n"
    "대상 dataclass의 필드를 소스에서 읽어 정리한 문서입니다.\n"
    "\n"
    "> 이 문서는 `scripts/generate_dataclass_fields.py`로 자동 생성됩니다. "
    "직접 편집하지 말고 dataclass의 필드나 필드 바로 다음 줄의 속성 독스트링을 "
    "수정한 뒤 재생성하세요.\n"
    "\n"
    f"> 생성 명령: `{_COMMAND}`\n"
    f"> Check 명령: `{_COMMAND} --check`\n"
    "\n"
    "필드는 소스의 순서다. 타입과 기본값은 소스의 표기 그대로다. "
    "기본값이 —인 필드는 만들 때 넘겨야 한다. "
    "`default_factory`는 이름이면 호출의 꼴로, 인자 없는 lambda이면 그 몸통으로 "
    "적고, 어느 쪽이든 만들 때마다 새로 계산된다. "
    "설명은 필드 바로 다음 줄의 속성 독스트링이고, 없으면 칸이 빈다.\n"
)


def _rows(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("| `")]


def test_reads_fields_in_source_order(gen: ModuleType) -> None:
    table = gen.read_class(_SOURCE, "src/sample.py", "Sample")
    assert [row.name for row in table.rows] == [
        "zeta",
        "alpha",
        "count",
        "name",
        "items",
        "paths",
        "limit",
        "hidden",
    ]


def test_render_bytes_are_fixed(gen: ModuleType) -> None:
    table = gen.read_class(_SOURCE, "src/sample.py", "Sample")
    expected = (
        _EXPECTED_HEADER
        + "\n## Sample\n\n> 소스: `src/sample.py`\n\n"
        + "| 필드 | 타입 | 기본값 | 설명 |\n|---|---|---|---|\n"
        + "\n".join(_EXPECTED_ROWS)
        + "\n"
    )
    assert gen.render([table]) == expected


def test_docstring_pairs_only_with_the_statement_right_before(
    gen: ModuleType,
) -> None:
    source = (
        _HEAD
        + "\n\n@dataclass\nclass Sample:\n"
        + "    first: int\n"
        + "    other = 1\n"
        + '    """앞의 문장이 주석 있는 대입이 아니다."""\n'
        + "    second: int\n"
        + '    """둘째의 설명."""\n'
    )
    table = gen.read_class(source, "src/sample.py", "Sample")
    assert [(row.name, row.doc) for row in table.rows] == [
        ("first", None),
        ("second", "둘째의 설명."),
    ]


def test_sections_are_ordered_by_path_then_line(gen: ModuleType) -> None:
    second = gen.read_class(
        _HEAD + "\n\n@dataclass\nclass B:\n    x: int\n\n\n"
        "@dataclass\nclass A:\n    y: int\n",
        "src/b.py",
        "A",
    )
    first_late = gen.read_class(
        _HEAD + "\n\n@dataclass\nclass C:\n    x: int\n\n\n"
        "@dataclass\nclass D:\n    y: int\n",
        "src/a.py",
        "D",
    )
    first_early = gen.read_class(
        _HEAD + "\n\n@dataclass\nclass C:\n    x: int\n",
        "src/a.py",
        "C",
    )
    text = gen.render([second, first_late, first_early])
    heads = [line for line in text.splitlines() if line.startswith("## ")]
    assert heads == ["## C", "## D", "## A"]


@pytest.mark.parametrize(
    "decorator",
    [
        "@dataclass",
        "@dataclass(frozen=True)",
        "@dataclasses.dataclass",
        "@dataclasses.dataclass(frozen=True)",
    ],
)
def test_accepted_decorators(gen: ModuleType, decorator: str) -> None:
    source = (
        _HEAD
        + "import dataclasses\n\n\n"
        + f"{decorator}\nclass Sample:\n    x: int = 1\n"
    )
    table = gen.read_class(source, "src/sample.py", "Sample")
    assert [(row.name, row.default) for row in table.rows] == [("x", "1")]


def test_dataclasses_field_attribute_form(gen: ModuleType) -> None:
    source = (
        _HEAD
        + "import dataclasses\n\n\n"
        + "@dataclass\nclass Sample:\n"
        + "    x: list[int] = dataclasses.field(default_factory=list)\n"
    )
    table = gen.read_class(source, "src/sample.py", "Sample")
    assert table.rows[0].default == "list()"


_BODY_ERRORS = {
    "string_annotation": '    x: "int"\n',
    "classvar": "    x: ClassVar[int] = 1\n",
    "classvar_attr": "    x: typing.ClassVar[int] = 1\n",
    "classvar_bare": "    x: ClassVar = 1\n",
    "initvar": "    x: InitVar[int] = 1\n",
    "initvar_attr": "    x: dataclasses.InitVar[int] = 1\n",
    "kw_only": "    _: KW_ONLY\n    x: int = 1\n",
    "kw_only_attr": "    _: dataclasses.KW_ONLY\n    x: int = 1\n",
    "factory_call": "    x: list[int] = field(default_factory=make())\n",
    "factory_lambda_args": "    x: int = field(default_factory=lambda y: y)\n",
    "field_positional": "    x: int = field(1)\n",
    "multiline_type": (
        "    x: dict[\n        str, int\n    ] = field(default_factory=dict)\n"
    ),
    "multiline_default": "    x: tuple[int, int] = (\n        1,\n        2,\n    )\n",
    "backtick_type": '    x: Literal["`"] = 1\n',
    "empty_docstring": '    x: int = 1\n    """   """\n',
    "odd_backticks": '    x: int = 1\n    """`열린 백틱만 있다."""\n',
    "init_false_without_default": "    x: int = field(init=False)\n",
    "fstring_docstring": '    x: int = 1\n    f"""설명 {x}"""\n',
    "bytes_docstring": '    x: int = 1\n    b"""bytes"""\n',
    "angle_bracket_docstring": '    x: int = 1\n    """값은 <b>굵다</b>."""\n',
}


@pytest.mark.parametrize("case", sorted(_BODY_ERRORS))
def test_body_errors(gen: ModuleType, case: str) -> None:
    body = _BODY_ERRORS[case]
    source = (
        _HEAD
        + "import dataclasses\nimport typing\n"
        + "from typing import ClassVar\n"
        + "from dataclasses import InitVar, KW_ONLY\n\n\n"
        + "@dataclass\nclass Sample:\n"
        + body
    )
    with pytest.raises(gen.UnsupportedValueError):
        gen.read_class(source, "src/sample.py", "Sample")


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        ("합\n    (`a`·`b`)을 더한 것.", "합 (`a`·`b`)을 더한 것."),
        ("앞(\n    뒤)", "앞( 뒤)"),
        ("word\n    (paren)", "word (paren)"),
        ("설명은   \n      한 칸으로", "설명은 한 칸으로"),
        ("끝\n    , 쉼표", "끝 , 쉼표"),
        ("첫 줄\n\n    빈 줄 뒤", "첫 줄 빈 줄 뒤"),
        ("값 `<T>`는 코드 안이다.", "값 `<T>`는 코드 안이다."),
    ],
)
def test_docstring_folding(gen: ModuleType, doc: str, expected: str) -> None:
    source = _HEAD + f'\n\n@dataclass\nclass S:\n    x: int\n    """{doc}"""\n'
    table = gen.read_class(source, "src/sample.py", "S")
    assert table.rows[0].doc == expected


def test_module_without_future_annotations_fails(gen: ModuleType) -> None:
    source = "from dataclasses import dataclass\n\n\n@dataclass\nclass S:\n    x: int\n"
    with pytest.raises(gen.UnsupportedValueError):
        gen.read_class(source, "src/sample.py", "S")


def test_missing_class_fails(gen: ModuleType) -> None:
    with pytest.raises(gen.UnsupportedValueError):
        gen.read_class(_SOURCE, "src/sample.py", "Absent")


def test_nested_class_is_not_a_target(gen: ModuleType) -> None:
    source = (
        _HEAD + "\n\nclass Outer:\n    @dataclass\n    class Inner:\n        x: int\n"
    )
    with pytest.raises(gen.UnsupportedValueError):
        gen.read_class(source, "src/sample.py", "Inner")


@pytest.mark.parametrize(
    "decorator",
    ["", "@other\n", "@dataclass_like\n", "@functools.total_ordering\n"],
)
def test_non_dataclass_fails(gen: ModuleType, decorator: str) -> None:
    source = _HEAD + f"\n\n{decorator}class S:\n    x: int\n"
    with pytest.raises(gen.UnsupportedValueError):
        gen.read_class(source, "src/sample.py", "S")


@pytest.mark.parametrize("bases", ["(Base)", "(Base, Other)", "(metaclass=Meta)"])
def test_inheritance_fails(gen: ModuleType, bases: str) -> None:
    source = _HEAD + f"\n\n@dataclass\nclass S{bases}:\n    x: int\n"
    with pytest.raises(gen.UnsupportedValueError):
        gen.read_class(source, "src/sample.py", "S")


def test_class_name_collision_fails(gen: ModuleType) -> None:
    source = _HEAD + "\n\n@dataclass\nclass S:\n    x: int\n"
    first = gen.read_class(source, "src/a.py", "S")
    second = gen.read_class(source, "src/b.py", "S")
    with pytest.raises(gen.UnsupportedValueError):
        gen.render([first, second])


def test_unknown_target_in_collect_fails(gen: ModuleType) -> None:
    with pytest.raises(gen.UnsupportedValueError):
        gen.collect((("src/ante/backtest/config.py", "NoSuchClass"),))


def test_targets_are_a_module_tuple(gen: ModuleType) -> None:
    assert isinstance(gen.TARGETS, tuple)
    assert gen.TARGETS == (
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


def test_committed_document_has_a_section_per_target(gen: ModuleType) -> None:
    committed = gen.DEFAULT_OUTPUT.read_text(encoding="utf-8")
    headings = [
        line.removeprefix("## ")
        for line in committed.splitlines()
        if line.startswith("## ")
    ]
    assert sorted(headings) == sorted(name for _, name in gen.TARGETS)


def _runtime_class(path: str, name: str) -> type:
    module_name = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
    cls = getattr(importlib.import_module(module_name), name)
    assert isinstance(cls, type)
    return cls


def test_real_targets_match_runtime_fields(gen: ModuleType) -> None:
    for table in gen.collect():
        cls = _runtime_class(table.path, table.name)
        runtime = dataclasses.fields(cls)
        assert [row.name for row in table.rows] == [f.name for f in runtime]
        assert [row.type for row in table.rows] == [f.type for f in runtime]
        compared = 0
        for row, f in zip(table.rows, runtime, strict=True):
            if f.default is dataclasses.MISSING:
                if f.default_factory is dataclasses.MISSING:
                    assert row.default == gen.NO_DEFAULT, (table.name, row.name)
                continue
            try:
                literal = ast.literal_eval(row.default)
            except (ValueError, SyntaxError):
                continue
            if literal is not None and type(literal) not in (int, float, str, bool):
                continue
            assert repr(literal) == repr(f.default), (table.name, row.name)
            compared += 1
        if any(f.default is not dataclasses.MISSING for f in runtime):
            assert compared >= 1, table.name


def test_committed_document_is_current(gen: ModuleType) -> None:
    committed = gen.DEFAULT_OUTPUT.read_text(encoding="utf-8")
    assert gen.render_dataclass_fields() == committed
    expected = sum(
        len(dataclasses.fields(_runtime_class(path, name)))
        for path, name in gen.TARGETS
    )
    assert len(_rows(committed)) == expected


def test_render_is_deterministic(gen: ModuleType) -> None:
    assert gen.render_dataclass_fields() == gen.render_dataclass_fields()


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
    assert first.stdout == gen.render_dataclass_fields()


def test_check_exit_codes(tmp_path: Path) -> None:
    output = tmp_path / "dataclass-fields.md"
    assert _run("--output", str(output), home=tmp_path).returncode == 0
    assert _run("--check", "--output", str(output), home=tmp_path).returncode == 0
    text = output.read_text(encoding="utf-8")
    output.write_text(text + "| `extra` | `int` | — |  |\n", encoding="utf-8")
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
    monkeypatch.setattr(gen, "_assert_current_worktree_import_path", lambda: None)
    monkeypatch.setattr(
        gen, "TARGETS", (("src/ante/backtest/config.py", "NoSuchClass"),)
    )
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
