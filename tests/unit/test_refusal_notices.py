"""새 주문의 거부와 그 알림이 표와 같다 (#3904).

칸마다 나간 이벤트의 차례와 내용, 전략의 통보, 로그를 고치기 전의 소스로 뜬
``fixtures/refusal_notices_table.json`` 의 글과 견준다. 칸을 만드는 틀은
``_refusal_table`` 이다.
"""

from __future__ import annotations

import functools
from pathlib import Path

import pytest

from tests.unit import _refusal_table as rig

TABLE = Path(__file__).resolve().parents[1] / "fixtures" / "refusal_notices_table.json"


@functools.cache
def _written() -> dict[str, str]:
    return rig.read(TABLE)


@pytest.mark.parametrize("world", list(rig.WORLDS))
async def test_every_refusal_is_the_written_one(tmp_path: Path, world: str) -> None:
    """승인과 거부, 거부의 차례, 사유, 알림, 로그가 고치기 전과 같다."""
    written = {n: t for n, t in _written().items() if n.split("/")[1] == world}
    found = await rig.cells(tmp_path / "ledger.db", world)
    assert found.keys() == written.keys()
    assert {n: t for n, t in found.items() if t != written[n]} == {}


def test_a_cell_is_either_refused_once_or_approved() -> None:
    """거부의 칸에는 승인이 없고 거부가 하나다. 승인의 칸에는 거부가 없다."""
    kinds = ("OrderRejectedEvent:", "OrderValidatedEvent:")
    for name, text in _written().items():
        counts = [sum(x.startswith(k) for x in text.split("\n")) for k in kinds]
        assert sorted(counts) == [0, 1], name
