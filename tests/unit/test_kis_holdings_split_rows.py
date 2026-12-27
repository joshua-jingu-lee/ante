"""한 종목이 여러 행으로 온 보유의 지금의 한계 (#3958, 스펙 broker-adapter/08).

지금의 동작을 잠근다. 둘째 PR이 닫으면 이 기대를 바꾼다.
"""

from __future__ import annotations

from typing import Any

import pytest

from ante.broker.exceptions import IncompleteListError
from ante.broker.kis import KISDomesticAdapter
from ante.eventbus.events import NotificationEvent
from tests.unit._stop_limit_rig import SYMBOL, Hands, hands
from tests.unit._unfinished_rig import ACCOUNT, HOLDINGS, LOT, CutExchange, books
from tests.unit.kis_pagination_before import FK, NK, Outcome, Wire, run_wire
from tests.unit.test_unfinished_lists_consumers import (
    MISMATCH,
    OTHER,
    holding,
    reconciler,
    reconciling,
)

__all__ = ["hands"]

FIRST, LAST = (LOT - 4, 1000.0), (4.0, 2000.0)
"한 종목의 두 행의 수량과 평단."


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


def _split(exchange: CutExchange, symbol: str, *parts: tuple[float, float]) -> None:
    """온전한 보유의 목록에 그 종목을 여러 행으로 둔다."""

    def rows(name: str) -> list[dict[str, Any]]:
        assert name == HOLDINGS
        return [_row(symbol, part) for part in parts]

    exchange._rows = rows  # type: ignore[method-assign]


async def test_limit_a_split_symbol_comes_out_as_two_rows() -> None:
    """지금의 동작을 잠근다. 둘째 PR이 닫으면 이 기대를 바꾼다."""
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
    """지금의 동작을 잠근다. 둘째 PR이 닫으면 이 기대를 바꾼다."""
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


@pytest.mark.parametrize("parts", [(FIRST, LAST), (LAST, FIRST)])
async def test_limit_the_single_bot_reconcile_misreads_a_split_symbol(
    hands: Hands, parts: tuple[tuple[float, float], ...]
) -> None:
    """지금의 동작을 잠근다. 둘째 PR이 닫으면 이 기대를 바꾼다."""
    desk, exchange = await holding(hands)
    _split(exchange, SYMBOL, *parts)
    assert sum(quantity for quantity, _ in parts) == LOT
    await reconciling(desk).run_once()

    (position,) = (await books(desk))["positions"]
    assert (position["quantity"], position["avg_entry_price"]) == parts[-1]
    assert desk.titles() == [MISMATCH]
    assert "사유: 외부 일부 매도" in desk.seen[NotificationEvent][-1].message


async def test_limit_the_account_reconcile_of_a_split_symbol(hands: Hands) -> None:
    """지금의 동작을 잠근다. 둘째 PR이 닫으면 이 기대를 바꾼다."""
    desk, exchange = await holding(hands)
    _split(exchange, SYMBOL, FIRST, LAST)
    found = await reconciler(desk).detect_account_level(
        await desk.broker.get_account_positions(), account_id=ACCOUNT
    )
    assert found == []
    assert desk.titles() == []


async def test_limit_the_balance_sync_of_a_split_symbol(
    hands: Hands,
) -> None:
    """지금의 동작을 잠근다. 둘째 PR이 닫으면 이 기대를 바꾼다."""
    desk, exchange = await holding(hands)
    _split(exchange, OTHER, FIRST, LAST)
    desk.treasury._sync_interval_seconds = 300
    await desk.treasury._do_sync(desk.broker, desk.positions)

    amount = sum(quantity * price for quantity, price in (FIRST, LAST))
    assert desk.treasury._external_purchase_amount == amount
    assert desk.treasury._external_eval_amount == amount
    assert desk.treasury.get_synced_price(OTHER) == (LAST[1], None)
    assert desk.titles() == []
