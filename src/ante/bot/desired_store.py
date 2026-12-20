"""봇의 바라는 상태의 저장소: 봇마다 한 행(바라는 상태, 사유, 돈 적이 있는가, 고친 때).

쓰기는 ``DesiredStore.save`` 하나이고 문장 하나(UPSERT)다."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ante.bot.lifecycle import Desired, Reason

if TYPE_CHECKING:
    from ante.core.database import Database

_SAVE = """
INSERT INTO bot_desired (bot_id, desired, reason, ran, updated_at)
VALUES (?, ?, ?, ?, datetime('now'))
ON CONFLICT(bot_id) DO UPDATE SET
    desired = excluded.desired,
    reason = excluded.reason,
    ran = MAX(bot_desired.ran, excluded.ran),
    updated_at = excluded.updated_at
"""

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


class DesiredStore:
    """바라는 상태의 표를 읽고 쓴다."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def save(
        self, bot_id: str, desired: Desired, reason: Reason, *, ran: bool
    ) -> None:
        """그 봇의 행을 쓴다. 「돈 적이 있는가」는 지금 값과 새 값 가운데 큰 쪽이다."""
        await self._db.execute(_SAVE, (bot_id, desired.value, reason.value, int(ran)))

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
