"""``ante broker reconcile --fix`` 가 고치지 않은 종목과 사유를 싣는다 (#3945의 X5).

스펙 ipc/ipc.md 의 Broker 절. 대사의 쪽은 장부와 추적과 대사가 실제이고, 명령의 쪽은
실제 ``cli.main`` 이다.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from ante.core.fill_report import UnfitFill
from ante.eventbus.events import PositionMismatchEvent
from ante.trade.order_tracker import FillDoubt, Rested
from tests.unit._received_rows_table import HELD, NEW, Bench
from tests.unit._stop_limit_rig import SYMBOL, hands
from tests.unit._unanswered_readers import _written
from tests.unit._unfinished_rig import ACCOUNT
from tests.unit.ipc.test_broker_commands import ACCOUNT as SHOWN
from tests.unit.ipc.test_broker_commands import MARKS, _Harness, _run_cli
from tests.unit.test_rested_marks import BOT, DAY_, clear, doubt, manual, ready

__all__ = ["hands", "ready"]

KEYS = {
    "account_id",
    "fix",
    "bot_count",
    "adjustments",
    "mismatches",
    "total_symbols",
    "discrepancies",
    "match",
    "fix_applied",
    "corrections",
}


async def _nameless(ready: Bench) -> None:
    doubt(ready)


async def _sending(ready: Bench) -> None:
    at: Any = SimpleNamespace(desk=ready.desk, order_id="")
    await _written(at, BOT, sent=False)


async def _lost(ready: Bench) -> None:
    at: Any = SimpleNamespace(desk=ready.desk, order_id="")
    await _written(at, BOT, sent=True)


async def _held(ready: Bench) -> None:
    record = await ready.desk.tracker.get(await ready.order("sell", "failed"))
    assert record is not None
    ready.desk.tracker.hold_fill(record, UnfitFill("1", DAY_, "까닭", False))


async def _unread(ready: Bench) -> None:
    await ready.order("sell", "failed")
    ready.desk.tracker.asking_history(ACCOUNT, DAY_)


async def _unseen(ready: Bench) -> None:
    await _unread(ready)
    ready.desk.tracker._history_seen.clear()


async def _raced(ready: Bench) -> None:
    """쓰기의 바로 앞에 까닭이 선다."""
    ready.desk.bus.subscribe(PositionMismatchEvent, lambda _: doubt(ready))


@pytest.mark.parametrize(
    ("why", "reason"),
    [
        (_nameless, FillDoubt.NAMELESS),
        (_sending, FillDoubt.UNANSWERED),
        (_lost, FillDoubt.UNANSWERED),
        (_held, FillDoubt.HELD),
        (_unread, FillDoubt.UNREAD),
        (_unseen, FillDoubt.UNSEEN),
        (_raced, FillDoubt.NAMELESS),
    ],
)
@pytest.mark.parametrize("bot", ["running", "stopped"])
async def test_what_was_not_fixed_is_told_with_its_reason(
    ready: Bench,
    why: Callable[[Bench], Awaitable[None]],
    reason: FillDoubt,
    bot: str,
) -> None:
    """``fix_applied`` 는 보정하는 길을 탔는가이고 그대로 참이다."""
    ready.bots = bot
    await why(ready)
    answer = (await manual(ready, fix=True))["result"]
    assert answer.pop("unfixed") == [{"symbol": SYMBOL, "reason": reason.value}]
    assert set(answer) == KEYS
    assert (answer["fix_applied"], answer["corrections"]) == (True, 0)
    assert [m["symbol"] for m in answer["mismatches"]] == [SYMBOL]


async def test_what_was_fixed_beside_it_is_not_told(ready: Bench) -> None:
    await ready.put(5.0, NEW)
    ready.exchange.positions = {SYMBOL: HELD + 3, NEW: 6.0}
    doubt(ready)
    answer = (await manual(ready, fix=True))["result"]
    assert [row["symbol"] for row in answer["unfixed"]] == [SYMBOL]
    assert [row["symbol"] for row in answer["adjustments"]] == [NEW]


async def test_a_mark_an_open_order_keeps_is_told_too(ready: Bench) -> None:
    """까닭이 끝난 뒤 열린 자기 주문으로 설명돼 표지가 남으면, 매수가 막힌 채이므로
    미룬 때의 사유와 함께 싣는다. 그 주문이 끝난 뒤의 ``--fix`` 에는 없다."""
    doubt(ready)
    await ready.reconcile()
    clear(ready)
    order_id = await ready.order("buy")
    told = [{"symbol": SYMBOL, "reason": FillDoubt.NAMELESS.value}]
    answer = (await manual(ready, fix=True))["result"]
    assert (answer["unfixed"], answer["corrections"]) == (told, 0)
    await ready.desk.tracker.mark_terminal(order_id, "cancelled")
    answer = (await manual(ready, fix=True))["result"]
    assert ("unfixed" in answer, answer["corrections"]) == (False, 1)


async def test_a_mark_kept_on_an_equal_holding_is_told_too(ready: Bench) -> None:
    """까닭이 선 채 수량이 같아져 표지가 남으면, 불일치가 없어도 싣는다."""
    doubt(ready)
    await ready.reconcile()
    ready.exchange.positions = {SYMBOL: HELD}
    answer = (await manual(ready, fix=True))["result"]
    assert answer["unfixed"] == [{"symbol": SYMBOL, "reason": FillDoubt.NAMELESS.value}]
    assert (answer["match"], answer["corrections"]) == (True, 0)


@pytest.mark.parametrize(
    "how", ["까닭 없음", "보기만 함", "봇이 둘", "표지 없이 열린 주문"]
)
async def test_the_key_is_absent_when_nothing_rested_for_a_reason(
    ready: Bench, how: str
) -> None:
    """표지가 서지 않은 종목은 고치지 않았어도 싣지 않는다. 불일치로 남는다."""
    if how == "표지 없이 열린 주문":
        await ready.order("buy")
    elif how != "까닭 없음":
        doubt(ready)
    if how == "봇이 둘":
        harness = _Harness(
            bots=[{"bot_id": b, "account_id": ACCOUNT} for b in (BOT, "b2")],
            reconciler=ready.reconciler,  # type: ignore[arg-type]
        )
        harness.account.get_broker.return_value = ready.desk.broker
        given = {"account_id": ACCOUNT, "fix": True}
        answer = (await harness.send("broker.reconcile", given))["result"]
        assert answer["fix_applied"] is False
    else:
        answer = (await manual(ready, fix=how != "보기만 함"))["result"]
        assert answer["corrections"] == (how == "까닭 없음")
    assert set(answer) == KEYS


async def test_a_look_does_not_carry_the_marks_of_a_round_beside_it() -> None:
    """보기만 하는 명령은 그 사이에 주기 대사가 세운 표지를 싣지 않는다."""
    harness = _Harness()
    mark = Rested("b-1", "005930", FillDoubt.HELD.value, frozenset())
    harness.reconciler.rests = MagicMock(side_effect=[MARKS, [*MARKS, mark]])
    given = {"account_id": SHOWN, "fix": False}
    answer = (await harness.send("broker.reconcile", given))["result"]
    assert set(answer) == KEYS


def _shown(*marks: Rested, options: tuple[str, ...] = ()) -> str:
    harness = _Harness()
    harness.reconciler.rests = MagicMock(side_effect=[MARKS, [*marks]])
    argv = [*options, "broker", "reconcile", "--account", SHOWN, "--fix"]
    return _run_cli(harness, argv)[1]


def test_the_command_shows_one_line_for_each() -> None:
    first = Rested("b-1", "005930", FillDoubt.HELD.value, frozenset())
    second = Rested("b-1", "000660", FillDoubt.UNREAD.value, frozenset())
    plain = _shown().splitlines()
    assert _shown(first, second).splitlines() == [
        *plain,
        "  고치지 않음    : 005930 — 체결의 통보가 보류돼 보정하지 않음",
        "  고치지 않음    : 000660 — 마지막 체결 내역을 다 반영하지 못해 보정하지 않음",
    ]
    assert not [line for line in plain if "고치지 않음" in line]


def test_the_json_of_the_command_carries_the_key() -> None:
    mark = Rested("b-1", "005930", FillDoubt.HELD.value, frozenset())
    options = ("--format", "json")
    plain = json.loads(_shown(options=options))["data"]
    shown = json.loads(_shown(mark, options=options))["data"]
    row = {"symbol": "005930", "reason": FillDoubt.HELD.value}
    assert shown == {**plain, "unfixed": [row]}
    assert "unfixed" not in plain
