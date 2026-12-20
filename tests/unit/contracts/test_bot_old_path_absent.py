"""봇의 관리자와 ``Bot`` 과 설정에 옛 길이 없는지 잠그는 구조 테스트 (#3705).

**옛 이름**: ``src/ante/bot/manager.py``, ``bot.py``, ``config.py`` 에서 ``OLD_NAMES``
의 이름이 함수와 클래스의 정의, 대입의 대상, 이름(``Name``), 속성(``Attribute``)으로
0이다. 관리자의 옛 갈래와 처리기와 정리와 재시작, 표지, 모듈 수준의 문맥 변수와 상수,
생성자의 속성, ``Bot`` 의 옛 루프와 그 도우미와 표지, 옛 전이 함수다. 클래스 ``Bot``
안에 ``start`` 와 ``stop`` 의 정의가 없다. 전이의 표 ``BOT_STATUS_TRANSITIONS`` 는
상태 enum마다 전이표를 두는 구조 테스트 때문에 ``config.py`` 에 남고,
``manager.py`` 와 ``bot.py`` 는 그것을 읽지 않는다.

**지운 인자**: ``src/ante`` 와 ``tests`` 의 파이썬 파일에서 이름이 ``supervised``,
``handle_positions``, ``hard`` 인 키워드 인자(``ast.keyword``)와 매개변수(``ast.arg``)가
0이다. ``trade_service`` 는 다른 모듈(규칙 엔진, 대사, 봇의 정보 등)이 정당하게 쓰므로
범위를 좁힌다: ``BotManager``/``Bot`` 을 부르는 키워드 인자와 ``manager.py``,
``bot.py`` 의 매개변수가 0이다.

**상태 비교**: ``manager.py`` 와 ``bot.py`` 에서 ``.status`` 를 담은 ``Compare`` 의
(파일, 둘러싼 함수, ``ast.unparse``)가 ``EXPECTED_STATUS_COMPARISONS`` 와 같다(지우면
동작이 바뀌는 자리, 까닭은 셋째 칸).

**관리자의 구독**: ``manager.py`` 의 ``subscribe`` 호출의 (이벤트, 처리기)의 집합이
``EXPECTED_SUBSCRIPTIONS`` 와 같다. 이벤트가 ``for`` 의 변수면 그 튜플의 원소로 편다.

뒤쪽 대조군은 실제 소스에 옛 이름이나 인자나 비교나 구독을 하나 되살려 판정이
달라지는지 본다.

알려진 한계: 문자열 안의 이름(``getattr(self, "...")``), 세 파일 밖의 같은 이름
(``lifecycle`` 의 전이 함수 ``_on_account_suspended``, 계좌와 결재와 멤버의
``_transition_status``), ``**kwargs`` 로 넘긴 인자, ``subscribe`` 를 다른 이름으로
감싸 부르는 구독은 세지 않는다.
"""

from __future__ import annotations

import ast
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MANAGER = "src/ante/bot/manager.py"
_BOT = "src/ante/bot/bot.py"
_CONFIG = "src/ante/bot/config.py"
_MAIN = "src/ante/main.py"
_ROOTS = ("src/ante", "tests")
_OLD_PATH_FILES = (_MANAGER, _BOT, _CONFIG)

OLD_MANAGER_NAMES = frozenset(
    {
        "load_from_db",
        "_wait_stop_finished",
        "_liquidate_positions",
        "_refuse_unfinished_delete",
        "_cancel_restart_tasks",
        "_on_bot_stop_request",
        "_on_account_suspended",
        "_suspend_bot",
        "_on_account_activated",
        "_on_bot_started",
        "_reclaim_on_stopped",
        "_on_bot_stopped",
        "_cleanup_stopped",
        "_on_bot_error",
        "_cancel_bot_orders",
        "_expire_bot_orders",
        "_cancel_open_orders",
        "_restart_after_cooldown",
        "_account_allows_restart",
        "_schedule_restart_reset",
        "_reset_restart_count_after",
        "_on_restart_exhausted",
        "_restart_counts",
        "_restart_tasks",
        "_restart_reset_tasks",
        "_deleting_bots",
        "_unfinished_deletes",
        "_last_cleanup",
        "_suspending_bot_ids",
        "_supervised",
        "_trade_service",
        "_cleanup_interrupted",
        "_suppressed_stop_bot_id",
        "_supervised_edit",
        "_DELETE_CLEANS_STATUSES",
        "_STOP_WAIT_SECONDS",
    }
)

