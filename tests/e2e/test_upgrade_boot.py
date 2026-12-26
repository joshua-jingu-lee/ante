"""v0.12.0이 만든 설정 디렉터리로 실제 데몬이 뜨고 옛 토큰으로 답한다 (#3770).

상태의 단언은 ``tests/integration/test_upgrade_from_v0_12_0.py``가 한다. 여기서는 별도
프로세스, 소켓, 인증, 깨끗한 종료를 본다. 기대의 근거는 ``guide/migration.md``의
「되살아나는 봇」, 「지웠던 ID로 다시 만든 봇」, 「올리는 차례」의 ``rule list``다.
"""

from __future__ import annotations

from typing import Any

from tests.e2e.harness import DaemonHarness, run_json_command
from tests.e2e.test_bot_lifecycle_overlap import assert_outcome, assert_outcome_rejects
from tests.fixtures.upgrade import restore

UPDATE_CHECKER_MODULE = "ante.update.checker"
BROKER_HOST = "openapivts.koreainvestment.com"
CREATED_BOTS = [
    f"b-{name} created"
    for name in (
        "badkey cap freq held live notlist open second stopped unknown zero".split()
    )
]


def _expect_what_the_directory_causes(daemon: DaemonHarness) -> None:
    """옛 디렉터리에 일부러 넣은 상태가 내는 오류와 예약의 어긋남.

    실을 수 없는 룰의 계좌 셋(모르는 키, 모르는 룰, 리스트가 아닌 값), 증권사에 닿지
    못하는 실전 계좌 넷, 예약 표가 생기기 전의 예약 하나다(treasury 03의 한계).

    증권사의 예외는 가드가 이름 풀이를 ``gaierror``로 막은 것을 aiohttp가 감싼 것이다
    (``sitecustomize.py:_guarded_getaddrinfo``, ``kis.py:KISBaseAdapter._issue_token``).
    """
    at = r"effective_index=0\(기본 룰 병합 뒤 위치\), item=dict"
    daemon.expect_log(
        "ante.rule.engine",
        "ERROR",
        rf"룰 항목을 만들지 못함: account=(up-badkey, {at}, type=daily_loss_limit"
        rf"|up-unknown, {at}, type=no_such_rule), error=RuleConfigError",
        times=2,
    )
    blocked = "계좌 룰을 로드하지 못해 주문 차단"
    daemon.expect_log(
        "ante.rule.manager",
        "ERROR",
        rf"{blocked}: account=up-(badkey|unknown), cause=invalid_item:RuleConfigError",
        times=2,
        traceback=True,
        exception="RuleConfigError(RULE_CONFIG_ERROR)",
    )
    daemon.expect_log(
        "ante.rule.manager",
        "ERROR",
        rf"{blocked}: account=up-notlist, cause=not_list:str",
    )
    daemon.expect_log(
        "__main__",
        "WARNING",
        r"Broker 연결 실패: account=up-(live|held|open|freq) — 건너뜀",
        times=4,
        traceback=True,
        exception="ClientConnectorDNSError",
    )
    daemon.expect_gap(
        "R2", "up-open/b-open", 60_000, 0, "옛 판은 예약을 예산에만 적었다"
    )
    for order in ("b-open/o-open", "b-stopped/o-stopped"):
        daemon.expect_gap(
            "R8",
            f"up-open/{order}",
            "예약 없음",
            "예약 있음",
            "예약 표가 생기기 전의 버전에서 연 매수라 주문별 예약의 행이 없다",
        )


def _code(daemon: DaemonHarness, *args: str) -> str | None:
    result = run_json_command(
        daemon.cli_argv(*args),
        env=daemon.env(),
        cwd=daemon.work_dir,
        expect_failure=True,
    )
    payload = result.payload
    return payload.get("code") if isinstance(payload, dict) else None


def test_daemon_boots_from_v0_12_0_directory(daemon: DaemonHarness) -> None:
    _expect_what_the_directory_causes(daemon)
    daemon.token = restore(daemon.root)
    observed: dict[str, Any] = {
        "rule_list_code": _code(daemon, "rule", "list", "--account", "up-badkey")
    }
    daemon.start()
    assert daemon.daemon_pid in daemon.guarded_pids()

    bots = daemon.cli("bot", "list")["data"]["bots"]
    budgets = daemon.cli("treasury", "budgets", "--account", "up-cap")["data"]
    status = daemon.cli("treasury", "status", "--account", "up-live")["data"]
    observed |= {
        "bots": sorted(f"{bot['bot_id']} {bot['status']}" for bot in bots),
        "reused_start_code": _code(daemon, "bot", "start", "b-reused"),
        "reused_budget": [
            budget["allocated"]
            for budget in budgets["budgets"]
            if budget["bot_id"] == "b-reused"
        ],
        "unallocated": status["unallocated"],
        "stopped": daemon.stop(),
    }
    expected = {
        "rule_list_code": "RULE_CONFIG_ERROR",
        "bots": CREATED_BOTS,
        "reused_start_code": "BOT_NOT_FOUND",
        "reused_budget": [700_000],
        "unallocated": 7_100_000,
        "stopped": 0,
    }
    assert_outcome(observed, expected)
    assert_outcome_rejects(
        observed,
        expected,
        {
            "rule_list_code": None,
            "bots": [],
            "reused_start_code": "BOT_STATE_CONFLICT",
            "reused_budget": [],
            "unallocated": 6_000_000,
            "stopped": 1,
        },
    )
    # 증권사의 이름 풀이는 일꾼 스레드에서 돌아 호출 모듈에 ante가 없다. 호스트로 뺀다.
    unexpected = [
        attempt
        for attempt in daemon.net_attempts()
        if UPDATE_CHECKER_MODULE not in attempt["modules"]
        and BROKER_HOST not in attempt["target"]
    ]
    assert unexpected == []
