"""해외 통장의 보유와 현금과 현재가를 답하는 가짜 증권사 (#3943).

증권사와 마스터 파일의 서버만 가짜이고 어댑터의 요청, 이어 받기, 해석은 실제다.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from tests.unit.kis_overseas_adapter_kit import (
    BALANCE_PATH,
    BUYABLE_PATH,
    LIVE,
    PAPER,
    PRICE_PATH,
    master_replies,
    overseas,
)
from tests.unit.kis_overseas_master import masters, row
from tests.unit.kis_overseas_replies import buyable_output, price_body
from tests.unit.kis_overseas_wire import Reply

FILES = masters(
    {
        "NAS": [row("NAS", "AAPL"), row("NAS", "TSLA"), row("NAS", "TWO/A")],
        "NYS": [row("NYS", "KO"), row("NYS", "BRK/B"), row("NYS", "TWO/A")],
        "AMS": [row("AMS", "SPY", kind="3")],
    }
)
"``TWO.A`` 는 두 거래소에 있어 겹친 종목이다."

Page = tuple[dict[str, Any], str | None]
Pages = Callable[[str, str], Page]
"거래소와 뒤의 연속 키를 받아 본문과 ``tr_cont`` 의 머리말을 낸다."


class Wallet:
    """통장 하나와 거기에 붙은 어댑터.

    실전의 ``NASD`` 는 미국 전체의 행을, 모의투자는 물은 거래소의 행만 답한다.
    ``pages`` 를 주면 보유의 답을 그것이 정한다. ``failures`` 는 몇 번째 요청(1부터)을
    그 답으로 바꾼다. ``asked`` 는 증권사의 API로 나간 요청의 끝 이름과 인자다.
    """

    def __init__(
        self,
        rows: Iterable[dict[str, Any]] = (),
        *,
        is_paper: bool = False,
        listed: bool = True,
        connected: bool = True,
    ) -> None:
        self.rows = list(rows)
        self.is_paper = is_paper
        self.output: Any = buyable_output(ovrs_ord_psbl_amt="1000.00")
        self.pages: Pages | None = None
        self.failures: dict[int, Reply] = {}
        self.asked: list[tuple[str, dict[str, str]]] = []
        host = PAPER if is_paper else LIVE
        files = master_replies(FILES)
        if not listed:
            files = {url: Reply(status=404) for url in files}
        self.adapter, self.wire = overseas(
            {
                **files,
                f"{host}{BALANCE_PATH}": self._answer("balance", self._holdings),
                f"{host}{PRICE_PATH}": self._answer("price", self._price),
                f"{host}{BUYABLE_PATH}": self._answer("buyable", self._buyable),
            },
            is_paper=is_paper,
            connected=connected,
            **{"retry.max_retries_query": 0},
        )
        self.adapter._rate_limit_wait = self._no_wait  # type: ignore[method-assign]

    async def _no_wait(self) -> None:
        return None

    def _answer(
        self, name: str, answer: Callable[[dict[str, str]], Reply]
    ) -> Callable[[dict[str, str]], Reply]:
        def reply(params: dict[str, str]) -> Reply:
            self.asked.append((name, dict(params)))
            return self.failures.get(len(self.asked)) or answer(params)

        return reply

    def _holdings(self, params: dict[str, str]) -> Reply:
        exchange = params["OVRS_EXCG_CD"]
        if self.pages is not None:
            body, mark = self.pages(exchange, params["CTX_AREA_NK200"])
        else:
            body, mark = {"output1": self.of(exchange)}, "D"
        return Reply.of({"rt_cd": "0", **body}, tr_cont=mark)

    def of(self, exchange: str) -> list[dict[str, Any]]:
        """그 거래소로 물었을 때의 행."""
        if not self.is_paper:
            return self.rows
        return [r for r in self.rows if r.get("ovrs_excg_cd") in (exchange, "")]

    def _price(self, params: dict[str, str]) -> Reply:
        return Reply.of(price_body(rsym="", last="250.0000"))

    def _buyable(self, params: dict[str, str]) -> Reply:
        return Reply.of({"rt_cd": "0", "output": self.output})

    def again(self) -> None:
        """다음 물음을 첫 요청부터 다시 센다."""
        self.asked.clear()


METHODS: dict[str, Callable[[Any], Any]] = {
    "balance": lambda a: a.get_account_balance(),
    "positions": lambda a: a.get_positions(),
    "account_positions": lambda a: a.get_account_positions(),
    "buyable": lambda a: a.get_buyable("AAPL"),
}
