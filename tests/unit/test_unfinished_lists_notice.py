"""목록 조회가 끝까지 오지 않을 때와 회복할 때의 알림 (#3933, broker-adapter/17)."""

from __future__ import annotations

import itertools
import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from ante.account.models import Account, TradingMode
from ante.account.service import AccountService
from ante.broker.exceptions import APIError
from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.broker.kis import KISDomesticAdapter
from ante.core import Database, clock
from ante.eventbus import EventBus
from ante.eventbus.events import NotificationEvent
from ante.notification.base import NotificationAdapter, NotificationLevel
from ante.notification.service import NotificationService
from tests.conftest import ManualClock
from tests.unit._async_test_utils import until
from tests.unit._stop_limit_rig import Hands, hands, signal
from tests.unit._unfinished_rig import (
    ACCOUNT,
    CUTS,
    HISTORY,
    HOLDINGS,
    NO_KEYS,
    NOTICE,
    PAGES,
    RECOVERED,
    CutExchange,
    bind,
    cut_hands,
    register,
    services,
)
from tests.unit.kis_pagination_before import ACCOUNT_NO, make_adapter

__all__ = ["hands"]

CUT, WHOLE, OTHER = "cut", "whole", "other"
HOURS = 60 * 60.0


@pytest.fixture
def hand() -> Iterator[ManualClock]:
    made = ManualClock(datetime(2026, 12, 29, 1, 0, tzinfo=UTC))
    with clock.use_clock(made):
        yield made


class Line:
    """어댑터 하나와, 그것이 낸 알림을 받는 버스."""

    def __init__(self, account_id: str = ACCOUNT, bus: EventBus | None = None) -> None:
        self.bus = bus or EventBus()
        self.events: list[NotificationEvent] = []
        self.bus.subscribe(NotificationEvent, self.events.append)
        self.adapter = make_adapter(KISDomesticAdapter)
        self.adapter.bind_account(account_id, self.bus)
        self.asked = 0

    async def ask(
        self, step: str, query: str = "get_order_history"
    ) -> Exception | None:
        """조회 하나를 ``step`` 의 답으로 태운다."""
        self.asked += 1

        async def reply(*_: Any, **__: Any) -> tuple[dict[str, Any], str]:
            if step == OTHER:
                raise APIError("가짜 거부")
            body = {"rt_cd": "0", "output1": [], "output": []}
            return body, "F" if step == CUT else "D"

        self.adapter._request_with_cont = reply  # type: ignore[method-assign]
        try:
            await getattr(self.adapter, query)()
        except Exception as exc:
            return exc
        return None

    def titles(self) -> list[str]:
        return [event.title for event in self.events]


async def test_three_in_a_row_are_told_once_and_the_first_whole_one_ends_it(
    hand: ManualClock,
) -> None:
    """길이 7까지의 모든 열. 성공만 셈을 지우고 다른 실패는 셈을 바꾸지 않는다."""
    wrong = []
    for sequence in itertools.product((CUT, WHOLE, OTHER), repeat=7):
        line = Line()
        count, told = 0, False
        expected: list[list[str]] = []
        seen: list[list[str]] = []
        for step in sequence:
            now: list[str] = []
            if step == CUT:
                count += 1
                if count >= 3 and not told:
                    told = True
                    now = [NOTICE]
            elif step == WHOLE:
                now = [RECOVERED] if told else []
                count, told = 0, False
            before = len(line.events)
            error = await line.ask(step)
            assert (error is None) == (step == WHOLE)
            seen.append(line.titles()[before:])
            expected.append(now)
        if seen != expected:
            wrong.append((sequence, seen))
    assert wrong == []


async def test_it_is_told_again_every_six_hours_while_it_goes_on(
    hand: ManualClock,
) -> None:
    line = Line()
    for _ in range(3):
        await line.ask(CUT)
    hand.advance(6 * HOURS - 1)
    await line.ask(CUT)
    assert line.titles() == [NOTICE]
    hand.advance(1)
    await line.ask(CUT)
    await line.ask(CUT)
    assert line.titles() == [NOTICE] * 2
    await line.ask(WHOLE)
    await line.ask(WHOLE)
    assert line.titles() == [NOTICE] * 2 + [RECOVERED]


