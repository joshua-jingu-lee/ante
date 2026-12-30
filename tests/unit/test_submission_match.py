"""접수 여부를 모르는 주문과 이력의 행의 짝의 표 (#3945 V1, 스펙 18 §4.6).

행의 종류마다의 답은 손으로 적었고(``_submission_match_rig.KINDS``), 그것을 모두 섞는다.
"""

from __future__ import annotations

from itertools import combinations_with_replacement, permutations, product
from typing import Any

import pytest

from ante.broker.submission_match import NoticeKind, Terms, Unanswered, same_terms
from tests.unit._submission_match_rig import (
    DAY,
    F4,
    F10,
    HUH,
    KINDS,
    LATER,
    NEXT,
    TYPES,
    YES,
    ask,
    cells,
    orders_of,
    row,
)

OPEN = {"산 주문", "0으로 채운 원주문번호", "일부 거부"}
FAR = {"아는 번호", "다른 종목", "다른 방향"}
"끝의 알림이 싣지 않는 행의 종류."
BOTS = ("a", "aa", "ab", "aaa")


def test_the_table() -> None:
    combos = [c for n in range(3) for c in combinations_with_replacement(KINDS, n)]
    combos += [("전량 체결", "부분 체결", "체결됐고 표시를 모름"), ("전량 체결",) * 3]
    seen = 0
    for kinds, kind, side in product(combos, TYPES, ("buy", "sell")):
        rows, known = cells(kinds, kind, side)
        for bots, today, touched in product(BOTS, (DAY, NEXT, LATER), (False, True)):
            seen += 1
            orders = orders_of(bots, kind, side)
            changed = [Terms(DAY, "005930", side, 10.0, 7.0, 3.0)] if touched else []
            got = ask(orders, rows, today, known=known, changed=changed)
            over = today != DAY
            answers = [
                HUH
                if touched and not over and name in OPEN
                else KINDS[name][2 if over else 1]
                for name in kinds
            ]
            n, m = answers.count(YES), len(orders)
            crowd = n > m or (n and len(set(bots)) > 1)
            where = (kinds, kind, side, bots, today, touched)
            if HUH in answers:
                want, ended, told = 0, 0, [NoticeKind.UNCLEAR] * over
            elif crowd:
                want = min(n, m) if over else 0
                ended, told = (m - want if over else 0), [NoticeKind.SEVERAL]
            else:
                want, ended, told = n, (m - n if over else 0), []
            told = told + [NoticeKind.NOT_FOUND] * ended
            taken = {r.number for _, r in got.attached}
            near = {f"00{i + 71}" for i, k in enumerate(kinds) if k not in FAR} - taken
            for what, _, left in got.notices:
                if what is NoticeKind.NOT_FOUND:
                    assert {r.number for r in left} == near, where
            assert (len(got.attached), len(got.ended)) == (want, ended), where
            assert [k for k, _, _ in got.notices] == told, where
            assert [o for o, _ in got.attached] == orders[:want], where
            assert got.ended == orders[want:] * over * (HUH not in answers), where
            numbers = [r.number for _, r in got.attached]
            assert len(set(numbers)) == want, where
            if crowd and over and HUH not in answers:
                paid = [r.filled for _, r in got.attached]
                every = sorted(
                    (
                        10.0 if "전량" in k else 4.0
                        for k, a in zip(kinds, answers)
                        if a == YES
                    ),
                    reverse=side == "buy",
                )
                assert paid == every[:want], where
    assert seen > 40_000


@pytest.mark.parametrize("bots", BOTS)
@pytest.mark.parametrize("today", [DAY, NEXT, LATER])
def test_a_list_that_is_not_whole_decides_nothing(bots: str, today: str) -> None:
    sent = Terms(DAY, "005930", "buy", 10.0, 1.0)
    for name in (None, *KINDS):
        rows, known = cells((name,) if name else (), "limit", "buy")
        orders = orders_of(bots, "limit", "buy")
        undated = [*rows, row("99", date=DAY, dated=False, symbol="000660")]
        for given in (
            {"whole": False},
            {"nameless": [None]},
            {"nameless": ["5930"]},
            {"sending": [sent]},
        ):
            got = ask(orders, rows, today, known=known, **given)
            assert got.attached == got.ended == got.notices == [], (name, given)
        got = ask(orders, undated, today, known=known)
        assert got.attached == got.ended == []
        other = {
            "nameless": ["000660"],
            "sending": [Terms(DAY, "005930", "sell", 10.0)],
        }
        assert ask(orders, rows, today, known=known, **other) == ask(
            orders, rows, today, known=known
        )


def test_the_left_rows_are_told() -> None:
    left = [
        row("71", order_price=99.0, **F4),
        row("72", rejected_quantity=10.0),
        row("73", quantity=11.0),
        row("74", unread=("symbol",)),
        row("75", original_order_id="5", **F10),
        row("76", original_order_id="5", cancelled=True),
    ]
    other = [
        row("81", symbol="000660"),
        row("82", side="sell"),
        row("83", original_order_id="5", symbol="000660"),
    ]
    got = ask(orders_of("a", "limit", "buy"), [*left, *other], NEXT)
    [(kind, _, rows)] = got.notices
    assert kind is NoticeKind.NOT_FOUND
    assert [r.number for r in rows] == ["71", "72", "73", "74", "75", "76"]


