"""``scripts/generate_config_defaults.py``의 표기·결정성·``--check`` 테스트.

표기 규칙은 합성 dict로 잠그고, 생성 문서가 ``DEFAULTS``와 어긋나는지는
``--check``와 커밋된 문서 비교가 판정한다.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from ante.config.defaults import DEFAULTS

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _ROOT / "scripts" / "generate_config_defaults.py"
_DEFAULTS_SOURCE = _ROOT / "src" / "ante" / "config" / "defaults.py"
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"
_CHECK_COMMAND = "python scripts/generate_config_defaults.py --check"
_COMMAND = "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_config_defaults.py"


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
    return _load("generate_config_defaults", _SCRIPT_PATH)


_FIXTURE: dict[str, object] = {
    "b.second": 30,
    "a.first": "INFO",
    "c.third": 0.20,
    "a.zeta": "한글 값",
}

_EXPECTED = (
    "# Ante Config Defaults\n"
    "\n"
    "정적 설정의 기본값(`src/ante/config/defaults.py`의 `DEFAULTS`)을 정리한 "
    "문서입니다.\n"
    "\n"
    "> 이 문서는 `scripts/generate_config_defaults.py`로 자동 생성됩니다. "
    "직접 편집하지 말고 `DEFAULTS`를 수정한 뒤 재생성하세요.\n"
    "\n"
    f"> 생성 명령: `{_COMMAND}`\n"
    f"> Check 명령: `{_COMMAND} --check`\n"
    "\n"
    "`DEFAULTS`는 `Config.get`이 `system.toml`에 없는 키에 돌려주는 값이자, "
    "서버 기동 때 동적 설정 DB에 시드하는 값이며, `config list`의 정적 목록이다. "
    "이 표는 키를 읽는 코드가 있는지는 말하지 않는다.\n"
    "\n"
    "## 기본값\n"
    "\n"
    "| 키 | 기본값 |\n"
    "|---|---|\n"
    '| `a.first` | `"INFO"` |\n'
    '| `a.zeta` | `"한글 값"` |\n'
    "| `b.second` | `30` |\n"
    "| `c.third` | `0.2` |\n"
)


def _rows(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("| `")]


def test_render_bytes_are_fixed(gen: ModuleType) -> None:
    assert gen.render(_FIXTURE) == _EXPECTED


def test_rows_are_sorted_by_key(gen: ModuleType) -> None:
    keys = [
        row.split(" | ")[0].removeprefix("| `").removesuffix("`")
        for row in _rows(gen.render(_FIXTURE))
    ]
    assert keys == sorted(_FIXTURE)


def test_render_is_independent_of_input_order(gen: ModuleType) -> None:
    forward = gen.render(dict(DEFAULTS))
    backward = gen.render(dict(reversed(list(DEFAULTS.items()))))
    assert forward == backward


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        None,
        ["a"],
        {"a": 1},
        ("a",),
        float("nan"),
        float("inf"),
        float("-inf"),
        "a|b",
        "a\nb",
        "a\rb",
        "a`b",
    ],
)
def test_unsupported_value_fails(gen: ModuleType, value: object) -> None:
    with pytest.raises(gen.UnsupportedValueError):
        gen.render({"x.key": value})


@pytest.mark.parametrize("key", ["", "a|b", "a`b", "a\nb"])
def test_unsupported_key_fails(gen: ModuleType, key: str) -> None:
    with pytest.raises(gen.UnsupportedValueError):
        gen.render({key: 1})


def test_committed_document_is_current(gen: ModuleType) -> None:
    committed = gen.DEFAULT_OUTPUT.read_text(encoding="utf-8")
    assert gen.render_config_defaults() == committed
    assert committed == gen.render(DEFAULTS)
    assert len(_rows(committed)) == len(DEFAULTS)


def test_defaults_values_are_plain_literals() -> None:
    tree = ast.parse(_DEFAULTS_SOURCE.read_text(encoding="utf-8"))
    assigns = [
        node
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "DEFAULTS"
    ]
    assert len(assigns) == 1
    value = assigns[0].value
    assert isinstance(value, ast.Dict)
    keys: list[str] = []
    for key, item in zip(value.keys, value.values, strict=True):
        assert isinstance(key, ast.Constant)
        assert isinstance(key.value, str)
        assert isinstance(item, ast.Constant)
        assert type(item.value) in (str, int, float), ast.dump(item)
        keys.append(key.value)
    assert keys == list(DEFAULTS)


def _run(
    *args: str, home: Path, cwd: Path = _ROOT, hashseed: str = "0"
) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key != "ANTE_CONFIG_DIR"}
    env["HOME"] = str(home)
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
    assert first.stdout == gen.render_config_defaults()


def test_check_exit_codes(tmp_path: Path) -> None:
    output = tmp_path / "config-defaults.md"
    assert _run("--output", str(output), home=tmp_path).returncode == 0
    assert _run("--check", "--output", str(output), home=tmp_path).returncode == 0
    text = output.read_text(encoding="utf-8")
    output.write_text(text + "| `extra.key` | `1` |\n", encoding="utf-8")
    stale = _run("--check", "--output", str(output), home=tmp_path)
    assert stale.returncode == 1
    assert "is stale." in stale.stdout
    assert f"Run: {_COMMAND}" in stale.stdout
    missing = _run("--check", "--output", str(tmp_path / "absent.md"), home=tmp_path)
    assert missing.returncode == 1


def test_check_fails_when_defaults_gain_a_key(gen: ModuleType, tmp_path: Path) -> None:
    output = tmp_path / "config-defaults.md"
    output.write_text(gen.render_config_defaults(), encoding="utf-8")
    assert gen._check_output(output, gen.render({**DEFAULTS, "zz.added": 1})) == 1
    assert gen._check_output(output, gen.render(DEFAULTS)) == 0


def test_check_and_stdout_are_exclusive(tmp_path: Path) -> None:
    result = _run("--check", "--stdout", home=tmp_path)
    assert result.returncode == 2
    assert "cannot be used together" in result.stderr


def test_ci_lint_job_runs_the_check() -> None:
    workflow = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
    runs = [
        str(step.get("run", ""))
        for step in workflow["jobs"]["lint"]["steps"]
        if step.get("name") == "Generated artifact sync check"
    ]
    assert len(runs) == 1
    assert _CHECK_COMMAND in runs[0].splitlines()
