"""이어지는 「주문 접수 여부 미상」은 봇마다 묶이고 빠지는 주문이 없다 (#3945 W5).

``one_by_one`` 은 묶기 전의 규칙의 사본이다(주문마다 하나, 간격도 주문마다). 임의의
일정을 둘에 똑같이 걸어 폴마다 실린 주문을 견준다.
"""

from __future__ import annotations

import random
import re
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.broker.unanswered_orders import TOLD_AT_ONCE, UnansweredOrders
from ante.core import clock
from ante.core.money import money
from ante.core.notice_interval import NoticeInterval
from ante.eventbus.bus import EventBus
from ante.eventbus.events import NotificationEvent
from ante.instrument.models import Instrument
from ante.instrument.service import InstrumentService
from ante.notification.base import NotificationLevel
from ante.notification.service import NotificationService
from ante.notification.telegram import LEVEL_EMOJI
from ante.trade.order_submissions import OrderSubmissions, Submission
from ante.treasury.manager import TreasuryManager
from tests.conftest import ManualClock
from tests.unit._async_test_utils import until
from tests.unit._reservation_table import UNTRACKED, buy
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    COST,
    TEN,
    Hands,
    signal,
    within,
)
from tests.unit._unanswered_rig import DAY, TITLE, World, world
from tests.unit._unfinished_rig import register, services

HOUR = 3600.0
TELEGRAM_LIMIT = 4096
HELD = "매수의 예약은 적어도 끝이 정해질 때까지 묶입니다."


def _order(number: int, bot: str = BOT, side: str = "buy") -> Submission:
    order_id = f"00000000-0000-4000-8000-{number:012d}"
    return Submission(
        order_id=order_id,
        account_id=ACCOUNT,
        bot_id=bot,
        strategy_id="s1",
        symbol="005930",
        side=side,
        order_type="limit",
        quantity=1.0,
        price=100.0,
        stop_price=None,
        exchange="KRX",
        submitted_at=f"2026-12-29T01:00:00+00:00-{number:06d}",
        submitted_date="20261229",
    )


class Line:
    """제출 기록의 거울과 알림만 실제인 자리. DB는 없다."""

    def __init__(self, orders: list[Submission], currency: str = "KRW") -> None:
        self.store = OrderSubmissions(None)  # type: ignore[arg-type]
        self.told: list[NotificationEvent] = []
        self.broken: set[int] = set()
        self.sends = 0
        self.held = {o.order_id: 100.25 for o in orders if o.side == "buy"}
        for order in orders:
            self.store._left[order.order_id] = order
        tracker: Any = SimpleNamespace(submissions=self.store, is_refunded=self._no)
        treasury: Any = SimpleNamespace(
            currency=currency, get_reservations=lambda _: self.held
        )
        bus: Any = SimpleNamespace(publish=self._publish)
        label = "{}".format
        self.orders = UnansweredOrders(
            ACCOUNT, tracker, bus, lambda s, _: label(s), treasury
        )

    async def _no(self, _: str) -> bool:
        return False

    async def _publish(self, notice: NotificationEvent) -> None:
        self.sends += 1
        if self.sends in self.broken:
            raise RuntimeError("발행의 실패")
        self.told.append(notice)

    async def poll(self) -> list[NotificationEvent]:
        self.told.clear()
        await self.orders.look()
        return list(self.told)

    def carried(self) -> Counter[str]:
        """방금 폴의 알림에 실린 주문과 그 수."""
        texts = "\n".join(n.message for n in self.told)
        return Counter(re.findall(r"· 주문 `([^`]+)` ·", texts))


def one_by_one(notices: NoticeInterval, orders: list[Submission]) -> Counter[str]:
    """묶기 전의 규칙이 이 폴에 알리는 주문."""
    told: Counter[str] = Counter()
    for order in orders:
        with notices.claim((order.order_id,)) as due:
            told[order.order_id] += due
    return +told


@pytest.mark.parametrize("seed", range(20))
async def test_the_orders_told_in_each_poll_are_the_same_as_one_by_one(
    seed: int,
) -> None:
    rng = random.Random(seed)
    manual = ManualClock(TEN)
    with clock.use_clock(manual):
        line, old = Line([]), NoticeInterval()
        most = fewer = 0
        for step in range(60):
            for _ in range(rng.choice((0, 0, 1, 3, 25)) if step < 20 else 0):
                order = _order(len(line.store._left), rng.choice("xyz") * 3)
                line.store._left[order.order_id] = order
                if rng.random() < 0.5:
                    line.store.told(order.order_id)
                    one_by_one(old, [order])
            want = one_by_one(old, line.store.unknown(ACCOUNT))
            told = await line.poll()
            assert line.carried() == want, step
            sizes = [n.message.count("주문번호") for n in told]
            assert all(0 < size <= TOLD_AT_ONCE for size in sizes)
            most, fewer = max(most, *sizes, 0), fewer + sum(want.values()) - len(told)
            manual.advance(rng.choice((60.0, HOUR, 5 * HOUR)))
        assert most == TOLD_AT_ONCE and fewer > 0


