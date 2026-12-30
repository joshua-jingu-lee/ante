"""조회만 실패해 차단기가 열린 계좌에서 손을 대고, 앞뒤의 매수와 함께 보는 틀 (#4010).

실제의 봇, 규칙, 자금, 게이트웨이, 추적기, 폴러, 국내 어댑터이고 증권사의 HTTP와 시계만
가짜다. 체결 내역과 잔고의 조회가 5xx로 실패해 차단기를 연다. 매수는 정한 때에 낸다.
고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.
``fixtures/queries_down_before.json`` 을 다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔
``PYTHONPATH`` 로
``python -m tests.unit._queries_down <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import Callable
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any

from ante.core import clock
from tests.unit._cancel_times import _halt
from tests.unit._read_deadline import REQUEST
from tests.unit._read_deadline_busy import _failing, _polled, _sync
from tests.unit._revised_rig import Revised, fresh
from tests.unit._stop_limit_rig import (
    BOT,
    SYMBOL,
    Hands,
    _Answer,
    signal,
    stop_limit,
    within,
)

BEFORE = Path(__file__).parents[1] / "fixtures" / "queries_down_before.json"
SELL, SELL_STOP, MARKET = "지정가 매도", "스톱지정가 매도", "시장가 매도"
CANCEL, MODIFY = "전략의 취소", "정정"
STOP, DELETE, SUSPEND, KILL = "봇의 정지", "봇의 삭제", "계좌의 정지", "전체 정지"
ACTS = (SELL, SELL_STOP, MARKET, CANCEL, MODIFY, STOP, DELETE, SUSPEND, KILL)
OK, SILENT = "성공", "답 없음"
CELLS = [" / ".join(cell) for cell in product(ACTS, (OK, SILENT))]
BUYS = (0.0, 10.0, 59.0, 61.0, 70.0)
"차단기가 열린 때에서 매수를 내는 때. 손은 5초에 댄다."


async def touched(
    folder: Path, cell: str, later: Callable[[Revised], Any] | None = None
) -> dict[str, Any]:
    """손과 매수가 증권사에 닿았는지와, 증권사의 장부(종목, 방향, 열렸는지)와 차단기."""
    act, answer = cell.split(" / ")
    hands = Hands(folder / f"{CELLS.index(cell)}.db")
    with clock.use_clock(hands.clock):
        async with fresh(hands.path, hands) as at:
            desk, exchange = at.desk, at.exchange
            await desk.hold()
            first = await at.submit()
            await _open_the_breaker(at, hands)
            exchange.sent.clear()
            if answer == SILENT:
                _silence(at)
            began, bought, reached = clock.monotonic(), [], -1
            for due in BUYS:
                if reached < 0 and due > 5.0:
                    hands.clock.advance(began + 5.0 - clock.monotonic())
                    await _act(at, act)
                    reached = _reached(at, first, act)
                hands.clock.advance(began + due - clock.monotonic())
                bought.append(await _bought(at, f"{200000 + int(due)}"))
            if later is not None:
                await later(at)
            breaker = desk.broker.circuit_breaker
            book = [
                [o.row["pdno"], o.row["sll_buy_dvsn_cd"], o.open]
                for o in exchange.orders.values()
            ]
            return {
                "reached": reached,
                "book": book,
                "bought": bought,
                "breaker": [str(breaker._state), breaker.failure_count],
            }


async def _open_the_breaker(at: Revised, hands: Hands) -> None:
    """폴과 잔고의 동기화가 함께 실패해 연다. 주문의 길은 성공한 채다."""
    for _ in range(3):
        hands.clock.advance(60.0)
        with _failing(at.desk, REQUEST):
            assert await _polled(at.desk) is not None
        if at.desk.broker.circuit_breaker._state != "open":
            await _sync(at.desk, fails=True)
    assert at.desk.broker.circuit_breaker._state == "open"


def _silence(at: Revised) -> None:
    """매도와 취소와 정정에만 답하지 않는다. 요청은 받은 것으로 적는다."""
    exchange = at.exchange
    post = exchange.post

    def quiet(url: str, headers: Any, json: Any, **more: Any) -> Any:
        if headers["tr_id"].endswith("12U"):
            return post(url, headers, json, **more)
        exchange.sent.append((headers["tr_id"], dict(json)))
        return _Answer(exchange, TimeoutError)

    exchange.post = quiet  # type: ignore[method-assign]


async def _act(at: Revised, act: str) -> None:
    desk = at.desk
    manager = desk.manager
    assert manager is not None
    if act == SELL_STOP:
        await desk.give(stop_limit("sell", 1.0))
    elif act in (SELL, MARKET):
        kind = "limit" if act == SELL else "market"
        await desk.give(signal(kind, side="sell", quantity=1.0))
    elif act == CANCEL:
        await at.cancel()
    elif act == MODIFY:
        await at.modify()
    elif act == STOP:
        await desk.stop()
    elif act == DELETE:
        # 남은 주문이 있어 멈춘 삭제는 거부로 끝난다
        await asyncio.gather(within(manager.delete_bot(BOT)), return_exceptions=True)
    elif act == SUSPEND:
        await desk.suspend()
    else:
        await _halt(at)


def _reached(at: Revised, first: str, act: str) -> int:
    bodies = [body for _, body in at.exchange.sent]
    if act.endswith("매도"):
        return sum(body.get("PDNO") == SYMBOL for body in bodies)
    return sum(body.get("ORGN_ODNO") == first for body in bodies)


async def _bought(at: Revised, symbol: str) -> bool | None:
    """그 매수가 증권사에 닿았는지. 봇이 멈췄으면 내지 못해 ``None`` 이다."""
    manager = at.desk.manager
    assert manager is not None
    bot = manager.get_bot(BOT)
    if bot is None or str(bot.status) != "running":
        return None
    made = replace(signal("limit", quantity=1.0), symbol=symbol)
    await at.desk.give(made)
    return any(body.get("PDNO") == symbol for _, body in at.exchange.sent)


async def _write(target: Path) -> None:
    rows = []
    with tempfile.TemporaryDirectory() as made:
        for cell in CELLS:
            found = json.dumps(await touched(Path(made), cell))
            rows.append(f"{json.dumps(cell, ensure_ascii=False)}: {found}")
    target.write_text("{\n" + ",\n".join(rows) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(_write(Path(sys.argv[1])))
