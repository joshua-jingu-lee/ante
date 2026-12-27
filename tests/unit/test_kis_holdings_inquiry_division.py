"""국내의 보유의 조회만 종목별(``INQR_DVSN`` ``02``)로 묻는다 (#3958).

세션과 시계만 가짜다. 다른 인자와 돌려주는 값의 기대는 고치기 전의 소스의 것을 글자로
적었다.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from typing import Any

from ante.broker.kis import KISDomesticAdapter
from tests.unit.kis_pagination_before import ACCOUNT_NO, FK, NK, Outcome, Wire, run_wire

HOLDINGS: dict[str, Callable[[Any], Any]] = {
    "get_positions": lambda adapter: adapter.get_positions(),
    "get_account_positions": lambda adapter: adapter.get_account_positions(),
}
PAGES = (1, 2, 3)


def _params(division: str, front: str = "", back: str = "") -> list[tuple[str, str]]:
    """잔고 조회의 인자. 조회구분과 연속 키 말고는 고치기 전의 글자다."""
    return [
        ("CANO", ACCOUNT_NO[:8]),
        ("ACNT_PRDT_CD", ACCOUNT_NO[8:10]),
        ("AFHR_FLPR_YN", "N"),
        ("OFL_YN", ""),
        ("INQR_DVSN", division),
        ("UNPR_DVSN", "01"),
        ("FUND_STTL_ICLD_YN", "N"),
        ("FNCG_AMT_AUTO_RDPT_YN", "N"),
        ("PRCS_DVSN", "00"),
        ("CTX_AREA_FK100", front),
        ("CTX_AREA_NK100", back),
    ]


def _row(symbol: str, quantity: str) -> dict[str, str]:
    return {
        "pdno": symbol,
        "prdt_name": f"가짜{symbol}",
        "hldg_qty": quantity,
        "pchs_avg_pric": "48000.5000",
        "prpr": "49000",
        "evlu_amt": "490000",
        "evlu_pfls_amt": "9995",
        "evlu_erng_rt": "2.08",
    }


def _holdings_page(number: int, pages: int) -> Wire:
    """쪽마다 가진 종목 하나와 당일에 모두 판 종목(수량 0) 하나."""
    return Wire(
        {
            "rt_cd": "0",
            "output1": [_row(f"{number:06d}", "10"), _row(f"9{number:05d}", "0")],
            FK: f"F-{number} ",
            NK: f"N-{number} ",
        },
        "F" if number < pages else "D",
    )


async def _ask(method: str, is_paper: bool, pages: int) -> Outcome:
    return await run_wire(
        KISDomesticAdapter,
        lambda number: _holdings_page(number, pages),
        HOLDINGS[method],
        is_paper=is_paper,
    )


async def test_every_page_of_the_holdings_is_asked_by_symbol() -> None:
    """실전과 모의투자, 두 메서드, 한 쪽과 여러 쪽의 모든 요청이 ``02``다."""
    different: list[Any] = []
    for method, is_paper, pages in itertools.product(HOLDINGS, (True, False), PAGES):
        outcome = await _ask(method, is_paper, pages)
        assert outcome.error is None
        sent = [params for _, _, params in outcome.calls]
        expected = [
            _params("02"),
            *[_params("02", f"F-{n}", f"N-{n}") for n in range(1, pages)],
        ]
        if sent != expected:
            different.append((method, is_paper, pages, sent))
    assert different == []


async def test_the_sums_of_the_balance_are_asked_as_before() -> None:
    """잔고의 합계의 요청은 하나이고 조회구분은 ``01`` 그대로다."""
    body = {"rt_cd": "0", "output1": [], "output2": [{"dnca_tot_amt": "1000000"}]}
    for is_paper in (True, False):
        outcome = await run_wire(
            KISDomesticAdapter,
            lambda number: Wire(body),
            lambda adapter: adapter.get_account_balance(),
            is_paper=is_paper,
        )
        assert outcome.error is None
        assert outcome.value["cash"] == 1_000_000.0
        assert [params for _, _, params in outcome.calls] == [_params("01")]


async def test_the_same_response_gives_the_same_holdings_as_before() -> None:
    """같은 응답이면 두 메서드의 값이 고치기 전과 글자까지 같다."""
    before = {
        "get_positions": (
            "{{'symbol': '{symbol}', 'name': '가짜{symbol}', 'quantity': 10.0, "
            "'avg_price': 48000.5, 'current_price': 49000.0, "
            "'eval_amount': 490000.0, 'profit_loss': 9995.0, "
            "'profit_loss_rate': 2.08}}"
        ),
        "get_account_positions": (
            "{{'symbol': '{symbol}', 'quantity': 10.0, 'avg_price': 48000.5}}"
        ),
    }
    for method, is_paper, pages in itertools.product(HOLDINGS, (True, False), PAGES):
        outcome = await _ask(method, is_paper, pages)
        rows = [before[method].format(symbol=f"{n:06d}") for n in range(1, pages + 1)]
        assert repr(outcome.value) == f"[{', '.join(rows)}]"
