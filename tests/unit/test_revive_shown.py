"""되살린 주문은 그 행이 온전한 목록에 보일 때까지 모르는 주문이다 (#3945 W2).

글은 ``broker-adapter/18`` 의 4.8절이다. 실제 해외 어댑터와 ``mock`` 과 ``test`` 의 칸은
``_unseen_orders.py`` 의 틀 위에서 돈다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from ante.broker.base import HistoryProof
from ante.core.fill_report import Stage
from ante.eventbus.events import OrderCancelEvent
from ante.trade.order_submissions import untracked_reservations
from ante.trade.order_tracker import FillDoubt
from ante.trade.reconciler import PositionReconciler
from tests.unit._fill_verdicts import SAME, SIZE, judged, use
from tests.unit._reservation_table import _copied
from tests.unit._revive_table import (
    OPEN,
    PART,
    WHOLE,
    filled,
    happen,
    happened,
    ledger,
    place,
    wrong,
)
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, within
from tests.unit._unanswered_rig import DAY, World
from tests.unit._unseen_orders import DAY as ONE_DAY
from tests.unit._unseen_orders import (
    LISTED,
    PAPER,
    PLAIN,
    TODAY,
    US,
    Till,
    counter,
    fill_row,
    number,
)
from tests.unit.kis_overseas_orders import ACCT
from tests.unit.test_revive_provisional import _outside
from tests.unit.test_unanswered_books import book

NOT_FOUND = "접수 여부를 모르던 주문을 내역에서 찾지 못해 끝냄"
MISSING_STOP = "스톱지정가가 증권사의 주문 내역에 없음 — 직접 확인 필요"
UNKNOWN = "주문 접수 여부 미상"
LISTS = {"목록을 쓰지 않음": None, "목록을 씀": frozenset[Any]()}


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    async with ledger(tmp_path, "one") as made:
        yield made


@pytest.mark.parametrize("paper", [False, True], ids=["실전", "모의"])
@pytest.mark.parametrize("proofs", LISTS)
@pytest.mark.parametrize(("side", "outside"), [("buy", -8), ("sell", 6)])
async def test_a_revived_order_blocks_until_its_row_is_shown(
    at: World, proofs: str, paper: bool, side: str, outside: int
) -> None:
    """행이 보이거나 보류가 설 때까지 매수의 관문과 대사가 쉰다."""
    at.desk.broker.history_proofs = LISTS[proofs]
    at.desk.broker.is_paper = paper
    use(at.desk, SIZE, 90000.0)
    at.repeat()
    await place(at, "limit", side)
    happen(at, PART)
    _outside(at, outside)
    at.exchange.hidden = {at.number}
    fixer = PositionReconciler(
        trade_service=at.desk.trades,
        eventbus=at.desk.bus,
        order_tracker=at.desk.tracker,
        account_service=at.desk.accounts,
    )
    for _ in range(4):
        at.hands.clock.advance(60.0)
        await at.poll()
        assert await wrong(at) == []
        assert await judged(at.desk, SAME)
        began = fixer.asks(ACCOUNT)
        held = await at.desk.broker.get_account_positions()
        assert not await fixer.reconcile(BOT, held, account_id=ACCOUNT, began=began)
    at.exchange.hidden = set()
    await at.poll()
    assert at.desk.tracker.known_doubt(ACCOUNT, SYMBOL) is None
    assert await book(at) == (14.0 if side == "buy" else 6.0)


@pytest.mark.parametrize("proofs", LISTS)
@pytest.mark.parametrize("polls", [1, 2, 3])
async def test_a_cancel_of_an_order_that_was_not_shown_keeps_the_reservation(
    at: World, proofs: str, polls: int
) -> None:
    """체결이 장부에 들 때까지 예약을 둔다."""
    at.desk.broker.history_proofs = LISTS[proofs]
    await place(at, "limit", "buy")
    happen(at, PART)
    at.exchange.hidden = {at.number}
    for _ in range(polls):
        at.hands.clock.advance(60.0)
        await at.poll()
    await at.desk.stop()
    assert await at.desk.status(at.order_id) == "cancelled"
    assert await wrong(at) == []
    at.exchange.hidden = set()
    for _ in range(2):
        await at.poll()
    assert await filled(at) == 4.0
    assert at.desk.reserved() == {}


async def test_an_unseen_cancelled_order_is_not_dropped_by_the_date_without_a_basis(
    at: World,
) -> None:
    """날짜의 근거가 없으면 날이 지난 것으로도 빼지 않는다. 봇의 삭제가 푼다."""
    at.desk.broker.history_proofs = frozenset()
    await place(at, "limit", "buy")
    happen(at, PART)
    at.exchange.hidden = {at.number}
    await at.poll()
    await at.desk.stop()
    for _ in range(4):
        at.exchange.close()
        at.hands.clock.advance(DAY)
        await at.poll()
        assert await wrong(at) == []
    assert at.desk.manager is not None
    await within(at.desk.manager.remove_bot(BOT))
    await at.poll()
    assert at.desk.tracker.doubts(ACCOUNT) == []


# ── 실제 어댑터 ──

FIRST = number(0)


async def _yes(*_: str) -> bool:
    return True


async def _no(*_: str) -> bool:
    return False


async def _numbered(desk: Till) -> None:
    """번호를 받고도 추적하지 못한 매수. 증권사에는 넷이 체결됐다."""
    desk.tracker._may_revive = _yes
    store = desk.tracker.submissions
    await desk.lose("mine", 10.0)
    store._left["mine"] = replace(store._left["mine"], broker_order_id=FIRST)
    store.finish("mine", alive=True, number=FIRST, told=True)
    desk.orders.rows = [fill_row(FIRST, 10, 4, ord_dt=TODAY)]


def _kinds(desk: Till) -> set[str]:
    """그 주문의 까닭."""
    found = desk.tracker.doubts(ACCT)
    return {d.kind.name for d in found if getattr(d.record, "order_id", "") == "mine"}


MISSING = [(kind, "보이지 않음") for kind in (*LISTED, *PLAIN)]
MISSING += [(kind, "맞지 않아 빠짐") for kind in LISTED]
"맞지 않는 주문을 목록에서 빼는 것은 해외의 어댑터다."


@pytest.mark.parametrize(("kind", "missing"), MISSING)
@pytest.mark.parametrize("cancelled", [False, True], ids=["열림", "취소됨"])
async def test_every_adapter_keeps_the_reason_until_the_row_is_shown(
    tmp_path: Path, kind: str, missing: str, cancelled: bool
) -> None:
    """행이 없거나 어댑터가 맞지 않다고 뺀 동안은 보인 것이 아니다."""
    async with counter(tmp_path / "one.db", kind) as desk:
        await _numbered(desk)
        gone = desk.orders.hidden if missing == "보이지 않음" else desk.orders.broken
        gone.add(FIRST)
        for poll in range(5):
            await desk.go()
            assert await desk.letters() != ""
            assert _kinds(desk), poll
            if cancelled and not poll:
                await desk.tracker.mark_terminal("mine", "cancelled")
        gone.clear()
        await desk.go()
        await desk.go()
        assert _kinds(desk) == set()
        record = await desk.tracker.get("mine")
        assert record is not None and record.recorded_filled_qty == 4.0
        assert await desk.unknown() == ""


@pytest.mark.parametrize("kind", [*LISTED, *PLAIN])
@pytest.mark.parametrize("cancelled", [False, True], ids=["열림", "취소됨"])
async def test_an_order_that_is_never_shown_ends_where_the_day_is_proved(
    tmp_path: Path, kind: str, cancelled: bool
) -> None:
    """되살리지 않은 주문처럼, 근거가 있으면 다음 날 찾지 못해 끝내고 없으면 남는다."""
    async with counter(tmp_path / "one.db", kind) as desk:
        await _numbered(desk)
        desk.orders.hidden.add(FIRST)
        await desk.go()
        if cancelled:
            await desk.tracker.mark_terminal("mine", "cancelled")
        for _ in range(4):
            await desk.go(ONE_DAY)
        ends = kind not in (US, PAPER)
        assert _kinds(desk) == (set() if ends else {"UNANSWERED"})
        assert (NOT_FOUND in desk.titles()) is ends
        desk.tracker._refunded = _yes
        await desk.go()
        assert _kinds(desk) == set()


FACTS = {"없는 주문": None, "열림": 0, "일부 체결": 4, "전부 체결": 10}
WHENS = {"끝내 보이지 않음": 99, "그날 보임": 2, "다음 날 보임": 4}
ENDS = ["만료", "취소됨", "환수", "다시 띄움"]


async def _steps(desk: Till, revived: bool, cell: tuple[str, str, str]) -> list[Any]:
    """때마다의 (막는가, 예약이 묶였는가)와, 그때까지의 알림의 제목."""
    fact, end, when = cell
    await _numbered(desk)
    desk.tracker._may_revive = _yes if revived else _no
    store = desk.tracker.submissions
    await store.save(store._left["mine"])
    done = FACTS[fact]
    desk.orders.rows = [] if done is None else [fill_row(FIRST, 10, done, ord_dt=TODAY)]
    desk.orders.hidden.add(FIRST)
    seen = []
    for step in range(7):
        if step == WHENS[when]:
            desk.orders.hidden.clear()
        await desk.go(60.0 if step < 3 else ONE_DAY)
        if step == 0 and end == "취소됨":
            await desk.tracker.mark_terminal("mine", "cancelled")
        if step == 0 and end == "환수":
            desk.tracker._refunded = _yes
            await desk.tracker.close_held(ACCT, BOT)
        if step == 0 and end == "다시 띄움":
            await desk.reboot()
            desk.tracker._may_revive = _yes if revived else _no
        live = desk.tracker.may_live(ACCT, "mine")
        seen.append((bool(_kinds(desk)), live, set(desk.titles())))
    return seen


@pytest.mark.parametrize("kind", [*LISTED, *PLAIN])
async def test_no_adapter_ends_an_unseen_order_earlier_or_more_quietly(
    tmp_path: Path, kind: str
) -> None:
    """실제 어댑터에서도 행이 보이기 전에는 되살리지 않은 주문과 나란하다.

    되살린 폴은 알리지 않아 알림이 폴 하나까지 늦고, 그 사이에 끝나면 끝의 알림만 난다.
    """
    apart = []
    for i, cell in enumerate(product(FACTS, ENDS, WHENS)):
        sides = []
        for revived in (False, True):
            async with counter(tmp_path / f"{i}-{revived}.db", kind) as desk:
                sides.append(await _steps(desk, revived, cell))
        shown = 99 if FACTS[cell[0]] is None else WHENS[cell[2]]
        told: set[str] = set()
        for at, (plain, own) in enumerate(zip(*sides, strict=True)):
            late, told = told, plain[2]
            quiet = late - own[2] - ({UNKNOWN} if NOT_FOUND in own[2] else set())
            if at < shown and (plain[:2] != own[:2] or quiet):
                apart.append((cell, at, plain, own))
    assert apart == []


# ── 끝나지 않는 막힘이 없다 ──


def _fits(at: World) -> None:
    """맞는 행이다."""


def _less(at: World) -> None:
    at.exchange.orders[at.number].row["ord_qty"] = "7"


def _unread(at: World) -> None:
    at.exchange.orders[at.number].row["tot_ccld_qty"] = "?"


def _next_date(at: World) -> None:
    at.exchange.orders[at.number].row["ord_dt"] = "20261230"


def _no_name(at: World) -> None:
    at.exchange.orders[at.number].row["pdno"] = ""


def _refused(at: World) -> None:
    row = at.exchange.orders[at.number].row
    row.update(rjct_qty="10", tot_ccld_qty="0", tot_ccld_amt="0")
    at.exchange.orders[at.number].open = False


def _gone(at: World) -> None:
    at.exchange.hidden = {at.number}


ROWS = {
    "맞음": _fits,
    "주문 수량이 적음": _less,
    "체결 수량을 모름": _unread,
    "날짜가 다름": _next_date,
    "종목을 모름": _no_name,
    "거부됨": _refused,
    "보이지 않음": _gone,
}
DAYS = 6


async def _days(at: World, how: str, row: str, fact: str, cancelled: bool) -> int:
    """엿새 가운데 그 주문이 매수를 막는 까닭으로 남은 날의 수."""
    if how == "되살리지 않음":
        at.keep_unrevived()
    await place(at, "limit", "buy", tracked=how == "추적됨")
    happen(at, fact)
    ROWS[row](at)
    if cancelled:
        at.exchange.cut = {at.sent_on}
        await at.poll()
        await at.desk.stop()
        at.exchange.cut = set()
    blocked = 0
    for _ in range(DAYS):
        for _ in range(3):
            at.hands.clock.advance(60.0)
            await at.poll()
        blocked += bool(_mine(at))
        at.exchange.close()
        at.hands.clock.advance(DAY)
    return blocked


def _mine(at: World) -> list[Any]:
    found = at.desk.tracker.doubts(ACCOUNT)
    return [d for d in found if getattr(d.record, "order_id", "") == at.order_id]


def _cells() -> list[tuple[str, str, bool]]:
    """있을 수 있는 (행, 사실, 취소됨)."""
    return [
        (row, fact, cancelled)
        for row, fact, cancelled in product(ROWS, (OPEN, PART, WHOLE), (False, True))
        if not (cancelled and fact == WHOLE) and (row != "거부됨" or fact == OPEN)
    ]


HELD_ON = {("주문 수량이 적음", WHOLE), ("날짜가 다름", PART), ("날짜가 다름", WHOLE)}
"목록을 쓰지 않는 어댑터에서, 맞지 않는 체결의 행이 보통의 주문처럼 보류되는 열린 주문."
NOT_ITS_ROW = {"주문 수량이 적음", "날짜가 다름", "종목을 모름", "보이지 않음"}
"날짜의 근거가 없는 계좌에서, 취소된 주문이 봇의 삭제까지 모름으로 남는 행."
UNREADABLE = "체결 수량을 모름"
"그 행 때문에 목록이 온전하지 않다."


@pytest.mark.parametrize("proofs", LISTS)
async def test_no_order_blocks_longer_than_named_and_the_deletion_ends_it(
    tmp_path: Path, proofs: str
) -> None:
    held, endless = set(), set()
    for i, (row, fact, cancelled) in enumerate(_cells()):
        days = {}
        for how in ("되살리지 않음", "되살림"):
            async with ledger(tmp_path, f"{i}-{how}") as at:
                at.desk.broker.history_proofs = LISTS[proofs]
                days[how] = await _days(at, how, row, fact, cancelled)
                if how == "되살리지 않음" or not _mine(at):
                    continue
                assert at.desk.manager is not None
                await within(at.desk.manager.remove_bot(BOT))
                await at.poll()
                assert _mine(at) == [], (row, fact, cancelled)
        more = days["되살림"] - days["되살리지 않음"]
        if cancelled and days["되살림"] == DAYS:
            endless.add(row)
        if more > 0:
            held.add((row, fact))
        assert more <= 0 or not cancelled, (row, fact)
    listed = LISTS[proofs] is not None
    assert endless == (NOT_ITS_ROW | {UNREADABLE} if listed else {UNREADABLE})
    assert held == (set() if listed else HELD_ON)


async def _nothing(_: World) -> None:
    """열린 채 날이 지나 만료된다."""


async def _strategy(at: World) -> None:
    await at.desk.bus.publish(
        OrderCancelEvent(
            account_id=ACCOUNT,
            bot_id=BOT,
            strategy_id="s1",
            order_id=at.order_id,
            reason="test",
        )
    )


@pytest.mark.parametrize(
    ("proofs", "ends"),
    [(None, _nothing), (None, _strategy), (frozenset(HistoryProof), _strategy)],
    ids=["국내, 만료", "국내, 전략의 취소", "근거 있는 목록, 전략의 취소"],
)
async def test_an_order_never_shown_keeps_its_reservation_while_the_bot_runs(
    at: World, proofs: Any, ends: Any
) -> None:
    """체결을 끝내 읽지 못한 주문의 예약은 되살리지 않은 주문보다 이르게 풀지 않는다.

    모름에서 뺄 때는 찾지 못해 끝냈다고 알린다. 예약은 봇의 정지나 정상 종료가 푼다.
    """
    at.desk.broker.history_proofs = proofs
    await place(at, "limit", "buy")
    happen(at, PART)
    at.exchange.hidden = {at.number}
    await at.poll()
    await ends(at)
    before = at.desk.available()
    at.told.clear()
    for _ in range(4):
        at.exchange.close()
        at.hands.clock.advance(DAY)
        for _ in range(2):
            await at.poll()
        assert (at.desk.available(), at.order_id in at.desk.reserved()) == (
            before,
            True,
        )
    assert _mine(at) == []
    assert [n.title for n in at.told if n.title == NOT_FOUND] == [NOT_FOUND]
    at.hands.path = _copied(at)  # 갑자기 죽는다. 정상 종료는 예약을 푼다
    await at.reboot()
    at.desk.broker.history_proofs = proofs
    await at.poll()
    assert at.order_id in at.desk.reserved()
    await at.desk.stop()
    assert at.desk.reserved() == {}
    for _ in range(2):
        await at.poll()
    assert await at.desk.db.fetch_all("SELECT * FROM order_submissions") == []


# ── 찾지 못해 끝낸 뒤와 뒤늦게 온 행 ──

LATE = "찾지 못해 끝낸 주문의 체결이 나타남 — 직접 확인 필요"


async def _ended(at: World, extra: str = "") -> None:
    """행이 보이지 않은 채 다음 날 찾지 못해 끝났다."""
    await place(at, "limit", "buy")
    happen(at, PART)
    at.exchange.hidden = {at.number}
    if extra:
        row = dict(at.exchange.orders[at.number].row)
        at.exchange.extra = [{**row, "odno": "", "pdno": extra}]
    await at.poll()
    at.exchange.close()
    at.hands.clock.advance(DAY)
    at.told.clear()
    await at.poll()
    assert NOT_FOUND in [n.title for n in at.told]
    at.told.clear()


@pytest.mark.parametrize("extra", ["", "000660"], ids=["온전함", "번호 없음"])
async def test_an_ended_order_is_closed_and_its_reservation_is_still_listed(
    at: World, extra: str
) -> None:
    await _ended(at, extra)
    assert await at.desk.status(at.order_id) == "expired"
    listed = (await untracked_reservations(at.desk.db, ACCOUNT))[BOT]
    assert [(o["order_id"], o["state"]) for o in listed] == [(at.order_id, "ended")]


async def test_a_fill_after_the_end_is_told_and_not_booked(at: World) -> None:
    """되살리지 않은 주문처럼, 끝냈다고 알린 뒤에 온 체결은 알리기만 한다."""
    await _ended(at)
    at.exchange.hidden = set()
    for _ in range(3):
        await at.poll()
        at.hands.clock.advance(DAY)
    assert LATE in [n.title for n in at.told]
    assert await filled(at) == 0.0


async def test_an_ended_order_is_not_held_when_its_day_can_not_be_asked(
    at: World,
) -> None:
    await _ended(at)
    at.exchange.down = True  # type: ignore[attr-defined]
    for _ in range(4):
        at.hands.clock.advance(DAY)
        await at.poll()
        assert _mine(at) == []


async def test_a_held_order_is_not_ended_by_the_answer_of_its_day(at: World) -> None:
    """행은 왔는데 체결가를 모른다. 다음 날의 답으로 끝내지 않고, 읽히면 장부에 든다."""
    await place(at, "market", "buy")
    happen(at, PART)
    row = at.exchange.orders[at.number].row
    paid, row["tot_ccld_amt"] = row["tot_ccld_amt"], ""
    await at.poll()
    at.exchange.close()
    at.told.clear()
    for _ in range(2):
        at.hands.clock.advance(DAY)
        await at.poll()
        assert _mine(at) != []
    assert not {NOT_FOUND, LATE} & {n.title for n in at.told}
    row["tot_ccld_amt"] = paid
    await at.poll()
    await at.poll()
    assert await filled(at) == 4.0
    assert _mine(at) == []


async def test_a_row_that_only_the_answer_of_its_day_brings_is_booked(
    at: World,
) -> None:
    """취소된 뒤 감시의 창이 지나, 그 날을 따로 물은 답에만 행이 있다."""
    await place(at, "limit", "buy")
    happen(at, PART)
    at.exchange.down = True  # type: ignore[attr-defined]
    await at.poll()
    await at.desk.stop()
    at.hands.clock.advance(4 * DAY)
    await at.reboot()
    at.exchange.down = False  # type: ignore[attr-defined]
    at.told.clear()
    for _ in range(3):
        await at.poll()
    assert await filled(at) == 4.0
    assert not {NOT_FOUND, LATE} & {n.title for n in at.told}
    assert _mine(at) == []


@pytest.mark.parametrize("more", [0.0, 3.0], ids=["그대로", "답의 뒤에 더 체결됨"])
async def test_a_fill_of_a_cut_list_settles_only_itself_after_a_cancel(
    tmp_path: Path, more: float
) -> None:
    """취소된 뒤에도 체결한 만큼만 정산하고, 나머지는 행이 보인 뒤에 푼다."""
    async with ledger(tmp_path, "one") as at:
        await place(at, "limit", "buy")
        at.exchange.down = True
        await at.poll()
        at.exchange.down = False
        [whole] = at.desk.reserved().values()
        before = at.desk.available()
        happen(at, PART)
        at.exchange.cut = {at.sent_on}
        poller: Any = at.desk.poller
        ask = poller._ask

        async def cancelled(*given: Any, **more_given: Any) -> Any:
            """답을 받은 뒤, 반영하기 앞에 더 체결되고 취소된다."""
            answer = await ask(*given, **more_given)
            poller._ask = ask
            if more:
                at.exchange.fill(more, 995.0, at.number)
            await at.desk.stop()
            return answer

        poller._ask = cancelled
        await at.poll()
        assert await at.desk.status(at.order_id) == "cancelled"
        assert await filled(at) == 4.0
        assert at.desk.tracker.known_doubt(ACCOUNT, SYMBOL) is not None
        assert at.desk.available() == before
        assert 0.0 < at.desk.reserved()[at.order_id] < whole
        at.exchange.cut = set()
        await at.poll()
        assert await filled(at) == 4.0 + more
        assert at.desk.reserved() == {}
        assert at.desk.tracker.known_doubt(ACCOUNT, SYMBOL) is None


async def test_a_cut_answer_of_its_day_does_not_show_the_order(tmp_path: Path) -> None:
    """따로 물은 그 날의 답이 끊겼으면, 그 행이 와도 모름에서 빼지 않는다."""
    async with ledger(tmp_path, "one") as at:
        await place(at, "limit", "buy")
        happen(at, PART)
        at.exchange.hidden = {at.number}
        await at.poll()
        at.exchange.close()
        at.hands.clock.advance(DAY)
        poller: Any = at.desk.poller
        ask = poller._ask

        async def cut(*given: Any, apart: bool = False) -> Any:
            if apart:
                at.exchange.hidden, at.exchange.cut = set(), {at.sent_on}
            return await ask(*given, apart=apart)

        poller._ask = cut
        await at.poll()
        store = at.desk.tracker.submissions
        assert await filled(at) == 4.0
        assert store.unseen(at.order_id) and not store.lost(at.order_id)
        assert at.desk.tracker.known_doubt(ACCOUNT, SYMBOL) is not None


@pytest.mark.parametrize("revived", [False, True], ids=["되살리지 않음", "되살림"])
async def test_the_watch_may_tell_that_an_unseen_stop_limit_is_missing(
    at: World, revived: bool
) -> None:
    """되살린 스톱지정가는 감시도 본다. 더 알릴 뿐 예약과 모름은 그대로다."""
    if not revived:
        at.keep_unrevived()
    await place(at, "stop_limit", "buy")
    at.exchange.hidden = {at.number}
    before = at.desk.reserved()
    at.told.clear()
    for _ in range(5):
        await at.poll()
        assert at.desk.reserved() == before
        assert at.desk.tracker.known_doubt(ACCOUNT, SYMBOL) is FillDoubt.UNANSWERED
    assert (MISSING_STOP in [n.title for n in at.told]) is revived


async def _rival(at: World, *, days: int, tracked: bool, revived: bool) -> list[Any]:
    """행이 보이지 않는 지정가와, 그 ``days`` 일 앞에 낸 같은 종목의 시장가."""
    if not revived:
        at.keep_unrevived()
    at.repeat()
    await place(at, "market", "buy", tracked=tracked)
    happen(at, PART)
    at.hands.clock.advance(days * DAY)
    await place(at, "limit", "buy")
    mine = at.order_id
    at.exchange.hidden = {at.number}
    seen = []
    for step in range(6):
        if step in (2, 4):
            at.exchange.close()
            at.hands.clock.advance(DAY)
        at.told.clear()
        await at.poll()
        store = at.desk.tracker.submissions
        unknown = [o.order_id for o in store.unanswered(ACCOUNT, Stage)]
        ended = [n.title for n in at.told if mine in n.message and n.title == NOT_FOUND]
        seen.append((mine in unknown, at.desk.reserved().get(mine), ended))
    return seen


@pytest.mark.parametrize("days", [0, 1], ids=["같은 날", "앞의 날"])
async def test_an_unseen_order_ends_as_if_its_rival_were_tracked_from_the_start(
    tmp_path: Path, days: int
) -> None:
    """받아들이는 대가다. 다른 주문이 되살아나면 남은 주문의 끝이 앞당겨진다."""
    found = []
    ways = ((True, False), (False, True), (False, False))
    for i, (tracked, revived) in enumerate(ways):
        async with ledger(tmp_path, f"rival-{i}") as at:
            seen = await _rival(at, days=days, tracked=tracked, revived=revived)
            found.append(seen)
    as_tracked, now, before = found
    assert now == as_tracked != before
    assert now[0][0] and not now[-1][0]


# ── 다시 띄운 뒤 ──


@pytest.mark.parametrize("proofs", LISTS)
async def test_a_refunded_order_is_dropped_after_a_restart_without_a_list(
    at: World, proofs: str
) -> None:
    """환수한 뒤 주문을 닫기 앞에 서버가 죽었어도 다음 폴의 앞이 끝낸다."""
    at.desk.broker.history_proofs = LISTS[proofs]
    await place(at, "limit", "buy")
    at.exchange.hidden = {at.number}
    await at.poll()
    tracker: Any = at.desk.tracker

    async def dead(*_: str) -> None:
        return None

    tracker.close_held = dead
    assert at.desk.manager is not None
    await within(at.desk.manager.remove_bot(BOT))
    await at.reboot(bot=False)
    at.desk.broker.history_proofs = LISTS[proofs]
    assert _mine(at)
    at.exchange.down = True  # type: ignore[attr-defined]
    await at.poll()
    assert not [d for d in _mine(at) if d.kind is FillDoubt.UNANSWERED]
    assert await at.desk.status(at.order_id) != "open"


async def _undropped(at: World) -> None:
    """모름에서 뺐는데 행을 지우기 앞이다."""
    store: Any = at.desk.tracker.submissions
    drop = store.drop_seen

    async def dead() -> None:
        return None

    store.drop_seen = dead
    await at.poll()
    store.drop_seen = drop
    at.hands.path = _copied(at)
    assert _mine(at) == []
    assert len(await at.desk.db.fetch_all("SELECT * FROM order_submissions")) == 1


@pytest.mark.parametrize("fact", [OPEN, PART, WHOLE])
@pytest.mark.parametrize("cancelled", [False, True], ids=["열림", "취소됨"])
@pytest.mark.parametrize("days", [0, 1, 5])
async def test_a_reflected_order_is_never_ended_as_not_found(
    at: World, fact: str, cancelled: bool, days: int
) -> None:
    """지우기 앞에 죽고 오래 꺼져 있었어도 그 날의 답에 행이 있으면 끝내지 않는다."""
    await place(at, "limit", "buy")
    happen(at, fact)
    await _undropped(at)
    if cancelled:
        await at.desk.tracker.mark_terminal(at.order_id, "cancelled")
        at.hands.path = _copied(at)
    if days:
        at.exchange.close()
        at.hands.clock.advance(days * DAY)
    await at.reboot()
    at.told.clear()
    for _ in range(3):
        await at.poll()
    assert NOT_FOUND not in [n.title for n in at.told]
    assert _mine(at) == []
    assert await filled(at) == happened(at)


async def test_an_order_filled_before_the_restart_is_not_unread(at: World) -> None:
    """이미 다 체결된 주문의 행은 이력을 묻지 않고 지운다."""
    at.desk.broker.history_proofs = frozenset()
    await place(at, "limit", "buy")
    happen(at, WHOLE)
    await _undropped(at)
    rows = "SELECT * FROM order_submissions"
    at.hands.clock.advance(5 * DAY)
    await at.reboot()
    assert at.desk.tracker.submissions.unanswered(ACCOUNT, Stage) == []
    await at.poll()
    assert await at.desk.db.fetch_all(rows) == []


async def test_a_cancelled_order_read_before_a_long_stop_waits_for_the_deletion(
    at: World,
) -> None:
    """날짜의 근거가 없는 계좌에서 행을 지우기 앞에 죽고 오래 꺼져 있었다.

    되살리지 않은 모르는 주문도 그런 계좌에서는 봇의 삭제가 푼다.
    """
    at.desk.broker.history_proofs = frozenset()
    await place(at, "limit", "buy")
    happen(at, PART)
    at.exchange.cut = {at.sent_on}
    at.exchange.hidden = {at.number}
    await at.poll()
    await at.desk.stop()
    at.exchange.cut, at.exchange.hidden = set(), set()
    await _undropped(at)
    at.hands.clock.advance(5 * DAY)
    await at.reboot()
    at.desk.broker.history_proofs = frozenset()
    await at.poll()
    assert _mine(at)
    assert at.desk.manager is not None
    await within(at.desk.manager.remove_bot(BOT))
    await at.poll()
    assert _mine(at) == []


async def test_a_held_order_is_still_unread_after_a_restart(at: World) -> None:
    """보류는 메모리에 있다. 다시 띄운 뒤 첫 이력의 앞에도 관문과 대사가 쉰다."""
    at.desk.broker.history_proofs = frozenset()
    await place(at, "market", "buy")
    happen(at, PART)
    row = at.exchange.orders[at.number].row
    paid = row["tot_ccld_amt"]
    row["tot_ccld_amt"] = ""
    for _ in range(4):
        await at.poll()
    assert FillDoubt.HELD in {d.kind for d in _mine(at)}
    await at.reboot()
    at.desk.broker.history_proofs = frozenset()
    assert await wrong(at) == []
    row["tot_ccld_amt"] = paid
    for _ in range(2):
        await at.poll()
    assert await filled(at) == 4.0
    assert _mine(at) == []


async def test_an_order_filled_after_its_cancel_is_not_unread_after_a_restart(
    at: World,
) -> None:
    """기동 때 지울 행은 상태가 아니라 체결의 수로 가른다."""
    at.desk.broker.history_proofs = frozenset()
    await place(at, "limit", "buy")
    at.exchange.cut = {at.sent_on}
    await at.poll()
    await at.desk.stop()
    at.exchange.cut = set()
    at.exchange.fill(10.0, 995.0, at.number)
    await _undropped(at)
    assert await at.desk.status(at.order_id) == "cancelled"
    assert await filled(at) == 10.0
    await at.reboot()
    assert at.desk.tracker.submissions.unanswered(ACCOUNT, Stage) == []
