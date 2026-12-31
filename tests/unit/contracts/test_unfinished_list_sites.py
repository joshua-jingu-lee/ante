"""끝까지 오지 않은 목록이 조용히 값이 되는 길이 없는지 소스에서 본다 (#3933).

- 연속 조회에 느슨한 선택(``strict``)도, 경고만 남기고 끝나는 갈래도 없다.
- 오류가 나르는 받은 행을 읽는 자리는 아홉이다. 어댑터의 여섯은 옮겨 담기만 하고
  돌려주지 않는다. 주기 대사는 「받은 종목만」의 표시와 함께 넘긴다(#3958). 해외의
  미체결은 비우기만 하고, 주문의 목록의 거래소는 비우기 앞에 적는다(#3965).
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
OVERSEAS_LISTED = (OVERSEAS, "KISOverseasAdapter._listed_orders")
OVERSEAS_HELD = (OVERSEAS, "KISOverseasAdapter._read_held")
OVERSEAS_OPEN = (OVERSEAS, "KISOverseasAdapter._open_orders")
POLL = (POLLER, "FillReconcileScheduler._poll")
COUNTED = (POLLER, "FillReconcileScheduler._poll_and_apply")
ASK = (POLLER, "FillReconcileScheduler._ask")
CATCH_UP = (POLLER, "FillReconcileScheduler.catch_up_once")
SYNC = ("treasury/treasury.py", "Treasury._do_sync")
LOOP = (POLLER, "FillReconcileScheduler._loop")
RECONCILE = ("bot/reconcile_scheduler.py", "ReconcileScheduler.run_once")
MANUAL = ("ipc/registry.py", "_handle_broker_reconcile")
HELD_DAY = (POLLER, "FillReconcileScheduler._ask_held_day")
OFFLINE = ("cli/commands/broker.py", "reconcile._run_reconcile")
TRACKER = "trade/order_tracker.py"
ONE_ROW = ("broker/models.py", "one_row_each")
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


def test_the_received_rows_are_read_in_nine_places_and_never_returned() -> None:
    assert readers(_sources(), "received") == {
        HOLDINGS,
        HISTORY,
        OVERSEAS_HOLDINGS,
        OVERSEAS_HISTORY,
        OVERSEAS_LISTED,
        OVERSEAS_HELD,
        ASK,
        SYNC,
        RECONCILE,
    }
    assert catchers(_sources()) == sorted(
        [
            HOLDINGS,
            HISTORY,
            OVERSEAS_HOLDINGS,
            OVERSEAS_HISTORY,
            OVERSEAS_OPEN,
            OVERSEAS_LISTED,
            OVERSEAS_HELD,
            CATCH_UP,
            LOOP,
            ASK,
            POLL,
            COUNTED,
            SYNC,
            RECONCILE,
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
    "without_repeats",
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


def called(sources: _Sources, *names: str) -> list[_Site]:
    """그 이름의 메서드나 함수를 부르는 자리."""
    return sorted(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).rpartition(".")[2] in names
    )


def judged_as_received(sources: _Sources) -> list[str]:
    """주기 대사가 받은 행을 담는 대입과, 두 대사에 넘기는 표시."""
    inside = [n for s, n in _nodes({RECONCILE[0]: sources[RECONCILE[0]]})]
    kept = [
        ast.unparse(node)
        for node in inside
        if isinstance(node, ast.Assign)
        and any("received_only" in ast.unparse(target) for target in node.targets)
    ]
    given = [
        f"{ast.unparse(node.func)}: {ast.unparse(keyword.value)}"
        for node in inside
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "received_only"
    ]
    return kept + sorted(given)


JUDGED = [
    "received_only = False",
    "broker_positions, received_only = (exc.received, True)",
    "self._reconciler.detect_account_level: received_only",
    "self._reconciler.reconcile: received_only",
]


def test_the_reconcile_hands_the_received_rows_over_as_received() -> None:
    assert judged_as_received(_sources()) == JUDGED
    path = RECONCILE[0]
    call = "rest_stopped=not is_running,\n"
    flag = "                    received_only=received_only,\n"
    for old, new in (
        ("received_only = exc.received, True", "received_only = exc.received, False"),
        (call + flag, call),
    ):
        assert judged_as_received(_changed(path, old, new)) != JUDGED


def test_a_symbol_that_comes_twice_is_judged_wherever_the_books_are_corrected() -> None:
    """대사용의 보유를 묻는 자리와 겹친 행을 판정하는 자리. 서버 없는 CLI는 더해서
    견주기만 하고 고치지 않는다(``test_broker_rows_summed_per_symbol``)."""
    assert called(_sources(), "get_account_positions") == sorted(
        [RECONCILE, MANUAL, OFFLINE]
    )
    assert called(_sources(), "one_row_each") == sorted([RECONCILE, MANUAL])
    assert called(_sources(), "without_repeats") == sorted([ONE_ROW, SYNC])


CORRECTS = ("trade/reconciler.py", "PositionReconciler.reconcile")


ASKED = (
    "if tracker is not None and (not is_detect_only):\n"
    "    doubt = await tracker.fill_doubt(account_id, symbol)"
)
"체결을 다 반영했다고 말할 수 없는지 묻는 하나뿐인 문장."


def corrected_after_the_doubt(sources: _Sources) -> list[tuple[_Site, bool]]:
    """장부를 고치는 호출의 자리마다, 같은 반복의 앞에서 판정을 묻고 그 답이 있으면
    넘어가는 문장이 하나인지."""
    found = []
    nodes = list(_nodes(sources))
    for site, node in nodes:
        if not (
            isinstance(node, ast.Call)
            and ast.unparse(node.func).endswith(".correct_position")
        ):
            continue
        loops = [
            loop.body
            for where, loop in nodes
            if where == site and isinstance(loop, ast.For) and node in ast.walk(loop)
        ]
        guards = [
            statement
            for body in loops
            for statement in body
            if isinstance(statement, ast.If)
            and statement.lineno < node.lineno
            and ast.unparse(statement.test) == "doubt is not None"
            and isinstance(statement.body[-1], ast.Continue)
        ]
        asked = [
            ast.unparse(statement)
            for body in loops
            for statement in body
            if isinstance(statement, ast.If) and "fill_doubt" in ast.unparse(statement)
        ]
        found.append((site, len(guards) == 1 and asked == [ASKED]))
    return found


def test_the_books_are_corrected_only_after_the_doubt_is_asked() -> None:
    """새 보정의 자리나 판정을 보지 않는 보정은 여기서 붉다."""
    assert corrected_after_the_doubt(_sources()) == [(CORRECTS, True)]
    path = CORRECTS[0]
    skip = "            if doubt is not None:\n                continue\n"
    held = "fill_doubt(account_id, symbol)"
    for old, new in ((skip, ""), (held, held.replace("symbol", "bot_id"))):
        assert corrected_after_the_doubt(_changed(path, old, new)) == [
            (CORRECTS, False)
        ]
    other = "gateway/gateway.py"
    source = _sources()[other] + "\n\nasync def _other(t: object) -> None:\n"
    added = {**_sources(), other: source + "    await t.correct_position()\n"}
    assert ((other, "_other"), False) in corrected_after_the_doubt(added)


WRITE = ("trade/service.py", "TradeService.correct_position")


def asked_before_the_write(sources: _Sources) -> list[str]:
    """보정의 함수에서 장부를 쓰는 문장까지의 문장 가운데 마지막 둘."""
    body = next(
        node.body
        for _, node in _nodes({WRITE[0]: sources[WRITE[0]]})
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "correct_position"
    )
    [at] = [n for n, s in enumerate(body) if "force_update(" in ast.unparse(s)]
    return [ast.unparse(s).split("(")[0] for s in body[at - 1 : at + 1]]


def test_the_write_asks_again_with_no_wait_in_between() -> None:
    """쓰기의 바로 앞 문장이 까닭을 다시 묻고, 그 물음은 메모리만 읽는 동기다."""
    asked = ["if unless", "await self._position_history.force_update"]
    assert asked_before_the_write(_sources()) == asked
    assert called(_sources(), "force_update") == [WRITE]
    given = [
        ast.unparse(keyword.value)
        for site, node in _nodes(_sources())
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).endswith(".correct_position")
        for keyword in node.keywords
        if keyword.arg == "unless"
    ]
    assert given == ["partial(known, account_id, symbol)"]
    known = next(
        node
        for _, node in _nodes({TRACKER: _sources()[TRACKER]})
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name == "known_doubt"
    )
    assert isinstance(known, ast.FunctionDef)
    line = "        if unless():\n            return {}\n"
    late = _changed(WRITE[0], line, line + "        await self._recorder.flush()\n")
    assert asked_before_the_write(late) != asked


WRITERS = {
    "asking_history": 1,
    "history_applied": 2,
    "list_cut": 2,
    "expiry_done": 2,
}
"온전함과 끊긴 목록을 적는 함수와, 폴이 그것을 부르는 수."
FACTS = {
    "_history_since": {
        "asking_history",
        "_may_fill",
        "fill_doubt",
        "may_rest",
        "doubts",
    },
    "_history_seen": {"history_applied", "fill_doubt", "may_rest"},
    "_unread": {
        "asking_history",
        "others_applied",
        "fill_doubt",
        "may_rest",
        "only_rested",
        "rest",
    },
    "_read_at": {"expiry_done", "doubts", "only_rested"},
    "_nameless": {
        "history_applied",
        "saw_nameless",
        "drop_nameless",
        "doubts",
    },
    "_history_whole": {"asking_history", "history_applied", "sell_may_fill"},
    "_list_cut": {"list_cut", "expiry_done", "get_open_orders_for"},
}


def test_the_two_facts_are_written_by_the_poll_and_answered_by_the_tracker() -> None:
    for name, count in WRITERS.items():
        assert called(_sources(), name) == [POLL] * count, name
    applied = (TRACKER, "OrderTracker.history_applied")
    assert called(_sources(), "others_applied") == [POLL, applied]
    assert called(_sources(), "saw_nameless") == [ASK]
    assert called(_sources(), "drop_nameless") == [HELD_DAY]
    for name, methods in FACTS.items():
        sites = {(TRACKER, f"OrderTracker.{method}") for method in methods}
        assert readers(_sources(), name) == sites, name


def test_control_another_writer_is_found() -> None:
    line = "        self._running = False\n        if self._task and"
    extra = "        self._tracker.history_applied(self._account_id)\n"
    changed = _changed(POLLER, line, extra + line)
    assert called(changed, "history_applied") != [POLL] * 2


def test_the_result_of_the_catch_up_is_read_in_one_place() -> None:
    assert readers(_sources(), "list_incomplete") == {REGISTER}
    assert readers(_sources(), "succeeded") == {REGISTER}


def test_the_adapter_is_bound_where_it_is_built() -> None:
    assert binders(_sources()) == [BUILD]


# ── 대조군 ──

_REASON = "            if reason := _why_stuck(page, cursors):\n"
_HOLD = "if ended is not None\n                ]\n            raise\n"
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
