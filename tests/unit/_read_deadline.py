"""체결 내역을 읽은 뒤 폴이 여러 꼴로 끝나는 동안의 규칙의 판정과 나간 요청 (#4000).

칸은 다시 띄웠는지, 빠진 체결의 방향, 폴의 끝의 꼴의 곱이고, 칸마다 때 셋에서
``_fill_verdicts.py`` 의 물음을 모두 넣는다. 둘째 표는 기한의 뒤에 낸 매도와 취소와
정정과 정지가 증권사로 보낸 요청이다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지
않는다.

``fixtures/read_deadline_before.json`` 은 읽기의 기한이 없던 cc25da4b의 답이다. 다시
뜨려면 그 커밋을 빈 폴더에 풀고, 이 파일을 그 위에 덮은 뒤 그 폴더에서
``PYTHONPATH=src:. python -m tests.unit._read_deadline <낼 파일>`` 을 돌린다. 제품을
고칠 때 따라 고치지 않는다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from ante.broker.exceptions import APIError, IncompleteListError
from ante.broker.unfinished_lists import NAMELESS_FILLS
from ante.core import clock
from ante.rule.global_rules import DailyLossLimitRule
from tests.unit._cancel_times import _halt
from tests.unit._fill_verdicts import (
    ASKED,
    FILLED,
    LOT,
    NONE,
    PASSED,
    RULED,
    SELL,
    SHAPES,
    UNSETTLED,
    judged,
    letter,
    opened,
    use,
)
from tests.unit._revised_rig import Revised, fresh
from tests.unit._stop_limit_rig import SYMBOL, Desk, Hands, signal, within
from tests.unit._unfit_rig import DAY

LIMIT = 600.0
"기본 설정의 기한. 동기화 주기 300초의 두 배다."
WAITING = "000100"
"늘 함께 있는, 체결이 없는 열린 매수의 종목. 모의투자의 메우기가 보유를 묻게 한다."
WHOLE, IDLE = "온전함", "물을 주문이 없음"
APART = "온전하나 지난 날을 따로 묻는 조회가 실패함"
CUT, REQUEST, LATE, BROKEN = "끊긴 목록", "요청의 실패", "시간 초과", "해석 오류"
APPLYING, NAMELESS = "반영의 예외", "번호 없는 체결만 있는 목록"
BACKFILL, EXPIRY = "모의투자의 메우기의 실패", "만료의 저장의 실패"


@dataclass(frozen=True)
class End:
    """관문이 읽은 것으로 치는가, 대사의 기동 뒤의 까닭이 풀리는가."""

    gate: bool
    reconcile: bool


ENDS = {
    WHOLE: End(True, True),
    IDLE: End(True, True),
    APART: End(True, True),
    BACKFILL: End(False, True),
    EXPIRY: End(False, True),
    APPLYING: End(False, False),
    NAMELESS: End(False, False),
    CUT: End(False, False),
    REQUEST: End(False, False),
    LATE: End(False, False),
    BROKEN: End(False, False),
}
"스펙(rule-engine 07)의 폴의 끝마다의 표와 같다. 시간 초과는 요청의 실패다."
BEFORE, AFTER, BACK = "기한의 앞", "기한의 뒤", "되살아난 뒤"
WHENS = (BEFORE, AFTER, BACK)
BOOTS = {"읽은 뒤": False, "다시 띄운 뒤": True}
SIDES = ("buy", "sell")
CELLS = [
    f"{boot} / {side} / {end}"
    for boot in BOOTS
    for side in SIDES
    for end in ENDS
    if (boot, end) != ("다시 띄운 뒤", APART)
]
"다시 띄우면 보류를 잊어 따로 묻는 날이 없다."
ACTS = (
    "지정가 매도",
    "시장가 매도",
    "취소",
    "정정",
    "봇의 정지",
    "계좌의 정지",
    "전체",
)
ACT_CELLS = [
    f"{end} / {act}" for end, how in ENDS.items() if not how.gate for act in ACTS
]


def _errors() -> dict[str, Exception]:
    nameless = IncompleteListError("nameless", query=NAMELESS_FILLS, received=[])
    nameless.nameless = frozenset({SYMBOL})
    return {
        CUT: IncompleteListError("cut", query="q", received=[]),
        NAMELESS: nameless,
        REQUEST: APIError("down"),
        LATE: TimeoutError("late"),
        BROKEN: json.JSONDecodeError("broken", "", 0),
    }


@contextmanager
def ending(desk: Desk, end: str) -> Iterator[None]:
    """그동안의 폴이 그 꼴로 끝나게 한다."""
    down = AsyncMock(side_effect=RuntimeError("down"))
    broker = desk.broker
    if end in (WHOLE, IDLE):
        yield
    elif end == APPLYING:
        with patch.object(desk.applier, "apply_cumulative", down):
            yield
    elif end == EXPIRY:
        with patch.object(desk.tracker, "expire_stale", down):
            yield
    elif end == BACKFILL:
        with (
            patch.object(broker, "is_paper", True),
            patch.object(broker, "get_positions", down),
        ):
            yield
    elif end == APART:
        ask, failed = broker.get_order_history, []

        async def one_day(*, from_date: str, to_date: str) -> Any:
            if from_date == to_date:
                failed.append(from_date)
                raise APIError("down")
            return await ask(from_date=from_date, to_date=to_date)

        with patch.object(broker, "get_order_history", one_day):
            yield
        assert len(failed) == 1
    else:
        failing = AsyncMock(side_effect=_errors()[end])
        with patch.object(broker, "get_order_history", failing):
            yield


async def polled(desk: Desk) -> str:
    """폴 하나. 예외로 끝나면 그 이름을 준다."""
    try:
        await desk.poll()
    except Exception as error:
        await within(desk.publisher.catch_up_once())
        return type(error).__name__
    return ""


async def _arranged(desk: Desk, hands: Hands, side: str, end: str) -> None:
    """주문 둘을 낸 뒤 한 번 읽고, 그 뒤에 4주가 체결됐다."""
    exchange: Any = desk.exchange
    if side == "sell":
        await desk.give(signal("limit", quantity=LOT))
        exchange.fill(LOT)
        await desk.poll()
    await within(desk.treasury._do_sync(desk.broker, desk.positions))
    before = (clock.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    await desk.treasury.save_daily_snapshot(before)
    await desk.db.execute("UPDATE treasury_daily_snapshots SET total_asset = 10000000")
    if end == IDLE:
        await desk.poll()
        return
    await desk.give(signal("limit", side=side, quantity=LOT))
    number, price = list(exchange.orders)[-1], 995.0 if side == "buy" else 900.0
    await desk.give(replace(signal("limit", quantity=5.0), symbol=WAITING))
    if end == APART:
        exchange.shapes[number] = SHAPES["체결 수량을 모름"]
        exchange.fill(FILLED, price, odno=number)
        await desk.poll()
        exchange.close()
        hands.clock.advance(DAY)
    await desk.poll()
    if end != APART:
        exchange.fill(FILLED, price, odno=number)


async def _look(desk: Desk) -> str:
    engine: Any = desk.engine
    engine._allow_unrecovered_buy_overlap_default = True
    await within(desk.treasury._do_sync(desk.broker, desk.positions))
    letters = ""
    for order, rule, limit in ASKED:
        use(desk, rule, limit)
        letters += letter(await judged(desk, order))
    desk.engine.clear_rules()
    return letters


async def shown(folder: Path, cell: str, hand: Any = None) -> list[str]:
    """칸 하나: 읽은 폴의 뒤 그 꼴로 끝나는 폴을 두 번, 온전한 폴을 한 번 돌며 본다."""
    boot, side, end = cell.split(" / ")
    async with opened(folder / f"{abs(hash(cell))}.db", hand) as (desk, hands):
        await _arranged(desk, hands, side, end)
        if BOOTS[boot]:
            desk = await hands.reboot(start=True)
            desk.treasury._sync_interval_seconds = 10**9
        seen = []
        for wait in (60.0, LIMIT + 1.0 - 60.0):
            hands.clock.advance(wait)
            with ending(desk, end):
                assert (await polled(desk) == "") is ENDS[end].gate, cell
            seen.append(await _look(desk))
        hands.clock.advance(60.0)
        assert await polled(desk) == "", cell
        seen.append(await _look(desk))
    return seen


def shut(boot: str, end: str, when: str) -> bool:
    """읽은 폴이 없거나 그 기한이 지나 관문이 닫혔는지."""
    if ENDS[end].gate or when == BACK:
        return False
    return BOOTS[boot] or when == AFTER


def verdicts(cell: str, was: list[str]) -> list[str]:
    """고치기 전의 답에서, 닫힌 관문의 범위에 드는 매수만 거부로 바꾼 답."""
    boot, _, end = cell.split(" / ")
    return [
        "".join(
            UNSETTLED
            if shut(boot, end, when)
            and asked.rule != NONE
            and asked.order != SELL
            and had in (PASSED, RULED)
            else had
            for asked, had in zip(ASKED, letters, strict=True)
        )
        for when, letters in zip(WHENS, was, strict=True)
    ]


async def acted(folder: Path, cell: str, hands: Hands) -> list[str]:
    """규칙을 켠 채 기한을 넘긴 뒤에 손을 댄 동안 증권사로 나간 요청의 차례."""
    end, act = cell.split(" / ")
    async with fresh(folder / f"{abs(hash(cell))}.db", hands) as at:
        desk = at.desk
        await desk.hold()
        await at.submit()
        await desk.give(replace(signal("limit", quantity=5.0), symbol=WAITING))
        await desk.poll()
        at.exchange.fill(FILLED, 995.0, odno=list(at.exchange.orders)[-2])
        hands.clock.advance(LIMIT + 1.0)
        with ending(desk, end):
            assert await polled(desk) != ""
        desk.engine.add_account_rule(DailyLossLimitRule("r", {}))
        at.exchange.sent.clear()
        await _act(at, act)
        return [
            f"{name} {body.get('PDNO') or body['ORGN_ODNO']} {body['ORD_QTY']}"
            for name, body in at.exchange.sent
        ]


async def _act(at: Revised, act: str) -> None:
    desk = at.desk
    if act.endswith("매도"):
        kind = "limit" if act.startswith("지정가") else "market"
        await desk.give(signal(kind, side="sell", quantity=1.0))
    elif act == "취소":
        await at.cancel()
    elif act == "정정":
        await at.modify()
    elif act == "봇의 정지":
        await desk.stop()
    elif act == "계좌의 정지":
        await desk.suspend()
    else:
        await _halt(at)


PAST, READ_BACK = "창을 지난 동안", "읽은 뒤"
LAPSED_ENDS = (REQUEST, CUT, BROKEN)
LAPSED = [
    f"못 읽은 채 창을 지난 주문 / {side} / {end}"
    for side in SIDES
    for end in LAPSED_ENDS
]
LAPSED_ACTS = [f"못 읽은 채 창을 지난 주문 / {act}" for act in ACTS]
"체결되고 취소된 주문이 있고, 이력의 고장이 자정을 두 번 넘었다. 다른 열린 주문은 없다."


async def _lapse(desk: Desk, hands: Hands, end: str) -> None:
    """두 시간마다 돌던 폴이 그 꼴로 끝나며 창을 지난다."""
    with ending(desk, end):
        for _ in range(21):
            hands.clock.advance(2 * 60 * 60.0)
            await polled(desk)


async def lapsed(folder: Path, cell: str) -> list[str]:
    """창을 지난 동안과 읽은 뒤에 넣은 모든 물음의 답."""
    _, side, end = cell.split(" / ")
    async with opened(folder / f"{LAPSED.index(cell)}-lapsed.db") as (desk, hands):
        await _arranged(desk, hands, side, end)
        for order in await desk.open_orders():
            desk.script.cancels = [order.order_id]
            await desk.step()
        await _lapse(desk, hands, end)
        before = (clock.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
        await desk.treasury.save_daily_snapshot(before)
        await desk.db.execute(
            "UPDATE treasury_daily_snapshots SET total_asset = 10000000"
        )
        with ending(desk, end):
            await polled(desk)
        seen = [await _look(desk)]
        hands.clock.advance(61.0)
        assert await polled(desk) == "", cell
        return [*seen, await _look(desk)]


async def lapsed_act(folder: Path, cell: str) -> list[str]:
    """창을 지난 주문이 있는 동안 새 주문에 손을 대 증권사로 나간 요청의 차례."""
    act = cell.split(" / ")[1]
    hands = Hands(folder / f"{LAPSED_ACTS.index(cell)}-act.db")
    with clock.use_clock(hands.clock):
        async with fresh(hands.path, hands) as at:
            desk = at.desk
            await desk.hold()
            await at.submit()
            await desk.poll()
            at.exchange.fill(FILLED, 995.0)
            await at.cancel()
            await _lapse(desk, hands, REQUEST)
            await at.submit()
            desk.engine.add_account_rule(DailyLossLimitRule("r", {}))
            at.exchange.sent.clear()
            await _act(at, act)
            return [
                f"{name} {body.get('PDNO') or body['ORGN_ODNO']} {body['ORD_QTY']}"
                for name, body in at.exchange.sent
            ]


TABLE = Path(__file__).parents[1] / "fixtures" / "read_deadline_before.json"


def before() -> dict[str, Any]:
    return dict(json.loads(TABLE.read_text(encoding="utf-8")))


async def _write(path: Path) -> None:
    logging.disable(logging.CRITICAL)
    lines = []
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        hands = Hands(folder / "clock.db")
        for cell in CELLS:
            lines.append((cell, await shown(folder, cell)))
        with clock.use_clock(hands.clock):
            for cell in ACT_CELLS:
                lines.append((cell, await acted(folder, cell, hands)))
        for cell in LAPSED:
            lines.append((cell, await lapsed(folder, cell)))
        for cell in LAPSED_ACTS:
            lines.append((cell, await lapsed_act(folder, cell)))
    text = ",\n".join(
        f"{json.dumps(cell, ensure_ascii=False)}: {json.dumps(found)}"
        for cell, found in lines
    )
    path.write_text("{\n" + text + "\n}\n")


if __name__ == "__main__":
    asyncio.run(_write(Path(sys.argv[1])))
