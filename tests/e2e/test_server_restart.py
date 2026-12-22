"""서버 재시작의 데몬 시나리오 둘 (#3718): 돌던 봇의 재시작, 꺼진 동안의 삭제 뒤 기동.

같은 루트에서 데몬을 내렸다 다시 띄운다(``DaemonHarness.stop``·``start`` — 그 사이의
CLI는 서버가 없는 길로 돈다). 기대의 근거는 스펙 bot 03 「부팅 복원」(복원은 봇을
시작하지 않는다)과 생성 문서 bot-lifecycle 표 6 「서버 재시작 뒤」(실행이 저장된 봇은
``stopped``와 ``server_restart``), 서버 정지 중의 ``bot remove``의 문단(삭제의 의도만
적고 다음 기동이 삭제의 단계를 모두 밟는다), cli 03 (서버 정지 중의 삭제의 답과
목록)이다. 모든 기다림은 기한이 있는 조건 대기다.

가상 계좌의 체결된 봇을 쓴다: 가짜 증권사의 주문은 데몬의 메모리에만 있어 재시작을
넘긴 열린 주문은 다시 뜬 데몬이 모른다 — 기동의 삭제가 열린 주문을 취소하는 칸은
단위 테스트 ``tests/unit/test_bot_boot_reconcile.py`` 의 M10이 잠근다.

대조군: 시나리오마다 끝의 단언을 ``assert_outcome``에 모으고, 맞는 기대로 통과한 바로
뒤에 칸 하나만 뒤집은 기대로 같은 도우미가 실패함을 본다(``assert_outcome_rejects``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.e2e.harness import DaemonHarness, run_json_command, wait_until
from tests.e2e.test_bot_lifecycle_overlap import assert_outcome, assert_outcome_rejects

STRATEGY_PATH = Path(__file__).resolve().parent / "strategies" / "limit_buy_once.py"
BOT_ID = "e2e-restart"
ACCOUNT_BALANCE = 1000000
ALLOCATION = 500000
FILL_SECONDS = 30.0
STATE_SECONDS = 15.0
HOLD_SECONDS = 2.5
UPDATE_CHECKER_MODULE = "ante.update.checker"
NO_CLEANUP = {
    "cancelled": 0,
    "failed": 0,
    "lookup_failed": False,
    "incomplete": 0,
    "steps_failed": 0,
}


def _fills(daemon: DaemonHarness, count: int) -> int:
    """그 봇의 체결이 ``count``건이 되기를 기다려 건수를 돌려준다."""
    fills = wait_until(
        lambda: daemon.cli(
            "treasury", "transactions", "--bot", BOT_ID, "--type", "fill"
        )["data"],
        lambda p: p["total"] >= count,
        seconds=FILL_SECONDS,
    )
    return int(fills["total"])


def _running_bot(daemon: DaemonHarness) -> None:
    """가상 계좌에서 지정가 한 번의 봇을 띄우고 그 체결 하나를 기다린다."""
    daemon.init()
    submitted = daemon.cli("strategy", "submit", str(STRATEGY_PATH))
    strategy_id = submitted["data"]["strategy_id"]
    daemon.start()
    daemon.cli(
        "bot",
        "create",
        "--name",
        "e2e restart",
        "--strategy",
        strategy_id,
        "--account",
        "test",
        "--interval",
        "10",
        "--id",
        BOT_ID,
    )
    daemon.cli("treasury", "set-balance", str(ACCOUNT_BALANCE), "--account", "test")
    daemon.cli("treasury", "allocate", BOT_ID, str(ALLOCATION), "--account", "test")
    started = daemon.cli("bot", "start", BOT_ID)
    assert started["data"]["bot"]["status"] == "running", started
    assert _fills(daemon, 1) == 1


def _info(daemon: DaemonHarness) -> dict[str, Any]:
    return dict(daemon.cli("bot", "info", BOT_ID)["data"])


def _shown(daemon: DaemonHarness) -> tuple[str, str | None]:
    info = _info(daemon)
    return str(info["status"]), info["stop_reason"]


def _trades(daemon: DaemonHarness) -> int:
    return len(daemon.cli("trade", "list", "--bot", BOT_ID)["data"]["trades"])


def _listed(daemon: DaemonHarness) -> list[tuple[str, str, str | None]]:
    bots = daemon.cli("bot", "list")["data"]["bots"]
    return [(b["bot_id"], b["status"], b["stop_reason"]) for b in bots]


def _code(daemon: DaemonHarness, *args: str) -> str | None:
    result = run_json_command(
        daemon.cli_argv(*args),
        env=daemon.env(),
        cwd=daemon.work_dir,
        expect_failure=True,
    )
    payload = result.payload
    return payload.get("code") if isinstance(payload, dict) else None


def _finish(daemon: DaemonHarness) -> None:
    assert daemon.stop() == 0
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []


def test_a_running_bot_comes_back_stopped_and_starts_only_when_asked(
    daemon: DaemonHarness,
) -> None:
    """돌던 봇이 있는 서버를 내렸다 같은 설정으로 띄우면 그 봇은 정지됨과
    ``server_restart``로 보이고 스스로 시작하지 않는다. ``bot start``가 다시 돌린다.

    시작하지 않음의 닻: 다시 뜬 데몬이 명령에 답한 뒤(준비의 ``bot list``와 ``bot
    info``) 정해진 시간 동안 상태가 그대로이고 그 봇의 새 거래가 없다. 그 뒤의 ``bot
    start``가 새 체결을 낸다 — 같은 셈이 새 주문을 볼 수 있음의 증거다.
    """
    _running_bot(daemon)
    trades_before = _trades(daemon)

    old_pid = daemon.daemon_pid
    daemon.restart()
    assert daemon.daemon_pid != old_pid
    assert daemon.daemon_pid in daemon.guarded_pids()

    shown = _shown(daemon)
    held = wait_until(
        lambda: _shown(daemon), lambda s: s != shown, seconds=HOLD_SECONDS
    )
    trades_held = _trades(daemon)
    started = daemon.cli("bot", "start", BOT_ID)["data"]["bot"]
    fills_after_start = _fills(daemon, 2)
    observed = {
        "shown": shown,
        "held": held,
        "listed": _listed(daemon),
        "trades_while_held": trades_held - trades_before,
        "start_status": started["status"],
        "fills_after_start": fills_after_start,
    }
    expected = {
        "shown": ("stopped", "server_restart"),
        "held": ("stopped", "server_restart"),
        "listed": [(BOT_ID, "running", None)],
        "trades_while_held": 0,
        "start_status": "running",
        "fills_after_start": 2,
    }
    assert_outcome(observed, expected)
    assert_outcome_rejects(
        observed,
        expected,
        {
            "shown": ("created", None),
            "held": ("running", None),
            "listed": [(BOT_ID, "stopped", "server_restart")],
            "trades_while_held": 1,
            "start_status": "stopped",
            "fills_after_start": 1,
        },
    )

    daemon.cli("bot", "stop", BOT_ID)
    _finish(daemon)


def test_an_offline_remove_is_accepted_and_the_next_boot_deletes(
    daemon: DaemonHarness,
) -> None:
    """서버가 꺼져 있을 때의 ``bot remove``는 접수로 답하고(정리는 0), 꺼져 있을 때의
    목록에는 그 봇이 정지됨과 사유 ``null``로 남는다. 서버를 다시 띄우면 기동이 삭제를
    끝내 그 봇은 없어지고 예산이 환수된다."""
    _running_bot(daemon)
    stopped = daemon.cli("bot", "stop", BOT_ID)
    assert stopped["data"]["bot"]["status"] == "stopped", stopped
    assert daemon.stop() == 0

    removed = daemon.cli("bot", "remove", BOT_ID, "--yes")
    offline_list = _listed(daemon)
    offline_info = _shown(daemon)
    daemon.start(append_log=True)
    gone = wait_until(
        lambda: _listed(daemon), lambda listed: listed == [], seconds=STATE_SECONDS
    )
    budgets = daemon.cli("treasury", "budgets", "--account", "test")["data"]
    ledger = daemon.cli("treasury", "transactions", "--bot", BOT_ID)["data"]
    data = removed["data"]
    observed = {
        "message": removed["message"],
        "accepted": (
            data["removed"],
            data["signal_key_revoked"],
            data["budget_released"],
        ),
        "cleanup": data["cleanup"],
        "offline_list": offline_list,
        "offline_info": offline_info,
        "listed_after_boot": gone,
        "status_code": _code(daemon, "bot", "status", BOT_ID),
        "budget_left": [
            b["bot_id"] for b in budgets["budgets"] if b["bot_id"] == BOT_ID
        ],
        "released": "release" in {i["type"] for i in ledger["items"]},
    }
    expected = {
        "message": f"봇 삭제 접수 — 다음 기동에서 정리: {BOT_ID}",
        "accepted": (True, False, 0.0),
        "cleanup": NO_CLEANUP,
        "offline_list": [(BOT_ID, "stopped", None)],
        "offline_info": ("stopped", None),
        "listed_after_boot": [],
        "status_code": "BOT_NOT_FOUND",
        "budget_left": [],
        "released": True,
    }
    assert_outcome(observed, expected)
    assert_outcome_rejects(
        observed,
        expected,
        {
            "message": f"봇 삭제 완료(cold-path): {BOT_ID}",
            "accepted": (True, True, float(ALLOCATION)),
            "cleanup": {**NO_CLEANUP, "cancelled": 1},
            "offline_list": [],
            "offline_info": ("stopped", "command"),
            "listed_after_boot": [(BOT_ID, "stopped", None)],
            "status_code": "BOT_STATE_CONFLICT",
            "budget_left": [BOT_ID],
            "released": False,
        },
    )
    _finish(daemon)