def decided(orders: list[Unanswered], rows: list[Any], today: str) -> tuple[int, int]:
    """붙은 수와 끝난 수."""
    got = ask(orders, rows, today)
    return len(got.attached), len(got.ended)


NOTHING = (0, 0)


# ── 가를 수 없는 행의 칸마다 ──


def test_a_row_that_fits_two_orders_with_other_terms_is_unclear() -> None:
    limit, market = orders_of("a", "limit", "buy"), orders_of("a", "market", "buy")
    rows = [row("71", **F4)]
    for today in (DAY, NEXT):
        assert decided([*limit, *market], rows, today) == NOTHING
        assert decided(limit, rows, today) == (1, 0)
    got = ask([*limit, *market], rows, NEXT)
    assert [kind for kind, _, _ in got.notices] == [NoticeKind.UNCLEAR] * 2


ORDERS = {
    "지정가 100": ("limit", 100.0, None),
    "지정가 101": ("limit", 101.0, None),
    "시장가": ("market", None, None),
    "스톱지정가": ("stop_limit", 100.0, 90.0),
    "다른 스톱지정가": ("stop_limit", 100.0, 80.0),
    "가격이 빈 지정가": ("limit", None, None),
}


def fits(name: str, price: float | None, stop: float | None) -> bool | None:
    """주문가와 조건 가격만 다른 행이 그 주문의 것인지. 따로 적은 답이다."""
    kind, sent, sent_stop = ORDERS[name]
    if stop is not None and stop != sent_stop:
        return False
    if name == "가격이 빈 지정가":
        return None
    if kind == "market":
        return True
    return None if price is None else price == sent


def test_two_orders_with_other_terms_share_no_row() -> None:
    """한 주문의 것이 아님이 분명할 때만 그 행은 다른 주문의 것이다."""
    cells_, shared = 0, 0
    for first, second in permutations(ORDERS, 2):
        both = [
            Unanswered(
                f"o{i}",
                "a",
                ORDERS[n][0],
                Terms(DAY, "005930", "buy", 10.0, *ORDERS[n][1:]),
            )
            for i, n in enumerate((first, second))
        ]
        for price, stop, filled, today in product(
            (None, 100.0, 101.0), (None, 90.0, 80.0), (0.0, 4.0, 10.0), (DAY, NEXT)
        ):
            cells_ += 1
            seen = row("71", order_price=price, stop_price=stop, filled_quantity=filled)
            answers = [fits(n, price, stop) for n in (first, second)]
            got = ask(both, [seen], today)
            where = (first, second, price, stop, filled, today)
            counted = today == DAY or filled > 0
            alone = True in answers and answers.count(False) == 1
            want = [both[answers.index(True)]] if counted and alone else []
            assert [o for o, _ in got.attached] == want, where
            free = [
                order
                for order, name, answer in zip(both, (first, second), answers)
                if name != "가격이 빈 지정가" and (answer is False or not counted)
            ]
            assert got.ended == (free if today == NEXT else []), where
            shared += counted and False not in answers
    assert cells_ == 30 * 54
    assert shared > 100


def test_orders_sent_in_the_same_form_are_the_same() -> None:
    """종목의 표기와 잘려 나갈 수량이 달라도 증권사에는 같은 주문이다."""
    both = [
        Unanswered("o0", "a", "market", Terms(DAY, "5930", "buy", 10.4)),
        Unanswered("o1", "a", "market", Terms(DAY, "005930", "buy", 10.0, 7.0)),
    ]
    for today, ended in ((DAY, 0), (NEXT, 1)):
        assert decided(both, [row("71", "market", **F4)], today) == (1, ended)


def test_a_refused_row_with_a_fill_is_unclear() -> None:
    rows = [row("71", rejected_quantity=10.0, **F4)]
    for today in (DAY, NEXT):
        assert decided(orders_of("a", "limit", "buy"), rows, today) == NOTHING


def test_several_rows_without_an_amount_are_unclear() -> None:
    """차례를 정할 것이 없으면(행이 하나) 금액을 몰라도 붙는다."""
    rows = [row("71", **F4), row("72", **{**F4, "price": 0.0})]
    for bots in ("a", "ab"):
        orders = orders_of(bots, "limit", "buy")
        assert decided(orders, rows, NEXT) == NOTHING
        [(kind, told, seen)] = ask(orders, rows, NEXT).notices
        assert (kind, told, len(seen)) == (NoticeKind.UNCLEAR, orders, 2)
        assert decided(orders, rows[1:], NEXT) == (1, len(bots) - 1)
    assert decided(orders_of("aa", "limit", "buy"), rows, NEXT) == (2, 0)


