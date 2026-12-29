"""날을 넘는 재기동: 어제의 데몬이 남긴 스냅샷이 오늘의 한도의 분모가 된다 (#3826).

``D``는 시작한 실제의 KST 날짜다. test 계좌는 23:59에 마감해 ``D``의 보고가 ``D+1``일
00:29에 돈다. 첫 데몬은 그 직전의 시계로 떠서 실제의 보고 루프로 ``D``의 스냅샷을
남기고, 둘째 데몬은 ``D+2``일 정오의 시계로 떠서 그 스냅샷으로 판정한다. 두 데몬 모두
한도를 넘는 손실을 실제 거래로 낸다.

기대의 근거는 스펙 rule-engine 06 「용어 산식」(분모는 오늘 이전의 가장 최근 스냅샷,
분자는 KST 오늘의 실현 손익), trade 07 「실행 시각」, treasury 08 「스냅샷 생성
시점」이다. 시계는 ``DaemonHarness.set_clock``으로만 옮긴다.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from datetime import time as wall_time
from pathlib import Path
from typing import Any

from tests.e2e.harness import SELL_RATE, DaemonHarness, set_rates, wait_until
from tests.e2e.test_bot_lifecycle_overlap import assert_outcome, assert_outcome_rejects

STRATEGY_PATH = Path(__file__).resolve().parent / "strategies" / "loss_round_trip.py"
BOT_ID = "e2e-day"
KST = timezone(timedelta(hours=9))
DAY = timedelta(days=1)
PREPARE_TIME = wall_time(0, 10)
REPORT_TIME = wall_time(0, 29)
NEXT_BOOT_TIME = wall_time(12, 0)
LEAD = timedelta(seconds=45)
BALANCE = 600_000
ALLOCATION = 500_000
TOTAL_ASSET = BALANCE - ALLOCATION
TODAY_ASSET = 10_000_000
LOSS_LIMIT = 0.05
ROUND_TRIP_PNL = round(60_000 - 70_000 - 60_000 * SELL_RATE)
OVER_LIMIT = "Daily loss limit exceeded: 10.12% > 5.00%"
NO_ORDER = "no order"
ORDER_SECONDS = 30.0
SNAPSHOT_SECONDS = 60.0
UPDATE_CHECKER_MODULE = "ante.update.checker"


def _at(day: date, at: wall_time) -> datetime:
    return datetime.combine(day, at, tzinfo=KST)


def _boot_before_the_report(daemon: DaemonHarness, report_at: datetime) -> None:
    """보고 시각의 ``LEAD`` 앞으로 띄우고, 보고 전에 잔고와 할당까지 마친다.

    넘겼으면 여기서 실패한다. 스케줄러가 뜨지 않은 것과 섞이지 않게 하기 위해서다.
    """
    strategy_id = daemon.cli("strategy", "submit", str(STRATEGY_PATH))["data"][
        "strategy_id"
    ]
    daemon.cli(
        "rule",
        "update",
        "daily_loss_limit",
        "--account",
        "test",
        "--param",
        f"max_daily_loss_percent={LOSS_LIMIT}",
    )
    daemon.set_clock(report_at - LEAD)
    began = time.monotonic()
    ready = daemon.start()
    daemon.cli(
        "bot",
        "create",
        "--name",
        "e2e day crossing",
        "--strategy",
        strategy_id,
        "--account",
        "test",
        "--interval",
        "10",
        "--id",
        BOT_ID,
    )
    daemon.cli("treasury", "set-balance", str(BALANCE), "--account", "test")
    daemon.cli("treasury", "allocate", BOT_ID, str(ALLOCATION), "--account", "test")
    left = (report_at - daemon.now()).total_seconds()
    timing = (
        f"기동 {ready:.1f}초, 기동 직전부터 할당의 끝까지"
        f" {time.monotonic() - began:.1f}초, 보고 시각까지 {left:.1f}초"
    )
    print(f"DAY-CROSSING | {timing}")
    assert left > 0, f"준비가 보고 시각을 넘겼다: {timing}"


def _trades(daemon: DaemonHarness) -> list[dict[str, Any]]:
    """봇의 거래. 새것부터 온다."""
    return list(daemon.cli("trade", "list", "--bot", BOT_ID)["data"]["trades"])


def _run_orders(daemon: DaemonHarness, count: int) -> str:
    """봇을 시작해 체결 ``count``건이나 체결이 아닌 거래를 기다려 멈춘다.

    이번 시작의 첫 주문의 결과를 준다: ``filled``, 또는 거절의 까닭의 첫 문장.
    """
    known = {t["trade_id"] for t in _trades(daemon)}
    daemon.cli("bot", "start", BOT_ID)
    new = wait_until(
        lambda: [t for t in _trades(daemon) if t["trade_id"] not in known],
        lambda ts: len(ts) >= count or any(t["status"] != "filled" for t in ts),
        seconds=ORDER_SECONDS,
    )
    daemon.cli("bot", "stop", BOT_ID)
    if not new:
        return NO_ORDER
    first = new[-1]
    if first["status"] != "rejected":
        return str(first["status"])
    reason = daemon.cli("trade", "info", first["trade_id"])["data"]["reason"]
    return str(reason).partition(". ")[0]


def _snapshots(daemon: DaemonHarness, around: date) -> list[tuple[str, int]]:
    """앞뒤 사흘의 (날짜, 총자산)."""
    rows = daemon.cli(
        "treasury",
        "snapshot",
        "--from",
        (around - 3 * DAY).isoformat(),
        "--to",
        (around + 3 * DAY).isoformat(),
        "--account",
        "test",
    )["data"]["snapshots"]
    return [(str(r["snapshot_date"]), round(r["total_asset"])) for r in rows]


def _daily_pnl(daemon: DaemonHarness) -> list[tuple[str, int]]:
    """봇의 날마다의 (KST 날짜, 실현 손익)."""
    summaries = daemon.cli("report", "performance", "--bot-id", BOT_ID)["data"][
        "summaries"
    ]
    return sorted((str(s["date"]), round(s["realized_pnl"])) for s in summaries)


def test_yesterdays_snapshot_limits_todays_loss_after_a_restart(
    daemon: DaemonHarness,
) -> None:
    """어제의 데몬의 보고 루프가 남긴 스냅샷으로 오늘의 새 데몬이 손실 한도를 판정한다.

    오늘의 첫 매수는 체결된다(어제의 손실은 오늘의 분자가 아니다). 오늘의 손실이 난
    뒤의 매수는 일일 손실로 거부된다. 오늘의 날짜로 넣어 둔 큰 스냅샷이 분모였으면
    거부되지 않는다.
    """
    day = datetime.now(KST).date()
    next_day, day_after = day + DAY, day + 2 * DAY
    daemon.set_clock(_at(next_day, PREPARE_TIME))
    daemon.init()
    set_rates(daemon)
    _boot_before_the_report(daemon, _at(next_day, REPORT_TIME))
    _run_orders(daemon, 2)
    seen: dict[str, Any] = {
        "snapshot": wait_until(
            lambda: _snapshots(daemon, day), bool, seconds=SNAPSHOT_SECONDS
        )
    }
    assert daemon.stop() == 0

    daemon.add_snapshot("test", day_after, TODAY_ASSET)
    daemon.set_clock(_at(day_after, NEXT_BOOT_TIME))
    daemon.start()
    seen["first_order_today"] = _run_orders(daemon, 2)
    seen["order_after_loss"] = _run_orders(daemon, 1)
    seen["daily_pnl"] = _daily_pnl(daemon)
    assert daemon.stop() == 0
    seen["clock_pids"] = sorted(daemon.clock_pids() ^ daemon.guarded_pids())

    expected = {
        "snapshot": [(day.isoformat(), TOTAL_ASSET)],
        "first_order_today": "filled",
        "order_after_loss": OVER_LIMIT,
        "daily_pnl": [
            (next_day.isoformat(), ROUND_TRIP_PNL),
            (day_after.isoformat(), ROUND_TRIP_PNL),
        ],
        "clock_pids": [],
    }
    assert_outcome(seen, expected)
    assert_outcome_rejects(
        seen,
        expected,
        {
            "snapshot": [(next_day.isoformat(), TOTAL_ASSET)],
            "first_order_today": OVER_LIMIT,
            "order_after_loss": "filled",
            "daily_pnl": [(next_day.isoformat(), ROUND_TRIP_PNL)],
            "clock_pids": [0],
        },
    )
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []
