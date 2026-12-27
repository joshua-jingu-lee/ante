"""정지와 만료의 회수가 기대는 「정산의 발행을 기다린다」를 잠그는 구조 테스트 (#3829).

- **생김**: 체결의 거래를 만드는 자리는 ``FillApplier`` 의 두 함수뿐이다. 실전의
  반영에서 추적 기록의 갱신과 발행 대기의 행은 한 트랜잭션 블록에 있다(가상의 것은
  ``test_virtual_fill_writes.py`` 가 본다).
- **지워짐**: 발행됨으로 적는 문장은 ``EXPECTED_MARKS`` 의 둘에만 있고, 그 둘을 부르는
  함수에는 그 줄보다 앞에 발행을 기다리는 줄이 있다. 줄의 차례만 본다 — 발행이 실패해도
  발행됨으로 적는 것은 여기서 보이지 않고 동작 테스트가 잡는다. 행을 지우는 문장은 없다.
- **읽음**: ``awaiting_settlement`` 를 읽는 자리는 ``EXPECTED_READS`` 의 넷이다. 정지의
  판정은 추적기를 읽은 뒤에, 만료의 회수는 예약의 항목을 읽기 전에 읽는다. 삭제의 몫은
  환수의 쓰기 트랜잭션 안에서 읽는다(``test_treasury_budget_writes.py``).
- **배선**: 조립은 추적기와 체결 반영과 퍼블리셔에 같은 발행 대기를, 자금 관리에 그
  추적기를 넘긴다. 빠지면 빈 집합으로 읽힌다.

알려진 한계: 이름으로 본다. 뒤쪽 대조군은 실제 소스를 고쳐 판정이 달라지는지 본다.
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

_APPLIER = "src/ante/trade/fill_applier.py"
_OUTBOX = "src/ante/trade/fill_outbox.py"
_TRACKER = "src/ante/trade/order_tracker.py"
_TREASURY = "src/ante/treasury/treasury.py"

EXPECTED_FILLS = [
    (_APPLIER, "FillApplier._apply_locked"),
    (_APPLIER, "FillApplier.apply_direct_fill"),
]
EXPECTED_MARKS = [
    (_OUTBOX, "FillOutbox.mark_key_published"),
    (_OUTBOX, "FillOutbox.mark_published"),
]
EXPECTED_MARKERS = [
    (_APPLIER, "FillApplier.publish_direct", "self._eventbus.publish"),
    (_OUTBOX, "FillOutboxPublisher._drain", "self._publish_row"),
]
"발행됨으로 적는 (파일, 함수, 그 앞에서 기다린 발행)."
EXPECTED_READS = [
    (_TRACKER, "OrderTracker.buys_awaiting_settlement"),
    (_TRACKER, "OrderTracker.expire_stale"),
    (_TREASURY, "Treasury._order_still_open"),
    (_TREASURY, "Treasury._release_expired_reservations"),
]
EXPECTED_WIRING = [
    ("FillApplier", "s.fill_outbox", "s.order_tracker"),
    ("FillOutbox", "", ""),
    ("FillOutboxPublisher", "s.fill_outbox", ""),
    ("OrderTracker", "s.fill_outbox", ""),
    ("TreasuryManager", "", "s.order_tracker"),
]
"조립이 만드는 것마다의 (이름, ``outbox``, ``order_tracker``)."
_CHANGES_ROWS = re.compile(
    r"(UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+fill_outbox\b", re.I
)


def fills(sources: dict[str, str]) -> list[tuple[str, str]]:
    """체결의 거래 기록을 만드는 (파일, 함수)."""
    return sorted(
        (path, owner)
        for path, source in sources.items()
        if "TradeRecord(" in source
        for node, owner in _walk(ast.parse(source))
        if _called(node) == "TradeRecord"
        and isinstance(node, ast.Call)
        and any(
            keyword.arg == "status" and ast.unparse(keyword.value).endswith("FILLED")
            for keyword in node.keywords
        )
    )


def recorded_together(source: str) -> bool:
    """실전의 반영의 하나뿐인 트랜잭션이 추적 기록을 갱신하고 발행 대기의 행을 쓴다."""
    function = _function(source, "FillApplier._apply_locked")
    whole = [_called(node) for node in ast.walk(function)]
    blocks = [
        [_called(inner) for inner in ast.walk(node)]
        for node in ast.walk(function)
        if isinstance(node, ast.AsyncWith)
        and ast.unparse(node.items[0].context_expr) == "self._db.transaction()"
    ]
    return len(blocks) == 1 and all(
        whole.count(name) == blocks[0].count(name) == 1
        for name in ("record_fill", "enqueue")
    )


def row_changes(sources: dict[str, str]) -> list[tuple[str, str]]:
    """발행 대기의 행을 고치거나 지우는 문장이 있는 (파일, 함수)."""
    return sorted(
        (path, owner)
        for path, source in sources.items()
        if "fill_outbox" in source
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _CHANGES_ROWS.search(node.value)
    )


def markers(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """발행됨으로 적는 것을 부르는 (파일, 함수, 앞줄에서 기다린 발행). 없으면 빈 글."""
    found = []
    for path, source in sources.items():
        if "mark_published" not in source and "mark_key_published" not in source:
            continue
        for node, owner in _walk(ast.parse(source)):
            if _called(node) in ("mark_published", "mark_key_published"):
                sent = [
                    ast.unparse(before.value.func)
                    for before in ast.walk(_function(source, owner))
                    if isinstance(before, ast.Await)
                    and isinstance(before.value, ast.Call)
                    and _called(before.value) in ("publish", "_publish_row")
                    and before.lineno < node.lineno  # type: ignore[attr-defined]
                ]
                found.append((path, owner, " ".join(sent)))
    return sorted(found)


def reads(sources: dict[str, str]) -> list[tuple[str, str]]:
    """``awaiting_settlement`` 의 이름이 부르든 넘기든 나오는 (파일, 함수)."""
    return sorted(
        (path, owner)
        for path, source in sources.items()
        if "awaiting_settlement" in source
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and node.attr == "awaiting_settlement"
    )


def order_of(source: str, function: str) -> list[str]:
    """그 함수가 추적기와 발행 대기와 예약의 항목을 읽는 차례."""
    names = {
        "self._order_tracker.get": "tracker",
        "tracker.get": "tracker",
        "self._order_tracker.awaiting_settlement": "awaiting",
        "tracker.awaiting_settlement": "awaiting",
        "self._reservations.get": "entry",
        "self.release_reservation": "release",
    }
    calls = [
        node
        for node in ast.walk(_function(source, function))
        if isinstance(node, ast.Call) and ast.unparse(node.func) in names
    ]
    calls.sort(key=lambda node: (node.lineno, node.col_offset))
    return [names[ast.unparse(node.func)] for node in calls]


def wiring(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """``main`` 이 만드는 것마다의 (이름, 넘긴 발행 대기, 넘긴 추적기)."""
    names = {name for name, *_ in EXPECTED_WIRING}
    found = []
    for node, _ in _walk(ast.parse(sources[_MAIN])):
        if isinstance(node, ast.Call) and _called(node) in names:
            given = {k.arg: ast.unparse(k.value) for k in node.keywords}
            found.append(
                (_called(node), given.get("outbox", ""), given.get("order_tracker", ""))
            )
    return sorted(found)


STOP = "Treasury._order_still_open"
EXPIRY = "Treasury._release_expired_reservations"
EXPECTED_ORDER = {
    STOP: ["tracker", "awaiting"],
    EXPIRY: ["tracker", "awaiting", "entry", "release"],
}


# ── 지금의 소스 ──


def test_a_fill_is_recorded_only_with_its_row() -> None:
    assert fills(_sources()) == EXPECTED_FILLS
    assert recorded_together(_sources()[_APPLIER])


def test_a_row_leaves_only_after_its_publish() -> None:
    assert row_changes(_sources()) == EXPECTED_MARKS
    assert markers(_sources()) == EXPECTED_MARKERS


def test_it_is_read_here_and_in_this_order() -> None:
    assert reads(_sources()) == EXPECTED_READS
    for function, expected in EXPECTED_ORDER.items():
        assert order_of(_sources()[_TREASURY], function) == expected


def test_the_assembly_shares_one_outbox() -> None:
    assert wiring(_sources()) == EXPECTED_WIRING


# ── 대조군 ──


def test_control_another_fill_is_caught() -> None:
    sources = _sources()
    sources[_MANAGER] += "\n\ndef _p():\n    TradeRecord(status=TradeStatus.FILLED)\n"
    assert fills(sources) != EXPECTED_FILLS


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "                if self._outbox is not None:\n"
            "                    fill_dedup_key = make_fill_dedup_key(\n",
            "            if True:\n                if self._outbox is not None:\n"
            "                    fill_dedup_key = make_fill_dedup_key(\n",
        ),
        (
            "                result = await self._tracker.record_fill(\n",
            "                pass\n            async with self._db.transaction():\n"
            "                result = await self._tracker.record_fill(\n",
        ),
    ],
    ids=["row outside", "two transactions"],
)
def test_control_a_fill_apart_from_its_row_is_caught(old: str, new: str) -> None:
    assert not recorded_together(_changed(_APPLIER, old, new)[_APPLIER])


@pytest.mark.parametrize(
    "sql", ["UPDATE fill_outbox SET published = 1", "DELETE FROM fill_outbox"]
)
def test_control_another_change_of_the_rows_is_caught(sql: str) -> None:
    sources = _sources()
    sources[_MANAGER] += f"\n\nasync def _p(db):\n    await db.execute('{sql}')\n"
    assert row_changes(sources) != EXPECTED_MARKS


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (
            _APPLIER,
            "        await self._eventbus.publish(event)\n        if self._outbox",
            "        if self._outbox",
        ),
        (
            _OUTBOX,
            "                        await self._publish_row(row)\n",
            "                        asyncio.create_task(self._publish_row(row))\n",
        ),
    ],
    ids=["direct", "drain"],
)
def test_control_a_mark_before_the_publish_is_caught(
    path: str, old: str, new: str
) -> None:
    assert markers(_changed(path, old, new)) != EXPECTED_MARKERS


def test_control_another_reader_is_caught() -> None:
    sources = _sources()
    sources[_MANAGER] += "\n\nasync def _p(t):\n    await t.awaiting_settlement()\n"
    assert reads(sources) != EXPECTED_READS


@pytest.mark.parametrize(
    ("function", "old", "new"),
    [
        (
            STOP,
            "            record = await self._order_tracker.get(order_id)\n"
            "            if record",
            "            await self._order_tracker.awaiting_settlement()\n"
            "            record = await self._order_tracker.get(order_id)\n"
            "            if record",
        ),
        (
            STOP,
            "            return order_id in await "
            "self._order_tracker.awaiting_settlement()\n",
            "            return False\n",
        ),
        (
            EXPIRY,
            "                if order_id in await tracker.awaiting_settlement():\n"
            "                    continue\n"
            "                entry = self._reservations.get(order_id)\n",
            "                entry = self._reservations.get(order_id)\n"
            "                if order_id in await tracker.awaiting_settlement():\n"
            "                    continue\n",
        ),
    ],
    ids=["read before the tracker", "not read", "share read first"],
)
def test_control_another_order_is_caught(function: str, old: str, new: str) -> None:
    edited = _changed(_TREASURY, old, new)[_TREASURY]
    assert order_of(edited, function) != EXPECTED_ORDER[function]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "        db=s.db,\n        outbox=s.fill_outbox,\n        day_zone=",
            "        db=s.db,\n        day_zone=",
        ),
        (
            "        outbox=s.fill_outbox,\n        publisher=",
            "        outbox=FillOutbox(db=s.db),\n        publisher=",
        ),
        (
            "        eventbus=s.eventbus,\n        order_tracker=s.order_tracker,\n"
            "        runtime_readiness=s.runtime_readiness,\n    )\n    accounts",
            "        eventbus=s.eventbus,\n    )\n    accounts",
        ),
    ],
    ids=["tracker without it", "another outbox", "treasury without the tracker"],
)
def test_control_another_wiring_is_caught(old: str, new: str) -> None:
    assert wiring(_changed(_MAIN, old, new)) != EXPECTED_WIRING
