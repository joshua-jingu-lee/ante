"""끝까지 오지 않은 목록이 조용히 값이 되는 길이 없는지 소스에서 본다 (#3933).

- 연속 조회에 느슨한 선택(``strict``)도, 경고만 남기고 끝나는 갈래도 없다.
- 오류가 나르는 받은 행을 읽는 자리는 일곱이다. 어댑터의 넷은 옮겨 담기만 하고
  돌려주지 않는다. 해외의 미체결은 읽지 않고 비우기만 한다.
  자금의 동기화는 평가의 입력에만 쓴다 — 부르는 함수를 닫는다.
- 따라잡기의 결과의 두 칸을 읽는 자리는 폴러를 등록하는 함수 하나다.
- 어댑터를 만드는 자리가 계좌와 버스를 묶는다.

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 달라지는지 본다.
"""

from __future__ import annotations

import ast

import pytest

from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

KIS, POLLER = "broker/kis.py", "broker/fill_scheduler.py"
OVERSEAS = "broker/kis_overseas.py"
FETCH = (KIS, "KISBaseAdapter._request_paginated")
HOLDINGS = (KIS, "KISDomesticAdapter._holdings")
HISTORY = (KIS, "KISDomesticAdapter.get_order_history")
OVERSEAS_HOLDINGS = (OVERSEAS, "KISOverseasAdapter._holdings")
OVERSEAS_HISTORY = (OVERSEAS, "KISOverseasAdapter.get_order_history")
OVERSEAS_OPEN = (OVERSEAS, "KISOverseasAdapter._open_orders")
POLL = (POLLER, "FillReconcileScheduler._poll")
HELD_DAY = (POLLER, "FillReconcileScheduler._ask_held_day")
CATCH_UP = (POLLER, "FillReconcileScheduler.catch_up_once")
SYNC = ("treasury/treasury.py", "Treasury._do_sync")
LOOP = (POLLER, "FillReconcileScheduler._loop")
REGISTER = ("main.py", "_register_fill_scheduler_for_account")
BUILD = ("account/service.py", "AccountService._build_broker_adapter")
ERROR = "IncompleteListError"


def loose(sources: _Sources) -> list[str]:
    """연속 조회가 끝까지 오지 않은 목록을 값으로 낼 수 있는 꼴."""
    found = [
        f"{site}: strict"
        for site, node in _nodes(sources)
        if site[0].startswith("broker/")
        and "strict"
        in {
            getattr(node, "arg", None),
            getattr(node, "id", None),
            getattr(node, "attr", None),
        }
        and not (isinstance(node, ast.keyword) and _zip_like(sources, node))
    ]
    inside = [node for site, node in _nodes({KIS: sources[KIS]}) if site == FETCH]
    breaks = [node for node in inside if isinstance(node, ast.Break)]
    guards = [
        ast.unparse(node.test)
        for node in inside
        if isinstance(node, ast.If) and any(isinstance(s, ast.Break) for s in node.body)
    ]
    if len(breaks) != 1 or guards != ["tr_cont not in _TR_CONT_HAS_NEXT"]:
        found.append("끝내는 갈래가 다르다")
    if any("logger" in ast.unparse(n.func) for n in inside if isinstance(n, ast.Call)):
        found.append("로그로 끝낸다")
    return found


def _zip_like(sources: _Sources, node: ast.keyword) -> bool:
    """``zip(…, strict=True)`` 의 인자인지."""
    return any(
        node in call.keywords and ast.unparse(call.func) == "zip"
        for _, call in _nodes(sources)
        if isinstance(call, ast.Call)
    )


def readers(sources: _Sources, *names: str) -> set[_Site]:
    """그 이름의 속성을 읽는 자리."""
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Attribute)
        and isinstance(node.ctx, ast.Load)
        and node.attr in names
    }


def catchers(sources: _Sources) -> list[_Site]:
    """이 오류를 이름으로 잡는 자리."""
    return sorted(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.ExceptHandler)
        and node.type is not None
        and ERROR in ast.unparse(node.type)
    )


def returned_after_reading(sources: _Sources) -> list[_Site]:
    """이 오류를 잡은 갈래 가운데 값을 돌려주는 어댑터의 자리."""
    return [
        site
        for site, node in _nodes({path: sources[path] for path in (KIS, OVERSEAS)})
        if isinstance(node, ast.ExceptHandler)
        and node.type is not None
        and ERROR in ast.unparse(node.type)
        and not (isinstance(node.body[-1], ast.Raise) and node.body[-1].exc is None)
    ]


def binders(sources: _Sources) -> list[_Site]:
    return [
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).endswith(".bind_account")
    ]


def test_a_query_that_pages_has_no_quiet_way_out() -> None:
    assert loose(_sources()) == []


