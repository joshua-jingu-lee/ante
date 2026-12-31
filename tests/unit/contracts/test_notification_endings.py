"""문제를 알리는 알림마다 그 끝을 정했는지 보는 구조 테스트 (#3818).

끝을 알리지 않는 문제 알림은 문제가 이어지는 것처럼 읽힌다. ``src/ante`` 가 내는
알림의 제목을 모아, 레벨이 ``info`` 로 정해진 것을 뺀 모든 제목이 아래 세 표 가운데
하나에 정확히 있는지 본다. 단위는 발행 자리가 아니라 제목이다.

- ``ENDS``: 끝을 알리는 제목. 값이 그 끝의 제목이고 실제로 내는 제목이어야 한다.
- ``EVENTS``: 사건. 값이 끝을 알리지 않는 까닭이다.
- ``HELD``: 끝을 알려야 하는지 미룬 제목(#3818의 범위 밖).

제목은 소스에서 읽는다. 읽지 못하는 식이 하나라도 있으면 실패한다. 그때는 모으개를
고치거나 제목을 리터럴로 적는다. 뒤쪽 대조군은 실제 소스를 한 곳 바꿔 본다.
"""

from __future__ import annotations

import ast
import functools
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[3] / "src" / "ante"
_EVENT = "NotificationEvent"
_OPERATOR = "notify_operator"
_OPERATOR_FACTORY = "_operator_notifier"

ENDS = {
    "Broker 연결 실패": "계좌 거래 준비 회복",
    "Treasury 잔고 동기화 실패": "계좌 거래 준비 회복",
    "서킷 브레이커 차단": "서킷 브레이커 복구",
    "잔고 동기화가 기한을 넘김 — 직접 확인 필요": "잔고 동기화 회복",
    "증권사의 목록 조회가 끝까지 오지 않음 — 직접 확인 필요": "증권사의 목록 조회 회복",
    "체결을 반영하지 못하고 있음 — 직접 확인 필요": "보류한 체결의 회복",
    "체결 내역을 읽지 못함 — 직접 확인 필요": "체결 내역의 읽기 회복",
    "거래 상태 변경 (킬 스위치)": "거래 상태 변경 (킬 스위치 해제)",
    "멈춘 봇의 주문을 다시 취소하는 중 — 직접 확인 필요": "멈춘 봇의 남은 주문 정리 끝",
    "봇 에러": "봇 시작",
    "봇 재시작 한도 소진": "봇 시작",
}

_COMMAND = "명령 한 번의 결과다"
_ORDER = "주문 하나의 결과다"
_CHECK = "사람이 한 번 확인할 일이다"

EVENTS = {
    "계좌 정지 기록 실패 (킬 스위치)": _COMMAND,
    "계좌 정지 — 주문 정리 결과": _COMMAND,
    "계좌 정지 — 주문 정리 실패, 직접 확인 필요": _CHECK,
    "주문 차단: account not_ready": _ORDER,
    "청산 차단: account not_ready — 수동 청산 필요": _ORDER,
    "주문 접수 여부 미상": _ORDER,
    "접수 여부를 모르던 주문을 내역에서 찾지 못해 끝냄": _ORDER,
    "접수 여부를 모르던 주문을 내역에서 찾아 붙임": _ORDER,
    "접수 여부를 모르는 주문과 맞는 주문을 가르지 못함 — 직접 확인 필요": _CHECK,
    "찾지 못해 끝낸 주문의 체결이 나타남 — 직접 확인 필요": _CHECK,
    "삭제 중이거나 삭제된 봇의 주문을 내지 않음": _ORDER,
    "받지 않는 주문 유형 — 주문을 내지 않음": _ORDER,
    "체결을 다 반영하지 못해 매수를 내지 않음": _ORDER,
    "매도가 거부됨 — 직접 확인 필요": _CHECK,
    "스톱지정가의 가격이 틀려 주문을 내지 않음 — 직접 확인 필요": _CHECK,
    "스톱지정가를 내지 못함 — 직접 확인 필요": _CHECK,
    "주문의 추적 기록이 없음 — 직접 확인 필요": _CHECK,
    "보내기 전에 주문을 적지 못함 — 직접 확인 필요": _CHECK,
    "주문 취소 실패": _ORDER,
    "체결의 발행기가 끝나 다시 띄움": "다시 띄운 뒤에 내는 알림이다",
    "전략의 훅이 끝나지 않음 — 이 봇의 같은 훅이 밀리는 중": (
        "이어지는 동안 6시간마다 다시 온다"
    ),
    "Rule warning: {}": _ORDER,
    "체결 over-attribution 의심 (모의 fallback)": _CHECK,
    "스톱지정가와 맞아떨어지는 모르는 체결 — 직접 확인 필요": _CHECK,
    "스톱지정가의 조건 가격이 다름 — 직접 확인 필요": _CHECK,
    "스톱지정가가 증권사의 주문 내역에 없음 — 직접 확인 필요": _CHECK,
    "스톱지정가가 증권사에서 거부되거나 취소됨 — 직접 확인 필요": _CHECK,
    "정정한 주문의 번호를 모름 — 직접 확인 필요": _CHECK,
    "정정한 주문의 체결이 겹쳐 보임 — 직접 확인 필요": _CHECK,
    "값이 빠진 체결을 반영함 — 직접 확인 필요": _CHECK,
    "봇 삭제 기록 실패 — 직접 확인 필요": _CHECK,
    "서버를 끄는데 취소를 확인하지 못한 주문이 남음 — 직접 확인 필요": (
        "본문이 끝(서버를 다시 띄우면 이어서 취소한다)을 적는다"
    ),
    "봇 정리 미완 — 직접 확인 필요": _CHECK,
    "봇 감독자 결함 — 닫힌 채 멈춤": "본문이 끝(서버를 다시 띄울 때)을 적는다",
    "봇 감독자 결함 — 정리 실패, 직접 확인 필요": (
        "본문이 끝(서버를 다시 띄울 때)을 적는다"
    ),
    "감사 기록 실패": _COMMAND,
    "계좌 규칙 저장값에서 쓸 수 없는 항목을 버림": _COMMAND,
    "전략 규칙 저장값에서 쓸 수 없는 항목을 버림": _COMMAND,
    "인증 실패": "보안 사건이다",
    "패스워드 변경": "보안 사건이다",
    "패스워드 리셋": "보안 사건이다",
    "토큰 복구": "보안 사건이다",
    "멤버 정지": "보안 사건이다",
    "멤버 폐기": "보안 사건이다",
}

