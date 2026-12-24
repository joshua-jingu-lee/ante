"""버리는 브랜치에만 있다: 새 시나리오가 빨강이 되는지 보는 변형 (#3792).

``inner``는 강제 종료의 주입보다 먼저(안쪽), ``outer``는 나중에(바깥) 감싼다. 자리의
이름의 변형과 신호의 변형은 ``kill_gate.py``에 있다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

VARIANT_ENV = "ANTE_E2E_VARIANT"


def _no_outbox_row() -> None:
    from ante.trade.fill_outbox import FillOutbox

    async def enqueue(self: Any, *, fill_dedup_key: str, payload: Any) -> None: ...

    FillOutbox.enqueue = enqueue  # type: ignore[method-assign]


def _split_record() -> None:
    from ante.trade.fill_outbox import FillOutbox

    original = FillOutbox.enqueue

    async def enqueue(self: Any, **kwargs: Any) -> None:
        await self._db.execute("COMMIT")
        await self._db.execute("BEGIN")
        await original(self, **kwargs)

    FillOutbox.enqueue = enqueue  # type: ignore[method-assign]


def _settle_twice() -> None:
    from ante.trade.fill_outbox import FillOutboxPublisher

    original = FillOutboxPublisher.catch_up_once

    async def catch_up_once(self: Any) -> int:
        await self._outbox._db.execute("DELETE FROM treasury_fill_dedup")
        return await original(self)

    FillOutboxPublisher.catch_up_once = catch_up_once  # type: ignore[method-assign]


def _no_boot_redelivery() -> None:
    from ante.trade.fill_outbox import FillOutboxPublisher

    async def catch_up_once(self: Any) -> int:
        return 0

    FillOutboxPublisher.catch_up_once = catch_up_once  # type: ignore[method-assign]


def _keep_pid_file() -> None:
    original = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name != "ante.pid":
            original(self, missing_ok=missing_ok)

    Path.unlink = unlink  # type: ignore[method-assign]


INNER = {
    "no-outbox-row": _no_outbox_row,
    "settle-twice": _settle_twice,
    "no-boot-redelivery": _no_boot_redelivery,
    "keep-pid-file": _keep_pid_file,
}
OUTER = {"split-record": _split_record}
IN_THE_GATE = ("misnamed-site", "no-signal")


def inner(name: str) -> None:
    if name not in {*INNER, *OUTER, *IN_THE_GATE}:
        raise ValueError(f"모르는 변형: {name}")
    if name in INNER:
        INNER[name]()


def outer(name: str) -> None:
    if name in OUTER:
        OUTER[name]()
