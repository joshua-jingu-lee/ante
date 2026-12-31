"""ante treasury — 자금 현황 조회/관리 커맨드."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, date, timedelta
from typing import TYPE_CHECKING, Any

import click

from ante.account.presets import account_market
from ante.account.scoping import require_account_id
from ante.account.timezone import StoredDayZones, day_zone
from ante.cli._validators import (
    reject_invalid_account_id,
    reject_inverted_date_range,
    validate_iso_date,
    validate_nonnegative_finite_amount,
    validate_positive_finite_amount,
)
from ante.cli.db_context import open_cli_db
from ante.cli.formatter import (
    CommandResult,
    currency_table_lines,
    format_option,
    table_lines,
)
from ante.cli.main import get_formatter
from ante.cli.middleware import get_member_id as _get_member_id
from ante.cli.middleware import require_auth, require_scope
from ante.contracts.cli_errors import (
    CliOptionConflictError,
    SnapshotNotFoundError,
    TreasuryAllocateFailedError,
    TreasuryDeallocateFailedError,
)
from ante.core import clock
from ante.core.database import is_missing_table
from ante.core.money import money, plain_money
from ante.core.time import local_date

if TYPE_CHECKING:
    from ante.core.database import Database
    from ante.treasury.manager import TreasuryManager
    from ante.treasury.treasury import Treasury

logger = logging.getLogger(__name__)


async def _latest_today(db: Database, treasuries: list[Treasury]) -> date:
    """드는 계좌들의 오늘 가운데 가장 늦은 날. 계좌가 없으면 한국 시각의 오늘이다."""
    zones = await StoredDayZones.read(db)
    now = clock.now(UTC)
    return max(
        (local_date(now, zones.of(t.account_id)) for t in treasuries),
        default=local_date(now, day_zone(None)),
    )


@click.group()
def treasury() -> None:
    """자금 현황 조회·관리."""


def _run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


@asynccontextmanager
async def _create_treasury(
    account_id: str | None = None,
    *,
    ctx: click.Context | None = None,
) -> AsyncIterator[tuple[Treasury, Database]]:
    """CLI 에서 ``Treasury`` async context manager."""
    from ante.account.service import AccountService
    from ante.eventbus.bus import EventBus
    from ante.treasury.treasury import Treasury

    validated_account_id = require_account_id(account_id, context="cli.treasury")

    resolved_ctx = ctx if ctx is not None else click.get_current_context(silent=True)
    if resolved_ctx is None:
        raise ValueError(
            "_create_treasury requires a Click context "
            "(explicit ctx or active click.get_current_context)"
        )

    async with open_cli_db(resolved_ctx) as db:
        eventbus = EventBus()
        account_service = AccountService(db=db, eventbus=eventbus)
        await account_service.initialize()
        account = await account_service.get(validated_account_id)
        t = Treasury(
            db,
            eventbus,
            account_id=account.account_id,
            currency=account_market(account).currency,
            buy_commission_rate=float(account.buy_commission_rate),
            sell_commission_rate=float(account.sell_commission_rate),
            trading_mode=account.trading_mode,
        )
        await t.initialize()
        yield t, db


@asynccontextmanager
async def _create_treasury_manager(
    ctx: click.Context | None = None,
) -> AsyncIterator[tuple[TreasuryManager, Database]]:
    """CLI 에서 ``TreasuryManager`` async context manager."""
    from ante.account.service import AccountService
    from ante.eventbus.bus import EventBus
    from ante.treasury.manager import TreasuryManager

    resolved_ctx = ctx if ctx is not None else click.get_current_context(silent=True)
    if resolved_ctx is None:
        raise ValueError(
            "_create_treasury_manager requires a Click context "
            "(explicit ctx or active click.get_current_context)"
        )

    async with open_cli_db(resolved_ctx) as db:
        eventbus = EventBus()
        account_service = AccountService(db=db, eventbus=eventbus)
        await account_service.initialize()
        manager = TreasuryManager(db=db, eventbus=eventbus)
        await manager.initialize_all(await account_service.list())
        yield manager, db


@treasury.command()
@click.option("--account", "account_id", required=True, help="계좌 ID")
@format_option
@click.pass_context
@require_auth
@require_scope("treasury:read")
def status(ctx: click.Context, account_id: str) -> CommandResult:
    """자금 현황 요약."""
    fmt = get_formatter(ctx)

    reject_invalid_account_id(account_id, fmt, context="cli.treasury")

    async def _run_status() -> dict[str, Any]:
        async with _create_treasury(account_id, ctx=ctx) as (t, _):
            return t.get_summary()

    result = _run(_run_status())

    def shown(name: str) -> str:
        return plain_money(result[name], result["currency"])

    return CommandResult(
        data=result,
        text=(
            f"  계좌 잔고      : {shown('account_balance'):>15}",
            f"  매수 가능      : {shown('purchasable_amount'):>15}",
            f"  총 평가액      : {shown('total_evaluation'):>15}",
            f"  총 손익        : {shown('total_profit_loss'):>15}",
            f"  총 할당        : {shown('total_allocated'):>15}",
            f"  총 예약        : {shown('total_reserved'):>15}",
            f"  미할당         : {shown('unallocated'):>15}",
            f"  봇 수          : {result['bot_count']:>15d}",
        ),
    )


@treasury.command("transactions")
@click.option("--account", "account_id", default=None, help="계좌 ID 필터")
@click.option(
    "--type",
    "tx_type",
    type=click.Choice(
        ["allocate", "deallocate", "release", "fill", "bot_stopped_release"]
    ),
    default=None,
    help="거래 유형 필터",
)
@click.option("--bot", "bot_id", default=None, help="봇 ID 필터")
@click.option("--from", "from_date", default=None, callback=validate_iso_date)
@click.option("--to", "to_date", default=None, callback=validate_iso_date)
@click.option("--limit", default=20, type=click.IntRange(1, 100), help="조회 수")
@click.option("--offset", default=0, type=click.IntRange(min=0), help="시작 offset")
@format_option
@click.pass_context
@require_auth
@require_scope("treasury:read")
def transactions(
    ctx: click.Context,
    account_id: str | None,
    tx_type: str | None,
    bot_id: str | None,
    from_date: str | None,
    to_date: str | None,
    limit: int,
    offset: int,
) -> CommandResult:
    """자금 변동 이력 조회."""
    fmt = get_formatter(ctx)
    if account_id is not None:
        account_id = reject_invalid_account_id(
            account_id, fmt, context="cli.treasury.transactions"
        )
    reject_inverted_date_range(from_date, to_date, fmt)

    async def _run_transactions() -> dict[str, Any]:
        async with open_cli_db(ctx) as db:
            where: list[str] = []
            params: list[str | int] = []
            if account_id:
                where.append("account_id = ?")
                params.append(account_id)
            if tx_type:
                where.append("transaction_type = ?")
                params.append(tx_type)
            if bot_id:
                where.append("bot_id = ?")
                params.append(bot_id)
            if from_date:
                where.append("created_at >= ?")
                params.append(f"{from_date} 00:00:00")
            if to_date:
                where.append("created_at <= ?")
                params.append(f"{to_date} 23:59:59")
            where_sql = (" WHERE " + " AND ".join(where)) if where else ""
            try:
                count_row = await db.fetch_one(
                    f"SELECT COUNT(*) as cnt FROM treasury_transactions{where_sql}",
                    tuple(params),
                )
                rows = await db.fetch_all(
                    f"SELECT * FROM treasury_transactions{where_sql}"
                    " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                    (*params, limit, offset),
                )
            except Exception as e:
                if is_missing_table(e):
                    return {"items": [], "total": 0}
                raise
            items = [
                {
                    "id": r["id"],
                    "account_id": r["account_id"],
                    "type": r["transaction_type"],
                    "bot_id": r["bot_id"],
                    "amount": r["amount"],
                    "description": r["description"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
            return {"items": items, "total": int(count_row["cnt"]) if count_row else 0}

    result = _run(_run_transactions())
    columns = ["created_at", "account_id", "type", "bot_id", "amount"]
    return CommandResult(data=result, text=tuple(table_lines(result["items"], columns)))


def _reservation_lines(budgets: list[dict[str, Any]]) -> list[str]:
    """추적 기록이 없는 예약의 표. 없으면 줄을 내지 않는다."""
    held = [
        {"account_id": item["account_id"], "bot_id": item["bot_id"], **line}
        for item in budgets
        for line in item.get("untracked_reservations", [])
    ]
    if not held:
        return []
    return ["", "추적 기록 없는 예약", *table_lines(held, [*held[0]])]


@treasury.command("budgets")
@click.option("--account", "account_id", default=None, help="계좌 ID 필터")
@format_option
@click.pass_context
@require_auth
@require_scope("treasury:read")
def budgets(ctx: click.Context, account_id: str | None) -> CommandResult:
    """봇별 예산 목록 조회."""
    fmt = get_formatter(ctx)
    if account_id is not None:
        account_id = reject_invalid_account_id(
            account_id, fmt, context="cli.treasury.budgets"
        )

    async def _run_budgets() -> dict[str, Any]:
        from ante.trade.order_submissions import untracked_reservations

        async def _collect_items(
            treasuries: list[Treasury], db: Database
        ) -> dict[str, Any]:
            items = []
            for treasury_obj in treasuries:
                held = await untracked_reservations(db, treasury_obj.account_id)
                for bot_id, lines in held.items():
                    mine = treasury_obj.get_reservations(bot_id)
                    held[bot_id] = [li for li in lines if li["order_id"] in mine]
                for budget in treasury_obj.list_budgets():
                    data = asdict(budget)
                    if hasattr(budget.last_updated, "isoformat"):
                        data["last_updated"] = budget.last_updated.isoformat()
                    if held.get(budget.bot_id):
                        data["untracked_reservations"] = held[budget.bot_id]
                    items.append(data)
            return {"budgets": items}

        if account_id is not None:
            async with _create_treasury(account_id, ctx=ctx) as (t, db):
                return await _collect_items([t], db)
        async with _create_treasury_manager(ctx=ctx) as (manager, db):
            return await _collect_items(manager.list_all(), db)

    result = _run(_run_budgets())

    columns = ["account_id", "bot_id", "allocated", "available", "reserved"]
    text = table_lines(result["budgets"], columns)
    text += _reservation_lines(result["budgets"])
    return CommandResult(data=result, text=tuple(text))


@treasury.command("set-balance")
@click.argument("amount", type=float, callback=validate_nonnegative_finite_amount)
@click.option("--account", "account_id", required=True, help="계좌 ID")
@format_option
@click.pass_context
@require_auth
@require_scope("treasury:admin")
def set_balance(ctx: click.Context, amount: float, account_id: str) -> CommandResult:
    """계좌 총 잔고 수동 설정."""
    fmt = get_formatter(ctx)
    actor = _get_member_id(ctx)
    account_id = reject_invalid_account_id(
        account_id, fmt, context="cli.treasury.set_balance"
    )

    async def _run_set_balance() -> dict[str, Any]:
        from ante.cli.cold_path import is_active_runtime
        from ante.cli.commands.ipc_helpers import ipc_send

        if is_active_runtime():
            return await ipc_send(
                "treasury.set_balance",
                {"account_id": account_id, "balance": amount},
                actor=actor,
            )
        async with _create_treasury(account_id, ctx=ctx) as (t, _):
            await t.set_account_balance(amount)
            return {
                "account_id": account_id,
                "total_balance": t.account_balance,
                "currency": t.currency,
                "updated_at": clock.now(UTC).isoformat(),
            }

    result = _run(_run_set_balance())
    shown = plain_money(amount, result.pop("currency", "KRW"))

    return CommandResult(
        data=result, text=(f"계좌 잔고 설정 완료: {account_id} {shown}",)
    )


@treasury.command()
@click.argument("bot_id")
@click.argument("amount", type=float, callback=validate_positive_finite_amount)
@click.option("--account", "account_id", required=True, help="계좌 ID")
@click.pass_context
@require_auth
@require_scope("treasury:admin")
def allocate(
    ctx: click.Context, bot_id: str, amount: float, account_id: str
) -> CommandResult:
    """봇에 예산 할당."""
    fmt = get_formatter(ctx)
    actor = _get_member_id(ctx)

    account_id = reject_invalid_account_id(
        account_id, fmt, context="cli.treasury.allocate"
    )

    async def _run_allocate() -> dict[str, Any]:
        from ante.cli.commands.ipc_helpers import ipc_send

        return await ipc_send(
            "treasury.allocate",
            {"account_id": account_id, "bot_id": bot_id, "amount": amount},
            actor=actor,
        )

    result = _run(_run_allocate())
    shown = money(amount, result.get("currency", "KRW"))

    if result.get("success"):
        return CommandResult(
            data={"bot_id": bot_id, "amount": amount, "account_id": account_id},
            message=f"예산 할당 완료: {bot_id} <- {shown}",
        )
    raise TreasuryAllocateFailedError(
        f"예산 할당 실패: 미할당 자금 부족 또는 금액 오류 (요청: {shown})"
    )


@treasury.command()
@click.argument("bot_id")
@click.argument("amount", type=float, callback=validate_positive_finite_amount)
@click.option("--account", "account_id", required=True, help="계좌 ID")
@click.pass_context
@require_auth
@require_scope("treasury:admin")
def deallocate(
    ctx: click.Context, bot_id: str, amount: float, account_id: str
) -> CommandResult:
    """봇 예산 회수."""
    fmt = get_formatter(ctx)
    actor = _get_member_id(ctx)

    account_id = reject_invalid_account_id(
        account_id, fmt, context="cli.treasury.deallocate"
    )

    async def _run_deallocate() -> dict[str, Any]:
        from ante.cli.commands.ipc_helpers import ipc_send

        return await ipc_send(
            "treasury.deallocate",
            {"account_id": account_id, "bot_id": bot_id, "amount": amount},
            actor=actor,
        )

    result = _run(_run_deallocate())
    shown = money(amount, result.get("currency", "KRW"))

    if result.get("success"):
        return CommandResult(
            data={"bot_id": bot_id, "amount": amount, "account_id": account_id},
            message=f"예산 회수 완료: {bot_id} -> {shown}",
        )
    raise TreasuryDeallocateFailedError(
        f"예산 회수 실패: 가용 예산 부족 (요청: {shown})"
    )


@treasury.command()
@click.option(
    "--date",
    "date_str",
    default=None,
    callback=validate_iso_date,
    help="특정 날짜 조회 (YYYY-MM-DD)",
)
@click.option(
    "--from",
    "from_date",
    default=None,
    callback=validate_iso_date,
    help="기간 조회 시작일 (YYYY-MM-DD)",
)
@click.option(
    "--to",
    "to_date",
    default=None,
    callback=validate_iso_date,
    help="기간 조회 종료일 (YYYY-MM-DD)",
)
@click.option("--account", "account_id", required=True, help="계좌 ID")
@format_option
@click.pass_context
@require_auth
@require_scope("treasury:read")
def snapshot(
    ctx: click.Context,
    date_str: str | None,
    from_date: str | None,
    to_date: str | None,
    account_id: str,
) -> CommandResult:
    """일별 자산 스냅샷 조회."""
    fmt = get_formatter(ctx)

    reject_invalid_account_id(account_id, fmt, context="cli.treasury")

    if date_str and (from_date or to_date):
        raise CliOptionConflictError(
            "--date와 --from/--to 옵션은 동시에 사용할 수 없습니다."
        )

    start = from_date or "2000-01-01"
    from_label = "시작일" if from_date else "기본 시작일"
    reject_inverted_date_range(start, to_date, fmt, from_label=from_label)

    currency = "KRW"

    async def _run_snapshot() -> dict[str, Any] | list[dict[str, Any]] | None:
        nonlocal currency
        async with _create_treasury(account_id, ctx=ctx) as (t, db):
            currency = t.currency
            if date_str:
                return await t.get_daily_snapshot(date_str)
            if not (from_date or to_date):
                return await t.get_latest_snapshot()
            end = to_date
            if end is None:
                end = (await _latest_today(db, [t])).isoformat()
                reject_inverted_date_range(start, end, fmt, to_label="기본 종료일")
            return await t.get_snapshots(start, end)

    result = _run(_run_snapshot())

    if result is None:
        if date_str:
            raise SnapshotNotFoundError(f"{date_str} 날짜의 스냅샷이 없습니다.")
        raise SnapshotNotFoundError("저장된 스냅샷이 없습니다.")

    if isinstance(result, list):
        return CommandResult(
            data=result, text=tuple(_snapshot_list_lines(result, currency))
        )
    return CommandResult(data=result, text=tuple(_snapshot_lines(result, currency)))


@treasury.group("portfolio")
def portfolio() -> None:
    """포트폴리오 가치와 추이 조회."""


@portfolio.command("value")
@click.option("--account", "account_id", default=None, help="계좌 ID")
@format_option
@click.pass_context
@require_auth
@require_scope("treasury:read")
def portfolio_value(ctx: click.Context, account_id: str | None) -> CommandResult:
    """총 자산 가치 조회."""
    fmt = get_formatter(ctx)
    if account_id is not None:
        account_id = reject_invalid_account_id(
            account_id, fmt, context="cli.treasury.portfolio.value"
        )

    async def _run_value() -> dict[str, Any]:
        async def _collect_values(treasuries: list[Treasury]) -> dict[str, Any]:
            values = []
            for treasury_obj in treasuries:
                snapshot = await treasury_obj.get_latest_snapshot()
                if snapshot is not None:
                    values.append(
                        {
                            "account_id": treasury_obj.account_id,
                            "total_value": snapshot["total_asset"],
                            "daily_pnl": snapshot["daily_pnl"],
                            "daily_return": snapshot["daily_return"],
                            "unrealized_pnl": snapshot["unrealized_pnl"],
                            "snapshot_date": snapshot["snapshot_date"],
                            "updated_at": snapshot["created_at"],
                            "currency": treasury_obj.currency,
                        }
                    )
                else:
                    summary = treasury_obj.get_summary()
                    values.append(
                        {
                            "account_id": treasury_obj.account_id,
                            "total_value": summary.get("total_evaluation", 0.0),
                            "daily_pnl": 0.0,
                            "daily_return": 0.0,
                            "unrealized_pnl": 0.0,
                            "updated_at": clock.now(UTC).isoformat(),
                            "currency": treasury_obj.currency,
                        }
                    )
            currencies = {v["currency"] for v in values} or {"KRW"}
            if len(currencies) > 1:
                return {
                    "total_value": None,
                    "daily_pnl": None,
                    "daily_return": None,
                    "unrealized_pnl": None,
                    "accounts": values,
                    "updated_at": clock.now(UTC).isoformat(),
                    "currency": None,
                }
            total_value = sum(float(v["total_value"]) for v in values)
            daily_pnl = sum(float(v["daily_pnl"]) for v in values)
            unrealized_pnl = sum(float(v["unrealized_pnl"]) for v in values)
            daily_return = daily_pnl / total_value if total_value else 0.0
            return {
                "total_value": total_value,
                "daily_pnl": daily_pnl,
                "daily_return": daily_return,
                "unrealized_pnl": unrealized_pnl,
                "accounts": values,
                "updated_at": clock.now(UTC).isoformat(),
                "currency": currencies.pop(),
            }

        if account_id is not None:
            async with _create_treasury(account_id, ctx=ctx) as (t, _):
                return await _collect_values([t])
        async with _create_treasury_manager(ctx=ctx) as (manager, _):
            return await _collect_values(manager.list_all())

    result = _run(_run_value())
    currency = result["currency"]
    if currency is None:
        return CommandResult(data=result, text=tuple(_mixed_value_lines(result)))

    def shown(name: str) -> str:
        return plain_money(result[name], currency)

    return CommandResult(
        data=result,
        text=(
            f"  총 자산        : {shown('total_value'):>15}",
            f"  당일 손익      : {shown('daily_pnl'):>15}",
            f"  수익률         : {result['daily_return']:>15.4f}",
            f"  미실현 손익    : {shown('unrealized_pnl'):>15}",
        ),
    )


@portfolio.command("history")
@click.option("--account", "account_id", default=None, help="계좌 ID")
@click.option("--from", "from_date", default=None, callback=validate_iso_date)
@click.option("--to", "to_date", default=None, callback=validate_iso_date)
@format_option
@click.pass_context
@require_auth
@require_scope("treasury:read")
def portfolio_history(
    ctx: click.Context,
    account_id: str | None,
    from_date: str | None,
    to_date: str | None,
) -> CommandResult:
    """기간별 자산 추이 조회."""
    fmt = get_formatter(ctx)
    if account_id is not None:
        account_id = reject_invalid_account_id(
            account_id, fmt, context="cli.treasury.portfolio.history"
        )
    reject_inverted_date_range(from_date, to_date, fmt)

    async def _run_history() -> dict[str, Any]:
        async def _period(db: Database, treasuries: list[Treasury]) -> tuple[str, str]:
            if from_date and to_date:
                return from_date, to_date
            today = await _latest_today(db, treasuries)
            start = from_date or (today - timedelta(days=30)).isoformat()
            end = to_date or today.isoformat()
            reject_inverted_date_range(
                start,
                end,
                fmt,
                from_label="시작일" if from_date else "기본 시작일",
                to_label="종료일" if to_date else "기본 종료일",
            )
            return start, end

        async def _collect_history(
            db: Database, treasuries: list[Treasury]
        ) -> dict[str, Any]:
            start_date, end_date = await _period(db, treasuries)
            rows: dict[tuple[str, str], dict[str, float | str]] = {}
            for treasury_obj in treasuries:
                for snapshot in await treasury_obj.get_snapshots(start_date, end_date):
                    row = rows.setdefault(
                        (snapshot["snapshot_date"], treasury_obj.currency),
                        {
                            "date": snapshot["snapshot_date"],
                            "total_asset": 0.0,
                            "daily_pnl": 0.0,
                            "daily_return": 0.0,
                            "unrealized_pnl": 0.0,
                            "currency": treasury_obj.currency,
                        },
                    )
                    row["total_asset"] = float(row["total_asset"]) + float(
                        snapshot["total_asset"]
                    )
                    row["daily_pnl"] = float(row["daily_pnl"]) + float(
                        snapshot["daily_pnl"]
                    )
                    row["unrealized_pnl"] = float(row["unrealized_pnl"]) + float(
                        snapshot["unrealized_pnl"]
                    )
            data = []
            for _, row in sorted(rows.items()):
                total_asset = float(row["total_asset"])
                daily_pnl = float(row["daily_pnl"])
                row["daily_return"] = daily_pnl / total_asset if total_asset else 0.0
                data.append(row)
            return {"data": data, "start_date": start_date, "end_date": end_date}

        if account_id is not None:
            async with _create_treasury(account_id, ctx=ctx) as (t, db):
                return await _collect_history(db, [t])
        async with _create_treasury_manager(ctx=ctx) as (manager, db):
            return await _collect_history(db, manager.list_all())

    result = _run(_run_history())

    columns = ["date", "total_asset", "daily_pnl", "daily_return"]
    return CommandResult(
        data=result, text=tuple(currency_table_lines(result["data"], columns))
    )


def _mixed_value_lines(result: dict[str, Any]) -> list[str]:
    """통화가 섞인 계좌들의 자산 가치의 텍스트 줄. 합은 내지 않는다."""
    amounts = ["total_value", "daily_pnl", "unrealized_pnl"]
    rows = [
        {**row, **{name: money(row[name], row["currency"]) for name in amounts}}
        for row in result["accounts"]
    ]
    return [
        "통화가 다른 계좌가 있어 합을 내지 않습니다.",
        *table_lines(rows, ["account_id", "currency", *amounts]),
    ]


def _snapshot_lines(s: dict[str, Any], currency: str) -> list[str]:
    """단일 스냅샷의 텍스트 줄."""
    daily_pnl = s.get("daily_pnl", 0.0)
    daily_return = s.get("daily_return", 0.0)
    sign = "+" if daily_pnl >= 0 else ""
    purchase = money(s["ante_purchase_amount"], currency)
    unrealized = money(s.get("unrealized_pnl", 0.0), currency, signed=True)
    return [
        f"일별 자산 스냅샷 ({s['snapshot_date']})",
        f"  총 자산:      {money(s['total_asset'], currency):>16}",
        f"  Ante 관리:    {money(s['ante_eval_amount'], currency):>16}"
        f" (매입: {purchase})",
        f"  미할당:       {money(s['unallocated'], currency):>16}",
        f"  당일 손익:    {sign}{money(daily_pnl, currency):>15}"
        f" ({sign}{daily_return:.2f}%)",
        f"  미실현 손익:  {unrealized:>16}",
        f"  보유 종목:    {s.get('bot_count', 0)}개 봇",
    ]


def _snapshot_list_lines(snapshots: list[dict[str, Any]], currency: str) -> list[str]:
    """스냅샷 목록의 표 줄."""
    if not snapshots:
        return ["(스냅샷 없음)"]

    first = snapshots[0]["snapshot_date"]
    last = snapshots[-1]["snapshot_date"]
    lines = [
        f"일별 자산 스냅샷 ({first} ~ {last})",
        f"  {'날짜':>12} {'총 자산':>15} {'당일 손익':>15} {'수익률':>10}",
        "  " + "-" * 56,
    ]
    for s in snapshots:
        pnl = s.get("daily_pnl", 0.0)
        ret = s.get("daily_return", 0.0)
        sign = "+" if pnl >= 0 else ""
        lines.append(
            f"  {s['snapshot_date']:>12}"
            f" {plain_money(s['total_asset'], currency):>15}"
            f" {sign}{plain_money(pnl, currency):>14}"
            f" {sign}{ret:>9.2f}%"
        )
    return lines
