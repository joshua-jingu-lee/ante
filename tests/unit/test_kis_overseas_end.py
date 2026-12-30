"""해외의 주문이 「취소로 끝났다」의 판정 (#3965, 스펙 broker-adapter/09).

기대는 스펙의 조건 일곱의 글에서 손으로 적은 닫힌 목록이다. 행은 실제로 읽는 함수가
만들고, 격자는 한 테스트 안에서 돈다.
"""

from __future__ import annotations

import itertools
import math
from collections import Counter
from typing import Any

import pytest

from ante.broker.kis_overseas_end import cancel_ended
from ante.broker.kis_response import KISOverseasOrderRow
from tests.unit.kis_overseas_orders import fill_row

ORDER, OTHER, CANCEL, CHANGE = "0000000001", "0000000002", "0000000008", "0000000009"
BY = {"8"}
"``CANCEL`` 이 근거일 때의 답. 앞의 0을 뗀 번호다."
DONE, SENT, REFUSED = "완료", "전송", "거부"
GONE = "없는 칸"
WHY = "주문 가능 수량을 넘었다"
LOCAL = ("20261227", "20261228", "20261229", "20261230")
KOREAN = ("20261228", "20261229", "20261230", "20261231")
"전날, 주문의 날, 다음 날, 두 날 뒤. 한국의 날짜로 적히면 모두 하루씩 뒤다."


def row(number: str, **cells: Any) -> KISOverseasOrderRow:
    """행 하나. ``GONE`` 인 칸은 응답에 없다."""
    made = fill_row(
        number,
        10,
        cells.pop("filled", 0),
        cells.pop("left", 0),
        **{
            "orgn_odno": "",
            "prcs_stat_name": DONE,
            "rjct_rson": "",
            **cells,
        },
    )
    found = KISOverseasOrderRow.from_row({k: v for k, v in made.items() if v != GONE})
    assert found is not None
    return found


def cancel(**cells: Any) -> KISOverseasOrderRow:
    given = {"rvse_cncl_dvsn": "02", "orgn_odno": ORDER, **cells}
    return row(CANCEL, **given)


def change(**cells: Any) -> KISOverseasOrderRow:
    given = {"rvse_cncl_dvsn": "01", "orgn_odno": ORDER, "left": 10, **cells}
    return row(CHANGE, **given)


KINDS = {
    "신규(00)": {"rvse_cncl_dvsn": "00"},
    "신규(빈 글)": {"rvse_cncl_dvsn": ""},
    "정정": {"rvse_cncl_dvsn": "01"},
    "취소": {"rvse_cncl_dvsn": "02"},
    "구분이 없음": {"rvse_cncl_dvsn": GONE},
}
ORIGINALS = {"비었다": "", "있다": OTHER, "없는 칸": GONE}
LEFTS = {"0": 0, "남았다": 5}
FILLS = {"없음": 0, "일부": 4, "전부": 10}
STATES = {
    "완료": DONE,
    "거부": REFUSED,
    "전송": SENT,
    "빈 글": "",
    "모르는 글": "접수",
    "없음": GONE,
}
REASONS = {"비었다": "", "있다": WHY, "없는 칸": GONE}
CANCELS = (
    "없음",
    "완료",
    "전송",
    "거부",
    "거부사유가 있음",
    "거부사유가 없는 칸",
    "다른 번호",
    "전날",
    "다음 날",
    "두 날 뒤",
    "완료와 거부의 두 행",
    "거부와 완료의 두 행",
    "완료와 전송의 두 행",
    "완료와 거부사유의 두 행",
    "완료와 다른 주문을 가리키는 두 행",
    "완료와 정정의 두 행",
    "완료의 같은 행이 둘",
    "거부된 다른 번호와 완료",
)
REUSED = ("없음", "전날에", "다음 날에")
CHANGES = ("없음", "완료", "전송", "거부", "구분을 모름")
TWINS = ("하나", "같은 행이 둘", "다른 행이 둘")
DAYS = {"현지": LOCAL, "한국": KOREAN}

ENDED = {
    "구분": ("신규(00)", "신규(빈 글)"),
    "원주문번호": ("비었다",),
    "남은 수량": ("0",),
    "체결": ("없음", "일부"),
    "상태명": ("완료",),
    "거부사유": ("비었다",),
    "취소의 행": ("완료", "완료의 같은 행이 둘", "거부된 다른 번호와 완료"),
    "정정의 행": ("없음", "거부"),
    "같은 번호": ("하나", "같은 행이 둘"),
    "날짜": ("현지", "한국"),
}
"""취소인 칸의 전부. 축마다 이 값들이고, 하나라도 다르면 취소가 아니다.

다른 날의 같은 번호의 행이 있는지는 판정을 바꾸지 않는다."""


