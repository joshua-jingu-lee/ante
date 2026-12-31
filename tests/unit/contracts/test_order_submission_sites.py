"""새 주문의 제출의 기록이 기대는 사실을 소스에서 잠근다 (#2998).

- 제출 기록의 표의 SQL은 한 파일에만 있다.
- 보낼 준비는 적기의 앞이고 부르는 자리는 하나이며, 일하는 어댑터는 해외 하나다(#3963).
- 적기는 계좌 관문의 앞이고, 적기를 부르는 자리와 끝내는 자리는 하나씩이다.
- 계좌 관문을 지난 뒤 증권사를 부르기까지 기다림이 없다.
- 끝내기는 처리기의 ``finally`` 에서 띄워 어느 길로 나가도 지난다. 기다리는 자리는 끝을
  낸 처리기와, 끝을 대신 내는 ``_refuse_order`` 의 ``finally`` 다.
- 게이트웨이를 만드는 하나뿐인 자리가 추적기를 준다.
"""

from __future__ import annotations

import ast
import re

import pytest

from tests.unit.contracts.test_broker_departures import (
    _GATEWAY,
    _MAIN,
    _awaits,
    _called,
    _changed,
    _function,
    _sources,
    _walk,
)

SUBMISSIONS = "src/ante/trade/order_submissions.py"
TRACKER = "src/ante/trade/order_tracker.py"
_SQL = re.compile(r"\b(FROM|INTO|UPDATE|TABLE|EXISTS)\s+order_submissions\b")

PREPARE = [
    "acquire",
    "_get_broker",
    "prepare_order",
    "_record_submission",
    "_readiness_gate",
]
"보내기 앞의 기다림의 차례."
CALLS = {
    "record_submission": [(_GATEWAY, "APIGateway._record_submission")],
    "_record_submission": [(_GATEWAY, "APIGateway._prepare_submit")],
    "record": [(TRACKER, "OrderTracker.record_submission")],
    "close": [(_GATEWAY, "APIGateway._start_closing")],
    "settle": [(TRACKER, "OrderTracker.open.write")],
    "tracked": [(TRACKER, "OrderTracker.open.mirror")],
}


def sql_files(sources: dict[str, str]) -> set[str]:
    """제출 기록의 표를 읽거나 쓰는 SQL이 있는 파일."""
    return {
        path
        for path, source in sources.items()
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _SQL.search(node.value)
    }


def prepare_waits(source: str) -> list[str]:
    """``_prepare_submit`` 의 기다림의 이름."""
    prepare = _function(source, "APIGateway._prepare_submit")
    return [_called(wait.value) for wait in _awaits(prepare)]


def calls(sources: dict[str, str], name: str) -> list[tuple[str, str]]:
    """그 이름을 부르는 자리. 흔한 이름은 ``submissions`` 의 것만 센다."""
    return [
        (path, owner)
        for path, source in sources.items()
        for node, owner in _walk(ast.parse(source))
        if _called(node) == name
        and isinstance(node, ast.Call)
        and ("submission" in name or "submissions" in ast.unparse(node.func))
    ]


def waits_between_the_gate_and_the_place(source: str) -> list[str]:
    """준비를 마친 문장의 뒤부터 증권사를 부르는 문장까지의 기다림."""
    approved = _function(source, "APIGateway._on_order_approved")
    names = [_called(wait.value) for wait in _awaits(approved)]
    first = names.index("_prepare_submit")
    return names[first + 1 : names.index("_place")]


CLOSED = [
    "self._start_closing(event, submit)",
    "if ending.over:\n    await self._finish_closing(event, submit)",
]
WAITED = ["await self._finish_closing(event, submit)"]


def _finally(stmt: ast.stmt) -> list[str]:
    """그 문장이 ``try`` 이면 ``finally`` 의 문장들."""
    return [ast.unparse(s) for s in getattr(stmt, "finalbody", [])]


def closed_in_finally(source: str) -> bool:
    """처리기의 마지막 ``with`` 안의 ``try`` 와 ``_refuse_order`` 의 ``finally``."""
    last = _function(source, "APIGateway._on_order_approved").body[-1]
    assert isinstance(last, ast.With)
    refuse = _function(source, "APIGateway._refuse_order").body[-1]
    return (_finally(last.body[-1]), _finally(refuse)) == (CLOSED, WAITED)


def given_trackers(sources: dict[str, str]) -> list[str]:
    """제품이 게이트웨이에 주는 추적기."""
    return [
        ast.unparse(keyword.value)
        for source in sources.values()
        for node in ast.walk(ast.parse(source))
        if _called(node) == "APIGateway" and isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "order_tracker"
    ]


