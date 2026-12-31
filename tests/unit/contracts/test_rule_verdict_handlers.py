"""판정의 길의 예외를 거부로 끝내는 장치를 소스에서 잠근다 (#3901).

- ``src/ante/rule`` 의 구독은 모두 분류표에 있고, 주문을 판정하는 처리기는 그 장치를
  쓴다.
- 정정의 거부는 한 곳에서만 만든다. 정정과 새 주문의 거부를 낸 갈래는 바로 돌아간다.
- 판정의 길의 파일에서 예외를 받는 자리는 종류와 무관하게 까닭과 함께 적은 목록과
  같다.
- 장치가 기대는 사실과 차례가 지켜진다.
- 정정의 승인을 세우고, 되돌리고, 읽는 자리가 하나씩이고 승인은 판정의 마지막 문장이다
  (#3911). 룰의 결과가 주문을 막는지는 ``refuses`` 하나로 정한다.

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 붉어지는지 본다.
"""

from __future__ import annotations

import ast
import functools
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest

from ante.rule.engine import RuleEngine

_SRC = Path(__file__).resolve().parents[3] / "src" / "ante"
_ENGINE = "rule/engine.py"
_GATEWAY = "gateway/gateway.py"
_ENDING = "eventbus/ending.py"
_GUARD = "_fails_closed"

VERDICTS = {
    ("OrderRequestEvent", "_on_order_request"): "_refuse_failed_request",
    ("OrderModifyEvent", "_on_order_modify"): "_refuse_failed_modify",
}
"""주문을 판정하는 구독과, 예외를 거부로 끝내는 메서드."""

OTHERS = {
    ("ConfigChangedEvent", "_on_config_changed"): (
        "주문의 판정이 아니다. 새 룰을 끝까지 만든 뒤에만 바꾸므로 실패하면 이전 룰로 "
        "계속 판정한다"
    ),
}

_ANY = "Exception"
_VALUES = "(OverflowError, ValueError, TypeError)"
_RULES = "rule/global_rules.py"
_GATE = "account/gate.py"
_VERDICT_FILES = (
    _ENGINE,
    _RULES,
    "rule/strategy_rules.py",
    "rule/base.py",
    _GATE,
)
"""판정이 도는 소스. 처리기, 룰, 계좌의 상태와 준비의 확인이다."""

EXCEPTS: dict[tuple[str, str], tuple[tuple[str, ...], str]] = {
    (_ENGINE, "_await_or_nan"): ((_ANY,), "조회의 실패를 값이 아닌 수로 바꾼다"),
    (_ENGINE, "_changed_after"): (
        ("(ValueError, TypeError, OverflowError)",),
        "읽을 수 없는 시각은 바뀌지 않은 것이라 매수를 거부한다",
    ),
    (_ENGINE, "_is_finite_quantity"): ((_VALUES,), "유한한 수가 아니다"),
    (_ENGINE, "_coerce_finite_optional_price"): ((_VALUES,), "거부에 싣는 값의 변환"),
    (_ENGINE, "_safe_str"): ((_ANY,), "글의 변환"),
    (_ENGINE, "_safe_repr"): ((_ANY,), "글의 변환"),
    (_ENGINE, "_safe_order_id"): ((_ANY, _ANY), "글의 변환"),
    (_ENGINE, "_fails_closed.decorate.guarded"): (
        (_ANY, _ANY),
        "예외를 거부로, 그 실패는 로그로",
    ),
    (_ENGINE, "RuleEngine._build_rules"): ((_ANY,), "원인을 남기고 다시 올린다"),
    (_ENGINE, "RuleEngine._sorted_rules"): ((_ANY,), "원인을 남기고 다시 올린다"),
    (_ENGINE, "RuleEngine._query_treasury_data"): (
        (_ANY, _ANY, _ANY),
        "매수는 거부, 그 밖은 채움",
    ),
    (_ENGINE, "RuleEngine._query_order_symbol_position"): (
        (_ANY,),
        "매수는 거부, 그 밖은 채움",
    ),
    (_ENGINE, "RuleEngine._changed_since_sync"): (
        ("(ValueError, TypeError)",),
        "읽을 수 없는 동기화의 범위는 바뀌지 않은 것이라 매수를 거부한다",
    ),
    (_ENGINE, "RuleEngine._unrecovered_buy_age_seconds"): (
        ("(ValueError, TypeError)",),
        "읽을 수 없는 제출 시각은 미복구 매수로 세지 않는다(스펙)",
    ),
    (_ENGINE, "RuleEngine._resolve_account_meta"): ((_ANY,), "제 사유로 거부"),
    (_ENGINE, "RuleEngine._tell_refusal"): ((_ANY,), "거부를 낸 뒤의 알림"),
    (_ENGINE, "RuleEngine._execute_actions"): (
        ("AccountDeletedException",),
        "거부를 낸 뒤의 조치",
    ),
    (_ENGINE, "RuleEngine._swap_account_rules"): ((_ANY,), "이전 룰을 그대로 둔다"),
    (_ENGINE, "RuleEngine._reload_strategy_rules"): (
        (_ANY,),
        "이전 룰을 그대로 둔다",
    ),
    (_ENGINE, "RuleEngine._on_config_changed"): (
        ("(json.JSONDecodeError, TypeError)",),
        "이전 룰을 그대로 둔다",
    ),
    (_RULES, "_is_finite_numeric"): ((_VALUES,), "설정의 검사"),
    (_RULES, "_parse_trading_hours"): (("ValueError",), "설정의 검사"),
    (_RULES, "TradingHoursRule.__init__"): (("ValueError",), "설정의 검사"),
    (_RULES, "TradingHoursRule.validate_config"): (("ValueError",), "설정의 검사"),
    (_RULES, "TradingHoursRule.evaluate"): (
        ("(ZoneInfoNotFoundError, ValueError)",),
        "모르는 시간대는 거부한다",
    ),
    (_GATE, "resolve_account_status"): ((_ANY,), "읽지 못한 상태는 거부한다"),
    (_GATE, "not_ready_reason"): ((_ANY,), "막은 뒤의 사유의 글"),
    (_GATE, "active_trading_blocked"): ((_ANY,), "읽지 못한 준비는 막는다"),
}
"""예외를 받는 자리마다 받는 종류(소스의 차례)와 까닭."""

