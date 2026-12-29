"""체결을 반영하지 않아 가용이 고치기 전보다 커지는 칸은 닫힌 목록이다 (#3903).

표(``tests/fixtures/unfit_fills_table.json``)는 고치기 전의 코드로 떴다.
``ANTE_WRITE_UNFIT`` 을 주면 표를 다시 뜬다.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from tests.unit._revised_rig import fresh
from tests.unit._stop_limit_rig import Hands, hands
from tests.unit._unfit_rig import CELLS, KINDS, STATES, shown

__all__ = ["hands"]

TABLE = Path(__file__).parents[1] / "fixtures" / "unfit_fills_table.json"


async def _seen(tmp_path: Path, hands: Hands) -> dict[str, dict[str, Any]]:
    found = {}
    for state in STATES:
        for kind in KINDS:
            for name, change in CELLS.items():
                path = tmp_path / f"{len(found)}.db"
                async with fresh(path, hands) as at:
                    cell = await shown(at, hands, state, kind, "buy", change)
                    del cell["titles"]
                    found[f"{state}/{kind}/{name}"] = cell
    return found


async def test_the_table_before_the_change(tmp_path: Path, hands: Hands) -> None:
    seen = await _seen(tmp_path, hands)
    if os.environ.get("ANTE_WRITE_UNFIT"):
        rows = [
            f" {json.dumps(k, ensure_ascii=False)}: {json.dumps(v)}"
            for k, v in seen.items()
        ]
        TABLE.write_text("{\n" + ",\n".join(rows) + "\n}\n")
    assert seen == json.loads(TABLE.read_text())