def test_the_table_is_read_and_written_in_one_file() -> None:
    assert sql_files(_sources()) == {SUBMISSIONS}


def test_the_record_comes_before_the_account_gate() -> None:
    source = _sources()[_GATEWAY]
    assert prepare_waits(source) == PREPARE
    assert waits_between_the_gate_and_the_place(source) == []


PLACE = [
    "self._ask_bot_gate(submit.bot_id, 'submit', submit.run)",
    "submit.handed = True",
    "return await broker.place_order",
]
"""증권사를 부르는 자리의 끝의 세 문장. 매수가 기다린 사이에 봇이 멈췄는지의 물음과
호출의 사이에 기다림이 없다. 앞에 기다림이 더해져도 이 자리가 덮는다."""


def the_place(source: str) -> list[str]:
    """``_place`` 의 끝의 세 문장(호출의 인자는 뺀다)."""
    body = _function(source, "APIGateway._place").body
    return [ast.unparse(s).split("(symbol=")[0] for s in body[-3:]]


def run_is_read_before_any_wait(source: str) -> bool:
    """매수의 실행을 적는 문장이 처리기의 첫 기다림의 앞이다."""
    approved = _function(source, "APIGateway._on_order_approved")
    [read] = [
        node.lineno
        for node in ast.walk(approved)
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "submit.run"
    ]
    return read < _awaits(approved)[0].lineno


def test_the_last_question_is_next_to_the_broker() -> None:
    source = _sources()[_GATEWAY]
    assert the_place(source) == PLACE
    assert run_is_read_before_any_wait(source)


def test_control_a_wait_after_the_question_or_a_late_read_is_found() -> None:
    line = "        submit.handed = True\n"
    slow = _changed(_GATEWAY, line, "        await asyncio.sleep(0)\n" + line)
    assert the_place(slow[_GATEWAY]) != PLACE
    read = '        if event.side == "buy" and self._bot_gate is not None:\n'
    late = _changed(_GATEWAY, read, "        await asyncio.sleep(0)\n" + read)
    assert not run_is_read_before_any_wait(late[_GATEWAY])


def test_the_record_begins_and_ends_in_one_place() -> None:
    sources = _sources()
    assert {name: calls(sources, name) for name in CALLS} == CALLS
    assert closed_in_finally(sources[_GATEWAY])


ENDS = {
    ("src/ante/broker/unanswered_orders.py", "UnansweredOrders.look"),
    ("src/ante/broker/unanswered_orders.py", "UnansweredOrders._drop"),
}
"끝을 적는 자리: 환수한 봇, 그 날의 목록의 답(``settle`` 이 부른다)."
WRITES_LEFT = [
    ("OrderSubmissions.__init__", "self._left"),
    ("OrderSubmissions.initialize", "self._left"),
    ("OrderSubmissions.initialize", "self._left[order_id]"),
    ("OrderSubmissions.tracked", "self._left[order_id]"),
    ("OrderSubmissions.tracked", "self._left.pop(order_id, None)"),
    ("OrderSubmissions.saw", "self._left[order_id]"),
    ("OrderSubmissions.finish", "self._left[order_id]"),
    ("OrderSubmissions.end", "self._left[order_id]"),
    ("OrderSubmissions.end", "self._left.pop(order_id, None)"),
]
"""거울을 쓰는 자리. 새로 모르게 된 주문(``finish``)만 저장의 앞에 둔다."""
_CHANGES = re.compile(r"\._left\.(pop|popitem|update|clear|setdefault|__\w+__)$")
"거울을 고치는 메서드."


def ends(sources: dict[str, str]) -> set[tuple[str, str]]:
    """``submissions`` 의 ``end`` 를 부르거나 넘기는 자리."""
    return {
        (path, owner)
        for path, source in sources.items()
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Attribute)
        and node.attr == "end"
        and any(w in ast.unparse(node.value) for w in ("submissions", "store"))
    }


def absent_writers(sources: dict[str, str]) -> set[tuple[str, str]]:
    """``absent_at`` 을 적는 SQL이 있는 자리."""
    return {
        (path, owner)
        for path, source in sources.items()
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Constant)
        and re.search(r"SET\s+absent_at", str(node.value))
    }


def left_writes(sources: dict[str, str]) -> list[tuple[str, str]]:
    """거울에 넣거나 빼는 자리."""
    found = []
    for path, source in sources.items():
        for node, owner in _walk(ast.parse(source)):
            text = ""
            if isinstance(node, ast.Call) and _CHANGES.search(ast.unparse(node.func)):
                text = ast.unparse(node)
            elif isinstance(node, ast.Attribute | ast.Subscript):
                text = "" if isinstance(node.ctx, ast.Load) else ast.unparse(node)
            named = ("submissions", "store")
            ours = path == SUBMISSIONS or any(name in text for name in named)
            if ours and re.match(r"\S*\._left\b", text):
                found.append((owner, text))
    return found