@pytest.mark.parametrize("seed", range(10))
async def test_an_order_whose_notice_failed_is_told_in_the_next_poll(
    seed: int,
) -> None:
    """실패한 알림의 주문은 모두 다음 폴에 실리고, 알린 주문은 되풀이되지 않는다."""
    rng = random.Random(seed)
    with clock.use_clock(ManualClock(TEN)):
        orders = [_order(i, rng.choice(("aaa", "bbb"))) for i in range(45)]
        line = Line(orders)
        line.broken = {rng.randint(1, 3), rng.randint(4, 5)}
        await line.poll()
        first = line.carried()
        assert 0 < len(first) < len(orders)
        await line.poll()
        assert first + line.carried() == Counter(o.order_id for o in orders)


async def test_the_orders_of_a_lost_notice_are_silent_until_the_next_interval() -> None:
    """대가: 텔레그램에 닿지 못한 알림의 주문은 함께 다음 간격까지 조용하다."""
    manual = ManualClock(TEN)
    with clock.use_clock(manual):
        line, bus = Line([_order(i) for i in range(3)]), EventBus()
        sent: list[str] = []

        async def send_rich(*, body: str, **_: Any) -> bool:
            sent.append(body)
            return len(sent) > 1

        adapter: Any = SimpleNamespace(send_rich=send_rich)
        service = NotificationService(adapter, bus)
        service.subscribe()
        line.orders._send = bus.publish
        try:
            for passed, count in ((0.0, 1), (6 * HOUR - 1, 1), (1.0, 2)):
                manual.advance(passed)
                await line.orders.look()
                await until(lambda want=count: len(sent) >= want, "전송")
                assert service._drain_task is not None
                await within(service._drain_task)
                assert len(sent) == count, passed
        finally:
            await service.stop()
        assert all(text.count("주문번호") == 3 for text in sent)


@pytest.mark.parametrize(
    ("count", "notices"), [(1, 1), (10, 1), (11, 2), (20, 2), (100, 10)]
)
async def test_many_orders_are_split(count: int, notices: int) -> None:
    with clock.use_clock(ManualClock(TEN)):
        line = Line([_order(i) for i in range(count)])
        told = await line.poll()
        assert len(told) == notices
        assert line.carried() == Counter(line.store._left.keys())
        assert all((n.level, n.title) == ("error", TITLE) for n in told)
        assert await line.poll() == []


NAMES = {
    "짧음": "가나전자",
    **{f"{n}자": "가" * n for n in (64, 120, 200)},
    **{f"{n}자 모두 이스케이프": "_" * n for n in (64, 120, 200)},
    "두 칸짜리 글자 120자": "\N{CHART WITH UPWARDS TREND}" * 120,
    "홀로 한도를 넘음": "가" * 4100,
}
"종목의 이름의 꼴. 끝의 것은 주문마다 하나이던 때에도 넘었다."


def _sent_length(notice: NotificationEvent) -> int:
    """전송하는 글의 길이. 제목의 꾸밈과 억제된 수의 꼬리까지 텔레그램처럼 센다."""
    head = f"{LEVEL_EMOJI[NotificationLevel.ERROR]} *{notice.title}*"
    text = f"{head}\n{notice.message} (999999건 억제됨)"
    return len(text.encode("utf-16-le")) // 2