def _cancels(days: tuple[str, ...]) -> dict[str, list[KISOverseasOrderRow]]:
    before, day, after, later = days
    return {
        "없음": [],
        "완료": [cancel(ord_dt=day)],
        "전송": [cancel(ord_dt=day, prcs_stat_name=SENT)],
        "거부": [cancel(ord_dt=day, prcs_stat_name=REFUSED)],
        "거부사유가 있음": [cancel(ord_dt=day, rjct_rson=WHY)],
        "거부사유가 없는 칸": [cancel(ord_dt=day, rjct_rson=GONE)],
        "다른 번호": [cancel(ord_dt=day, orgn_odno=OTHER)],
        "전날": [cancel(ord_dt=before)],
        "다음 날": [cancel(ord_dt=after)],
        "두 날 뒤": [cancel(ord_dt=later)],
        "완료와 거부의 두 행": [
            cancel(ord_dt=day),
            cancel(ord_dt=day, prcs_stat_name=REFUSED),
        ],
        "거부와 완료의 두 행": [
            cancel(ord_dt=day, prcs_stat_name=REFUSED),
            cancel(ord_dt=day),
        ],
        "완료와 전송의 두 행": [
            cancel(ord_dt=day),
            cancel(ord_dt=day, prcs_stat_name=SENT),
        ],
        "완료와 거부사유의 두 행": [
            cancel(ord_dt=day),
            cancel(ord_dt=day, rjct_rson=WHY),
        ],
        "완료와 다른 주문을 가리키는 두 행": [
            cancel(ord_dt=day),
            cancel(ord_dt=day, orgn_odno=OTHER),
        ],
        "완료와 정정의 두 행": [
            cancel(ord_dt=day),
            cancel(ord_dt=day, rvse_cncl_dvsn="01", orgn_odno=OTHER),
        ],
        "완료의 같은 행이 둘": [cancel(ord_dt=day), cancel(ord_dt=day)],
        "거부된 다른 번호와 완료": [
            row(
                "0000000007",
                ord_dt=day,
                rvse_cncl_dvsn="02",
                orgn_odno=ORDER,
                prcs_stat_name=REFUSED,
                rjct_rson=WHY,
            ),
            cancel(ord_dt=day),
        ],
    }


def _changes(day: str) -> dict[str, list[KISOverseasOrderRow]]:
    return {
        "없음": [],
        "완료": [change(ord_dt=day)],
        "전송": [change(ord_dt=day, prcs_stat_name=SENT)],
        "거부": [change(ord_dt=day, prcs_stat_name=REFUSED)],
        "구분을 모름": [change(ord_dt=day, rvse_cncl_dvsn=GONE)],
    }


def test_the_grid_of_the_seven_conditions() -> None:
    """모든 칸의 판정이 손으로 적은 목록과 같다."""
    wrong: list[tuple[str, ...]] = []
    tally: Counter[bool] = Counter()
    for basis, days in DAYS.items():
        cancels, changes = _cancels(days), _changes(days[1])
        for kind, original, left, filled, state, reason in itertools.product(
            KINDS, ORIGINALS, LEFTS, FILLS, STATES, REASONS
        ):
            order = row(
                ORDER,
                ord_dt=days[1],
                orgn_odno=ORIGINALS[original],
                left=LEFTS[left],
                filled=FILLS[filled],
                prcs_stat_name=STATES[state],
                rjct_rson=REASONS[reason],
                **KINDS[kind],
            )
            open_twin = row(
                ORDER,
                ord_dt=days[1],
                left=10 - FILLS[filled],
                filled=FILLS[filled],
                prcs_stat_name=SENT,
            )
            reused = {
                "없음": [],
                "전날에": [row(ORDER, ord_dt=days[0])],
                "다음 날에": [row(ORDER, ord_dt=days[2])],
            }
            twins = {"하나": [], "같은 행이 둘": [order], "다른 행이 둘": [open_twin]}
            for sent, changed, twin, again in itertools.product(
                CANCELS, CHANGES, TWINS, REUSED
            ):
                cell = (kind, original, left, filled, state, reason)
                cell += (sent, changed, twin, basis)
                rows = [*twins[twin], order, *cancels[sent], *changes[changed]]
                rows += reused[again]
                expected = all(
                    value in allowed
                    for value, allowed in zip(cell, ENDED.values(), strict=True)
                )
                found = cancel_ended(order, rows)
                tally[bool(found)] += 1
                if found != (BY if expected else set()):
                    wrong.append((*cell, again))
    assert wrong[:5] == []
    assert tally == {True: 288, False: 2_624_400 - 288}


