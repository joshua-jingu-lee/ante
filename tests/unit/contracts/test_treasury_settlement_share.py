"""「정산을 기다리는 몫」을 읽고 남기는 자리가 기대는 사실을 잠그는 구조 테스트 (#3847).

- **자리**: 예약을 푸는 함수는 ``RELEASES`` 의 다섯이다. 그 가운데 둘은 몫을, 하나는
  주문이 닫혔는지를 ``ASKS`` 의 자리에서 다시 묻는다. 실전의 봇의 삭제는 봇의 매수마다
  몫을 묻고(차례는 ``test_treasury_budget_writes.py`` 가 본다), 가상의 일괄 정산은 묻지
  않는다.
- **봇의 주문**: 삭제는 추적 기록으로 봇의 매수를 찾는다. 실전의 체결은 추적 기록이 있는
  주문의 것만 기록되고, 추적 기록은 지워지지 않으며 봇과 방향이 바뀌지 않는다.
- **차례**: 묻는 자리는 모두 트랜잭션 안이다. 예약의 항목을 읽는 것과 메모리를 바꾸는
  것은 마지막 물음의 뒤이고, 바꾸기 시작한 뒤 끝날 때까지 기다림이 없다.
- **비용**: 몫과 정산은 같은 함수로 비용을 센다. 몫은 추적기의 발행 대기와 멱등 표를
  쓰기 연결로 읽은 것만 기다린다.
- **가상**: 일괄 정산이 묻지 않는 까닭이다. 가상 체결을 기록하는 자리는 하나이고 거래의
  ID는 주문의 ID만으로 정해져, 한 주문에 둘째 체결의 행이 생기지 않는다.
- **배선**: 조립은 체결의 반영, 추적기, 발행 대기, Treasury에 같은 ``Database`` 를 준다.
  쓰기 잠금이 같아야 읽은 뒤 풀기까지 새 체결이 끼지 못한다.

알려진 한계: 이름과 줄의 차례로 본다. 뒤쪽 대조군은 실제 소스를 고쳐 판정이 달라지는지
본다.
"""

from __future__ import annotations

import ast
import re

import pytest

from tests.unit.contracts.test_broker_departures import (
    _MAIN,
    _MANAGER,
    _called,
    _changed,
    _function,
    _sources,
    _walk,
)
from tests.unit.contracts.test_treasury_in_submission import EXPECTED_DROPS

_APPLIER = "src/ante/trade/fill_applier.py"
_TREASURY = "src/ante/treasury/treasury.py"
_TREASURIES = "src/ante/treasury/manager.py"
_VIRTUAL = "src/ante/bot/providers/virtual.py"

RELEASES = {
    f"Treasury.{name}"
    for name in (
        "_release",
        "_release_bot_reservations",
        "_release_budget",
        "_settle_buy_fill",
        "_settle_buy_full_fill",
    )
}
ASKS = {
    "Treasury._release": "_awaiting_cost",
    "Treasury._release_bot_reservations": "_order_still_open",
    "Treasury._settle_fill": "_others_cost",
}
"트랜잭션 안에서 다시 묻는 함수와 그 물음."
SETTLES = ("_apply_fill_settlement", "_settle_buy_fill", "_settle_buy_full_fill")
"``_settle_fill`` 의 메모리의 변경. 코루틴이 아니다."
CHANGES = {
    "budget.reserved",
    "budget.available",
    "self._reservations.pop",
    "self._released.discard",
    "self._apply_fill_settlement",
    "self._recount",
}
ENTRIES = {
    "self._reservations.pop",
    "self._reservations.get",
    "self.get_reservations",
}
SHARED_DB = {"FillApplier", "FillOutbox", "OrderTracker", "TreasuryManager"}


def asks(sources: dict[str, str]) -> set[tuple[str, str, str]]:
    """몫이나 발행 대기의 행을 묻는 (파일, 함수, 물음)."""
    names = ("_awaiting_cost", "_others_cost", "awaiting_fills", "unpublished_fills")
    return {
        (path, owner, node.attr)
        for path, source in sources.items()
        if any(name in source for name in names)
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and node.attr in names
    }


