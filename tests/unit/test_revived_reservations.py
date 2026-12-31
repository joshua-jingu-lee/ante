"""되살린 주문의 예약은 처음부터 추적된 주문의 것처럼 풀린다 (#3945 대가 3).

칸과 걷는 법은 ``_reservation_table.py`` 의 것이다. 되살리지 않은 같은 주문보다 이르게
줄어든 예약은 체결의 정산이거나, 추적된 주문의 만료나 취소의 회수다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.unit._reservation_table import CELLS, OK, UNTRACKED, table

MONEY = ("reserved", "budget", "idle")
STOPPED = {"봇의 정지", "계좌의 정지", "봇의 삭제"}
"첫 폴의 앞에 봇이 멈추거나 없어지는 길. 추적된 주문이면 그 정지가 취소한다."
SETTLED, EXPIRED = "체결의 정산", "만료의 회수"
RUNNING = ("온전한 목록", "끊긴 목록", "다시 띄움", "끝낸 뒤의 정지")
EARLIER = {
    SETTLED: {
        f"{fact} / {path}"
        for fact in ("부분 체결", "전량 체결")
        for path in (*RUNNING, "봇의 정지", "계좌의 정지")
    },
    EXPIRED: {f"체결 0 / {path}" for path in (*RUNNING, "봇의 정지", "계좌의 정지")},
}
"""이 길들에서 되살리지 않은 주문보다 예약이 이르게 줄어드는 칸의 전부. 닫힌 목록의
셋째는 한 번 반영한 뒤의 취소이고 ``test_revive_costs.py`` 가 나란히 잠근다."""


def _money(seen: list[dict[str, Any]]) -> list[list[Any]]:
    return [[at[name] for name in MONEY] for at in seen]


async def test_a_revived_buy_is_settled_and_freed_like_a_tracked_one(
    tmp_path: Path,
) -> None:
    mine = [cell for cell in CELLS if UNTRACKED in cell.split(" / ")]
    for name in ("revived", "kept", "tracked"):
        (tmp_path / name).mkdir()
    now = await table(tmp_path / "revived", mine)
    kept = await table(tmp_path / "kept", mine, unrevived=(UNTRACKED,))
    usual = await table(
        tmp_path / "tracked", [cell.replace(UNTRACKED, OK) for cell in mine]
    )
    earlier: dict[str, set[str]] = {SETTLED: set(), EXPIRED: set()}
    count = 0
    for cell in mine:
        _, _, fact, path = cell.split(" / ")
        seen, tracked = now[cell], usual[cell.replace(UNTRACKED, OK)]
        first = next(i for i, at in enumerate(seen) if at["when"].endswith("폴"))
        if path not in STOPPED:
            assert _money(seen)[first:] == _money(tracked)[first:], cell
        freed = 0
        for was, at in zip(kept[cell], seen, strict=True):
            if at["reserved"] >= was["reserved"]:
                continue
            assert at["record"] in ([], ["모름"]), (cell, at["when"])
            spent = at["budget"][1] > was["budget"][1]
            assert spent or "다음 날" in at["when"] or "나은 뒤" in at["when"], cell
            earlier[SETTLED if spent else EXPIRED].add(f"{fact} / {path}")
            freed = 1
        count += freed
        assert seen[-1]["reserved"] == 0.0, cell
        kept_rows = [at["when"] for at in seen[first:] if at["record"]]
        assert len(kept_rows) <= 2 or path == "끊긴 목록" or path in STOPPED, cell
        assert seen[-1]["record"] == [], cell
    assert earlier == EARLIER
    assert count == 54
