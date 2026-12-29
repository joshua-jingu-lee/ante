"""정정한 주문의 번호의 규칙이 기대는 사실을 소스에서 잠근다 (#3946).

- 증권사로 번호를 보내는 자리는 둘이고, 추적의 지금 기록이나 적기가 준 번호를 보낸다.
- 번호로 주문을 찾는 문장은 추적기에만 있고 한 조각을 나눠 쓴다.
- 번호의 표에 쓰는 함수, 모름의 행을 지우는 자리는 닫힌 목록이다.
- 번호의 행과 메모리를 함께 바꾸는 일은 끊기지 않는 한 덩어리(``_saved``,
  ``_apply_whole``) 안에서만 한다. 메모리를 바꾸는 자리는 닫힌 표다.
- 모르는 주문을 뒤로 보내는 자리는 정지의 셋이다.
"""

from __future__ import annotations

import ast
import inspect
import re
from typing import get_type_hints

from ante.broker.base import BrokerAdapter
from ante.broker.kis_overseas import KISOverseasAdapter
from ante.broker.registry import BROKER_REGISTRY
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Sources,
    _sources,
)

GATEWAY, TRACKER = "gateway/gateway.py", "trade/order_tracker.py"
APPLIER = "trade/fill_applier.py"
MIGRATION = "db/versions/v010_order_broker_numbers.py"
MODIFY = "APIGateway._on_order_modify"

SENT = {
    ((GATEWAY, "APIGateway.cancel_order"), "record.broker_order_id"),
    ((GATEWAY, MODIFY), "modify.departing()"),
}
WRITERS = {
    (TRACKER, "OrderTracker._add_numbers"): "INSERT",
    (TRACKER, "OrderTracker._settle_number"): "DELETE UPDATE",
    (TRACKER, "OrderTracker.drop_modify.write"): "DELETE",
    (TRACKER, "OrderTracker.record_number_fill"): "UPDATE",
    (MIGRATION, "migrate"): "INSERT",
}
CALLERS = {
    "begin_modify": {(GATEWAY, "APIGateway._begin_modify")},
    "finish_modify": {(GATEWAY, "APIGateway._finish_modify")},
    "drop_modify": {(GATEWAY, "APIGateway._end_modify")},
    "adopt_numbers": {(APPLIER, "FillApplier._apply_locked")},
    "record_number_fill": {(APPLIER, "FillApplier._apply_locked")},
    "settle_numbers": {
        (GATEWAY, "APIGateway._ask_number"),
        ("broker/fill_scheduler.py", "FillReconcileScheduler._ask_numbers"),
    },
}
LAST = {
    ("bot/executor.py", "BotEffects._cancel_orders"),
    ("bot/leftover_orders.py", "LeftoverOrders._sweep"),
    ("bot/manager.py", "BotManager._sweep_account"),
}
CLEAR = {"False", "doubtful & (not isinstance(e, ModifyNotAppliedError))"}
"넘긴 정정이 들어가지 않은 것이 분명해지는 갈래."


MEMORY = ("_open_cache", "_modifying", "_unknown_since", "_old_answers", "_held")
"추적기가 열린 주문과 물음에 대해 메모리에 두는 것."
MIRRORS = ("_mirror", "_mirror_number", "_now_unknown", "mirror_adopted")

LUMPS: dict[str, str] = {
    "begin_modify": "적기",
    "finish_modify": "채우기",
    "drop_modify": "지우기",
    "_settle_by": "물음의 답으로 채우기와 옛 번호의 답의 기억",
    "open": "추적 기록의 저장과 제출 기록의 지움(#2998)",
}
"행을 적고 메모리에 옮기는 추적기의 길. 모두 ``_saved`` 를 지난다."

HELD: dict[str, str] = {
    "__init__": "처음",
    "_warm_open_cache": "기동: 읽은 뒤 기다림 없이 옮긴다",
    "open": "덩어리의 옮기기",
    "_evict_open_cache": "끝난 주문을 뺀다. 기다림이 없다",
    "mirror_fill_to_cache": "``_apply_whole`` 안에서 부른다",
    "hold_fill": "메모리만 바꾼다: 보류를 건다(#3903)",
    "release_fill": "메모리만 바꾼다: 보류를 푼다(#3903)",
    "close_held": "``run_to_end`` 의 한 덩어리: 만료로 적고 보류를 지운다(#3903)",
    "_mirror": "덩어리의 옮기기가 부른다",
    "_mirror_number": "덩어리의 옮기기가 부른다",
    "_now_unknown": "덩어리의 옮기기가 부른다",
    "end_modify": "메모리만 바꾼다",
    "begin_modify": "덩어리의 옮기기",
    "_settle_by": "덩어리의 옮기기",
}
"메모리를 바꾸는 추적기의 함수 전부와, DB와 갈리지 않는 까닭."


