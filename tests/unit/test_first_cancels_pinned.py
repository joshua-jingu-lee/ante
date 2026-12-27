"""정지의 길마다 처음의 취소가 고치기 전과 글자까지 같다 (#3957).

고정한 값은 다시 취소하는 작업을 더하기 전의 코드에서 떴다. 요청의 바디와 차례,
이벤트와 그 시각, 알림, 거래의 행, 정지의 답과 그 시각을 본다.
"""

from __future__ import annotations

import json

import pytest

from tests.unit._first_cancels import ANSWERS, HALTS, KINDS, PINNED, first_cancels
from tests.unit._stop_limit_rig import Hands, hands

__all__ = ["hands"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("halt", HALTS)
async def test_the_first_cancels_are_as_pinned(
    hands: Hands, halt: str, answer: str, kind: str
) -> None:
    tape = await first_cancels(hands, halt, answer, kind)
    cell = f"{halt}/{answer}/{kind}"
    assert tape.first == json.loads(PINNED.read_text(encoding="utf-8"))[cell]
