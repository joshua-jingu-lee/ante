"""폴이 이어서 실패하는 동안 매수를 이어 내는 전략의 매도와 취소가 나가는지 (#4000).

``_read_deadline.py`` 의 둘째 표는 손을 한 번만 대므로, 앞의 매수의 성공이 차단기의 셈을
지우는 것을 보지 못한다. 여기서는 한 번 읽은 뒤 폴이 기한을 넘겨 실제의 물러남으로
실패하고, 그 끝에 손을 한 번 댄다. 요청의 고장은 증권사의 HTTP에서 내어 차단기가
실제로 센다.

고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.
``fixtures/read_deadline_busy_before.json`` 은 ``_read_deadline.py`` 와
같은 커밋에서 같은 방법으로 이 파일도 덮고 뜬다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ante.broker.fill_scheduler import _LOOP_BACKOFF_EXCEPTIONS
from ante.core import clock
from ante.rule.global_rules import DailyLossLimitRule
from tests.unit._excuse_orders import _synced
from tests.unit._read_deadline import (
    ACTS,
    APPLYING,
    BACKFILL,
    BROKEN,
    CUT,
    EXPIRY,
    LATE,
    NAMELESS,
    REQUEST,
    WAITING,
    WHOLE,
    _act,
    ending,
)
from tests.unit._revised_rig import Revised, fresh
from tests.unit._stop_limit_rig import SYMBOL, Desk, Hands, _Answer, signal, within
from tests.unit.test_kis_order_outcome_unknown import _Resp, _status

ENDS = (
    WHOLE,
    BACKFILL,
    EXPIRY,
    APPLYING,
    NAMELESS,
    CUT,
    REQUEST,
    LATE,
    BROKEN,
)
BUSY, IDLE = "매수를 이어 냄", "매수를 내지 않음"
SYNCED = "매수를 이어 내고 잔고의 동기화가 성공함"
BOTH = "매수를 이어 내고 잔고의 동기화도 실패함"
CELLS = [
    " / ".join((end, busy, act))
    for end, busy, act in product(ENDS, (BUSY, SYNCED, BOTH, IDLE), ACTS)
    if (busy != SYNCED or end in (CUT, REQUEST, LATE, BROKEN))
    and (busy != BOTH or end == REQUEST)
]
"동기화의 축은 이력의 조회가 고장 난 꼴에서만 본다."
STEP, UNTIL = 30.0, 1410.0
"매수의 간격과 손을 대는 때. 기한의 뒤에 폴이 실패한 다음이다."
SYNC = 300.0
"잔고의 동기화의 간격."


def _wire(end: str, answer: Any) -> Any:
    """그 꼴로 고장 난 이력의 응답. 요청의 고장이 아니면 온 그대로다."""
    if end == REQUEST:
        return _status(500, '{"rt_cd": "1"}')
    if end == LATE:
        return lambda: TimeoutError("late")
    body = json.loads(answer()._body)
    if end == CUT:
        body = {"rt_cd": "0", "output1": [], "ctx_area_fk100": "", "ctx_area_nk100": ""}
    elif end == BROKEN:
        body["output1"][0]["tot_ccld_qty"] = "네"
    elif end == NAMELESS:
        body["output1"].append({**body["output1"][0], "odno": "", "tot_ccld_qty": "1"})
    made = _Resp(200, json.dumps(body))
    made.headers = {"tr_cont": "F" if end == CUT else "D"}
    return lambda: made


@contextmanager
def _failing(desk: Desk, end: str) -> Iterator[None]:
    """그동안의 폴이 그 꼴로 끝나게 한다. 메우기의 실패는 보유의 조회의 5xx다."""
    exchange = desk.exchange
    if end in (WHOLE, APPLYING, EXPIRY):
        with ending(desk, end):
            yield
        return
    get = exchange.get

    def broken(url: str, headers: Any, params: Any = None) -> Any:
        if url.endswith("inquire-balance"):
            return _Answer(exchange, _status(500, '{"rt_cd": "1"}'))
        answer = get(url, headers, params)
        history = url.endswith("inquire-daily-ccld") and end != BACKFILL
        return _Answer(exchange, _wire(end, answer._answer)) if history else answer

    paper = end == BACKFILL
    with (
        patch.object(exchange, "get", broken),
        patch.object(desk.broker, "is_paper", paper),
    ):
        yield


async def _polled(desk: Desk) -> Exception | None:
    try:
        await desk.poll()
    except Exception as error:
        await within(desk.publisher.catch_up_once())
        return error
    return None


async def touched(folder: Path, cell: str, later: Any = None) -> list[int]:
    """그 손이 처음의 주문에(매도면 새 주문으로) 증권사에 닿았는지와, 나간 매수의 수.

    칸마다 새 시계로 같은 때에 시작해 날이 바뀌지 않는다. ``later`` 는 손을 댄 뒤 더
    기다릴 것이다."""
    hands = Hands(folder / f"{CELLS.index(cell)}.db")
    with clock.use_clock(hands.clock):
        return await _touched(hands, cell, later)


async def _touched(hands: Hands, cell: str, later: Any) -> list[int]:
    end, busy, act = cell.split(" / ")
    async with fresh(hands.path, hands) as at:
        desk, exchange = at.desk, at.exchange
        await desk.hold()
        first = await at.submit()
        await desk.give(replace(signal("limit", quantity=5.0), symbol=WAITING))
        await desk.poll()
        if end == APPLYING:
            exchange.fill(1.0)
        if busy in (SYNCED, BOTH):
            await _synced(at)
        desk.engine.add_account_rule(DailyLossLimitRule("r", {}))
        began, failures, due = clock.monotonic(), 0, 60.0
        placed = len(exchange.placed)
        while (passed := clock.monotonic() - began) < UNTIL:
            if passed >= due:
                with _failing(desk, end):
                    error = await _polled(desk)
                assert (error is None) is (end == WHOLE), cell
                failures = failures + 1 if _backs_off(error) else 0
                due = passed + 60.0 * min(2**failures, 8)
            if busy in (SYNCED, BOTH) and passed % SYNC == 0:
                await _sync(desk, fails=busy == BOTH and passed > 0)
            if busy != IDLE:
                await _buy(at, f"{100000 + int(passed)}")
            hands.clock.advance(STEP)
        bought = len(exchange.placed) - placed
        exchange.sent.clear()
        await _act(at, act)
        if later is not None:
            await later(at, hands)
        return [_reached(at, first, act), bought]


def _backs_off(error: Exception | None) -> bool:
    cut = type(error).__name__ == "IncompleteListError"
    return isinstance(error, _LOOP_BACKOFF_EXCEPTIONS) and not cut


async def _sync(desk: Desk, *, fails: bool) -> None:
    if not fails:
        await within(desk.treasury._do_sync(desk.broker, desk.positions))
        return
    with _failing(desk, BACKFILL):
        try:
            await within(desk.treasury._do_sync(desk.broker, desk.positions))
        except Exception as error:
            assert type(error).__name__ in ("APIError", "CircuitOpenError"), error
        else:
            raise AssertionError("잔고의 조회가 성공했다")


async def _buy(at: Revised, symbol: str) -> None:
    made = replace(signal("limit", quantity=1.0), symbol=symbol)
    await at.desk.give(made)


def _reached(at: Revised, first: str, act: str) -> int:
    if act.endswith("매도"):
        return sum(body.get("PDNO") == SYMBOL for _, body in at.exchange.sent)
    return sum(body.get("ORGN_ODNO") == first for _, body in at.exchange.sent)


TABLE = Path(__file__).parents[1] / "fixtures" / "read_deadline_busy_before.json"


async def _write(path: Path) -> None:
    logging.disable(logging.CRITICAL)
    lines = []
    with tempfile.TemporaryDirectory() as name:
        for cell in CELLS:
            found = json.dumps(await touched(Path(name), cell))
            lines.append(f"{json.dumps(cell, ensure_ascii=False)}: {found}")
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n")


if __name__ == "__main__":
    asyncio.run(_write(Path(sys.argv[1])))
