"""전결의 예산 한도와 견주는 자리가 통화의 확인을 지남을 잠그는 구조 테스트 (#3924).

전결의 한도는 원화의 금액이다. 판정이 그 뜻을 지키는 것은 아래의 사실에 기댄다.

- 한도를 읽는 자리는 0과 견주는 자리와 변경분과 견주는 자리 둘뿐이다.
- 변경분과 견주는 식은 ``return`` 의 ``and`` 안에 있고, 그 첫 항은 할당의 읽기의 결과의
  통화가 글자 ``KRW`` 와 같은가다. 견주는 할당도 같은 결과의 것이다.
- 금액과 통화를 짝으로 만드는 자리는 하나이고, 둘은 같은 자금에서 나온다.
- 자금을 만드는 자리는 모두 통화를 넘기고, 그 식에 글자로 적은 통화가 없다. 자금의
  통화는 생성자에서만, 받은 값 그대로 정해진다.
- 전결의 판정을 부르는 자리는 하나다.

뒤쪽 대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
import functools
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"
_RULES = "src/ante/approval/auto_approve.py"
_SERVICE = "src/ante/approval/service.py"
_MAIN = "src/ante/main.py"
_TREASURY = "src/ante/treasury/treasury.py"
_MANAGER = "src/ante/treasury/manager.py"
_CLI = "src/ante/cli/commands/treasury.py"

LIMIT = "budget_change_max"
PAIR = "BudgetAllocation"
_JUDGE = "AutoApproveEvaluator.should_auto_approve"
_COMPARE = "AutoApproveEvaluator._should_auto_approve_budget_change"
_READ = "_init_approval._resolve_auto_approve_allocation"

LIMIT_READS = Counter({(_RULES, _JUDGE): 1, (_RULES, _COMPARE): 1})
"한도를 속성으로 읽는 (파일, 함수)와 그 수."

LIMIT_NAMES = Counter({(_RULES, "AutoApproveConfig.from_dict"): 1})
"한도의 이름을 글로 적은 (파일, 함수)와 그 수. ``getattr`` 로 읽는 길을 막는다."

JUDGE_SITES = Counter({(_SERVICE, "ApprovalService.create"): 1})
COMPARE_SITES = Counter({(_RULES, _JUDGE): 1})
PAIR_SITES = Counter({(_MAIN, _READ): 1})
TREASURY_SITES = Counter(
    {(_MANAGER, "TreasuryManager.create_treasury"): 1, (_CLI, "_create_treasury"): 1}
)
CURRENCY_WRITES = Counter({(_TREASURY, "Treasury.__init__"): 1})


@functools.cache
def _read() -> tuple[tuple[str, str], ...]:
    return tuple(
        (str(path.relative_to(_REPO_ROOT)), path.read_text(encoding="utf-8"))
        for path in sorted(_SRC.rglob("*.py"))
    )


@functools.cache
def _tree(source: str) -> ast.Module:
    return ast.parse(source)


def _sources() -> dict[str, str]:
    return dict(_read())


def _walk(node: ast.AST, scope: str = "") -> Iterator[tuple[str, ast.AST]]:
    if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
        scope = f"{scope}.{node.name}" if scope else node.name
    yield scope, node
    for child in ast.iter_child_nodes(node):
        yield from _walk(child, scope)


def _sites(sources: dict[str, str], word: str) -> Iterator[tuple[str, str, ast.AST]]:
    """``word`` 가 글로 들어 있는 파일의 (파일, 둘러싼 함수, 노드)."""
    for name, source in sources.items():
        if word in source:
            for scope, node in _walk(_tree(source)):
                yield name, scope, node


def attribute_reads(sources: dict[str, str], attr: str) -> Counter[tuple[str, str]]:
    return Counter(
        (name, scope)
        for name, scope, node in _sites(sources, attr)
        if isinstance(node, ast.Attribute)
        and node.attr == attr
        and isinstance(node.ctx, ast.Load)
    )


def named_in_text(sources: dict[str, str], word: str) -> Counter[tuple[str, str]]:
    return Counter(
        (name, scope)
        for name, scope, node in _sites(sources, word)
        if isinstance(node, ast.Constant) and node.value == word
    )


def calls(
    sources: dict[str, str], callee: str
) -> list[tuple[tuple[str, str], ast.Call]]:
    """``callee`` 라는 이름이나 속성을 부르는 자리."""
    return [
        ((name, scope), node)
        for name, scope, node in _sites(sources, callee)
        if isinstance(node, ast.Call)
        and callee in (getattr(node.func, "id", None), getattr(node.func, "attr", None))
    ]


def _function(source: str, qualified: str) -> ast.AST:
    for scope, node in _walk(_tree(source)):
        if scope == qualified and isinstance(
            node, ast.FunctionDef | ast.AsyncFunctionDef
        ):
            return node
    raise AssertionError(f"함수가 없다: {qualified}")


def _values_of(function: ast.AST, name: str) -> list[ast.expr | None]:
    """함수 안에서 ``name`` 에 넣는 값. 대입문이 아닌 넣기는 ``None`` 이다."""
    assigned = {
        id(node.targets[0]): node.value
        for node in ast.walk(function)
        if isinstance(node, ast.Assign) and len(node.targets) == 1
    }
    return [
        assigned.get(id(node))
        for node in ast.walk(function)
        if isinstance(node, ast.Name)
        and node.id == name
        and isinstance(node.ctx, ast.Store)
    ]


def comparison_faults(source: str) -> list[str]:
    """변경분과 한도의 견줌이 통화의 확인을 지나는 꼴에서 벗어난 점."""
    function = _function(source, _COMPARE)
    returns = [n.value for n in ast.walk(function) if isinstance(n, ast.Return)]
    judged = [
        value
        for value in returns
        if not (isinstance(value, ast.Constant) and value.value is False)
    ]
    if len(judged) != 1:
        return [f"거짓이 아닌 return 이 하나가 아니다: {len(judged)}"]
    both = judged[0]
    if not (isinstance(both, ast.BoolOp) and isinstance(both.op, ast.And)):
        return ["return 이 and 식이 아니다"]
    faults = []
    first, *rest = both.values
    pair = ""
    if (
        isinstance(first, ast.Compare)
        and isinstance(first.left, ast.Attribute)
        and isinstance(first.left.value, ast.Name)
        and first.left.attr == "currency"
        and [type(op) for op in first.ops] == [ast.Eq]
        and isinstance(first.comparators[0], ast.Constant)
        and first.comparators[0].value == "KRW"
    ):
        pair = first.left.value.id
    else:
        faults.append("첫 항이 통화와 글자 KRW 의 견줌이 아니다")
    limited = [
        term
        for term in rest
        if isinstance(term, ast.Compare) and f"self.config.{LIMIT}" in ast.unparse(term)
    ]
    if len(limited) != 1:
        faults.append("한도의 견줌이 첫 항의 뒤에 하나가 아니다")
    owners = {
        ast.unparse(n.value)
        for term in limited
        for n in ast.walk(term)
        if isinstance(n, ast.Attribute) and n.attr == "allocated"
    }
    if owners != {pair}:
        faults.append(f"견주는 할당이 통화를 읽은 결과의 것이 아니다: {owners}")
    values = [ast.unparse(v) if v else "?" for v in _values_of(function, pair)]
    if values != ["await self.allocation_resolver(account_id, bot_id)"]:
        faults.append(f"통화를 읽은 이름이 할당의 읽기의 결과가 아니다: {values}")
    return faults


def pair_faults(source: str) -> list[str]:
    """금액과 통화의 짝이 같은 자금에서 나오는 꼴에서 벗어난 점."""
    function = _function(source, _READ)
    made = calls({_MAIN: source}, PAIR)
    if len(made) != 1:
        return [f"짝을 만드는 자리가 하나가 아니다: {len(made)}"]
    call = made[0][1]
    given = dict(zip(("allocated", "currency"), call.args, strict=False))
    given |= {k.arg: k.value for k in call.keywords if k.arg}
    currency = given.get("currency")
    if not (
        isinstance(currency, ast.Attribute)
        and currency.attr == "currency"
        and isinstance(currency.value, ast.Name)
    ):
        return ["통화가 자금의 속성이 아니다"]
    owner = currency.value.id
    faults = []
    values = [ast.unparse(v) if v else "?" for v in _values_of(function, owner)]
    if values != ["s.treasury_manager.get(account_id)"]:
        faults.append(f"통화를 읽은 이름이 그 계좌의 자금이 아니다: {values}")
    budgets = [
        ast.unparse(node)
        for _, node in calls({_MAIN: ast.unparse(function)}, "get_budget")
    ]
    if budgets != [f"{owner}.get_budget(bot_id)"]:
        faults.append(f"할당을 읽은 자금이 다르다: {budgets}")
    return faults


def currency_faults(sources: dict[str, str]) -> list[tuple[str, str]]:
    """통화를 넘기지 않거나 글자로 적어 자금을 만드는 자리."""
    out = []
    for site, call in calls(sources, "Treasury"):
        given = [k.value for k in call.keywords if k.arg == "currency"]
        literal = any(
            isinstance(n, ast.Constant) for value in given for n in ast.walk(value)
        )
        if len(given) != 1 or literal:
            out.append(site)
    return out


def currency_writes(sources: dict[str, str]) -> Counter[tuple[str, str]]:
    """자금의 ``_currency`` 를 쓰는 자리와, 그 이름을 글로 적은 자리."""
    out = named_in_text(sources, "_currency")
    out.update(
        (name, scope)
        for name, scope, node in _sites(sources, "_currency")
        if isinstance(node, ast.Attribute)
        and node.attr == "_currency"
        and not isinstance(node.ctx, ast.Load)
        and not scope.startswith("DailyReportScheduler.")
    )
    return out


def test_the_limit_is_read_at_two_sites() -> None:
    sources = _sources()
    assert attribute_reads(sources, LIMIT) == LIMIT_READS
    assert named_in_text(sources, LIMIT) == LIMIT_NAMES
    zero = [
        ast.unparse(node)
        for node in ast.walk(_function(sources[_RULES], _JUDGE))
        if isinstance(node, ast.Compare) and LIMIT in ast.unparse(node)
    ]
    assert zero == [f"self.config.{LIMIT} > 0"]


def test_the_comparison_passes_the_currency_first() -> None:
    assert comparison_faults(_sources()[_RULES]) == []


def test_the_pair_comes_from_one_treasury() -> None:
    sources = _sources()
    assert Counter(site for site, _ in calls(sources, PAIR)) == PAIR_SITES
    assert pair_faults(sources[_MAIN]) == []


def test_every_treasury_is_given_its_currency() -> None:
    sources = _sources()
    assert Counter(site for site, _ in calls(sources, "Treasury")) == TREASURY_SITES
    assert currency_faults(sources) == []
    assert currency_writes(sources) == CURRENCY_WRITES
    init = _function(sources[_TREASURY], "Treasury.__init__")
    stored = [
        ast.unparse(node)
        for node in ast.walk(init)
        if isinstance(node, ast.Assign) and "self._currency" in ast.unparse(node)
    ]
    assert stored == ["self._currency = currency"]
    getter = _function(sources[_TREASURY], "Treasury.currency")
    returns = [n for n in ast.walk(getter) if isinstance(n, ast.Return)]
    assert [ast.unparse(n) for n in returns] == ["return self._currency"]


def test_the_judgement_is_called_from_one_site() -> None:
    sources = _sources()
    assert attribute_reads(sources, "should_auto_approve") == JUDGE_SITES
    inner = _COMPARE.rsplit(".", 1)[1]
    assert attribute_reads(sources, inner) == COMPARE_SITES


# ── 대조군 ───────────────────────────────────────────

_CHECK = 'found.currency == "KRW"'
_NEXT = "\n            "
_PASSED = "currency=treasury.currency"


def _changed(name: str, old: str, new: str) -> dict[str, str]:
    sources = _sources()
    assert sources[name].count(old) == 1, old
    return {**sources, name: sources[name].replace(old, new)}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(_CHECK, "True", id="dropped"),
        pytest.param(_CHECK, 'found.currency != "USD"', id="not-usd"),
        pytest.param(_CHECK, 'found.currency.upper() == "KRW"', id="any-case"),
        pytest.param(_CHECK, 'found.currency in ("KRW", "")', id="empty-too"),
        pytest.param(_CHECK, 'self.config.currency == "KRW"', id="from-config"),
        pytest.param(f"{_CHECK}{_NEXT}and", f"{_CHECK}{_NEXT}or", id="or"),
        pytest.param(
            "if found is None:",
            f"if amount < self.config.{LIMIT}:\n"
            "            return True\n        if found is None:",
            id="second-comparison",
        ),
    ],
)
def test_control_comparison(old: str, new: str) -> None:
    assert comparison_faults(_changed(_RULES, old, new)[_RULES]) != []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(_PASSED, 'currency="KRW"', id="literal"),
        pytest.param(_PASSED, "currency=other.currency", id="other"),
        pytest.param(
            "treasury.get_budget(bot_id)\n        return",
            "other.get_budget(bot_id)\n        return",
            id="other-budget",
        ),
    ],
)
def test_control_pair(old: str, new: str) -> None:
    assert pair_faults(_changed(_MAIN, old, new)[_MAIN]) != []


@pytest.mark.parametrize("name", [_MANAGER, _CLI])
@pytest.mark.parametrize(
    "new", ["", 'currency="KRW",', 'currency=account.currency or "KRW",']
)
def test_control_treasury_currency(name: str, new: str) -> None:
    source = _sources()[name]
    [call] = [node for _, node in calls({name: source}, "Treasury")]
    [passed] = [k for k in call.keywords if k.arg == "currency"]
    old = ast.get_source_segment(source, passed)
    assert old is not None
    changed = _changed(name, f"{old},", new)
    assert [site[0] for site in currency_faults(changed)] == [name]


def test_control_new_sites() -> None:
    changed = _sources()
    changed[_SERVICE] += (
        "\n\ndef late(t, e, c):\n"
        "    t._currency = 'KRW'\n"
        "    e.should_auto_approve('x')\n"
        f"    return c.{LIMIT} > getattr(c, '{LIMIT}')\n"
    )
    site = (_SERVICE, "late")
    assert currency_writes(changed) - CURRENCY_WRITES == Counter({site: 1})
    assert attribute_reads(changed, "should_auto_approve") - JUDGE_SITES == {site: 1}
    assert attribute_reads(changed, LIMIT) - LIMIT_READS == {site: 1}
    assert named_in_text(changed, LIMIT) - LIMIT_NAMES == {site: 1}
