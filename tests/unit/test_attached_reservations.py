"""붙인 주문의 예약은 처음부터 추적된 주문의 것처럼 풀린다 (#3945 대가 3).

칸과 걷는 법은 ``_reservation_table.py`` 의 것이다. 붙이지 않은 같은 주문보다 이르게
줄어든 예약은 체결의 정산이거나, 추적된 주문의 만료나 취소의 회수다.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from tests.unit._reservation_table import (
    CELLS,
    CUT,
    DEAD,
    LOST,
    NOWHERE,
    OK,
    UNSAVED,
    table,
)
from tests.unit.test_revived_reservations import EXPIRED, SETTLED, STOPPED, _money

ENDINGS = (*LOST, CUT, DEAD, UNSAVED)
"번호를 받지 못한 제출의 끝."
RUNNING = ("온전한 목록", "다시 띄움", "끝낸 뒤의 정지")
EARLIER = {
    *(
        (SETTLED, ending, f"{fact} / {path}")
        for ending in ENDINGS
        for fact in ("부분 체결", "전량 체결")
        for path in (*RUNNING, "끊긴 목록", "봇의 정지", "계좌의 정지")
    ),
    *((EXPIRED, ending, f"체결 0 / {path}") for ending in ENDINGS for path in RUNNING),
}
"""붙이지 않은 주문보다 예약이 이르게 줄어드는 칸의 전부. 붙이지 않은 주문의
예약은 끝낸 다음 날의 마지막 물음까지, 통보가 없었으면 정지까지 남는다."""


async def test_an_attached_buy_is_settled_and_freed_like_an_answered_one(
    tmp_path: Path,
) -> None:
    """유형마다 칸의 수와 답이 같아 지정가만 걷는다."""
    limits = [c for c in CELLS if c.startswith("limit")]
    mine = [c for c in limits if c.split(" / ")[1] in ENDINGS]
    for name in ("attached", "kept", "tracked"):
        (tmp_path / name).mkdir()
    now = await table(tmp_path / "attached", mine)
    kept = await table(tmp_path / "kept", mine, unrevived=ENDINGS)
    answered = {
        cell: " / ".join([kind, OK, *rest])
        for cell in mine
        for kind, _, *rest in [cell.split(" / ")]
        if NOWHERE not in rest
    }
    usual = await table(tmp_path / "tracked", list(dict.fromkeys(answered.values())))
    earlier: Counter[tuple[str, str, str]] = Counter()
    later: set[tuple[str, str, str]] = set()
    for cell in mine:
        _, ending, fact, path = cell.split(" / ")
        seen = now[cell]
        if fact == NOWHERE:
            assert _money(seen) == _money(kept[cell]), cell
            continue
        first = next(i for i, at in enumerate(seen) if at["when"].endswith("폴"))
        got, normal = _money(seen)[first:], _money(usual[answered[cell]])[first:]
        if _money(seen) == _money(kept[cell]):
            assert fact == "체결 0" or path == "봇의 삭제", cell
        elif path not in STOPPED:
            assert got[-1] == normal[-1], cell
            if got != normal:
                later.add((ending, fact, path))
        for was, at in zip(kept[cell], seen, strict=True):
            if at["reserved"] < was["reserved"]:
                spent = at["budget"][1] > was["budget"][1]
                kind = SETTLED if spent else EXPIRED
                earlier[kind, ending, f"{fact} / {path}"] += 1
    assert set(earlier) == EARLIER
    assert {(fact, path) for _, fact, path in later} == {
        ("부분 체결", "끊긴 목록"),
        ("전량 체결", "끊긴 목록"),
        ("부분 체결", "끝낸 뒤 다시 띄움"),
    }
