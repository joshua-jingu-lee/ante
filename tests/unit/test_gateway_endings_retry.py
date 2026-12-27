"""다시 낸 취소의 끝은 어느 길로 끝나도 하나이고 ``retry`` 를 싣는다 (#3957).

끝을 하나로 만드는 장치와 갈래와 주입은 ``test_gateway_endings.py`` 의 것이다(#3905).
듣는 쪽은 이 칸으로 다시 낸 취소의 실패를 처음의 취소의 실패와 가른다.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from ante.core import clock
from ante.eventbus.events import OrderCancelFailedEvent, OrderCancelledEvent
from tests.unit._ending_rig import CANCEL, NEW, SITUATIONS, Ends, InjectedError
from tests.unit._leftover_rig import refused_stop, rounds
from tests.unit._stop_limit_rig import LOST, NO
from tests.unit.test_gateway_endings import (
    NOT_CANCELLED,
    Fault,
    _calls,
    _waits,
    _wrong,
    made,
)
from tests.unit.test_leftover_orders_live import STILL, notes

__all__ = ["made"]

KINDS = ("limit", "stop_limit")
pytestmark = pytest.mark.parametrize("retry", [True, False], ids=["again", "first"])


def _again(made: Ends, retry: bool) -> None:
    """그 뒤로 내는 취소의 요청에 ``retry`` 를 싣는다."""
    ready = made.ready

    async def asked(lane: str, *args: Any) -> Any:
        event = await ready(lane, *args)
        return replace(event, retry=retry) if lane == CANCEL else event

    made.ready = asked  # type: ignore[method-assign]


def _unmarked(found: list[Fault], retry: bool) -> list[str]:
    """끝의 ``retry`` 가 요청의 값이 아니거나, 알림과 통보가 그 값과 어긋난 칸."""
    wrong = []
    for fault in found:
        seen = fault.seen
        [end] = seen.ends
        failed = isinstance(end, OrderCancelFailedEvent)
        quiet = (
            NOT_CANCELLED not in seen.titles and "cancel_failed" not in seen.statuses
        )
        if end.retry is not retry or (retry and not quiet):
            wrong.append(fault.label)
        elif not retry and failed and fault.told <= 0 and quiet:
            wrong.append(fault.label)
    return wrong


@pytest.mark.parametrize("kind", KINDS)
async def test_every_undisturbed_end_carries_it(
    made: Ends, kind: str, retry: bool
) -> None:
    """갈래마다: 됨, 거부, 답 없음, 막힘, 기록 없음, 남의 계좌, 지난 날, 거짓의 답."""
    _again(made, retry)
    kinds = set()
    for name, prepare in SITUATIONS[CANCEL].items():
        event = await made.ready(CANCEL, kind, "buy")
        await prepare(made)
        seen = await made.publish(CANCEL, event)
        [end] = seen.ends
        assert end.retry is retry, name
        assert (NOT_CANCELLED in seen.titles) is (
            not retry and isinstance(end, OrderCancelFailedEvent)
        ), name
        kinds.add(type(end))
    assert kinds == {OrderCancelledEvent, OrderCancelFailedEvent}


@pytest.mark.parametrize("how", ["exception", "cut-at-a-call", "cut-at-a-wait"])
@pytest.mark.parametrize("kind", KINDS)
async def test_an_end_after_an_exception_or_a_cut_is_one_and_carries_it(
    made: Ends, kind: str, how: str, retry: bool
) -> None:
    """기록의 조회부터 끝의 앞까지 어느 자리에서 예외가 나거나 끊겨도 같다."""
    _again(made, retry)
    if how != "cut-at-a-wait":
        made.mark()
    error = InjectedError if how == "exception" else asyncio.CancelledError
    found: list[Fault] = []
    for name in ("ok", "refused", "lost", "denied", "missing", "past_day"):
        if how == "cut-at-a-wait":
            found += await _waits(made, CANCEL, kind, "buy", name)
        else:
            found += await _calls(made, CANCEL, kind, "buy", name, error)
    assert _wrong(found, cut=how != "exception") == []
    assert [f for f in found if f.told == 0 and f.seen.refusals]
    assert _unmarked(found, retry) == []


@pytest.mark.parametrize("kind", KINDS)
async def test_a_cut_retry_does_not_take_the_interval_of_another_notice(
    made: Ends, kind: str, retry: bool
) -> None:
    """끊긴 스톱지정가의 알림의 간격과 이 작업의 알림의 간격은 서로 가리지 않는다."""
    _again(made, retry)
    event = await made.ready(CANCEL, kind)
    with made.cuts.cutting(1):
        await made.publish(CANCEL, event)
    assert len(made.gateway._stop_failures_told) == 0
    order = await made.ready(NEW, "stop_limit", "sell")
    with made.cuts.cutting(1):
        seen = await made.publish(NEW, order)
    assert seen.titles == [LOST]

    desk, hands = made.desk, SimpleNamespace(clock=clock.current_clock())
    await refused_stop(desk, hands)  # type: ignore[arg-type]
    desk.exchange._cancel = lambda _: NO  # type: ignore[method-assign]
    await rounds(desk, hands, 2)  # type: ignore[arg-type]
    assert len(notes(desk, STILL)) == 1
    assert len(made.gateway._stop_failures_told) == 1
