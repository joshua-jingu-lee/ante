"""게이트웨이가 내지 못한 스톱지정가를 까닭마다 사람에게 알린다 (#3867).

규칙 엔진, 자금, 게이트웨이, 스탑 관리자가 실제이고 증권사만 가짜다. 지금의 등록의
실패와, 관리자가 없는 게이트웨이의 제출의 실패를 함께 본다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from ante.account.models import AccountStatus, TradingMode
from ante.broker.exceptions import ORDER_OUTCOME_UNKNOWN, APIError, BrokerError
from ante.core.database import Database
from ante.eventbus.events import (
    Event,
    NotificationEvent,
    OrderApprovedEvent,
    OrderFailedEvent,
)
from tests.conftest import ManualClock
from tests.unit._order_type_chain import ACCT, BOT, SYMBOL, Chain
from tests.unit._readiness_gate_helpers import make_account

TITLE = "스톱지정가를 내지 못함 — 직접 확인 필요"
BLOCKED = "주문 차단: account not_ready"
DELETED = "삭제 중이거나 삭제된 봇의 주문을 내지 않음"
UNKNOWN = "주문 접수 여부 미상"
HOURS = 3600.0
KST = timezone(timedelta(hours=9))


class Refusing:
    """정한 오류로 주문을 거부하는 증권사."""

    def __init__(self) -> None:
        self.error: Exception = APIError("거부", error_code="APBK0919")
        self.asked = 0

    async def place_order(self, **_: Any) -> str:
        self.asked += 1
        raise self.error


@pytest.fixture
async def chain(tmp_path: Path, manual_clock: ManualClock) -> AsyncIterator[Chain]:
    db = Database(str(tmp_path / "chain.db"))
    await db.connect()
    account = make_account(
        ACCT,
        broker_type="kis-domestic",
        trading_mode=TradingMode.LIVE,
        broker_config={"is_paper": False},
    )
    made = Chain(db, account)
    made.broker = Refusing()
    try:
        await made.start()
        yield made
    finally:
        try:
            await made.stops.stop()
            made.gateway.stop()
        finally:
            await db.close()


async def send(made: Chain, side: str = "sell", **over: Any) -> None:
    await made.bus.publish(
        OrderApprovedEvent(
            **{
                "order_id": "ord-1",
                "account_id": ACCT,
                "bot_id": BOT,
                "strategy_id": "st1",
                "symbol": SYMBOL,
                "side": side,
                "quantity": 3.0,
                "order_type": "stop_limit",
                "price": 890.0,
                "stop_price": 900.0,
                "reserved_amount": 0.0,
                **over,
            }
        )
    )


def titles(made: Chain) -> list[str]:
    return [n.title for n in made.seen[NotificationEvent]]


class Gate:
    def refuses(self, bot_id: str, departure: str) -> bool:
        return True


async def _stopped(made: Chain) -> None:
    await made.stops.stop()


async def _suspended(made: Chain) -> None:
    made.account.status = AccountStatus.SUSPENDED


async def _unreadable(made: Chain) -> None:
    async def get(account_id: str) -> Any:
        raise RuntimeError("계좌를 읽지 못함")

    made.gateway._account_service.get = get  # type: ignore[method-assign]


async def _deleting(made: Chain) -> None:
    made.gateway._bot_gate = Gate()  # type: ignore[assignment]


async def _broken(made: Chain) -> None:
    async def register(**_: Any) -> str:
        raise RuntimeError("등록의 가짜 실패")

    made.stops.register = register  # type: ignore[method-assign, assignment]


def _submit(error: Exception) -> Callable[[Chain], Any]:
    async def prepare(made: Chain) -> None:
        made.gateway._stop_order_manager = None
        made.broker.error = error

    return prepare


async def _no_broker(made: Chain) -> None:
    async def get_broker(account_id: str) -> Any:
        raise BrokerError("연결 없음")

    made.gateway._stop_order_manager = None
    made.gateway._account_service.get_broker = get_broker  # type: ignore[method-assign]


async def _submit_suspended(made: Chain) -> None:
    made.gateway._stop_order_manager = None
    await _suspended(made)


async def _submit_unreadable(made: Chain) -> None:
    made.gateway._stop_order_manager = None
    await _unreadable(made)


async def _submit_not_ready(made: Chain) -> None:
    made.gateway._stop_order_manager = None
    made.gateway._runtime_readiness = None


async def _submit_deleting(made: Chain) -> None:
    made.gateway._stop_order_manager = None
    await _deleting(made)


CAUSES = {
    "manager-stopped": (_stopped, "", TITLE),
    "register-raises": (_broken, "", TITLE),
    "suspended": (_suspended, "account_suspended", BLOCKED),
    "unreadable": (_unreadable, "account_status_unavailable", BLOCKED),
    "deleting": (_deleting, "bot_deleted", DELETED),
    "submit-refused": (
        _submit(APIError("거부", error_code="APBK0919")),
        "APBK0919",
        TITLE,
    ),
    "submit-wrong-value": (_submit(BrokerError("값이 틀림")), "", TITLE),
    "submit-no-broker": (_no_broker, "", TITLE),
    "submit-suspended": (_submit_suspended, "account_suspended", BLOCKED),
    "submit-unreadable": (_submit_unreadable, "account_status_unavailable", BLOCKED),
    "submit-not-ready": (_submit_not_ready, "account_not_ready", BLOCKED),
    "submit-deleting": (_submit_deleting, "bot_deleted", DELETED),
    "submit-unknown": (
        _submit(APIError("모름", error_code=ORDER_OUTCOME_UNKNOWN)),
        ORDER_OUTCOME_UNKNOWN,
        UNKNOWN,
    ),
}


@pytest.mark.parametrize("cause", CAUSES)
async def test_each_cause_is_told_once(chain: Chain, cause: str) -> None:
    """실패는 하나이고 알림도 하나다. 있던 알림이 있는 까닭에는 겹쳐 내지 않는다."""
    prepare, code, title = CAUSES[cause]
    await prepare(chain)
    await send(chain)
    (failed,) = chain.seen[OrderFailedEvent]
    assert failed.error_code == code
    assert titles(chain) == [title]


@pytest.mark.parametrize("kind", ["market", "limit"])
async def test_the_other_types_have_no_such_notice(chain: Chain, kind: str) -> None:
    await send(chain, order_type=kind)
    assert chain.broker.asked == 1
    assert len(chain.seen[OrderFailedEvent]) == 1
    assert titles(chain) == []


async def test_a_registered_stop_limit_is_not_told(chain: Chain) -> None:
    await send(chain)
    assert len(chain.stops.active_orders) == 1
    assert titles(chain) == []


@pytest.mark.parametrize(
    ("side", "level", "name", "last"),
    [
        ("sell", "error", "매도", ["손절이 걸리지 않았습니다 — 직접 확인하세요"]),
        ("buy", "warning", "매수", []),
    ],
)
async def test_the_notice_says_what_was_not_placed(
    chain: Chain, side: str, level: str, name: str, last: list[str]
) -> None:
    await _broken(chain)
    order: list[str] = []
    chain.bus.subscribe(OrderFailedEvent, lambda _: order.append("실패"))
    chain.bus.subscribe(NotificationEvent, lambda _: order.append("알림"))
    await send(chain, side)
    (note,) = chain.seen[NotificationEvent]
    assert (note.level, note.title, note.category) == (level, TITLE, "trade")
    assert note.message.splitlines() == [
        f"계좌 `{ACCT}` · 봇 `{BOT}`",
        f"{name} `{SYMBOL}` 3주",
        *last,
        "사유: `등록의 가짜 실패`",
        "같은 주문의 실패는 6시간 동안 다시 알리지 않습니다.",
    ]
    assert order == ["실패", "알림"]


async def test_the_same_failure_is_told_again_after_six_hours(
    chain: Chain, manual_clock: ManualClock
) -> None:
    """날이 바뀌어도 6시간 안이면 다시 알리지 않는다. 실패는 매번 남는다."""
    await _broken(chain)
    manual_clock.advance(11.5 * HOURS)
    for step, told in ((0.0, 1), (1 * HOURS, 1), (5 * HOURS - 1, 1), (1.0, 2)):
        manual_clock.advance(step)
        await send(chain)
        assert titles(chain) == [TITLE] * told
    assert len(chain.seen[OrderFailedEvent]) == 4


async def test_failures_only_at_night_are_all_told_at_night(
    chain: Chain, manual_clock: ManualClock
) -> None:
    """한계: 게이트웨이는 무음을 보지 않는다. 밤에만 실패하면 낮의 발행은 0이다"""
    await _broken(chain)
    at: list[int] = []
    chain.bus.subscribe(
        NotificationEvent, lambda _: at.append(manual_clock.now(KST).hour)
    )
    manual_clock.advance(14 * HOURS)
    for _ in range(5):
        await send(chain)
        await send(chain)
        manual_clock.advance(24 * HOURS)
    assert at == [2] * 5


@pytest.mark.parametrize(
    "other",
    [{"bot_id": "b2"}, {"strategy_id": "s2"}, {"symbol": "000660"}, {"side": "buy"}],
    ids=lambda other: next(iter(other)),
)
async def test_each_part_of_the_order_is_told_on_its_own(
    chain: Chain, other: dict[str, Any]
) -> None:
    await _broken(chain)
    for _ in range(2):
        await send(chain)
        await send(chain, **other)
    assert titles(chain) == [TITLE] * 2


async def test_another_error_code_is_told_on_its_own(chain: Chain) -> None:
    await _submit(APIError("거부", error_code="APBK0919"))(chain)
    await send(chain)
    chain.broker.error = APIError("거부", error_code="APBK0920")
    await send(chain)
    await send(chain)
    assert titles(chain) == [TITLE] * 2


@pytest.mark.parametrize("how", ["raise", "cancel"])
async def test_a_notice_that_was_not_published_is_tried_again(
    chain: Chain, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """알림의 발행이 실패하거나 끊기면 다음 실패에서 다시 낸다."""
    await _broken(chain)
    publish = chain.bus.publish
    entered = asyncio.Event()

    async def stuck(event: Event) -> None:
        if isinstance(event, NotificationEvent):
            entered.set()
            if how == "raise":
                raise RuntimeError("발행의 가짜 실패")
            await asyncio.Event().wait()
        await publish(event)

    with monkeypatch.context() as patch:
        patch.setattr(chain.bus, "publish", stuck)
        work = asyncio.create_task(send(chain))
        try:
            await asyncio.wait_for(entered.wait(), 5)
        finally:
            if how == "cancel":
                work.cancel()
            await asyncio.wait({work}, timeout=5)
    assert work.done()
    assert work.cancelled() == (how == "cancel")
    assert titles(chain) == []

    await send(chain)
    await send(chain)
    assert titles(chain) == [TITLE]
    assert len(chain.seen[OrderFailedEvent]) == 3


async def test_the_failure_is_settled_before_the_notice(chain: Chain) -> None:
    """알림을 내는 동안 그 주문은 이미 제출 중이 아니다."""
    await _submit(APIError("거부", error_code="APBK0919"))(chain)
    pending: list[list[str]] = []
    chain.bus.subscribe(
        NotificationEvent, lambda _: pending.append(chain.gateway.pending_submits(BOT))
    )
    await send(chain)
    assert pending == [[]]
