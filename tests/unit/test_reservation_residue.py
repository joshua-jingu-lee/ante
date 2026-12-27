"""수수료가 든 예약을 차례로 풀 때 남는 부동소수의 잔여 (#3918).

한 봇의 주문이 둘이면 푼 뒤의 ``reserved`` 가 정확히 0이 아닐 수 있다. 제품에는 그 값을
0과 견주는 자리가 없고, 정지와 삭제가 보는 것은 주문마다의 예약의 행이다.
"""

from __future__ import annotations

import ast
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

import ante
from ante.account.models import Account
from ante.core.database import Database
from tests.unit._virtual_fee_rig import Book, account

AMOUNTS = (60_000.0, 24_200.0)
"실전 꼴의 e2e의 정지하는 봇이 함께 거는 두 주문의 금액."
FEE = 1.00015
RESIDUE = {"ab": 3.637978807091713e-12, "ba": 0.0}
"푸는 차례마다 ``reserved`` 에 남는 값."
FUNDS = {"available", "reserved"}


def acct() -> Account:
    return account("residue", "test", "0.00015", "0.00195")


@pytest.fixture
async def book(tmp_path: Path) -> AsyncIterator[Book]:
    db = Database(str(tmp_path / "residue.db"))
    await db.connect()
    try:
        yield await Book(db, acct()).open(500_000.0)
    finally:
        await db.close()


async def reserve_both(book: Book) -> None:
    for name, amount in zip("ab", AMOUNTS, strict=True):
        assert await book.treasury.reserve_for_order(
            book.bot, name, amount + amount * 0.00015
        )
    assert book.funds["reserved"] == pytest.approx(sum(AMOUNTS) * FEE)


@pytest.mark.parametrize("sequence", ["ab", "ba"])
async def test_releasing_two_orders_in_turn(book: Book, sequence: str) -> None:
    await reserve_both(book)

    for name in sequence:
        await book.treasury.release_reservation(book.bot, name)

    assert book.funds["reserved"] == RESIDUE[sequence]
    assert book.funds["reserved"] == pytest.approx(0, abs=1e-6)
    assert book.funds["available"] == 500_000.0
    assert book.treasury.get_reservations(book.bot) == {}
    rows = await book.db.fetch_all("SELECT * FROM treasury_reservations")
    assert rows == []


async def test_a_single_order_leaves_nothing(book: Book) -> None:
    for amount in AMOUNTS:
        assert await book.treasury.reserve_for_order(
            book.bot, "one", amount + amount * 0.00015
        )
        await book.treasury.release_reservation(book.bot, "one")
        assert book.funds["reserved"] == 0


async def test_a_bot_with_the_residue_is_stopped_and_released(book: Book) -> None:
    await reserve_both(book)
    for name in "ab":
        await book.treasury.release_reservation(book.bot, name)
    before = book.treasury.unallocated

    await book.treasury.reclaim_bot_reservations(book.bot)
    assert await book.treasury.release_budget(book.bot) == 500_000.0

    assert book.treasury.unallocated == before + 500_000.0
    assert book.treasury.get_budget(book.bot) is None


def zero_comparisons(source: str) -> list[int]:
    """``available`` 이나 ``reserved`` 라는 이름을 0과 견주는 줄.

    이름 하나의 참과 거짓만 묻는 줄은 자금이 아닌 지역 변수라 보지 않는다.
    """

    def is_zero(node: ast.expr) -> bool:
        return isinstance(node, ast.Constant) and node.value in (0, 0.0)

    def is_funds(node: ast.expr) -> bool:
        match node:
            case ast.Attribute(attr=name) | ast.Name(id=name):
                return name in FUNDS
            case ast.Subscript(slice=ast.Constant(value=name)):
                return name in FUNDS
        return False

    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Compare):
            sides = [node.left, *node.comparators]
            if any(map(is_zero, sides)) and any(map(is_funds, sides)):
                lines.append(node.lineno)
        elif isinstance(node, ast.If | ast.IfExp | ast.While):
            test = node.test
            if isinstance(test, ast.UnaryOp):
                test = test.operand
            if not isinstance(test, ast.Name) and is_funds(test):
                lines.append(node.lineno)
    return lines


def test_the_product_never_compares_the_funds_with_zero() -> None:
    root = Path(ante.__file__).parent
    found = {
        str(path.relative_to(root)): lines
        for path in sorted(root.rglob("*.py"))
        if (lines := zero_comparisons(path.read_text(encoding="utf-8")))
    }
    assert found == {}


@pytest.mark.parametrize(
    "source",
    [
        "if budget.reserved > 0: pass",
        "x = 0.0 == summary['reserved']",
        "while not budget.available: pass",
        "x = 1 if budget.reserved else 2",
        "if available <= 0: pass",
    ],
)
def test_the_judge_sees_a_comparison(source: str) -> None:
    assert zero_comparisons(source) == [1]
