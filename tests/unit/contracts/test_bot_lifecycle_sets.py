"""봇의 보이는 상태의 집합, 등록의 확인, 표시 함수의 자리를 잠그는 구조 테스트 (#3722).

**손으로 적은 집합**: ``src/ante`` 의 튜플, 집합, 리스트 리터럴 가운데 원소가 둘
이상이고 모두 보이는 상태의 멤버(``BotStatus.<멤버>`` 나 그 값의 문자열)인 것의
(파일, 둘러싼 함수, ``ast.unparse``)가 ``ALLOWED_LITERALS`` 와 같다. 전이 모델의 정의
``DEFINITIONS`` (``NAMED_SHOWN`` 의 집합과 ``SHOWN_PAIRS``)의 값 안은 세지 않는다. 한 식
안에서 그 멤버 둘 이상과 견주는 ``or`` 로 이은 같음의 비교(``==`` 와 ``is``)와
``and`` 로 이은 다름의 비교(``!=`` 와 ``is not``)도 ``ALLOWED_COMPARISONS`` 와 같다.
뜻이 같은 자리는 전이 모델의 이름 붙은 집합을 쓴다. 전이 모델에서 이름이 ``_SHOWN``
으로 끝나는 정의는 ``NAMED_SHOWN`` 의 키와 같다. 자금 관리의 리터럴의 값은 전이 모델의
「살아 있지 않고 삭제되지 않은」 보이는 상태의 값과 같다.

**멤버 하나의 비교**: 연산자가 하나(``==``, ``!=``, ``is``, ``is not``)이고 양쪽
가운데 멤버가 꼭 하나인 ``Compare`` 의 (파일, 둘러싼 함수, 글)이 중복까지 세어
``ALLOWED_SINGLE_COMPARISONS`` 와 같다(까닭은 넷째 칸). 멤버 둘 이상의 검사가 센
``BoolOp`` 에 든 ``Compare`` 는 이 검사에서 뺀다(두 검사가 같은 비교를 세지 않게).

**등록의 확인**: ``src/ante`` 에서 ``_require_registered`` 와 없앤 ``_is_registered``
를 부르는 자리의 (파일, 둘러싼 함수, 호출의 글)이 ``EXPECTED_REGISTRATION_CALLS`` 와
같다(더해도 빼도 실패한다, 까닭은 넷째 칸). 남은 하나는 쓰기 앞의 받아들임의 판정이다.
``BotManager`` 의 코루틴 전부가 수명주기의
입구 ``LIFECYCLE_ENTRIES``, 그 허용된 부르는 자리, 「그 밖」
``OTHER_COROUTINES`` (까닭은 둘째 칸) 가운데 꼭 하나에 든다(더해도 빼도 실패한다).
이름이 ``_supervised`` 로 끝나는 코루틴은 모두 입구다. 입구의 몸에는 그 호출이 없다.

**손 꼴의 등록 확인**: ``manager.py`` 에서 ``self._bots.get(...)`` 을 이름과 ``is`` 나
``is not`` 으로 견주는 자리(같은 봇인가)가 ``EXPECTED_SAME_BOT`` 과, ``in self._bots``
와 ``not in self._bots`` 와 ``self._bots.get(...)`` (바다코끼리 포함)을 ``None`` 과
견주는 자리(그 id가 있는가)가 ``EXPECTED_ID_LOOKUPS`` 와 같다.

**「삭제로 가는가」의 물음** (#3748): 봇의 그 답은 봇이 쥔 감독자의 상태에서 온다.
``src/ante`` 에서 이름이 ``deleting`` 이나 ``is_bot_deleting`` 인 속성은 부르든 넘기든
받는 쪽의 이름과 관계없이 모두 세어 ``EXPECTED_DELETING_READS`` 와 같다. 봇의 콜백
``_deleting`` 을 읽는 자리는 그 속성의 정의뿐이다. 입구가 도우미를 거쳐 묻는 것도
도우미의 그 물음이 이 목록이나 등록의 확인의 목록에 걸린다.

**목록에서 빼는 길** (#3748): 이름이 ``_bots`` 인 속성에 쓰는 자리(대입, 칸의 대입과
``del``, 사전을 바꾸는 메서드의 호출)가 ``EXPECTED_LIST_WRITES`` 와, 빼는 일을 부르거나
넘기는 자리가 ``EXPECTED_FORGETS`` 와 같다. 빼는 자리는 삭제의 저장 뒤 하나뿐이다 —
다른 자리가 더해지면 목록에서 빠졌는데 삭제로 가지 않는 봇이 생긴다. 그 저장의 효과가
삭제로 가는 상태에서만 나오고 그 상태를 떠나지 않는 것은 전수 탐색이 본다.

**감독자 밖의 읽기와 의도**: ``src/ante`` 의 감독자와 전이 모델 밖에서 감독자의
``state`` 와 ``handled`` 를 읽는 자리가 ``EXPECTED_OUTSIDE_READS`` 와, 의도
(``Intent``)를 만드는 자리가 ``EXPECTED_OUTSIDE_INTENTS`` 와 같다.

**표시 함수**: ``src/ante`` 에서 실행기의 ``_show`` 를 부르는 자리가
``EXPECTED_SHOW_CALLS`` 와 같다 — 효과의 적용 하나와, 감독자가 결함으로 닫힐 때 앞의
값과 관계없이 오류를 쓰는 하나다.

알려진 한계: 둘러싼 함수의 이름으로 보므로 입구가 이미 허용된 자리(``get_bot`` 같은
조회와 모듈 함수 ``require_budget_target``)를 거쳐 다시 보는 것은 잡지 못한다. 물음과
목록의 쓰기는 ``getattr`` 로 이름을 문자열로 준 것과 다른 이름에 담은 목록을 세지
않는다. 코루틴이 아닌 메서드는 가르지 않는다(그 안의 확인은 허용 목록의
같음이 잡는다). 손으로 적은 집합의 검사는 ``.value`` 로 쓴 멤버, 별칭으로 import한
enum, 원소가 하나인 리터럴, 멤버와 다른 값이 섞인 리터럴, ``in`` 이 아닌 다른 꼴(예:
``match``)은 세지 않는다. 이름(``Name``)으로 가리킨 집합과 다른 이름으로 감싼 호출,
문자열 안의 이름도 세지 않는다. 손 꼴의 검사는 두 문장에 걸친 꼴(``bot =
self._bots.get(...)`` 뒤의 ``bot is None`` — ``_get_bot``, ``_standing``,
``_sweep_skips``)을 세지 않는다. 감독자 밖의 읽기는
받는 쪽의 글에 ``sup`` 이 든 속성만 센다(타입이 아니라 이름으로 본다). 의도를 만드는
자리의 검사는 이름 ``Intent`` 의 호출만 세고 ``lifecycle.Intent(...)`` 같은 속성의 꼴은
세지 않는다.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

from ante.bot import lifecycle
from ante.bot.config import BotStatus

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = "src/ante"
_LIFECYCLE = "src/ante/bot/lifecycle.py"
_MANAGER = "src/ante/bot/manager.py"
_EXECUTOR = "src/ante/bot/executor.py"
_TREASURY = "src/ante/treasury/treasury.py"

DEFINITIONS = frozenset(
    {(_LIFECYCLE, name) for name in lifecycle.NAMED_SHOWN}
    | {(_LIFECYCLE, "SHOWN_PAIRS")}
)

ALLOWED_LITERALS = [
    (
        _TREASURY,
        "Treasury._check_bot_stopped",
        "('stopped', 'created', 'error')",
        "자금 관리는 봇의 상태를 문자열로 받는다 — 전이 모델을 import하면 봇에서 자금"
        " 관리로의 간선과 맞서 새 순환이 생긴다",
    ),
]

ALLOWED_COMPARISONS: list[tuple[str, str, str, str]] = []

_NOT_BOT = "봇의 상태가 아니다"
_RUNNING_ONLY = "실행 중만 받는다 — 정지 중의 봇은 새 시그널을 받지 않는다"

ALLOWED_SINGLE_COMPARISONS = [
    (
        "src/ante/approval/handlers.py",
        "_validate_bot_delete",
        "bot.status != BotStatus.STOPPED",
        "결재의 봇 삭제의 사전 검증 — approval 08의 사전 검증 표와 approval 03의"
        " BOT_DELETE가 중지 상태만 받는다",
    ),
    (
        "src/ante/bot/bot.py",
        "Bot.on_external_signal",
        "self.status != BotStatus.RUNNING",
        f"외부 시그널 — {_RUNNING_ONLY}",
    ),
    (
        "src/ante/bot/bot.py",
        "Bot.on_external_signal",
        "self.status != BotStatus.RUNNING",
        f"외부 시그널의 다시 보기 — {_RUNNING_ONLY}",
    ),
    (
        _EXECUTOR,
        "BotEffects._show",
        "after is BotStatus.STOPPED",
        "표시 — 멈춘 때를 적는다",
    ),
    (
        _MANAGER,
        "BotManager._sweep_skips",
        "bot.status == BotStatus.RUNNING",
        "계좌 정지의 정리 — bot 03이 실행 중인 봇의 주문만 건너뛰게 정한다",
    ),
    (
        "src/ante/bot/reconcile_scheduler.py",
        "ReconcileScheduler.run_once",
        "bot_info.get('status') == BotStatus.RUNNING",
        "주기 대사 — 대사의 스펙 15가 실행 중인 봇만 대사한다",
    ),
    (
        "src/ante/cli/commands/init.py",
        "_test_account_state",
        "status == 'deleted'",
        f"{_NOT_BOT} — 계좌의 상태",
    ),
    (
        "src/ante/cli/commands/init.py",
        "init",
        "test_account_status == 'deleted'",
        f"{_NOT_BOT} — 계좌의 상태",
    ),
    (
        "src/ante/cli/commands/ipc_helpers.py",
        "ipc_send",
        "response.get('status') == 'error'",
        f"{_NOT_BOT} — IPC 응답의 상태",
    ),
    (
        "src/ante/cli/commands/signal.py",
        "_run_connect",
        "resp.get('status') == 'error'",
        f"{_NOT_BOT} — IPC 응답의 상태",
    ),
    (
        "src/ante/ipc/registry.py",
        "_handle_signal_connect",
        "bot.status != BotStatus.RUNNING",
        f"시그널 채널의 핸드셰이크 — {_RUNNING_ONLY}",
    ),
    (
        "src/ante/notification/telegram_receiver.py",
        "TelegramCommandReceiver._cmd_bots",
        "b['status'] == 'running'",
        "표시 — 실행 중의 표지",
    ),
    (
        "src/ante/notification/telegram_receiver.py",
        "TelegramCommandReceiver._cmd_status",
        "b['status'] == 'running'",
        "표시 — 실행 중인 봇의 수",
    ),
]

_REGISTRATION = frozenset({"_is_registered", "_require_registered"})
_KEY = "키의 재발급 — 쓰기 바로 앞의 받아들임의 판정, 뒤에 기다림이 없다"

EXPECTED_REGISTRATION_CALLS = [
    (_MANAGER, "BotManager.rotate_signal_key", "self._require_registered(bot)", _KEY),
]

_ASKS = frozenset({"deleting", "is_bot_deleting"})

EXPECTED_DELETING_READS = [
    (
        "src/ante/bot/bot.py",
        "Bot._phase",
        "self.deleting",
        "나가는 것의 표의 「삭제로 감」",
    ),
    (
        _MANAGER,
        "BotManager._require_registered",
        "bot.deleting",
        "재발급의 쓰기 앞의 판정 — 삭제로 가면 예외로 바꾼다",
    ),
    (
        _MANAGER,
        "BotManager._standing",
        "bot.deleting",
        "이름으로 묻는 물음 — 게이트웨이의 관문과 ``is_bot_deleting`` 이 함께 쓴다",
    ),
    (
        _MANAGER,
        "require_budget_target",
        "manager.is_bot_deleting",
        "예산을 바꿀 봇의 확인 — 자금 관리의 줄 안의 거부와 결재의 검증이 쓴다",
    ),
]

EXPECTED_DELETING_CALLBACK = {("src/ante/bot/bot.py", "Bot.deleting")}

EXPECTED_LIST_WRITES = [
    (_MANAGER, "BotManager.__init__", "self._bots", "빈 목록으로 시작한다"),
    (
        _MANAGER,
        "BotManager._register_supervised",
        "self._bots[bot_id]",
        "등록 — 같은 걸음에서 감독자를 잇는다",
    ),
    (
        _MANAGER,
        "BotManager._forget",
        "self._bots[bot.bot_id]",
        "삭제를 저장한 봇을 뺀다",
    ),
    (
        "src/ante/report/feedback.py",
        "PerformanceFeedback.__init__",
        "self._bots",
        "봇의 목록이 아니다 — 관리자를 쥔다",
    ),
]

EXPECTED_FORGETS = [
    (_EXECUTOR, "BotEffects._save_deleted", "self._ports.forget"),
    (_EXECUTOR, "BotEffects._save_deleted", "self._ports.forget"),
    (_EXECUTOR, "BotEffects._step_effect", "self._save_deleted"),
    (_MANAGER, "BotManager._ports", "self._forget"),
]

_FIRST = "입구의 첫 조회 — 기다림 뒤의 다시 보기가 아니다"

EXPECTED_SAME_BOT = [
    (
        _MANAGER,
        "BotManager._forget",
        "self._bots.get(bot.bot_id) is bot",
        "삭제를 저장한 봇이 그 봇일 때만 목록에서 뺀다",
    ),
]

_LEFTOVER = (
    "남은 주문의 다시 취소의 조회 — 목록에 있으면 감독자의 상태를, 없으면 저장된 행을"
    " 읽는다. 수명주기를 바꾸지 않는다"
)

EXPECTED_ID_LOOKUPS = [
    (
        _MANAGER,
        "BotManager.restore_bots",
        "row['bot_id'] in self._bots",
        "복원 — 이미 등록된 행을 건너뛴다",
    ),
    (
        _MANAGER,
        "BotManager.create_bot",
        "config.bot_id in self._bots",
        f"같은 id의 생성을 거부한다 — {_FIRST}",
    ),
    (
        _MANAGER,
        "BotManager._on_stop_request_supervised",
        "event.bot_id not in self._bots",
        f"모르는 봇의 정지 요청을 버린다 — {_FIRST}",
    ),
    (_MANAGER, "BotManager.is_bot_id_taken", "bot_id in self._bots", "조회"),
    (
        _MANAGER,
        "BotManager._restart_count_supervised",
        "bot_id not in self._bots",
        "표시",
    ),
    (
        _MANAGER,
        "BotManager._account_supervisors",
        "(bot := self._bots.get(bot_id)) is not None",
        "계좌의 봇 고르기",
    ),
    (_MANAGER, "BotManager.still_owed", "bot_id in self._bots", _LEFTOVER),
    (_MANAGER, "BotManager.owed_of", "bot_id in self._bots", _LEFTOVER),
]

_SHOWN = "표시 — 수명주기를 바꾸지 않는다"
_PREFILTER = (
    "배정의 사전 거름 — 조회를 아끼고 기대값을 넘길 뿐, 판정은 감독자의 줄 안이다"
)

EXPECTED_OUTSIDE_READS = [
    (
        _MANAGER,
        "BotManager._register_supervised",
        "supervisor.state",
        "「삭제로 가는가」의 콜백 — 이름이 아니라 그 봇의 감독자의 객체에 묻는다",
    ),
    (_MANAGER, "BotManager._stop_reason_of", "supervisor.state", _SHOWN),
    (
        _MANAGER,
        "BotManager.moment",
        "supervisor.state",
        "봇의 때 — 보내기 바로 앞에서 기다림 없이 읽고 견준다",
    ),
    (_MANAGER, "BotManager._restart_count_supervised", "supervisor.state", _SHOWN),
    (
        _MANAGER,
        "BotManager._delay",
        "supervisor.state",
        "감독자의 기한의 콜백 — 감독자 안에서 불린다",
    ),
    (_EXECUTOR, "BotEffects._state", "self._sup.state", "실행기 — 감독자의 효과"),
    (
        _MANAGER,
        "BotManager._assign_supervised",
        "supervisor.state",
        "정지를 넣을지 고른다 — 읽은 뒤 바뀌어도 정지, 편집, 실행을 감독자가 따로"
        " 판정한다",
    ),
    (_MANAGER, "BotManager._assign_supervised", "supervisor.handled", _PREFILTER),
    (_MANAGER, "BotManager._assign_supervised", "supervisor.handled", _PREFILTER),
    (_MANAGER, "BotManager._cleaning", "supervisor.state", _LEFTOVER),
    (_MANAGER, "BotManager._owed_now", "supervisor.state", _LEFTOVER),
    (
        _MANAGER,
        "BotManager._unconfirmed",
        "self._supervisors[bot_id].state",
        "종료의 알림에 적을 주문을 고른다 — 수명주기를 바꾸지 않는다",
    ),
]

EXPECTED_OUTSIDE_INTENTS = [
    (
        _MANAGER,
        "BotManager.request_stop",
        "Intent(Desired.STOP, IntentReason.TELEGRAM, None)",
        "텔레그램의 쉬는 봇의 정지 — 폴링 루프가 기다리지 않게 넣기만 한다(답 없음)",
    ),
]

LIFECYCLE_ENTRIES = (
    "initialize",
    "restore_bots",
    "_restore_bot",
    "create_bot",
    "_create_bot",
    "start_bot",
    "resume_bot",
    "stop_bot",
    "delete_bot",
    "remove_bot",
    "assign_strategy",
    "change_strategy",
    "update_bot",
    "stop_all",
    "_run_supervised",
    "_stop_supervised",
    "_delete_supervised",
    "_assign_supervised",
    "_edit_supervised",
    "_update_supervised",
    "_stop_all_supervised",
    "_on_stop_request_supervised",
    "_on_account_suspended_supervised",
    "_on_account_activated_supervised",
    "_settle_account",
)
"관리자의 수명주기의 입구: 기동, 복원, 생성, 시작, 재개, 정지, 삭제, 배정, 편집, 계좌."

_EDIT = (
    "편집의 몸과 되돌림 — 확인하지 않는다. 삭제된 행은 저장의 문장이, 삭제 중인 봇의"
    " 예산은 자금 관리가 거부한다"
)
_REVOKE = (
    "키의 폐기 — 확인하지 않는다. 문장 하나라 삭제의 폐기와 순서가 바뀌어도 끝이 같다"
)
_SWEEP = "계좌 정지의 주문 정리의 도우미 — 봇의 수명주기를 바꾸지 않는다"

OTHER_COROUTINES = {
    "is_bot_id_taken": "조회",
    "_is_deleted_bot_id": "조회",
    "_strategy_meta": "조회",
    "_refuse_suspended_account": "계좌의 상태의 조회",
    "close_hooks": "프로세스의 출구: 훅의 줄만 닫고 봇의 상태를 바꾸지 않는다",
    "get_signal_key": "키의 조회",
    "validate_signal_key": "키의 대조",
    "_update_in_edit": _EDIT,
    "_change_in_edit": _EDIT,
    "_rebind_and_save": _EDIT,
    "_rollback_update": _EDIT,
    "_revoke_key_unless_receiving": _REVOKE,
    "_revoke_stale_key_before_receiving": _REVOKE,
    "_edit_in": "감독자 안에서 편집의 몸을 돌린다",
    "_prepare_strategy": "전략의 준비",
    "_save_bot_config": "설정의 저장 — 삭제된 행을 고치지 않는 조건이 문장에 있다",
    "_notify_cleanup_failure": "알림",
    "_run_suspension_cleanup": _SWEEP,
    "_sweep_round": _SWEEP,
    "_sweep_account": _SWEEP,
    "_notify_sweep": _SWEEP,
    "_request_cancel": _SWEEP,
    "recancel": _LEFTOVER,
    "owed_of": _LEFTOVER,
    "_saved_mark": _LEFTOVER,
    "may_revive": "추적의 되살리기의 물음 — 삭제와 정지의 표지를 읽기만 한다",
    "_tell_unconfirmed": _LEFTOVER,
    "_still_open": _SWEEP,
    "_cancel_outcome": _SWEEP,
    "_confirmed": _SWEEP,
}
"입구도 허용된 부르는 자리도 아닌 관리자의 코루틴과 그 까닭."

EXPECTED_SHOW_CALLS = [
    (_EXECUTOR, "BotEffects.apply", "self._show(effect.after)"),
    (_EXECUTOR, "BotEffects.fail_closed", "self._show(BotStatus.ERROR)"),
]

_SUPERVISOR = "src/ante/bot/supervisor.py"
_INSIDE = frozenset({_LIFECYCLE, _SUPERVISOR})

_MEMBER_NAMES = frozenset(BotStatus.__members__)
_MEMBER_VALUES = frozenset(status.value for status in BotStatus)
_Scope = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def _read(path: str) -> str:
    return (_REPO_ROOT / path).read_text(encoding="utf-8")


def _src_sources() -> dict[str, str]:
    return {
        path.relative_to(_REPO_ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted((_REPO_ROOT / _SRC).rglob("*.py"))
        if "__pycache__" not in path.parts
    }


def _walk(node: ast.AST, owner: tuple[str, ...]) -> Iterator[tuple[ast.AST, str]]:
    """노드마다 (노드, 둘러싼 클래스와 함수의 점 이름). 람다 안은 바깥의 이름이다."""
    for child in ast.iter_child_nodes(node):
        inner = (*owner, child.name) if isinstance(child, _Scope) else owner
        yield child, ".".join(owner) or "<module>"
        yield from _walk(child, inner)


def _is_member(node: ast.expr) -> bool:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return node.value.id == "BotStatus" and node.attr in _MEMBER_NAMES
    return isinstance(node, ast.Constant) and node.value in _MEMBER_VALUES


def _definition_values(path: str, tree: ast.Module) -> set[int]:
    excluded: set[int] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        else:
            continue
        if isinstance(target, ast.Name) and (path, target.id) in DEFINITIONS:
            excluded.update(id(node) for node in ast.walk(value))
    return excluded


def hand_written_sets(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for path, source in sources.items():
        tree = ast.parse(source)
        excluded = _definition_values(path, tree)
        for node, owner in _walk(tree, ()):
            if not isinstance(node, ast.Tuple | ast.Set | ast.List):
                continue
            if id(node) in excluded or len(node.elts) < 2:
                continue
            if all(_is_member(elt) for elt in node.elts):
                found.append((path, owner, ast.unparse(node)))
    return sorted(found)


def _member_comparands(node: ast.BoolOp) -> int:
    want = (ast.Eq, ast.Is) if isinstance(node.op, ast.Or) else (ast.NotEq, ast.IsNot)
    count = 0
    for value in node.values:
        if (
            isinstance(value, ast.Compare)
            and len(value.ops) == 1
            and isinstance(value.ops[0], want)
        ):
            count += sum(_is_member(side) for side in (value.left, *value.comparators))
    return count


def hand_written_comparisons(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """멤버 둘 이상과 견주는 ``or`` 의 같음과 ``and`` 의 다름의 비교의 자리."""
    found: list[tuple[str, str, str]] = []
    for path, source in sources.items():
        for node, owner in _walk(ast.parse(source), ()):
            if isinstance(node, ast.BoolOp) and _member_comparands(node) >= 2:
                found.append((path, owner, ast.unparse(node)))
    return sorted(found)


_SINGLE_OPS = (ast.Eq, ast.NotEq, ast.Is, ast.IsNot)


def single_comparisons(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """멤버가 꼭 하나인 비교의 자리(중복 포함). 둘 이상의 검사가 센 비교는 뺀다."""
    found: list[tuple[str, str, str]] = []
    for path, source in sources.items():
        nodes = list(_walk(ast.parse(source), ()))
        counted = {
            id(value)
            for node, _ in nodes
            if isinstance(node, ast.BoolOp) and _member_comparands(node) >= 2
            for value in node.values
        }
        for node, owner in nodes:
            if (
                isinstance(node, ast.Compare)
                and len(node.ops) == 1
                and isinstance(node.ops[0], _SINGLE_OPS)
                and id(node) not in counted
                and sum(_is_member(s) for s in (node.left, *node.comparators)) == 1
            ):
                found.append((path, owner, ast.unparse(node)))
    return sorted(found)


def defined_names(source: str) -> set[str]:
    names: set[str] = set()
    for stmt in ast.parse(source).body:
        if isinstance(stmt, ast.Assign):
            names.update(t.id for t in stmt.targets if isinstance(t, ast.Name))
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            names.add(stmt.target.id)
    return names


def calls_of(
    sources: dict[str, str], names: frozenset[str]
) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for path, source in sources.items():
        for node, owner in _walk(ast.parse(source), ()):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in names
            ):
                found.append((path, owner, ast.unparse(node)))
    return sorted(found)


def attributes_of(
    sources: dict[str, str], names: frozenset[str]
) -> list[tuple[str, str, str]]:
    """이름이 ``names`` 에 든 속성을 읽는 자리(부르든 넘기든)."""
    return sorted(
        (path, owner, ast.unparse(node))
        for path, source in sources.items()
        for node, owner in _walk(ast.parse(source), ())
        if isinstance(node, ast.Attribute)
        and isinstance(node.ctx, ast.Load)
        and node.attr in names
    )


_DICT_CHANGES = frozenset(
    {"pop", "popitem", "clear", "update", "setdefault", "__delitem__", "__setitem__"}
)


def _is_bots(node: ast.expr) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "_bots"


def list_writes(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """이름이 ``_bots`` 인 속성이나 그 칸을 쓰거나 지우거나, 사전을 바꾸는 자리."""
    found: list[tuple[str, str, str]] = []
    for path, source in sources.items():
        for node, owner in _walk(ast.parse(source), ()):
            if isinstance(node, ast.Attribute | ast.Subscript):
                target = node.value if isinstance(node, ast.Subscript) else node
                wrote = _is_bots(target) and not isinstance(node.ctx, ast.Load)
                changes = (
                    isinstance(node, ast.Attribute)
                    and node.attr in _DICT_CHANGES
                    and _is_bots(node.value)
                )
                if wrote or changes:
                    found.append((path, owner, ast.unparse(node)))
    return sorted(found)


def _is_bots_get(node: ast.expr) -> bool:
    """``self._bots.get(...)`` (바다코끼리로 감싼 것 포함)."""
    if isinstance(node, ast.NamedExpr):
        node = node.value
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and ast.unparse(node.func.value) == "self._bots"
    )


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def hand_registration_checks(
    source: str,
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """손 꼴의 확인: (같은 봇인가, 그 id가 있는가)의 (파일, 둘러싼 함수, 글)."""
    same: list[tuple[str, str, str]] = []
    present: list[tuple[str, str, str]] = []
    for node, owner in _walk(ast.parse(source), ()):
        if not isinstance(node, ast.Compare) or len(node.ops) != 1:
            continue
        op, left, right = node.ops[0], node.left, node.comparators[0]
        row = (_MANAGER, owner, ast.unparse(node))
        if isinstance(op, ast.In | ast.NotIn) and ast.unparse(right) == "self._bots":
            present.append(row)
        elif isinstance(op, ast.Is | ast.IsNot) and _is_bots_get(left):
            (present if _is_none(right) else same).append(row)
    return sorted(same), sorted(present)


def outside_reads(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """감독자와 전이 모델 밖에서 감독자의 ``state`` 와 ``handled`` 를 읽는 자리."""
    found: list[tuple[str, str, str]] = []
    for path, source in sources.items():
        if path in _INSIDE:
            continue
        for node, owner in _walk(ast.parse(source), ()):
            if (
                isinstance(node, ast.Attribute)
                and node.attr in ("state", "handled")
                and "sup" in ast.unparse(node.value)
            ):
                found.append((path, owner, ast.unparse(node)))
    return sorted(found)


def outside_intents(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """감독자와 전이 모델 밖에서 의도(``Intent``)를 만드는 자리."""
    found: list[tuple[str, str, str]] = []
    for path, source in sources.items():
        if path in _INSIDE:
            continue
        for node, owner in _walk(ast.parse(source), ()):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "Intent"
            ):
                found.append((path, owner, ast.unparse(node)))
    return sorted(found)


def _rows(rows: list[tuple[str, str, str, str]]) -> list[tuple[str, str, str]]:
    assert all(reason for *_, reason in rows)
    return sorted((p, o, t) for p, o, t, _ in rows)


def entry_calls(source: str, entries: tuple[str, ...]) -> dict[str, list[str]]:
    """입구마다 몸(안의 함수와 람다 포함)에 있는 등록의 확인의 글."""
    found: dict[str, list[str]] = {}
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ClassDef) or node.name != "BotManager":
            continue
        for item in node.body:
            if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                if item.name in entries:
                    found[item.name] = [
                        ast.unparse(call)
                        for call in ast.walk(item)
                        if isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Attribute)
                        and call.func.attr in _REGISTRATION
                    ]
    return found


def manager_coroutines(source: str) -> list[str]:
    """``BotManager`` 의 본문에 바로 있는 코루틴의 이름(정의의 차례)."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef) and node.name == "BotManager":
            return [
                item.name
                for item in node.body
                if isinstance(item, ast.AsyncFunctionDef)
            ]
    return []


