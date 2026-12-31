"""접수의 시각의 표 (#3966, 스펙 broker-adapter/09 「체결 내역과 미체결」).

실제 해외 어댑터로 주문 하나를 내고, 같은 번호의 행들을 폴마다 답한다. 폴, 추적기, 반영,
알림, DB가 실제이고 증권사만 가짜다. 고치기 전의 소스에서도 돈다.

``fixtures/order_time_before.json`` 을 다시 뜨려면 고치기 전의 ``src/ante`` 를 두고
``PYTHONPATH=src:. python -m tests.unit._order_time_table <낼 파일>`` 을 쓴다.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
import tempfile
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ante.broker.exceptions import BrokerError
from ante.broker.kis_response import KISOverseasPlace
from ante.broker.unfit_fills import FillScope, missing_fill
from ante.core import clock
from tests.unit._stop_limit_bench import BOT
from tests.unit._unseen_orders import DAY, PAPER, US, Till, counter, number
from tests.unit.kis_overseas_adapter_kit import (
    CANCEL_PATH,
    OPEN_ORDERS_PATH,
    ORDER_PATH,
)
from tests.unit.kis_overseas_orders import ACCT, fill_row
from tests.unit.kis_overseas_wire import Reply

BEFORE = Path(__file__).parent.parent / "fixtures" / "order_time_before.json"
MINE, BESIDE = number(0), number(1)
PLACED = datetime(2026, 12, 28, 23, 40, 30)
"답의 주문시각. 9시간과 14시간을 더하면 자정을 넘는다."
HOUR = 3600
BLANK = None
type Line = tuple[int, int, str, int | None]
"행 하나의 (주문 수량, 체결, 종목, 답과의 차이의 초). 차이가 없으면 시각이 빈 글이다."

GAPS = {
    "0분": 0,
    "60초": 60,
    "60초 앞": -60,
    "61초": 61,
    "30분": 30 * 60,
    "9시간": 9 * HOUR,
    "9시간 앞": -9 * HOUR,
    "13시간": 13 * HOUR,
    "14시간": 14 * HOUR,
    "빈 시각": BLANK,
}
FAR = 11 * 60 + 7
"다른 주문의 접수까지의 초."
OTHERS = {
    "값이 같은": (10, "AAPL"),
    "수량이 적은": (7, "AAPL"),
    "수량이 많은": (12, "AAPL"),
    "종목이 다른": (10, "MSFT"),
}
FILLS = (0, 4, 10)
OURS, THEIRS, BOTH, SPLIT = "우리 행", "다른 주문의 행", "두 행", "나뉜 우리 행"
WORLDS: dict[str, list[Line]] = {
    **{
        f"{OURS} {gap} {filled}": [(10, filled, "AAPL", away)]
        for gap, away in GAPS.items()
        for filled in FILLS
    },
    **{
        f"{THEIRS} {who} {filled}": [(size, min(filled, size), name, FAR)]
        for who, (size, name) in OTHERS.items()
        for filled in FILLS
    },
    **{
        f"{BOTH} {who} {filled}": [
            (10, 0, "AAPL", 0),
            (size, min(filled, size), name, FAR),
        ]
        for who, (size, name) in OTHERS.items()
        for filled in (0, 10)
    },
    **{
        f"{SPLIT} {filled}": [(10, 0, "AAPL", 0), (10, filled, "AAPL", 75)]
        for filled in FILLS
    },
}
NO_ANSWER = "답에 시각이 없다"
"답의 주문시각이 없는 세계. 다른 주문의 값이 같은 전량 체결의 행이 온다."
WORLDS[NO_ANSWER] = [(10, 10, "AAPL", FAR)]
STAY, BOOT, LATE = "그대로", "다시 띄움", "한 폴 늦게"
"늦게면 첫 폴의 온전한 답에 그 번호의 행이 없고 둘째 폴부터 온다."
CELLS = [
    f"{kind} / {world} / {boot}"
    for kind in (US, PAPER)
    for world in WORLDS
    for boot in (STAY, BOOT, LATE)
]
POLLS = 13
"같은 날의 폴. 끝의 것은 읽은 폴의 기한을 지난 뒤다."


def stamp(away: int | None) -> str:
    return "" if away is None else f"{PLACED + timedelta(seconds=away):%H%M%S}"


async def place(desk: Till, answered: str | None) -> None:
    """실제 어댑터로 열 주를 사고 추적기에 적는다."""
    broker = desk.broker
    told = {} if answered is None else {"ORD_TMD": answered}
    output = {"ODNO": MINE, **told}
    replies = desk.orders.wire.replies
    replies[f"{broker.base_url}{ORDER_PATH}"] = Reply.of(
        {"rt_cd": "0", "output": output}
    )
    replies[f"{broker.base_url}{CANCEL_PATH}"] = Reply.of(
        {"rt_cd": "0", "output": {"ODNO": number(900)}}
    )
    replies[f"{broker.base_url}{OPEN_ORDERS_PATH}"] = lambda _: Reply.of(
        {"rt_cd": "0", "output": desk.orders.rows}, tr_cont="D"
    )
    broker.token_expires_at = clock.now(UTC).replace(year=2100)
    broker._ready["AAPL", "buy"] = KISOverseasPlace("NASD", "AAPL")
    assert await broker.place_order("AAPL", "buy", 10.0, "limit", 101.0) == MINE
    await desk.limit(MINE)


async def cancel(desk: Till) -> str:
    """취소가 싣고 나간 수량. 나가지 않았으면 오류의 이름이다."""
    sent = len(desk.orders.wire.calls)
    try:
        await desk.broker.cancel_order(MINE)
    except BrokerError as exc:
        calls = desk.orders.wire.calls[sent:]
        return calls[0][2]["json"]["ORD_QTY"] if calls else type(exc).__name__
    raise AssertionError("취소에는 참이 없다")


async def pending(desk: Till) -> str:
    """미체결의 조회의 답."""
    try:
        return repr(await desk.broker.get_pending_orders())
    except BrokerError as exc:
        return str(exc)


def refused(desk: Till) -> str:
    found = missing_fill(desk.tracker.doubts(ACCT), FillScope.SYMBOL, BOT, "AAPL")
    return found.detail if found else ""


class Lines(logging.Handler):
    """``ante`` 의 로그의 줄."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        said = record.getMessage()
        self.lines.append(f"{record.name} {record.levelname} {said}")


