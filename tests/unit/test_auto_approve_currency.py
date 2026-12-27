"""전결의 한도는 원화의 금액이다 — 원화가 아닌 계좌의 예산 변경은 결재로 간다 (#3924).

판정의 표는 기동이 주입하는 할당의 읽기와 평가기를 그대로 쓰고 자금만 가짜로 둔다.
고치기 전의 판정은 ``old_verdict`` 에 손으로 적는다 — 제품의 함수를 부르지 않는다.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest

from ante.account.models import Account, TradingMode
from ante.approval.auto_approve import AutoApproveEvaluator
from ante.approval.models import ApprovalRequest, ApprovalStatus
from ante.approval.service import ApprovalService
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import ApprovalCreatedEvent, NotificationEvent
from ante.treasury.manager import TreasuryManager

LIMIT = 5_000_000
ACCOUNT = "acc-table"
BOT = "bot-table"
FRESH = "bot-fresh"
BASE = 10_000_000

SETTINGS: dict[str, tuple[bool, int]] = {
    "off": (False, LIMIT),
    "zero": (True, 0),
    "on": (True, LIMIT),
}
ALLOCATIONS: tuple[float | None, ...] = (None, 0.0, float(BASE))
NOT_KRW: tuple[Any, ...] = ("USD", "", "krw", "KRW ", " KRW", None)
DELTAS = (0, 1, LIMIT, LIMIT + 1, -1, -LIMIT, -(LIMIT + 1))


class Cell(NamedTuple):
    """판정의 표의 한 칸. ``allocated`` 가 ``None`` 이면 그 계좌의 자금이 없다."""

    setting: str
    currency: Any
    allocated: float | None
    delta: int

    @property
    def amount(self) -> float:
        return (BASE if self.allocated is None else self.allocated) + self.delta


def cells(*currencies: Any) -> list[Cell]:
    return [
        Cell(*parts)
        for parts in itertools.product(SETTINGS, currencies, ALLOCATIONS, DELTAS)
    ]


def old_verdict(
    enabled: bool, limit: float, allocated: float | None, amount: float
) -> bool:
    """고치기 전의 판정의 사본. 음수의 금액은 요청의 형식에서 거부된다."""
    if amount < 0:
        return False
    return (
        enabled
        and limit > 0
        and allocated is not None
        and abs(amount - allocated) <= limit
    )


class FakeTreasuries:
    """한 계좌의 할당과 통화만 답하는 자금 관리자의 가짜."""

    def __init__(self) -> None:
        self.currency: Any = "KRW"
        self.allocated: float | None = None

    def get(self, account_id: str) -> Any:
        if account_id != ACCOUNT or self.allocated is None:
            raise KeyError(account_id)
        budgets = {BOT: SimpleNamespace(allocated=self.allocated)}
        return SimpleNamespace(currency=self.currency, get_budget=budgets.get)


async def stop_expire(services: Any) -> None:
    task = services.approval_expire_task
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def wired_evaluator(
    tmp: Path, treasuries: Any, enabled: bool, limit: float, **services: Any
) -> AutoApproveEvaluator:
    """기동의 조립(``_init_approval``)이 주입한 평가기. DB와 만료의 태스크는 닫는다."""
    from ante.main import Services, _init_approval

    db = Database(str(tmp / f"wired-{enabled}-{limit}.db"))
    await db.connect()
    s = Services(
        config={
            "approval.auto_approve": {
                "enabled": enabled,
                "rules": {"budget_change_max": limit},
            }
        },
        db=db,
        eventbus=EventBus(),
        treasury_manager=treasuries,
        **services,
    )
    try:
        await _init_approval(s)
        assert s.approval_service is not None
        return s.approval_service._auto_approve
    finally:
        await stop_expire(s)
        await db.close()


async def judge(
    evaluator: AutoApproveEvaluator, treasuries: FakeTreasuries, cell: Cell
) -> bool:
    treasuries.currency = cell.currency
    treasuries.allocated = cell.allocated
    return await evaluator.should_auto_approve(
        "budget_change",
        {"account_id": ACCOUNT, "bot_id": BOT, "amount": cell.amount},
    )


class Table(NamedTuple):
    treasuries: FakeTreasuries
    evaluators: dict[str, AutoApproveEvaluator]

    async def verdicts(self, *currencies: Any) -> dict[Cell, tuple[bool, bool]]:
        """칸마다 (고치기 전의 판정의 사본, 지금의 판정)."""
        return {
            cell: (
                old_verdict(*SETTINGS[cell.setting], cell.allocated, cell.amount),
                await judge(self.evaluators[cell.setting], self.treasuries, cell),
            )
            for cell in cells(*currencies)
        }


@pytest.fixture
async def table(tmp_path: Path) -> AsyncIterator[Table]:
    treasuries = FakeTreasuries()
    yield Table(
        treasuries,
        {
            name: await wired_evaluator(tmp_path, treasuries, enabled, limit)
            for name, (enabled, limit) in SETTINGS.items()
        },
    )


async def test_krw_verdicts_equal_the_old_ones(table: Table) -> None:
    """원화의 계좌의 판정은 고치기 전과 칸마다 같다."""
    verdicts = await table.verdicts("KRW")
    assert len(verdicts) == 63
    assert {c: v for c, v in verdicts.items() if v[0] is not v[1]} == {}
    assert sum(old for old, _ in verdicts.values()) == 8


async def test_other_currencies_are_never_auto_approved(table: Table) -> None:
    """통화가 글자 그대로 ``KRW`` 가 아니면 금액과 무관하게 전결하지 않는다."""
    verdicts = await table.verdicts(*NOT_KRW)
    assert len(verdicts) == 63 * len(NOT_KRW)
    assert [c for c, (_, new) in verdicts.items() if new] == []
    assert sum(old for old, _ in verdicts.values()) == 8 * len(NOT_KRW)


async def test_verdicts_only_move_toward_the_approval(table: Table) -> None:
    """결재에서 전결로 바뀐 칸은 없고, 그 반대로 바뀐 칸은 원화가 아닌 칸뿐이다."""
    verdicts = await table.verdicts("KRW", *NOT_KRW)
    assert [c for c, (old, new) in verdicts.items() if new and not old] == []
    stricter = [c for c, (old, new) in verdicts.items() if old and not new]
    assert len(stricter) == 8 * len(NOT_KRW)
    assert {repr(c.currency) for c in stricter} == {repr(c) for c in NOT_KRW}


async def test_unreadable_currency_is_not_auto_approved(
    table: Table, tmp_path: Path
) -> None:
    """통화를 읽지 못하면 예외 없이 전결하지 않는다."""

    class NoCurrency(FakeTreasuries):
        def get(self, account_id: str) -> Any:
            return SimpleNamespace(get_budget=super().get(account_id).get_budget)

    evaluator = await wired_evaluator(tmp_path, fake := NoCurrency(), True, LIMIT)
    cell = Cell("on", "KRW", float(BASE), 1)
    assert await judge(evaluator, fake, cell) is False
    assert await judge(table.evaluators["on"], table.treasuries, cell) is True


@pytest.mark.parametrize("currency", ["KRW", "USD"])
async def test_types_without_an_amount_ignore_the_currency(
    tmp_path: Path, currency: str
) -> None:
    """봇의 정지와 가상 계좌의 봇의 생성의 전결은 통화와 무관하다."""

    class Accounts:
        async def get(self, account_id: str) -> Account:
            return mock_account(account_id, currency)

    treasuries = FakeTreasuries()
    treasuries.currency = currency
    treasuries.allocated = float(BASE)
    evaluator = await wired_evaluator(
        tmp_path, treasuries, True, LIMIT, account_service=Accounts()
    )
    stop = {"account_id": ACCOUNT, "bot_id": BOT}
    create = {"config": {"account_id": ACCOUNT, "bot_id": FRESH}}
    assert await evaluator.should_auto_approve("bot_stop", stop) is True
    assert await evaluator.should_auto_approve("bot_create", create) is True


# ── 조립: 실제 결재 서비스와 실제 자금 관리자와 실제 DB ─────


def mock_account(account_id: str, currency: str) -> Account:
    return Account(
        account_id=account_id,
        name=account_id,
        exchange="TEST",
        currency=currency,
        trading_mode=TradingMode.VIRTUAL,
        broker_type="mock",
    )


class Bots:
    """봇의 ID가 ``<계좌>-...`` 인 쉬는 봇만 아는 봇 관리자의 가짜."""

    def get_bot(self, bot_id: str) -> Any:
        account_id = bot_id.rsplit("-", 1)[0]
        return SimpleNamespace(
            bot_id=bot_id,
            status="stopped",
            config=SimpleNamespace(account_id=account_id),
        )

    def is_bot_deleting(self, bot_id: str) -> bool:
        return False


class Rig(NamedTuple):
    service: ApprovalService
    treasuries: TreasuryManager
    created: list[ApprovalCreatedEvent]
    notified: list[NotificationEvent]

    def allocated(self, account_id: str, bot_id: str) -> float:
        budget = self.treasuries.get(account_id).get_budget(bot_id)
        return budget.allocated if budget else 0.0

    async def request(
        self, account_id: str, bot_id: str, amount: float
    ) -> ApprovalRequest:
        return await self.service.create(
            type="budget_change",
            requester="agent:dev",
            title="예산 변경",
            params={"account_id": account_id, "bot_id": bot_id, "amount": amount},
        )


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    """전결을 켠 조립: 계좌 ``krw`` 와 ``usd`` 가 같은 숫자의 잔고와 할당을 갖는다."""
    from ante.main import Services, _init_approval

    db = Database(str(tmp_path / "rig.db"))
    await db.connect()
    s = None
    try:
        bus = EventBus()
        manager = TreasuryManager(db=db, eventbus=bus)
        for currency in ("KRW", "USD"):
            account_id = currency.lower()
            made = await manager.create_treasury(mock_account(account_id, currency))
            await made.set_account_balance(100_000_000)
            await made.allocate(f"{account_id}-old", BASE)
        created: list[ApprovalCreatedEvent] = []
        notified: list[NotificationEvent] = []

        async def on_created(event: ApprovalCreatedEvent) -> None:
            created.append(event)

        async def on_notified(event: NotificationEvent) -> None:
            notified.append(event)

        bus.subscribe(ApprovalCreatedEvent, on_created)
        bus.subscribe(NotificationEvent, on_notified)
        s = Services(
            config={
                "approval.auto_approve": {
                    "enabled": True,
                    "rules": {"budget_change_max": LIMIT},
                }
            },
            db=db,
            eventbus=bus,
            treasury_manager=manager,
            bot_manager=Bots(),
        )
        await _init_approval(s)
        assert s.approval_service is not None
        yield Rig(s.approval_service, manager, created, notified)
    finally:
        if s is not None:
            await stop_expire(s)
        await db.close()


CHANGES = [
    pytest.param("old", BASE + 1, id="tiny-increase"),
    pytest.param("old", BASE + LIMIT, id="increase-at-limit"),
    pytest.param("old", BASE - 1, id="tiny-decrease"),
    pytest.param("old", BASE - LIMIT, id="decrease-at-limit"),
    pytest.param("new", 1_000, id="bot-without-record"),
]


@pytest.mark.parametrize(("suffix", "amount"), CHANGES)
async def test_krw_budget_change_is_applied_without_a_user(
    rig: Rig, suffix: str, amount: int
) -> None:
    """원화의 계좌: 한도 안의 예산 변경은 전결되어 할당이 바뀐다."""
    bot_id = f"krw-{suffix}"
    request = await rig.request("krw", bot_id, amount)
    assert request.status == ApprovalStatus.APPROVED
    assert request.resolved_by == "system:auto_approve"
    assert rig.allocated("krw", bot_id) == amount
    assert [e.auto_approved for e in rig.created] == [True]
    asked = [n for n in rig.notified if n.title == "결재 요청"]
    assert [n.message.startswith("[자동 승인] ") for n in asked] == [True]
    assert [n.buttons for n in asked] == [None]


@pytest.mark.parametrize(("suffix", "amount"), CHANGES)
async def test_usd_budget_change_waits_for_the_user(
    rig: Rig, suffix: str, amount: int
) -> None:
    """원화가 아닌 계좌: 같은 숫자의 예산 변경이 결재로 가고, 승인하면 적용된다."""
    bot_id = f"usd-{suffix}"
    before = rig.allocated("usd", bot_id)
    request = await rig.request("usd", bot_id, amount)
    assert request.status == ApprovalStatus.PENDING
    assert request.resolved_by == ""
    assert [h["action"] for h in request.history] == ["created"]
    assert rig.allocated("usd", bot_id) == before
    assert [e.auto_approved for e in rig.created] == [False]
    asked = [n for n in rig.notified if n.title == "결재 요청"]
    assert [n.message.startswith("유형: ") for n in asked] == [True]
    assert [[b["text"] for b in row] for n in asked for row in n.buttons or []] == [
        ["승인", "거절"]
    ]

    approved = await rig.service.approve(request.id, "user")
    assert approved.status == ApprovalStatus.APPROVED
    assert rig.allocated("usd", bot_id) == amount


async def _untouched(rig: Rig, request_id: str, account_id: str, allocated: float):
    """요청이 대기로 저장돼 있고, 승인된 적이 없고, 할당이 그대로다."""
    stored = await rig.service.get(request_id)
    assert stored is not None
    assert stored.status == ApprovalStatus.PENDING
    assert stored.resolved_by == ""
    assert "approved" not in [h["action"] for h in stored.history]
    assert rig.allocated(account_id, f"{account_id}-old") == allocated


@pytest.mark.parametrize("currency", ["", "krw", "KRW "])
async def test_real_treasury_keeps_the_currency_as_stored(
    rig: Rig, currency: str
) -> None:
    """실제 자금은 계좌의 통화를 글자 그대로 갖고, ``KRW`` 가 아니면 결재로 간다."""
    made = await rig.treasuries.create_treasury(mock_account("odd", currency))
    await made.set_account_balance(100_000_000)
    await made.allocate("odd-old", BASE)
    assert made.currency == currency
    request = await rig.request("odd", "odd-old", BASE + 1)
    assert request.status == ApprovalStatus.PENDING
    await _untouched(rig, request.id, "odd", BASE)


@pytest.mark.parametrize(
    ("account_id", "other", "status"),
    [
        ("usd", "krw", ApprovalStatus.PENDING),
        ("krw", "usd", ApprovalStatus.APPROVED),
    ],
)
async def test_judgement_reads_the_account_the_execution_changes(
    rig: Rig, account_id: str, other: str, status: ApprovalStatus
) -> None:
    """판정은 실행이 바꾸는 계좌의 자금을 본다. 요청의 다른 칸의 계좌는 보지 않는다."""
    amount = BASE - LIMIT
    request = await rig.service.create(
        type="budget_change",
        requester="agent:dev",
        title="예산 변경",
        params={
            "account_id": account_id,
            "bot_id": f"{account_id}-old",
            "amount": amount,
            "config": {"account_id": other},
        },
    )
    assert request.status == status
    if status == ApprovalStatus.PENDING:
        await _untouched(rig, request.id, account_id, BASE)
    else:
        assert rig.allocated(account_id, f"{account_id}-old") == amount
    assert rig.allocated(other, f"{other}-old") == BASE


@pytest.mark.parametrize("account_id", ["krw", "usd"])
async def test_zero_amount_is_judged_like_any_other(rig: Rig, account_id: str) -> None:
    """금액 0의 요청도 변경분으로 판정한다. 한도를 넘거나 원화가 아니면 결재로 간다."""
    request = await rig.request(account_id, f"{account_id}-old", 0)
    assert request.status == ApprovalStatus.PENDING
    await _untouched(rig, request.id, account_id, BASE)


@pytest.mark.parametrize("account_id", ["krw", "usd"])
async def test_reopened_and_resumed_requests_stay_pending(
    rig: Rig, account_id: str
) -> None:
    """재상신과 보류의 해제는 대기로 저장된다. 한도 안의 금액으로 고쳐도 같다."""
    bot_id = f"{account_id}-old"
    request = await rig.request(account_id, bot_id, BASE + LIMIT + 1)
    await rig.service.reject(request.id, "user", "가짜 사유")
    within = {"account_id": account_id, "bot_id": bot_id, "amount": BASE + 1}
    reopened = await rig.service.reopen(request.id, "agent:dev", params=within)
    assert reopened.status == ApprovalStatus.PENDING
    await _untouched(rig, request.id, account_id, BASE)

    await rig.service.hold(request.id)
    resumed = await rig.service.resume(request.id)
    assert resumed.status == ApprovalStatus.PENDING
    await _untouched(rig, request.id, account_id, BASE)
