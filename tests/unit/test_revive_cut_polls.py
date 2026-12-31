"""되살리는 동안 저장이나 폴이나 서버가 끊겨도 장부가 맞는다 (#3945 W2).

틀은 ``_revive_table.py`` 이고, 나머지 일은 ``test_revive_orders.py`` 다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit._revive_table import CUT_ACTS, broken


@pytest.mark.parametrize("act", CUT_ACTS)
async def test_the_books_are_right_whatever_breaks_during_a_revival(
    tmp_path: Path, act: str
) -> None:
    assert await broken(tmp_path, act) == []
