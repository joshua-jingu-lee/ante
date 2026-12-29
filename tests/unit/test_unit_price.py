"""나눠 체결된 주문의 적힌 금액의 합은 증권사의 누적 금액과 같다 (#3989).

실제의 길(어댑터, 폴러, 추적기, 반영, 발행기, 자금, 룰)의 표와, 온전하지 않은 관측의
대가(스펙 broker-adapter/18 §5.5의 A부터 G)를 본다. 고치기 전의 값은
``fixtures/unit_price_before.json`` 이다.
"""

from __future__ import annotations

import json
from collections import Counter
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from ante.core.amounts import slack
from tests.unit._revised_rig import Revised, fresh, revised
from tests.unit._stop_limit_rig import Hands, hands, within
from tests.unit._unfit_rig import DAY, FREED, HELD, TOLD, place, polled, seen
from tests.unit._unit_price_rig import (
    ABROAD,
    BROKENS,
    BUY,
    ENTRY,
    HOME,
    KNOWN,
    ORDER_PRICE,
    PART,
    SELL,
    SHAPES,
    SIDES,
    STALE,
    STEPS,
    TABLE,
    WHOLES,
    Broken,
    Till,
    Whole,
    brokens,
    ledger,
    rules,
    virtuals,
    wholes,
)

__all__ = ["hands"]

BEFORE: dict[str, dict[str, Any]] = json.loads(TABLE.read_text())
FUNDED, CASH = Fraction(500_000), Fraction(1_000_000)


def near(actual: float, expected: Fraction | float, *terms: float) -> bool:
    """제품의 허용 오차 안에서 같은가. 체결분이 셋이라 세 배다."""
    width = slack(float(actual), float(expected), *terms)
    return abs(Fraction(actual) - Fraction(expected)) <= 3 * Fraction(width)


def total(trades: list[list[float]]) -> float:
    return float(sum(Fraction(q) * Fraction(p) for q, p in trades))


# ── V2와 V6. 온전한 관측 ──


def _by_hand(cell: Whole) -> dict[str, list[Fraction | float]]:
    """그 칸의 끝의 값을 실제의 금액에서 손으로 셈한 것."""
    count, paid = sum(cell.groups), sum(cell.prices)
    entry = Fraction(ENTRY) * Fraction(str(SIDES[cell.market].unit))
    if cell.side == BUY:
        five, held = [FUNDED, FUNDED - paid, 0, paid, 0], [count, paid / count, 0]
        left = CASH - FUNDED
    else:
        five, held = [FUNDED, FUNDED + paid, 0, 0, paid], [0, 0, paid - count * entry]
        left = CASH - FUNDED
    units = [amount / quantity for quantity, amount in cell.lots]
    return {
        "units": units,
        "five": five,
        "held": held,
        "tracked": [count, paid / count],
        "unallocated": [left],
    }


def _wrong(cell: Whole, row: dict[str, Any]) -> list[str]:
    hand, found = _by_hand(cell), []
    shown = {
        "units": [price for _, price in row["trades"]],
        "five": row["five"],
        "held": row["held"],
        "tracked": row["tracked"][:2],
        "unallocated": [row["unallocated"]],
    }
    for name, values in shown.items():
        width = float(CASH)
        pairs = zip(values, hand[name], strict=True)
        if not all(near(value, true, width) for value, true in pairs):
            found.append(f"{name}: {values} != {[float(v) for v in hand[name]]}")
    if [q for q, _ in row["trades"]] != list(cell.groups):
        found.append("수량")
    if row["events"] != row["trades"]:
        found.append("이벤트가 거래와 다르다")
    if row["tracked"][2] != "filled":
        found.append("끝나지 않았다")
    return found


