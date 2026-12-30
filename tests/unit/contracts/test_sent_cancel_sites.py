"""보낸 취소의 확인을 누가 기다리고 누가 보는지를 소스에서 잠근다 (#3965).

- 확인을 기다리는 자리는 관리자의 ``_confirmed`` 하나이고, 부르는 것은 실행기의 취소가
  ``wait`` 일 때뿐이다. ``wait`` 가 참인 것은 삭제의 단계뿐이다.
- 취소의 출구는 이벤트를 내기 앞에 확인이 맡고 있는지를 보고, 그 사이에 기다림이 없다.
- 「확인하지 못한 적이 있다」는 확인의 ``_end`` 하나가 적고 관리자의 물음 하나가 읽는다.
- 확인을 관리자에 잇는 자리는 서버의 조립 하나다.

뒤쪽 대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast

import pytest

from tests.unit.contracts.test_broker_departures import (
    _awaits,
    _called,
    _changed,
    _function,
    _sources,
    _walk,
)

MANAGER = "src/ante/bot/manager.py"
EXECUTOR = "src/ante/bot/executor.py"
CONFIRM = "src/ante/gateway/cancel_confirm.py"
MAIN = "src/ante/main.py"


def readers(sources: dict[str, str], name: str) -> list[tuple[str, str]]:
    """그 이름의 속성이나 글이 나오는 (파일, 함수)."""
    return sorted(
        {
            (path, owner)
            for path, source in sources.items()
            if name in source
            for node, owner in _walk(ast.parse(source))
            if (isinstance(node, ast.Attribute) and node.attr == name)
            or (isinstance(node, ast.Constant) and node.value == name)
        }
    )


def callers(sources: dict[str, str], name: str) -> list[tuple[str, str]]:
    return sorted(
        (path, owner)
        for path, source in sources.items()
        if name in source
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Call) and _called(node) == name
    )


def wait_faults(sources: dict[str, str]) -> list[str]:
    """확인을 기다리는 길의 꼴 가운데 서지 않는 것."""
    found = []
    waits = [
        site
        for site in callers(sources, "ended")
        if "_confirm.ended(" in ast.unparse(_function(sources[site[0]], site[1]))
    ]
    if waits != [(MANAGER, "BotManager._confirmed")]:
        found.append(f"기다리는 자리: {waits}")
    handed = readers(sources, "_confirmed")
    if handed != [(MANAGER, "BotManager._ports")]:
        found.append(f"넘기는 자리: {handed}")
    cancels = _function(sources[EXECUTOR], "BotEffects._cancel_orders")
    asks = [
        n
        for n in ast.walk(cancels)
        if isinstance(n, ast.If) and "confirmed(" in ast.unparse(n)
    ]
    if [ast.unparse(a.test).split(" and ")[0] for a in asks] != ["wait"]:
        found.append("삭제가 아니어도 기다린다")
    if any(
        isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id == "wait"
        for n in ast.walk(cancels)
    ):
        found.append("wait를 바꾼다")
    given = sorted(
        ast.unparse(node.args[0])
        for node, _ in _walk(ast.parse(sources[EXECUTOR]))
        if isinstance(node, ast.Call) and _called(node) == "_cancel_orders"
    )
    if given != ["False", "isinstance(step, DeleteStep)"]:
        found.append(f"기다리는 단계: {given}")
    return found


def exit_faults(source: str) -> list[str]:
    """취소의 출구가 맡긴 주문을 보고 내는 차례의 어긋남."""
    leaves = _function(source, "BotManager._request_cancel")
    [tried] = [n for n in leaves.body if isinstance(n, ast.Try)]
    shown = [ast.unparse(s) for s in tried.body]
    asked = [i for i, s in enumerate(shown) if "self._confirm.holds(order_id)" in s]
    sent = [i for i, s in enumerate(shown) if ".publish(event)" in s]
    if len(asked) != 1 or len(sent) != 1:
        return ["묻지 않는다"]
    if asked[0] > sent[0]:
        return ["낸 뒤에 묻는다"]
    return ["사이에 기다린다"] * bool(_awaits(*tried.body[asked[0] : sent[0]]))


def test_only_a_delete_waits_for_the_confirmation() -> None:
    assert wait_faults(_sources()) == []


def test_the_exit_looks_right_before_it_sends() -> None:
    assert exit_faults(_sources()[MANAGER]) == []


def test_the_memory_is_written_and_read_in_one_place() -> None:
    assert readers(_sources(), "ever_unconfirmed") == [
        (MANAGER, "BotManager.confirm_failed"),
        (CONFIRM, "CancelConfirm.__init__"),
        (CONFIRM, "CancelConfirm._end"),
    ]
    assert callers(_sources(), "confirm_failed") == [
        ("src/ante/bot/leftover_orders.py", "LeftoverOrders._again")
    ]


def test_the_server_hands_it_to_the_manager_once() -> None:
    assert callers(_sources(), "set_cancel_confirm") == [(MAIN, "_init_gateway")]


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (EXECUTOR, "        if wait and sent and (", "        if sent and ("),
        (EXECUTOR, "self._cancel_orders(False,", "self._cancel_orders(True,"),
        (
            EXECUTOR,
            "        began = clock.monotonic()\n",
            "        began = clock.monotonic()\n        wait = True\n",
        ),
        (
            MANAGER,
            "        cleanup = StopCleanup()\n        tracker =",
            "        cleanup = StopCleanup()\n"
            "        await self._confirm.ended([])\n        tracker =",
        ),
        (
            MANAGER,
            "        cleanup = StopCleanup()\n        tracker =",
            "        cleanup = StopCleanup()\n"
            "        await self._confirmed([], 1.0)\n        tracker =",
        ),
    ],
    ids=["stop", "fault", "forced", "sweep", "sweep_by_name"],
)
def test_control_another_wait_is_caught(path: str, old: str, new: str) -> None:
    assert len(wait_faults(_changed(path, old, new))) == 1


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "            if self._confirm is not None and "
            "self._confirm.holds(order_id):\n"
            '                return "sent"\n            event =',
            "            event =",
        ),
        (
            '                return "sent"\n            event =',
            '                return "sent"\n            await asyncio.sleep(0)\n'
            "            event =",
        ),
    ],
    ids=["unasked", "late"],
)
def test_control_a_changed_exit_is_caught(old: str, new: str) -> None:
    assert len(exit_faults(_changed(MANAGER, old, new)[MANAGER])) == 1
