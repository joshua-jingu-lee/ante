"""미국 종목의 거래소와 표기의 목록 (#3923)."""

from __future__ import annotations

import pytest

from ante.broker.exceptions import BrokerError
from tests.unit.kis_overseas_master import FakeServer, masters, row


@pytest.mark.parametrize("dotted", ["NYS", "NAS"], ids=["same-file", "other-file"])
async def test_dotted_original_makes_the_symbol_ambiguous(dotted: str) -> None:
    """원문 ``BRK.B`` 와 ``BRK/B`` 가 함께 있으면 ``BRK.B`` 에 답하지 않는다."""
    from ante.broker.kis_overseas_listing import OverseasListing

    rows = {"NYS": [row("NYS", "KO"), row("NYS", "BRK/B")]}
    rows.setdefault(dotted, [row(dotted, "AAPL")]).append(row(dotted, "BRK.B"))
    listing = OverseasListing(FakeServer(masters(rows)))
    with pytest.raises(BrokerError, match="겹친 종목"):
        await listing.find("BRK.B")
