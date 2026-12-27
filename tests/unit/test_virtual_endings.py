"""가상 실행기의 처리기가 받은 주문은 정해진 끝 하나로 끝난다 (#3905).

갈래마다(``_virtual_ending_rig``) 실행기와 기록의 호출을 처음부터 끝까지 세고 호출
하나하나에서 예외와 취소를 낸다. 실행기가 실제로 기다리는 자리마다 그 태스크를
취소하기도 한다. 칸마다 남은 체결의 재전달까지 돌린 뒤 끝을 센다. 같은 키의 재전달은
같은 끝이다.

기록된 체결은 끊겨도 실패로 끝나지 않는다. 기록되지 않은 주문은 실패 하나로 끝나고
체결도 예약도 남지 않는다. 증권사로 나간 요청은 어느 칸에서도 0이다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.eventbus.ending import Ending
from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
)
from ante.strategy import Signal
from tests.unit._budget_overlap_rig import (
    SYMBOL,
    VIRTUAL,
    Stack,
    ledger_problems,
    within,
)
from tests.unit._virtual_ending_rig import (
    BOT,
    EXECUTOR,
    KINDS,
    PRICE,
    RECORDER,
    SIDES,
    SITUATIONS,
    InjectedError,
    Seen,
    VirtualEnds,
    virtual_ends,
)
from tests.unit.test_virtual_fill_overlap import stopping_by

FAILED = "virtual_execution_failed"
CUT = "virtual_execution_interrupted"
UNRECORDED = "virtual_fill_record_failed"
OVERSOLD = "virtual_insufficient_holdings"
NOT_HANDLED = "virtual_order_not_handled"
AFTER_COMMIT = ("apply_direct_fill: logger.info(",)
"""기록이 커밋된 뒤 기록자 안에서 예외가 나는 자리.

실행기는 기록의 실패로 읽어 실패를 내고, 저장된 체결은 발행자가 다시 낸다. 고치기
전과 같다(``FillApplier`` 는 이 이슈가 바꾸지 않는다).
"""

UNREAL = (" _deliver: ending.settled(",)
UNREAL_CUTS = (*UNREAL, " _deliver: applier.apply_direct_fill(")
"""표지만 낼 수 있는 자리.

