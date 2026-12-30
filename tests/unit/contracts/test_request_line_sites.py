"""주문의 자리에 서는 요청과 줄을 쓰는 한도의 목록을 소스에서 잠근다 (#4010, 스펙 07).

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 달라지는지 본다.
"""

from __future__ import annotations

import ast
from collections import Counter

from ante.broker import kis
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

GATEWAY, KIS, MAIN = "gateway/gateway.py", "broker/kis.py", "main.py"
LIMITER = "gateway/rate_limiter.py"
MARKED = {
    (GATEWAY, "APIGateway._prepare_submit"): "order_place()",
    (GATEWAY, "APIGateway.cancel_order"): "order_place()",
    (GATEWAY, "APIGateway._on_order_modify"): "order_place()",
    (KIS, "KISBaseAdapter._request_with_cont"): "order_place(tr_id in _ORDER_TR_IDS)",
    (KIS, "KISDomesticAdapter.living_orders"): "order_place()",
    (MAIN, "_order_price_resolver.resolve"): "order_place()",
}
"""표지를 세우는 자리 전부. 앞의 넷은 새 주문과 취소와 정정이고, 뒤의 둘이 주문이 답을
기다리는 조회다. 이 밖의 요청은 조회의 자리에 선다."""
ORDERS = {
    *("VTTC0012U", "TTTC0012U", "VTTC0011U", "TTTC0011U"),
    *("VTTC0013U", "TTTC0013U"),
}
"국내의 새 주문과 취소와 정정의 거래 코드."


def _calls(sources: _Sources, name: str) -> dict[_Site, list[str]]:
    """그 이름의 함수나 메서드를 부르는 자리와 부르는 글."""
    found: dict[_Site, list[str]] = {}
    for site, node in _nodes(sources):
        if isinstance(node, ast.Call):
            if ast.unparse(node.func).rsplit(".", 1)[-1] == name:
                found.setdefault(site, []).append(ast.unparse(node))
    return found


def marks(sources: _Sources) -> dict[_Site, list[str]]:
    return _calls(sources, "order_place")


def posts(sources: _Sources) -> Counter[_Site]:
    """증권사에 ``POST`` 를 내는 자리. 토큰의 발급은 빼고, 모두 주문이다."""
    return Counter(
        site
        for name in ("_request", "_request_with_cont", "_request_paginated")
        for site, calls in _calls(sources, name).items()
        for call in calls
        if "'POST'" in call
    )


def test_only_the_listed_requests_stand_in_the_place_of_an_order() -> None:
    assert marks(_sources()) == {site: [call] for site, call in MARKED.items()}


def test_the_broker_orders_are_exactly_the_marked_codes() -> None:
    assert ORDERS == kis._ORDER_TR_IDS
    assert posts(_sources()) == {
        (KIS, "KISDomesticAdapter.place_order"): 1,
        (KIS, "KISDomesticAdapter.cancel_order"): 1,
        (KIS, "KISDomesticAdapter._cancel_once"): 1,
        (KIS, "KISDomesticAdapter._cancel_stop_limit"): 2,
        (KIS, "KISDomesticAdapter.modify_order"): 1,
    }


def test_both_limits_use_the_one_line() -> None:
    """차례를 정하는 클래스는 하나이고 그 앞에 다른 기다림의 잠금이 없다."""
    assert set(_calls(_sources(), "RequestLine")) == {
        (LIMITER, "RateLimiter.__init__"),
        (KIS, "KISBaseAdapter.__init__"),
    }
    assert set(_calls(_sources(), "take")) == {
        (LIMITER, "RateLimiter.acquire"),
        (KIS, "KISBaseAdapter._rate_limit_wait"),
    }
    assert "asyncio.Lock" not in ast.unparse(ast.parse(_sources()[LIMITER]))


def test_the_marked_quote_goes_to_the_rules_and_the_treasury_only() -> None:
    """전략이 읽는 시세와 가상 계좌의 시세는 표지가 없는 부름이다."""
    assert _calls(_sources(), "_order_price_resolver") == {
        (MAIN, "_init_gateway"): ["_order_price_resolver(gateway, account.account_id)"]
        * 2
    }
    setters = [
        call
        for name in ("set_order_reserve_price_resolver", "set_market_price_resolver")
        for call in _calls({MAIN: _sources()[MAIN]}, name)[(MAIN, "_init_gateway")]
    ]
    assert len(setters) == 2
    assert all("_order_price_resolver(" in call for call in setters)


def test_control_a_new_mark_or_a_lost_mark_is_found() -> None:
    price = "        price = await broker.get_current_price(symbol)\n"
    marked = "        with order_place():\n    " + price
    assert (GATEWAY, "APIGateway.get_current_price") in marks(
        _changed(GATEWAY, price, marked)
    )
    lost = _changed(KIS, "order_place(tr_id in _ORDER_TR_IDS)", "order_place(False)")
    assert marks(lost) != {site: [call] for site, call in MARKED.items()}
