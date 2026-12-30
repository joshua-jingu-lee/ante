"""여는 조건이 서지 않으면 취소를 확인하지 않는다 (#3965, 스펙 broker-adapter/09).

조건은 셋이다: 날짜의 기준이 현지다, 같은 현지 날짜에 번호가 다시 쓰이지 않는다, 부분
취소를 가를 수 있다. 저마다 서지 않는 세계의 위험을 이름 붙인 테스트로 잠근다.

세계는 실제의 기준(현지, 한국), 번호를 다시 쓰는 때, 앞의 주문과 우리 주문의 제출의 때와
상태, 목록에 보이는 행의 곱이다. 답은 실제 해외 어댑터의 물음이 만든다.
"""

from __future__ import annotations

import itertools
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from ante.core import clock
from ante.core.time import business_date
from ante.gateway.cancel_confirm import doubt
from tests.conftest import ManualClock
from tests.unit import test_kis_overseas_end as ends
from tests.unit._confirm_rig import UNSURE, Confirms, confirms, rows
from tests.unit.test_cancel_doubt import ORDER, answer

ZONES = {"현지": ZoneInfo("America/New_York"), "한국": ZoneInfo("Asia/Seoul")}
PRIOR = {"취소": 0, "일부 체결 뒤 취소": 3, "전량 체결": 10}
TRUTH = {
    "열림": (10, 0),
    "일부 체결": (7, 3),
    "전량 체결": (0, 10),
    "정정됨": (0, 0),
    "일부 체결 뒤 정정됨": (0, 3),
    "취소됨": (0, 0),
    "일부 체결 뒤 취소됨": (0, 3),
}
REFUSED = {"prcs_stat_name": ends.REFUSED, "rjct_rson": ends.WHY}


