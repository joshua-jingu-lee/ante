"""끝까지 오지 않는 목록을 주는 가짜 증권사와, 기동을 태우는 틀 (#3933, #3939).

스톱지정가의 틀(``_stop_limit_rig``)의 증권사에 연속 조회의 머리말과 키를 더한다.
어댑터, 폴러, 추적기, 자금, 규칙, 게이트웨이, DB가 실제이고 HTTP만 가짜다.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any
from unittest.mock import AsyncMock

import ante.main as main_module
from ante.account.readiness import ReadinessFlag
from ante.broker.exceptions import APIError
from tests.unit._kis_wire import adapter
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    LOT,
    Desk,
    Exchange,
    Hands,
    _Answer,
    ok,
    signal,
)
from tests.unit.test_kis_order_outcome_unknown import _Resp

NO_KEYS, LAST_PAGE, KEY_NOT_TEXT = "no_keys", "last_page", "key_not_text"
SHAPES: tuple[str, ...] = (NO_KEYS, LAST_PAGE, KEY_NOT_TEXT)
"다음 쪽이 있다고 밝혔는데 이어 받지 못하는 세 꼴."

EMPTY_FIRST, NEXT_KEY, FULL_PAGE, NO_SLOT = (
    "empty_first",
    "next_key",
    "full_page",
    "no_slot",
)
NEXT_KEY_NOT_TEXT = "next_key_not_text"
UNSAID = (EMPTY_FIRST, NEXT_KEY, FULL_PAGE, NO_SLOT)
"""응답이 온전하지 않다고 밝히지 않는 네 꼴 (#3939).

다음이 있다면서 빈 첫 쪽, 끝을 밝히지 않고 뒤의 키가 있는 쪽, 끝을 밝히지 않고 꽉 찬 쪽,
행의 자리가 없는 둘째 쪽이다. 받은 행은 네 꼴에서 같다."""

CUTS = (*SHAPES, *UNSAID)
"끝까지 받지 못한 목록이 되는 모든 꼴."

PAGES = {LAST_PAGE: 100, EMPTY_FIRST: 2, NO_SLOT: 2}
"꼴마다 한 조회의 요청의 수(없으면 1)."

HISTORY, HOLDINGS = "history", "holdings"
_LISTS = {"inquire-daily-ccld": HISTORY, "inquire-balance": HOLDINGS}
_ENDINGS: dict[str, tuple[Any, Any]] = {
    NO_KEYS: ("", ""),
    LAST_PAGE: ("front", "back"),
    KEY_NOT_TEXT: (["front"], "back"),
}
_FULL = {
    (HISTORY, "V"): 15,
    (HISTORY, ""): 100,
    (HOLDINGS, "V"): 20,
    (HOLDINGS, ""): 50,
}
_FILLER = {HISTORY: {"odno": ""}, HOLDINGS: {"hldg_qty": "0"}}
"어댑터가 읽고 버리는 행. 쪽을 채우는 데만 쓴다."
UNKNOWN_CODE = "KIOK0510"


def _paged(
    shape: str | None, first: bool, rows: list[Any], filler: dict[str, str], full: int
) -> tuple[dict[str, Any], str | None]:
    """꼴대로 나눈 한 쪽의 본문과 다음 쪽의 표시(``None`` 은 머리말 없음)."""
    keys = {"ctx_area_fk100": "front", "ctx_area_nk100": "back"}
    if shape in _ENDINGS:
        front, back = _ENDINGS[shape]
        body = {"output1": rows if first else []}
        return {**body, "ctx_area_fk100": front, "ctx_area_nk100": back}, "F"
    if shape == EMPTY_FIRST:
        return ({"output1": [], **keys}, "F") if first else ({"output1": rows}, "D")
    if shape == NO_SLOT:
        if first:
            return {"output1": [*rows, filler], **keys}, "F"
        return {"msg_cd": UNKNOWN_CODE}, "D"
    if shape == NEXT_KEY:
        return {"output1": rows, **keys}, None
    if shape == NEXT_KEY_NOT_TEXT:
        return {"output1": rows, "ctx_area_nk100": ["back"]}, None
    if shape == FULL_PAGE:
        return {"output1": [*rows, *[filler] * (full - len(rows))]}, None
    return {"output1": rows if first else []}, "D"


class CutExchange(Exchange):
    """``cut`` 에 적은 목록을 그 꼴로 끝까지 주지 않는 증권사.

    ``hidden`` 의 주문은 받지 못한 쪽에 있다. ``failures`` 의 예외는 조회마다 하나씩
    먼저 난다. ``positions`` 는 종목마다의 보유 수량이고 ``prices`` 는 그 시세다.
    ``partly`` 의 주문은 받은 쪽에 그만큼 체결된 행이 있고 나머지는 받지 못한 쪽의
    행에 있다. ``slotless`` 에 적은 목록은 행이 없으면 행의 자리도 없이 그 코드로
    온다. ``short`` 는 꽉 찬 쪽에서 모자란 행의 수다.
    """

    def __init__(self) -> None:
        super().__init__()
        self.cut: dict[str, str] = {}
        self.hidden: set[str] = set()
        self.failures: list[Exception] = []
        self.positions: dict[str, float] = {}
        self.prices: dict[str, float] = {}
        self.partly: dict[str, float] = {}
        self.slotless: dict[str, str] = {}
        self.short = 0
        self.asked: list[str] = []

    def _rows(self, name: str) -> list[dict[str, Any]]:
        if name == HOLDINGS:
            return [
                {
                    "pdno": symbol,
                    "prdt_name": "fake",
                    "hldg_qty": f"{quantity:g}",
                    "pchs_avg_pric": "1000",
                    "prpr": f"{self.prices.get(symbol, 1000.0):g}",
                    "evlu_amt": f"{quantity * self.prices.get(symbol, 1000.0):g}",
                }
                for symbol, quantity in self.positions.items()
                if not (name in self.cut and symbol in self.hidden)
            ]
        if name not in self.cut and name not in self.slotless:
            return [order.row for order in self.orders.values()]
        return [
            {
                **order.row,
                "tot_ccld_qty": f"{self.partly[odno]:g}",
                "tot_ccld_amt": f"{self.partly[odno] * 1000:g}",
            }
            if odno in self.partly
            else order.row
            for odno, order in self.orders.items()
            if odno not in self.hidden
        ]

    def _totals(self) -> dict[str, str]:
        """잔고의 합계. 받은 쪽과 무관하게 모든 보유의 것이다."""
        value = sum(q * self.prices.get(s, 1000.0) for s, q in self.positions.items())
        return {
            "dnca_tot_amt": "10000000",
            "tot_evlu_amt": f"{10_000_000 + value:g}",
            "evlu_amt_smtl_amt": f"{value:g}",
        }

    def get(self, url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        """이력과 보유의 조회에 답한다. 첫 쪽에만 행이 있다."""
        if url.endswith("inquire-psbl-order"):
            return _Answer(self, ok(ord_psbl_cash="1", nrcvb_buy_amt="1"))
        if url.endswith("inquire-price"):
            return _Answer(self, ok(stck_prpr="1000"))
        name = _LISTS[url.rsplit("/", 1)[-1]]
        self.asked.append(name)
        self.queries += 1
        failure = self.failures.pop(0) if self.failures else None
        first = not (params["CTX_AREA_FK100"] or params["CTX_AREA_NK100"])
        paper = "V" if headers["tr_id"].startswith("V") else ""
        paged, mark = _paged(
            self.cut.get(name),
            first,
            self._rows(name),
            _FILLER[name],
            _FULL[name, paper] - self.short,
        )
        body = {"rt_cd": "0", **paged, "output2": [self._totals()]}
        if name in self.slotless and not paged.get("output1"):
            del body["output1"]
            body["msg_cd"] = self.slotless[name]

        def answer() -> Any:
            if failure is not None:
                return failure
            made = _Resp(200, json.dumps(body))
            made.headers = {} if mark is None else {"tr_cont": mark}
            return made

        return _Answer(self, answer)


def cut_hands(hands: Hands, *, is_paper: bool = False) -> CutExchange:
    """기동의 틀의 증권사를 ``CutExchange`` 로 바꾼다. 첫 ``boot`` 앞에 부른다."""
    exchange = CutExchange()
    hands.exchange = exchange
    hands.broker = adapter(exchange, is_paper=is_paper)  # type: ignore[arg-type]
    return exchange


def services(desk: Desk) -> main_module.Services:
    """체결의 폴러를 등록하는 데 필요한 서비스. 체결의 준비는 아직 서지 않았다."""
    made = main_module.Services()
    ready = desk.gateway._runtime_readiness
    assert ready is not None
    ready.mark_not_ready(ACCOUNT, ReadinessFlag.FILL_RECONCILE, "startup")
    made.runtime_readiness = ready
    made.order_tracker = desk.tracker
    made.fill_applier = desk.applier
    made.trade_service = desk.trades
    made.eventbus = desk.bus
    made.account_service = desk.accounts
    made.treasury_manager = AsyncMock()
    return made


async def register(desk: Desk, made: main_module.Services) -> bool:
    """실제 기동의 등록을 부르고 주기 폴은 바로 멈춘다. 등록의 답을 돌려준다."""
    try:
        return await main_module._register_fill_scheduler_for_account(
            made, desk.account
        )
    finally:
        for scheduler in made.fill_schedulers.values():
            await scheduler.stop()


NOTICE = "증권사의 목록 조회가 끝까지 오지 않음 — 직접 확인 필요"
RECOVERED = "증권사의 목록 조회 회복"


def bind(desk: Desk) -> None:
    """계좌 서비스가 하는 것처럼 어댑터에 계좌와 버스를 묶는다."""
    desk.broker.bind_account(ACCOUNT, desk.bus)


async def books(desk: Desk) -> dict[str, Any]:
    """주문, 포지션, 거래의 합계, 자금."""
    orders = await desk.db.fetch_all(
        "SELECT broker_order_id, status, recorded_filled_qty, avg_fill_price"
        " FROM order_tracker ORDER BY broker_order_id"
    )
    positions = await desk.db.fetch_all(
        "SELECT symbol, quantity, avg_entry_price FROM positions ORDER BY symbol"
    )
    traded = await desk.db.fetch_all(
        "SELECT order_id, SUM(quantity) AS quantity, SUM(quantity * price) AS amount"
        " FROM trades WHERE status = 'filled' GROUP BY order_id ORDER BY 2, 3"
    )
    budget = desk.treasury.get_budget(desk.bot.bot_id)
    assert budget is not None
    return {
        "orders": [dict(row) for row in orders],
        "positions": [dict(row) for row in positions],
        "traded": [(row["quantity"], row["amount"]) for row in traded],
        "money": [
            round(value, 4)
            for value in (
                budget.available,
                budget.reserved,
                budget.spent,
                budget.returned,
            )
        ],
        "reserved": sorted(desk.reserved().values()),
    }


async def sells(desk: Desk) -> bool:
    """봇이 낸 지정가 매도가 규칙과 자금과 게이트웨이를 지나 증권사에 닿는지."""
    before = len(desk.exchange.placed)
    await desk.give(signal("limit", side="sell", quantity=1.0))
    return len(desk.exchange.placed) > before


async def poll_through(desk: Desk) -> Exception | None:
    """폴을 한 번 돌리고 체결을 발행한다. 폴의 오류는 돌려준다."""
    caught: Exception | None = None
    try:
        await desk.poll()
    except (APIError, json.JSONDecodeError) as exc:
        caught = exc
        await desk.publisher.catch_up_once()
    return caught


__all__ = [
    "ACCOUNT",
    "CUTS",
    "EMPTY_FIRST",
    "FULL_PAGE",
    "HISTORY",
    "HOLDINGS",
    "KEY_NOT_TEXT",
    "LAST_PAGE",
    "LOT",
    "NEXT_KEY",
    "NEXT_KEY_NOT_TEXT",
    "NOTICE",
    "NO_KEYS",
    "NO_SLOT",
    "PAGES",
    "RECOVERED",
    "SHAPES",
    "UNKNOWN_CODE",
    "UNSAID",
    "CutExchange",
    "bind",
    "books",
    "cut_hands",
    "poll_through",
    "register",
    "sells",
    "services",
]
