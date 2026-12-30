"""취소의 처리기를 기다리는 자리마다 끊고 추적의 읽기마다 예외를 낸 표 (#3965).

칸은 추적의 꼴, 하는 일(취소와 다시 취소), 어댑터의 답, 읽기의 예외, 끊은 자리의 곱이다.
칸의 글은 나간 이벤트와 알림, 어댑터에 간 부름, 추적의 행, 처리기에서 올라간 것과
양보한 수다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.

``fixtures/cancel_cuts_before.json`` 을 다시 뜨려면 고치기 전의 커밋에서 이 파일만 얹고
``PYTHONPATH=src:. python -m tests.unit._cancel_cut_table <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from ante.core import clock
from tests.conftest import ManualClock
from tests.unit import _mode_gate_table as gate
from tests.unit._ending_rig import Cuts
from tests.unit._rule_verdict_rig import _rendered
from tests.unit._submission_rig import real_tracker


class Fatal(BaseException):
    """``Exception`` 이 아닌 예외."""


FAULTS: dict[str, BaseException | None] = {
    "없음": None,
    "OSError": OSError("disk"),
    "KeyError": KeyError("symbol"),
    "취소": asyncio.CancelledError(),
    "BaseException": Fatal("x"),
}
CUT_UNDER = ("없음", "OSError")
"끊는 자리와 곱하는 읽기의 꼴."


class Cutter(gate.Bench):
    """칸 하나를 돌려 그 글과 양보한 수를 준다."""

    async def cell(
        self,
        shape: str,
        lane: str,
        answer: str,
        fault: BaseException | None,
        nth: int,
        cut: int,
    ) -> tuple[str, int]:
        order = gate.RECORDS[shape]
        await self._record(order)
        adapter = gate.Adapter(gate.DOMESTIC, answer, order.alive)
        self.gateway._account_service = gate._account_service(
            "live active", gate.DOMESTIC, adapter
        )
        self.gateway._rate_limiters.clear()
        self.events.clear()
        read, reads = self.tracker.get, []

        async def failing(order_id: str) -> Any:
            reads.append(order_id)
            if fault is not None and len(reads) == nth:
                raise fault
            return await read(order_id)

        event, handler = self._request(lane, order)
        cuts = Cuts()
        cuts.at = frozenset({cut} if cut else ())
        self.tracker.get = failing  # type: ignore[method-assign]
        try:
            task = asyncio.ensure_future(cuts.wrap(handler)(event))
            done, _ = await asyncio.wait({task}, timeout=30.0)
        finally:
            self.tracker.get = read  # type: ignore[method-assign]
        assert done, "기한 안에 끝나지 않았다"
        raised = "취소" if task.cancelled() else type(task.exception()).__name__
        rows = await self.tracker._db.fetch_all(
            "SELECT status, broker_order_id FROM order_tracker"
        )
        lines = [_rendered(e) for e in self.events]
        lines += [f"어댑터: {call}" for call in adapter.calls]
        lines += [f"추적: {tuple(row.values())}" for row in rows]
        lines += [f"올라간 것: {raised}", f"양보: {cuts.count}"]
        return "\n".join(lines), cuts.count


async def table(path: Path) -> dict[str, str]:
    """칸마다의 글."""
    found: dict[str, str] = {}
    with clock.use_clock(ManualClock(gate.TEN)):
        async with real_tracker(path) as tracker:
            bench = Cutter(tracker)
            for shape in gate.RECORDS:
                for lane in (gate.CANCEL, gate.AGAIN):
                    for answer in gate.ANSWERS:
                        for name, fault in FAULTS.items():
                            for nth in (0,) if fault is None else (1, 2):
                                given = (shape, lane, answer, fault, nth)
                                key = f"{shape} / {lane} / {answer} / {name} {nth}"
                                text, waits = await bench.cell(*given, 0)
                                found[key] = text
                                for cut in range(1, waits + 1):
                                    if name in CUT_UNDER:
                                        text, _ = await bench.cell(*given, cut)
                                        found[f"{key} / 끊음 {cut}"] = text
    return found


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        made = asyncio.run(table(Path(folder) / "table.db"))
    lines = [json.dumps(row, ensure_ascii=False) for row in gate.packed(made)]
    text = "[\n" + ",\n".join(lines) + "\n]\n"
    Path(sys.argv[1]).write_text(text, encoding="utf-8")
