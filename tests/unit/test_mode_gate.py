"""취소와 정정의 계좌 모드의 관문을 고치기 전의 표와 나란히 견준다 (#3965).

``fixtures/mode_gate_before.json`` 은 관문을 세우기 전의 코드에서 뜬 것이다. 달라지는
칸은 실전이 아닌 것으로 확인된 계좌의, 앞의 판정을 모두 지난 취소와 정정뿐이다.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ante.account.models import TradingMode
from tests.unit import _mode_gate_table as gate
from tests.unit._mode_gate_table import AGAIN, CANCEL, LIVE, MODIFY, UNREAD, Cell

BEFORE = Path(__file__).resolve().parents[1] / "fixtures" / "mode_gate_before.json"

SENT_CANCELS = {
    "열린 매수",
    "열린 매도",
    "다른 봇",
    "부분 체결",
    "끝난 주문",
    "시장가",
    "스톱지정가",
    "번호 모름, 찾음",
    "번호 모름, 못 찾음",
}
SENT_MODIFIES = {
    "열린 매수",
    "열린 매도",
    "지난 날",
    "번호 모름, 찾음",
    "번호 모름, 못 찾음",
    "번호 모름, 지난 날",
}
GATED = {CANCEL: SENT_CANCELS, AGAIN: SENT_CANCELS, MODIFY: SENT_MODIFIES}
"관문의 자리에 닿는 추적과 요청의 꼴."

REASON_ONLY = {
    (account, MODIFY, shape)
    for account, shapes in {
        "virtual suspended": {"열린 매수", "열린 매도", "지난 날"},
        "virtual active": set[str](),
        "virtual deleted": set[str](),
    }.items()
    for shape in shapes | {"번호 모름, 지난 날"}
}
"고치기 전에도 어댑터에 간 것이 없고, 거부의 사유만 앞의 관문의 것으로 바뀐 칸."

CANCEL_REASON = "브로커가 취소 실패(False)를 반환함"
MODIFY_REASON = "modify_partial_or_terminal_unsupported"


def gated(cell: Cell) -> bool:
    account, _, lane, shape, _ = cell
    return account.startswith(gate.VIRTUAL) and shape in GATED.get(lane, set())


def calls(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.startswith("어댑터: ")]


@pytest.fixture(scope="module")
def before() -> dict[str, str]:
    return gate.unpacked(json.loads(BEFORE.read_text(encoding="utf-8")))


@pytest.fixture(scope="module")
def now(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    path = tmp_path_factory.mktemp("mode_gate") / "table.db"
    return asyncio.run(gate.table(path))


def test_the_table_has_every_cell(before: dict[str, str]) -> None:
    assert list(TradingMode) == [TradingMode.VIRTUAL, TradingMode.LIVE]
    assert set(before) == {gate.name(cell) for cell in gate.cells()}


def test_only_the_gated_cells_differ_from_before(
    before: dict[str, str], now: dict[str, str]
) -> None:
    """실전과 읽지 못한 계좌와 새 주문의 칸은 양보의 수까지 같다."""
    differ = {cell for cell in before if before[cell] != now[cell]}
    assert differ == {gate.name(cell) for cell in gate.cells() if gated(cell)}
    assert {cell for cell in differ if not calls(before[cell])} == {
        gate.name(cell) for cell in gate.cells() if (cell[0], *cell[2:4]) in REASON_ONLY
    }


def test_a_gated_request_ends_like_an_untracked_one(now: dict[str, str]) -> None:
    """어댑터의 부름과 물음과 알림과 새 번호의 행이 없고, 끝의 사유가 같다."""
    for cell in filter(gated, gate.cells()):
        account, kind, lane, _, answer = cell
        lines = now[gate.name(cell)].split("\n")
        reason = (
            f"reason='{MODIFY_REASON}'"
            if lane == MODIFY
            else f"error_message='{CANCEL_REASON}'"
        )
        untracked = now[gate.name((account, kind, lane, "기록 없음", answer))]
        assert reason in lines[0] and reason in untracked.split("\n")[0], cell
        assert lines[0].split(":")[0] == untracked.split(":")[0], cell
        kept = [line.split(":")[0] for line in lines[1:]]
        assert kept == ["추적", "번호", "양보"], cell
        assert gate.RENEWED not in "\n".join(lines), cell


def test_a_cancel_leaves_unless_the_account_is_known_not_live(
    now: dict[str, str],
) -> None:
    """실전의 취소와 계좌를 읽지 못한 취소가 저마다 어댑터에 한 번 닿는다."""
    asked = [
        cell
        for cell in gate.cells()
        if cell[2] in (CANCEL, AGAIN) and cell[3] in SENT_CANCELS and not gated(cell)
    ]
    assert {cell[0] for cell in asked} == {
        *(f"{LIVE} {status}" for status in gate.STATUSES),
        *UNREAD,
    }
    for cell in asked:
        sent = [c for c in calls(now[gate.name(cell)]) if "cancel_order" in c]
        assert len(sent) == 1, cell
