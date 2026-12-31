"""스톱지정가의 감시가 기대는 자리를 소스에서 잠근다 (#3858).

- ``stop_limit`` 을 받는 등록된 어댑터의 이력의 행에는 네 칸이 있다.
- 감시를 부르는 자리는 폴의 하나이고 체결의 반영과 만료의 뒤다.
- 감시는 주문, 취소, 체결의 반영, 추적기의 쓰기를 부르지 않는다.
- 알림의 제목 넷은 감시의 모듈에 리터럴로 있다.
- 감시의 장 마감 시각은 계좌의 ``trading_hours_end`` 에서 읽지 않는다.
- 이력을 밖으로 내는 자리는 CLI와 IPC의 둘이고 둘 다 고르는 함수를 지난다.

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 달라지는지 본다.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from ante.broker.registry import BROKER_REGISTRY
from tests.unit._stop_limit_bench import ENDED, MISSING, PRICE, UNKNOWN
from tests.unit.contracts.test_notification_endings import _collect
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

WATCH, POLLER = "broker/stop_limit_watch.py", "broker/fill_scheduler.py"
FOUR = {"original_order_id", "stop_price", "rejected_quantity", "cancelled"}
POLL = (POLLER, "FillReconcileScheduler._poll")
ASK = (POLLER, "FillReconcileScheduler._ask")
STEP = (POLLER, "FillReconcileScheduler._watch_stop_limits")
TELL = (POLLER, "FillReconcileScheduler._tell_stop_limits")
JOINED = (POLLER, "FillReconcileScheduler._filled_since_start")
CLI = ("cli/commands/broker.py", "order_history._run_order_history")
ASSEMBLY = ("main.py", "_register_fill_scheduler_for_account")
CLOSE = "trading_hours_end"
GIVEN = {
    "broker",
    "order_tracker",
    "fill_applier",
    "account_id",
    "trade_service",
    "eventbus",
    "fallback_enabled",
    "instrument_service",
    "sync_interval",
    "previous",
    "treasury",
}
IPC = ("ipc/registry.py", "_handle_broker_order_history")


def _name(node: ast.AST) -> str:
    return ast.unparse(node).rsplit(".", 1)[-1]


def history_rows(sources: _Sources, path: str) -> list[set[str]]:
    """어댑터의 모듈에서 이력의 행을 만드는 사전의 칸."""
    found = []
    for (where, _), node in _nodes({path: sources[path]}):
        if where == path and isinstance(node, ast.Dict):
            keys = {
                k.value
                for k in node.keys
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            }
            if {"order_id", "timestamp"} <= keys:
                found.append(keys)
    return found


def stop_limit_modules() -> set[str]:
    return {
        f"broker/{Path(inspect.getfile(cls)).name}"
        for cls in BROKER_REGISTRY.values()
        if "stop_limit" in cls.accepted_order_types({"is_paper": False})
    }


def calls(sources: _Sources, name: str) -> list[tuple[_Site, int]]:
    return [
        (site, node.lineno)
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call) and _name(node.func) == name
    ]


def watched_last(sources: _Sources) -> bool:
    """폴의 감시가 하나이고 체결의 반영, fallback, 만료, 날짜의 기록의 뒤인지."""
    watch = calls(sources, "_watch_stop_limits")
    if [site for site, _ in watch] != [POLL]:
        return False
    before = [
        node.lineno
        for site, node in _nodes({POLLER: sources[POLLER]})
        if site == POLL
        and (
            (
                isinstance(node, ast.Call)
                and _name(node.func)
                in {"_take", "_apply_position_fallback", "expire_stale"}
            )
            or (
                isinstance(node, ast.Attribute)
                and node.attr == "_last_success_poll_date"
            )
        )
    ]
    return len(before) == 4 and max(before) < watch[0][1]


def reached(sources: _Sources) -> set[str]:
    """감시의 걸음이 폴러의 다른 부품에서 부르는 것."""
    return {
        ast.unparse(node.func)
        for site, node in _nodes({POLLER: sources[POLLER]})
        if site in (STEP, JOINED, TELL)
        and isinstance(node, ast.Call)
        and ast.unparse(node.func).startswith("self.")
    }


def imported(sources: _Sources, path: str) -> set[str]:
    """그 모듈이 실행 때 읽는 다른 ``ante`` 모듈."""
    tree = ast.parse(sources[path])
    return {
        node.module or ""
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("ante")
    }


def close_readers(sources: _Sources) -> set[_Site]:
    """감시, 폴러, 폴러의 조립에서 계좌의 거래 종료 시각을 이름이나 글자로 쓰는 자리."""
    places = {path: sources[path] for path in (WATCH, POLLER, ASSEMBLY[0])}
    return {
        site
        for site, node in _nodes(places)
        if (site[0] != ASSEMBLY[0] or site == ASSEMBLY)
        and CLOSE
        in {
            getattr(node, "attr", None),
            getattr(node, "id", None),
            getattr(node, "arg", None),
            getattr(node, "value", None),
        }
    }


def given_to_the_poller(sources: _Sources) -> list[tuple[_Site, set[str]]]:
    """폴러를 만드는 자리와 넘기는 인자의 이름. 이름 없는 인자는 그 글이다."""
    return [
        (
            site,
            {ast.unparse(arg) for arg in node.args}
            | {k.arg or ast.unparse(k.value) for k in node.keywords},
        )
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call) and _name(node.func) == "FillReconcileScheduler"
    ]


def test_every_adapter_that_takes_a_stop_limit_gives_the_four_columns() -> None:
    modules = stop_limit_modules()
    assert modules == {"broker/kis.py", "broker/mock.py"}
    for path in modules:
        (row,) = history_rows(_sources(), path)
        assert row >= FOUR


def test_the_watch_runs_once_at_the_end_of_a_poll() -> None:
    assert watched_last(_sources())
    for name in ("suspects", "judge"):
        assert [site for site, _ in calls(_sources(), name)] == [STEP]
    assert [site for site, _ in calls(_sources(), "remember")] == [TELL]
    tells = [site for site, _ in calls(_sources(), "_tell_stop_limits")]
    assert tells == [POLL, STEP]


def test_the_watch_only_reads() -> None:
    assert reached(_sources()) == {
        "self._logging_watch_failure",
        "self._tracker.lookup_order_id",
        "self._tracker.find_by_broker_order",
        "self._filled_since_start",
        "self._tell_stop_limits",
        "self._stop_limit_watch.suspects",
        "self._stop_limit_watch.judge",
        "self._stop_limit_watch.remember",
        "self._eventbus.publish",
    }
    assert imported(_sources(), WATCH) == {
        "ante.broker.submission_match",
        "ante.core.fill_report",
        "ante.eventbus.events",
    }
    waits = [
        node
        for _, node in _nodes({WATCH: _sources()[WATCH]})
        if isinstance(node, ast.Await | ast.AsyncFunctionDef)
    ]
    assert waits == []


def test_the_watch_does_not_read_the_close_from_the_account() -> None:
    """「15:30은 계좌의 ``trading_hours_end`` 에서 읽지 않는다」(adapter/18).

    도우미를 거친 값도 잡으려고 인자의 이름을 고정한다. 인자를 더하면 목록도 고친다.
    """
    assert close_readers(_sources()) == set()
    assert given_to_the_poller(_sources()) == [(ASSEMBLY, GIVEN)]


def test_the_four_titles_are_written_in_the_watch() -> None:
    titles = _collect({WATCH: _sources()[WATCH]})
    assert titles.problems == {UNKNOWN, PRICE, MISSING, ENDED}
    assert titles.sites == 4


def test_the_history_leaves_only_through_the_public_columns() -> None:
    sites = {site for site, _ in calls(_sources(), "get_order_history")}
    assert sites == {CLI, IPC, ASK}
    assert [site for site, _ in calls(_sources(), "public_order_history")] == [CLI, IPC]
    assert imported(_sources(), "contracts/order_history.py") == set()


# ── 대조군 ──


def test_a_row_without_a_column_is_found() -> None:
    line = '            "cancelled": fill.cancelled,\n'
    changed = _changed("broker/kis.py", line, "")
    (row,) = history_rows(changed, "broker/kis.py")
    assert FOUR - row == {"cancelled"}


def test_an_earlier_or_second_watch_is_found() -> None:
    old = "                applied += await self._apply_position_fallback()\n"
    again = "                await self._watch_stop_limits([], [], [])\n"
    assert not watched_last(_changed(POLLER, old, again + old))
    call = "        await self._watch_stop_limits(\n"
    moved = _changed(POLLER, call, "        await self._skip(\n")
    moved[POLLER] = moved[POLLER].replace(old, again + old)
    assert not watched_last(moved)


def test_a_write_from_the_watch_is_found() -> None:
    old = "                self._stop_limit_watch.remember(finding)\n"
    extra = '                await self._tracker.mark_terminal("x", "cancelled")\n'
    changed = _changed(POLLER, old, extra + old)
    assert "self._tracker.mark_terminal" in reached(changed)


def test_a_history_that_skips_the_choice_is_found() -> None:
    changed = _changed(
        "ipc/registry.py",
        '    return {"orders": public_order_history(rows)}\n',
        '    return {"orders": rows}\n',
    )
    assert [s for s, _ in calls(changed, "public_order_history")] == [CLI]


_CLOSE_LINE = "    return day.replace(hour=15, minute=30, tzinfo=_KST)\n"
_WATCH_LINE = "        self._stop_limit_watch = StopLimitWatch()\n"
_LAST_GIVEN = "        fallback_enabled=fallback_enabled,\n"
_MAKING = "    scheduler = FillReconcileScheduler(\n"


@pytest.mark.parametrize(
    ("path", "old", "new", "where"),
    [
        (
            WATCH,
            _CLOSE_LINE,
            "    return _at(day, order.trading_hours_end)\n",
            "_regular_close",
        ),
        (
            POLLER,
            _WATCH_LINE,
            '        self._close = getattr(broker, "trading_hours_end")\n'
            + _WATCH_LINE,
            "FillReconcileScheduler.__init__",
        ),
        (
            ASSEMBLY[0],
            _MAKING,
            "    close = account.trading_hours_end\n" + _MAKING,
            ASSEMBLY[1],
        ),
    ],
    ids=["watch", "poller", "assembly"],
)
def test_a_close_read_from_the_account_is_found(
    path: str, old: str, new: str, where: str
) -> None:
    assert close_readers(_changed(path, old, new)) == {(path, where)}


@pytest.mark.parametrize("extra", ["close=_close_of(account)", "**_more(account)"])
def test_another_thing_given_to_the_poller_is_found(extra: str) -> None:
    changed = _changed(ASSEMBLY[0], _LAST_GIVEN, f"{_LAST_GIVEN}        {extra},\n")
    [(site, given)] = given_to_the_poller(changed)
    assert site == ASSEMBLY
    assert len(given - GIVEN) == 1
