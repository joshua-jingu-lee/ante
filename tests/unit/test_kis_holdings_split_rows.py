"""한 종목이 여러 행으로 온 보유 (#3958, 스펙 broker-adapter/08과 15).

어댑터는 겹친 행을 그대로 주고, 대사와 잔고의 동기화가 판정한다. 받은 쪽에 한 행만 있는
종목은 갈라졌는지 드러나지 않는다(한계).
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import nullcontext
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.broker.exceptions import IncompleteListError
from ante.broker.kis import KISDomesticAdapter
from tests.unit._received_rows_table import HELD, WHOLE, bench, said
from tests.unit._stop_limit_rig import SYMBOL, Hands, hands
from tests.unit._unfinished_rig import (
    ACCOUNT,
    HOLDINGS,
    LAST_PAGE,
    LOT,
    NO_KEYS,
    CutExchange,
)
from tests.unit.ipc.test_broker_commands import _Harness
from tests.unit.kis_pagination_before import FK, NK, Outcome, Wire, run_wire
from tests.unit.test_unfinished_lists_consumers import OTHER, holding

__all__ = ["hands"]

FIRST, LAST = (LOT - 4, 1000.0), (4.0, 2000.0)
"한 종목의 두 행의 수량과 평단."
CLOSED = (0.0, 0.0)
FK100, NK100 = "CTX_AREA_FK100", "CTX_AREA_NK100"


def _row(symbol: str, part: tuple[float, float]) -> dict[str, str]:
    quantity, price = part
    return {
        "pdno": symbol,
        "prdt_name": "fake",
        "hldg_qty": f"{quantity:g}",
        "pchs_avg_pric": f"{price:g}",
        "prpr": f"{price:g}",
        "evlu_amt": f"{quantity * price:g}",
    }


async def _read(*pages: tuple[list[dict[str, str]], str], keys: str = "K") -> Outcome:
    return await run_wire(
        KISDomesticAdapter,
        lambda number: Wire(
            {
                "rt_cd": "0",
                "output1": pages[number - 1][0],
                FK: keys,
                NK: keys,
            },
            pages[number - 1][1],
        ),
        lambda adapter: adapter.get_account_positions(),
        is_paper=False,
    )


def _split(
    exchange: CutExchange,
    symbol: str,
    *parts: tuple[float, float],
    extra: Sequence[dict[str, str]] = (),
) -> None:
    """보유의 받은 쪽에 그 종목을 여러 행으로 둔다."""

    def rows(name: str) -> list[dict[str, Any]]:
        assert name == HOLDINGS
        return [*extra, *[_row(symbol, part) for part in parts]]

    exchange._rows = rows  # type: ignore[method-assign]


async def test_the_adapter_hands_over_a_split_symbol_as_it_came() -> None:
    first, last = _row(SYMBOL, FIRST), _row(SYMBOL, LAST)
    over_pages = await _read(([first], "F"), ([last], "D"))
    assert len(over_pages.calls) == 2
    assert (over_pages.error, over_pages.logs) == (None, [])
    assert over_pages.value == [
        {"symbol": SYMBOL, "quantity": quantity, "avg_price": price}
        for quantity, price in (FIRST, LAST)
    ]
    assert (await _read(([first, last], "D"))).value == over_pages.value


async def test_limit_a_split_symbol_on_a_cut_list_looks_whole() -> None:
    """쪽의 경계에서만 갈라지면 받은 행이 그 종목의 전부인지 알 수 없다."""
    outcome = await _read(([_row(SYMBOL, FIRST)], "F"), keys="")
    assert type(outcome.exc) is IncompleteListError
    assert outcome.exc.received == [
        {
            "symbol": SYMBOL,
            "name": "fake",
            "quantity": FIRST[0],
            "avg_price": FIRST[1],
            "current_price": FIRST[1],
            "eval_amount": FIRST[0] * FIRST[1],
            "profit_loss": 0.0,
            "profit_loss_rate": 0.0,
        }
    ]
    assert SYMBOL not in str(outcome.exc)
    assert outcome.logs == []


@pytest.mark.parametrize("bots", ["running", "two"])
@pytest.mark.parametrize(
    ("shape", "parts"),
    [
        (WHOLE, (FIRST, LAST)),
        (WHOLE, (LAST, FIRST)),
        (NO_KEYS, (FIRST, LAST)),
        (NO_KEYS, (LAST, FIRST)),
        (NO_KEYS, (FIRST, CLOSED)),
    ],
)
async def test_the_reconcile_of_a_split_symbol_rests_and_says_so(
    hands: Hands,
    caplog: pytest.LogCaptureFixture,
    parts: tuple[tuple[float, float], ...],
    shape: str,
    bots: str,
) -> None:
    """다른 값으로 겹친 종목이 하나라도 있으면 그 회의 모든 종목을 쉰다.

    온전한 목록에서 수량 0의 행은 전처럼 어댑터가 버리므로 겹침이 아니다.
    """
    ready = await bench(hands)
    ready.bots = bots
    _split(ready.exchange, SYMBOL, *parts, extra=[_row(OTHER, (3.0, 1000.0))])
    assert await ready.reconcile(shape) == []
    assert await ready.book() == (HELD, 1000.0)
    rested = [r.levelname for r in caplog.records if "대사 쉼" in r.message]
    assert rested == ["WARNING"]
    assert f"다른 값으로 두 번 왔다: {SYMBOL}" in caplog.text

    _split(ready.exchange, SYMBOL, (HELD - 3, 1000.0))
    assert await ready.reconcile(shape) != []
    assert (await ready.book())[0] == (HELD - 3 if bots == "running" else HELD)


@pytest.mark.parametrize("shape", [WHOLE, NO_KEYS])
@pytest.mark.parametrize("bots", ["running", "two"])
async def test_a_row_that_repeats_counts_once(
    hands: Hands, shape: str, bots: str
) -> None:
    ready = await bench(hands)
    ready.bots = bots
    _split(ready.exchange, SYMBOL, (7.0, 1000.0))
    once = said(await ready.reconcile(shape))
    await ready.put(HELD)
    _split(ready.exchange, SYMBOL, *[(7.0, 1000.0)] * 3)
    assert said(await ready.reconcile(shape)) == once != []
    assert (await ready.book())[0] == (7.0 if bots == "running" else HELD)


async def test_a_page_that_repeats_to_the_limit_is_read_once(hands: Hands) -> None:
    """같은 쪽이 100쪽까지 되풀이되고 쪽마다 시세가 달라도 한 번 받은 것과 같다."""
    ready = await bench(hands)
    exchange = ready.exchange
    exchange.positions = {SYMBOL: 7.0, OTHER: 3.0}
    original, pages = exchange.get, 0

    def get(url: str, headers: Any, params: Any = None) -> Any:
        nonlocal pages
        pages += 1
        exchange.prices = {SYMBOL: 1000.0 + pages, OTHER: 2000.0 - pages}
        return original(url, headers, {**params, FK100: "", NK100: ""})

    exchange.get = get  # type: ignore[method-assign]
    exchange.cut = {HOLDINGS: LAST_PAGE}
    with pytest.raises(IncompleteListError) as caught:
        await ready.desk.broker.get_account_positions()
    assert [row["symbol"] for row in caught.value.received].count(SYMBOL) == 100
    pages = 0
    told = said(await ready.reconcile(LAST_PAGE))
    assert pages == 100
    assert await ready.book() == (7.0, 1000.0)
    exchange.get = original  # type: ignore[method-assign]
    await ready.put(HELD)
    assert _any_order(said(await ready.reconcile(WHOLE))) == _any_order(told)

    desk = ready.desk
    desk.treasury._sync_interval_seconds = 300
    exchange.get, pages = get, 0  # type: ignore[method-assign]
    exchange.cut = {HOLDINGS: LAST_PAGE}
    with pytest.raises(IncompleteListError):
        await desk.treasury._do_sync(desk.broker, desk.positions)
    assert desk.treasury._external_purchase_amount == 3000.0
    assert desk.treasury._external_eval_amount == 3.0 * exchange.prices[OTHER]


def _any_order(events: list[tuple[Any, ...]]) -> list[str]:
    return sorted(map(repr, events))


@pytest.mark.parametrize("fix", [False, True])
async def test_the_manual_reconcile_of_a_split_symbol_ends_in_the_error(
    hands: Hands, fix: bool
) -> None:
    ready = await bench(hands)
    harness = _Harness(
        bots=[{"bot_id": ready.desk.bot.bot_id, "account_id": ACCOUNT}],
        reconciler=ready.reconciler,  # type: ignore[arg-type]
    )
    harness.account.get_broker = AsyncMock(return_value=ready.desk.broker)
    _split(ready.exchange, SYMBOL, FIRST, LAST)
    answer = await harness.send("broker.reconcile", {"account_id": ACCOUNT, "fix": fix})
    assert answer["error"]["code"] == "BROKER_API_ERROR"
    assert await ready.book() == (HELD, 1000.0)
    assert ready.heard == []

    _split(ready.exchange, SYMBOL, (LOT, 1000.0), (LOT, 1000.0))
    answer = await harness.send("broker.reconcile", {"account_id": ACCOUNT, "fix": fix})
    assert (answer["result"]["match"], answer["result"]["corrections"]) == (True, 0)


@pytest.mark.parametrize("shape", [WHOLE, NO_KEYS])
async def test_the_balance_sync_of_a_split_symbol_adds_the_rows(
    hands: Hands, shape: str
) -> None:
    """요약은 두 행의 합이고, 매수의 총 노출은 그 종목을 외부에서 빼지 않는다."""
    desk, exchange = await holding(hands)
    exchange.hidden = set()
    desk.treasury._sync_interval_seconds = 300
    _split(exchange, OTHER, FIRST, LAST, extra=[_row(SYMBOL, (LOT, 1000.0))])
    exchange.cut = {} if shape == WHOLE else {HOLDINGS: shape}
    with nullcontext() if shape == WHOLE else pytest.raises(IncompleteListError):
        await desk.treasury._do_sync(desk.broker, desk.positions)
    amount = sum(quantity * price for quantity, price in (FIRST, LAST))
    summary = desk.treasury.get_summary()
    assert summary["external_purchase_amount"] == amount
    assert summary["external_eval_amount"] == amount
    found = desk.treasury.get_exposure_inputs()
    assert (found.total_exposure, found.unavailable) == (summary["eval_amount"], "")

    _split(exchange, OTHER, (3.0, 1000.0), (3.0, 1000.0))
    exchange.cut = {}
    await desk.treasury._do_sync(desk.broker, desk.positions)
    assert desk.treasury._external_purchase_amount == 3000.0
    exposure = desk.treasury.get_exposure_inputs().total_exposure
    assert exposure == desk.treasury._eval_amount - 3000.0


async def test_a_zero_row_overlaps_only_in_the_reconcile_of_a_cut_list(
    hands: Hands,
) -> None:
    """온전한 목록의 대사와 동기화는 수량 0의 행을 버린 뒤에 견준다."""
    ready = await bench(hands)
    desk = ready.desk
    _split(ready.exchange, SYMBOL, (7.0, 1000.0), CLOSED)
    assert await ready.reconcile(NO_KEYS) == []
    assert await ready.book() == (HELD, 1000.0)
    desk.treasury._sync_interval_seconds = 300
    ready.exchange.cut = {HOLDINGS: NO_KEYS}
    with pytest.raises(IncompleteListError):
        await desk.treasury._do_sync(desk.broker, desk.positions)
    ready.exchange.cut = {}
    await desk.treasury._do_sync(desk.broker, desk.positions)
    assert desk.treasury.get_synced_price(SYMBOL) == (1000.0, None)
    assert await ready.reconcile(WHOLE) != []
    assert await ready.book() == (7.0, 1000.0)