def _allowed_owners() -> set[str]:
    return {
        owner.removeprefix("BotManager.")
        for path, owner, _, _ in EXPECTED_REGISTRATION_CALLS
        if path == _MANAGER
    }


def classification_problems(source: str) -> list[str]:
    """코루틴마다 입구, 허용된 자리, 그 밖 가운데 꼭 하나에 드는지 본다."""
    actual = manager_coroutines(source)
    groups = {
        "입구": set(LIFECYCLE_ENTRIES),
        "허용된 자리": _allowed_owners() & set(actual),
        "그 밖": set(OTHER_COROUTINES),
    }
    problems = [
        f"{name}: {[g for g, names in groups.items() if name in names]}"
        for name in actual
        if sum(name in names for names in groups.values()) != 1
    ]
    stale = set().union(*groups.values()) - set(actual)
    problems += [f"{name}: 관리자에 없다" for name in sorted(stale)]
    problems += [
        f"{name}: 감독의 몸인데 입구가 아니다"
        for name in actual
        if name.endswith("_supervised") and name not in LIFECYCLE_ENTRIES
    ]
    return problems


def _expected_registration() -> list[tuple[str, str, str]]:
    return sorted((p, o, t) for p, o, t, _ in EXPECTED_REGISTRATION_CALLS)