NAMED: dict[str, tuple[dict[str, Any], list[KISOverseasOrderRow]]] = {
    "가: 정정의 행": ({"rvse_cncl_dvsn": "01"}, [cancel()]),
    "가: 취소의 행": ({"rvse_cncl_dvsn": "02"}, [cancel()]),
    "가: 원주문번호가 있다": ({"orgn_odno": OTHER}, [cancel()]),
    "나: 남은 수량이 있다": ({"left": 1}, [cancel()]),
    "다: 전부 체결됐다": ({"filled": 10}, [cancel()]),
    "라: 취소의 행이 없다": ({}, []),
    "라: 취소를 전송했다": ({}, [cancel(prcs_stat_name=SENT)]),
    "라: 취소가 거부됐다": ({}, [cancel(prcs_stat_name=REFUSED)]),
    "라: 취소의 거부사유가 있다": ({}, [cancel(rjct_rson=WHY)]),
    "라: 다른 주문의 취소다": ({}, [cancel(orgn_odno=OTHER)]),
    "라: 두 날 뒤의 취소다": ({}, [cancel(ord_dt="20261230")]),
    "마: 거부사유가 있다": ({"rjct_rson": WHY}, [cancel()]),
    "마: 상태명이 거부다": ({"prcs_stat_name": REFUSED}, [cancel()]),
    "바: 상태명이 전송이다": ({"prcs_stat_name": SENT}, [cancel()]),
    "바: 상태명이 빈 글이고 나머지 여섯은 찼다": ({"prcs_stat_name": ""}, [cancel()]),
    "바: 상태명이 모르는 글이고 나머지 여섯은 찼다": (
        {"prcs_stat_name": "접수"},
        [cancel()],
    ),
    "바: 상태명이 없고 나머지 여섯은 찼다": ({"prcs_stat_name": GONE}, [cancel()]),
    "사: 정정의 행이 있다": ({}, [cancel(), change()]),
}


@pytest.mark.parametrize("name", NAMED)
def test_one_missed_condition_is_not_a_cancel(name: str) -> None:
    cells, others = NAMED[name]
    whole = row(ORDER)
    assert cancel_ended(whole, [whole, cancel()]) == BY
    order = row(ORDER, **cells)
    assert not cancel_ended(order, [order, *others])


def test_the_early_answer_of_the_broker_is_the_accepted_trade_off() -> None:
    """스펙의 대가의 첫째. 증권사가 끝나기 앞에 끝난 것으로 적으면 취소로 읽는다."""
    alive = row(ORDER, filled=4, left=0)
    assert cancel_ended(alive, [alive, cancel()]) == BY


@pytest.mark.parametrize(
    ("original", "ended"),
    [
        ("1", True),
        (" 0000000001 ", True),
        ("0000000010", False),
        ("", False),
        ("0000000000", False),
    ],
)
def test_the_numbers_are_compared_without_the_leading_zeros(
    original: str, ended: bool
) -> None:
    order = row(ORDER)
    assert cancel_ended(order, [order, cancel(orgn_odno=original)]) == (
        BY if ended else set()
    )
    changed = change(orgn_odno=original)
    assert cancel_ended(order, [order, cancel(), changed]) == (set() if ended else BY)


@pytest.mark.parametrize(
    ("day", "of_cancel", "ended"),
    [
        ("20261231", "20261231", True),
        ("20261231", "20270101", False),
        ("20280228", "20280229", False),
        ("20261130", "20261231", False),
        ("20270101", "20261231", False),
    ],
)
def test_only_the_cancel_of_the_same_date_counts(
    day: str, of_cancel: str, ended: bool
) -> None:
    order = row(ORDER, ord_dt=day)
    assert cancel_ended(order, [order, cancel(ord_dt=of_cancel)]) == (
        BY if ended else set()
    )


def test_the_row_of_another_day_with_the_same_number_is_another_order() -> None:
    order = row(ORDER)
    another = row(ORDER, ord_dt="20261226", left=10, prcs_stat_name=SENT)
    assert cancel_ended(order, [another, order, cancel()]) == BY
    assert not cancel_ended(another, [another, order, cancel()])