@pytest.fixture(autouse=True)
def raw(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    same = SimpleNamespace(from_row=lambda cells: cells)
    monkeypatch.setattr(ends, "KISOverseasOrderRow", same)
    with clock.use_clock(ManualClock(datetime(2026, 12, 28, 18, 0, tzinfo=UTC))):
        yield


def _placed(day: int, before: bool) -> datetime:
    """현지의 아침. ``before`` 면 한국의 자정 앞이다."""
    hour, minute = (14, 40) if before else (16, 0)
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


async def _world(basis: str) -> Counter[str]:
    """그 기준의 세계에서 취소로 끝난 칸을 실제의 상태마다 센다."""
    tally: Counter[str] = Counter()
    seen: dict[str, list[dict[str, Any]]] = {}
    zone, korea = ZONES[basis], ZONES["한국"]
    for renewed, early, ours_early in itertools.product(ZONES, (1, 0), (1, 0)):
        before, placed = _placed(27, bool(early)), _placed(28, bool(ours_early))
        if renewed == "한국" and (
            business_date(before, korea) == business_date(placed, korea)
        ):
            continue
        for prior, minutes, truth in itertools.product(PRIOR, (30, 120), TRUTH):
            at = business_date(before, zone)
            book: list[Any] = [ends.row(ends.ORDER, ord_dt=at, filled=PRIOR[prior])]
            if prior != "전량 체결":
                late = business_date(before + timedelta(minutes=minutes), zone)
                book.append(ends.cancel(ord_dt=late))
            left, filled = TRUTH[truth]
            cancelled = truth.endswith("취소됨")
            sent = business_date(placed + timedelta(minutes=30), zone)
            day = business_date(placed, zone)
            book.append(ends.row(ends.ORDER, ord_dt=day, left=left, filled=filled))
            mine = {"rvse_cncl_dvsn": "02", "orgn_odno": ends.ORDER, "ord_dt": sent}
            book.append(
                ends.row("0000000055", **mine, **({} if cancelled else REFUSED))
            )
            if truth.endswith("정정됨"):
                book.append(ends.change(ord_dt=sent))
            for mask in itertools.product((True, False), repeat=len(book)):
                shown = list(itertools.compress(book, mask))
                key = repr(shown)
                if key not in seen:
                    seen[key] = await answer(shown)
                for tracked in (0.0, 3.0, 10.0):
                    if tracked <= filled:
                        tally["칸"] += 1
                        order = replace(ORDER, recorded_filled_qty=tracked)
                        if doubt(order, seen[key]) == "":
                            tally["옳음" if cancelled else "틀림"] += 1
    return tally


async def test_the_opened_world_ends_only_what_was_cancelled() -> None:
    """여는 조건이 모두 선 세계다. 살아 있거나 체결된 주문은 취소가 아니다."""
    tally = await _world("현지")
    assert tally["칸"] == 8_400
    assert tally["옳음"] > 0
    assert tally["틀림"] == 0


async def test_a_wrong_basis_can_read_a_living_order_as_cancelled() -> None:
    """기준의 판정이 틀리면 살아 있거나 체결된 주문이 취소로 적힐 수 있다.

    확인을 여는 쪽이 근거로 지킨다. 지금은 아무것도 확인을 열지 않는다.
    """
    assert (await _world("한국"))["틀림"] > 0


DAY = "20261228"


async def _ends(order: Any, *others: Any, filled: float = 0.0) -> bool:
    """그 행들의 답에서 우리 주문을 취소로 끝났다고 하는지. ``None`` 은 없는 행이다."""
    shown = [cells for cells in (order, *others) if cells is not None]
    tracked = replace(ORDER, recorded_filled_qty=filled)
    return doubt(tracked, await answer(shown)) == ""


async def test_a_number_used_again_in_one_day_can_lend_its_cancel() -> None:
    """같은 현지 날짜에 번호가 다시 쓰이면 다른 주문의 취소를 이 주문의 것으로 읽을 수
    있다.

    번호가 다시 쓰이지 않으면 읽지 않는다.
    """
    unused = "0000000077"
    for own in (None, ends.row(ends.ORDER, ord_dt=DAY, left=0)):
        again = ends.row(ends.ORDER, ord_dt=DAY), ends.cancel(ord_dt=DAY)
        assert await _ends(own, *again)
        apart = (
            ends.row(unused, ord_dt=DAY),
            ends.cancel(ord_dt=DAY, orgn_odno=unused),
        )
        assert not await _ends(own, *apart)


@pytest.mark.parametrize("filled", [0, 3])
async def test_a_partial_cancel_can_be_read_as_a_whole_one(filled: int) -> None:
    """취소의 행이 부분 취소인지 가르지 못하면 전부 취소로 읽을 수 있다.

    부분 취소가 없거나 정정의 행이 보이면 읽지 않는다.
    """
    order = ends.row(ends.ORDER, ord_dt=DAY, left=0, filled=filled)
    partial, change = ends.cancel(ord_dt=DAY), ends.change(ord_dt=DAY)
    assert await _ends(order, partial, filled=filled)
    assert not await _ends(order, filled=filled)
    assert not await _ends(order, partial, change, filled=filled)


@pytest.fixture
async def unknown(tmp_path: Path) -> AsyncIterator[Confirms]:
    async with confirms(tmp_path / "unknown.db", opened=False) as made:
        yield made


async def test_an_account_not_opened_is_never_asked(unknown: Confirms) -> None:
    """열지 않은 계좌면 증권사에 묻지 않고 확인하지 못함으로 끝내며 예약을 둔다."""
    opened = [await unknown.open() for _ in range(3)]
    unknown.street.answers = [rows(*(number for _, number in opened))] * 2
    for order_id, _ in opened:
        await unknown.cancel(order_id)
    await unknown.settle()
    assert unknown.street.asked == []
    assert unknown.ended() == {(order_id, "failed"): 1 for order_id, _ in opened}
    why = "확인을 여는 조건이 아직 서지 않았거나 추적이나 목록을 읽지 못했다"
    assert {e.error_message for e in unknown.ends} == {f"{UNSURE}: {why}"}
    for order_id, _ in opened:
        assert await unknown.status(order_id) == "open"
        assert unknown.reserved(order_id) == 1000.0


async def test_an_account_not_opened_still_follows_an_order_that_ended(
    unknown: Confirms,
) -> None:
    order_id, _ = await unknown.open()
    await unknown.cancel(order_id)
    await unknown.tracker.mark_terminal(order_id, "cancelled")
    await unknown.settle()
    assert unknown.street.asked == []
    assert unknown.ended() == {(order_id, "cancelled"): 1}
