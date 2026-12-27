"""끝까지 오지 않는 목록을 주는 가짜 증권사와, 기동의 따라잡기를 태우는 틀 (#3933).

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
    signal,
)
from tests.unit.test_kis_order_outcome_unknown import _Resp

NO_KEYS, LAST_PAGE, KEY_NOT_TEXT = "no_keys", "last_page", "key_not_text"
SHAPES = (NO_KEYS, LAST_PAGE, KEY_NOT_TEXT)
"끝까지 받지 못하는 세 꼴."

HISTORY, HOLDINGS = "history", "holdings"
_LISTS = {"inquire-daily-ccld": HISTORY, "inquire-balance": HOLDINGS}
_ENDINGS: dict[str, tuple[Any, Any]] = {
    NO_KEYS: ("", ""),
    LAST_PAGE: ("front", "back"),
    KEY_NOT_TEXT: (["front"], "back"),
}


class CutExchange(Exchange):
    """``cut`` 에 적은 목록을 그 꼴로 끝까지 주지 않는 증권사.

    ``hidden`` 의 주문은 받지 못한 쪽에 있다. ``failures`` 의 예외는 조회마다 하나씩
    먼저 난다. ``positions`` 는 종목마다의 보유 수량이다.
    """

    def __init__(self) -> None:
        super().__init__()
        self.cut: dict[str, str] = {}
        self.hidden: set[str] = set()
        self.failures: list[Exception] = []
        self.positions: dict[str, float] = {}
        self.asked: list[str] = []

    def _rows(self, name: str) -> list[dict[str, Any]]:
        if name == HOLDINGS:
            return [
                {
                    "pdno": symbol,
                    "prdt_name": "fake",
                    "hldg_qty": f"{quantity:g}",
                    "pchs_avg_pric": "1000",
                    "prpr": "1000",
                    "evlu_amt": f"{quantity * 1000:g}",
                }
                for symbol, quantity in self.positions.items()
                if not (name in self.cut and symbol in self.hidden)
            ]
        return [
            order.row
            for odno, order in self.orders.items()
            if not (name in self.cut and odno in self.hidden)
        ]

    def get(self, url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        """이력과 보유의 조회에 답한다. 첫 쪽에만 행이 있다."""
        name = _LISTS[url.rsplit("/", 1)[-1]]
        self.asked.append(name)
        self.queries += 1
        failure = self.failures.pop(0) if self.failures else None
        first = not (params["CTX_AREA_FK100"] or params["CTX_AREA_NK100"])
        body: dict[str, Any] = {
            "rt_cd": "0",
            "output1": self._rows(name) if first else [],
            "output2": [{"dnca_tot_amt": "10000000", "tot_evlu_amt": "10000000"}],
        }
        mark = "D"
        if shape := self.cut.get(name):
            mark = "F"
            body["ctx_area_fk100"], body["ctx_area_nk100"] = _ENDINGS[shape]

        def answer() -> Any:
            if failure is not None:
                return failure
            made = _Resp(200, json.dumps(body))
            made.headers = {"tr_cont": mark}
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
    "HISTORY",
    "HOLDINGS",
    "KEY_NOT_TEXT",
    "LAST_PAGE",
    "LOT",
    "NO_KEYS",
    "SHAPES",
    "CutExchange",
    "cut_hands",
    "poll_through",
    "register",
    "sells",
    "services",
]