def transaction_of(source: str, name: str) -> ast.AsyncWith:
    """그 함수의 하나뿐인 트랜잭션."""
    [block] = [
        node
        for node in ast.walk(_function(source, name))
        if isinstance(node, ast.AsyncWith)
        and ast.unparse(node.items[0].context_expr) == "self._db.transaction()"
    ]
    return block


def order_in_transaction(source: str, name: str) -> list[str]:
    """트랜잭션 안의 물음, 항목의 읽기, 메모리의 변경, 그 밖의 기다림의 차례."""
    block = transaction_of(source, name)
    found: list[tuple[int, int, str]] = []
    for node in ast.walk(block):
        text = ast.unparse(node.func) if isinstance(node, ast.Call) else ""
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            text = ast.unparse(node)
        kinds = [
            ("wait", isinstance(node, ast.Await) and not _asked(node.value, name)),
            ("ask", _asked(node, name)),
            ("entry", text in ENTRIES),
            ("change", text in CHANGES),
        ]
        found += [
            (node.lineno, node.col_offset, kind)  # type: ignore[attr-defined]
            for kind, seen in kinds
            if seen
        ]
    kinds_in_order = [kind for *_, kind in sorted(found)]
    return [
        kind
        for at, kind in enumerate(kinds_in_order)
        if at == 0 or kinds_in_order[at - 1] != kind
    ]


def _asked(node: ast.AST, name: str) -> bool:
    return _called(node) == ASKS[name]


def changed_after_the_last_answer(source: str, name: str) -> bool:
    """항목의 읽기와 변경이 마지막 물음 뒤이고, 변경이 기다림으로 끊기지 않는다."""
    order = order_in_transaction(source, name)
    if "ask" not in order or "change" not in order:
        return False
    last = len(order) - 1 - order[::-1].index("ask")
    changes = [i for i, kind in enumerate(order) if kind == "change"]
    entries = [i for i, kind in enumerate(order) if kind == "entry"]
    first, end = min(changes), max(changes)
    return (
        last < min(first, *entries)
        and "wait" not in order[last:end]
        and not any(
            isinstance(_function(source, f"Treasury.{part}"), ast.AsyncFunctionDef)
            for part in SETTLES
        )
    )


def cost_callers(source: str) -> list[str]:
    """체결의 비용을 세는 함수를 부르는 자리."""
    return sorted(
        owner
        for node, owner in _walk(ast.parse(source))
        if _called(node) == "_fill_cost"
    )


def awaited_by_the_share(source: str) -> list[str]:
    return sorted(
        ast.unparse(node.value.func)  # type: ignore[attr-defined]
        for node in ast.walk(_function(source, "Treasury._awaiting_cost"))
        if isinstance(node, ast.Await)
    )


def virtual_fills(sources: dict[str, str]) -> list[tuple[str, str]]:
    """가상 체결을 기록하는 자리."""
    return [
        (path, owner)
        for path, source in sources.items()
        if "apply_direct_fill" in source
        for node, owner in _walk(ast.parse(source))
        if _called(node) == "apply_direct_fill"
    ]


def virtual_trade_id(source: str) -> str:
    """가상 체결의 거래의 ID를 정하는 식."""
    [found] = [
        ast.unparse(keyword.value)
        for node in ast.walk(_function(source, "FillApplier.apply_direct_fill"))
        if isinstance(node, ast.Call) and _called(node) == "TradeRecord"
        for keyword in node.keywords
        if keyword.arg == "trade_id"
    ]
    return found


def recorders(sources: dict[str, str]) -> set[tuple[str, str]]:
    """체결의 행을 발행 대기에 넣는 (파일, 함수)."""
    return {
        (path, owner)
        for path, source in sources.items()
        if "enqueue" in source
        for node, owner in _walk(ast.parse(source))
        if _called(node) == "enqueue"
    }


