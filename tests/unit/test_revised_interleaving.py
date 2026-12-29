"""정정한 주문의 번호의 적기와 메모리와 폴이 엇갈려도 하나로 맞는다 (#3946)."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from ante.core.uncancelled import run_to_end
from tests.unit._budget_overlap_rig import Probe, Watch
from tests.unit._leftover_rig import rounds
from tests.unit._revised_rig import PRICE, Applied, Revised, fresh, lost
from tests.unit._stop_limit_rig import ACCOUNT as ACC
from tests.unit._stop_limit_rig import Hands, hands, within

__all__ = ["hands"]

NUMBERS = "order_broker_numbers"
MOST = 90
"한 길의 기다림의 상한. 넘으면 표가 끝까지 돌지 않은 것이다."


def _agrees(saved: Any, held: Any) -> bool:
    """DB의 기록과 메모리의 열린 주문이 같은 번호와 누적을 말한다."""
    names = ("broker_order_id", "number_unknown", "recorded_filled_qty", "status")
    return all(getattr(saved, n) == getattr(held, n) for n in names)


# ── 끊김 ──


async def _asking(at: Revised) -> Callable[[], Awaitable[Any]]:
    """취소의 앞의 물음이 번호를 채운다."""
    await at.submit()
    at.exchange.revisions = [Applied(lost)]
    await at.modify()
    return lambda: at.desk.gateway.cancel_order(at.order_id, account_id=ACC)


async def _polling(at: Revised) -> Callable[[], Awaitable[Any]]:
    """폴의 물음이 번호를 채운다."""
    await _asking(at)
    return at.desk.poller._poll_and_apply


async def _attaching(at: Revised) -> Callable[[], Awaitable[Any]]:
    """폴이 앱에서 정정한 번호를 붙이고 체결을 반영한다."""
    moved = at.exchange.revise(await at.submit(), part=4.0)
    assert moved is not None
    at.exchange.fill(2.0, odno=moved)
    return at.desk.poller._poll_and_apply


async def _filling(at: Revised) -> Callable[[], Awaitable[Any]]:
    """번호를 아는 정정한 주문의 체결."""
    await at.submit()
    await at.modify()
    at.exchange.fill(2.0)
    return at.desk.poller._poll_and_apply


async def _beginning(at: Revised) -> Callable[[], Awaitable[Any]]:
    await at.submit()
    return lambda: at.desk.tracker.begin_modify(at.order_id)


async def _finishing(at: Revised) -> Callable[[], Awaitable[Any]]:
    await (await _beginning(at))()
    return lambda: at.desk.tracker.finish_modify(at.order_id, "새 번호")


async def _dropping(at: Revised) -> Callable[[], Awaitable[Any]]:
    await (await _beginning(at))()
    return lambda: at.desk.tracker.drop_modify(at.order_id)


CUTS = (_asking, _polling, _attaching, _filling, _beginning, _finishing, _dropping)


async def test_a_cut_at_any_wait_leaves_memory_and_the_rows_equal(
    tmp_path: Path, hands: Hands
) -> None:
    """번호를 적는 길마다, 기다리는 자리마다 끊는다."""
    apart: list[tuple[str, int]] = []
    commits = dict.fromkeys((way.__name__ for way in CUTS), 0)
    for way in CUTS:
        for turn in range(1, MOST + 1):
            path = tmp_path / f"{way.__name__}{turn}.db"
            async with fresh(path, hands) as at:
                call = await way(at)
                probe = Probe(Watch(at.desk.db), cut_at=turn)
                await within(probe.run(call()))  # type: ignore[arg-type]
                record = await at.record()
                held = at.desk.tracker.current(record)
                if record.status in ("open", "partially_filled") and not _agrees(
                    record, held
                ):
                    apart.append((way.__name__, turn))
                sites = probe.sites
                if len(sites) >= turn:
                    site = sites[turn - 1]
                    commits[way.__name__] += site.commit and NUMBERS in site.tables
            if len(sites) < turn:
                break
        else:
            raise AssertionError(f"{way.__name__} 이 {MOST}번 안에 끝나지 않았다")
    assert apart == []
    assert all(commits.values()), commits


async def test_a_stop_during_the_question_cancels_the_living_number(
    tmp_path: Path, hands: Hands
) -> None:
    """전략의 취소나 정정이 번호를 묻고 적는 중에 멈춘 봇."""
    for how in ("cancels", "modifies"):
        async with fresh(tmp_path / f"{how}.db", hands) as at:
            await at.submit()
            at.exchange.revisions = [Applied(lost)]
            await at.modify()
            living = list(at.exchange.orders)[-1]
            held = Watch(at.desk.db).hold(frozenset({NUMBERS}))
            asked = {"cancels": [at.order_id], "modifies": [(at.order_id, PRICE - 10)]}
            setattr(at.desk.script, how, asked[how])
            at.desk.script.step.set()
            await within(held.entered.wait())
            stop = asyncio.ensure_future(at.desk.stop())
            await asyncio.sleep(0.02)
            held.release()
            await within(stop)
            await rounds(at.desk, hands, 2)
            assert at.exchange.cancelled_numbers == [living], how
            assert not any(o.open for o in at.exchange.orders.values()), how
            assert (await at.record()).status == "cancelled", how


# ── 엇갈림 ──

POINTS = ("물음의 앞", "물음의 답", "이력의 답", "찾기의 뒤", "적기의 뒤", "폴의 뒤")
STEPS = 3
"정정의 걸음: 적기, 증권사의 답, 채우기와 닫기."


class _Weave:
    """폴의 자리마다 정정의 걸음을 끼운다. ``places`` 는 걸음마다의 자리다."""

    def __init__(self, at: Revised, places: tuple[int, ...]) -> None:
        self.at, self.places = at, places
        self.step = 0
        self.old = self.new = ""

    async def reach(self, point: int) -> None:
        while self.step < STEPS and self.places[self.step] <= point:
            self.step += 1
            await run_to_end(self._take(self.step - 1))

    async def _take(self, step: int) -> None:
        tracker, order_id = self.at.desk.tracker, self.at.order_id
        if step == 0:
            self.old = await tracker.begin_modify(order_id) or ""
            assert self.old
        elif step == 1:
            self.new = self.at.exchange.revise(self.old) or ""
            assert self.new
            self.at.exchange.fill(4.0, odno=self.new)
        else:
            assert await tracker.finish_modify(order_id, self.new)
            tracker.end_modify(order_id)

    def after(self, owner: Any, name: str, point: int) -> None:
        real = getattr(owner, name)

        async def woven(*args: Any, **kwargs: Any) -> Any:
            answer = await real(*args, **kwargs)
            await self.reach(point)
            return answer

        setattr(owner, name, woven)

    async def poll(self) -> None:
        desk = self.at.desk
        self.after(desk.broker, "living_orders", 1)
        self.after(desk.broker, "get_order_history", 2)
        self.after(desk.applier, "_trace", 3)
        self.after(desk.applier, "apply_cumulative", 4)
        await self.reach(0)
        await self.at.poll()
        await self.reach(5)


async def test_a_poll_woven_with_a_modify_ends_with_the_new_number(
    tmp_path: Path, hands: Hands
) -> None:
    """폴의 여섯 자리에 정정의 세 걸음을 끼우는 모든 차례. 성공한 정정은 번호를 안다."""
    wrong: list[Any] = []
    cells = list(itertools.combinations_with_replacement(range(len(POINTS)), STEPS))
    for paper in (False, True):
        for places in cells:
            path = tmp_path / f"{paper}-{''.join(map(str, places))}.db"
            async with fresh(path, hands) as at:
                broker = at.desk.broker
                broker.is_paper = paper
                broker.get_positions = AsyncMock(return_value=[])
                await at.submit()
                weave = _Weave(at, places)
                await weave.poll()
                record = await at.record()
                seen = (record.number_unknown, record.broker_order_id)
                held = at.desk.tracker.current(record)
                hands.clock.advance(1.0)
                await at.poll()
                filled = (await at.record()).recorded_filled_qty
                await at.cancel()
                alive = [o for o in at.exchange.orders.values() if o.open]
                status = (await at.record()).status
                if (
                    seen != (False, weave.new)
                    or not _agrees(record, held)
                    or (filled, at.filled) != (4.0, 4.0)
                    or alive
                    or status != "cancelled"
                ):
                    wrong.append((paper, [POINTS[p] for p in places], seen, filled))
    assert len(cells) == 56
    assert wrong == []
