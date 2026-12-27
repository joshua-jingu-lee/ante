"""봇의 예산의 셈과 금액의 견줌 (#3944).

- 허용 오차의 밖: 원화의 정수의 셈과, 분명히 모자란 요청의 거부. 이 이슈의 앞과 같다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest

from ante.account.models import TradingMode
from ante.core.database import Database
from ante.treasury.exceptions import BotNotStoppedError, TreasuryError
from tests.unit._treasury_amounts_rig import BOT, KRW, MODES, OTHER, USD, Rig


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "amounts.db"))
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


# ── 허용 오차의 밖: 원화의 정수 ──


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("balance", "budget", "price"),
    [
        (10_000_000, 1_000_000, 70_000),
        (10_000_000, 700_000, 70_000),
        (123_456_789, 98_765_432, 12_345),
        (100_000_000_000, 99_999_999_999, 999_999),
        (1_000_000_000_000, 1_000_000_000_000, 1_000_001),
    ],
)
async def test_whole_won_is_counted_exactly(
    db: Database, mode: TradingMode, balance: int, budget: int, price: int
) -> None:
    """걸음마다 정수로 따로 센 다섯 값과 미할당이 메모리와 DB의 것과 같다."""
    rig = await Rig(db, mode).open(balance)
    allocated = available = reserved = spent = returned = 0
    idle = balance

    async def same() -> None:
        five = (allocated, available, reserved, spent, returned)
        assert rig.five() == five
        assert await rig.row() == five
        assert rig.treasury.unallocated == idle

    await rig.treasury.allocate(BOT, budget)
    allocated, available, idle = budget, budget, idle - budget
    await same()

    for name, quantity in (("part", 5), ("whole", 3), ("late", 1), ("free", 1)):
        assert await rig.treasury.reserve_for_order(BOT, name, quantity * price)
        available -= quantity * price
        reserved += quantity * price
        if name != "free":
            await rig.track(name, quantity)
        await same()

    await rig.fill("part", 2, price, total=2)
    reserved -= 2 * price
    spent += 2 * price
    await same()
    await rig.fill("part", 1, price - 7, total=3)
    reserved -= price - 7
    spent += price - 7
    await same()
    await rig.cancel("part")
    left = 5 * price - 2 * price - (price - 7)
    reserved -= left
    available += left
    await same()

    await rig.fill("whole", 3, price + 11, total=3)
    reserved -= 3 * price
    available -= 33
    spent += 3 * (price + 11)
    await same()

    await rig.tracker.mark_terminal("late", "expired")
    await rig.treasury._release_expired_reservations()
    reserved -= price
    available += price
    await same()

    await rig.restart()
    if mode is TradingMode.LIVE:
        idle = balance - available - reserved
    await same()
    await rig.treasury.reclaim_bot_reservations(BOT)
    reserved -= price
    available += price
    await same()

    await rig.fill("sale", 2, price + 1, side="sell", commission=13)
    returned += 2 * (price + 1) - 13
    available += 2 * (price + 1) - 13
    await same()

    await rig.treasury.deallocate(BOT, 1_001)
    allocated, available, idle = allocated - 1_001, available - 1_001, idle + 1_001
    await same()
    await rig.treasury.update_budget(BOT, allocated + 1_000)
    allocated, available, idle = allocated + 1_000, available + 1_000, idle - 1_000
    await same()
    await rig.treasury.update_budget(BOT, allocated - 3)
    allocated, available, idle = allocated - 3, available - 3, idle + 3
    await same()

    rest = available
    assert await rig.treasury.reserve_for_order(BOT, "all", rest)
    available, reserved = 0, rest
    await same()
    assert not await rig.treasury.reserve_for_order(BOT, "more", 1)
    await rig.treasury.release_reservation(BOT, "all")
    available, reserved = rest, 0
    await same()
    assert await rig.treasury.release_budget(BOT) == allocated
    idle += rest if mode is TradingMode.LIVE else allocated
    assert rig.treasury.unallocated == idle


# ── 허용 오차의 밖: 분명히 모자란 요청 ──

HAVE = 100_000.0
WANT = {
    ("KRW", 1.0): "100,001",
    ("KRW", 1.1e-6): "100,000",
    ("USD", 0.01): "$100,000.01",
    ("USD", 1.1e-6): "$100,000.00",
}
"통화와 모자란 금액마다 요청한 금액의 글. 마지막은 허용 오차의 바로 밖이다."
HELD = {"KRW": "100,000", "USD": "$100,000.00"}

type Attempt = Callable[[Rig, float], Awaitable[object]]


async def _reserve(rig: Rig, want: float) -> object:
    return await rig.treasury.reserve_for_order(BOT, "ord", want)


REFUSED: dict[str, tuple[Attempt, tuple[str, str, str] | None]] = {
    "reserve": (_reserve, None),
    "deallocate": (
        lambda rig, want: rig.treasury.deallocate(BOT, want),
        (
            "TreasuryDeallocateExceedsAvailableError",
            "TREASURY_DEALLOCATE_EXCEEDS_AVAILABLE",
            "treasury.deallocate: 가용 예산 초과 "
            "(요청={want}, 가용={have}, bot_id=bot-a)",
        ),
    ),
    "allocate": (
        lambda rig, want: rig.treasury.allocate(BOT, want),
        (
            "TreasuryInsufficientUnallocatedError",
            "TREASURY_INSUFFICIENT_BALANCE",
            "treasury.allocate: 미할당 잔액 부족 "
            "(요청={want}, 가용={have}, bot_id=bot-a)",
        ),
    ),
    "increase": (
        lambda rig, want: rig.treasury.update_budget(OTHER, want),
        (
            "InsufficientFundsError",
            "TREASURY_INSUFFICIENT_FUNDS",
            "미할당 잔액 부족: 필요 {want}, 가용 {have}",
        ),
    ),
    "decrease": (
        lambda rig, want: rig.treasury.update_budget(BOT, 150_000.0 - want),
        (
            "InsufficientFundsError",
            "TREASURY_INSUFFICIENT_FUNDS",
            "예산 회수 실패: 회수 요청 {want}, 가용 예산 {have} "
            "(treasury.deallocate: 가용 예산 초과 "
            "(요청={want}, 가용={have}, bot_id=bot-a))",
        ),
    ),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(("currency", "short"), WANT)
@pytest.mark.parametrize("site", REFUSED)
async def test_a_request_short_by_more_than_the_slack_is_refused_as_before(
    db: Database, mode: TradingMode, currency: str, short: float, site: str
) -> None:
    rig = await Rig(db, mode, currency).open(250_000.0, 150_000.0)
    assert await rig.treasury.reserve_for_order(BOT, "held", 50_000.0)
    assert rig.available == rig.treasury.unallocated == HAVE
    before = await rig.state()
    attempt, refusal = REFUSED[site]

    if refusal is None:
        assert await attempt(rig, HAVE + short) is False
    else:
        name, code, text = refusal
        with pytest.raises(TreasuryError) as refused:
            await attempt(rig, HAVE + short)
        assert type(refused.value).__name__ == name
        assert refused.value.code == code
        want = WANT[currency, short]
        assert str(refused.value) == text.format(want=want, have=HELD[currency])
    assert await rig.state() == before


@pytest.mark.parametrize("gap", [1.0, 0.01, 1.1e-6, -1.1e-6, -1.0])
async def test_a_running_bot_refuses_another_target_as_before(
    db: Database, gap: float
) -> None:
    rig = await Rig(db).open(300_000.0, HAVE)
    before = await rig.state()
    rig.status = "running"
    with pytest.raises(BotNotStoppedError):
        await rig.treasury.update_budget(BOT, HAVE + gap)
    assert await rig.state() == before


@pytest.mark.parametrize("currency", [KRW[0], USD[0]])
async def test_the_exact_amount_is_taken_as_before(db: Database, currency: str) -> None:
    rig = await Rig(db, currency=currency).open(250_000.0, 150_000.0)
    await rig.treasury.allocate(BOT, HAVE)
    assert rig.treasury.unallocated == 0
    assert await rig.treasury.reserve_for_order(BOT, "ord", 250_000.0)
    assert rig.available == 0
    await rig.treasury.release_reservation(BOT, "ord")
    await rig.treasury.deallocate(BOT, 250_000.0)
    assert rig.five() == (0, 0, 0, 0, 0)
    assert rig.treasury.unallocated == 250_000.0
