"""체결의 반영이 온전한 통보만 받는다는 것이 기대는 자리를 소스에서 잠근다 (#3903).

- 반영을 부르는 자리는 둘이고 ``FillReport`` 를 넘긴다.
- 주문번호의 앞의 0을 떼는 코드는 하나다.
- 보류를 걸고 푸는 자리는 닫힌 목록이고, 걸고 푼 뒤에 반영하고, 그 뒤에 만료한다.
- 등록된 어댑터와 해외 어댑터의 이력의 행은 필수의 칸을 모두 싣는다.

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 달라지는지 본다.
"""

from __future__ import annotations

import ast
import inspect
from collections import Counter
from pathlib import Path
from typing import NamedTuple

from ante.broker.kis_overseas import KISOverseasAdapter
from ante.broker.registry import BROKER_REGISTRY
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)
from tests.unit.contracts.test_stop_limit_watch_sites import history_rows

POLLER, TRACKER = "broker/fill_scheduler.py", "trade/order_tracker.py"
TAKE = (POLLER, "FillReconcileScheduler._take")
FALLBACK = (POLLER, "FillReconcileScheduler._apply_position_fallback")
HOLD = (POLLER, "FillReconcileScheduler._hold")
LET_GO = (POLLER, "FillReconcileScheduler._let_go")
UNLOOKED = (POLLER, "FillReconcileScheduler._hold_unlooked")
UNSEEN = (POLLER, "FillReconcileScheduler._hold_unseen")
DAY = (POLLER, "FillReconcileScheduler._ask_held_day")
REQUIRED = {
    "order_id",
    "symbol",
    "side",
    "quantity",
    "filled_quantity",
    "price",
    "timestamp",
}
INNER = {"unread", "order_price"}


TRACKED = "OrderTracker"
CLOSABLE, MIRROR, RELEASE, CLOSE = (
    (TRACKER, f"{TRACKED}.{name}")
    for name in ("closable", "mirror_fill_to_cache", "release_fill", "close_held.whole")
)
WHOLE = ("trade/fill_applier.py", "FillApplier._apply_whole")


class Life(NamedTuple):
    """보류를 걸거나 푸는 자리 하나. 뒤의 둘은 잠그는 테스트이거나 까닭이다."""

    what: str
    commit: str
    failing: str
    rebooted: str


LIVES = (
    Life(
        "행의 분류가 건다(_take)",
        "없음",
        "test_a_held_row_that_fails_to_be_read_makes_nothing",
        "test_a_hold_is_made_again_by_the_first_poll",
    ),
    Life(
        "반영의 견줌이 건다(_take)",
        "반영하지 않는다",
        "test_the_mismatch_of_the_applier_holds",
        "test_a_hold_is_made_again_by_the_first_poll",
    ),
    Life(
        "메우기가 평균가를 모른다(_apply_position_fallback)",
        "반영하지 않는다",
        "test_a_backfill_without_an_average_is_held",
        "test_a_backfill_without_an_average_is_held",
    ),
    Life(
        "봇의 삭제가 지난 주문을 건다(closable)",
        "없음",
        "test_a_failed_close_is_finished_by_the_second_delete",
        "test_a_stop_in_the_middle_of_a_delete_holds_nothing_again",
    ),
    Life(
        "보지 못한 채 창을 지난 끝난 주문을 건다(_hold_unlooked)",
        "없음",
        "test_a_day_never_seen_is_asked_until_it_is_answered",
        "test_a_day_past_the_watch_is_asked_after_a_reboot",
    ),
    Life(
        "온전한 이력에 없는 열린 주문을 건다(_hold_unseen)",
        "없음",
        "메모리만 바꿔 실패하지 않는다",
        "test_a_reboot_and_the_next_day_hold_it_before_it_expires",
    ),
    Life(
        "그 날의 온전한 답이 번호 없는 보류를 푼다(_ask_held_day)",
        "없음",
        "test_a_day_never_seen_is_asked_until_it_is_answered",
        "test_a_day_seen_without_a_fill_ends_the_hold",
    ),
    Life(
        "반영이 푼다(_apply_whole)",
        "뒤",
        "test_a_failed_fill_keeps_the_hold",
        "test_a_cancelled_hold_keeps_the_reservation_over_a_reboot",
    ),
    Life(
        "체결 0의 행이 푼다(_let_go)",
        "없음",
        "메모리만 바꿔 실패하지 않는다",
        "첫 폴이 같은 행을 보고 걸지 않는다",
    ),
    Life(
        "전량이 되면 지운다(mirror_fill_to_cache)",
        "뒤",
        "test_a_failed_fill_keeps_the_hold",
        "전량인 주문에는 걸지 않는다",
    ),
    Life(
        "삭제가 닫는다(close_held)",
        "뒤",
        "test_a_failed_close_is_finished_by_the_second_delete",
        "test_a_stop_in_the_middle_of_a_delete_holds_nothing_again",
    ),
)

