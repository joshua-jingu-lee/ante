"""취소와 정정의 계좌 모드의 관문을 고치기 전의 표와 나란히 견준다 (#3965).

``fixtures/mode_gate_before.json`` 은 관문을 세우기 전의 코드에서 뜬 것이다. 달라지는
칸은 실전이 아닌 것으로 확인된 계좌의, 앞의 판정을 모두 지난 취소와 정정뿐이다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ante.account.errors import AccountStructuralChangeRequiresStoppedServerError
from ante.account.models import TradingMode
from ante.account.service import AccountService
from ante.core import Database, clock
from tests.conftest import ManualClock
from tests.unit import _mode_gate_table as gate
from tests.unit._mode_gate_table import AGAIN, CANCEL, LIVE, MODIFY, UNREAD, Cell
from tests.unit._readiness_gate_helpers import make_account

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

HELD = r"이 주문의 예약은 끝이 정해질 때까지 묶입니다.\n"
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
    """실전과 읽지 못한 계좌와 새 주문의 칸은 양보의 수까지 같다. 접수 여부를 모르는
    매수의 알림에 는 줄은 뺀다(#3945)."""
    differ = {c for c in before if before[c] != now[c].replace(HELD, "")}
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


class _Reads:
    """계좌 서비스가 보는 DB. 읽은 글을 적고, 켜면 읽기가 실패한다."""

    def __init__(self, real: Database) -> None:
        self._real, self.fails = real, False
        self.asked: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    async def fetch_one(self, sql: str, *args: Any) -> Any:
        self.asked.append(sql)
        if self.fails:
            raise OSError("disk")
        return await self._real.fetch_one(sql, *args)


@dataclass
class Served:
    """실제 계좌 서비스를 붙인 게이트웨이."""

    bench: gate.Bench
    accounts: AccountService
    reads: _Reads
    adapter: gate.Adapter

    async def cancel(self) -> str:
        """열린 주문 하나의 취소의 끝의 종류."""
        order = gate.RECORDS["열린 매수"]
        await self.bench._record(order)
        self.reads.asked.clear()
        self.bench.events.clear()
        event, handler = self.bench._request(CANCEL, order)
        await handler(event)
        [end] = self.bench.events
        return type(end).__name__


@pytest.fixture
async def served(tmp_path: Path) -> AsyncIterator[Served]:
    with clock.use_clock(ManualClock(gate.TEN)):
        async with gate.real_tracker(tmp_path / "served.db") as tracker:
            bench = gate.Bench(tracker)
            reads = _Reads(tracker._db)
            accounts = AccountService(reads, bench.bus)  # type: ignore[arg-type]
            await accounts.initialize()
            made = make_account(gate.ACCOUNT, broker_config={"is_paper": False})
            made.credentials = {
                "app_key": "k",
                "app_secret": "s",
                "account_no": "00000000-01",
            }
            await accounts.create(made)
            adapter = gate.Adapter(gate.DOMESTIC, gate.OK, alive=False)
            accounts._brokers[gate.ACCOUNT] = adapter  # type: ignore[assignment]
            bench.gateway._account_service = accounts
            yield Served(bench, accounts, reads, adapter)


async def test_a_cancel_of_a_running_server_reads_no_account(served: Served) -> None:
    """서버가 도는 동안 계좌는 메모리에서 빠지지 않아 취소마다의 DB 읽기가 0이다."""
    accounts = served.accounts
    accounts.mark_runtime_started()
    with pytest.raises(AccountStructuralChangeRequiresStoppedServerError):
        await accounts.delete(gate.ACCOUNT, "시험")
    assert await served.cancel() == "OrderCancelledEvent"
    assert served.reads.asked == []
    await accounts.suspend(gate.ACCOUNT, "시험", "시험")
    assert await served.cancel() == "OrderCancelledEvent"
    assert served.reads.asked == []
    assert len(served.adapter.calls) == 2


async def test_a_cancel_leaves_when_the_account_read_fails(served: Served) -> None:
    """메모리에 없는 계좌의 DB 읽기가 실패해도 취소는 나간다."""
    served.accounts._accounts.clear()
    served.reads.fails = True
    assert await served.cancel() == "OrderCancelledEvent"
    assert len(served.reads.asked) == 1
    assert len(served.adapter.calls) == 1
