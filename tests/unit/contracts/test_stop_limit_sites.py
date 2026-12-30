"""스톱지정가를 증권사로 내고 취소하는 길의 자리를 소스에서 잠근다 (#3856, #3867).

- 조건 가격의 필드를 적는 자리는 요청과 취소의 둘이다.
- 거부의 처리를 켜는 키워드를 요청 함수에 넘기는 자리는 스톱지정가의 셋이다.
- 차단기를 건너뛰는 표시를 켜는 자리는 스톱지정가의 취소 하나이고, 그 취소를 부르는
  자리는 어댑터의 취소 하나다.
- 증권사의 취소를 부르는 자리는 게이트웨이의 하나이고, 이름이 같은 다른 호출은 없다.
- 추적 레코드를 만드는 자리는 셋이고 저마다 모든 칸을 적는다.

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 달라지는지 본다.
"""

from __future__ import annotations

import ast
from collections import Counter
from dataclasses import fields

import pytest

from ante.trade.order_tracker import OrderTrackerRecord
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

KIS, TRACKER = "broker/kis.py", "trade/order_tracker.py"
ORDER_BODY = (KIS, "KISDomesticAdapter._build_order_data")
CANCEL_BODY = (KIS, "KISDomesticAdapter._cancel_stop_limit")
CANCEL = (KIS, "KISDomesticAdapter.cancel_order")
"취소: 열린 차단기를 지나가는 표지를 넘긴다(#4010). 거부 규칙은 켜지 않는다."
CANCEL_ONCE = (KIS, "KISDomesticAdapter._cancel_once")
"멈춘 봇의 남은 주문의 취소: 유형과 관계없이 한 번만 보내고 실패를 적지 않는다."
PLACE = (KIS, "KISDomesticAdapter.place_order")
"새 주문: 다른 유형도 표지를 넘기지만(#3945) 거부 규칙은 스톱지정가만 켠다."
PLACE_OVERSEAS = ("broker/kis_overseas.py", "KISOverseasAdapter._send_order")
"해외의 새 주문: 보내기 전의 실패를 가르려고 표지를 넘긴다(#3963)."
MODIFY = (KIS, "KISDomesticAdapter.modify_order")
"정정: 접수 여부를 모르는 실패를 다시 보내지 않는다(#3946). 거부 규칙은 켜지 않는다."
PAGES = (KIS, "KISBaseAdapter._request_paginated")
"살아 있는 주문의 조회가 한 번만 묻는 표지를 넘기는 자리(#3946)."
RECORDS = {
    (TRACKER, "OrderTrackerRecord.from_row"),
    (TRACKER, "OrderTracker.open.mirror"),
}


def condition_price_sites(sources: _Sources) -> Counter[_Site]:
    return Counter(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Constant) and node.value == "CNDT_PRIC"
    )


def refusal_keyword_sites(sources: _Sources) -> Counter[_Site]:
    """요청 함수에 ``stop_limit`` 을 넘기는 자리(요청 함수 안의 전달은 뺀다)."""
    return Counter(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr.startswith("_request")
        and site[1] != "KISBaseAdapter._request"
        and any(k.arg in ("stop_limit", None) for k in node.keywords)
    )


def past_breaker_sites(sources: _Sources) -> Counter[_Site]:
    """차단기를 건너뛰는 표시를 켤 수 있는 자리.

    키워드, 속성의 대입, 이름의 문자열, 이름 없이 넘기는 셋째 인자와 펼친 인자를 센다.
    """
    found: Counter[_Site] = Counter()
    for site, node in _nodes(sources):
        if isinstance(node, ast.keyword):
            found[site] += node.arg == "past_breaker"
        elif isinstance(node, ast.Attribute):
            stored = isinstance(node.ctx, ast.Store)
            found[site] += stored and node.attr == "past_breaker"
        elif isinstance(node, ast.Constant):
            found[site] += node.value == "past_breaker"
        elif isinstance(node, ast.Call) and "_StopLimitCall" in ast.unparse(node.func):
            spread = any(isinstance(a, ast.Starred) for a in node.args)
            unnamed = any(k.arg is None for k in node.keywords)
            found[site] += len(node.args) > 2 or spread or unnamed
    return +found


def stop_limit_cancel_sites(sources: _Sources) -> Counter[_Site]:
    return Counter(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Attribute) and node.attr == "_cancel_stop_limit"
    )


def cancel_sites(sources: _Sources) -> Counter[tuple[_Site, str]]:
    """``cancel_order`` 라는 속성을 읽는 자리와 그 주인의 글."""
    return Counter(
        (site, ast.unparse(node.value))
        for site, node in _nodes(sources)
        if isinstance(node, ast.Attribute) and node.attr == "cancel_order"
    )


