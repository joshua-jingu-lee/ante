"""해외 어댑터의 달러의 잔고와 보유와 매수 가능 금액 (#3943, 스펙 broker-adapter/09).

증권사와 마스터 파일의 서버만 가짜다(``kis_overseas_wallet``). 기대는 글자로 적고, 큰
표는 한 테스트 안에서 돈다. 실제 자금과 대사에 태운 것은
``test_kis_overseas_balance_consumers`` 에 있다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import Any

import pytest

from ante.broker import kis_overseas
from ante.broker.exceptions import APIError, BrokerError, IncompleteListError
from ante.broker.kis_overseas_listing import US_EXCHANGES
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
from tests.unit.kis_overseas_replies import (
    buyable_output,
    empty_row,
    holding_row,
    records,
)
from tests.unit.kis_overseas_wallet import METHODS, Wallet
from tests.unit.kis_overseas_wire import Reply
from tests.unit.kis_query_matrix import ABSENT, VALUES

MALFORMED = "malformed"
REFUSED = "broker error"
UNFINISHED = "unfinished"
LISTS = ("balance", "positions", "account_positions")
ENVIRONMENTS = (False, True)
LOGGER = kis_overseas.logger.name
CODES = {"NASD", "NYSE", "AMEX"}


async def told(wallet: Wallet, name: str) -> Any:
    """값이거나 오류의 종류."""
    try:
        return await METHODS[name](wallet.adapter)
    except json.JSONDecodeError as exc:
        assert exc.msg == "응답의 출력을 해석하지 못했다"
        return MALFORMED
    except IncompleteListError:
        return UNFINISHED
    except BrokerError:
        return REFUSED


def changed(cells: dict[str, Any], name: str, value: Any) -> dict[str, Any]:
    """칸 하나를 바꾸거나 뺀 것."""
    made = {**cells, name: value}
    if value is ABSENT:
        del made[name]
    return made


# ── 요청 ────────────────────────────────────────────────────────────────────

ACCOUNT = {"CANO": "12345678", "ACNT_PRDT_CD": "01"}


def _balance(exchange: str, fk: str = "", nk: str = "") -> dict[str, str]:
    keys = {"CTX_AREA_FK200": fk, "CTX_AREA_NK200": nk}
    return {**ACCOUNT, "OVRS_EXCG_CD": exchange, "TR_CRCY_CD": "USD", **keys}


_AAPL_PRICE = {"AUTH": "", "EXCD": "NAS", "SYMB": "AAPL"}
_AAPL_BUYABLE = {
    **ACCOUNT,
    "OVRS_EXCG_CD": "NASD",
    "OVRS_ORD_UNPR": "250",
    "ITEM_CD": "AAPL",
}


async def test_every_request_is_the_written_one() -> None:
    """두 환경의 네 메서드가 보내는 주소, 거래 코드, 머리말, 인자, 차례."""
    for is_paper in ENVIRONMENTS:
        host, letter = (PAPER, "V") if is_paper else (LIVE, "T")
        exchanges = ("NASD", "NYSE", "AMEX") if is_paper else ("NASD",)
        held = [
            (f"{host}{BALANCE_PATH}", f"{letter}TTS3012R", _balance(exchange))
            for exchange in exchanges
        ]
        asked = [
            (f"{host}{PRICE_PATH}", "HHDFS00000300", _AAPL_PRICE),
            (f"{host}{BUYABLE_PATH}", f"{letter}TTS3007R", _AAPL_BUYABLE),
        ]
        expected = {
            "balance": [*held, *asked],
            "positions": held,
            "account_positions": held,
            "buyable": asked,
        }
        for name in METHODS:
            wallet = Wallet(is_paper=is_paper)
            await METHODS[name](wallet.adapter)
            sent = [call for call in wallet.wire.calls if "koreainvestment" in call[1]]
            assert [
                (url, options["headers"]["tr_id"], options["params"])
                for _, url, options in sent
            ] == expected[name], (is_paper, name)
            assert {method for method, _, _ in sent} == {"GET"}
            assert not any("tr_cont" in options["headers"] for _, _, options in sent)


async def test_the_second_page_carries_the_keys_and_the_header() -> None:
    first = {
        "output1": [holding_row("AAPL")],
        "ctx_area_fk200": "FRONT ",
        "ctx_area_nk200": "BACK ",
    }

    def pages(exchange: str, key: str) -> tuple[dict[str, Any], str]:
        return ({"output1": [holding_row("TSLA")]}, "E") if key else (first, "M")

    wallet = Wallet()
    wallet.pages = pages
    assert [p["symbol"] for p in await wallet.adapter.get_positions()] == [
        "AAPL",
        "TSLA",
    ]
    assert wallet.asked == [
        ("balance", _balance("NASD")),
        ("balance", _balance("NASD", "FRONT", "BACK")),
    ]
    sent = [c for c in wallet.wire.calls if "inquire-balance" in c[1]]
    assert [c[2]["headers"].get("tr_cont") for c in sent] == [None, "N"]


# ── 고정 자료 ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", records("balance"))
async def test_recorded_holdings_are_read(name: str) -> None:
    """명세의 예시(와, 생기면 실제 응답)의 보유의 행을 그대로 읽는다."""
    body = records("balance")[name]["response"]["body"]
    held = [r for r in body["output1"] if float(r["ovrs_cblc_qty"])]
    quote = {item.order_code: item.quote_code for item in US_EXCHANGES}
    rows: dict[str, list[list[str]]] = {}
    for r in held:
        code = quote[r["ovrs_excg_cd"]]
        rows.setdefault(code, []).append(row(code, r["ovrs_pdno"]))
    adapter, _ = overseas(
        {
            **master_replies(masters(rows)),
            f"{LIVE}{BALANCE_PATH}": Reply.of(body, tr_cont="D"),
        }
    )
    found = await adapter.get_positions()
    assert [p["symbol"] for p in found] == [
        r["ovrs_pdno"].replace("/", ".") for r in held
    ]
    assert found


async def test_the_spec_example_of_the_holdings() -> None:
    wallet = Wallet([holding_row(), empty_row()])
    assert await wallet.adapter.get_positions() == [
        {
            "symbol": "TSLA",
            "name": "테슬라",
            "quantity": 744.0,
            "avg_price": 5832.2148,
            "current_price": 1064.4,
            "eval_amount": 791913.6,
            "profit_loss": -3547254.185235,
            "profit_loss_rate": -81.75,
        }
    ]
    assert await wallet.adapter.get_account_positions() == [
        {"symbol": "TSLA", "quantity": 744.0, "avg_price": 5832.2148}
    ]
    assert await wallet.adapter.get_account_balance() == {
        "cash": 1000.0,
        "cash_d2": 1000.0,
        "total_assets": 792913.6,
        "purchase_amount": 4339167.78523,
        "eval_amount": 791913.6,
        "total_profit_loss": -3547254.185235,
        "currency": "USD",
    }


async def test_the_recorded_cash_is_read() -> None:
    for record in records("buyable").values():
        wallet = Wallet()
        wallet.output = record["response"]["body"]["output"]
        assert await wallet.adapter.get_buyable("AAPL") == {
            "order_buyable_amount": 9921.35,
            "max_buyable_amount": 9921.35,
            "order_cash": 9921.35,
            "order_buyable_qty": 9.0,
            "max_buyable_qty": 9.0,
        }


# ── 현금 ────────────────────────────────────────────────────────────────────

FINITE = {
    "int_str": 12345.0,
    "dec_str": 1234.5,
    "neg_str": -12.5,
    "zero_str": 0.0,
    "spaced_str": 12.0,
    "exp_str": 1000.0,
    "underscore_str": 1000.0,
    "fullwidth_str": 12.0,
    "json_int": 12345.0,
    "json_float": 1234.5,
    "json_zero": 0.0,
}
"유한한 수로 읽히는 열한 가지. 나머지 열넷은 해석 오류다."


async def test_only_finite_cash_is_a_value() -> None:
    """금액과 수량의 칸마다 25가지. 읽지 못하면 잔고도 매수 가능 금액도 없다."""
    assert len(VALUES) == 25
    for kind, value in VALUES:
        for field in ("ovrs_ord_psbl_amt", "max_ord_psbl_qty"):
            wallet = Wallet()
            wallet.output = changed(buyable_output(), field, value)
            balance = await told(wallet, "balance")
            buyable = await told(wallet, "buyable")
            if kind not in FINITE:
                assert (balance, buyable) == (MALFORMED, MALFORMED), (field, kind)
                continue
            amount = FINITE[kind] if field == "ovrs_ord_psbl_amt" else 9921.35
            quantity = FINITE[kind] if field == "max_ord_psbl_qty" else 9.0
            assert balance["cash"] == balance["cash_d2"] == amount
            assert balance["total_assets"] == amount
            assert [*buyable.values()] == [amount] * 3 + [quantity] * 2


async def test_only_dollars_are_cash() -> None:
    for currency in ("KRW", "HKD", "usd", " USD", "USD ", "", ABSENT, None, 840, True):
        wallet = Wallet()
        wallet.output = changed(buyable_output(), "tr_crcy_cd", currency)
        for name in ("balance", "buyable"):
            assert await told(wallet, name) == MALFORMED, currency
    for output in (ABSENT, None, [], [buyable_output()], "text", 0, True, {}):
        wallet = Wallet()
        reply = Reply.of(changed({"rt_cd": "0"}, "output", output))
        wallet.failures = {2: reply}
        assert await told(wallet, "buyable") == MALFORMED, output


UNREAD = (
    "frcr_ord_psbl_amt1",
    "ovrs_max_ord_psbl_qty",
    "echm_af_ord_psbl_amt",
    "echm_af_ord_psbl_qty",
    "exrt",
    "ord_psbl_frcr_amt",
    "sll_ruse_psbl_amt",
    "ord_psbl_qty",
)
"통합, 환전 뒤, 환율, 뜻의 설명이 없는 칸."


async def test_the_unread_fields_change_nothing() -> None:
    expected = [await told(Wallet([holding_row()]), name) for name in METHODS]
    assert not any(isinstance(answer, str) for answer in expected)
    for field in UNREAD:
        for value in (ABSENT, "99999999", "글", None):
            wallet = Wallet([holding_row()])
            wallet.output = changed(wallet.output, field, value)
            assert [await told(wallet, name) for name in METHODS] == expected
    for output2 in (ABSENT, {"tot_evlu_pfls_amt": "1"}, None, "글"):
        body = changed({"output1": [holding_row()]}, "output2", output2)
        wallet = Wallet()
        wallet.pages = lambda exchange, key, body=body: (body, "D")
        assert [await told(wallet, name) for name in METHODS] == expected


# ── 보유의 행 ───────────────────────────────────────────────────────────────

OWN = {
    "pchs_avg_pric": "avg_price",
    "now_pric2": "current_price",
    "ovrs_stck_evlu_amt": "eval_amount",
    "frcr_evlu_pfls_amt": "profit_loss",
    "evlu_pfls_rt": "profit_loss_rate",
}
SIGNED = {"frcr_evlu_pfls_amt", "evlu_pfls_rt"}
EXACT = {"tr_crcy_cd", "ovrs_excg_cd", "loan_type_cd"}
DATES = {"loan_dt", "expd_dt"}
READ = {
    "ovrs_cblc_qty",
    "frcr_pchs_amt1",
    "ovrs_pdno",
    "ovrs_item_name",
    *OWN,
    *EXACT,
    *DATES,
}
SHAPED = {"int_str": "12345", "zero_str": "0"}
"종목의 표기의 꼴에 맞는 둘. 목록에 없으므로 경고와 함께 낸다."


def _expected(field: str, kind: str, value: Any) -> Any:
    """그 칸이 그 값일 때 달라지는 칸, 또는 오류의 종류."""
    if field == "ovrs_item_name":
        return {"name": value if isinstance(value, str) else ""}
    if field in EXACT:
        return MALFORMED
    if field in DATES:
        return {} if isinstance(value, str) else MALFORMED
    if field == "ovrs_pdno":
        if kind in SHAPED:
            return {"symbol": SHAPED[kind]}
        return REFUSED if isinstance(value, str) else MALFORMED
    number = FINITE.get(kind)
    if number is None or (number < 0 and field not in SIGNED):
        return MALFORMED
    if field == "ovrs_cblc_qty":
        return {"quantity": number} if number else None
    return {OWN[field]: number} if field in OWN else {}


async def test_every_field_of_a_holding() -> None:
    """읽는 칸 열넷의 25가지. 수량이 0이면 다른 칸이 무엇이든 뺀다."""
    assert len(READ) == 14
    [whole] = await Wallet([holding_row()]).adapter.get_positions()
    seen = dict.fromkeys((MALFORMED, REFUSED, "value"), 0)
    for field in sorted(READ):
        for kind, value in VALUES:
            cells = changed(holding_row(), field, value)
            expected = _expected(field, kind, value)
            if expected is None:
                expected = []
            elif isinstance(expected, dict):
                expected = [{**whole, **expected}]
            found = await told(Wallet([cells]), "positions")
            assert found == expected, (field, kind)
            assert await told(Wallet([cells]), "account_positions") == (
                expected
                if isinstance(expected, str)
                else [
                    {key: p[key] for key in ("symbol", "quantity", "avg_price")}
                    for p in expected
                ]
            )
            seen["value" if isinstance(found, list) else found] += 1
            if field != "ovrs_cblc_qty":
                empty = changed(empty_row(), field, value)
                assert await told(Wallet([empty]), "positions") == []
    assert all(seen.values())


async def test_a_row_that_is_not_an_object_is_malformed() -> None:
    for broken in ("text", 7, None, [], [holding_row()], True):
        wallet = Wallet()
        wallet.pages = lambda exchange, key, row=broken: (
            {"output1": [holding_row(), row]},
            "D",
        )
        for name in LISTS:
            assert await told(wallet, name) == MALFORMED, broken


HELD_LOANS = "00 01 03 05 06 10 11 12 13 14 15 16 31 41 42 43 44 82 91 92 93".split()
"명세의 코드표에서 대주 둘(07, 09)과 뜻을 확인하지 못한 둘(81, 94)을 뺀 것."


async def test_short_positions_and_unknown_loans_are_not_holdings() -> None:
    kept = []
    for number in range(100):
        code = f"{number:02d}"
        found = await told(Wallet([holding_row(loan_type_cd=code)]), "positions")
        if found == MALFORMED:
            continue
        kept.append(code)
        assert [p["quantity"] for p in found] == [744.0]
    assert kept == HELD_LOANS
    for code in ("07", "09", "81", "94", "08", ""):
        assert await told(Wallet([empty_row(loan_type_cd=code)]), "positions") == []
        other = holding_row(loan_type_cd=code)
        for rows in ([other], [holding_row(), other], [other, holding_row()]):
            for name in LISTS:
                assert await told(Wallet(rows), name) == MALFORMED, (code, name)


# ── 합치기 ──────────────────────────────────────────────────────────────────


def lot(quantity: str, average: str, now: str = "10", **cells: Any) -> dict[str, Any]:
    """``KO`` 의 행. 금액은 수량과 단가에서 셈한다."""
    bought = float(quantity) * float(average)
    worth = float(quantity) * float(now)
    given = {
        "ovrs_excg_cd": "NYSE",
        "ovrs_cblc_qty": quantity,
        "pchs_avg_pric": average,
        "now_pric2": now,
        "frcr_pchs_amt1": f"{bought}",
        "ovrs_stck_evlu_amt": f"{worth}",
        "frcr_evlu_pfls_amt": f"{worth - bought}",
        "evlu_pfls_rt": "77",
        "loan_type_cd": "10",
    }
    return holding_row("KO", **{**given, **cells})


LOANED = {"loan_type_cd": "15"}
DATED = {**LOANED, "loan_dt": "20260102"}
DUE = {**DATED, "expd_dt": "20270102"}
MERGED: dict[str, tuple[list[dict[str, Any]], Any]] = {
    "one": ([lot("4", "8")], (4.0, 8.0, 10.0, 40.0, 8.0, 77.0)),
    "two": (
        [lot("4", "8"), lot("12", "4", **LOANED)],
        (16.0, 5.0, 10.0, 160.0, 80.0, 100.0),
    ),
    "three": (
        [lot("4", "8"), lot("12", "4", **LOANED), lot("4", "15", "12", **DATED)],
        (20.0, 7.0, 12.0, 208.0, 68.0, 68.0 / 140.0 * 100.0),
    ),
    "four": (
        [
            lot("1", "1"),
            lot("1", "2", **LOANED),
            lot("1", "3", **DATED),
            lot("1", "2", "9", **DUE),
        ],
        (4.0, 2.0, 9.0, 39.0, 31.0, 31.0 / 8.0 * 100.0),
    ),
    "fractions": (
        [lot("0.5", "8"), lot("0.25", "2", **LOANED)],
        (0.75, 6.0, 10.0, 7.5, 3.0, 3.0 / 4.5 * 100.0),
    ),
    "free shares": (
        [lot("4", "0"), lot("4", "0", **LOANED)],
        (8.0, 0.0, 10.0, 80.0, 80.0, 0.0),
    ),
    "with an empty row": (
        [lot("4", "8"), empty_row()],
        (4.0, 8.0, 10.0, 40.0, 8.0, 77),
    ),
    "the same row twice": ([lot("4", "8"), lot("4", "8")], MALFORMED),
    "the same lot with other numbers": ([lot("4", "8"), lot("5", "9")], MALFORMED),
    "the same among three": (
        [lot("4", "8"), lot("1", "1", **LOANED), lot("4", "8")],
        MALFORMED,
    ),
    "another exchange": (
        [lot("4", "8"), lot("4", "8", ovrs_excg_cd="NASD", **LOANED)],
        MALFORMED,
    ),
    "more than a number holds": (
        [lot("1e308", "0"), lot("1e308", "0", **LOANED)],
        MALFORMED,
    ),
}


async def test_the_rows_of_one_symbol_become_one() -> None:
    """합친 값, 쪽이 갈린 것과 갈리지 않은 것, 잔고의 합계."""
    for name, (rows, expected) in MERGED.items():
        for split in range(1, len(rows) + 1):
            wallet = Wallet()

            def pages(
                exchange: str, key: str, rows: Any = rows, split: int = split
            ) -> tuple[dict[str, Any], str]:
                if key or split == len(rows):
                    return {"output1": rows[split:] if key else rows}, "D"
                return {"output1": rows[:split], "ctx_area_nk200": "2"}, "F"

            wallet.pages = pages
            found = await told(wallet, "positions")
            if isinstance(expected, str):
                assert found == expected, (name, split)
                assert await told(wallet, "account_positions") == expected
                assert await told(wallet, "balance") == expected
                continue
            [position] = found
            assert [position[key] for key in ("symbol", "name")] == ["KO", "테슬라"]
            assert tuple(position.values())[2:] == pytest.approx(expected), name
            balance = await told(wallet, "balance")
            assert balance["eval_amount"] == position["eval_amount"]
            assert balance["total_profit_loss"] == position["profit_loss"]
            assert balance["total_assets"] == 1000.0 + position["eval_amount"]


BLANKS = (" {}", "{} ", "  {}  ", "{}\t", "\n{}")
SAME_ROW = {
    "ovrs_pdno": REFUSED,
    "ovrs_excg_cd": MALFORMED,
    "loan_type_cd": MALFORMED,
    "loan_dt": MALFORMED,
    "expd_dt": MALFORMED,
}
"""같은 행인지 가르는 다섯 칸과, 그 칸에 공백이 붙은 같은 행이 왔을 때의 끝.