APPROVALS = [
    (
        _GATEWAY,
        "APIGateway._on_order_modify",
        "getattr(event, '_approved', False)",
    ),
    (
        _GATEWAY,
        "APIGateway._on_order_modify",
        "object.__setattr__(event, '_approved', False)",
    ),
    (_ENGINE, "_approve", "object.__setattr__(event, '_approved', True)"),
]
"""정정의 승인의 표지를 다루는 자리 전부."""

APPROVERS = [
    ("cli/commands/approval.py", "approve"),
    (_ENGINE, "RuleEngine._on_order_modify"),
    ("treasury/treasury.py", "Treasury._on_order_validated"),
]
"""``_approve`` 라는 이름을 쓰는 자리. 엔진의 것 말고는 이름만 같다(결재, 자금)."""

JUDGES = {
    "RuleEngine.evaluate": 3,
    "RuleEngine._aggregate_results": 1,
    "RuleEngine._on_order_request": 1,
    "RuleEngine._on_order_modify": 1,
}
"""엔진에서 룰의 결과가 주문을 막는지를 ``refuses`` 에 묻는 자리의 수."""

NAMED_RESULTS = {
    ("RuleEngine._aggregate_results", "PASS"): (1, "종합의 처음 값"),
    ("RuleEngine._aggregate_results", "WARN"): (2, "막지 않는 결과에서 경고를 고른다"),
    ("RuleEngine._on_order_request", "WARN"): (2, "승인한 뒤의 경고의 알림"),
}
"""엔진이 ``RuleResult`` 의 값을 직접 쓰는 자리의 수와 까닭."""

FORWARDS = {
    (_GATEWAY, "_publish_submitted", "submitted: OrderSubmittedEvent"),
    ("bot/bot.py", "_send", "event: Any"),
    (_ENDING, "tell", "end: Event"),
    ("trade/fill_applier.py", "publish_direct", "event: OrderFilledEvent"),
}
"""받은 이벤트를 발행하는 함수와 그 매개변수. 부르는 쪽이 갓 만든 다른 이벤트를 낸다.

``Bot._send`` 는 시그널에서 갓 만든 주문 요청만 받는다(부르는 자리는
``Bot._publish_signals`` 하나다).
``Ending.tell`` 은 끝 이벤트만 받는다(``test_order_endings`` 가 잠근다).
"""

