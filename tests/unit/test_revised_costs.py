"""정정한 주문에서 받아들이는 칸의 끝 (#3946, 스펙 18과 08과 10).

``fixtures/revised_again_in_the_app_before.json`` 은 고치기 전의 소스로 잰 칸마다의
(취소로 적혔는데 산 것이 있는지, 증권사에 남은 수량)이다.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.eventbus.events import (
    OrderCancelFailedEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
)
from tests.unit._async_test_utils import until
from tests.unit._leftover_rig import rounds
from tests.unit._revised_rig import PRICE, Applied, Revised, fresh, lost, revised
from tests.unit._stop_limit_rig import COST, LIMIT, NO, Hands, hands, within
from tests.unit.test_kis_order_outcome_unknown import _status

__all__ = ["hands"]

DAY = 24 * 60 * 60.0
APP, OURS = "app", "ours"
ORDERS: dict[str, tuple[str, ...]] = {
    "앱": (APP,),
    "앱, 우리": (APP, OURS),
    "우리, 앱": (OURS, APP),
    "앱, 우리, 앱": (APP, OURS, APP),
}
BEFORE: dict[str, list[Any]] = json.loads(
    (
        Path(__file__).parents[1] / "fixtures" / "revised_again_in_the_app_before.json"
    ).read_text(encoding="utf-8")
)


def _paper(at: Revised, *, paper: bool) -> None:
    at.desk.broker.is_paper = paper
    at.desk.broker.get_positions = AsyncMock(return_value=[])


def _left(at: Revised) -> float:
    return sum(o.left for o in at.exchange.orders.values() if o.open)


def _cells() -> Iterator[tuple[str, bool, tuple[str, ...], bool, float, int, str]]:
    """앱의 일부 정정과 우리의 정정이 겹치는 꼴."""
    for paper, name, answered, part, polls, how in itertools.product(
        (False, True),
        ORDERS,
        (True, False),
        (1.0, 4.0, 9.0),
        (0, 2),
        ("cancel", "stop"),
    ):
        if OURS in ORDERS[name] or answered:
            side = "모의" if paper else "실전"
            key = f"{side}/{name}/{answered}/{part:g}/{polls}/{how}"
            yield key, paper, ORDERS[name], answered, part, polls, how


async def _revise_in_the_app(at: Revised, part: float) -> None:
    number, order = [(n, o) for n, o in at.exchange.orders.items() if o.open][-1]
    if order.left > 1:
        at.exchange.revise(number, "960", min(part, order.left - 1))


async def ends(path: Path, hands: Hands) -> dict[str, list[Any]]:
    """칸마다의 (취소로 적혔는데 산 것이 있는지, 증권사에 남은 수량)."""
    seen: dict[str, list[Any]] = {}
    for key, paper, steps, answered, part, polls, how in _cells():
        async with fresh(path / f"{len(seen)}.db", hands) as at:
            _paper(at, paper=paper)
            await at.submit()
            for step in steps:
                if step == APP:
                    await _revise_in_the_app(at, part)
                    continue
                at.exchange.revisions = [] if answered else [Applied(lost)]
                await at.modify(980.0)
                hands.clock.advance(1.0)
            for _ in range(polls):
                hands.clock.advance(61.0)
                await at.poll()
            if how == "cancel":
                await at.cancel()
            else:
                await at.desk.stop()
                await rounds(at.desk, hands, 8)
            left = _left(at)
            ended = (await at.record()).status == "cancelled"
            seen[key] = [ended and left > 0, left]
    return seen


async def test_a_part_revised_again_in_the_app_is_the_known_cost(
    tmp_path: Path, hands: Hands
) -> None:
    """앱의 몫이 산 채 취소로 적히는 칸은 늘고, 남는 수량이 는 칸은 없다."""
    now = await ends(tmp_path, hands)
    assert now.keys() == BEFORE.keys()
    assert [k for k in now if now[k][1] > BEFORE[k][1]] == []
    assert _count(BEFORE) == {"실전": (12, 776), "모의": (12, 776)}
    assert _count(now) == {"실전": (60, 540), "모의": (48, 604)}
    alone = [k for k in now if "/앱/" in k]
    assert [k for k in alone if now[k] != BEFORE[k]] == []


def _count(cells: dict[str, list[Any]]) -> dict[str, tuple[int, float]]:
    """실전과 모의투자마다 거짓 취소의 칸의 수와 남은 수량의 합."""
    return {
        side: (
            sum(false for k, (false, _) in cells.items() if k.startswith(side)),
            sum(left for k, (_, left) in cells.items() if k.startswith(side)),
        )
        for side in ("실전", "모의")
    }


@pytest.mark.parametrize("paper", [False, True])
async def test_a_later_fill_of_that_part_is_counted_without_a_reservation(
    hands: Hands, paper: bool
) -> None:
    at = await revised(hands)
    _paper(at, paper=paper)
    await at.submit()
    await at.modify()
    moved = at.exchange.revise(next(reversed(at.exchange.orders)), "960", 4.0)
    assert moved is not None
    await at.cancel()
    assert ((await at.record()).status, _left(at)) == ("cancelled", 4.0)
    assert at.desk.reserved() == {}
    at.exchange.fill(4.0, LIMIT, moved)
    await at.poll()
    assert at.filled == await at.traded() == 4.0
    assert at.desk.reserved() == {}


@pytest.mark.parametrize("paper", [False, True])
async def test_a_row_of_the_rest_with_earlier_fills_ends_filled_while_alive(
    hands: Hands, paper: bool
) -> None:
    """새 번호의 행이 잔량만 적으면서 앞의 체결까지 담는다. 정지도 취소하지 않는다."""
    at = await revised(hands)
    _paper(at, paper=paper)
    first = await at.submit()
    at.exchange.fill(5.0, LIMIT, first)
    await at.poll()
    # 부분 체결의 정정은 게이트웨이가 막으므로 앱에서 정정하고 체결로 붙인다
    moved = at.exchange.revise(first)
    assert moved is not None
    at.exchange.orders[moved].row.update(tot_ccld_qty="5", tot_ccld_amt="5000")
    await at.poll()
    assert ((await at.record()).status, at.filled) == ("filled", 10.0)
    sent = len(at.exchange.cancel_bodies)
    await at.desk.stop()
    assert (len(at.exchange.cancel_bodies), _left(at)) == (sent, 5.0)


async def test_a_cancel_sent_without_an_answer_ends_on_the_next_day(
    hands: Hands,
) -> None:
    """물음이 실패한 채의 취소가 됐다. 다시 물어도 산 것이 없어 끝나지 않는다."""
    at = await revised(hands)
    await at.submit()
    at.exchange.revisions = [lost]
    await at.modify()
    at.exchange.asks = [_status(500, "")]
    await at.desk.stop()
    await rounds(at.desk, hands, 30)
    assert at.exchange.asked > 20
    assert ((await at.record()).status, _left(at)) == ("open", 0)
    assert at.desk.reserved() == {at.order_id: COST}
    at.exchange.close()
    hands.clock.advance(DAY)
    await at.poll()
    assert (await at.record()).status == "expired"


@pytest.mark.parametrize(("paper", "until_poll"), [(False, 2), (True, None)])
async def test_the_next_revision_waits_for_the_number(
    tmp_path: Path, hands: Hands, paper: bool, until_poll: int | None
) -> None:
    """들어가지 않은 정정의 답을 잃은 뒤. 실전은 두 폴, 모의투자는 그날 내내다."""
    for polls in range(5):
        async with fresh(tmp_path / f"{polls}.db", hands) as at:
            _paper(at, paper=paper)
            await at.submit()
            at.exchange.revisions = [lost]
            await at.modify()
            for _ in range(polls):
                hands.clock.advance(61.0)
                await at.poll()
            await at.modify(PRICE - 10)
            goes = until_poll is not None and polls >= until_poll
            assert len(at.of(OrderModifyExecutedEvent)) == goes, polls
            reasons = [e.reason for e in at.of(OrderModifyRejectedEvent)]
            assert reasons == ["modify_outcome_unknown"] * (2 - goes), polls


async def test_a_cancel_taken_before_a_refused_revision_stays_open(
    tmp_path: Path, hands: Hands
) -> None:
    """정정이 나가 있는 동안 증권사가 취소를 먼저 받고 정정을 거부했다."""
    for paper in (False, True):
        async with fresh(tmp_path / f"{paper}.db", hands) as at:
            _paper(at, paper=paper)
            await at.submit()
            held, post = asyncio.Event(), at.exchange.post

            class Late:
                """취소가 끝난 뒤에 오는 정정의 답."""

                def __init__(self, answer: Any) -> None:
                    self.answer = answer

                async def __aenter__(self) -> Any:
                    await held.wait()
                    return await self.answer.__aenter__()

                async def __aexit__(self, *args: Any) -> None:
                    await self.answer.__aexit__(*args)

            def late(url: str, headers: Any, json: Any, **_: Any) -> Any:
                answer = post(url, headers, json)
                return Late(answer) if json["RVSE_CNCL_DVSN_CD"] == "01" else answer

            at.exchange.post = late  # type: ignore[method-assign]
            at.exchange.revisions = [NO]
            at.desk.script.modifies = [(at.order_id, PRICE)]
            at.desk.script.step.set()
            await until(lambda: bool(at.exchange.revise_bodies), "정정의 호출")
            with pytest.raises(Exception, match="번호를 모르는"):
                await within(
                    at.desk.gateway.cancel_order(at.order_id, account_id="acc")
                )
            held.set()
            await until(lambda: at.of(OrderModifyRejectedEvent) != [], "정정의 끝")
            await at.desk.stop()
            await rounds(at.desk, hands, 8)
            assert ((await at.record()).status, _left(at)) == ("open", 0)
            assert at.of(OrderCancelFailedEvent)
            at.exchange.close()
            hands.clock.advance(DAY)
            await at.poll()
            assert (await at.record()).status == "expired"


async def test_the_budget_of_a_deleted_bot_waits_for_a_second_delete(
    hands: Hands,
) -> None:
    """만료가 주문을 끝내도 환수는 저절로 돌지 않는다. 삭제를 다시 해야 한다."""
    at = await revised(hands)
    _paper(at, paper=True)
    await at.submit()
    at.exchange.revisions = [lost]
    await at.modify()
    manager = at.desk.manager
    assert manager is not None
    with pytest.raises(Exception, match="bot-a"):
        await within(manager.delete_bot("bot-a"))
    at.exchange.close()
    hands.clock.advance(DAY)
    await at.poll()
    assert (await at.record()).status == "expired"
    await rounds(at.desk, hands, 3)
    budget = at.desk.treasury.get_budget("bot-a")
    assert budget is not None and budget.allocated > 0
    await within(manager.delete_bot("bot-a"))
    budget = at.desk.treasury.get_budget("bot-a")
    assert budget is None or budget.allocated == 0


async def test_a_stop_of_the_poll_waits_for_one_transaction_of_a_slow_database(
    tmp_path: Path, hands: Hands
) -> None:
    """정정하지 않은 주문의 체결도 같다. 취소는 도는 트랜잭션의 끝까지만 미뤄진다."""
    for modified in (False, True):
        async with fresh(tmp_path / f"{modified}.db", hands) as at:
            await at.submit()
            if modified:
                await at.modify()
            at.exchange.fill(4.0)
            writer: Any = at.desk.db._writer
            real, log, begun = writer._execute, list[str](), asyncio.Event()

            async def slow(work: Any, *args: Any, **kwargs: Any) -> Any:
                texts = [one for one in args[:2] if isinstance(one, str)]
                if texts:
                    log.append(texts[0].split()[0])
                    begun.set()
                    await asyncio.sleep(0.01)
                return await real(work, *args, **kwargs)

            writer._execute = slow
            poll = asyncio.create_task(at.desk.poller._poll_and_apply())
            await within(begun.wait())
            before = len(log)
            poll.cancel()
            with pytest.raises(asyncio.CancelledError):
                await within(poll)
            writer._execute = real
            after = log[before:]
            assert after.count("COMMIT") == 1, after
            assert "BEGIN" not in after, after
            assert 2 < len(after) < 12, after
            assert (await at.record()).recorded_filled_qty == 4.0
