"""PositionHistory — 포지션 변동 추적."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from ante.account.errors import InvalidAccountIdError
from ante.account.scoping import require_account_id
from ante.trade.models import PositionSnapshot, TradeRecord, TradeStatus

if TYPE_CHECKING:
    from ante.core.database import Database

logger = logging.getLogger(__name__)

POSITION_SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    bot_id           TEXT NOT NULL,
    symbol           TEXT NOT NULL,
    quantity         REAL NOT NULL DEFAULT 0,
    avg_entry_price  REAL NOT NULL DEFAULT 0.0,
    realized_pnl     REAL NOT NULL DEFAULT 0.0,
    updated_at       TEXT DEFAULT (datetime('now')),
    account_id       TEXT NOT NULL,
    PRIMARY KEY (account_id, bot_id, symbol)
);

CREATE TABLE IF NOT EXISTS position_history (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id         TEXT NOT NULL,
    symbol         TEXT NOT NULL,
    action         TEXT NOT NULL,
    quantity       REAL NOT NULL,
    price          REAL NOT NULL,
    pnl            REAL DEFAULT 0.0,
    timestamp      TEXT,
    created_at     TEXT DEFAULT (datetime('now')),
    account_id     TEXT NOT NULL,
    exchange       TEXT DEFAULT 'KRX',
    trade_id       TEXT
);
CREATE INDEX IF NOT EXISTS idx_position_history_bot
    ON position_history(bot_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_position_history_account
    ON position_history(account_id, bot_id, timestamp);
"""


