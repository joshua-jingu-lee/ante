"""접수 여부를 모르는 주문이 막는지를 한 함수로 묻는다 (#3945, 스펙 18 4.8절).

- 대사와 매수의 관문(``doubts``), 미복구 매수 가드, 메우기, 자금, 봇의 정지가
  부르는 함수는 하나이고, 부르는 자리와 넘기는 때는 닫힌 목록이다.
- 그 함수의 재료(``sending``, ``unknown``, ``left``)를 직접 읽는 자리도 닫힌 목록이다.
- ``FillDoubt`` 의 값마다 네 읽는 쪽의 답이 스펙의 표에 있다.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from ante.trade.order_tracker import FillDoubt
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

STORE, TRACKER = "trade/order_submissions.py", "trade/order_tracker.py"
ENGINE, POLLER = "rule/engine.py", "broker/fill_scheduler.py"
ENDS = "broker/unanswered_orders.py"
MONEY = "treasury/treasury.py"
EXECUTOR = "bot/executor.py"
SPEC = "docs/specs/broker-adapter/18-fill-recovery.md"
ASKED: dict[_Site, str] = {
    (TRACKER, "OrderTracker.doubts"): "account_id, stages",
    (ENGINE, "RuleEngine._check_unrecovered_buy_guard"): (
        "self._account_id, (Stage.UNKNOWN,)"
    ),
    (POLLER, "FillReconcileScheduler._unanswered_buys"): "self._account_id, Stage",
    (TRACKER, "OrderTracker.may_live"): "account_id, Stage",
    (
        EXECUTOR,
        "BotEffects._orders_now",
    ): "bot.config.account_id, (SubmitStage.UNKNOWN,)",
}
"그 함수를 부르는 자리와 넘기는 것."
DOUBTS: dict[_Site, str] = {
    (TRACKER, "OrderTracker._doubts_on"): "account_id, Stage",
    (TRACKER, "OrderTracker.may_rest"): "account_id, Stage",
    (TRACKER, "OrderTracker.only_rested"): "account_id, Stage",
    (ENGINE, "RuleEngine._doubts"): "self._account_id",
}
"대사와 관문이 ``doubts`` 에 넘기는 것. 넘기지 않으면 모름만이다."
MATERIAL: set[tuple[_Site, str]] = {
    ((STORE, "OrderSubmissions.unanswered"), "sending"),
    ((STORE, "OrderSubmissions.unanswered"), "unknown"),
    ((STORE, "OrderSubmissions.unknown"), "left"),
    ((STORE, "OrderSubmissions.nameless"), "unknown"),
    ((POLLER, "FillReconcileScheduler._read_unseen"), "left"),
    ((ENDS, "UnansweredOrders.look"), "unknown"),
    ((ENDS, "UnansweredOrders._due"), "left"),
    ((ENDS, "UnansweredOrders._drop"), "left"),
    ((MONEY, "Treasury.initialize"), "left"),
    ((ENDS, "UnansweredOrders.settle"), "sending"),
    ((ENDS, "UnansweredOrders.settle"), "unknown"),
    ((ENDS, "UnansweredOrders.next_day"), "unknown"),
    ((POLLER, "FillReconcileScheduler._attach_today"), "unknown"),
    ((STORE, "OrderSubmissions.rivals"), "left"),
    ((STORE, "OrderSubmissions.rivals"), "sending"),
}
"""재료를 직접 읽는 자리: 그 함수, 모르는 주문의 알림과 끝,
자금의 기동(실패의 통보가 기록된 주문을 고른다)."""
ASKS = {"_may_live", "may_live", "unseen"}
RELEASES: dict[_Site, bool] = {
    (MONEY, "Treasury._on_order_cancelled"): True,
    (MONEY, "Treasury._on_order_failed"): True,
    (MONEY, "Treasury._release_expired_reservations"): True,
}
"""예약의 해제를 부르는 자리와, 살아 있을 수 있거나 체결을 아직 반영하지 않았는지를
앞에서 묻는가."""


def given(sources: _Sources, name: str) -> dict[_Site, str]:
    """그 메서드를 부르는 자리마다의 인자."""
    return {
        site: ", ".join(ast.unparse(arg) for arg in [*node.args, *node.keywords])
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == name
    }


def material(sources: _Sources) -> set[tuple[_Site, str]]:
    """제출 기록의 남은 것과 보내는 중인 것을 읽는 자리."""
    return {
        (site, node.func.attr)
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("sending", "unknown", "left")
    }


def test_the_six_readers_ask_one_function() -> None:
    sources = _sources()
    assert given(sources, "unanswered") == ASKED
    assert given(sources, "doubts") == DOUBTS
    assert material(sources) == MATERIAL
    readers = given(sources, "_unanswered_buys")
    assert set(readers) == {(POLLER, "FillReconcileScheduler._apply_position_fallback")}


def releases(sources: _Sources) -> dict[_Site, bool]:
    """``release_reservation`` 을 부르는 자리와, 그 앞의 줄에 물음이 있는가."""
    calls = [
        (site, node.func.attr, node.lineno)
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    ]
    return {
        site: any(s == site and n in ASKS and at < line for s, n, at in calls)
        for site, name, line in calls
        if name == "release_reservation"
    }


def test_the_money_asks_before_it_releases() -> None:
    sources = _sources()
    assert releases(sources) == RELEASES
    assert set(given(sources, "may_live")) == {
        (MONEY, "Treasury._may_live"),
        (MONEY, "Treasury._release_expired_reservations"),
    }
    assert set(given(sources, "_may_live")) == {
        (MONEY, "Treasury._on_order_failed"),
        (MONEY, "Treasury._order_still_open"),
    }
    asks = "        if not self._may_live(event.order_id):\n"
    frees = "            await self.release_reservation(event.bot_id, event.order_id)\n"
    assert releases(_changed(MONEY, asks, "        if True:\n")) != RELEASES
    old = "not tracker.submissions.unseen(event.order_id):\n"
    assert releases(_changed(MONEY, old + frees, "True:\n" + frees)) != RELEASES


def times_of_absence(sources: _Sources) -> set[str]:
    """``absent_at`` 이 든 견줌. 값이 있는가만 보면 ``None`` 과의 견줌뿐이다."""
    return {
        ast.unparse(node)
        for _, node in _nodes(sources)
        if isinstance(node, ast.Compare)
        and "absent_at" in ast.unparse(node)
        and not isinstance(node.ops[0], ast.In | ast.NotIn)
    }


def test_the_time_of_an_end_is_not_compared() -> None:
    """끝을 적은 때는 메모리와 표가 다를 수 있다. 폴의 날짜만 그 때를 읽는다."""
    assert times_of_absence(_sources()) == {
        "s.absent_at is None",
        "order.absent_at is None",
    }
    old = "if s.absent_at is None]"
    late = _changed(STORE, old, "if (s.absent_at or 'z') > s.submitted_at]")
    assert len(times_of_absence(late)) > 1
    assert times_of_absence(late) != times_of_absence(_sources())


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (
            ENGINE,
            "submissions.unanswered(self._account_id, (Stage.UNKNOWN,))",
            "submissions.unknown(self._account_id)",
        ),
        (
            POLLER,
            "self._tracker.submissions.unanswered(self._account_id, Stage)",
            "self._tracker.submissions.sending(self._account_id)",
        ),
    ],
)
def test_control_a_reader_with_its_own_judgment_is_found(
    path: str, old: str, new: str
) -> None:
    changed = _changed(path, old, new)
    assert given(changed, "unanswered") != ASKED
    assert material(changed) != MATERIAL


def answered(spec: str) -> dict[str, list[str]]:
    """스펙의 표가 답을 적은 까닭의 이름과, 줄마다의 네 답."""
    section = spec.split("### 4.8 ")[1].split("\n## ")[0]
    found: dict[str, list[str]] = {}
    for line in section.splitlines():
        if named := re.match(r"\| `([A-Z]+)`", line):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            assert len(cells) == 5 and all(cells), line
            found.setdefault(named[1], []).extend(cells[1:])
    return found


def test_every_doubt_has_the_answers_of_the_four_readers() -> None:
    spec = (Path(__file__).resolve().parents[3] / SPEC).read_text(encoding="utf-8")
    assert answered(spec).keys() == set(FillDoubt.__members__)
    without = "\n".join(li for li in spec.splitlines() if "| `UNSEEN`" not in li)
    assert answered(without).keys() != set(FillDoubt.__members__)
