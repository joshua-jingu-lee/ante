"""다른 증권사의 취소는 고치기 전과 같다 (#3965 5c, 스펙 broker-adapter/09 「취소」)."""

from __future__ import annotations

import json
from pathlib import Path

from tests.unit._kept_cancels import (
    BEFORE,
    KINDS,
    cells,
    end,
    events,
    first_of_each,
    name,
    table,
    unpack,
)


async def test_the_other_brokers_cancel_as_before(tmp_path: Path) -> None:
    """타입 셋과 ``once`` 와 응답의 격자에서 달라진 칸이 0이다."""
    ends, told = unpack(BEFORE.read_text(encoding="utf-8"))
    now = await table()
    assert [cell for cell in ends if now[cell] != ends[cell]] == []
    seen = await events(tmp_path / "a.db", first_of_each(now))
    assert list(seen) == list(told)
    assert [cell for cell in told if seen[cell] != told[cell]] == []
    assert {name(cell).split(" / ")[0] for cell in cells()} == set(KINDS)
    # 나간 것은 취소뿐이다. 취소의 뒤에 조회가 없다
    codes = {json.loads(body)[0] for sent, *_ in now.values() for body in sent}
    assert codes == {"TTTC0013U", "VTTC0013U"}


async def test_control_the_table_tells_the_replies_apart() -> None:
    kind = KINDS[0]
    taken = await end((kind, "지정가", False, "200/accepted"))
    lost = await end((kind, "지정가", False, "timeout"))
    once = await end((kind, "지정가", True, "timeout"))
    assert taken[3] == "True"
    assert len(lost[0]) > len(once[0]) == 1
    assert lost[2] != once[2]
