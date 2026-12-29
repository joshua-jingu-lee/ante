"""이력의 주소만 고장 난 계좌에서 차단기와 주문이 어떻게 되는지의 표 (#3903).

칸은 주문의 상태, 함께 묻는 주문, 고장 난 날의 곱이다. 고치기 전의 소스에서도 돌아
``fixtures/excuse_table_before.json`` 을 뜬다(그래서 새 이름을 쓰지 않는다).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from itertools import product
from typing import Any

from tests.unit._revised_rig import Revised
from tests.unit._stop_limit_rig import Hands, _Answer, signal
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


async def fared(
    at: Revised, hands: Hands, cell: str
) -> tuple[dict[str, Any], set[str]]:
    """그 칸을 차리고 이력을 고장 낸 뒤의 차단기와 주문, 그동안의 알림의 제목."""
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
    breaks(at)
    at.desk.forget()
    breaker = at.desk.broker.circuit_breaker
    breaker.record_success()
    counts = []
    for turn in range(POLLS):
        hands.clock.advance(60.0 if turn else 0.0)
        await polled(at)
        counts.append(breaker.failure_count)
    titles = set(at.desk.titles())
    sent = {}
    for side in ("sell", "buy"):
        placed = len(at.exchange.placed)
        made = signal("market", side=side)
        await at.desk.give(replace(made, symbol="000200") if side == "buy" else made)
        sent[side] = len(at.exchange.placed) - placed
    return {"counts": counts, **sent}, titles