def _tracker(sources: _Sources) -> dict[str, ast.AST]:
    [made] = [
        node
        for node in ast.parse(sources[TRACKER]).body
        if isinstance(node, ast.ClassDef) and node.name == "OrderTracker"
    ]
    return {
        node.name: node
        for node in made.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def changes_memory(sources: _Sources) -> set[str]:
    """메모리의 네 이름에 넣거나 지우거나 그 메서드를 부르는 함수."""
    found = set()
    for name, function in _tracker(sources).items():
        for node in ast.walk(function):
            if isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
                target: ast.AST = node.value
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                target = node
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr
                in ("add", "discard", "pop", "clear", "update", "setdefault")
            ):
                target = node.func.value
            else:
                continue
            if isinstance(target, ast.Attribute) and target.attr in MEMORY:
                found.add(name)
    return found


def outside_a_lump(sources: _Sources) -> list[tuple[str, str]]:
    """한 덩어리의 밖에서 메모리에 옮기거나 번호의 트랜잭션을 여는 자리."""
    found = []
    for name, function in _tracker(sources).items():
        lumps = [
            node
            for node in ast.walk(function)
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "self._saved"
        ]
        handed = {ast.unparse(arg) for call in lumps for arg in call.args}
        inside = {
            id(node)
            for part in [
                *(arg for call in lumps for arg in call.args),
                *(
                    node
                    for node in ast.walk(function)
                    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
                    and node.name in handed
                ),
            ]
            for node in ast.walk(part)
        }
        for node in ast.walk(function):
            if not isinstance(node, ast.Call) or id(node) in inside:
                continue
            called = ast.unparse(node.func)
            mirrored = called.removeprefix("self.") in MIRRORS
            opened = called == "self._db.transaction"
            if (mirrored and name not in MIRRORS) or (
                opened and name not in ("_saved", "expire_stale")
            ):
                found.append((name, called))
    return found


def sent(sources: _Sources) -> set[tuple[tuple[str, str], str]]:
    """어댑터의 취소와 정정에 넘기는 번호."""
    return {
        (site, ast.unparse(node.args[0]))
        for site, node in _nodes({GATEWAY: sources[GATEWAY]})
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) in ("broker.cancel_order", "broker.modify_order")
    }


def writers(sources: _Sources) -> dict[tuple[str, str], str]:
    """번호의 표에 쓰는 문장이 있는 함수와 그 종류."""
    found: dict[tuple[str, str], set[str]] = {}
    for site, node in _nodes(sources):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            verbs = re.findall(
                r"\b(INSERT|UPDATE|DELETE)\b[A-Z ]*\border_broker_numbers", node.value
            )
            if verbs:
                found.setdefault(site, set()).update(verbs)
    return {site: " ".join(sorted(verbs)) for site, verbs in found.items()}


ORDER_NUMBER = "LTRIM(TRIM(broker_order_id), '0')"
"``order_number_key`` 와 같은 꼴의 SQL 식(#3903)."


def raw_lookups(sources: _Sources) -> set[tuple[str, str]]:
    """번호를 받은 글자 그대로 조건에 쓰는 문장의 자리."""
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.search(r"\b(WHERE|AND|OR)\s+[\w.]*broker_order_id\s*(=|IN)", node.value)
    }


def lookups(sources: _Sources) -> set[tuple[str, str]]:
    """번호를 조건으로 주문을 고르는 문장의 자리(번호의 행 하나를 고치는 것은 뺀다)."""
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "SELECT" in node.value
        and f"{ORDER_NUMBER} = ?" in node.value
    }


def callers(sources: _Sources, name: str) -> set[tuple[str, str]]:
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == name
    }


def put_last(sources: _Sources) -> set[tuple[str, str]]:
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) == "sorted"
        and any("number_unknown" in ast.unparse(k.value) for k in node.keywords)
    }


