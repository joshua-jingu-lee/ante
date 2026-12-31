"""추적 기록이 없는 예약을 ``ante treasury budgets`` 가 주문마다 보인다 (#3945 W5).

실제 자금, 추적기, 제출 기록과 CLI의 명령이다. 장부마다 서버가 도는 중과 그 자리에서
멈춘 사본의 답을 나란히 본다. 없는 때의 출력은 고치기 전의 소스로 뜬 글과 견준다.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from ante.core.fill_report import Stage
from ante.eventbus.events import OrderApprovedEvent
from ante.ipc import registry
from ante.ipc import requests as ipc_requests
from tests.unit._account_day_totals import ante
from tests.unit._async_test_utils import until
from tests.unit._reservation_table import DEAD, UNTRACKED, _copied, buy
from tests.unit._stop_limit_rig import ACCOUNT, BOT, COST, NO, signal
from tests.unit._unanswered_rig import DAY, World
from tests.unit._untracked_rig import (
    IDLE,
    SECOND,
    live,
    none,
    serving,
    shown,
    stopped,
    virtual,
)

BEFORE = Path(__file__).parents[1] / "fixtures" / "treasury_budgets_before.json"
KEY = "untracked_reservations"
type Rows = list[dict[str, Any]]


async def test_without_such_a_reservation_the_output_is_unchanged(
    tmp_path: Path,
) -> None:
    assert await none(tmp_path) == json.loads(BEFORE.read_text(encoding="utf-8"))


# ── 예약의 내력마다 ──


async def _unknown(at: World) -> None:
    await buy(at, "limit", "답 없음", "체결 0")


async def _untracked(at: World) -> None:
    await buy(at, "limit", UNTRACKED, "부분 체결")


async def _dead(at: World) -> None:
    await buy(at, "limit", DEAD, "체결 0")


async def _ended(at: World) -> None:
    at.keep_unrevived()
    await buy(at, "limit", UNTRACKED, "체결 0")
    for _ in range(2):
        at.exchange.close()
        at.hands.clock.advance(DAY)
        await at.poll()


async def _tracked_too(at: World) -> None:
    """추적된 매수가 있는 봇이 매수 둘의 답을 잃는다."""
    at.repeat()
    await buy(at, "limit", "성공", "부분 체결")
    for answer in (TimeoutError, ConnectionResetError):
        at.hands.clock.advance(1.0)
        at.exchange.refusals = [answer]
        await at.desk.give(signal("limit"))


HISTORIES: dict[str, tuple[Callable[[World], Awaitable[None]], list[str]]] = {
    "접수 여부를 모름": (_unknown, ["unanswered"]),
    "접수됐는데 추적하지 못함": (_untracked, ["unanswered"]),
    "보내는 도중에 서버가 죽음": (_dead, ["unanswered"]),
    "끝냈고 예약이 남음": (_ended, ["ended"]),
    "추적된 것과 모르는 것 둘": (_tracked_too, ["unanswered", "unanswered"]),
}
BOTS: dict[str, tuple[str, ...]] = {
    "봇 하나": (),
    "봇 둘": (SECOND,),
    "예약이 없는 봇도": (SECOND, IDLE),
}


def _listed(texts: dict[str, str]) -> dict[str, Rows]:
    """봇마다의 줄. JSON과 글이 같은 것을 담고, 없는 봇에는 칸이 없다."""
    assert texts["json | 모두"] == texts["json | 한 계좌"]
    assert texts["text | 모두"] == texts["text | 한 계좌"]
    items = json.loads(texts["json | 모두"])["data"]["budgets"]
    assert all(item[KEY] for item in items if KEY in item)
    found = {item["bot_id"]: item[KEY] for item in items if KEY in item}
    text = texts["text | 모두"].splitlines()[2 + len(items) :]
    if not found:
        assert text == []
        return found
    blank, title, head, _, *lines = text
    assert (blank, title) == ("", "추적 기록 없는 예약")
    names = ["account_id", "bot_id", "order_id", "symbol", "amount"]
    names += ["submitted_at", "state"]
    assert [cell.strip() for cell in head.split(" | ")] == names
    assert [[cell.strip() for cell in line.split(" | ")] for line in lines] == [
        [ACCOUNT, bot, *(str(row[name]) for name in names[2:])]
        for bot, rows in found.items()
        for row in rows
    ]
    return found


async def _asked(at: Any, where: Path) -> dict[str, Rows]:
    """도는 중과 멈춤의 답이 같고, 합이 「예약에서 추적된 것을 뺀 것」과 같다."""
    desk = at.desk if isinstance(at, World) else at
    before = await _tables(desk.db)
    texts = await shown(where)
    assert await shown(stopped(where)) == texts
    assert await _tables(desk.db) == before, "읽기만 해야 한다"
    found = _listed(texts)
    tracked = {
        row["order_id"]
        for row in await desk.db.fetch_all("SELECT order_id FROM order_tracker")
    }
    for budget in desk.treasury.list_budgets():
        held = desk.treasury.get_reservations(budget.bot_id)
        rest = {i: amount for i, amount in held.items() if i not in tracked}
        rows = found.pop(budget.bot_id, [])
        assert {r["order_id"]: r["amount"] for r in rows} == rest
        followed = math.fsum(held[i] for i in held.keys() & tracked)
        assert math.fsum(rest.values()) == pytest.approx(budget.reserved - followed)
        found |= {budget.bot_id: rows} if rows else {}
    return found


async def _tables(db: Any) -> list[Rows]:
    return [
        await db.fetch_all("SELECT * FROM treasury_reservations"),
        await db.fetch_all("SELECT * FROM order_submissions"),
        await db.fetch_all("SELECT * FROM order_tracker"),
        await db.fetch_all("SELECT * FROM bot_budgets"),
    ]


@pytest.mark.parametrize("bots", BOTS)
@pytest.mark.parametrize("history", HISTORIES)
async def test_every_reservation_without_a_tracked_order_is_listed(
    tmp_path: Path, history: str, bots: str
) -> None:
    make, states = HISTORIES[history]
    async with live(tmp_path / "server") as at:
        await make(at)
        where = serving(at.hands.path)
        for i, bot in enumerate(BOTS[bots]):
            await at.desk.treasury.allocate(bot, 500.25)
            if bot != IDLE:
                await at.desk.treasury.reserve_for_order(bot, f"o-{i}", 12.5)
        found = await _asked(at, where)
        assert [r["state"] for r in found[BOT]] == states
        store = at.desk.tracker.submissions
        records = {s.order_id: s for s in store.left(ACCOUNT)}
        asked = {s.order_id for s in store.unanswered(ACCOUNT, Stage)}
        for row in found[BOT]:
            record = records[row["order_id"]]
            assert (row["symbol"], row["submitted_at"]) == (
                record.symbol,
                record.submitted_at,
            )
            assert (row["state"] == "unanswered") is (row["order_id"] in asked)
        assert found[BOT] == sorted(found[BOT], key=lambda r: r["submitted_at"])
        alone = [{**NOTHING, "order_id": "o-0", "amount": 12.5}]
        assert found.get(SECOND, []) == (alone if SECOND in BOTS[bots] else [])


NOTHING = {"symbol": None, "submitted_at": None, "state": "unrecorded"}


async def test_a_buy_that_is_being_sent_is_listed(tmp_path: Path) -> None:
    """보내기 바로 앞은 제출 기록이 없고, 답을 기다리는 동안은 있다."""
    async with live(tmp_path / "server") as at:
        exchange, where = at.exchange, serving(at.hands.path)
        early: list[dict[str, Rows]] = []

        async def look(_: OrderApprovedEvent) -> None:
            early.append(await _asked(at, where))

        at.desk.bus.subscribe(OrderApprovedEvent, look, priority=1000)
        exchange.gate.clear()
        going = asyncio.ensure_future(at.desk.give(signal("limit")))
        try:
            await until(lambda: exchange.waiting or going.done(), "증권사의 답")
            [sent] = (await _asked(at, where))[BOT]
        finally:
            exchange.gate.set()
            [order_id] = await asyncio.wait_for(going, 10)
        assert early == [{BOT: [{**NOTHING, "order_id": order_id, "amount": COST}]}]
        assert (sent["order_id"], sent["state"]) == (order_id, "unanswered")
        assert sent["amount"] == COST and sent["submitted_at"]
        assert await _asked(at, where) == {}


async def test_the_buys_of_a_virtual_account_have_no_record(tmp_path: Path) -> None:
    async with virtual(tmp_path / "server") as stack:
        await stack.treasury.allocate(SECOND, 500.25)
        await stack.treasury.reserve_for_order(BOT, "v-1", 100.25)
        await stack.treasury.reserve_for_order(SECOND, "v-2", 50.5)
        found = await _asked(stack, serving(stack.path))
        assert found == {
            BOT: [{**NOTHING, "order_id": "v-1", "amount": 100.25}],
            SECOND: [{**NOTHING, "order_id": "v-2", "amount": 50.5}],
        }


@pytest.mark.parametrize(
    ("tables", "listed"),
    [
        (["order_submissions"], 2),
        (["order_submissions", "order_tracker"], 3),
    ],
)
async def test_a_ledger_without_the_record_lists_them_as_unrecorded(
    tmp_path: Path, tables: list[str], listed: int
) -> None:
    """올린 뒤 서버를 띄우지 않은 DB. 추적된 주문은 여전히 싣지 않는다."""
    async with live(tmp_path / "server") as at:
        await _tracked_too(at)
        db, held = at.desk.db, at.desk.reserved()
        for table in tables:
            await db.execute(f"DROP TABLE {table}")
        rows = _listed(await shown(serving(at.hands.path)))[BOT]
        assert len(rows) == listed <= len(held) == 3
        for row in rows:
            order_id = row["order_id"]
            want = {**NOTHING, "order_id": order_id, "amount": held[order_id]}
            assert row == want


@pytest.mark.parametrize(
    ("failing", "state"),
    [
        (("treasury_reservations",), "unrecorded"),
        (("treasury_reservations", "order_submissions"), "unanswered"),
    ],
)
async def test_a_refused_buy_that_was_not_released_stays_listed(
    tmp_path: Path, failing: tuple[str, ...], state: str
) -> None:
    """거부된 뒤 해제의 저장이 실패한 예약은 되풀이해 물어도 남아 있다. 기록의 지움도
    실패했으면 서버는 모르는 주문으로 보지 않는데 ``unanswered`` 로 보인다."""
    async with live(tmp_path / "server") as at:
        db: Any = at.desk.db
        real = db.execute

        async def broken(sql: str, params: Any = ()) -> Any:
            if any(f"DELETE FROM {table}" in sql for table in failing):
                raise OSError("disk I/O error")
            return await real(sql, params)

        db.execute = broken
        at.exchange.refusals = [NO]
        [order_id] = await at.desk.give(signal("limit"))
        db.execute = real
        assert at.desk.tracker.submissions.unanswered(ACCOUNT, Stage) == []
        for _ in range(2):
            [row] = (await _asked(at, serving(at.hands.path)))[BOT]
            assert (row["order_id"], row["state"]) == (order_id, state)
            at.hands.clock.advance(60.0)
            await at.poll()


async def test_a_reservation_left_by_an_older_version_is_unrecorded(
    tmp_path: Path,
) -> None:
    """제출 기록이 없던 버전의 DB를 올려 띄운 뒤에도, 추적되지 않은 옛 예약은 되풀이해
    물어도 ``unrecorded`` 로 남아 있다."""
    async with live(tmp_path / "server") as at:
        await at.desk.treasury.reserve_for_order(BOT, "old-1", 100.25)
        await at.desk.db.execute("DROP TABLE order_submissions")
        at.hands.path = _copied(at)
        await at.reboot()
        assert await at.desk.db.fetch_all("SELECT * FROM order_submissions") == []
        where = serving(at.hands.path)
        for _ in range(2):
            found = await _asked(at, where)
            assert found == {BOT: [{**NOTHING, "order_id": "old-1", "amount": 100.25}]}
            at.hands.clock.advance(DAY)
            await at.poll()


# ── 봇의 예약의 합이 보이는 자리 ──


async def test_the_sum_of_a_bot_is_shown_in_two_places(tmp_path: Path) -> None:
    """합은 ``treasury budgets`` 와 ``bot status`` 에 있고 ``bot info`` 에는 없다.
    주문마다의 것은 앞의 하나에만 있다."""
    async with live(tmp_path / "server") as at:
        await _unknown(at)
        services: Any = SimpleNamespace(
            bot_manager=at.desk.manager, treasury_manager=at.desk.treasuries
        )
        answers = {
            "bot.info": await registry._handle_bot_info(
                services, ipc_requests.BotInfoRequest(bot_id=BOT), "cli"
            ),
            "bot.status": await registry._handle_bot_status(
                services, ipc_requests.BotStatusRequest(bot_id=BOT), "cli"
            ),
        }
        where = serving(at.hands.path)
        budgets = await shown(where)

        async def ipc_send(command: str, *_: Any, **__: Any) -> dict[str, Any]:
            answer: dict[str, Any] = answers[command]
            return answer

        with patch("ante.cli.commands.ipc_helpers.ipc_send", ipc_send):
            texts = {
                (name, mode): (
                    await asyncio.to_thread(ante, where, "bot", name, BOT, mode=mode)
                ).stdout
                for name in ("info", "status")
                for mode in ("json", "text")
            }
        offline = await asyncio.to_thread(
            ante, stopped(where), "bot", "info", BOT, mode="json"
        )
        assert BOT in offline.stdout and "reserved" not in offline.stdout
        for (name, mode), text in texts.items():
            assert (str(COST) in text and "reserved" in text) is (name == "status"), (
                name,
                mode,
            )
            assert KEY not in text and "추적 기록 없는" not in text
        assert all(
            str(COST) in text and "reserved" in text for text in budgets.values()
        )
        assert all(KEY in text for name, text in budgets.items() if "json" in name)
