"""온전한 체결의 반영은 #3903의 앞과 글자까지 같다 (V1).

``test_unrevised_orders_unchanged.py`` 가 지정가와 메우기를 본다. 여기서는 시장가와
스톱지정가, 정정한 주문, 가짜 증권사 둘을 본다. 표는 고치기 전의 코드로 떴고
``ANTE_WRITE_WHOLE`` 을 주면 다시 뜬다.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from ante.broker.mock import FillMode, MockBrokerAdapter
from ante.broker.test import TestBrokerAdapter as Simulated
from tests.unit._revised_rig import Revised, RevisingExchange, fresh
from tests.unit._stop_limit_rig import SYMBOL, Hands, hands, within
from tests.unit._unfit_rig import DAY, place, polled
from tests.unit.test_unrevised_orders_unchanged import _trace

__all__ = ["hands"]

TABLE = Path(__file__).parents[1] / "fixtures" / "whole_fills_table.json"
SHORT = re.compile(r"\b[0-9a-f]{8}\b")
type Scene = Callable[[Revised, Hands], Awaitable[None]]


async def _partly(at: Revised, _: Hands) -> None:
    for quantity in (3.0, 2.0):
        at.exchange.fill(quantity, 995.0)
        await at.poll()
    await at.poll()


async def _whole(at: Revised, _: Hands) -> None:
    at.exchange.fill(10.0, 995.0)
    await at.poll()


async def _late(at: Revised, _: Hands) -> None:
    await at.cancel()
    at.exchange.fill(4.0, 995.0)
    await at.poll()


async def _expired(at: Revised, hands: Hands) -> None:
    at.exchange.fill(4.0, 995.0)
    at.exchange.close()
    hands.clock.advance(DAY)
    await at.poll()
    await at.poll()
    await at.desk.treasury._release_expired_reservations()


async def _revised_new(at: Revised, _: Hands) -> None:
    await at.modify()
    at.exchange.fill(4.0, 990.0)
    await at.poll()
    await at.cancel()


async def _revised_both(at: Revised, _: Hands) -> None:
    at.exchange.fill(3.0, 1000.0)
    await at.modify()
    at.exchange.fill(4.0, 990.0)
    await at.poll()
    await at.desk.stop()


async def _revised_in_the_app(at: Revised, _: Hands) -> None:
    at.exchange.revise(list(at.exchange.orders)[-1])
    at.exchange.fill(4.0, 990.0)
    await at.poll()
    await at.poll()


SCENES: dict[str, dict[str, Scene]] = {
    "market": {"partly": _partly, "whole": _whole, "late": _late, "expired": _expired},
    "stop_limit": {"partly": _partly, "late": _late, "expired": _expired},
    "limit": {
        "revised_new": _revised_new,
        "revised_both": _revised_both,
        "revised_in_the_app": _revised_in_the_app,
    },
}


def mock_broker(mode: FillMode = FillMode.DELAYED) -> MockBrokerAdapter:
    return MockBrokerAdapter({"prices": {SYMBOL: 1000.0}, "fill_mode": mode.value})


def simulated() -> Simulated:
    return Simulated({"seed": 7})


@asynccontextmanager
async def faked(path: Path, hands: Hands, broker: Any) -> AsyncIterator[Revised]:
    """가짜 증권사 위의 칸 하나."""
    cell = Hands(path)
    cell.clock, cell.broker, cell.fees = hands.clock, broker, hands.fees
    await broker.connect()
    exchange = cell.exchange = RevisingExchange()
    try:
        yield Revised(await cell.boot(), exchange)
    finally:
        for desk in reversed(cell.opened):
            await within(desk.shut())


async def _domestic(tmp_path: Path, hands: Hands) -> dict[str, list[str]]:
    found = {}
    for kind, scenes in SCENES.items():
        for name, scene in scenes.items():
            for side in ("buy", "sell"):
                async with fresh(tmp_path / f"{len(found)}.db", hands) as at:
                    await place(at, kind, side)
                    await scene(at, hands)
                    found[f"{kind}/{name}/{side}"] = await _trace(at)
    return found


async def _fakes(tmp_path: Path, hands: Hands) -> dict[str, list[str]]:
    """가짜 둘의 매수. 이력이 물은 기간과 저장된 행을 적는다."""
    found = {}
    brokers: dict[str, Callable[[], Any]] = {
        "mock-now": lambda: mock_broker(FillMode.IMMEDIATE),
        "mock-delayed": mock_broker,
        "mock-partial": lambda: mock_broker(FillMode.PARTIAL),
        "test": simulated,
    }
    for name, make in brokers.items():
        for kind in ("limit", "market"):
            path = tmp_path / f"fake-{len(found)}.db"
            broker = make()
            asked: list[Any] = []
            history = broker.get_order_history

            async def noted(
                *a: Any, _h: Any = history, _s: Any = asked, **k: Any
            ) -> Any:
                _s.append([f"{day[:4]}/{day[4:]}" for day in (*a, *k.values())])
                return await _h(*a, **k)

            broker.get_order_history = noted
            async with faked(path, hands, broker) as at:
                await place(at, kind, symbol="000001" if name == "test" else SYMBOL)
                for _ in range(3):
                    assert await polled(at) == ""
                found[f"{name}/{kind}"] = [
                    SHORT.sub("<번호>", line)
                    for line in [*await _trace(at), f"물은 기간 {asked}"]
                ]
    return found


async def test_whole_fills_match_the_table(tmp_path: Path, hands: Hands) -> None:
    hands.fees = False
    seen = await _domestic(tmp_path, hands) | await _fakes(tmp_path, hands)
    if os.environ.get("ANTE_WRITE_WHOLE"):
        TABLE.write_text(json.dumps(seen, ensure_ascii=False, indent=1) + "\n")
    table = json.loads(TABLE.read_text())
    assert seen.keys() == table.keys()
    assert [k for k in seen if seen[k] != table[k]] == []
