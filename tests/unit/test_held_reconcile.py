"""통보가 보류된 체결이 있는 종목은 대사가 고치지 않는다 (#3958, 스펙 trade/03-07).

보류된 체결은 증권사의 보유에는 있고 장부에는 없다. 대사가 그 차이를 외부의 거래로
적으면 보류가 풀릴 때 같은 체결이 한 번 더 든다.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.eventbus.events import NotificationEvent, PositionMismatchEvent
from tests.unit._held_reconcile_table import CELLS, OUTSIDE, Kept, held, line
from tests.unit._received_rows_table import DAY, HELD, WHOLE, Bench, bench
from tests.unit._stop_limit_rig import SYMBOL, Hands, hands
from tests.unit._unfinished_rig import ACCOUNT, NO_KEYS
from tests.unit.held_reconcile_before import (
    HELD_MAIN,
    HELD_UNGUARDED,
    NOT_HELD,
    Rows,
)
from tests.unit.ipc.test_broker_commands import _Harness

__all__ = ["hands"]

REASON = "체결의 통보가 보류돼 보정하지 않음"


def _read(rows: Rows) -> list[Kept]:
    """얼린 표의 칸."""
    return [
        Kept(
            HELD + (4.0 if cell[0] == "buy" else -4.0) + outside,
            *map(float, text.split(":")),
        )
        for cell, texts in rows.items()
        for outside, text in zip(OUTSIDE, texts.split(), strict=True)
    ]


def _count(found: list[Kept]) -> tuple[int, int]:
    return sum(k.twice for k in found), sum(k.stuck for k in found)


async def test_a_held_fill_is_counted_once(tmp_path: Path) -> None:
    """72칸. 두 번 세는 칸과 장부가 0으로 남는 칸을 세 소스와 나란히 센다."""
    for rows in (NOT_HELD, HELD_MAIN, HELD_UNGUARDED):
        assert list(rows) == CELLS
    assert _count(_read(NOT_HELD)) == (0, 0)
    assert _count(_read(HELD_MAIN)) == (20, 6)
    assert _count(_read(HELD_UNGUARDED)) == (39, 9)
    found = [kept for cell in CELLS for kept in await line(tmp_path, cell)]
    assert _count(found) == (0, 0)
    for kept in found:
        filled = 4.0 if kept.actual > HELD - 1 and kept.freed > HELD else -4.0
        assert (kept.first, kept.freed) == (HELD, HELD + filled)
        assert kept.last == kept.actual


@pytest.mark.parametrize("shape", [WHOLE, NO_KEYS])
@pytest.mark.parametrize("bots", ["running", "stopped"])
@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_the_rest_is_in_the_log_and_the_event_and_not_a_new_notice(
    hands: Hands, caplog: pytest.LogCaptureFixture, side: str, bots: str, shape: str
) -> None:
    ready, _ = await held(hands, side, "cancelled", "whole")
    ready.bots = bots
    actual = HELD + (4 if side == "buy" else -4)
    ready.exchange.positions = {SYMBOL: actual}
    with caplog.at_level(logging.WARNING, "ante.trade.reconciler"):
        (told,) = await ready.reconcile(shape)
    assert isinstance(told, PositionMismatchEvent)
    assert (told.internal_qty, told.broker_qty, told.reason) == (HELD, actual, REASON)
    (record,) = [r for r in caplog.records if r.name == "ante.trade.reconciler"]
    assert (record.levelname, REASON in record.getMessage()) == ("WARNING", True)
    assert (await ready.book())[0] == HELD


async def test_the_manual_reconcile_shows_the_symbol_it_left(hands: Hands) -> None:
    """``--fix`` 의 답에 고친 것이 없고 그 종목의 차이가 남아 보인다."""
    ready, row = await held(hands, "buy", "cancelled", "whole")
    harness = _Harness(
        bots=[{"bot_id": ready.desk.bot.bot_id, "account_id": ACCOUNT}],
        reconciler=ready.reconciler,  # type: ignore[arg-type]
    )
    harness.account.get_broker = AsyncMock(return_value=ready.desk.broker)
    ready.exchange.positions = {SYMBOL: HELD + 4}
    ready.exchange.cut = {}
    asked = {"account_id": ACCOUNT, "fix": True}
    result = (await harness.send("broker.reconcile", asked))["result"]
    assert (result["match"], result["corrections"]) == (False, 0)
    assert [(m["symbol"], m["diff"]) for m in result["mismatches"]] == [(SYMBOL, 4.0)]
    assert (await ready.book())[0] == HELD

    row["ord_qty"] = "5"
    await ready.poll()
    result = (await harness.send("broker.reconcile", asked))["result"]
    assert (result["match"], result["corrections"]) == (True, 0)


async def test_an_outside_trade_waits_until_the_notice_is_whole(hands: Hands) -> None:
    """보류가 풀리지 않으면 무관한 외부의 매도도 날이 바뀌도록 고쳐지지 않는다."""
    ready, row = await held(hands, "buy", "open", "whole")
    ready.exchange.positions = {SYMBOL: 1.0}
    for _ in range(3):
        await ready.reconcile(WHOLE)
        assert (await ready.book())[0] == HELD
        hands.clock.advance(DAY)
        await ready.poll()
    row["ord_qty"] = "5"
    await ready.poll()
    await ready.reconcile(WHOLE)
    assert (await ready.book())[0] == 1.0


def _of_another_bot(ready: Bench) -> None:
    """보류를 목록에 없는 다른 봇의 것으로 바꾼다."""
    tracker = ready.desk.tracker
    (found,) = tracker.held_fills(ACCOUNT)
    tracker.release_fill(found.record.order_id, found.unfit.key)
    tracker.hold_fill(replace(found.record, bot_id="b2"), found.unfit)


def _of_another_account(ready: Bench) -> None:
    tracker = ready.desk.tracker
    (found,) = tracker.held_fills(ACCOUNT)
    tracker.release_fill(found.record.order_id, found.unfit.key)
    tracker.hold_fill(replace(found.record, account_id="other"), found.unfit)


def _of_another_symbol(ready: Bench) -> None:
    tracker = ready.desk.tracker
    (found,) = tracker.held_fills(ACCOUNT)
    tracker.release_fill(found.record.order_id, found.unfit.key)
    tracker.hold_fill(replace(found.record, symbol="111119"), found.unfit)


@pytest.mark.parametrize(
    ("moved", "rests"),
    [
        (_of_another_bot, True),
        (_of_another_account, False),
        (_of_another_symbol, False),
    ],
)
@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_the_whole_account_rests_for_that_symbol(
    hands: Hands, side: str, moved: Callable[[Bench], Any], rests: bool
) -> None:
    """증권사의 수량은 계좌의 합이라 다른 봇의 보류된 몫이 이 봇에 적힐 수 있다."""
    ready, _ = await held(hands, side, "cancelled", "whole")
    moved(ready)
    actual = HELD + (4 if side == "buy" else -4)
    ready.exchange.positions = {SYMBOL: actual}
    await ready.reconcile(WHOLE)
    assert (await ready.book())[0] == (HELD if rests else actual)


async def test_two_bots_are_never_corrected(hands: Hands) -> None:
    """봇이 둘인 계좌는 보류와 무관하게 합을 견줘 알리기만 한다."""
    ready, _ = await held(hands, "buy", "cancelled", "whole")
    ready.bots = "two"
    ready.exchange.positions = {SYMBOL: HELD + 4}
    (told,) = await ready.reconcile(WHOLE)
    assert isinstance(told, NotificationEvent)
    assert told.title == "계좌 단위 포지션 불일치"
    assert (await ready.book())[0] == HELD


@pytest.mark.parametrize("shape", [WHOLE, NO_KEYS])
@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_a_fill_whose_amount_did_not_grow_rests_too(
    hands: Hands, side: str, shape: str
) -> None:
    """누적 금액이 늘지 않은 시장가의 체결(#3989)의 보류도 같은 판정에 든다."""
    ready = await bench(hands)
    sign = 1.0 if side == "buy" else -1.0
    odno = await ready.order(side, kind="market")
    row = ready.exchange.orders[odno].row
    row["ord_unpr"] = "0"
    ready.exchange.fill(2.0, odno=odno)
    await ready.poll()
    assert (await ready.book())[0] == HELD + 2 * sign
    ready.exchange.fill(2.0, price=0.0, odno=odno)
    await ready.poll()
    assert len(ready.desk.tracker.held_fills(ACCOUNT)) == 1
    actual = HELD + 4 * sign + 5 * sign
    ready.exchange.positions = {SYMBOL: actual}
    for _ in range(2):
        await ready.reconcile(shape)
        assert (await ready.book())[0] == HELD + 2 * sign
    row["tot_ccld_amt"] = "4000"
    await ready.poll()
    assert (await ready.book())[0] == HELD + 4 * sign
    await ready.reconcile(shape)
    assert (await ready.book())[0] == actual