async def told(folder: Path, cell: str, switch: str = "") -> dict[str, Any]:
    """칸 하나. ``switch`` 를 주면 어댑터의 그 이름의 값을 켠다. 이름은 시험만 안다."""
    kind, world, boot = cell.split(" / ")
    async with counter(folder / "cell.db", kind) as desk:
        lines, logs = Lines(), logging.getLogger("ante")
        level = logs.level
        logs.addHandler(lines)
        logs.setLevel(logging.INFO)
        try:
            return await _story(desk, world, boot, switch, lines)
        finally:
            logs.removeHandler(lines)
            logs.setLevel(level)


async def _story(
    desk: Till, world: str, boot: str, switch: str, lines: Lines
) -> dict[str, Any]:
    if switch:
        assert getattr(type(desk.broker), switch) is False
        setattr(desk.broker, switch, True)
    events: list[str] = []
    publish: Any = desk.bus.publish

    async def heard(event: Any) -> None:
        fields = {
            k: v
            for k, v in vars(event).items()
            if k not in ("event_id", "timestamp", "trade_id")
        }
        events.append(f"{type(event).__name__} {fields}")
        await publish(event)

    desk.bus.publish = heard  # type: ignore[method-assign]
    await place(desk, None if world == NO_ANSWER else stamp(0))
    await desk.limit(BESIDE)
    rows = [
        fill_row(MINE, size, filled, pdno=name, ord_tmd=stamp(away))
        for size, filled, name, away in WORLDS[world]
    ]
    beside = fill_row(BESIDE, 10, 0)
    desk.orders.rows = [beside] if boot == LATE else [*rows, beside]
    letters, stops = [], []

    async def look(after: float = 60.0) -> None:
        await desk.go(after)
        letters.append((await desk.letters())[0])
        stops.append(refused(desk))

    if boot == BOOT:
        await desk.reboot()
        desk.bus.publish = heard  # type: ignore[method-assign]
        desk.broker._known, desk.broker._known_on = {}, None
    for _ in range(3):
        await look()
        desk.orders.rows = [*rows, beside]
    asked = await pending(desk)
    left = await cancel(desk)
    for _ in range(POLLS - 3):
        await look()
    await look(DAY)
    for _ in range(2):
        await look()
    dump = await desk.db.fetch_all("SELECT * FROM order_tracker ORDER BY order_id")
    return {
        "letters": "".join(letters),
        "refused": stops,
        "pending": asked,
        "cancel": left,
        "bought": await desk.bought(),
        "alerts": [f"{n.title} {n.message}" for n in desk.alerts],
        "events": events,
        "tracker": [dict(row) for row in dump],
        "asked": [repr(one) for one in desk.orders.asked],
        "sent": [repr(one[:2]) for one in desk.orders.wire.calls],
        "log": lines.lines,
    }


def brief(seen: dict[str, Any], *, without: str = "") -> dict[str, Any]:
    """견줄 것. 긴 것은 셈으로 줄인다. ``without`` 이 든 로그의 줄은 뺀다."""
    log = [line for line in seen["log"] if not without or without not in line]
    whole = json.dumps({**seen, "log": log}, ensure_ascii=False, default=repr)
    return {
        "letters": seen["letters"],
        "bought": seen["bought"],
        "cancel": seen["cancel"],
        "whole": hashlib.sha256(whole.encode()).hexdigest()[:16],
    }


async def table(folder: Path, cells: Iterable[str], switch: str = "") -> dict[str, Any]:
    found = {}
    for at, cell in enumerate(cells):
        room = folder / f"{at}{switch}"
        room.mkdir()
        found[cell] = await told(room, cell, switch)
    return found


def _main(path: Path) -> None:
    with tempfile.TemporaryDirectory() as folder:
        found = asyncio.run(table(Path(folder), CELLS))
    lines = [
        f"{json.dumps(cell, ensure_ascii=False)}: "
        f"{json.dumps(brief(seen), ensure_ascii=False)}"
        for cell, seen in found.items()
    ]
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