def commits_before(source: str, function: str) -> bool:
    """그 함수가 거울을 고치는 것은 저장을 기다린 뒤다."""
    body = _function(source, function)
    writes = [
        node.lineno
        for node in ast.walk(body)
        if isinstance(node, ast.Subscript)
        and isinstance(node.ctx, ast.Store)
        and "_left" in ast.unparse(node)
    ]
    waits = [node.lineno for node in ast.walk(body) if isinstance(node, ast.Await)]
    return max(waits) < min(writes)


def test_the_mirror_is_written_in_these_places_after_the_commit() -> None:
    sources = _sources()
    assert left_writes(sources) == WRITES_LEFT
    assert ends(sources) == ENDS
    assert absent_writers(sources) == {(SUBMISSIONS, "OrderSubmissions.end")}
    assert commits_before(sources[SUBMISSIONS], "OrderSubmissions.end")


FINISHES = [(_GATEWAY, "APIGateway._finish_sending")]
"보내기를 마쳤다고 적는 자리. 저장소의 ``close`` 도 앞에서 부른다."


def finished_before_told(source: str) -> bool:
    """실패를 내기 앞과, 통보의 자금과 추적기의 뒤(전략의 앞)에 기다림 없이 적는다."""
    fail = [ast.unparse(s) for s in _function(source, "APIGateway._fail_order").body]
    mark = "self._finish_sending(submit)"
    tell = next(i for i, text in enumerate(fail) if "ending.tell(failed)" in text)
    told = ast.unparse(_function(source, "APIGateway._on_submit_told"))
    helper = _function(source, "APIGateway._finish_sending")
    told_too = "self._finish_sending(submit, told=True)" in told
    return mark in fail[:tell] and told_too and isinstance(helper, ast.FunctionDef)


def test_a_submission_is_finished_before_its_end_is_told() -> None:
    sources = _sources()
    assert calls(sources, "finish") == FINISHES
    assert finished_before_told(sources[_GATEWAY])
    mark = "        self._finish_sending(submit)\n"
    tell = "        if not await ending.tell(failed):\n            return\n"
    late = _changed(_GATEWAY, mark + "        submit.told", "        submit.told")
    moved = late[_GATEWAY].replace(tell, tell + mark)
    assert not finished_before_told(moved)


def test_the_nameless_fills_of_a_day_asked_apart_have_one_reader() -> None:
    """대사와 매수의 관문이 같은 읽기(``doubts``)만 지난다."""
    sources = _sources()
    assert calls(sources, "nameless") == [(TRACKER, "OrderTracker.doubts")]
    assert calls(sources, "saw_nameless_apart") == []
    kept = [
        (path, owner)
        for path, source in sources.items()
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and node.attr == "saw_nameless_apart"
    ]
    assert kept == [("src/ante/broker/unanswered_orders.py", "UnansweredOrders.settle")]


def after_a_publish(source: str) -> list[str]:
    """표지를 부르는 함수. 바로 앞의 문장이 알림의 발행이 아니면 빈 글이다."""
    found = []
    for node, owner in _walk(ast.parse(source)):
        for body in (getattr(node, "body", []), getattr(node, "orelse", [])):
            texts = [ast.unparse(s) for s in body] if isinstance(body, list) else []
            for at, text in enumerate(texts):
                if text.startswith("self._told_unanswered("):
                    published = at and texts[at - 1].startswith(
                        "await self._eventbus.publish(NotificationEvent("
                    )
                    found.append(owner.split(".")[-1] if published else "")
    return found


def test_an_order_is_marked_told_in_one_place_after_the_publish() -> None:
    sources = _sources()
    told = [
        (path, owner)
        for path, source in sources.items()
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Attribute)
        and node.attr == "told"
        and "submissions" in ast.unparse(node.value)
    ]
    assert told == [(_GATEWAY, "APIGateway._told_unanswered")]
    assert after_a_publish(sources[_GATEWAY]) == ["_check_tracked", "_fail_order"]
    line = "            self._told_unanswered(event.order_id)\n"
    early = _changed(_GATEWAY, line, "")[_GATEWAY].replace(
        "        if error_code == ORDER_OUTCOME_UNKNOWN:\n",
        "        if error_code == ORDER_OUTCOME_UNKNOWN:\n" + line,
    )
    assert after_a_publish(early) == ["_check_tracked", ""]
    claims = [
        (path, owner)
        for path, source in sources.items()
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Attribute)
        and node.attr == "claim"
        and re.search(r"(submissions|^self)\.notices$", ast.unparse(node.value))
    ]
    assert claims == [
        ("src/ante/broker/unanswered_orders.py", "UnansweredOrders._remind"),
        ("src/ante/broker/unanswered_orders.py", "UnansweredOrders._told"),
        (SUBMISSIONS, "OrderSubmissions.told"),
    ]