OLD_BOT_NAMES = frozenset(
    {
        "_run_loop",
        "_loop_exception_ignored",
        "_stop_finished",
        "_require_transition",
        "_transition_status",
    }
)

TRANSITION_TABLE = "BOT_STATUS_TRANSITIONS"

OLD_NAMES = OLD_MANAGER_NAMES | OLD_BOT_NAMES

OLD_BOT_METHODS = frozenset({"start", "stop"})

REMOVED_ARGUMENTS = frozenset({"supervised", "handle_positions", "hard"})
_TRADE_SERVICE = "trade_service"
_TRADE_SERVICE_CALLEES = frozenset({"BotManager", "Bot"})
_TRADE_SERVICE_FILES = (_MANAGER, _BOT)

EXPECTED_STATUS_COMPARISONS = [
    (
        _BOT,
        "Bot.rebind_strategy",
        "self.status in (BotStatus.RUNNING, BotStatus.STOPPING)",
        "실행 중과 정지 중의 봇의 전략은 바꾸지 않는다 — 늦게 끝난 편집의 되돌리기가"
        " 다시 시작된 봇에서 멈춘다(bot 03 「되돌리기 전에」)",
    ),
    (
        _BOT,
        "Bot.on_external_signal",
        "self.status != BotStatus.RUNNING",
        "RUNNING이 아닌 봇은 외부 시그널을 버린다(잠금 전)",
    ),
    (
        _BOT,
        "Bot.on_external_signal",
        "self.status != BotStatus.RUNNING",
        "잠금을 기다린 사이 RUNNING을 떠났으면 버린다(잠금 뒤)",
    ),
    (
        _MANAGER,
        "BotManager._create_bot",
        "existing_bot.status in active_statuses",
        "같은 전략을 쓰는 실행 중이거나 정지 중인 봇이 있으면 만들지 않는다",
    ),
    (
        _MANAGER,
        "BotManager._sweep_skips",
        "bot.status == BotStatus.RUNNING",
        "계좌 정지의 정리는 실행 중인 봇의 주문을 건너뛴다",
    ),
    (
        _MANAGER,
        "BotManager._restore_bot",
        "account.status == AccountStatus.DELETED",
        "삭제된 계좌의 봇은 되살리지 않는다",
    ),
    (
        _MANAGER,
        "BotManager._create_bot",
        "account.status == AccountStatus.DELETED",
        "삭제된 계좌에는 봇을 만들지 않는다",
    ),
    (
        _MANAGER,
        "BotManager._create_bot",
        "account.status == AccountStatus.SUSPENDED",
        "정지된 계좌에는 봇을 만들지 않는다",
    ),
    (
        _MANAGER,
        "BotManager._refuse_suspended_account",
        "account.status == AccountStatus.SUSPENDED",
        "정지된 계좌의 봇은 시작하지 않는다",
    ),
    (
        _MANAGER,
        "BotManager._register_supervised",
        "account.status == AccountStatus.SUSPENDED",
        "정지된 계좌의 봇은 등록할 때 감독자에 계좌 정지를 넣는다",
    ),
    (
        _MANAGER,
        "BotManager._refuse_unassignable",
        "record.status == StrategyStatus.ARCHIVED",
        "폐기된 전략은 배정하지 않는다",
    ),
    (
        _MANAGER,
        "BotManager._refuse_unassignable",
        "record.status != StrategyStatus.ADOPTED",
        "실전 계좌에는 채택된 전략만 배정한다",
    ),
    (
        _MANAGER,
        "BotManager._still_open",
        "current.status in _OPEN_ORDER_STATUSES",
        "아직 열린 주문만 취소를 요청한다",
    ),
    (
        _MANAGER,
        "BotManager._cancel_outcome",
        "after.status == 'cancelled'",
        "취소 요청 뒤 추적기의 상태로 취소의 결과를 가른다",
    ),
]

