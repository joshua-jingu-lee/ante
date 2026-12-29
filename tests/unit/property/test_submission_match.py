"""임의의 주문과 행에서도 짝의 불변식이 서는지 본다 (#3945 V2, 스펙 18 §4.6)."""

from __future__ import annotations

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from ante.broker.submission_match import NoticeKind, Terms, Unanswered
from tests.unit._submission_match_rig import DAY, NEXT, TYPES, ask, row

terms = st.builds(
    Terms,
    st.just(DAY),
    st.sampled_from(["005930", "5930", "000660"]),
    st.sampled_from(["buy", "sell"]),
    st.sampled_from([10.0, 10.4, 11.0]),
    st.sampled_from([None, 100.0, 100.4, 101.0]),
    st.sampled_from([None, 90.0]),
)
rows_ = st.lists(
    st.builds(
        lambda number, date, **over: row(number, date=date, **over),
        st.sampled_from(["1", "01", "2", "3", "4"]),
        st.sampled_from([DAY, DAY, NEXT]),
        symbol=st.sampled_from(["005930", "5930", "000660"]),
        side=st.sampled_from(["buy", "sell"]),
        quantity=st.sampled_from([10.0, 11.0]),
        filled_quantity=st.sampled_from([0.0, 4.0, 10.0]),
        price=st.sampled_from([0.0, 100.0, 90.0]),
        order_price=st.sampled_from([None, 100.0, 101.0]),
        stop_price=st.sampled_from([None, 90.0]),
        original_order_id=st.sampled_from(["", "0", "9"]),
        rejected_quantity=st.sampled_from([None, 0.0, 10.0]),
        cancelled=st.sampled_from([None, False, True]),
        unread=st.sets(
            st.sampled_from(["symbol", "side", "quantity", "filled_quantity"]),
            max_size=1,
        ),
    ),
    max_size=5,
)
asked = st.lists(
    st.tuples(st.sampled_from("ab"), st.sampled_from(sorted(TYPES)), terms), max_size=4
).map(lambda xs: [Unanswered(f"o{i}", *x) for i, x in enumerate(xs)])


@settings(max_examples=1000)
@given(
    orders=asked,
    rows=rows_,
    whole=st.booleans(),
    today=st.sampled_from([DAY, NEXT]),
    data=st.data(),
)
def test_any_input(orders: Any, rows: Any, whole: bool, today: str, data: Any) -> None:
    got = ask(orders, rows, today, whole=whole)
    ids = [o.order_id for o, _ in got.attached]
    numbers = [(r.key, r.date) for _, r in got.attached]
    ended = [o.order_id for o in got.ended]
    assert len(set(ids + ended)) == len(ids + ended)
    assert len(set(numbers)) == len(numbers)
    if not whole:
        assert ids == ended == []
    for order, found in got.attached:
        item = found.item
        assert not str(item["original_order_id"]).strip("0")
        assert (
            found.filled is not None and item["rejected_quantity"] != item["quantity"]
        )
        assert found.filled or item["cancelled"] is False
        assert (int(order.terms.quantity or 0), order.terms.side) == (
            item["quantity"],
            item["side"],
        )
    if today == DAY:
        assert ended == []
    elif whole:
        held = [
            o.order_id
            for k, os, _ in got.notices
            if k is NoticeKind.UNCLEAR
            for o in os
        ]
        held += [
            o.order_id
            for o in orders
            if o.order_type != "market" and o.terms.price is None
        ]
        assert sorted(ids + ended + held) == sorted(o.order_id for o in orders)
    turned = ask(orders, data.draw(st.permutations(rows)), today, whole=whole)
    assert [o.order_id for o in turned.ended] == ended
    assert sorted(o.order_id for o, _ in turned.attached) == sorted(ids)
    left = [o for o in orders if o.order_id not in ids + ended]
    again = ask(left, rows, NEXT, whole=whole, known=numbers)
    assert not {(r.key, r.date) for _, r in again.attached} & set(numbers)
