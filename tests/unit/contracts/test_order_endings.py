"""받은 요청을 끝 하나로 끝내는 장치를 소스에서 잠근다 (#3905).

**분류**: 게이트웨이와 가상 실행기의 구독은 모두 요청이거나 ``NOT_REQUESTS`` 의 것이다.
``src/ante`` 에서 세 요청을 받는 처리기는 ``RECEIVERS`` 의 것뿐이고, 게이트웨이의 셋과
실행기의 하나는 제 짝의 ``always_ends`` 를 맨 바깥에 쓴다. 실행기가 게이트웨이보다 먼저
도는 우선순위는 그 위의 둘째 잠금이다.

**끝**: 두 파일에서 끝 이벤트를 내는 자리는 ``Ending.tell`` 과, 기록된 체결의
``publish_direct`` 뿐이고 버스에 바로 내는 것은 알림뿐이다. 끝 없이 놓는 자리는
``LEAVES`` 와 ``EXECUTOR_LEAVES`` 의 다섯뿐이다.

**기록된 체결**: ``Ending.settled`` 를 부르는 자리는 기록의 답을 받은 자리와, 취소의
원인이 없음을 본 자리뿐이다. 원인은 기록의 호출을 감싼 처리 하나만 읽는다. 기록의
호출에서 ``run_to_end`` 앞에 기다림이 없어, 올라온 취소는 기록을 마친 뒤의 것이다.

**맡기기**: 끝을 남에게 맡기는 자리는 취소의 처리기 하나다.

**장치**: ``tell`` 은 적은 뒤에 발행하고, 맡기는 첫 기다림의 앞이며, 받는 예외는
``Exception`` 과 ``CancelledError`` 뿐이다. ``refuse`` 의 첫 기다림은 ``tell`` 이다.

**넘겼다의 표지**: 세우는 자리는 ``_place`` 하나다. 그 바로 다음이 증권사의 호출인 것은
``test_broker_departures`` 가 본다.

알려진 한계: 이름으로 본다. 뒤쪽 대조군은 실제 소스를 고쳐 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import ante.gateway.gateway as gateway_module
from ante.bot.providers.virtual import VirtualExecutor
from ante.eventbus import EventBus
from ante.eventbus.ending import ENDS, SHARED, Ending
from ante.eventbus.events import (
    NotificationEvent,
    OrderApprovedEvent,
    OrderModifyEvent,
)
from tests.unit.contracts.test_broker_departures import (
    _GATEWAY,
    _awaits,
    _called,
    _changed,
    _Func,
    _function,
    _sources,
    _walk,
)

_ENDING = "src/ante/eventbus/ending.py"
_VIRTUAL = "src/ante/bot/providers/virtual.py"
_ENGINE = "src/ante/rule/engine.py"
_SPEC = "docs/specs/api-gateway/api-gateway.md"

REQUESTS = {kind.__name__ for kind in ENDS}
END_NAMES = {end.__name__ for ends in ENDS.values() for end in ends}
GUARDS = {
    "_on_order_approved": "always_ends(OrderApprovedEvent, _refuse_order)",
    "_on_order_cancel": "always_ends(OrderCancelEvent, _refuse_cancel)",
    "_on_order_modify": "always_ends(OrderModifyEvent, _refuse_modify)",
}
NOT_REQUESTS = {
    ("OrderFilledEvent", "_on_order_filled"): "캐시를 비운다",
    ("OrderSubmittedEvent", "_on_submit_told"): "제출의 장부에서 뺀다",
    ("OrderFailedEvent", "_on_submit_told"): "제출의 장부에서 뺀다",
}
RECEIVERS = {
    ("OrderApprovedEvent", _GATEWAY, "_on_order_approved"),
    ("OrderApprovedEvent", _VIRTUAL, "_on_order_approved"),
    ("OrderCancelEvent", _GATEWAY, "_on_order_cancel"),
    ("OrderModifyEvent", _GATEWAY, "_on_order_modify"),
    ("OrderModifyEvent", _ENGINE, "_on_order_modify"),
}
"규칙 엔진의 정정은 판정만 한다. 거부의 끝은 규칙이 낸다."
LEAVES = [
    ("APIGateway._on_order_approved", "getattr(event, '_virtual_handled', False)"),
    ("APIGateway._on_order_modify", "getattr(event, '_consumed', False)"),
]
EXECUTOR_LEAVES = [
    ("VirtualExecutor._on_order_approved", "event.bot_id not in self._bot_ids"),
    (
        "VirtualExecutor._on_order_approved",
        "getattr(fetched, 'trading_mode', None) == TradingMode.LIVE",
    ),
    (
        "VirtualExecutor._refuse_order",
        "not getattr(event, '_virtual_handled', False)",
    ),
]
"마지막은 제 것임을 확인하기 전에 예외가 난 주문이다. 게이트웨이가 맡는다."
_APPLIER = "src/ante/trade/fill_applier.py"
NOTICES = {"build_not_ready_notification", "NotificationEvent"}
FIRST_WAITS = {
    "_refuse_order": ["_fail_order"],
    "_refuse_cancel": ["_fail_cancel"],
    "_refuse_modify": ["_fail_modify"],
    "_fail_order": ["tell"],
    "_fail_cancel": ["tell"],
    "_fail_modify": ["tell"],
}


def receivers(sources: dict[str, str]) -> set[tuple[str, str, str]]:
    """구독하는 (이벤트, 파일, 처리기의 이름)."""
    found = set()
    for path, source in sources.items():
        if "subscribe" not in source:
            continue
        for node, _ in _walk(ast.parse(source)):
            if (
                isinstance(node, ast.Call)
                and _called(node) == "subscribe"
                and len(node.args) > 1
            ):
                event = ast.unparse(node.args[0]).split(".")[-1]
                handler = ast.unparse(node.args[1]).split(".")[-1]
                found.add((event, path, handler))
    return found


def unclassified(source: str, owner: str = "APIGateway") -> set[tuple[str, str]]:
    """분류에 없는 그 클래스의 구독과, 제 장치를 쓰지 않는 처리기."""
    found = set()
    for event, _, handler in receivers({_GATEWAY: source}):
        if (event, handler) in NOT_REQUESTS:
            continue
        guards = [
            ast.unparse(d)
            for d in _function(source, f"{owner}.{handler}").decorator_list
        ]
        if event not in REQUESTS or guards != [GUARDS.get(handler)]:
            found.add((event, handler))
    return found


def told_directly(source: str) -> list[tuple[str, str]]:
    """버스에 바로 내는 것 가운데 알림이 아닌 (함수, 글)."""
    found = []
    for node, owner in _walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or _called(node) != "publish":
            continue
        [given] = node.args
        name = _called(given)
        if name not in NOTICES and ast.unparse(given) != "notification":
            found.append((owner, ast.unparse(given)))
    return found


def loose_ends(source: str) -> list[tuple[str, str]]:
    """``tell`` 에 넘기지 않는 끝 이벤트를 만드는 (함수, 이름)."""
    tree = ast.parse(source)
    told = {
        ast.unparse(node.args[0]) if isinstance(node.args[0], ast.Name) else id(arg)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _called(node) == "tell"
        for arg in node.args
    }
    parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    found = []
    for node, owner in _walk(tree):
        if _called(node) not in END_NAMES or id(node) in told:
            continue
        up = parents[node]
        named = isinstance(up, ast.Assign) and ast.unparse(up.targets[0]) in told
        if not named:
            found.append((owner, _called(node)))
    return found


def leaves(source: str) -> list[tuple[str, str]]:
    """끝 없이 놓는 (함수, 그 까닭의 조건)."""
    tree = ast.parse(source)
    parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    found = []
    for node, owner in _walk(tree):
        if not isinstance(node, ast.Attribute) or node.attr != "leave":
            continue
        up: ast.AST = node
        while not isinstance(up, ast.If | _Func):
            up = parents[up]
        found.append((owner, ast.unparse(up.test) if isinstance(up, ast.If) else ""))
    return sorted(found)


def claim_sites(sources: dict[str, str]) -> set[tuple[str, str]]:
    """「맡았다」의 표지의 이름이 나오는 (파일, 함수)."""
    return {
        (path, owner)
        for path, source in sources.items()
        if "_CLAIMED" in source or "_ending_claimed" in source
        for node, owner in _walk(ast.parse(source))
        if (isinstance(node, ast.Name) and node.id == "_CLAIMED")
        or (isinstance(node, ast.Constant) and node.value == "_ending_claimed")
    }


def settlements(source: str) -> list[tuple[str, str]]:
    """기록의 답과 취소의 원인을 읽어 「체결로 끝남」을 적는 차례가 서지 않는 것."""
    found = []
    deliver = _function(source, "VirtualExecutor._deliver")
    marks = [n for n in ast.walk(ast.parse(source)) if _called(n) == "settled"]
    causes = [
        n
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.Attribute) and n.attr == "__cause__"
    ]
    [record, answered, *_] = [n for n in ast.walk(deliver) if isinstance(n, ast.With)][
        0
    ].body
    if not isinstance(record, ast.Try) or [
        _called(w.value) for w in _awaits(*record.body)
    ] != ["apply_direct_fill"]:
        return [("_deliver", "기록만 감싸지 않는다")]
    if ast.unparse(answered) != "ending.settled()":
        found.append(("_deliver", "기록의 답의 바로 뒤가 아니다"))
    cut = record.handlers[-1]
    inside = {ast.unparse(n) for n in ast.walk(cut) if isinstance(n, ast.If)}
    first = cut.body[0]
    if (
        ast.unparse(cut.type or cut) != "asyncio.CancelledError"
        or not isinstance(first, ast.If)
        or ast.unparse(first.test) != "cut.__cause__ is None"
        or [ast.unparse(s) for s in first.body] != ["ending.settled()"]
        or ast.unparse(cut.body[-1]) != "raise"
        or not inside
    ):
        found.append(("_deliver", "취소의 원인을 읽는 꼴"))
    here = sum(
        isinstance(n, ast.Attribute) and n.attr == "__cause__" for n in ast.walk(cut)
    )
    if len(marks) != 2 or len(causes) != here:
        found.append(("module", "다른 자리에서 적거나 읽는다"))
    return found


def waits_before_the_record(source: str) -> list[str]:
    """기록의 호출의 기다림 전부. 끝까지 도는 기록 하나여야 한다."""
    record = _function(source, "FillApplier.apply_direct_fill")
    return [ast.unparse(wait.value) for wait in _awaits(record)]


def first_waits(source: str) -> dict[str, list[str]]:
    """``refuse`` 들의 첫 기다림."""
    return {
        name: [
            _called(wait.value)
            for wait in _awaits(_function(source, f"APIGateway.{name}"))[:1]
        ]
        for name in FIRST_WAITS
    }


def device_faults(source: str) -> list[str]:
    """장치가 기대는 꼴 가운데 서지 않는 것."""
    found = []
    told, sending, done = _function(source, "Ending.tell").body[-3:]
    if (
        [ast.unparse(s) for s in (told, done)] != ["self.told = end", "return True"]
        or not isinstance(sending, ast.Try)
        or [ast.unparse(s) for s in sending.body]
        != ["await self._eventbus.publish(end)"]
        or [ast.unparse(h.body[-1]) for h in sending.handlers] != ["raise"]
    ):
        found.append("적기가 발행의 바로 앞이 아니다")
    tree = ast.parse(source)
    ended = _function(source, "always_ends.decorate.ended")
    tries = [n for n in ended.body if isinstance(n, ast.Try)]
    before = ended.body[: ended.body.index(tries[0])] if tries else ended.body
    claimed = "object.__setattr__(event, _CLAIMED, True)"
    if _awaits(*before) or claimed not in " ".join(map(ast.unparse, before)):
        found.append("맡기가 첫 기다림의 앞이 아니다")
    kinds = [
        ast.unparse(h.type) if h.type else ""
        for n in ast.walk(tree)
        if isinstance(n, ast.Try)
        for h in n.handlers
    ]
    if sorted(kinds) != ["Exception"] * 3 + ["asyncio.CancelledError"]:
        found.append(f"받는 예외: {kinds}")
    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and _awaits(*node.finalbody):
            found.append("finally에 기다림이 있다")
    cut = [
        h
        for t in tries
        for h in t.handlers
        if ast.unparse(h.type or ended) == "asyncio.CancelledError"
    ]
    if not cut or ast.unparse(cut[0].body[-1]) != "raise":
        found.append("취소를 다시 올리지 않는다")
    return found


def entrust_sites(sources: dict[str, str]) -> list[tuple[str, str]]:
    """끝을 남에게 맡기는 (파일, 함수)."""
    return [
        (path, owner)
        for path, source in sources.items()
        if "entrust" in source
        for node, owner in _walk(ast.parse(source))
        if (isinstance(node, ast.Attribute) and node.attr == "entrust")
        or (isinstance(node, ast.Constant) and node.value == "entrust")
    ]


def handed_sites(sources: dict[str, str]) -> list[tuple[str, str]]:
    """「증권사에 넘겼다」의 표지를 쓰는 (파일, 함수)."""
    return [
        (path, owner)
        for path, source in sources.items()
        if ".handed" in source
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Attribute)
        and node.attr == "handed"
        and not isinstance(node.ctx, ast.Load)
    ]


# ── 지금의 소스 ──


def test_every_request_has_one_known_set_of_receivers() -> None:
    found = {r for r in receivers(_sources()) if r[0] in REQUESTS}
    assert found == RECEIVERS


def test_every_subscription_of_the_gateway_is_classified() -> None:
    assert unclassified(_sources()[_GATEWAY]) == set()


def test_the_executor_uses_the_device_for_its_only_subscription() -> None:
    source = _sources()[_VIRTUAL]
    assert unclassified(source, "VirtualExecutor") == set()
    assert receivers({_VIRTUAL: source}) == {
        ("OrderApprovedEvent", _VIRTUAL, "_on_order_approved")
    }


def test_a_recorded_fill_is_marked_where_the_record_answers() -> None:
    sources = _sources()
    assert settlements(sources[_VIRTUAL]) == []
    assert {p for p, s in sources.items() if ".settled()" in s} >= {_VIRTUAL}
    assert ".settled()" not in sources[_GATEWAY]
    assert waits_before_the_record(sources[_APPLIER]) == [
        "run_to_end(self._record_direct(trade))"
    ]


def committed_right_after_the_transaction(source: str) -> bool:
    """커밋을 적는 문장이 기록의 트랜잭션의 바로 다음이고 그 안에 다른 것이 없다."""
    record = _function(source, "FillApplier._record_direct")
    [block] = [
        n
        for n in ast.walk(record)
        if isinstance(n, ast.With)
        and "_keeping_the_commit(trade)" in ast.unparse(n.items[0])
    ]
    kinds = [type(s) for s in block.body]
    return kinds == [ast.AsyncWith, ast.Expr] and (
        ast.unparse(block.body[1]) == "committed.append(True)"
    )


def test_a_committed_fill_is_marked_right_after_the_transaction() -> None:
    assert committed_right_after_the_transaction(_sources()[_APPLIER])
    line = "                committed.append(True)\n"
    late = _edited(_APPLIER, line, f"                self._warm()\n{line}")
    assert not committed_right_after_the_transaction(late)


def test_the_end_is_told_only_through_the_ending() -> None:
    source = _sources()[_GATEWAY]
    assert told_directly(source) == []
    assert loose_ends(source) == []
    assert told_directly(_sources()[_VIRTUAL]) == []
    assert loose_ends(_sources()[_VIRTUAL]) == []


def test_a_request_is_left_only_at_the_named_places() -> None:
    assert leaves(_sources()[_GATEWAY]) == LEAVES
    assert leaves(_sources()[_VIRTUAL]) == EXECUTOR_LEAVES
    users = {p for p, s in _sources().items() if ".leave()" in s}
    assert users == {_GATEWAY, _VIRTUAL}


def test_the_claim_is_written_only_by_the_device() -> None:
    assert claim_sites(_sources()) == {
        (_ENDING, "<module>"),
        (_ENDING, "Ending.leave"),
        (_ENDING, "always_ends.decorate.ended"),
    }


def test_the_device_keeps_its_shape() -> None:
    assert device_faults(_sources()[_ENDING]) == []


def test_a_refusal_waits_first_for_the_end() -> None:
    assert first_waits(_sources()[_GATEWAY]) == FIRST_WAITS


def test_an_order_is_handed_over_in_one_place() -> None:
    assert handed_sites(_sources()) == [(_GATEWAY, "APIGateway._place")]


def test_only_the_cancel_entrusts_its_end() -> None:
    """그 갈래의 꼴은 ``test_cancel_confirm_sites`` 가 본다."""
    assert entrust_sites(_sources()) == [(_GATEWAY, "APIGateway._on_order_cancel")]


def test_the_executor_runs_before_the_gateway() -> None:
    """맡기의 규칙 위의 둘째 잠금이다. 뒤집히면 가상 주문이 체결 대신 실패한다."""
    call = "OrderApprovedEvent, self._on_order_approved, priority=50"
    assert call in " ".join(_sources()[_GATEWAY].split())
    assert VirtualExecutor._ORDER_APPROVED_PRIORITY > 50
    assert "priority=self._ORDER_APPROVED_PRIORITY" in _sources()[_VIRTUAL]
    assert SHARED == {OrderApprovedEvent}


def test_the_handlers_keep_their_names() -> None:
    for name in GUARDS:
        method = getattr(gateway_module.APIGateway, name)
        assert method.__qualname__ == f"APIGateway.{name}"
        assert method.__doc__


async def test_only_an_end_of_the_request_can_be_told() -> None:
    event = OrderModifyEvent(account_id="acc", order_id="o")
    bus = EventBus()
    ending = Ending(bus, event, OrderModifyEvent)
    for other in (event, NotificationEvent(level="info", title="t", message="m")):
        with pytest.raises(TypeError):
            await ending.tell(other)
    assert bus.get_history() == []
    assert not ending.over


def test_the_spec_lists_the_same_ends() -> None:
    text = (Path(__file__).resolve().parents[3] / _SPEC).read_text(encoding="utf-8")
    [start] = [
        n for n, x in enumerate(text.splitlines()) if x.startswith("| 요청 | 끝")
    ]
    rows = text.splitlines()[start + 2 : start + 2 + len(ENDS)]
    written = {
        request.strip(" `"): tuple(e.strip(" `") for e in ends.split(","))
        for _, request, ends, *_ in (row.split("|") for row in rows)
    }
    assert written == {
        request.__name__: tuple(e.__name__ for e in ends)
        for request, ends in ENDS.items()
    }


# ── 대조군 ──


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "                if cut.__cause__ is None:\n"
            "                    ending.settled()\n",
            "                if cut.__cause__ is not None:\n"
            "                    ending.settled()\n",
        ),
        (
            "            ending.settled()\n            if not recorded:",
            "            if not recorded:",
        ),
        (
            "            await applier.publish_direct(",
            "            ending.settled()\n            await applier.publish_direct(",
        ),
    ],
    ids=["cause_ignored", "answer_ignored", "marked_again"],
)
def test_control_a_moved_settlement_is_caught(old: str, new: str) -> None:
    assert settlements(_edited(_VIRTUAL, old, new)) != []


def test_control_a_wait_before_the_record_is_caught() -> None:
    line = "        return await run_to_end(self._record_direct(trade))\n"
    source = _edited(_APPLIER, line, f"        await self._warm()\n{line}")
    assert len(waits_before_the_record(source)) == 2


def test_control_an_executor_without_the_device_is_caught() -> None:
    guard = "    @always_ends(OrderApprovedEvent, _refuse_order)\n"
    source = _edited(_VIRTUAL, guard, "")
    assert unclassified(source, "VirtualExecutor") != set()


def _edited(path: str, old: str, new: str) -> str:
    return _changed(path, old, new)[path]


@pytest.mark.parametrize("handler", sorted(GUARDS))
def test_control_a_handler_without_the_device_is_caught(handler: str) -> None:
    source = _edited(_GATEWAY, f"    @{GUARDS[handler]}\n", "")
    assert {name for _, name in unclassified(source)} == {handler}


def test_control_a_new_subscription_is_caught() -> None:
    line = '        self._running = True\n        logger.info("APIGateway 시작")\n'
    more = "        self._eventbus.subscribe(OrderCancelEvent, self._on_order_filled)\n"
    source = _edited(_GATEWAY, line, more + line)
    assert unclassified(source) == {("OrderCancelEvent", "_on_order_filled")}


def test_control_an_end_put_straight_on_the_bus_is_caught() -> None:
    line = "            await ending.tell(submitted)\n"
    source = _edited(
        _GATEWAY, line, "            await self._eventbus.publish(submitted)\n"
    )
    assert told_directly(source) == [("APIGateway._publish_submitted", "submitted")]
    line = "            await self._fail_cancel(event, ending, str(e))\n"
    source = _edited(_GATEWAY, line, "            OrderCancelFailedEvent()\n")
    assert loose_ends(source) == [
        ("APIGateway._on_order_cancel", "OrderCancelFailedEvent")
    ]


def test_control_another_leave_is_caught() -> None:
    line = '        exch, record = "KRX", None\n'
    source = _edited(_GATEWAY, line, f"        ending.leave()\n{line}")
    assert leaves(source) != LEAVES


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "        self.told = end\n        try:\n"
            "            await self._eventbus.publish(end)\n",
            "        try:\n            await self._eventbus.publish(end)\n"
            "            self.told = end\n",
        ),
        (
            "                object.__setattr__(event, _CLAIMED, True)\n",
            "                await asyncio.sleep(0)\n"
            "                object.__setattr__(event, _CLAIMED, True)\n",
        ),
        (
            "            except Exception as error:\n",
            "            except BaseException as error:\n",
        ),
        (
            "                raise\n\n        return ended\n",
            "                return\n\n        return ended\n",
        ),
        (
            "                raise\n\n        return ended\n",
            "                raise\n            finally:\n"
            "                await asyncio.sleep(0)\n\n        return ended\n",
        ),
    ],
    ids=["told_late", "claimed_late", "base_exception", "swallowed", "finally"],
)
def test_control_a_changed_device_is_caught(old: str, new: str) -> None:
    assert len(device_faults(_edited(_ENDING, old, new))) == 1


def test_control_a_refusal_that_looks_something_up_is_caught() -> None:
    line = (
        "        cut = isinstance(error, asyncio.CancelledError)\n"
        "        await self._fail_cancel("
    )
    source = _edited(
        _GATEWAY, line, f"        await self._order_tracker.get('o')\n{line}"
    )
    assert first_waits(source) != FIRST_WAITS


@pytest.mark.parametrize("way", ["ending.entrust()", "getattr(ending, 'entrust')()"])
def test_control_another_entrust_is_caught(way: str) -> None:
    line = "                submit.answered = True\n"
    changed = _changed(_GATEWAY, line, f"{line}                {way}\n")
    at = (_GATEWAY, "APIGateway._on_order_approved")
    assert at in entrust_sites(changed)


def test_control_another_mark_of_the_handover_is_caught() -> None:
    line = "                submit.answered = True\n"
    changed = _changed(_GATEWAY, line, f"{line}                submit.handed = False\n")
    assert len(handed_sites(changed)) == 2