# ── 실제 트리 ────────────────────────────────────────────────────


def test_no_hand_written_shown_set_outside_the_allowed_sites() -> None:
    assert all(reason for *_, reason in ALLOWED_LITERALS)
    expected = sorted((p, o, t) for p, o, t, _ in ALLOWED_LITERALS)
    assert hand_written_sets(_src_sources()) == expected


def test_no_hand_written_shown_comparison_outside_the_allowed_sites() -> None:
    assert all(reason for *_, reason in ALLOWED_COMPARISONS)
    expected = sorted((p, o, t) for p, o, t, _ in ALLOWED_COMPARISONS)
    assert hand_written_comparisons(_src_sources()) == expected


def test_treasury_literal_is_the_lifecycle_model_set() -> None:
    [text] = [
        text
        for path, owner, text in hand_written_sets(_src_sources())
        if (path, owner) == (_TREASURY, "Treasury._check_bot_stopped")
    ]
    wanted = {
        status.value
        for status in BotStatus
        if status not in lifecycle.ALIVE_SHOWN and status is not BotStatus.DELETED
    }
    assert set(ast.literal_eval(text)) == wanted


def test_single_member_comparisons_are_the_listed_sites() -> None:
    assert all(reason for *_, reason in ALLOWED_SINGLE_COMPARISONS)
    assert single_comparisons(_src_sources()) == _rows(ALLOWED_SINGLE_COMPARISONS)


