"""차단기의 셈과 배선과 취소의 두 줄의 자리를 소스에서 잠근다 (#3951).

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 달라지는지 본다.
"""

from __future__ import annotations

import ast
from collections import Counter

import pytest

from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

KIS, BREAKER = "broker/kis.py", "broker/circuit_breaker.py"
REQUEST = (KIS, "KISBaseAdapter._request_with_cont")
RECORD = (KIS, "KISBaseAdapter._count_failure")
READ = (KIS, "KISBaseAdapter._handle_response")
BIND = (KIS, "KISBaseAdapter.bind_account")
STOP = ("bot/executor.py", "BotEffects._cancel_orders")
SWEEP = ("bot/manager.py", "BotManager._sweep_account")
ACTIONS = ("bot/bot.py", "Bot._publish_actions")
GATEWAY = ("gateway/gateway.py", "APIGateway.cancel_order")
MARK, LIMIT_MARK = "_ANSWERED_ATTR", "_LIMITED_ATTR"
UNKNOWN = (KIS, "_order_outcome_unknown")
OVERSEAS_REFUSED = (KIS, "_overseas_refused")
REFUSAL = (KIS, "_answered_refusal")
ASKED = ("broker/kis_overseas.py", "KISOverseasAdapter.refuses_cancel")


def _calls(sources: _Sources, name: str) -> Counter[_Site]:
    """그 이름의 함수나 메서드를 부르는 자리."""
    return Counter(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).rsplit(".", 1)[-1] == name
    )


def _names(sources: _Sources, name: str) -> Counter[_Site]:
    return Counter(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Name) and node.id == name
    )


def recording_guards(sources: _Sources) -> list[str]:
    """실패를 적는 부름을 감싼 가장 안쪽 조건의 글."""
    return [
        ast.unparse(node.test)
        for _, node in _nodes({KIS: sources[KIS]})
        if isinstance(node, ast.If)
        and any("self._count_failure(" in ast.unparse(s) for s in node.body)
        and not any(isinstance(s, ast.If) for s in node.body)
    ]


def redirecting_posts(sources: _Sources) -> list[_Site]:
    """리다이렉트를 끄지 않은 POST. 토큰의 발급은 주문을 바꾸지 않는다."""
    return [
        site
        for site, node in _nodes({KIS: sources[KIS]})
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).endswith("_session.post")
        and "allow_redirects=False" not in ast.unparse(node)
    ]


def test_the_breaker_counts_in_one_place_and_reads_the_mark() -> None:
    sources = _sources()
    assert _calls(sources, "record_failure") == {RECORD: 1}
    assert _calls(sources, "_count_failure") == {REQUEST: 1}
    assert _calls(sources, "_marked") == {READ: 3}
    assert _names(sources, MARK) == {
        (KIS, ""): 1,
        (KIS, "_marked"): 1,
        REQUEST: 1,
        REFUSAL: 1,
    }
    [guard] = recording_guards(sources)
    assert f"unknown or not getattr(e, {MARK}, False)" in guard


def test_one_definition_decides_the_overseas_orders() -> None:
    """한도의 표지와 해외의 거래 코드를 읽는 자리 (#3963)."""
    sources = _sources()
    assert _names(sources, LIMIT_MARK) == {
        (KIS, ""): 1,
        (KIS, "_marked"): 1,
        UNKNOWN: 1,
    }
    assert _names(sources, "_MAYBE_PLACED_ATTR") == {
        (KIS, ""): 1,
        (KIS, "_marked"): 1,
        REFUSAL: 1,
    }
    assert _names(sources, "_OVERSEAS_NEW_ORDER_TR_IDS") == {
        (KIS, ""): 3,
        UNKNOWN: 1,
    }
    # 거부만의 집합에는 취소가 든다. 미상의 정의는 새 주문의 집합만 읽는다
    assert _names(sources, "_OVERSEAS_ORDER_TR_IDS") == {
        (KIS, ""): 2,
        OVERSEAS_REFUSED: 1,
    }
    assert _calls(sources, "_overseas_refused") == {UNKNOWN: 1, REQUEST: 1}
    assert _calls(sources, "_answered_refusal") == {OVERSEAS_REFUSED: 1, ASKED: 1}
    new = {"TTTT1002U", "TTTT1006U", "VTTT1002U", "VTTT1001U"}
    codes = new | {"TTTT1004U", "VTTT1004U"}
    written = [
        site
        for site, node in _nodes({KIS: sources[KIS]})
        if isinstance(node, ast.Constant) and node.value in codes
    ]
    assert written == [(KIS, "")] * len(codes)


