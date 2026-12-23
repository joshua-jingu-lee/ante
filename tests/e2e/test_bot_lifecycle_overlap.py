"""봇 수명주기의 겹침: 정지의 정리가 붙들린 동안 온 둘째 명령의 답과 끝의 상태 (#3719).

겹침은 시간이 아니라 상태로 만든다. 실전 꼴의 mock 계좌(체결되지 않는 지연 체결)에서
봇이 주문 하나를 연 뒤 정지를 기다리지 않고 띄우면, 정지의 정리가 그 주문을 취소하려다
틀의 끼움(``netguard/cancel_gate.py``)에 붙들린다. 붙들린 것은 끼움의 ``entered``의 한
줄과 봇의 멈춘 사유(``command``)로 확인한 뒤 둘째 명령을 넣는다. 둘째 명령이 감독자에
닿았음은 멈춘 사유의 바뀜으로 본다(``bot info``의 ``stop_reason`` — 생성 문서
bot-lifecycle 표 6의 멈춘 사유: 바라는 상태가 실행이거나 삭제 중이면 ``null``). 그 뒤와
풀기 직전에 겹침의 단언(``assert_held``)을 부르고 붙듦을 푼다. 모든 기다림은 기한이 있는
조건 대기다.

대조군: 시나리오마다 끝의 단언을 ``assert_outcome``에 모으고, 맞는 기대로 통과한 바로
뒤에 틀린 기대 하나로 같은 도우미가 실패함을 본다. 붙듦을 푼 뒤의 ``assert_held``도
실패해야 하고, 끼움 없이 건 정지에서는 겹침이 생기지 않는다(마지막 시나리오).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ante.bot.lifecycle import STEP_DEADLINE_SECONDS
from tests.e2e.harness import (
    DaemonHarness,
    PendingCli,
    adopt_strategy,
    check_held,
    run_json_command,
    wait_until,
)

STRATEGY_PATH = Path(__file__).resolve().parent / "strategies" / "limit_buy_once.py"
SYMBOL = "000001"
PRICE = 70000
ACCOUNT_ID = "liveoverlap"
BOT_ID = "e2e-overlap"
INITIAL_CASH = 1_000_000
BUDGET = 500_000
DELAY_POLLS = 1000
BALANCE_SYNC_SECONDS = 20.0
SUBMIT_SECONDS = 30.0
ENTERED_SECONDS = 30.0
STATE_SECONDS = 15.0
HOLD_SECONDS = 2.5
UPDATE_CHECKER_MODULE = "ante.update.checker"
CLEAN = {
    "cancelled": 1,
    "failed": 0,
    "lookup_failed": False,
    "incomplete": 0,
    "steps_failed": 0,
}


@dataclass(frozen=True)
class Held:
    """정리가 붙든 정지: 그 정지의 CLI와 붙듦이 보인 시각."""

    stop: PendingCli
    since: float

    def seconds(self) -> float:
        return time.monotonic() - self.since


def _info(daemon: DaemonHarness) -> dict[str, Any]:
    return dict(daemon.cli("bot", "info", BOT_ID)["data"])


def _has_reason(reason: str | None) -> Callable[[dict[str, Any]], bool]:
    return lambda info: "stop_reason" in info and info["stop_reason"] == reason


def _wait_reason(daemon: DaemonHarness, reason: str | None) -> dict[str, Any]:
    """멈춘 사유가 ``reason``이 되기를 기다린다. 기한을 넘기면 실패한다."""
    info = wait_until(lambda: _info(daemon), _has_reason(reason), seconds=STATE_SECONDS)
    assert _has_reason(reason)(info), f"멈춘 사유가 {reason!r}이 되지 않았다: {info}"
    return info


def _trades(daemon: DaemonHarness) -> list[str]:
    trades = daemon.cli("trade", "list", "--bot", BOT_ID)["data"]["trades"]
    return [str(t["status"]) for t in trades]


def assert_held(
    daemon: DaemonHarness, held: Held, info: dict[str, Any] | None = None
) -> None:
    """겹침의 단언: 취소 하나가 붙들려 있고 정지의 CLI가 살아 있고 봇이 정지 중이다.

    ``info``가 없으면 봇 정보를 새로 읽는다. 정리 단계의 기한을 넘겨 단계가 버려졌거나
    붙듦이 듣지 않아 차례로 지나갔으면 정지의 CLI가 이미 끝나 있어 실패한다.
    """
    where = (
        f"붙든 뒤 {held.seconds():.1f}초(정리 단계의 기한 {STEP_DEADLINE_SECONDS:g}초)"
    )
    entries = daemon.cancel_entries()
    released = daemon.cancel_released()
    stop_alive = held.stop.alive()
    if info is None:
        info = _info(daemon)
    check_held(
        entries=entries,
        released=released,
        stop_alive=stop_alive,
        status=str(info["status"]),
        where=where,
    )


def _release(daemon: DaemonHarness, held: Held, name: str) -> None:
    """붙든 시간을 출력에 남기고 붙듦을 푼다."""
    print(
        f"[{name}] 붙든 시간 {held.seconds():.1f}초"
        f" (정리 단계의 기한 {STEP_DEADLINE_SECONDS:g}초)"
    )
    daemon.release_cancels()


def assert_outcome(observed: dict[str, Any], expected: dict[str, Any]) -> None:
    """시나리오의 끝의 단언. 키가 같아야 하고 어긋난 칸을 모두 적어 실패한다."""
    assert observed.keys() == expected.keys(), (observed.keys(), expected.keys())
    wrong = {
        key: (observed[key], expected[key])
        for key in expected
        if observed[key] != expected[key]
    }
    assert not wrong, f"(관측, 기대)가 어긋난 칸: {wrong}"


def assert_outcome_rejects(
    observed: dict[str, Any], expected: dict[str, Any], flipped: dict[str, Any]
) -> None:
    """대조군: 기대의 칸마다 그 칸 하나만 뒤집은 기대로 ``assert_outcome``이 실패한다.

    ``flipped``는 모든 칸에 그 칸의 뜻을 뒤집는 값을 준다(빠진 칸이 없어야 한다).
    """
    assert flipped.keys() == expected.keys(), (flipped.keys(), expected.keys())
    for key, value in flipped.items():
        assert value != expected[key], f"칸 {key}의 뒤집은 값이 기대와 같다"
        try:
            assert_outcome(observed, {**expected, key: value})
        except AssertionError:
            continue
        raise AssertionError(f"칸 {key}만 뒤집은 기대로도 끝의 단언이 통과했다")


def assert_held_rejects(daemon: DaemonHarness, held: Held) -> None:
    """대조군: 붙듦을 푼 뒤에는 겹침의 단언이 실패한다."""
    with pytest.raises(AssertionError):
        assert_held(daemon, held)


def _create_account(daemon: DaemonHarness) -> None:
    prices_file = daemon.root / "prices.json"
    prices_file.write_text(
        json.dumps({"prices": {SYMBOL: PRICE}, "default_price": PRICE}),
        encoding="utf-8",
    )
    created = daemon.cli(
        "account",
        "create",
        "--broker-type",
        "mock",
        "--account-id",
        ACCOUNT_ID,
        "--name",
        "e2e lifecycle overlap",
        "--trading-mode",
        "live",
        "--broker-config",
        f"prices_file={prices_file}",
        "--broker-config",
        "fill_mode=delayed",
        "--broker-config",
        f"delay_polls={DELAY_POLLS}",
        "--broker-config",
        f"initial_cash={INITIAL_CASH}",
    )
    assert created["status"] == "ok", created


def _account_balance(daemon: DaemonHarness) -> float:
    status = daemon.cli("treasury", "status", "--account", ACCOUNT_ID)
    return float(status["data"]["account_balance"])


def _running_live_bot(daemon: DaemonHarness) -> str:
    """실전 꼴의 mock 계좌에서 주문 하나를 연 봇을 띄운다. 전략 ID를 돌려준다."""
    daemon.allow_mock_live = True
    daemon.init()
    _create_account(daemon)
    strategy_id = str(
        daemon.cli("strategy", "submit", str(STRATEGY_PATH))["data"]["strategy_id"]
    )
    daemon.start()
    assert daemon.daemon_pid in daemon.mock_live_pids()
    if daemon.cancel_gate:
        assert daemon.daemon_pid in daemon.cancel_gate_pids(), (
            "끼움이 데몬에 실리지 않았다"
        )
    else:
        assert daemon.cancel_gate_pids() == set()
    adopt_strategy(daemon, strategy_id)
    balance = wait_until(
        lambda: _account_balance(daemon),
        lambda value: value == INITIAL_CASH,
        seconds=BALANCE_SYNC_SECONDS,
    )
    assert balance == INITIAL_CASH
    daemon.cli(
        "bot",
        "create",
        "--name",
        "e2e lifecycle overlap",
        "--strategy",
        strategy_id,
        "--account",
        ACCOUNT_ID,
        "--interval",
        "10",
        "--id",
        BOT_ID,
    )
    daemon.cli("treasury", "set-balance", str(INITIAL_CASH), "--account", ACCOUNT_ID)
    daemon.cli("treasury", "allocate", BOT_ID, str(BUDGET), "--account", ACCOUNT_ID)
    started = daemon.cli("bot", "start", BOT_ID)
    assert started["data"]["bot"]["status"] == "running", started
    assert started["data"]["bot"]["trading_mode"] == "live", started
    tracked = wait_until(
        lambda: daemon.tracked_orders(BOT_ID),
        lambda count: count == 1,
        seconds=SUBMIT_SECONDS,
    )
    assert tracked == 1
    return strategy_id


def _held_stop(daemon: DaemonHarness) -> tuple[str, Held]:
    """봇을 띄우고 정지를 걸어, 그 정리가 열린 주문의 취소에서 붙들리게 한다."""
    daemon.cancel_gate = True
    strategy_id = _running_live_bot(daemon)
    stop = daemon.spawn_cli("bot", "stop", BOT_ID)
    entries = wait_until(
        daemon.cancel_entries, lambda lines: len(lines) >= 1, seconds=ENTERED_SECONDS
    )
    held = Held(stop, time.monotonic())
    assert len(entries) == 1, f"끼움에 든 취소가 한 줄이 아니다: {entries}"
    info = _info(daemon)
    assert info["stop_reason"] == "command", info
    assert_held(daemon, held, info)
    return strategy_id, held


def _stop_cleanup(result: Any) -> dict[str, Any]:
    return dict(result.payload["data"]["cleanup"])


def _code(result: Any) -> str | None:
    payload = result.payload
    return payload.get("code") if isinstance(payload, dict) else None


def _finish(daemon: DaemonHarness) -> None:
    assert daemon.stop() == 0
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []


def _expect_failure(daemon: DaemonHarness, *args: str) -> str | None:
    result = run_json_command(
        daemon.cli_argv(*args),
        env=daemon.env(),
        cwd=daemon.work_dir,
        expect_failure=True,
    )
    return _code(result)


def test_stop_and_remove_overlap(daemon: DaemonHarness) -> None:
    """정지의 정리 중에 온 삭제: 둘 다 성공하고 봇은 삭제된다.

    기대의 근거: 생성 문서 bot-lifecycle 표 7의 「정지 중」의 삭제의 칸(정지 중인 봇의
    삭제는 그 정지의 정리가 끝난 뒤 삭제의 단계로 잇는다 — 끝까지 밟으면 ``DELETED``)과
    「삭제 중」·「삭제됨」의 실행의 칸(``BOT_NOT_FOUND``),
    bot 03 「정지 때의 미체결 주문」(정리가 끝난 뒤 기다리던 호출자가 정리 결과와 함께
    답을 받는다)과 그 아래 「실행 중이거나 정지 중인 봇의 삭제는 정지와 삭제의 정리를 한
    정리로 센다」의 문장(취소한 주문 수와 단계의 실패와 미완은 더하고, 취소 실패·조회
    실패·건너뜀은 조회에 성공한 삭제의 취소 단계의 값으로 둔다 — 정지가 취소한 한 건에
    삭제의 취소 단계는 열린 주문이 없어 0을 더한다), BotManager의 「삭제한 id는 다시 쓸
    수 없다」, D-022(삭제는 되돌릴 수 없다).
    """
    strategy_id, held = _held_stop(daemon)
    remove = daemon.spawn_cli("bot", "remove", BOT_ID, "--yes")
    info = _wait_reason(daemon, None)
    assert remove.alive()
    assert_held(daemon, held, info)
    _release(daemon, held, "정지와 삭제")
    assert_held_rejects(daemon, held)

    stopped = held.stop.result(timeout=STATE_SECONDS)
    removed = remove.result(timeout=STATE_SECONDS)
    listed = daemon.cli("bot", "list")["data"]["bots"]
    observed = {
        "stop_cleanup": _stop_cleanup(stopped),
        "removed": removed.payload["data"]["removed"],
        "remove_cleanup": _stop_cleanup(removed),
        "status_code": _expect_failure(daemon, "bot", "status", BOT_ID),
        "start_code": _expect_failure(daemon, "bot", "start", BOT_ID),
        "listed": [b["bot_id"] for b in listed],
        "create_code": _expect_failure(
            daemon,
            "bot",
            "create",
            "--name",
            "e2e again",
            "--strategy",
            strategy_id,
            "--account",
            ACCOUNT_ID,
            "--id",
            BOT_ID,
        ),
        "trades": _trades(daemon),
        "open_orders": daemon.tracked_orders(BOT_ID),
    }
    expected = {
        "stop_cleanup": CLEAN,
        "removed": True,
        "remove_cleanup": CLEAN,
        "status_code": "BOT_NOT_FOUND",
        "start_code": "BOT_NOT_FOUND",
        "listed": [],
        "create_code": "BOT_ALREADY_EXISTS",
        "trades": ["cancelled"],
        "open_orders": 0,
    }
    assert_outcome(observed, expected)
    assert_outcome_rejects(
        observed,
        expected,
        {
            "stop_cleanup": {**CLEAN, "cancelled": 0},
            "removed": False,
            "remove_cleanup": {**CLEAN, "incomplete": 1},
            "status_code": "BOT_STATE_CONFLICT",
            "start_code": "ACCOUNT_SUSPENDED",
            "listed": [BOT_ID],
            "create_code": "VALIDATION_ERROR",
            "trades": ["filled"],
            "open_orders": 1,
        },
    )
    _finish(daemon)


def test_start_stop_start_while_stopping(daemon: DaemonHarness) -> None:
    """정지의 정리 중에 시작, 정지, 시작을 연달아 넣는다: 마지막 의도가 이긴다.

    기대의 근거: 생성 문서 bot-lifecycle 표 7의 「정지 중」의 실행의 칸(정지 중의 시작은
    정리가 끝난 뒤 시작하고 그때 답한다)과 「정지 중, 시작을 기다림」의 정지의 칸(그
    사이에 온 정지는 기다리던 시작에 ``BOT_STATE_CONFLICT``로 답하고, 그 정지는 정리가
    끝난 뒤 성공과 집계로 답한다), D-022(마지막 의도가 이긴다). 앞의 시작의 답은 코드만
    본다(답의 시기는 스펙이 정하지 않는다). 시작 1이 감독자에 닿았음은 사유가
    ``null``로, 정지 2는 ``command``로 돌아옴으로 본다.
    """
    # 시작 1의 BOT_STATE_CONFLICT. 서버의 결함에도 쓰는 코드라 오류로 남는다.
    daemon.expect_log(
        "ante.ipc.server",
        "ERROR",
        r"IPC 커맨드 실행 오류: bot\.start",
        times=1,
        traceback=True,
        exception="BotStateConflict(BOT_STATE_CONFLICT)",
    )
    _, held = _held_stop(daemon)
    start_1 = daemon.spawn_cli("bot", "start", BOT_ID)
    info = _wait_reason(daemon, None)
    assert_held(daemon, held, info)
    stop_2 = daemon.spawn_cli("bot", "stop", BOT_ID)
    info = _wait_reason(daemon, "command")
    assert_held(daemon, held, info)
    start_2 = daemon.spawn_cli("bot", "start", BOT_ID)
    info = _wait_reason(daemon, None)
    assert_held(daemon, held, info)
    _release(daemon, held, "시작과 정지의 연타")
    assert_held_rejects(daemon, held)

    stopped_1 = held.stop.result(timeout=STATE_SECONDS)
    stopped_2 = stop_2.result(timeout=STATE_SECONDS)
    started_2 = start_2.result(timeout=STATE_SECONDS)
    refused_1 = start_1.result(expect_failure=True, timeout=STATE_SECONDS)
    orders = wait_until(
        lambda: daemon.tracked_orders(BOT_ID),
        lambda count: count == 1,
        seconds=SUBMIT_SECONDS,
    )
    observed = {
        "start_1_code": _code(refused_1),
        "stop_1_cleanup": _stop_cleanup(stopped_1),
        "stop_2_cleanup": _stop_cleanup(stopped_2),
        "start_2_status": started_2.payload["data"]["bot"]["status"],
        "status": _info(daemon)["status"],
        "open_orders": orders,
        "orders": daemon.tracked_orders(BOT_ID, open_only=False),
    }
    expected = {
        "start_1_code": "BOT_STATE_CONFLICT",
        "stop_1_cleanup": CLEAN,
        "stop_2_cleanup": CLEAN,
        "start_2_status": "running",
        "status": "running",
        "open_orders": 1,
        "orders": 2,
    }
    assert_outcome(observed, expected)
    assert_outcome_rejects(
        observed,
        expected,
        {
            "start_1_code": "BOT_NOT_FOUND",
            "stop_1_cleanup": {**CLEAN, "cancelled": 0},
            "stop_2_cleanup": {**CLEAN, "failed": 1},
            "start_2_status": "stopped",
            "status": "stopped",
            "open_orders": 0,
            "orders": 1,
        },
    )

    stopped = daemon.cli("bot", "stop", BOT_ID)
    assert stopped["data"]["bot"]["status"] == "stopped", stopped
    _finish(daemon)


def test_start_while_stopping_runs_after_cleanup(daemon: DaemonHarness) -> None:
    """정지의 정리 중에 온 시작: 정리가 끝난 뒤 시작하고 그때 답한다.

    기대의 근거: 생성 문서 bot-lifecycle 표 6과 표 7의 「정지 중」과 「정지 중, 시작을
    기다림」(STOPPING인 봇의 시작·재개는 그 정지의 정리가 끝난 뒤 시작하고 그때 답한다).
    붙듦 아래에서 시작의 CLI가 살아 있었음이 「정리가 끝난 뒤 답한다」의 증거다.
    """
    _, held = _held_stop(daemon)
    start = daemon.spawn_cli("bot", "start", BOT_ID)
    info = _wait_reason(daemon, None)
    assert start.alive(), "시작이 정리가 끝나기 전에 답했다"
    assert_held(daemon, held, info)
    _release(daemon, held, "정지 중의 시작")
    assert_held_rejects(daemon, held)

    stopped = held.stop.result(timeout=STATE_SECONDS)
    started = start.result(timeout=STATE_SECONDS)
    observed = {
        "stop_cleanup": _stop_cleanup(stopped),
        "start_status": started.payload["data"]["bot"]["status"],
        "status": _info(daemon)["status"],
        "trades": _trades(daemon),
    }
    expected = {
        "stop_cleanup": CLEAN,
        "start_status": "running",
        "status": "running",
        "trades": ["cancelled"],
    }
    assert_outcome(observed, expected)
    assert_outcome_rejects(
        observed,
        expected,
        {
            "stop_cleanup": {**CLEAN, "cancelled": 0},
            "start_status": "stopped",
            "status": "stopped",
            "trades": [],
        },
    )

    stopped_again = daemon.cli("bot", "stop", BOT_ID)
    assert stopped_again["data"]["bot"]["status"] == "stopped", stopped_again
    _finish(daemon)


def test_kill_switch_and_start_overlap(daemon: DaemonHarness) -> None:
    """정지의 정리 중에 시작이 기다리는데 전체 계좌 정지가 온다: 시작은 거부된다.

    기대의 근거: 생성 문서 bot-lifecycle 표 7 「정지 중, 시작을 기다림」(계좌 정지와
    정지 중에 기다리던 시작의 답은 ``ACCOUNT_SUSPENDED``), bot 03 설계 근거
    2(정지된 계좌의 시작은 거부), 「계좌 정지」(관리자는 봇의 정지를 기다리지 않고
    돌아온다), 설계 근거 2(계좌의 정지 해제는 봇을 다시 시작하지
    않는다), D-022의 「막기가 먼저」. 겹친 시작이 주문을 내지 못했음은 그 봇의 추적된
    주문이 처음의 한 건뿐임으로 본다. 시작의 답은 코드만 본다. 시작이 감독자에 닿았음은
    사유가 ``null``로, 계좌 정지가 닿았음은 ``account_suspended``로 바뀜으로 본다.

    계좌 정지 뒤에도 정지의 정리가 끝까지 가서 취소 한 건으로 끝난다는 기대는 스펙에
    직접 쓰인 문장이 없고 다음 문장들에서 끌어낸 것이다: bot 03 「정지 때의 미체결
    주문」의 「순서」의 알려진 한계(정지 중에 바라는 상태를 바꾼 요청 — 계좌 정지 포함 —
    뒤에도 남은 정리의 단계는 처음 정지의 것대로다), 「한 주문에 취소 요청은 동시에
    하나다」(다른 정리가 취소 중인 주문은 건너뛴다), 「계좌 정지」(열린 주문은 봇들이
    가라앉은 뒤 계좌의 정리가 취소한다).
    """
    _, held = _held_stop(daemon)
    start = daemon.spawn_cli("bot", "start", BOT_ID)
    info = _wait_reason(daemon, None)
    assert_held(daemon, held, info)
    halted = daemon.cli("system", "halt", "--reason", "e2e")["data"]
    assert halted["status"] == "halted", halted
    info = _wait_reason(daemon, "account_suspended")
    assert_held(daemon, held, info)
    _release(daemon, held, "킬 스위치와 시작")
    assert_held_rejects(daemon, held)

    stopped = held.stop.result(timeout=STATE_SECONDS)
    refused = start.result(expect_failure=True, timeout=STATE_SECONDS)
    final = _info(daemon)
    accounts = {a["account_id"]: a["status"] for a in halted["accounts"]}
    observed = {
        "start_code": _code(refused),
        "stop_cleanup": _stop_cleanup(stopped),
        "status": final["status"],
        "stop_reason": final["stop_reason"],
        "account": accounts.get(ACCOUNT_ID),
        "orders": daemon.tracked_orders(BOT_ID, open_only=False),
        "open_orders": daemon.tracked_orders(BOT_ID),
        "trades": _trades(daemon),
        "suspended_start_code": _expect_failure(daemon, "bot", "start", BOT_ID),
    }
    expected = {
        "start_code": "ACCOUNT_SUSPENDED",
        "stop_cleanup": CLEAN,
        "status": "stopped",
        "stop_reason": "account_suspended",
        "account": "suspended",
        "orders": 1,
        "open_orders": 0,
        "trades": ["cancelled"],
        "suspended_start_code": "ACCOUNT_SUSPENDED",
    }
    assert_outcome(observed, expected)
    assert_outcome_rejects(
        observed,
        expected,
        {
            "start_code": "BOT_STATE_CONFLICT",
            "stop_cleanup": {**CLEAN, "cancelled": 0},
            "status": "running",
            "stop_reason": "command",
            "account": "active",
            "orders": 2,
            "open_orders": 1,
            "trades": [],
            "suspended_start_code": "BOT_NOT_FOUND",
        },
    )

    cleared = daemon.cli("system", "clear-halt", "--reason", "e2e")["data"]
    assert cleared["status"] == "halt_cleared", cleared
    still = wait_until(
        lambda: _info(daemon)["status"],
        lambda status: status != "stopped",
        seconds=HOLD_SECONDS,
    )
    assert still == "stopped"
    _finish(daemon)


def test_stop_without_gate_does_not_overlap(daemon: DaemonHarness) -> None:
    """대조군: 끼움 없이 건 정지는 붙들리지 않고 끝나므로 겹침의 단언이 실패한다."""
    _running_live_bot(daemon)
    stop = daemon.spawn_cli("bot", "stop", BOT_ID)
    held = Held(stop, time.monotonic())
    stopped = stop.result(timeout=STATE_SECONDS)
    assert _stop_cleanup(stopped) == CLEAN
    assert daemon.cancel_entries() == []
    assert_held_rejects(daemon, held)
    _finish(daemon)
