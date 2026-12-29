"""전략의 코드가 불리는 자리와 그것이 도는 곳을 소스에서 잠근다 (#3983).

- 전략의 메서드와 생성자와 로드를 부르는 자리의 닫힌 표.
- 체결과 주문 갱신의 처리기는 ``Bot._call_hook`` 하나로 갈라지고, 그것은 남이 낸 것의
  갈래에서 기다리지 않는다.
- 제 태스크의 표에 더하는 자리는 셋이다: 실행 루프, ``on_data`` 의 뒤, 줄의 일.
- 정지와 삭제와 스텝에 훅의 줄을 기다리는 자리는 없다: 줄의 메서드 가운데 기다릴 수
  있는 것은 알림뿐이고,
  줄을 닫는 자리는 구독의 해제와 종료의 시작과 프로세스의 출구다.

뒤쪽 대조군은 실제 소스에 기다림이나 부르는 자리를 더한다.
"""

from __future__ import annotations

import ast
from collections import Counter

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

SPLIT = "asyncio.current_task() not in self._own_tasks"
HANDLERS = {
    (BOT, "Bot.on_order_filled"): "self._call_hook",
    (BOT, "Bot.on_order_update"): "self._call_hook",
}
OWNED = {
    (BOT, "Bot.begin_run"): 1,
    (BOT, "Bot.on_external_signal"): 1,
    (BOT, "Bot._in_line"): 1,
    (BOT, "Bot._publish_actions.batch"): 1,
}
"넷째는 전략의 취소의 줄마다의 태스크다(#3951). 스텝의 태스크의 표지는 지우지 않는다."


def _loads(sources: _Sources) -> Counter[_Site]:
    return Counter(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) == "StrategyLoader.load"
    )


def _waits(node: ast.AST) -> list[str]:
    """그 아래에서 기다리는 것."""
    waits = ast.Await | ast.AsyncFor | ast.AsyncWith
    return [
        ast.unparse(getattr(w, "value", w)).split("(")[0]
        for w in ast.walk(node)
        if isinstance(w, waits)
    ]


def _function(sources: _Sources, name: str) -> ast.AsyncFunctionDef:
    [found] = [
        node
        for site, node in _nodes({BOT: sources[BOT]})
        if site[1] == "Bot"
        and isinstance(node, ast.AsyncFunctionDef)
        and node.name == name
    ]
    return found


def _waits_for_others(sources: _Sources) -> list[str]:
    """남이 낸 것의 갈래에서 기다리는 것. 갈래가 하나가 아니면 실패한다."""
    [split] = [
        node
        for node in ast.walk(_function(sources, "_call_hook"))
        if isinstance(node, ast.If) and ast.unparse(node.test) == SPLIT
    ]
    return [name for line in split.body for name in _waits(line)]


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


def test_a_handler_waits_only_for_its_own_task() -> None:
    sources = _sources()
    assert {
        site: _waits(_function(sources, site[1].split(".")[1])) for site in HANDLERS
    } == {site: [name] for site, name in HANDLERS.items()}
    assert set(calls(sources, "_call_hook")) == set(HANDLERS)
    assert _waits_for_others(sources) == []


def test_four_sites_mark_a_task_as_the_bots_own() -> None:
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
        (BOT, "Bot.cut_hooks"),
        (BOT, "Bot._owned"),
        (BOT, "Bot._call_hook"),
        (BOT, "Bot.on_order_filled"),
        (BOT, "Bot.on_order_update"),
    }
    assert calls(sources, "close_hooks") == {
        (MANAGER, "BotManager._stop_all_supervised"): 1,
        ("main.py", "_close_db_on_exit"): 1,
    }
    assert calls(sources, "end_hooks") == {
        (MANAGER, "BotManager._stop_all_supervised"): 2,
        (MANAGER, "BotManager.close_hooks"): 1,
        ("main.py", "_shutdown"): 1,
    }
    assert calls(sources, "cut_hooks") == {
        (MANAGER, "BotManager._unregister_bot_events"): 1,
        (MANAGER, "BotManager.end_hooks"): 1,
    }


# ── 대조군 ──


def test_control_a_wait_in_the_branch_of_the_others_is_found() -> None:
    line = "            line.put(order, partial(self._in_line, hook, told))\n"
    changed = _changed(BOT, line, line + "            await hook(told)\n")
    assert _waits_for_others(changed) == ["hook"]


def test_control_another_site_is_found() -> None:
    line = "    def cut_hooks("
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