@pytest.mark.parametrize(
    ("query", "name", "command", "effect"),
    [
        (
            "get_order_history",
            "체결 내역",
            "order-history",
            "지난 날의 주문이 열린 것으로 남을 수 있습니다. "
            "증권사 앱에서 주문과 체결을 확인하세요.",
        ),
        (
            "get_positions",
            "잔고",
            "positions",
            "받지 못한 종목의 대사가 쉬고 보유의 시세와 평가가 온전하지 않습니다. "
            "증권사 앱에서 보유를 확인하세요.",
        ),
        (
            "get_pending_orders",
            "미체결",
            "order-history",
            "증권사 앱에서 미체결 주문을 확인하세요.",
        ),
    ],
    ids=["history", "holdings", "pending"],
)
async def test_the_alert_says_which_list_what_came_and_what_to_check(
    hand: ManualClock, query: str, name: str, command: str, effect: str
) -> None:
    line = Line()
    errors = [await line.ask(CUT, query) for _ in range(3)]
    await line.ask(WHOLE, query)
    told, ended = line.events
    assert (told.level, told.title, told.category) == ("error", NOTICE, "broker")
    assert told.message == (
        f"계좌 `{ACCOUNT}` · {name} · 이어서 3번\n{errors[-1]}\n{effect}\n"
        f"확인: `ante broker {command} --account {ACCOUNT}`"
    )
    assert "tr_cont=F, 앞의 키 없음, 뒤의 키 없음" in told.message
    assert ACCOUNT_NO not in told.message
    assert (ended.level, ended.title, ended.category) == ("info", RECOVERED, "broker")
    assert ended.message == f"계좌 `{ACCOUNT}` · {name}"


async def test_each_list_is_counted_on_its_own_and_both_reads_of_holdings_together(
    hand: ManualClock,
) -> None:
    line = Line()
    for query in ("get_order_history", "get_positions", "get_pending_orders") * 2:
        await line.ask(CUT, query)
    assert line.titles() == []
    await line.ask(WHOLE, "get_pending_orders")
    await line.ask(CUT, "get_account_positions")
    assert "잔고" in line.events[-1].message
    await line.ask(CUT, "get_order_history")
    assert "체결 내역" in line.events[-1].message
    assert line.titles() == [NOTICE] * 2


async def test_the_history_is_one_list_whatever_the_period(hand: ManualClock) -> None:
    """기간에 따라 거래 코드가 바뀌어도 같은 조회로 센다."""
    line = Line()

    async def reply(*_: Any, **__: Any) -> tuple[dict[str, Any], str]:
        return {"rt_cd": "0"}, "F"

    line.adapter._request_with_cont = reply  # type: ignore[method-assign]
    codes = set()
    for start in ("20261229", "20250101", "20261229"):
        with pytest.raises(APIError) as caught:
            await line.adapter.get_order_history(start, "20261229")
        codes.add(str(caught.value).split("[")[1].split("]")[0])
    assert codes == {"VTTC0081R", "VTSC9215R"}
    assert line.titles() == [NOTICE]


@pytest.mark.parametrize("query", ["get_order_history", "get_positions"])
async def test_a_list_with_a_broken_row_is_counted_by_whether_it_came_whole(
    hand: ManualClock, query: str
) -> None:
    """행이 깨져 해석 오류로 끝나도, 끝까지 오지 않았으면 세고 왔으면 지운다."""
    line = Line()

    async def broken(mark: str) -> None:
        async def reply(*_: Any, **__: Any) -> tuple[dict[str, Any], str]:
            return {"rt_cd": "0", "output1": ["깨진 행"]}, mark

        line.adapter._request_with_cont = reply  # type: ignore[method-assign]
        with pytest.raises(json.JSONDecodeError):
            await getattr(line.adapter, query)()

    for number in range(3):
        assert line.titles() == [], number
        await broken("F")
    assert line.titles() == [NOTICE]
    await broken("D")
    assert line.titles() == [NOTICE, RECOVERED]
    for _ in range(2):
        await line.ask(CUT, query)
    assert line.titles() == [NOTICE, RECOVERED]
    await line.ask(CUT, query)
    assert line.titles() == [NOTICE, RECOVERED, NOTICE]


async def test_a_short_history_asked_by_a_person_clears_the_count_of_the_polls(
    hand: ManualClock,
) -> None:
    """긴 기간은 끝나지 않고 짧은 기간은 끝까지 온다. 둘은 한 조회로 센다."""
    line = Line()

    async def reply(*_: Any, params: Any, **__: Any) -> tuple[dict[str, Any], str]:
        long = params["INQR_STRT_DT"] < "20261229"
        return {"rt_cd": "0", "output1": []}, "F" if long else "D"

    line.adapter._request_with_cont = reply  # type: ignore[method-assign]

    async def poll() -> None:
        with pytest.raises(APIError):
            await line.adapter.get_order_history("20261228", "20261229")

    for _ in range(3):
        await poll()
    assert line.titles() == [NOTICE]
    assert await line.adapter.get_order_history("20261229", "20261229") == []
    assert line.titles() == [NOTICE, RECOVERED]
    for _ in range(2):
        await poll()
    assert line.titles() == [NOTICE, RECOVERED]
    await poll()
    assert line.titles() == [NOTICE, RECOVERED, NOTICE]


