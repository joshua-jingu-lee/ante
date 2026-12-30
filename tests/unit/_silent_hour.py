"""조회가 내내 실패하는 한 시간에 전략의 매도와 정지의 취소를 재는 틀 (#4010).

``_halt_lanes.py`` 의 계좌와 가상의 시계 위에서 시세의 조회를 이어서 실패시켜 차단기를
다시 연다. 매도는 답을 잃고, 정지의 줄에서는 맨 앞의 주문만 끝까지 답하지 않는다.
고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.
``fixtures/silent_hour_before.json`` 을 다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔
``PYTHONPATH`` 로 ``python -m tests.unit._silent_hour <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from itertools import product
from pathlib import Path
from typing import Any

from ante.core import clock
from ante.eventbus.events import NotificationEvent
from tests.conftest import ManualClock
from tests.unit._halt_lanes import OK, SILENT, STRATEGY, Order, _Cell, _Slow
from tests.unit._stop_limit_rig import TEN, UNKNOWN, Hands, signal, within
from tests.unit.test_kis_order_outcome_unknown import _status

BEFORE = Path(__file__).parents[1] / "fixtures" / "silent_hour_before.json"
HOUR, STEP = 3600.0, 10.0
LOST, PLACED = "답이 없음", "답만 잃고 접수됨"
SELLS = {
    f"{answer} | {gap:g} | {age:g} | {each}": (answer, gap, age, each)
    for answer, gap, age, each in (
        *product((LOST,), (7.0, 30.0, 45.0), (0.0, 40.0, 55.0), (1, 3)),
        (PLACED, 7.0, 0.0, 1),
        (PLACED, 30.0, 55.0, 3),
    )
}
"매도의 답과 조회의 간격과 차단기의 처음 나이와 스텝마다 내는 매도의 수."
HALTS = ("stop", "delete", "account")
AGES = (0.0, 50.0, 54.0, 58.0)
QUERIES = (7.0, 30.0)
"조회의 간격."
LANE: list[Order] = [("L", SILENT, 0), *[("L", OK, 0)] * 3]
"끝까지 답하지 않는 주문 하나와 그 뒤의 산 주문 셋."
STUCK = [
    f"{how} | {age:g} | {gap:g}" for how, age, gap in product(HALTS, AGES, QUERIES)
]


class _Hour(_Cell):
    gap, each = QUERIES[0], 1
    answer = ""

    def _watch(self) -> None:
        super()._watch()
        exchange, bus = self.desk.exchange, self.desk.bus
        cancel = exchange.post
        self.sold: list[float] = []
        self.told = 0

        def post(url: str, headers: Mapping[str, str], json: Any, **more: Any) -> Any:
            if "PDNO" not in json:
                return cancel(url, headers, json, **more)
            self.sold.append(self.now())
            if self.answer == PLACED:
                exchange.sent.append((headers["tr_id"], dict(json)))
                exchange._place(json)
            return _Slow(self.sleeps, TimeoutError, 10.0)

        def get(url: str, headers: Any, params: Any = None) -> Any:
            return _Slow(self.sleeps, _status(500), 0.1)

        def heard(event: Any) -> None:
            self.told += event.title == UNKNOWN

        exchange.post, exchange.get = post, get  # type: ignore[method-assign]
        bus.subscribe(NotificationEvent, heard, priority=1000)

    async def _every(self, seconds: float, work: Callable[[], Awaitable[Any]]) -> None:
        while True:
            await work()
            await self.sleeps.sleep(seconds)

    async def _ask(self) -> None:
        try:
            await self.desk.broker.get_current_price("005930")
        except Exception as error:
            assert type(error).__name__ in ("APIError", "CircuitOpenError"), error

    async def _sell(self) -> None:
        [bot] = self.bots
        await bot._publish_signals(
            [signal("limit", side="sell", quantity=1.0)] * self.each, run=bot._run
        )

    async def _work(
        self, horizon: float, shut_at: float | None, again_at: float | None
    ) -> None:
        works = [self._every(self.gap, self._ask)]
        if self.answer:
            works.append(self._every(STEP, self._sell))
        tasks = [asyncio.ensure_future(work) for work in works]
        try:
            if self.answer:
                await self._until(horizon)
            else:
                await super()._work(horizon, None, None)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def _run(
    path: Path,
    how: str,
    orders: list[Order],
    age: float,
    gap: float,
    answer: str = "",
    each: int = 1,
) -> dict[str, Any]:
    hands = Hands(path)
    manual = hands.clock = ManualClock(TEN)
    with clock.use_clock(manual):
        desk = await hands.boot()
        try:
            if answer:
                await desk.hold(80.0)
            cell = _Hour(desk, manual, how, orders)
            cell.gap, cell.answer, cell.each = gap, answer, each
            await cell.arrange(age, float("inf"))
            seen = await cell.run(HOUR, None, None)
            if not answer:
                return {"done": seen.done}
            rows = await desk.db.fetch_all(
                "SELECT order_id FROM order_submissions WHERE side = 'sell'"
            )
            sides = [o.row["sll_buy_dvsn_cd"] for o in desk.exchange.orders.values()]
            return {
                "sold": cell.sold,
                "told": cell.told,
                "rows": len(rows),
                "book": sides.count("01"),
            }
        finally:
            await within(desk.shut())


async def sells(folder: Path, name: str) -> dict[str, Any]:
    """전략이 스텝마다 매도를 내는 한 시간."""
    answer, gap, age, each = SELLS[name]
    path = folder / f"sells-{list(SELLS).index(name)}.db"
    return await _run(path, STRATEGY, [("L", OK, 0)], age, gap, answer, each)


async def stuck(folder: Path, name: str) -> list[float | None]:
    """맨 앞의 주문이 답하지 않는 정지에서 주문마다 거둔 때."""
    how, age, gap = name.split(" | ")
    path = folder / f"stuck-{STUCK.index(name)}.db"
    found = await _run(path, how, LANE, float(age), float(gap))
    done: list[float | None] = found["done"]
    return done


async def _write(target: Path) -> None:
    rows: dict[str, Any] = {}
    with tempfile.TemporaryDirectory() as made:
        for name in SELLS:
            rows[name] = await sells(Path(made), name)
        for name in STUCK:
            rows[name] = await stuck(Path(made), name)
    shown = [
        f"{json.dumps(k, ensure_ascii=False)}: {json.dumps(v)}" for k, v in rows.items()
    ]
    target.write_text("{\n" + ",\n".join(shown) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(_write(Path(sys.argv[1])))
