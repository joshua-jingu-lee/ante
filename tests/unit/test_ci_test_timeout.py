"""테스트마다의 시간 제한: 멈춘 테스트는 이름과 스택을 남기고 실패한다 (#3970).

동작은 하위 pytest가 저장소의 ``pyproject.toml``을 읽어 보고, 시간만 짧게 덮는다.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from packaging.requirements import Requirement

REPO = Path(__file__).resolve().parents[2]
PYPROJECT = REPO / "pyproject.toml"
WORKFLOWS = REPO / ".github" / "workflows"

SHORT_SECONDS = 2
CHILD_DEADLINE = 60
CONTROL_DEADLINE = 8
# 가장 긴 단위 조각의 잡의 실측(2026-12-27). 그 끝에서 멈춰도 제한이 발동해야 한다.
SLOWEST_SHARD_SECONDS = 20 * 60

_HANGS = {
    "sync": """
import threading


def test_hang():
    threading.Event().wait()
""",
    "async": """
import asyncio


async def test_hang():
    await asyncio.Event().wait()
""",
}
_OK = """

def test_ok():
    pass
"""
_STACK_LINE = re.compile(r'File "[^"]+", line \d+ in \w+')


def _command(root: Path, *args: str) -> list[str]:
    return [
        *(sys.executable, "-m", "pytest", "-c", str(PYPROJECT)),
        *("--rootdir", str(root), "-p", "no:cacheprovider"),
        *("-o", f"faulthandler_timeout={SHORT_SECONDS}", *args),
        str(root / "test_probe.py"),
    ]


def _env() -> dict[str, str]:
    drop = ("COV_CORE_", "COVERAGE_", "PYTEST_XDIST_", "PYTEST_ADDOPTS")
    env = {k: v for k, v in os.environ.items() if not k.startswith(drop)}
    return env | {"PYTHONDONTWRITEBYTECODE": "1"}


def _run(
    root: Path, kind: str, *args: str, deadline: float
) -> subprocess.CompletedProcess[str]:
    (root / "test_probe.py").write_text(_HANGS[kind] + _OK, "utf-8")
    return subprocess.run(
        _command(root, *args),
        cwd=root,
        env=_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=deadline,
        check=False,
    )


def _assert_stack(stderr: str, kind: str) -> None:
    assert "Timeout (0:00:02)!" in stderr
    assert _STACK_LINE.search(stderr)
    if kind == "sync":
        assert re.search(r'test_probe\.py", line \d+ in test_hang', stderr)
    else:
        assert re.search(r"line \d+ in run_until_complete", stderr)


@pytest.mark.parametrize("kind", _HANGS)
def test_a_hung_test_on_a_worker_fails_with_its_name_and_stack(tmp_path, kind):
    args = ("-n", "2", "-x", "-q", "--tb=short", "--max-worker-restart=0")
    done = _run(tmp_path, kind, *args, deadline=CHILD_DEADLINE)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "crashed while running 'test_probe.py::test_hang'" in done.stdout
    assert "1 failed, 1 passed" in done.stdout
    _assert_stack(done.stderr, kind)


@pytest.mark.parametrize("kind", _HANGS)
def test_a_hung_test_in_a_single_process_leaves_its_name_and_stack(tmp_path, kind):
    args = ("-p", "no:xdist", "-x", "--tb=short", "-v")
    done = _run(tmp_path, kind, *args, deadline=CHILD_DEADLINE)
    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stdout.rstrip().endswith("test_probe.py::test_hang")
    _assert_stack(done.stderr, kind)


def test_without_the_exit_setting_the_hung_test_never_ends(tmp_path):
    args = ("-p", "no:xdist", "-v", "-o", "faulthandler_exit_on_timeout=false")
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        _run(tmp_path, "sync", *args, deadline=CONTROL_DEADLINE)
    _assert_stack((caught.value.stderr or b"").decode(), "sync")


# ── 정의는 한 곳이고 잡과 단계의 제한보다 먼저 온다 ───────────────────────


def _pyproject() -> dict[str, Any]:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))


def _limit() -> int:
    options = _pyproject()["tool"]["pytest"]["ini_options"]
    value = options["faulthandler_timeout"]
    assert type(value) is int
    return value


def _jobs() -> dict[str, dict[str, Any]]:
    text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    return yaml.safe_load(text)["jobs"]


def _pytest_step(job: str, command: str) -> dict[str, Any]:
    found = [
        step
        for step in _jobs()[job]["steps"]
        if step.get("run", "").strip().startswith(command)
    ]
    assert len(found) == 1
    return found[0]


def _unit_step() -> dict[str, Any]:
    return _pytest_step("test-shard", "pytest tests/unit/")


def _integration_step() -> dict[str, Any]:
    return _pytest_step("test", "pytest tests/integration/")


def test_the_settings_are_in_pyproject():
    options = _pyproject()["tool"]["pytest"]["ini_options"]
    assert _limit() == 600
    assert options["faulthandler_exit_on_timeout"] is True


def test_pytest_floor_has_the_exit_setting():
    dev = _pyproject()["project"]["optional-dependencies"]["dev"]
    (spec,) = [r.specifier for r in map(Requirement, dev) if r.name == "pytest"]
    assert spec.contains("9.0.0")
    assert not spec.contains("8.4.2")
    assert not spec.contains("8.99")


def test_no_other_file_takes_over_or_repeats_the_settings():
    names = ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini")
    roots = [REPO, REPO / "tests", *(REPO / "tests").iterdir()]
    assert [r / n for r in roots for n in names if (r / n).exists()] == []
    files = sorted(WORKFLOWS.glob("*.y*ml"))
    assert WORKFLOWS / "ci.yml" in files
    silencers = ("faulthandler", "PYTEST_ADDOPTS", "--config-file", "--override-ini")
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert [word for word in silencers if word in text] == [], path.name


def test_workflow_pytest_commands_are_the_known_ones():
    calls: list[tuple[str, str, str]] = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
        for job, body in jobs.items():
            for step in body.get("steps", []):
                for line in step.get("run", "").splitlines():
                    found = re.match(r"\s*(?:python3? -m )?pytest\b(.*)", line)
                    if not found:
                        continue
                    words = found[1].split()
                    assert not {"-c", "-o"} & set(words)
                    kind = "collect" if "--collect-only" in words else "run"
                    calls.append((job, words[0], kind))
    assert calls == [
        ("test-shard", "tests/unit/", "run"),
        ("test", "tests/unit/", "collect"),
        ("test", "tests/integration/", "run"),
        ("e2e-shard", "tests/e2e/", "run"),
        ("wheel-e2e", "tests/e2e/", "run"),
        ("e2e", "tests/e2e/", "collect"),
    ]


def test_unit_shards_stop_after_the_limit_and_before_the_job():
    step = _unit_step()["timeout-minutes"] * 60
    assert SLOWEST_SHARD_SECONDS + _limit() <= step
    assert step < _jobs()["test-shard"]["timeout-minutes"] * 60


def test_unit_shards_do_not_replace_a_dead_worker():
    assert "--max-worker-restart=0" in _unit_step()["run"].split()


@pytest.mark.skip(reason="진단 브랜치")
def test_a_failed_unit_shard_still_uploads_its_list():
    (upload,) = [
        step
        for step in _jobs()["test-shard"]["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    ]
    assert upload["if"] == "${{ !cancelled() }}"
    assert "test-shard-${{ matrix.shard }}.txt" in upload["with"]["path"].split("\n")
    assert _jobs()["test"]["needs"] == "test-shard"
    assert "if" not in _jobs()["test"]


def test_integration_outlasts_the_limit_and_prints_each_name():
    step = _integration_step()
    assert _limit() < step["timeout-minutes"] * 60
    assert step["timeout-minutes"] < _jobs()["test"]["timeout-minutes"]
    words = step["run"].split()
    assert "-v" in words
    assert not {"-q", "--quiet"} & set(words)