_ORDER_UPDATE_EVENTS = (
    "OrderSubmittedEvent",
    "OrderRejectedEvent",
    "OrderCancelledEvent",
    "OrderFailedEvent",
    "OrderCancelFailedEvent",
    "OrderModifyExecutedEvent",
    "OrderModifyRejectedEvent",
    "StopOrderRegisteredEvent",
    "StopOrderTriggeredEvent",
    "StopOrderExpiredEvent",
)

EXPECTED_SUBSCRIPTIONS = frozenset(
    {
        ("OrderFilledEvent", "bot.on_order_filled"),
        ("ExternalSignalEvent", "bot.on_external_signal"),
        *((event, "bot.on_order_update") for event in _ORDER_UPDATE_EVENTS),
        ("BotStopEvent", "self._on_stop_request_supervised"),
        ("AccountSuspendedEvent", "self._on_account_suspended_supervised"),
        ("AccountActivatedEvent", "self._on_account_activated_supervised"),
    }
)


def _read(path: str) -> str:
    return (_REPO_ROOT / path).read_text(encoding="utf-8")


def _python_sources() -> dict[str, str]:
    return {
        path.relative_to(_REPO_ROOT).as_posix(): path.read_text(encoding="utf-8")
        for root in _ROOTS
        for path in sorted((_REPO_ROOT / root).rglob("*.py"))
    }


def _owners(tree: ast.Module) -> dict[int, str]:
    owner: dict[int, str] = {}

    def visit(node: ast.AST, chain: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            inner = chain
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                inner = (*chain, child.name)
            owner[id(child)] = ".".join(chain) or "<module>"
            visit(child, inner)

    visit(tree, ())
    return owner


def _names(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            found.append((node.lineno, node.name))
        elif isinstance(node, ast.Name):
            found.append((node.lineno, node.id))
        elif isinstance(node, ast.Attribute):
            found.append((node.lineno, node.attr))
    return found


def old_names(source: str) -> list[str]:
    names = {name for _, name in _names(ast.parse(source))}
    return sorted(names & OLD_NAMES)


def table_readers(sources: dict[str, str]) -> list[str]:
    found: list[str] = []
    for path, source in sources.items():
        tree = ast.parse(source)
        names = {name for _, name in _names(tree)}
        names |= {n.name for n in ast.walk(tree) if isinstance(n, ast.alias)}
        if TRANSITION_TABLE in names:
            found.append(path)
    return sorted(found)


def old_bot_methods(source: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef) and node.name == "Bot":
            found.extend(
                item.name
                for item in node.body
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)
                and item.name in OLD_BOT_METHODS
            )
    return sorted(found)


def _callee_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def removed_arguments(sources: dict[str, str]) -> list[tuple[str, int, str, str]]:
    found: list[tuple[str, int, str, str]] = []
    for path, source in sources.items():
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.keyword) and node.arg in REMOVED_ARGUMENTS:
                found.append((path, node.value.lineno, "keyword", node.arg))
            elif isinstance(node, ast.arg) and node.arg in REMOVED_ARGUMENTS:
                found.append((path, node.lineno, "parameter", node.arg))
            elif isinstance(node, ast.Call) and (
                _callee_name(node) in _TRADE_SERVICE_CALLEES
            ):
                found.extend(
                    (path, k.value.lineno, "keyword", _TRADE_SERVICE)
                    for k in node.keywords
                    if k.arg == _TRADE_SERVICE
                )
            elif (
                isinstance(node, ast.arg)
                and node.arg == _TRADE_SERVICE
                and path in _TRADE_SERVICE_FILES
            ):
                found.append((path, node.lineno, "parameter", _TRADE_SERVICE))
    return sorted(found)