async def test_two_accounts_are_counted_apart(hand: ManualClock) -> None:
    bus = EventBus()
    one, other = Line("acc-1", bus), Line("acc-2", bus)
    for _ in range(2):
        await one.ask(CUT)
        await other.ask(CUT)
    assert one.titles() == []
    await other.ask(CUT)
    assert ["acc-2" in event.message for event in one.events] == [True]
    await one.ask(WHOLE)
    assert one.titles() == [NOTICE]


class _FailingBus(EventBus):
    def __init__(self, *failing: int) -> None:
        super().__init__()
        self.failing = failing
        self.tried: list[str] = []

    async def publish(self, event: Any) -> None:
        self.tried.append(event.title)
        if len(self.tried) in self.failing:
            raise RuntimeError("가짜 발행 실패")
        await super().publish(event)


async def test_a_failed_publish_changes_no_answer_and_is_tried_again(
    hand: ManualClock,
) -> None:
    """알림의 발행이 실패해도 조회의 오류와 값은 같고 다음 때에 다시 낸다."""
    bus = _FailingBus(1, 3)
    line = Line(bus=bus)
    errors = [await line.ask(CUT) for _ in range(5)]
    assert {type(error).__name__ for error in errors} == {"IncompleteListError"}
    assert (bus.tried, line.titles()) == ([NOTICE] * 2, [NOTICE])
    assert [await line.ask(WHOLE) for _ in range(3)] == [None] * 3
    assert bus.tried == [NOTICE] * 2 + [RECOVERED] * 2
    assert line.titles() == [NOTICE, RECOVERED]


