"""release PR에서만 도는 검사의 배선을 모든 PR에서 잠근다 (#3785).

``ci.yml``의 두 작업의 단계와 조건과 집계, 그리고 ``scripts/check_image.sh``의 판정과
정리다. 스크립트는 가짜 ``docker``로만 돈다.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.e2e import harness

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
SCRIPT = REPO_ROOT / "scripts" / "check_image.sh"

ON_RELEASE = "${{ startsWith(github.head_ref, 'release/') }}"
OFF_RELEASE = "${{ !startsWith(github.head_ref, 'release/') }}"

WHEEL_JOB: dict[str, Any] = {
    "runs-on": "ubuntu-latest",
    "timeout-minutes": 20,
    "steps": [
        {
            "name": "Skip wheel e2e for non-release PR",
            "if": OFF_RELEASE,
            "run": 'echo "Wheel e2e is only required for release PRs."',
        },
        {"uses": "actions/checkout", "if": ON_RELEASE},
        {
            "uses": "actions/setup-python",
            "if": ON_RELEASE,
            "with": {"python-version": "3.13", "cache": "pip"},
        },
        {
            "name": "Install test environment",
            "if": ON_RELEASE,
            "run": 'pip install -e ".[dev]"',
        },
        {
            "name": "Build package",
            "if": ON_RELEASE,
            "run": "pip install build\npython -m build\n",
        },
        {
            "name": "Install wheel into a clean environment",
            "if": ON_RELEASE,
            "run": (
                'python -m venv "$RUNNER_TEMP/wheel-env"\n'
                '"$RUNNER_TEMP/wheel-env/bin/python" -m pip install dist/*.whl\n'
            ),
        },
        {
            "name": "Run e2e scenarios on the installed wheel",
            "if": ON_RELEASE,
            "timeout-minutes": 10,
            "env": {harness.INSTALLED_BIN_ENV: "${{ runner.temp }}/wheel-env/bin"},
            "run": "pytest tests/e2e/ -x --tb=short -q -rA",
        },
    ],
}

DOCKER_JOB: dict[str, Any] = {
    "runs-on": "ubuntu-latest",
    "steps": [
        {
            "name": "Skip Docker build for non-release PR",
            "if": OFF_RELEASE,
            "run": 'echo "Docker build is only required for release PRs."',
        },
        {"uses": "actions/checkout", "if": ON_RELEASE},
        {
            "name": "Build Docker image",
            "if": ON_RELEASE,
            "run": "docker build -t ante:release-pr .",
        },
        {
            "name": "Check Docker image",
            "if": ON_RELEASE,
            "timeout-minutes": 5,
            "run": "scripts/check_image.sh ante:release-pr",
        },
    ],
}

GATED = ["lint", "test", "docker-build", "wheel-e2e"]
GATE_JOB: dict[str, Any] = {
    "name": "ci",
    "runs-on": "ubuntu-latest",
    "needs": GATED,
    "if": "always()",
    "steps": [
        {
            "name": "CI gate",
            "run": (
                "for r in "
                + " ".join(f'"${{{{ needs.{job}.result }}}}"' for job in GATED)
                + "; do\n"
                '  [ "$r" = "success" ] || '
                '{ echo "Upstream job failed: $r"; exit 1; }\n'
                "done\n"
            ),
        }
    ],
}


def _without_action_versions(job: dict[str, Any]) -> dict[str, Any]:
    """액션의 판은 Dependabot이 올리므로 견주지 않는다."""
    steps = [
        step | {"uses": step["uses"].partition("@")[0]} if "uses" in step else step
        for step in job["steps"]
    ]
    return job | {"steps": steps}


def _altered_jobs(workflow: str) -> list[str]:
    """기대값과 다른 작업의 이름."""
    jobs = yaml.safe_load(workflow)["jobs"]
    expected = {"wheel-e2e": WHEEL_JOB, "docker-build": DOCKER_JOB, "ci": GATE_JOB}
    return [
        name
        for name, job in expected.items()
        if name not in jobs or _without_action_versions(jobs[name]) != job
    ]


def _step(name: str) -> str:
    """작업의 글에서 단계 하나(다음 빈 줄까지)."""
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    start = workflow.index(f"      - name: {name}\n")
    return workflow[start : workflow.index("\n\n", start) + 1]


def test_jobs_are_as_expected() -> None:
    assert _altered_jobs(CI_WORKFLOW.read_text(encoding="utf-8")) == []


# YAML 1.1은 따옴표 없는 on을 참으로 읽는다.
TOP_LEVEL_KEYS = {"name", True, "permissions", "concurrency", "jobs"}


def _extra_top_level_keys(workflow: str) -> set[Any]:
    return set(yaml.safe_load(workflow)) ^ TOP_LEVEL_KEYS


def test_top_level_keys_are_as_expected() -> None:
    changed = _extra_top_level_keys(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert changed == set(), (
        f"ci.yml의 최상위 키가 달라졌다: {changed}. defaults나 env는 모든 작업의 단계에"
        " 걸려, 실패를 삼키는 셸이나 틀의 변수를 단계의 글이 그대로인 채로 넣을 수"
        " 있다. release PR의 두 작업의 판정이 그대로인지 확인한 뒤 이 파일의"
        " TOP_LEVEL_KEYS를 고친다."
    )


def test_workflow_wide_shell_is_rejected() -> None:
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    shell = "defaults:\n  run:\n    shell: bash --noprofile --norc {0}\n\njobs:\n"
    altered = workflow.replace("\njobs:\n", "\n" + shell)
    assert _extra_top_level_keys(altered) == {"defaults"}


E2E = "Run e2e scenarios on the installed wheel"
WHEEL = "Install wheel into a clean environment"
IMAGE = "Check Docker image"
CONDITION = f"        if: {ON_RELEASE}\n"
Alter = Callable[[str], str]


def _in_step(name: str, old: str, new: str) -> Alter:
    def _alter(workflow: str) -> str:
        step = _step(name)
        assert step.count(old) == 1
        return workflow.replace(step, step.replace(old, new))

    return _alter


def _in_text(old: str, new: str) -> Alter:
    def _alter(workflow: str) -> str:
        assert workflow.count(old) == 1
        return workflow.replace(old, new)

    return _alter


def _swap(first: str, second: str) -> Alter:
    def _alter(workflow: str) -> str:
        a, b = _step(first), _step(second)
        return workflow.replace(a, "@@").replace(b, a).replace("@@", b)

    return _alter


def _remove(name: str) -> Alter:
    return lambda workflow: workflow.replace(_step(name), "")


ALTERED = [
    pytest.param(_remove(E2E), "wheel-e2e", id="wheel-no-e2e"),
    pytest.param(_remove(IMAGE), "docker-build", id="image-no-check"),
    pytest.param(_swap("Build package", WHEEL), "wheel-e2e", id="wheel-order"),
    pytest.param(_swap("Build Docker image", IMAGE), "docker-build", id="image-order"),
    pytest.param(_in_step(E2E, CONDITION, ""), "wheel-e2e", id="wheel-no-if"),
    pytest.param(_in_step(IMAGE, CONDITION, ""), "docker-build", id="image-no-if"),
    pytest.param(
        _in_step(E2E, ON_RELEASE, "${{ false }}"), "wheel-e2e", id="wheel-if-false"
    ),
    pytest.param(
        _in_step(IMAGE, "'release/'", "'test/3785-probe'"),
        "docker-build",
        id="image-probe-branch",
    ),
    pytest.param(
        _in_step(E2E, CONDITION, CONDITION + "        continue-on-error: true\n"),
        "wheel-e2e",
        id="wheel-step-continue",
    ),
    pytest.param(
        _in_step(IMAGE, CONDITION, CONDITION + "        continue-on-error: true\n"),
        "docker-build",
        id="image-step-continue",
    ),
    pytest.param(
        _in_text("  wheel-e2e:\n", "  wheel-e2e:\n    continue-on-error: true\n"),
        "wheel-e2e",
        id="wheel-job-continue",
    ),
    pytest.param(
        _in_text("  docker-build:\n", "  docker-build:\n    continue-on-error: true\n"),
        "docker-build",
        id="image-job-continue",
    ),
    pytest.param(
        _in_text("  wheel-e2e:\n", f"  wheel-e2e:\n    if: {ON_RELEASE}\n"),
        "wheel-e2e",
        id="wheel-job-if",
    ),
    pytest.param(_in_step(E2E, "-rA", "-rA || true"), "wheel-e2e", id="wheel-or-true"),
    pytest.param(
        _in_step(IMAGE, "release-pr", "release-pr || true"),
        "docker-build",
        id="image-or-true",
    ),
    pytest.param(
        _in_step(E2E, "ANTE_E2E_INSTALLED_BIN", "ANTE_E2E_INSTALED_BIN"),
        "wheel-e2e",
        id="wheel-env-typo",
    ),
    pytest.param(
        _in_step(
            E2E,
            "        env:\n          ANTE_E2E_INSTALLED_BIN: "
            "${{ runner.temp }}/wheel-env/bin\n",
            "",
        ),
        "wheel-e2e",
        id="wheel-no-env",
    ),
    pytest.param(
        _in_step(WHEEL, "dist/*.whl", "-e ."), "wheel-e2e", id="wheel-editable"
    ),
    pytest.param(_in_text("      - wheel-e2e\n", ""), "ci", id="gate-no-wheel"),
    pytest.param(_in_text("      - docker-build\n", ""), "ci", id="gate-no-image"),
    pytest.param(
        _in_text(' "${{ needs.wheel-e2e.result }}"', ""), "ci", id="gate-loop-no-wheel"
    ),
    pytest.param(_in_text("    if: always()\n", ""), "ci", id="gate-no-always"),
]


@pytest.mark.parametrize(("alter", "job"), ALTERED)
def test_altered_workflow_is_rejected(alter: Alter, job: str) -> None:
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    altered = alter(workflow)
    assert altered != workflow
    assert _altered_jobs(altered) == [job]


TOKEN = "ante_ak_FAKE_3785"
RECOVERY_KEY = "FAKE-RECOVERY-3785"
READY_LOG = "Ante 준비 완료 — 종료 시그널 대기 중"
STOPPED_LOG = "Ante 종료 완료"

# 상황(FAKE_CASE)마다 하나만 정상과 다르게 답하는 docker의 대역.
FAKE_DOCKER = f"""#!/bin/sh
echo "$*" >> "$FAKE_DIR/calls"
case "$1" in
  run)
    case "$*" in
      *" init "*)
        if [ "$FAKE_CASE" = init-no-token ]; then
          echo '{{"recovery_key": "{RECOVERY_KEY}"}}'; exit 0
        fi
        echo '{{"token": "{TOKEN}", "recovery_key": "{RECOVERY_KEY}"}}'
        echo '{{"token": "{TOKEN}"}}' >&2
        [ "$FAKE_CASE" != init-fails ] || exit 1 ;;
      *) echo container-id ;;
    esac ;;
  logs)
    echo "기동 중"
    case "$FAKE_CASE" in exits-early|never-ready) exit 0 ;; esac
    echo "{READY_LOG}" >&2
    if [ -e "$FAKE_DIR/stopped" ] && [ "$FAKE_CASE" != no-stopped-log ]; then
      echo "{STOPPED_LOG}"
    fi ;;
  inspect)
    [ "$FAKE_CASE" != inspect-fails ] || exit 7
    case "$*" in
      *Running*) [ "$FAKE_CASE" = exits-early ] && echo false || echo true ;;
      *) [ "$FAKE_CASE" = exit-137 ] && echo 137 || echo 0 ;;
    esac ;;
  exec)
    case "$*" in
      *" test -S "*) [ "$FAKE_CASE" != no-socket ] || exit 1; exit 0 ;;
    esac
    [ "$ANTE_MEMBER_TOKEN" = "{TOKEN}" ] || exit 9
    if [ "$FAKE_CASE" = command-status ]; then echo '{{"status": "error"}}'; exit 0; fi
    echo '{{"status": "ok", "data": {{"bots": []}}}}'
    [ "$FAKE_CASE" != command-fails ] || exit 1 ;;
  stop) touch "$FAKE_DIR/stopped" ;;
  rm|volume) exit 1 ;;
  *) exit 99 ;;
