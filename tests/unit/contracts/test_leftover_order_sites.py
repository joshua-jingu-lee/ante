"""남은 주문의 다시 취소가 기대는 자리를 소스에서 잠근다 (#3957).

- 취소의 이벤트를 만드는 자리는 정리의 출구와 전략 자신의 취소 둘이다.
- ``retry`` 를 참으로 넘기는 자리는 ``BotManager.recancel`` 하나이고, 부르는 것은 이
  작업뿐이다.
- 정지의 때를 읽는 시계의 자리는 ``BotEffects._save_desired`` 하나다. 서버가 꺼진 동안의
  삭제(``cli/commands/bot.py``)는 이름 붙은 예외다. 저장의 문장은 때를 읽지 않는다.
- 대상의 정의를 부르는 자리는 하나이고, 이 작업은 봇의 상태를 직접 견주지 않는다.
- ``main.py`` 가 복원의 뒤에 한 번 시작하고 종료가 멈춘다.
- 정지의 길의 기다리는 자리의 수는 이 작업을 더하기 전과 같다.

뒤쪽 대조군은 실제 소스에 자리를 더하거나 줄을 뺀다.
"""

from __future__ import annotations

import ast
from collections import Counter

import pytest

from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

MANAGER = "bot/manager.py"
EXECUTOR = "bot/executor.py"
STORE = "bot/desired_store.py"
WORK = "bot/leftover_orders.py"
SAVE = (EXECUTOR, "BotEffects._save_desired")
REMOVE = ("cli/commands/bot.py", "_run_bot_remove_cold_path")
RECANCEL = (MANAGER, "BotManager.recancel")

AWAITS = {
    (MANAGER, "BotManager._on_account_suspended_supervised"): 0,
    (MANAGER, "BotManager._on_stop_request_supervised"): 1,
    (MANAGER, "BotManager._request_cancel"): 4,
    (MANAGER, "BotManager._settle_account"): 1,
    (MANAGER, "BotManager._sweep_account"): 2,
    (MANAGER, "BotManager._stop_supervised"): 1,
    (MANAGER, "BotManager._delete_supervised"): 1,
    SAVE: 2,
    (EXECUTOR, "BotEffects._cancel_orders"): 3,
    ("account/service.py", "AccountService.suspend_all"): 1,
}
"""정지, 삭제, 계좌 정지, 킬 스위치의 길에서 기다리는 자리의 수(#3957 앞의 소스의 값).

``_cancel_orders`` 의 셋째는 삭제만 지나는 확인의 기다림이다(#3965).
"""


def calls(sources: _Sources, name: str) -> Counter[_Site]:
    """이름의 끝이 ``name`` 인 호출의 자리."""
    return Counter(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).rsplit(".", 1)[-1] == name
    )


def retries(sources: _Sources) -> Counter[_Site]:
    """``retry`` 를 참으로 넘기는 자리(변수를 넘기는 것은 받은 값을 옮기는 것이다)."""
    return Counter(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.keyword)
        and node.arg == "retry"
        and isinstance(node.value, ast.Constant)
        and node.value.value is not False
    )


def saves(sources: _Sources) -> Counter[_Site]:
    """저장에 때를 넘기는 자리."""
    return Counter(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).endswith(".save")
        and any(k.arg == "at" for k in node.keywords)
    )


def marks(sources: _Sources) -> Counter[_Site]:
    """실행기의 정지의 때를 쓰는 자리."""
    return Counter(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Attribute)
        and node.attr == "_mark"
        and isinstance(node.ctx, ast.Store)
    )


def clocks(sources: _Sources, site: _Site) -> int:
    return calls({site[0]: sources[site[0]]}, "now")[site]


def awaits(sources: _Sources) -> dict[_Site, int]:
    found = dict.fromkeys(AWAITS, 0)
    for site, node in _nodes({path: sources[path] for path, _ in AWAITS}):
        if site in found:
            found[site] += isinstance(node, ast.Await)
    return found


def judged_by_hand(sources: _Sources) -> list[str]:
    """이 작업이 봇의 상태의 낱말로 견주는 자리."""
    names = {"BotStatus", "Stage", "Desired", "Reason", "Lifecycle", "leftover_scope"}
    return [
        node.id
        for _, node in _nodes({WORK: sources[WORK]})
        if isinstance(node, ast.Name) and node.id in names
    ]


def test_a_cancel_event_is_made_in_two_places() -> None:
    assert calls(_sources(), "OrderCancelEvent") == {
        (MANAGER, "BotManager._request_cancel"): 1,
        ("bot/bot.py", "Bot._publish_actions.lane"): 1,
    }


