"""신규 주문의 성공 응답에서 주문 번호를 읽지 못하면 접수 여부 미상으로 끝난다 (#3481).

가짜 세션은 #3415의 테스트 파일에서 가져온다. 세션은 모두 가짜라 외부 주소에 닿지
않는다. 게이트웨이의 사슬은 #3460의 칸과 같은 결과를 내는지 대조한다.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.broker.exceptions import APIError
from ante.broker.fill_scheduler import business_date_kst
from ante.broker.kis import KISDomesticAdapter
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    NotificationEvent,
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderSubmittedEvent,
)
from ante.gateway import APIGateway, RateLimitConfig
from ante.trade.order_tracker import OrderTracker
from ante.treasury import Treasury
from tests.unit._readiness_gate_helpers import make_account, ready_registry
from tests.unit.test_kis_non_object_body import UNKNOWN_PREFIX
from tests.unit.test_kis_undecodable_body import JSON_CT, UNKNOWN, _Session

MARKER = "FAKE-MARKER-3481"
ORGNO = "00950"
READ_FAILED = UNKNOWN_PREFIX + "성공 응답의 주문 번호를 읽지 못했다"
_ABSENT = object()

_BAD_OUTPUTS: list[Any] = [
    {"KRX_FWDG_ORD_ORGNO": ORGNO},
    {"ODNO": "", "KRX_FWDG_ORD_ORGNO": ORGNO},
    {"ODNO": None, "KRX_FWDG_ORD_ORGNO": ORGNO},
    {"ODNO": 1234567, "KRX_FWDG_ORD_ORGNO": ORGNO},
    {"ODNO": 0, "KRX_FWDG_ORD_ORGNO": ORGNO},
    {"ODNO": [MARKER], "KRX_FWDG_ORD_ORGNO": ORGNO},
    {"ODNO": {"v": MARKER}, "KRX_FWDG_ORD_ORGNO": ORGNO},
    {"ODNO": True, "KRX_FWDG_ORD_ORGNO": ORGNO},
    _ABSENT,
    None,
    [MARKER],
    MARKER,
    {},
]
_BAD_IDS = [f"cell{i}" for i in range(len(_BAD_OUTPUTS))]

_ORDERS = [(is_paper, side) for is_paper in (True, False) for side in ("buy", "sell")]
_ORDER_IDS = [f"order{i}" for i in range(len(_ORDERS))]


def _body(output: Any) -> bytes:
    body: dict[str, Any] = {
        "rt_cd": "0",
        "msg_cd": "APBK0013",
        "msg1": "주문 전송 완료 되었습니다.",
        "echo": MARKER,
    }
    if output is not _ABSENT:
        body["output"] = output
    return json.dumps(body, ensure_ascii=False).encode()


def _adapter(body: bytes, *, is_paper: bool = True) -> tuple[Any, _Session]:
    adapter = KISDomesticAdapter(
        config={
            "app_key": "fake-key",
            "app_secret": "fake-secret",
            "account_no": "0000000001",
            "is_paper": is_paper,
        }
    )

    async def _noop() -> None:
        return None

    adapter._ensure_authenticated = _noop  # type: ignore[method-assign]
    adapter._rate_limit_wait = _noop  # type: ignore[method-assign]
    adapter._retry_handler._backoff_base = 0.0
    session = _Session(200, body, JSON_CT)
    adapter._session = session
    return adapter, session


@dataclass(frozen=True)
class Run:
    value: Any
    exc: BaseException | None
    sends: int
    breaker: int
    cache: dict[str, Any]


async def _place(body: bytes, *, is_paper: bool = True, side: str = "buy") -> Run:
    adapter, session = _adapter(body, is_paper=is_paper)
    value: Any = None
    exc: BaseException | None = None
    try:
        value = await adapter.place_order(
            symbol="005930",
            side=side,
            quantity=1.0,
            order_type="limit",
            price=70000.0,
        )
    except Exception as e:
        exc = e
    return Run(
        value,
        exc,
        session.sends,
        adapter.circuit_breaker.failure_count,
        dict(adapter._krx_fwdg_orgno_cache),
    )


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    stack = [exc]
    while stack:
        cur = stack.pop()
        if any(cur is s for s in seen):
            continue
        seen.append(cur)
        stack.extend(e for e in (cur.__cause__, cur.__context__) if e is not None)
    return seen


@pytest.fixture
def _log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG)
    return caplog


class TestUnreadableOrderNumber:
    @pytest.mark.parametrize(("is_paper", "side"), _ORDERS, ids=_ORDER_IDS)
    @pytest.mark.parametrize("output", _BAD_OUTPUTS, ids=_BAD_IDS)
    async def test_ends_as_unknown_after_one_request(
        self, output: Any, is_paper: bool, side: str
    ) -> None:
        got = await _place(_body(output), is_paper=is_paper, side=side)
        assert got.value is None
        assert isinstance(got.exc, APIError)
        assert (
            str(got.exc),
            got.exc.error_code,
            got.exc.status_code,
            got.exc.retryable,
        ) == (READ_FAILED, UNKNOWN, 0, False)
        assert (got.sends, got.breaker) == (1, 0)
        assert got.cache == {}

    @pytest.mark.parametrize("output", _BAD_OUTPUTS, ids=_BAD_IDS)
    async def test_error_carries_no_response_value(
        self, output: Any, _log: pytest.LogCaptureFixture
    ) -> None:
        got = await _place(_body(output))
        assert got.exc is not None
        assert str(got.exc).startswith(UNKNOWN_PREFIX)
        assert got.exc.__cause__ is None
        assert got.exc.__context__ is None
        for link in _chain(got.exc):
            assert MARKER not in str(link)
            assert MARKER not in repr(link)
            assert all(MARKER not in repr(a) for a in link.args)
        assert MARKER not in _log.text

    @pytest.mark.parametrize("output", _BAD_OUTPUTS, ids=_BAD_IDS)
    async def test_records_success_on_breaker(self, output: Any) -> None:
        adapter, _ = _adapter(_body(output))
        adapter.circuit_breaker.record_failure()
        adapter.circuit_breaker.record_failure()
        assert adapter.circuit_breaker.failure_count == 2
        with pytest.raises(APIError):
            await adapter.place_order(
                symbol="005930",
                side="buy",
                quantity=1.0,
                order_type="limit",
                price=70000.0,
            )
        assert adapter.circuit_breaker.failure_count == 0


class TestReadableResponsesUnchanged:
    async def test_normal_success_returns_number_and_caches_orgno(self) -> None:
        got = await _place(_body({"ODNO": "0000001", "KRX_FWDG_ORD_ORGNO": ORGNO}))
        assert got.exc is None
        assert got.value == "0000001"
        assert (got.sends, got.breaker) == (1, 0)
        assert got.cache == {"1": (ORGNO, business_date_kst())}

    async def test_success_without_orgno_returns_number(self) -> None:
        got = await _place(_body({"ODNO": "0000001"}))
        assert got.exc is None
        assert got.value == "0000001"
        assert got.cache == {}

    async def test_blank_number_passes_as_before(self) -> None:
        got = await _place(_body({"ODNO": "   ", "KRX_FWDG_ORD_ORGNO": ORGNO}))
        assert got.exc is None
        assert got.value == "   "
        assert (got.sends, got.breaker) == (1, 0)
        assert got.cache == {"": (ORGNO, business_date_kst())}

    @pytest.mark.parametrize(("is_paper", "side"), _ORDERS, ids=_ORDER_IDS)
    async def test_rejection_unchanged(self, is_paper: bool, side: str) -> None:
        body = json.dumps(
            {"rt_cd": "1", "msg_cd": "APBK0013", "msg1": "가짜 한글 사업 오류"},
            ensure_ascii=False,
        ).encode()
        got = await _place(body, is_paper=is_paper, side=side)
        assert isinstance(got.exc, APIError)
        assert (
            str(got.exc),
            got.exc.error_code,
            got.exc.status_code,
            got.exc.retryable,
            got.sends,
            got.breaker,
        ) == (
            "KIS API Error [APBK0013]: 가짜 한글 사업 오류",
            "APBK0013",
            0,
            False,
            1,
            0,
        )
        assert got.cache == {}


@dataclass
class Chain:
    failed: list[OrderFailedEvent]
    notes: list[NotificationEvent]
    submitted: list[OrderSubmittedEvent]
    sends: int
    budget: tuple[float, float]


async def _gateway_chain(body: bytes, db_path: Path) -> Chain:
    adapter, session = _adapter(body, is_paper=False)
    account_service = AsyncMock()
    account_service.get_broker = AsyncMock(return_value=adapter)
    account_service.get = AsyncMock(return_value=make_account("acc-001"))
    eventbus = EventBus()
    db = Database(str(db_path))
    await db.connect()
    try:
        tracker = OrderTracker(db)
        await tracker.initialize()
        treasury = Treasury(db=db, eventbus=eventbus, account_id="acc-001")
        await treasury.initialize()
        await treasury.set_account_balance(10_000_000.0)
        await treasury.allocate("bot1", 1_000_000.0)
        assert await treasury.reserve_for_order("bot1", "ord1", 500_000.0)
        gw = APIGateway(
            account_service=account_service,
            eventbus=eventbus,
            rate_config=RateLimitConfig(max_requests=100, window_seconds=60),
            order_tracker=tracker,
            runtime_readiness=ready_registry("acc-001"),
        )
        gw.start()
        chain = Chain([], [], [], 0, (0.0, 0.0))
        eventbus.subscribe(OrderFailedEvent, lambda e: chain.failed.append(e))
        eventbus.subscribe(NotificationEvent, lambda e: chain.notes.append(e))
        eventbus.subscribe(OrderSubmittedEvent, lambda e: chain.submitted.append(e))
        await eventbus.publish(
            OrderApprovedEvent(
                account_id="acc-001",
                order_id="ord1",
                bot_id="bot1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=10.0,
                order_type="limit",
                price=50000.0,
                reserved_amount=500_000.0,
            )
        )
        budget = treasury.get_budget("bot1")
        assert budget is not None
        chain.sends = session.sends
        chain.budget = (budget.available, budget.reserved)
        return chain
    finally:
        await db.close()


def _failed_fields(event: OrderFailedEvent) -> dict[str, Any]:
    fields = dataclasses.asdict(event)
    for key in ("event_id", "timestamp", "error_message"):
        fields.pop(key)
    return fields


def _note_head(note: NotificationEvent) -> tuple[str, str, str, str]:
    head, _, _ = note.message.rpartition("\n사유: ")
    return (note.level, note.category, note.title, head)


class TestGatewayChain:
    @pytest.mark.parametrize("output", _BAD_OUTPUTS, ids=_BAD_IDS)
    async def test_same_as_non_object_body_control(
        self, output: Any, tmp_path: Path, _log: pytest.LogCaptureFixture
    ) -> None:
        got = await _gateway_chain(_body(output), tmp_path / "got.db")
        want = await _gateway_chain(b"null", tmp_path / "want.db")
        assert len(want.failed) == 1
        assert want.failed[0].error_code == UNKNOWN
        assert len(got.failed) == 1
        assert _failed_fields(got.failed[0]) == _failed_fields(want.failed[0])
        assert got.failed[0].error_message == READ_FAILED
        assert len(got.notes) == len(want.notes) == 1
        assert _note_head(got.notes[0]) == _note_head(want.notes[0])
        assert MARKER not in got.notes[0].message
        assert got.submitted == want.submitted == []
        assert got.sends == want.sends == 1
        assert got.budget == want.budget == (1_000_000.0, 0.0)
        assert MARKER not in _log.text

    async def test_note_says_unconfirmed_not_unanswered(self, tmp_path: Path) -> None:
        got = await _gateway_chain(_body(_BAD_OUTPUTS[0]), tmp_path / "got.db")
        assert len(got.notes) == 1
        assert got.notes[0].message.split("\n")[2] == (
            "증권사 응답으로 접수 여부를 확인하지 못해 다시 보내지 않았습니다. "
            "증권사의 미체결·당일 주문 내역에서 접수 여부를 확인하세요."
        )
