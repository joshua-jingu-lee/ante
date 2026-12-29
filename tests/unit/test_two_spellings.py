"""한 종목이 두 표기로 있는 장부의 대사 (#3958, 스펙 trade/03-07).

끊긴 목록의 회에는 그 종목을 견주지 않고, 온전한 목록이 합을 맞춘다.
"""

from __future__ import annotations

import ast
import inspect
import logging
import textwrap
from pathlib import Path

import pytest

from ante.broker.exceptions import APIError
from ante.broker.models import one_row_each
from ante.trade.reconciler import PositionReconciler
from tests.unit._received_rows_table import NEW, WHOLE, bench
from tests.unit._stop_limit_rig import SYMBOL, Hands, hands
from tests.unit._two_spellings_table import CELLS, FILLED, OUTSIDE, Sums, line
from tests.unit._unfinished_rig import NO_KEYS
from tests.unit.two_spellings_before import MAIN, ONE_SPELLING, Rows

__all__ = ["hands"]

SIGN = {"none": 0.0, "buy": FILLED, "sell": -FILLED}


def _read(rows: Rows) -> list[Sums]:
    return [
        Sums(10.0 + outside + SIGN[cell[1]], tuple(map(float, text.split(":"))))
        for cell in CELLS
        for outside, text in zip(OUTSIDE, rows[cell].split(), strict=True)
    ]


def _farther(found: list[Sums]) -> list[int]:
    """때마다 main보다 실제에서 먼 칸의 수."""
    pairs = [
        (now.off(), main.off()) for now, main in zip(found, _read(MAIN), strict=True)
    ]
    return [sum(now[at] > main[at] for now, main in pairs) for at in range(4)]


async def test_no_cell_is_farther_from_the_broker_than_main(tmp_path: Path) -> None:
    """108칸. 장부의 합이 네 때 모두 main보다 실제에서 멀지 않다."""
    assert list(MAIN) == list(ONE_SPELLING) == CELLS
    assert _farther(_read(ONE_SPELLING)) == [23, 23, 23, 0]
    found = [sums for cell in CELLS for sums in await line(tmp_path, cell)]
    assert _farther(found) == [0, 0, 0, 0]


async def test_a_doubly_spelled_symbol_rests_on_a_cut_list_and_says_so(
    hands: Hands, caplog: pytest.LogCaptureFixture
) -> None:
    """한 회에 경고 하나이고, 다른 종목은 고치며, 온전한 목록이 맞춘다."""
    ready = await bench(hands)
    await ready.put(4.0)
    await ready.put(6.0, "5930")
    await ready.put(5.0, NEW)
    ready.exchange.positions = {SYMBOL: 12.0, NEW: 3.0}
    with caplog.at_level(logging.WARNING, "ante.trade.reconciler"):
        await ready.reconcile(NO_KEYS)
    warned = [r for r in caplog.records if "두 표기로 있어" in r.getMessage()]
    assert [(r.levelname, SYMBOL in r.getMessage()) for r in warned] == [
        ("WARNING", True)
    ]
    assert [(await ready.book(s))[0] for s in (SYMBOL, "5930", NEW)] == [4.0, 6.0, 3.0]
    await ready.reconcile(WHOLE)
    assert [(await ready.book(s))[0] for s in (SYMBOL, "5930")] == [12.0, 0.0]


async def test_limit_a_sell_explains_one_of_two_short_spellings(hands: Hands) -> None:
    """온전한 목록의 한계: 남은 줄의 차이가 자기 매도로 설명되면 폴까지 조금 많다."""
    ready = await bench(hands)
    await ready.put(0.0)
    await ready.put(6.0, "5930")
    await ready.put(4.0, "05930")
    odno = await ready.order("sell", symbol="05930")
    ready.exchange.orders[odno].row["pdno"] = SYMBOL
    await ready.poll()
    ready.exchange.fill(FILLED, odno=odno)
    ready.exchange.positions = {SYMBOL: 1.0}
    await ready.reconcile(WHOLE)
    assert [(await ready.book(s))[0] for s in ("5930", "05930")] == [0.0, 4.0]
    await ready.poll()
    assert [(await ready.book(s))[0] for s in ("5930", "05930")] == [0.0, 1.0]


async def test_limit_a_sell_keeps_the_line_that_should_go(hands: Hands) -> None:
    """지워야 할 줄이 자기 매도로 설명되면 그 매도가 끝날 때까지 남는다."""
    ready = await bench(hands)
    await ready.put(2.0)
    await ready.put(5.0, "5930")
    await ready.put(3.0, "05930")
    odno = await ready.order("sell", symbol="5930")
    ready.exchange.orders[odno].row["pdno"] = SYMBOL
    await ready.poll()
    ready.exchange.fill(FILLED, odno=odno)
    ready.exchange.positions = {SYMBOL: 7.0}

    async def lines() -> list[float]:
        return [(await ready.book(s))[0] for s in ("5930", "05930", SYMBOL)]

    await ready.reconcile(WHOLE)
    assert await lines() == [5.0, 0.0, 7.0]
    await ready.poll()
    for _ in range(2):
        await ready.reconcile(WHOLE)
        assert await lines() == [2.0, 0.0, 7.0]
    await ready.desk.tracker.mark_terminal(odno, "cancelled")
    await ready.reconcile(WHOLE)
    assert await lines() == [0.0, 0.0, 7.0]


async def test_limit_a_book_already_wiped_does_not_come_back(hands: Hands) -> None:
    """앞의 버전이 0으로 지운 종목은 미귀속 보유로 알리기만 한다."""
    ready = await bench(hands)
    await ready.put(0.0)
    await ready.put(6.0, "5930")
    await ready.put(0.0, "5930")
    ready.exchange.positions = {SYMBOL: 6.0}
    for _ in range(2):
        assert "미귀속 보유" in str(await ready.reconcile(WHOLE))
        assert [(await ready.book(s))[0] for s in (SYMBOL, "5930")] == [0.0, 0.0]


def test_two_spellings_of_a_received_symbol_are_one_symbol() -> None:
    """겹친 행의 판정도 보낸 꼴로 견준다."""
    row = {"symbol": SYMBOL, "quantity": 3.0, "avg_price": 1000.0}
    assert one_row_each([row, {**row, "symbol": "5930"}]) == [{**row, "symbol": "5930"}]
    with pytest.raises(APIError):
        one_row_each([row, {**row, "symbol": "5930", "quantity": 4.0}])


@pytest.mark.parametrize(
    ("method", "book"),
    [("reconcile", "internal_map"), ("compute_account_diff", "internal_totals")],
)
def test_both_reconciles_spell_the_rows_as_the_book(method: str, book: str) -> None:
    source = inspect.getsource(getattr(PositionReconciler, method))
    calls = [
        ast.unparse(node)
        for node in ast.walk(ast.parse(textwrap.dedent(source)))
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "_as_held"
    ]
    assert calls == [f"_as_held(broker_positions, {book}, received_only)"]
