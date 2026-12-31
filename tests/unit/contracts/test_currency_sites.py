"""금액의 단위를 정하는 자리를 닫힌 목록으로 잠근다 (#3920).

스펙: ``docs/specs/core/core.md`` 의 「금액의 표시」. 배선을 빠뜨린 자리는 달러의 금액을
원화의 글로 내고 국내에서는 드러나지 않는다. 그래서 ``src/ante`` 의 AST에서 통화를 읽는
자리, 규칙을 부르는 자리, 규칙 밖에서 숫자를 꾸미는 자리를 세어 견준다. 목록에 없는
자리도 쓰이지 않는 행도 실패다. 통화의 정의를 부르는 자리는
``test_trade_market_sites`` 의 목록이다.

보지 않는 것: 이름을 이어 붙여 읽는 통화, 실행 중에 만드는 형식 문자열, 소수 자리가
있고 쉼표가 없는 숫자(``rule/`` 의 것만 센다).
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator

import pytest

from tests.unit.contracts.test_trade_market_sites import _called, _nodes, _sources

type Site = tuple[str, str, str]

RULE = "core/money.py"
ACCOUNTS, PRESETS = "account/service.py", "account/presets.py"
ACCOUNT_CLI, RULE_CLI = "cli/commands/account.py", "cli/commands/rule.py"
STRATEGY_CLI, TREASURY_CLI = "cli/commands/strategy.py", "cli/commands/treasury.py"
BOTS, MAIN, ENGINE = "bot/manager.py", "main.py", "rule/engine.py"
RECORDER, APPLIER = "trade/recorder.py", "trade/fill_applier.py"
MANAGER, TREASURY = "treasury/manager.py", "treasury/treasury.py"
IPC, APPROVAL = "ipc/registry.py", "approval/handlers.py"
BROKER_CLI = "cli/commands/broker.py"
ENDS = "broker/unanswered_orders.py"
TELEGRAM = "notification/telegram_receiver.py"
AUTO = "approval/auto_approve.py"

DEFINED = "account_market(account).currency"
ROW = "market_or_default(self._market, {}).currency"

READS: dict[str, Counter[Site]] = {
    "정의": Counter(
        {
            (PRESETS, "account_market", "account.currency"): 1,
            (PRESETS, "market_of", "preset.currency"): 1,
            (ACCOUNTS, "market", "place.currency"): 1,
        }
    ),
    "정의에 묻는다": Counter(
        {
            (MAIN, "_start_daily_report", DEFINED): 1,
            (MANAGER, "create_treasury", DEFINED): 1,
            (TREASURY_CLI, "_create_treasury", DEFINED): 1,
            (BOTS, "_register_supervised", DEFINED): 1,
            (ENGINE, "_on_order_request", DEFINED): 1,
            (ENGINE, "_on_order_modify", DEFINED): 1,
            (STRATEGY_CLI, "_perf", DEFINED): 1,
        }
    ),
    "정의에 넣을 재료": Counter(
        {
            (RULE_CLI, "_create_rule_engine", "row['currency']"): 1,
            (STRATEGY_CLI, "_perf", "account_row['currency']"): 1,
        }
    ),
    "저장된 값 그 자체": Counter(
        {
            (ACCOUNTS, "_paired_values", "account.currency"): 1,
            (ACCOUNTS, "_persist_account", "account.currency"): 1,
            (ACCOUNTS, "update", "account.currency"): 1,
            (ACCOUNTS, "_row_to_account", "row['currency']"): 1,
            (ACCOUNTS, "create_default_test_account", "preset.currency"): 1,
            (ACCOUNT_CLI, "account_create", "preset.currency"): 1,
            (ACCOUNT_CLI, "account_create", "created.currency"): 2,
            (ACCOUNT_CLI, "_account_to_row", "acct.currency"): 1,
            (ACCOUNT_CLI, "_account_to_detail", "acct.currency"): 1,
        }
    ),
    "거래 행": Counter(
        {
            (RECORDER, "_on_rejected", ROW.format("event.account_id")): 1,
            (RECORDER, "_on_failed", ROW.format("event.account_id")): 1,
            (RECORDER, "_on_cancelled", ROW.format("event.account_id")): 1,
            (RECORDER, "_on_modified", ROW.format("event.account_id")): 1,
            (RECORDER, "_on_filled", ROW.format("event.account_id, warn=False")): 1,
            (APPLIER, "_apply_locked", ROW.format("account_id")): 1,
            (APPLIER, "apply_direct_fill", ROW.format("validated")): 1,
            ("trade/market.py", "market_or_default", "UNKNOWN_MARKET.currency"): 1,
            (RECORDER, "save_adjustment", "market.currency"): 1,
            (RECORDER, "_save", "record.currency"): 1,
            (APPLIER, "_save_trade", "trade.currency"): 1,
            (APPLIER, "_record_direct", "trade.currency"): 1,
            (RECORDER, "_row_to_record", "row.get('currency', 'KRW')"): 1,
            ("trade/performance.py", "_row_to_record", "row.get('currency', 'KRW')"): 1,
            ("cli/commands/trade.py", "_run_list", "t.currency"): 1,
        }
    ),
    # 자금이 정의에서 받은 값을 읽는 자리는 아래의 둘로 가른다
    "표시": Counter(
        {
            ("bot/bot.py", "get_info", "self.currency"): 1,
            (MANAGER, "get_total_summary", "treasury.currency"): 1,
            (APPROVAL, "_validate_budget_change", "treasury.currency"): 2,
            (IPC, "_handle_treasury_allocate", "treasury.currency"): 1,
            (IPC, "_handle_treasury_deallocate", "treasury.currency"): 1,
            (IPC, "_handle_treasury_set_balance", "treasury.currency"): 2,
            (
                TELEGRAM,
                "_render_account_balance",
                "summary.get('currency', 'KRW')",
            ): 1,
            (ENDS, "_notice", "t.currency"): 1,
            (TREASURY_CLI, "_run_set_balance", "t.currency"): 1,
            (TREASURY_CLI, "_run_snapshot", "t.currency"): 1,
            (TREASURY_CLI, "_collect_values", "treasury_obj.currency"): 2,
            (TREASURY_CLI, "_collect_values", "v['currency']"): 1,
            (TREASURY_CLI, "_collect_history", "treasury_obj.currency"): 2,
            (TREASURY_CLI, "_mixed_value_lines", "row['currency']"): 1,
            (TREASURY_CLI, "portfolio_value", "result['currency']"): 1,
            (TREASURY_CLI, "shown", "result['currency']"): 1,
            (TREASURY_CLI, "allocate", "result.get('currency', 'KRW')"): 1,
            (TREASURY_CLI, "deallocate", "result.get('currency', 'KRW')"): 1,
            (TREASURY_CLI, "set_balance", "result.pop('currency', 'KRW')"): 1,
            (STRATEGY_CLI, "strategy_performance", "result.pop('currency')"): 1,
            (BROKER_CLI, "balance", "result.get('currency', 'KRW')"): 1,
            ("cli/formatter.py", "currency_table_lines", "row['currency']"): 1,
        }
    ),
    # 셈이 아니다. 전결의 한도는 원화의 금액이라 통화가 정확히 KRW인 계좌만 견준다
    "같음의 판정": Counter(
        {
            (MAIN, "_resolve_auto_approve_allocation", "treasury.currency"): 1,
            (AUTO, "_should_auto_approve_budget_change", "found.currency"): 1,
        }
    ),
    "해외 어댑터가 응답에서 확인한 통화": Counter(
        {("broker/kis_overseas.py", "get_account_balance", "cash.currency"): 1}
    ),
    "읽는 코드가 없는 어댑터의 속성": Counter(
        {("broker/base.py", "__init__", "config.get('currency', 'KRW')"): 1}
    ),
}
"통화를 읽는 자리의 까닭과 (파일, 함수, 식)."

CALLS: Counter[Site] = Counter(
    {
        (RECORDER, "_on_filled", "money currency"): 3,
        ("trade/daily_report.py", "run_once", "money self._currency"): 1,
        (TELEGRAM, "_render_account_balance", "money currency"): 7,
        (APPROVAL, "_validate_budget_change", "money treasury.currency"): 2,
        (TREASURY, "_approve", "plain_money self._currency"): 4,
        (TREASURY, "_apply_budget_diff", "plain_money self._currency"): 4,
        (TREASURY, "_apply_budget_diff", "money self._currency"): 1,
        (TREASURY, "_persist_fill_settlement", "plain_money self._currency"): 1,
        (TREASURY, "reclaim_bot_reservations", "money self._currency"): 1,
        (TREASURY, "_release_expired_reservations", "money self._currency"): 1,
        ("treasury/exceptions.py", "__init__", "plain_money currency"): 4,
        (IPC, "_handle_treasury_set_balance", "plain_money treasury.currency"): 1,
        (TREASURY_CLI, "shown", "plain_money result['currency']"): 1,
        (TREASURY_CLI, "shown", "plain_money currency"): 1,
        (TREASURY_CLI, "_mixed_value_lines", "money row['currency']"): 1,
        (TREASURY_CLI, "_snapshot_lines", "money currency"): 6,
        (TREASURY_CLI, "_snapshot_list_lines", "plain_money currency"): 2,
        (TREASURY_CLI, "allocate", "money result.get('currency', 'KRW')"): 1,
        (TREASURY_CLI, "deallocate", "money result.get('currency', 'KRW')"): 1,
        (TREASURY_CLI, "set_balance", "plain_money result.pop('currency', 'KRW')"): 1,
        (STRATEGY_CLI, "shown", "plain_money currency"): 1,
        (ENDS, "_notice", "money t.currency"): 1,
        (BROKER_CLI, "balance", "plain_money result.get('currency', 'KRW')"): 1,
    }
)
"규칙을 부르는 (파일, 함수, 함수의 이름과 통화의 식)."

SHOWN: dict[tuple[str, str], tuple[str, ...]] = {
    (RECORDER, "_on_filled"): ("fill buy", "fill sell", "fill loss"),
    ("trade/daily_report.py", "run_once"): ("report gain", "report loss"),
    (TELEGRAM, "_render_account_balance"): ("telegram",),
    (APPROVAL, "_validate_budget_change"): ("approval",),
    (TREASURY, "_approve"): ("refused limit", "refused market"),
    (TREASURY, "_apply_budget_diff"): ("budget up", "budget down", "budget late"),
    (TREASURY, "_persist_fill_settlement"): ("description",),
    (TREASURY, "reclaim_bot_reservations"): ("log stopped",),
    (TREASURY, "_release_expired_reservations"): ("log expired",),
    ("treasury/exceptions.py", "__init__"): ("allocate error", "deallocate error"),
    (IPC, "_handle_treasury_set_balance"): ("audit",),
    (TREASURY_CLI, "shown"): ("status", "value"),
    (TREASURY_CLI, "_mixed_value_lines"): ("mixed value",),
    (TREASURY_CLI, "_snapshot_lines"): ("snapshot",),
    (TREASURY_CLI, "_snapshot_list_lines"): ("snapshots",),
    (TREASURY_CLI, "allocate"): ("allocate", "allocate refused"),
    (TREASURY_CLI, "deallocate"): ("deallocate", "deallocate refused"),
    (TREASURY_CLI, "set_balance"): ("set balance", "set balance off"),
    (STRATEGY_CLI, "shown"): ("performance",),
    (BROKER_CLI, "balance"): (),
    (ENDS, "_notice"): (),
}
"""자리마다 ``test_money_displays`` 가 달러로 보는 글의 이름.

