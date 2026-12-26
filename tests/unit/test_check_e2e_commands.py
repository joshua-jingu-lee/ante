"""e2e의 기록에서 데몬을 거친 명령을 세는 검사 (#3775)."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import yaml

from ante.contracts.cli_registry import all_contracts
from tests.e2e import harness
from tests.e2e.harness import DaemonHarness

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_e2e_commands.py"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CI_STEP_NAME = "E2e command map check"
CI_RUN = 'python scripts/check_e2e_commands.py "$RUNNER_TEMP/e2e-records"'
E2E_STEP_NAME = "Run e2e scenarios"
PARTITION_STEP_NAMES = (
    "Check shards partition the e2e scenarios",
    "Check shards partition the e2e scenarios on the wheel",
)
RECORDS_DIR = "${{ runner.temp }}/e2e-records"

Capsys = pytest.CaptureFixture[str]
Step = dict[str, Any]


def _load_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_e2e_commands", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load checker: {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _load_checker()

REGISTRY: dict[tuple[str, ...], str] = {
    ("bot", "list"): "runtime_ipc",
    ("bot", "start"): "runtime_ipc",
    ("rule", "update"): "runtime_ipc",
    ("account", "credentials", "set"): "runtime_ipc",
    ("system", "start"): "long_running",
    ("system", "stop"): "long_running",
    ("data", "list"): "offline",
}


def _cli(*args: str, failed: bool = False) -> Step:
    return {"kind": "cli", "args": list(args), "failed": failed}


def _start(ok: bool = True) -> Step:
    return {"kind": "start", "ok": ok}


STOP = _cli("system", "stop")
KILL = {"kind": "kill"}


def _record(*steps: Step, outcome: str = "passed") -> dict[str, Any]:
    return {
        "version": 1,
        "nodeid": "tests/e2e/test_x.py::test_x",
        "outcome": outcome,
        "steps": list(steps),
    }


def _reached(*steps: Step) -> set[str]:
    return {" ".join(p) for p in checker.reached_in(_record(*steps), REGISTRY)}


class TestReached:
    def test_success_before_start_is_not_counted(self) -> None:
        assert _reached(_cli("rule", "update", "x"), _start()) == {"system start"}

    def test_success_while_up_is_counted(self) -> None:
        assert _reached(_start(), _cli("bot", "list")) == {"system start", "bot list"}

    def test_failure_while_up_is_not_counted(self) -> None:
        steps = (_start(), _cli("bot", "start", "b", failed=True))
        assert _reached(*steps) == {"system start"}

    def test_failed_start_does_not_bring_the_daemon_up(self) -> None:
        assert _reached(_start(ok=False), _cli("bot", "list")) == set()

    def test_success_after_stop_is_not_counted(self) -> None:
        steps = (_start(), STOP, _cli("rule", "update", "x"))
        assert _reached(*steps) == {"system start", "system stop"}

    def test_failed_stop_keeps_the_daemon_up(self) -> None:
        steps = (
            _start(),
            _cli("system", "stop", failed=True),
            _cli("bot", "list"),
        )
        assert _reached(*steps) == {"system start", "bot list"}

    def test_success_after_restart_is_counted(self) -> None:
        steps = (_start(), STOP, _start(), _cli("bot", "list"))
        assert _reached(*steps) == {"system start", "system stop", "bot list"}

    def test_kill_brings_the_daemon_down_and_a_restart_up(self) -> None:
        steps = (_start(), KILL, _cli("rule", "update", "x"), _start())
        assert _reached(*steps, _cli("bot", "list")) == {"system start", "bot list"}

    def test_start_after_failed_start_is_allowed(self) -> None:
        steps = (_start(ok=False), _start(), _cli("bot", "list"))
        assert _reached(*steps) == {"system start", "bot list"}


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["bot", "start", "b-1", "--force"], ("bot", "start")),
        (
            ["account", "credentials", "set", "a", "--key", "k"],
            ("account", "credentials", "set"),
        ),
        (["init"], None),
        (["account", "credentials"], None),
        ([], None),
    ],
)
def test_command_name(args: list[str], expected: tuple[str, ...] | None) -> None:
    assert checker.command_of(args, REGISTRY) == expected


def test_longest_registered_prefix_wins() -> None:
    registry = {("bot",): "offline", ("bot", "list"): "runtime_ipc"}
    assert checker.command_of(["bot", "list", "x"], registry) == ("bot", "list")


class Repo:
    """기준선과 기록을 둔 임시 루트. 레지스트리는 ``registry``로 바꿔 넣는다."""

    def __init__(self, root: Path, capsys: Capsys) -> None:
        self.root = root
        self.records = root / "records"
        self.baseline = root / checker.BASELINE
        self.registry = dict(REGISTRY)
        self._capsys = capsys
        self.baseline.parent.mkdir()
        self.records.mkdir()

    def record(self, record: object, name: str = "a.json") -> None:
        (self.records / name).write_text(json.dumps(record), encoding="utf-8")

    def names(self, *runtime_ipc: str) -> None:
        text = json.dumps({"long_running": [], "runtime_ipc": list(runtime_ipc)})
        self.baseline.write_text(text, encoding="utf-8")

    def run(self, *extra: str) -> tuple[int, str]:
        code = checker.main([str(self.records), "--root", str(self.root), *extra])
        captured = self._capsys.readouterr()
        return code, captured.out + captured.err


UNREACHED = ("account credentials set", "bot start", "rule update")
GOOD = _record(_cli("rule", "update", "x"), _start(), _cli("bot", "list"), STOP)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Capsys) -> Repo:
    made = Repo(tmp_path, capsys)
    monkeypatch.setattr(checker, "load_registry", lambda root: made.registry)
    made.record(GOOD)
    made.names(*UNREACHED)
    return made


class TestCompare:
    def test_equal_passes(self, repo: Repo) -> None:
        code, out = repo.run()
        assert code == 0, out
        assert "long_running 0, runtime_ipc 3" in out

    def test_reached_names_are_joined_over_records(self, repo: Repo) -> None:
        repo.record(_record(_start(), _cli("bot", "start", "b"), STOP), "b.json")
        repo.names("account credentials set", "rule update")
        code, out = repo.run()
        assert code == 0, out

    @pytest.mark.parametrize("execution", ["runtime_ipc", "long_running"])
    def test_new_target_command_fails_with_what_to_do(
        self, repo: Repo, execution: str
    ) -> None:
        repo.registry[("bot", "zap")] = execution
        code, out = repo.run()
        assert code == 1, out
        assert f"+ {execution}: bot zap" in out
        assert "시나리오(tests/e2e/)에 더한다" in out
        assert f"기준선({checker.BASELINE})의 그 분류에 손으로 더한다" in out
        assert "RecordWarning" in out
        assert "줄었다" not in out

    @pytest.mark.parametrize("execution", ["offline", "cold_path", "bootstrap"])
    def test_new_command_of_another_class_passes(
        self, repo: Repo, execution: str
    ) -> None:
        repo.registry[("bot", "zap")] = execution
        code, out = repo.run()
        assert code == 0, out

    def test_name_missing_from_baseline_fails(self, repo: Repo) -> None:
        repo.names("account credentials set", "bot start")
        code, out = repo.run()
        assert code == 1, out
        assert "+ runtime_ipc: rule update" in out

    def test_reached_name_left_in_baseline_fails_with_commands(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GITHUB_RUN_ID", "4242")
        repo.names("account credentials set", "bot list", "bot start", "rule update")
        code, out = repo.run()
        assert code == 1, out
        assert "- runtime_ipc: bot list (이제 데몬을 거친다)" in out
        assert "records=$(mktemp -d)" in out
        assert 'gh run download 4242 -n e2e-records -D "$records"' in out
        assert 'scripts/check_e2e_commands.py "$records" --write' in out
        assert "늘었다" not in out

    def test_both_directions_warn_that_write_adds_names(self, repo: Repo) -> None:
        repo.names("account credentials set", "bot list", "bot start")
        code, out = repo.run()
        assert code == 1, out
        assert "+ runtime_ipc: rule update" in out
        assert "- runtime_ipc: bot list" in out
        assert "--write는 늘어난 이름도 적는다" in out

    def test_deleted_command_left_in_baseline_fails(self, repo: Repo) -> None:
        del repo.registry[("rule", "update")]
        code, out = repo.run()
        assert code == 1, out
        assert "- runtime_ipc: rule update (레지스트리의 이 분류에 없다)" in out

    def test_write_then_check_passes(self, repo: Repo) -> None:
        repo.baseline.unlink()
        code, out = repo.run("--write")
        assert code == 0, out
        assert json.loads(repo.baseline.read_text(encoding="utf-8")) == {
            "long_running": [],
            "runtime_ipc": list(UNREACHED),
        }
        assert repo.run()[0] == 0


def _without(step: Step, key: str) -> Step:
    return {k: v for k, v in step.items() if k != key}


BAD_RECORDS = [
    pytest.param(_record(outcome="failed"), "통과하지 않은", id="failed"),
    pytest.param(_record(outcome="skipped"), "통과하지 않은", id="skipped"),
    pytest.param(_without(GOOD, "outcome"), "통과하지 않은", id="no-outcome"),
    pytest.param(GOOD | {"version": 2}, "읽지 못한 기록", id="version"),
    pytest.param(_record({"kind": "pause"}), "모르는 kind", id="unknown-kind"),
    pytest.param(_record(KILL), "떠 있지 않은 데몬의 kill", id="kill-before-start"),
    pytest.param(
        _record(_start(), STOP, KILL), "떠 있지 않은 데몬의 kill", id="kill-after-stop"
    ),
    pytest.param(
        _record(_start(), KILL, KILL), "떠 있지 않은 데몬의 kill", id="kill-twice"
    ),
    pytest.param(_record({"ok": True}), "모르는 kind", id="no-kind"),
    pytest.param(
        _record(_without(_cli("bot", "list"), "failed")), "'failed'", id="no-failed"
    ),
    pytest.param(
        _record(_cli("bot", "list") | {"failed": 0}), "'failed'", id="failed-int"
    ),
    pytest.param(
        _record(_cli("bot", "list") | {"failed": None}), "'failed'", id="failed-null"
    ),
    pytest.param(_record({"kind": "start"}), "'ok'", id="no-ok"),
    pytest.param(_record({"kind": "start", "ok": "yes"}), "'ok'", id="ok-text"),
    pytest.param(
        _record(_without(_cli("bot", "list"), "args")), "'args'", id="no-args"
    ),
    pytest.param(
        _record(_cli("bot", "list") | {"args": "bot list"}), "'args'", id="args-text"
    ),
    pytest.param(
        _record(_cli("bot", "list") | {"args": ["bot", 1]}), "'args'", id="args-int"
    ),
    pytest.param(
        _record(_start(), _cli("bot", "list"), _start(), STOP),
        "다시 start가 나온다",
        id="start-while-up",
    ),
    pytest.param(
        _record(_start(), _cli("system", "stop", failed=True), _start(ok=False)),
        "다시 start가 나온다",
        id="start-after-failed-stop",
    ),
]


class TestError:
    @pytest.mark.parametrize(("record", "message"), BAD_RECORDS)
    @pytest.mark.parametrize("extra", [(), ("--write",)], ids=["check", "write"])
    def test_bad_record_exits_2_and_keeps_the_baseline(
        self, repo: Repo, record: object, message: str, extra: tuple[str, ...]
    ) -> None:
        before = repo.baseline.read_bytes()
        repo.record(record, "z.json")
        code, out = repo.run(*extra)
        assert code == 2, out
        assert message in out
        assert repo.baseline.read_bytes() == before

    def test_broken_json_exits_2(self, repo: Repo) -> None:
        (repo.records / "z.json").write_text("{", encoding="utf-8")
        code, out = repo.run()
        assert code == 2, out
        assert "z.json" in out

    def test_empty_directory_exits_2(self, repo: Repo) -> None:
        (repo.records / "a.json").unlink()
        code, out = repo.run()
        assert code == 2, out
        assert "기록이 없다" in out

    def test_missing_directory_exits_2(self, repo: Repo) -> None:
        shutil.rmtree(repo.records)
        code, out = repo.run()
        assert code == 2, out
        assert "기록 디렉터리가 없다" in out

    @pytest.mark.parametrize(
        "text",
        [
            "{",
            "[]",
            '{"runtime_ipc": []}',
            '{"long_running": [], "runtime_ipc": [], "offline": []}',
            '{"long_running": [], "runtime_ipc": 3}',
            '{"long_running": [], "runtime_ipc": [1]}',
            '{"long_running": [], "runtime_ipc": ["b", "a"]}',
            '{"long_running": [], "runtime_ipc": ["a", "a"]}',
        ],
    )
    def test_bad_baseline_exits_2(self, repo: Repo, text: str) -> None:
        repo.baseline.write_text(text, encoding="utf-8")
        code, out = repo.run()
        assert code == 2, out

    def test_missing_baseline_exits_2(self, repo: Repo) -> None:
        repo.baseline.unlink()
        assert repo.run()[0] == 2

    def test_package_of_another_checkout_exits_2(
        self, tmp_path: Path, capsys: Capsys
    ) -> None:
        code = checker.main([str(tmp_path), "--root", str(tmp_path)])
        assert code == 2
        assert "Import path sanity check failed" in capsys.readouterr().err


class _FakeDaemon:
    """``system start``가 띄우는 것의 대역. 프로세스 없이 준비 파일만 만든다."""

    def __init__(self, env: DaemonHarness) -> None:
        self._env = env
        self.returncode: int | None = None
        env.socket_path.parent.mkdir(exist_ok=True)
        env.socket_path.touch()
        env.pid_path.write_text("0", encoding="utf-8")

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        assert self.returncode is not None
        return self.returncode

    def finish(self) -> None:
        self._env.socket_path.unlink()
        self.returncode = 0


@pytest.fixture
def recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[DaemonHarness]:
    """실제 하네스와 실제 기록기. 하위 프로세스를 띄우는 두 호출만 대역이다.

    ``cleanup``은 프로세스 그룹에 신호를 보내므로 부르지 않는다.
    """
    monkeypatch.setenv(harness.RECORD_DIR_ENV, str(tmp_path / "records"))
    env = DaemonHarness.create()
    daemons: list[_FakeDaemon] = []

    def _popen(argv: list[str], **kwargs: Any) -> _FakeDaemon:
        assert argv[-2:] == ["system", "start"]
        daemons.append(_FakeDaemon(env))
        return daemons[-1]

    def _run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        if argv[-2:] == ["system", "stop"]:
            daemons[-1].finish()
        failed = argv[-1] == "no-such-bot"
        status = {"status": "error" if failed else "ok"}
        return SimpleNamespace(
            returncode=int(failed), stdout=json.dumps(status), stderr=""
        )

    fake = SimpleNamespace(
        Popen=_popen,
        run=_run,
        DEVNULL=subprocess.DEVNULL,
        STDOUT=subprocess.STDOUT,
        TimeoutExpired=subprocess.TimeoutExpired,
    )
    monkeypatch.setattr(harness, "subprocess", fake)
    env.token = "ante_ak_FAKE_3775"
    try:
        yield env
    finally:
        env._close_log()
        harness._RECORDERS.pop(str(env.config_dir), None)
        shutil.rmtree(env.root)


class TestHarnessRecord:
    """기록기와의 묶음: 틀이 항목의 이름이나 차례를 바꾸면 여기서 빨강이다."""

    @pytest.fixture
    def record_dir(self, recorded: DaemonHarness, tmp_path: Path) -> Path:
        recorded.cli("config", "set", "a", "1")
        recorded.start()
        recorded.cli("account", "suspend", "a")
        recorded.cli("bot", "start", "no-such-bot", expect_failure=True)
        assert recorded.stop() == 0
        recorded.cli("rule", "update", "x")
        harness.save_record(recorded, "tests/e2e/test_x.py::test_x", "passed", 1.0)
        return tmp_path / "records"

    def test_only_successes_while_up_are_reached(self, record_dir: Path) -> None:
        registry = {c.path: c.execution for c in all_contracts()}
        reached = checker.reached_commands(record_dir, registry)
        assert ("bot", "start") not in reached
        assert ("rule", "update") not in reached
        assert ("config", "set") not in reached
        assert reached == {
            ("system", "start"),
            ("bot", "list"),
            ("account", "suspend"),
            ("system", "stop"),
        }

    def test_renamed_failed_key_exits_2(self, record_dir: Path, capsys: Capsys) -> None:
        assert checker.main([str(record_dir)]) == 1
        capsys.readouterr()
        (path,) = record_dir.glob("*.json")
        text = path.read_text(encoding="utf-8")
        assert '"failed": true' in text
        path.write_text(text.replace('"failed":', '"is_failed":'), encoding="utf-8")
        assert checker.main([str(record_dir)]) == 2
        assert "'failed'가 불리언이 아니거나 없다" in capsys.readouterr().err


class TestRepository:
    def test_baseline_names_are_targets_of_their_class(self) -> None:
        targets: dict[str, set[str]] = {cls: set() for cls in checker.CLASSES}
        for contract in all_contracts():
            if contract.execution in targets:
                targets[contract.execution].add(" ".join(contract.path))
        baseline = checker.load_baseline(REPO_ROOT / checker.BASELINE)
        assert set(baseline) == {"long_running", "runtime_ipc"}
        for cls, names in baseline.items():
            gone = sorted(set(names) - targets[cls])
            assert gone == [], (
                f"{cls}: {gone}가 레지스트리의 이 분류에 없다(명령이 지워졌거나 "
                f"이름이나 분류가 바뀌었다). 기준선({checker.BASELINE})의 그 분류에서"
                " 이 이름을 손으로 지운다."
            )

    def test_baseline_text_is_what_write_makes(self) -> None:
        path = REPO_ROOT / checker.BASELINE
        text = path.read_text(encoding="utf-8")
        assert checker.render(checker.load_baseline(path)) == text

    def test_registry_is_read_from_this_checkout(self) -> None:
        registry = checker.load_registry(REPO_ROOT)
        assert registry == {c.path: c.execution for c in all_contracts()}


def _steps(workflow: str, job: str) -> list[Step]:
    return list(yaml.safe_load(workflow)["jobs"][job]["steps"])


def _step_problems(workflow: str) -> list[str]:
    """``e2e`` 잡에서 이 검사의 단계가 어긋난 점."""
    steps = _steps(workflow, "e2e")
    names = [step.get("name") for step in steps]
    found = [i for i, s in enumerate(steps) if SCRIPT.name in str(s.get("run", ""))]
    if len(found) != 1 or names.count(CI_STEP_NAME) != 1:
        return ["count"]
    step = steps[found[0]]
    problems = []
    if step.get("name") != CI_STEP_NAME:
        problems.append("name")
    if step.get("run") != CI_RUN:
        problems.append("run")
    if not set(PARTITION_STEP_NAMES) <= set(names[: found[0]]):
        problems.append("order")
    problems += sorted(set(step) - {"name", "run"})
    return problems


STEP_LINES = f"      - name: {CI_STEP_NAME}\n        run: {CI_RUN}\n"


def test_ci_runs_the_check_once_after_the_partition_checks() -> None:
    assert _step_problems(CI_WORKFLOW.read_text(encoding="utf-8")) == []


def test_scenarios_write_the_records_the_check_reads() -> None:
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    shard = _steps(workflow, "e2e-shard")
    (run,) = [s for s in shard if s.get("name") == E2E_STEP_NAME]
    assert run["env"][harness.RECORD_DIR_ENV] == RECORDS_DIR
    (upload,) = [
        s["with"] for s in shard if s.get("with", {}).get("path") == f"{RECORDS_DIR}/"
    ]
    assert upload["name"] == "e2e-records-${{ matrix.shard }}"
    (download,) = [
        s["with"]
        for s in _steps(workflow, "e2e")
        if s.get("with", {}).get("pattern") == "e2e-records-*"
    ]
    assert download["path"] == RECORDS_DIR
    assert download["merge-multiple"] is True


@pytest.mark.parametrize(
    ("altered", "problem"),
    [
        pytest.param("", "count", id="removed"),
        pytest.param(STEP_LINES + "\n" + STEP_LINES, "count", id="duplicated"),
        pytest.param(
            STEP_LINES.replace(' "$RUNNER_TEMP/e2e-records"', ""), "run", id="no-dir"
        ),
        pytest.param(STEP_LINES.replace(CI_RUN, CI_RUN + " || true"), "run", id="or"),
        pytest.param(STEP_LINES + "        if: ${{ always() }}\n", "if", id="if"),
        pytest.param(
            STEP_LINES + "        continue-on-error: true\n",
            "continue-on-error",
            id="continue-on-error",
        ),
        pytest.param(
            STEP_LINES + "        shell: bash --noprofile --norc {0}\n",
            "shell",
            id="shell",
        ),
    ],
)
def test_ci_step_assertion_rejects_altered_workflow(altered: str, problem: str) -> None:
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    assert workflow.count(STEP_LINES) == 1
    assert problem in _step_problems(workflow.replace(STEP_LINES, altered))


@pytest.mark.parametrize("name", PARTITION_STEP_NAMES)
def test_ci_step_assertion_rejects_a_step_before_a_partition_check(name: str) -> None:
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    anchor = f"      - name: {name}\n"
    assert workflow.count(anchor) == 1
    moved = workflow.replace(STEP_LINES, "").replace(anchor, STEP_LINES + anchor)
    assert _step_problems(moved) == ["order"]
