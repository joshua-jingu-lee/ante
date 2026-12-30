"""예외도 취소도 없는 처리의 결과를 글자로 잠근다 (#3905).

새 주문과 취소와 정정, 유형, 매수와 매도, 그리고 끝을 가르는 갈래의 곱이다. 칸마다
나간 이벤트와 알림의 차례와 내용(ID와 시각은 뺀다), 전략의 통보, 증권사로 나간 요청의
수, 추적 기록과 예약과 거래의 행을 ``fixtures/gateway_endings_table.json`` 의 글과
견준다. 그 표는 끝을 한 곳으로 모으기 전의 코드에서 뜬 것이다. 접수 여부를 모르는 매수의
세 칸만 묶인 예약과 그 알림의 줄로 바꿨다(#3945).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.unit._ending_rig import (
    KINDS,
    LANES,
    NEW,
    SIDES,
    SITUATIONS,
    Ends,
    ends,
)

TABLE = Path(__file__).resolve().parents[1] / "fixtures" / "gateway_endings_table.json"


def _kinds(lane: str) -> tuple[str, ...]:
    return KINDS if lane == NEW else ("limit", "stop_limit")


async def table(made: Ends, lane: str) -> dict[str, str]:
    """그 요청의 칸 전부의 글."""
    found = {}
    for kind in _kinds(lane):
        for side in SIDES:
            for name, prepare in SITUATIONS[lane].items():
                event = await made.ready(lane, kind, side)
                await prepare(made)
                seen = await made.publish(lane, event)
                assert len(seen.ends) == 1, (kind, side, name)
                assert not seen.cancelled
                assert seen.pending == []
                found[f"{lane}/{kind}/{side}/{name}"] = "\n".join(seen.trace())
    return found


def _written() -> dict[str, str]:
    rows = json.loads(TABLE.read_text(encoding="utf-8"))
    return {cell: "\n".join(row["trace"]) for row in rows for cell in row["cells"]}


def test_the_table_has_every_cell() -> None:
    assert set(_written()) == {
        f"{lane}/{kind}/{side}/{name}"
        for lane in LANES
        for kind in _kinds(lane)
        for side in SIDES
        for name in SITUATIONS[lane]
    }


@pytest.mark.parametrize("lane", LANES)
async def test_an_undisturbed_request_ends_as_written(
    tmp_path: Path, lane: str
) -> None:
    async with ends(tmp_path / "ledger.db") as made:
        found = await table(made, lane)
    written = {k: v for k, v in _written().items() if k.startswith(f"{lane}/")}
    assert found == written
