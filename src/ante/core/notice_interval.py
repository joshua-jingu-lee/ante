"""같은 알림을 다시 내기까지의 간격을 기억한다. 메모리에만 두고 이벤트는 모른다."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from ante.core import clock

NOTICE_INTERVAL = timedelta(hours=6)
NOTICE_INTERVAL_HOURS = NOTICE_INTERVAL // timedelta(hours=1)


class NoticeInterval:
    """열쇠마다 마지막으로 알린 시각. 간격이 지난 것과 미래의 것은 잊는다."""

    def __init__(self) -> None:
        self._told: dict[tuple[str, ...], datetime] = {}

    def __len__(self) -> int:
        return len(self._told)

    @contextmanager
    def claim(self, key: tuple[str, ...]) -> Iterator[bool]:
        """이번에 알릴 차례이면 참을 주고 알린 것으로 적는다.

        블록이 예외나 취소로 끝나면 적은 것을 지워 다음에 다시 알리게 한다.
        """
        now = clock.now(UTC)
        for old, at in list(self._told.items()):
            if not timedelta(0) <= now - at < NOTICE_INTERVAL:
                del self._told[old]
        if key in self._told:
            yield False
            return
        self._told[key] = now
        published = False
        try:
            yield True
            published = True
        finally:
            if not published:
                self._told.pop(key, None)