``broker balance`` 의 글은 응답의 통화를 따른다. ``cli/test_broker_balance_money`` 가
본다. 접수 여부를 모르는 주문의 알림은 ``test_unanswered_reminders`` 가 본다."""

FORMATS: dict[str, Counter[tuple[str, str]]] = {
    "로그에만 남는 금액": Counter(
        {
            ("bot/executor.py", "_refund"): 1,
            (TREASURY, "_do_sync"): 2,
            (TREASURY, "_do_sync_virtual"): 2,
            (TREASURY, "_release_budget"): 1,
            (TREASURY, "_settle_buy_fill"): 2,
            (TREASURY, "_settle_buy_full_fill"): 3,
            (TREASURY, "_warn_unattributed_reserved"): 1,
            (TREASURY, "sync_balance"): 1,
            (TREASURY, "take_snapshot"): 1,
            (TREASURY, "update_budget"): 3,
            ("broker/mock.py", "place_order"): 1,
            ("broker/test.py", "connect"): 1,
        }
    ),
    "가상 전용 어댑터의 로그와 자금 부족의 글": Counter(
        {("broker/test.py", "place_order"): 7}
    ),
    "백테스트": Counter(
        {
            ("cli/commands/backtest.py", "_format_metrics"): 2,
            ("cli/commands/backtest.py", "_run_text_lines"): 1,
        }
    ),
    "스톱지정가의 감시": Counter({("broker/stop_limit_watch.py", "_won"): 1}),
    "금액이 아닌 수량": Counter(
        {
            ("broker/stop_limit_watch.py", "notification"): 4,
            ("broker/kis.py", "place_order"): 1,
            ("gateway/gateway.py", "_log_submitted"): 1,
            ("trade/reconciler.py", "_publish_self_submitted"): 2,
            ("trade/reconciler.py", "detect_account_level"): 2,
            ("trade/reconciler.py", "reconcile"): 2,
            (RECORDER, "_on_filled"): 2,
        }
    ),
    "초와 용량": Counter(
        {
            ("broker/circuit_breaker.py", "check"): 1,
            ("broker/fill_scheduler.py", "_loop"): 1,
            ("broker/fill_scheduler.py", "start"): 1,
            ("broker/kis.py", "to_api_error"): 1,
            ("cli/commands/update.py", "check_disk_space"): 2,
            ("feed/pipeline/backfill_runner.py", "_wait_out_trading_pause"): 2,
            (MAIN, "_get_broker_with_auth_retry"): 1,
            ("trade/daily_report.py", "_loop"): 1,
            ("trade/fill_outbox.py", "_loop"): 1,
        }
    ),
}
"규칙 밖에서 숫자를 꾸미는 자리의 까닭과 (파일, 함수)."

RAW: dict[str, Counter[tuple[str, str]]] = {
    "이미 규칙을 지난 글": Counter(
        {("_approve", "available"): 2, ("_apply_budget_diff", "amount"): 1}
    ),
    "받은 값을 그대로 적는 진단": Counter(
        {
            ("_approve", "total_reserve"): 1,
            ("_approve", "total_reserve_market_buy"): 1,
            ("_approve", "quote"): 2,
            ("_approve", "_safe_repr(quote)"): 1,
            ("_approve", "event.price"): 1,
            ("set_account_balance", "balance"): 1,
            ("update_budget", "target_amount"): 1,
        }
    ),
}
"자금의 파일에서 꾸미지 않고 글에 넣은 금액. ``reserve_amount_invalid`` 가 여기 든다."

RULE_REASONS = Counter(
    {
        ("rule/global_rules.py", "evaluate"): 6,
        ("rule/strategy_rules.py", "evaluate"): 4,
    }
)
"룰의 거부의 사유의 숫자. 단위가 없고 소수 자리가 있다."

_SHAPE = r"[<>^=+\- ]*\d*(?:,(?:d|\.\d+[fg])?|\.0f)"
_SPEC = re.compile(_SHAPE)
_IN_TEXT = re.compile(rf"\{{\w*:{_SHAPE}\}}|%\d*\.0f|%s원|\{{\w*\}}원")
_AMOUNT = re.compile(r"amount|diff|price|quote|reserve|balance|available|alloc|cost")


def reads(sources: dict[str, str]) -> Counter[Site]:
    """통화를 읽는 식. 속성, 첨자, ``get``·``pop``, ``getattr`` 의 네 꼴이다."""

    def found(node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute):
            return node.attr == "currency" and isinstance(node.ctx, ast.Load)
        if isinstance(node, ast.Subscript):
            return _is_name(node.slice) and isinstance(node.ctx, ast.Load)
        if _called(node) in ("get", "pop"):
            return _is_name(_arg(node, 0))
        return _called(node) == "getattr" and _is_name(_arg(node, 1))

    return Counter(
        (path, scope, ast.unparse(node))
        for path, source in sources.items()
        if "currency" in source
        for scope, node in _nodes(source)
        if found(node)
    )


def arithmetic(sources: dict[str, str]) -> list[Site]:
    """통화를 피연산자의 안에 둔 셈. 글을 만드는 규칙의 호출의 안만 뺀다."""

    def touches(node: ast.AST) -> bool:
        if _called(node) in ("money", "plain_money"):
            return False
        return (
            (isinstance(node, ast.Name) and node.id == "currency")
            or (isinstance(node, ast.Attribute) and node.attr.strip("_") == "currency")
            or (isinstance(node, ast.Constant) and node.value == "currency")
            or any(touches(child) for child in ast.iter_child_nodes(node))
        )

    return [
        (path, scope, ast.unparse(node))
        for path, source in sources.items()
        if "currency" in source
        for scope, node in _nodes(source)
        if isinstance(node, ast.BinOp | ast.AugAssign | ast.UnaryOp) and touches(node)
    ]


def judgements(sources: dict[str, str]) -> list[Site]:
    """전결의 파일에서 통화를 견주는 식."""
    return [
        (AUTO, scope, ast.unparse(node))
        for scope, node in _nodes(sources[AUTO])
        if isinstance(node, ast.Compare) and "currency" in ast.unparse(node)
    ]


def _arg(node: ast.AST, at: int) -> ast.AST | None:
    assert isinstance(node, ast.Call)
    return node.args[at] if len(node.args) > at else None


def _is_name(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value == "currency"


def calls(sources: dict[str, str]) -> Counter[Site]:
    """규칙을 부르는 자리의 (파일, 함수, 함수의 이름과 통화의 식)."""
    return Counter(
        (
            path,
            scope,
            f"{_called(node)} {ast.unparse(node.args[1])}",
        )
        for path, source in sources.items()
        if "money" in source and path != RULE
        for scope, node in _nodes(source)
        if isinstance(node, ast.Call) and _called(node) in ("money", "plain_money")
    )


def formats(sources: dict[str, str]) -> Counter[tuple[str, str]]:
    """규칙의 파일 밖에서 쉼표나 정수로 꾸민 숫자와 「원」이 바로 붙은 값."""

    def shaped(source: str) -> Iterator[str]:
        inside: set[int] = set()
        for scope, node in _nodes(source):
            if isinstance(node, ast.JoinedStr):
                inside |= {id(part) for part in ast.walk(node)}
                yield from (scope for _ in _shaped_parts(node))
        for scope, node in _nodes(source):
            text = getattr(node, "value", None)
            if (
                isinstance(node, ast.Constant)
                and isinstance(text, str)
                and id(node) not in inside
            ):
                yield from (scope for _ in _IN_TEXT.findall(text))
                if len(text) > 1 and _SPEC.fullmatch(text):
                    yield scope

    return Counter(
        (path, scope)
        for path, source in sources.items()
        if path != RULE
        for scope in shaped(source)
    )


def _shaped_parts(node: ast.JoinedStr) -> Iterator[ast.FormattedValue]:
    for at, part in enumerate(node.values):
        if not isinstance(part, ast.FormattedValue):
            continue
        after = node.values[at + 1] if at + 1 < len(node.values) else None
        won = isinstance(after, ast.Constant) and str(after.value).startswith("원")
        if won or _SPEC.fullmatch(_spec(part)):
            yield part


def _spec(part: ast.FormattedValue) -> str:
    spec = part.format_spec
    values = spec.values if isinstance(spec, ast.JoinedStr) else []
    return "".join(str(v.value) for v in values if isinstance(v, ast.Constant))


def raw_amounts(source: str) -> Counter[tuple[str, str]]:
    """자금의 파일에서 꾸미지 않고 글에 넣은 금액의 (함수, 식)."""
    return Counter(
        (scope, ast.unparse(node.value))
        for scope, node in _nodes(source)
        if isinstance(node, ast.FormattedValue)
        and node.format_spec is None
        and _called(node.value) not in ("money", "plain_money")
        and _AMOUNT.search(ast.unparse(node.value))
    )


def rule_decimals(sources: dict[str, str]) -> Counter[tuple[str, str]]:
    """룰의 글에서 소수 자리를 정한 숫자."""
    return Counter(
        (path, scope)
        for path, source in sources.items()
        if path.startswith("rule/")
        for scope, node in _nodes(source)
        if isinstance(node, ast.FormattedValue) and _spec(node)
    )


def _all(table: dict[str, Counter]) -> Counter:
    keys = [key for rows in table.values() for key in rows]
    assert len(keys) == len(set(keys)), "한 자리에 까닭이 둘이다"
    return sum(table.values(), Counter())


def _added(path: str, code: str) -> dict[str, str]:
    """그 파일에 함수 하나를 더한 소스."""
    sources = _sources()
    return {**sources, path: f"{sources.get(path, '')}\n\n{code}\n"}


# ── 지금의 소스 ──


def test_every_read_of_a_currency_is_listed() -> None:
    assert reads(_sources()) == _all(READS)


def test_no_currency_takes_part_in_arithmetic() -> None:
    """통화는 글의 단위를 정하거나 같은지를 볼 뿐이고 금액의 셈에 들지 않는다."""
    assert arithmetic(_sources()) == []
    assert judgements(_sources()) == [
        (AUTO, "_should_auto_approve_budget_change", "found.currency == 'KRW'")
    ]


def test_every_call_of_the_rule_is_listed_and_shown() -> None:
    assert calls(_sources()) == CALLS
    assert {(path, scope) for path, scope, _ in CALLS} == set(SHOWN)


def test_no_amount_is_shaped_outside_the_rule() -> None:
    assert formats(_sources()) == _all(FORMATS)


def test_the_raw_amounts_of_the_treasury_are_listed() -> None:
    assert raw_amounts(_sources()[TREASURY]) == _all(RAW)


def test_no_rule_reads_the_currency_of_the_context() -> None:
    found = [site for site in reads(_sources()) if site[0].startswith("rule/")]
    assert sorted(found) == [
        (ENGINE, "_on_order_modify", DEFINED),
        (ENGINE, "_on_order_request", DEFINED),
    ]
    assert rule_decimals(_sources()) == RULE_REASONS


# ── 대조군 ──


@pytest.mark.parametrize(("path", "scope"), [k[:2] for k in READS["정의에 묻는다"]])
def test_control_a_source_that_reads_the_stored_value(path: str, scope: str) -> None:
    source = _sources()[path]
    parts = source.split(DEFINED)
    assert len(parts) > 1
    for at in range(1, len(parts)):
        changed = (
            DEFINED.join(parts[:at]) + "account.currency" + DEFINED.join(parts[at:])
        )
        extra = reads({**_sources(), path: changed}) - _all(READS)
        [site] = extra
        assert (site[0], site[2]) == (path, "account.currency")


@pytest.mark.parametrize(
    "read",
    [
        "account.currency",
        "row['currency']",
        "row.get('currency')",
        "row.get('currency', 'KRW')",
        "row.pop('currency')",
        "getattr(account, 'currency', 'KRW')",
    ],
)
def test_control_every_shape_of_a_read_is_seen(read: str) -> None:
    changed = _added("trade/new.py", f"def _p(account, row):\n    return {read}")
    assert reads(changed) - _all(READS) == {("trade/new.py", "_p", read): 1}


@pytest.mark.parametrize(
    "line",
    [
        'f"{value:,.0f}원"',
        'f"{value:>15,.0f}"',
        'f"{value:.0f}"',
        'f"{value:,.2f}"',
        'f"{value:,}"',
        'f"{value}원"',
        '"{value:,.0f}".format(value=value)',
        'format(value, ",.0f")',
        'logger.info("예약 해제: %s원", value)',
        'logger.info("예약 해제: %.0f", value)',
    ],
)
def test_control_every_shape_of_an_amount_is_seen(line: str) -> None:
    changed = _added("trade/new.py", f"def _p(value):\n    return {line}")
    assert formats(changed) - _all(FORMATS) == {("trade/new.py", "_p"): 1}


def test_control_a_rule_that_reads_the_currency_is_caught() -> None:
    changed = _added(
        "rule/global_rules.py", "def _p(context):\n    return context.currency"
    )
    assert reads(changed) - _all(READS) == {
        ("rule/global_rules.py", "_p", "context.currency"): 1
    }


def test_control_a_literal_currency_is_caught() -> None:
    changed = _added(RECORDER, "def _p(value):\n    return money(value, 'KRW')")
    assert calls(changed) - CALLS == {(RECORDER, "_p", "money 'KRW'"): 1}


def test_control_a_raw_amount_is_caught() -> None:
    code = "def _p(amount):\n    return f'{amount}'"
    source = _added(TREASURY, code)[TREASURY]
    assert raw_amounts(source) - _all(RAW) == {("_p", "amount"): 1}


@pytest.mark.parametrize(
    "line",
    [
        "amount * (1300 if self._treasury.currency == 'USD' else 1)",
        "amount * RATES[currency]",
        "amount + rate(summary.get('currency'))",
    ],
)
def test_control_a_currency_in_arithmetic_is_caught(line: str) -> None:
    changed = _added(TREASURY, f"def _p(self, amount, currency):\n    return {line}")
    assert [site[:2] for site in arithmetic(changed)] == [(TREASURY, "_p")]