def tracker_changes(sources: dict[str, str]) -> set[str]:
    """추적 기록의 행을 지우거나 그 봇과 방향과 계좌를 바꾸는 문장."""
    texts = {
        " ".join(node.value.split())
        for source in sources.values()
        if "order_tracker" in source
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    return {
        text
        for text in texts
        if re.search(r"DELETE FROM order_tracker\b", text)
        or re.search(
            r"UPDATE order_tracker SET(?:(?! WHERE ).)*\b(?:bot_id|side|account_id) =",
            text,
        )
    }


def databases(sources: dict[str, str]) -> dict[str, set[str]]:
    """조립이 만드는 것마다 넘긴 ``Database``."""
    found: dict[str, set[str]] = {}
    for path, names in ((_MAIN, SHARED_DB), (_TREASURIES, {"Treasury"})):
        for node, _ in _walk(ast.parse(sources[path])):
            if isinstance(node, ast.Call) and _called(node) in names:
                given = {k.arg: ast.unparse(k.value) for k in node.keywords}
                found.setdefault(_called(node), set()).add(given.get("db", ""))
    return found


EXPECTED_ASKS = {
    (_TREASURY, "Treasury._release", "_awaiting_cost"),
    (_TREASURY, "Treasury._bot_awaiting_cost", "_awaiting_cost"),
    (_TREASURY, "Treasury._others_cost", "_awaiting_cost"),
    (_TREASURY, "Treasury._settle_fill", "_others_cost"),
    (_TREASURY, "Treasury._awaiting_cost", "awaiting_fills"),
    (
        "src/ante/trade/order_tracker.py",
        "OrderTracker.awaiting_fills",
        "unpublished_fills",
    ),
}
EXPECTED_DATABASES = {
    **{name: {"s.db"} for name in SHARED_DB},
    "Treasury": {"self._db"},
}
TRADE_ID = "uuid.uuid5(_VIRTUAL_TRADE_NAMESPACE, f'virtual:{order_id}')"


# ── 지금의 소스 ──


def test_the_functions_that_free_a_reservation_are_these_five() -> None:
    not_freeing = {"Treasury._restore_reservation", "Treasury.load_from_db"}
    assert {owner for _, owner in EXPECTED_DROPS} - not_freeing == RELEASES


def test_the_share_is_asked_here_and_nowhere_else() -> None:
    assert asks(_sources()) == EXPECTED_ASKS


@pytest.mark.parametrize("name", sorted(ASKS))
def test_memory_changes_at_once_after_the_last_answer(name: str) -> None:
    assert changed_after_the_last_answer(_sources()[_TREASURY], name)


def test_the_share_and_the_settlement_count_the_same_cost() -> None:
    source = _sources()[_TREASURY]
    assert cost_callers(source) == [
        "Treasury._awaiting_cost",
        "Treasury._settle_buy_fill",
    ]
    assert awaited_by_the_share(source) == [
        "self._db.execute_fetch_all",
        "self._order_tracker.awaiting_fills",
    ]


def test_a_virtual_order_has_only_one_fill() -> None:
    assert virtual_fills(_sources()) == [(_VIRTUAL, "VirtualExecutor._deliver")]
    assert virtual_trade_id(_sources()[_APPLIER]) == TRADE_ID


def test_a_live_fill_belongs_to_a_tracked_order_for_good() -> None:
    assert recorders(_sources()) == {
        (_APPLIER, "FillApplier._apply_locked"),
        (_APPLIER, "FillApplier._record_direct"),
    }
    assert tracker_changes(_sources()) == set()


def test_the_assembly_gives_them_one_database() -> None:
    assert databases(_sources()) == EXPECTED_DATABASES


# ── 대조군 ──


def test_control_another_reader_of_the_share_is_caught() -> None:
    sources = _sources()
    sources[_MANAGER] += "\n\nasync def _p(t):\n    await t.awaiting_fills('o')\n"
    assert asks(sources) != EXPECTED_ASKS


_ASK = "                awaiting = await self._awaiting_cost(order_id)\n"
_LOOK = (
    "                closed = [o for o in order_ids if not await "
    "self._order_still_open(o)]\n"
)
_NOW = "                current = self.get_reservations(bot_id)\n"


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        (
            "Treasury._release",
            _ASK,
            _ASK + "                await asyncio.sleep(0)\n",
        ),
        (
            "Treasury._release",
            "            async with self._db.transaction():\n" + _ASK,
            _ASK.removeprefix("    ")
            + "            async with self._db.transaction():\n",
        ),
        (
            "Treasury._release",
            _ASK,
            "                self._reservations.get(order_id)\n" + _ASK,
        ),
        ("Treasury._release_bot_reservations", _LOOK + _NOW, _NOW + _LOOK),
        (
            "Treasury._release_bot_reservations",
            _LOOK,
            "                closed = list(order_ids)\n",
        ),
        (
            "Treasury._release_bot_reservations",
            "                    budget.available += total\n",
            "                    await asyncio.sleep(0)\n"
            "                    budget.available += total\n",
        ),
        (
            "Treasury._settle_fill",
            "                before = replace(budget)\n                reservation_",
            "                await asyncio.sleep(0)\n"
            "                before = replace(budget)\n                reservation_",
        ),
        (
            "Treasury._settle_fill",
            "    def _apply_fill_settlement(",
            "    async def _apply_fill_settlement(",
        ),
    ],
    ids=[
        "wait after the share",
        "share outside",
        "entry before the share",
        "entry before the look",
        "no second look",
        "wait inside the change",
        "wait after the settlement asks",
        "settlement that waits",
    ],
)
def test_control_a_stale_change_is_caught(name: str, old: str, new: str) -> None:
    edited = _changed(_TREASURY, old, new)[_TREASURY]
    assert not changed_after_the_last_answer(edited, name)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("sum(_fill_cost(f) for f", "sum(f.quantity * f.price for f"),
        (
            "actual_cost = _fill_cost(event)",
            "actual_cost = event.quantity * event.price",
        ),
    ],
    ids=["share", "settlement"],
)
def test_control_another_cost_is_caught(old: str, new: str) -> None:
    edited = _changed(_TREASURY, old, new)[_TREASURY]
    assert cost_callers(edited) != cost_callers(_sources()[_TREASURY])


