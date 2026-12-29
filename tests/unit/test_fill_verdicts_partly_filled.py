"""일부가 반영된 주문의 체결이 어긋난 뒤의 판정 (#4000). 표는 ``_fill_verdicts.py``."""

from __future__ import annotations

from pathlib import Path

from tests.unit._fill_verdicts import IGNORED, PARTLY, compared, table


async def test_only_the_named_verdicts_are_looser(tmp_path: Path) -> None:
    """앞의 두 소스와 견줘, 막는 상태의 매수만 거부로 바뀌고 매도는 그대로다."""
    wrong, excused = compared(PARTLY, await table(tmp_path, PARTLY))
    assert wrong == []
    assert excused == {IGNORED}