def test_only_this_work_cancels_again() -> None:
    assert retries(_sources()) == {RECANCEL: 1}
    assert calls(_sources(), "recancel") == {(WORK, "LeftoverOrders._again"): 1}


def test_the_moment_is_read_once_and_handed_to_the_save() -> None:
    sources = _sources()
    assert saves(sources) == {SAVE: 1, REMOVE: 1}
    assert marks(sources) == {
        (EXECUTOR, "BotEffects.__init__"): 1,
        (EXECUTOR, "BotEffects._mark_stop"): 3,
    }
    assert calls(sources, "_mark_stop") == {SAVE: 1}
    assert clocks(sources, SAVE) == 1
    assert "'now'" not in sources[STORE]
    assert calls({STORE: sources[STORE]}, "now") == {}


def test_the_definition_is_asked_in_one_place() -> None:
    assert calls(_sources(), "leftover_scope") == {(MANAGER, "_owed"): 1}
    assert judged_by_hand(_sources()) == []
    assert calls(_sources(), "_saved_mark") == {
        (MANAGER, "BotManager._restore_bot"): 1,
        (MANAGER, "BotManager.owed_of"): 1,
    }


def rewrites(sources: _Sources) -> list[tuple[str, str]]:
    """추적의 행을 지우거나 갈아 끼우거나 번호를 다시 매기는 문장이 든 자리."""
    found = []
    for site, node in _nodes(sources):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        text = " ".join(node.value.split()).upper()
        table = "ORDER_TRACKER" in text
        if text.startswith("VACUUM") or (
            table
            and any(
                word in text
                for word in ("DELETE FROM", "OR REPLACE", "REPLACE INTO", "DROP TABLE")
            )
        ):
            found.append(site)
    return found


def test_the_tracked_rows_keep_the_order_they_were_written_in() -> None:
    """재기동 뒤의 대상은 추적에 적힌 차례에 기댄다. 마이그레이션도 ``src`` 에 있다."""
    assert rewrites(_sources()) == []


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM order_tracker WHERE status = 'filled'",
        "INSERT OR REPLACE INTO order_tracker (order_id) VALUES (?)",
        "DROP TABLE order_tracker",
        "VACUUM",
    ],
)
def test_control_a_rewritten_row_is_found(sql: str) -> None:
    path = "trade/order_tracker.py"
    more = f'\n\nasync def _other(db):\n    await db.execute("""{sql}""")\n'
    changed = {**_sources(), path: _sources()[path] + more}
    assert rewrites(changed) == [(path, "_other")]


def test_main_starts_it_after_the_restore_and_the_shutdown_ends_it() -> None:
    sources = _sources()
    boot = ("main.py", "_restore_bots")
    assert calls(sources, "start_leftover_orders") == {boot: 1}
    body = sources["main.py"]
    assert body.index("bot_manager.restore_bots()") < body.index(
        "bot_manager.start_leftover_orders()"
    )
    ended = [
        site
        for site, node in _nodes({MANAGER: sources[MANAGER]})
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) == "self._leftovers.cancel"
    ]
    assert ended == [(MANAGER, "BotManager._stop_all_supervised")]


def test_the_halting_paths_wait_where_they_did() -> None:
    assert awaits(_sources()) == AWAITS


# ── 대조군 ──


def test_control_an_added_site_is_found() -> None:
    sources = _sources()
    more = sources[MANAGER] + (
        "\n\nasync def _other(m: BotManager, r: object) -> None:\n"
        "    leftover_scope(r)\n"
        "    await m._request_cancel(r, 'x', None, retry=True)\n"
        "    await m._eventbus.publish(OrderCancelEvent(order_id='1'))\n"
    )
    changed = {**sources, MANAGER: more}
    other = (MANAGER, "_other")
    assert retries(changed)[other] == 1
    assert calls(changed, "OrderCancelEvent")[other] == 1
    assert calls(changed, "leftover_scope")[other] == 1


def test_control_a_wait_in_a_halting_path_is_found() -> None:
    line = "        stamped = self._mark_stop(clock.now(UTC), state)\n"
    changed = _changed(EXECUTOR, line, "        await self._sleep(0)\n" + line)
    assert awaits(changed)[SAVE] == AWAITS[SAVE] + 1
    twice = _changed(EXECUTOR, line, line + "        clock.now(UTC)\n")
    assert clocks(twice, SAVE) == 2


def test_control_a_removed_start_and_a_hand_judgment_are_found() -> None:
    line = "    s.bot_manager.start_leftover_orders()\n"
    assert calls(_changed("main.py", line, ""), "start_leftover_orders") == {}
    old = "        if self._tracker.is_past_day(record):\n"
    changed = _changed(WORK, old, "        if record.status is BotStatus:\n")
    assert judged_by_hand(changed) == ["BotStatus"]
