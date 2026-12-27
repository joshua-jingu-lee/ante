"""해외 보유의 행을 어떻게 섞고 나누어도 한 종목은 한 행이다 (#3943).

임의의 행의 묶음을 가짜 증권사(``kis_overseas_wallet``)에 두고 실제 어댑터로 읽는다.
"""

from __future__ import annotations

import asyncio
import math
from fractions import Fraction
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.unit.kis_overseas_replies import holding_row
from tests.unit.kis_overseas_wallet import Wallet

PLACES = {"AAPL": "NASD", "TSLA": "NASD", "KO": "NYSE", "BRK/B": "NYSE", "SPY": "AMEX"}
LOANS = ("00", "10", "15", "31")

amounts = st.decimals(0, 10**7, places=4, allow_nan=False)
quantities = st.decimals(0, 10**5, places=2, allow_nan=False)


@st.composite
def books(draw: Any) -> list[dict[str, Any]]:
    """종목과 대출의 유형의 짝이 겹치지 않는 행들."""
    lots = draw(
        st.lists(
            st.tuples(st.sampled_from(sorted(PLACES)), st.sampled_from(LOANS)),
            unique=True,
            max_size=8,
        )
    )
    return [
        holding_row(
            symbol,
            ovrs_excg_cd=PLACES[symbol],
            loan_type_cd=loan,
            ovrs_cblc_qty=str(draw(quantities)),
            pchs_avg_pric=str(draw(amounts)),
            now_pric2=str(draw(amounts)),
            frcr_pchs_amt1=str(draw(amounts)),
            ovrs_stck_evlu_amt=str(draw(amounts)),
            frcr_evlu_pfls_amt=str(draw(amounts) * draw(st.sampled_from((1, -1)))),
        )
        for symbol, loan in lots
    ]


async def _read(rows: list[Any], is_paper: bool) -> tuple[Any, Any, Any]:
    adapter = Wallet(rows, is_paper=is_paper).adapter
    return (
        await adapter.get_positions(),
        await adapter.get_account_positions(),
        await adapter.get_account_balance(),
    )


def _by_symbol(found: list[dict[str, Any]], *keys: str) -> dict[str, Any]:
    return {p["symbol"]: tuple(p[key] for key in keys) for p in found}


@given(rows=books(), is_paper=st.booleans(), data=st.data())
def test_one_row_for_each_symbol_whatever_the_order(
    rows: list[dict[str, Any]], is_paper: bool, data: st.DataObject
) -> None:
    positions, compared, balance = asyncio.run(_read(rows, is_paper))
    held = [row for row in rows if float(row["ovrs_cblc_qty"])]
    symbols = [p["symbol"] for p in positions]
    assert len(symbols) == len(set(symbols))
    assert set(symbols) == {row["ovrs_pdno"].replace("/", ".") for row in held}
    three = ("symbol", "quantity", "avg_price")
    assert compared == [{key: p[key] for key in three} for p in positions]

    def total(cell: str) -> float:
        return float(sum(Fraction(row[cell]) for row in held))

    assert math.fsum(p["quantity"] for p in positions) == pytest.approx(
        total("ovrs_cblc_qty")
    )
    assert balance["eval_amount"] == math.fsum(p["eval_amount"] for p in positions)
    assert balance["eval_amount"] == pytest.approx(total("ovrs_stck_evlu_amt"))
    assert balance["purchase_amount"] == pytest.approx(total("frcr_pchs_amt1"))
    assert balance["total_assets"] == pytest.approx(1000.0 + balance["eval_amount"])
    cost = float(
        sum(Fraction(r["ovrs_cblc_qty"]) * Fraction(r["pchs_avg_pric"]) for r in held)
    )
    assert math.fsum(p["quantity"] * p["avg_price"] for p in positions) == (
        pytest.approx(cost)
    )

    shuffled = data.draw(st.permutations(rows))
    again, _, _ = asyncio.run(_read(shuffled, is_paper))
    same = ("quantity", "avg_price", "eval_amount", "profit_loss", "profit_loss_rate")
    assert _by_symbol(again, *same) == _by_symbol(positions, *same)
