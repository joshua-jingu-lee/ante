"""버리는 브랜치에만 있다: 새 시나리오가 실패하는 것을 보는 변형 (#3827).

V1부터 V4는 제품의 메서드를 데몬에서만 바꾼다. V5는 ``sitecustomize.py``가 붙드는 끼움을
싣지 않는다(그 파일에 있다).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

VARIANT_ENV = "ANTE_E2E_VARIANT"
MARKER_ENV = "ANTE_E2E_VARIANT_MARKER"


def _v1() -> None:
    """회수가 제출 중의 표지를 보지 않는다."""
    from ante.treasury.treasury import Treasury

    async def still_open(self: Any, order_id: str) -> bool:
        record = await self._order_tracker.get(order_id)
        return record is not None and record.status in ("open", "partially_filled")

    Treasury._order_still_open = still_open  # type: ignore[method-assign]


def _v2() -> None:
    """제출 중의 표지를 예약의 저장 뒤, 승인의 발행 앞에서 지운다."""
    from ante.treasury.treasury import Treasury

    original = Treasury._reserve

    async def reserve(self: Any, bot_id: str, order_id: str, amount: float) -> bool:
        try:
            return await original(self, bot_id, order_id, amount)
        finally:
            self._in_submission.remove(order_id)

    @contextmanager
    def submitting(self: Any, order_id: str) -> Iterator[None]:
        self._in_submission.append(order_id)
        try:
            yield
        finally:
            if order_id in self._in_submission:
                self._in_submission.remove(order_id)

    Treasury._reserve = reserve  # type: ignore[method-assign]
    Treasury._submitting = submitting  # type: ignore[method-assign]


def _v3() -> None:
    """실패의 처리가 예약을 풀지 않는다."""
    from ante.treasury.treasury import Treasury

    async def on_failed(self: Any, event: object) -> None: ...

    Treasury._on_order_failed = on_failed  # type: ignore[method-assign]


def _v4() -> None:
    """서버의 종료가 봇의 예약을 모두 푼다(종료가 부르는 ``stop_sync``의 앞)."""
    from ante.treasury.treasury import Treasury

    original = Treasury.stop_sync

    async def stop_sync(self: Any) -> None:
        for budget in self.list_budgets():
            pending = self.get_reservations(budget.bot_id)
            if pending:
                await self._release_bot_reservations(budget.bot_id, pending)
        await original(self)

    Treasury.stop_sync = stop_sync  # type: ignore[method-assign]


PRODUCT = {"v1": _v1, "v2": _v2, "v3": _v3, "v4": _v4}
ELSEWHERE = ("v5",)


def install(name: str) -> None:
    """데몬에만 싣는다. 바꾼 뒤에만 표지에 pid를 남긴다. CLI는 느려지지 않는다."""
    if name in ELSEWHERE or "ante.main" not in sys.orig_argv:
        return
    PRODUCT[name]()
    with open(os.environ[MARKER_ENV], "a", encoding="utf-8") as fh:
        fh.write(f"{os.getpid()}\n")


if os.environ.get(VARIANT_ENV):
    install(os.environ[VARIANT_ENV])