def test_excluded_definitions_exist_in_the_lifecycle_model() -> None:
    names = {name for path, name in DEFINITIONS if path == _LIFECYCLE}
    defined = defined_names(_read(_LIFECYCLE))
    assert names <= defined
    shown = {n for n in defined if n.endswith("_SHOWN")} - {"NAMED_SHOWN"}
    assert shown == set(lifecycle.NAMED_SHOWN)


def test_registration_checks_are_the_listed_sites() -> None:
    assert all(reason for *_, reason in EXPECTED_REGISTRATION_CALLS)
    assert calls_of(_src_sources(), _REGISTRATION) == _expected_registration()


def test_every_manager_coroutine_is_classified() -> None:
    assert all(OTHER_COROUTINES.values())
    assert classification_problems(_read(_MANAGER)) == []


def test_public_coroutines_are_entries_or_listed() -> None:
    public = {n for n in manager_coroutines(_read(_MANAGER)) if not n.startswith("_")}
    entries = public & set(LIFECYCLE_ENTRIES)
    others = public & (set(OTHER_COROUTINES) | _allowed_owners())
    assert entries | others == public
    assert not entries & others


def test_lifecycle_entries_do_not_check_registration() -> None:
    found = entry_calls(_read(_MANAGER), LIFECYCLE_ENTRIES)
    assert sorted(found) == sorted(LIFECYCLE_ENTRIES)
    assert found == {name: [] for name in LIFECYCLE_ENTRIES}


