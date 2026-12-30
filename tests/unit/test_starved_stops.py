"""다른 봇의 주문이 쉬지 않는 동안의 봇의 끝을 고치기 전과 견준다 (#4010, 스펙 07)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit._starved_rig import cells, measure, name

BEFORE: dict[str, Any] = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "starved_before.json").read_text(
        encoding="utf-8"
    )
)
FAILED = {
    f"{many}/240초/한도 1/{again}"
    for many in ("시세 3/줄 6", "시세 6/줄 3", "시세 12/줄 1")
    for again in ("재시작", "재시작 없음")
}
"고치기 전에는 돌던 봇이 스텝의 기한에 세 번 이어 닿아 오류로 끝나는 칸 전부."
UNSOLD = {cell for cell in FAILED if cell.endswith("없음")}
"그 가운데 재시작이 없어 손절이 끝내 나가지 않는 칸."


@pytest.mark.parametrize("limit", [1, 3])
@pytest.mark.parametrize("quotes", [3, 6, 12])
async def test_a_bot_starved_by_endless_orders_fails_only_in_the_named_cells(
    tmp_path: Path, quotes: int, limit: int
) -> None:
    """주문이 오래 이어지면 봇이 오류로 끝나고 매도가 나가지 않을 수 있다.

    이 표의 실전의 칸에는 고치기 전보다 더 끝나는 봇과 나가지 않는 손절이 없다. 더 오래,
    더 많이 읽는 칸에는 있을 수 있다. 모의의 한도에서는 이름을 적은 칸뿐이다. 주문이
    짧게 이어지는 칸에서는 끝나는 봇이 없다.
    """
    chosen = [cell for cell in cells() if cell[0] == quotes and cell[3] == limit]
    seen = await measure(tmp_path, chosen)
    names = {name(cell) for cell in chosen}
    assert seen.keys() == names
    failed = {key for key in names if seen[key]["errors"] and not BEFORE[key]["errors"]}
    unsold = {
        key
        for key in names
        if seen[key]["sold"] is None and BEFORE[key]["sold"] is not None
    }
    assert failed == FAILED & names
    assert unsold == UNSOLD & names
    assert not any(seen[key]["errors"] for key in names if "/60초/" in key)
    if limit == 3:
        assert failed == unsold == set()
