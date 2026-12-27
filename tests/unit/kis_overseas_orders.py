"""해외의 체결 내역과 미체결을 답하는 가짜 증권사 (#3942).

증권사만 가짜이고 어댑터의 요청, 이어 받기, 해석, 접기, 셈은 실제다.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ante.eventbus import EventBus
from ante.eventbus.events import NotificationEvent
from tests.unit.kis_overseas_adapter_kit import (
    FILLS_PATH,
    LIVE,
    OPEN_ORDERS_PATH,
    PAPER,
    overseas,
)
from tests.unit.kis_overseas_replies import blank_order_row, open_order_row
from tests.unit.kis_overseas_wire import Reply

ACCT = "acct1"
TODAY = "20261228"
"가짜 시계(한국 시각 12월 29일 10시)의 뉴욕의 날짜."

Page = tuple[dict[str, Any], str | None]
"본문과 ``tr_cont`` 의 머리말(``None`` 이면 머리말이 없다)."


def fill_row(
    odno: str = "0000000001",
    quantity: float = 10,
    filled: float = 0,
    remaining: float | None = None,
    **cells: Any,
) -> dict[str, Any]:
    """체결 내역의 행 하나. 매수이고 체결가는 100, 주문가는 101이다."""
    left = quantity - filled if remaining is None else remaining
    row = open_order_row(
        odno=odno,
        ord_dt=TODAY,
        pdno="AAPL",
        ovrs_excg_cd="NASD",
        ft_ord_qty=f"{quantity:g}",
        ft_ccld_qty=f"{filled:g}",
        nccs_qty=f"{left:g}",
        ft_ccld_amt3=f"{filled * 100:.5f}",
        ft_ccld_unpr3=f"{100 if filled else 0:.8f}",
        ft_ord_unpr3="101.00000000",
        rvse_cncl_dvsn="00",
    )
    del row["rvse_cncl_dvsn_cd"]
    return {**row, **cells}


def pages_of(*lots: list[Any], end: str | None = "D") -> list[Page]:
    """행의 묶음마다 한 쪽. 앞의 쪽은 다음 키를 싣고 끝 쪽의 머리말은 ``end`` 다."""
    last = len(lots) - 1
    return [
        ({"output": lot}, end)
        if at == last
        else ({"output": lot, "ctx_area_nk200": f"K{at + 1}"}, "F")
        for at, lot in enumerate(lots)
    ]


NO_KEYS, KEY_NOT_TEXT = "no_keys", "key_not_text"
EMPTY_FIRST, NEXT_KEY, FULL_PAGE = "empty_first", "next_key", "full_page"
NO_SLOT, NULL_SLOT = "no_slot", "null_slot"
CUTS = (NO_KEYS, KEY_NOT_TEXT, EMPTY_FIRST, NEXT_KEY, FULL_PAGE, NO_SLOT, NULL_SLOT)
"끝까지 받지 못한 목록이 되는 꼴. 앞의 둘은 응답이 다음이 있다고 밝혔다."


def cut(shape: str, limit: int, *lots: list[Any]) -> list[Page]:
    """행을 모두 준 뒤에 ``shape`` 로 끝까지 주지 않은 목록."""
    *front, last = lots
    keyed = f"K{len(lots)}"
    if shape == EMPTY_FIRST:
        return pages_of([], *lots)
    pages = pages_of(*lots)[:-1]
    match shape:
        case "no_keys":
            return [*pages, ({"output": last}, "F")]
        case "key_not_text":
            return [*pages, ({"output": last, "ctx_area_fk200": ["x"]}, "F")]
        case "next_key":
            return [*pages, ({"output": last, "ctx_area_nk200": keyed}, None)]
        case "full_page":
            more = [blank_order_row()] * (limit - len(last))
            return [*pages, ({"output": [*last, *more]}, None)]
    slot = {} if shape == NO_SLOT else {"output": None}
    again = pages_of(*lots, [])[:-1]
    return [*again, ({**slot, "msg_cd": "KIOK0510"}, "D")]


class Orders:
    """통장 하나의 주문의 목록과 거기에 붙은 어댑터와, 그것이 낸 알림.

    ``pages`` 는 두 조회가 함께 답하는 쪽들이다. 다음 쪽은 뒤의 연속 키로 찾는다.
    ``book`` 을 두면 그 행 가운데 물은 기간의 날짜의 것만 온전하게 답한다.
    ``failure`` 를 두면 요청이 그 답으로 끝난다. ``asked`` 는 나간 요청의 끝 이름과
    인자이고 ``headers`` 는 그 머리말이다.
    """

    def __init__(
        self, pages: list[Page] | None = None, *, is_paper: bool = False, **config: Any
    ) -> None:
        self.pages = pages_of([]) if pages is None else pages
        self.book: list[dict[str, Any]] | None = None
        self.failure: Reply | None = None
        self.asked: list[tuple[str, dict[str, str]]] = []
        self.is_paper = is_paper
        host = PAPER if is_paper else LIVE
        self.adapter, self.wire = overseas(
            {
                f"{host}{path}": self._answer(path.rsplit("/", 1)[-1])
                for path in (FILLS_PATH, OPEN_ORDERS_PATH)
            },
            is_paper=is_paper,
            **{"retry.max_retries_query": 0, **config},
        )
        self.adapter._rate_limit_wait = self._no_wait  # type: ignore[method-assign]
        self.bus = EventBus()
        self.alerts: list[NotificationEvent] = []
        self.bus.subscribe(NotificationEvent, self.alerts.append)
        self.adapter.bind_account(ACCT, self.bus)

    async def _no_wait(self) -> None:
        return None

    def _answer(self, name: str) -> Callable[[dict[str, str]], Reply]:
        def reply(params: dict[str, str]) -> Reply:
            self.asked.append((name, dict(params)))
            if self.failure is not None:
                return self.failure
            if self.book is not None:
                start, end = params["ORD_STRT_DT"], params["ORD_END_DT"]
                rows = [row for row in self.book if start <= row["ord_dt"] <= end]
                return Reply.of({"rt_cd": "0", "output": rows}, tr_cont="D")
            cursor = params["CTX_AREA_NK200"]
            body, mark = self.pages[int(cursor[1:]) if cursor else 0]
            return Reply.of({"rt_cd": "0", **body}, tr_cont=mark)

        return reply

    @property
    def headers(self) -> list[dict[str, str]]:
        return [options["headers"] for _, _, options in self.wire.calls]


__all__ = [
    "ACCT",
    "CUTS",
    "EMPTY_FIRST",
    "FULL_PAGE",
    "KEY_NOT_TEXT",
    "NEXT_KEY",
    "NO_KEYS",
    "NO_SLOT",
    "NULL_SLOT",
    "TODAY",
    "Orders",
    "Page",
    "blank_order_row",
    "cut",
    "fill_row",
    "pages_of",
]
