"""미국 종목의 표기와 겹침의 속성 테스트 (#3923).

- 목록에 드는 꼴의 원문은 저장소의 경로 검사를 지나는 글이 되고, 점을 되돌리면
  원문이다. 서로 다른 원문은 서로 다른 글이 된다.
- 임의의 가짜 마스터에서 답하는 종목은 한 거래소의 원문 하나다. 넣는 행과 뜻을 모르고
  뺀 행 가운데 바꾼 표기가 같은데 거래소나 원문이 다른 것이 있으면 답하지 않고,
  그 밖의 넣는 종목은 모두 답한다.
"""

from __future__ import annotations

import asyncio
import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ante.broker.exceptions import BrokerError
from ante.broker.kis_overseas_listing import OverseasListing, ante_symbol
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
