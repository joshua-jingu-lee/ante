"""취소의 두 줄의 끝과 차례 (#3951)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ante.bot.bot import Bot
from ante.bot.cancel_lanes import in_lanes
from ante.bot.outbound import Phase
from ante.eventbus.events import OrderCancelEvent
from tests.unit._async_test_utils import until
from tests.unit._mixed_cancel_tape import (
    BEFORE,
    ENDS,
    HOOKS,
    KINDS,
    by_order,
    record,
)
from tests.unit._revised_rig import Revised
from tests.unit._stop_limit_rig import ACCOUNT, Hands, hands, stop_limit, within
from tests.unit._unfit_rig import place, seen

__all__ = ["hands"]


def _slow(item: str) -> bool:
    return item.isupper()


def _names() -> set[str]:
    current = asyncio.current_task()
    return {t.get_name() for t in asyncio.all_tasks() if t is not current}


async def test_one_lane_runs_in_the_callers_task() -> None:
    """한 유형뿐이면 태스크가 없고 차례가 받은 그대로다."""
    here, seen = asyncio.current_task(), list[str]()

    async def run(lane: list[str]) -> int:
        assert asyncio.current_task() is here
        seen.extend(lane)
        return len(lane)

    assert await in_lanes(["b", "a", "c"], _slow, run) == [3]
    assert seen == ["b", "a", "c"]
    assert await in_lanes([], _slow, run) == []


async def test_a_held_lane_does_not_hold_the_other() -> None:
    gate, seen = asyncio.Event(), list[str]()

    async def run(lane: list[str]) -> None:
        for item in lane:
            if item == "A":
                await gate.wait()
            seen.append(item)

    work = asyncio.ensure_future(in_lanes(["A", "b", "C", "d"], _slow, run))
    try:
        await until(lambda: len(seen) == 2)
        assert seen == ["b", "d"]
    finally:
        gate.set()
        await work
    assert seen == ["b", "d", "A", "C"]


class BoomError(Exception):
    pass


@pytest.mark.parametrize("bad", [["A"], ["b"], ["A", "b"]])
@pytest.mark.parametrize("end", [BoomError, asyncio.CancelledError])
async def test_the_end_of_a_lane_waits_for_the_other(
    bad: list[str], end: type[BaseException]
) -> None:
    """한 줄의 예외나 취소는 다른 줄이 끝난 뒤에 올라간다."""
    seen: list[str] = []

    async def run(lane: list[str]) -> None:
        for item in lane:
            await asyncio.sleep(0)
            if item in bad:
                raise end(item)
            seen.append(item)

    with pytest.raises(end) as caught:
        await in_lanes(["A", "b", "C", "d"], _slow, run)
    if end is BoomError:
        assert str(caught.value) == bad[0]
    left = {"A": ["A", "C"], "b": ["b", "d"]}
    lost = [item for first in bad for item in left[first]]
    assert sorted(seen) == sorted(set("AbCd") - set(lost))


async def test_a_cancel_from_outside_ends_both_lanes_at_any_moment() -> None:
    """어느 때에 끊어도 두 줄이 모두 끝난 뒤 취소가 올라가고 남는 태스크가 없다."""
    before, ran = _names(), 0
    for ticks in range(12):
        ended: list[str] = []

        async def run(lane: list[str], ended: list[str] = ended) -> None:
            try:
                for _ in lane:
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
            finally:
                # 끊긴 뒤의 정리도 기다린다
                await asyncio.sleep(0)
                ended.append(lane[0])

        work = asyncio.ensure_future(in_lanes(["A", "b", "C", "d"], _slow, run))
        for _ in range(ticks):
            await asyncio.sleep(0)
        done = work.done()
        work.cancel()
        [end] = await asyncio.gather(work, return_exceptions=True)
        assert isinstance(end, asyncio.CancelledError) is not done
        # 줄이 시작하기 전에 끊기면 아무것도 돌지 않는다
        assert sorted(ended) in ([], ["A", "b"])
        ran += bool(ended)
        assert _names() == before
    assert ran >= 9


# ── 실제 봇의 훅의 차례 ──


@pytest.mark.parametrize("hook", HOOKS)
@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("kinds", KINDS)
async def test_the_hooks_of_own_cancels_end_before_what_follows(
    hands: Hands, kinds: str, end: str, hook: str
) -> None:
    """취소의 훅이 모두 끝난 뒤에 정정과 스텝의 끝과 다음 스텝이 온다. 전과 같다.

    한 유형뿐이면 글자까지 같고, 섞이면 두 유형의 겹침만 다르다.
    """
    was = json.loads(BEFORE.read_text(encoding="utf-8"))[f"{kinds}-{end}-{hook}"]
    now = await record(hands, kinds, end, hook)
    if len(set(kinds)) == 1:
        assert now == was
    assert by_order(now) == by_order(was)


# ── 체결이 보류된 주문 (#3989) ──


class _Behind:
    """관문이 열린 뒤에 오는 답."""

    def __init__(self, gate: asyncio.Event, answer: Any) -> None:
        self._gate, self._answer = gate, answer

    async def __aenter__(self) -> Any:
        await self._gate.wait()
        return await self._answer.__aenter__()

    async def __aexit__(self, *_: object) -> None:
        return None


@pytest.mark.parametrize("how", ["stop", "strategy"])
async def test_a_held_order_is_cancelled_in_its_lane_and_keeps_its_reservation(
    hands: Hands, how: str
) -> None:
    """금액이 늘지 않아 보류된 시장가의 취소를 스톱지정가의 취소가 기다리지 않는다.

    취소된 뒤에도 보류와 예약이 남고, 온전한 행이 오면 그 체결분의 단가로 적힌다.
    """
    at = Revised(await hands.boot(), hands.exchange)  # type: ignore[arg-type]
    desk, exchange = at.desk, hands.exchange
    row = await place(at, "market")
    [stop] = await desk.give(stop_limit())
    odno = row["odno"]
    exchange.fill(2.0, 995.0, odno)
    await at.poll()
    exchange.fill(2.0, 1010.0, odno)
    row["tot_ccld_amt"] = "1990"
    await at.poll()
    assert len(desk.tracker.held_fills(ACCOUNT)) == 1

    gate, post = asyncio.Event(), exchange.post

    def behind(url: str, headers: Any, json: Any, **more: Any) -> Any:
        answer = post(url, headers, json, **more)
        return _Behind(gate, answer) if json["ORGN_ODNO"] == odno else answer

    exchange.post = behind  # type: ignore[method-assign, assignment]
    if how == "stop":
        work = asyncio.ensure_future(desk.stop())
    else:
        desk.script.cancels = [at.order_id, stop]
        work = asyncio.ensure_future(desk.step())
    try:
        await until(lambda: len(exchange.cancel_bodies) == 2, "두 취소")
        await until(lambda: stop not in desk.reserved(), "스톱지정가의 취소")
        assert await desk.status(at.order_id) == "partially_filled"
    finally:
        gate.set()
        await within(work)
    assert [await desk.status(o) for o in (at.order_id, stop)] == ["cancelled"] * 2
    assert list(desk.reserved()) == [at.order_id]
    assert len(desk.tracker.held_fills(ACCOUNT)) == 1

    row["tot_ccld_amt"] = "4010"
    for _ in range(2):
        await at.poll()
    cell = await seen(at)
    assert cell["trades"] == [[2.0, 995.0], [2.0, 1010.0]]
    assert (desk.reserved(), desk.tracker.held_fills(ACCOUNT)) == ({}, [])


# ── 전략의 액션 ──


class Actions:
    """봇의 액션 발행만 돌린다. 취소는 ``ticks`` 번 양보한 뒤 끝난다."""

    def __init__(
        self,
        orders: Callable[[], Any],
        ticks: Callable[[str], int],
        phase: Callable[[], Phase] = lambda: Phase.OPEN,
    ) -> None:
        self.log: list[tuple[str, str, str]] = []
        self.bot: Any = Bot.__new__(Bot)
        self.bot.bot_id = "b"
        self.bot.config = SimpleNamespace(account_id="acct-1", strategy_id="s")
        self.bot._ctx = SimpleNamespace(get_open_orders=orders)
        self.bot._own_tasks = set()
        self.bot._phase = lambda _: phase()
        self.bot._eventbus = SimpleNamespace(publish=self.publish)
        self.ticks = ticks

    async def publish(self, event: Any) -> None:
        kind = "cancel" if isinstance(event, OrderCancelEvent) else "modify"
        self.log.append(("시작", kind, event.order_id))
        for _ in range(self.ticks(event.order_id)):
            await asyncio.sleep(0)
        self.log.append(("끝", kind, event.order_id))

    def run(self, actions: list[tuple[str, str]]) -> Awaitable[None]:
        made = [
            SimpleNamespace(action=k, order_id=o, reason="", quantity=None, price=1.0)
            for k, o in actions
        ]
        return self.bot._publish_actions(made, run=None)


ORDERS = {"s1": "stop_limit", "s2": "stop_limit", "l1": "limit", "l2": "limit"}


def _opened() -> list[dict[str, str]]:
    return [{"order_id": o, "order_type": t} for o, t in ORDERS.items()]


actions = st.lists(
    st.tuples(st.sampled_from(("cancel", "modify")), st.sampled_from([*ORDERS, "x"])),
    max_size=9,
)


@given(
    asked=actions, ticks=st.fixed_dictionaries({o: st.integers(0, 4) for o in ORDERS})
)
def test_the_order_within_an_order_and_around_a_modify_is_kept(
    asked: list[tuple[str, str]], ticks: dict[str, int]
) -> None:
    """같은 줄은 낸 차례로 하나씩이고, 정정은 앞이 모두 끝난 뒤 혼자 나간다."""
    made = Actions(_opened, lambda o: ticks.get(o, 1))
    asyncio.run(made.run(asked))  # type: ignore[arg-type]
    log = made.log
    starts = [(k, o) for step, k, o in log if step == "시작"]
    assert sorted(starts) == sorted(asked)
    running: set[tuple[str, str]] = set()
    fence = 0
    for step, kind, order in log:
        if step == "끝":
            running.discard((kind, order))
            continue
        if kind == "modify":
            assert not running
        lanes = {ORDERS.get(o) == "stop_limit" for _, o in running}
        assert (ORDERS.get(order) == "stop_limit") not in lanes
        running.add((kind, order))
    parts: list[list[tuple[str, str]]] = [[]]
    for entry in asked:
        if entry[0] == "modify":
            parts += [[entry], []]
        else:
            parts[-1].append(entry)
    for part in parts:
        sent = starts[fence : fence + len(part)]
        fence += len(part)
        for past in (True, False):
            want = [e for e in part if (ORDERS.get(e[1]) == "stop_limit") is past]
            got = [e for e in sent if (ORDERS.get(e[1]) == "stop_limit") is past]
            assert got == want


def _broken() -> Any:
    raise RuntimeError("fake")


@pytest.mark.parametrize("orders", [_broken, list, lambda: [{"order_id": "s1"}]])
async def test_unknown_types_go_in_one_lane(orders: Callable[[], Any]) -> None:
    """유형을 읽지 못하면 고치기 전처럼 낸 차례로 하나씩이다."""
    made = Actions(orders, lambda _: 2)
    await made.run([("cancel", "l1"), ("cancel", "s1"), ("cancel", "l2")])
    assert [(step, o) for step, _, o in made.log] == [
        (step, o) for o in ("l1", "s1", "l2") for step in ("시작", "끝")
    ]


async def test_the_gate_is_asked_right_before_each_send(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """도중에 바뀐 때는 그 뒤의 정정부터 버리고, 버린 것은 한 줄로 적는다."""
    phase = [Phase.OPEN]
    made = Actions(_opened, lambda _: 1, lambda: phase[0])
    publish = made.bot._eventbus.publish

    async def closing(event: Any) -> None:
        await publish(event)
        phase[0] = Phase.CLOSED

    made.bot._eventbus.publish = closing
    await made.run(
        [("cancel", "s1"), ("modify", "l1"), ("cancel", "l2"), ("modify", "l1")]
    )
    assert [o for step, _, o in made.log if step == "시작"] == ["s1", "l2"]
    [line] = [r for r in caplog.records if "버림" in r.getMessage()]
    assert "2건" in line.getMessage()
