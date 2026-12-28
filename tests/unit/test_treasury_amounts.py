"""봇의 예산의 셈과 금액의 견줌 (#3944).

- 허용 오차의 밖: 원화의 정수의 셈과, 분명히 모자란 요청의 거부. 이 이슈의 앞과 같다.
- 불변식: 예약과 해제를 어떤 차례로 되풀이해도 열린 예약이 없는 봇의 가용은 할당과
  지출과 회수에서 셈한 값과 정확히 같고, 그 금액을 모두 쓰거나 거둘 수 있다.
- 허용 오차의 안: 요청한 금액이 아니라 가진 금액을 옮기고, 메모리와 DB와
  거래 기록이 같다.
- 누적의 끝자리: 할당과 회수와 삭제의 왕복이 남기는 것의 상한.
- 복원: 허용 오차보다 크게 어긋난 채 저장된 값은 그대로 두고 어긋남의 크기가 남는다.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import logging
import math
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.approval.models import ApprovalStatus
from ante.core.amounts import slack
from ante.core.database import Database
from ante.treasury.exceptions import (
    BotNotStoppedError,
    TreasuryError,
    TreasuryInsufficientUnallocatedError,
)
from tests.unit._async_test_utils import until
from tests.unit._treasury_amounts_rig import (
    BOT,
    KRW,
    MODES,
    OTHER,
    USD,
    Rig,
    with_fee,
)
from tests.unit.test_bot_manager_supervised import ACCT
from tests.unit.test_bot_manager_supervised import BOT as RUNNER
from tests.unit.test_treasury_budget_serial import BudgetRig, _approvals, _request
from tests.unit.test_treasury_save_failure import STATEMENTS, Fault, HeldSave


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "amounts.db"))
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


def folded(
    **axes: Iterable[Any],
) -> Callable[[Callable[..., Awaitable[None]]], Callable[..., Awaitable[None]]]:
    """축의 모든 조합을 테스트 하나에서 차례로 돈다. 칸마다 새 DB다.

    async 테스트마다 끝에 붙는 정리가 CI에서 1초쯤이라 칸을 테스트로 펴지 않는다.
    실패하면 그 칸을 예외의 글에 붙인다.
    """
    cells = [
        dict(zip(axes, values, strict=True))
        for values in itertools.product(*map(list, axes.values()))
    ]
    assert cells

    def fold(
        run: Callable[..., Awaitable[None]],
    ) -> Callable[..., Awaitable[None]]:
        logs = "caplog" in inspect.signature(run).parameters

        async def test(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
            for number, cell in enumerate(cells):
                caplog.clear()
                database = Database(str(tmp_path / f"{number}.db"))
                await database.connect()
                try:
                    await run(database, **cell, **({"caplog": caplog} if logs else {}))
                except Exception as exc:
                    exc.add_note(f"칸: {cell}")
                    raise
                finally:
                    await database.close()

        test.__name__ = run.__name__
        test.__doc__ = run.__doc__
        return test

    return fold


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


@folded(mode=MODES, wanted=WANT, site=REFUSED)
async def test_a_request_short_by_more_than_the_slack_is_refused_as_before(
    db: Database, mode: TradingMode, wanted: tuple[str, float], site: str
) -> None:
    currency, short = wanted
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


# ── 불변식: 예약과 해제의 되풀이 ──

SLACK = 1e-6
INSIDE = (5e-7, 9.9e-7)
"모자란 금액. 허용 오차의 안과 바로 안이다."
SHORT_ORDERS: list[tuple[tuple[str, float], float, tuple[float, ...]]] = [
    (KRW, 100_000.0, (44_700.0, 6_100.0)),
    (KRW, 500_000.0, (13_000.0, 49_800.0)),
    (KRW, 100_000.0, (19_600.0, 19_400.0, 3_700.0)),
    (USD, 1_000.0, (178.106, 276.7582)),
    (USD, 5_000.0, (206.5754, 98.1616)),
    (USD, 1_000.0, (1.201, 296.8588, 133.3301)),
]
"고치기 전에 어느 한 차례로 풀면 가용이 할당보다 끝자리만큼 작아지는 금액."
SEQUENCES = [
    (currency, budget, amounts, sequence)
    for currency, budget, amounts in SHORT_ORDERS
    for sequence in itertools.permutations(range(len(amounts)))
]


def counted(rig: Rig) -> float:
    """할당과 지출과 회수와 남은 예약에서 따로 센 가용(0의 맞춤은 하지 않는다)."""
    allocated, _, _, spent, returned = rig.five()
    items = rig.treasury.get_reservations(BOT).values()
    return math.fsum([allocated, -spent, returned, *(-amount for amount in items)])


async def _take_all(rig: Rig, how: str) -> None:
    """가용 전부를 거두거나 주문한다."""
    whole = rig.five()[0]
    if how == "deallocate":
        await rig.treasury.deallocate(BOT, whole)
        assert rig.five() == (0, 0, 0, 0, 0)
    elif how == "target_zero":
        await rig.treasury.update_budget(BOT, 0.0)
        assert rig.five() == (0, 0, 0, 0, 0)
    else:
        assert await rig.treasury.reserve_for_order(BOT, "whole", whole)
        assert rig.five() == (whole, 0, whole, 0, 0)
        assert rig.treasury.get_reservations(BOT) == {"whole": whole}


@pytest.mark.parametrize("how", ["deallocate", "order", "target_zero"])
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("currency", "budget", "orders"),
    [(KRW, 100_000.0, (44_700.0, 6_100.0)), (USD, 1_000.0, (178.106, 276.7582))],
)
async def test_the_whole_budget_is_taken_after_two_orders_are_released(
    db: Database,
    mode: TradingMode,
    currency: tuple[str, float],
    budget: float,
    orders: tuple[float, float],
    how: str,
) -> None:
    """고치기 전에는 가용이 끝자리만큼 모자라 거부된다."""
    rig = await Rig(db, mode, currency[0]).open(budget, budget)
    for amount in orders:
        order = with_fee(amount, currency[1])
        assert await rig.treasury.reserve_for_order(BOT, str(amount), order)
    for amount in orders:
        await rig.treasury.release_reservation(BOT, str(amount))
    await _take_all(rig, how)


@folded(how=["deallocate", "order", "target_zero"], mode=MODES, orders=SEQUENCES)
async def test_released_orders_leave_nothing_behind(
    db: Database, how: str, mode: TradingMode, orders: Any
) -> None:
    currency, budget, amounts, sequence = orders
    code, rate = currency
    rig = await Rig(db, mode, code).open(budget, budget)
    for name, amount in enumerate(amounts):
        assert await rig.treasury.reserve_for_order(
            BOT, str(name), with_fee(amount, rate)
        )
    for name in sequence:
        await rig.treasury.release_reservation(BOT, str(name))
        assert rig.available == counted(rig)
    assert rig.five() == (budget, budget, 0, 0, 0)
    assert await rig.row() == rig.five()
    await _take_all(rig, how)
    assert await rig.row() == rig.five()


@pytest.mark.parametrize(
    ("currency", "budget", "first", "second"),
    [
        ("USD", 1_000.0, 763.2471, 236.7529),
        ("USD", 5_000.0, 4_725.4629, 274.5371),
        ("KRW", 100_115.015, 70_080.5105, 30_034.5045),
    ],
)
async def test_the_second_of_two_orders_that_split_the_funds_is_taken(
    db: Database, currency: str, budget: float, first: float, second: float
) -> None:
    rig = await Rig(db, currency=currency).open(budget, budget)
    assert await rig.treasury.reserve_for_order(BOT, "first", first)
    had = rig.available
    assert had < second
    assert await rig.treasury.reserve_for_order(BOT, "second", second)
    assert rig.available == 0
    assert rig.treasury.get_reservations(BOT) == {"first": first, "second": had}
    assert rig.reserved == math.fsum([first, had])
    assert await rig.row() == rig.five()


@pytest.mark.parametrize("budget", [100_000_000_000.0, 1_000_000_000_000.0])
@pytest.mark.parametrize("mode", MODES)
async def test_a_large_budget_drained_to_a_small_order_is_still_counted(
    db: Database, mode: TradingMode, budget: float
) -> None:
    """할당의 반올림이 가용에 남아도 셈한 값 그대로이고, 재시작 뒤에도 다시 센다."""
    rig = await Rig(db, mode).open(budget, budget)
    held = with_fee(10_001.0, KRW[1])
    assert await rig.treasury.reserve_for_order(BOT, "held", held)
    await rig.treasury.deallocate(BOT, rig.available)
    assert rig.available == counted(rig)
    assert abs(rig.available) <= math.ulp(budget)

    await rig.restart()
    assert rig.treasury._drifted == set()
    await rig.treasury.release_reservation(BOT, "held")
    assert rig.available == counted(rig) == rig.five()[0]
    for amount in (3_333.0, 1_111.0):
        assert await rig.treasury.reserve_for_order(
            BOT, str(amount), with_fee(amount, KRW[1])
        )
    for amount in (3_333.0, 1_111.0):
        await rig.treasury.release_reservation(BOT, str(amount))
    assert rig.available == counted(rig) == rig.five()[0]
    await rig.treasury.deallocate(BOT, rig.available)
    assert rig.five() == (0, 0, 0, 0, 0)


async def test_a_thousand_orders_and_releases_leave_the_same_funds(
    db: Database,
) -> None:
    rig = await Rig(db, currency="USD").open(1_000.0, 1_000.0)
    amounts = [
        with_fee(1.0 + (step * 7_919 % 3_300_000) / 10_000, USD[1])
        for step in range(1_000)
    ]
    for step, amount in enumerate(amounts):
        assert await rig.treasury.reserve_for_order(BOT, str(step), amount)
        if step:
            await rig.treasury.release_reservation(BOT, str(step - 1))
    await rig.treasury.release_reservation(BOT, "999")
    assert rig.five() == (1_000.0, 1_000.0, 0, 0, 0)
    assert await rig.row() == rig.five()


# ── 허용 오차의 안 ──


async def _short_rig(db: Database, mode: TradingMode, currency: str) -> Rig:
    """가용과 미할당이 모두 ``HAVE`` 인 틀."""
    rig = await Rig(db, mode, currency).open(250_000.0, 150_000.0)
    assert await rig.treasury.reserve_for_order(BOT, "held", 50_000.0)
    return rig


@folded(
    mode=MODES,
    currency=["KRW", "USD"],
    short=[math.ulp(HAVE), *INSIDE],
    site=REFUSED,
)
async def test_a_request_short_within_the_slack_moves_what_there_is(
    db: Database, mode: TradingMode, currency: str, short: float, site: str
) -> None:
    rig = await _short_rig(db, mode, currency)
    logged = await rig.logged()
    attempt, _ = REFUSED[site]
    assert await attempt(rig, HAVE + short) is not False

    if site == "reserve":
        assert rig.five() == (150_000.0, 0, 150_000.0, 0, 0)
        assert rig.treasury.get_reservations(BOT) == {"held": 50_000.0, "ord": HAVE}
        assert await rig.logged() == logged
        idle = HAVE
    elif site in ("deallocate", "decrease"):
        assert rig.five() == (50_000.0, 0, 50_000.0, 0, 0)
        assert await rig.logged() == [*logged, ("deallocate", HAVE)]
        idle = 2 * HAVE
    else:
        into = OTHER if site == "increase" else BOT
        assert await rig.logged() == [*logged, ("allocate", HAVE)]
        if into == OTHER:
            assert rig.five(OTHER) == (HAVE, HAVE, 0, 0, 0)
            assert await rig.row(OTHER) == rig.five(OTHER)
        else:
            assert rig.five() == (250_000.0, 200_000.0, 50_000.0, 0, 0)
        idle = 0
    assert rig.treasury.unallocated == idle
    assert await rig.row() == rig.five()


@pytest.mark.parametrize("site", ["reserve", "deallocate", "allocate"])
async def test_the_sums_and_the_balance_widen_what_is_taken(
    db: Database, site: str
) -> None:
    """누적과 잔고가 1조면 100만 분의 1을 넘는 모자람도 허용 오차의 안이다."""
    large = 1e12
    rig = await Rig(db).open(large, large - HAVE)
    await db.execute(
        "UPDATE bot_budgets SET spent = ?, available = ?", (large - 2 * HAVE, HAVE)
    )
    await rig.boot()
    assert rig.available == rig.treasury.unallocated == HAVE
    short = 1e-5
    assert slack(HAVE) < short < slack(large)
    attempt, _ = REFUSED[site]
    assert await attempt(rig, HAVE + short) is not False
    if site == "allocate":
        assert rig.treasury.unallocated == 0
        assert (await rig.logged())[-1] == ("allocate", HAVE)
        return
    assert rig.available == 0
    if site == "reserve":
        assert rig.treasury.get_reservations(BOT) == {"ord": HAVE}
    else:
        assert (await rig.logged())[-1] == ("deallocate", HAVE)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("gap", [0.0, *INSIDE, *(-gap for gap in INSIDE)])
async def test_the_same_target_within_the_slack_changes_nothing(
    db: Database, mode: TradingMode, gap: float
) -> None:
    """운용 중인 봇도 같고, 미할당이 없어도 거부되지 않는다. 삭제 중은 거부된다."""
    rig = await Rig(db, mode).open(HAVE, HAVE)
    before = await rig.state()
    for status in ("stopped", "running"):
        rig.status = status
        await rig.treasury.update_budget(BOT, HAVE + gap)
        assert await rig.state() == before
    rig.status = "deleting"
    with pytest.raises(BotNotStoppedError):
        await rig.treasury.update_budget(BOT, HAVE + gap)
    assert await rig.state() == before


@pytest.fixture
async def desk(tmp_path: Path) -> AsyncIterator[BudgetRig]:
    """실제 결재의 검증기와 실행기를 잇는 틀. 봇 하나가 있다."""
    database = Database(str(tmp_path / "desk.db"))
    await database.connect()
    made = BudgetRig(database, tmp_path)
    try:
        await made.setup()
        made.wire()
        await made.create()
        yield made
    finally:
        await made.close()


@pytest.mark.parametrize("short", [*INSIDE, 1.1e-6, 1.0])
async def test_an_approved_budget_change_takes_the_unallocated_within_the_slack(
    desk: BudgetRig, short: float
) -> None:
    amount = 100_000
    had = amount - short
    await desk.treasury.set_account_balance(had)
    service = await _approvals(desk)
    params = {"bot_id": RUNNER, "account_id": ACCT, "amount": amount}
    asked = await _request(service, params)
    done = await asyncio.wait_for(service.approve(asked.id), 5)
    if short < SLACK:
        assert asked.reviews == []
        assert done.status == ApprovalStatus.APPROVED
        assert desk.treasury._allocated_of(RUNNER) == had
        assert desk.treasury.unallocated == 0
        return
    [review] = asked.reviews
    assert (review["result"], review["detail"]) == (
        "warn",
        f"미할당 잔액({had:,.0f}원) < 증액분(100,000원)",
    )
    assert done.status == ApprovalStatus.EXECUTION_FAILED
    assert desk.treasury.get_budget(RUNNER) is None
    assert desk.treasury.unallocated == had


@pytest.mark.parametrize("tracked", [True, False])
@pytest.mark.parametrize("mode", MODES)
async def test_an_order_for_all_the_funds_fills_without_a_warning(
    db: Database, caplog: pytest.LogCaptureFixture, mode: TradingMode, tracked: bool
) -> None:
    """모자람은 식에 남아 매도 대금에서 빠진다."""
    rig = await Rig(db, mode).open(HAVE, HAVE)
    want = HAVE + INSIDE[0]
    assert await rig.treasury.reserve_for_order(BOT, "buy", want)
    if tracked:
        await rig.track("buy", 1.0)
    with caplog.at_level(logging.WARNING, logger="ante.treasury.treasury"):
        await rig.fill("buy", 1.0, want, total=1.0 if tracked else None)
    assert caplog.records == []
    assert rig.five() == (HAVE, 0, 0, want, 0)

    await rig.fill("sell", 1.0, 1_000.0, side="sell")
    assert rig.available == math.fsum([HAVE, -want, 1_000.0]) < 1_000.0
    assert await rig.row() == rig.five()


@pytest.mark.parametrize("tracked", [True, False])
@pytest.mark.parametrize("over", [1.1e-6, 1.0])
async def test_an_order_short_by_more_than_the_slack_still_warns(
    db: Database, caplog: pytest.LogCaptureFixture, over: float, tracked: bool
) -> None:
    rig = await Rig(db).open(HAVE, HAVE)
    assert await rig.treasury.reserve_for_order(BOT, "buy", HAVE)
    if tracked:
        await rig.track("buy", 1.0)
    with caplog.at_level(logging.WARNING, logger="ante.treasury.treasury"):
        await rig.fill("buy", 1.0, HAVE + over, total=1.0 if tracked else None)
    [warned] = caplog.records
    assert "market_order_reserve_shortfall" in warned.getMessage()
    assert rig.available == math.fsum([HAVE, -(HAVE + over)]) < 0


async def test_deleting_a_live_bot_whose_funds_were_fitted_to_zero(
    db: Database,
) -> None:
    """0으로 본 가용은 미할당에 0으로 더해진다. 그 폭은 허용 오차 이하다."""
    rig = await Rig(db, TradingMode.LIVE).open(2 * HAVE, HAVE)
    want = HAVE + INSIDE[1]
    assert await rig.treasury.reserve_for_order(BOT, "buy", want)
    await rig.fill("buy", 1.0, want)
    raw = counted(rig) + rig.treasury.unallocated
    assert rig.available == 0
    assert await rig.treasury.release_budget(BOT) == HAVE
    assert 0 < abs(rig.treasury.unallocated - raw) <= SLACK
    await rig.treasury.sync_balance({"cash_d2": raw})
    assert rig.treasury.unallocated == raw


# ── 저장의 실패 ──

type Change = Callable[[Rig], Awaitable[object]]


async def _sell(rig: Rig) -> None:
    await rig.treasury._settle_fill(_event(rig, "sale", "sell", 33.3333))


async def _buy(rig: Rig) -> None:
    await rig.treasury._settle_fill(_event(rig, "a", "buy", 99.4321))


def _event(rig: Rig, order: str, side: str, price: float) -> Any:
    from ante.eventbus.events import OrderFilledEvent

    return OrderFilledEvent(
        account_id=rig.treasury.account_id,
        order_id=order,
        bot_id=BOT,
        side=side,
        symbol="005930",
        quantity=1.0,
        price=price,
        fill_dedup_key=f"{order}:1",
    )


CHANGES: dict[str, Change] = {
    "deallocate": lambda rig: rig.treasury.deallocate(BOT, rig.available + INSIDE[0]),
    "allocate": lambda rig: rig.treasury.allocate(
        BOT, rig.treasury.unallocated + INSIDE[0]
    ),
    "reserve": lambda rig: rig.treasury.reserve_for_order(
        BOT, "new", rig.available + INSIDE[0]
    ),
    "release": lambda rig: rig.treasury.release_reservation(BOT, "a"),
    "stop": lambda rig: rig.treasury.reclaim_bot_reservations(BOT),
    "buy": _buy,
    "sell": _sell,
}


FAILURES = [
    (change, statement)
    for change in CHANGES
    for statement in STATEMENTS
    if statement != "INSERT INTO treasury_transactions"
    or change not in ("reserve", "release", "stop")
]
"연산과, 그 트랜잭션이 지나는 문장."


@folded(mode=MODES, failure=FAILURES)
async def test_a_change_whose_save_fails_leaves_every_amount_as_it_was(
    db: Database, mode: TradingMode, failure: tuple[str, str]
) -> None:
    change, statement = failure
    rig = await Rig(db, mode, "USD").open(1_234.5678, 1_000.0001)
    for name, amount in (("a", 178.106), ("b", 276.7582), ("c", 1.201)):
        assert await rig.treasury.reserve_for_order(BOT, name, with_fee(amount, USD[1]))
    before = await rig.state()
    fault = Fault(db, statement)
    try:
        with pytest.raises(Exception, match="disk I/O error"):
            await CHANGES[change](rig)
    finally:
        fault.restore()
    assert fault.hits == 1
    assert await rig.state() == before


@pytest.mark.parametrize("statement", STATEMENTS)
async def test_a_failed_deallocation_puts_the_live_unallocated_back_exactly(
    db: Database, statement: str
) -> None:
    rig = await Rig(db, TradingMode.LIVE, "USD").open(100.1, 33.3333)
    await rig.fill("sale", 1.0, 5_000.0, side="sell")
    idle, moved = rig.treasury.unallocated, 3_000.3
    assert (idle + moved) - moved != idle
    fault = Fault(db, statement)
    try:
        with pytest.raises(sqlite3.OperationalError):
            await rig.treasury.deallocate(BOT, moved)
    finally:
        fault.restore()
    assert fault.hits == 1
    assert rig.treasury.unallocated == idle


@pytest.mark.parametrize("late", [12.3457, 77.7003, 210.0909, 301.4567])
async def test_a_failed_stop_overlapped_by_an_order_leaves_the_counted_funds(
    db: Database, late: float
) -> None:
    """정지의 저장을 붙든 사이에 건 예약은 남고, 되돌린 가용은 셈한 값이다."""
    rig = await Rig(db, currency="USD").open(1_000.0, 1_000.0)
    first = {"a": with_fee(178.106, USD[1]), "b": with_fee(276.7582, USD[1])}
    for name, amount in first.items():
        assert await rig.treasury.reserve_for_order(BOT, name, amount)
    held = HeldSave(db, fail=True)
    tasks: list[asyncio.Task[Any]] = []
    try:
        stop = asyncio.ensure_future(rig.treasury.reclaim_bot_reservations(BOT))
        tasks.append(stop)
        await until(held.entered.is_set)
        order = asyncio.ensure_future(rig.treasury.reserve_for_order(BOT, "c", late))
        tasks.append(order)
        await until(lambda: "c" in rig.treasury.get_reservations(BOT))
        held.gate.set()
        with pytest.raises(sqlite3.OperationalError):
            await asyncio.wait_for(stop, 5)
        assert await asyncio.wait_for(order, 5)
    finally:
        held.restore()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert rig.treasury.get_reservations(BOT) == {**first, "c": late}
    assert rig.available == counted(rig)
    assert rig.reserved == math.fsum([*first.values(), late])
    assert await rig.row() == rig.five()


# ── 누적의 끝자리 ──

TRIPS = [with_fee(1.0 + (n * 7_919 % 9_000_000) / 10_000, 0.0025) for n in range(1_000)]


@pytest.mark.parametrize("mode", MODES)
async def test_a_thousand_round_trips_of_an_allocation(
    db: Database, mode: TradingMode
) -> None:
    """가상은 처음과 같다. 실전은 한 번에 눈금 하나 이하이고 동기화가 지운다."""
    rig = await Rig(db, mode, "USD").open(1_000.1)
    start = rig.treasury.unallocated
    room = 0.0
    for amount in TRIPS:
        for change in (rig.treasury.allocate, rig.treasury.deallocate):
            before = rig.treasury.unallocated
            await change(BOT, amount)
            room += math.ulp(max(before, rig.treasury.unallocated))
    if mode is TradingMode.VIRTUAL:
        assert rig.treasury.unallocated == start
        return
    assert abs(rig.treasury.unallocated - start) <= room
    await rig.treasury.sync_balance({"cash_d2": 1_000.1})
    assert rig.treasury.unallocated == start


async def test_many_round_trips_of_a_live_bot(db: Database) -> None:
    """삭제는 봇의 돈과 미할당의 앞뒤 값 가운데 큰 것의 눈금 둘 이하다."""
    rig = await Rig(db, TradingMode.LIVE, "USD").open(1_000.1)
    start = rig.treasury.unallocated
    room = 0.0
    for amount in TRIPS[:300]:
        first = rig.treasury.unallocated
        await rig.treasury.allocate(BOT, amount)
        room += math.ulp(first)
        assert await rig.treasury.reserve_for_order(BOT, str(amount), amount / 3)
        held = rig.available + rig.reserved
        before = rig.treasury.unallocated
        await rig.treasury.release_budget(BOT)
        room += 2 * math.ulp(max(held, before, rig.treasury.unallocated))
        assert abs(rig.treasury.unallocated - start) <= room


@pytest.mark.parametrize("mode", MODES)
async def test_deleting_a_budget_that_is_only_in_the_store(
    db: Database, mode: TradingMode
) -> None:
    """가상은 산식의 값 그대로다. 실전은 전처럼 그 봇의 가용과 예약을 더한다."""
    rig = await Rig(db, mode).open(HAVE, 30_000.0)
    await db.execute(
        "INSERT INTO bot_budgets (bot_id, account_id, allocated, available, reserved, "
        "last_updated) SELECT ?, account_id, 5000, 4000, 1000, last_updated "
        "FROM bot_budgets",
        (OTHER,),
    )
    assert await rig.treasury.release_budget(OTHER) == 5_000.0
    added = 5_000.0 if mode is TradingMode.LIVE else 0.0
    assert rig.treasury.unallocated == 70_000.0 + added
    assert await rig.row(OTHER) is None


def _money(rig: Rig) -> Fraction:
    """봇의 돈과 미할당의 합."""
    treasury = rig.treasury
    held = [
        Fraction(b.available) + Fraction(b.reserved) for b in treasury._budgets.values()
    ]
    return sum(held, Fraction(treasury.unallocated))


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("sums", [10_000_000_000.0, 1_000_000_000_000.0])
async def test_the_rounding_of_the_sums_grows_with_the_fills_within_its_bound(
    db: Database, mode: TradingMode, sums: float
) -> None:
    """같은 금액의 왕복은 누적의 반올림이 늘 같은 쪽이라 끝자리가 자란다."""
    rig = await Rig(db, mode, "USD").open(20_000.0, 10_000.0)
    await db.execute("UPDATE bot_budgets SET spent = ?, returned = ?", (sums, sums))
    await rig.boot()
    price, fee = 187.4137, 3 * 187.4137 * USD[1]
    book, room = _money(rig), Fraction(0)
    gaps = []
    for step in range(400):
        for side in ("buy", "sell"):
            before = rig.five()
            await rig.fill(f"{side}-{step}", 3.0, price, side=side, commission=fee)
            if side == "buy":
                at, moved = 3, -Fraction(3.0 * price + fee)
            else:
                at, moved = 4, Fraction(3.0 * price - fee)
            book += moved
            room += Fraction(math.ulp(max(before[at], rig.five()[at])))
            gaps.append(abs(_money(rig) - book))
            assert gaps[-1] <= room
    assert rig.treasury._drifted == set()
    assert rig.available == counted(rig)
    assert gaps[-1] > 4 * gaps[len(gaps) // 8] > 0
    assert gaps[-1] > 8 * math.ulp(sums)


async def test_the_fit_to_zero_grows_with_the_deletions_within_its_bound(
    db: Database,
) -> None:
    """허용 오차만큼 모자란 봇의 삭제는 그 모자람을 미할당에서 빼지 않는다."""
    trips, budget = 100, 1_000.0
    rig = await Rig(db, TradingMode.LIVE).open(trips * budget)
    want = budget + INSIDE[1]
    book, room = _money(rig), Fraction(0)
    for step in range(trips):
        first = rig.treasury.unallocated
        await rig.treasury.allocate(BOT, budget)
        assert await rig.treasury.reserve_for_order(BOT, str(step), want)
        await rig.fill(str(step), 1.0, want)
        book -= Fraction(want)
        fitted = slack(*rig.five())
        await rig.treasury.release_budget(BOT)
        room += Fraction(fitted) + 2 * Fraction(math.ulp(first))
        assert 0 < _money(rig) - book <= room
    assert _money(rig) - book > trips * Fraction(INSIDE[0])


@pytest.mark.parametrize("currency", [KRW[0], USD[0]])
async def test_the_true_unallocated_may_be_refused_beside_large_sums(
    db: Database, currency: str
) -> None:
    """실전의 견줌은 봇의 누적을 모른다. 자금이 돌려준 값 그대로는 통과한다."""
    rig = await Rig(db, TradingMode.LIVE, currency).open(10_000_000.0, 5_000_000.0)
    await db.execute("UPDATE bot_budgets SET spent = 1e11, returned = 1e11")
    await rig.boot()
    await rig.fill("buy", 1.0, 66_884.5601)
    await rig.fill("sell", 1.0, 66_215.7145, side="sell")
    await rig.treasury.deallocate(BOT, rig.available)
    true, shown = 9_999_331.1544, rig.treasury.unallocated
    assert SLACK < true - shown <= 2 * math.ulp(1e11)
    before = await rig.state()
    with pytest.raises(TreasuryInsufficientUnallocatedError):
        await rig.treasury.allocate(OTHER, true)
    assert await rig.state() == before
    await rig.treasury.allocate(OTHER, shown)
    assert rig.five(OTHER) == (shown, shown, 0, 0, 0)
    assert rig.treasury.unallocated == 0


# ── 복원 ──


@dataclass(frozen=True)
class Drift:
    """저장된 가용과 예약에 더한 어긋남."""

    available: float
    reserved: float


NEAR = [0.0, 1e-11, -1e-11, 9e-7, -9e-7]
FAR = [1.1e-6, -1.1e-6, 500.0, -500.0]
DRIFTS = [
    Drift(gap if which != "reserved" else 0.0, gap if which != "available" else 0.0)
    for gap in (*NEAR, *FAR)
    for which in ("available", "reserved", "both")
]
OPEN = with_fee(70_000.0, KRW[1])


@folded(drift=DRIFTS)
async def test_a_stored_drift_is_kept_only_when_it_is_beyond_the_slack(
    db: Database, caplog: pytest.LogCaptureFixture, drift: Drift
) -> None:
    rig = await Rig(db).open(1_000_000.0, 500_000.0)
    assert await rig.treasury.reserve_for_order(BOT, "open", OPEN)
    await db.execute(
        "UPDATE bot_budgets SET available = available + ?, reserved = reserved + ?",
        (drift.available, drift.reserved),
    )
    stored = await rig.row()
    assert stored is not None
    with caplog.at_level(logging.WARNING, logger="ante.treasury.treasury"):
        await rig.boot()

    far = (abs(drift.available) > SLACK, abs(drift.reserved) > SLACK)
    exact = (counted(rig), OPEN)
    kept = tuple(stored[at + 1] if far[at] else exact[at] for at in (0, 1))
    assert (rig.available, rig.reserved) == kept
    warned = [r for r in caplog.records if "unattributed_reserved" in r.getMessage()]
    assert len(warned) == far[1]
    alone = [r.getMessage() for r in caplog.records if r not in warned]
    if far == (True, False):
        gap = rig.available - counted(rig)
        assert gap == pytest.approx(drift.available, abs=1e-9)
        assert alone == [f"drifted_available: bot=bot-a account=domestic gap={gap}"]
    else:
        assert alone == []
    assert await rig.row() == stored

    def gaps() -> tuple[float, float]:
        items = math.fsum(rig.treasury.get_reservations(BOT).values())
        return rig.available - counted(rig), rig.reserved - items

    def same_size(floor: bool = False) -> None:
        for at, gap in enumerate(gaps()):
            if not far[at]:
                assert gap == 0
            elif at == 1 and floor and drift.reserved < 0:
                assert gap <= 0
            else:
                wanted = (drift.available, drift.reserved)[at]
                assert gap == pytest.approx(wanted, abs=1e-9)

    same_size()
    for amount in (44_700.0, 6_100.0):
        assert await rig.treasury.reserve_for_order(
            BOT, str(amount), with_fee(amount, KRW[1])
        )
        same_size()
    await rig.treasury.release_reservation(BOT, str(44_700.0))
    same_size()
    await rig.fill(str(6_100.0), 1.0, 6_099.0, commission=0.91485)
    same_size()
    await rig.restart()
    same_size()
    await rig.treasury.allocate(BOT, 1_000.0)
    await rig.treasury.deallocate(BOT, 2_000.0)
    same_size()
    await rig.fill("sale", 1.0, 7_000.0, side="sell", commission=13.65)
    await rig.treasury.release_reservation(BOT, "open")
    same_size(floor=True)


@pytest.mark.parametrize(("times", "kept"), [(4, False), (12, True)])
async def test_the_slack_of_a_large_budget_is_eight_steps_of_its_sums(
    db: Database, times: int, kept: bool
) -> None:
    """누적이 크면 100만 분의 1을 넘는 끝자리도 다시 센다."""
    large = 100_000_000_000.0
    rig = await Rig(db).open(large, large)
    drift = times * math.ulp(large)
    assert drift > 10 * SLACK
    await db.execute("UPDATE bot_budgets SET available = available - ?", (drift,))
    await rig.boot()
    assert rig.available == (large - drift if kept else large)


async def test_a_bot_made_again_after_a_drift_is_counted(db: Database) -> None:
    rig = await Rig(db, currency="USD").open(1_000.0, 1_000.0)
    await db.execute(
        "UPDATE bot_budgets SET available = available - 500, reserved = 500"
    )
    await rig.boot()
    assert rig.five() == (1_000.0, 500.0, 500.0, 0, 0)
    await rig.treasury.release_budget(BOT)
    await rig.treasury.allocate(BOT, 1_000.0)
    for name, amount in (("a", 178.106), ("b", 276.7582)):
        assert await rig.treasury.reserve_for_order(BOT, name, with_fee(amount, USD[1]))
    for name in "ab":
        await rig.treasury.release_reservation(BOT, name)
    assert rig.five() == (1_000.0, 1_000.0, 0, 0, 0)


async def test_a_budget_made_over_a_leftover_reservation_counts_it(
    db: Database,
) -> None:
    """예산의 행 없이 남은 예약은 새 예산의 가용에서 빠지고, 풀면 할당액이 된다."""
    rig = await Rig(db).open(HAVE)
    await db.execute(
        "INSERT INTO treasury_reservations (order_id, bot_id, account_id, remaining) "
        "VALUES ('left', ?, ?, 1000)",
        (BOT, rig.treasury.account_id),
    )
    await rig.boot()
    await rig.treasury.allocate(BOT, 50_000.0)
    assert rig.five() == (50_000.0, 49_000.0, 1_000.0, 0, 0)
    assert await rig.row() == rig.five()
    await rig.treasury.release_reservation(BOT, "left")
    assert rig.five() == (50_000.0, 50_000.0, 0, 0, 0)