def status_comparisons(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for path in (_BOT, _MANAGER):
        tree = ast.parse(sources[path])
        owner = _owners(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare) and any(
                isinstance(sub, ast.Attribute) and sub.attr == "status"
                for side in (node.left, *node.comparators)
                for sub in ast.walk(side)
            ):
                found.append((path, owner[id(node)], ast.unparse(node)))
    return sorted(found)


def _loop_values(tree: ast.Module) -> dict[int, tuple[str, ...]]:
    values: dict[int, tuple[str, ...]] = {}
    for loop in ast.walk(tree):
        if not (
            isinstance(loop, ast.For)
            and isinstance(loop.target, ast.Name)
            and isinstance(loop.iter, ast.Tuple)
        ):
            continue
        elements = tuple(ast.unparse(e) for e in loop.iter.elts)
        for node in ast.walk(loop):
            if isinstance(node, ast.Name) and node.id == loop.target.id:
                values[id(node)] = elements
    return values


def subscriptions(source: str) -> set[tuple[str, str]]:
    tree = ast.parse(source)
    loops = _loop_values(tree)
    found: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "subscribe"
            and len(node.args) >= 2
        ):
            continue
        event, handler = node.args[0], ast.unparse(node.args[1])
        for name in loops.get(id(event), (ast.unparse(event),)):
            found.add((name, handler))
    return found


# ── 실제 트리 ────────────────────────────────────────────────────


def test_manager_bot_and_config_have_no_old_path_names():
    found = {path: old_names(_read(path)) for path in _OLD_PATH_FILES}
    assert found == {path: [] for path in _OLD_PATH_FILES}


def test_transition_table_is_not_read_by_the_manager_or_the_bot():
    assert table_readers({path: _read(path) for path in (_MANAGER, _BOT)}) == []


def test_bot_has_no_old_start_or_stop():
    assert old_bot_methods(_read(_BOT)) == []


def test_no_removed_argument_in_src_or_tests():
    assert removed_arguments(_python_sources()) == []


def test_status_comparisons_are_the_listed_sites():
    sources = {path: _read(path) for path in (_BOT, _MANAGER)}
    assert all(reason for *_, reason in EXPECTED_STATUS_COMPARISONS)
    expected = sorted(
        (path, owner, expr) for path, owner, expr, _ in (EXPECTED_STATUS_COMPARISONS)
    )
    assert status_comparisons(sources) == expected


def test_manager_subscriptions_are_the_listed_pairs():
    assert subscriptions(_read(_MANAGER)) == EXPECTED_SUBSCRIPTIONS


# ── 대조군 ───────────────────────────────────────────────────────


def _replace_once(source: str, old: str, new: str) -> str:
    assert source.count(old) == 1, old
    return source.replace(old, new)


def test_control_revived_marker_is_caught():
    source = _replace_once(
        _read(_MANAGER),
        "        self._bots: dict[str, Bot] = {}\n",
        "        self._bots: dict[str, Bot] = {}\n"
        "        self._deleting_bots: set[Bot] = set()\n",
    )
    assert old_names(source) == ["_deleting_bots"]


def test_control_revived_module_name_is_caught():
    source = _read(_MANAGER) + "\n_STOP_WAIT_SECONDS = 10.0\n"
    assert old_names(source) == ["_STOP_WAIT_SECONDS"]


def test_control_revived_method_is_caught():
    source = _read(_MANAGER) + (
        "\n\nclass _Probe:\n"
        "    async def _on_bot_error(self, event: object) -> None:\n"
        "        return None\n"
    )
    assert old_names(source) == ["_on_bot_error"]


def test_control_revived_bot_start_is_caught():
    source = _replace_once(
        _read(_BOT),
        "    def begin_run(self, number: int) -> BotRun:\n",
        "    async def start(self) -> None:\n"
        "        return None\n\n"
        "    def begin_run(self, number: int) -> BotRun:\n",
    )
    assert old_bot_methods(source) == ["start"]


def test_control_transition_table_read_by_the_bot_is_caught():
    sources = {
        _MANAGER: _read(_MANAGER),
        _BOT: _replace_once(
            _read(_BOT),
            "        self.status = BotStatus.CREATED\n",
            "        self.status = BotStatus.CREATED\n"
            "        self._allowed = BOT_STATUS_TRANSITIONS[self.status]\n",
        ),
    }
    assert table_readers(sources) == [_BOT]