끝을 적는 것은 값 하나를 쓰는 것이라 예외를 내지 않고, 기록의 호출에서 올라오는 취소는
기록을 마친 뒤의 것뿐이다. 뒤의 것은 ``contracts/test_order_endings`` 가 잠근다.
"""


@dataclass
class Cell:
    """예외나 취소 하나를 넣은 칸."""

    where: str
    seen: Seen
    cut: bool

    def __str__(self) -> str:
        seen = self.seen
        return (
            f"{self.where}: 체결 {len(seen.fills)}, "
            f"실패 {[f.error_message for f in seen.failures]}, 취소 {seen.cancelled}"
        )


@pytest.fixture
async def made(tmp_path: Path) -> AsyncIterator[VirtualEnds]:
    async with virtual_ends(tmp_path / "ledger.db") as opened:
        yield opened


def _order(made: VirtualEnds, kind: str, side: str, name: str) -> Any:
    event = made.ready(kind, side)
    if name == "oversold":
        return replace(event, side="sell", quantity=1e9)
    SITUATIONS[name](made)
    return event


async def _calls(
    made: VirtualEnds, kind: str, side: str, name: str, error: type[BaseException]
) -> list[Cell]:
    """표지를 단 소스의 호출마다 ``error`` 를 하나씩 낸 칸들."""

    async def once(turn: int | None) -> Seen:
        event = _order(made, kind, side, name)
        with made.marks.raising(turn, error=error):
            return await made.publish(event)

    await once(None)
    path, aside = made.marks.path(), set(made.marks.aside)
    found = []
    for turn, site in enumerate(path):
        if site.function.startswith("_refuse_"):
            break
        unreal = UNREAL_CUTS if error is asyncio.CancelledError else UNREAL
        if turn in aside or any(part in f" {site}" for part in unreal):
            continue
        seen = await once(turn)
        assert made.marks.fired, site
        cut = error is asyncio.CancelledError
        found.append(Cell(f"{kind}/{side}/{name} {site}", seen, cut))
        await made.clear()
    assert found
    return found


async def _waits(
    made: VirtualEnds, kind: str, side: str, name: str, *more: int
) -> list[Cell]:
    """실행기가 기다리는 자리마다(``more`` 만큼 뒤에서도) 취소한 칸들."""

    async def once(*turns: int) -> Seen:
        event = _order(made, kind, side, name)
        with made.cuts.cutting(*turns):
            return await made.publish(event)

    await once()
    found = []
    for turn in range(1, made.cuts.count + 1):
        seen = await once(turn, *(turn + n for n in more))
        found.append(Cell(f"{kind}/{side}/{name} 기다림 {turn}", seen, True))
        await made.clear()
    return found


def _wrong(cells: list[Cell]) -> list[str]:
    """끝이 하나가 아니거나 남은 것이 끝과 맞지 않는 칸."""
    found = []
    for cell in cells:
        seen = cell.seen
        filled = len(seen.fills) == 1
        rows = ["filled"] if filled else ["failed"]
        if (
            seen.ends != 1
            or seen.submits
            or seen.sent
            or seen.cancelled is not cell.cut
            or seen.rows != rows
            or seen.reserved
            or seen.left
            or bool(seen.held) is not filled
        ):
            found.append(str(cell))
    return found


# ── 주입의 표 ──


@pytest.mark.parametrize("error", [InjectedError, asyncio.CancelledError])
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("kind", KINDS)
async def test_a_fault_at_any_call_of_the_executor_ends_the_order_once(
    made: VirtualEnds, kind: str, side: str, error: type[BaseException]
) -> None:
    made.mark(EXECUTOR)
    cells = []
    for name in (*SITUATIONS, "oversold"):
        cells += await _calls(made, kind, side, name, error)
    assert _wrong(cells) == []
    reasons = {f.error_message for c in cells for f in c.seen.failures}
    assert (CUT if error is asyncio.CancelledError else FAILED) in reasons
    assert any(c.seen.fills for c in cells)
    assert made.stack.problems() == []


@pytest.mark.parametrize("side", SIDES)
async def test_a_fault_at_any_call_of_the_recorder_ends_the_order_once(
    made: VirtualEnds, side: str
) -> None:
    made.mark(RECORDER)
    cells = []
    for name in ("ok", "oversold"):
        cells += await _calls(made, "limit", side, name, InjectedError)
    known = [c for c in cells if any(part in c.where for part in AFTER_COMMIT)]
    assert _wrong([c for c in cells if c not in known]) == []
    assert len(known) == 1
    assert [f.error_message for f in known[0].seen.failures] == [UNRECORDED]


@pytest.mark.parametrize("side", SIDES)
async def test_a_cancelled_record_leaves_the_order_as_before(
    made: VirtualEnds, monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    """이벤트 루프가 닫히며 기록의 태스크까지 취소되면 끝이 없다(고치기 전과 같다)."""

    async def cancelled(trade: Any) -> bool:
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    event = made.ready("limit", side)
    monkeypatch.setattr(made.applier, "_record_direct", cancelled)
    seen = await made.publish(event)
    assert (seen.ends, seen.rows, seen.cancelled) == (0, [], True)
    await made.stack.treasury.reclaim_bot_reservations(BOT)
    assert made.stack.treasury.get_reservations(BOT) == {}


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("more", [(), (1,), (2,), (1, 2)], ids=str)
async def test_a_cut_at_any_wait_ends_the_order_once(
    made: VirtualEnds, kind: str, side: str, more: tuple[int, ...]
) -> None:
    """끊긴 뒤 끝을 내는 도중에 다시 끊겨도 같다. 거래의 행은 빠질 수 있다."""
    cells = []
    for name in (*SITUATIONS, "oversold"):
        cells += await _waits(made, kind, side, name, *more)
    if not more:
        assert [str(c) for c in cells if not _whole(c)] == []
    for cell in cells:
        seen = cell.seen
        assert (seen.ends, seen.submits, seen.sent) == (1, 0, 0), cell
        assert seen.cancelled, cell
        assert bool(seen.held) is bool(seen.fills), cell
    assert made.stack.problems() == []


def _whole(cell: Cell) -> bool:
    """끝을 내기 전에 끊긴 칸이면 끝에 맞는 행이 있고 예약이 없다."""
    if any(f.error_message == CUT for f in cell.seen.failures) or cell.seen.fills:
        return not _wrong([cell])
    return cell.seen.ends == 1 and not cell.seen.reserved


# ── 기록과 취소가 겹침 ──


@pytest.mark.parametrize("side", SIDES)
async def test_a_failed_record_cut_on_the_way_keeps_its_own_reason(
    made: VirtualEnds, side: str
) -> None:
    for name, reason in (("unrecorded", UNRECORDED), ("oversold", OVERSOLD)):
        cells = await _waits(made, "limit", side, name)
        assert _wrong(cells[:2]) == []
        assert [c.seen.failures[0].error_message for c in cells[:2]] == [CUT, reason]


@pytest.mark.parametrize("side", SIDES)
async def test_a_recorded_fill_cut_with_a_failed_settlement_is_not_a_failure(
    made: VirtualEnds, monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    """첫 발행의 도중의 취소가 정산의 실패를 원인으로 가져도 이미 기록된 체결이다."""
    settle = made.stack.treasury._settle_fill
    failed = []

    async def broken(event: Any) -> None:
        await asyncio.sleep(0)
        if not failed:
            failed.append(event)
            raise InjectedError("정산의 실패")
        await settle(event)

    monkeypatch.setattr(made.stack.treasury, "_settle_fill", broken)
    event = made.ready("limit", side)
    with made.cuts.cutting(3):
        seen = await made.publish(event)
    assert failed
    assert seen.cancelled
    assert (len(seen.fills), seen.failures) == (1, [])


@pytest.mark.parametrize("name", ["publish_direct", "mark_key_published"])
async def test_a_fault_after_the_record_adds_no_failure(
    made: VirtualEnds, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    async def broken(*_: Any) -> None:
        raise InjectedError("발행의 뒤")

    owner = made.applier if name == "publish_direct" else made.stack.outbox
    event = made.ready()
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, broken)
        seen = await made.publish(event, settle=False)
    assert (seen.failures, seen.rows, seen.cancelled) == ([], ["filled"], False)
    assert seen.left == 1
    made.events.clear()
    await made.stack.publisher.catch_up_once()
    await made.clear()
    assert made.stack.problems() == []


async def test_a_refusal_after_the_end_tells_nothing(made: VirtualEnds) -> None:
    """이미 끝이 정해진 주문의 실패는 이벤트도 계좌 관문의 알림도 내지 않는다."""
    event = made.ready()
    ending = Ending(made.stack.bus, event, OrderApprovedEvent)
    ending.settled()
    made.events.clear()
    await made.executor._fail_order(event, ending, error_message="account_suspended")
    assert made.events == []


async def test_the_same_order_again_ends_with_its_first_fill(
    made: VirtualEnds,
) -> None:
    """새 객체의 두 번째 승인도, 같은 객체의 재발행도 끝을 더하지 않는다."""
    event = made.ready()
    assert len((await made.publish(event)).fills) == 1
    for again in (replace(event), event):
        made.events.clear()
        await made.stack.bus.publish(again)
        assert [type(e).__name__ for e in made.events] == ["OrderApprovedEvent"]
    await made.clear()


async def test_an_order_without_a_recorder_ends_with_one_fill(
    made: VirtualEnds,
) -> None:
    event = made.ready()
    made.executor._fill_applier = None
    seen = await made.publish(event)
    assert (seen.ends, len(seen.fills), seen.rows) == (1, 1, [])


# ── 끝낼 책임 ──


def _live(made: VirtualEnds) -> None:
    made.accounts.over = {"trading_mode": TradingMode.LIVE}


def _virtual(made: VirtualEnds) -> None:
    return None


def _unsure(made: VirtualEnds) -> None:
    made.accounts.fail = True


ACCOUNTS: dict[str, Callable[[VirtualEnds], None]] = {
    "virtual": _virtual,
    "live": _live,
    "unsure": _unsure,
}


def _expected(account: str, registered: bool, reversed_: bool) -> list[str]:
    """끝 하나의 이름이나 사유."""
    if account == "live":
        return ["OrderSubmittedEvent"]
    if account == "unsure":
        return ["account_status_unavailable"]
    if registered and not reversed_:
        return ["OrderFilledEvent"]
    return [NOT_HANDLED]


def _named(seen: Seen) -> list[str]:
    names = ["OrderSubmittedEvent"] * seen.submits
    names += ["OrderFilledEvent"] * len(seen.fills)
    return names + [f.error_message for f in seen.failures]


@pytest.mark.parametrize("reversed_", [False, True], ids=["as_wired", "reversed"])
@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize("account", ACCOUNTS)
async def test_one_handler_ends_each_order_whichever_runs_first(
    made: VirtualEnds, account: str, registered: bool, reversed_: bool
) -> None:
    """두 처리기가 도는 차례를 뒤집어도 끝은 하나이고, 가상 주문은 나가지 않는다."""
    made.listen(40 if reversed_ else 60)
    for side in SIDES:
        event = made.ready("limit", side)
        ACCOUNTS[account](made)
        if not registered:
            made.executor.unregister_bot(BOT)
        seen = await made.publish(event)
        assert _named(seen) == _expected(account, registered, reversed_), side
        assert seen.sent == int(account == "live")
        assert bool(seen.held) is bool(seen.fills)
        await made.clear()


@pytest.mark.parametrize("reversed_", [False, True], ids=["as_wired", "reversed"])
@pytest.mark.parametrize("account", ACCOUNTS)
@pytest.mark.parametrize("cut", [False, True], ids=["fault", "cut"])
async def test_a_fault_in_the_executor_never_fails_a_submitted_order(
    made: VirtualEnds,
    monkeypatch: pytest.MonkeyPatch,
    account: str,
    cut: bool,
    reversed_: bool,
) -> None:
    """실행기가 계좌를 읽다 끊기면 실행기가 끝내고 증권사로는 나가지 않는다."""

    async def broken(account_id: str) -> Any:
        await asyncio.sleep(0)
        raise asyncio.CancelledError if cut else InjectedError("계좌")

    made.listen(40 if reversed_ else 60)
    event = made.ready()
    ACCOUNTS[account](made)
    monkeypatch.setattr(made.executor, "_fetch_account", broken)
    seen = await made.publish(event)
    if reversed_:
        assert _named(seen) == _expected(account, True, True)
        assert not seen.cancelled
    else:
        assert _named(seen) == [CUT if cut else FAILED]
        assert (seen.sent, seen.cancelled, seen.reserved) == (0, cut, 0.0)
    await made.clear()


# ── 정지와 종료 ──


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("how", ["stop", "suspend", "delete", "shutdown"])
async def test_a_stop_while_the_quote_is_awaited_ends_the_order(
    tmp_path: Path, how: str, side: str
) -> None:
    """시세를 기다리던 시장가를 정지의 길이 끊으면 실패 하나이고 예약이 풀린다."""
    path = tmp_path / "ledger.db"
    stack = await Stack(path, VIRTUAL).open(fund=True)
    stack.kind = "market"
    asked = asyncio.Event()

    async def price(symbol: str) -> float:
        return PRICE

    async def quote(symbol: str, *, account_id: str) -> float:
        asked.set()
        await asyncio.Event().wait()
        return PRICE

    stack.treasury.set_order_reserve_price_resolver(price)
    stack.virtual._gateway = SimpleNamespace(  # type: ignore[assignment]
        get_current_price=quote
    )
    ends: list[Any] = []
    for kind in (OrderFailedEvent, OrderFilledEvent):
        stack.bus.subscribe(kind, ends.append, priority=1)
    try:
        await stack.manage()
        stack.desk.signals = [Signal(SYMBOL, side, 1.0, order_type="market")]
        stack.desk.gate.set()
        await within(asked.wait())
        assert len(stack.treasury.get_reservations(BOT)) == int(side == "buy")
        await within(stopping_by(stack, how))
        assert [getattr(e, "error_message", "") for e in ends] == [CUT]
        if how != "shutdown":
            assert stack.treasury.get_reservations(BOT) == {}
            assert stack.problems() == []
    finally:
        try:
            if stack.manager is not None and stack.db._writer is not None:
                await within(stack.manager.stop_all())
        finally:
            await stack.close()
    assert ledger_problems(path) == []