async def test_whole_rows_book_what_the_broker_filled(tmp_path: Path) -> None:
    """국내와 해외, 매수와 매도, 가격의 꼴, 묶음, 재기동, 다시 보냄의 352칸."""
    async with ledger(tmp_path / "cells.db") as db:
        after = await wholes(db)
    assert len(after) == len(WHOLES) == 352
    assert after.keys() == BEFORE["whole"].keys()
    wrong = {c.name: found for c in WHOLES if (found := _wrong(c, after[c.name]))}
    assert wrong == {}
    split = [c for c in WHOLES if len(set(SHAPES[c.shape])) > 1 and len(c.groups) > 1]
    one = [c.name for c in WHOLES if c not in split]
    assert len(one) == 176
    assert [name for name in one if after[name] != BEFORE["whole"][name]] == []
    changed = [c for c in split if after[c.name] != BEFORE["whole"][c.name]]
    # 뒤의 묶음의 평균이 앞의 평균과 같은 칸만 그대로다
    assert all(_wrong(c, BEFORE["whole"][c.name]) for c in changed)
    assert not any(
        _wrong(c, BEFORE["whole"][c.name]) for c in split if c not in changed
    )


async def test_a_virtual_fill_is_kept_to_the_letter(tmp_path: Path) -> None:
    async with ledger(tmp_path / "cells.db") as db:
        assert await virtuals(db) == BEFORE["virtual"]


# ── V5. 룰의 판정 ──


async def test_the_rules_judge_by_what_was_really_paid(tmp_path: Path) -> None:
    """한도를 실제의 값의 앞뒤로 옮긴 판정. 실제로는 그 값 이상이면 통과다."""
    after, real = await rules(tmp_path), [step >= 0 for step in STEPS]
    assert after.keys() == BEFORE["rules"].keys()
    assert [name for name, passed in after.items() if passed != real] == []
    turned: Counter[str] = Counter()
    for name, passed in after.items():
        for old, new in zip(BEFORE["rules"][name], passed, strict=True):
            if old != new:
                turned[f"{name.split('/')[0]}: {'거부' if old else '통과'}로"] += 1
    assert turned == {
        "일일 손실: 거부로": 1,
        "일일 손실: 통과로": 1,
        "미실현 손실: 거부로": 3,
        "미실현 손실: 통과로": 4,
        "예산: 거부로": 2,
        "예산: 통과로": 3,
    }


# ── V4. 온전하지 않은 관측 ──


def _paid(cell: Broken) -> list[float]:
    """폴마다의 실제의 누적 금액."""
    prices = SHAPES[cell.shape]
    return [sum(prices[: at + 1]) for at in range(3)]


def _left(cell: Broken, paid: float) -> float:
    """실제의 금액으로 낸 봇의 돈(가용과 예약의 합)."""
    return float(FUNDED) + (-paid if cell.side == BUY else paid)


def _growths(cell: Broken, old: Any, new: Any) -> list[int]:
    """고치기 전보다 봇의 돈(가용과 예약의 합)이 더 남는 몫이 는 폴."""
    more = [
        sum(n[:2]) - sum(o[:2]) for o, n in zip(old["after"], new["after"], strict=True)
    ]
    return [
        at
        for at, (last, now) in enumerate(pairwise([0.0, *more]))
        if now > max(last, 0.0) + 1e-6
    ]


HELD_POLLS = 576
"보류되어 보유가 늦은 폴의 수. 모두 시장가다."
MORE = {
    "buy/limit/G": 25,
    "buy/limit/실제와 같아짐": 46,
    "buy/market/C(예약에 남음)": 27,
    "buy/market/G": 58,
    "buy/market/실제와 같아짐": 8,
    "sell/limit/C(주문가)": 27,
    "sell/limit/G": 96,
    "sell/limit/실제와 같아짐": 49,
    "sell/market/G": 58,
    "sell/market/실제와 같아짐": 11,
}
"봇의 돈이 고치기 전보다 더 남게 된 폴의 수와 까닭."