def test_show_is_called_from_the_listed_sites() -> None:
    assert calls_of(_src_sources(), frozenset({"_show"})) == EXPECTED_SHOW_CALLS


def test_hand_registration_checks_are_the_listed_sites() -> None:
    same, present = hand_registration_checks(_read(_MANAGER))
    assert same == _rows(EXPECTED_SAME_BOT)
    assert present == _rows(EXPECTED_ID_LOOKUPS)


def test_lifecycle_entries_have_no_hand_same_bot_check() -> None:
    same, _ = hand_registration_checks(_read(_MANAGER))
    owners = {owner.removeprefix("BotManager.") for _, owner, _ in same}
    assert not owners & set(LIFECYCLE_ENTRIES)


def test_deleting_is_asked_only_at_the_listed_sites() -> None:
    sources = _src_sources()
    assert attributes_of(sources, _ASKS) == _rows(EXPECTED_DELETING_READS)
    callback = attributes_of(sources, frozenset({"_deleting"}))
    assert {(p, o) for p, o, _ in callback} == EXPECTED_DELETING_CALLBACK


def test_a_bot_leaves_the_list_only_after_the_saved_delete() -> None:
    sources = _src_sources()
    assert list_writes(sources) == _rows(EXPECTED_LIST_WRITES)
    names = frozenset({"_forget", "forget", "_save_deleted"})
    assert attributes_of(sources, names) == EXPECTED_FORGETS


