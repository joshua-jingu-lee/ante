"""취소의 확인이 서는 세계를 전수로 만드는 가짜 증권사의 장부 (#3965).

실제의 상태와 목록이 보여 주는 행을 따로 둔다. 답은 실제 해외 어댑터의 물음이 만들고,
판정은 제품의 ``doubt`` 다. 여는 조건을 모두 지킨 세계와 하나만 어긴 세계를 나누어 센다.
"""

from __future__ import annotations

import functools
import itertools
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ante.core.time import business_date
from ante.gateway.cancel_confirm import doubt
from tests.unit.kis_overseas_orders import fill_row
from tests.unit.test_cancel_doubt import ORDER, answer

LOCAL, KOREAN = ZoneInfo("America/New_York"), ZoneInfo("Asia/Seoul")
BASES = {"현지": LOCAL, "한국": KOREAN}
SIZE = 10
OURS, NEW = "0000000001", "0000000003"
SENT, OTHERS, PART = "0000000002", "0000000008", "0000000004"
DONE, WAITING, REFUSED = "완료", "전송", "거부"
KEPT = "모두 섬"
DATE, NUMBER, ALIVE, OLD = "날짜", "번호", "취소의 완료", "옛 번호의 취소"
LATE = "체결의 마지막 값"
"여는 조건 넷. 셋째는 글이 둘이라 나누어 어긴다."


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


TIMES = {
    "전날, 한국의 자정 앞": _at(27, 14, 40),
    "전날, 한국의 자정 뒤": _at(27, 16),
    "프리장": _at(28, 10),
    "정규장, 한국의 자정 앞": _at(28, 14, 40),
    "정규장, 한국의 자정 뒤": _at(28, 16),
}
OUR_TIMES = tuple(TIMES)[2:]


def _session(at: datetime) -> str:
    return "프리장" if at.hour < 14 else "정규장"


RENEWALS = {
    "없음": lambda at: "",
    "한국의 자정": lambda at: business_date(at, KOREAN),
    "현지의 자정": lambda at: business_date(at, LOCAL),
    "세션마다": lambda at: business_date(at, LOCAL) + _session(at),
}


@dataclass(frozen=True)
class Truth:
    """우리 주문에 실제로 있었던 일. ``new`` 는 앱에서 정정한 새 번호의 (남음, 체결)."""

    left: int
    filled: int
    cancel: str
    "우리 취소의 끝(완료, 전송, 거부)."
    shown_left: int
    part: bool = False
    new: tuple[int, int] | None = None
    app_cancel: bool = False
    early: bool = False
    "증권사가 산 수량이 있는 채로 우리 취소를 완료로 적었다."
    late: int | None = None
    "끝난 우리 행의 체결의 칸만 아직 이 값이다."

    @property
    def total(self) -> int:
        return self.filled + (self.new[1] if self.new else 0)

    @property
    def alive(self) -> int:
        return self.new[0] if self.new else self.left


def truths() -> list[Truth]:
    found = [Truth(0, SIZE, c, 0) for c in (REFUSED, DONE)]
    found += [
        Truth(0, filled, c, 0, late=late)
        for filled, late in ((3, 0), (SIZE, 0), (SIZE, 3), (SIZE, 8))
        for c in (REFUSED, DONE)
    ]
    for filled in (0, 3):
        rest = SIZE - filled
        found += [Truth(rest, filled, c, rest) for c in (WAITING, REFUSED)]
        found.append(Truth(0, filled, DONE, 0))
        found.append(Truth(0, filled, REFUSED, 0, app_cancel=True))
        found.append(Truth(rest, filled, DONE, 0, early=True))
        found += [
            Truth(rest - 2, filled, c, rest - 2, part=True) for c in (WAITING, REFUSED)
        ]
        for part, more in itertools.product((False, True), (0, 2, rest)):
            whole = rest - 2 * part
            got = min(more, whole)
            living = whole - got
            for c in (WAITING, REFUSED):
                found.append(Truth(0, filled, c, 0, part, (living, got)))
            if living:
                found.append(Truth(0, filled, DONE, 0, part, (0, got)))
                found.append(Truth(0, filled, DONE, 0, part, (living, got), early=True))
    return found


@dataclass(frozen=True)
class Other:
    """남이 앱에서 낸 같은 번호의 주문. 값은 우리 것과 같다(가장 나쁜 때)."""

    at: datetime
    filled: int
    cancelled_at: datetime | None
    number: str
    "그 취소의 번호."


def others(renewed: str, ours: datetime) -> Iterator[Other | None]:
    """번호가 다시 쓰이는 때마다 있을 수 있는 남의 주문. ``None`` 은 없음이다."""
    epoch, sent = RENEWALS[renewed], ours + timedelta(minutes=30)
    yield None
    for at in TIMES.values():
        if at == ours or epoch(at) == epoch(ours):
            continue
        yield Other(at, SIZE, None, "")
        for filled, when in itertools.product((0, 3), ("곧", "우리 날")):
            gone = at + timedelta(minutes=30) if when == "곧" else sent
            if gone > sent or (when == "우리 날" and at > ours):
                continue
            yield Other(at, filled, gone, OTHERS)
            if epoch(gone) != epoch(sent):
                yield Other(at, filled, gone, SENT)


