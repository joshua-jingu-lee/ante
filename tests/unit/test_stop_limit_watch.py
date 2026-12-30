"""스톱지정가의 감시의 판정표를 칸마다 잠근다 (#3858, 스펙 broker-adapter/18 §6.4).

기대는 손으로 적었다. 이력은 실제 접기를, 폴은 실제 추적기와 폴러를 지난다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from ante.trade.order_tracker import OrderStatus
from tests.unit._kis_wire import Wire, adapter
from tests.unit._stop_limit_bench import (
    ACCT,
    ENDED,
    MISSING,
    PRICE,
    UNKNOWN,
    YESTERDAY,
    Alerts,
    Bench,
    Raw,
    bench,
    filled,
    own,
    seconds_to,
    stranger,
)
from tests.unit._unfit_rig import HELD
from tests.unit._unfit_rig import UNREAD as HISTORY_UNREAD

__all__ = ["bench"]

A: Alerts = [(UNKNOWN, ("1",))]
B: Alerts = [(PRICE, ("1",))]
C: Alerts = [(MISSING, ("1",))]
D: Alerts = [(ENDED, ("1",))]
NONE: Alerts = []


def without(raw: Raw, *names: str) -> Raw:
    return {k: v for k, v in raw.items() if k not in names}


LINKED = {"orgn_odno": "1", "ord_qty": "7", "pdno": "000660", "stpm_cndt_pric": "0"}
"원주문번호만 우리 것이고 나머지는 다른 행의 칸."
CANCEL_ROW = own("0000000009", orgn_odno="0000000001", cncl_yn="Y")

CELLS: dict[str, tuple[list[list[Raw]], list[Alerts]]] = {
    # 가 — 모르는 번호의 체결
    "a1-linked-then-a9": ([[own(), stranger(**LINKED)]] * 3, [A, NONE, NONE]),
    "a2-same-content-then-a9": (
        [[own(), stranger()]] * 4,
        [NONE, A, NONE, NONE],
    ),
    "a2-off-by-0.9-up": ([[own(), stranger(stpm_cndt_pric="900.9")]] * 2, [NONE, A]),
    "a2-off-by-0.9-down": ([[own(), stranger(stpm_cndt_pric="899.1")]] * 2, [NONE, A]),
    "a2-not-in-a-row": (
        [[own(), stranger()], [own()], [own(), stranger()], [own(), stranger()]],
        [NONE, NONE, NONE, A],
    ),
    "a3-blank": ([[own(), stranger(stpm_cndt_pric="")]] * 2, [NONE, A]),
    "a3-zero": ([[own(), stranger(stpm_cndt_pric="0")]] * 2, [NONE, A]),
    "a4-day": ([[own(), stranger(ord_dt=YESTERDAY)]] * 3, [NONE] * 3),
    "a4-symbol": ([[own(), stranger(pdno="000660")]] * 3, [NONE] * 3),
    "a4-side": ([[own(), stranger(sll_buy_dvsn_cd="02")]] * 3, [NONE] * 3),
    "a4-quantity": ([[own(), stranger(ord_qty="11")]] * 3, [NONE] * 3),
    "a4-price-up": ([[own(), stranger(stpm_cndt_pric="901")]] * 3, [NONE] * 3),
    "a4-price-down": ([[own(), stranger(stpm_cndt_pric="899")]] * 3, [NONE] * 3),
    "a5-no-fill": (
        [
            [
                own(),
                own("0000000009", orgn_odno="1"),
                own("0000000077"),
            ]
        ]
        * 3,
        [NONE] * 3,
    ),
    # 나 — 자기 행의 조건 가격과 있음
    "b1-up": ([[own(stpm_cndt_pric="901")]] * 3, [B, NONE, NONE]),
    "b1-down": ([[own(stpm_cndt_pric="899")]] * 2, [B, NONE]),
    "b2-blank": ([[own(stpm_cndt_pric="")]] * 3, [B, NONE, NONE]),
    "b2-zero": ([[own(stpm_cndt_pric="0")]] * 2, [B, NONE]),
    "b2-absent": ([[without(own(), "stpm_cndt_pric")]] * 2, [B, NONE]),
    "b3-same": ([[own()]] * 4, [NONE] * 4),
    "b3-off-by-0.9-up": ([[own(stpm_cndt_pric="900.9")]] * 2, [NONE] * 2),
    "b3-off-by-0.9-down": ([[own(stpm_cndt_pric="899.1")]] * 2, [NONE] * 2),
    "b3-number-without-zeros": ([[own("1")]] * 4, [NONE] * 4),
    "b4-filled-at-first-sight-other": (
        [[filled(stpm_cndt_pric="901")]] * 2,
        [B, NONE],
    ),
    "b4-filled-at-first-sight-blank": ([[filled(stpm_cndt_pric="")]] * 2, [B, NONE]),
    "b5-later-changes": (
        [[own()], [own(stpm_cndt_pric="")], [own(stpm_cndt_pric="1")], [], [], [], []],
        [NONE] * 7,
    ),
    "b6-b7-missing": ([[]] * 5, [NONE, NONE, C, NONE, NONE]),
    "b7-then-seen-with-another-price": (
        [[], [], [], [own(stpm_cndt_pric="901")]],
        [NONE, NONE, C, B],
    ),
    "b6-late-by-two-polls": ([[], [], [own()], [], []], [NONE] * 5),
    "b9-only-yesterdays-row": (
        [[own(ord_dt=YESTERDAY)]] * 4,
        [NONE, NONE, C, NONE],
    ),
    # 다 — 거부와 취소
    "c1-rejected": ([[own(rjct_qty="4")]] * 3, [D, NONE, NONE]),
    "c1-then-cancelled": (
        [[own(rjct_qty="4")]] + [[own(rjct_qty="4", cncl_yn="Y")]] * 3,
        [D, NONE, NONE, NONE],
    ),
    "c2-c3-cancelled": ([[own(cncl_yn="Y")]] * 4, [NONE, D, NONE, NONE]),
    "c2-not-in-a-row": (
        [[own(cncl_yn="Y")], [own()], [own(cncl_yn="Y")]],
        [NONE] * 3,
    ),
    "c5-cancel-row": ([[own(), CANCEL_ROW]] * 3, [NONE, D, NONE]),
    "c5-own-then-cancel-row": (
        [[own(cncl_yn="Y")], [own(), CANCEL_ROW]],
        [NONE, D],
    ),
    "c5-yesterdays-cancel-row": (
        [[own(), {**CANCEL_ROW, "ord_dt": YESTERDAY}]] * 3,
        [NONE] * 3,
    ),
    "c6-refused-cancel": ([[own(), {**CANCEL_ROW, "rjct_qty": "10"}]] * 3, [NONE] * 3),
    "overlap-c1-b2": ([[own(rjct_qty="4", stpm_cndt_pric="")]] * 3, [D, NONE, NONE]),
    "overlap-c1-b1": ([[own(rjct_qty="4", stpm_cndt_pric="901")]] * 2, [D, NONE]),
}


@pytest.mark.parametrize("name", CELLS)
async def test_the_table(bench: Bench, name: str) -> None:
    polls, expected = CELLS[name]
    await bench.order()
    assert [await bench.poll(*raw) for raw in polls] == expected
    done = name.startswith("b4")
    assert bench.broker.calls == (1 if done else len(polls))


# ── 가 ──


@pytest.mark.parametrize(
    "over",
    [
        pytest.param({"ordered_qty": 10.6}, id="fraction"),
        pytest.param({"symbol": "5930"}, id="short-symbol"),
        pytest.param({"ordered_qty": 10.6, "symbol": "5930"}, id="both"),
    ],
)
async def test_a2_the_row_is_compared_with_what_the_adapter_sent(
    bench: Bench, over: Raw
) -> None:
    """국내 어댑터가 낸 본문의 종목과 수량과 조건 가격이 행으로 돌아온다."""
    await bench.order(**over)
    order = await bench.tracker.get("ord-1")
    assert order is not None
    body = adapter(Wire())._build_order_data(
        order.symbol,
        order.side,
        order.ordered_qty,
        order.order_type,
        order.order_price,
        order.stop_price,
    )
    assert (body["PDNO"], body["ORD_QTY"], body["CNDT_PRIC"]) == ("005930", "10", "900")
    sent = {
        "pdno": body["PDNO"],
        "ord_qty": body["ORD_QTY"],
        "stpm_cndt_pric": body["CNDT_PRIC"],
    }
    assert await bench.poll(own(**sent), stranger(**sent)) == NONE
    assert await bench.poll(own(**sent), stranger(**sent)) == A


@pytest.mark.parametrize("ended", [None, OrderStatus.CANCELLED])
async def test_a6_a_number_the_tracker_knows_is_not_told(
    bench: Bench, ended: OrderStatus | None
) -> None:
    await bench.order()
    other = await bench.order("0000000077", bot_id="bot2", order_type="limit")
    if ended is not None:
        await bench.tracker.mark_terminal(other, ended)
    for _ in range(3):
        assert await bench.poll(own(), stranger()) == NONE


async def test_a7_two_orders_that_fit_are_told_in_one(bench: Bench) -> None:
    await bench.order()
    await bench.order("0000000002")
    rows = (own(), own("0000000002"), stranger())
    assert await bench.poll(*rows) == NONE
    assert await bench.poll(*rows) == [(UNKNOWN, ("1", "2"))]
    assert await bench.poll(*rows) == NONE


@pytest.mark.parametrize(
    ("over", "expected"),
    [
        pytest.param(LINKED, [A, NONE], id="linked"),
        pytest.param({}, [NONE, A], id="content"),
        pytest.param({"stpm_cndt_pric": ""}, [NONE, A], id="blank"),
    ],
)
async def test_a8_a_cancelled_order_is_still_a_target(
    bench: Bench, over: Raw, expected: list[Alerts]
) -> None:
    await bench.tracker.mark_terminal(await bench.order(), OrderStatus.CANCELLED)
    rows = (own(rjct_qty="4", stpm_cndt_pric=""), stranger(**over))
    assert [await bench.poll(*rows) for _ in range(2)] == expected


async def test_a10_a_fill_seen_before_the_record_is_not_told(bench: Bench) -> None:
    """증권사가 체결한 뒤 제출 이벤트가 적히기 전에 폴이 끼었다."""
    await bench.order()
    assert await bench.poll(own(), stranger()) == NONE
    second = await bench.order("0000000077")
    assert await bench.poll(own(), stranger()) == NONE
    assert await bench.poll(own(), stranger()) == NONE
    record = await bench.tracker.get(second)
    assert record is not None and record.status == "filled"


async def test_a11_todays_row_does_not_link_to_yesterdays_order(bench: Bench) -> None:
    await bench.order(submitted_date=YESTERDAY)
    rows = (own(ord_dt=YESTERDAY), stranger(**LINKED), filled("0000000078"))
    for _ in range(3):
        assert await bench.poll(*rows) == NONE


async def test_a_number_told_yesterday_is_told_again_today(bench: Bench) -> None:
    """어제 알린 번호가 오늘 다른 주문과 다시 맞는다. 어제의 주문이 구간에 남아 있다."""
    await bench.order(submitted_date=YESTERDAY)
    old = (own(ord_dt=YESTERDAY), stranger(**LINKED, ord_dt=YESTERDAY))
    assert await bench.poll(*old) == A
    await bench.order("0000000002")
    today = stranger(orgn_odno="2")
    assert await bench.poll(*old, own("0000000002"), today) == [(UNKNOWN, ("2",))]


# ── 나 ──


async def test_b8_a_failed_poll_is_not_counted(bench: Bench) -> None:
    await bench.order()
    assert await bench.poll() == NONE
    assert await bench.poll() == NONE
    bench.broker.error = ConnectionError("down")
    for _ in range(3):
        with pytest.raises(ConnectionError):
            await bench.poll()
    bench.broker.error = None
    assert [told.title for told in bench.alerts] == [HISTORY_UNREAD]
    assert await bench.poll() == C


@pytest.mark.parametrize(
    ("over", "row", "expected"),
    [
        pytest.param({}, filled(stpm_cndt_pric=""), B, id="blank"),
        pytest.param({}, filled(stpm_cndt_pric="901"), B, id="other"),
        pytest.param({}, filled(), NONE, id="same"),
        pytest.param({}, filled(stpm_cndt_pric="", rjct_qty="4"), D, id="rejected"),
        pytest.param({}, filled(stpm_cndt_pric="", tot_ccld_qty="3"), B, id="part"),
        pytest.param(
            {"order_type": "limit", "stop_price": None},
            filled(stpm_cndt_pric=""),
            NONE,
            id="limit",
        ),
    ],
)
async def test_b4_an_order_recorded_and_filled_within_one_poll_is_watched(
    bench: Bench, over: Raw, row: Raw, expected: Alerts
) -> None:
    """이력의 조회가 도는 동안 제출이 적히고 그 폴에서 체결이 반영된다."""
    await bench.order("0000000005", order_type="limit", stop_price=None)
    real = bench.broker.get_order_history

    async def submitted_meanwhile(**dates: Any) -> list[dict[str, Any]]:
        await bench.order(**over)
        return await real(**dates)

    bench.broker.get_order_history = submitted_meanwhile
    assert await bench.poll(row) == expected
    record = await bench.tracker.get("ord-1")
    assert record is not None and record.recorded_filled_qty > 0
    bench.broker.get_order_history = real
    assert await bench.poll(row) == NONE


# ── 다 ──


@pytest.mark.parametrize("hour", [10, 16, 23])
async def test_c1_a_rejection_is_told_at_any_hour(bench: Bench, hour: int) -> None:
    await bench.order()
    later = (hour - 10) * 3600.0
    assert await bench.poll(own(rjct_qty="4"), after=later) == D


async def test_c4_our_own_cancel_is_not_told(bench: Bench) -> None:
    """증권사의 취소와 추적기의 기록 사이에 폴이 끼었다."""
    order = await bench.order()
    await bench.order("0000000002")
    cancelled = (own(cncl_yn="Y", cncl_cfrm_qty="10"), own("0000000002"))
    assert await bench.poll(*cancelled) == NONE
    await bench.tracker.mark_terminal(order, OrderStatus.CANCELLED)
    for _ in range(3):
        assert await bench.poll(*cancelled) == NONE


CLOSE = datetime(2026, 12, 29, 6, 30, tzinfo=UTC)
"한국 시각으로 12월 29일 15시 30분."


@pytest.mark.parametrize(
    ("second", "gap", "expected"),
    [
        pytest.param(CLOSE - timedelta(seconds=1), 60.0, D, id="15:29:59"),
        pytest.param(CLOSE, 60.0, NONE, id="15:30:00"),
        pytest.param(CLOSE + timedelta(minutes=10), 60.0, NONE, id="15:40"),
        pytest.param(
            CLOSE + timedelta(hours=17, minutes=30), 36_000.0, NONE, id="next-09:00"
        ),
    ],
)
async def test_c7_a_cancel_after_the_regular_close_is_not_told(
    bench: Bench, second: datetime, gap: float, expected: Alerts
) -> None:
    """마지막 칸은 다음 날 아침에 둘째로 본 어제의 취소다."""
    order = await bench.order()
    first = seconds_to(bench.clock, second - timedelta(seconds=gap))
    assert await bench.poll(own(cncl_yn="Y"), after=first) == NONE
    before = await bench.tracker.get(order)
    assert before is not None and before.status == "open"
    assert await bench.poll(own(cncl_yn="Y"), after=gap) == expected


@pytest.mark.parametrize(
    "columns",
    [
        {"cncl_yn": "", "cncl_cfrm_qty": "10"},
        {"cncl_yn": "", "cnc_cfrm_qty": "10"},
        {"cncl_yn": "", "cncl_cfrm_qty": "0", "cnc_cfrm_qty": "10"},
        {"cncl_yn": "", "cncl_cfrm_qty": "10", "cnc_cfrm_qty": "0"},
        {"cncl_yn": "N", "cncl_cfrm_qty": "x", "cnc_cfrm_qty": "10"},
        {"cncl_yn": "Y"},
    ],
    ids=str,
)
async def test_either_name_of_the_cancelled_quantity_is_read(
    bench: Bench, columns: Raw
) -> None:
    await bench.order()
    row = {**without(own(), "cncl_yn", "cncl_cfrm_qty"), **columns}
    assert [await bench.poll(row) for _ in range(2)] == [NONE, D]


UNREAD = "스톱지정가의 거부나 취소를 이력에서 읽지 못함"


@pytest.mark.parametrize(
    ("row", "warnings"),
    [
        pytest.param(own(rjct_qty=""), 1, id="blank-rejected"),
        pytest.param(own(rjct_qty=[1]), 1, id="list-rejected"),
        pytest.param(without(own(), "rjct_qty"), 1, id="absent-rejected"),
        pytest.param(own(cncl_cfrm_qty=""), 1, id="blank-cancelled"),
        pytest.param(own(cncl_yn=True, cncl_cfrm_qty="x"), 1, id="bad-cancelled"),
        pytest.param(
            without(own(), "cncl_yn", "cncl_cfrm_qty"), 1, id="absent-cancelled"
        ),
        pytest.param(own(), 0, id="zero"),
        pytest.param(own(cncl_yn="N", cncl_cfrm_qty=""), 0, id="says-no"),
    ],
)
async def test_c8_what_is_not_read_is_logged_once(
    bench: Bench, caplog: pytest.LogCaptureFixture, row: Raw, warnings: int
) -> None:
    await bench.order()
    for _ in range(3):
        assert await bench.poll(row) == NONE
    logged = [r for r in caplog.records if UNREAD in r.getMessage()]
    assert [r.levelname for r in logged] == ["WARNING"] * warnings


# ── 다른 유형 ──


@pytest.mark.parametrize("kind", ["limit", "market"])
async def test_d1_other_types_are_not_watched(
    bench: Bench, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    await bench.order(order_type=kind, stop_price=None)
    await bench.order("0000000002", order_type=kind, stop_price=None)
    bad = own(rjct_qty="4", cncl_yn="Y", stpm_cndt_pric="901")
    unread = own("0000000002", rjct_qty="", cncl_cfrm_qty="")
    for rows in ([bad, stranger(**LINKED)], [bad, stranger()], [unread], [], [], []):
        alerts = await bench.poll(*rows)
        assert [alert for alert in alerts if alert[0] != HELD] == NONE
    assert UNREAD not in caplog.text
    # 원주문번호가 우리 지정가를 가리키는데 내용이 다른 체결은 감시가 아니라 보류가
    # 알린다(#3903). 시장가는 정정할 수 없어 잇지 않는다.
    held = bench.tracker.held_fills(ACCT)
    assert len(held) == (kind == "limit")


# ── 칸을 읽지 못한다 ──

ODD: list[Any] = [[1], {"k": 1}, True, "x", "", None, "nan"]
COLUMNS = (
    "orgn_odno",
    "stpm_cndt_pric",
    "rjct_qty",
    "cncl_yn",
    "cncl_cfrm_qty",
    "cnc_cfrm_qty",
)


@pytest.mark.parametrize("column", COLUMNS)
@pytest.mark.parametrize("value", [*ODD, "absent"], ids=repr)
async def test_a_column_that_is_not_read_does_not_stop_the_fill(
    bench: Bench, column: str, value: Any
) -> None:
    order = await bench.order(side="buy")
    row = filled(sll_buy_dvsn_cd="02", **{column: value})
    result = [without(row, column) if value == "absent" else row]
    await bench.poll(*result)
    record = await bench.tracker.get(order)
    assert record is not None
    assert (record.status, record.recorded_filled_qty) == ("filled", 10.0)
    held = await bench.positions.get_current("bot1", "005930", account_id="acct1")
    assert held["quantity"] == 10.0
