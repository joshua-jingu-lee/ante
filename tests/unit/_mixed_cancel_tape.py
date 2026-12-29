"""전략이 스스로 낸 취소의 훅과 정정과 스텝의 차례를 뜨는 틀 (#3951).

실제 이벤트 버스와 봇과 게이트웨이를 지난다. 고치기 전의 소스에서도 돈다.
``fixtures/mixed_cancels_before.json`` 을 다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔
``PYTHONPATH`` 로 ``python -m tests.unit._mixed_cancel_tape <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from itertools import groupby
from pathlib import Path
from typing import Any

from ante.core import clock
from ante.eventbus.events import (
    BotStepCompletedEvent,
    OrderCancelEvent,
    OrderModifyEvent,
)
from ante.strategy import Signal, Strategy, StrategyMeta
from tests.unit._async_test_utils import hooks_done, until
from tests.unit._stop_limit_rig import Hands, signal, stop_limit

BEFORE = Path(__file__).parents[1] / "fixtures" / "mixed_cancels_before.json"
KINDS = ("LL", "SS", "LS", "SL", "LSLS")
"취소하는 주문의 유형의 차례(``L`` 지정가, ``S`` 스톱지정가)."
ENDS = ("done", "modify")
HOOKS = ("quick", "rests", "raises")


async def record(hands: Hands, kinds: str, end: str, hook: str) -> list[str]:
    """스텝 셋: 주문을 내고, 취소(와 정정)를 내고, 새 주문을 낸다. 뒤의 둘을 뜬다."""
    lines: list[str] = []
    steps = 0
    ids: list[str] = []

    def named(order_id: str) -> str:
        return f"o{ids.index(order_id) + 1}"

    class Taped(Strategy):
        meta = StrategyMeta(name="taped", version="1.0.0", description="test")

        async def on_step(self, context: Any) -> list[Signal]:
            nonlocal steps
            steps += 1
            if steps == 1:
                orders = [stop_limit() if k == "S" else signal("limit") for k in kinds]
                return [*orders, signal("limit")]
            told = sum("<" in line for line in lines)
            if steps < 4:
                lines.append(f"on_step 끝난 훅 {told}")
            if steps == 2:
                for order_id in ids[:-1]:
                    self.ctx.cancel_order(order_id, reason="test")
                if end == "modify":
                    self.ctx.modify_order(ids[-1], price=900.0)
            return [signal("limit")] if steps == 3 else []

        async def on_order_update(self, update: dict[str, Any]) -> None:
            if update["status"] == "submitted":
                ids.append(update["order_id"])
                if steps == 1:
                    return
            name = f"{named(update['order_id'])} {update['status']}"
            lines.append(f"{name}>")
            if hook == "rests":
                await asyncio.sleep(0.02)
            lines.append(f"{name}<")
            if hook == "raises":
                raise RuntimeError("전략의 가짜 실패")

    desk = await hands.boot(Taped, start=False)
    bot = desk.bot
    bot.config.interval_seconds = 0
    bot._supervised_step = type(bot)._supervised_step.__get__(bot)  # type: ignore[method-assign]

    def see(event: Any) -> None:
        if isinstance(event, OrderCancelEvent | OrderModifyEvent):
            lines.append(f"{named(event.order_id)} {type(event).__name__}")
        elif isinstance(event, BotStepCompletedEvent) and 1 < steps < 4:
            lines.append("스텝의 끝")

    desk.bus.use(see)
    assert desk.manager is not None
    await desk.manager.start_bot(bot.bot_id)
    await until(lambda: steps >= 5, "다섯째 스텝", seconds=10)
    await hooks_done(bot)
    return lines


def by_order(lines: list[str]) -> list[str]:
    """정정과 스텝 사이의 취소의 줄을 주문마다 모은다. 두 줄의 겹침만 지운다."""
    shown: list[str] = []
    for fence, part in groupby(
        lines, lambda line: not line[1].isdigit() or "odif" in line
    ):
        shown += part if fence else sorted(part, key=lambda line: line.split()[0])
    return shown


async def _write(target: Path) -> None:
    made: dict[str, list[str]] = {}
    for kinds in KINDS:
        for end in ENDS:
            for hook in HOOKS:
                with tempfile.TemporaryDirectory() as path:
                    hands = Hands(Path(path) / "ledger.db")
                    with clock.use_clock(hands.clock):
                        try:
                            cell = await record(hands, kinds, end, hook)
                        finally:
                            await hands.opened[-1].shut()
                made[f"{kinds}-{end}-{hook}"] = cell
    text = json.dumps(made, ensure_ascii=False, indent=1)
    target.write_text(f"{text}\n", encoding="utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(_write(Path(sys.argv[1])))
