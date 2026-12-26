"""규칙 엔진의 로그 줄이 계좌(또는 봇·주문 식별자)를 싣는다. Refs #3293.

``RuleEngine``은 계좌마다 하나이고 모든 엔진이 같은 모듈 로거를 쓴다. 계좌가
여럿이면 계좌도 봇·주문도 싣지 않는 줄은 어느 계좌의 것인지 알 수 없다.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import ante.rule.engine as engine_module
from ante.account.models import Account, AccountStatus
from ante.account.readiness import ReadinessFlag, RuntimeReadinessRegistry
from ante.eventbus import EventBus
from ante.eventbus.events import (
    ConfigChangedEvent,
    OrderModifyEvent,
    OrderModifyRejectedEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
)
from ante.rule.config_update import account_rules_config_key
from ante.rule.engine import RuleEngine
from tests.unit._rule_engine_helpers import StubTreasury, fixed_quote

_LOGGER = engine_module.__name__
_PREFLIGHT_REASON = "OrderRequest preflight error (see logs)"

_LEVELS = {"debug", "info", "warning", "error", "exception", "critical", "log"}
_PLACEHOLDER = re.compile(r"%(?:%|[-#0 +]*\d*(?:\.\d+)?[sdrf])")
_UNSUPPORTED = re.compile(r"%(?:\(|[-#0 +]*\*)")

_EXEMPT: set[tuple[str, str]] = {
    ("_query_order_symbol_position", "bot_id"),
    ("_query_treasury_data", "bot_id"),
    ("_on_order_modify", "event.order_id"),
    ("_unrecovered_buy_age_seconds", "submitted_at"),
}


def _account_service() -> AsyncMock:
    service = AsyncMock()

    async def _get(account_id: str) -> Account:
        return Account(
            account_id=account_id,
            name=account_id,
            exchange="KRX",
            currency="KRW",
            broker_type="test",
            status=AccountStatus.ACTIVE,
        )

    service.get = AsyncMock(side_effect=_get)
    return service


def _registry(*account_ids: str) -> RuntimeReadinessRegistry:
    reg = RuntimeReadinessRegistry()
    for account_id in account_ids:
        reg.mark_ready(account_id, ReadinessFlag.TREASURY_SYNC)
    return reg


def _engine(bus: Any, account_id: str, registry: RuntimeReadinessRegistry) -> Any:
    engine = RuleEngine(
        treasury=StubTreasury(),
        eventbus=bus,
        account_id=account_id,
        account_service=_account_service(),
        runtime_readiness=registry,
    )
    engine.set_market_price_resolver(fixed_quote)
    return engine


def _buy(account_id: str, bot_id: Any) -> OrderRequestEvent:
    return OrderRequestEvent(
        account_id=account_id,
        bot_id=bot_id,
        strategy_id="s1",
        symbol="005930",
        side="buy",
        quantity=1.0,
        order_type="market",
        exchange="KRX",
    )


def _raise(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("simulated evaluate failure")


def _records(caplog: pytest.LogCaptureFixture, level: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == _LOGGER and r.levelname == level]


# ── 불변식: 모든 모듈 로거 호출이 식별자를 싣는다 ──


def _logger_calls() -> list[tuple[str, ast.Call]]:
    tree = ast.parse(Path(engine_module.__file__).read_text(encoding="utf-8"))
    found: list[tuple[str, ast.Call]] = []

    def visit(node: ast.AST, func: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = func
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = child.name
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr in _LEVELS
                and isinstance(child.func.value, ast.Name)
                and child.func.value.id == "logger"
            ):
                found.append((func, child))
            visit(child, name)

    visit(tree, "<module>")
    return found


def test_every_engine_log_call_carries_an_identifier() -> None:
    """엔진 파일의 모든 logger 호출이 계좌 또는 허용된 봇·주문 식별자를 싣는다."""
    calls = _logger_calls()
    assert len(calls) >= 30

    matched: set[tuple[str, str]] = set()
    missing: list[str] = []
    for func, call in calls:
        args = call.args[1:] if call.func.attr == "log" else call.args
        template = args[0]
        assert isinstance(template, ast.Constant) and isinstance(template.value, str)
        assert not _UNSUPPORTED.search(template.value), template.value
        placeholders = [p for p in _PLACEHOLDER.findall(template.value) if p != "%%"]
        assert len(placeholders) == len(args) - 1, (func, template.value)

        rendered = {ast.unparse(a) for a in args[1:]}
        if "self._account_id" in rendered:
            continue
        exempt = {(func, a) for a in rendered} & _EXEMPT
        if exempt:
            matched |= exempt
            continue
        missing.append(f"{func}: {template.value}")

    assert missing == []
    assert matched == _EXEMPT


def test_module_logs_only_through_its_logger() -> None:
    """``logging.<level>()`` 직접 호출이 없고, 모듈 로거는 ``logger`` 하나다."""
    tree = ast.parse(Path(engine_module.__file__).read_text(encoding="utf-8"))
    direct = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr in _LEVELS
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "logging"
    ]
    assert direct == []
    getters = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign)
        and isinstance(n.value, ast.Call)
        and ast.unparse(n.value.func) == "logging.getLogger"
    ]
    assert [ast.unparse(t) for n in getters for t in n.targets] == ["logger"]


# ── 사전검사 실패 줄 ──


async def test_preflight_failure_logs_its_own_account_and_bot(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """한 계좌의 사전검사 실패 줄은 그 계좌와 봇만 싣고, 거부 이벤트는 그대로다."""
    bus = EventBus()
    registry = _registry("acc-A", "acc-B")
    engine_a = _engine(bus, "acc-A", registry)
    engine_b = _engine(bus, "acc-B", registry)
    engine_a.start()
    engine_b.start()
    engine_b.evaluate = _raise

    rejected: list[OrderRejectedEvent] = []
    bus.subscribe(OrderRejectedEvent, lambda e: rejected.append(e))
    request = _buy("acc-B", "bot-b")

    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    await bus.publish(request)

    errors = _records(caplog, "ERROR")
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    message = errors[0].getMessage()
    assert "account=acc-B" in message
    assert "bot=bot-b" in message
    assert "acc-A" not in message

    assert len(rejected) == 1
    assert rejected[0].account_id == "acc-B"
    assert rejected[0].reason == _PREFLIGHT_REASON
    assert rejected[0].bot_id == "bot-b"
    assert rejected[0].order_id == str(request.event_id)


async def test_modify_failure_logs_its_account_bot_order_and_cause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """판정하다 실패한 정정의 줄은 계좌, 봇, 주문과 예외를 싣는다. 거부의 사유는
    고정된 글이라 까닭은 이 줄에만 남는다."""
    bus = EventBus()
    engine = _engine(bus, "acc-B", _registry("acc-B"))
    engine.start()
    engine.evaluate = _raise
    rejected: list[OrderModifyRejectedEvent] = []
    bus.subscribe(OrderModifyRejectedEvent, lambda e: rejected.append(e))

    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    await bus.publish(
        OrderModifyEvent(
            account_id="acc-B", bot_id="bot-b", order_id="ord-b", price=1.0
        )
    )

    assert [e.reason for e in rejected] == ["Rule evaluation error"]
    [error] = _records(caplog, "ERROR")
    message = error.getMessage()
    assert all(part in message for part in ("order=ord-b", "bot=bot-b", "acc-B"))
    assert error.exc_info is not None
    assert str(error.exc_info[1]) == "simulated evaluate failure"


async def test_safe_fallback_publish_failure_logs_account_and_bot(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """거부 발행까지 실패해도 ERROR 두 줄이 모두 계좌와 봇을 싣는다."""

    class _FailingBus:
        def subscribe(self, *args: Any, **kwargs: Any) -> None:
            return None

        async def publish(self, event: object) -> None:
            raise RuntimeError("publish down")

    engine = _engine(_FailingBus(), "acc-B", _registry("acc-B"))
    engine.evaluate = _raise

    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    await engine._on_order_request(_buy("acc-B", "bot-b"))

    errors = _records(caplog, "ERROR")
    assert len(errors) == 2
    for record in errors:
        assert record.exc_info is not None
        assert "account=acc-B" in record.getMessage()
        assert "bot=bot-b" in record.getMessage()


async def test_preflight_failure_with_unrenderable_bot_id_still_rejects(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """출력할 수 없는 봇 ID여도 거부는 나가고, 그 줄은 대체 문자열과 계좌를 싣는다."""

    class _Unprintable:
        def __str__(self) -> str:
            raise LookupError("str deliberately fails")

        def __repr__(self) -> str:
            raise LookupError("repr deliberately fails")

    bus = EventBus()
    engine = _engine(bus, "acc-B", _registry("acc-B"))

    async def _status_fails() -> Any:
        raise RuntimeError("simulated status failure")

    engine._resolve_account_status = _status_fails
    rejected: list[OrderRejectedEvent] = []
    bus.subscribe(OrderRejectedEvent, lambda e: rejected.append(e))
    bot_id = _Unprintable()
    hash(bot_id)

    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    await engine._on_order_request(_buy("acc-B", bot_id))

    assert len(rejected) == 1
    assert rejected[0].reason == _PREFLIGHT_REASON
    assert rejected[0].bot_id == "<unrenderable _Unprintable>"
    errors = _records(caplog, "ERROR")
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    message = errors[0].getMessage()
    assert "bot=<unrenderable _Unprintable>" in message
    assert "account=acc-B" in message


# ── 설정 변경·재로드 줄 ──


def _changed(category: str, key: str, value: Any) -> ConfigChangedEvent:
    raw = value if isinstance(value, str) else json.dumps(value)
    return ConfigChangedEvent(category=category, key=key, new_value=raw)


def _messages(caplog: pytest.LogCaptureFixture, prefix: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == _LOGGER and r.getMessage().startswith(prefix)
    ]


async def test_strategy_rule_change_logs_carry_each_engine_account(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """전략 규칙 변경의 두 줄은 그 키의 계좌 엔진만 자기 계좌를 실어 남긴다."""
    bus = EventBus()
    registry = _registry("acc-A", "acc-B")
    engines = [_engine(bus, a, registry) for a in ("acc-A", "acc-B")]
    for engine in engines:
        engine.start()

    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    await bus.publish(
        _changed(
            "strategy_rule",
            "accounts.acc-A.strategy_rules",
            {"s1": [{"type": "trading_hours"}]},
        )
    )

    for prefix in ("룰 설정 변경 감지", "전략 룰 재로드 완료"):
        messages = _messages(caplog, prefix)
        assert len(messages) == 1
        assert messages[0].endswith("(account=acc-A)")


@pytest.mark.parametrize(
    ("value", "prefix", "level"),
    [
        pytest.param("not json", "룰 설정 파싱 실패", "WARNING", id="parse"),
        pytest.param({"type": "x"}, "룰 설정이 list가 아님", "WARNING", id="not_list"),
        pytest.param(
            [{"type": "trading_hours"}], "계좌 룰 재로드 완료", "INFO", id="reloaded"
        ),
    ],
)
async def test_account_rule_change_logs_carry_the_account(
    caplog: pytest.LogCaptureFixture, value: Any, prefix: str, level: str
) -> None:
    """계좌 규칙 변경의 감지·건너뜀·재로드 줄이 그 계좌를 싣는다."""
    bus = EventBus()
    engine = _engine(bus, "acc-B", _registry("acc-B"))
    engine.start()

    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    await bus.publish(_changed("rule", account_rules_config_key("acc-B"), value))

    for expected, expected_level in (("룰 설정 변경 감지", "INFO"), (prefix, level)):
        matched = [
            r
            for r in caplog.records
            if r.name == _LOGGER and r.getMessage().startswith(expected)
        ]
        assert len(matched) == 1
        assert matched[0].levelname == expected_level
        assert matched[0].getMessage().endswith("(account=acc-B)")


def test_remove_strategy_rules_log_carries_the_account(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """전략별 룰 제거 줄이 그 계좌를 싣는다."""
    engine = _engine(EventBus(), "acc-B", _registry("acc-B"))
    engine.load_strategy_rules_from_config("s1", [{"type": "trading_hours"}])

    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    engine.remove_strategy_rules("s1")

    messages = _messages(caplog, "전략별 룰 제거")
    assert len(messages) == 1
    assert messages[0].endswith("(account=acc-B)")