@pytest.mark.parametrize("count", [1, 2, 10, 11, 25])
@pytest.mark.parametrize("name", NAMES)
async def test_every_notice_fits_in_a_message(name: str, count: int) -> None:
    """실제 표기의 이름이 길면 열보다 적게 싣는다. 빠지거나 겹친 주문은 없다."""
    labels = InstrumentService(None)  # type: ignore[arg-type]
    labels._cache[("0123456789", "KRX")] = Instrument(
        symbol="0123456789", exchange="KRX", name=NAMES[name]
    )
    with clock.use_clock(ManualClock(TEN)):
        orders = [
            replace(
                _order(i, "b" * 30),
                account_id="a" * 30,
                broker_order_id="0" * 20,
                symbol="0123456789",
                quantity=1_000_000.0,
            )
            for i in range(count)
        ]
        line = Line(orders, "USD")
        line.orders._account_id = "a" * 30
        line.orders._label = lambda s, e: labels.format_label(
            s, e or "KRX", markdown=True
        )
        line.held = {o.order_id: 123_456_789_012.25 for o in orders}
        told = await line.poll()
        assert line.carried() == Counter(o.order_id for o in orders)
        if name == "홀로 한도를 넘음":
            assert len(told) == count
            return
        assert max(map(_sent_length, told)) <= TELEGRAM_LIMIT
        if name == "짧음":
            assert len(told) == -(-count // TOLD_AT_ONCE)


async def test_a_batch_that_begins_with_a_sell_still_tells_of_the_buys() -> None:
    """매도가 앞에 온 섞인 묶음에서도 끝의 글에 매수의 예약이 묶인다고 적는다."""
    with clock.use_clock(ManualClock(TEN)):
        [notice] = await Line([_order(0, side="sell"), _order(1)]).poll()
        assert HELD in notice.message.splitlines()[-1]


@pytest.mark.parametrize("currency", ["KRW", "USD"])
async def test_the_held_amount_is_in_the_line_of_its_buy(currency: str) -> None:
    with clock.use_clock(ManualClock(TEN)):
        orders = [_order(0), _order(1, side="sell"), _order(2), _order(3, "other")]
        line = Line(orders, currency)
        del line.held[orders[2].order_id]
        mine, other = [n.message for n in await line.poll()]
        lines = mine.splitlines()
        amount = f"묶인 예약 {money(100.25, currency)}"
        assert [amount in text for text in lines[1:6:2]] == [True, False, False]
        assert HELD in lines[-1]
        assert orders[3].order_id not in mine and amount in other
        [sold] = [n.message for n in await Line([_order(0, side="sell")]).poll()]
        assert "예약" not in sold


# ── 실제 부품 ──


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    manual = Hands(tmp_path / "clock").clock
    with clock.use_clock(manual):
        async with world(tmp_path / "ledger.db", manual) as made:
            made.repeat()
            yield made


async def _lose_two(at: World) -> list[str]:
    ids = []
    for _ in range(2):
        at.exchange.refusals = [TimeoutError]
        ids += await at.desk.give(signal("limit"))
    return ids


async def test_the_first_notices_stay_one_for_each_order(at: World) -> None:
    ids = await _lose_two(at)
    first = [n.message for n in at.told if n.title == TITLE]
    assert [[i in text for i in ids] for text in first] == [
        [True, False],
        [False, True],
    ]
    at.told.clear()
    at.hands.clock.advance(6 * HOUR)
    await at.poll()
    [again] = [n.message for n in at.told if n.title == TITLE]
    assert all(order_id in again for order_id in ids)
    assert again.count(f"묶인 예약 {money(COST, 'KRW')}") == 2


async def test_nothing_of_the_bot_arrives_until_the_next_interval_when_both_are_lost(
    at: World,
) -> None:
    """대가: 처음의 알림과 묶은 알림의 전송이 모두 실패하면 그 봇에 모르는 주문이 있다는
    사실 자체가 다음 간격까지 닿지 않고, 다음 간격에 함께 닿는다."""
    tried: list[str] = []
    arrived: list[str] = []
    down = True

    async def send_rich(*, title: str, body: str, **_: Any) -> bool:
        if title == TITLE:
            tried.append(body)
            if not down:
                arrived.append(body)
        return not down

    adapter: Any = SimpleNamespace(send_rich=send_rich)
    service = NotificationService(adapter, at.desk.bus)
    service.subscribe()

    async def sent(count: int) -> None:
        await until(lambda: len(tried) >= count, "전송")
        assert service._drain_task is not None
        await within(service._drain_task)
        assert len(tried) == count

    try:
        ids = await _lose_two(at)
        await sent(2)
        at.hands.clock.advance(6 * HOUR)
        await at.poll()
        await sent(3)
        down = False
        for passed in (60.0, 6 * HOUR - 61):
            at.hands.clock.advance(passed)
            await at.poll()
            await sent(3)
        assert arrived == []
        at.hands.clock.advance(1.0)
        await at.poll()
        await sent(4)
        [text] = arrived
        assert all(order_id in text for order_id in ids)
    finally:
        await service.stop()


async def test_the_ended_orders_with_a_reservation_are_told_together(
    at: World,
) -> None:
    """끝낸 뒤 예약이 남은 주문과, 마지막 물음을 읽지 못한 주문의 알림도 묶인다."""
    at.keep_unrevived()
    await buy(at, "limit", UNTRACKED, "체결 0")
    real = at.desk.tracker.open

    async def failing(**_: Any) -> None:
        raise OSError("disk I/O error")

    at.desk.tracker.open = failing  # type: ignore[method-assign, assignment]
    await at.desk.give(signal("limit"))
    at.desk.tracker.open = real  # type: ignore[method-assign]
    ids = list(at.desk.reserved())
    at.exchange.close()
    at.hands.clock.advance(DAY)
    await at.poll()
    at.exchange.cut = {at.sent_on}
    for cut, words in ((True, "다시 읽지 못하고"), (False, "예약이 남아 있습니다")):
        if not cut:
            at.exchange.cut = set()
        at.told.clear()
        at.hands.clock.advance(DAY)
        await at.poll()
        [notice] = [n for n in at.told if n.title == TITLE]
        assert len(ids) == 2 and all(i in notice.message for i in ids)
        assert words in notice.message
        assert notice.message.count("묶인 예약") == 2


async def test_the_server_gives_the_poller_its_treasury(at: World) -> None:
    made = services(at.desk)
    made.treasury_manager = at.desk.treasuries
    await within(register(at.desk, made))
    [poller] = made.fill_schedulers.values()
    assert poller._unanswered._treasury is at.desk.treasury
    made.treasury_manager = TreasuryManager(at.desk.db, at.desk.bus)
    await within(register(at.desk, made))
    assert made.fill_schedulers[ACCOUNT]._unanswered._treasury is None
