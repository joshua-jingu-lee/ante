"""미국 통장(``kis-overseas``)의 가상 계좌가 주문을 달러로 끝낸다 (#3997).

통장은 제품의 명령으로 만든다. 시계는 뉴욕의 내일 12:00이라 거래 시간의 안이고, 한국은
이미 그다음 날의 새벽이다. 그래서 거래 시간이나 거래의 날짜를 한국 시각으로 셈하면
드러난다.

요율은 하네스의 ``set_rates``가 넣는다. 시험이 고른 값이고 실제 증권사의 요율이
아니다. 가상의 길만 보므로 해외 어댑터의 주문이 돈다는 뜻이 아니다.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from datetime import time as wall_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from tests.e2e.harness import BUY_RATE, DaemonHarness, set_rates, wait_until
from tests.e2e.strategies.us_orders_once import ORDERS, PRICE, SYMBOL
from tests.e2e.test_bot_lifecycle_overlap import assert_outcome, assert_outcome_rejects

STRATEGY_PATH = Path(__file__).resolve().parent / "strategies" / "us_orders_once.py"
ACCOUNT_ID = "e2e-us"
BOT_ID = "e2e-us-bot"
CREDENTIALS = {
    "app_key": "e2e-fake-app-key",
    "app_secret": "e2e-fake-app-secret",
    "account_no": "e2e-fake-account-no",
}
NEW_YORK = ZoneInfo("America/New_York")
DAY = timedelta(days=1)
BALANCE, ALLOCATION = 1000.5, 500.25
COMMISSION = round(PRICE * BUY_RATE, 4)
COST = round(PRICE * (1 + BUY_RATE), 4)
ACCOUNT_KEYS = ("exchange", "currency", "timezone", "trading_hours")
REFUSED = "Order type not accepted by this account: 'market' (accepted: limit)"
WAIT_SECONDS = 30.0
UPDATE_CHECKER_MODULE = "ante.update.checker"


def new_york_noon(day: date) -> datetime:
    """뉴욕의 그날 12:00."""
    return datetime.combine(day, wall_time(12, 0), tzinfo=NEW_YORK)


def _create_account(daemon: DaemonHarness) -> None:
    """미국의 가상 계좌를 만든다. 인증정보는 가짜이고 임시 루트의 파일로 넘긴다."""
    files: list[str] = []
    for key, value in CREDENTIALS.items():
        path = daemon.root / f"credential-{key}"
        path.write_text(value, encoding="utf-8")
        files += ["--credential-file", f"{key}={path}"]
    daemon.cli(
        "account",
        "create",
        "--broker-type",
        "kis-overseas",
        "--account-id",
        ACCOUNT_ID,
        "--name",
        "e2e us",
        "--trading-mode",
        "virtual",
        *files,
    )


def _start_bot(daemon: DaemonHarness, strategy_id: str) -> None:
    daemon.cli(
        "bot",
        "create",
        "--name",
        "e2e us virtual",
        "--strategy",
        strategy_id,
        "--account",
        ACCOUNT_ID,
        "--interval",
        "10",
        "--id",
        BOT_ID,
    )
    daemon.cli("treasury", "set-balance", str(BALANCE), "--account", ACCOUNT_ID)
    daemon.cli("treasury", "allocate", BOT_ID, str(ALLOCATION), "--account", ACCOUNT_ID)
    daemon.cli("bot", "start", BOT_ID)


def _trades(daemon: DaemonHarness, *more: str) -> list[dict[str, Any]]:
    return list(daemon.cli("trade", "list", "--bot", BOT_ID, *more)["data"]["trades"])


def _fills(daemon: DaemonHarness) -> list[tuple[str, float]]:
    """자금의 이력의 체결마다의 (글, 금액)."""
    found = daemon.cli("treasury", "transactions", "--bot", BOT_ID, "--type", "fill")
    return [(i["description"], round(i["amount"], 4)) for i in found["data"]["items"]]


def _trades_of(daemon: DaemonHarness, day: date) -> int:
    """그날 하루의 거래의 수."""
    return len(_trades(daemon, "--from", day.isoformat(), "--to", day.isoformat()))


def _observe(daemon: DaemonHarness, day: date) -> dict[str, Any]:
    """명령의 출력에서 읽은 칸. 금액은 소수 넷째 자리로 맞춘다."""
    account = daemon.cli("account", "info", ACCOUNT_ID)["data"]
    listed = _trades(daemon)
    infos = {
        t["trade_id"]: daemon.cli("trade", "info", t["trade_id"])["data"]
        for t in listed
    }
    budgets = daemon.cli("treasury", "budgets", "--account", ACCOUNT_ID)["data"]
    treasury = daemon.cli("treasury", "status", "--account", ACCOUNT_ID)["data"]
    positions = daemon.cli("bot", "positions", BOT_ID)["data"]["positions"]
    return {
        "account": tuple(
            account[key]
            for key in ("exchange", "currency", "timezone", "trading_hours")
        ),
        "filled": [
            (
                *(t[key] for key in ("side", "symbol", "quantity")),
                *(round(t["price"], 4), t["currency"]),
                *(infos[t["trade_id"]][key] for key in ("currency", "exchange")),
                round(infos[t["trade_id"]]["commission"], 4),
            )
            for t in listed
            if t["status"] == "filled"
        ],
        "fill_text": _fills(daemon),
        "refused": sorted(
            (info["status"], info["side"], info["order_type"], info["reason"])
            for info in infos.values()
            if info["status"] != "filled"
        ),
        "budget": [
            {
                key: round(b[key], 4)
                for key in ("allocated", "spent", "reserved", "available")
            }
            for b in budgets["budgets"]
        ],
        "treasury": (
            treasury["currency"],
            round(treasury["account_balance"], 4),
            round(treasury["unallocated"], 4),
        ),
        "positions": [
            (p["symbol"], p["quantity"], round(p["avg_entry_price"], 4))
            for p in positions
        ],
        "trades_by_day": [_trades_of(daemon, d) for d in (day, day + DAY)],
    }


def test_a_us_account_settles_in_dollars_without_asking_outside(
    daemon: DaemonHarness,
) -> None:
    """지정가는 달러의 소수까지 체결되고 시장가는 거부된다. 거래는 뉴욕의 날짜에 든다.

    금액은 소수 넷째 자리로 견준다. 뒤의 단언은 기대의 칸마다 하나만 뒤집으면 실패하는
    것을 본다.
    """
    day = datetime.now(NEW_YORK).date() + DAY
    daemon.set_clock(new_york_noon(day))
    daemon.init()
    _create_account(daemon)
    set_rates(daemon, ACCOUNT_ID)
    submitted = daemon.cli("strategy", "submit", str(STRATEGY_PATH))["data"]

    daemon.start()
    _start_bot(daemon, submitted["strategy_id"])
    wait_until(
        lambda: (len(_trades(daemon)), len(_fills(daemon))),
        lambda seen: seen[0] >= len(ORDERS) and seen[1] >= 1,
        seconds=WAIT_SECONDS,
    )
    seen = _observe(daemon, day)
    daemon.cli("bot", "stop", BOT_ID)
    assert daemon.stop() == 0
    seen["clock_pids"] = sorted(daemon.clock_pids() ^ daemon.guarded_pids())

    bought = ("buy", SYMBOL, 1.0, PRICE)
    budget = {
        "allocated": ALLOCATION,
        "spent": COST,
        "reserved": 0.0,
        "available": round(ALLOCATION - COST, 4),
    }
    expected = {
        "account": ("US", "USD", "America/New_York", "04:00-18:00"),
        "filled": [(*bought, "USD", "USD", "US", COMMISSION)],
        "fill_text": [(f"buy {SYMBOL} 1 @ $189.25", PRICE)],
        "refused": [("rejected", side, "market", REFUSED) for side in ("buy", "sell")],
        "budget": [budget],
        "treasury": ("USD", BALANCE, BALANCE - ALLOCATION),
        "positions": [(SYMBOL, 1.0, PRICE)],
        "trades_by_day": [len(ORDERS), 0],
        "clock_pids": [],
    }
    assert_outcome(seen, expected)
    both = REFUSED.replace("limit)", "limit, market)")
    assert_outcome_rejects(
        seen,
        expected,
        {
            "account": ("KRX", "KRW", "Asia/Seoul", "09:00-15:30"),
            "filled": [(*bought, "KRW", "KRW", "US", COMMISSION)],
            "fill_text": [(f"buy {SYMBOL} 1 @ 189", PRICE)],
            "refused": [("rejected", side, "market", both) for side in ("buy", "sell")],
            "budget": [{**budget, "spent": 189.0}],
            "treasury": ("USD", 1000.0, BALANCE - ALLOCATION),
            "positions": [(SYMBOL, 1.0, 189.0)],
            "trades_by_day": [0, len(ORDERS)],
            "clock_pids": [0],
        },
    )
    unexpected = [
        a for a in daemon.net_attempts() if UPDATE_CHECKER_MODULE not in a["modules"]
    ]
    assert unexpected == []
