"""운영자의 조작을 거치는 시나리오의 준비물 (#3800). 서버와 신호 없이 돈다."""

from __future__ import annotations

import io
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
    PendingCli,
    StreamCli,
    insert_unknown_approval,
    json_lines,
    mask_secret_args,
    outcome_of,
)

KEY = "ANTE-RK-MARK-E2E0-0001"
SIGNAL_KEY = "sk_mark_e2e_0001"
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
        if made.root.exists():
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


class TestSignalKey:
    """시그널 키는 응답에서 모으고, 인자와 실패의 문구에서 가린다."""

    def _answered(self, env: DaemonHarness, answer: Answer) -> None:
        answer(json.dumps({"status": "ok", "data": {"signal_key": SIGNAL_KEY}}))
        env.cli("bot", "signal-key", "b")

    def _save(self, env: DaemonHarness) -> list[str]:
        harness.save_record(env, NODEID, "passed", 1.0)
        assert env.recorder is not None
        paths = env.recorder.record_dir.glob("*.json")
        return [path.read_text(encoding="utf-8") for path in paths]

    def test_the_record_is_kept_without_the_key(
        self, env: DaemonHarness, answer: Answer
    ) -> None:
        self._answered(env, answer)
        answer(CONFLICT, 1)
        env.outcome("signal", "connect", "--key", SIGNAL_KEY)
        (text,) = self._save(env)
        assert SIGNAL_KEY not in text
        assert [step["args"] for step in json.loads(text)["steps"]] == [
            ["bot", "signal-key", "b"],
            ["signal", "connect", "--key", REDACTED],
        ]

    def test_the_key_elsewhere_drops_the_record(
        self, env: DaemonHarness, answer: Answer
    ) -> None:
        self._answered(env, answer)
        answer(OK)
        env.outcome("bot", "info", SIGNAL_KEY)
        with pytest.warns(harness.RecordWarning, match="버렸다"):
            assert self._save(env) == []

    def test_the_failure_text_hides_the_key_of_the_answer(
        self, env: DaemonHarness, answer: Answer
    ) -> None:
        answer(json.dumps({"status": "ok", "data": {"signal_key": SIGNAL_KEY}}))
        with pytest.raises(CliCallError, match="성공했다") as caught:
            env.cli("bot", "signal-key", "b", expect_failure=True)
        assert SIGNAL_KEY not in str(caught.value)
        assert "signal_key" in str(caught.value)


class _Pipe(io.StringIO):
    """닫힘을 적는 표준 입력. ``broken``이면 쓰기와 닫기가 끊긴 파이프로 끝난다."""

    def __init__(self, *, broken: bool = False) -> None:
        super().__init__()
        self.broken = broken
        self.closes_broken = False
        self.sent = ""

    def flush(self) -> None:
        if self.broken:
            raise BrokenPipeError
        self.sent = self.getvalue()

    def close(self) -> None:
        was_open = not self.closed
        super().close()
        if self.broken and was_open:
            self.closes_broken = True
            raise BrokenPipeError


class _FakeProc:
    """신호도 프로세스도 없는 ``Popen``. ``returncode``가 없으면 떠 있는 것이다."""

    pid = -1

    def __init__(
        self, args: list[str], returncode: int | None = None, *, broken: bool = False
    ) -> None:
        self.args = args
        self.returncode = returncode
        self.stdin = _Pipe(broken=broken)
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float) -> int:
        if self.returncode is None:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode

    def communicate(self, timeout: float) -> tuple[str, str]:
        self.wait(timeout)
        return OK, ""


CONNECT = ("signal", "connect", "--key", SIGNAL_KEY)


def _stream(
    env: DaemonHarness, returncode: int | None = None, *, broken: bool = False
) -> StreamCli:
    argv = env.cli_argv(*CONNECT)
    out, err = env.root / "s.out", env.root / "s.err"
    out.touch()
    err.write_text(f"stderr {SIGNAL_KEY}\n", encoding="utf-8")
    proc: Any = _FakeProc(argv, returncode, broken=broken)
    return StreamCli(proc, tuple(argv), env.recorder, out, err)


