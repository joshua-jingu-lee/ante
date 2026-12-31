"""``treasury budgets`` 가 읽는 사이에 서버의 일이 끝나도 거짓 줄이 없다 (#3945 W5).

명령을 다른 스레드에서 그대로 돌리고, 그 조회 하나하나의 바로 앞에서 서버의 일 하나를
끝낸다. 답은 그 일의 앞과 뒤의 답과 견준다.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from ante.core.database import Database
from ante.eventbus.events import OrderApprovedEvent
from ante.trade.order_submissions import untracked_reservations
from tests.unit._account_day_totals import ante
from tests.unit._async_test_utils import until
from tests.unit._reservation_table import UNTRACKED, buy
from tests.unit._stop_limit_rig import ACCOUNT, BOT, NO, signal, within
from tests.unit._unanswered_rig import DAY, World
from tests.unit._untracked_rig import live, serving

KEY = "untracked_reservations"
RESERVATIONS = "SELECT order_id, bot_id, remaining FROM treasury_reservations"
"예산의 행을 읽은 뒤에 예약의 행을 읽는 문장(자금의 적재)."
type Act = Callable[[], Awaitable[Any]]
type Answer = tuple[float, list[dict[str, Any]]]


async def _sending(at: World, *answers: Any) -> Act:
    """증권사의 답을 기다리는 매수. 답이 오게 하는 일을 준다."""
    at.exchange.refusals = list(answers)
    at.exchange.gate.clear()
    going = asyncio.ensure_future(at.desk.give(signal("limit")))
    await until(lambda: at.exchange.waiting or going.done(), "증권사의 답")

    async def finish() -> None:
        at.exchange.gate.set()
        await asyncio.wait_for(going, 10)

    return finish


async def _approved(at: World, *answers: Any) -> Act:
    """예약하고 아직 보내지 않은 매수. 끝까지 보내는 일을 준다."""
    at.exchange.refusals = list(answers)
    here, go = asyncio.Event(), asyncio.Event()

    async def hold(_: OrderApprovedEvent) -> None:
        here.set()
        await asyncio.wait_for(go.wait(), 10)

    at.desk.bus.subscribe(OrderApprovedEvent, hold, priority=1000)
    going = asyncio.ensure_future(at.desk.give(signal("limit")))
    await asyncio.wait_for(here.wait(), 10)

    async def finish() -> None:
        go.set()
        await asyncio.wait_for(going, 10)

    return finish


async def _idle(at: World, *answers: Any) -> Act:
    async def finish() -> None:
        at.exchange.refusals = list(answers)
        await at.desk.give(signal("limit"))

    return finish


async def _ended(at: World) -> Act:
    await buy(at, "limit", UNTRACKED, "체결 0")
    for _ in range(2):
        at.exchange.close()
        at.hands.clock.advance(DAY)
        await at.poll()
    return at.desk.stop


async def _unknown(at: World) -> Act:
    await buy(at, "limit", "답 없음", "체결 0")
    manager = at.desk.manager
    assert manager is not None
    return lambda: within(manager.remove_bot(BOT))


async def _partly(at: World) -> Act:
    await buy(at, "limit", "성공", "부분 체결")
    return at.poll


ACTS: dict[str, Callable[[World], Awaitable[Act]]] = {
    "새 매수가 접수됨": _idle,
    "새 매수가 답을 잃음": lambda at: _idle(at, TimeoutError),
    "새 매수가 거부됨": lambda at: _idle(at, NO),
    "보내던 매수가 접수됨": _sending,
    "보내던 매수가 거부됨": lambda at: _sending(at, NO),
    "보내던 매수가 답을 잃음": lambda at: _sending(at, TimeoutError),
    "승인된 매수가 접수됨": _approved,
    "승인된 매수가 거부됨": lambda at: _approved(at, NO),
    "승인된 매수가 답을 잃음": lambda at: _approved(at, TimeoutError),
    "끝낸 매수의 봇이 멈춤": _ended,
    "모르는 매수의 봇을 지움": _unknown,
    "추적된 매수의 체결": _partly,
}


async def _ask(where: Path) -> Answer:
    told = await asyncio.to_thread(ante, where, "treasury", "budgets")
    assert told.exit_code == 0, told.output
    items = {i["bot_id"]: i for i in json.loads(told.stdout)["data"]["budgets"]}
    item = items.get(BOT, {"reserved": 0.0})
    return item["reserved"], item.get(KEY, [])


async def _ask_around(
    where: Path, number: int, act: Act, monkeypatch: pytest.MonkeyPatch
) -> tuple[Answer, str]:
    """명령의 ``number`` 째 조회의 바로 앞에서 일을 끝낸 답과 그 조회의 글."""
    loop, server = asyncio.get_running_loop(), threading.current_thread()
    real, seen = Database.fetch_all, []

    async def fetch_all(db: Database, sql: str, *more: Any, **named: Any) -> Any:
        if threading.current_thread() is not server:
            seen.append(sql)
            if len(seen) == number:

                async def finish() -> None:
                    await act()

                done = asyncio.run_coroutine_threadsafe(finish(), loop)
                await asyncio.wait_for(asyncio.wrap_future(done), 30)
        return await real(db, sql, *more, **named)

    with monkeypatch.context() as patched:
        patched.setattr(Database, "fetch_all", fetch_all)
        answer = await _ask(where)
    return answer, seen[number - 1] if len(seen) >= number else ""


async def counted(
    folder: Path, name: str, monkeypatch: pytest.MonkeyPatch
) -> Counter[str]:
    """그 일을 조회마다의 앞에 끼운 칸들의 셈."""
    found: Counter[str] = Counter()
    for number in range(1, 100):
        async with live(folder / f"{number}") as at:
            at.repeat()
            act = await ACTS[name](at)
            where = serving(at.hands.path)
            first = await _ask(where)
            answer, sql = await _ask_around(where, number, act, monkeypatch)
            if not sql:
                await act()
                return found
            last = await _ask(where)
            rows = await at.desk.db.fetch_all("SELECT order_id FROM order_tracker")
        tracked = {row["order_id"] for row in rows}
        reserved, lines = answer
        listed = sum(line["amount"] for line in lines)
        inside = sql.startswith(RESERVATIONS)
        found["칸"] += 1
        found["없던 줄"] += any(x not in first[1] + last[1] for x in lines)
        found["추적된 줄"] += any(
            x["order_id"] in tracked and x not in first[1] for x in lines
        )
        found["더 많음, 적재의 틈"] += listed > reserved and inside
        found["더 많음, 그 밖"] += listed > reserved and not inside
        found["더 적음"] += answer not in (first, last) and listed < reserved
    raise AssertionError("조회가 끝나지 않는다")


@pytest.mark.parametrize("name", ACTS)
async def test_no_line_is_false_whatever_ends_between_the_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """어긋남은 두 쪽 다 있다: 예산을 읽은 뒤 예약된 것은 줄이 더 많고(자금의 적재의
    틈), 그 뒤에 풀리거나 추적된 것은 줄이 더 적다."""
    found = await counted(tmp_path, name, monkeypatch)
    assert found["칸"] >= 4
    assert (found["없던 줄"], found["추적된 줄"], found["더 많음, 그 밖"]) == (0, 0, 0)
    assert found["더 많음, 적재의 틈"] == (name == "새 매수가 답을 잃음")


async def test_the_read_and_the_saves_of_the_server_do_not_wait_for_each_other(
    tmp_path: Path,
) -> None:
    """읽던 문장을 연 채로 서버가 매수를 예약하고 적고 추적하고, 서버의 저장이 열린
    동안에도 읽는다. 잠금을 기다리지 않는 연결로 본다."""
    async with live(tmp_path / "server") as at:
        at.repeat()
        for _ in range(2):
            at.exchange.refusals = [TimeoutError]
            await at.desk.give(signal("limit"))
        asked: list[tuple[str, Any]] = []

        class Seen:
            async def fetch_all(self, sql: str, params: Any = ()) -> Any:
                asked.append((sql, params))
                return await at.desk.db.fetch_all(sql, params)

        seen: Any = Seen()
        listed = (await untracked_reservations(seen, ACCOUNT))[BOT]
        sql, params = asked[-1]
        await at.desk.db.execute("PRAGMA busy_timeout=0")
        with closing(sqlite3.connect(at.hands.path, timeout=0)) as reader:
            reading = reader.execute(sql, params)
            assert reading.fetchone() is not None and not reader.in_transaction
            [order_id] = await at.desk.give(signal("limit"))
            assert await at.desk.status(order_id) == "open"
            assert order_id in at.desk.reserved()
            assert len(reading.fetchall()) == len(listed) - 1 == 1
            async with at.desk.db.transaction():
                await at.desk.db.execute("DELETE FROM treasury_reservations")
                assert len(reader.execute(sql, params).fetchall()) == 2
                await at.desk.db.execute(
                    "INSERT INTO treasury_reservations (order_id, bot_id, account_id, "
                    "remaining) VALUES (?, ?, ?, ?)",
                    (order_id, BOT, ACCOUNT, 1.0),
                )
