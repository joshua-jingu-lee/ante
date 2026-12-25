"""운영자의 조작을 거치는 시나리오의 준비물 (#3800). 서버와 신호 없이 돈다."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.approval.models import ApprovalType
from ante.approval.service import APPROVAL_SCHEMA
from tests.e2e import harness
from tests.e2e.harness import (
    REDACTED,
    CliCallError,
    CliResult,
    DaemonHarness,
    HarnessError,
    insert_unknown_approval,
    mask_secret_args,
    outcome_of,
)

KEY = "ANTE-RK-MARK-E2E0-0001"
NODEID = "tests/e2e/test_member_operations.py::test_x"
OK = '{"status": "ok", "data": {}}'
DENIED = '{"status": "error", "code": "permission_denied", "message": "m"}'
CONFLICT = '{"status": "error", "code": "MEMBER_STATE_CONFLICT", "message": "m"}'


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[DaemonHarness]:
    """기록을 켠 하네스. ``cleanup``은 신호를 다루므로 부르지 않는다."""
    monkeypatch.delenv(harness.INSTALLED_BIN_ENV, raising=False)
    monkeypatch.setenv(harness.RECORD_DIR_ENV, str(tmp_path / "records"))
    made = DaemonHarness.create()
    made.token = "master-token"
    try:
        yield made
    finally:
        harness._RECORDERS.pop(str(made.config_dir), None)
        shutil.rmtree(made.root)


Answer = Callable[..., list[dict[str, Any]]]


@pytest.fixture
def answer(monkeypatch: pytest.MonkeyPatch) -> Answer:
    """다음 CLI의 답을 정한다. 돌려주는 목록에 부른 인자가 쌓인다."""

    def _answer(stdout: str, returncode: int = 0) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []

        def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append({"argv": argv, **kwargs})
            return subprocess.CompletedProcess(argv, returncode, stdout, "")

        monkeypatch.setattr(harness.subprocess, "run", _run)
        return calls

    return _answer


def _steps(env: DaemonHarness) -> list[dict[str, Any]]:
    assert env.recorder is not None
    return env.recorder.steps


class TestToken:
    """``token``은 그 호출의 환경에서 토큰만 바꾼다."""

    @pytest.mark.parametrize("call", ["cli", "outcome"])
    def test_only_the_token_of_that_call_changes(
        self, env: DaemonHarness, answer: Answer, call: str
    ) -> None:
        calls = answer(OK)
        before = env.env()
        getattr(env, call)("bot", "list", token="other-token")
        getattr(env, call)("bot", "list")
        assert calls[0]["env"] == before | {"ANTE_MEMBER_TOKEN": "other-token"}
        assert calls[1]["env"] == before
        assert (env.token, env.env()) == ("master-token", before)

    def test_a_token_is_given_even_before_init(
        self, env: DaemonHarness, answer: Answer
    ) -> None:
        env.token = None
        calls = answer(OK)
        env.cli("bot", "list", token="other-token")
        env.cli("bot", "list")
        assert calls[0]["env"]["ANTE_MEMBER_TOKEN"] == "other-token"
        assert "ANTE_MEMBER_TOKEN" not in calls[1]["env"]


class TestOutcome:
    @pytest.mark.parametrize("expect_failure", [False, True])
    @pytest.mark.parametrize(
        ("stdout", "returncode", "outcome"),
        [
            (OK, 0, "ok"),
            (DENIED, 1, "permission_denied"),
            (CONFLICT, 1, "MEMBER_STATE_CONFLICT"),
            (CONFLICT, 0, "MEMBER_STATE_CONFLICT"),
        ],
        ids=["ok", "cli-code", "ipc-code", "error-with-exit-0"],
    )
    def test_the_answer_is_the_value_whatever_was_expected(
        self,
        env: DaemonHarness,
        answer: Answer,
        stdout: str,
        returncode: int,
        outcome: str,
        expect_failure: bool,
    ) -> None:
        answer(stdout, returncode)
        seen = env.outcome("member", "suspend", "a", expect_failure=expect_failure)
        assert seen == outcome
        (step,) = _steps(env)
        assert step["args"] == ["member", "suspend", "a"]
        assert step["expect_failure"] is expect_failure
        assert step["failed"] is (outcome != "ok")

    @pytest.mark.parametrize("expect_failure", [False, True])
    @pytest.mark.parametrize(
        ("stdout", "returncode"),
        [
            ("Traceback", 1),
            ("done", 0),
            ("null", 0),
            ("[]", 0),
            ('{"status": "error"}', 1),
            ('{"status": "error", "code": ""}', 1),
            ('{"status": "ok"}', 1),
        ],
    )
    def test_no_json_object_or_no_code_still_fails(
        self,
        env: DaemonHarness,
        answer: Answer,
        stdout: str,
        returncode: int,
        expect_failure: bool,
    ) -> None:
        answer(stdout, returncode)
        with pytest.raises(CliCallError):
            env.outcome("member", "list", expect_failure=expect_failure)
        assert len(_steps(env)) == 1

    def test_a_timeout_still_raises_and_is_recorded(
        self, env: DaemonHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _run(argv: list[str], **kwargs: Any) -> None:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        monkeypatch.setattr(harness.subprocess, "run", _run)
        with pytest.raises(subprocess.TimeoutExpired) as caught:
            env.outcome("member", "reset-password", "--recovery-key", KEY)
        assert KEY not in str(caught.value)
        (step,) = _steps(env)
        assert (step["returncode"], step["failed"]) == (None, True)

    def test_cli_still_judges_by_what_was_expected(
        self, env: DaemonHarness, answer: Answer
    ) -> None:
        answer(DENIED, 1)
        assert env.cli("bot", "list", expect_failure=True) == json.loads(DENIED)
        with pytest.raises(CliCallError, match="명령이 실패했다"):
            env.cli("bot", "list")
        answer(OK)
        with pytest.raises(CliCallError, match="성공했다"):
            env.cli("bot", "list", expect_failure=True)


class TestSecretArguments:
    @pytest.mark.parametrize(
        ("args", "masked"),
        [
            (["--recovery-key", KEY, "x"], ["--recovery-key", REDACTED, "x"]),
            (["--key", KEY], ["--key", REDACTED]),
            ([f"--recovery-key={KEY}", "x"], [f"--recovery-key={REDACTED}", "x"]),
            (["--key", "--key", "x"], ["--key", REDACTED, "x"]),
            (["x", "--key"], ["x", "--key"]),
            (["--keys", KEY, "--id", "a"], ["--keys", KEY, "--id", "a"]),
        ],
    )
    def test_only_the_value_of_a_listed_option_is_hidden(
        self, args: list[str], masked: list[str]
    ) -> None:
        assert mask_secret_args(args) == masked

    def _reset(self, env: DaemonHarness, *extra: str) -> str:
        return env.outcome(
            "member",
            "reset-password",
            "--recovery-key",
            KEY,
            "--new-password-file",
            str(env.root / "new"),
            *extra,
        )

    def _saved(self, env: DaemonHarness) -> list[Path]:
        assert env.recorder is not None
        return sorted(env.recorder.record_dir.glob("*.json"))

    def test_the_record_is_kept_without_the_value(
        self, env: DaemonHarness, answer: Answer
    ) -> None:
        answer(json.dumps({"status": "ok", "data": {"recovery_key": KEY}}))
        env.cli("member", "regenerate-recovery-key")
        answer(OK)
        assert self._reset(env) == "ok"
        harness.save_record(env, NODEID, "passed", 1.0)
        (path,) = self._saved(env)
        text = path.read_text(encoding="utf-8")
        assert KEY not in text
        assert json.loads(text)["steps"][1]["args"] == [
            "member",
            "reset-password",
            "--recovery-key",
            REDACTED,
            "--new-password-file",
            "<root>/new",
        ]

    def test_the_value_elsewhere_still_drops_the_record(
        self, env: DaemonHarness, answer: Answer
    ) -> None:
        answer(json.dumps({"status": "ok", "data": {"recovery_key": KEY}}))
        env.cli("member", "regenerate-recovery-key")
        answer(OK)
        self._reset(env, KEY)
        with pytest.warns(harness.RecordWarning, match="버렸다"):
            harness.save_record(env, NODEID, "passed", 1.0)
        assert self._saved(env) == []

    @pytest.mark.parametrize(
        ("stdout", "returncode"), [("not json", 0), (DENIED, 1)], ids=["text", "error"]
    )
    def test_the_failure_text_hides_the_value(
        self, env: DaemonHarness, answer: Answer, stdout: str, returncode: int
    ) -> None:
        answer(stdout, returncode)
        with pytest.raises(CliCallError) as caught:
            env.cli("member", "reset-password", "--recovery-key", KEY)
        assert KEY not in str(caught.value)
        assert "--recovery-key" in str(caught.value)

    def test_the_failure_text_of_an_outcome_hides_the_value(self) -> None:
        argv = ("ante", "signal", "connect", "--key", KEY)
        with pytest.raises(CliCallError) as caught:
            outcome_of(CliResult(argv, 1, None, "", ""))
        assert KEY not in str(caught.value)


@pytest.fixture
def approvals(env: DaemonHarness, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """``approval list``가 제품의 스키마로 표를 만드는 하네스. 부른 명령을 준다."""
    called: list[Any] = []

    def _cli(*args: str, **kwargs: Any) -> dict[str, Any]:
        called.append(args)
        env.db_path.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(env.db_path)) as conn:
            conn.executescript(APPROVAL_SCHEMA)
        return {}

    monkeypatch.setattr(env, "cli", _cli)
    return called


def _rows(db_path: Path) -> list[tuple[str, str, str]]:
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute("SELECT id, type, status FROM approvals").fetchall()


class TestUnknownApproval:
    """``add_unknown_approval``은 데몬이 떠 있지 않을 때만 한 행을 넣는다."""

    @pytest.mark.parametrize(
        "proc", [None, SimpleNamespace(poll=lambda: 0)], ids=["never", "ended"]
    )
    def test_a_pending_row_of_a_type_outside_the_list(
        self, env: DaemonHarness, approvals: list[Any], proc: Any
    ) -> None:
        env.proc = proc
        added = env.add_unknown_approval()
        ((row_id, kind, status),) = _rows(env.db_path)
        assert (row_id, status) == (added, "pending")
        assert kind not in {t.value for t in ApprovalType}
        assert approvals == [("approval", "list")]

    def test_each_row_has_its_own_id(
        self, env: DaemonHarness, approvals: list[Any]
    ) -> None:
        assert env.add_unknown_approval() != env.add_unknown_approval()
        assert len(_rows(env.db_path)) == 2

    def test_a_live_daemon_is_refused_before_anything_is_touched(
        self, env: DaemonHarness, approvals: list[Any]
    ) -> None:
        env.proc = SimpleNamespace(poll=lambda: None)  # type: ignore[assignment]
        with pytest.raises(HarnessError, match="데몬이 떠 있"):
            env.add_unknown_approval()
        assert approvals == []
        assert not env.db_path.exists()

    def test_a_missing_database_is_not_created(self, tmp_path: Path) -> None:
        with pytest.raises(sqlite3.OperationalError):
            insert_unknown_approval(tmp_path / "ante.db")
        assert list(tmp_path.iterdir()) == []
