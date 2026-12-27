"""미국 종목의 표기와 겹침의 속성 테스트 (#3923).

- 목록에 드는 꼴의 원문은 저장소의 경로 검사를 지나는 글이 되고, 점을 되돌리면
  원문이다. 서로 다른 원문은 서로 다른 글이 된다.
- 임의의 가짜 마스터에서 답하는 종목은 한 거래소의 원문 하나다. 넣는 행과 뜻을 모르고
  뺀 행 가운데 바꾼 표기가 같은데 거래소나 원문이 다른 것이 있으면 답하지 않고,
  그 밖의 넣는 종목은 모두 답한다.
- 목록이 받는 원문을 바꾼 글의 집합은 ``US`` 의 종목의 꼴과 같다 (#3938).
- ``unclear`` 는 뜻을 모르고 뺀 행의 종목과 겹친 종목이고, 답하는 종목은 들지 않는다.
"""

from __future__ import annotations

import asyncio
import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ante.broker.exceptions import BrokerError
from ante.broker.kis_overseas_listing import (
    US_EXCHANGES,
    Listing,
    OverseasListing,
    ante_symbol,
    parse_listing,
)
from ante.core import market_data_vocab
from ante.core.exchange import CANONICAL_EXCHANGES
from ante.data.store import _is_safe_path_segment
from tests.unit.kis_overseas_master import CODES, DEFAULTS, FakeServer, masters, row

_SHAPE = re.compile(r"[A-Z0-9]+(/[A-Z0-9]+)*")
_parts = st.text("ABCXYZ0189", min_size=1, max_size=4)
_originals = st.lists(_parts, min_size=1, max_size=4).map("/".join)
_close = st.sampled_from(
    ["A", "A/B", "A.B", *["A/B/A", "A.B/A"] * 3, "A.B.A", "A//B", "/", "a"]
)
"서로 겹치기 쉬운 원문. 넓게 고르면 겹침이 거의 나오지 않는다."
_rows = st.lists(
    st.tuples(
        st.sampled_from(CODES),
        _close,
        st.sampled_from(["2", "2", "2", "3", "1", "4", "", "9"]),
        st.sampled_from(["USD", "USD", "USD", "HKD", ""]),
    ),
    min_size=6,
    max_size=14,
)


@given(_originals)
def test_a_listed_spelling_is_a_path_and_goes_back(original: str) -> None:
    symbol = ante_symbol(original)
    assert _is_safe_path_segment(symbol)
    assert symbol.replace(".", "/") == original


@given(_originals | _close, _originals | _close)
def test_listed_spellings_never_collide(first: str, second: str) -> None:
    if _SHAPE.fullmatch(first) and _SHAPE.fullmatch(second):
        assert (ante_symbol(first) == ante_symbol(second)) == (first == second)


@given(_rows)
def test_every_answer_is_one_original_of_one_exchange(
    rows: list[tuple[str, str, str, str]],
) -> None:
    content = {code: [row(code, DEFAULTS[code])] for code in CODES}
    listed: set[str] = set()
    origins: dict[str, set[tuple[str, str]]] = {}
    for code, original, kind, currency in rows:
        content[code].append(row(code, original, kind=kind, currency=currency))
        symbol = original.replace("/", ".")
        if _SHAPE.fullmatch(original):
            if kind in {"1", "4"} or (kind in {"2", "3"} and currency == "HKD"):
                continue
            if kind in {"2", "3"} and currency == "USD":
                listed.add(symbol)
        origins.setdefault(symbol, set()).add((code, original))
    listing = OverseasListing(FakeServer(masters(content)))

    async def check() -> None:
        for asked in {original.replace("/", ".") for _, original, _, _ in rows}:
            if asked not in listed or len(origins[asked]) > 1:
                with pytest.raises(BrokerError):
                    await listing.find(asked)
                continue
            found = await listing.find(asked)
            assert found.symbol == asked
            place = (found.exchange.quote_code, found.broker_symbol)
            assert {place} == origins[asked]

    asyncio.run(check())


def _parsed(content: dict[str, list[list[str]]]) -> Listing:
    files = masters(content)
    return parse_listing({item: files[item.quote_code] for item in US_EXCHANGES})


def _is_listed(original: str) -> bool:
    content = {"NYS": [row("NYS", "KO"), row("NYS", original)]}
    return original in {
        item.broker_symbol for item in _parsed(content).symbols.values()
    } - {"KO"}


_loose = st.text("AZ09/.a- 가", max_size=6) | _originals
"목록이 받는 것과 받지 않는 것이 섞인 원문. 칸을 나누는 탭과 줄바꿈은 넣지 않는다."


@given(_loose.map(lambda text: text.strip(" ")))
def test_a_listed_original_becomes_a_fitting_symbol(original: str) -> None:
    if _is_listed(original):
        assert market_data_vocab.symbol_fits("US", ante_symbol(original))


@given(_loose | _originals.map(ante_symbol) | st.text(max_size=6))
def test_a_fitting_symbol_goes_back_to_a_listed_original(symbol: str) -> None:
    if market_data_vocab.symbol_fits("US", symbol):
        assert symbol == "KO" or _is_listed(symbol.replace(".", "/"))
        assert _is_safe_path_segment(symbol)


@given(st.text(max_size=8))
def test_exchanges_without_a_shape_stop_nothing(symbol: str) -> None:
    for exchange in CANONICAL_EXCHANGES - {"KRX", "US"}:
        assert market_data_vocab.symbol_fits(exchange, symbol)


@given(_rows)
def test_unclear_holds_what_was_dropped_without_a_meaning(
    rows: list[tuple[str, str, str, str]],
) -> None:
    content = {code: [row(code, DEFAULTS[code])] for code in CODES}
    dropped: set[str] = set()
    for code, original, kind, currency in rows:
        content[code].append(row(code, original, kind=kind, currency=currency))
        shaped = _SHAPE.fullmatch(original) is not None
        if not shaped or kind in {"", "9"} or (kind in {"2", "3"} and not currency):
            dropped.add(original.replace("/", "."))
    listing = _parsed(content)
    assert listing.overlapping <= listing.unclear
    assert not listing.unclear & set(listing.symbols)
    assert listing.unclear == (dropped - set(listing.symbols)) | listing.overlapping
