"""되살리는 동안 봇이 멈추거나 이력이나 행이 빠져도 장부가 맞는다 (#3945 W2).

틀은 ``_revive_table.py`` 이고, 나머지 일은 ``test_revive_orders.py`` 다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit._revive_table import ROW_ACTS, broken


@pytest.mark.parametrize("act", ROW_ACTS)
async def test_the_books_are_right_whatever_row_is_missing_during_a_revival(
    tmp_path: Path, act: str
) -> None:
    assert await broken(tmp_path, act) == []