class TestJsonLines:
    @pytest.mark.parametrize(
        ("data", "lines"),
        [
            (b"", []),
            (b'{"a": 1}', []),
            (b'{"a": 1}\n{"b"', [{"a": 1}]),
            (b'{"a": 1}\n\n{"b": 2}\n', [{"a": 1}, {"b": 2}]),
            ('{"a": "가"}\n'.encode() + "가".encode()[:1], [{"a": "가"}]),
        ],
        ids=["empty", "no-newline", "half", "blank", "half-character"],
    )
    def test_only_finished_lines_are_read(
        self, data: bytes, lines: list[dict[str, Any]]
    ) -> None:
        assert json_lines(data) == lines

    @pytest.mark.parametrize("data", [b"Traceback\n", b"[]\n", b"{\n"])
    def test_a_finished_line_that_is_not_an_object_fails(self, data: bytes) -> None:
        with pytest.raises(ValueError):
            json_lines(data)


class TestStream:
    """스트림의 줄의 읽기와 끝의 판정. 프로세스는 가짜다."""

    def test_a_message_is_sent_as_one_line(self, env: DaemonHarness) -> None:
        stream = _stream(env)
        stream.send({"type": "ping", "text": "a\nb"})
        sent = stream.proc.stdin.sent  # type: ignore[union-attr]
        assert sent.count("\n") == 1 and sent.endswith("\n")
        assert json.loads(sent) == {"type": "ping", "text": "a\nb"}

    def test_a_broken_input_is_a_failure_that_hides_the_key(
        self, env: DaemonHarness
    ) -> None:
        stream = _stream(env, broken=True)
        with pytest.raises(CliCallError, match="보내지 못했다") as caught:
            stream.send({"type": "ping"})
        with pytest.raises(BrokenPipeError):
            stream.proc.stdin.close()  # type: ignore[union-attr]
        assert SIGNAL_KEY not in str(caught.value)

    def test_the_first_matching_line_is_given(self, env: DaemonHarness) -> None:
        stream = _stream(env)
        stream.stdout_path.write_text('{"n": 1}\n{"n": 2}\n{"n": 3}\n')
        assert stream.wait_line(lambda x: x["n"] > 1, seconds=0) == {"n": 2}

    def test_a_line_that_comes_later_is_waited_for(
        self, env: DaemonHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stream = _stream(env)
        monkeypatch.setattr(
            harness.time,
            "sleep",
            lambda _: stream.stdout_path.write_text('{"type": "ack"}\n'),
        )
        assert stream.wait_line(bool, seconds=30) == {"type": "ack"}

    def test_a_line_written_just_before_the_end_is_seen(
        self, env: DaemonHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stream = _stream(env)

        def _end() -> int:
            stream.stdout_path.write_text('{"type": "closed"}\n')
            return 0

        monkeypatch.setattr(stream.proc, "poll", _end)
        assert stream.wait_line(bool, seconds=0) == {"type": "closed"}

    def test_a_missing_line_fails_at_the_deadline(self, env: DaemonHarness) -> None:
        stream = _stream(env)
        stream.stdout_path.write_text('{"type": "ack"}\n')
        with pytest.raises(CliCallError, match="초 안에") as caught:
            stream.wait_line(lambda x: x["type"] == "fill", seconds=0)
        assert '{"type": "ack"}' in str(caught.value)

    def test_an_ended_stream_is_not_waited_for(
        self, env: DaemonHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _sleep(_: float) -> None:
            raise AssertionError("끝난 스트림을 기다린다")

        monkeypatch.setattr(harness.time, "sleep", _sleep)
        with pytest.raises(CliCallError, match="스트림이 끝났다"):
            _stream(env, 1).wait_line(bool, seconds=30)

    @pytest.mark.parametrize("text", ["Traceback\n", '{"a": 1}\n'])
    def test_the_failure_text_hides_the_key_in_the_output(
        self, env: DaemonHarness, text: str
    ) -> None:
        stream = _stream(env)
        stream.stdout_path.write_text(text + f'{{"k": "{SIGNAL_KEY}"}}\n')
        with pytest.raises(CliCallError) as caught:
            stream.wait_line(lambda x: False, seconds=0)
        shown = str(caught.value)
        assert SIGNAL_KEY not in shown
        assert text in shown and f"stderr {REDACTED}" in shown
        assert shown.count(REDACTED) == 3

    def test_an_end_with_zero_is_recorded_as_a_success(
        self, env: DaemonHarness
    ) -> None:
        _stream(env, 0).finish()
        (step,) = _steps(env)
        assert step["args"] == ["signal", "connect", "--key", REDACTED]
        assert (step["returncode"], step["failed"]) == (0, False)

    def test_another_end_is_a_failure(self, env: DaemonHarness) -> None:
        with pytest.raises(CliCallError, match="0이 아닌") as caught:
            _stream(env, 1).finish()
        assert SIGNAL_KEY not in str(caught.value)
        (step,) = _steps(env)
        assert (step["returncode"], step["failed"]) == (1, True)

    def test_no_end_is_a_timeout_that_hides_the_key(self, env: DaemonHarness) -> None:
        with pytest.raises(subprocess.TimeoutExpired) as caught:
            _stream(env).finish(timeout=0)
        assert SIGNAL_KEY not in str(caught.value) + repr(caught.value)
        assert REDACTED in str(caught.value)
        (step,) = _steps(env)
        assert (step["returncode"], step["failed"]) == (None, True)

    def test_a_pending_cli_hides_the_key_when_it_times_out(
        self, env: DaemonHarness
    ) -> None:
        argv = env.cli_argv(*CONNECT)
        proc: Any = _FakeProc(argv)
        with pytest.raises(subprocess.TimeoutExpired) as caught:
            PendingCli(proc, tuple(argv), env.recorder).result(timeout=0)
        assert SIGNAL_KEY not in str(caught.value) + repr(caught.value)
        assert REDACTED in str(caught.value)
        (step,) = _steps(env)
        assert (step["returncode"], step["failed"]) == (None, True)


class TestOpenStream:
    """``open_stream``이 띄우는 꼴과 ``cleanup``의 정리."""

    @pytest.fixture
    def spawned(
        self, env: DaemonHarness, monkeypatch: pytest.MonkeyPatch
    ) -> list[dict[str, Any]]:
        """``Popen``을 가짜로 바꾸고 정리의 신호를 뺀다. 띄운 인자가 쌓인다."""
        calls: list[dict[str, Any]] = []

        def _popen(argv: list[str], **kwargs: Any) -> _FakeProc:
            calls.append({"argv": argv, **kwargs})
            return _FakeProc(argv)

        def _terminate(pid: int, *, reap: Any) -> str:
            for proc in env._spawned:
                proc.returncode = -15
            return "gone"

        monkeypatch.setattr(harness.subprocess, "Popen", _popen)
        monkeypatch.setattr(harness, "terminate_process_group", _terminate)
        no_timer = SimpleNamespace(setitimer=lambda *args: None, ITIMER_REAL=0)
        monkeypatch.setattr(harness, "signal", no_timer)
        return calls

    def test_input_is_a_pipe_and_output_is_a_file_under_the_root(
        self, env: DaemonHarness, spawned: list[dict[str, Any]]
    ) -> None:
        streams = [env.open_stream(*CONNECT), env.open_stream(*CONNECT)]
        assert env._spawned == [stream.proc for stream in streams]
        paths = [p for s in streams for p in (s.stdout_path, s.stderr_path)]
        assert len(set(paths)) == 4
        assert all(p.is_file() and p.is_relative_to(env.root) for p in paths)
        for call, stream in zip(spawned, streams, strict=True):
            assert call["argv"] == env.cli_argv(*CONNECT)
            assert call["env"] == env.env()
            assert call["stdin"] == subprocess.PIPE
            assert call["start_new_session"] is True
            assert call["stdout"].name == str(stream.stdout_path)
            assert call["stderr"].name == str(stream.stderr_path)
            assert call["stdout"].closed and call["stderr"].closed

    def test_cleanup_closes_every_pipe_even_after_a_broken_one(
        self, env: DaemonHarness, spawned: list[dict[str, Any]]
    ) -> None:
        procs = [env.open_stream(*CONNECT).proc for _ in range(2)]
        procs[0].stdin.broken = True  # type: ignore[union-attr]
        env.cleanup()
        for proc in procs:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                assert pipe is not None and pipe.closed
        assert procs[0].stdin.closes_broken  # type: ignore[union-attr]
        assert not env.root.exists()