HELD = {
    "포지션 불일치",
    "계좌 단위 포지션 불일치",
    "계좌 규칙을 읽지 못함 — 주문 차단",
    "전략 규칙을 읽지 못함 — 주문 차단",
    "계좌 규칙을 다시 읽지 못함 — 이전 규칙 유지",
    "전략 규칙을 다시 읽지 못함 — 이전 규칙 유지",
    "체결 이벤트 발행 정체 (DB 손상)",
}

UNTITLED = {("rule/engine.py", "_execute_actions")}
"제목 없이 내는 (파일, 함수). 룰 위반 하나의 결과다."

type _Function = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda


class UnreadableTitleError(Exception):
    """모으개가 읽지 못하는 제목의 식."""


@dataclass(frozen=True)
class _Titles:
    info: frozenset[str]
    problems: frozenset[str]
    untitled: frozenset[tuple[str, str]]
    sites: int


@functools.cache
def _sources() -> dict[str, str]:
    return {
        path.relative_to(_SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(_SRC.rglob("*.py"))
    }


def _walk_scope(scope: ast.AST) -> Iterator[ast.AST]:
    """안쪽 함수로 들어가지 않고 ``scope`` 의 노드를 돈다."""
    pending = list(ast.iter_child_nodes(scope))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(
            node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef
        ):
            pending.extend(ast.iter_child_nodes(node))


def _text(node: ast.expr | None) -> str | None:
    """문자열 리터럴과 f-string의 글. 채우는 자리는 ``{}`` 로 적는다."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = [_text(v) if isinstance(v, ast.Constant) else "{}" for v in node.values]
        return "".join(part or "" for part in parts)
    return None


def _params(function: _Function) -> set[str]:
    args = function.args
    named = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    return {a.arg for a in [*named, args.vararg, args.kwarg] if a is not None}


def _assigned(scope: ast.AST, name: str) -> list[tuple[ast.expr | None, ast.stmt]]:
    """``name`` 에 넣는 (값의 식, 문장) 전부. 짝을 찾지 못하면 값이 없음이다."""
    found: list[tuple[ast.expr | None, ast.stmt]] = []
    stores = 0
    for node in _walk_scope(scope):
        if (
            isinstance(node, ast.Name)
            and node.id == name
            and isinstance(node.ctx, ast.Store)
        ):
            stores += 1
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == name:
                found.append((node.value, node))
            elif isinstance(target, ast.Tuple):
                for i, item in enumerate(target.elts):
                    if isinstance(item, ast.Name) and item.id == name:
                        paired = isinstance(node.value, ast.Tuple) and len(
                            node.value.elts
                        ) == len(target.elts)
                        value = node.value.elts[i] if paired else None  # type: ignore[attr-defined]
                        found.append((value, node))
    if stores != len(found):
        found.append((None, ast.Pass()))
    return found


class _Module:
    def __init__(self, path: str, source: str) -> None:
        self.path = path
        self.tree = ast.parse(source)
        self._parents = {
            child: node
            for node in ast.walk(self.tree)
            for child in ast.iter_child_nodes(node)
        }

    def fail(self, node: ast.AST, why: str) -> UnreadableTitleError:
        return UnreadableTitleError(
            f"{self.path}:{getattr(node, 'lineno', '?')}: {why}"
        )

    def functions(self, node: ast.AST) -> list[_Function]:
        """``node`` 를 감싼 함수. 안쪽부터다."""
        found: list[_Function] = []
        while node in self._parents:
            node = self._parents[node]
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
                found.append(node)
        return found

    def parent(self, node: ast.AST) -> ast.AST | None:
        return self._parents.get(node)


def _titles_of(
    module: _Module, call: ast.Call, title: ast.expr, level: ast.expr | None
) -> list[tuple[str, bool]]:
    """발행 한 자리의 (제목, 레벨이 ``info`` 로 정해졌는가)."""
    literal_info = _text(level) == "info"
    if (text := _text(title)) is not None:
        return [(text, literal_info)]
    if not isinstance(title, ast.Name):
        raise module.fail(call, f"제목의 식을 읽지 못한다: {ast.unparse(title)}")
    functions = module.functions(call)
    values = _assigned(functions[0], title.id) if functions else []
    if not values:
        if any(title.id in _params(f) for f in functions):
            if [getattr(f, "name", "") for f in functions] == [
                "notify",
                _OPERATOR_FACTORY,
            ]:
                return []
            raise module.fail(call, f"제목이 매개변수다: {title.id}")
        values = _assigned(module.tree, title.id)
    if not values:
        raise module.fail(call, f"제목의 이름에 넣는 값이 없다: {title.id}")
    found = []
    for value, statement in values:
        if (text := _text(value)) is None:
            raise module.fail(call, f"제목에 넣는 값을 읽지 못한다: {title.id}")
        paired = isinstance(level, ast.Name) and any(
            _text(given) == "info" and where is statement
            for given, where in _assigned(functions[0], level.id)
        )
        found.append((text, literal_info or paired))
    return found


def _operator_titles(module: _Module) -> list[str]:
    """``notify_operator`` 를 꺼내 부르는 자리의 제목."""
    titles: list[str] = []

    def _first(call: ast.Call) -> str:
        given = [k.value for k in call.keywords if k.arg == "title"]
        text = _text((call.args or given or [None])[0])
        if text is None:
            raise module.fail(call, f"{_OPERATOR} 의 제목을 읽지 못한다")
        return text

    for node in ast.walk(module.tree):
        taken: ast.AST | None = None
        if isinstance(node, ast.Attribute) and node.attr == _OPERATOR:
            taken = node
        elif isinstance(node, ast.Constant) and node.value == _OPERATOR:
            taken = module.parent(node)
        if taken is None:
            continue
        user = module.parent(taken)
        if isinstance(user, ast.Call) and user.func is taken:
            titles.append(_first(user))
            continue
        functions = module.functions(taken)
        if not (
            functions
            and isinstance(user, ast.Assign)
            and len(user.targets) == 1
            and isinstance(user.targets[0], ast.Name)
        ):
            raise module.fail(node, f"{_OPERATOR} 를 부르는 자리를 찾지 못한다")
        name = user.targets[0].id
        calls = 0
        for load in ast.walk(functions[0]):
            if not (
                isinstance(load, ast.Name)
                and load.id == name
                and isinstance(load.ctx, ast.Load)
            ):
                continue
            use = module.parent(load)
            if isinstance(use, ast.Call) and use.func is load:
                titles.append(_first(use))
                calls += 1
            elif not isinstance(use, ast.Compare):
                raise module.fail(load, f"{_OPERATOR} 를 다른 데로 넘긴다")
        if not calls:
            raise module.fail(node, f"{_OPERATOR} 를 부르는 자리를 찾지 못한다")
    return titles


def _check_operator_factory(module: _Module) -> None:
    """``_operator_notifier`` 는 ``notify_operator=`` 로만 건네진다."""
    for node in ast.walk(module.tree):
        if not (isinstance(node, ast.Name) and node.id == _OPERATOR_FACTORY):
            continue
        call = module.parent(node)
        given = module.parent(call) if isinstance(call, ast.Call) else None
        if not (isinstance(given, ast.keyword) and given.arg == _OPERATOR):
            raise module.fail(node, f"{_OPERATOR_FACTORY} 를 다른 이름으로 건넨다")


def _collect(sources: dict[str, str]) -> _Titles:
    info: set[str] = set()
    problems: set[str] = set()
    untitled: set[tuple[str, str]] = set()
    sites = 0
    for path, source in sources.items():
        if _EVENT not in source and _OPERATOR not in source:
            continue
        module = _Module(path, source)
        _check_operator_factory(module)
        problems.update(_operator_titles(module))
        for node in ast.walk(module.tree):
            if isinstance(node, ast.alias) and node.name == _EVENT and node.asname:
                raise module.fail(node, f"{_EVENT} 를 다른 이름으로 들인다")
            if not isinstance(node, ast.Call):
                continue
            called = node.func
            name = getattr(called, "id", None) or getattr(called, "attr", None)
            if name != _EVENT:
                continue
            sites += 1
            given = {k.arg: k.value for k in node.keywords}
            if node.args or None in given:
                raise module.fail(node, "이름 붙인 인자로만 만든다")
            if "title" not in given:
                functions = module.functions(node)
                untitled.add((path, getattr(functions[0], "name", "<lambda>")))
                continue
            for title, is_info in _titles_of(
                module, node, given["title"], given.get("level")
            ):
                (info if is_info else problems).add(title)
    return _Titles(
        frozenset(info), frozenset(problems), frozenset(untitled), sites=sites
    )


def _judge(sources: dict[str, str]) -> None:
    """모은 제목과 세 표를 양쪽으로 견준다."""
    titles = _collect(sources)
    assert titles.untitled == UNTITLED
    assert titles.problems == ENDS.keys() | EVENTS.keys() | HELD
    assert set(ENDS.values()) <= titles.info


def _changed(path: str, old: str, new: str) -> dict[str, str]:
    """``path`` 의 한 곳을 바꾼 소스들."""
    source = _sources()[path]
    assert source.count(old) == 1, (path, old)
    return {**_sources(), path: source.replace(old, new)}


def test_every_problem_title_says_how_it_ends() -> None:
    _judge(_sources())


def test_tables_do_not_overlap() -> None:
    assert len(ENDS) + len(EVENTS) + len(HELD) == len(
        ENDS.keys() | EVENTS.keys() | HELD
    )


def test_held_titles_are_the_seven_out_of_scope() -> None:
    """보류의 집합을 따로 적는다. 새 제목을 보류에 더해 지나가지 못한다."""
    assert HELD == {
        "포지션 불일치",
        "계좌 단위 포지션 불일치",
        "계좌 규칙을 읽지 못함 — 주문 차단",
        "전략 규칙을 읽지 못함 — 주문 차단",
        "계좌 규칙을 다시 읽지 못함 — 이전 규칙 유지",
        "전략 규칙을 다시 읽지 못함 — 이전 규칙 유지",
        "체결 이벤트 발행 정체 (DB 손상)",
    }


_BRANCH = '                level, title = "info", "봇 중지"\n'
_AUDIT_CALL = '            await notify(\n                "감사 기록 실패",\n'


def test_control_new_branch_of_a_shared_site_is_seen() -> None:
    changed = _changed(
        "bot/executor.py",
        _BRANCH,
        f'{_BRANCH}                level, title = "error", "봇 새 문제"\n',
    )
    assert "봇 새 문제" in _collect(changed).problems
    with pytest.raises(AssertionError):
        _judge(changed)


def test_control_new_operator_notice_is_seen() -> None:
    changed = _changed(
        "ipc/server.py",
        _AUDIT_CALL,
        f'            await notify("새 운영자 문제", "x")\n{_AUDIT_CALL}',
    )
    assert "새 운영자 문제" in _collect(changed).problems
    with pytest.raises(AssertionError):
        _judge(changed)


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        ("trade/recorder.py", 'title="주문 취소 실패"', "title=make_title()"),
        ("bot/executor.py", '"봇 에러", f"봇', 'make_title(), f"봇'),
        ("ipc/server.py", '                "감사 기록 실패",\n', "    command,\n"),
        (
            "ipc/server.py",
            _AUDIT_CALL,
            f"            self.later(notify)\n{_AUDIT_CALL}",
        ),
    ],
    ids=["call", "branch", "operator", "operator-passed-on"],
)
def test_control_unreadable_title_fails(path: str, old: str, new: str) -> None:
    with pytest.raises(UnreadableTitleError):
        _judge(_changed(path, old, new))


def test_control_ending_that_is_not_published_fails() -> None:
    changed = _changed("main.py", 'title="계좌 거래 준비 회복"', 'title="다른 제목"')
    with pytest.raises(AssertionError):
        _judge(changed)