async def test_broken_amounts_leave_more_only_in_the_accepted_cells(
    tmp_path: Path,
) -> None:
    """고치기 전과 나란히 견준 768칸.

    봇의 돈이 고치기 전보다 더 남게 되는 폴은 넷뿐이다. 금액이 일부만 온 관측이
    있거나(G), 시장가의 매수를 보류해 그 몫이 예약에 남았거나(C), 지정가의 매도에서
    금액이 늘지 않은 관측을 주문가로 적었거나(C), 온전한 관측이 와서 실제와 같아졌다.
    G가 없으면 가용은 어느 폴에서도 실제의 금액으로 낸 것을 넘지 않는다.
    """
    async with ledger(tmp_path / "cells.db") as db:
        after = await brokens(db)
    before = BEFORE["broken"]
    assert after.keys() == before.keys() and len(after) == len(BROKENS) == 768
    outside, looser, off, held = [], [], [], 0
    counts: Counter[str] = Counter()
    for cell in BROKENS:
        old, new, paid = before[cell.name], after[cell.name], _paid(cell)
        assert all(price > 0 for _, price in new["trades"])
        for at in _growths(cell, old, new):
            money = sum(new["after"][at][:2])
            really = near(money, _left(cell, paid[at]))
            if PART in cell.seen[: at + 1]:
                why = "G"
            elif cell.seen[at] == KNOWN and really:
                why = "실제와 같아짐"
            elif (cell.side, cell.kind, cell.seen[at]) == (SELL, "limit", STALE):
                why = "C(주문가)"
            elif cell.side == BUY and new["after"][at][2] != at + 1.0:
                why = "C(예약에 남음)"
            else:
                why = "밖"
                outside.append((cell.name, at))
            counts[f"{cell.side}/{cell.kind}/{why}"] += 1
        for at, (available, reserved, quantity) in enumerate(new["after"]):
            whole = PART not in cell.seen[: at + 1]
            if whole and available > _left(cell, paid[at]) + 1e-6:
                looser.append((cell.name, at))
            count = at + 1.0 if cell.side == BUY else 2.0 - at
            if quantity != count:
                held += 1
                assert cell.kind == "market"
                assert set(cell.seen[: at + 1]) != {KNOWN}
                if cell.side == BUY:
                    last = new["after"][at - 1] if at else [500_000.0 - 3_600, 3_600.0]
                    assert [available, reserved] == last[:2]
        if cell.seen[-1] == KNOWN and not near(total(new["trades"]), paid[-1]):
            off.append(cell.name)
    assert (outside, looser, off) == ([], [], [])
    assert held == HELD_POLLS
    assert dict(sorted(counts.items())) == MORE


async def test_an_ordered_price_is_made_up_by_the_next_fill(tmp_path: Path) -> None:
    """B. 지정가의 매수와 매도, 국내와 해외. 뒤의 체결분이 차이를 메운다."""
    async with ledger(tmp_path / "b.db") as db:
        for number, (market, side) in enumerate(
            [(m, s) for m in (HOME, ABROAD) for s in (BUY, SELL)]
        ):
            till = Till(db, market, f"ordered-{number}")
            unit = till.at.unit
            limit = ORDER_PRICE[side] * unit
            await till.place(side, "limit", 3)
            till.at.show(side, 3, 1, 900.0 * unit)
            await till.poll()
            row = till.at.show(side, 3, 2, 0.0)
            row.update(ft_ccld_unpr3="0", tot_ccld_amt="")
            await till.poll()
            fills = await till.fills()
            assert fills[1] == [1.0, limit]
            assert near(total(fills), (900.0 + limit / unit) * unit)
            assert [n.title for n in till.notices].count(TOLD) == 1
            till.at.show(side, 3, 3, 2900.0 * unit)
            await till.poll()
            fills = await till.fills()
            assert near(total(fills), 2900.0 * unit)
            assert near(fills[2][1], 2000.0 * unit - limit)


async def test_a_whole_row_below_what_was_booked_is_ordered_again(
    tmp_path: Path,
) -> None:
    """B. 주문가로 적은 금액이 증권사의 누적 금액 이상이면 온전한 관측도 주문가다.

    금액을 모르는 4주 뒤에 5주 4623과 8주 7923이 온다. 끝의 체결분이 차이를 메운다.
    """
    async with ledger(tmp_path / "again.db") as db:
        till = Till(db, HOME, "again-1")
        await till.place(BUY, "limit", 8)
        till.at.show(BUY, 8, 4, 0.0)["tot_ccld_amt"] = ""
        await till.poll()
        for filled, amount in ((5, 4623.0), (8, 7923.0)):
            till.at.show(BUY, 8, filled, amount)
            await till.poll()
            assert till.tracker.held_fills(till.account) == []
        fills = await till.fills()
        assert fills == [[4.0, 1200.0], [1.0, 1200.0], [3.0, 641.0]]
        assert total(fills) == 7923.0