class PositionHistory:
    """포지션 변동 이력 관리."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self._position_cache: dict[tuple[str, str], dict[str, PositionSnapshot]] = {}
        self._deferred: list[tuple[str, str, float, float, str, float]] | None = None

    @contextmanager
    def defer_cache(self) -> Iterator[None]:
        """블록 안의 캐시 반영을 미뤘다가 정상 종료 때만 순서대로 적용한다.

        예외로 끝나면 미룬 반영을 버린다. 중첩하면 ``RuntimeError``.
        FillApplier가 체결 트랜잭션을 감싸 캐시가 커밋된 DB만 따르게 한다.
        """
        if self._deferred is not None:
            raise RuntimeError("defer_cache는 중첩할 수 없습니다")
        pending: list[tuple[str, str, float, float, str, float]] = []
        self._deferred = pending
        try:
            yield
        finally:
            self._deferred = None
        for bot_id, symbol, quantity, avg_price, account_id, pnl_delta in pending:
            self._update_cache(
                bot_id,
                symbol,
                quantity,
                avg_price,
                account_id=account_id,
                realized_pnl_delta=pnl_delta,
            )

    async def initialize(self) -> None:
        """스키마 생성 + 캐시 워밍."""
        await self._db.execute_script(POSITION_SCHEMA)
        await self._warm_cache()
        logger.info("PositionHistory 초기화 완료")

    async def _warm_cache(self) -> None:
        """DB에서 전체 포지션을 읽어 인메모리 캐시에 적재."""
        rows = await self._db.fetch_all("SELECT * FROM positions WHERE quantity > 0")
        self._position_cache.clear()
        for row in rows:
            snapshot = self._row_to_snapshot_safe(row, context="warm cache")
            if snapshot is None:
                continue
            cache_key = self._cache_key(snapshot.account_id, snapshot.bot_id)
            self._position_cache.setdefault(cache_key, {})[snapshot.symbol] = snapshot

    def get_positions_sync(
        self,
        bot_id: str,
        *,
        account_id: str | None = None,
    ) -> list[PositionSnapshot]:
        """봇의 현재 포지션 동기 조회 (인메모리 캐시). PortfolioView용."""
        if account_id is not None:
            account_id = require_account_id(
                account_id, context="position.get_positions_sync"
            )
            return list(
                self._position_cache.get(
                    self._cache_key(account_id, bot_id), {}
                ).values()
            )

        positions: list[PositionSnapshot] = []
        for cache_account_id, cache_bot_id in sorted(self._position_cache):
            if cache_bot_id != bot_id:
                continue
            positions.extend(
                self._position_cache[(cache_account_id, cache_bot_id)].values()
            )
        return positions

    def held_symbols_sync(self, account_id: str) -> set[str]:
        """그 계좌의 봇들이 지금 가진 종목의 동기 조회 (인메모리 캐시)."""
        return {
            symbol
            for (owner, _), held in self._position_cache.items()
            if owner == account_id
            for symbol in held
        }

    async def on_trade(self, record: TradeRecord, *, cost: float | None = None) -> None:
        """체결 기록을 반영하여 포지션 상태 갱신.

        ``cost`` 는 대사가 미룬 종목의 평단이다. 매도의 손익을 그것과 체결의 수량
        그대로 셈한다.
        """
        if record.status != TradeStatus.FILLED:
            return

        position = await self._get_current(
            record.bot_id, record.symbol, account_id=record.account_id
        )

        if record.side == "buy":
            total_cost = position["avg_entry_price"] * position["quantity"]
            new_cost = record.price * record.quantity
            new_quantity = position["quantity"] + record.quantity
            new_avg = (
                (total_cost + new_cost) / new_quantity if new_quantity > 0 else 0.0
            )

            await self._update_position(
                record.bot_id,
                record.symbol,
                quantity=new_quantity,
                avg_entry_price=new_avg,
                account_id=record.account_id,
            )

            await self._save_history(
                bot_id=record.bot_id,
                symbol=record.symbol,
                action="buy",
                quantity=record.quantity,
                price=record.price,
                pnl=0.0,
                timestamp=record.timestamp,
                account_id=record.account_id,
                exchange=record.exchange,
                trade_id=str(record.trade_id),
            )

        elif record.side == "sell":
            held_qty = position["quantity"]
            effective_qty = min(record.quantity, held_qty)

            if cost is not None:
                effective_qty = record.quantity
            elif record.quantity > held_qty:
                logger.warning(
                    "초과 매도 감지: bot=%s symbol=%s 보유=%s 요청=%s → "
                    "유효 수량 %s로 클램핑 (Reconciler 개입 필요)",
                    record.bot_id,
                    record.symbol,
                    held_qty,
                    record.quantity,
                    effective_qty,
                )

            paid = position["avg_entry_price"] if cost is None else cost
            pnl = (record.price - paid) * effective_qty
            pnl -= record.commission
            new_quantity = held_qty - record.quantity

            await self._update_position(
                record.bot_id,
                record.symbol,
                quantity=max(new_quantity, 0),
                avg_entry_price=position["avg_entry_price"]
                if new_quantity > 0
                else 0.0,
                realized_pnl_delta=pnl,
                account_id=record.account_id,
            )

            await self._save_history(
                bot_id=record.bot_id,
                symbol=record.symbol,
                action="sell",
                quantity=effective_qty,
                price=record.price,
                pnl=pnl,
                timestamp=record.timestamp,
                account_id=record.account_id,
                exchange=record.exchange,
                trade_id=str(record.trade_id),
            )

    async def get_positions(
        self,
        bot_id: str,
        include_closed: bool = False,
        *,
        account_id: str | None = None,
    ) -> list[PositionSnapshot]:
        """봇의 현재 포지션 조회. ``include_closed``면 수량 0인 포지션도 포함한다.

        legacy 'default' (또는 기타 invalid) ``account_id`` row는 skip하고
        warning만 남긴다. Treasury 동기화가 마이그레이션 전에도
        실패하지 않도록 하기 위함이다.
        """
        conditions = ["bot_id = ?"]
        params: list[object] = [bot_id]

        if account_id is not None:
            account_id = require_account_id(
                account_id, context="position.get_positions"
            )
            conditions.append("account_id = ?")
            params.append(account_id)

        if not include_closed:
            conditions.append("quantity > 0")

        rows = await self._db.fetch_all(
            f"SELECT * FROM positions WHERE {' AND '.join(conditions)}",
            tuple(params),
        )
        return self._rows_to_snapshots(rows, context="get_positions")

    async def get_all_positions(
        self,
        *,
        account_id: str | None = None,
    ) -> list[PositionSnapshot]:
        """전체 봇의 모든 포지션 조회 (대사 계좌 합산 검증용).

        Args:
            account_id: 계좌 ID 필터. ``None`` 이면 모든 계좌의 포지션을
                반환한다 (read query 정책). 단일 계좌에
                바인딩된 호출자(Treasury, DailyReportScheduler 등)는
                자기 계좌만 보도록 명시적으로 전달해야 한다.
        """
        if account_id is None:
            rows = await self._db.fetch_all(
                "SELECT * FROM positions WHERE quantity > 0"
            )
        else:
            account_id = require_account_id(
                account_id, context="position.get_all_positions"
            )
            rows = await self._db.fetch_all(
                "SELECT * FROM positions WHERE quantity > 0 AND account_id = ?",
                (account_id,),
            )
        return self._rows_to_snapshots(rows, context="get_all_positions")

    async def get_current(
        self,
        bot_id: str,
        symbol: str,
        *,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        """현재 포지션 조회 (public).

        행이 없으면 수량·평단·실현손익이 0인 dict(bot_id·symbol, 계좌를 주면
        account_id 포함)를 돌려준다.
        """
        return await self._get_current(bot_id, symbol, account_id=account_id)

    async def get_history(
        self,
        bot_id: str,
        symbol: str | None = None,
        *,
        account_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """포지션 변동 이력 조회."""
        conditions = ["bot_id = ?"]
        params: list[object] = [bot_id]

        if account_id is not None:
            account_id = require_account_id(account_id, context="position.get_history")
            conditions.append("account_id = ?")
            params.append(account_id)

        if symbol:
            conditions.append("symbol = ?")
            params.append(symbol)

        rows = await self._db.fetch_all(
            "SELECT * FROM position_history"
            f" WHERE {' AND '.join(conditions)}"
            " ORDER BY created_at DESC",
            tuple(params),
        )
        return [dict(row) for row in rows]

    async def force_update(
        self,
        bot_id: str,
        symbol: str,
        quantity: float,
        avg_entry_price: float,
        *,
        account_id: str,
    ) -> None:
        """Reconciler 전용: 포지션 강제 덮어쓰기."""
        validated_account_id = require_account_id(
            account_id, context="position.force_update"
        )
        await self._db.execute(
            """INSERT INTO positions
               (bot_id, symbol, quantity, avg_entry_price, account_id, updated_at)
               VALUES (?, ?, ?, ?, ?, datetime('now'))
               ON CONFLICT(account_id, bot_id, symbol) DO UPDATE SET
                 quantity = excluded.quantity,
                 avg_entry_price = excluded.avg_entry_price,
                 updated_at = excluded.updated_at""",
            (bot_id, symbol, quantity, avg_entry_price, validated_account_id),
        )
        self._update_cache(
            bot_id, symbol, quantity, avg_entry_price, account_id=validated_account_id
        )

    async def _get_current(
        self,
        bot_id: str,
        symbol: str,
        *,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        """현재 포지션 조회. 없으면 빈 포지션 반환."""
        if account_id is None:
            row = await self._db.fetch_one(
                "SELECT * FROM positions"
                " WHERE bot_id = ? AND symbol = ?"
                " ORDER BY account_id LIMIT 1",
                (bot_id, symbol),
            )
        else:
            account_id = require_account_id(account_id, context="position.get_current")
            row = await self._db.fetch_one(
                "SELECT * FROM positions"
                " WHERE account_id = ? AND bot_id = ? AND symbol = ?",
                (account_id, bot_id, symbol),
            )
        if row:
            return dict(row)
        empty = {
            "bot_id": bot_id,
            "symbol": symbol,
            "quantity": 0.0,
            "avg_entry_price": 0.0,
            "realized_pnl": 0.0,
        }
        if account_id is not None:
            empty["account_id"] = account_id
        return empty

    async def _update_position(
        self,
        bot_id: str,
        symbol: str,
        quantity: float,
        avg_entry_price: float,
        *,
        account_id: str,
        realized_pnl_delta: float = 0.0,
    ) -> None:
        """포지션 상태 갱신."""
        validated_account_id = require_account_id(
            account_id, context="position._update_position"
        )
        await self._db.execute(
            """INSERT INTO positions
               (bot_id, symbol, quantity, avg_entry_price,
                realized_pnl, updated_at, account_id)
               VALUES (?, ?, ?, ?, ?, datetime('now'), ?)
               ON CONFLICT(account_id, bot_id, symbol) DO UPDATE SET
                 quantity = excluded.quantity,
                 avg_entry_price = excluded.avg_entry_price,
                 realized_pnl = positions.realized_pnl + excluded.realized_pnl,
                 updated_at = excluded.updated_at""",
            (
                bot_id,
                symbol,
                quantity,
                avg_entry_price,
                realized_pnl_delta,
                validated_account_id,
            ),
        )
        if self._deferred is not None:
            self._deferred.append(
                (
                    bot_id,
                    symbol,
                    quantity,
                    avg_entry_price,
                    validated_account_id,
                    realized_pnl_delta,
                )
            )
            return
        self._update_cache(
            bot_id,
            symbol,
            quantity,
            avg_entry_price,
            account_id=validated_account_id,
            realized_pnl_delta=realized_pnl_delta,
        )

    def _update_cache(
        self,
        bot_id: str,
        symbol: str,
        quantity: float,
        avg_entry_price: float,
        *,
        account_id: str,
        realized_pnl_delta: float = 0.0,
    ) -> None:
        """인메모리 포지션 캐시 갱신."""
        cache_key = self._cache_key(account_id, bot_id)
        bot_cache = self._position_cache.setdefault(cache_key, {})
        existing = bot_cache.get(symbol)
        prev_pnl = existing.realized_pnl if existing else 0.0

        if quantity > 0:
            bot_cache[symbol] = PositionSnapshot(
                bot_id=bot_id,
                symbol=symbol,
                quantity=quantity,
                avg_entry_price=avg_entry_price,
                realized_pnl=prev_pnl + realized_pnl_delta,
                account_id=account_id,
            )
        else:
            bot_cache.pop(symbol, None)
            if not bot_cache:
                self._position_cache.pop(cache_key, None)

    async def _save_history(
        self,
        bot_id: str,
        symbol: str,
        action: str,
        quantity: float,
        price: float,
        pnl: float,
        timestamp: object | None,
        *,
        account_id: str,
        exchange: str,
        trade_id: str | None = None,
    ) -> None:
        """포지션 변동 이력 저장."""
        validated_account_id = require_account_id(
            account_id, context="position._save_history"
        )
        ts = timestamp.isoformat() if hasattr(timestamp, "isoformat") else None
        await self._db.execute(
            """INSERT INTO position_history
               (bot_id, symbol, action, quantity, price, pnl, timestamp,
                exchange, trade_id, account_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                bot_id,
                symbol,
                action,
                quantity,
                price,
                pnl,
                ts,
                exchange,
                trade_id,
                validated_account_id,
            ),
        )

    @staticmethod
    def _row_to_snapshot(row: dict[str, Any]) -> PositionSnapshot:
        """DB row → PositionSnapshot."""
        return PositionSnapshot(
            bot_id=row["bot_id"],
            symbol=row["symbol"],
            quantity=float(row["quantity"]),
            avg_entry_price=float(row["avg_entry_price"]),
            realized_pnl=float(row.get("realized_pnl", 0)),
            updated_at=row.get("updated_at", ""),
            account_id=row["account_id"],
        )

    @staticmethod
    def _cache_key(account_id: str, bot_id: str) -> tuple[str, str]:
        """계좌와 bot을 함께 사용해 동일 bot/symbol의 cross-account 충돌을 막는다."""
        return (account_id, bot_id)

    def _row_to_snapshot_safe(
        self, row: dict[str, Any], *, context: str
    ) -> PositionSnapshot | None:
        """DB row → PositionSnapshot, legacy invalid account_id row는 skip."""
        try:
            return self._row_to_snapshot(row)
        except InvalidAccountIdError as e:
            logger.warning(
                "%s: invalid account_id row skip (legacy migration 필요): %s, row=%s",
                context,
                e,
                dict(row),
            )
            return None

    def _rows_to_snapshots(
        self, rows: list[dict[str, Any]], *, context: str
    ) -> list[PositionSnapshot]:
        """rows → snapshots, legacy invalid account_id row는 skip."""
        snapshots: list[PositionSnapshot] = []
        for row in rows:
            snapshot = self._row_to_snapshot_safe(row, context=context)
            if snapshot is not None:
                snapshots.append(snapshot)
        return snapshots
