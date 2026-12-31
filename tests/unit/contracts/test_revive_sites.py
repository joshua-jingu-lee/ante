"""되살린 주문의 한 규칙이 기대는 사실: 묻는 자리와 부르는 자리 (#3945).

행을 보기 전의 되살린 주문은 번호로 취소를 보내는 것 말고는 되살리지 않은 주문과 같다.
묻는 것은 ``OrderSubmissions.unseen`` 하나이고(끝낸 것은 ``lost``), 추적된 주문을
읽거나 끝내거나 그 예약을 만지는 자리는 모두 아래의 표에 있다. 규칙은
``docs/specs/broker-adapter/18-fill-recovery.md`` 4.7절과 4.8절이다.
"""

from __future__ import annotations

import ast

from tests.unit.contracts.test_order_type_definitions import (
    _nodes,
    _Site,
    _Sources,
    _sources,
)

STORE = "trade/order_submissions.py"
TRACKER = "trade/order_tracker.py"
MANAGER = "bot/manager.py"
EFFECTS = "bot/executor.py"
LEFTOVER = "bot/leftover_orders.py"
MAIN = "main.py"
POLLER = "broker/fill_scheduler.py"
ENDS = "broker/unanswered_orders.py"
MONEY = "treasury/treasury.py"
GATEWAY = "gateway/gateway.py"
ENGINE = "rule/engine.py"
CALLS: dict[str, set[_Site]] = {
    "revive": {(ENDS, "UnansweredOrders._revived")},
    "_revivable": {
        (TRACKER, "OrderTracker.revive"),
        (TRACKER, "OrderTracker.open.write"),
    },
    "revivable": {(TRACKER, "OrderTracker._revivable")},
    "_may_revive": {(TRACKER, "OrderTracker._revivable")},
    "may_revive": {
        (MANAGER, "BotManager.may_revive"),
        (MAIN, "_init_trading"),
    },
    "unmarked": {(MANAGER, "BotManager.may_revive")},
    "saw": {
        (POLLER, "FillReconcileScheduler._saw"),
        (STORE, "OrderSubmissions.initialize"),
        (TRACKER, "OrderTracker.mirror_fill_to_cache"),
    },
    "drop_seen": {(POLLER, "FillReconcileScheduler._poll_and_apply")},
}
"되살리기를 부르고, 그 확인을 묻고, 행을 봤다고 적는 자리의 전부."
ASKS = {
    "unseen": {
        (EFFECTS, "BotEffects._refuse_open_orders"),
        (GATEWAY, "APIGateway._on_order_modify"),
        (POLLER, "FillReconcileScheduler._hold_unseen"),
        (ENDS, "UnansweredOrders._revived"),
        (ENDS, "UnansweredOrders.settle"),
        (STORE, "OrderSubmissions.lost"),
        (STORE, "OrderSubmissions.revivable"),
        (MONEY, "Treasury._on_order_cancelled"),
        (MONEY, "Treasury._release_expired_reservations"),
        (MONEY, "Treasury._settle_fill"),
    },
    "lost": {
        (POLLER, "FillReconcileScheduler._hold"),
        (POLLER, "FillReconcileScheduler._owners"),
        (ENDS, "UnansweredOrders._drop"),
        (STORE, "OrderSubmissions.saw"),
    },
}
"행을 봤는지 묻는 자리의 전부."
GATE = "모름이 먼저 답한다(``unanswered``)"
SENDS = "취소를 보낼 주문을 고른다. 번호로 취소할 수 있는 것이 다른 하나다"
ASKED = "그 함수가 행을 봤는지 묻는다"
TOUCHES: dict[str, dict[_Site, str]] = {
    "get_open_orders": {
        ("bot/bot.py", "Bot._past_breaker"): SENDS,
        ("bot/signal_channel.py", "SignalChannel._handle_query"): SENDS,
        ("strategy/context.py", "StrategyContext.get_open_orders"): SENDS,
        (EFFECTS, "BotEffects._cancel_orders"): SENDS,
        (EFFECTS, "BotEffects._refuse_open_orders"): ASKED,
        (LEFTOVER, "LeftoverOrders._sort_out"): SENDS,
        (LEFTOVER, "LeftoverOrders._sweep"): SENDS,
        (MANAGER, "BotManager._sweep_account"): SENDS,
        (POLLER, "FillReconcileScheduler._apply_position_fallback"): GATE,
        (POLLER, "FillReconcileScheduler._poll"): "내역을 물어 행을 찾는다",
        (TRACKER, "OrderTracker.settle_numbers"): "정정한 주문의 번호를 찾는다",
    },
    "get_open_orders_for": {
        (ENGINE, "RuleEngine._check_unrecovered_buy_guard"): GATE,
        ("trade/reconciler.py", "PositionReconciler._counted_orders"): GATE,
    },
    "get_open_orders_for_bot_sync": {
        (EFFECTS, "BotEffects._orders_now"): SENDS,
        (MANAGER, "BotManager._unconfirmed"): SENDS,
        ("bot/providers/live.py", "LiveOrderView.get_open_orders"): SENDS,
    },
    "get_late_fill_watch": {
        (POLLER, "FillReconcileScheduler._hold_unlooked"): "보류가 묻는다(``_hold``)",
        (POLLER, "FillReconcileScheduler._poll"): "내역을 물어 행을 찾는다",
    },
    "orders_by_number": {
        (POLLER, "FillReconcileScheduler._owners"): ASKED,
        (TRACKER, "OrderTracker.order_by_number"): "번호의 겹침을 본다",
    },
    "hold_fill": {
        (POLLER, "FillReconcileScheduler._hold"): ASKED,
        (TRACKER, "OrderTracker.closable"): "삭제가 행을 못 본 것을 먼저 뺀다",
    },
    "mark_terminal": {
        (ENDS, "UnansweredOrders._drop"): ASKED,
        (MAIN, "_subscribe_order_tracker._on_terminal"): "상태만 적는다. 예약은 자금이",
        (TRACKER, "OrderTracker.close_held.whole"): "환수가 끝난 봇의 것을 닫는다",
    },
    "release_reservation": {
        (MONEY, "Treasury._on_order_cancelled"): ASKED,
        (MONEY, "Treasury._on_order_failed"): GATE,
        (MONEY, "Treasury._release_expired_reservations"): ASKED,
    },
    "_begin_modify": {(GATEWAY, "APIGateway._on_order_modify"): ASKED},
    "begin_modify": {(GATEWAY, "APIGateway._begin_modify"): "부르는 쪽이 먼저 묻는다"},
    "_order_closed": {(MONEY, "Treasury._settle_fill"): ASKED},
    "expire_stale": {
        (MAIN, "_approval_expire_loop"): "결재의 만료다. 주문이 아니다",
        (POLLER, "FillReconcileScheduler._poll"): "상태만 적는다. 예약은 회수가 묻는다",
        (POLLER, "FillReconcileScheduler._ask_held_day"): (
            "상태만 적는다. 예약은 회수가 묻는다"
        ),
    },
    "close_held": {(EFFECTS, "BotEffects._refund"): "환수가 끝난 봇의 것을 닫는다"},
}
"""추적된 주문을 읽거나 끝내거나 그 예약을 만지는 자리와, 행을 못 본 주문이 거기서 왜
되살리지 않은 주문과 같은지. 새 자리는 여기에 까닭을 적어야 한다."""


