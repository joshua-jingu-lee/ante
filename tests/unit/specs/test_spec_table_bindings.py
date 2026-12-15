"""스펙에 남기는 표의 값을 코드의 값과 묶는 표 주도 테스트 (#3625).

선언(`BINDINGS`)마다 스펙 파일의 절에서 머리 행이 같은 표를 하나 찾아, 행에서
뽑은 값의 집합을 코드가 내는 값의 집합과 견준다. 절이나 표가 없거나 머리 행이
다르면 실패한다(조용히 0건으로 통과하지 않는다).

이 파일이 묶지 않는 표와 이유:
- 검증 등급(``approval/08``): ``ValidationResult.grade`` 는 ``str`` 이라 견줄 코드의
  값의 집합이 없다.
- 각 표의 설명·처리·뜻의 열: 계약의 서술이라 값으로 묶지 않는다.
- 봇의 구독의 표의 「전략 콜백」 열: ``Bot.on_order_update`` 의 분기를 불러야 잰다.

구독의 표는 기록용 버스(``_RecordingBus``)로 실제 배선 메서드를 불러 잰다. 봇 관리자는
``main.py`` 가 넘기는 값으로 만든다 — 운영의 배선이 바뀌면 이 테스트와 봇의 구독의 표를
함께 고친다. ``WIRINGS`` 는 ``src/ante`` 의 ``subscribe`` 호출 전부의 목록이다.
"""

from __future__ import annotations

import ast
import functools
import importlib.util
import inspect
import json
import logging
import re
import sys
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ante.account.models import TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.account.readiness import ALL_FLAGS, ReadinessFlag, is_flag_exempt
from ante.approval.models import ApprovalType
from ante.bot.manager import BotManager
from ante.bot.signal_channel import SignalChannel
from ante.broker import error_codes
from ante.broker.registry import BROKER_REGISTRY
from ante.core.log.formatter import JsonFormatter
from ante.data.normalizer import _REPRT_CODE_MAP
from ante.eventbus import events as events_module
from ante.eventbus.events import Event
from ante.feed.pipeline import dart_collector
from ante.feed.sources import dart
from ante.gateway.gateway import APIGateway
from ante.rule.base import RuleAction, RuleResult
from ante.rule.engine import RuleEngine
from ante.strategy.base import StrategyMeta
from ante.strategy.registry import StrategyStatus
from ante.trade.models import TradeType
from ante.trade.recorder import TradeRecorder
from ante.treasury.treasury import Treasury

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


# ── 구독과 발행: 기록용 버스 ─────────────────────────────