def test_outside_reads_of_the_supervisor_are_the_listed_sites() -> None:
    assert outside_reads(_src_sources()) == _rows(EXPECTED_OUTSIDE_READS)


def test_outside_intents_are_the_listed_sites() -> None:
    assert outside_intents(_src_sources()) == _rows(EXPECTED_OUTSIDE_INTENTS)


# ── 대조군 ───────────────────────────────────────────────────────


def _replace_once(source: str, old: str, new: str) -> str:
    assert source.count(old) == 1, old
    return source.replace(old, new)


def test_control_hand_written_set_is_caught() -> None:
    sources = _src_sources()
    sources[_MANAGER] += (
        "\n\ndef _probe(bot: object) -> bool:\n"
        "    return bot in {BotStatus.STOPPED, BotStatus.ERROR}\n"
    )
    assert (
        _MANAGER,
        "_probe",
        "{BotStatus.STOPPED, BotStatus.ERROR}",
    ) in hand_written_sets(sources)


def test_control_hand_written_strings_are_caught() -> None:
    sources = {_MANAGER: "X = ['running', 'stopping']\n"}
    assert hand_written_sets(sources) == [
        (_MANAGER, "<module>", "['running', 'stopping']")
    ]


def test_control_set_outside_the_definitions_is_caught() -> None:
    sources = {_LIFECYCLE: "OTHER = frozenset({BotStatus.CREATED, BotStatus.ERROR})\n"}
    assert hand_written_sets(sources) == [
        (_LIFECYCLE, "<module>", "{BotStatus.CREATED, BotStatus.ERROR}")
    ]


