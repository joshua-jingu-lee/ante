"""이력의 주소만 고장 난 계좌에서 차단기와 주문이 어떻게 되는지의 표 (#3903).

칸은 주문의 상태(고장 앞의 폴의 내력까지), 함께 묻는 주문, 고장 난 날의 곱이다. 모든
차례를 담은 것은 아니다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.

``fixtures/excuse_table_before.json`` 을 다시 뜨려면 고치기 전의 커밋을 빈 폴더에 풀고,
이 파일과 이 파일이 읽는 ``tests/unit`` 의 틀을 그 위에 덮은 뒤 그 폴더에서
``PYTHONPATH=src:. python -m tests.unit._excuse_table <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any

from ante.broker.exceptions import IncompleteListError
from ante.core import clock
from tests.unit._revised_rig import Revised, revised
from tests.unit._stop_limit_rig import Hands, _Answer, signal, within
from tests.unit._unfit_rig import DAY, PRICE, place, polled
from tests.unit.test_kis_order_outcome_unknown import _status

TODAY, PAST = "오늘", "지난 날"
POLLS = 5
Later = Callable[[], None]
Arrange = Callable[[Revised, Hands, Later], Awaitable[None]]


async def _open(at: Revised, _: Hands, later: Later) -> None:
    later()


async def _held(at: Revised, _: Hands, later: Later) -> None:
    at.exchange.fill(4.0, PRICE)
    _row(at)["tot_ccld_qty"] = ""
    await at.poll()
    later()


async def _freed(at: Revised, hands: Hands, later: Later) -> None:
    await _held(at, hands, later)
    _row(at)["tot_ccld_qty"] = "4"
    await polled(at)


async def _cancelled(at: Revised, _: Hands, later: Later) -> None:
    await at.cancel()
    later()


async def _expired(at: Revised, hands: Hands, later: Later) -> None:
    hands.clock.advance(DAY)
    await polled(at)
    assert (await at.record()).status == "expired"
    later()


async def _unseen(at: Revised, hands: Hands, later: Later) -> None:
    """지난 날이면 다시 띄운 때가 감시의 창 밖이다. 오늘이면 감시 대상이다."""
    await at.cancel()
    later()
    if later is not _same_day:
        hands.clock.advance(0.9 * DAY)
    at.desk = await hands.reboot(start=True)


async def _nameless(at: Revised, _: Hands, later: Later) -> None:
    at.exchange.fill(4.0, PRICE)
    _row(at)["odno"] = ""
    later()
    await polled(at)


async def _filled(at: Revised, _: Hands, later: Later) -> None:
    at.exchange.fill(10.0, PRICE)
    await at.poll()
    later()


async def _late_buy(at: Revised, _: Hands, later: Later) -> None:
    """고장 난 뒤에 온 체결이라 아무도 보지 못한다."""
    later()
    at.exchange.fill(5.0, 900.0)


async def _late_sell(at: Revised, _: Hands, later: Later) -> None:
    await at.desk.give(signal("limit", side="sell", quantity=5.0))
    later()
    at.exchange.fill(5.0, 900.0)


async def _cut_poll(at: Revised) -> None:
    """받은 행은 그대로인데 끝까지 오지 않은 목록의 폴 하나."""
    broker = at.desk.broker
    real = broker.get_order_history

    async def half(**asked: Any) -> Any:
        try:
            rows = await real(**asked)
        except IncompleteListError as exc:
            rows = exc.received
        raise IncompleteListError("cut", query="inquire-daily-ccld", received=rows)

    broker.get_order_history = half
    try:
        await polled(at)
    finally:
        broker.get_order_history = real


async def _reboot(at: Revised, hands: Hands) -> None:
    at.desk = await hands.reboot(start=True)


def then(first: Arrange, *steps: Callable[[Revised, Hands], Awaitable[Any]]) -> Arrange:
    """상태 하나의 뒤에 폴의 내력을 잇는다."""

    async def arranged(at: Revised, hands: Hands, later: Later) -> None:
        await first(at, hands, later)
        for step in steps:
            await step(at, hands)

    return arranged


async def _poll(at: Revised, _: Hands) -> None:
    await polled(at)


async def _cut(at: Revised, _: Hands) -> None:
    await _cut_poll(at)


async def _parse_error(at: Revised, _: Hands) -> None:
    row = _row(at)
    kept, row["tot_ccld_qty"] = row["tot_ccld_qty"], "네"
    await polled(at)
    row["tot_ccld_qty"] = kept


def two_days(first: Arrange) -> Arrange:
    """그 상태로 하루가 더 지나 읽은 폴."""

    async def arranged(at: Revised, hands: Hands, later: Later) -> None:
        await first(at, hands, later)
        later()
        await polled(at)

    return arranged


async def _modified(at: Revised, _: Hands, later: Later) -> None:
    await at.modify()
    later()


async def _app_modified(at: Revised, _: Hands, later: Later) -> None:
    number = at.exchange.revise(list(at.exchange.orders)[-1])
    at.exchange.fill(2.0, PRICE, odno=number)
    await at.poll()
    later()


async def _app_modified_held(at: Revised, _: Hands, later: Later) -> None:
    number = at.exchange.revise(list(at.exchange.orders)[-1])
    at.exchange.fill(2.0, PRICE, odno=number)
    at.exchange.orders[number].row["tot_ccld_qty"] = ""
    await at.poll()
    later()


async def _partly_held(at: Revised, hands: Hands, later: Later) -> None:
    at.exchange.fill(2.0, PRICE)
    await at.poll()
    await _held(at, hands, later)


async def _held_cancelled(at: Revised, hands: Hands, later: Later) -> None:
    await _held(at, hands, _same_day)
    await at.cancel()
    later()


async def _named_again(at: Revised, hands: Hands, later: Later) -> None:
    number = _row(at)["odno"]
    await _nameless(at, hands, later)
    _row(at)["odno"] = number
    await polled(at)


async def _of_a_deleted_bot(at: Revised, hands: Hands, later: Later) -> None:
    """예산을 환수한 봇의 주문이라 보류를 걸지 않는다."""
    desk = at.desk
    await desk.db.execute(
        "UPDATE order_tracker SET bot_id = 'gone' WHERE order_id = ?", (at.order_id,)
    )
    await desk.tracker._warm_open_cache()

    async def refunded(bot_id: str) -> bool:
        return bot_id == "gone"

    setattr(desk.tracker, "_refunded", refunded)
    await _held(at, hands, later)


def over_midnight(first: Arrange) -> Arrange:
    """그 상태를 읽는 폴의 요청이 도는 사이에 날이 바뀐다."""

    async def arranged(at: Revised, hands: Hands, later: Later) -> None:
        broker = at.desk.broker
        real = broker.get_order_history

        async def crossing(**asked: Any) -> Any:
            broker.get_order_history = real
            try:
                return await real(**asked)
            finally:
                later()

        broker.get_order_history = crossing
        await first(at, hands, _same_day)

    return arranged


STATES: dict[str, Arrange] = {
    "열림": _open,
    "열림, 못 본 매수의 체결": _late_buy,
    "열림, 못 본 매도의 체결": _late_sell,
    "보류가 걸림": _held,
    "보류가 막 풀림": _freed,
    "취소로 끝남": _cancelled,
    "만료로 끝남": _expired,
    "기동 뒤 못 본 날": _unseen,
    "번호 없는 체결의 날": _nameless,
    "다 체결됨": _filled,
    "보류, 끊긴 폴 뒤": then(_held, _cut),
    "보류, 다시 띄운 뒤": then(_held, _reboot, _poll),
    "보류, 이틀째": two_days(_held),
    "보류된 채 취소됨": _held_cancelled,
    "부분 체결 뒤 보류": _partly_held,
    "번호 없음, 두 번 읽음": then(_nameless, _poll),
    "번호 없음, 끊긴 폴 뒤": then(_nameless, _cut),
    "번호 없음, 두 번 읽고 끊긴 뒤": then(_nameless, _poll, _cut),
    "번호 없음, 해석 오류 뒤": then(_nameless, _parse_error),
    "번호 없음, 이틀째": two_days(_nameless),
    "번호 없음, 이틀째 끊긴 뒤": then(two_days(_nameless), _cut),
    "번호 없음, 이틀째 다시 띄운 뒤": then(two_days(_nameless), _reboot, _poll),
    "번호 없음, 이틀째 다시 띄우고 끊긴 뒤": then(two_days(_nameless), _reboot, _cut),
    "번호 없음이 풀림": _named_again,
    "정정": _modified,
    "앱 정정": _app_modified,
    "앱 정정, 보류": _app_modified_held,
    "지운 봇의 주문": _of_a_deleted_bot,
    "보류, 자정을 지나는 폴": over_midnight(_held),
    "번호 없음, 자정을 지나는 폴": over_midnight(_nameless),
}
ALONE = "혼자"
WITH_HELD, WITH_OPEN = "보류된 것과", "그 날의 보통의 주문과"
WITH_TODAY, WITH_CANCEL = "오늘 낸 주문과", "오늘 취소된 주문과"
MIXES = (ALONE, WITH_HELD, WITH_OPEN, WITH_TODAY, WITH_CANCEL)
CELLS = [" / ".join(cell) for cell in product(STATES, MIXES, (TODAY, PAST))]
ROWS: dict[int, dict[str, Any]] = {}


def _same_day() -> None:
    """고장 난 날이 그대로다."""


def _row(at: Revised) -> dict[str, Any]:
    return ROWS[id(at)]


def breaks(at: Revised) -> None:
    """이력의 주소만 500으로 답하게 한다."""
    exchange = at.exchange
    get = exchange.get

    def broken(url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        if url.endswith("inquire-daily-ccld"):
            return _Answer(exchange, _status(500, '{"rt_cd": "1"}'))
        return get(url, headers, params)

    exchange.get = broken  # type: ignore[method-assign]


async def broken_down(
    at: Revised,
    hands: Hands,
    cell: str,
    ready: Callable[[Revised], Awaitable[None]] | None = None,
) -> list[int]:
    """그 칸을 차리고 이력을 고장 낸 폴의 차단기의 셈. ``ready`` 는 고장 앞에 돈다."""
    state, mix, day = cell.split(" / ")
    await at.desk.hold()
    if mix == WITH_HELD:
        other = await place(at, "limit", symbol="000100")
        other.update(tot_ccld_qty="", tot_ccld_amt="3980")
    elif mix == WITH_OPEN:
        await place(at, "limit", symbol="000100")
    ROWS[id(at)] = await place(at, "limit", symbol="000660")
    await polled(at)
    later = (lambda: hands.clock.advance(DAY)) if day == PAST else _same_day
    await STATES[state](at, hands, later)
    if mix in (WITH_TODAY, WITH_CANCEL):
        await place(at, "limit", symbol="000270")
        if mix == WITH_CANCEL:
            await at.cancel()
    del ROWS[id(at)]
    if ready is not None:
        await ready(at)
    breaks(at)
    at.desk.forget()
    breaker = at.desk.broker.circuit_breaker
    breaker.record_success()
    counts = []
    for turn in range(POLLS):
        hands.clock.advance(60.0 if turn else 0.0)
        await polled(at)
        counts.append(breaker.failure_count)
    return counts


async def fared(
    at: Revised, hands: Hands, cell: str
) -> tuple[dict[str, Any], set[str]]:
    """그 칸을 차리고 이력을 고장 낸 뒤의 차단기와 주문, 그동안의 알림의 제목."""
    counts = await broken_down(at, hands, cell)
    titles = set(at.desk.titles())
    sent = {}
    for side in ("sell", "buy"):
        placed = len(at.exchange.placed)
        made = signal("market", side=side)
        await at.desk.give(replace(made, symbol="000200") if side == "buy" else made)
        sent[side] = len(at.exchange.placed) - placed
    return {"counts": counts, **sent}, titles


@asynccontextmanager
async def fresh_hands(path: Path, hands: Hands) -> AsyncIterator[tuple[Revised, Hands]]:
    """칸 하나의 새 DB와 증권사. 다시 띄우는 칸이 있어 그 틀도 준다."""
    own = Hands(path)
    own.clock = hands.clock
    try:
        yield await revised(own), own
    finally:
        for desk in reversed(own.opened):
            if desk.db._writer is not None:
                await within(desk.shut())


async def table(folder: Path, hands: Hands) -> dict[str, tuple[Any, set[str]]]:
    """모든 칸의 결과와 알림의 제목."""
    found = {}
    for i, cell in enumerate(CELLS):
        async with fresh_hands(folder / f"{i}.db", hands) as (at, own):
            found[cell] = await fared(at, own, cell)
    return found


async def _write(path: Path) -> None:
    with tempfile.TemporaryDirectory() as folder:
        hands = Hands(Path(folder) / "clock.db")
        with clock.use_clock(hands.clock):
            found = await table(Path(folder), hands)
    lines = [
        f"{json.dumps(cell, ensure_ascii=False)}: {json.dumps(result)}"
        for cell, (result, _) in found.items()
    ]
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n")


if __name__ == "__main__":
    asyncio.run(_write(Path(sys.argv[1])))