type _Sources = Mapping[str, str]
type _Function = ast.FunctionDef | ast.AsyncFunctionDef


@functools.cache
def _sources() -> dict[str, str]:
    return {
        path.relative_to(_SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(_SRC.rglob("*.py"))
    }


@functools.cache
def _parsed(text: str) -> ast.Module:
    return ast.parse(text)


def _walk(node: ast.AST, owner: str = "") -> Iterator[tuple[str, ast.AST]]:
    """노드마다 그것을 담은 클래스와 함수의 이름을 붙인다."""
    for child in ast.iter_child_nodes(node):
        yield owner, child
        inner = owner
        if isinstance(child, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            inner = f"{owner}.{child.name}".lstrip(".")
        yield from _walk(child, inner)


def _nodes(sources: _Sources, start: str = "") -> Iterator[tuple[str, str, ast.AST]]:
    for path, text in sources.items():
        if path.startswith(start):
            for owner, node in _walk(_parsed(text)):
                yield path, owner, node


def _name(node: ast.AST | None) -> str:
    return str(getattr(node, "attr", getattr(node, "id", "")))


def _function(sources: _Sources, path: str, name: str) -> _Function:
    [found] = [
        node
        for _, _, node in _nodes({path: sources[path]})
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name == name
    ]
    return found


def _body(function: _Function) -> list[ast.stmt]:
    """독스트링과 함수 안의 import를 뺀 몸."""
    return [
        statement
        for statement in function.body
        if not isinstance(statement, ast.Import | ast.ImportFrom)
        and not (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
        )
    ]


def subscriptions(
    sources: _Sources, start: str = ""
) -> dict[tuple[str, str, str], int]:
    """(파일, 이벤트, 처리기)마다 구독의 순위."""
    found = {}
    for path, _, node in _nodes(sources, start):
        if isinstance(node, ast.Call) and _name(node.func) == "subscribe":
            if len(node.args) < 2:
                continue
            priority = [k.value for k in node.keywords if k.arg == "priority"]
            priority += node.args[2:]
            rank = ast.literal_eval(priority[0]) if _literal(priority) else 0
            found[path, _name(node.args[0]), _name(node.args[1])] = rank
    return found


def _literal(nodes: list[ast.expr]) -> bool:
    return bool(nodes) and isinstance(nodes[0], ast.Constant)


def unclassified(sources: _Sources) -> set[tuple[str, str]]:
    """규칙 모듈의 구독 가운데 분류표와 다른 것."""
    here = {(event, handler) for _, event, handler in subscriptions(sources, "rule/")}
    return here ^ (VERDICTS.keys() | OTHERS.keys())


def unguarded(sources: _Sources) -> set[str]:
    """그 장치를 맨 바깥에 쓰지 않는 판정의 처리기."""
    found = set()
    for (_, handler), refusal in VERDICTS.items():
        decorators = _function(sources, _ENGINE, handler).decorator_list
        if [ast.unparse(d) for d in decorators] != [f"{_GUARD}({refusal})"]:
            found.add(handler)
    return found


def modify_refusal_sites(sources: _Sources) -> set[tuple[str, str]]:
    """규칙 모듈에서 정정의 거부의 이벤트를 만드는 자리."""
    return {
        (path, owner)
        for path, owner, node in _nodes(sources, "rule/")
        if isinstance(node, ast.Call) and _name(node.func) == "OrderModifyRejectedEvent"
    }


def excepts(sources: _Sources) -> dict[tuple[str, str], tuple[str, ...]]:
    """판정의 길의 파일에서 예외를 받는 자리마다 그 종류. ``suppress`` 도 센다."""
    found: dict[tuple[str, str], tuple[str, ...]] = {}
    for start in _VERDICT_FILES:
        for path, owner, node in _nodes(sources, start):
            if isinstance(node, ast.ExceptHandler):
                kind = ast.unparse(node.type) if node.type else ""
            elif isinstance(node, ast.Call) and _name(node.func) == "suppress":
                kind = ast.unparse(node)
            else:
                continue
            found[path, owner] = (*found.get((path, owner), ()), kind)
    return found


def claims(sources: _Sources) -> set[tuple[str, str, str]]:
    """정정의 거부를 다루는 자리와 그 문장."""
    return {
        (path, owner, ast.unparse(node))
        for path, owner, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and any(
            isinstance(arg, ast.Constant) and arg.value == "_consumed"
            for arg in node.args
        )
    }


def approvals(sources: _Sources) -> list[tuple[str, str, str]]:
    """정정의 승인의 표지의 이름이 나오는 자리마다 그 호출(호출이 아니면 그 글)."""
    found, within = [], set()
    for path, owner, node in _nodes(sources):
        if isinstance(node, ast.Call):
            named = [a for a in node.args if _is_approval(a)]
            within |= {id(a) for a in named}
            found += [(path, owner, ast.unparse(node)) for _ in named]
        elif _is_approval(node) and id(node) not in within:
            found.append((path, owner, ast.unparse(node)))
    return sorted(found)


def _is_approval(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return bool(node.value == "_approved")
    return _name(node) == "_approved"


def approvers(sources: _Sources) -> list[tuple[str, str]]:
    """``_approve`` 를 부르거나 꺼내는 자리."""
    return sorted(
        (path, owner)
        for path, owner, node in _nodes(sources)
        if isinstance(node, ast.Name | ast.Attribute | ast.alias)
        and "_approve" in (_name(node), getattr(node, "name", ""))
    )


def judges(sources: _Sources) -> Counter[str]:
    """엔진에서 ``refuses`` 를 부르는 자리."""
    return Counter(
        owner
        for _, owner, node in _nodes(sources, _ENGINE)
        if isinstance(node, ast.Call) and _name(node.func) == "refuses"
    )


def named_results(sources: _Sources) -> Counter[tuple[str, str]]:
    """엔진에서 ``RuleResult`` 의 값을 직접 쓰는 자리."""
    return Counter(
        (owner, node.attr)
        for _, owner, node in _nodes(sources, _ENGINE)
        if isinstance(node, ast.Attribute) and _name(node.value) == "RuleResult"
    )


REFUSERS = {
    "_on_order_modify": {"_reject_modify"},
    "_on_order_request": {
        "_refuse",
        "_refuse_price",
        "_refuse_missing_fill",
        "_refuses_order_type",
    },
}
"""판정의 처리기마다 거부를 내는 메서드. ``_refuses_order_type`` 은 조건이 부른다."""

AFTER = {"build_not_ready_notification", "_execute_actions"}
"""거부를 낸 뒤 돌아가기 앞에 둘 수 있는 문장이 부르는 이름."""


def _named_in(node: ast.AST) -> set[str]:
    return {_name(call.func) for call in ast.walk(node) if isinstance(call, ast.Call)}


def unreturned(sources: _Sources) -> list[int]:
    """판정에서 거부를 낸 뒤 바로 돌아가지 않는 갈래. 거부가 갈래의 밖이어도 센다."""
    found = []
    for handler, refusers in REFUSERS.items():
        function = _function(sources, _ENGINE, handler)
        blocks = [function.body]
        for node in ast.walk(function):
            if isinstance(node, ast.If):
                blocks += [node.body, node.orelse]
                if _named_in(node.test) & refusers:
                    [*_, last] = node.body
                    found += [] if isinstance(last, ast.Return) else [node.lineno]
            elif isinstance(node, ast.For | ast.While | ast.With | ast.AsyncWith):
                blocks.append(node.body)
        for block in blocks:
            for place, statement in enumerate(block):
                if isinstance(statement, ast.Expr) and _named_in(statement) & refusers:
                    rest = block[place + 1 :]
                    if not _goes_back(rest):
                        found.append(statement.lineno)
    return found


def _goes_back(rest: list[ast.stmt]) -> bool:
    """거부의 뒤의 문장이 돌아감이거나, 알림과 조치 하나 뒤의 돌아감이다."""
    if len(rest) == 2 and _named_in(rest[0]) & AFTER:
        rest = rest[1:]
    return len(rest) == 1 and isinstance(rest[0], ast.Return)


def copiers(sources: _Sources) -> set[str]:
    """``copy`` 를 가져오는 파일. 사본에는 표지가 옮겨 갈 수 있다."""
    return {
        path
        for path, _, node in _nodes(sources)
        if isinstance(node, ast.Import | ast.ImportFrom)
        and "copy" in (getattr(node, "module", ""), *(a.name for a in node.names))
    }


def modify_makers(sources: _Sources) -> list[tuple[str, str, bool]]:
    """정정의 이벤트를 만드는 자리마다, 만든 값을 그 자리에서 바로 발행하는지."""
    found, sent = [], set()
    for path, owner, node in _nodes(sources):
        if not isinstance(node, ast.Call):
            continue
        if _name(node.func) == "publish":
            sent |= {id(arg) for arg in node.args}
        elif _name(node.func) == "OrderModifyEvent":
            found.append((path, owner, id(node) in sent))
    return found


def republishers(sources: _Sources) -> set[tuple[str, str, str]]:
    """매개변수(다른 이름에 옮긴 것도)를 그대로 발행하는 함수와 그 매개변수."""
    found = set()
    for path, _, node in _nodes(sources):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        inside = list(ast.walk(node))
        given = {a.arg: ast.unparse(a) for a in inside if isinstance(a, ast.arg)}
        for statement in sorted(
            (s for s in inside if isinstance(s, ast.Assign | ast.AnnAssign)),
            key=lambda s: s.lineno,
        ):
            if _name(statement.value) in given:
                targets = getattr(statement, "targets", None) or [statement.target]
                given |= {_name(x): given[_name(statement.value)] for x in targets}
        found |= {
            (path, node.name, given[_name(arg)])
            for call in inside
            if isinstance(call, ast.Call)
            and (
                _name(call.func) == "publish" or ast.unparse(call.func) == "ending.tell"
            )
            for arg in (*call.args, *(k.value for k in call.keywords))
            if _name(arg) in given
        }
    return found


def disorders(sources: _Sources) -> list[str]:
    """장치가 기대는 차례 가운데 서지 않는 것."""
    found = []
    first = _body(_function(sources, _ENGINE, "_reject_modify"))[0]
    if ast.unparse(first) != "_consume(event)":
        found.append("거부의 메서드의 차례")
    first = _body(_function(sources, _ENGINE, "_refuse_failed_modify"))[0]
    if ast.unparse(first) != "decided = _consume(event)":
        found.append("예외를 거부로 끝내는 메서드의 차례")
    guarded = _body(_function(sources, _ENGINE, "guarded"))
    if len(guarded) != 1 or not isinstance(guarded[0], ast.Try):
        return [*found, "장치가 처리기를 통째로 감싸지 않는다"]
    [handler] = guarded[0].handlers
    if _name(handler.type) != "Exception":
        found.append("장치가 받는 것이 Exception이 아니다")
    inner = handler.body[0]
    if not isinstance(inner, ast.Try) or [ast.unparse(s) for s in inner.body] != [
        "await refuse(self, event, exc)"
    ]:
        found.append("장치의 차례")
    asked = _body(_function(sources, _GATEWAY, "_on_order_modify"))
    plain = [
        s for s in asked if not isinstance(s, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    refused, account, approved, used = plain[:4]
    [guard] = _function(sources, _GATEWAY, "_on_order_modify").decorator_list
    if [ast.unparse(guard), *(ast.unparse(s) for s in (refused, account, used))] != [
        "always_ends(OrderModifyEvent, _refuse_modify)",
        "if getattr(event, '_consumed', False):\n    ending.leave()\n    return",
        "account_id = event.account_id",
        "object.__setattr__(event, '_approved', False)",
    ] or not (
        isinstance(approved, ast.If)
        and ast.unparse(approved.test)
        == "getattr(event, '_approved', False) is not True"
        and isinstance(approved.body[-1], ast.Return)
        and not approved.orelse
    ):
        found.append("게이트웨이의 차례")
    last = _body(_function(sources, _ENGINE, "_on_order_modify"))[-1]
    if ast.unparse(last) != "_approve(event)":
        found.append("승인이 판정의 마지막 문장이 아니다")
    return found


# ── 지금의 소스 ──


def test_every_subscription_of_the_rules_is_classified() -> None:
    assert unclassified(_sources()) == set()


def test_every_verdict_ends_an_exception_in_a_refusal() -> None:
    assert unguarded(_sources()) == set()


def test_the_guard_keeps_the_names_of_the_handlers() -> None:
    """로그와 계약 테스트가 처리기의 이름으로 자리를 찾는다."""
    for _, handler in VERDICTS:
        method = getattr(RuleEngine, handler)
        assert method.__qualname__ == f"RuleEngine.{handler}"
        assert method.__doc__


def test_a_modify_is_refused_in_one_place() -> None:
    assert modify_refusal_sites(_sources()) == {(_ENGINE, "RuleEngine._reject_modify")}


def test_the_exceptions_are_taken_only_at_the_listed_places() -> None:
    listed = {site: kinds for site, (kinds, _) in EXCEPTS.items()}
    assert excepts(_sources()) == listed


def test_the_order_events_have_only_the_known_receivers() -> None:
    """주문과 정정의 이벤트를 받는 곳이 아는 곳뿐이다."""
    found = {
        (event, path, handler): rank
        for (path, event, handler), rank in subscriptions(_sources()).items()
        if event in ("OrderRequestEvent", "OrderModifyEvent")
    }
    assert found == {
        ("OrderRequestEvent", _ENGINE, "_on_order_request"): 100,
        ("OrderModifyEvent", _ENGINE, "_on_order_modify"): 100,
        ("OrderModifyEvent", _GATEWAY, "_on_order_modify"): 50,
    }


def test_the_modify_event_is_named_only_by_its_sender_and_receivers() -> None:
    """위의 검사가 보지 못하는 꼴의 구독이 없다."""
    named = {
        path
        for path, _, node in _nodes(_sources())
        if isinstance(node, ast.Name | ast.Attribute | ast.alias)
        and "OrderModifyEvent" in (_name(node), getattr(node, "name", ""))
    }
    assert named == {"bot/bot.py", _ENDING, _GATEWAY, _ENGINE}


def test_a_refused_modify_stays_refused() -> None:
    """거부된 정정은 풀리지 않는다."""
    assert claims(_sources()) == {
        (_ENGINE, "_consume", "getattr(event, '_consumed', False)"),
        (_ENGINE, "_consume", "object.__setattr__(event, '_consumed', True)"),
        (
            _GATEWAY,
            "APIGateway._on_order_modify",
            "getattr(event, '_consumed', False)",
        ),
    }


def test_the_approval_of_a_modify_is_handled_only_at_the_listed_places() -> None:
    """승인을 세우고, 되돌리고, 읽는 자리가 하나씩이다."""
    assert approvals(_sources()) == APPROVALS


def test_the_approval_is_given_in_one_place() -> None:
    assert approvers(_sources()) == APPROVERS


def test_a_refused_modify_or_order_goes_no_further() -> None:
    assert unreturned(_sources()) == []


def test_nothing_in_the_source_copies_an_object() -> None:
    assert copiers(_sources()) == set()


def test_a_modify_is_made_in_one_place_and_published_there() -> None:
    """정정의 이벤트는 한 자리에서 만들고, 만든 그 자리에서 한 번 발행한다."""
    assert modify_makers(_sources()) == [
        ("bot/bot.py", "Bot._publish_actions.lane", True)
    ]


def test_no_received_event_is_published_again() -> None:
    """받은 정정을 다시 발행하는 함수가 없다. 받은 것을 내는 셋은 다른 이벤트다."""
    assert republishers(_sources()) == FORWARDS


def test_the_meaning_of_a_result_is_asked_in_one_function() -> None:
    """룰의 결과가 주문을 막는지는 ``refuses`` 에만 묻는다.

    승인의 이벤트를 만드는 자리와 규칙을 지나지 않는 제출의 수는
    ``test_order_type_definitions`` 가 잠근다.
    """
    assert judges(_sources()) == JUDGES
    assert named_results(_sources()) == {
        site: count for site, (count, _) in NAMED_RESULTS.items()
    }


def test_the_guard_keeps_its_order() -> None:
    """장치가 기대는 차례가 지켜진다."""
    assert disorders(_sources()) == []


# ── 대조군 ──


def _changed(path: str, old: str, new: str) -> dict[str, str]:
    text = _sources()[path]
    assert text.count(old) == 1, (path, old, text.count(old))
    return {**_sources(), path: text.replace(old, new)}


@pytest.mark.parametrize("refusal", list(VERDICTS.values()))
def test_a_handler_without_the_guard_is_found(refusal: str) -> None:
    changed = _changed(_ENGINE, f"    @{_GUARD}({refusal})\n", "")
    assert len(unguarded(changed)) == 1


def test_a_new_subscription_is_found() -> None:
    line = "self._eventbus.subscribe(ConfigChangedEvent, self._on_config_changed)\n"
    new = "        self._eventbus.subscribe(OrderCancelEvent, self._on_order_cancel)\n"
    changed = _changed(_ENGINE, line, line + new)
    assert unclassified(changed) == {("OrderCancelEvent", "_on_order_cancel")}


def test_a_new_subscription_in_another_file_is_found() -> None:
    text = _sources()["rule/manager.py"]
    extra = "\n\ndef _sneak(bus, x):\n    bus.subscribe(OrderModifyEvent, x.peek)\n"
    changed = {**_sources(), "rule/manager.py": text + extra}
    assert unclassified(changed) == {("OrderModifyEvent", "peek")}


_LOOKUP = "            record = await self._order_tracker.get(event.order_id)\n"
_EVALUATION = "                evaluation = rule.evaluate(context)\n"


@pytest.mark.parametrize("kind", ["Exception", "TimeoutError", "(KeyError, OSError)"])
@pytest.mark.parametrize(
    ("line", "owner"),
    [(_LOOKUP, "_on_order_modify"), (_EVALUATION, "evaluate")],
)
def test_a_new_except_of_any_kind_is_found(line: str, owner: str, kind: str) -> None:
    pad = line[: len(line) - len(line.lstrip())]
    taken = f"{pad}try:\n    {line}{pad}except {kind}:\n{pad}    return\n"
    site = (_ENGINE, f"RuleEngine.{owner}")
    found = excepts(_changed(_ENGINE, line, taken))
    before = excepts(_sources())
    assert Counter(found[site]) - Counter(before.get(site, ())) == Counter([kind])
    assert {s for s in found if found[s] != before.get(s)} == {site}


@pytest.mark.parametrize("call", ["contextlib.suppress", "suppress"])
def test_a_suppressed_exception_is_found(call: str) -> None:
    taken = f"            with {call}(KeyError):\n    {_LOOKUP}"
    found = excepts(_changed(_ENGINE, _LOOKUP, taken))
    assert f"{call}(KeyError)" in found[_ENGINE, "RuleEngine._on_order_modify"]


def test_a_wider_except_in_a_rule_is_found() -> None:
    old = "except (ZoneInfoNotFoundError, ValueError):"
    changed = _changed(_RULES, old, "except (ZoneInfoNotFoundError, KeyError):")
    assert excepts(changed) != excepts(_sources())


def _reordered_refusal(text: str) -> str:
    """거부의 메서드의 차례를 바꾼다."""
    start = text.index("        _consume(event)\n")
    end = text.index("\n    @", start)
    moved = text[start:end].removeprefix("        _consume(event)\n")
    return f"{text[:start]}{moved.rstrip()}\n        _consume(event)\n{text[end:]}"


def _reordered_failure(text: str) -> str:
    """예외를 거부로 끝내는 메서드의 차례를 바꾼다."""
    line = "        decided = _consume(event)\n"
    return text.replace(line, f'        logger.error("정정")\n{line}')


def _swallows_cancellation(text: str) -> str:
    return text.replace(
        "            except Exception as exc:\n                try:",
        "            except BaseException as exc:\n                try:",
    )


@pytest.mark.parametrize(
    "change", [_reordered_refusal, _reordered_failure, _swallows_cancellation]
)
def test_a_guard_out_of_order_is_found(change: Callable[[str], str]) -> None:
    text = _sources()[_ENGINE]
    changed = change(text)
    assert changed != text
    assert len(disorders({**_sources(), _ENGINE: changed})) == 1


def test_a_gateway_out_of_order_is_found() -> None:
    line = (
        'if getattr(event, "_consumed", False):\n'
        "            ending.leave()\n            return\n"
    )
    assert len(disorders(_changed(_GATEWAY, line, "pass\n"))) == 1


_USED = '        object.__setattr__(event, "_approved", False)\n'
_GIVEN = "        _approve(event)\n"


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_GATEWAY, _USED, ""),
        (_GATEWAY, _USED, f"        await self._warm()\n{_USED}"),
        (_GATEWAY, '"_approved", False) is not True', '"_approved", True) is not True'),
        (_ENGINE, _GIVEN, ""),
        (_ENGINE, _GIVEN, f"{_GIVEN}        self._told()\n"),
    ],
    ids=["kept", "waited", "granted", "never", "not_last"],
)
def test_an_approval_out_of_order_is_found(path: str, old: str, new: str) -> None:
    assert len(disorders(_changed(path, old, new))) == 1


@pytest.mark.parametrize(
    "line",
    [
        'object.__setattr__(event, "_approved", True)',
        "event._approved = True",
        'NAME = "_approved"',
        "print(event._approved)",
    ],
)
def test_another_place_for_the_approval_is_found(line: str) -> None:
    text = _sources()["rule/manager.py"]
    changed = {
        **_sources(),
        "rule/manager.py": f"{text}\n\ndef _f(event):\n    {line}\n",
    }
    assert len(approvals(changed)) == len(APPROVALS) + 1


@pytest.mark.parametrize(
    "line", ["from ante.rule.engine import _approve", "engine._approve(event)"]
)
def test_another_approver_is_found(line: str) -> None:
    text = _sources()["rule/manager.py"]
    changed = {
        **_sources(),
        "rule/manager.py": f"{text}\n\ndef _f(event):\n    {line}\n",
    }
    assert len(approvers(changed)) == len(APPROVERS) + 1


def test_a_refusal_without_a_return_is_found() -> None:
    line = "            await self._reject_modify(event, result.rejection_reason)\n"
    changed = _changed(_ENGINE, f"{line}            return\n", line)
    assert len(unreturned(changed)) == 1


_BARE = {
    "gate": ("            return\n\n        meta = await", "\n        meta = await"),
    "side": (
        "            await self._refuse(event, Refusal.SIDE, reason)\n"
        "            return\n",
        "            await self._refuse(event, Refusal.SIDE, reason)\n",
    ),
    "price": (
        "            return\n\n        if event.price is not None and event.price < 0:",
        "\n        if event.price is not None and event.price < 0:",
    ),
    "type": (
        "        if await self._refuses_order_type(event, accepted):\n"
        "            return\n",
        "        if await self._refuses_order_type(event, accepted):\n"
        "            pass\n",
    ),
    "rules": (
        "            await self._execute_actions(result.actions, event)\n"
        "            return\n",
        "            await self._execute_actions(result.actions, event)\n",
    ),
    "outside": (
        "        before = self._doubts(event.side)\n",
        '        await self._refuse(event, None, "")\n'
        "        before = self._doubts(event.side)\n",
    ),
}
"""거부 뒤의 돌아감을 뺀 사본들. ``outside`` 는 갈래의 밖에서 거부한다."""


@pytest.mark.parametrize("name", _BARE)
def test_a_refused_order_without_a_return_is_found(name: str) -> None:
    assert len(unreturned(_changed(_ENGINE, *_BARE[name]))) == 1


def test_a_result_compared_directly_is_found() -> None:
    old = "if refuses(result.overall_result):"
    changed = _changed(_ENGINE, old, "if result.overall_result is RuleResult.BLOCK:")
    assert judges(changed) != JUDGES
    assert named_results(changed) != named_results(_sources())


@pytest.mark.parametrize("line", ["import copy", "from copy import copy as twin"])
def test_a_copy_is_found(line: str) -> None:
    text = _sources()["rule/manager.py"]
    changed = {**_sources(), "rule/manager.py": f"{text}\n{line}\n"}
    assert copiers(changed) == {"rule/manager.py"}


_BOT = "bot/bot.py"
_INFO = "    def get_info(self) -> dict[str, Any]:\n"


@pytest.mark.parametrize(
    ("body", "direct"),
    [
        ("await self._eventbus.publish(OrderModifyEvent())", True),
        (
            "made = OrderModifyEvent()\n"
            "        await self._eventbus.publish(made)\n"
            "        await self._eventbus.publish(made)",
            False,
        ),
    ],
    ids=["second_maker", "published_twice"],
)
def test_another_maker_of_a_modify_is_found(body: str, direct: bool) -> None:
    extra = f"    async def _more(self) -> None:\n        {body}\n\n"
    found = modify_makers(_changed(_BOT, _INFO, extra + _INFO))
    assert set(found) - set(modify_makers(_sources())) == {(_BOT, "Bot._more", direct)}


@pytest.mark.parametrize(
    "line",
    [
        "await self._eventbus.publish(event)",
        "again = event\n        await self._eventbus.publish(again)",
    ],
    ids=["as_it_is", "renamed"],
)
def test_a_received_modify_published_again_is_found(line: str) -> None:
    changed = _changed(_GATEWAY, _USED, f"{_USED}        {line}\n")
    assert republishers(changed) - FORWARDS == {
        (_GATEWAY, "_on_order_modify", "event: OrderModifyEvent")
    }