def cleared(sources: _Sources) -> set[str]:
    """정정의 처리기가 ``doubtful`` 에 넣는 값."""
    found = set()
    for site, node in _nodes({GATEWAY: sources[GATEWAY]}):
        if site != (GATEWAY, MODIFY):
            continue
        if isinstance(node, ast.Assign) and "doubtful" in ast.unparse(node.targets[0]):
            found.add(ast.unparse(node.value))
        if isinstance(node, ast.AugAssign) and "doubtful" in ast.unparse(node.target):
            found.add(f"doubtful & ({ast.unparse(node.value)})")
    return found


def test_only_two_places_send_a_number() -> None:
    assert sent(_sources()) == SENT
    assert callers(_sources(), "cancel_order") >= {(GATEWAY, "APIGateway.cancel_order")}


def test_the_rows_are_written_in_a_closed_list() -> None:
    assert writers(_sources()) == WRITERS
    for name, places in CALLERS.items():
        assert callers(_sources(), name) == places, name


def test_an_order_is_looked_up_by_its_number_in_one_place() -> None:
    """모두 견주는 꼴로 찾는다. 번호의 행의 누적을 적는 문장도 같다(#3903)."""
    assert lookups(_sources()) == {(TRACKER, "")}
    assert raw_lookups(_sources()) == set()


def test_only_a_clear_answer_drops_the_unknown() -> None:
    assert cleared(_sources()) == CLEAR


def test_the_rows_and_the_memory_change_in_one_lump() -> None:
    sources = _sources()
    assert changes_memory(sources) == HELD.keys()
    assert outside_a_lump(sources) == []
    lumps = {name for (_, name) in _within(callers(sources, "_saved"))}
    assert lumps == LUMPS.keys()
    whole = {(APPLIER, "FillApplier._apply_whole")}
    assert callers(sources, "mirror_adopted") == whole
    assert callers(sources, "_apply_locked") == whole
    assert callers(sources, "_apply_whole") == {
        (APPLIER, "FillApplier.apply_cumulative")
    }
    assert "run_to_end(whole())" in sources[TRACKER]
    assert "await run_to_end(\n                self._apply_whole(" in sources[APPLIER]


def _within(sites: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """둘러싼 메서드의 이름만 남긴다."""
    return {(path, scope.split(".")[1]) for path, scope in sites}


def test_the_stops_put_the_unknown_last() -> None:
    assert put_last(_sources()) == LAST


def test_every_adapter_answers_a_modify_with_a_number() -> None:
    adapters = {BrokerAdapter, KISOverseasAdapter, *BROKER_REGISTRY.values()}
    for adapter in adapters:
        assert get_type_hints(adapter.modify_order)["return"] == str | None, adapter
        assert inspect.iscoroutinefunction(adapter.living_orders)


# ── 대조군 ──


def test_control_another_number_or_a_wider_drop_is_found() -> None:
    changed = _changed(GATEWAY, "modify.departing(),", "record.broker_order_id,")
    assert sent(changed) != SENT
    wider = _changed(
        GATEWAY,
        "modify.doubtful &= not isinstance(e, ModifyNotAppliedError)",
        "modify.doubtful &= not isinstance(e, Exception)",
    )
    assert cleared(wider) != CLEAR
    split = _changed(
        TRACKER,
        "        return await self._saved(\n            lambda: self._settle_number",
        "        self._mirror_number(order_id, number, True)\n"
        "        return await self._saved(\n            lambda: self._settle_number",
    )
    assert outside_a_lump(split) == [("finish_modify", "self._mirror_number")]
    another = dict(_sources())
    another[TRACKER] = another[TRACKER].replace(
        "    async def mark_terminal(",
        "    async def _again(self, order_id: str) -> None:\n"
        "        async with self._db.transaction():\n"
        "            await self._numbers(order_id)\n"
        "        self._old_answers.pop(order_id, None)\n\n"
        "    async def mark_terminal(",
    )
    assert outside_a_lump(another) == [("_again", "self._db.transaction")]
    assert changes_memory(another) != HELD.keys()
    unsorted = _changed(
        "bot/manager.py", "sorted(records, key=lambda r: r.number_unknown)", "records"
    )
    assert put_last(unsorted) != LAST