def test_the_received_rows_are_read_in_seven_places_and_never_returned() -> None:
    assert readers(_sources(), "received") == {
        HOLDINGS,
        HISTORY,
        OVERSEAS_HOLDINGS,
        OVERSEAS_HISTORY,
        POLL,
        HELD_DAY,
        SYNC,
    }
    assert catchers(_sources()) == sorted(
        [
            HOLDINGS,
            HISTORY,
            OVERSEAS_HOLDINGS,
            OVERSEAS_HISTORY,
            OVERSEAS_OPEN,
            CATCH_UP,
            LOOP,
            POLL,
            POLL,
            HELD_DAY,
            SYNC,
        ]
    )
    assert returned_after_reading(_sources()) == []


def emptied(sources: _Sources) -> set[_Site]:
    """받은 행을 빈 목록으로 바꾸는 자리."""
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Assign)
        and ast.unparse(node.value) == "[]"
        and any(ast.unparse(t).endswith(".received") for t in node.targets)
    }


def test_the_overseas_open_orders_only_empty_the_received_rows() -> None:
    assert emptied(_sources()) == {OVERSEAS_OPEN}
    line = "            exc.received = []\n"
    read = _changed(OVERSEAS, line, "            rows = exc.received\n")
    assert OVERSEAS_OPEN in readers(read, "received")
    assert emptied(read) == set()


VALUED = {
    "broker.get_account_balance",
    "broker.get_buyable",
    "broker.get_positions",
    "buyable.get",
    "clock.monotonic",
    "clock.now",
    "float",
    "frozenset",
    "handled_symbols.add",
    "logger.info",
    "pos.get",
    "position_history.get_all_positions",
    "self._eventbus.publish",
    "self._prune_synced_prices",
    "self._record_synced_price",
    "self._save_state",
    "self.sync_balance",
    "set",
    "sum",
    "BalanceSyncedEvent",
}
"동기화가 부르는 모든 것. 포지션과 예약과 주문을 고치는 함수가 없다."


def called_by_the_sync(sources: _Sources) -> set[str]:
    return {
        ast.unparse(node.func)
        for site, node in _nodes({SYNC[0]: sources[SYNC[0]]})
        if site == SYNC and isinstance(node, ast.Call)
    }


def test_the_sync_uses_the_received_rows_only_to_value() -> None:
    assert called_by_the_sync(_sources()) == VALUED
    ends = [
        ast.unparse(node)
        for site, node in _nodes({SYNC[0]: _sources()[SYNC[0]]})
        if site == SYNC and isinstance(node, ast.Raise)
    ]
    assert ends == ["raise", "raise incomplete"]


def test_control_a_sync_that_corrects_is_found() -> None:
    line = "        self._external_eval_amount = external_eval\n"
    extra = "        await self.reclaim_bot_reservations('b')\n"
    changed = _changed(SYNC[0], line, extra + line)
    assert called_by_the_sync(changed) - VALUED == {"self.reclaim_bot_reservations"}


def test_the_result_of_the_catch_up_is_read_in_one_place() -> None:
    assert readers(_sources(), "list_incomplete") == {REGISTER}
    assert readers(_sources(), "succeeded") == {REGISTER}


def test_the_adapter_is_bound_where_it_is_built() -> None:
    assert binders(_sources()) == [BUILD]


# ── 대조군 ──

_REASON = "            if reason := _why_stuck(page, cursors):\n"
_HOLD = "for h in received]\n            raise\n"
_BIND = "        broker.bind_account(account_id, self._eventbus)\n"
_READY = "    if result.succeeded or result.list_incomplete:\n"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            _REASON,
            "            if not any(cursors):\n                break\n" + _REASON,
        ),
        (_REASON, "            logger.warning('x')\n" + _REASON),
        ("        object_row: bool = False,\n    ) ->", None),
    ],
    ids=["break", "log", "option"],
)
def test_control_a_quiet_way_out_is_found(old: str, new: str | None) -> None:
    if new is None:
        old = "        object_row: bool = False,\n"
        new = old + "        strict: bool = True,\n"
    assert loose(_changed(KIS, old, new))


def test_control_received_holdings_that_are_returned_are_found() -> None:
    changed = _changed(KIS, _HOLD, _HOLD.replace("raise\n", "rows = exc.received\n"))
    assert returned_after_reading(changed) == [HOLDINGS]


def test_control_received_overseas_holdings_that_are_returned_are_found() -> None:
    line = "for symbol, h in held.items()]\n            raise\n"
    changed = _changed(OVERSEAS, line, line.replace("raise\n", "return held\n"))
    assert returned_after_reading(changed) == [OVERSEAS_HOLDINGS]


def test_control_an_unbound_adapter_is_found() -> None:
    assert binders(_changed(BUILD[0], _BIND, "")) == []


def test_control_another_reader_is_found() -> None:
    changed = _changed(REGISTER[0], _READY, "    if result.succeeded:\n")
    assert readers(changed, "list_incomplete") == set()
    path = "gateway/gateway.py"
    source = _sources()[path] + "\n\ndef _other(e: object) -> object:\n"
    changed = {**_sources(), path: source + "    return e.received\n"}
    assert (path, "_other") in readers(changed, "received")
