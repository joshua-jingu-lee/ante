"""해외의 주문에 싣는 가격과 수량의 글의 속성 (#3963)."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from ante.broker.exceptions import BrokerError
from ante.core.market_data_vocab import quantity_fits
from tests.unit.test_kis_overseas_placing import sending

TOP = 2**26
"이 달러 안에서는 부동소수의 이웃한 값의 간격이 여덟째 자리보다 작다."


@example(units=TOP * 10**8 - 1, places=8, count=1.0)
@given(
    units=st.integers(min_value=0, max_value=TOP * 10**8 - 1),
    places=st.integers(min_value=0, max_value=8),
    count=st.floats(min_value=1e-3, max_value=1e9) | st.integers(1, 10**9),
)
def test_a_price_within_eight_places_is_sent_exactly(
    units: int, places: int, count: float
) -> None:
    """여덟 자리 안의 값은 정확히 같다. 규칙이 받는 수량은 다 받고 나머지는 거부한다."""
    exact = Decimal(units % (TOP * 10**places) + 1).scaleb(-places)
    with sending() as (made, wire):
        order = made.place_order("AAPL", "buy", count, "limit", float(exact))
        if quantity_fits("US", count):
            asyncio.run(order)
            [body] = wire.bodies
            assert float(body["ORD_QTY"]) == count and body["ORD_QTY"].isdigit()
            assert set(body["OVRS_ORD_UNPR"]) <= set("0123456789.")
            assert Decimal(body["OVRS_ORD_UNPR"]) == exact
        else:
            with pytest.raises(BrokerError, match="수량은 양의 정수"):
                asyncio.run(order)
            assert wire.sent == []