@pytest.mark.parametrize("kind", ["limit", "stop_limit"])
async def test_an_amount_that_did_not_grow_is_booked_at_the_order_price(
    hands: Hands, tmp_path: Path, kind: str
) -> None:
    """C. 지정가와 스톱지정가. 누적 수량이 그대로인 관측은 묻지 않는다."""
    async with fresh(tmp_path / "c.db", hands) as at:
        row = await place(at, kind)
        at.exchange.fill(2.0, 995.0)
        await at.poll()
        at.desk.forget()
        row["tot_ccld_amt"] = "1000"
        await at.poll()
        assert TOLD not in (await seen(at))["titles"]
        assert at.desk.tracker.held_fills("acc") == []
        row.update(tot_ccld_amt="1990", tot_ccld_qty="4")
        await at.poll()
        cell = await seen(at)
        assert cell["trades"] == [[2.0, 995.0], [2.0, 1000.0]]
        assert cell["titles"].count(TOLD) == 1


async def _none(at: Revised, hands: Hands) -> None:
    """그대로 둔다."""


async def _cancel(at: Revised, hands: Hands) -> None:
    await at.cancel()


async def _stop(at: Revised, hands: Hands) -> None:
    await at.desk.stop()


@pytest.mark.parametrize("side", [BUY, SELL])
@pytest.mark.parametrize("meanwhile", [_none, _cancel, _stop])
async def test_a_held_market_fill_ends_as_if_it_had_been_whole(
    hands: Hands, tmp_path: Path, side: str, meanwhile: Any
) -> None:
    """C. 시장가. 보류 중의 취소와 정지에서도 예약이 남고 온전한 행이 맞춘다."""
    ends = []
    for name in ("온전", "그대로"):
        async with fresh(tmp_path / f"{name}.db", hands) as at:
            row = await place(at, "market", side)
            at.exchange.fill(2.0, 995.0)
            await at.poll()
            before = await seen(at)
            at.exchange.fill(2.0, 1010.0)
            if name == "그대로":
                row["tot_ccld_amt"] = "1990"
            await at.poll()
            await meanwhile(at, hands)
            for _ in range(2):
                await polled(at)
            if name == "그대로":
                cell = await seen(at)
                assert HELD in cell["titles"]
                keys = ("trades", "holding", "available", "reserved")
                assert {k: cell[k] for k in keys} == {k: before[k] for k in keys}
                row["tot_ccld_amt"] = "4010"
            await at.poll()
            await at.poll()
            end = await seen(at)
            titles = end.pop("titles")
            assert (FREED in titles) is (name == "그대로")
            assert end["trades"] == [[2.0, 995.0], [2.0, 1010.0]]
            ends.append(end)
    assert ends[0] == ends[1]


async def test_a_held_market_fill_is_held_again_after_a_reboot(hands: Hands) -> None:
    at = Revised(await hands.boot(), hands.exchange)  # type: ignore[arg-type]
    row = await place(at, "market")
    at.exchange.fill(2.0, 995.0)
    await at.poll()
    at.exchange.fill(2.0, 1010.0)
    row["tot_ccld_amt"] = "1990"
    await at.poll()
    at.desk = await hands.reboot()
    await at.poll()
    assert len(at.desk.tracker.held_fills("acc")) == 1
    hands.clock.advance(DAY)
    await at.poll()
    await at.desk.treasury._release_expired_reservations()
    assert (await seen(at))["reserved"] > 0
    row["tot_ccld_amt"] = "4010"
    for _ in range(2):
        await at.poll()
    cell = await seen(at)
    assert cell["trades"] == [[2.0, 995.0], [2.0, 1010.0]]
    assert cell["holding"] == [4.0, 1002.5]
    assert at.desk.tracker.held_fills("acc") == []


