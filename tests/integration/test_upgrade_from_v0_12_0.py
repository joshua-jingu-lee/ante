"""v0.12.0의 코드가 만든 설정 디렉터리로 지금의 서버를 기동한다 (#3770).

서버의 진입점 ``ante.main.main``을 프로세스 안에서 부르고, ``guide/migration.md``의
표가 말하는 상태를 단언한다. 갈음하는 것은 다섯이다: ``_run``(단언하고 종료),
``_init_ipc``, ``setup_logging``, ``check_update_on_startup``, 그리고 증권사에 닿지
못하는 실전 계좌의 준비 표시(규칙을 묻기 직전에만 켠다). 소켓, 인증, 로그 설정,
시그널은 보지 않는다. 시계는 픽스처를 만든 시각에 멈춰 있다.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import socket
import sqlite3
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import closing
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

import pytest

from ante import main
from ante.account.readiness import ReadinessFlag
from ante.bot.exceptions import BotNotFoundError
from ante.config.config import _PATH_KEYS
from ante.core.clock import use_clock
from ante.eventbus import events
from tests.fixtures.upgrade import FIXTURE_DIR, MANIFEST, restore

KST = timezone(timedelta(hours=9))
BUILT_AT = datetime.fromisoformat(MANIFEST["built_at"])
LIVE = ("up-live", "up-held", "up-open", "up-freq")
BOTS = (
    "b-badkey b-cap b-freq b-held b-live b-notlist b-open b-second b-stopped "
    "b-unknown b-zero"
).split()
Body = Callable[[main.Services], Awaitable[Any]]
Boot = Callable[[Body], Awaitable[Any]]


class StoppedClock:
    """시각은 ``at``에 멈추고 단조 값은 흐른다(요청 간격의 대기가 끝나야 한다)."""

    def __init__(self) -> None:
        self.at = BUILT_AT

    def now(self, tz: tzinfo | None) -> datetime:
        return (
            self.at.astimezone(tz) if tz else self.at.astimezone().replace(tzinfo=None)
        )

    def monotonic(self) -> float:
        return time.monotonic()


@pytest.fixture(autouse=True)
def stopped() -> Iterator[StoppedClock]:
    clock = StoppedClock()
    with use_clock(clock):
        yield clock


@pytest.fixture
async def boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Boot]:
    """되살린 디렉터리로 기동해 ``_run`` 자리에서 본문을 부르고 종료까지 밟는다."""
    restore(tmp_path)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ANTE_DB_ENCRYPTION_KEY", MANIFEST["encryption_key"])

    def blocked(*args: Any, **kwargs: Any) -> Any:
        raise OSError("테스트가 외부 접속을 막았다")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    calls: list[str] = []

    async def no_ipc(s: main.Services) -> None:
        calls.append("_init_ipc")

    async def no_update_check() -> None:
        return None

    monkeypatch.setattr(main, "_init_ipc", no_ipc)
    monkeypatch.setattr("ante.core.log.setup_logging", lambda config: None)
    monkeypatch.setattr("ante.update.checker.check_update_on_startup", no_update_check)

    async def run(body: Body) -> Any:
        calls.clear()
        results: list[Any] = []

        async def assert_and_shutdown(s: main.Services) -> None:
            calls.append("_run")
            try:
                results.append(await body(s))
            finally:
                await main._shutdown(s)

        monkeypatch.setattr(main, "_run", assert_and_shutdown)
        await main.main()
        assert calls == ["_init_ipc", "_run"]
        return results[0]

    before = asyncio.all_tasks()
    try:
        yield run
    finally:
        # 기동이 도중에 실패하면 _shutdown이 불리지 않아 이미 뜬 주기 태스크가 남는다.
        left = asyncio.all_tasks() - before - {asyncio.current_task()}
        for task in left:
            task.cancel()
        await asyncio.gather(*left, return_exceptions=True)


async def ask(
    s: main.Services, name: str, side: str, quantity: int, price: int
) -> str | None:
    """``up-<name>`` 계좌의 봇 ``b-<name>``의 지정가 주문의 거부 사유(통과면 None)."""
    answers: list[Any] = []

    async def record(event: Any) -> None:
        answers.append(event)

    kinds = (events.OrderValidatedEvent, events.OrderRejectedEvent)
    for kind in kinds:
        s.eventbus.subscribe(kind, record, priority=100)
    try:
        await s.eventbus.publish(
            events.OrderRequestEvent(
                account_id=f"up-{name}",
                bot_id=f"b-{name}",
                strategy_id="probe_v1.0.0",
                symbol="005930",
                side=side,
                quantity=quantity,
                price=price,
                order_type="limit",
            )
        )
    finally:
        for kind in kinds:
            s.eventbus.unsubscribe(kind, record)
    (answer,) = answers
    return answer.reason if isinstance(answer, events.OrderRejectedEvent) else None


def mark_live_ready(s: main.Services) -> None:
    for account_id in LIVE:
        for flag in ReadinessFlag:
            s.runtime_readiness.mark_ready(account_id, flag)


async def state(s: main.Services) -> dict[str, Any]:
    """봇, 계좌마다의 미할당과 예산, 봇마다의 보유."""
    return {
        "bots": [
            (bot["bot_id"], bot["status"], bot["stop_reason"])
            for bot in s.bot_manager.list_bots()
        ],
        "budgets": {
            treasury.account_id: (
                treasury.unallocated,
                {
                    budget.bot_id: (budget.allocated, budget.available, budget.reserved)
                    for budget in treasury.list_budgets()
                },
            )
            for treasury in s.treasury_manager.list_all()
        },
        "positions": {
            bot_id: [
                (position.symbol, position.quantity)
                for position in await s.trade_service.get_positions(bot_id)
            ]
            for bot_id in BOTS
        },
    }


def test_fixture_is_what_build_py_wrote(tmp_path: Path) -> None:
    for name, digest in MANIFEST["sha256"].items():
        assert hashlib.sha256((FIXTURE_DIR / name).read_bytes()).hexdigest() == digest
    dump = (FIXTURE_DIR / "ante.sql").read_text(encoding="utf-8")
    assert "@ROOT@/probe.py" in dump
    assert not re.search(r"/Users/|/private/|/home/|/var/folders/", dump)

    assert restore(tmp_path) == MANIFEST["token"]
    with closing(sqlite3.connect(tmp_path / "config/db/ante.db")) as conn:
        seqs = [seq for (seq,) in conn.execute("SELECT seq FROM schema_version")]
        columns = [row[1] for row in conn.execute("PRAGMA table_info(order_tracker)")]
        members = conn.execute("SELECT token_expires_at FROM members").fetchall()
        (last_fill,) = conn.execute("SELECT MAX(timestamp) FROM trades").fetchone()
    assert seqs == [1, 2, 3, 4, 5, 6]
    assert "exchange" not in columns
    assert members == [("",)]
    filled_at = datetime.fromisoformat(last_fill)
    assert filled_at < BUILT_AT
    assert filled_at.astimezone(KST).date() == BUILT_AT.astimezone(KST).date()


async def test_migration_keeps_old_orders(boot: Boot, tmp_path: Path) -> None:
    async def body(s: main.Services) -> None:
        rows = await s.db.fetch_all("SELECT seq FROM schema_version ORDER BY seq")
        assert [row["seq"] for row in rows] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
        columns = await s.db.fetch_all("PRAGMA table_info(order_tracker)")
        assert "exchange" in [column["name"] for column in columns]
        order = await s.order_tracker.get("o-live-1")
        assert (order.ordered_qty, order.recorded_filled_qty) == (10.0, 10.0)
        assert (order.status, order.exchange) == ("filled", None)

    await boot(body)
    assert (tmp_path / "config/db/ante.db.bak.v0.12.0").is_file()


def stored(path: Path) -> dict[str, list[tuple[Any, ...]]]:
    """율을 뺀 계좌의 칸과, 예산과 거래의 행."""
    with closing(sqlite3.connect(path)) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(accounts)")]
        others = ", ".join(c for c in columns if not c.endswith("_commission_rate"))
        return {
            "accounts": conn.execute(
                f"SELECT {others} FROM accounts ORDER BY account_id"
            ).fetchall(),
            "budgets": conn.execute(
                "SELECT account_id, bot_id, allocated, available, reserved, spent,"
                " returned FROM bot_budgets ORDER BY bot_id"
            ).fetchall(),
            "trades": conn.execute(
                "SELECT trade_id, account_id, side, quantity, price, commission, status"
                " FROM trades ORDER BY trade_id"
            ).fetchall(),
        }


def rates(path: Path) -> dict[str, tuple[str, float, float]]:
    with closing(sqlite3.connect(path)) as conn:
        found = conn.execute(
            "SELECT account_id, broker_type, buy_commission_rate, sell_commission_rate"
            " FROM accounts"
        ).fetchall()
    return {account_id: (kind, buy, sell) for account_id, kind, buy, sell in found}


async def test_only_the_fake_broker_accounts_get_the_new_rates(
    boot: Boot, tmp_path: Path
) -> None:
    """가짜 증권사의 계좌만 새 율이고, 0인 실전 계좌와 예산과 거래는 그대로다."""
    path = tmp_path / "config/db/ante.db"
    old, before = rates(path), stored(path)
    assert {(buy, sell) for _, buy, sell in old.values()} == {(0.0, 0.0)}
    assert {name for name, row in old.items() if row[0] == "kis-domestic"} == set(LIVE)
    expected = {
        name: (kind, 0.0, 0.0) if name in LIVE else ("test", 0.00015, 0.00195)
        for name, (kind, _, _) in old.items()
    }

    async def body(s: main.Services) -> dict[str, tuple[str, float, float]]:
        treasuries = {t.account_id: t for t in s.treasury_manager.list_all()}
        return {
            name: (
                (await s.account_service.get(name)).broker_type,
                treasuries[name].buy_commission_rate,
                treasuries[name].sell_commission_rate,
            )
            for name in old
        }

    for _ in range(2):
        assert await boot(body) == expected
        assert rates(path) == expected
        assert stored(path) == before


async def test_bots_come_back_created_and_not_running(boot: Boot) -> None:
    observed = await boot(state)
    assert observed["bots"] == [(bot_id, "created", None) for bot_id in BOTS]


async def test_reused_bot_id_stays_deleted_and_keeps_its_budget(boot: Boot) -> None:
    async def body(s: main.Services) -> None:
        listed = {bot["bot_id"] for bot in s.bot_manager.list_bots()}
        assert not {"b-reused", "b-gone"} & listed
        treasury = s.treasury_manager.get("up-cap")
        assert treasury.get_budget("b-reused").allocated == 700_000
        assert treasury.get_budget("b-gone") is None
        assert treasury.unallocated == 8_300_000
        assert await s.bot_manager.is_bot_id_taken("b-reused")
        for act in (
            lambda: s.bot_manager.start_bot("b-reused"),
            lambda: s.bot_manager.stop_bot("b-reused"),
            lambda: s.bot_manager.delete_bot("b-reused"),
            lambda: treasury.allocate("b-reused", 1),
            lambda: treasury.deallocate("b-reused", 1),
        ):
            with pytest.raises(BotNotFoundError) as caught:
                await act()
            assert caught.value.code == "BOT_NOT_FOUND"

    await boot(body)


async def test_unallocated_counts_what_bots_hold_now(boot: Boot) -> None:
    observed = await boot(state)
    assert observed["budgets"]["up-live"] == (
        7_100_000,
        {"b-live": (4_000_000, 2_900_000, 0)},
    )


async def test_open_orders_survive_without_their_reservations(boot: Boot) -> None:
    async def body(s: main.Services) -> None:
        orders = await s.order_tracker.get_open_orders("up-open")
        assert [
            (o.order_id, o.status, o.ordered_qty, o.recorded_filled_qty) for o in orders
        ] == [
            ("o-open", "partially_filled", 10.0, 4.0),
            ("o-stopped", "partially_filled", 10.0, 4.0),
        ]
        treasury = s.treasury_manager.get("up-open")
        assert treasury.get_budget("b-open").reserved == 60_000
        assert treasury.get_budget("b-stopped").reserved == 0
        assert treasury.unallocated == 8_080_000
        assert treasury.get_reservations("b-open") == {}
        assert treasury.get_reservations("b-stopped") == {}

    await boot(body)


async def test_live_positions_are_kept(boot: Boot) -> None:
    observed = await boot(state)
    assert observed["positions"]["b-live"] == [("005930", 10.0)]


BLOCKED = "account_not_ready: rules_unavailable"
OVER = "Position size would exceed limit: "
DAILY_LOSS = (
    "Daily loss limit exceeded: 10.00% > 5.00%. "
    "Buy orders blocked. Sell orders are still allowed."
)
# 행 → (계좌, 막힘 원인, [(방향, 수량, 가격, 거부 사유 — None이면 통과)])
RULE_ROWS: dict[str, tuple[str, str | None, list[tuple[str, int, int, str | None]]]] = {
    "zero-limit": (
        "zero",
        None,
        [("buy", 1, 100, OVER + "100.00 > 0.00"), ("sell", 1, 100, None)],
    ),
    "second-item-zero-limit": (
        "second",
        None,
        [("buy", 1, 100, OVER + "100.00 > 0.00"), ("sell", 1, 100, None)],
    ),
    "unread-key": (
        "badkey",
        "invalid_item",
        [("buy", 1, 100, BLOCKED), ("sell", 1, 100, BLOCKED)],
    ),
    "unknown-type": (
        "unknown",
        "invalid_item",
        [("buy", 1, 100, BLOCKED), ("sell", 1, 100, BLOCKED)],
    ),
    "not-a-list": (
        "notlist",
        "not_list",
        [("buy", 1, 100, BLOCKED), ("sell", 1, 100, BLOCKED)],
    ),
    "limit-counts-holding": (
        "held",
        None,
        [
            ("buy", 5, 10_000, OVER + "130000.00 > 100000.00"),
            ("buy", 1, 10_000, None),
        ],
    ),
    "sell-over-limit": ("cap", None, [("sell", 10, 20_000, None)]),
    "daily-loss": (
        "live",
        None,
        [
            ("buy", 1, 100, DAILY_LOSS),
            ("sell", 1, 100, None),
        ],
    ),
}


@pytest.mark.parametrize("row", RULE_ROWS)
async def test_stored_rules_answer_orders(boot: Boot, row: str) -> None:
    name, cause, orders = RULE_ROWS[row]

    async def body(s: main.Services) -> None:
        blocked = s.rule_engine_manager.rules_unavailable_accounts()
        mark_live_ready(s)
        answers = [await ask(s, name, *order) for *order, _ in orders]
        observed = (answers, blocked.get(f"up-{name}"))
        assert observed == ([refusal for *_, refusal in orders], cause)

    await boot(body)


async def test_trade_frequency_counts_old_fills(
    boot: Boot, stopped: StoppedClock
) -> None:
    async def body(s: main.Services) -> None:
        mark_live_ready(s)
        limit = "Trade frequency limit exceeded: 1 >= 1"
        assert await ask(s, "freq", "buy", 1, 100) == limit
        assert await ask(s, "freq", "sell", 1, 100) is None
        # 55분 뒤는 KST로 다음 날이다. 창이 「오늘」이거나 더 짧으면 여기서 통과한다.
        stopped.at += timedelta(minutes=55)
        assert await ask(s, "freq", "buy", 1, 100) == limit
        stopped.at += timedelta(minutes=10)
        assert await ask(s, "freq", "buy", 1, 100) is None

    await boot(body)


async def test_second_boot_and_two_years_later_keep_the_state(
    boot: Boot, stopped: StoppedClock, tmp_path: Path
) -> None:
    async def body(s: main.Services) -> dict[str, Any]:
        config = s.config
        paths = [
            config.resolve_path("db.path", "db/ante.db"),
            config.data_root(),
            config.strategy_dir(),
            config.log_dir(),
            config.runtime_pid_path(),
            config.runtime_socket_path(),
        ]
        assert len(paths) == len(_PATH_KEYS)
        root = tmp_path / "config"
        allowed = {path.relative_to(root).parts[0] for path in paths}
        made = {path.name for path in root.iterdir() if path.is_dir()}
        assert {"db", "run", "strategies"} <= made <= allowed
        assert list(Path.cwd().iterdir()) == []
        return await state(s)

    first = await boot(body)
    assert await boot(body) == first
    stopped.at += timedelta(days=730)
    assert await boot(body) == first