MAKE, AWAITING, FILLS, READ, START = (
    (TRACKER, f"{TRACKED}.{name}")
    for name in (
        "hold_fill",
        "awaiting_settlement",
        "awaiting_fills",
        "held_fills",
        "__init__",
    )
)
HELD_USES = Counter(
    {
        (START, "self._held: Store"): 1,
        (MAKE, "self._held.setdefault"): 1,
        (RELEASE, "self._held.get"): 1,
        (RELEASE, "self._held.pop"): 1,
        (MIRROR, "self._held.get"): 1,
        (MIRROR, "self._held.pop"): 1,
        (CLOSE, "self._held.pop"): 1,
        (AWAITING, "self._held.keys"): 1,
        (FILLS, "self._held: Load"): 1,
        (READ, "self._held.values"): 1,
        (CLOSABLE, "self._held: Load"): 1,
    }
)
"추적기의 보류의 사전을 만지는 자리 전부와 그 꼴. 비우기와 다시 대입도 든다."


def held_uses(sources: _Sources) -> Counter[tuple[_Site, str]]:
    """추적기의 ``_held`` 가 나오는 자리와, 부르는 메서드나 읽기인지 쓰기인지."""
    found: Counter[tuple[_Site, str]] = Counter()
    for site, node in _nodes(sources):
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, ast.Attribute) or child.attr != "_held":
                continue
            owner = ast.unparse(child.value)
            if site[0] != TRACKER and "tracker" not in owner:
                continue
            outer = f"{owner}._held"
            if isinstance(node, ast.Attribute):
                outer = ast.unparse(node)
            elif isinstance(node, ast.Subscript):
                outer += f"[]: {type(node.ctx).__name__}"
            else:
                outer += f": {type(child.ctx).__name__}"
            found[(site, outer)] += 1
    return found


COMPARED: dict[_Site, str] = {
    ("core/fill_report.py", "FillReport.misfit"): (
        "종목(sent_symbol), 방향, 누적, 주문 수량. 빈 칸은 모름이라 견주지 않는다"
    ),
    ("core/fill_report.py", "FillReport.unsure"): (
        "주문 수량(sent_quantity). 빈 칸은 모름이라고 드러낸다"
    ),
    ("broker/fill_rows.py", "same_order"): (
        "종목(sent_symbol), 방향, 주문 수량(sent_quantity). 빈 칸은 같지 않다"
    ),
    ("trade/order_numbers.py", "fold_fills"): (
        "번호마다의 주문 수량과 낸 수량. 빈 수량은 겹친 것인지 모르는 것이다"
    ),
    ("broker/submission_match.py", "same_terms"): (
        "종목(sent_symbol), 방향, 주문 수량(sent_quantity), 지정가, "
        "조건 가격. ``None`` 은 모름이고 빈 글은 다르다"
    ),
}
"이력의 행의 칸을 추적한 주문의 값과 견주는 자리 전부와, 견주는 꼴과 빈 값의 뜻."
CELLS = {"symbol", "side", "quantity", "cumulative", "ordered_qty", "ordered"}
ROW_MODULES = (
    "core/fill_report.py",
    "broker/fill_rows.py",
    "broker/fill_scheduler.py",
    "broker/stop_limit_watch.py",
    "broker/submission_match.py",
    "broker/kis_overseas_end.py",
    "trade/fill_applier.py",
    "trade/order_numbers.py",
)


def comparisons(sources: _Sources) -> dict[_Site, list[str]]:
    """양쪽에 행이나 주문의 칸이 있는 견줌. 종목이 든 것은 그 글을 준다."""
    found: dict[_Site, list[str]] = {}
    for site, node in _nodes({path: sources[path] for path in ROW_MODULES}):
        if not isinstance(node, ast.Compare):
            continue
        sides = [node.left, *node.comparators]
        named = [
            {
                getattr(n, "attr", None) or getattr(n, "id", None)
                for n in ast.walk(side)
                if isinstance(n, ast.Attribute | ast.Name)
            }
            & CELLS
            for side in sides
        ]
        if sum(map(bool, named)) >= 2:
            found.setdefault(site, []).append(ast.unparse(node))
    return found


