"""보내기 전의 실패는 거부로, 증권사를 부른 뒤의 알지 못하는 예외는 미상으로 끝난다.

#3945의 첫째 PR이 바꾼 칸을 고치기 전의 코드가 남긴 글과 견준다. 봇, 자금, 게이트웨이,
추적기, 어댑터의 토큰의 확인과 요청의 창이 실제이고 증권사의 HTTP와 시계만 가짜다.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from tests.unit._ending_rig import KINDS, SIDES, ends
from tests.unit._send_failure_cells import (
    AGAIN,
    RAISED,
    SPOTS,
    Wired,
    cells,
    other_cells,
    unpacked,
)
from tests.unit._stop_limit_rig import LOST, UNKNOWN

BEFORE = Path(__file__).resolve().parents[1] / "fixtures/send_failure_before.json"
CELLS = [f"{kind}/{side}" for kind in KINDS for side in SIDES]
BROKEN = ("timeout", "connect", "reset", "disconnected", "payload", "closed", "gone")

UNSENT = {f"{spot}-{why}" for spot in SPOTS for why in BROKEN}
RESENT = {f"again-{first}-{why}" for first in AGAIN for why in BROKEN}
"""토큰의 확인의 실패. 앞은 요청이 없고, 뒤는 분명한 거부를 받은 하나뿐이다."""

UNBUILT = {"order-closed", "order-gone", "unbuildable"}
"""어댑터를 부른 뒤의 알지 못하는 예외 가운데 요청이 나가지 않은 것."""

LEFT_UNSENT = UNBUILT | {"order-unreachable", "cut-token", "cut-line"}
"""나가지 않았는데 행이 남는 칸의 전부. 연결이 맺어지기 전의 연결 오류, 그리고 정지가
어댑터의 토큰의 답과 요청의 줄에서 끊은 주문이 든다."""

REFUSED = {
    "refused",
    *(f"answer-{x}" for x in ("400", "429", "500-known", "limit", "token", "busy")),
    "answer-other",
}
"""증권사가 분명히 거부한 칸."""


@pytest.fixture
async def wired(tmp_path: Path) -> AsyncIterator[Wired]:
    async with ends(tmp_path / "ledger.db") as made:
        yield Wired(made)


def _before(table: str) -> dict[str, str]:
    return unpacked(json.loads(BEFORE.read_text(encoding="utf-8")), table)


def _named(names: set[str]) -> set[str]:
    return {f"{cell}/{name}" for cell in CELLS for name in names}


def _where(found: dict[str, str], *lines: str) -> set[str]:
    """그 줄이 모두 있는 칸."""
    return {c for c, text in found.items() if set(lines) <= set(text.splitlines())}


QUOTED = r"""(?:'[^']*'|"[^"]*")"""


def _without_reason(text: str) -> str:
    """사유의 글과 제출의 기록을 뺀 것."""
    text = re.sub(rf" (?:error_message|reason)={QUOTED}", "", text)
    text = re.sub(r"사유: `[^`]*`", "", text)
    text = re.sub(r"채널: \[.failed: .*\]", "채널: failed", text)
    return re.sub(r"제출의 기록: .*", "", text)


def _as_before(text: str) -> str:
    """접수 여부를 모르는 매수의 묶인 예약을 풀린 것으로 바꾼 글(#3945의 PR 4)."""
    if "제출의 기록: 남음" in text:
        text = text.replace("예약: 10001.5", "예약: 0")
    return text.replace(r"이 주문의 예약은 끝이 정해질 때까지 묶입니다.\n", "")


def _without_notice(text: str) -> list[str]:
    """알림과 오류 코드를 뺀 것."""
    text = text.replace(" error_code='order_outcome_unknown'", "")
    return [x for x in text.splitlines() if not x.startswith("NotificationEvent")]


async def test_only_the_named_cells_differ_from_before(wired: Wired) -> None:
    """고치기 전과 다른 칸은 동작의 표의 6번과 8번뿐이다."""
    before, now = _before("new"), await cells(wired)
    assert now.keys() == before.keys()
    changed = {c for c, text in now.items() if _as_before(text) != before[c]}
    unsent, raised = _named(UNSENT | RESENT), _named({*RAISED, *UNBUILT})
    assert changed == unsent | raised
    for cell in unsent:
        assert _without_reason(now[cell]) == _without_reason(before[cell]), cell
        assert "제출의 기록: 남음" in before[cell]
        assert "제출의 기록: 없음" in now[cell]
        assert "주문을 보내기 전에 실패했습니다: " in now[cell]
    for cell in raised:
        bound = "예약: 10001.5" if "/buy/" in cell else "예약: 0"
        was = before[cell].replace("예약: 0", bound)
        assert _without_notice(now[cell]) == _without_notice(was), cell
        assert "제출의 기록: 남음" in now[cell]
        assert now[cell].count("NotificationEvent") == 1, cell
        assert f"title='{UNKNOWN}'" in now[cell]
        assert (LOST in before[cell]) is cell.startswith("stop_limit/")


async def test_the_row_is_dropped_only_when_the_broker_does_not_have_it(
    wired: Wired,
) -> None:
    """행이 지워진 실패는 요청이 없거나, 나간 요청이 모두 분명한 거부를 받았다."""
    now = await cells(wired)
    dropped = _where(now, "제출의 기록: 없음") - _named({"ok"})
    unsent = _where(now, "증권사: 0")
    assert _named(UNSENT) <= dropped & unsent
    assert dropped - unsent == _named(REFUSED | RESENT)
    assert _named(RESENT) <= _where(now, "증권사: 1")
    assert unsent - dropped == _named(LEFT_UNSENT)


async def test_the_code_says_unknown_when_the_row_is_left(wired: Wired) -> None:
    now = await cells(wired)
    unknown = {c for c, text in now.items() if "'order_outcome_unknown'" in text}
    assert unknown == _where(now, "제출의 기록: 남음")
    assert unknown == {c for c, text in now.items() if f"title='{UNKNOWN}'" in text}
    held = {c for c in unknown if "/buy/" in c} | {f"{kind}/buy/ok" for kind in KINDS}
    assert _where(now, "예약: 0") == now.keys() - held


async def test_the_other_requests_fail_as_before(wired: Wired) -> None:
    """취소와 정정과 조회에서 토큰의 확인이 실패한 예외는 그대로다."""
    assert await other_cells(wired) == _before("others")