async def test_an_amount_that_changed_alone_waits_for_the_next_fill(
    tmp_path: Path,
) -> None:
    """E. 다음 체결분에 들고, 전량 체결된 뒤이면 반영되지 않는다."""
    async with ledger(tmp_path / "e.db") as db:
        till = Till(db, HOME, "changed-1")
        await till.place(BUY, "limit", 2)
        for filled, amount in ((1, 900.0), (1, 910.0), (2, 1910.0), (2, 1950.0)):
            till.at.show(BUY, 2, filled, amount)
            await till.poll()
        assert await till.fills() == [[1.0, 900.0], [1.0, 1010.0]]


async def test_what_was_booked_before_stays_off(tmp_path: Path) -> None:
    """F. 고치기 전에 누적 평균으로 적힌 체결분은 그대로이고, 뒤의 체결분부터 맞다."""
    async with ledger(tmp_path / "f.db") as db:
        till = Till(db, HOME, "older-1")
        await till.place(BUY, "limit", 3)
        for filled, amount in ((1, 900.0), (2, 1900.0)):
            till.at.show(BUY, 3, filled, amount)
            await till.poll()
        await db.execute("UPDATE trades SET price = 950.0 WHERE price = 1000.0")
        await till.boot()
        till.at.show(BUY, 3, 3, 3000.0)
        await till.poll()
        assert await till.fills() == [[1.0, 900.0], [1.0, 950.0], [1.0, 1100.0]]


@pytest.mark.parametrize(
    ("side", "ordered", "units"),
    [(SELL, 800.0, (11_200.0, 1000.0)), (BUY, 1200.0, (1200.0, 1200.0))],
)
async def test_an_order_ordered_before_the_upgrade_is_made_up_once(
    tmp_path: Path, side: str, ordered: float, units: tuple[float, float]
) -> None:
    """F. 올리기 전에는 주문가로 적은 관측의 뒤에 누적 전체의 평균이 주문가로 남았다.

    100주 900 뒤의 1주가 그렇게 적힌 주문에 1000의 체결이 1주씩 온다. 매도는 첫 체결분이
    차이를 떠안고 그 뒤는 맞다(합은 10000 크다). 매수는 적은 금액이 증권사의 것을 넘어
    있어 넘지 않을 때까지 주문가로 적힌다(합이 크다).
    """
    async with ledger(tmp_path / "upgraded.db") as db:
        till = Till(db, HOME, "upgraded-1")
        await till.place(side, "limit", 103)
        till.at.show(side, 103, 100, 90_000.0)
        await till.poll()
        till.at.show(side, 103, 101, 0.0)["tot_ccld_amt"] = ""
        await till.poll()
        await db.execute("UPDATE order_tracker SET avg_fill_price = ?", (ordered,))
        await till.boot()
        for filled, amount in ((102, 92_000.0), (103, 93_000.0)):
            till.at.show(side, 103, filled, amount)
            await till.poll()
        fills = await till.fills()
        assert fills[:2] == [[100.0, 900.0], [1.0, ordered]]
        assert fills[2:] == [[1.0, unit] for unit in units]
        if side == SELL:
            assert total(fills) - 93_000.0 == 10_000.0
        else:
            assert total(fills) > 93_000.0


async def test_a_part_seen_before_the_upgrade_is_made_up_once(tmp_path: Path) -> None:
    """F. 올리기 앞의 마지막 관측에 금액이 400만 왔다. 다음 체결분이 1600이 된다."""
    async with ledger(tmp_path / "upgraded.db") as db:
        till = Till(db, HOME, "upgraded-2")
        await till.place(BUY, "limit", 103)
        for filled, amount in ((100, 90_000.0), (101, 90_400.0)):
            till.at.show(BUY, 103, filled, amount)
            await till.poll()
        older = 90_400.0 / 101
        await db.execute("UPDATE trades SET price = ? WHERE quantity = 1", (older,))
        await till.boot()
        for filled, amount in ((102, 92_000.0), (103, 93_000.0)):
            till.at.show(BUY, 103, filled, amount)
            await till.poll()
        fills = await till.fills()
        assert near(fills[2][1], 1600.0, 92_000.0) and near(fills[3][1], 1000.0, 93_000)
        assert near(total(fills) - 93_000.0, older - 400.0, 93_000.0)


