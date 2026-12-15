"""스펙에 남기는 표의 값을 코드의 값과 묶는 표 주도 테스트 (#3625).

선언(`BINDINGS`)마다 스펙 파일의 절에서 머리 행이 같은 표를 하나 찾아, 행에서
뽑은 값의 집합을 코드가 내는 값의 집합과 견준다. 절이나 표가 없거나 머리 행이
다르면 실패한다(조용히 0건으로 통과하지 않는다).

이 파일이 묶지 않는 표와 이유:
- 검증 등급(``approval/08``): ``ValidationResult.grade`` 는 ``str`` 이라 견줄 코드의
  값의 집합이 없다.
- 각 표의 설명·처리·뜻의 열: 계약의 서술이라 값으로 묶지 않는다.
- 구독과 이벤트의 표: 둘째 PR(#3625)이 기록용 버스로 묶는다.
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
import re
import sys
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import pytest

from ante.account.models import TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.account.readiness import ALL_FLAGS, ReadinessFlag, is_flag_exempt
from ante.approval.models import ApprovalType
from ante.broker import error_codes
from ante.broker.registry import BROKER_REGISTRY
from ante.core.log.formatter import JsonFormatter
from ante.data.normalizer import _REPRT_CODE_MAP
from ante.feed.pipeline import dart_collector
from ante.feed.sources import dart
from ante.rule.base import RuleAction, RuleResult
from ante.strategy.base import StrategyMeta
from ante.strategy.registry import StrategyStatus
from ante.trade.models import TradeType

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SPECS = _REPO_ROOT / "docs" / "specs"
_SRC = _REPO_ROOT / "src" / "ante"

Row = dict[str, str]


# ── 표 파서 ──────────────────────────────────────────────


def _split_cells(line: str) -> list[str]:
    """``| a | b \\| c |`` → ``["a", "b | c"]`` (이스케이프한 ``|`` 는 칸 안의 글자)."""
    body = line.strip()
    assert body.startswith("|") and body.endswith("|"), f"표의 행이 아니다: {line!r}"
    cells = re.split(r"(?<!\\)\|", body[1:-1])
    return [c.strip().replace("\\|", "|") for c in cells]


def _outside_fences(lines: list[str]) -> list[str]:
    """코드 블록 안의 줄을 빈 줄로 바꾼다(줄의 수는 그대로)."""
    out: list[str] = []
    fenced = False
    for line in lines:
        if line.lstrip().startswith("```"):
            fenced = not fenced
            out.append("")
            continue
        out.append("" if fenced else line)
    return out


def _section_lines(spec: str, heading: str) -> list[str]:
    """``heading`` 줄부터 같은 단계 이상의 다음 머리 앞까지의 줄."""
    lines = _outside_fences((_SPECS / spec).read_text(encoding="utf-8").splitlines())
    starts = [i for i, line in enumerate(lines) if line.strip() == heading]
    assert len(starts) == 1, (
        f"{spec}: 절의 머리 {heading!r} 가 정확히 하나가 아니다 ({len(starts)}개)"
    )
    level = len(heading) - len(heading.lstrip("#"))
    out: list[str] = []
    for line in lines[starts[0] + 1 :]:
        stripped = line.lstrip()
        if stripped.startswith("#"):
            depth = len(stripped) - len(stripped.lstrip("#"))
            if depth <= level and stripped[depth : depth + 1] == " ":
                break
        out.append(line)
    return out


def _find_table(
    spec: str, heading: str, header: tuple[str, ...], label: str | None
) -> list[Row]:
    """절 안에서 머리 행이 ``header`` 인 표(``label`` 이 있으면 바로 앞이 그 꼬리표)."""
    lines = _section_lines(spec, heading)
    found: list[list[Row]] = []
    for i, line in enumerate(lines):
        if not line.startswith("|") or (i > 0 and lines[i - 1].startswith("|")):
            continue
        if tuple(_split_cells(line)) != header:
            continue
        if label is not None:
            prev = next((p for p in reversed(lines[:i]) if p.strip()), "")
            if not prev.strip().startswith(label):
                continue
        rows: list[Row] = []
        for body in lines[i + 2 :]:
            if not body.startswith("|"):
                break
            cells = _split_cells(body)
            assert len(cells) == len(header), (
                f"{spec} {heading}: 칸의 수가 머리 행과 다르다: {body!r}"
            )
            rows.append(dict(zip(header, cells, strict=True)))
        found.append(rows)
    assert len(found) == 1, (
        f"{spec} {heading}: 머리 행 {header!r}"
        + (f"(꼬리표 {label!r})" if label else "")
        + f" 인 표가 정확히 하나가 아니다 ({len(found)}개)"
    )
    assert found[0], f"{spec} {heading}: 표에 행이 없다"
    return found[0]


# ── 칸의 표기 ────────────────────────────────────────────


def _plain(cell: str) -> str:
    """``\\`'market'\\``` → ``market`` (백틱과 따옴표를 벗긴다)."""
    text = cell.strip().strip("`").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]
    return text


def _ticked(cell: str) -> list[str]:
    """칸 안의 백틱 토막들."""
    return re.findall(r"`([^`]+)`", cell)


def _percent(cell: str) -> Decimal:
    """``0.015%`` → ``Decimal("0.00015")``, ``0`` → ``Decimal("0")``."""
    text = cell.strip()
    if text.endswith("%"):
        return Decimal(text[:-1]) / 100
    return Decimal(text)


_REQUIRED = "(필수)"


def _default_cell(cell: str) -> object:
    """전략 메타의 기본값 칸 → 파이썬 값(필수면 ``_REQUIRED``)."""
    if cell.strip() == _REQUIRED:
        return _REQUIRED
    value = ast.literal_eval(_plain_code(cell))
    return (type(value).__name__, value)


def _plain_code(cell: str) -> str:
    """``\\`"agent"\\``` → ``"agent"`` (백틱만 벗긴다)."""
    return cell.strip().strip("`")


# ── 코드의 값 ────────────────────────────────────────────


def _local_dict(path: str, func: str, name: str) -> dict[object, object]:
    """``path`` 의 함수 ``func`` 안에서 ``name = {...}`` 로 둔 지역 사전."""
    tree = ast.parse((_SRC / path).read_text(encoding="utf-8"))
    funcs = [
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == func
    ]
    assert len(funcs) == 1, f"{path}: 함수 {func} 가 정확히 하나가 아니다"
    for node in ast.walk(funcs[0]):
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)
            and isinstance(node.value, ast.Dict)
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{path}:{func} 에 지역 사전 {name} 이 없다")


def _returned_dict_keys(path: str, func: str) -> set[str]:
    """``path`` 의 함수 ``func`` 가 돌려주는 사전 문자의 키."""
    tree = ast.parse((_SRC / path).read_text(encoding="utf-8"))
    funcs = [
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == func
    ]
    assert len(funcs) == 1, f"{path}: 함수 {func} 가 정확히 하나가 아니다"
    returns = [
        n
        for n in ast.walk(funcs[0])
        if isinstance(n, ast.Return) and isinstance(n.value, ast.Dict)
    ]
    assert len(returns) == 1, (
        f"{path}:{func} 가 사전 문자를 돌려주는 곳이 하나가 아니다"
    )
    return {ast.literal_eval(k) for k in returns[0].value.keys if k is not None}


def _log_payload(exc: bool) -> dict[str, object]:
    record = logging.LogRecord("t", logging.INFO, "p", 1, "m", (), None)
    if exc:
        try:
            raise ValueError("x")
        except ValueError:
            record.exc_info = sys.exc_info()
    return json.loads(JsonFormatter().format(record))


def _strategy_meta_defaults() -> set[Hashable]:
    params = inspect.signature(StrategyMeta.__init__).parameters.values()
    return {
        (
            p.name,
            _REQUIRED
            if p.default is inspect.Parameter.empty
            else (type(p.default).__name__, p.default),
        )
        for p in params
        if p.name != "self"
    }


_READINESS_COLUMNS = tuple(flag.value for flag in ALL_FLAGS)


def _unregistered_broker_types() -> tuple[str, ...]:
    """레지스트리 밖의 종류: 스펙이 적는 옛 종류와 등록되지 않은 임의의 문자열."""
    text = (_SPECS / "account/03-data-model.md").read_text(encoding="utf-8")
    legacy = re.findall(r"broker_type='([^']+)'", text)
    assert legacy == ["kis-overseas"], (
        f"account/03 의 옛 종류의 행이 달라졌다: {legacy!r}"
    )
    unregistered = (*legacy, "no-such-broker-3625")
    assert not set(unregistered) & (set(BROKER_REGISTRY) | set(BROKER_PRESETS))
    return unregistered


def _exemption_matrix() -> set[Hashable]:
    """증권사의 종류와 거래 모드의 조합 전부 → 플래그마다 면제/요구."""
    return {
        (
            broker_type,
            mode.value,
            tuple(
                "면제"
                if is_flag_exempt(f, broker_type=broker_type, trading_mode=mode)
                else "요구"
                for f in ALL_FLAGS
            ),
        )
        for broker_type in sorted(
            set(BROKER_REGISTRY)
            | set(BROKER_PRESETS)
            | set(_unregistered_broker_types())
        )
        for mode in TradingMode
    }


def _preset_cells() -> set[Hashable]:
    out: set[Hashable] = set()
    for broker_type, p in BROKER_PRESETS.items():
        values: dict[str, object] = {
            "exchange": p.exchange,
            "currency": p.currency,
            "timezone": p.timezone,
            "trading_hours": (p.trading_hours_start, p.trading_hours_end),
            "buy_commission": p.buy_commission_rate,
            "sell_commission": p.sell_commission_rate,
            "market_order_buffer": p.market_order_reserve_buffer_rate,
            "default_account_id": p.default_account_id,
            "default_name": p.default_name,
            "required_credentials": tuple(p.required_credentials),
        }
        out |= {(broker_type, column, value) for column, value in values.items()}
    return out


def _preset_row(row: Row) -> Iterable[Hashable]:
    """프리셋 표의 행 → ``(broker_type, 열, 코드의 표기의 값)`` (표기는 여기 한 곳)."""
    broker_type = _plain(row["broker_type"])
    start, end = row["trading_hours"].split("–")
    credentials = row["required_credentials"]
    values: dict[str, object] = {
        "exchange": _plain(row["exchange"]),
        "currency": _plain(row["currency"]),
        "timezone": _plain(row["timezone"]),
        "trading_hours": (start.strip(), end.strip()),
        "buy_commission": _percent(row["buy_commission"]),
        "sell_commission": _percent(row["sell_commission"]),
        "market_order_buffer": _percent(row["market_order_buffer"]),
        "default_account_id": _plain(row["default_account_id"]),
        "default_name": _plain(row["default_name"]),
        "required_credentials": ()
        if credentials.startswith("없음")
        else tuple(_ticked(credentials)),
    }
    return [(broker_type, column, value) for column, value in values.items()]


def _kis_code_class(code: str) -> str:
    if code == error_codes.TOKEN_RATE_LIMIT_MSG_CODE:
        assert code not in error_codes.TRANSIENT_MSG_CODES
        return "auth-only"
    if code in error_codes.TRANSIENT_MSG_CODES:
        return "transient"
    if code in error_codes.PERMANENT_MSG_CODES:
        return "permanent"
    return "unclassified"


def _kis_egw_codes() -> set[Hashable]:
    both = error_codes.TRANSIENT_MSG_CODES & error_codes.PERMANENT_MSG_CODES
    assert not both, f"일시·영구 두 집합에 함께 든 코드: {sorted(both)}"
    codes = (
        set(error_codes.KIS_ERROR_MESSAGES)
        | error_codes.PERMANENT_MSG_CODES
        | error_codes.TRANSIENT_MSG_CODES
        | {error_codes.TOKEN_RATE_LIMIT_MSG_CODE}
    )
    return {
        (c, _kis_code_class(c), error_codes.KIS_ERROR_MESSAGES.get(c, ""))
        for c in codes
        if c.startswith("EGW")
    }


def _kis_egw_row(row: Row) -> Iterable[Hashable]:
    cls = row["분류"].strip("* ")
    cls = "auth-only" if cls.startswith("auth-only") else cls
    return [(_plain(row["msg_cd"]), cls, row["한글 메시지"].strip())]


# ── 선언 ─────────────────────────────────────────────────


@dataclass(frozen=True)
class Binding:
    """스펙의 표 하나와 코드의 값의 집합 하나를 묶는 선언."""

    id: str
    spec: str
    section: str
    header: tuple[str, ...]
    row_values: Callable[[Row], Iterable[Hashable]]
    code_values: Callable[[], set[Hashable]]
    label: str | None = None
    row_filter: Callable[[Row], bool] | None = None
    excluded: dict[Hashable, str] = field(default_factory=dict)
    code_only_ok: Callable[[Hashable], bool] | None = None


def _col(
    name: str, conv: Callable[[str], Hashable] = _plain
) -> Callable[[Row], list[Hashable]]:
    return lambda row: [conv(row[name])]


def _pair(a: str, b: str) -> Callable[[Row], list[Hashable]]:
    return lambda row: [(_plain(row[a]), _plain(row[b]))]


_DART = "data-feed/05-data-sources.md"
_DART_SECTION = "### DART OpenAPI — 재무제표"
_DART_HEADER = ("코드", "보고서")
_DART_LABEL = "**보고서 코드 (`reprt_code`):**"

BINDINGS: tuple[Binding, ...] = (
    Binding(
        id="kis-order-type",
        spec="broker-adapter/08-kis-domestic-adapter.md",
        section="### KIS 주문 유형 매핑",
        header=("order_type", "ORD_DVSN", "설명"),
        row_values=_pair("order_type", "ORD_DVSN"),
        code_values=lambda: set(
            _local_dict("broker/kis.py", "_map_order_type", "mapping").items()
        ),
    ),
    Binding(
        id="kis-order-status",
        spec="broker-adapter/08-kis-domestic-adapter.md",
        section="### KIS 주문 상태 코드 매핑",
        header=("KIS 상태 코드", "Ante 상태", "설명"),
        row_values=_pair("KIS 상태 코드", "Ante 상태"),
        code_values=lambda: set(
            _local_dict("broker/kis.py", "_map_order_status", "mapping").items()
        ),
    ),
    Binding(
        id="log-required-keys",
        spec="logging/03-json-schema.md",
        section="## 필수 필드 (모든 엔트리)",
        header=("필드", "타입", "예시", "설명"),
        row_values=_col("필드"),
        code_values=lambda: set(_log_payload(exc=False)),
    ),
    Binding(
        id="log-exception-keys",
        spec="logging/03-json-schema.md",
        section="## Exception 필드 (예외 포함 시)",
        header=("필드", "설명"),
        row_values=_col("필드"),
        code_values=lambda: {f"exc.{k}" for k in _log_payload(exc=True)["exc"]},  # type: ignore[union-attr]
    ),
    Binding(
        id="approval-type",
        spec="approval/03-enums.md",
        section="### ApprovalType (StrEnum)",
        header=("값", "설명", "승인 시 실행 내용"),
        row_values=_col("값"),
        code_values=lambda: {m.name for m in ApprovalType},
    ),
    Binding(
        id="approval-executors",
        spec="approval/03-enums.md",
        section="### ApprovalType (StrEnum)",
        header=("값", "설명", "승인 시 실행 내용"),
        row_values=_col("값"),
        code_values=lambda: {
            ApprovalType(k).name if k in set(ApprovalType) else f"<유형이 아닌 키 {k}>"
            for k in _returned_dict_keys("approval/handlers.py", "build_executors")
        },
    ),
    Binding(
        id="strategy-meta-defaults",
        spec="strategy/03-01-strategy-interface.md",
        section="#### StrategyMeta 핵심 필드",
        header=("필드", "타입", "기본값", "설명"),
        row_values=lambda row: [(_plain(row["필드"]), _default_cell(row["기본값"]))],
        code_values=_strategy_meta_defaults,
        excluded={
            (
                "author",
                ("NoneType", None),
            ): "하위 호환의 키워드 인자 — author_name/author_id로 옮겨 적는다"
        },
    ),
    Binding(
        id="strategy-meta-slots",
        spec="strategy/03-01-strategy-interface.md",
        section="#### StrategyMeta 핵심 필드",
        header=("필드", "타입", "기본값", "설명"),
        row_values=_col("필드"),
        code_values=lambda: set(StrategyMeta.__slots__),
    ),
    Binding(
        id="rule-result",
        spec="rule-engine/04-rule-interface.md",
        section="### RuleResult (Enum)",
        header=("값", "설명"),
        row_values=_col("값"),
        code_values=lambda: {m.name for m in RuleResult},
    ),
    Binding(
        id="rule-action",
        spec="rule-engine/04-rule-interface.md",
        section="### RuleAction (Enum)",
        header=("값", "설명"),
        row_values=_col("값"),
        code_values=lambda: {m.name for m in RuleAction},
    ),
    Binding(
        id="strategy-status",
        spec="strategy/03-10-strategy-registry.md",
        section="#### StrategyStatus (StrEnum)",
        header=("값", "설명"),
        row_values=_col("값"),
        code_values=lambda: {m.name for m in StrategyStatus},
    ),
    Binding(
        id="trade-type",
        spec="trade/03-01-trade-record.md",
        section="#### TradeType",
        header=("값", "설명"),
        row_values=_col("값"),
        code_values=lambda: {m.name for m in TradeType},
    ),
    Binding(
        id="readiness-flag",
        spec="account/02-design-decisions.md",
        section="#### (2) 4 플래그 (per-account, 디폴트 = not_ready)",
        header=("플래그", "ready 조건", "비고"),
        row_values=_col("플래그"),
        code_values=lambda: {f.value for f in ReadinessFlag},
    ),
    Binding(
        id="readiness-exemption",
        spec="account/02-design-decisions.md",
        section="#### (4) 면제 매트릭스 ([must_fix A], normative)",
        header=("broker_type", "trading_mode", *_READINESS_COLUMNS),
        row_values=lambda row: [
            (
                _plain(row["broker_type"]),
                _plain(row["trading_mode"]),
                tuple(
                    "면제" if row[c].startswith("면제") else row[c].strip()
                    for c in _READINESS_COLUMNS
                ),
            )
        ],
        code_values=_exemption_matrix,
        code_only_ok=lambda v: all(cell == "요구" for cell in v[2]),  # type: ignore[index]
    ),
    Binding(
        id="broker-presets",
        spec="account/03-data-model.md",
        section="### BROKER_PRESETS",
        header=(
            "broker_type",
            "exchange",
            "currency",
            "timezone",
            "trading_hours",
            "buy_commission",
            "sell_commission",
            "market_order_buffer",
            "default_account_id",
            "default_name",
            "required_credentials",
        ),
        row_values=_preset_row,
        code_values=_preset_cells,
    ),
    Binding(
        id="error-code-constants",
        spec="broker-adapter/10-commission-info.md",
        section="### 에러 코드 분류",
        header=("상수", "설명"),
        row_values=_col("상수"),
        code_values=lambda: {
            n
            for n, v in vars(error_codes).items()
            if n.isupper() and isinstance(v, frozenset)
        },
    ),
    Binding(
        id="retryable-http-status",
        spec="broker-adapter/10-commission-info.md",
        section="### 에러 코드 분류",
        header=("상수", "설명"),
        row_filter=lambda row: _plain(row["상수"]) == "RETRYABLE_HTTP_STATUS_CODES",
        row_values=lambda row: [int(x) for x in row["설명"].split(",")],
        code_values=lambda: set(error_codes.RETRYABLE_HTTP_STATUS_CODES),
    ),
    Binding(
        id="kis-egw-codes",
        spec="broker-adapter/07-kis-base-adapter.md",
        section="### `EGW00133` / `EGW00201` 에러 코드 등록 (#2396)",
        header=("msg_cd", "분류", "한글 메시지", "처리"),
        row_values=_kis_egw_row,
        code_values=_kis_egw_codes,
    ),
    Binding(
        id="dart-reprt-codes-source",
        spec=_DART,
        section=_DART_SECTION,
        header=_DART_HEADER,
        label=_DART_LABEL,
        row_values=lambda row: [
            (_plain(row["코드"]), re.sub(r"\s*\([^)]*\)$", "", row["보고서"]))
        ],
        code_values=lambda: set(dart.REPRT_CODES.items()),
    ),
    Binding(
        id="dart-reprt-codes-collector",
        spec=_DART,
        section=_DART_SECTION,
        header=_DART_HEADER,
        label=_DART_LABEL,
        row_values=_col("코드"),
        code_values=lambda: set(dart_collector.REPRT_CODES),
    ),
    Binding(
        id="dart-reprt-codes-quarter",
        spec=_DART,
        section=_DART_SECTION,
        header=_DART_HEADER,
        label=_DART_LABEL,
        row_values=_col("코드"),
        code_values=lambda: set(dart_collector.REPRT_TO_QUARTER),
    ),
    Binding(
        id="dart-reprt-codes-normalizer",
        spec=_DART,
        section=_DART_SECTION,
        header=_DART_HEADER,
        label=_DART_LABEL,
        row_values=_col("코드"),
        code_values=lambda: set(_REPRT_CODE_MAP),
    ),
)


def _table_values(binding: Binding) -> set[Hashable]:
    rows = _find_table(binding.spec, binding.section, binding.header, binding.label)
    if binding.row_filter is not None:
        rows = [r for r in rows if binding.row_filter(r)]
        assert rows, f"[{binding.id}] 거르는 조건에 맞는 행이 없다"
    values: set[Hashable] = set()
    for row in rows:
        values.update(binding.row_values(row))
    return values


@pytest.mark.parametrize("binding", BINDINGS, ids=[b.id for b in BINDINGS])
def test_spec_table_matches_code(binding: Binding) -> None:
    """표의 값의 집합과 코드의 값의 집합이 같다(선언한 제외를 뺀 뒤)."""
    table = _table_values(binding)
    code = binding.code_values()
    assert code, f"[{binding.id}] 코드의 값의 집합이 비었다"
    for value, reason in binding.excluded.items():
        assert reason, f"[{binding.id}] 제외 {value!r} 의 이유가 없다"
        assert value in table | code, (
            f"[{binding.id}] 제외 {value!r} 가 어느 쪽에도 없다"
        )
    table -= set(binding.excluded)
    code -= set(binding.excluded)
    only_code = code - table
    if binding.code_only_ok is not None:
        only_code = {v for v in only_code if not binding.code_only_ok(v)}
    only_table = table - code
    assert not only_table and not only_code, (
        f"[{binding.id}] {binding.spec} {binding.section}: "
        f"표에만 있는 값 {sorted(map(repr, only_table))}, "
        f"코드에만 있는 값 {sorted(map(repr, only_code))}"
    )


def test_binding_ids_are_unique() -> None:
    ids = [b.id for b in BINDINGS]
    assert len(ids) == len(set(ids))
