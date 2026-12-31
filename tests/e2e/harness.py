"""데몬을 하위 프로세스로 띄우는 e2e 시나리오 하네스.

하위 프로세스는 임시 루트 하나 아래에서만 돈다. 환경은 새로 만들고,
유닉스 소켓이 아닌 접속은 ``netguard/sitecustomize.py``가 모두 막는다.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import warnings
import zlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import IO, Any
from uuid import uuid4

from tests.e2e import judges
from tests.e2e.netguard import cancel_gate, clock_shift, kill_gate

E2E_NODEID_PREFIX = "tests/e2e/"
TEST_TIME_LIMIT_SECONDS = 180.0
CLI_TIMEOUT_SECONDS = 60.0
READY_DEADLINE_SECONDS = 30.0
STOP_WAIT_SECONDS = 40.0
GROUP_TERM_SECONDS = 40.0
GROUP_KILL_SECONDS = 10.0
POLL_SECONDS = 0.05
SOCKET_PATH_MAX_BYTES = 100
LOG_TAIL_LINES = 80

WAIT_INTERVAL_SECONDS = 0.5
KILL_HELD_SECONDS = 30.0
KILL_WAIT_SECONDS = 20.0

BUY_RATE, SELL_RATE = 0.00015, 0.00195
"``set_rates`` 가 넣는 계좌의 수수료율."

NETGUARD_DIR = Path(__file__).resolve().parent / "netguard"
NETGUARD_LOG_ENV = "ANTE_E2E_NETGUARD_LOG"
NETGUARD_MARKER_ENV = "ANTE_E2E_NETGUARD_MARKER"
MOCK_LIVE_ENV = "ANTE_E2E_ALLOW_MOCK_LIVE"
MOCK_LIVE_MARKER_ENV = "ANTE_E2E_MOCK_LIVE_MARKER"
CANCEL_GATE_ENV = "ANTE_E2E_CANCEL_GATE_DIR"
CANCEL_GATE_MARKER_ENV = "ANTE_E2E_CANCEL_GATE_MARKER"
CANCEL_GATE_ENTERED = "entered"
CANCEL_GATE_RELEASE = "release"
KILL_SITES = tuple(kill_gate.SITES)
INSTALLED_BIN_ENV = "ANTE_E2E_INSTALLED_BIN"
ORIGIN_LOG_ENV = "ANTE_E2E_ORIGIN_LOG"
OPEN_ORDER_STATUSES = judges.OPEN_ORDER_STATUSES

RECORD_DIR_ENV = "ANTE_E2E_RECORD_DIR"
RECORD_VERSION = 1
REPO_ROOT = Path(__file__).resolve().parents[2]
ANTE_CLI_PREFIX = ("-m", "ante", "--format", "json")
RESPONSE_STATUS = re.compile(r"[a-z_]{1,32}")
RESPONSE_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
SAFE_SEGMENT = re.compile(r"[\w.-]+")
ROOT_MARK = "<root>"
REDACTED = "<redacted>"
SECRET_KEYS = frozenset({"token", "api_key", "secret", "password"})
SECRET_SUFFIXES = ("_token", "_secret", "_key")
SECRET_OPTIONS = frozenset({"--recovery-key", "--key"})
UNKNOWN_APPROVAL_TYPE = "e2e_retired_type"


class HarnessError(AssertionError):
    """하네스가 시나리오를 더 진행할 수 없을 때."""


class CliCallError(HarnessError):
    """CLI 호출의 결과가 기대와 다를 때."""


class E2ETimeoutError(Exception):
    """테스트별 제한 시간이 지났을 때."""


class RecordWarning(UserWarning):
    """실행 기록을 쓰지 못했거나 버렸을 때. 시나리오의 결과는 바꾸지 않는다."""


@dataclass(frozen=True)
class CliResult:
    """JSON 출력 명령 한 번의 결과."""

    argv: tuple[str, ...]
    returncode: int
    payload: Any
    stdout: str
    stderr: str

    @property
    def failed(self) -> bool:
        return is_failure(self.returncode, self.payload)


def is_failure(returncode: int, payload: Any) -> bool:
    """종료 코드가 0이 아니거나 ``status == "error"``이면 실패다."""
    if returncode != 0:
        return True
    return isinstance(payload, dict) and payload.get("status") == "error"


def run_json_command(
    argv: Sequence[str],
    *,
    env: dict[str, str],
    cwd: Path,
    expect_failure: bool = False,
    timeout: float = CLI_TIMEOUT_SECONDS,
) -> CliResult:
    """명령을 실행하고 stdout을 JSON 하나로 읽어 성공과 실패를 판정한다.

    ``env``의 설정 디렉터리가 기록 중인 하네스의 것이면 호출을 그 기록에 남긴다.
    """
    result, parsed = _run_recorded(
        argv, env=env, cwd=cwd, expect_failure=expect_failure, timeout=timeout
    )
    return _judge_result(result, parsed=parsed, expect_failure=expect_failure)


def _run_recorded(
    argv: Sequence[str],
    *,
    env: dict[str, str],
    cwd: Path,
    expect_failure: bool,
    timeout: float = CLI_TIMEOUT_SECONDS,
) -> tuple[CliResult, bool]:
    """명령을 실행하고 기록한다. 결과와 stdout이 JSON 하나였는가를 판정 없이 준다."""
    recorder = _RECORDERS.get(env.get("ANTE_CONFIG_DIR", ""))
    started = time.monotonic()
    try:
        proc = subprocess.run(
            list(argv),
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            check=False,
        )
    except BaseException as exc:
        if recorder is not None:
            elapsed = time.monotonic() - started
            recorder.record_cli(argv, None, None, elapsed, expect_failure)
        _mask_timeout(exc, argv)
        raise
    return _read_result(
        argv,
        proc.returncode,
        proc.stdout,
        proc.stderr,
        recorder=recorder,
        seconds=time.monotonic() - started,
        expect_failure=expect_failure,
    )


def judge_json_command(
    argv: Sequence[str],
    returncode: int,
    stdout: str,
    stderr: str,
    *,
    recorder: RunRecorder | None,
    seconds: float,
    expect_failure: bool,
) -> CliResult:
    """끝난 명령의 stdout을 JSON 하나로 읽어 기록하고 성공과 실패를 판정한다."""
    result, parsed = _read_result(
        argv,
        returncode,
        stdout,
        stderr,
        recorder=recorder,
        seconds=seconds,
        expect_failure=expect_failure,
    )
    return _judge_result(result, parsed=parsed, expect_failure=expect_failure)


def _read_result(
    argv: Sequence[str],
    returncode: int,
    stdout: str,
    stderr: str,
    *,
    recorder: RunRecorder | None,
    seconds: float,
    expect_failure: bool,
) -> tuple[CliResult, bool]:
    try:
        payload: Any = json.loads(stdout)
        parsed = True
    except json.JSONDecodeError:
        payload = None
        parsed = False
    if recorder is not None:
        recorder.record_cli(
            argv, returncode, payload, seconds, expect_failure, parsed=parsed
        )
    return CliResult(tuple(argv), returncode, payload, stdout, stderr), parsed


def _judge_result(
    result: CliResult, *, parsed: bool, expect_failure: bool
) -> CliResult:
    if expect_failure:
        if not result.failed:
            raise CliCallError(_describe("실패가 기대됐지만 성공했다", result))
        return result
    if not parsed:
        raise CliCallError(_describe("stdout이 JSON 하나가 아니다", result))
    if result.failed:
        raise CliCallError(_describe("명령이 실패했다", result))
    return result


def outcome_of(result: CliResult) -> str:
    """성공이면 ``ok``, 실패면 응답의 오류 코드. 둘 다 아니면 예외다."""
    if not isinstance(result.payload, dict):
        raise CliCallError(_describe("stdout이 JSON 객체 하나가 아니다", result))
    if not result.failed:
        return "ok"
    code = result.payload.get("code")
    if not isinstance(code, str) or not code:
        raise CliCallError(_describe("실패의 응답에 오류 코드가 없다", result))
    return code


def mask_secret_args(args: Sequence[str]) -> list[str]:
    """``SECRET_OPTIONS``의 값을 가린 인자. 다음 인자와 ``옵션=값``의 꼴을 본다."""
    masked: list[str] = []
    hide = False
    for arg in args:
        option, sep, _ = arg.partition("=")
        if hide:
            masked.append(REDACTED)
            hide = False
        elif sep and option in SECRET_OPTIONS:
            masked.append(f"{option}={REDACTED}")
        else:
            masked.append(arg)
            hide = arg in SECRET_OPTIONS
    return masked


def _mask_timeout(exc: BaseException, argv: Sequence[str]) -> None:
    """시간 초과의 문구에 실리는 인자의 비밀값을 가린다."""
    if isinstance(exc, subprocess.TimeoutExpired):
        exc.cmd = mask_secret_args(argv)
        exc.args = (exc.cmd, exc.timeout)


def _secret_arg_values(args: Sequence[str]) -> set[str]:
    """``mask_secret_args``가 가린 값."""
    values: set[str] = set()
    for arg, masked in zip(args, mask_secret_args(args), strict=True):
        if masked != arg:
            values.add(arg if masked == REDACTED else arg.partition("=")[2])
    return values - {""}


def _describe(headline: str, result: CliResult) -> str:
    return _describe_call(
        headline,
        result.argv,
        result.returncode,
        result.stdout,
        result.stderr,
        payload=result.payload,
    )


def _describe_call(
    headline: str,
    argv: Sequence[str],
    returncode: int | None,
    stdout: str,
    stderr: str,
    *,
    payload: Any = None,
) -> str:
    """실패의 문구. 인자의 비밀값과 응답의 비밀값은 출력에서도 가린다."""
    secrets = _secret_arg_values(argv)
    _collect_secrets(payload, secrets)
    for secret in sorted(secrets, key=len, reverse=True):
        stdout = stdout.replace(secret, REDACTED)
        stderr = stderr.replace(secret, REDACTED)
    return (
        f"{headline}\n argv: {mask_secret_args(argv)}\n returncode: {returncode}\n"
        f" stdout:\n{stdout}\n stderr:\n{stderr[-4000:]}"
    )


def _response_field(payload: Any, key: str, pattern: re.Pattern[str]) -> str | None:
    """응답의 ``status``·``code``만, 정해진 모양의 짧은 값일 때만 뽑는다."""
    if not isinstance(payload, dict):
        return None
    value = payload.get(key)
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    return None


def _has_separator(value: str) -> bool:
    return "/" in value or "\\" in value


def _is_allowed_path(value: str) -> bool:
    """구분자가 없거나, ``<root>/…``이거나, 저장소 안에 실제로 있는 상대 경로."""
    if not _has_separator(value):
        return True
    if "\\" in value:
        return False
    first, *rest = value.split("/")
    if not all(SAFE_SEGMENT.fullmatch(p) and p not in {".", ".."} for p in rest):
        return False
    if first == ROOT_MARK:
        return True
    if not SAFE_SEGMENT.fullmatch(first) or first in {".", ".."}:
        return False
    try:
        return (REPO_ROOT / value).exists()
    except OSError:
        return False


def is_allowed_string(value: str) -> bool:
    """기록에 실릴 수 있는 문자열인가. 치환기와 마지막 방어선이 함께 쓰는 술어다.

    허용 모양: 허용 경로 하나, ``key=허용 경로``(key에 구분자 없음),
    ``허용 경로::이름``(이름에 구분자 없음 — nodeid).
    """
    if _is_allowed_path(value):
        return True
    key, sep, rest = value.partition("=")
    if sep and not _has_separator(key) and _is_allowed_path(rest):
        return True
    path, sep, name = value.partition("::")
    return bool(sep) and _is_allowed_path(path) and not _has_separator(name)


def sanitize_nodeid(nodeid: str) -> str:
    """파일 부분은 허용 경로여야 하고, 이름에 구분자가 있으면 대괄호 부분을 가린다."""
    path, sep, name = nodeid.partition("::")
    if not _is_allowed_path(path):
        path = REDACTED
    if _has_separator(name):
        name = re.sub(r"\[.*\]", f"[{REDACTED}]", name, flags=re.DOTALL)
        if _has_separator(name):
            name = REDACTED
    return path + sep + name


def disallowed_strings(record: Any) -> list[str]:
    """기록 안의 모든 문자열(키 포함) 가운데 허용 모양이 아닌 것."""
    return [s for s in _all_strings(record) if not is_allowed_string(s)]


def _collect_secrets(payload: Any, found: set[str]) -> None:
    if isinstance(payload, dict):
        for key, item in payload.items():
            name = str(key).lower()
            secret = name in SECRET_KEYS or name.endswith(SECRET_SUFFIXES)
            if secret and isinstance(item, str) and item:
                found.add(item)
            if secret and isinstance(item, list):
                found.update(v for v in item if isinstance(v, str) and v)
            _collect_secrets(item, found)
    elif isinstance(payload, list):
        for item in payload:
            _collect_secrets(item, found)


class RunRecorder:
    """시나리오 하나의 실행 기록. 출력 원문·로그·예외 텍스트는 받지 않는다."""

    def __init__(self, root: Path, record_dir: Path) -> None:
        self.record_dir = record_dir
        self.steps: list[dict[str, Any]] = []
        self.net_attempts: int | None = None
        self.secrets: set[str] = set()
        roots = {str(root), str(root.resolve())}
        self._roots = sorted(roots, key=len, reverse=True)
        self._repo = str(REPO_ROOT)

    def sanitize(self, value: str) -> str:
        """임시 루트는 ``<root>``, 저장소 접두는 지운다. 허용 모양이 아니면 가린다."""
        for root in self._roots:
            value = value.replace(root, ROOT_MARK)
        value = value.replace(self._repo + "/", "")
        return value if is_allowed_string(value) else REDACTED

    def command_args(self, argv: Sequence[str]) -> list[str]:
        """인터프리터와 ``-m ante --format json`` 접두를 뺀 명령의 인자.

        비밀값을 받는 옵션의 값은 가린다. 그 밖의 자리에 비밀값이 보이면
        ``save_record``가 기록을 버린다.
        """
        args = [str(a) for a in argv[1:]]
        if tuple(args[: len(ANTE_CLI_PREFIX)]) == ANTE_CLI_PREFIX:
            args = args[len(ANTE_CLI_PREFIX) :]
        return [self.sanitize(a) for a in mask_secret_args(args)]

    def record_cli(
        self,
        argv: Sequence[str],
        returncode: int | None,
        payload: Any,
        seconds: float,
        expect_failure: bool,
        *,
        parsed: bool = True,
    ) -> None:
        """하네스의 판정과 같게: 종료 코드 없음·JSON 아님·실패 응답은 ``failed``."""
        _collect_secrets(payload, self.secrets)
        failed = returncode is None or not parsed or is_failure(returncode, payload)
        self.steps.append(
            {
                "kind": "cli",
                "args": self.command_args(argv),
                "returncode": returncode,
                "status": _response_field(payload, "status", RESPONSE_STATUS),
                "code": _response_field(payload, "code", RESPONSE_CODE),
                "expect_failure": expect_failure,
                "failed": failed,
                "count": 1,
                "seconds": seconds,
            }
        )

    def begin_start(self) -> dict[str, Any]:
        """데몬 시작 항목. 준비되면 부른 쪽이 ``ok``와 ``ready_seconds``를 채운다."""
        step: dict[str, Any] = {"kind": "start", "ok": False, "ready_seconds": None}
        self.steps.append(step)
        return step

    def record_kill(self) -> None:
        """데몬을 강제로 끝낸 것. 이 뒤로 데몬은 떠 있지 않다."""
        self.steps.append({"kind": "kill"})

    def build(self, nodeid: str, outcome: str, seconds: float) -> dict[str, Any]:
        """연속으로 같은 (인자, 종료 코드, status, code, 실패 기대) 호출은 한 행으로."""
        fold_key = ("args", "returncode", "status", "code", "expect_failure")
        folded: list[dict[str, Any]] = []
        for step in self.steps:
            last = folded[-1] if folded else None
            if (
                last is not None
                and step["kind"] == "cli"
                and last["kind"] == "cli"
                and all(step[k] == last[k] for k in fold_key)
            ):
                last["count"] += 1
                last["seconds"] += step["seconds"]
                continue
            folded.append(dict(step))
        for step in folded:
            for key in ("seconds", "ready_seconds"):
                if isinstance(step.get(key), float):
                    step[key] = round(step[key], 3)
        return {
            "version": RECORD_VERSION,
            "nodeid": sanitize_nodeid(nodeid),
            "outcome": outcome,
            "seconds": round(seconds, 3),
            "net_attempts": self.net_attempts,
            "steps": folded,
        }


_RECORDERS: dict[str, RunRecorder] = {}


def _all_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _all_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _all_strings(item)


def record_file_name(nodeid: str) -> str:
    """nodeid에서 만든 파일 이름. 영숫자와 ``._-``만 쓰고 해시로 겹침을 막는다."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", nodeid).strip("._")[:120]
    return f"{stem}-{zlib.crc32(nodeid.encode('utf-8')):08x}.json"


