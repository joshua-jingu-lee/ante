"""거래 중의 강제 종료와 재기동, 기동의 실패 (#3792).

가상 매수 하나의 사슬에서 죽은 뒤 DB에 남을 수 있는 상태는 셋이다. 자리마다 데몬이
스스로 강제 종료하고(``DaemonHarness.start(kill_at=...)``) 같은 디렉터리로 다시 뜬다.
기대의 근거는 스펙 broker-adapter 18 §5.1(롤백), §5.2·§10.4·§10.5(재전달, 정산은 한
번), bot 03 「부팅 복원」, treasury 03 「취소/실패」(추적 기록이 없는 예약은 부팅이
아니라 봇의 정지가 회수한다)다. 매도와 자리의 전수는 단위 테스트
``tests/unit/test_virtual_fill_overlap.py``에 있다.

공통 판정은 미발행의 체결이 남은 봇의 정산을 건너뛴다. 그래서 다시 뜬 직후의 미발행과
기동의 재전달의 줄은 여기서 본다. 줄까지 보는 것은, 재전달이 빠져도 주기의 발행이 곧
같은 행을 발행하기 때문이다.

예약과 쓴 금액의 수수료는 출처가 다르다(스펙 account 03): 예약은 계좌의 요율(이 계좌는
0), 가상 체결은 ``VirtualExecutor``의 기본값이다.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.harness import KILL_SITES, DaemonHarness, wait_until
from tests.e2e.judges import MAIN_LOGGERS
from tests.e2e.test_bot_lifecycle_overlap import assert_outcome, assert_outcome_rejects

STRATEGY_PATH = Path(__file__).resolve().parent / "strategies" / "limit_buy_once.py"
BOT_ID = "e2e-kill"
RESERVED = 70000
SPENT = 70000 + 70000 * 0.00015
FILL_SECONDS = 30.0
REDELIVERY = "기동 outbox 재전달"
UPDATE_CHECKER_MODULE = "ante.update.checker"
LEDGER_QUERIES = {
    "trades": "SELECT COUNT(*) FROM trades WHERE status = 'filled'",
    "outbox": "SELECT COUNT(*) FROM fill_outbox",
    "unpublished": "SELECT COUNT(*) FROM fill_outbox WHERE published = 0",
    "fills": (
        "SELECT COUNT(*) FROM treasury_transactions WHERE transaction_type = 'fill'"
    ),
    "spent": "SELECT TOTAL(spent) FROM bot_budgets",
    "reserved": "SELECT TOTAL(reserved) FROM bot_budgets",
    "reservations": "SELECT TOTAL(remaining) FROM treasury_reservations",
}


def _state(
    *, trades: int, unpublished: int, fills: int, spent: float, reserved: float
) -> dict[str, float]:
    return {
        "trades": trades,
        "outbox": trades,
        "unpublished": unpublished,
        "fills": fills,
        "spent": spent,
        "reserved": reserved,
        "reservations": reserved,
    }


RESERVED_ONLY = _state(trades=0, unpublished=0, fills=0, spent=0, reserved=RESERVED)
SETTLED = _state(trades=1, unpublished=0, fills=1, spent=SPENT, reserved=0)
# 자리마다의 (죽은 직후, 다시 띄운 뒤, 기동의 재전달의 줄).
AFTER_KILL: dict[str, tuple[dict[str, float], dict[str, float], list[str]]] = {
    "record": (RESERVED_ONLY, RESERVED_ONLY, []),
    "deliver": (
        _state(trades=1, unpublished=1, fills=0, spent=0, reserved=RESERVED),
        SETTLED,
        [f"{REDELIVERY}: 1건"],
    ),
    "mark": (
        _state(trades=1, unpublished=1, fills=1, spent=SPENT, reserved=0),
        SETTLED,
        [f"{REDELIVERY}: 1건"],
    ),
}
assert set(AFTER_KILL) == set(KILL_SITES)


def _ledger(db_path: Path) -> dict[str, float]:
    """거래와 outbox와 예산의 수. 읽기 전용으로 연다."""
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
        return {
            name: round(conn.execute(query).fetchone()[0], 6)
            for name, query in LEDGER_QUERIES.items()
        }


def _start_bot(daemon: DaemonHarness, kill_at: str) -> None:
    """주입을 켠 데몬에서 지정가 한 번의 가상 봇을 시작한다."""
    daemon.init()
    submitted = daemon.cli("strategy", "submit", str(STRATEGY_PATH))
    strategy_id = submitted["data"]["strategy_id"]
    daemon.start(kill_at=kill_at)
    daemon.cli(
        "bot",
        "create",
        "--name",
        "e2e forced kill",
        "--strategy",
        strategy_id,
        "--account",
        "test",
        "--interval",
        "10",
        "--id",
        BOT_ID,
    )
    daemon.cli("treasury", "set-balance", "1000000", "--account", "test")
    daemon.cli("treasury", "allocate", BOT_ID, "500000", "--account", "test")
    started = daemon.cli("bot", "start", BOT_ID)
    assert started["data"]["bot"]["status"] == "running", started


def _buy_again_and_stop(daemon: DaemonHarness) -> None:
    """봇을 시작해 체결 하나를 끝까지 보고 정지한다. 정지가 죽은 주문의 예약을 푼다."""
    daemon.cli("bot", "start", BOT_ID)
    bought = wait_until(
        lambda: _ledger(daemon.db_path),
        lambda seen: seen["fills"] >= 1 and seen["unpublished"] == 0,
        seconds=FILL_SECONDS,
    )
    assert (bought["fills"], bought["unpublished"]) == (1, 0), bought
    stopped = daemon.cli("bot", "stop", BOT_ID)
    assert stopped["data"]["bot"]["status"] == "stopped", stopped


def _finish(daemon: DaemonHarness) -> None:
    assert daemon.stop() == 0
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []


@pytest.mark.parametrize("site", AFTER_KILL)
def test_a_daemon_killed_while_buying_comes_back_with_the_same_money(
    daemon: DaemonHarness, site: str
) -> None:
    """체결의 기록, 정산, 발행의 표시의 앞에서 죽고 다시 떠도 정산은 한 번이다."""
    dead, booted, redelivered = AFTER_KILL[site]
    _start_bot(daemon, site)
    daemon.wait_killed()
    assert_outcome(_ledger(daemon.dead_db()), dead)

    daemon.start()
    info = daemon.cli("bot", "info", BOT_ID)["data"]
    observed: dict[str, Any] = {
        **_ledger(daemon.db_path),
        "bot": (info["status"], info["stop_reason"]),
        "redelivered": [
            record.message
            for record in daemon.last_boot_records()
            if record.logger in MAIN_LOGGERS and record.message.startswith(REDELIVERY)
        ],
    }
    assert_outcome(
        observed,
        {**booted, "bot": ("stopped", "server_restart"), "redelivered": redelivered},
    )

    if site == "record":
        _buy_again_and_stop(daemon)
    _finish(daemon)
    assert_outcome(_ledger(daemon.db_path), SETTLED)


def test_a_boot_that_fails_leaves_nothing_in_the_way_of_the_next(
    daemon: DaemonHarness,
) -> None:
    """기동의 마지막 단계(IPC)가 실패하면 종료 코드 1로 끝나고 PID 파일, 기동의 표지,
    소켓이 남지 않는다. 설정을 고치면 같은 디렉터리로 다시 뜬다."""
    daemon.init()
    daemon.start()
    assert daemon.stop() == 0

    settings = daemon.config_dir / "system.toml"
    good = settings.read_text(encoding="utf-8")
    line = 'socket_path = "run/ante.sock"'
    assert good.count(line) == 1
    long_name = "s" * 200 + ".sock"
    settings.write_text(
        good.replace(line, f'socket_path = "run/{long_name}"'), encoding="utf-8"
    )
    # 트레이스백은 인터프리터가 찍어 로그의 마지막 기록에 붙는다.
    daemon.expect_log(
        "__main__",
        "INFO",
        r"Readiness self-healing loop 취소\(shutdown\)",
        traceback=True,
        exception="OSError",
    )
    code = daemon.start_failing()
    files = {daemon.pid_path.name, daemon.starting_path.name, daemon.socket_path.name}
    left = {path.name for path in daemon.pid_path.parent.iterdir()}
    observed = {"code": code, "left": sorted(left & {*files, long_name})}

    settings.write_text(good, encoding="utf-8")
    daemon.start()
    observed["bots"] = daemon.cli("bot", "list")["data"]["bots"]
    expected: dict[str, Any] = {"code": 1, "left": [], "bots": []}
    assert_outcome(observed, expected)
    assert_outcome_rejects(
        observed, expected, {"code": 0, "left": ["ante.pid"], "bots": [BOT_ID]}
    )
    _finish(daemon)