class _RecordingBus:
    """``subscribe`` 의 호출을 ``(이벤트 이름, 우선순위)`` 로 기록하는 가짜 버스."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def subscribe(
        self, event_type: type, handler: Callable[..., object], priority: int = 0
    ) -> None:
        assert callable(handler), (
            f"{event_type.__name__} 의 핸들러가 호출 가능하지 않다"
        )
        self.calls.append((event_type.__name__, priority))


def _names(bus: _RecordingBus) -> set[Hashable]:
    return {name for name, _ in bus.calls}


def _with_priority(bus: _RecordingBus) -> set[Hashable]:
    return set(bus.calls)


def _main_bot_manager_supervised() -> object:
    """``main.py`` 의 관리자 생성 호출(정확히 하나)이 넘기는 ``supervised`` 의 값."""
    tree = ast.parse((_SRC / "main.py").read_text(encoding="utf-8"))
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and (
            (isinstance(n.func, ast.Name) and n.func.id == "BotManager")
            or (isinstance(n.func, ast.Attribute) and n.func.attr == "BotManager")
        )
    ]
    assert len(calls) == 1, f"main.py 의 BotManager 생성 호출이 {len(calls)}개다"
    keywords = calls[0].keywords
    assert all(k.arg is not None for k in keywords), "main.py 가 **인자를 넘긴다"
    given = [k.value for k in keywords if k.arg == "supervised"]
    if given:
        return ast.literal_eval(given[0])
    return inspect.signature(BotManager.__init__).parameters["supervised"].default


def _bot_subscriptions() -> set[Hashable]:
    """운영의 값으로 만든 관리자의 구독과 봇마다의 구독."""
    bus = _RecordingBus()
    manager = BotManager(
        eventbus=bus,  # type: ignore[arg-type]
        db=MagicMock(),
        supervised=_main_bot_manager_supervised(),  # type: ignore[arg-type]
    )
    manager._subscribe_events()
    fake_bot = SimpleNamespace(
        on_order_filled=lambda e: None,
        on_external_signal=lambda e: None,
        on_order_update=lambda e: None,
    )
    manager._register_bot_events(fake_bot)  # type: ignore[arg-type]
    return _names(bus)


def _trade_subscriptions() -> set[Hashable]:
    bus = _RecordingBus()
    TradeRecorder(db=MagicMock(), position_history=MagicMock()).subscribe(bus)  # type: ignore[arg-type]
    return _names(bus)


def _treasury_subscriptions() -> set[Hashable]:
    bus = _RecordingBus()
    Treasury(MagicMock(), bus, account_id="spec-3625")._subscribe_events()  # type: ignore[arg-type]
    return _with_priority(bus)


def _gateway_subscriptions() -> set[Hashable]:
    bus = _RecordingBus()
    gateway = object.__new__(APIGateway)
    gateway._eventbus = bus  # type: ignore[assignment]
    gateway._subscribe_events()
    return _names(bus)


def _signal_channel_bus() -> _RecordingBus:
    bus = _RecordingBus()
    channel = object.__new__(SignalChannel)
    channel._eventbus = bus  # type: ignore[assignment]
    channel._subscribe_events()
    return bus


def _rule_engine_subscriptions() -> set[Hashable]:
    bus = _RecordingBus()
    RuleEngine(bus, account_id="spec-3625").start()  # type: ignore[arg-type]
    return _with_priority(bus)


def _signal_channel_statuses() -> set[Hashable]:
    """``SignalChannel._on_order_update`` 가 ``status`` 에 넣는 글자."""
    tree = ast.parse((_SRC / "bot/signal_channel.py").read_text(encoding="utf-8"))
    funcs = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef | ast.FunctionDef)
        and n.name == "_on_order_update"
    ]
    assert len(funcs) == 1
    return {
        node.value.value
        for node in ast.walk(funcs[0])
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "status" for t in node.targets)
        and isinstance(node.value, ast.Constant)
        and node.value.value
    }


_EVENT_NAMES = frozenset(
    n
    for n, c in vars(events_module).items()
    if isinstance(c, type) and issubclass(c, Event) and c is not Event
)


def _load_event_catalog_generator() -> ModuleType:
    name = "generate_event_catalog"
    if name in sys.modules:
        return sys.modules[name]
    path = _REPO_ROOT / "scripts" / "generate_event_catalog.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _constructed(path: str) -> set[str]:
    """``src/ante/{path}`` 가 만드는 이벤트(이벤트 카탈로그의 생성기의 스캔)."""
    source = (_SRC / path).read_text(encoding="utf-8")
    found: set[str] = _load_event_catalog_generator().constructed_events(
        source, f"src/ante/{path}", _EVENT_NAMES
    )
    return found


# ── 구독과 발행: 배선의 닫힘 ─────────────────────────────


@dataclass(frozen=True)
class Wiring:
    """``src/ante`` 의 ``*.subscribe(...)`` 호출 하나(함수와 받는 쪽의 글자)."""

    site: str
    call: str
    bus: bool
    reason: str


_EVENTBUS = "self._eventbus.subscribe"
_NO_TABLE = "묶을 구독의 표가 없다"

WIRINGS: tuple[Wiring, ...] = (
    Wiring(
        "bot/manager.py:BotManager._subscribe_events",
        _EVENTBUS,
        True,
        "bot-subscriptions",
    ),
    Wiring(
        "bot/manager.py:BotManager._subscribe_supervised",
        _EVENTBUS,
        True,
        "bot-subscriptions(main.py 가 supervised 를 켤 때)",
    ),
    Wiring(
        "bot/manager.py:BotManager._register_bot_events",
        _EVENTBUS,
        True,
        "bot-subscriptions",
    ),
    Wiring(
        "bot/signal_channel.py:SignalChannel._subscribe_events",
        _EVENTBUS,
        True,
        "signal-channel-events",
    ),
    Wiring(
        "gateway/gateway.py:APIGateway._subscribe_events",
        _EVENTBUS,
        True,
        "gateway-subscriptions",
    ),
    Wiring(
        "rule/engine.py:RuleEngine.start", _EVENTBUS, True, "rule-engine-subscriptions"
    ),
    Wiring(
        "trade/recorder.py:TradeRecorder.subscribe",
        "eventbus.subscribe",
        True,
        "trade-subscriptions",
    ),
    Wiring(
        "treasury/treasury.py:Treasury._subscribe_events",
        _EVENTBUS,
        True,
        "treasury-subscriptions",
    ),
    Wiring(
        "bot/providers/virtual.py:VirtualExecutor.subscribe", _EVENTBUS, True, _NO_TABLE
    ),
    Wiring(
        "gateway/stream_integration.py:StreamIntegration.start",
        _EVENTBUS,
        True,
        _NO_TABLE,
    ),
    Wiring(
        "main.py:_init_core",
        "s.eventbus.subscribe",
        True,
        _NO_TABLE + "(로그 수준의 설정 변경)",
    ),
    Wiring("main.py:_subscribe_order_tracker", "eventbus.subscribe", True, _NO_TABLE),
    Wiring(
        "notification/service.py:NotificationService.subscribe",
        _EVENTBUS,
        True,
        _NO_TABLE,
    ),
    Wiring(
        "report/draft.py:ReportDraftGenerator.initialize", _EVENTBUS, True, _NO_TABLE
    ),
    Wiring(
        "gateway/stream_integration.py:StreamIntegration._sync_subscriptions",
        "self._stream.subscribe",
        False,
        "시세 스트림의 종목 구독이다",
    ),
    Wiring(
        "main.py:_init_trading",
        "s.trade_recorder.subscribe",
        False,
        "위의 배선 메서드를 부르는 자리다",
    ),
    Wiring(
        "main.py:_init_trading",
        "s.virtual_executor.subscribe",
        False,
        "위의 배선 메서드를 부르는 자리다",
    ),
    Wiring(
        "main.py:_init_notification_service",
        "s.notification_service.subscribe",
        False,
        "위의 배선 메서드를 부르는 자리다",
    ),
)


@functools.cache
def _scan_subscribe_calls() -> dict[
    tuple[str, str], ast.FunctionDef | ast.AsyncFunctionDef
]:
    """``src/ante`` 에서 속성 이름이 ``subscribe`` 인 호출 → 그 호출이 든 함수."""
    found: dict[tuple[str, str], ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def visit(node: ast.AST, stack: tuple[ast.AST, ...], rel: str = rel) -> None:
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "subscribe":
                    funcs = [
                        s
                        for s in stack
                        if isinstance(s, ast.FunctionDef | ast.AsyncFunctionDef)
                    ]
                    assert funcs, f"{rel}: 함수 밖의 subscribe 호출"
                    qual = ".".join(
                        s.name  # type: ignore[attr-defined]
                        for s in stack
                        if isinstance(
                            s, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
                        )
                    )
                    found[(f"{rel}:{qual}", ast.unparse(node.func))] = funcs[-1]
            for child in ast.iter_child_nodes(node):
                visit(child, (*stack, node))

        visit(tree, ())
    return found


def _class_methods(site: str) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    rel, qual = site.split(":")
    if "." not in qual:
        return {}
    tree = ast.parse((_SRC / rel).read_text(encoding="utf-8"))
    cls = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.ClassDef) and n.name == qual.split(".")[0]
    )
    return {
        n.name: n
        for n in cls.body
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def _event_subscribers() -> dict[str, set[str]]:
    """이벤트 → 그것을 이름으로 적는 버스 배선의 주인(클래스, 없으면 함수).

    배선 함수의 본문과 그 함수가 ``self.<메서드>()`` 로 부르는 같은 클래스의
    메서드를 본다.
    """
    calls = _scan_subscribe_calls()
    owners: dict[str, set[str]] = {}
    for w in WIRINGS:
        if not w.bus:
            continue
        func = calls[(w.site, w.call)]
        methods = _class_methods(w.site)
        bodies: list[ast.AST] = [func]
        for node in ast.walk(func):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "self"
                and node.func.attr in methods
            ):
                bodies.append(methods[node.func.attr])
        owner = w.site.split(":")[1].split(".")[0]
        for body in bodies:
            for node in ast.walk(body):
                if isinstance(node, ast.Name) and node.id in _EVENT_NAMES:
                    owners.setdefault(node.id, set()).add(owner)
    return owners


def _subscriber_pairs(path: str) -> set[Hashable]:
    """``path`` 가 만드는 이벤트마다 ``(이벤트, 구독하는 주인 또는 "없음")``."""
    subscribers = _event_subscribers()
    return {
        (event, owner)
        for event in _constructed(path)
        for owner in sorted(subscribers.get(event) or {"없음"})
    }


def _subscriber_row(row: Row) -> Iterable[Hashable]:
    """``구독자`` 칸의 첫 낱말(``현재 직접 구독자 없음`` 은 ``없음``)."""
    cell = row["구독자"].strip()
    if cell.startswith("현재 직접 구독자 없음"):
        owner = "없음"
    else:
        match = re.match(r"\w+", cell)
        assert match, f"구독자 칸의 첫 낱말이 없다: {cell!r}"
        owner = match.group(0)
    return [(_plain(row["이벤트"]), owner)]


def _rule_engine_list(lines: list[str]) -> Iterable[Hashable]:
    """``- `Event` (priority=N): …`` 의 목록 → ``(이벤트, 우선순위)`` (없으면 0)."""
    out: list[Hashable] = []
    for line in lines:
        match = re.match(r"- `(\w+Event)`(?: \(priority=(\d+)\))?:", line)
        if match:
            out.append((match.group(1), int(match.group(2) or 0)))
    return out


def _backticked_events(lines: list[str]) -> Iterable[Hashable]:
    return {n for line in lines for n in re.findall(r"`([A-Z]\w*Event)`", line)}


def _status_vocab(lines: list[str]) -> Iterable[Hashable]:
    vocab = [v for line in lines for v in re.findall(r"status vocab `([^`]+)`", line)]
    assert len(vocab) == 1, f"status vocab 이 정확히 하나가 아니다 ({len(vocab)}개)"
    return vocab[0].split("｜")


# ── 선언 ─────────────────────────────────────────────────


@dataclass(frozen=True)
class Binding:
    """스펙의 표 하나와 코드의 값의 집합 하나를 묶는 선언.

    ``header`` 가 ``None`` 이면 표가 아니라 절의 줄에서 ``section_values`` 가
    값을 뽑는다.
    """

    id: str
    spec: str
    section: str
    header: tuple[str, ...] | None
    row_values: Callable[[Row], Iterable[Hashable]] | None
    code_values: Callable[[], set[Hashable]]
    label: str | None = None
    row_filter: Callable[[Row], bool] | None = None
    excluded: dict[Hashable, str] = field(default_factory=dict)
    code_only_ok: Callable[[Hashable], bool] | None = None
    section_values: Callable[[list[str]], Iterable[Hashable]] | None = None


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
_BOT_EVENTS = "bot/04-eventbus-integration.md"
_BOT_EVENTS_SECTION = "# 이벤트 버스 연동 (EventBus Integration)"
_SIGNAL_SECTION = "### 데몬-side SignalChannel 구독 (`signal.connect`, #2334)"
_GATEWAY = "api-gateway/api-gateway.md"
_GATEWAY_SECTION = "### 이벤트 연동"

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
    Binding(
        id="bot-subscriptions",
        spec=_BOT_EVENTS,
        section=_BOT_EVENTS_SECTION,
        header=("이벤트", "처리", "전략 콜백"),
        label="**구독하는 이벤트**",
        row_values=_col("이벤트"),
        code_values=_bot_subscriptions,
    ),
    Binding(
        id="signal-channel-events",
        spec=_BOT_EVENTS,
        section=_SIGNAL_SECTION,
        header=None,
        row_values=None,
        section_values=_backticked_events,
        code_values=lambda: _names(_signal_channel_bus()),
        excluded={
            "ExternalSignalEvent": "인바운드 — 채널이 발행하고 봇이 구독한다",
        },
    ),
    Binding(
        id="signal-channel-statuses",
        spec=_BOT_EVENTS,
        section=_SIGNAL_SECTION,
        header=None,
        row_values=None,
        section_values=_status_vocab,
        code_values=_signal_channel_statuses,
    ),
    Binding(
        id="trade-subscriptions",
        spec="trade/04-eventbus-integration.md",
        section="# 이벤트 버스 연동 (EventBus Integration)",
        header=("구분", "이벤트", "처리"),
        row_filter=lambda row: row["구분"] == "구독",
        row_values=_col("이벤트"),
        code_values=_trade_subscriptions,
    ),
    Binding(
        id="treasury-subscriptions",
        spec="treasury/05-treasury-manager.md",
        section="### 이벤트 연동",
        header=("구독 이벤트", "priority", "처리 내용"),
        row_values=lambda row: [(_plain(row["구독 이벤트"]), int(row["priority"]))],
        code_values=_treasury_subscriptions,
    ),
    Binding(
        id="rule-engine-subscriptions",
        spec="rule-engine/07-rule-engine-core.md",
        section="### 이벤트 구독",
        header=None,
        row_values=None,
        section_values=_rule_engine_list,
        code_values=_rule_engine_subscriptions,
    ),
    Binding(
        id="gateway-subscriptions",
        spec=_GATEWAY,
        section=_GATEWAY_SECTION,
        header=("이벤트", "설명"),
        label="**구독하는 이벤트**",
        row_values=_col("이벤트"),
        code_values=_gateway_subscriptions,
    ),
    Binding(
        id="gateway-published",
        spec=_GATEWAY,
        section=_GATEWAY_SECTION,
        header=("이벤트", "설명"),
        label="**발행하는 이벤트**",
        row_values=_col("이벤트"),
        code_values=lambda: set(_constructed("gateway/gateway.py")),
        excluded={
            "NotificationEvent": (
                "알림은 행의 설명이 적고 알림 스펙의 트리거의 표가 정본이다"
            ),
        },
    ),
    Binding(
        id="approval-events",
        spec="approval/10-eventbus-integration.md",
        section="# 이벤트 버스 연동 (EventBus Integration)",
        header=("이벤트", "발행 시점", "구독자"),
        row_values=_subscriber_row,
        code_values=lambda: _subscriber_pairs("approval/service.py"),
    ),
    Binding(
        id="account-events",
        spec="account/05-eventbus-integration.md",
        section="### 발행 이벤트",
        header=("이벤트", "발행 시점", "구독자"),
        row_values=_subscriber_row,
        code_values=lambda: _subscriber_pairs("account/service.py"),
        excluded={
            (
                "NotificationEvent",
                "NotificationService",
            ): "알림은 구독의 행이 아니다 — 각 행의 구독자 칸이 따로 적는다",
        },
    ),
)


def test_subscribe_wirings_are_closed() -> None:
    """``src/ante`` 의 ``subscribe`` 호출이 ``WIRINGS`` 와 같다(새 배선은 실패)."""
    found = set(_scan_subscribe_calls())
    declared = {(w.site, w.call) for w in WIRINGS}
    assert len(declared) == len(WIRINGS), "WIRINGS 에 같은 항목이 둘 있다"
    assert all(w.reason for w in WIRINGS)
    assert found == declared, (
        f"선언에 없는 호출 {sorted(found - declared)}, "
        f"코드에 없는 선언 {sorted(declared - found)}"
    )
    ids = {b.id for b in BINDINGS}
    for w in WIRINGS:
        if w.bus and not w.reason.startswith("묶을"):
            assert w.reason.split("(")[0] in ids, f"{w.site}: 선언 {w.reason} 이 없다"


def test_signal_channel_section_counts() -> None:
    """시그널 채널의 절이 적는 「N종」이 채널의 order_update 구독의 수와 같다."""
    lines = _section_lines(_BOT_EVENTS, _SIGNAL_SECTION)
    counts = {int(n) for line in lines for n in re.findall(r"(\d+)종", line)}
    updates = [n for n, _ in _signal_channel_bus().calls if n != "OrderFilledEvent"]
    assert counts == {len(updates)}, f"절의 수 {sorted(counts)}, 코드 {len(updates)}"


def _table_values(binding: Binding) -> set[Hashable]:
    if binding.header is None:
        assert binding.section_values is not None, f"[{binding.id}] 뽑는 함수가 없다"
        listed = set(
            binding.section_values(_section_lines(binding.spec, binding.section))
        )
        assert listed, f"[{binding.id}] {binding.spec} {binding.section}: 값이 없다"
        return listed
    assert binding.row_values is not None, f"[{binding.id}] 행의 함수가 없다"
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