def record_builds(sources: _Sources) -> dict[_Site, set[str | None]]:
    """추적 레코드를 만드는 자리와 거기서 적는 칸."""
    found: dict[_Site, set[str | None]] = {}
    for site, node in _nodes(sources):
        if not isinstance(node, ast.Call):
            continue
        name = ast.unparse(node.func).rsplit(".", 1)[-1]
        inside = name == "cls" and site[1].startswith("OrderTrackerRecord.")
        if name == "OrderTrackerRecord" or inside:
            assert site not in found, site
            found[site] = {k.arg for k in node.keywords}
    return found


def test_the_condition_price_is_written_in_two_bodies() -> None:
    assert condition_price_sites(_sources()) == {ORDER_BODY: 1, CANCEL_BODY: 1}


def test_only_a_stop_limit_turns_the_refusal_rule_on() -> None:
    assert refusal_keyword_sites(_sources()) == {
        PLACE: 1,
        PLACE_OVERSEAS: 1,
        CANCEL: 1,
        CANCEL_BODY: 2,
        CANCEL_ONCE: 1,
        MODIFY: 1,
        PAGES: 1,
    }


def test_only_the_stop_limit_cancel_passes_the_breaker() -> None:
    assert past_breaker_sites(_sources()) == {CANCEL_BODY: 1}
    assert stop_limit_cancel_sites(_sources()) == {CANCEL: 1, CANCEL_ONCE: 1}


def test_the_broker_cancel_is_called_in_one_place() -> None:
    gateway = "gateway/gateway.py"
    assert cancel_sites(_sources()) == {
        ((gateway, "APIGateway.cancel_order"), "broker"): 1,
        ((gateway, "APIGateway._on_order_cancel"), "self"): 1,
        (("bot/executor.py", "BotEffects._cancel_orders"), "self._ports"): 1,
    }


def test_every_record_is_built_with_every_field() -> None:
    names = {f.name for f in fields(OrderTrackerRecord)}
    assert record_builds(_sources()) == dict.fromkeys(RECORDS, names)


# ── 대조군 ──


def test_a_third_condition_price_is_found() -> None:
    old = '            "RVSE_CNCL_DVSN_CD": "01",\n'
    changed = _changed(KIS, old, f'{old}            "CNDT_PRIC": "",\n')
    assert condition_price_sites(changed) != condition_price_sites(_sources())


def test_a_wider_refusal_rule_is_found() -> None:
    more = "\n            await self._request(stop_limit=None)"
    changed = _changed(KIS, PLAIN_CANCEL, PLAIN_CANCEL + more)
    assert refusal_keyword_sites(changed) != refusal_keyword_sites(_sources())


PLAIN_CANCEL = """await self._request(
                "POST", url, tr_id, json_data=cancel_data, stop_limit=call
            )"""
MARKED_CANCEL = "            call = _StopLimitCall(past_queries=True)\n"
NEW_ORDER = '_StopLimitCall(past_queries=side == "sell")'


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            MARKED_CANCEL,
            "            call = _StopLimitCall(past_breaker=True)\n",
        ),
        (NEW_ORDER, "_StopLimitCall(_clearly_refused, 0, True)"),
        (NEW_ORDER, "_StopLimitCall(_clearly_refused, **more)"),
        (
            "        if not call.past_breaker:\n",
            "        call.past_breaker = True\n        if not call.past_breaker:\n",
        ),
        (
            "        if not call.past_breaker:\n",
            '        setattr(call, "past_breaker", 1)\n'
            "        if not call.past_breaker:\n",
        ),
    ],
    ids=["limit-cancel", "positional", "spread", "assigned", "setattr"],
)
def test_another_way_past_the_breaker_is_found(old: str, new: str) -> None:
    changed = _changed(KIS, old, new)
    assert past_breaker_sites(changed) != past_breaker_sites(_sources())


def test_a_limit_cancel_through_the_stop_limit_cancel_is_found() -> None:
    changed = _changed(
        KIS,
        PLAIN_CANCEL,
        "await self._cancel_stop_limit(url, tr_id, cancel_data, NONE)",
    )
    assert stop_limit_cancel_sites(changed) != stop_limit_cancel_sites(_sources())


def test_a_second_broker_cancel_is_found() -> None:
    old = "    async def _skips_broker_submit("
    changed = _changed(
        "gateway/gateway.py",
        old,
        "    async def _again(self, broker: Any) -> None:\n"
        '        await broker.cancel_order("1")\n\n' + old,
    )
    assert cancel_sites(changed) != cancel_sites(_sources())


@pytest.mark.parametrize(
    "line",
    [
        "            stop_price=float(raw_stop) if raw_stop is not None else None,\n",
        "                stop_price=stop_price,\n"
        "                number_unknown=False,\n",
    ],
)
def test_a_record_without_the_stop_price_is_found(line: str) -> None:
    kept = line.partition("\n")[2]
    changed = _changed(TRACKER, line, kept)
    assert record_builds(changed) != record_builds(_sources())
