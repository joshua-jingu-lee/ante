"""공용의 길은 전략의 훅을 기다리지 않고, 훅이 어떻게 끝나든 멎지 않는다 (#3983).

``ENDS`` 의 이름은 훅이 끝나는 꼴의 번호일 뿐이다. ``test_limit_`` 은 받아들인 한계다.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import itertools
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.bot.signal_channel import SignalChannel
from ante.eventbus.events import (
    BotStopEvent,
    ExternalSignalEvent,
    NotificationEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
)
from ante.main import _close_db_on_exit, _shutdown
from tests.unit._async_test_utils import hooks_done, until
from tests.unit._bot_supervisor_fakes import ParkedClock
from tests.unit._budget_overlap_rig import LIVE, Stack, count
from tests.unit._hook_line_rig import (
    HOOKS,
    SHAPES,
    TURNS,
    WAYS,
    Hook,
    Pair,
    Player,
    follow_ups,
    opened,
    virtual_way,
)
from tests.unit._own_task_tape import ACTS, ENTRIES, MODES, PINNED, record
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    LIMIT,
    SYMBOL,
    Desk,
    Hands,
    desk,
    hands,
    signal,
    stop_limit,
    within,
)
from tests.unit.test_fill_publisher_revives import (
    ENDS,
    LATES,
    LoopTime,
    _let_go,
    loop_time,
)
from tests.unit.test_hook_cancel_kills_nothing import once
from tests.unit.test_virtual_fill_overlap import Boot, boot

__all__ = ["_let_go", "boot", "desk", "hands", "loop_time"]


SECONDS = 5.0


@pytest.fixture
async def pair(desk: Desk, hands: Hands) -> AsyncIterator[Pair]:
    async for made in opened(desk, hands):
        yield made


# ── V1: 길과 훅과 훅의 꼴의 곱 ──


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("hook", HOOKS)
@pytest.mark.parametrize("way", WAYS)
async def test_the_shared_way_ends_before_the_hook(
    pair: Pair, way: str, hook: str, shape: str
) -> None:
    pair.hold(hook, shape)
    done = await WAYS[way](pair, hook)
    await until(pair.hook.entered.is_set, "훅의 시작", seconds=SECONDS)
    await until(done, "길의 끝", seconds=SECONDS)
    assert not pair.hook.go.is_set()


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("hook", HOOKS)
async def test_a_redelivered_virtual_fill_ends_before_the_hook(
    boot: Boot, hook: str, shape: str
) -> None:
    stack = await boot(fund=True)
    await stack.manage()
    held = Hook(shape)
    try:
        done, _ = await virtual_way(stack, Player(), held, hook)
        await until(held.entered.is_set, "훅의 시작", seconds=SECONDS)
        await until(done, "길의 끝", seconds=SECONDS)
        assert not held.go.is_set()
    finally:
        held.go.set()


# ── V2: 제 태스크의 차례 ──


def _of_the_bot(lines: list[str]) -> list[str]:
    """다른 태스크에서 불린 훅(정리가 낸 것)의 두 줄을 뺀 차례."""
    kept: list[str] = []
    away = ""
    for line in lines:
        name = line.split(">")[0].split("<")[0]
        if line.endswith("다른 태스크"):
            away = name
        elif away and line.startswith(f"{away}<"):
            away = ""
        else:
            kept.append(line)
    return kept


@pytest.mark.parametrize("act", ACTS)
@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("mode", MODES)
async def test_what_the_bot_sends_itself_keeps_its_order(
    hands: Hands, boot: Boot, mode: str, entry: str, act: str
) -> None:
    """이벤트, 훅, 취소와 정정, 스텝의 끝의 차례가 줄이 들기 전과 글자까지 같다."""
    before: dict[str, Any] = json.loads(PINNED.read_text(encoding="utf-8"))
    lines = await record(hands, boot, mode, entry, act)
    was = before[f"{mode}-{entry}-{act}"]
    assert _of_the_bot(lines) == _of_the_bot(was)
    assert sorted(lines) == sorted(was)
    assert sum(line.endswith("제자리") for line in lines) >= 1


# ── V3: 후속 주문과 봇의 때 ──

FOLLOWED = PINNED.with_name("follow_ups_before.json")


@pytest.mark.parametrize("held", [1, 2])
@pytest.mark.parametrize("turn", TURNS)
async def test_the_follow_ups_of_each_turn_are_as_before(
    pair: Pair, turn: str, held: int
) -> None:
    """줄에서 기다리는 사이에 때가 바뀌어도 나가는 것의 표대로이고 더 버리지 않는다."""
    before: dict[str, Any] = json.loads(Path(FOLLOWED).read_text(encoding="utf-8"))
    assert await follow_ups(pair, turn, held) == before[f"{turn}-{held}"]


async def test_the_same_fill_twice_is_one_follow_up(pair: Pair) -> None:
    """앞의 훅이 붙들린 사이에 같은 체결이 또 와도 훅과 후속 주문은 한 번이다."""
    desk, mine = pair.desk, pair.mine
    pair.hold("on_fill", "slow")
    mine.every = [signal("limit", "sell", 1.0)]
    await pair.stuck_fill()
    before = len(desk.exchange.placed)
    fill = OrderFilledEvent(
        account_id=ACCOUNT,
        bot_id=BOT,
        order_id="twice",
        symbol=SYMBOL,
        side="buy",
        quantity=1.0,
        fill_dedup_key="twice:1.0",
    )
    for _ in range(3):
        await within(desk.bus.publish(fill))
    pair.hook.go.set()
    await hooks_done(desk.bot)
    assert mine.fills[1:] == ["twice:1.0"]
    assert len(desk.exchange.placed) == before + 2


# ── 훅의 끝의 모든 꼴 ──


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("hook", HOOKS)
async def test_no_end_of_a_hook_reaches_the_publisher(
    pair: Pair, hook: str, end: str
) -> None:
    """발행기의 태스크가 그대로이고 둘째 봇의 훅과 손절은 끊기지 않는다."""
    desk = pair.desk
    pair.hold(hook, "returns")
    ended = once(ENDS[end])
    if hook == "on_fill":
        pair.mine.on_fill = ended
    else:
        pair.mine.on_update = ended

    async def slow() -> None:
        await asyncio.sleep(0.02)

    pair.other.on_fill = slow
    done = await WAYS["live"](pair, hook)
    task = desk.publisher._task
    await until(done, "길의 끝", seconds=SECONDS)
    await hooks_done(desk.manager)
    assert desk.publisher._task is task
    assert task is not None and not task.done() and not task.cancelling()
    assert desk.publisher._revival is None


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("way", ["stop", "account", "retry"])
async def test_no_end_of_a_hook_cuts_a_cleanup_short(
    pair: Pair, way: str, end: str
) -> None:
    """그 회차 안에서 두 봇의 나머지 주문까지 취소된다."""
    pair.mine.on_update, pair.mine.update_on = once(ENDS[end]), "cancelled"
    done = await WAYS[way](pair, "on_order_update")
    await until(done, "길의 끝", seconds=SECONDS)
    for task in pair.work:
        assert not task.cancelled()
        task.result()


# ── 끝나지 않는 훅의 칸 ──


async def test_a_stuck_fill_does_not_hold_the_stop_loss_of_a_step(pair: Pair) -> None:
    pair.hold("on_fill", "never")
    await pair.stuck_fill()
    before = len(pair.desk.exchange.placed)
    await pair.desk.give(stop_limit("sell", 1.0))
    assert len(pair.desk.exchange.placed) == before + 1
    assert not pair.hook.ended


def told_by_another(order_id: str) -> OrderCancelledEvent:
    """다른 정리가 낸 그 봇의 주문의 갱신."""
    return OrderCancelledEvent(
        account_id=ACCOUNT, bot_id=BOT, order_id=order_id, symbol=SYMBOL, side="buy"
    )


async def _stuck_update(pair: Pair) -> None:
    """정지가 낸 갱신에 첫째 봇이 붙들린 채 정지가 끝났다."""
    pair.hold("on_order_update", "never")
    await pair.desk.give(signal("limit"))
    await pair.desk.stop()
    await until(pair.hook.entered.is_set, "훅의 시작", seconds=SECONDS)
    pair.mine.updates.clear()


async def test_a_stuck_update_does_not_hold_the_fills_of_the_bot(pair: Pair) -> None:
    await _stuck_update(pair)
    await within(pair.desk.bus.publish(pair.desk.a_fill()))
    await until(lambda: pair.mine.fills, "체결의 훅", seconds=SECONDS)
    assert not pair.hook.ended


async def test_a_restart_lets_the_later_updates_through(pair: Pair) -> None:
    """붙들린 갱신은 끊기지 않고, 기다리던 것과 다음 정지의 것이 온 차례로 불린다."""
    desk = pair.desk
    await _stuck_update(pair)
    for name in ("waiting-1", "waiting-2"):
        await within(desk.bus.publish(told_by_another(name)))
    assert desk.manager is not None
    await desk.manager.start_bot(BOT)
    await until(lambda: len(pair.mine.updates) == 2, "기다리던 갱신", seconds=SECONDS)
    [asked] = await desk.give(signal("limit"))
    await desk.stop()
    await until(
        lambda: (asked, "cancelled") in pair.mine.updates, "다음 정지", seconds=SECONDS
    )
    assert [o for o, s in pair.mine.updates if s == "cancelled"] == [
        "waiting-1",
        "waiting-2",
        asked,
    ]
    assert not pair.hook.ended


async def test_the_update_of_an_own_order_is_told_in_place(
    pair: Pair, loop_time: LoopTime
) -> None:
    """줄의 갱신이 붙들려 있어도 스텝이 낸 주문의 갱신은 그 자리에서 불린다."""
    desk = pair.desk
    pair.hold("on_order_update", "never", "cancelled")
    await within(desk.bus.publish(told_by_another("x")))
    await until(pair.hook.entered.is_set, "훅의 시작", seconds=SECONDS)
    [asked] = await desk.give(signal("limit"))
    assert pair.mine.updates[1:] == [(asked, "submitted")]


@pytest.mark.parametrize("seconds", [119, 121, 3_600])
async def test_a_late_stop_loss_goes_out(
    pair: Pair, loop_time: LoopTime, seconds: int
) -> None:
    """훅을 시간으로 끊지 않는다."""
    desk = pair.desk
    pair.hold("on_fill", "slow")
    pair.mine.follow = [stop_limit("sell", 1.0)]
    await pair.stuck_fill()
    before = len(desk.exchange.placed)
    loop_time.advance(seconds)
    await asyncio.sleep(0.01)
    assert not pair.hook.ended
    pair.hook.go.set()
    await hooks_done(desk.bot)
    assert len(desk.exchange.placed) == before + 1


async def test_a_fill_hook_may_wait_for_the_update_of_a_stop(pair: Pair) -> None:
    """정지가 낸 갱신을 ``on_fill`` 안에서 기다리는 전략이 서지 않는다."""
    desk, seen = pair.desk, asyncio.Event()

    async def told() -> None:
        seen.set()

    pair.mine.on_fill = lambda: within(seen.wait())
    pair.mine.on_update, pair.mine.update_on = told, "cancelled"
    await desk.give(signal("limit"))
    await within(desk.bus.publish(desk.a_fill()))
    await until(lambda: pair.mine.fills, "훅의 시작", seconds=SECONDS)
    await desk.stop()
    await hooks_done(desk.bot)
    assert seen.is_set()


async def test_a_stop_asked_inside_a_follow_up_ends(pair: Pair) -> None:
    """후속 주문의 발행 안에서 규칙이 그 봇의 정지를 부르고 기다려도 끝난다."""
    desk = pair.desk
    asked: list[bool] = []

    async def rule(event: OrderRequestEvent) -> None:
        if event.bot_id == BOT:
            await desk.bus.publish(
                BotStopEvent(account_id=ACCOUNT, bot_id=BOT, reason="t")
            )
            asked.append(True)

    desk.bus.subscribe(OrderRequestEvent, rule, 3000)
    pair.mine.follow = [signal("limit", "sell", 1.0)]
    await within(desk.bus.publish(desk.a_fill()))
    await until(lambda: asked, "정지의 답", seconds=SECONDS)
    await hooks_done(desk.bot)
    assert desk.bot.status.value == "stopped"


async def test_the_frame_of_the_channel_does_not_wait_for_the_hook(pair: Pair) -> None:
    desk = pair.desk
    frames: list[dict[str, Any]] = []
    channel = SignalChannel(desk.bot, desk.bus, desk.bot._ctx, sink=frames.append)
    channel._subscribe_events()
    try:
        pair.hold("on_fill", "never")
        await pair.stuck_fill()
        await until(
            lambda: [f for f in frames if f["type"] == "fill"],
            "프레임",
            seconds=SECONDS,
        )
        assert not pair.hook.ended
    finally:
        channel._unsubscribe_events()


# ── 제 태스크 ──


async def test_an_event_of_a_task_the_hook_started_is_not_its_own(pair: Pair) -> None:
    """제 태스크의 문맥을 물려받은 태스크가 낸 것은 줄로 간다."""
    desk = pair.desk
    where: list[tuple[str, bool]] = []

    async def send() -> None:
        await desk.bus.publish(desk.a_fill())
        where.append(("waited", pair.mine.fills != []))

    async def on_update() -> None:
        where.append(("own", asyncio.current_task() is desk.bot._run.task))
        await asyncio.ensure_future(send())

    async def on_fill() -> None:
        where.append(("line", asyncio.current_task() is desk.bot._run.task))

    pair.mine.on_update, pair.mine.update_on = on_update, "submitted"
    pair.mine.on_fill = on_fill
    await desk.give(signal("limit"))
    await hooks_done(desk.bot)
    assert where == [("own", True), ("waited", False), ("line", False)]


async def test_a_task_is_the_bots_own_only_while_it_does_the_bots_work(
    pair: Pair,
) -> None:
    """외부 시그널을 나른 태스크가 뒤에 낸 남의 이벤트는 훅을 기다리지 않는다."""
    desk = pair.desk
    signal_event = ExternalSignalEvent(
        account_id=ACCOUNT, bot_id=BOT, signal_id="s", symbol=SYMBOL
    )
    pair.hold("on_order_update", "never")
    await within(desk.bot.on_external_signal(signal_event))
    assert asyncio.current_task() not in desk.bot._own_tasks
    await asyncio.wait_for(desk.bus.publish(told_by_another("x")), SECONDS)
    await until(pair.hook.entered.is_set, "훅의 시작", seconds=SECONDS)
    assert not pair.hook.ended

    await within(desk.bus.publish(desk.a_fill()))
    await hooks_done_of(desk.bot._fill_line)
    await desk.stop()
    assert desk.bot._own_tasks == {*desk.bot._update_line._works.values()}


async def hooks_done_of(line: Any) -> None:
    """그 줄 하나가 비기를 기다린다."""
    await until(lambda: not line._works, "줄이 빔", seconds=SECONDS)


async def test_a_long_own_hook_is_not_told(pair: Pair, loop_time: LoopTime) -> None:
    desk = pair.desk
    pair.hold("on_order_update", "slow", "submitted")
    desk.script.signals = [signal("limit")]
    desk.script.step.set()
    await until(pair.hook.entered.is_set, "훅의 시작", seconds=SECONDS)
    loop_time.advance(7_200)
    await asyncio.sleep(0.01)
    assert "전략의 훅이 끝나지 않음" not in " ".join(desk.titles())
    pair.hook.go.set()
    await until(lambda: desk.script.steps == 1, "스텝의 끝", seconds=SECONDS)


async def test_a_long_hook_of_the_line_is_told(pair: Pair, loop_time: LoopTime) -> None:
    desk = pair.desk
    pair.hold("on_fill", "slow")
    await pair.stuck_fill()
    await within(desk.bus.publish(desk.a_fill()))
    loop_time.advance(121)
    title = "전략의 훅이 끝나지 않음 — 이 봇의 같은 훅이 밀리는 중"
    await until(lambda: title in desk.titles(), "알림", seconds=SECONDS)
    [told] = [n for n in desk.seen[NotificationEvent] if n.title == title]
    assert f"봇 `{BOT}`의 on_fill — 120초째 끝나지 않음, 밀린 것 1건" in told.message


# ── 멈춘 뒤와 다음 실행 ──


async def test_the_update_of_a_stop_may_come_after_it(pair: Pair) -> None:
    """앞의 갱신이 도는 사이에 정지가 끝나면, 뒤의 갱신은 멈춘 봇이 받는다."""
    desk = pair.desk
    pair.hold("on_order_update", "slow")
    asked = await desk.give(signal("limit"), signal("limit"))
    pair.mine.updates.clear()
    await desk.stop()
    assert desk.bot.status.value == "stopped"
    assert len(pair.mine.updates) == 1
    pair.hook.go.set()
    await hooks_done(desk.bot)
    assert sorted(o for o, _ in pair.mine.updates) == sorted(asked)


@pytest.mark.parametrize("started", [False, True], ids=["stopped", "restarted"])
async def test_what_an_update_puts_is_judged_by_the_run_it_is_told_in(
    pair: Pair, started: bool
) -> None:
    """멈춘 봇에서 불리면 정정은 버리고, 다시 시작한 실행에서 불리면 둘 다 나간다."""
    desk = pair.desk
    await _stuck_update(pair)
    [kept] = await pair.give_other(signal("limit"))
    sent: list[tuple[str, str]] = []

    async def put() -> None:
        ctx = desk.bot._ctx
        ctx.cancel_order("c", reason="t")
        ctx.modify_order("m", price=LIMIT)

    await within(desk.bus.publish(told_by_another("later")))
    pair.mine.on_update = put
    desk.bus.use(
        lambda e: (
            sent.append((type(e).__name__, e.order_id))
            if type(e).__name__ in ("OrderCancelEvent", "OrderModifyEvent")
            else None
        )
    )
    assert desk.manager is not None
    if not started:
        pair.hook.go.set()
        await until(lambda: pair.mine.updates, "멈춘 뒤의 갱신", seconds=SECONDS)
        await hooks_done(desk.bot)
        pair.mine.on_update = None
    await desk.manager.start_bot(BOT)
    await until(lambda: pair.mine.updates, "갱신", seconds=SECONDS)
    pair.mine.on_update = None
    await desk.step()
    wanted = [("OrderCancelEvent", "c"), ("OrderModifyEvent", "m")]
    assert sent == wanted[: 1 + started]
    assert kept


# ── 전략의 교체 ──


async def test_a_fill_whose_strategy_is_gone_is_dropped_with_a_log(
    pair: Pair, caplog: pytest.LogCaptureFixture
) -> None:
    desk = pair.desk
    pair.hold("on_fill", "slow")
    await pair.stuck_fill()
    await within(desk.bus.publish(desk.a_fill()))
    await desk.stop()
    desk.bot.rebind_strategy("s2", Player().strategy())
    pair.hook.go.set()
    await hooks_done(desk.bot)
    assert len(pair.mine.fills) == 1
    [log] = [r for r in caplog.records if "전략 없음" in r.getMessage()]
    assert log.levelno == logging.WARNING
    assert log.getMessage() == f"전략 없음 — on_fill 버림: {BOT} ()"


@pytest.mark.parametrize("hook", HOOKS)
async def test_what_waited_through_a_change_reaches_the_new_instance(
    pair: Pair, hook: str
) -> None:
    desk, new = pair.desk, Player()
    pair.hold(hook, "slow")
    if hook == "on_fill":
        await pair.stuck_fill()
        await within(desk.bus.publish(desk.a_fill()))
        await desk.stop()
    else:
        await _stuck_update(pair)
        await within(desk.bus.publish(told_by_another("later")))
    old = desk.bot.strategy
    desk.bot.rebind_strategy("s1", new.strategy())
    assert desk.manager is not None
    await desk.manager.start_bot(BOT)
    assert desk.bot.strategy is not old
    pair.hook.go.set()
    await hooks_done(desk.bot)
    assert (len(new.fills), len(new.updates)) == (
        (1, 0) if hook == "on_fill" else (0, 1)
    )


async def test_a_failed_start_leaves_the_line_as_it_was(pair: Pair) -> None:
    desk = pair.desk
    await _stuck_update(pair)
    await within(desk.bus.publish(told_by_another("later")))

    def broken(_: Any) -> None:
        raise RuntimeError("전략의 가짜 실패")

    type(desk.bot.strategy).on_start = broken
    assert desk.manager is not None
    await desk.manager.start_bot(BOT)
    await until(lambda: "봇 에러" in desk.titles(), "시작의 실패", seconds=SECONDS)
    await asyncio.sleep(0.01)
    assert pair.mine.updates == []
    del type(desk.bot.strategy).on_start
    await desk.manager.start_bot(BOT)
    await until(lambda: pair.mine.updates, "새 실행의 갱신", seconds=SECONDS)


TURN = ("start", "stop", "swap", "fill")


def _turns(longest: int) -> list[tuple[str, ...]]:
    """시작, 정지, 전략의 교체, 같은 체결의 발행(둘이나 셋)의 할 수 있는 차례 전부."""
    found = []
    for turn in itertools.chain.from_iterable(
        itertools.product(TURN, repeat=n) for n in range(2, longest + 1)
    ):
        running, possible = False, turn.count("fill") in (2, 3)
        for act in turn:
            possible &= {"start": not running, "stop": running}.get(act, True)
            possible &= act != "swap" or not running
            running = {"start": True, "stop": False}.get(act, running)
        if possible:
            found.append(turn)
    return found


async def test_a_fill_told_again_reaches_the_first_instance_there_is_once(
    pair: Pair,
) -> None:
    """전략이 없어 버린 체결은 다시 발행되면 닿는다. 두 번 닿는 차례는 없다."""
    desk, bot, player = pair.desk, pair.desk.bot, Player()
    manager = desk.manager
    assert manager is not None
    wrong = []
    turns = _turns(5)
    for number, turn in enumerate(turns):
        if bot.status.value == "running":
            await manager.stop_bot(BOT)
        bot.rebind_strategy("s1", player.strategy())
        player.fills.clear()
        there = wanted = False
        for act in turn:
            if act == "start":
                await manager.start_bot(BOT)
                there = True
            elif act == "stop":
                await manager.stop_bot(BOT)
            elif act == "swap":
                bot.rebind_strategy("s1", player.strategy())
                there = False
            else:
                wanted |= there
                fill = replace(desk.a_fill(), fill_dedup_key=f"k{number}")
                await within(desk.bus.publish(fill))
                await hooks_done(bot)
        if len(player.fills) != wanted:
            wrong.append((turn, player.fills))
    assert len(turns) > 80
    assert wrong == []


# ── 삭제 ──


@pytest.mark.parametrize("hook", HOOKS)
async def test_a_delete_cuts_the_running_code_and_drops_the_rest(
    pair: Pair, hook: str, caplog: pytest.LogCaptureFixture
) -> None:
    desk = pair.desk
    pair.hold(hook, "never")
    event = desk.a_fill() if hook == "on_fill" else told_by_another("x")
    for _ in range(2):
        await within(desk.bus.publish(event))
    await until(pair.hook.entered.is_set, "훅의 시작", seconds=SECONDS)
    assert desk.manager is not None
    await within(desk.manager.delete_bot(BOT))
    await hooks_done(desk.bot)
    assert pair.hook.ended and not pair.hook.go.is_set()
    assert len(pair.mine.fills) + len(pair.mine.updates) == 1
    assert [r for r in caplog.records if f"{hook} 1건 버림" in r.getMessage()]


async def test_a_delete_does_not_cut_an_order_on_its_way_to_the_broker(
    pair: Pair,
) -> None:
    """증권사의 답을 기다리던 손절은 접수되고 추적된다."""
    desk = pair.desk
    pair.mine.follow = [stop_limit("sell", 1.0)]
    desk.exchange.gate.clear()
    await within(desk.bus.publish(desk.a_fill()))
    await until(
        lambda: desk.exchange.waiting == 1, "제출의 답을 기다림", seconds=SECONDS
    )
    assert desk.manager is not None
    with contextlib.suppress(Exception):
        await within(desk.manager.delete_bot(BOT))
    [task] = desk.bot._fill_line._works.values()
    assert not task.cancelling()
    desk.exchange.gate.set()
    await hooks_done(desk.bot)
    [order] = [o for o in await desk.open_orders() if o.bot_id == BOT]
    assert (order.side, order.order_type) == ("sell", "stop_limit")


# ── 서버의 종료 ──


STAYS = ["c1", "ignores"]
"한 번의 끊음에 끝나지 않아 종료의 상한까지 가는 꼴."


@contextlib.asynccontextmanager
async def _shutting(
    boot: Boot, shape: str
) -> AsyncIterator[tuple[asyncio.Future[None], Any, ParkedClock]]:
    """훅이 ``shape`` 으로 도는 사이에 시작한 종료의 전체 차례와 그 줄과 시계."""
    stack = await boot(LIVE, fund=True)
    clock = ParkedClock()
    manager = await stack.manage(sleep=clock.sleep)
    held = Hook(shape if shape in SHAPES else "returns")
    player = Player()
    player.put_on(manager.get_bot(BOT))
    inside = asyncio.Event()

    async def on_fill() -> None:
        inside.set()
        await (LATES[shape]() if shape in LATES else held.run())

    player.on_fill = on_fill
    await stack.publisher.start()
    await stack.order("buy", LIMIT)
    await stack.fill_open()
    await within(inside.wait())
    run = stack.run_task()
    line = manager.get_bot(BOT)._fill_line
    ending = asyncio.ensure_future(_shutdown(stack.services()))
    try:
        await until(
            lambda: ending.done() or run.done() and line._closed,
            "닫기",
            seconds=SECONDS,
        )
        yield ending, line, clock
    finally:
        held.go.set()
        for _ in range(3):
            for task in line.cut(()):
                task.cancel()
            await asyncio.sleep(0.001)
        await asyncio.wait({ending}, timeout=SECONDS)


@pytest.mark.parametrize("shape", [s for s in [*LATES, "never"] if s not in STAYS])
async def test_a_shutdown_ends_whatever_the_hook_does(boot: Boot, shape: str) -> None:
    """종료의 전체 차례가 상한에 닿지 않고 훅을 거두고 끝난다."""
    async with _shutting(boot, shape) as (ending, line, _):
        await until(ending.done, "종료", seconds=SECONDS)
        ending.result()
        assert not line._works


@pytest.mark.deadline_fact("cap", "취소를 무시하는 훅은 상한까지 끝나지 않는다")
@pytest.mark.parametrize("shape", STAYS)
async def test_a_shutdown_leaves_a_hook_that_ignores_it_at_the_cap(
    boot: Boot, shape: str
) -> None:
    """상한에 닿으면 훅을 두고 끝난다. 발행기의 멈춤은 곧 끝난다."""
    async with _shutting(boot, shape) as (ending, line, clock):
        await asyncio.sleep(0.05)
        assert not ending.done()
        clock.fire_cap()
        await until(ending.done, "종료", seconds=SECONDS)
        ending.result()
        assert line._works


async def test_a_shutdown_takes_what_a_restart_left(pair: Pair) -> None:
    desk = pair.desk
    await _stuck_update(pair)
    assert desk.manager is not None
    await desk.manager.start_bot(BOT)
    [left] = desk.bot._update_line._works.values()
    await desk.shut()
    assert left.cancelled()


async def _past_the_deadline(path: Path, shape: str, seen: dict[str, Any]) -> None:
    """종료의 기한이 봇의 정지의 앞에서 닿고, 실제의 출구를 지나 끝난다."""
    stack = await Stack(path, LIVE).open(fund=True)
    manager = await stack.manage()
    player = Player()
    player.put_on(manager.get_bot(BOT))
    inside = asyncio.Event()

    async def on_fill() -> None:
        if shape != "sending":
            inside.set()
        if len(player.fills) == 1 and shape != "sending":
            await (LATES[shape]() if shape in LATES else Hook(shape).run())

    async def never() -> None:
        await asyncio.Event().wait()

    player.on_fill = on_fill
    player.every = [signal("limit", "sell", 1.0)]
    await stack.publisher.start()
    for _ in range(3):
        await stack.order("buy", LIMIT)
    if shape == "sending":
        inside.clear()
        place = stack.broker.place_order

        async def placing(**asked: Any) -> str:
            await place(**asked)
            inside.set()
            await never()
            return ""

        stack.broker.place_order = placing  # type: ignore[method-assign]
    await stack.fill_open()
    await within(inside.wait())
    await until(lambda: len(manager.get_bot(BOT)._fill_line._waiting) == 2, "기다림")
    services = stack.services()
    services.telegram_receiver = SimpleNamespace(stop=never)  # type: ignore[assignment]
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(_shutdown(services), 0.05)
    assert stack.run_task().done() is False, "기한이 봇의 정지의 뒤에서 닿았다"
    await _close_db_on_exit(services)
    seen["told"] = len(player.fills)
    get = stack.db._get_writer

    def late() -> Any:
        task = asyncio.current_task()
        seen["late"].append("" if task is None else task.get_name())
        return get()

    stack.db._get_writer = late  # type: ignore[method-assign]
    seen["player"], seen["placed"] = player, stack.broker.placed


@pytest.mark.parametrize("shape", [*LATES, "never", "sending"])
def test_the_exit_past_the_deadline_leaves_no_hook_behind(
    tmp_path: Path, shape: str, caplog: pytest.LogCaptureFixture
) -> None:
    """루프가 닫히는 사이에 다음 훅이 돌지 않고, 버려진 태스크의 로그가 없다."""
    seen: dict[str, Any] = {"late": []}
    asyncio.run(_past_the_deadline(tmp_path / "exit.db", shape, seen))
    gc.collect()
    assert [r.getMessage() for r in caplog.records if r.name == "asyncio"] == []
    assert (seen["told"], len(seen["player"].fills)) == (1, 1)
    assert len(seen["placed"]) == 3 + (shape == "sending")
    failed = count(tmp_path / "exit.db", "trades WHERE status = 'failed'")
    assert failed == (shape == "sending"), "끊긴 제출의 끝이 DB에 적히지 않았다"
    assert [name for name in seen["late"] if name.startswith("on_")] == []


async def test_the_exit_waits_only_a_moment_for_a_hook_that_ignores_it(
    boot: Boot, caplog: pytest.LogCaptureFixture
) -> None:
    stack = await boot(LIVE, fund=True)
    manager = await stack.manage()
    player, held = Player(), Hook("ignores")
    player.put_on(manager.get_bot(BOT))
    player.on_fill = held.run
    await stack.order("buy", LIMIT)
    await stack.fill_open()
    await stack.publisher.catch_up_once()
    await until(held.entered.is_set, "훅의 시작", seconds=SECONDS)
    line = manager.get_bot(BOT)._fill_line
    began = asyncio.get_running_loop().time()
    try:
        await _close_db_on_exit(stack.services())
        assert asyncio.get_running_loop().time() - began < 3
        assert stack.db._writer is None and not held.ended
        assert [r for r in caplog.records if "훅 1개" in r.getMessage()]
    finally:
        held.go.set()
        await until(lambda: not line._works, "훅의 끝", seconds=SECONDS)


# ── 받아들인 한계 ──


async def test_limit_a_stuck_fill_holds_the_next_fills_until_a_delete(
    pair: Pair,
) -> None:
    """대가 1의 ``on_fill``: 다시 시작해도 풀리지 않고 삭제가 푼다."""
    desk = pair.desk
    pair.hold("on_fill", "never")
    await pair.stuck_fill()
    await within(desk.bus.publish(desk.a_fill()))
    await within(desk.bus.publish(told_by_another("x")))
    await until(lambda: ("x", "cancelled") in pair.mine.updates, "닻", seconds=SECONDS)
    assert len(pair.mine.fills) == 1

    assert desk.manager is not None
    await desk.stop()
    await desk.manager.start_bot(BOT)
    pair.mine.updates.clear()
    await within(desk.bus.publish(told_by_another("y")))
    await until(lambda: pair.mine.updates, "다시 시작한 뒤의 닻", seconds=SECONDS)
    assert len(pair.mine.fills) == 1

    await within(desk.manager.delete_bot(BOT))
    await hooks_done(desk.bot)
    assert pair.hook.ended


async def test_limit_a_stuck_update_holds_the_next_updates_until_a_restart(
    pair: Pair,
) -> None:
    """대가 1의 ``on_order_update``: 다른 정리의 갱신이 다시 시작할 때까지 기다린다."""
    desk = pair.desk
    await _stuck_update(pair)
    await within(desk.bus.publish(told_by_another("later")))
    await within(desk.bus.publish(desk.a_fill()))
    await until(lambda: pair.mine.fills, "닻", seconds=SECONDS)
    assert pair.mine.updates == []
    assert desk.manager is not None
    await desk.manager.start_bot(BOT)
    await until(lambda: pair.mine.updates, "새 실행", seconds=SECONDS)
    assert pair.mine.updates == [("later", "cancelled")]


async def test_limit_a_follow_up_waiting_through_a_stop_request_is_dropped(
    pair: Pair,
) -> None:
    """대가 2: 줄에서 기다리는 사이에 정지가 요청되면 표대로 버린다."""
    before = json.loads(Path(FOLLOWED).read_text(encoding="utf-8"))
    sent = await follow_ups(pair, "blocked", 1)
    assert len(sent) == 0 == len(before["blocked-1"])


async def test_limit_a_published_fill_is_not_told_when_the_server_ends_first(
    pair: Pair, hands: Hands
) -> None:
    """대가 3: 발행됨으로 적힌 뒤 훅의 앞에서 꺼지면 통보는 없고 보유와 정산은 맞다."""
    desk = pair.desk
    pair.hold("on_fill", "never")
    [bought] = await desk.give(signal("limit", quantity=2.0))
    await pair.fill(bought)
    await pair.fill(bought)
    await desk.publisher.start()
    desk.publisher.notify()
    await until(lambda: pair.unpublished() == 0, "발행", seconds=SECONDS)
    assert len(pair.mine.fills) == 1
    assert count(desk.path, "treasury_fill_dedup") == 2

    booted = await hands.reboot(start=True)
    await booted.publisher.catch_up_once()
    await hooks_done(booted.bot)
    assert len(pair.mine.fills) == 1
    [held] = booted.positions.get_positions_sync(BOT)
    assert held.quantity == 2.0


async def test_limit_a_hook_that_ignores_the_cut_outlives_a_delete(
    pair: Pair,
) -> None:
    """대가 5의 앞: 삭제는 막히지 않고, 늦게 돌려준 후속 주문은 나가지 않는다."""
    desk = pair.desk
    pair.hold("on_fill", "ignores")
    pair.mine.follow = [signal("limit", "sell", 1.0)]
    await within(desk.bus.publish(desk.a_fill()))
    await until(pair.hook.entered.is_set, "훅의 시작", seconds=SECONDS)
    assert desk.manager is not None
    await within(desk.manager.delete_bot(BOT))
    await until(lambda: pair.hook.cuts == 1, "끊음", seconds=SECONDS)
    assert not pair.hook.ended
    pair.hook.go.set()
    await hooks_done(desk.bot)
    assert pair.hook.ended
    assert desk.exchange.placed == []


async def test_limit_an_update_stuck_inside_a_follow_up_outlives_a_delete(
    pair: Pair,
) -> None:
    """대가 5의 뒤: 후속 주문을 내는 중으로 보아 끊지 않고, 서버의 종료가 거둔다."""
    desk = pair.desk
    pair.hold("on_order_update", "never", "submitted")
    pair.mine.follow = [signal("limit", "sell", 1.0), signal("limit", "sell", 1.0)]
    await within(desk.bus.publish(desk.a_fill()))
    await until(pair.hook.entered.is_set, "훅의 시작", seconds=SECONDS)
    assert desk.manager is not None
    await within(desk.manager.delete_bot(BOT))
    [task] = desk.bot._fill_line._works.values()
    assert not task.cancelling() and not pair.hook.ended
    assert len(desk.exchange.placed) == 1
    await desk.shut()
    assert task.cancelled() and pair.hook.ended


async def test_limit_a_hook_that_only_computes_holds_the_whole_loop(
    pair: Pair,
) -> None:
    """기다림 없이 계산만 하는 훅의 사이에는 다른 태스크가 한 번도 돌지 못한다."""
    desk, ticks, seen = pair.desk, [0], []

    def tick() -> None:
        ticks[0] += 1
        ticking[0] = asyncio.get_running_loop().call_later(0, tick)

    async def compute() -> None:
        began = ticks[0]
        sum(range(100_000))
        seen.append(ticks[0] - began)

    ticking = [asyncio.get_running_loop().call_later(0, tick)]
    try:
        pair.mine.on_fill = compute
        await within(desk.bus.publish(desk.a_fill()))
        await hooks_done(desk.bot)
    finally:
        ticking[0].cancel()
    assert seen == [0] and ticks[0] > 0


async def test_limit_a_rejected_order_of_another_task_waits_too(pair: Pair) -> None:
    """대가 4: 남이 낸 갱신은 낸 쪽이 끝난 뒤에 불릴 수 있다."""
    desk = pair.desk
    event = OrderRejectedEvent(
        account_id=ACCOUNT, bot_id=BOT, order_id="r", symbol=SYMBOL, side="buy"
    )
    await within(desk.bus.publish(event))
    assert pair.mine.updates == []
    await hooks_done(desk.bot)
    assert pair.mine.updates == [("r", "rejected")]