def test_control_or_comparison_is_caught() -> None:
    sources = {
        _MANAGER: "def f(s):\n"
        "    return s == BotStatus.RUNNING or s == BotStatus.STOPPING\n"
        "def g(s):\n"
        "    return s != 'created' and s != 'stopped'\n"
        "def h(s):\n"
        "    return s == BotStatus.RUNNING or s is None\n"
        "def i(s):\n"
        "    return s is BotStatus.RUNNING or s is BotStatus.STOPPING\n"
        "def j(s):\n"
        "    return s is not BotStatus.CREATED and s is not BotStatus.STOPPED\n"
    }
    assert hand_written_comparisons(sources) == [
        (_MANAGER, "f", "s == BotStatus.RUNNING or s == BotStatus.STOPPING"),
        (_MANAGER, "g", "s != 'created' and s != 'stopped'"),
        (_MANAGER, "i", "s is BotStatus.RUNNING or s is BotStatus.STOPPING"),
        (_MANAGER, "j", "s is not BotStatus.CREATED and s is not BotStatus.STOPPED"),
    ]


def test_control_single_comparison_is_caught_once() -> None:
    sources = {
        _MANAGER: "def f(s):\n"
        "    return s is BotStatus.RUNNING\n"
        "def g(s):\n"
        "    return s == BotStatus.RUNNING or s == BotStatus.STOPPING\n"
        "def h(s):\n"
        "    return s != 'stopped' and s is not None\n"
    }
    assert single_comparisons(sources) == [
        (_MANAGER, "f", "s is BotStatus.RUNNING"),
        (_MANAGER, "h", "s != 'stopped'"),
    ]


def test_control_third_same_comparison_is_caught() -> None:
    sources = _src_sources()
    path = "src/ante/bot/bot.py"
    sources[path] = _replace_once(
        sources[path],
        "    async def on_external_signal(self, event: object) -> None:\n",
        "    async def on_external_signal(self, event: object) -> None:\n"
        "        if self.status != BotStatus.RUNNING:\n"
        "            return\n",
    )
    assert single_comparisons(sources) != _rows(ALLOWED_SINGLE_COMPARISONS)


def test_control_new_public_coroutine_is_caught() -> None:
    source = _replace_once(
        _read(_MANAGER),
        "    async def start_bot(self, bot_id: str) -> None:\n",
        "    async def probe_bot(self, bot_id: str) -> None:\n"
        "        return None\n\n"
        "    async def start_bot(self, bot_id: str) -> None:\n",
    )
    assert classification_problems(source) == ["probe_bot: []"]


def test_control_new_supervised_body_is_caught() -> None:
    source = _replace_once(
        _read(_MANAGER),
        "    async def start_bot(self, bot_id: str) -> None:\n",
        "    async def _probe_supervised(self, bot_id: str) -> None:\n"
        "        return None\n\n"
        "    async def start_bot(self, bot_id: str) -> None:\n",
    )
    assert classification_problems(source) == [
        "_probe_supervised: []",
        "_probe_supervised: 감독의 몸인데 입구가 아니다",
    ]


def test_control_registration_check_in_an_entry_is_caught() -> None:
    source = _read(_MANAGER)
    tree = ast.parse(source)
    start = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "start_bot"
    )
    lines = source.splitlines(keepends=True)
    first = start.body[0]
    indent = " " * first.col_offset
    lines.insert(first.lineno - 1, f"{indent}self._require_registered(bot)\n")
    mutated = "".join(lines)
    assert entry_calls(mutated, LIFECYCLE_ENTRIES)["start_bot"] == [
        "self._require_registered(bot)"
    ]
    assert calls_of({_MANAGER: mutated}, _REGISTRATION) != _expected_registration()