@pytest.mark.parametrize("quantity", [10, 100, 300])
async def test_the_price_that_makes_up_grows_with_what_came_before(
    tmp_path: Path, quantity: int
) -> None:
    """B와 G. 900의 체결 1주의 단가가 앞의 수량에 비례해 멀어진다. 합은 맞다."""
    whole = 900.0 * (quantity + 1)
    async with ledger(tmp_path / "far.db") as db:
        for name, side, first, unit in (
            ("ordered", SELL, None, 900.0 + 100.0 * quantity),
            ("partly", BUY, 450.0 * quantity, 900.0 + 450.0 * quantity),
        ):
            till = Till(db, HOME, f"far-{name}")
            await till.place(side, "limit", quantity + 1)
            row = till.at.show(side, quantity + 1, quantity, first or 0.0)
            if first is None:
                row["tot_ccld_amt"] = ""
            await till.poll()
            till.at.show(side, quantity + 1, quantity + 1, whole)
            await till.poll()
            fills = await till.fills()
            assert near(fills[1][1], unit, whole) and near(total(fills), whole)


async def test_a_whole_market_row_below_what_was_booked_is_held(tmp_path: Path) -> None:
    """C. 반올림된 평균가만 온 300주 뒤의 온전한 전량. 보류와 예약이 남고 알린다."""
    async with ledger(tmp_path / "rounded.db") as db:
        till = Till(db, HOME, "rounded-1")
        await till.place(BUY, "market", 301)
        till.at.show(BUY, 301, 300, 0.0).update(tot_ccld_amt="", avg_prvs="101")
        await till.poll()
        before = await till.money()
        till.at.show(BUY, 301, 301, 300 * 100.5 + 100.0)
        for _ in range(3):
            await till.poll()
        assert await till.money() == before and before[1] > 0
        assert len(till.tracker.held_fills(till.account)) == 1
        assert [n.title for n in till.notices].count(HELD) == 1


async def test_a_held_whole_market_row_ends_with_the_bot(hands: Hands) -> None:
    """C. 증권사가 앞의 금액을 낮춰 고친 전량. 날이 지나도 남고 봇의 삭제로 끝난다."""
    at = await revised(hands)
    row = await place(at, "market")
    at.exchange.fill(5.0, 1000.0)
    await at.poll()
    at.exchange.fill(5.0, 500.0)
    row["tot_ccld_amt"] = "4900"
    for _ in range(3):
        await at.poll()
    hands.clock.advance(DAY)
    for _ in range(2):
        await at.poll()
    await at.desk.treasury._release_expired_reservations()
    cell = await seen(at)
    assert (cell["trades"], cell["status"]) == ([[5.0, 1000.0]], "partially_filled")
    assert cell["reserved"] > 0 and HELD in cell["titles"]
    assert len(at.desk.tracker.held_fills("acc")) == 1
    assert at.desk.manager is not None
    await within(at.desk.manager.delete_bot("bot-a"))
    assert at.desk.tracker.held_fills("acc") == [] and at.desk.reserved() == {}
    assert (await at.record()).status == "expired"


async def test_a_part_of_the_amount_is_made_up_by_the_next_fill(
    tmp_path: Path,
) -> None:
    """G. 합은 증권사가 준 금액과 같다. 차이는 다음 관측이 메우고, 마지막이면 남는다.

    고치기 전에는 합이 증권사가 준 금액과도 달랐다.
    """
    async with ledger(tmp_path / "g.db") as db:
        cells = [
            Broken(BUY, "limit", "뒤가 비싸다", (KNOWN, PART, KNOWN)),
            Broken(BUY, "limit", "뒤가 비싸다", (KNOWN, KNOWN, PART)),
        ]
        after = await brokens(db, cells)
    middle, last = (after[c.name]["trades"] for c in cells)
    assert middle == [[1.0, 900.0], [1.0, 500.0], [1.0, 1600.0]]
    assert last == [[1.0, 900.0], [1.0, 1000.0], [1.0, 550.0]]
    old = [BEFORE["broken"][c.name]["trades"] for c in cells]
    assert [total(t) for t in (middle, last)] == [3000.0, 2450.0]
    assert [round(total(t), 6) for t in old] == [2600.0, 2666.666667]
