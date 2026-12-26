"""스톱지정가가 증권사로만 나감을 잠근다 (#3867).

- **제출**: 어댑터에 내는 도우미 ``_place`` 를 부르는 자리는 둘이고, 그 하나인
  ``submit_order`` 를 꺼내는 자리는 없다. 승인 이벤트는 자금만 만든다.
- **조립**: 실제 조립에서 스톱지정가의 승인은 증권사에 한 번 나가고, 주문 요청을 새로
  만들지 않는다.

스탑을 시스템에 등록하거나 발동시키는 길이 없음은 ``test_no_stop_emulation.py`` 가 본다.
"""

from __future__ import annotations

import ast

from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderRequestEvent,
    OrderSubmittedEvent,
)
from tests.unit.contracts.test_order_type_definitions import (
    _nodes,
    _Site,
    _Sources,
    _sources,
    builders,
    direct_submits,
)
from tests.unit.test_main_wiring import (
    AssembleFn,
    _capture,
    _fund,
    _kis_account,
    _own_bot,
    assemble,
)

__all__ = ["assemble"]

GATEWAY = "gateway/gateway.py"


def place_sites(sources: _Sources) -> list[_Site]:
    return sorted(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Attribute) and node.attr == "_place"
    )


def test_the_submits_and_the_approvals_stay_where_they_are() -> None:
    sources = _sources()
    assert place_sites(sources) == [
        (GATEWAY, "APIGateway._on_order_approved"),
        (GATEWAY, "APIGateway.submit_order"),
    ]
    assert direct_submits(sources) == set()
    assert {site for site in builders(sources, "OrderApprovedEvent")} == {
        ("treasury/treasury.py", "Treasury._approve")
    }


async def test_an_approved_stop_limit_goes_to_the_broker_once(
    assemble: AssembleFn,
) -> None:
    """조립된 서버에서 증권사에 한 번 나가고 새 주문 요청이 없다."""
    asm = await assemble([_kis_account("live-a", is_paper=False)])
    s = asm.s
    await _own_bot(asm, "live-a")
    await _fund(s, "live-a", "bot-1")
    cap = _capture(s, OrderSubmittedEvent, OrderRequestEvent)
    await s.eventbus.publish(
        OrderApprovedEvent(
            account_id="live-a",
            order_id="ord-1",
            bot_id="bot-1",
            strategy_id="strategy-1",
            symbol="005930",
            side="sell",
            quantity=1.0,
            order_type="stop_limit",
            price=94.0,
            stop_price=95.0,
        )
    )

    [submitted] = cap.of(OrderSubmittedEvent)
    assert (submitted.order_type, submitted.stop_price) == ("stop_limit", 95.0)
    [placed] = [p for b in asm.brokers["live-a"].built for p in b.placed]
    assert (placed["price"], placed["stop_price"]) == (94.0, 95.0)
    assert cap.of(OrderRequestEvent) == []


# ── 대조군 ──

_LIVE = "bot/providers/live.py"


def _with(body: str) -> dict[str, str]:
    return {
        **_sources(),
        _LIVE: _sources()[_LIVE] + f"\n\nasync def _sneak(x):\n{body}",
    }


def test_control_a_third_submit_is_found() -> None:
    changed = _with("    await x._place(1)\n")
    assert (_LIVE, "_sneak") in place_sites(changed)