def named(sources: _Sources, name: str) -> set[_Site]:
    """그 이름의 메서드를 부르거나 넘기는 자리."""
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Attribute)
        and node.attr == name
        and isinstance(node.ctx, ast.Load)
    }


def test_the_revival_and_the_sight_of_a_row_have_named_places() -> None:
    sources = _sources()
    assert {name: named(sources, name) for name in CALLS} == CALLS


def test_every_place_that_touches_a_tracked_order_goes_through_the_question() -> None:
    sources = _sources()
    assert {name: named(sources, name) for name in ASKS} == ASKS
    assert {name: named(sources, name) for name in TOUCHES} == {
        name: set(places) for name, places in TOUCHES.items()
    }
    asked = set().union(*ASKS.values())
    for places in TOUCHES.values():
        assert {site for site, why in places.items() if why == ASKED} <= asked
    assert (len(set().union(*TOUCHES.values())), len(asked)) == (33, 14)


def test_the_memory_of_an_unseen_order_moves_in_the_store_only() -> None:
    touched = {
        site
        for site, node in _nodes(_sources())
        if isinstance(node, ast.Attribute) and node.attr in ("_unseen", "_seen")
        if site[0] in (STORE, TRACKER, POLLER, ENDS, MONEY, EFFECTS)
    }
    assert touched == {
        (STORE, "OrderSubmissions.__init__"),
        (STORE, "OrderSubmissions.initialize"),
        (STORE, "OrderSubmissions.tracked"),
        (STORE, "OrderSubmissions.unseen"),
        (STORE, "OrderSubmissions.saw"),
        (STORE, "OrderSubmissions.drop_seen"),
        (STORE, "OrderSubmissions.end"),
    }


def test_only_the_revival_marks_an_order_as_revived() -> None:
    marked = {
        (site, ast.unparse(node.func))
        for site, node in _nodes(_sources())
        if isinstance(node, ast.Call) and any(k.arg == "revived" for k in node.keywords)
    }
    assert marked == {
        ((TRACKER, "OrderTracker.revive"), "self.open"),
        ((TRACKER, "OrderTracker.open.mirror"), "self.submissions.tracked"),
    }