def test_every_breaker_is_made_once_and_bound() -> None:
    sources = _sources()
    assert _calls(sources, "CircuitBreaker") == {(KIS, "KISBaseAdapter.__init__"): 1}
    binds = [
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) == "self._circuit_breaker.bind"
    ]
    assert binds == [BIND]


def test_no_public_method_of_the_breaker_waits() -> None:
    [breaker] = [
        node
        for _, node in _nodes({BREAKER: _sources()[BREAKER]})
        if isinstance(node, ast.ClassDef) and node.name == "CircuitBreaker"
    ]
    waits = [n.name for n in breaker.body if isinstance(n, ast.AsyncFunctionDef)]
    assert waits
    assert all(name.startswith("_") for name in waits)


def test_the_cancels_go_through_the_lanes() -> None:
    """되풀이로 취소를 내는 자리 셋이 두 줄을 지난다.

    넷째인 남은 주문의 회차는 주문마다 한 번만 보내 되풀이가 없고, 다른 정리에 비키려고
    계좌마다 한 줄로 둔다(#3957).
    """
    sources = _sources()
    assert _calls(sources, "in_lanes") == {
        STOP: 1,
        SWEEP: 1,
        (ACTIONS[0], ACTIONS[1] + ".batch"): 1,
    }
    assert _calls(sources, "OrderCancelEvent") == {
        ("bot/manager.py", "BotManager._request_cancel"): 1,
        (ACTIONS[0], ACTIONS[1] + ".lane"): 1,
    }
    assert _calls(sources, "_request_cancel") == {
        (SWEEP[0], SWEEP[1] + ".lane"): 1,
        ("bot/manager.py", "BotManager.recancel"): 2,
        ("bot/manager.py", "BotManager._ports"): 1,
    }
    assert _calls(sources, "recancel") == {
        ("bot/leftover_orders.py", "LeftoverOrders._again"): 1
    }


def test_the_lanes_and_the_gateway_read_one_definition() -> None:
    assert _calls(_sources(), "cancels_past_breaker") == {
        GATEWAY: 1,
        STOP: 1,
        SWEEP: 1,
        ("bot/bot.py", "Bot._past_breaker"): 1,
    }


def test_an_order_request_does_not_follow_a_redirect() -> None:
    assert redirecting_posts(_sources()) == [(KIS, "KISBaseAdapter._issue_token")]


# ── 대조군 ──


@pytest.mark.parametrize(
    ("path", "old", "new", "check"),
    [
        (
            KIS,
            "        self._circuit_breaker.bind(account_id, eventbus)\n",
            "",
            test_every_breaker_is_made_once_and_bound,
        ),
        (
            KIS,
            f"                    and (unknown or not getattr(e, {MARK}, False))\n",
            "",
            test_the_breaker_counts_in_one_place_and_reads_the_mark,
        ),
        (
            KIS,
            "json=json_data, allow_redirects=False",
            "json=json_data",
            test_an_order_request_does_not_follow_a_redirect,
        ),
        (
            "bot/bot.py",
            "await in_lanes(\n"
            "                part, lambda a: a.order_id in past, "
            "lambda own: self._owned(lane, own)\n"
            "            )",
            "await lane(part)",
            test_the_cancels_go_through_the_lanes,
        ),
        (
            "gateway/gateway.py",
            "if cancels_past_breaker(record.order_type):",
            'if record.order_type == "stop_limit":',
            test_the_lanes_and_the_gateway_read_one_definition,
        ),
    ],
    ids=["unbound", "counts-refusals", "follows", "one-lane", "second-definition"],
)
def test_a_changed_source_is_found(
    monkeypatch: pytest.MonkeyPatch, path: str, old: str, new: str, check: object
) -> None:
    changed = _changed(path, old, new)
    monkeypatch.setitem(globals(), "_sources", lambda: changed)
    assert callable(check)
    with pytest.raises(AssertionError):
        check()