def test_control_a_share_read_from_the_reader_is_caught() -> None:
    old = "        settled = await self._db.execute_fetch_all("
    edited = _changed(_TREASURY, old, old.replace("execute_", ""))[_TREASURY]
    assert "self._db.execute_fetch_all" not in awaited_by_the_share(edited)


def test_control_a_second_virtual_fill_is_caught() -> None:
    sources = _sources()
    sources[_MANAGER] += "\n\nasync def _p(a):\n    await a.apply_direct_fill()\n"
    assert len(virtual_fills(sources)) == 2
    edited = _changed(
        _APPLIER, 'f"virtual:{order_id}"', 'f"virtual:{order_id}:{quantity}"'
    )
    assert virtual_trade_id(edited[_APPLIER]) != TRADE_ID


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM order_tracker WHERE status = 'expired'",
        "UPDATE order_tracker SET status = ?, bot_id = ? WHERE order_id = ?",
    ],
)
def test_control_a_tracked_order_that_leaves_its_bot_is_caught(sql: str) -> None:
    sources = _sources()
    sources[_MANAGER] += f"\n\nX = {sql!r}\n\nasync def _p(o):\n    await o.enqueue()\n"
    assert tracker_changes(sources) == {sql}
    assert (_MANAGER, "_p") in recorders(sources)


@pytest.mark.parametrize(
    ("path", "old"),
    [
        (_MAIN, "OrderTracker(\n        db=s.db,"),
        (_MAIN, "FillOutbox(db=s.db)"),
        (
            _TREASURIES,
            "            db=self._db,\n            eventbus=self._eventbus,\n",
        ),
    ],
    ids=["tracker", "outbox", "treasury"],
)
def test_control_another_database_is_caught(path: str, old: str) -> None:
    other = old.replace("s.db", "other").replace("self._db", "other")
    assert databases(_changed(path, old, other)) != EXPECTED_DATABASES
