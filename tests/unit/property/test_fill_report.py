"""주문번호를 견주는 꼴과 체결의 통보의 속성 테스트 (#3903, V5와 V6)."""

from __future__ import annotations

import math
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

import ante.trade.order_tracker as tracker_module
from ante.core.fill_report import (
    FillReport,
    PriceBasis,
    order_number_key,
)
from ante.eventbus.events import OrderFilledEvent
from ante.treasury.treasury import _fill_cost
from tests.unit._revised_rig import revised
from tests.unit._stop_limit_rig import Hands, hands
from tests.unit._unfit_rig import PRICE, place, seen

__all__ = ["hands"]

EXPRESSION = "LTRIM(TRIM(broker_order_id), '0')"
digits = st.text("0123456789", min_size=1, max_size=12)
texts = st.text(st.characters(blacklist_characters="\x00"), max_size=12) | st.text(
    " 0a1", max_size=8
)
numbers = st.floats(allow_nan=True, allow_infinity=True) | st.integers(-5, 100)


@given(number=digits, zeros=st.integers(0, 6), left=st.integers(0, 3))
def test_padding_does_not_change_the_number(number: str, zeros: int, left: int) -> None:
    padded = " " * left + "0" * zeros + number + " " * left
    assert order_number_key(padded) == order_number_key(number)


pairs = st.integers(1, 12).flatmap(
    lambda n: st.tuples(*[st.text("0123456789", min_size=n, max_size=n)] * 2)
)


@given(pairs)
def test_two_numbers_of_one_length_stay_apart(pair: tuple[str, str]) -> None:
    first, second = pair
    assert (order_number_key(first) == order_number_key(second)) == (first == second)


@given(texts)
def test_the_database_makes_the_same_key(text: str) -> None:
    db = sqlite3.connect(":memory:")
    try:
        [made] = db.execute(
            f"SELECT {EXPRESSION} FROM (SELECT ? AS broker_order_id)", (text,)
        ).fetchone()
    finally:
        db.close()
    assert made == order_number_key(text)


def test_every_statement_uses_that_expression() -> None:
    """식의 글자가 다르면 인덱스를 타지 않고 짝도 갈린다."""
    source = Path(tracker_module.__file__).read_text(encoding="utf-8")
    assert len(re.findall(r"LTRIM\(", source)) == source.count(EXPRESSION) == 5


@given(
    number=texts,
    date=st.sampled_from(["20261229", "", "2026-12-29", "2026122", "없음"]),
    cumulative=numbers,
    price=numbers,
    quantity=st.none() | numbers,
)
def test_a_report_that_exists_is_whole(
    number: str, date: str, cumulative: Any, price: Any, quantity: Any
) -> None:
    """만들어지면 온전하고, 온전하면 만들어진다. 그 체결의 비용은 늘 셀 수 있다."""
    whole = (
        order_number_key(number) != ""
        and re.fullmatch(r"\d{8}", date) is not None
        and all(math.isfinite(v) and v > 0 for v in (cumulative, price))
    )
    try:
        report = FillReport(
            number, date, cumulative, price, PriceBasis.FILLED, quantity=quantity
        )
    except ValueError:
        assert not whole
        return
    assert whole
    cost = _fill_cost(
        OrderFilledEvent(
            account_id="acc",
            bot_id="b",
            quantity=min(report.cumulative, 1e100),
            price=min(report.price, 1e100),
        )
    )
    assert math.isfinite(cost) and cost >= 0


FORMS = ("0000000001", "1", " 1 ", "001", "0000000001  ")


@pytest.mark.parametrize("form", FORMS)
async def test_an_open_order_is_filled_by_a_row_of_any_form(
    hands: Hands, form: str
) -> None:
    """옛 DB에 원문으로 적힌 열린 주문에도 붙고, 취소는 원문의 번호로 나간다."""
    at = await revised(hands)
    row = await place(at, "limit")
    await at.desk.db.execute("DROP INDEX idx_order_tracker_number")
    at.exchange.fill(4.0, PRICE)
    row["odno"] = form
    at.desk = await hands.reboot()
    await at.poll()
    assert (await seen(at))["trades"] == [[4.0, PRICE]]
    record = await at.record()
    await at.desk.gateway.cancel_order(record.order_id, account_id="acc")
    assert at.exchange.cancelled_numbers == ["0000000001"]
    plan = await at.desk.db.fetch_all(
        "EXPLAIN QUERY PLAN SELECT 1 FROM order_tracker"
        f" WHERE account_id = 'acc' AND {EXPRESSION} = '1'"
    )
    assert "idx_order_tracker_number" in str(plan)