def broken(basis: str, ours: datetime, other: Other | None, truth: Truth) -> set[str]:
    """이 세계가 어긴 여는 조건."""
    found = {DATE} if basis == "한국" else set()
    if other is not None:
        day = business_date(ours, LOCAL)
        same = [business_date(other.at, LOCAL) == day]
        if other.cancelled_at is not None and other.number == SENT:
            same.append(business_date(other.cancelled_at, LOCAL) == day)
        if any(same):
            found.add(NUMBER)
    if truth.cancel == DONE and truth.new:
        found.add(OLD)
    elif truth.early:
        found.add(ALIVE)
    if truth.late is not None:
        found.add(LATE)
    return found


@functools.cache
def _row(number: str, filled: int, left: int, **cells: Any) -> dict[str, Any]:
    given = {"orgn_odno": "", "prcs_stat_name": DONE, "rjct_rson": "", **cells}
    return fill_row(number, SIZE, filled, left, **given)


def _cancel(number: str, state: str, day: str) -> dict[str, Any]:
    why = "주문 없음" if state == REFUSED else ""
    cells = {"rvse_cncl_dvsn": "02", "orgn_odno": OURS, "ord_dt": day}
    return _row(number, 0, 0, prcs_stat_name=state, rjct_rson=why, **cells)


def book(
    basis: str, ours: datetime, other: Other | None, truth: Truth
) -> list[list[dict[str, Any] | None]]:
    """행마다 목록에 보일 수 있는 꼴. ``None`` 은 아직 없음이다."""
    zone = BASES[basis]
    day = business_date(ours, zone)
    sent = business_date(ours + timedelta(minutes=30), zone)
    before = _row(OURS, 0, SIZE, ord_dt=day, prcs_stat_name=WAITING)
    filled = truth.filled if truth.late is None else truth.late
    now = _row(OURS, filled, truth.shown_left, ord_dt=day)
    mine = _cancel(SENT, truth.cancel, sent)
    rows: list[list[dict[str, Any] | None]] = [
        [None, before, now],
        [None, mine]
        if truth.cancel == WAITING
        else [None, _cancel(SENT, WAITING, sent), mine],
    ]
    if truth.part:
        rows.append([None, _cancel(PART, DONE, sent)])
    if truth.app_cancel:
        rows.append([None, _cancel(PART, DONE, sent)])
    if truth.new:
        left, got = truth.new
        cells = {"rvse_cncl_dvsn": "01", "orgn_odno": OURS, "ord_dt": sent}
        rows.append([None, _row(NEW, got, left, **cells)])
    if other is not None:
        at = business_date(other.at, zone)
        rows.append([None, _row(OURS, other.filled, 0, ord_dt=at)])
        if other.cancelled_at is not None:
            gone = business_date(other.cancelled_at, zone)
            rows.append([None, _cancel(other.number, DONE, gone)])
    return rows


ANSWERED = {"있음": SENT, "없음": "", "원주문과 같음": OURS}


async def walk() -> dict[str, Counter[str]]:
    """세계마다(모두 섬, 하나만 어김) 판정을 센다. 둘을 함께 어긴 칸은 보지 않는다."""
    tally = {name: Counter[str]() for name in (KEPT, DATE, NUMBER, ALIVE, OLD, LATE)}
    read: dict[tuple[int, ...], dict[int, list[str]]] = {}
    stories = truths()
    for basis, renewed, name in itertools.product(BASES, RENEWALS, OUR_TIMES):
        ours = TIMES[name]
        for other, truth in itertools.product(others(renewed, ours), stories):
            why = broken(basis, ours, other, truth)
            if len(why) > 1:
                continue
            count = tally[why.pop() if why else KEPT]
            for shown in itertools.product(*book(basis, ours, other, truth)):
                rows = [cells for cells in shown if cells is not None]
                key = tuple(map(id, rows))
                if key not in read:
                    read[key] = _verdicts(await answer(rows))
                for tracked in {0, 3, truth.late or 0, truth.total}:
                    if tracked <= truth.total:
                        _judge(count, truth, tracked, read[key][tracked])
    return tally


def _verdicts(found: list[dict[str, Any]]) -> dict[int, list[str]]:
    """추적의 누적마다, 취소로 끝났다고 한 응답의 번호의 꼴."""
    return {
        tracked: [
            given
            for given, number in ANSWERED.items()
            if doubt(order, found, [number]) == ""
        ]
        for tracked in range(SIZE + 1)
        for order in [replace(ORDER, recorded_filled_qty=float(tracked))]
    }


def _judge(count: Counter[str], truth: Truth, tracked: int, ended: list[str]) -> None:
    count["칸"] += len(ANSWERED)
    if not ended:
        return
    count["취소로 적힘"] += len(ended)
    count["번호 없이 적힘"] += len([given for given in ended if given != "있음"])
    if truth.alive:
        count["산 주문"] += len(ended)
    elif truth.total == SIZE:
        count["전량 체결"] += len(ended)
    if tracked != truth.total:
        count["체결을 모름"] += len(ended)
