"""공용의 길은 전략의 훅을 기다리지 않고, 훅이 어떻게 끝나든 멎지 않는다 (#3983)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from tests.unit._async_test_utils import until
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
from tests.unit._stop_limit_rig import Desk, Hands, desk, hands
from tests.unit.test_virtual_fill_overlap import Boot, boot

__all__ = ["boot", "desk", "hands"]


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
