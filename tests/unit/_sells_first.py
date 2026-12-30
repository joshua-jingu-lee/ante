"""한 스텝에서 거부될 매도들 뒤에 낸 취소의 때를 가상의 시계로 재는 틀 (#4010).

봇의 스텝은 시그널을 모두 낸 뒤에 취소를 낸다. 정지의 틀 ``_halt_lanes.py`` 의 계좌와
시계와 가짜 증권사를 쓰고, 매도의 답만 더한다. 고치기 전의 소스에서도 돌아서 새 이름을
쓰지 않는다. ``fixtures/sells_first_before.json`` 을 다시 뜨려면 고치기 전의 ``src`` 를
앞에 둔 ``PYTHONPATH`` 로 ``python -m tests.unit._sells_first <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import Mapping
from itertools import product
from pathlib import Path
from typing import Any

from ante.core import clock
from tests.conftest import ManualClock
from tests.unit._halt_lanes import CLOSED, OK, STRATEGY, Order, _Cell, _Slow
from tests.unit._kis_wire import refused
from tests.unit._stop_limit_rig import TEN, Hands, signal, stop_limit, within

BEFORE = Path(__file__).parents[1] / "fixtures" / "sells_first_before.json"
UNREGISTERED, BUSY, PERMANENT = "ZZZZ9999", "EGW00201", "APBK0919"
TOKEN, SILENT = "EGW00133", "답 없음"
"HTTP 500에 붙은 토큰 발급의 한도의 코드와, 답이 오지 않는 매도."
LIMIT, STOP_LIMIT = "지정가", "스톱지정가"
COUNTS = (1, 3)
NEARLY = 59.0
"되풀이의 도중에 차단기가 회복되는 나이."
AGES: tuple[float | None, ...] = (0.0, 45.0, NEARLY, CLOSED)
CANCELS: list[Order] = [("S", OK, 0), ("L", OK, 0)]
"매도들의 뒤에 낸 스톱지정가와 지정가의 취소."
FOREVER, HORIZON = 1e9, 200.0


def named(kind: str, code: str, count: int, age: float | None) -> str:
    shown = "닫힘" if age is None else f"{age:g}"
    return f"{kind} | {code} | {count} | {shown}"


CELLS = {
    named(*cell): cell
    for cell in product(
        (LIMIT, STOP_LIMIT), (UNREGISTERED, BUSY, TOKEN, PERMANENT), COUNTS, AGES
    )
}
UNANSWERED = {
    named(kind, SILENT, count, age): (kind, SILENT, count, age)
    for kind in (LIMIT, STOP_LIMIT)
    for count in (1, 2, 3, 5, 8, 12)
    for age in map(float, range(54, 60))
}
"답 없는 매도의 수와, 답을 기다리는 사이에 차단기가 회복되는 나이."
CELLS |= UNANSWERED


class _Step(_Cell):
    """매도 몇을 낸 뒤 열린 주문의 취소를 내는 스텝 하나."""

    kind, code, count = LIMIT, UNREGISTERED, 1

    def _watch(self) -> None:
        super()._watch()
        exchange = self.desk.exchange
        cancel, self.sold = exchange.post, 0

        def post(url: str, headers: Mapping[str, str], json: Any, **more: Any) -> Any:
            if "PDNO" not in json:
                return cancel(url, headers, json, **more)
            self.sold += 1
            if self.code == SILENT:
                return _Slow(self.sleeps, TimeoutError, 10.0)
            status = 500 if self.code == TOKEN else 200
            return _Slow(self.sleeps, refused(self.code, status), 0.1)

        exchange.post = post  # type: ignore[method-assign]

    async def _halt(self) -> None:
        [bot] = self.bots
        sell = (
            signal("limit", side="sell", quantity=1.0)
            if self.kind == LIMIT
            else stop_limit("sell", 1.0)
        )
        await bot._publish_signals([sell] * self.count, run=bot._run)
        for order_id in self.ids:
            bot._ctx.cancel_order(order_id, reason="test")
        await bot._publish_actions(bot._ctx._drain_actions(), run=bot._run)
        self.seen.ended = self.now()


async def measured(folder: Path, name: str) -> list[Any]:
    """[스텝이 끝난 때, 나간 매도의 요청, 취소마다 받아들여진 때]."""
    kind, code, count, age = CELLS[name]
    hands = Hands(folder / f"{list(CELLS).index(name)}.db")
    manual = hands.clock = ManualClock(TEN)
    with clock.use_clock(manual):
        desk = await hands.boot()
        try:
            await desk.hold(20.0)
            step = _Step(desk, manual, STRATEGY, CANCELS)
            step.kind, step.code, step.count = kind, code, count
            await step.arrange(age, FOREVER)
            seen = await step.run(HORIZON, None, None)
            return [seen.ended, step.sold, seen.done]
        finally:
            await within(desk.shut())


async def _write(target: Path) -> None:
    rows = []
    with tempfile.TemporaryDirectory() as made:
        for name in CELLS:
            row = json.dumps(await measured(Path(made), name))
            rows.append(f"{json.dumps(name, ensure_ascii=False)}: {row}")
    target.write_text("{\n" + ",\n".join(rows) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(_write(Path(sys.argv[1])))