@pytest.mark.parametrize(
    "line",
    [
        "t.submissions._left.update(x)",
        "t.submissions._left.clear()",
        "store = t.submissions; store._left.update(x)",
        "t.submissions._left.setdefault('o', x)",
        "del t.submissions._left['o']",
        "t.submissions._left |= x",
    ],
)
def test_control_another_writer_of_the_mirror_is_found(line: str) -> None:
    sources = _sources()
    sources[_MAIN] += f"\n\ndef _p(t, x):\n    {line}\n"
    assert left_writes(sources) != WRITES_LEFT


def test_control_a_mirror_moved_before_the_commit_is_found() -> None:
    first = "        async with self._db.transaction():\n"
    moved = _changed(SUBMISSIONS, first, "        self._left['x'] = None\n" + first)
    assert not commits_before(moved[SUBMISSIONS], "OrderSubmissions.end")
    assert left_writes(moved) != WRITES_LEFT
    sources = _sources()
    sources[_MAIN] += "\n\nasync def _p(t):\n    await t.submissions.end(['o'], '')\n"
    assert ends(sources) != ENDS


def test_the_product_gives_the_gateway_a_tracker() -> None:
    assert given_trackers(_sources()) == ["s.order_tracker"]


# ── 대조군 ──


def test_control_another_reader_of_the_table_is_found() -> None:
    sources = _sources()
    sources[_MAIN] += '\n\nQ = "SELECT 1 FROM order_submissions"\n'
    assert sql_files(sources) == {SUBMISSIONS, _MAIN}


def sites(sources: dict[str, str], *, defined: bool = False) -> list[tuple[str, str]]:
    """``prepare_order`` 를 부르는 자리나 정의한 자리."""
    return [
        (path, owner)
        for path, source in sources.items()
        for node, owner in _walk(ast.parse(source))
        if (
            isinstance(node, ast.AsyncFunctionDef) and node.name == "prepare_order"
            if defined
            else isinstance(node, ast.Call) and _called(node) == "prepare_order"
        )
    ]


def test_the_preparation_is_asked_once_and_only_overseas_works() -> None:
    sources = _sources()
    assert sites(sources) == [(_GATEWAY, "APIGateway._prepare_submit")]
    assert {path for path, _ in sites(sources, defined=True)} == {
        "src/ante/broker/base.py",
        "src/ante/broker/kis_overseas.py",
    }
    prepare = (
        "            waited = await broker.prepare_order(event.symbol, event.side)\n"
    )
    twice = _changed(_GATEWAY, prepare, prepare * 2)
    assert len(sites(twice)) == 2
    assert prepare_waits(twice[_GATEWAY]) != PREPARE


def test_control_a_record_after_the_gate_or_a_wait_is_found() -> None:
    gate = "        await self._readiness_gate(account_id, side=event.side)\n"
    record = "        submit.recorded = await self._record_submission(event)\n"
    early = _changed(_GATEWAY, gate, "")
    late = early[_GATEWAY].replace(record, gate + record)
    assert prepare_waits(late) != PREPARE
    enter = "                ledger.enter_context(self._submitting(submit))\n"
    slow = "                await asyncio.sleep(0)\n"
    waiting = _changed(_GATEWAY, enter, enter + slow)[_GATEWAY]
    assert waits_between_the_gate_and_the_place(waiting) == ["sleep"]


def test_control_an_end_outside_finally_or_a_second_one_is_found() -> None:
    end = "            finally:\n                self._start_closing(event, submit)\n"
    moved = _changed(_GATEWAY, end, end.replace("finally", "else"))
    assert not closed_in_finally(moved[_GATEWAY])
    wait = "        finally:\n            await self._finish_closing(event, submit)\n"
    unwaited = _changed(_GATEWAY, wait, "        finally:\n            pass\n")
    assert not closed_in_finally(unwaited[_GATEWAY])
    sources = _sources()
    sources[_MAIN] += "\n\nasync def _p(t):\n    await t.submissions.close('o')\n"
    assert calls(sources, "close") != CALLS["close"]


def test_control_an_unwired_tracker_is_found() -> None:
    source = _sources()[_MAIN]
    at = source.index("APIGateway(\n")
    wired = "        order_tracker=s.order_tracker,\n"
    cut = source[:at] + source[at:].replace(wired, "", 1)
    assert given_trackers({**_sources(), _MAIN: cut}) == []