esac
"""


@dataclass(frozen=True)
class Run:
    returncode: int
    output: str
    calls: list[str]


@pytest.fixture
def check(tmp_path: Path) -> Callable[..., Run]:
    """가짜 ``docker``를 앞에 둔 경로로 스크립트를 돌린다."""
    fake = tmp_path / "bin" / "docker"
    fake.parent.mkdir()
    fake.write_text(FAKE_DOCKER, encoding="utf-8")
    fake.chmod(0o755)

    def _check(case: str, **extra: str) -> Run:
        env = {
            "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}",
            "FAKE_DIR": str(tmp_path),
            "FAKE_CASE": case,
            "CHECK_IMAGE_READY_SECONDS": "1",
            "CHECK_IMAGE_POLL_SECONDS": "0.05",
        }
        proc = subprocess.run(
            ["/bin/bash", str(SCRIPT), "ante:test"],
            env=env | extra,
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
        return Run(proc.returncode, proc.stdout, calls)

    return _check


def _name(run: Run) -> str:
    """기동한 컨테이너의 이름."""
    (started,) = [call.split() for call in run.calls if call.startswith("run -d ")]
    return started[started.index("--name") + 1]


class TestCheckImage:
    def test_script_is_executable(self) -> None:
        assert os.access(SCRIPT, os.X_OK)

    def test_passes_with_these_calls(self, check: Callable[..., Run]) -> None:
        run = check("ok")
        assert run.returncode == 0, run.output
        name = _name(run)
        mount = f"-v {name}-config:/app/config"
        state = f"inspect -f {{{{.State.Running}}}} {name}"
        assert run.calls == [
            f"run --rm --name {name}-init --network none {mount}"
            " --entrypoint ante ante:test --format json init --dir /app/config",
            f"run -d --name {name} --network none {mount} ante:test",
            state,
            f"logs {name}",
            f"exec {name} test -S /app/config/run/ante.sock",
            f"exec -e ANTE_MEMBER_TOKEN {name} ante --format json bot list",
            f"stop -t 40 {name}",
            f"inspect -f {{{{.State.ExitCode}}}} {name}",
            f"logs {name}",
            f"rm -f {name}-init {name}",
            f"volume rm -f {name}-config",
        ]

    def test_names_differ_between_runs(self, check: Callable[..., Run]) -> None:
        first = _name(check("ok"))
        calls = check("ok").calls
        names = {c.split()[3] for c in calls if c.startswith("run -d ")}
        assert len(names) == 2
        assert first in names

    @pytest.mark.parametrize(
        ("case", "message"),
        [
            ("exits-early", "준비되기 전에 컨테이너가 끝났다"),
            ("never-ready", "1초 안에 준비되지 않았다"),
            ("no-socket", "데몬의 소켓이 없다"),
            ("command-fails", "bot list가 종료 코드 1로 끝났다"),
            ("command-status", "bot list의 status가 error다"),
            ("exit-137", "정지의 종료 코드가 137다"),
            ("no-stopped-log", "로그에 종료의 완료가 없다"),
        ],
    )
    def test_failure_shows_the_log_and_cleans_up(
        self, check: Callable[..., Run], case: str, message: str
    ) -> None:
        run = check(case)
        assert run.returncode == 1, run.output
        assert message in run.output
        name = _name(run)
        assert run.calls[-3:] == [
            f"logs --tail 80 {name}",
            f"rm -f {name}-init {name}",
            f"volume rm -f {name}-config",
        ]
        assert "컨테이너 로그의 꼬리\n기동 중\n" in run.output
        assert TOKEN not in run.output

    @pytest.mark.parametrize(
        ("case", "message"),
        [
            ("init-fails", "초기화가 종료 코드 1로 끝났다"),
            ("init-no-token", "초기화의 응답에 토큰이 없다"),
        ],
    )
    def test_failed_init_hides_its_output(
        self, check: Callable[..., Run], case: str, message: str
    ) -> None:
        run = check(case)
        assert run.returncode == 1
        assert message in run.output
        assert TOKEN not in run.output
        assert RECOVERY_KEY not in run.output
        assert [call.split()[0] for call in run.calls] == ["run", "rm", "volume"]

    def test_cleanup_keeps_the_exit_code(self, check: Callable[..., Run]) -> None:
        run = check("inspect-fails")
        assert run.returncode == 7, run.output
        assert run.calls[-1].startswith("volume rm -f ")

    def test_token_is_masked_only_on_github(self, check: Callable[..., Run]) -> None:
        assert TOKEN not in check("ok").output
        run = check("ok", GITHUB_ACTIONS="true")
        assert run.output.count(TOKEN) == 1
        assert f"::add-mask::{TOKEN}\n" in run.output
        assert all(TOKEN not in call for call in run.calls)