def raw_symbols(sources: _Sources) -> list[_Site]:
    """종목을 보낸 꼴로 바꾸지 않고 견주는 자리."""
    return [
        site
        for site, texts in comparisons(sources).items()
        for text in texts
        if text.count("symbol") > 2 * text.count("sent_symbol(")
        or ("symbol" in text and "sent_symbol(" not in text)
    ]


def calls(sources: _Sources, name: str) -> list[tuple[_Site, ast.Call]]:
    return [
        (site, node)
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).rsplit(".", 1)[-1] == name
    ]


def sites(sources: _Sources, name: str) -> list[_Site]:
    return sorted(site for site, _ in calls(sources, name))


def in_order(sources: _Sources, site: _Site, *names: str) -> bool:
    """그 함수 안의 첫 호출들이 그 차례인지."""
    lines = [
        min(node.lineno for where, node in calls(sources, name) if where == site)
        for name in names
    ]
    return lines == sorted(lines)


def strippers(sources: _Sources) -> list[_Site]:
    """앞의 0을 떼는 자리."""
    return [
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("lstrip", "strip")
        and any(isinstance(a, ast.Constant) and "0" in str(a.value) for a in node.args)
    ]


def test_only_a_report_reaches_the_applier() -> None:
    found = calls(_sources(), "apply_cumulative")
    assert sorted(site for site, _ in found) == [FALLBACK, TAKE]
    assert all(
        {"account_id", "report"} <= {k.arg for k in n.keywords} for _, n in found
    )
    made = [("broker/fill_rows.py", "read_fill"), FALLBACK]
    assert sites(_sources(), "FillReport") == made


def test_one_function_strips_the_zeros() -> None:
    assert strippers(_sources()) == [("core/fill_report.py", "order_number_key")]


def test_holds_are_made_and_let_go_in_a_closed_list() -> None:
    found = Counter(
        (name, site)
        for name in ("_hold", "hold_fill", "release_fill", "mark_held")
        for site in sites(_sources(), name)
    )
    assert found == Counter(
        {
            ("_hold", TAKE): 2,
            ("_hold", FALLBACK): 1,
            ("_hold", UNLOOKED): 1,
            ("_hold", UNSEEN): 1,
            ("hold_fill", HOLD): 1,
            ("hold_fill", CLOSABLE): 1,
            ("release_fill", LET_GO): 1,
            ("release_fill", DAY): 1,
            ("release_fill", WHOLE): 1,
        }
    )
    assert held_uses(_sources()) == HELD_USES
    named = "".join(
        (Path(__file__).parents[1] / f"test_{name}.py").read_text()
        for name in ("held_fill_lives", "held_fills", "unseen_orders_effects")
    )
    for life in LIVES:
        for cell in (life.failing, life.rebooted):
            assert cell.startswith("test_") is (f"async def {cell}(" in named), cell
    assert len(LIVES) == 11
    assert sites(_sources(), "_let_go") == [TAKE]
    assert sites(_sources(), "close_held") == [
        ("bot/executor.py", "BotEffects._refund"),
    ]


def test_every_comparison_with_the_order_is_listed() -> None:
    found = comparisons(_sources())
    assert found.keys() == COMPARED.keys()
    assert raw_symbols(_sources()) == []


def test_the_rows_are_sorted_and_held_before_any_fill_and_the_expiry() -> None:
    assert in_order(_sources(), TAKE, "_sort", "_hold", "_let_go", "apply_cumulative")
    assert in_order(_sources(), WHOLE, "_apply_locked", "release_fill")
    poll = (POLLER, "FillReconcileScheduler._poll")
    assert in_order(_sources(), poll, "_take", "_hold_unseen", "expire_stale")
    asked = [node.lineno for _, node in calls(_sources(), "_ask_held_day")]
    [expired] = [
        n.lineno for site, n in calls(_sources(), "expire_stale") if site == poll
    ]
    assert min(asked) < expired < max(asked)


def test_every_adapter_gives_the_required_columns() -> None:
    paths = {
        f"broker/{Path(inspect.getfile(cls)).name}"
        for cls in (*BROKER_REGISTRY.values(), KISOverseasAdapter)
    }
    kis = {"broker/kis.py", "broker/kis_overseas.py"}
    for path in paths:
        rows = history_rows(_sources(), path)
        if path == "broker/kis_overseas.py":
            [made] = [
                node
                for site, node in _nodes(_sources())
                if site == (path, "_history_record") and isinstance(node, ast.Return)
            ]
            given = {
                node.value
                for node in ast.walk(made)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            }
            assert given >= {"price", "timestamp"} | INNER
            continue
        [row] = rows
        assert row >= (REQUIRED | INNER if path in kis else REQUIRED), path