def test_control_revived_transition_function_is_caught():
    source = _read(_BOT) + (
        "\n\ndef _require_transition(bot: Bot, target: BotStatus) -> None:\n"
        "    return None\n"
    )
    assert old_names(source) == ["_require_transition"]


def test_control_supervised_keyword_in_main_is_caught():
    sources = _python_sources()
    sources[_MAIN] = _replace_once(
        sources[_MAIN],
        "        order_tracker=s.order_tracker,\n    )\n    await s.bot_manager",
        "        order_tracker=s.order_tracker,\n"
        "        supervised=True,\n    )\n    await s.bot_manager",
    )
    found = removed_arguments(sources)
    assert [(path, kind, name) for path, _, kind, name in found] == [
        (_MAIN, "keyword", "supervised")
    ]


def test_control_supervised_parameter_is_caught():
    probe = "tests/unit/probe.py"
    sources = {probe: "def make(*, supervised: bool = True):\n    pass\n"}
    assert removed_arguments(sources) == [(probe, 1, "parameter", "supervised")]


def test_control_revived_delete_argument_is_caught():
    sources = {
        _MANAGER: _replace_once(
            _read(_MANAGER),
            "    async def delete_bot(self, bot_id: str)",
            "    async def delete_bot(self, bot_id: str, handle_positions: str"
            ' = "keep")',
        )
    }
    assert [(kind, name) for _, _, kind, name in removed_arguments(sources)] == [
        ("parameter", "handle_positions")
    ]


def test_control_hard_keyword_is_caught():
    probe = "tests/unit/probe.py"
    sources = {probe: "await manager.remove_bot('b', hard=True)\n"}
    assert removed_arguments(sources) == [(probe, 1, "keyword", "hard")]


def test_control_trade_service_is_caught_only_for_the_bot():
    probe = "tests/unit/probe.py"
    sources = {
        probe: (
            "BotManager(eventbus=bus, trade_service=trades)\n"
            "RuleEngine(eventbus=bus, trade_service=trades)\n"
        ),
        _MANAGER: _replace_once(
            _read(_MANAGER),
            "        self,\n        eventbus: EventBus,\n",
            "        self,\n        eventbus: EventBus,\n"
            "        trade_service: object,\n",
        ),
    }
    found = [(path, kind) for path, _, kind, _ in removed_arguments(sources)]
    assert found == [(_MANAGER, "parameter"), (probe, "keyword")]


def test_control_extra_status_comparison_is_caught():
    sources = {
        _BOT: _replace_once(
            _read(_BOT),
            "        self._bound_strategy_id = strategy_id\n",
            "        self._bound_strategy_id = strategy_id\n"
            "        if self.status == BotStatus.ERROR:\n"
            "            return\n",
        ),
        _MANAGER: _read(_MANAGER),
    }
    found = status_comparisons(sources)
    assert len(found) == len(EXPECTED_STATUS_COMPARISONS) + 1
    assert (_BOT, "Bot.rebind_strategy", "self.status == BotStatus.ERROR") in found


def test_control_extra_subscription_is_caught():
    wired = (
        "        self._eventbus.subscribe(BotStopEvent,"
        " self._on_stop_request_supervised)\n"
    )
    source = _replace_once(
        _read(_MANAGER),
        wired,
        wired
        + "        self._eventbus.subscribe(BotStopEvent, self._on_bot_stop_probe)\n",
    )
    assert subscriptions(source) - EXPECTED_SUBSCRIPTIONS == {
        ("BotStopEvent", "self._on_bot_stop_probe")
    }


def test_control_missing_subscription_is_caught():
    source = _replace_once(
        _read(_MANAGER),
        "            StopOrderExpiredEvent,\n        ):\n"
        "            self._eventbus.subscribe(event_type, bot.on_order_update)\n",
        "        ):\n"
        "            self._eventbus.subscribe(event_type, bot.on_order_update)\n",
    )
    assert EXPECTED_SUBSCRIPTIONS - subscriptions(source) == {
        ("StopOrderExpiredEvent", "bot.on_order_update")
    }
