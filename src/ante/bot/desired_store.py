"""봇의 바라는 상태의 저장소: 봇마다 한 행(바라는 상태, 사유, 돈 적이 있는가, 고친 때).

쓰기는 ``DesiredStore.save`` 하나이고 문장 하나(UPSERT)다. 표는 ``DESIRED_SCHEMA``."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ante.bot.lifecycle import Desired, Reason, Saved, restore, stop_reason

if TYPE_CHECKING:
    from ante.bot.config import BotStatus
    from ante.core.database import Database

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

_LAST, _SENT = "|", ","

JOINED_FROM_BOTS = (
    "d.desired AS desired, d.reason AS desired_reason, d.ran AS desired_ran"
    " FROM bots b LEFT JOIN bot_desired d ON d.bot_id = b.bot_id"
)
"``bots b`` 에 바라는 상태의 열 셋을 잇는 조회의 뒤쪽(``joined_row`` 가 읽는다)."

_LOAD = (
    "SELECT bot_id, desired, reason, ran, updated_at FROM bot_desired WHERE bot_id = ?"
)

_DELETING = (
    "SELECT 1 AS deleting FROM bots b LEFT JOIN bot_desired d ON d.bot_id = b.bot_id"
    " WHERE b.bot_id = ? AND (b.status = 'deleted' OR d.desired = 'delete')"
)


@dataclass(frozen=True, slots=True)
class DesiredRow:
    """저장된 한 행."""

    bot_id: str
    desired: Desired
    reason: Reason
    ran: bool
    updated_at: str


def stamp(at: datetime, last: str = "", sent: Collection[str] = ()) -> str:
    """정지의 때와 그때 보낸 주문의 ID(``StopMark.sent``)와 추적의 마지막 주문의 글."""
    return f"{_SENT.join([at.isoformat(), *sorted(sent)])}{_LAST}{last}"


def last_order(row: DesiredRow | None) -> str:
    """그 행에 적힌 마지막 주문. 행이 없거나 적히지 않았으면(옛 꼴) 빈 글이다."""
    return "" if row is None else row.updated_at.partition(_LAST)[2]


def sent_orders(row: DesiredRow | None) -> frozenset[str]:
    """그 행의 정지의 때에 보낸 주문의 ID. 적히지 않았으면(옛 꼴) 없다."""
    head, bar, _ = ("" if row is None else row.updated_at).partition(_LAST)
    return frozenset(head.split(_SENT)[1:] if bar else ())


@dataclass(frozen=True, slots=True)
class StopMark:
    """정지가 취소하기로 한 주문의 ID. ``at`` 은 어느 정지인지를 가르는 글이다.

    ``sent`` 는 그 가운데 그때 보내는 중이거나 접수 여부를 모르던 주문이다. 추적에
    ``last`` 의 뒤에 적혀도 정지까지의 주문으로 센다.
    """

    at: str = ""
    orders: frozenset[str] = field(default=frozenset(), compare=False)
    last: str = ""
    sent: frozenset[str] = field(default=frozenset(), compare=False)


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

    async def is_deleting(self, bot_id: str) -> bool:
        """지웠거나 삭제가 저장된 봇인지."""
        return await self._db.fetch_one(_DELETING, (bot_id,)) is not None

    async def may_revive(self, bot_id: str, order_id: str) -> bool:
        """추적을 되살려도 되는 주문인지. 지운 봇이나 정지의 표지에 없으면 아니다."""
        if await self.is_deleting(bot_id):
            return False
        row = await self.load(bot_id)
        marked = sent_orders(row)
        return order_id in marked or not (last_order(row) or marked)


def _row(row: dict[str, Any]) -> DesiredRow:
    """DB의 행을 모델의 값으로 읽는다."""
    return DesiredRow(
        bot_id=row["bot_id"],
        desired=Desired(row["desired"]),
        reason=Reason(row["reason"]),
        ran=bool(row["ran"]),
        updated_at=row["updated_at"],
    )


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