@pytest.mark.parametrize("kind", ["limit", "stop_limit"])
def test_a_row_without_an_ordered_price_is_unclear_for_a_limit(kind: str) -> None:
    """사람의 시장가의 행일 수 있으나 이력의 행에 유형의 칸이 없다."""
    orders = orders_of("a", kind, "buy")
    for price, today in product((None, 0.0), (DAY, NEXT)):
        filled = row("71", kind, order_price=price, **F4)
        assert decided(orders, [filled], today) == NOTHING
    empty = row("71", kind, order_price=None)
    assert decided(orders, [empty], NEXT) == (0, 1)


# ── 정하고 넘어가는 것 ──


def test_unconfirmed_the_shape_of_a_refused_row() -> None:
    orders = orders_of("a", "limit", "buy")
    assert decided(orders, [row("71", rejected_quantity=None)], DAY) == NOTHING
    assert decided(orders, [row("71", rejected_quantity=10.0)], DAY) == NOTHING
    assert decided(orders, [row("71", rejected_quantity=4.0)], DAY) == (1, 0)


def test_unconfirmed_the_shape_of_a_cancelling_row() -> None:
    orders, plain = orders_of("a", "limit", "buy"), [row("71")]
    for over in ({"cancelled": None}, {"cancelled": True}, {"original_order_id": "5"}):
        assert decided(orders, [row("71", **over)], DAY) == NOTHING
    sent = Terms(DAY, "005930", "buy", 10.0, 7.0, 3.0)
    assert ask(orders, plain, DAY, changed=[sent]).attached == []
    for other in (
        Terms(NEXT, "005930", "buy", 10.0),
        Terms(DAY, "000660", "buy", 10.0),
        Terms(DAY, "005930", "sell", 10.0),
        Terms(DAY, "005930", "buy", 11.0),
    ):
        assert len(ask(orders, plain, DAY, changed=[other]).attached) == 1


def test_unconfirmed_when_a_new_order_appears() -> None:
    """그날에는 행이 없다는 것으로 아무것도 정하지 않는다."""
    got = ask(orders_of("a", "limit", "buy"), [], DAY)
    assert got.attached == got.ended == got.notices == []


def test_unconfirmed_whether_the_next_day_has_every_order() -> None:
    """온전한 목록이면 있다고 본다. 없으면 끝내고 알린다."""
    orders = orders_of("a", "limit", "buy")
    for today in (NEXT, LATER):
        got = ask(orders, [], today)
        assert got.ended == orders
        assert got.notices == [(NoticeKind.NOT_FOUND, orders, [])]
        assert ask(orders, [], today, whole=False).ended == []


@pytest.mark.parametrize(
    "over", [{"quantity": 9.0}, {"order_price": 99.0}, {"order_price": 101.0}]
)
def test_unconfirmed_whether_the_values_come_back_as_sent(over: Any) -> None:
    """같을 때만 붙인다. 끝의 알림이 남은 행을 싣는다."""
    left = row("71", **{**F4, **over})
    got = ask(orders_of("a", "limit", "buy"), [left], NEXT)
    assert got.attached == []
    [(kind, _, rows)] = got.notices
    assert (kind, rows) == (NoticeKind.NOT_FOUND, [left])


# ── 가격 ──


def test_the_price_of_a_market_order_is_never_compared() -> None:
    """부르는 쪽이 가격을 비우지 않고 넘겨도 같다."""
    terms = Terms(DAY, "005930", "buy", 10.0, 55.0)
    given = [Unanswered("o0", "a", "market", terms)]
    for price in (None, 0.0, 100.0):
        assert decided(given, [row("71", "market", order_price=price)], DAY) == (1, 0)
    assert decided([Unanswered("o0", "a", "limit", terms)], [row("71")], DAY) == NOTHING


def test_a_limit_order_without_a_price_decides_nothing() -> None:
    orders = [Unanswered("o0", "a", "limit", Terms(DAY, "005930", "buy", 10.0))]
    for rows, today in product(([], [row("71", **F4)]), (DAY, NEXT)):
        assert decided(orders, rows, today) == NOTHING


def test_the_price_is_the_sent_one_or_its_whole_part() -> None:
    """국내는 정수로 잘라 보내고 해외는 그대로 보낸다."""
    sent = Terms(DAY, "AAPL", "buy", 1.0, 10.9)
    for price, same in ((10.9, True), (10.0, True), (10.1, False), (11.0, False)):
        assert same_terms(Terms(DAY, "AAPL", "buy", 1.0, price), sent) is same


def test_unread_is_not_different() -> None:
    sent = Terms(DAY, "005930", "buy", 10.0)
    assert same_terms(Terms(None, "005930", "buy", 10.0), sent) is None
    assert same_terms(Terms(None, "000660", "buy", 10.0), sent) is False


def test_an_order_of_another_day_decides_nothing() -> None:
    """물은 날의 목록은 다른 날에 보낸 주문을 말하지 않는다."""
    orders = orders_of("a", "limit", "buy")
    for rows, today in product(([], [row("71", **F4)]), (NEXT, LATER)):
        got = ask(orders, rows, today, day=NEXT)
        assert got.attached == got.ended == got.notices == []
