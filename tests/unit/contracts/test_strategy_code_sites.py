"""전략의 코드가 불리는 자리와 그것이 도는 곳을 소스에서 잠근다 (#3983).

- 전략의 메서드와 생성자와 로드를 부르는 자리의 닫힌 표.
- 체결과 주문 갱신의 처리기는 제 태스크의 갈래에서만 기다린다.
- 제 태스크의 표에 더하는 자리는 셋이다: 실행 루프, ``on_data`` 의 뒤, 줄의 일.
- 훅의 줄을 기다리는 자리는 없다: 줄의 메서드 가운데 기다릴 수 있는 것은 알림뿐이고,
  줄을 닫는 자리는 구독의 해제와 실행기의 닫기다.

뒤쪽 대조군은 실제 소스에 기다림이나 부르는 자리를 더한다.
"""

from __future__ import annotations

import ast
from collections import Counter

import pytest

from tests.unit.contracts.test_leftover_order_sites import calls
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

BOT = "bot/bot.py"
LINE = "bot/hook_line.py"
MANAGER = "bot/manager.py"
EXECUTOR = "bot/executor.py"
BACKTEST = ("backtest/executor.py", "BacktestExecutor.run")
CLI = "cli/commands/strategy.py"

SITES: dict[str, dict[_Site, str]] = {
    "on_step": {(BOT, "Bot._supervised_step"): "실행 루프", BACKTEST: "백테스트"},
    "on_data": {(BOT, "Bot.on_external_signal"): "시그널 채널의 태스크"},
    "on_fill": {
        (BOT, "Bot._fill"): "제 태스크면 그 자리, 아니면 줄의 일",
        BACKTEST: "백테스트",
    },
    "on_order_update": {(BOT, "Bot._update"): "제 태스크면 그 자리, 아니면 줄의 일"},
    "on_start": {(BOT, "Bot.begin_run"): "감독자(동기)", BACKTEST: "백테스트"},
    "on_stop": {
        (BOT, "Bot._stop_and_drop"): "감독자와 편집과 정리(동기)",
        BACKTEST: "백테스트",
    },
    "_strategy_cls": {(BOT, "Bot.begin_run"): "감독자(동기)", BACKTEST: "백테스트"},
    "strategy_cls": {(CLI, "_rationale_and_risks"): "CLI의 프로세스"},
    "get_params": {(CLI, "_load_strategy_params"): "CLI의 프로세스"},
    "get_param_schema": {(CLI, "_load_strategy_params"): "CLI의 프로세스"},
    "get_rationale": {
        (CLI, "_load_strategy_params"): "CLI의 프로세스",
        (CLI, "_rationale_and_risks"): "CLI의 프로세스",
    },
    "get_risks": {
        (CLI, "_load_strategy_params"): "CLI의 프로세스",
        (CLI, "_rationale_and_risks"): "CLI의 프로세스",
    },
    "get_rules": {},
    "on_position_corrected": {},
}
"부르는 이름마다 자리와 도는 곳. 빈 것은 제품이 부르지 않는다."

LOADS = {
    ("approval/handlers.py", "_exec_bot_create"): 1,
    ("backtest/service.py", "BacktestService.run"): 1,
    (MANAGER, "BotManager._create_bot"): 1,
    (MANAGER, "BotManager._prepare_strategy"): 2,
    (MANAGER, "BotManager._strategy_meta"): 1,
    (CLI, "_load_strategy_params"): 1,
    (CLI, "_submit_copy"): 1,
    ("ipc/registry.py", "_handle_bot_create"): 1,
}
"모듈의 최상위 코드가 도는 자리(동기)."

HANDLERS = ["on_order_filled", "on_order_update"]
OWNED = {
    (BOT, "Bot.begin_run"): 1,
    (BOT, "Bot.on_external_signal"): 1,
    (BOT, "Bot._in_line"): 1,
}


def _loads(sources: _Sources) -> Counter[_Site]:
    return Counter(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) == "StrategyLoader.load"
    )