def save_record(env: DaemonHarness, nodeid: str, outcome: str, seconds: float) -> None:
    """기록 중인 하네스면 기록 파일을 쓴다. 쓰지 못하거나 버리면 경고만 낸다."""
    recorder = env.recorder
    if recorder is None:
        return
    safe_nodeid = sanitize_nodeid(nodeid)
    try:
        record = recorder.build(nodeid, outcome, seconds)
        text = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
        secrets = recorder.secrets | ({env.token} if env.token else set())
        if any(secret in text for secret in secrets):
            reason = "토큰 값이 들어 있어 버렸다"
        elif disallowed_strings(record):
            reason = "허용 모양이 아닌 경로 문자열이 있어 버렸다"
        else:
            recorder.record_dir.mkdir(parents=True, exist_ok=True)
            (recorder.record_dir / record_file_name(safe_nodeid)).write_text(
                text, encoding="utf-8"
            )
            return
    except Exception as exc:
        reason = f"쓰지 못했다({type(exc).__name__})"
    warnings.warn(RecordWarning(f"e2e 기록: {reason}: {safe_nodeid}"), stacklevel=2)


@contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    """기한이 지나면 ``E2ETimeoutError``를 내고, 빠져나올 때 타이머를 푼다."""

    def _on_alarm(signum: int, frame: object) -> None:
        raise E2ETimeoutError(f"테스트 제한 시간 {seconds:g}초를 넘었다")

    previous = signal.signal(signal.SIGALRM, _on_alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def group_alive(pgid: int) -> bool:
    """그룹에 프로세스가 남았는지. 좀비만 남은 그룹에 macOS는 EPERM을 낸다."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _signal_group(pgid: int, signum: int) -> None:
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):
        pass


def terminate_process_group(
    pgid: int,
    *,
    reap: Callable[[], object] | None = None,
    term_seconds: float = GROUP_TERM_SECONDS,
    kill_seconds: float = GROUP_KILL_SECONDS,
) -> str:
    """그룹이 빌 때까지 SIGTERM, 그래도 남으면 SIGKILL. 쓴 수단을 돌려준다.

    ``reap``은 그룹에 속한 자식을 거둔다(좀비도 그룹에 남아 있다).
    """
    if not _wait_group_gone(pgid, 0, reap):
        return "gone"
    _signal_group(pgid, signal.SIGTERM)
    if not _wait_group_gone(pgid, term_seconds, reap):
        return "sigterm"
    _signal_group(pgid, signal.SIGKILL)
    if not _wait_group_gone(pgid, kill_seconds, reap):
        return "sigkill"
    raise HarnessError(f"프로세스 그룹 {pgid}가 SIGKILL 뒤에도 남았다")


def _wait_group_gone(
    pgid: int, seconds: float, reap: Callable[[], object] | None
) -> bool:
    """기한 안에 그룹이 비면 False, 남아 있으면 True."""
    deadline = time.monotonic() + seconds
    while True:
        if reap is not None:
            reap()
        if not group_alive(pgid):
            return False
        if time.monotonic() >= deadline:
            return True
        time.sleep(POLL_SECONDS)


def report_outcome(when: str, passed: bool, skipped: bool, wasxfail: bool) -> str:
    """테스트 리포트 한 건을 세션 판정의 결과 이름으로 옮긴다."""
    if wasxfail:
        return "xfailed" if skipped else "xpassed"
    if skipped:
        return "skipped"
    if not passed:
        return "failed"
    return "passed" if when == "call" else "setup-or-teardown-passed"


def session_failure_reason(results: Sequence[tuple[str, str]]) -> str | None:
    """e2e 리포트에 skip·xfail이 있거나 통과가 0이면 실패 사유를 돌려준다."""
    e2e = [(n, o) for n, o in results if n.startswith(E2E_NODEID_PREFIX)]
    if not e2e:
        return None
    soft = sorted({n for n, o in e2e if o in {"skipped", "xfailed", "xpassed"}})
    if soft:
        return f"e2e 항목이 skip·xfail로 끝났다: {soft}"
    if not any(o == "passed" for _, o in e2e):
        return "e2e 항목이 수집됐지만 통과가 0이다"
    return None


def read_pid_value(path: Path) -> str | None:
    """PID 파일의 값. 파일이 없으면 ``None``, 쓰는 도중이면 빈 문자열일 수 있다."""
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None


def _filled_lines(path: Path) -> list[str]:
    """비지 않은 줄. 파일이 없으면 빈 목록이다."""
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line.strip()]


def is_ready(
    before: str | None, now: str | None, *, starting: bool, sock: bool
) -> bool:
    """준비의 판정. ``before``와 ``now``는 띄우기 직전과 지금의 PID 파일의 값이다.

    강제 종료는 PID 파일과 소켓을 남긴다. 그래서 띄우기 직전에 값이 있었으면 지금의
    값이 그것과 달라야 한다. 지금의 값이 없거나 비었으면 준비가 아니다. 부르는 쪽은
    PID, ``.starting``, 소켓의 차례로 읽는다(데몬은 ``.starting``을 PID보다 먼저 쓴다).
    """
    return bool(now) and now != before and not starting and sock


def check_killed(
    *,
    pid: int | None,
    site: str,
    killed: Sequence[str],
    expired: bool,
    returncode: int | None,
) -> None:
    """강제 종료의 판정: 그 데몬이 그 자리에서 한 번 죽었고 래퍼의 끝이 0이 아니다.

    하나라도 아니면 그 조건을 적은 ``HarnessError``를 낸다.
    """
    if expired:
        raise HarnessError("붙듦의 기한이 놓기 전에 지나 죽지 않고 지나갔다")
    if list(killed) != [f"{pid} {site}"]:
        raise HarnessError(
            f"죽은 자리의 줄이 「{pid} {site}」 하나가 아니다: {list(killed)}"
        )
    if returncode is None:
        raise HarnessError("강제 종료 뒤 기한 안에 래퍼가 끝나지 않았다")
    if returncode == 0:
        raise HarnessError("강제 종료 뒤 래퍼가 0으로 끝났다")


def check_held(
    *,
    entries: Sequence[str],
    released: bool,
    stop_alive: bool,
    status: str,
    where: str,
) -> None:
    """겹침의 판정: 취소 하나가 붙들려 있고, 풀리지 않았고, 정지의 CLI가 살아 있고,
    봇이 정지 중이다. 하나라도 아니면 그 조건을 적은 ``AssertionError``를 낸다.
    """
    if len(entries) != 1:
        raise AssertionError(
            f"끼움에 든 취소가 한 줄이 아니다: {list(entries)} — {where}"
        )
    if released:
        raise AssertionError(f"붙듦이 이미 풀렸다 — {where}")
    if not stop_alive:
        raise AssertionError(f"정지의 CLI가 이미 끝났다 — {where}")
    if status != "stopping":
        raise AssertionError(f"봇이 정지 중이 아니다: {status} — {where}")


def wait_until[T](
    fetch: Callable[[], T],
    done: Callable[[T], bool],
    *,
    seconds: float,
    interval: float = WAIT_INTERVAL_SECONDS,
) -> T:
    """``done``이 참이거나 기한이 지날 때까지 ``fetch``를 부르고 마지막 값을 낸다."""
    deadline = time.monotonic() + seconds
    while True:
        value = fetch()
        if done(value) or time.monotonic() >= deadline:
            return value
        time.sleep(interval)


def set_rates(daemon: DaemonHarness, account_id: str = "test") -> None:
    """계좌에 ``BUY_RATE`` 와 ``SELL_RATE`` 를 넣는다. 데몬을 띄우기 전에만 부른다.

    새 계좌의 요율은 0이라, 수수료의 길을 보는 시나리오가 스스로 정한다(#3962).
    """
    given = {"buy_commission_rate": BUY_RATE, "sell_commission_rate": SELL_RATE}
    rates = ("--buy-rate", str(BUY_RATE), "--sell-rate", str(SELL_RATE))
    data = daemon.cli("account", "set-commission", account_id, *rates)["data"]
    assert {name: float(data[name]) for name in given} == given, data


def adopt_strategy(daemon: DaemonHarness, strategy_id: str) -> None:
    """리포트를 제출하고 ``strategy_adopt`` 결재를 승인해 전략을 채택한다."""
    listed = daemon.cli("strategy", "list")["data"]["strategies"]
    record = next(s for s in listed if s["strategy_id"] == strategy_id)
    report = daemon.root / f"report-{strategy_id}.json"
    report.write_text(
        json.dumps(
            {
                "strategy_name": record["name"],
                "strategy_version": record["version"],
                "strategy_path": f"{record['name']}.py",
                "backtest_period": "2026-01-01 ~ 2026-06-30",
                "total_return_pct": 1.0,
                "total_trades": 1,
                "summary": "e2e",
                "rationale": "e2e",
            }
        ),
        encoding="utf-8",
    )
    report_id = str(daemon.cli("report", "submit", str(report))["data"]["report_id"])
    params = {
        "strategy_name": record["name"],
        "strategy_id": strategy_id,
        "report_id": report_id,
    }
    requested = daemon.cli(
        "approval",
        "request",
        "--type",
        "strategy_adopt",
        "--title",
        f"e2e adopt {strategy_id}",
        "--params",
        json.dumps(params),
    )
    daemon.cli("approval", "approve", str(requested["data"]["id"]))
    adopted = daemon.cli("strategy", "list", "--status", "adopted")["data"]
    assert strategy_id in [s["strategy_id"] for s in adopted["strategies"]], adopted


def insert_unknown_approval(db_path: Path) -> str:
    """유형이 목록 밖인 대기 결재 한 행을 넣고 그 id를 준다. DB를 새로 만들지 않는다."""
    approval_id = str(uuid4())
    with closing(sqlite3.connect(f"file:{db_path}?mode=rw", uri=True)) as conn, conn:
        conn.execute(
            "INSERT INTO approvals (id, type, status, requester, title)"
            " VALUES (?, ?, 'pending', 'e2e', 'e2e retired type')",
            (approval_id, UNKNOWN_APPROVAL_TYPE),
        )
    return approval_id


def insert_snapshot(
    db_path: Path, account_id: str, day: date, total_asset: float
) -> None:
    """그날의 자산 스냅샷 한 행을 넣는다. 적지 않은 칸은 0이다. DB를 만들지 않는다."""
    with closing(sqlite3.connect(f"file:{db_path}?mode=rw", uri=True)) as conn, conn:
        conn.execute(
            "INSERT INTO treasury_daily_snapshots"
            " (account_id, snapshot_date, total_asset) VALUES (?, ?, ?)",
            (account_id, day.isoformat(), total_asset),
        )


def ante_src_dir() -> Path:
    """``ante`` 패키지를 담은 디렉터리(설정을 풀지 않고 위치만 찾는다)."""
    spec = importlib.util.find_spec("ante")
    if spec is None or spec.origin is None:
        raise HarnessError("ante 패키지를 찾을 수 없다")
    return Path(spec.origin).resolve().parent.parent


def installed_ante() -> Path | None:
    """``ANTE_E2E_INSTALLED_BIN``이 가리키는 디렉터리의 ``ante``. 없으면 ``None``.

    변수가 있는데 비었거나 그 자리에 ``ante``가 없으면 멈춘다. 저장소의 소스로
    물러나면 설치된 것을 돌지 않고도 통과하기 때문이다.
    """
    value = os.environ.get(INSTALLED_BIN_ENV)
    if value is None:
        return None
    ante = Path(value).absolute() / "ante"
    if not value or not ante.is_file():
        raise HarnessError(f"{INSTALLED_BIN_ENV}={value!r}에 ante가 없다")
    return ante


class PendingCli:
    """기다리지 않고 띄운 CLI 하나. 끝나지 않은 채 시나리오가 끝나면 정리가 끝낸다."""

    def __init__(
        self,
        proc: subprocess.Popen[str],
        argv: tuple[str, ...],
        recorder: RunRecorder | None,
    ) -> None:
        self.proc = proc
        self.argv = argv
        self._recorder = recorder
        self._started = time.monotonic()
        self._output: tuple[str, str] | None = None

    def alive(self) -> bool:
        return self.proc.poll() is None

    def result(
        self, *, expect_failure: bool = False, timeout: float = CLI_TIMEOUT_SECONDS
    ) -> CliResult:
        """끝나기를 ``timeout``초까지 기다려 ``run_json_command``와 같게 판정한다."""
        if self._output is None:
            try:
                self._output = self.proc.communicate(timeout=timeout)
            except BaseException as exc:
                if self._recorder is not None:
                    elapsed = time.monotonic() - self._started
                    self._recorder.record_cli(
                        self.argv, None, None, elapsed, expect_failure
                    )
                _mask_timeout(exc, self.argv)
                raise
        stdout, stderr = self._output
        assert self.proc.returncode is not None
        return judge_json_command(
            self.argv,
            self.proc.returncode,
            stdout,
            stderr,
            recorder=self._recorder,
            seconds=time.monotonic() - self._started,
            expect_failure=expect_failure,
        )


def json_lines(data: bytes) -> list[dict[str, Any]]:
    """끝난 줄을 JSON 객체로 읽는다. 쓰는 도중인 마지막 줄은 뺀다.

    끝난 줄이 JSON 객체가 아니면 ``ValueError``다. 빈 줄은 건너뛴다.
    """
    lines: list[dict[str, Any]] = []
    for raw in data.split(b"\n")[:-1]:
        if not raw.strip():
            continue
        line = json.loads(raw)
        if not isinstance(line, dict):
            raise ValueError("줄이 JSON 객체가 아니다")
        lines.append(line)
    return lines


class StreamCli:
    """표준 입력과 출력으로 JSON 줄을 주고받는 CLI 하나.

    끝내는 것은 명령이나 데몬이다. 시나리오는 ``finish``로 그 끝을 확인하고, 그때
    기록에 남는다. 끝나지 않은 채 시나리오가 끝나면 정리가 끝낸다.
    """

    def __init__(
        self,
        proc: subprocess.Popen[str],
        argv: tuple[str, ...],
        recorder: RunRecorder | None,
        stdout_path: Path,
        stderr_path: Path,
    ) -> None:
        self.proc = proc
        self.argv = argv
        self.stdout_path = stdout_path
        self.stderr_path = stderr_path
        self._recorder = recorder
        self._started = time.monotonic()

    def send(self, message: dict[str, Any]) -> None:
        """한 줄을 보낸다."""
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write(json.dumps(message) + "\n")
            self.proc.stdin.flush()
        except OSError as exc:
            raise CliCallError(self._describe("줄을 보내지 못했다")) from exc

    def wait_line(
        self, match: Callable[[dict[str, Any]], bool], *, seconds: float
    ) -> dict[str, Any]:
        """처음부터 받은 줄 가운데 ``match``가 참인 첫 줄을 기한까지 기다린다.

        기한이 지나거나, 그런 줄이 없이 명령이 끝나거나, JSON 객체가 아닌 줄이
        나오면 실패다.
        """
        ended = False

        def _find() -> dict[str, Any] | None:
            nonlocal ended
            ended = self.proc.poll() is not None
            try:
                lines = json_lines(self.stdout_path.read_bytes())
            except ValueError as exc:
                text = self._describe("stdout의 줄이 JSON 객체가 아니다")
                raise CliCallError(text) from exc
            return next((line for line in lines if match(line)), None)

        line = wait_until(
            _find,
            lambda found: found is not None or ended,
            seconds=seconds,
            interval=POLL_SECONDS,
        )
        if line is not None:
            return line
        why = "없이 스트림이 끝났다" if ended else f"{seconds:g}초 안에 오지 않았다"
        raise CliCallError(self._describe(f"기다린 줄이 {why}"))

    def finish(self, *, timeout: float = CLI_TIMEOUT_SECONDS) -> None:
        """스스로 끝나기를 기다려 기록한다. 종료 코드가 0이 아니면 실패다."""
        try:
            returncode = self.proc.wait(timeout=timeout)
        except BaseException as exc:
            self._record(None)
            _mask_timeout(exc, self.argv)
            raise
        self._record(returncode)
        if returncode != 0:
            raise CliCallError(self._describe("스트림이 0이 아닌 코드로 끝났다"))

    def _record(self, returncode: int | None) -> None:
        if self._recorder is not None:
            elapsed = time.monotonic() - self._started
            self._recorder.record_cli(self.argv, returncode, None, elapsed, False)

    def _describe(self, headline: str) -> str:
        return _describe_call(
            headline,
            self.argv,
            self.proc.poll(),
            self.stdout_path.read_text(encoding="utf-8", errors="replace"),
            self.stderr_path.read_text(encoding="utf-8", errors="replace"),
        )


@dataclass
class _Boot:
    """``start`` 한 번: 데몬 로그에서의 시작 위치와 준비까지 갔는가."""

    offset: int
    ready: bool = False


@dataclass(frozen=True)
class _Spawned:
    """띄운 데몬 하나. ``pid_before``는 띄우기 직전의 PID 파일의 값이다."""

    proc: subprocess.Popen[bytes]
    boot: _Boot
    step: dict[str, Any] | None
    started: float
    pid_before: str | None


class DaemonHarness:
    """임시 루트 하나와 그 아래에서 도는 CLI·데몬 하위 프로세스."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.config_dir = root / "config"
        self.home_dir = root / "home"
        self.work_dir = root / "work"
        self.logs_dir = root / "logs"
        run_dir = self.config_dir / "run"
        self.socket_path = run_dir / "ante.sock"
        self.pid_path = run_dir / "ante.pid"
        self.starting_path = run_dir / ".starting"
        self.daemon_log_path = self.logs_dir / "daemon.log"
        self.net_log_path = root / "net-attempts.jsonl"
        self.net_marker_path = root / "netguard-pids"
        self.origin_log_path = root / "ante-origins.jsonl"
        self.mock_live_marker_path = root / "mock-live-pids"
        self.cancel_gate_dir = root / "cancel-gate"
        self.cancel_gate_marker_path = root / "cancel-gate-pids"
        self.order_gate_dir = root / "order-gate"
        self.order_gate_marker_path = root / "order-gate-pids"
        self.lost_answer_dir = root / "lost-answer"
        self.lost_answer_marker_path = root / "lost-answer-pids"
        self.settle_gate_dir = root / "settle-gate"
        self.settle_gate_marker_path = root / "settle-gate-pids"
        self.kill_gate_dir = root / "kill-gate"
        self.clock_marker_path = root / "clock-shift-pids"
        self.dead_db_dir = root / "dead-db"
        self.allow_mock_live = False
        self.cancel_gate = False
        self.order_gate = False
        self.lose_answers = False
        self.settle_gate = False
        self.token: str | None = None
        self.proc: subprocess.Popen[bytes] | None = None
        self._spawned: list[subprocess.Popen[Any]] = []
        self._reaped: set[int] = set()
        self._cleaned = False
        self.daemon_pid: int | None = None
        self._log_file: IO[bytes] | None = None
        self._final_diagnostics: str | None = None
        self.recorder: RunRecorder | None = None
        self.db_path = self.config_dir / "db" / "ante.db"
        self.findings: list[judges.Finding] = []
        self._boots: list[_Boot] = []
        self._kill_at: str | None = None
        self._clock_shift: float | None = None
        self._expected_logs: list[judges.LogExpectation] = []
        self._expected_gaps: list[judges.GapExpectation] = []

    @classmethod
    def create(cls) -> DaemonHarness:
        root = Path(tempfile.mkdtemp(prefix="ante-e2e-", dir="/tmp"))
        harness = cls(root)
        try:
            for path in (
                harness.config_dir,
                harness.home_dir,
                harness.work_dir,
                harness.logs_dir,
                harness.cancel_gate_dir,
                harness.order_gate_dir,
                harness.lost_answer_dir,
                harness.settle_gate_dir,
            ):
                path.mkdir()
            size = len(os.fsencode(harness.socket_path))
            if size > SOCKET_PATH_MAX_BYTES:
                raise HarnessError(
                    f"소켓 경로가 {size}바이트로 상한 {SOCKET_PATH_MAX_BYTES}바이트를"
                    f" 넘는다: {harness.socket_path}"
                )
        except BaseException:
            shutil.rmtree(root)
            raise
        record_dir = os.environ.get(RECORD_DIR_ENV)
        if record_dir:
            harness.recorder = RunRecorder(root, Path(record_dir))
            _RECORDERS[str(harness.config_dir)] = harness.recorder
        return harness

    def env(self) -> dict[str, str]:
        """하위 프로세스의 환경. ``os.environ``을 복사하지 않는다.

        ``allow_mock_live``이면 ``(mock, live)`` 계좌를 여는 테스트 주입을,
        ``cancel_gate``와 ``order_gate``이면 mock 브로커의 취소와 주문의 제출을,
        ``lose_answers``이면 접수한 주문의 답을 버리는 끼움을,
        ``settle_gate``이면 정산의 발행을 붙드는 끼움(``cancel_gate.py``)을,
        ``set_clock`` 뒤에는 시계를 옮기는 끼움(``clock_shift.py``)을 켠다.
        설치된 ``ante``로 돌 때는 저장소의 소스를 경로에 넣지 않는다.
        """
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home_dir),
            "ANTE_CONFIG_DIR": str(self.config_dir),
            "ANTE_TOKEN_FILE": str(self.root / "no-token"),
            "PYTHONPATH": os.pathsep.join([str(ante_src_dir()), str(NETGUARD_DIR)]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "LC_ALL": "C.UTF-8",
            "PYTHONIOENCODING": "utf-8",
            NETGUARD_LOG_ENV: str(self.net_log_path),
            NETGUARD_MARKER_ENV: str(self.net_marker_path),
        }
        if installed_ante() is not None:
            env["PYTHONPATH"] = str(NETGUARD_DIR)
            env[ORIGIN_LOG_ENV] = str(self.origin_log_path)
        if self.allow_mock_live:
            env[MOCK_LIVE_ENV] = "1"
            env[MOCK_LIVE_MARKER_ENV] = str(self.mock_live_marker_path)
        if self.cancel_gate:
            env[CANCEL_GATE_ENV] = str(self.cancel_gate_dir)
            env[CANCEL_GATE_MARKER_ENV] = str(self.cancel_gate_marker_path)
        if self.order_gate:
            env[cancel_gate.ORDER_GATE_ENV] = str(self.order_gate_dir)
            env[cancel_gate.ORDER_MARKER_ENV] = str(self.order_gate_marker_path)
        if self.lose_answers:
            env[cancel_gate.LOSE_ENV] = str(self.lost_answer_dir)
            env[cancel_gate.LOSE_MARKER_ENV] = str(self.lost_answer_marker_path)
        if self.settle_gate:
            env[cancel_gate.SETTLE_GATE_ENV] = str(self.settle_gate_dir)
            env[cancel_gate.SETTLE_MARKER_ENV] = str(self.settle_gate_marker_path)
        if self._clock_shift is not None:
            env[clock_shift.SHIFT_ENV] = repr(self._clock_shift)
            env[clock_shift.MARKER_ENV] = str(self.clock_marker_path)
        if self.token is not None:
            env["ANTE_MEMBER_TOKEN"] = self.token
        return env

    def cli_argv(self, *args: str) -> list[str]:
        ante = installed_ante()
        command = [sys.executable, "-m", "ante"] if ante is None else [str(ante)]
        return [*command, "--format", "json", *args]

    def _env_as(self, token: str | None) -> dict[str, str]:
        env = self.env()
        return env if token is None else env | {"ANTE_MEMBER_TOKEN": token}

    def cli(
        self, *args: str, expect_failure: bool = False, token: str | None = None
    ) -> Any:
        """CLI를 JSON 형식으로 부르고 출력을 돌려준다. ``token``은 이 호출에만 쓴다."""
        result = run_json_command(
            self.cli_argv(*args),
            env=self._env_as(token),
            cwd=self.work_dir,
            expect_failure=expect_failure,
        )
        return result.payload

    def outcome(
        self, *args: str, expect_failure: bool = False, token: str | None = None
    ) -> str:
        """CLI를 부르고 성공이면 ``ok``, 실패면 오류 코드를 준다.

        기대와 달라도 예외를 내지 않으므로 값은 끝의 단언에 넣는다(버리면 구조 테스트가
        잡는다). ``expect_failure``는 정상의 제품에서 기대하는 쪽이고 기록에만 남는다.
        JSON 객체가 아닌 출력, 코드가 없는 실패, 시간 초과는 예외다.
        """
        result, _ = _run_recorded(
            self.cli_argv(*args),
            env=self._env_as(token),
            cwd=self.work_dir,
            expect_failure=expect_failure,
        )
        return outcome_of(result)

    def add_unknown_approval(self) -> str:
        """유형이 목록 밖인 대기 결재를 DB에 직접 넣고 id를 준다(CLI로는 만들 수 없다).

        쓰기가 데몬과 겹치지 않게 데몬이 떠 있으면 거부한다. 표는 제품이 만든다.
        """
        self._refuse_while_up("DB에 행을 넣지 않는다")
        self.cli("approval", "list")
        return insert_unknown_approval(self.db_path)

    def add_snapshot(self, account_id: str, day: date, total_asset: float) -> None:
        """그날의 자산 스냅샷을 DB에 직접 넣는다. 데몬이 떠 있으면 거부한다.

        표는 제품이 만든다. 데몬이 한 번 뜬 뒤에 부른다.
        """
        self._refuse_while_up("DB에 행을 넣지 않는다")
        insert_snapshot(self.db_path, account_id, day, total_asset)

    def set_clock(self, at: datetime) -> None:
        """이 뒤에 띄우는 CLI와 데몬의 시계를 옮긴다. 지금이 ``at``이 된다.

        시계는 그 뒤로 실제의 빠르기로 간다. 이미 뜬 데몬의 시계는 바꿀 수 없으므로
        데몬이 떠 있으면 거부한다. 재기동은 ``stop``, ``set_clock``, ``start``로 한다.
        """
        self._refuse_while_up("시계를 옮기지 않는다")
        self._clock_shift = (at - datetime.now(UTC)).total_seconds()

    def now(self) -> datetime:
        """지금 띄우는 하위 프로세스의 시계가 가리킬 시각(UTC)."""
        return datetime.now(UTC) + timedelta(seconds=self._clock_shift or 0.0)

    def _refuse_while_up(self, what: str) -> None:
        if self.proc is not None and self.proc.poll() is None:
            raise HarnessError(f"데몬이 떠 있는 동안에는 {what}")

    def spawn_cli(self, *args: str) -> PendingCli:
        """CLI를 JSON 형식으로 띄우고 끝나기를 기다리지 않는다.

        새 세션으로 띄워 정리 목록에 넣는다 — 시나리오가 실패해도 ``cleanup``이 그
        프로세스 그룹을 끝낸다. 판정과 기록은 ``PendingCli.result``가 한다.
        """
        argv = self.cli_argv(*args)
        proc = subprocess.Popen(
            argv,
            env=self.env(),
            cwd=self.work_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            start_new_session=True,
        )
        self._spawned.append(proc)
        return PendingCli(proc, tuple(argv), self.recorder)

    def open_stream(self, *args: str) -> StreamCli:
        """JSON 줄을 주고받는 CLI를 띄운다. 입력은 파이프, 출력은 루트 아래의 파일이다.

        ``spawn_cli``처럼 새 세션으로 띄워 정리 목록에 넣는다.
        """
        argv = self.cli_argv(*args)
        stem = f"stream-{len(self._spawned)}"
        stdout_path, stderr_path = self.root / f"{stem}.out", self.root / f"{stem}.err"
        with open(stdout_path, "wb") as out, open(stderr_path, "wb") as err:
            proc = subprocess.Popen(
                argv,
                env=self.env(),
                cwd=self.work_dir,
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=err,
                text=True,
                encoding="utf-8",
                start_new_session=True,
            )
        self._spawned.append(proc)
        return StreamCli(proc, tuple(argv), self.recorder, stdout_path, stderr_path)

    def init(self) -> dict[str, Any]:
        payload = self.cli("init")
        self.token = payload["token"]
        return payload

    def expect_log(
        self,
        logger: str,
        level: str,
        pattern: str,
        *,
        times: int = 1,
        traceback: bool = False,
        exception: str = "",
    ) -> None:
        """이 시나리오가 일부러 내는 오류를 적는다. 문구의 전체와 횟수가 맞아야 한다.

        ``traceback``이면 ``exception``에 예외의 이름을 적어야 하고 그것도 맞아야 한다.
        """
        self._expected_logs.append(
            judges.LogExpectation(logger, level, pattern, times, traceback, exception)
        )

    def expect_gap(
        self, rule: str, key: str, left: float | str, right: float | str, reason: str
    ) -> None:
        """이 시나리오가 아는 등식의 어긋남을 두 값까지 적는다. 쓰이지 않으면 실패다."""
        self._expected_gaps.append(
            judges.GapExpectation(rule, key, left, right, reason)
        )

    def start(self, *, kill_at: str | None = None) -> float:
        """``system start``로 데몬을 띄우고 준비를 기다린다. 걸린 초를 돌려준다.

        데몬 로그는 첫 기동에서 새로 쓰고 그 뒤로는 이어 쓴다. 이전 핸들은 닫는다.
        ``kill_at``(``KILL_SITES``의 하나)이면 그 자리에서 죽는 주입을 이 기동에만
        싣는다. 붙든 것을 놓아 죽게 하는 것은 ``wait_killed``다.
        """
        spawned = self._spawn_daemon(kill_at)
        deadline = spawned.started + READY_DEADLINE_SECONDS
        while True:
            returncode = spawned.proc.poll()
            if returncode is not None:
                raise HarnessError(
                    f"데몬이 준비 전에 끝났다(래퍼 종료 코드 {returncode})\n"
                    + self.diagnostics()
                )
            pid = read_pid_value(self.pid_path)
            starting = self.starting_path.exists()
            sock = self.socket_path.exists()
            if is_ready(spawned.pid_before, pid, starting=starting, sock=sock):
                break
            if time.monotonic() >= deadline:
                raise HarnessError(
                    f"데몬이 {READY_DEADLINE_SECONDS:g}초 안에 준비되지 않았다\n"
                    + self.diagnostics()
                )
            time.sleep(POLL_SECONDS)
        assert pid is not None
        self.daemon_pid = int(pid)
        self.cli("bot", "list")
        self._check_origins(self.daemon_pid)
        self._check_holds()
        self._check_kill_gate(kill_at)
        self._check_clock()
        spawned.boot.ready = True
        ready = time.monotonic() - spawned.started
        if spawned.step is not None:
            spawned.step["ok"] = True
            spawned.step["ready_seconds"] = ready
        return ready

    def start_failing(self) -> int:
        """준비되지 못하고 끝날 기동을 띄워 래퍼의 종료 코드를 돌려준다."""
        spawned = self._spawn_daemon(None)
        try:
            return spawned.proc.wait(timeout=READY_DEADLINE_SECONDS)
        except subprocess.TimeoutExpired as exc:
            raise HarnessError(
                f"실패할 기동이 {READY_DEADLINE_SECONDS:g}초 안에 끝나지 않았다\n"
                + self.diagnostics()
            ) from exc

    def _spawn_daemon(self, kill_at: str | None) -> _Spawned:
        """``system start``를 띄운다. 준비도 끝도 기다리지 않는다."""
        if self.token is None:
            raise HarnessError("init 전에는 데몬을 띄울 수 없다")
        if self.proc is not None and self.proc.poll() is None:
            raise HarnessError("이전 데몬의 래퍼가 아직 끝나지 않았다")
        self._check_origins()
        env = self.env()
        if kill_at is not None:
            env |= self._kill_env(kill_at)
        self._kill_at = kill_at
        self._close_log()
        self._log_file = open(self.daemon_log_path, "ab" if self._boots else "wb")
        boot = _Boot(offset=self.daemon_log_path.stat().st_size)
        self._boots.append(boot)
        step = self.recorder.begin_start() if self.recorder is not None else None
        before = read_pid_value(self.pid_path)
        started = time.monotonic()
        self.proc = subprocess.Popen(
            self.cli_argv("system", "start"),
            env=env,
            cwd=self.work_dir,
            stdin=subprocess.DEVNULL,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self._spawned.append(self.proc)
        return _Spawned(self.proc, boot, step, started, before)

    def _kill_env(self, site: str) -> dict[str, str]:
        """그 자리에서 죽는 주입을 켜는 환경. 하네스마다 한 번만 쓴다."""
        if site not in KILL_SITES:
            raise HarnessError(f"모르는 강제 종료의 자리: {site!r}")
        if self.kill_gate_dir.exists():
            raise HarnessError("강제 종료의 주입은 하네스마다 한 번만 싣는다")
        self.kill_gate_dir.mkdir()
        return {
            kill_gate.GATE_ENV: str(self.kill_gate_dir),
            kill_gate.SITE_ENV: site,
        }

    def _kill_gate_lines(self, name: str) -> list[str]:
        path = self.kill_gate_dir / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def _check_holds(self) -> None:
        """취소와 주문의 제출과 정산을 붙드는 끼움이 켠 것만 데몬에 실렸는가."""
        for name, on, pids in (
            ("취소를 붙드는 끼움", self.cancel_gate, self.cancel_gate_pids()),
            ("주문의 제출을 붙드는 끼움", self.order_gate, self.order_gate_pids()),
            ("제출의 답을 버리는 끼움", self.lose_answers, self.lost_answer_pids()),
            ("정산의 발행을 붙드는 끼움", self.settle_gate, self.settle_gate_pids()),
        ):
            loaded = self.daemon_pid in pids
            if on and not loaded:
                raise HarnessError(
                    f"{name}이 데몬에 실리지 않았다\n" + self.diagnostics()
                )
            if loaded and not on:
                raise HarnessError(f"켜지 않은 {name}이 데몬에 실렸다")

    def _check_kill_gate(self, kill_at: str | None) -> None:
        """주입을 켠 기동의 데몬에만 주입이 실렸는가."""
        loaded = str(self.daemon_pid) in self._kill_gate_lines(kill_gate.PIDS)
        if kill_at is not None and not loaded:
            raise HarnessError(
                "강제 종료의 주입이 데몬에 실리지 않았다\n" + self.diagnostics()
            )
        if kill_at is None and loaded:
            raise HarnessError("켜지 않은 강제 종료의 주입이 데몬에 실렸다")

    def _clock_marks(self) -> list[tuple[int, float]]:
        """시계를 옮긴 하위 프로세스가 적은 (pid, 차이). 적은 차례대로다."""
        if not self.clock_marker_path.exists():
            return []
        text = self.clock_marker_path.read_text(encoding="utf-8")
        marks = (line.split() for line in text.splitlines())
        return [(int(pid), float(shift)) for pid, shift in marks]

    def clock_pids(self) -> set[int]:
        """시계를 옮기는 끼움이 설치를 마친 하위 프로세스의 pid."""
        return {pid for pid, _ in self._clock_marks()}

    def _check_clock(self) -> None:
        """데몬의 시계가 정한 만큼 옮겨졌는가. 정하지 않았으면 그대로여야 한다.

        pid가 다시 쓰일 수 있어 그 pid의 마지막 줄을 본다.
        """
        loaded = dict(self._clock_marks()).get(self.daemon_pid or 0)
        if loaded == self._clock_shift:
            return
        if self._clock_shift is None:
            raise HarnessError("정하지 않은 시계의 끼움이 데몬에 실렸다")
        if loaded is None:
            raise HarnessError(
                "시계를 옮기는 끼움이 데몬에 실리지 않았다\n" + self.diagnostics()
            )
        raise HarnessError(
            f"데몬이 옮긴 시계의 차이가 다르다: {loaded} (기대 {self._clock_shift})"
        )

    def wait_killed(self) -> None:
        """첫 체결의 입구에 붙들린 데몬을 놓고, 정한 자리에서 죽은 것을 확인한다."""
        site, proc = self._kill_at, self.proc
        if site is None or proc is None:
            raise HarnessError("강제 종료의 주입을 켜고 띄운 데몬이 없다")
        wait_until(
            lambda: self._kill_gate_lines(kill_gate.HELD) or proc.poll() is not None,
            bool,
            seconds=KILL_HELD_SECONDS,
            interval=POLL_SECONDS,
        )
        if self._kill_gate_lines(kill_gate.HELD) != [str(self.daemon_pid)]:
            raise HarnessError(
                "데몬이 첫 체결의 입구에 한 번 붙들리지 않았다\n" + self.diagnostics()
            )
        (self.kill_gate_dir / kill_gate.RELEASE).touch()
        expired = self.kill_gate_dir / kill_gate.EXPIRED
        wait_until(
            lambda: proc.poll() is not None or expired.exists(),
            bool,
            seconds=KILL_WAIT_SECONDS,
            interval=POLL_SECONDS,
        )
        try:
            check_killed(
                pid=self.daemon_pid,
                site=site,
                killed=self._kill_gate_lines(kill_gate.KILLED),
                expired=expired.exists(),
                returncode=proc.poll(),
            )
        except HarnessError as exc:
            raise HarnessError(f"{exc}\n{self.diagnostics()}") from exc
        self._kill_at = None
        if self.recorder is not None:
            self.recorder.record_kill()

    def dead_db(self) -> Path:
        """죽은 데몬이 남긴 DB와 WAL의 사본. 원본을 열면 복구를 대신하게 된다."""
        if self.proc is None or self.proc.poll() is None:
            raise HarnessError("끝난 데몬이 없다")
        self.dead_db_dir.mkdir()
        for suffix in ("", "-wal"):
            name = self.db_path.name + suffix
            shutil.copyfile(self.db_path.with_name(name), self.dead_db_dir / name)
        return self.dead_db_dir / self.db_path.name

    def last_boot_records(self) -> list[judges.LogRecord]:
        """마지막 기동의 로그의 기록. 구간은 공통 판정과 같은 가름이다."""
        return judges.parse_log(self._log_segments()[-1].text)

    def _check_origins(self, daemon_pid: int | None = None) -> None:
        """설치된 ``ante``로 돌 때, 하위 프로세스가 적은 자리가 모두 그 환경의 밑인가.

        데몬을 띄우기 전에는 앞선 CLI의 줄이, 띄운 뒤에는 데몬의 줄이 있어야 한다.
        """
        ante = installed_ante()
        if ante is None:
            return
        entries = self._origin_entries()
        if not entries:
            raise HarnessError("하위 프로세스가 푼 ante의 자리로 적힌 줄이 없다")
        installed = ante.parent.parent.resolve()
        outside = [
            entry
            for entry in entries
            if entry[1] is None
            or not Path(entry[1]).resolve().is_relative_to(installed)
        ]
        if outside:
            raise HarnessError(f"ante가 설치된 환경의 밖에서 왔다: {outside}")
        if daemon_pid is not None and daemon_pid not in {pid for pid, _ in entries}:
            raise HarnessError(f"데몬이 적은 ante의 자리가 없다: pid {daemon_pid}")

    def _origin_entries(self) -> list[tuple[int, str | None]]:
        """하위 프로세스가 적은 (pid, ``ante``의 자리). 깨진 줄이 있으면 멈춘다."""
        if not self.origin_log_path.exists():
            return []
        entries: list[tuple[int, str | None]] = []
        text = self.origin_log_path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), start=1):
            try:
                entry = json.loads(line)
                pid, origin = entry["pid"], entry["origin"]
            except (ValueError, KeyError, TypeError) as exc:
                raise HarnessError(
                    f"ante의 자리를 적은 기록의 {number}번째 줄이 깨졌다: {line!r}"
                ) from exc
            entries.append((pid, origin))
        return entries

    def stop(self) -> int:
        """``system stop`` 뒤 래퍼가 끝나기를 기다려 그 종료 코드를 돌려준다."""
        if self.proc is None:
            raise HarnessError("띄운 데몬이 없다")
        self.cli("system", "stop")
        try:
            return self.proc.wait(timeout=STOP_WAIT_SECONDS)
        except subprocess.TimeoutExpired as exc:
            raise HarnessError(
                f"system stop 뒤 {STOP_WAIT_SECONDS:g}초 안에 래퍼가 끝나지 않았다\n"
                + self.diagnostics()
            ) from exc

    def restart(self) -> float:
        """같은 루트에서 ``system stop`` → ``system start`` → 준비 대기.

        래퍼가 0으로 끝나지 않으면 멈춘다. 로그는 이어 쓴다. 준비에 걸린 초를 돌려준다.
        """
        returncode = self.stop()
        if returncode != 0:
            raise HarnessError(
                f"재기동 전 system stop의 래퍼가 {returncode}로 끝났다\n"
                + self.diagnostics()
            )
        return self.start()

    def _close_log(self) -> None:
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None

    def guarded_pids(self) -> set[int]:
        if not self.net_marker_path.exists():
            return set()
        text = self.net_marker_path.read_text(encoding="utf-8")
        return {int(line) for line in text.split()}

    def mock_live_pids(self) -> set[int]:
        """``(mock, live)`` 주입이 판정을 바꾼 하위 프로세스의 pid."""
        if not self.mock_live_marker_path.exists():
            return set()
        text = self.mock_live_marker_path.read_text(encoding="utf-8")
        return {int(line) for line in text.split()}

    def cancel_gate_pids(self) -> set[int]:
        """취소를 붙드는 끼움이 감싸기를 마친 하위 프로세스의 pid."""
        return {int(line) for line in _filled_lines(self.cancel_gate_marker_path)}

    def order_gate_pids(self) -> set[int]:
        """주문의 제출을 붙드는 끼움이 감싸기를 마친 하위 프로세스의 pid."""
        return {int(line) for line in _filled_lines(self.order_gate_marker_path)}

    def lost_answer_pids(self) -> set[int]:
        """제출의 답을 버리는 끼움이 감싸기를 마친 하위 프로세스의 pid."""
        return {int(line) for line in _filled_lines(self.lost_answer_marker_path)}

    def lost_answers(self) -> list[str]:
        """접수됐으나 답을 버린 주문의 줄(pid와 주문번호)."""
        return _filled_lines(self.lost_answer_dir / CANCEL_GATE_ENTERED)

    def keep_answers(self) -> None:
        """그 뒤의 제출은 답을 받게 한다(여러 번 불러도 같다)."""
        (self.lost_answer_dir / CANCEL_GATE_RELEASE).touch()

    def settle_gate_pids(self) -> set[int]:
        """정산의 발행을 붙드는 끼움이 감싸기를 마친 하위 프로세스의 pid."""
        return {int(line) for line in _filled_lines(self.settle_gate_marker_path)}

    def cancel_entries(self) -> list[str]:
        """끼움에 들어온 취소의 줄(pid와 주문 번호). 붙든 것과 지난 것을 모두 센다."""
        return _filled_lines(self.cancel_gate_dir / CANCEL_GATE_ENTERED)

    def order_entries(self) -> list[str]:
        """끼움에 들어온 제출의 줄(pid와 받은 인자). 붙든 것과 지난 것을 모두 센다."""
        return _filled_lines(self.order_gate_dir / CANCEL_GATE_ENTERED)

    def settle_entries(self) -> list[str]:
        """끼움에 들어온 발행의 줄(pid와 체결). 붙든 것과 지난 것을 모두 센다."""
        return _filled_lines(self.settle_gate_dir / CANCEL_GATE_ENTERED)

    def cancel_released(self) -> bool:
        return (self.cancel_gate_dir / CANCEL_GATE_RELEASE).exists()

    def release_cancels(self) -> None:
        """붙든 취소를 풀고, 그 뒤의 취소도 곧바로 지나게 한다(여러 번 불러도 같다)."""
        self.cancel_gate_dir.mkdir(parents=True, exist_ok=True)
        (self.cancel_gate_dir / CANCEL_GATE_RELEASE).touch()

    def order_released(self) -> bool:
        return (self.order_gate_dir / CANCEL_GATE_RELEASE).exists()

    def release_orders(self) -> None:
        """붙든 제출을 풀고, 그 뒤의 제출도 곧바로 지나게 한다(여러 번 불러도 같다)."""
        self.order_gate_dir.mkdir(parents=True, exist_ok=True)
        (self.order_gate_dir / CANCEL_GATE_RELEASE).touch()

    def settle_released(self) -> bool:
        return (self.settle_gate_dir / CANCEL_GATE_RELEASE).exists()

    def release_settlements(self) -> None:
        """붙든 발행을 풀고, 그 뒤의 발행도 곧바로 지나게 한다(여러 번 불러도 같다)."""
        self.settle_gate_dir.mkdir(parents=True, exist_ok=True)
        (self.settle_gate_dir / CANCEL_GATE_RELEASE).touch()

    def tracked_orders(self, bot_id: str, *, open_only: bool = True) -> int:
        """데몬 DB의 주문 추적기에서 그 봇의 주문 수(읽기 전용으로 연다).

        ``open_only``이면 열린 주문(``open``·``partially_filled``)만 센다.
        """
        uri = f"file:{self.db_path}?mode=ro"
        query = "SELECT COUNT(*) FROM order_tracker WHERE bot_id = ?"
        params: tuple[str, ...] = (bot_id,)
        if open_only:
            query += " AND status IN (?, ?)"
            params = (bot_id, *OPEN_ORDER_STATUSES)
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            row = conn.execute(query, params).fetchone()
        return int(row[0])

    def net_attempts(self) -> list[dict[str, Any]]:
        if not self.net_log_path.exists():
            return []
        lines = self.net_log_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def diagnostics(self) -> str:
        """데몬 로그의 꼬리와 접속 시도 기록."""
        if self._final_diagnostics is not None:
            return self._final_diagnostics
        parts = [f"root: {self.root}"]
        if self.daemon_log_path.exists():
            raw = self.daemon_log_path.read_bytes().decode("utf-8", "replace")
            tail = "\n".join(raw.splitlines()[-LOG_TAIL_LINES:])
            parts.append(f"--- daemon log (last {LOG_TAIL_LINES} lines)\n{tail}")
        if self.net_log_path.exists():
            parts.append(
                "--- net attempts\n" + self.net_log_path.read_text(encoding="utf-8")
            )
        return "\n".join(parts)

    def cleanup(self) -> None:
        """타이머를 끄고, 붙든 것을 풀고, 띄운 프로세스 그룹을 비우고, 루트를 지운다.

        붙듦을 먼저 푸는 것은 데몬의 종료가 붙든 호출을 기다리며 늦어지지 않게 하기
        위해서다. 띄운 CLI의 파이프도 닫는다(이미 끊겼어도 끝까지 간다). 한 번만 일한다
        — 다시 부르면 아무것도 하지 않고, 거둔 프로세스의 그룹에는 다시 신호를 보내지
        않는다(그 pid는 다른 프로세스에 다시 쓰였을 수 있다). 프로세스가 모두 끝나면
        루트를 지우기 전에 공통 판정을 ``findings``에 모은다 — 실패시키는 것은
        ``daemon`` fixture다.
        """
        signal.setitimer(signal.ITIMER_REAL, 0)
        if self._cleaned:
            return
        self._cleaned = True
        try:
            if self.cancel_gate and self.cancel_gate_dir.is_dir():
                with suppress(OSError):
                    self.release_cancels()
            if self.order_gate and self.order_gate_dir.is_dir():
                with suppress(OSError):
                    self.release_orders()
            if self.settle_gate and self.settle_gate_dir.is_dir():
                with suppress(OSError):
                    self.release_settlements()
            procs = list(self._spawned)
            if self.proc is not None and self.proc not in procs:
                procs.append(self.proc)
            for proc in procs:
                if id(proc) in self._reaped:
                    continue
                terminate_process_group(proc.pid, reap=proc.poll)
                proc.wait(timeout=GROUP_KILL_SECONDS)
                self._reaped.add(id(proc))
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        with suppress(OSError):
                            pipe.close()
            self._close_log()
            self.findings = self._judge()
        finally:
            self._close_log()
            _RECORDERS.pop(str(self.config_dir), None)
            if self.root.exists():
                try:
                    if self.recorder is not None:
                        self.recorder.net_attempts = self._count_net_attempts()
                    self._final_diagnostics = self.diagnostics()
                finally:
                    shutil.rmtree(self.root)

    def _log_segments(self) -> list[judges.LogSegment]:
        """데몬 로그를 기동마다의 구간으로 나눈다."""
        raw = self.daemon_log_path.read_bytes()
        ends = [boot.offset for boot in self._boots[1:]] + [len(raw)]
        return [
            judges.LogSegment(
                raw[boot.offset : end].decode("utf-8", "replace"), boot.ready
            )
            for boot, end in zip(self._boots, ends, strict=True)
        ]

    def _judge(self) -> list[judges.Finding]:
        """공통 판정. 한 번도 띄우지 않은 하네스는 판정하지 않는다."""
        if not self._boots:
            return []
        secrets = self.recorder.secrets if self.recorder is not None else set()
        return judges.judge(
            self._log_segments,
            self.db_path,
            logs=self._expected_logs,
            gaps=self._expected_gaps,
            hide=[*secrets, self.token or ""],
        )

    def _count_net_attempts(self) -> int | None:
        try:
            return len(self.net_attempts())
        except (OSError, ValueError):
            return None