def test_a_row_that_says_both_kinds_is_neither() -> None:
    both = {"rvse_cncl_dvsn": "02", "rvse_cncl_dvsn_cd": "01"}
    order = row(ORDER)
    assert not cancel_ended(order, [order, cancel(**both)])
    assert not cancel_ended(order, [order, cancel(), change(**both)])


def test_a_kind_of_an_unknown_word_that_points_here_is_a_change() -> None:
    order = row(ORDER)
    unknown = change(rvse_cncl_dvsn="03")
    assert not cancel_ended(order, [order, cancel(), unknown])


def test_the_second_cancel_counts_when_the_first_was_refused() -> None:
    order = row(ORDER)
    refused = row(
        "0000000007",
        rvse_cncl_dvsn="02",
        orgn_odno=ORDER,
        prcs_stat_name=REFUSED,
        rjct_rson=WHY,
    )
    assert cancel_ended(order, [order, refused, cancel()]) == BY


def test_the_cancel_of_tomorrows_order_is_not_of_todays() -> None:
    """번호가 날마다 다시 쓰인다. 다음 날의 같은 번호의 주문의 취소는 제출일의 주문의
    것으로 읽지 않는다. 그 주문의 행이 목록에 아직 없어도 같다."""
    order, again = row(ORDER), row(ORDER, ord_dt="20261229")
    late = cancel(ord_dt="20261229")
    assert not cancel_ended(order, [order, late])
    assert not cancel_ended(order, [order, again, late])
    assert cancel_ended(again, [order, again, late]) == BY
    same_day = cancel()
    assert cancel_ended(order, [order, again, same_day]) == BY


@pytest.mark.parametrize(
    "twin",
    [
        {"prcs_stat_name": REFUSED},
        {"prcs_stat_name": SENT},
        {"rjct_rson": WHY},
        {"rjct_rson": GONE},
    ],
)
def test_the_rows_of_one_cancel_must_all_be_done(twin: dict[str, Any]) -> None:
    order = row(ORDER)
    for rows in ([cancel(), cancel(**twin)], [cancel(**twin), cancel()]):
        assert not cancel_ended(order, [order, *rows])
    assert cancel_ended(order, [order, cancel(), cancel()]) == BY


def test_a_change_written_as_a_cancel_ends_the_old_number_only() -> None:
    """스펙의 대가. 새 번호의 주문은 이 판정이 다루지 않는다."""
    old, new = row(ORDER), row(CHANGE, left=10)
    rows = [old, cancel(), new]
    assert cancel_ended(old, rows) == BY
    assert not cancel_ended(new, rows)


def test_an_original_number_of_zeros_is_empty() -> None:
    order = row(ORDER, orgn_odno="0000000000")
    assert cancel_ended(order, [order, cancel()]) == BY


def test_an_order_that_outlives_its_day_lends_its_cancel_to_todays() -> None:
    """스펙의 전제 「주문은 현지의 하루를 넘겨 살지 않는다」가 틀리는 때.

    하루를 넘겨 사는 주문이 있으면 전날의 주문의 취소가 같은 번호의 오늘의 주문의 것으로
    읽힐 수 있다. 오늘의 주문이 남은 수량을 가진 것으로 적혀 있으면 읽히지 않는다.
    """
    yesterday = row(ORDER, ord_dt=LOCAL[0])
    early, honest = row(ORDER), row(ORDER, left=10)
    outlived, within = cancel(), cancel(ord_dt=LOCAL[0])
    assert cancel_ended(early, [yesterday, early, outlived]) == BY
    assert not cancel_ended(honest, [yesterday, honest, outlived])
    assert not cancel_ended(early, [yesterday, early, within])


def test_the_cancel_of_yesterday_is_lent_only_when_an_order_outlives_its_day() -> None:
    """하루를 넘겨 사는 주문이 있으면 전날의 주문의 취소가 오늘의 주문의 것으로 읽힌다.

    전제가 맞아 전날의 주문의 취소가 오늘의 날짜로 오지 않으면 읽히지 않는다.
    """
    yesterday = row(ORDER, ord_dt=LOCAL[0])
    for filled in FILLS.values():
        today = row(ORDER, filled=filled)
        lent = cancel_ended(today, [yesterday, today, cancel()])
        assert lent == (BY if filled < 10 else set())
        assert not cancel_ended(today, [yesterday, today, cancel(ord_dt=LOCAL[0])])


def test_a_number_that_is_not_finite_is_not_a_cancel() -> None:
    order = row(ORDER, nccs_qty="nan")
    assert math.isnan(order.remaining_quantity)
    assert not cancel_ended(order, [order, cancel()])
