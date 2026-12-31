"""보낸 취소의 확인을 누가 기다리고 누가 보는지를 소스에서 잠근다 (#3965).

- 확인을 기다리는 자리는 관리자의 ``_confirmed`` 하나이고, 부르는 것은 실행기의 취소가
  ``wait`` 일 때뿐이다. ``wait`` 가 참인 것은 삭제의 단계뿐이다.
- 취소의 출구는 이벤트를 내기 앞에 확인이 맡고 있는지를 보고, 그 사이에 기다림이 없다.
- 「확인하지 못한 적이 있다」는 확인의 ``_end`` 하나가 적고 관리자의 물음 하나가 읽는다.
- 확인을 관리자에 잇는 자리는 서버의 조립 하나다.
- 정지가 만난 것을 적는 자리는 출구 하나이고 다시 취소와 삭제는 적지 않는다. 읽는
  자리는 회차 하나이고 회차의 처음에 적힌 것만 본다. 그 회차가 보내지 않은 취소가 그
  계좌에 나가 있거나 확인을 기다리면(만난 것 자신도 든다) 남은 것을 모두 넘긴다.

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
ROUND = "src/ante/bot/leftover_orders.py"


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
    asked = [i for i, s in enumerate(shown) if "self.waits(record" in s]
    sent = [i for i, s in enumerate(shown) if ".publish(event)" in s]
    if len(asked) != 1 or len(sent) != 1:
        return ["묻지 않는다"]
    if asked[0] > sent[0]:
        return ["낸 뒤에 묻는다"]
    return ["사이에 기다린다"] * bool(_awaits(*tried.body[asked[0] : sent[0]]))


def met_faults(sources: dict[str, str]) -> list[str]:
    """정지가 만난 취소를 다음 회차가 한 번 다시 보내는 꼴 가운데 서지 않는 것."""
    found = []
    if readers(sources, "met") != [
        (ROUND, "LeftoverOrders._send_met"),
        (ROUND, "LeftoverOrders._sweep"),
        (MANAGER, "BotManager.__init__"),
        (MANAGER, "BotManager._request_cancel"),
        (MANAGER, "BotManager.waits"),
    ]:
        found.append("적고 읽는 자리")
    leaves = ast.unparse(_function(sources[MANAGER], "BotManager._request_cancel"))
    if "if self.waits(record, note=not retry and (not wait)):" not in leaves or callers(
        sources, "waits"
    ) != [
        (ROUND, "LeftoverOrders._again"),
        (MANAGER, "BotManager._request_cancel"),
    ]:
        found.append("출구의 갈래")
    counted = ast.unparse(_function(sources[ROUND], "LeftoverOrders._again"))
    if (
        "mine |= set() if manager.waits(record) else {record.order_id}\n"
        "    outcome = await manager.recancel("
        not in counted
        or counted.count("mine") != 2
    ):
        found.append("이 회차가 보낸 것")
    forced = [
        owner
        for source in (sources[ROUND], sources[MANAGER])
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.keyword)
        and node.arg == "met"
        and isinstance(node.value, ast.Constant)
    ]
    if forced != ["LeftoverOrders._send_met"]:
        found.append(f"다시 보내는 자리: {forced}")
    body = ast.unparse(_function(sources[ROUND], "LeftoverOrders._sweep"))
    sends = ast.unparse(_function(sources[ROUND], "LeftoverOrders._send_met"))
    if not body.index("before = [") < body.index("get_open_orders(") or (
        "for record in [r for r in before if met.get(r.order_id) is r]:\n"
        "        mine = set[str]().union(*seen.values())\n"
        "        if self._manager.confirming(record.account_id, mine):\n"
        "            return\n" not in sends
    ):
        found.append("회차의 처음에 적힌 것")
    return found


def test_only_what_a_halt_met_is_sent_again_while_waiting() -> None:
    assert met_faults(_sources()) == []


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
            "            if self.waits(record, note=not retry and not wait):\n",
            "            if self._confirm is None:\n",
        ),
        (
            '                return "sent"\n            self.met',
            '                return "sent"\n            await asyncio.sleep(0)\n'
            "            self.met",
        ),
    ],
    ids=["unasked", "late"],
)
def test_control_a_changed_exit_is_caught(old: str, new: str) -> None:
    assert len(exit_faults(_changed(MANAGER, old, new)[MANAGER])) == 1


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (MANAGER, "note=not retry and not wait", "note=not retry"),
        (
            ROUND,
            "            if self._manager.confirming(record.account_id, mine):\n",
            "            if self._manager.confirming(record.account_id, mine) and 0:\n",
        ),
        (
            ROUND,
            "        mine |= set() if manager.waits(record) else {record.order_id}\n",
            "        mine |= {record.order_id, *([0] * manager.waits(record))}\n",
        ),
        (ROUND, "if met.get(r.order_id) is r]:", "]:"),
        (
            MANAGER,
            "    def may_hand(self, account_id: str) -> bool:\n",
            "    def _other(self) -> object:\n        return self.met\n\n"
            "    def may_hand(self, account_id: str) -> bool:\n",
        ),
    ],
    ids=["delete", "others", "held", "again", "reader"],
)
def test_control_a_wider_repeat_is_caught(path: str, old: str, new: str) -> None:
    assert len(met_faults(_changed(path, old, new))) == 1
