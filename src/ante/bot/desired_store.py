"""봇의 바라는 상태의 저장소: 봇마다 한 행(바라는 상태, 사유, 돈 적이 있는가, 고친 때).

쓰기는 ``DesiredStore.save`` 하나이고 문장 하나(UPSERT)다. 표는 ``DESIRED_SCHEMA``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ante.bot.lifecycle import Desired, Reason, Saved, restore, stop_reason

if TYPE_CHECKING:
    from ante.bot.config import BotStatus
    from ante.core.database import Database
    from ante.trade.order_tracker import OrderTrackerRecord

DESIRED_SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_desired (
    bot_id      TEXT PRIMARY KEY,
    desired     TEXT NOT NULL CHECK (desired IN ('run', 'stop', 'delete')),
    reason      TEXT NOT NULL,
    ran         INTEGER NOT NULL DEFAULT 0 CHECK (ran IN (0, 1)),
    updated_at  TEXT NOT NULL
);
"""

_SAVE = """
INSERT INTO bot_desired (bot_id, desired, reason, ran, updated_at)
VALUES (?, ?, ?, ?, ?)
ON CONFLICT(bot_id) DO UPDATE SET
    desired = excluded.desired,
    reason = excluded.reason,
    ran = MAX(bot_desired.ran, excluded.ran),
    updated_at = excluded.updated_at
"""

JOINED_FROM_BOTS = (
    "d.desired AS desired, d.reason AS desired_reason, d.ran AS desired_ran"
    " FROM bots b LEFT JOIN bot_desired d ON d.bot_id = b.bot_id"
)
"``bots b`` 에 바라는 상태의 열 셋을 잇는 조회의 뒤쪽(``joined_row`` 가 읽는다)."

_LOAD = (
    "SELECT bot_id, desired, reason, ran, updated_at FROM bot_desired WHERE bot_id = ?"
)


@dataclass(frozen=True, slots=True)
class DesiredRow:
    """저장된 한 행."""

    bot_id: str
    desired: Desired
    reason: Reason
    ran: bool
    updated_at: str


def stamp(at: datetime | None) -> str:
    """정지의 때를 저장하는 글(초 아래까지). 없으면 빈 글이다."""
    return "" if at is None else at.isoformat(timespec="microseconds")


def stamped(text: str) -> datetime | None:
    """저장된 때. ``stamp`` 의 꼴이 아니면(비었거나 초까지만 있으면) ``None`` 이다."""
    try:
        at = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return at if at.utcoffset() is not None and stamp(at) == text else None


@dataclass(frozen=True, slots=True)
class StopMark:
    """정지의 때와 그때 제출 중이던 주문. ``restored`` 는 저장된 행에서 읽은 것이다."""

    at: datetime | None = None
    in_flight: frozenset[str] = frozenset()
    restored: bool = False

    def covers(self, record: OrderTrackerRecord) -> bool:
        """그 정지보다 먼저 냈거나 그때 제출 중이던 주문인지. 때를 모르면 거짓이다."""
        if record.order_id in self.in_flight:
            return True
        return self.at is not None and record.placed_before(self.at)


class DesiredStore:
    """바라는 상태의 표를 읽고 쓴다."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def save(
        self, bot_id: str, desired: Desired, reason: Reason, *, ran: bool, at: str
    ) -> None:
        """그 봇의 행을 쓴다. 「돈 적이 있는가」는 지금 값과 새 값 가운데 큰 쪽이다."""
        await self._db.execute(
            _SAVE, (bot_id, desired.value, reason.value, int(ran), at)
        )

    async def load(self, bot_id: str) -> DesiredRow | None:
        """그 봇의 행. 없으면 ``None`` 이다."""
        row = await self._db.fetch_one(_LOAD, (bot_id,))
        return None if row is None else _row(row)


def _row(row: dict[str, Any]) -> DesiredRow:
    """DB의 행을 모델의 값으로 읽는다."""
    return DesiredRow(
        bot_id=row["bot_id"],
        desired=Desired(row["desired"]),
        reason=Reason(row["reason"]),
        ran=bool(row["ran"]),
        updated_at=row["updated_at"],
    )


def mark_of(row: DesiredRow | None) -> StopMark:
    """그 행의 정지의 때. 행이 없거나 때를 모르면 때가 없다."""
    return StopMark(None if row is None else stamped(row.updated_at), restored=True)


def saved_of(row: DesiredRow | None) -> Saved:
    """기동이 감독자에 넘길 저장된 값. 행이 없으면 돈 적이 없는 명령의 정지다."""
    if row is None:
        return Saved(Desired.STOP, Reason.COMMAND, never_ran=True)
    return Saved(row.desired, row.reason, never_ran=not row.ran)


def shown(row: DesiredRow | None) -> tuple[BotStatus, Reason | None]:
    """그 행으로 기동이 세울 봇이 보일 상태와 멈춘 사유."""
    state, _ = restore(saved_of(row))
    return state.shown, stop_reason(state)


def joined_row(bot_id: str, values: dict[str, Any]) -> DesiredRow | None:
    """``bots`` 와 이은 조회의 바라는 상태의 열 셋을 읽는다(없으면 ``None``)."""
    if values.get("desired") is None:
        return None
    return DesiredRow(
        bot_id=bot_id,
        desired=Desired(values["desired"]),
        reason=Reason(values["desired_reason"]),
        ran=bool(values["desired_ran"]),
        updated_at="",
    )
