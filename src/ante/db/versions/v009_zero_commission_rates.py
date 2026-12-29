"""v009: 아무것도 바꾸지 않는다. 두 수수료율이 0으로 저장된 계좌는 0 그대로다."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ante.core.database import Database


async def migrate(db: Database) -> None:
    """순번만 남긴다. 릴리스 전의 개발 중인 DB에 이 순번의 적용 기록이 있다."""
