"""주문의 자리에 서는 요청과 줄을 쓰는 한도의 목록을 소스에서 잠근다 (#4010, 스펙 07).

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 달라지는지 본다.
"""

from __future__ import annotations

import ast
from collections import Counter

from ante.broker import kis, kis_overseas
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

GATEWAY, KIS, MAIN = "gateway/gateway.py", "broker/kis.py", "main.py"
OVERSEAS = "broker/kis_overseas.py"
LIMITER = "gateway/rate_limiter.py"
ACQUIRE = "await rate_limiter.acquire()"
MARKED = {
    (GATEWAY, "APIGateway._prepare_submit"): ("order_place()", ACQUIRE),
    (GATEWAY, "APIGateway.cancel_order"): ("order_place()", ACQUIRE),
    (GATEWAY, "APIGateway._on_order_modify"): ("order_place()", ACQUIRE),
    (KIS, "KISBaseAdapter._before_sending"): (
        "order_place(tr_id in _ORDER_TR_IDS)",
        "await self._rate_limit_wait()",
    ),
    (KIS, "KISDomesticAdapter.living_orders"): (
        "order_place()",
        "rows = await self._pending_rows(_StopLimitCall(lambda _: True))",
    ),
    (MAIN, "_order_price_resolver.resolve"): (
        "order_place()",
        "return cast('float', await gateway.get_current_price("
        "symbol, account_id=account_id))",
    ),
    (OVERSEAS, "KISOverseasAdapter._read_held"): (
        "order_place()",
        "found = await self._balance(code, cb_exempt_timeout=True)",
    ),
}
"""표지를 세우는 자리와 그 안에서 하는 일 전부. 안에서 뜬 태스크에 표지가 번지므로 몸도
잠근다. 앞의 넷은 새 주문과 취소와 정정이고, 뒤의 셋이 주문이 답을
기다리는 조회다. 이 밖의 요청은 조회의 자리에 선다."""
ASKED = {
    "APIGateway._prepare_submit": ["prepare_order"],
    "APIGateway._place": ["place_order"],
    "APIGateway.cancel_order": ["cancel_order"],
    "APIGateway._ask_number": ["ask_living_orders"],
    "APIGateway._on_order_modify": ["modify_order"],
    "APIGateway.get_current_price": ["get_current_price"],
    "APIGateway.get_positions": ["get_positions"],
    "APIGateway.get_account_balance": ["get_account_balance"],
}
"""게이트웨이가 부르는 어댑터의 메서드 전부. 앞의 것들이 주문의 길이다. 주문의 길에 더할
때 그 메서드가 조회를 기다리면 ``MARKED`` 와 스펙의 표에 행을 더한다."""
ORDERS = {
    *("VTTC0012U", "TTTC0012U", "VTTC0011U", "TTTC0011U"),
    *("VTTC0013U", "TTTC0013U"),
    *("VTTT1002U", "TTTT1002U", "VTTT1001U", "TTTT1006U"),
    *("VTTT1004U", "TTTT1004U"),
}
"국내의 새 주문과 취소와 정정, 해외의 새 주문과 취소의 거래 코드."


def _calls(sources: _Sources, name: str) -> dict[_Site, list[str]]:
    """그 이름의 함수나 메서드를 부르는 자리와 부르는 글."""
    found: dict[_Site, list[str]] = {}
    for site, node in _nodes(sources):
        if isinstance(node, ast.Call):
            if ast.unparse(node.func).rsplit(".", 1)[-1] == name:
                found.setdefault(site, []).append(ast.unparse(node))
    return found


def marks(sources: _Sources) -> dict[_Site, list[tuple[str, str]]]:
    """표지를 부르는 자리와 부르는 글과 그 ``with`` 의 몸."""
    found: dict[_Site, list[tuple[str, str]]] = {}
    for site, node in _nodes(sources):
        if isinstance(node, ast.With):
            for item in node.items:
                call = ast.unparse(item.context_expr)
                if "order_place(" in call:
                    body = "\n".join(map(ast.unparse, node.body))
                    found.setdefault(site, []).append((call, body))
    assert {s: len(c) for s, c in _calls(sources, "order_place").items()} == {
        site: len(made) for site, made in found.items()
    }, "표지는 with 로만 세운다"
    return found


def asked(sources: _Sources) -> dict[str, list[str]]:
    """게이트웨이의 메서드마다 ``broker`` 에서 꺼내 부르는 이름."""
    found: dict[str, list[str]] = {}
    for (_, owner), node in _nodes({GATEWAY: sources[GATEWAY]}):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if ast.unparse(node.func.value) == "broker":
                found.setdefault(owner, []).append(node.func.attr)
    return found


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
    assert marks(_sources()) == {site: [made] for site, made in MARKED.items()}


def test_the_gateway_asks_the_broker_only_what_is_listed() -> None:
    """주문의 길이 새 메서드를 기다리면 그 조회의 자리를 정하기 전에는 붉다."""
    assert asked(_sources()) == ASKED


def test_only_a_sell_asks_for_the_holdings_it_waits_for() -> None:
    """나눠 쓰는 조회의 표지는 먼저 물은 쪽과 상관없다: 묻는 쪽이 모두 매도다."""
    sources = _sources()
    asking = (OVERSEAS, "KISOverseasAdapter._find_place")
    assert _calls(sources, "_ask_held") == {asking: ["self._ask_held()"] * 2}
    text = sources[OVERSEAS]
    assert "self._ask_held() if side == 'sell' else ([], None)" in ast.unparse(
        ast.parse(text)
    )
    assert set(_calls(sources, "_read_held")) == {
        (OVERSEAS, "KISOverseasAdapter._ask_held")
    }


def test_the_broker_orders_are_exactly_the_marked_codes() -> None:
    assert ORDERS == kis._ORDER_TR_IDS
    abroad = [kis_overseas.BUY, kis_overseas.SELL, kis_overseas.CANCEL]
    assert {i for o in abroad for i in (o.live_tr_id, o.paper_tr_id)} <= ORDERS
    assert posts(_sources()) == {
        (KIS, "KISDomesticAdapter.place_order"): 1,
        (KIS, "KISDomesticAdapter.cancel_order"): 1,
        (KIS, "KISDomesticAdapter._cancel_once"): 1,
        (KIS, "KISDomesticAdapter._cancel_stop_limit"): 2,
        (KIS, "KISDomesticAdapter.modify_order"): 1,
        (OVERSEAS, "KISOverseasAdapter._send_order"): 1,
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
    assert marks(lost) != {site: [made] for site, made in MARKED.items()}


def test_control_a_wider_mark_or_a_new_question_is_found() -> None:
    narrow = (
        f"            {ACQUIRE}\n        broker = await self._get_broker(account_id)\n"
    )
    record = narrow + "        record ="
    wide = _changed(
        GATEWAY, record, record.replace("        broker", "            broker")
    )
    assert marks(wide) != marks(_sources())
    more = record.replace(
        "        record", "        await broker.get_positions()\n        record"
    )
    assert asked(_changed(GATEWAY, record, more)) != ASKED
