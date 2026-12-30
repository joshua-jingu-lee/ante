"""빠진 체결이 있어도 관문이 막지 않는 때 (#4000, 스펙 rule-engine 07의 한계의 표).

칸마다 장부에 적힌 것이 사실보다 적고, 매수는 통과하고, 표가 적은 알림이 난다. 표의
나머지 줄은 ``test_missing_fill_gate.py`` 와 ``test_held_fill_rules.py`` 에 있다.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from ante.rule.global_rules import DailyLossLimitRule
from tests.unit._fill_verdicts import SYMBOL_APART, judged
from tests.unit._revised_rig import Applied, Revised, lost, revised
from tests.unit._stop_limit_rig import Hands, hands
from tests.unit._unfinished_rig import NOTICE, bind
from tests.unit._unfit_rig import DAY, PRICE, place, polled

__all__ = ["hands"]

OVERLAP = "정정한 주문의 체결이 겹쳐 보임 — 직접 확인 필요"
UNKNOWN = "정정한 주문의 번호를 모름 — 직접 확인 필요"
STRANGER = "스톱지정가와 맞아떨어지는 모르는 체결 — 직접 확인 필요"


async def _overlapping(at: Revised, _: Hands) -> None:
    """앱에서 두 번 정정했고 사이마다 체결됐으며, 가운데 번호의 행이 늦게 온다."""
    exchange = at.exchange
    first = await at.submit()
    exchange.fill(3.0, odno=first)
    await at.poll()
    second = exchange.revise(first)
    assert second is not None
    exchange.fill(3.0, PRICE, odno=second)
    third = exchange.revise(second)
    assert third is not None
    exchange.orders[third].row["orgn_odno"] = first
    exchange.fill(4.0, PRICE, odno=third)
    late = exchange.orders.pop(second)
    await at.poll()
    exchange.orders[second] = late


async def _never_numbered(at: Revised, _: Hands) -> None:
    """정정의 답도 살아 있는 주문의 답도 잃었고 이력의 원주문번호도 비었다."""
    await at.submit()
    at.exchange.revisions = [Applied(lost)]
    at.exchange.asks = [lost] * 50
    await at.modify()
    number = list(at.exchange.orders)[-1]
    at.exchange.orders[number].row["orgn_odno"] = ""
    at.exchange.fill(4.0, PRICE, odno=number)


def _revised_in_the_app(kind: str) -> Callable[[Revised, Hands], Awaitable[None]]:
    async def arranged(at: Revised, _: Hands) -> None:
        row = await place(at, kind)
        await at.poll()
        number = at.exchange.revise(row["odno"])
        assert number is not None
        at.exchange.fill(4.0, PRICE, odno=number)

    return arranged


async def _asked_no_more(at: Revised, hands: Hands) -> None:
    """번호 없는 체결을 알린 뒤 그 주문이 취소되고 감시의 창을 지났다."""
    row = await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    row["odno"] = ""
    for _ in range(3):
        assert await polled(at) == "IncompleteListError"
    await at.cancel()
    hands.clock.advance(DAY)
    await polled(at)
    hands.clock.advance(2 * DAY)


LIMITS: dict[str, tuple[Any, str]] = {
    "겹친 것인지 모르는 정정": (_overlapping, OVERLAP),
    "번호를 끝내 모르는 정정": (_never_numbered, UNKNOWN),
    "앱에서 정정한 스톱지정가": (_revised_in_the_app("stop_limit"), STRANGER),
    "앱에서 정정한 시장가": (_revised_in_the_app("market"), ""),
    "더 묻지 않는 날의 번호 없는 체결": (_asked_no_more, NOTICE),
}


async def _short(at: Revised) -> float:
    """사실에서 장부에 적힌 것을 뺀 수량. 번호와 상관없이 이 봇의 주문 하나뿐이다."""
    filled = sum(float(o.row["tot_ccld_qty"]) for o in at.exchange.orders.values())
    return filled - await at.traded()


@pytest.mark.parametrize("limit", LIMITS)
async def test_limit_a_known_shortage_that_stops_nothing(
    hands: Hands, limit: str
) -> None:
    arrange, title = LIMITS[limit]
    at = await revised(hands)
    bind(at.desk)
    await arrange(at, hands)
    for _ in range(4):
        await polled(at)
    assert await _short(at) > 0
    at.desk.engine.add_account_rule(DailyLossLimitRule("r", {}))
    assert await judged(at.desk, SYMBOL_APART) == ""
    told = [told for told in at.desk.titles() if "직접 확인" in told]
    assert title in told if title else told == []


@pytest.mark.parametrize("days", [1.0, 3.0])
async def test_limit_an_order_that_ended_long_before_the_boot_is_not_asked(
    hands: Hands, days: float
) -> None:
    """체결된 채 취소되고 폴의 앞에 꺼졌다. 창 안이면 막고 다시 읽어 반영하지만, 창을
    지나면 묻지도 막지도 알리지도 않는다."""
    at = await revised(hands)
    await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    await at.cancel()
    hands.clock.advance(days * DAY)
    at.desk = await hands.reboot(start=True)
    at.desk.engine.add_account_rule(DailyLossLimitRule("r", {}))
    inside = days < 2
    before = await judged(at.desk, SYMBOL_APART)
    assert before == ("fills_unsettled: unseen_day" if inside else "")
    await at.poll()
    assert await _short(at) == (0.0 if inside else 4.0)
    assert await judged(at.desk, SYMBOL_APART) == ""
    assert at.desk.titles() == (["체결 완료 (매수)"] if inside else [])