def test_control_removed_registration_check_is_caught() -> None:
    source = _replace_once(
        _read(_MANAGER),
        "                self._require_registered(bot)\n",
        "                pass\n",
    )
    assert calls_of({_MANAGER: source}, _REGISTRATION) != _expected_registration()


def test_control_registration_check_in_a_revoke_is_caught() -> None:
    source = _replace_once(
        _read(_MANAGER),
        '        old_meta = getattr(bot._strategy_cls, "meta", None)\n',
        "        if not self._is_registered(bot):\n"
        "            return\n"
        '        old_meta = getattr(bot._strategy_cls, "meta", None)\n',
    )
    assert calls_of({_MANAGER: source}, _REGISTRATION) != _expected_registration()


@pytest.mark.parametrize(
    ("line", "text"),
    [
        ("if self.is_bot_deleting(bot_id):", "self.is_bot_deleting"),
        ("if self._get_bot(bot_id).deleting:", "self._get_bot(bot_id).deleting"),
    ],
)
def test_control_another_deleting_question_is_caught(line: str, text: str) -> None:
    head = "    async def _settle_account(\n"
    source = _replace_once(
        _read(_MANAGER),
        head,
        "    async def _probe(self, bot_id: str) -> None:\n"
        "        await asyncio.sleep(0)\n"
        f"        {line}\n"
        "            return\n\n" + head,
    )
    found = attributes_of({_MANAGER: source}, _ASKS)
    assert (_MANAGER, "BotManager._probe", text) in found
    assert len(found) == len(attributes_of({_MANAGER: _read(_MANAGER)}, _ASKS)) + 1


@pytest.mark.parametrize(
    ("line", "text"),
    [
        ("del self._bots[bot_id]", "self._bots[bot_id]"),
        ("manager._bots.pop(bot_id, None)", "manager._bots.pop"),
        ("self._bots = {}", "self._bots"),
        ("self._bots[bot_id] = bot", "self._bots[bot_id]"),
        ("bot = self._bots[bot_id]", None),
        ("bot = self._bots.get(bot_id)", None),
    ],
)
def test_control_another_list_write_is_caught(line: str, text: str | None) -> None:
    source = f"def _probe(self, manager, bot_id, bot):\n    {line}\n"
    wanted = [] if text is None else [(_MANAGER, "_probe", text)]
    assert list_writes({_MANAGER: source}) == wanted


def test_control_hand_same_bot_check_is_caught() -> None:
    source = _replace_once(
        _read(_MANAGER),
        "        bot.config = old_config\n        try:\n",
        "        bot.config = old_config\n"
        "        if self._bots.get(bot.bot_id) is not bot:\n"
        "            return\n"
        "        try:\n",
    )
    same, _ = hand_registration_checks(source)
    assert (
        _MANAGER,
        "BotManager._rollback_update",
        "self._bots.get(bot.bot_id) is not bot",
    ) in same


def test_control_hand_id_lookups_are_caught() -> None:
    source = (
        "class BotManager:\n"
        "    def a(self, i):\n"
        "        return i in self._bots\n"
        "    def b(self, i):\n"
        "        return self._bots.get(i) is None\n"
        "    def c(self, i):\n"
        "        return (x := self._bots.get(i)) is not None\n"
        "    def d(self, i, bot):\n"
        "        return self._bots.get(i) is bot\n"
        "    def e(self, i):\n"
        "        bot = self._bots.get(i)\n"
        "        return bot is None\n"
    )
    same, present = hand_registration_checks(source)
    assert same == [(_MANAGER, "BotManager.d", "self._bots.get(i) is bot")]
    assert present == [
        (_MANAGER, "BotManager.a", "i in self._bots"),
        (_MANAGER, "BotManager.b", "self._bots.get(i) is None"),
        (_MANAGER, "BotManager.c", "(x := self._bots.get(i)) is not None"),
    ]


def test_control_another_outside_read_is_caught() -> None:
    sources = _src_sources()
    sources[_MANAGER] += (
        "\n\ndef _probe(supervisor: object) -> object:\n"
        "    return supervisor.handled, supervisor.state.stage\n"
    )
    found = outside_reads(sources)
    assert (_MANAGER, "_probe", "supervisor.handled") in found
    assert (_MANAGER, "_probe", "supervisor.state") in found


def test_control_another_outside_intent_is_caught() -> None:
    sources = _src_sources()
    sources[_MANAGER] += (
        "\n\ndef _probe(supervisor: object) -> None:\n"
        "    supervisor.put(Intent(Desired.STOP, IntentReason.COMMAND, None))\n"
    )
    assert (
        _MANAGER,
        "_probe",
        "Intent(Desired.STOP, IntentReason.COMMAND, None)",
    ) in outside_intents(sources)


def test_control_third_show_call_is_caught() -> None:
    source = _read(_EXECUTOR) + (
        "\n\nclass _Probe:\n"
        "    def _p(self) -> None:\n"
        "        self._show(BotStatus.STOPPED)\n"
    )
    assert calls_of({_EXECUTOR: source}, frozenset({"_show"})) == sorted(
        [
            *EXPECTED_SHOW_CALLS,
            (_EXECUTOR, "_Probe._p", "self._show(BotStatus.STOPPED)"),
        ]
    )


def test_control_fail_closed_showing_stopped_is_caught() -> None:
    source = _replace_once(
        _read(_EXECUTOR),
        "        self._show(BotStatus.ERROR)\n",
        "        self._show(BotStatus.STOPPED)\n",
    )
    assert calls_of({_EXECUTOR: source}, frozenset({"_show"})) != EXPECTED_SHOW_CALLS
