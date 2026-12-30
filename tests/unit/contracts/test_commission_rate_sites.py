"""가상 체결의 요율이 계좌에서만 온다는 것을 닫힌 목록으로 잠근다 (#3918).

- 가상 실행기의 소스에는 0이 아닌 실수가 없고, 받는 율은 미끄러짐뿐이다. 수수료의 두
  율은 계좌의 두 칸이다.
- 체결의 수수료를 셈하려고 두 율을 읽는 함수는 ``commission_rates`` 하나다. 계좌의
  율을 읽는 자리와 율을 곱하는 자리는 닫힌 목록이다 (#3962).
- 자금 관리를 만드는 자리는 모두 두 율을 계좌에서 넘기고, 뒤에 바꾸는 자리는
  요율을 고치는 명령 하나다.
- 계좌를 새로 만드는 둘은 두 율을 넘기지 않아 자료형의 기본값 0이 저장된다. 두 율을
  정하는 자리는 저장된 행을 읽는 하나뿐이고, DB에 쓰는 문장은 계좌 서비스의 것뿐이다.
- 율을 DB에 쓰는 계좌 서비스의 두 메서드는 율의 범위를 검사한다.
- 프리셋에는 수수료율의 칸이 없고, 프리셋의 소스에는 그런 이름이 없다 (#3962).

보지 않는 것: ``dataclasses.replace`` 와 이름을 이어 붙인 ``setattr``.
뒤쪽 대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

from ante.account.service import STRUCTURAL_FIELDS

_SRC = Path(__file__).resolve().parents[3] / "src" / "ante"

VIRTUAL, PRESETS = "bot/providers/virtual.py", "account/presets.py"
MODELS = "account/models.py"
SERVICE, ACCOUNT_CLI = "account/service.py", "cli/commands/account.py"
RULE_CLI, TREASURY_CLI = "cli/commands/rule.py", "cli/commands/treasury.py"
MANAGER = "treasury/manager.py"
MIGRATION = "db/versions/v009_zero_commission_rates.py"

RATES = ("buy_commission_rate", "sell_commission_rate")
FROM_ACCOUNT = tuple(f"float(account.{rate})" for rate in RATES)
FROM_ROW = tuple(f"Decimal(str(row['{rate}']))" for rate in RATES)
UNSET = ("", "")

FEES = Counter({(VIRTUAL, "*rates"): 1, ("main.py", "*rates"): 1})
"어댑터 밖에서 수수료를 셈하는 자리와 그 율."
READER = (MODELS, "commission_rates")
READS = {
    READER,
    (SERVICE, "AccountService._persist_account"),
    (SERVICE, "AccountService.update"),
    (SERVICE, "AccountService._reject_open_reservations"),
    (SERVICE, "AccountService._build_broker_adapter"),
    (MANAGER, "TreasuryManager.create_treasury"),
    (TREASURY_CLI, "_create_treasury"),
    (ACCOUNT_CLI, "_commission_rates"),
    (ACCOUNT_CLI, "_account_to_detail"),
    # 로그에 적을 값
    (VIRTUAL, "VirtualExecutor._on_order_approved"),
    # 계좌의 율이 아니다: 율을 곱하는 자료형 자신과 백테스트의 설정
    ("broker/models.py", "CommissionInfo.calculate"),
    ("backtest/service.py", "BacktestService.run"),
}
"두 율의 칸을 읽는 자리."
PRODUCTS = Counter(
    {
        ("broker/models.py", "CommissionInfo.calculate"): 2,
        ("treasury/treasury.py", "Treasury._approve"): 2,
        ("backtest/executor.py", "BacktestExecutor._execute_signal"): 2,
        # 퍼센트로 보이는 글
        (ACCOUNT_CLI, "_exact_percent"): 1,
    }
)
"율을 곱하는 자리: 체결의 수수료, 매수의 예약, 백테스트."
TREASURIES = Counter({(MANAGER, FROM_ACCOUNT): 1, (TREASURY_CLI, FROM_ACCOUNT): 1})
ACCOUNTS = Counter(
    {
        (ACCOUNT_CLI, UNSET): 1,
        (SERVICE, UNSET): 1,
        (SERVICE, FROM_ROW): 1,
        # 규칙의 조회에만 쓰고 저장하지 않는 계좌
        (RULE_CLI, UNSET): 1,
        # 조회에만 쓰고 저장하지 않는 계좌: 통화를 묻는다
        ("cli/commands/strategy.py", UNSET): 1,
    }
)
WRITES = Counter({(SERVICE, "INSERT"): 1, (SERVICE, "UPDATE"): 1})
CHANGES = [(ACCOUNT_CLI, "update")]

CHECK = "_reject_invalid_rates"
WRITE = re.compile(r"\b(INSERT|UPDATE)\s+(?:INTO\s+)?accounts\b")

type Sources = dict[str, str]


@pytest.fixture(scope="module")
def sources() -> Sources:
    return {
        path.relative_to(_SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(_SRC.rglob("*.py"))
    }


def calls(text: str) -> Iterator[tuple[str, dict[str | None, str]]]:
    """부르는 이름의 끝과 이름 붙은 인자의 식."""
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func).rpartition(".")[2]
            yield name, {k.arg: ast.unparse(k.value) for k in node.keywords}


def made(sources: Sources, kind: str) -> Counter[tuple[str, tuple[str, str]]]:
    """``kind`` 를 만드는 자리마다의 두 율의 식."""
    return Counter(
        (path, (given.get(RATES[0], ""), given.get(RATES[1], "")))
        for path, text in sources.items()
        if f"{kind}(" in text
        for name, given in calls(text)
        if name == kind
    )


def sites(sources: Sources) -> Iterator[tuple[tuple[str, str], ast.AST]]:
    """``rate`` 가 나오는 파일의 노드와 그것을 감싼 함수."""

    def walk(node: ast.AST, scope: str) -> Iterator[tuple[str, ast.AST]]:
        for child in ast.iter_child_nodes(node):
            inside = scope
            if isinstance(child, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                inside = f"{scope}.{child.name}".lstrip(".")
            yield inside, child
            yield from walk(child, inside)

    for path, text in sources.items():
        if "rate" in text:
            for scope, node in walk(ast.parse(text), ""):
                yield (path, scope), node


def reads(sources: Sources) -> set[tuple[str, str]]:
    """두 율의 칸을 이름으로 읽는 함수."""
    return {
        site
        for site, node in sites(sources)
        if (
            isinstance(node, ast.Attribute)
            and node.attr in RATES
            and isinstance(node.ctx, ast.Load)
        )
        or (
            isinstance(node, ast.Call)
            and ast.unparse(node.func) == "getattr"
            and any(isinstance(a, ast.Constant) and a.value in RATES for a in node.args)
        )
    }


def products(sources: Sources) -> Counter[tuple[str, str]]:
    """수수료율을 곱하는 식."""
    return Counter(
        site
        for site, node in sites(sources)
        if isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Mult)
        and re.search(r"commission_rate|\brates?\b", ast.unparse(node))
    )


def fee_makers(sources: Sources) -> Counter[tuple[str, str]]:
    """어댑터 밖에서 ``CommissionInfo`` 를 만드는 자리와 그 인자."""
    return Counter(
        (site[0], ", ".join(ast.unparse(a) for a in (*node.args, *node.keywords)))
        for site, node in sites(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).endswith("CommissionInfo")
        and not site[0].startswith("broker/")
    )


def later_changes(sources: Sources) -> list[tuple[str, str]]:
    """만든 뒤에 율을 바꾸는 호출과 대입."""
    found = []
    for path, text in sources.items():
        if not any(rate in text for rate in (*RATES, "update_commission_rates")):
            continue
        for name, given in calls(text):
            if name == "update_commission_rates":
                found.append((path, name))
            if name in ("update", "replace", "setattr") and given.keys() & set(RATES):
                found.append((path, name))
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Assign):
                found += [
                    (path, "=")
                    for target in node.targets
                    if isinstance(target, ast.Attribute) and target.attr in RATES
                ]
    return found


def writes(sources: Sources) -> Counter[tuple[str, str]]:
    """``accounts`` 의 율을 쓰는 SQL."""
    return Counter(
        (path, verb)
        for path, text in sources.items()
        if RATES[0] in text
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        if any(rate in node.value for rate in RATES)
        for verb in re.findall(
            r"\b(INSERT|UPDATE)\s+(?:INTO\s+)?accounts\b", node.value
        )
    )


def constants(text: str) -> list[float]:
    """0이 아닌 실수의 리터럴."""
    return [
        node.value
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, float)
        and node.value != 0
    ]


def rate_arguments(text: str) -> set[str]:
    """실행기의 생성자가 받는 율."""
    (cls,) = [
        node
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.ClassDef) and node.name == "VirtualExecutor"
    ]
    (init,) = [
        node
        for node in cls.body
        if isinstance(node, ast.FunctionDef) and node.name == "__init__"
    ]
    arguments = [*init.args.args, *init.args.kwonlyargs]
    return {a.arg for a in arguments if re.search("rate|fee|commission|tax", a.arg)}


def test_the_executor_has_no_rate_of_its_own(sources: Sources) -> None:
    assert constants(sources[VIRTUAL]) == []
    assert rate_arguments(sources[VIRTUAL]) == {"slippage_rate"}


def test_one_function_reads_the_rates_for_a_fee(sources: Sources) -> None:
    assert fee_makers(sources) == FEES
    assert reads(sources) == READS
    assert products(sources) == PRODUCTS


def test_the_treasury_takes_both_rates_from_the_account(sources: Sources) -> None:
    assert made(sources, "Treasury") == TREASURIES
    assert later_changes(sources) == CHANGES


def test_a_new_account_takes_no_rate_from_the_code(sources: Sources) -> None:
    assert made(sources, "Account") == ACCOUNTS
    assert writes(sources) == WRITES


def unchecked(text: str) -> list[str]:
    """율을 쓰는 SQL이 있는데 범위의 검사가 그 앞에 없는 함수."""
    missing = []
    for node in ast.walk(ast.parse(text)):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        wrote = [
            n.lineno
            for n in ast.walk(node)
            if isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and RATES[0] in n.value
            and WRITE.search(n.value)
        ]
        checked = [
            n.lineno
            for n in node.body
            if isinstance(n, ast.Expr)
            and isinstance(n.value, ast.Call)
            and ast.unparse(n.value.func) == CHECK
        ]
        if wrote and not (checked and min(checked) < min(wrote)):
            missing.append(node.name)
    return missing


def test_every_stored_rate_is_checked_first(sources: Sources) -> None:
    assert unchecked(sources[SERVICE]) == []


def test_the_rates_cannot_change_while_the_server_runs() -> None:
    assert set(RATES) <= STRUCTURAL_FIELDS


def class_fields(text: str, name: str) -> dict[str, str | None]:
    """자료형의 칸과 그 기본값의 식."""
    (cls,) = [
        node
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.ClassDef) and node.name == name
    ]
    return {
        ast.unparse(node.target): ast.unparse(node.value) if node.value else None
        for node in cls.body
        if isinstance(node, ast.AnnAssign)
    }


def fee_names(text: str) -> set[str]:
    """소스에 나오는 수수료율의 이름."""
    names = re.findall(r"\w*(?:commission|fee|tax)\w*", text, re.IGNORECASE)
    return set(names)


def preset_fees(sources: Sources) -> set[str]:
    """프리셋의 칸과 프리셋의 소스에 있는 수수료율의 이름."""
    fields = " ".join(class_fields(sources[MODELS], "BrokerPreset"))
    return fee_names(fields) | fee_names(sources[PRESETS])


def test_a_preset_has_no_rate(sources: Sources) -> None:
    assert "market_order_reserve_buffer_rate" in class_fields(
        sources[MODELS], "BrokerPreset"
    )
    assert preset_fees(sources) == set()


def test_an_unset_rate_is_zero(sources: Sources) -> None:
    fields = class_fields(sources[MODELS], "Account")
    assert [fields[rate] for rate in RATES] == ["Decimal('0')"] * 2


# ── 대조군 ───────────────────────────────────────────────


def swap(sources: Sources, path: str, old: str, new: str) -> Sources:
    assert old in sources[path], (path, old)
    return {**sources, path: sources[path].replace(old, new, 1)}


def test_the_old_defaults_are_seen(sources: Sources) -> None:
    changed = swap(
        sources,
        VIRTUAL,
        "slippage_rate: float = 0.0,",
        "slippage_rate: float = 0.0, commission_rate: float = 0.00015,",
    )[VIRTUAL]
    assert constants(changed) == [0.00015]
    assert rate_arguments(changed) == {"slippage_rate", "commission_rate"}


def test_a_swapped_or_literal_fee_is_seen(sources: Sources) -> None:
    for new in ("rates[1], rates[0]", "0.00015, 0.00195", ""):
        changed = swap(sources, VIRTUAL, "(*rates)", f"({new})")
        assert fee_makers(changed) != FEES


@pytest.mark.parametrize(
    "line",
    ["fee = 1.0 * account.sell_commission_rate", "fee = 1.0 * rates[1]"],
)
def test_a_fee_made_elsewhere_is_seen(sources: Sources, line: str) -> None:
    path = "trade/fill_applier.py"
    changed = {**sources, path: f"{sources[path]}\n{line}\n"}
    assert products(changed) - PRODUCTS == Counter({(path, ""): 1})


@pytest.mark.parametrize(
    "read", ["account.buy_commission_rate", "getattr(account, 'buy_commission_rate')"]
)
def test_another_reader_is_seen(sources: Sources, read: str) -> None:
    path = "trade/fill_applier.py"
    changed = {**sources, path: f"{sources[path]}\nrate = {read}\n"}
    assert reads(changed) - READS == {(path, "")}


def test_a_treasury_without_the_account_rate_is_seen(sources: Sources) -> None:
    changed = swap(sources, MANAGER, "sell_commission_rate=", "ignored=")
    assert made(changed, "Treasury") != TREASURIES


@pytest.mark.parametrize(
    "line",
    [
        "treasury.update_commission_rates(0.0, 0.0)",
        "service.update('a', buy_commission_rate=0)",
        "replace(account, sell_commission_rate=0)",
        "account.buy_commission_rate = 0",
    ],
)
def test_a_later_change_is_seen(sources: Sources, line: str) -> None:
    changed = {**sources, SERVICE: f"{sources[SERVICE]}\n{line}\n"}
    assert len(later_changes(changed)) == len(CHANGES) + 1


@pytest.mark.parametrize("path", [ACCOUNT_CLI, SERVICE])
@pytest.mark.parametrize("rate", RATES)
def test_a_default_given_to_a_new_account_is_seen(
    sources: Sources, path: str, rate: str
) -> None:
    old = "timezone=preset.timezone,"
    changed = swap(sources, path, old, f"{old} {rate}=Decimal('0.00015'),")
    assert made(changed, "Account") != ACCOUNTS


@pytest.mark.parametrize("path", ["main.py", MIGRATION])
def test_another_statement_is_seen(sources: Sources, path: str) -> None:
    line = 'SQL = "UPDATE accounts SET buy_commission_rate = 0.00015"'
    changed = {**sources, path: f"{sources[path]}\n{line}\n"}
    assert writes(changed) - WRITES == Counter({(path, "UPDATE"): 1})


@pytest.mark.parametrize(
    ("line", "name"),
    [
        (
            "_reject_invalid_rates({name: getattr(account, name) for name in _RATES})",
            "_persist_account",
        ),
        (
            "_reject_invalid_rates({k: v for k, v in fields.items() if k in _RATES})",
            "update",
        ),
    ],
)
def test_a_store_without_the_check_is_seen(
    sources: Sources, line: str, name: str
) -> None:
    assert unchecked(swap(sources, SERVICE, line, "pass")[SERVICE]) == [name]


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (
            MODELS,
            "    default_account_id: str\n",
            "    default_account_id: str\n    sell_commission_rate: Decimal\n",
        ),
        (
            PRESETS,
            "BROKER_PRESETS: dict",
            "DOMESTIC_SELL_COMMISSION_RATE = 0\nBROKER_PRESETS: dict",
        ),
    ],
    ids=["field", "constant"],
)
def test_a_rate_back_in_the_preset_is_seen(
    sources: Sources, path: str, old: str, new: str
) -> None:
    assert preset_fees(swap(sources, path, old, new)) != set()