def test_control_a_hold_after_the_fill_is_found() -> None:
    line = "        self._let_go(rows, blocked)\n"
    later = "        return len(filled), filled, found.undated\n"
    moved = _changed(POLLER, line, "")
    moved[POLLER] = moved[POLLER].replace(later, line + later)
    assert not in_order(moved, TAKE, "_sort", "_hold", "_let_go", "apply_cumulative")


def test_control_every_way_to_empty_the_holds_is_found() -> None:
    line = "        numbers.pop(key, None)\n"
    for way in (
        "self._held.clear()",
        "del self._held[order_id]",
        "self._held = {}",
        "self._held[order_id] = {}",
        "self._held.update({})",
    ):
        edited = _changed(TRACKER, line, line + f"        {way}\n")
        assert held_uses(edited) != HELD_USES, way
    outside = _changed(
        POLLER,
        "        self._let_go(rows, blocked)\n",
        "        self._tracker._held.clear()\n",
    )
    assert (TAKE, "self._tracker._held.clear") in held_uses(outside)


def test_control_a_raw_comparison_is_found() -> None:
    raw = _changed("broker/fill_rows.py", "sent_symbol(order.symbol)", "order.symbol")
    raw["broker/fill_rows.py"] = raw["broker/fill_rows.py"].replace(
        'sent_symbol(row.symbol or "")', "row.symbol"
    )
    assert raw_symbols(raw) == [("broker/fill_rows.py", "same_order")]
    more = dict(_sources())
    more["trade/fill_applier.py"] += (
        "\n\ndef f(report, record):\n    return report.symbol == record.symbol\n"
    )
    assert ("trade/fill_applier.py", "f") in comparisons(more).keys() - COMPARED.keys()


RECONCILED = {
    (TRACKER, f"{TRACKED}._doubts_on"): [
        "sent_symbol(name.strip())",
        "sent_symbol(symbol.strip())",
    ],
    (TRACKER, f"{TRACKED}.rejudged"): ["sent_symbol(mark.symbol)"],
    ("trade/reconciler.py", "PositionReconciler.reconcile"): [
        "sent_symbol(mark.symbol)",
        "sent_symbol(mark.symbol)",
        "sent_symbol(symbol)",
        "sent_symbol(symbol)",
        "sent_symbol(symbol)",
    ],
    (TRACKER, f"{TRACKED}.renew"): ["sent_symbol(mark.symbol)"],
    (TRACKER, f"{TRACKED}.mirror_rested"): ["sent_symbol(symbol)"],
    (TRACKER, f"{TRACKED}._may_fill"): ["sent_symbol(o.symbol)", "sent_symbol(symbol)"],
    ("treasury/treasury.py", "Treasury._external_eval_now"): [
        "sent_symbol(s)",
        "sent_symbol(symbol)",
    ],
    ("broker/models.py", "without_repeats"): ["sent_symbol(r['symbol'])"],
    ("broker/models.py", "one_row_each"): [
        "sent_symbol(row['symbol'])",
        "sent_symbol(row['symbol'])",
    ],
    ("trade/reconciler.py", "_as_held"): [
        "sent_symbol(name)",
        "sent_symbol(name)",
        "sent_symbol(row['symbol'])",
        "sent_symbol(row['symbol'])",
    ],
}
"대사가 종목을 견주는 자리(#3958)와, 보낸 꼴로 바꾸는 식. 하나라도 원문이면 줄어든다."


def reconciled(sources: _Sources) -> dict[_Site, list[str]]:
    return {
        site: sorted(
            ast.unparse(call)
            for where, call in calls(sources, "sent_symbol")
            if where == site
        )
        for site in RECONCILED
    }


def test_the_reconcile_compares_symbols_as_they_are_sent() -> None:
    assert reconciled(_sources()) == RECONCILED
    for path, old, new in (
        (TRACKER, "sent_symbol(name.strip())", "name.strip()"),
        ("broker/models.py", 'sent_symbol(r["symbol"])', 'r["symbol"]'),
    ):
        assert reconciled(_changed(path, old, new)) != RECONCILED


def test_control_a_second_stripper_is_found() -> None:
    extra = dict(_sources())
    extra["new.py"] = "def f(n):\n    return n.lstrip('0')\n"
    assert len(strippers(extra)) == 2
