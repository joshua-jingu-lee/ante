"""예외도 취소도 없는 가상 주문의 결과를 글자로 잠근다 (#3905).

유형, 매수와 매도, 그리고 끝을 가르는 갈래의 곱이다. 칸마다 나간 이벤트와 알림의
차례와 내용(ID와 시각은 뺀다), 전략의 통보, 거래의 행, 예약과 가용과 보유의 변화,
발행하지 않은 체결, 증권사로 나간 요청의 수를 ``fixtures/virtual_endings_table.json``
의 글과 견준다. 그 표는 실행기의 끝을 모으기 전의 코드에서 뜬 것이다.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from ante.account.models import TradingMode
from ante.eventbus.events import OrderCancelEvent, OrderModifyEvent
from tests.unit._virtual_ending_rig import (
    ACCOUNT,
    BOT,
    KINDS,
    SIDES,
    SITUATIONS,
    VirtualEnds,
    virtual_ends,
)

TABLE = Path(__file__).resolve().parents[1] / "fixtures" / "virtual_endings_table.json"
STOPS = ("stop", "stop_limit")
MORE = ("oversold", "again", "live", "live_unregistered")
"갈래 가운데 주문이나 배선을 바꾸는 것."


async def _more(made: VirtualEnds, kind: str, side: str, name: str) -> str:
    event = made.ready(kind, side)
    if name == "oversold":
        event = replace(event, side="sell", quantity=1e9)
    elif name == "again":
        await made.publish(event)
        event = replace(event)
    elif name == "no_recorder":
        made.executor._fill_applier = None
    else:
        made.accounts.over = {"trading_mode": TradingMode.LIVE}
        if name == "live_unregistered":
            made.executor.unregister_bot(BOT)
    seen = await made.publish(event)
    await made.clear()
    return "\n".join(seen.trace())


async def _follow_up(made: VirtualEnds, name: str) -> str:
    """체결된 가상 주문의 취소와 정정. 게이트웨이가 추적 기록이 없다고 끝낸다."""
    event = made.ready()
    await made.publish(event)
    made.events.clear()
    made.script.updates.clear()
    given = {"account_id": ACCOUNT, "bot_id": BOT, "order_id": event.order_id}
    if name == "cancel":
        request: object = OrderCancelEvent(**given)
    else:
        request = OrderModifyEvent(**given, price=99.0)
        object.__setattr__(request, "_approved", True)
    await made.stack.bus.publish(request)  # type: ignore[arg-type]
    seen = await made._seen(event, False, 0.0, 0.0, 0)
    lines = [x for x in seen.trace() if not x.startswith(("가용", "보유"))]
    return "\n".join(line for line in lines if name.title() not in line[:12])


async def table(made: VirtualEnds) -> dict[str, str]:
    """칸 전부의 글."""
    found = {}
    for side in SIDES:
        for kind in (*KINDS, *STOPS):
            for name, prepare in SITUATIONS.items():
                event = made.ready(kind, side)
                prepare(made)
                seen = await made.publish(event)
                assert seen.ends == 1, (kind, side, name)
                assert not seen.cancelled
                found[f"{kind}/{side}/{name}"] = "\n".join(seen.trace())
        for kind in KINDS:
            for name in MORE:
                found[f"{kind}/{side}/{name}"] = await _more(made, kind, side, name)
    for name in ("cancel", "modify"):
        found[name] = await _follow_up(made, name)
    assert made.stack.problems() == [], made.stack.problems()
    for side in SIDES:
        found[f"limit/{side}/no_recorder"] = await _more(
            made, "limit", side, "no_recorder"
        )
    return found


def _written() -> dict[str, str]:
    rows = json.loads(TABLE.read_text(encoding="utf-8"))
    return {cell: "\n".join(row["trace"]) for row in rows for cell in row["cells"]}


async def test_an_undisturbed_virtual_order_ends_as_written(tmp_path: Path) -> None:
    async with virtual_ends(tmp_path / "ledger.db") as made:
        found = await table(made)
    assert found == _written()