async def test_an_adapter_without_a_bus_only_writes_the_log(
    hand: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    line = Line()
    line.adapter = make_adapter(KISDomesticAdapter)
    for _ in range(4):
        await line.ask(CUT)
    await line.ask(WHOLE)
    assert line.titles() == []
    assert [NOTICE in r.message for r in caplog.records].count(True) == 1


async def test_a_new_adapter_remembers_nothing(hand: ManualClock) -> None:
    """서버를 다시 띄우면 셈과 알린 기억이 사라지고 회복의 알림도 나지 않는다."""
    line = Line()
    for _ in range(3):
        await line.ask(CUT)
    line.adapter = make_adapter(KISDomesticAdapter)
    line.adapter.bind_account(ACCOUNT, line.bus)
    await line.ask(WHOLE)
    for _ in range(2):
        await line.ask(CUT)
    assert line.titles() == [NOTICE]
    await line.ask(CUT)
    assert line.titles() == [NOTICE] * 2


# ── 기동 ──


@pytest.mark.parametrize("shape", CUTS)
@pytest.mark.parametrize("name", [HISTORY, HOLDINGS])
async def test_a_boot_tells_at_once_and_the_polls_after_it_do_not_repeat(
    hands: Hands, shape: str, name: str
) -> None:
    """따라잡기는 다시 시도하지 않고 바로 알린다. 폴러를 새로 만들어도 기억이 남는다."""
    exchange = cut_hands(hands, is_paper=name == HOLDINGS)
    desk = await hands.boot()
    bind(desk)
    await desk.give(signal("limit"))
    exchange.cut = {name: shape}
    made = services(desk)
    asked = exchange.queries

    assert await register(desk, made) is False
    assert exchange.queries - asked == PAGES.get(shape, 1) + (name == HOLDINGS)
    assert ACCOUNT in made.fill_catch_up_failed_accounts
    assert desk.titles() == [NOTICE]
    assert "이어서 1번" in desk.seen[NotificationEvent][-1].message

    assert await register(desk, made) is False
    for _ in range(3):
        with pytest.raises(APIError):
            await made.fill_schedulers[ACCOUNT]._poll_and_apply()
    assert desk.titles() == [NOTICE]
    exchange.cut = {}
    await made.fill_schedulers[ACCOUNT]._poll_and_apply()
    assert desk.titles() == [NOTICE, RECOVERED]


async def test_a_new_poller_goes_on_counting(hands: Hands) -> None:
    exchange = cut_hands(hands)
    desk = await hands.boot()
    bind(desk)
    await desk.give(signal("limit"))
    exchange.cut = {HISTORY: NO_KEYS}
    for number in range(3):
        assert desk.titles() == [], number
        poller = FillReconcileScheduler(
            broker=desk.broker,
            order_tracker=desk.tracker,
            fill_applier=desk.applier,
            account_id=ACCOUNT,
            eventbus=desk.bus,
        )
        with pytest.raises(APIError):
            await poller._poll_and_apply()
    assert desk.titles() == [NOTICE]


# ── 실제 조립 ──


class _Channel(NotificationAdapter):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    async def send(self, level: NotificationLevel, message: str) -> bool:
        raise AssertionError(message)

    async def send_rich(
        self,
        level: NotificationLevel,
        title: str,
        body: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        self.sent.append((str(level), title, body))
        return True


@pytest.fixture
async def assembled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hand: ManualClock
) -> AsyncIterator[tuple[AccountService, _Channel, CutExchange]]:
    """실제 계좌 서비스와 버스와 알림 서비스. 어댑터의 세션과 인증만 가짜다."""
    exchange = CutExchange()

    async def connect(self: Any) -> None:
        self._session = exchange
        self.is_connected = True

    async def nothing(self: Any) -> None:
        return None

    monkeypatch.setattr(KISDomesticAdapter, "connect", connect)
    monkeypatch.setattr(KISDomesticAdapter, "_ensure_authenticated", nothing)
    monkeypatch.setattr(KISDomesticAdapter, "_rate_limit_wait", nothing)
    db = Database(str(tmp_path / "ante.db"))
    await db.connect()
    bus, channel = EventBus(), _Channel()
    notifier = NotificationService(channel, bus, dedup_window=0.0)
    notifier.subscribe()
    try:
        service = AccountService(db=db, eventbus=bus)
        await service.initialize()
        await service.create(
            Account(
                account_id="acc-1",
                name="acc-1",
                exchange="KRX",
                currency="KRW",
                trading_mode=TradingMode.LIVE,
                broker_type="kis-domestic",
                credentials={
                    "app_key": "fake",
                    "app_secret": "fake",
                    "account_no": "1234567801",
                },
                broker_config={"is_paper": False},
                buy_commission_rate=Decimal("0"),
                sell_commission_rate=Decimal("0"),
            )
        )
        yield service, channel, exchange
    finally:
        await notifier.stop()
        await db.close()


async def _until_sent(channel: _Channel, count: int) -> None:
    await until(
        lambda: len(channel.sent) >= count,
        f"알림 {count}건",
        seconds=10,
        seen=lambda: channel.sent,
    )


async def test_the_adapter_an_account_gets_reaches_the_notification_service(
    assembled: tuple[AccountService, _Channel, CutExchange],
) -> None:
    """처음 만든 어댑터와 다시 연결한 어댑터가 모두 알림 서비스의 줄에 닿는다."""
    service, channel, exchange = assembled
    first = await service.get_broker("acc-1")
    exchange.cut = {HOLDINGS: NO_KEYS}
    for _ in range(3):
        with pytest.raises(APIError):
            await first.get_positions()
    await _until_sent(channel, 1)

    await service._reconnect_broker("acc-1")
    second = await service.get_broker("acc-1")
    assert second is not first
    for _ in range(3):
        with pytest.raises(APIError):
            await second.get_account_positions()
    await _until_sent(channel, 2)
    exchange.cut = {}
    assert await second.get_positions() == []
    await _until_sent(channel, 3)

    assert [(level, title) for level, title, _ in channel.sent] == [
        ("error", NOTICE),
        ("error", NOTICE),
        ("info", RECOVERED),
    ]
    assert all("계좌 `acc-1`" in body for _, _, body in channel.sent)


async def test_the_breaker_of_an_accounts_adapter_reaches_the_notification_service(
    assembled: tuple[AccountService, _Channel, CutExchange],
) -> None:
    """계좌 서비스가 만든 어댑터의 차단기의 열림도 계좌의 이름으로 닿는다(#3951)."""
    service, channel, _ = assembled
    breaker = (await service.get_broker("acc-1")).circuit_breaker
    for _ in range(5):
        breaker.record_failure()
    await _until_sent(channel, 1)
    [(level, title, body)] = channel.sent
    assert (level, title) == ("error", "서킷 브레이커 차단")
    assert "계좌 `acc-1`" in body


def test_the_interval_is_the_shared_one() -> None:
    from ante.core.notice_interval import NOTICE_INTERVAL

    assert timedelta(hours=6) == NOTICE_INTERVAL
