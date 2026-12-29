"""값이 빠지거나 어긋난 체결 내역의 행을 실전의 길로 태우는 틀 (#3903).

``_revised_rig`` 의 길(전략, 규칙, 자금, 게이트웨이, 추적기, 반영, 폴러, 국내 어댑터,
DB가 실제)에 주문 하나를 내고, 그 행의 칸 하나를 바꾼 뒤 폴 하나를 돈다.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from tests.unit._revised_rig import Revised
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    SYMBOL,
    Hands,
    signal,
    stop_limit,
    within,
)

DAY = 24 * 60 * 60.0
FILLED, PRICE, ORDERED = 4.0, 995.0, 1000.0
"체결한 수량과 그 가격, 주문가."
HELD = "체결을 반영하지 못하고 있음 — 직접 확인 필요"
FREED = "보류한 체결의 회복"
TOLD = "값이 빠진 체결을 반영함 — 직접 확인 필요"
UNREAD = "체결 내역을 읽지 못함 — 직접 확인 필요"
READ = "체결 내역의 읽기 회복"
KINDS = ("market", "limit", "stop_limit")
type Row = dict[str, Any]
type Change = Callable[[Row], None]


def put(**values: Any) -> Change:
    return lambda row: row.update(values)


def drop(*names: str) -> Change:
    def change(row: Row) -> None:
        for name in names:
            row.pop(name, None)

    return change


def shift(row: Row, days: int) -> None:
    day = datetime.strptime(row["ord_dt"], "%Y%m%d") + timedelta(days=days)
    row["ord_dt"] = day.strftime("%Y%m%d")


def unpriced(order_price: str = "1000", **values: Any) -> Change:
    """체결의 금액과 평균가를 모르는 행."""
    return put(
        **{"tot_ccld_amt": "", "avg_prvs": "", "ord_unpr": order_price, **values}
    )


WHOLE: dict[str, Change] = {
    "온전함": lambda row: None,
    "번호의 앞의 0이 없음": lambda row: row.update(odno=row["odno"].lstrip("0")),
    "번호의 앞뒤에 빈칸": lambda row: row.update(odno=f" {row['odno']} "),
    "금액만 앎": put(avg_prvs=""),
    "평균가만 앎": put(tot_ccld_amt="", avg_prvs="995"),
    "금액이 유한하지 않고 평균가를 앎": put(tot_ccld_amt="inf", avg_prvs="995"),
}
"반영한다. 뒤의 셋은 체결가의 차례다."
DAYLESS: dict[str, Change] = {
    "날짜가 없음": drop("ord_dt"),
    "날짜가 null": put(ord_dt=None),
    "날짜가 빈 글": put(ord_dt=""),
    "날짜가 없는 날": put(ord_dt="00000000"),
}
"하루의 기간이면 드러내며 반영하고 여러 날이면 보류한다."
PRICELESS: dict[str, Change] = {
    "체결가가 빈 글": unpriced(),
    "체결가가 null": unpriced(tot_ccld_amt=None, avg_prvs=None),
    "체결가가 0": unpriced(tot_ccld_amt="0", avg_prvs="0"),
    "체결가가 음수": unpriced(tot_ccld_amt="-1", avg_prvs="-1"),
    "체결가가 유한하지 않음": unpriced(tot_ccld_amt="nan", avg_prvs="inf"),
}
"지정가와 스톱지정가는 주문가로 드러내며 반영하고 시장가는 보류한다."
TELLING: dict[str, Change] = {
    "종목이 없음": drop("pdno"),
    "종목이 null": put(pdno=None),
    "종목이 빈 글": put(pdno=""),
    "방향이 없음": drop("sll_buy_dvsn_cd"),
    "방향이 null": put(sll_buy_dvsn_cd=None),
    "방향이 빈 글": put(sll_buy_dvsn_cd=""),
    "방향의 코드를 모름": put(sll_buy_dvsn_cd="09"),
    "주문 수량이 없음": drop("ord_qty"),
    "주문 수량이 null": put(ord_qty=None),
    "주문 수량이 빈 글": put(ord_qty=""),
    "주문 수량이 0": put(ord_qty="0"),
    "주문 수량이 음수": put(ord_qty="-1"),
    "주문 수량이 유한하지 않음": put(ord_qty="inf"),
    "주문 수량이 추적보다 작음": put(ord_qty="6"),
}
"드러내며 반영한다."


def _other_side(row: Row) -> None:
    row["sll_buy_dvsn_cd"] = "01" if row["sll_buy_dvsn_cd"] == "02" else "02"


HOLDING: dict[str, Change] = {
    "체결 수량이 없음": drop("tot_ccld_qty"),
    "체결 수량이 null": put(tot_ccld_qty=None),
    "체결 수량이 빈 글": put(tot_ccld_qty=""),
    "체결 수량이 음수": put(tot_ccld_qty="-4"),
    "체결 수량이 유한하지 않음": put(tot_ccld_qty="inf"),
    "체결이 행의 주문 수량보다 큼": put(ord_qty="3"),
    "체결이 추적의 수량보다 큼": put(tot_ccld_qty="11", ord_qty=""),
    "체결가도 주문가도 모름": unpriced(order_price=""),
    "종목이 다름": put(pdno="000660"),
    "방향이 다름": _other_side,
    "주문 수량이 추적보다 큼": put(ord_qty="11"),
    "보류와 드러낼 것이 함께": put(tot_ccld_qty="", pdno=""),
}
"보류한다."
AWAY: dict[str, Change] = {
    "날짜가 앞의 날": lambda row: shift(row, -1),
    "날짜가 뒤의 날이고 수량이 다름": lambda row: (
        shift(row, 1),
        put(ord_qty="9")(row),
    )[0],
}
"무시한다."
LATER: dict[str, Change] = {"날짜가 뒤의 날이고 모두 같음": lambda row: shift(row, 1)}
"열린 주문이면 보류하고 끝난 주문이면 무시한다."
NAMELESS: dict[str, Change] = {
    "번호가 없음": drop("odno"),
    "번호가 null": put(odno=None),
    "번호가 빈 글": put(odno=""),
    "번호가 공백과 0뿐": put(odno=" 0000 "),
    "번호도 체결 수량도 없음": put(odno="", tot_ccld_qty=""),
}
"목록이 온전하지 않은 것이다."
BROKEN: dict[str, Change] = {
    "체결 수량이 글": put(tot_ccld_qty="네"),
    "체결 수량이 배열": put(tot_ccld_qty=["4"]),
    "금액이 글": put(tot_ccld_amt="많음"),
    "주문 수량이 불리언": put(ord_qty=True),
    "종목이 수": put(pdno=5930),
    "날짜가 수": put(ord_dt=20261229),
    "번호가 수": put(odno=1),
}
"폴이 해석 오류로 실패한다."
CELLS: dict[str, Change] = {
    **WHOLE,
    **DAYLESS,
    **PRICELESS,
    **TELLING,
    **HOLDING,
    **AWAY,
    **LATER,
    **NAMELESS,
    **BROKEN,
}


# ── 주문의 상태 ──


async def _open(at: Revised, hands: Hands) -> None:
    """오늘의 열린 주문. 조회의 기간은 하루다."""


async def _partly(at: Revised, hands: Hands) -> None:
    """앞의 폴이 2주를 반영했다."""
    at.exchange.fill(2.0, PRICE)
    await at.poll()


async def _cancelled(at: Revised, hands: Hands) -> None:
    await at.cancel()


async def _expired(at: Revised, hands: Hands) -> None:
    """만료되고 예약이 풀렸다. 감시의 기간은 이틀이다."""
    at.exchange.close()
    hands.clock.advance(DAY)
    await at.poll()
    await at.desk.treasury._release_expired_reservations()


async def _past(at: Revised, hands: Hands) -> None:
    """지난 날의 열린 주문. 조회의 기간은 이틀이다."""
    hands.clock.advance(DAY)


STATES: dict[str, Callable[[Revised, Hands], Awaitable[None]]] = {
    "열림": _open,
    "부분 체결": _partly,
    "취소됨": _cancelled,
    "만료됨": _expired,
    "지난 날": _past,
}
MANY_DAYS = frozenset({"만료됨", "지난 날"})
"조회의 기간이 여러 날인 상태."


async def place(at: Revised, kind: str, side: str = "buy", symbol: str = SYMBOL) -> Row:
    """주문 하나를 내고 증권사의 그 행을 준다(국내가 아니면 빈 사전)."""
    if side == "sell":
        await at.desk.hold()
    at.events.clear()
    made = stop_limit(side) if kind == "stop_limit" else signal(kind, side)
    (at.order_id,) = await at.desk.give(replace(made, symbol=symbol))
    at.desk.forget()
    placed = list(at.exchange.orders.values())
    return placed[-1].row if placed else {}


async def polled(at: Revised) -> str:
    """폴 하나. 예외로 끝나면 그 이름을 준다."""
    try:
        await at.poll()
    except Exception as error:
        await within(at.desk.publisher.catch_up_once())
        return type(error).__name__
    return ""


async def seen(at: Revised) -> dict[str, Any]:
    """그 주문의 거래와 보유와 돈과 상태와 그동안의 알림."""
    record = await at.record()
    trades = await at.desk.db.fetch_all(
        "SELECT quantity, price FROM trades WHERE order_id = ?"
        " AND status = 'filled' ORDER BY rowid",
        (at.order_id,),
    )
    held = await at.desk.positions.get_current(BOT, SYMBOL, account_id=ACCOUNT)
    return {
        "trades": [[row["quantity"], row["price"]] for row in trades],
        "holding": [held["quantity"], round(held["avg_entry_price"], 6)],
        "available": round(at.desk.available(), 6),
        "reserved": round(at.desk.reserved().get(at.order_id, 0.0), 6),
        "status": record.status,
        "titles": at.desk.titles(),
    }


async def shown(
    at: Revised, hands: Hands, state: str, kind: str, side: str, change: Change
) -> dict[str, Any]:
    """칸 하나: 주문을 그 상태로 두고 4주의 체결의 행을 바꿔 폴 하나를 돈다."""
    row = await place(at, kind, side)
    await STATES[state](at, hands)
    at.desk.forget()
    at.exchange.fill(FILLED - float(row["tot_ccld_qty"]), PRICE)
    change(row)
    error = await polled(at)
    return {**await seen(at), "error": error}


async def shown_revised(at: Revised, change: Change) -> None:
    """Ante가 정정한 지정가 매수의 새 번호의 행을 바꿔 폴 하나를 돈다."""
    await place(at, "limit")
    await at.modify()
    at.desk.forget()
    row = list(at.exchange.orders.values())[-1].row
    at.exchange.fill(FILLED, PRICE)
    change(row)
    await polled(at)


async def settle(at: Revised, hands: Hands) -> None:
    """세 폴과 장의 끝과 다음 날의 네 폴과 만료의 회수까지 돈다."""
    for _ in range(3):
        await polled(at)
    at.exchange.close()
    hands.clock.advance(DAY)
    for _ in range(4):
        await polled(at)
    await at.desk.treasury._release_expired_reservations()
