"""``scripts/generate_cli_execution.py``의 표기·정렬·건수·``--check`` 테스트.

표기 규칙은 가짜 계약으로 잠그고, 생성 문서가 CLI 계약 레지스트리와
어긋나는지는 ``--check``와 커밋된 문서 비교가 판정한다.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import typing
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from ante.contracts.cli_registry import (
    AuthContract,
    CliCommandContract,
    ExecutionClass,
    OutputContract,
    all_contracts,
)

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _ROOT / "scripts" / "generate_cli_execution.py"
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"
_CHECK_COMMAND = "python scripts/generate_cli_execution.py --check"
_COMMAND = "PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_cli_execution.py"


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
    return _load("generate_cli_execution", _SCRIPT_PATH)


def _contract(
    path: tuple[str, ...], execution: str, ipc_command: str | None = None
) -> CliCommandContract:
    return CliCommandContract(
        path=path,
        auth=AuthContract(mode="authenticated"),
        output=OutputContract(kind="envelope"),
        execution=typing.cast(ExecutionClass, execution),
        ipc_command=ipc_command,
    )


_FIXTURE = [
    _contract(("bot", "start"), "runtime_ipc", "bot.start"),
    _contract(("account", "list"), "offline"),
    _contract(("system", "start"), "long_running"),
    _contract(("bot", "remove"), "runtime_ipc", "bot.remove"),
    _contract(("account", "set-broker"), "cold_path"),
]

_EXPECTED = (
    "# Ante CLI Execution\n"
    "\n"
    "CLI 계약 레지스트리(`src/ante/contracts/cli_registry.py`)에 등록된 명령의 "
    "실행 분류와 IPC 명령을 정리한 문서입니다.\n"
    "\n"
    "> 이 문서는 `scripts/generate_cli_execution.py`로 자동 생성됩니다. "
    "직접 편집하지 말고 CLI 계약을 수정한 뒤 재생성하세요.\n"
    "\n"
    f"> 생성 명령: `{_COMMAND}`\n"
    f"> Check 명령: `{_COMMAND} --check`\n"
    "\n"
    "- 명령: **5**개 (`bootstrap` **0** / `offline` **1** / `runtime_ipc` **2** / "
    "`cold_path` **1** / `long_running` **1**)\n"
    "\n"
    "실행 분류의 뜻은 [cli/03-commands.md](../../specs/cli/03-commands.md)에, "
    "IPC 명령의 대상 서비스는 [IPC 명령](ipc-commands.md)에 있습니다. "
    "CLI 계약 레지스트리에 없는 명령은 이 표에 없습니다.\n"
    "\n"
    "## 명령\n"
    "\n"
    "| 명령 | 실행 분류 | IPC 명령 |\n"
    "|---|---|---|\n"
    "| `ante account list` | `offline` | — |\n"
    "| `ante account set-broker` | `cold_path` | — |\n"
    "| `ante bot remove` | `runtime_ipc` | `bot.remove` |\n"
    "| `ante bot start` | `runtime_ipc` | `bot.start` |\n"
    "| `ante system start` | `long_running` | — |\n"
)


def _rows(text: str) -> list[list[str]]:
    return [
        [cell.strip() for cell in line.strip("|").split(" | ")]
        for line in text.splitlines()
        if line.startswith("| `ante ")
    ]


def _path(cell: str) -> tuple[str, ...]:
    return tuple(cell.strip().removeprefix("`ante ").removesuffix("`").split(" "))


def test_render_bytes_are_fixed(gen: ModuleType) -> None:
    assert gen.render(_FIXTURE) == _EXPECTED


def test_rows_are_sorted_by_path(gen: ModuleType) -> None:
    paths = [_path(row[0]) for row in _rows(gen.render(_FIXTURE))]
    assert paths == sorted(contract.path for contract in _FIXTURE)


def test_render_is_independent_of_input_order(gen: ModuleType) -> None:
    contracts = list(all_contracts())
    assert gen.render(contracts) == gen.render(list(reversed(contracts)))
    assert gen.render(_FIXTURE) == gen.render(list(reversed(_FIXTURE)))


def test_columns_are_command_execution_and_ipc_command(gen: ModuleType) -> None:
    text = gen.render(_FIXTURE)
    assert "| 명령 | 실행 분류 | IPC 명령 |" in text.splitlines()
    assert "실행 경계" not in text
    assert all(len(row) == 3 for row in _rows(text))


@pytest.mark.parametrize(
    "contract",
    [
        _contract(("a|b",), "offline"),
        _contract(("a`b",), "offline"),
        _contract(("a\nb",), "offline"),
        _contract(("",), "offline"),
        _contract((), "offline"),
        _contract(("bot", "x"), "runtime_ipc", "bot|x"),
        _contract(("bot", "x"), "runtime_ipc", "bot`x"),
        _contract(("bot", "x"), "runtime_ipc", "bot\nx"),
        _contract(("bot", "x"), "runtime_ipc", ""),
        _contract(("bot", "x"), "remote"),
    ],
)
def test_unsupported_value_fails(gen: ModuleType, contract: CliCommandContract) -> None:
    with pytest.raises(gen.UnsupportedValueError):
        gen.render([contract])


def test_duplicate_path_fails(gen: ModuleType) -> None:
    with pytest.raises(gen.UnsupportedValueError):
        gen.render([_contract(("a",), "offline"), _contract(("a",), "cold_path")])


def test_registry_paths_appear_exactly_once(gen: ModuleType) -> None:
    contracts = list(all_contracts())
    rows = _rows(gen.render_cli_execution())
    paths = Counter(_path(row[0]) for row in rows)
    assert paths == Counter(contract.path for contract in contracts)
    assert set(paths.values()) == {1}
    by_path = {_path(row[0]): row for row in rows}
    for contract in contracts:
        row = by_path[contract.path]
        assert row[1] == f"`{contract.execution}`"
        expected_ipc = "—" if contract.ipc_command is None else contract.ipc_command
        assert row[2].strip("`") == expected_ipc


def test_header_counts_match_registry(gen: ModuleType) -> None:
    contracts = list(all_contracts())
    counts = Counter(contract.execution for contract in contracts)
    text = gen.render_cli_execution()
    parts = " / ".join(
        f"`{value}` **{counts.get(value, 0)}**"
        for value in typing.get_args(ExecutionClass)
    )
    assert f"- 명령: **{len(contracts)}**개 ({parts})" in text.splitlines()


def test_committed_document_is_current(gen: ModuleType) -> None:
    committed = gen.DEFAULT_OUTPUT.read_text(encoding="utf-8")
    assert gen.render_cli_execution() == committed
    assert len(_rows(committed)) == len(list(all_contracts()))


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
    assert first.stdout == gen.render_cli_execution()


def test_check_exit_codes(tmp_path: Path) -> None:
    output = tmp_path / "cli-execution.md"
    assert _run("--output", str(output), home=tmp_path).returncode == 0
    assert _run("--check", "--output", str(output), home=tmp_path).returncode == 0
    text = output.read_text(encoding="utf-8")
    output.write_text(text + "| `ante extra` | `offline` | — |\n", encoding="utf-8")
    stale = _run("--check", "--output", str(output), home=tmp_path)
    assert stale.returncode == 1
    assert "is stale." in stale.stdout
    assert f"Run: {_COMMAND}" in stale.stdout
    missing = _run("--check", "--output", str(tmp_path / "absent.md"), home=tmp_path)
    assert missing.returncode == 1


def test_check_fails_when_registry_changes(gen: ModuleType, tmp_path: Path) -> None:
    output = tmp_path / "cli-execution.md"
    output.write_text(gen.render_cli_execution(), encoding="utf-8")
    contracts = list(all_contracts())
    added = [*contracts, _contract(("zz", "added"), "offline")]
    assert gen._check_output(output, gen.render(added)) == 1
    changed = [
        _contract(contracts[0].path, "cold_path"),
        *contracts[1:],
    ]
    if contracts[0].execution == "cold_path":
        changed[0] = _contract(contracts[0].path, "offline")
    assert gen._check_output(output, gen.render(changed)) == 1
    assert gen._check_output(output, gen.render(contracts)) == 0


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