def _waits_for_others(sources: _Sources, handler: str) -> list[str]:
    """그 처리기의 기다림 가운데 제 태스크의 갈래(``own`` 의 참) 밖의 것."""
    [function] = [
        node
        for site, node in _nodes({BOT: sources[BOT]})
        if site[1] == "Bot"
        and isinstance(node, ast.AsyncFunctionDef)
        and node.name == handler
    ]
    waits = ast.Await | ast.AsyncFor | ast.AsyncWith
    inside = {
        id(node)
        for branch in ast.walk(function)
        if isinstance(branch, ast.If)
        and ast.unparse(branch.test) in ("own", "update and own")
        for line in branch.body
        for node in ast.walk(line)
    }
    return [
        ast.unparse(node)
        for node in ast.walk(function)
        if isinstance(node, waits) and id(node) not in inside
    ]


def _line_waits(sources: _Sources) -> set[str]:
    """훅의 줄의 메서드 가운데 기다릴 수 있는 것."""
    return {
        node.name
        for _, node in _nodes({LINE: sources[LINE]})
        if isinstance(node, ast.AsyncFunctionDef)
    }


def _touches(sources: _Sources) -> set[_Site]:
    """봇의 두 줄과 줄의 안쪽을 읽는 자리."""
    names = {"_fill_line", "_update_line", "_works", "_own_tasks"}
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Attribute) and node.attr in names and site[0] != LINE
    }


def test_the_sites_that_call_strategy_code_are_listed() -> None:
    sources = _sources()
    assert {name: set(calls(sources, name)) for name in SITES} == {
        name: set(sites) for name, sites in SITES.items()
    }
    assert _loads(sources) == LOADS


@pytest.mark.parametrize("handler", HANDLERS)
def test_a_handler_waits_only_for_its_own_task(handler: str) -> None:
    assert _waits_for_others(_sources(), handler) == []


def test_three_sites_mark_a_task_as_the_bots_own() -> None:
    sources = _sources()
    assert calls(sources, "_owned") == OWNED
    adds = [
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) == "self._own_tasks.add"
    ]
    assert adds == [(BOT, "Bot._owned")]


def test_nothing_waits_for_a_line() -> None:
    """정지와 삭제의 단계와 스텝은 줄을 부르지도 기다리지도 않는다."""
    sources = _sources()
    assert _line_waits(sources) == {"_tell"}
    assert _touches(sources) == {
        (BOT, "Bot.__init__"),
        (BOT, "Bot.begin_run"),
        (BOT, "Bot.close_hooks"),
        (BOT, "Bot.cut_hooks"),
        (BOT, "Bot._owned"),
        (BOT, "Bot.on_order_filled"),
        (BOT, "Bot.on_order_update"),
    }
    assert calls(sources, "close_hooks") == {(EXECUTOR, "BotEffects.close"): 1}
    assert calls(sources, "cut_hooks") == {
        (MANAGER, "BotManager._unregister_bot_events"): 1
    }


# ── 대조군 ──


def test_control_a_wait_outside_the_own_branch_is_found() -> None:
    line = "            self._fill_line.put(\n"
    more = "            await self._fill(event)\n"
    changed = _changed(BOT, line, more + line)
    assert _waits_for_others(changed, "on_order_filled") == ["await self._fill(event)"]


def test_control_another_site_is_found() -> None:
    line = "    def close_hooks(self)"
    more = (
        "    async def _other(self) -> None:\n"
        "        await self.strategy.on_fill({})\n"
        "        await self._owned(self._fill_line.wait)\n\n"
    )
    changed = _changed(BOT, line, more + line)
    other = (BOT, "Bot._other")
    assert other in calls(changed, "on_fill")
    assert other in calls(changed, "_owned")
    assert other in _touches(changed)


def test_control_a_line_one_can_wait_for_is_found() -> None:
    line = "    def renew(self) -> None:\n"
    changed = _changed(
        LINE, line, "    async def wait(self) -> None:\n        return\n\n" + line
    )
    assert _line_waits(changed) == {"_tell", "wait"}