앞의 셋은 공백이 붙은 글 자체가 값이 아니다. 두 날짜는 공백을 걷고 견준다."""


async def test_a_blank_does_not_make_the_same_row_another() -> None:
    dates = {"loan_dt": "20260102", "expd_dt": "20270102"}
    for given in (dates, {"loan_dt": "", "expd_dt": ""}):
        row = lot("16", "8", **{**LOANED, **given})
        for field, expected in SAME_ROW.items():
            for blank in BLANKS:
                again = {**row, field: blank.format(row[field])}
                for rows in ([row, again], [again, row]):
                    for name in LISTS:
                        found = await told(Wallet(rows), name)
                        assert found == expected, (field, blank, name)
        for field in dates:
            [one] = await told(Wallet([{**row, field: f" {row[field]} "}]), "positions")
            assert one["quantity"] == 16.0
    other = lot("16", "8", **{**LOANED, **dates, "expd_dt": " 20270103"})
    [both] = await told(
        Wallet([lot("16", "8", **{**LOANED, **dates}), other]), "positions"
    )
    assert both["quantity"] == 32.0


async def test_a_number_too_small_to_hold_is_read_as_zero() -> None:
    """한계: 지수 표기의 아주 작은 수는 0이다. 수량이면 그 보유가 빠진다."""
    wallet = Wallet([holding_row("AAPL"), lot("1e-400", "8")])
    wallet.output = buyable_output(ovrs_ord_psbl_amt="1e-400")
    assert [p["symbol"] for p in await told(wallet, "positions")] == ["AAPL"]
    assert (await told(wallet, "balance"))["cash_d2"] == 0.0


async def test_totals_that_no_number_holds_are_malformed() -> None:
    huge = {"ovrs_stck_evlu_amt": "1e308", "frcr_evlu_pfls_amt": "1e308"}
    two = [holding_row("AAPL", **huge), holding_row("TSLA", **huge)]
    assert await told(Wallet(two), "balance") == MALFORMED
    one = Wallet([holding_row("AAPL", **huge)])
    one.output = buyable_output(ovrs_ord_psbl_amt="1.7e308")
    assert await told(one, "balance") == MALFORMED


# ── 종목 ────────────────────────────────────────────────────────────────────

SYMBOLS: dict[str, tuple[str, bool] | str] = {
    "TSLA": ("TSLA", False),
    "BRK/B": ("BRK.B", False),
    "TWO/A": ("TWO.A", True),
    "GONE": ("GONE", True),
    "GONE/W": ("GONE.W", True),
    "BRKB": REFUSED,
    "TS/LA": REFUSED,
    "TWOA": REFUSED,
    "BRK.B": REFUSED,
    "tsla": REFUSED,
    " TSLA": REFUSED,
    "TSLA ": REFUSED,
    "TS LA": REFUSED,
    "BRK//B": REFUSED,
    "/B": REFUSED,
    "": REFUSED,
}
"응답의 원문마다 Ante의 표기와 경고가 있는지, 또는 오류."


async def test_the_symbol_of_a_holding_is_checked_against_the_listing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    for original, expected in SYMBOLS.items():
        wallet = Wallet([holding_row(original, ovrs_excg_cd="NYSE")])
        caplog.clear()
        with caplog.at_level(logging.WARNING, LOGGER):
            found = await told(wallet, "positions")
        warned = [r for r in caplog.records if r.name == LOGGER]
        if isinstance(expected, str):
            assert found == expected, original
            assert warned == []
            assert await told(wallet, "balance") == expected
            continue
        assert [p["symbol"] for p in found] == [expected[0]], original
        assert len(warned) == expected[1], original
        if expected[1]:
            assert expected[0] in warned[0].getMessage()
            asked = len(wallet.asked)
            with pytest.raises(BrokerError):
                await wallet.adapter.get_current_price(expected[0])
            assert len(wallet.asked) == asked


async def test_the_warning_comes_when_the_symbols_change(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """같은 집합이면 한 번이고, 온전하지 않은 목록은 집합을 바꾸지 않는다."""
    gone, other = holding_row("GONE"), holding_row("LOST")
    wallet = Wallet()
    steps = [
        ([gone], 1),
        ([gone], 0),
        ([gone, other], 1),
        ([other, gone], 0),
        ([other], 1),
        ([], 0),
        ([other], 1),
    ]
    for at, (rows, expected) in enumerate(steps):
        wallet.rows = rows
        for name, count in (("positions", expected), ("balance", 0)):
            caplog.clear()
            await METHODS[name](wallet.adapter)
            warned = [r for r in caplog.records if r.name == LOGGER]
            assert len(warned) == count, (at, name)
    wallet.pages = lambda exchange, key: ({"output1": [gone]}, None if key else "F")
    caplog.clear()
    assert await told(wallet, "positions") == UNFINISHED
    wallet.pages = None
    await wallet.adapter.get_positions()
    assert [r for r in caplog.records if r.name == LOGGER] == []


async def test_an_unlisted_holding_never_asks_for_the_listing_again(
    manual_clock: Any,
) -> None:
    """상장폐지된 보유가 있어도 하루 안에는 마스터 파일을 다시 받지 않는다."""
    wallet = Wallet([holding_row("GONE")])
    wallet.adapter.token_expires_at = wallet.adapter.token_expires_at.replace(year=2100)
    for _ in range(5):
        await wallet.adapter.get_positions()
        manual_clock.advance(60 * 60)
    downloads = [c for c in wallet.wire.calls if "koreainvestment" not in c[1]]
    assert len(downloads) == 3


async def test_when_the_listing_is_needed() -> None:
    """목록을 받지 못했을 때: 보유가 없는 보유의 조회만 답한다."""
    for is_paper in ENVIRONMENTS:
        for rows in ([], [empty_row()], [holding_row()]):
            for name in METHODS:
                wallet = Wallet(rows, is_paper=is_paper, listed=False)
                expected: Any = REFUSED
                if name.endswith("positions") and rows != [holding_row()]:
                    expected = []
                assert await told(wallet, name) == expected, (name, rows)
                if expected == []:
                    downloads = [c for c in wallet.wire.calls if ".zip" in c[1]]
                    assert downloads == []


# ── 온전한 목록 ─────────────────────────────────────────────────────────────


def _many(count: int) -> list[dict[str, Any]]:
    """한 종목의 하나와, 읽고 버리는 행으로 채운 쪽."""
    return [holding_row(), *[empty_row()] * (count - 1)]


async def test_only_whole_lists_are_values() -> None:
    """한 쪽의 최대 건수는 실전 100, 모의투자 20이고 끝을 밝히지 않았을 때만 쓴다."""
    nothing = {"msg_cd": "KIOK0560"}
    for is_paper, limit in ((False, 100), (True, 20)):
        shapes: dict[str, tuple[Any, str | None, bool]] = {
            "one less": ({"output1": _many(limit - 1)}, None, True),
            "full": ({"output1": _many(limit)}, None, False),
            "full and ended": ({"output1": _many(limit)}, "D", True),
            "no place": ({}, "D", False),
            "null": ({"output1": None}, "D", False),
            "an empty object": ({"output1": {}}, "D", False),
            "one object": ({"output1": holding_row()}, "D", True),
            "a key without a mark": (
                {"output1": _many(1), "ctx_area_nk200": "2"},
                None,
                False,
            ),
            "no key": ({"output1": _many(1)}, "F", False),
        }
        for shape, (body, mark, whole) in shapes.items():
            for name in LISTS:
                wallet = Wallet(is_paper=is_paper)
                wallet.pages = lambda exchange, key, body=body, mark=mark: (
                    (body, mark) if exchange == "NASD" else ({"output1": []}, "D")
                )
                found = await told(wallet, name)
                if not whole:
                    assert found == UNFINISHED, (is_paper, shape, name)
                elif name == "balance":
                    assert found["eval_amount"] == 791913.6
                else:
                    assert [p["quantity"] for p in found] == [744.0]
        wallet = Wallet(is_paper=is_paper)
        wallet.pages = lambda exchange, key: (nothing, "D")
        assert await told(wallet, "positions") == []
        assert (await told(wallet, "balance"))["total_assets"] == 1000.0


async def test_an_unfinished_list_carries_one_row_for_each_symbol() -> None:
    """오류가 나르는 받은 보유는 앞의 거래소의 것까지 종목마다 한 행이다."""
    rows = {
        "NASD": [holding_row("AAPL")],
        "NYSE": [lot("4", "8"), lot("12", "4", **LOANED)],
    }
    wallet = Wallet(is_paper=True)
    wallet.pages = lambda exchange, key: (
        {"output1": rows.get(exchange, [])},
        "F" if exchange == "NYSE" else "D",
    )
    for name in LISTS:
        wallet.again()
        with pytest.raises(IncompleteListError) as caught:
            await METHODS[name](wallet.adapter)
        assert [params["OVRS_EXCG_CD"] for _, params in wallet.asked] == [
            "NASD",
            "NYSE",
        ]
        received = caught.value.received
        assert [(p["symbol"], p["quantity"], p["avg_price"]) for p in received] == [
            ("AAPL", 744.0, 5832.2148),
            ("KO", 16.0, 5.0),
        ]
        assert set(received[0]) == {
            "symbol",
            "name",
            "quantity",
            "avg_price",
            "current_price",
            "eval_amount",
            "profit_loss",
            "profit_loss_rate",
        }
        assert caught.value.query == "inquire-balance"
        assert caught.value.cursor_broken is False


async def test_a_broken_row_of_an_unfinished_list_comes_first() -> None:
    """받은 행이 틀렸거나 종목을 믿을 수 없으면 그 오류가 나가고 행은 나가지 않는다."""
    broken: dict[str, tuple[list[dict[str, Any]], str]] = {
        "quantity": ([holding_row(ovrs_cblc_qty="")], MALFORMED),
        "twice": ([holding_row(), holding_row()], MALFORMED),
        "exchange": ([holding_row(ovrs_excg_cd="SEHK")], MALFORMED),
        "spelling": ([holding_row("BRKB")], REFUSED),
    }
    for name, (rows, expected) in broken.items():
        wallet = Wallet()
        wallet.pages = lambda exchange, key, rows=rows: ({"output1": rows}, "F")
        assert await told(wallet, "positions") == expected, name
    wallet = Wallet(listed=False)
    wallet.pages = lambda exchange, key: ({"output1": [holding_row()]}, "F")
    assert await told(wallet, "positions") == REFUSED


async def test_a_broken_key_is_still_said() -> None:
    wallet = Wallet()
    page = {"output1": [holding_row()], "ctx_area_nk200": ["2"]}
    wallet.pages = lambda exchange, key: (page, "F")
    with pytest.raises(IncompleteListError) as caught:
        await wallet.adapter.get_positions()
    assert caught.value.cursor_broken is True
    assert [p["symbol"] for p in caught.value.received] == ["TSLA"]


# ── 거래소 ──────────────────────────────────────────────────────────────────


async def test_a_row_must_be_of_the_asked_exchange() -> None:
    """실전은 미국의 셋, 모의투자는 물은 하나만 받는다."""
    codes = ("NASD", "NYSE", "AMEX", "NAS", "SEHK", "nasd", "")
    for code in codes:
        rows = [holding_row(ovrs_excg_cd=code)]
        found = await told(Wallet(rows), "positions")
        assert (found == MALFORMED) is (code not in CODES), code
        for answering in ("NASD", "NYSE", "AMEX"):
            wallet = Wallet(is_paper=True)
            wallet.pages = lambda exchange, key, rows=rows, at=answering: (
                {"output1": rows if exchange == at else []},
                "D",
            )
            found = await told(wallet, "positions")
            assert (found == MALFORMED) is (code != answering), (code, answering)
    wallet = Wallet(is_paper=True)
    wallet.pages = lambda exchange, key: ({"output1": [holding_row()]}, "D")
    for name in LISTS:
        assert await told(wallet, name) == MALFORMED


async def test_the_three_exchanges_are_put_together_on_paper() -> None:
    rows = [
        holding_row("SPY", ovrs_excg_cd="AMEX"),
        holding_row("AAPL"),
        lot("4", "8"),
        lot("12", "4", **LOANED),
    ]
    expected = [("AAPL", 744.0), ("KO", 16.0), ("SPY", 744.0)]
    found = await Wallet(rows, is_paper=True).adapter.get_account_positions()
    assert [(p["symbol"], p["quantity"]) for p in found] == expected
    live = await Wallet(rows).adapter.get_account_positions()
    assert sorted((p["symbol"], p["quantity"]) for p in live) == expected


# ── 실패의 자리 ─────────────────────────────────────────────────────────────

FAILURES = {
    "timeout": (Reply(error=TimeoutError()), APIError),
    "refused": (Reply.of({"rt_cd": "1", "msg_cd": "FAKE0001"}), APIError),
    "malformed": (Reply.of({"rt_cd": "0", "output": 1, "output1": 1}), ValueError),
}


async def test_one_failed_request_ends_the_question() -> None:
    """요청마다 하나씩 실패시킨다. 값도, 앞에서 받은 부분도 나가지 않는다."""
    counts = {
        False: {"balance": 3, "positions": 1, "account_positions": 1, "buyable": 2},
        True: {"balance": 5, "positions": 3, "account_positions": 3, "buyable": 2},
    }
    rows = [holding_row("AAPL"), lot("4", "8")]
    for is_paper, needed in counts.items():
        for name, count in needed.items():
            for at in range(1, count + 1):
                for kind, (reply, error) in FAILURES.items():
                    wallet = Wallet(rows, is_paper=is_paper)
                    wallet.failures = {at: reply}
                    with pytest.raises(error) as caught:
                        await METHODS[name](wallet.adapter)
                    assert not hasattr(caught.value, "received"), (name, at, kind)
                    assert len(wallet.asked) == at
                    wallet.failures = {}
                    wallet.again()
                    assert await told(wallet, name) not in (MALFORMED, REFUSED)
                    assert len(wallet.asked) == count


async def test_health_is_that_the_balance_can_be_read() -> None:
    for is_paper, count in ((False, 3), (True, 5)):
        wallet = Wallet([holding_row()], is_paper=is_paper)
        assert await wallet.adapter.health_check() is True
        assert len(wallet.asked) == count
        for at in range(1, count + 1):
            wallet.again()
            wallet.failures = {at: FAILURES["refused"][0]}
            assert await wallet.adapter.health_check() is False
        away = Wallet(is_paper=is_paper, connected=False)
        assert await away.adapter.health_check() is False
        for name in METHODS:
            assert await told(away, name) == REFUSED
        assert away.wire.calls == []


# ── 매수 가능 금액 ──────────────────────────────────────────────────────────

PRICES: dict[Any, str | None] = {
    0.0001: "0.0001",
    0.00001: "0.00001",
    1e-8: "0.00000001",
    1064.4: "1064.4",
    250.0: "250",
    100: "100",
    0.123456789: "0.12345679",
    1e22: "10000000000000000000000",
    1e-9: None,
    0: None,
    -1.0: None,
    math.inf: None,
    -math.inf: None,
    math.nan: None,
    10**400: None,
    "250": None,
}


async def test_the_price_is_written_without_an_exponent() -> None:
    for price, text in PRICES.items():
        wallet = Wallet()
        if text is None:
            with pytest.raises(BrokerError):
                await wallet.adapter.get_buyable("AAPL", price)
            with pytest.raises(BrokerError):
                kis_overseas.price_text(price)
            assert wallet.wire.calls == []
            continue
        await wallet.adapter.get_buyable("AAPL", price)
        [(_, params)] = wallet.asked
        assert params["OVRS_ORD_UNPR"] == text == kis_overseas.price_text(price)
    with pytest.raises(BrokerError):
        kis_overseas.price_text(True)


async def test_the_symbol_of_a_buyable_question() -> None:
    for symbol in ("NOPE", "TWO.A", "BRK/B", "aapl", ""):
        wallet = Wallet()
        with pytest.raises(BrokerError):
            await wallet.adapter.get_buyable(symbol, 10.0)
        assert wallet.asked == []
    for symbol, original, code in (("BRK.B", "BRK/B", "NYSE"), ("SPY", "SPY", "AMEX")):
        wallet = Wallet()
        await wallet.adapter.get_buyable(symbol, 10.5)
        assert wallet.asked == [
            (
                "buyable",
                {
                    **ACCOUNT,
                    "OVRS_EXCG_CD": code,
                    "OVRS_ORD_UNPR": "10.5",
                    "ITEM_CD": original,
                },
            )
        ]


async def test_the_order_type_is_not_looked_at() -> None:
    expected = await Wallet().adapter.get_buyable("AAPL", 10.0)
    for kind in ("market", "limit", "stop_limit", "no-such-type"):
        assert await Wallet().adapter.get_buyable("AAPL", 10.0, kind) == expected


async def test_two_questions_at_once_do_not_mix() -> None:
    wallet = Wallet([holding_row("AAPL"), lot("4", "8")], is_paper=True)
    async with asyncio.timeout(10):
        found = await asyncio.gather(
            *[METHODS[name](wallet.adapter) for name in ("positions", "balance") * 3]
        )
    assert all(answer == found[0] for answer in found[::2])
    assert all(answer == found[1] for answer in found[1::2])
