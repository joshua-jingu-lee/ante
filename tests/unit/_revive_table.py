"""추적하지 못한 주문을 되살리는 폴의 기다림마다 다른 일을 끼우는 틀 (#3945 W2).

봇 관리자, 규칙, 자금, 게이트웨이, 추적기, 제출 기록, 반영, 폴러, 대사와 DB가 실제이고
증권사의 HTTP와 시계만 가짜다.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ante.bot.desired_store import DesiredStore
from ante.bot.exceptions import BotError
from ante.bot.lifecycle import Desired
from ante.bot.outbound import Standing
from ante.core import clock
from ante.trade.order_tracker import OPEN_STATUSES
from ante.treasury import Treasury
from tests.unit._reservation_table import _copied
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    KST,
    LOT,
    SYMBOL,
    Hands,
    signal,
    stop_limit,
    within,
)
from tests.unit._unanswered_readers import opened
from tests.unit._unanswered_rig import DAY, KilledError, World
from tests.unit.test_unanswered_books import book, reconcile

ORDERS = (("limit", "buy"), ("market", "buy"), ("stop_limit", "buy"), ("limit", "sell"))
OPEN, PART, WHOLE, GONE = "열림", "일부 체결", "전부 체결", "일부 체결 뒤 취소됨"
FACTS = {OPEN: 0.0, PART: 4.0, WHOLE: 10.0, GONE: 4.0}
CHECKS = ("끝을 봄", "번호를 봄", "봇을 봄")
SPOTS = (
    "폴의 앞",
    *(f"쓰기의 앞, {c}" for c in CHECKS),
    *(f"쓰기의 안, {c}" for c in CHECKS),
    "적은 뒤",
    "감시를 읽은 뒤",
    "열린 주문을 읽은 뒤",
    "묻기 앞",
    "답을 받은 뒤",
    "반영한 뒤",
)
RECONCILE, SYNC, STOP, DELETE = "대사", "예약의 회수", "봇의 정지", "봇의 삭제"
BLIND = "이력을 읽지 못한 채 봇의 정지"
UNSAVED = "저장하지 못한 봇의 삭제"
HIDDEN, HIDDEN_STOP = "행이 빠진 이력", "행이 빠진 이력과 봇의 정지"
CUT, DIE = "폴의 취소", "서버의 죽음"
ACTS = (RECONCILE, SYNC, DELETE)
"장부를 고치는 일과 봇의 삭제. ``test_revive_orders.py`` 가 돈다."
CUT_ACTS = (UNSAVED, CUT, DIE)
"저장이나 폴이나 서버가 끊기는 일. ``test_revive_cut_polls.py`` 가 돈다."
ROW_ACTS = (STOP, BLIND, HIDDEN, HIDDEN_STOP)
"정지와, 이력이나 행이 빠지는 일. ``test_revive_lost_rows.py`` 가 돈다."
CELLS = list(product(ORDERS, FACTS, SPOTS))


async def place(
    at: World, kind: str, side: str, *, tracked: bool = False, size: float = LOT
) -> None:
    """번호를 받고도 추적 기록을 만들지 못한 주문 하나. ``tracked`` 면 만든다."""
    at.sent_on = clock.now(KST).strftime("%Y%m%d")
    tracker: Any = at.desk.tracker
    real = tracker.open

    async def failing(**_: Any) -> None:
        raise OSError("disk I/O error")

    if not tracked:
        tracker.open = failing
    try:
        plain = kind != "stop_limit"
        order = signal(kind, side, size) if plain else stop_limit(side)
        [at.order_id] = await at.desk.give(order)
    finally:
        tracker.open = real
    at.number = list(at.exchange.orders)[-1]


def happen(at: World, fact: str) -> None:
    """증권사에서 그 주문에 난 일."""
    if FACTS[fact]:
        at.exchange.fill(FACTS[fact], 995.0, at.number)
    if fact == GONE:
        order = at.exchange.orders[at.number]
        order.open = False
        order.row["cncl_yn"] = "Y"


async def filled(at: World) -> float:
    """장부에 든 그 주문의 체결의 수량."""
    return _committed(at)[1]


def _committed(at: World) -> tuple[str | None, float]:
    """지금 커밋된 그 주문의 추적의 상태와 장부의 체결의 수량. 기다리지 않는다."""
    url = f"{Path(at.desk.db._db_path).resolve().as_uri()}?mode=ro"
    with contextlib.closing(sqlite3.connect(url, uri=True)) as db:
        return db.execute(
            """SELECT (SELECT status FROM order_tracker WHERE order_id = ?1),
                      (SELECT COALESCE(SUM(quantity), 0.0) FROM trades
                        WHERE order_id = ?1 AND status = 'filled')""",
            (at.order_id,),
        ).fetchone()


def happened(at: World) -> float:
    return float(at.exchange.orders[at.number].row["tot_ccld_qty"])


def wrong(at: World) -> list[str]:
    """지금 서 있으면 안 되는 상태. 언제 보아도 비어야 한다.

    DB와 메모리를 한 순간에 읽는다. 읽는 사이에 기다리면 그동안 끝난 환수의 앞뒤가
    섞여, 있은 적이 없는 상태가 보인다.
    봇의 삭제는 끝을 기다리지 않고 예약을 푼다. 삭제가 도는 동안의 예약은 보지 않는다.
    """
    desk, tracker, found = at.desk, at.desk.tracker, []
    status, done = _committed(at)
    if done > happened(at):
        found.append("두 번 든 체결")
    if status == "failed":
        found.append("실패로 닫힌 주문")
    if desk.treasury.get_budget(BOT) is None:
        if status in OPEN_STATUSES:
            found.append("환수된 봇의 열린 주문")
        return found
    if done < happened(at):
        if not tracker.doubts(ACCOUNT):
            found.append("반영의 앞에 열린 관문")
        if tracker.known_doubt(ACCOUNT, SYMBOL) is None:
            found.append("반영의 앞에 고칠 수 있는 대사")
    row = at.exchange.orders[at.number]
    assert desk.manager is not None
    deleting = desk.manager._standing(BOT) in (Standing.DELETING, Standing.ABSENT)
    buys = row.row["sll_buy_dvsn_cd"] == "02" and not deleting
    if buys and not desk.reserved().get(at.order_id):
        if row.open:
            found.append("살아 있는데 풀린 예약")
        if done < happened(at):
            found.append("지출보다 먼저 풀린 예약")
    return found


@dataclass
class Turn:
    """폴 하나의 어느 기다림에 끼우는 일 하나."""

    at: World
    spot: str
    act: str
    seen: list[str] = field(default_factory=list)
    works: list[asyncio.Future[Any]] = field(default_factory=list)
    polling: asyncio.Task[None] | None = None
    fired: bool = False
    inside: bool = False

    async def here(self, spot: str) -> None:
        """기다림 하나에 닿았다."""
        self.seen += [f"{spot}: {w}" for w in wrong(self.at)]
        if spot != self.spot or self.fired:
            return
        self.fired = True
        if self.act == CUT:
            assert self.polling is not None
            self.polling.cancel()
            await asyncio.sleep(0)
            return
        if self.act == DIE:
            self.at.hands.path = _copied(self.at)
            raise KilledError(spot)
        work = asyncio.ensure_future(ACTING[self.act](self.at))
        self.works.append(work)
        if self.inside:
            for _ in range(20):
                await asyncio.sleep(0)
        else:
            await within(asyncio.wait({work}))

    def hook(self) -> Callable[[], None]:
        """폴이 지나는 자리들을 감싼다. 되돌리는 것을 준다."""
        desk = self.at.desk
        tracker, poller = desk.tracker, desk.poller
        places: list[tuple[Any, str]] = [
            (tracker.submissions, "revivable"),
            (tracker, "order_by_number"),
            (tracker, "_may_revive"),
            (tracker, "open"),
            (tracker, "get_late_fill_watch"),
            (tracker, "get_open_orders"),
            (poller, "_ask"),
            (poller, "_take"),
        ]
        real = {name: getattr(owner, name) for owner, name in places}

        def check(name: str, what: str) -> Any:
            async def asked(*given: Any) -> Any:
                answer = await real[name](*given)
                side = "안" if self.inside else "앞"
                await self.here(f"쓰기의 {side}, {what}")
                return answer

            return asked

        def read(name: str, spot: str) -> Any:
            async def asked(*given: Any) -> Any:
                answer = await real[name](*given)
                await self.here(spot)
                return answer

            return asked

        async def opened(**given: Any) -> None:
            self.inside = True
            try:
                await real["open"](**given)
            finally:
                self.inside = False
            await self.here("적은 뒤")

        async def ask(*given: Any, **more: Any) -> Any:
            await self.here("묻기 앞")
            answer = await real["_ask"](*given, **more)
            await self.here("답을 받은 뒤")
            return answer

        async def take(*given: Any) -> Any:
            answer = await real["_take"](*given)
            await self.here("반영한 뒤")
            return answer

        fake = {
            **{
                name: check(name, what)
                for name, what in zip(
                    ("revivable", "order_by_number", "_may_revive"), CHECKS, strict=True
                )
            },
            "open": opened,
            "get_late_fill_watch": read("get_late_fill_watch", "감시를 읽은 뒤"),
            "get_open_orders": read("get_open_orders", "열린 주문을 읽은 뒤"),
            "_ask": ask,
            "_take": take,
        }
        for owner, name in places:
            setattr(owner, name, fake[name])

        def undo() -> None:
            for owner, name in places:
                setattr(owner, name, real[name])

        return undo

    async def run(self) -> None:
        """그 일을 끼운 폴 하나와, 끼운 일의 끝. 죽었으면 기동 뒤의 대사까지다."""
        undo = self.hook()

        async def poll() -> None:
            await self.here("폴의 앞")
            await self.at.poll()

        self.polling = asyncio.ensure_future(poll())
        try:
            await asyncio.wait({self.polling}, timeout=20.0)
            assert self.polling.done()
            if self.works:
                await asyncio.wait(self.works, timeout=20.0)
                assert all(work.done() for work in self.works)
        finally:
            undo()
        if self.act == DIE and self.fired:
            await self.at.reboot()
            self.seen += [f"다시 띄운 뒤: {w}" for w in wrong(self.at)]
            await reconcile(self.at)
        elif not self.polling.cancelled() and (error := self.polling.exception()):
            raise error
        for work in self.works:
            work.result()


async def _delete(at: World) -> None:
    assert at.desk.manager is not None
    with contextlib.suppress(BotError):
        await at.desk.manager.remove_bot(BOT)


async def _stop(at: World) -> None:
    await at.desk.stop()


async def _blind(at: World) -> None:
    """그 뒤의 이력의 조회는 ``settle`` 까지 실패한다."""
    at.exchange.down = True  # type: ignore[attr-defined]
    await at.desk.stop()


async def _hidden(at: World) -> None:
    """그 뒤의 온전한 이력에 그 주문의 행이 ``settle`` 까지 없다."""
    at.exchange.hidden = {at.number}


async def _hidden_stop(at: World) -> None:
    await _hidden(at)
    await at.desk.stop()


async def _unsaved(at: World) -> None:
    """삭제의 저장이 실패하고, 환수가 예산을 지우기 앞에 폴이 한 번 본다."""
    save, release = DesiredStore.save, Treasury.release_budget

    async def saved(self: Any, bot_id: str, desired: Desired, *a: Any, **k: Any) -> Any:
        if desired is Desired.DELETE:
            async with at.desk.db._write_lock:
                raise OSError("disk I/O error")
        return await save(self, bot_id, desired, *a, **k)

    async def released(self: Any, bot_id: str) -> float:
        await at.desk.poller._unanswered.look()
        return await release(self, bot_id)

    with (
        patch.object(DesiredStore, "save", saved),
        patch.object(Treasury, "release_budget", released),
    ):
        await _delete(at)


async def _sync(at: World) -> None:
    await at.desk.treasury._release_expired_reservations()


ACTING: dict[str, Callable[[World], Awaitable[None]]] = {
    RECONCILE: reconcile,
    SYNC: _sync,
    STOP: _stop,
    BLIND: _blind,
    DELETE: _delete,
    UNSAVED: _unsaved,
    HIDDEN: _hidden,
    HIDDEN_STOP: _hidden_stop,
}


async def money(at: World) -> tuple[Any, ...]:
    """그 봇의 돈과 예약과 보유."""
    treasury = at.desk.treasury
    budget = treasury.get_budget(BOT)
    return (
        budget and (round(budget.available, 4), round(budget.spent, 4)),
        sorted(round(v, 4) for v in treasury.get_reservations(BOT).values()),
        await book(at),
    )


async def settle(at: World) -> list[tuple[Any, ...]]:
    """뒤의 폴들. 같은 날의 대사와 날이 바뀐 뒤까지의 돈과 보유를 준다."""
    seen = []
    at.exchange.down = False  # type: ignore[attr-defined]
    at.exchange.hidden = set()
    for _ in range(2):
        at.hands.clock.advance(60.0)
        await at.poll()
        await reconcile(at)
    seen.append(await money(at))
    at.exchange.close()
    at.hands.clock.advance(DAY)
    for _ in range(2):
        at.hands.clock.advance(60.0)
        await at.poll()
    await reconcile(at)
    seen.append(await money(at))
    return seen


@contextlib.asynccontextmanager
async def ledger(folder: Path, name: str) -> Any:
    """칸 하나의 새 DB와 시계."""
    manual = Hands(folder / "clock").clock
    with clock.use_clock(manual):
        async with opened(folder / f"{name}.db", manual) as at:
            at.reclaims = True
            yield at


_NORMAL: dict[tuple[Any, str], Any] = {}


async def _tracked(folder: Path) -> dict[tuple[Any, str], Any]:
    """처음부터 추적된 주문의 끝의 돈과 보유. 프로세스마다 한 번 잰다."""
    if _NORMAL:
        return _NORMAL
    found = {}
    for i, (order, fact) in enumerate((o, f) for o in ORDERS for f in FACTS):
        async with ledger(folder, f"tracked-{i}") as at:
            await place(at, *order, tracked=True)
            happen(at, fact)
            await at.poll()
            found[order, fact] = await settle(at)
    _NORMAL.update(found)
    return _NORMAL


async def broken(folder: Path, act: str) -> list[Any]:
    """칸마다 틀린 것. 환수가 도는 동안 막 보인 주문은 그 환수의 끝이 닫는다.
    끝에는 열린 것이 없고, 그동안 열린 것으로 적힌 주문은 증권사에 살아 있지 않다."""
    normal = await _tracked(folder)
    found: list[Any] = []
    for i, (order, fact, spot) in enumerate(CELLS):
        cell = (order, fact, spot)
        async with ledger(folder, str(i)) as at:
            await place(at, *order)
            happen(at, fact)
            turn = Turn(at, spot, act)
            await turn.run()
            assert turn.fired, cell
            late = {w for w in turn.seen if w.endswith("환수된 봇의 열린 주문")}
            found += [(cell, w) for w in turn.seen if w not in late]
            alive = at.exchange.orders[at.number].open
            found += [(cell, w) for w in late if alive or act not in (DELETE, UNSAVED)]
            found += [(cell, w) for w in wrong(at)]
            end = await settle(at)
            found += [(cell, w) for w in wrong(at)]
            record = await at.desk.tracker.get(at.order_id)
            if act in (DELETE, UNSAVED):
                continue
            if record is None:
                found.append((cell, "되살아나지 않은 주문"))
            if await filled(at) != happened(at):
                found.append((cell, "장부에 들지 않은 체결"))
            if at.desk.tracker.doubts(ACCOUNT):
                found.append((cell, "풀리지 않은 까닭"))
            if act not in (STOP, BLIND, HIDDEN_STOP) and end != normal[order, fact]:
                found.append((cell, end, normal[order, fact]))
    return found
