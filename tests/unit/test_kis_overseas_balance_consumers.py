"""해외의 잔고와 보유를 실제 자금, 규칙, 대사, 메우기, 알림에 태운다 (#3943).

증권사만 가짜(``kis_overseas_wallet``)이고 해외 어댑터, 자금, 규칙 엔진, 대사, 추적기,
DB가 실제다. 해외의 타입은 아직 등록하지 않아 계좌는 국내의 실전 계좌를 빌린다. 스펙
broker-adapter/09의 한계의 문장 가운데 자금에 닿는 것의 짝이 여기 있다.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.broker.exceptions import BrokerError, IncompleteListError
from ante.broker.fill_scheduler import FillReconcileScheduler, business_date_kst
from ante.eventbus import EventBus
from ante.eventbus.events import NotificationEvent
from tests.unit._stop_limit_rig import BOT, COST, TEN, Desk, Hands, hands, signal
from tests.unit._unfinished_rig import (
    ACCOUNT,
    NOTICE,
    RECOVERED,
    books,
    cut_hands,
)
from tests.unit.ipc.test_broker_commands import _Harness
from tests.unit.kis_overseas_replies import holding_row
from tests.unit.kis_overseas_wallet import Wallet
from tests.unit.kis_overseas_wire import Reply
from tests.unit.test_unfinished_lists_consumers import (
    MISMATCH,
    reconciler,
    reconciling,
)

__all__ = ["hands"]

CASH = 1_500_000.0
ERRORS = (BrokerError, json.JSONDecodeError)


def lot(symbol: str, quantity: float, average: float, now: float, loan: str) -> Any:
    """미국 주식의 행 하나. 금액은 수량과 단가에서 셈한다."""
    bought, worth = quantity * average, quantity * now
    return holding_row(
        symbol,
        ovrs_excg_cd={"KO": "NYSE", "SPY": "AMEX"}.get(symbol, "NASD"),
        ovrs_cblc_qty=f"{quantity:g}",
        pchs_avg_pric=f"{average}",
        now_pric2=f"{now}",
        frcr_pchs_amt1=f"{bought}",
        ovrs_stck_evlu_amt=f"{worth}",
        frcr_evlu_pfls_amt=f"{worth - bought}",
        loan_type_cd=loan,
    )


def rows() -> list[Any]:
    """대출로 나뉜 ``KO`` 16주(평단 5, 시세 10)와 외부의 ``AAPL`` 2주."""
    return [
        lot("KO", 4, 8.0, 10.0, "10"),
        lot("AAPL", 2, 100.0, 250.0, "10"),
        lot("KO", 12, 4.0, 10.0, "15"),
    ]


async def opened(hands: Hands, wallet: Wallet) -> Desk:
    """``KO`` 16주를 가진 봇과, 어댑터를 ``wallet`` 에 붙인 계좌."""
    cut_hands(hands)
    desk = await hands.boot()
    await desk.positions.force_update(BOT, "KO", 16.0, 5.0, account_id=ACCOUNT)
    wallet.output["ovrs_ord_psbl_amt"] = f"{CASH}"
    wallet.adapter.token_expires_at = TEN.replace(year=2100)
    wallet.adapter.bind_account(ACCOUNT, desk.bus)
    desk.broker = wallet.adapter
    desk.treasury._sync_interval_seconds = 300
    return desk


async def sync(desk: Desk) -> None:
    await desk.treasury._do_sync(desk.broker, desk.positions)


def money(desk: Desk) -> dict[str, Any]:
    """자금이 든 값. 잔고에서 온 것과 보유와 매수 가능 금액에서 온 것을 가른다."""
    treasury = desk.treasury
    return {
        "balance": (
            treasury.account_balance,
            treasury.unallocated,
            treasury._total_evaluation,
            treasury._purchase_amount,
            treasury._eval_amount,
            treasury._total_profit_loss,
        ),
        "rest": (
            treasury._purchasable_amount,
            treasury._external_purchase_amount,
            treasury._external_eval_amount,
            treasury.get_synced_price("KO"),
            treasury.get_synced_price("AAPL"),
            treasury.last_synced_at,
        ),
    }


# ── 자금과 규칙의 입력 ──────────────────────────────────────────────────────


async def test_the_sync_and_the_rules_read_the_dollars(hands: Hands) -> None:
    desk = await opened(hands, Wallet(rows()))
    await desk.treasury.set_account_balance(CASH)
    held = desk.treasury._held_by_bots()
    await sync(desk)

    treasury = desk.treasury
    assert treasury.account_balance == CASH
    assert treasury.unallocated == CASH - held
    assert treasury._purchasable_amount == CASH
    summary = treasury.get_summary()
    assert summary["total_evaluation"] == CASH + 160.0 + 500.0
    assert summary["purchase_amount"] == 80.0 + 200.0
    assert summary["total_profit_loss"] == 80.0 + 300.0
    assert summary["external_purchase_amount"] == 200.0
    assert summary["external_eval_amount"] == 500.0
    assert treasury.get_synced_price("KO") == (10.0, None)
    assert treasury.get_synced_price("AAPL") == (250.0, None)

    asked, failure = await desk.engine._query_treasury_data(BOT, TEN.date())
    assert failure is None
    assert (asked["total_asset"], asked["total_exposure"]) == (CASH + 660.0, 160.0)
    assert asked["total_pnl"] == 380.0
    held_now = await desk.trades.get_positions(BOT, account_id=ACCOUNT)
    assert desk.engine._value_holdings(held_now, "SPY", None) == (80.0, None)


async def test_a_waiting_buy_taken_from_the_cash_narrows_the_unallocated(
    hands: Hands,
) -> None:
    """미체결의 매수가 현금에서 미리 빠지면 미할당이 그만큼 더 작다."""
    cut_hands(hands)
    desk = await hands.boot()
    await desk.give(signal("limit"))
    assert desk.treasury._held_by_bots() == pytest.approx(1_000_000.0)
    assert sum(desk.reserved().values()) == COST
    found = []
    for cash in (CASH, CASH - COST):
        wallet = Wallet()
        wallet.adapter.token_expires_at = TEN.replace(year=2100)
        wallet.output["ovrs_ord_psbl_amt"] = f"{cash}"
        desk.broker = wallet.adapter
        await sync(desk)
        assert desk.treasury.account_balance == cash
        found.append(desk.treasury.unallocated)
    assert found == pytest.approx([500_000.0, 500_000.0 - COST])


async def test_zero_cash_keeps_the_unallocated(hands: Hands) -> None:
    """현금이 0으로 읽히면 자금은 앞의 미할당을 유지한다. 음수는 그대로 받는다.

    지수 표기의 아주 작은 현금도 0으로 읽혀 같다.
    """
    wallet = Wallet(rows())
    desk = await opened(hands, wallet)
    await sync(desk)
    held, before = desk.treasury._held_by_bots(), desk.treasury.unallocated
    assert before == CASH - held
    for zero in ("0", "0.00", "1e-400"):
        wallet.output["ovrs_ord_psbl_amt"] = zero
        await sync(desk)
        assert desk.treasury.unallocated == before
        assert desk.treasury.account_balance == before + held
        assert desk.treasury._total_evaluation == 660.0
    wallet.output["ovrs_ord_psbl_amt"] = "-5"
    await sync(desk)
    assert desk.treasury.unallocated == -5.0 - held


async def test_a_failed_request_changes_nothing_it_did_not_bring(
    hands: Hands,
) -> None:
    """동기화의 여섯 요청. 잔고의 셋이면 그대로, 그 뒤면 잔고의 값만 새 값이다."""
    wallet = Wallet(rows())
    desk = await opened(hands, wallet)
    await sync(desk)
    failures = (
        Reply(error=TimeoutError()),
        Reply.of({"rt_cd": "1", "msg_cd": "FAKE0001"}),
        Reply.of({"rt_cd": "0", "output": 1, "output1": 1}),
    )
    for at, reply in itertools.product(range(1, 7), failures):
        wallet.failures, wallet.rows = {}, rows()
        wallet.output["ovrs_ord_psbl_amt"] = f"{CASH}"
        await sync(desk)
        before, ledger = money(desk), await books(desk)
        wallet.rows = [lot("KO", 16, 5.0, 20.0, "10")]
        wallet.output["ovrs_ord_psbl_amt"] = f"{CASH - 7}"
        wallet.again()
        wallet.failures = {at: reply}
        with pytest.raises(ERRORS):
            await sync(desk)
        assert len(wallet.asked) == at
        after = money(desk)
        assert await books(desk) == ledger
        assert after["rest"][1:] == before["rest"][1:]
        if at <= 3:
            assert after == before
            continue
        held = desk.treasury._held_by_bots()
        assert after["balance"] == (
            CASH - 7,
            CASH - 7 - held,
            CASH - 7 + 320.0,
            80.0,
            320.0,
            240.0,
        )
        assert after["rest"][0] == (CASH if at < 6 else CASH - 7)


# ── 온전하지 않은 보유 ──────────────────────────────────────────────────────

BACK = {"ctx_area_nk200": "2"}
UNFINISHED: dict[str, tuple[dict[str, Any], str | None]] = {
    "no key": ({"output1": rows()}, "F"),
    "the last page": ({"output1": rows()[1:2], **BACK}, "M"),
    "a key that is not text": ({"output1": rows(), "ctx_area_nk200": [2]}, "F"),
    "a key without a mark": ({"output1": rows(), **BACK}, None),
    "a full page": (
        {"output1": [*rows(), *[holding_row(ovrs_cblc_qty="0")] * 97]},
        None,
    ),
    "no place": ({}, "D"),
    "an empty object": ({"output1": {}}, "D"),
}
"끝까지 받지 못한 꼴. ``a full page`` 는 버리는 행으로 채운다."
REFUSED_ROWS: dict[str, list[Any]] = {
    "another spelling": [holding_row("K/O"), lot("AAPL", 2, 100.0, 250.0, "10")],
    "a lower case": [holding_row("ko")],
    "the same row twice": [lot("KO", 16, 5.0, 10.0, "10")] * 2,
    "no quantity": [{**lot("KO", 16, 5.0, 10.0, "10"), "ovrs_cblc_qty": ""}],
    "a negative quantity": [{**rows()[0], "ovrs_cblc_qty": "-4"}],
    "a short position": [lot("KO", 16, 5.0, 10.0, "07")],
    "another currency": [{**rows()[0], "tr_crcy_cd": "HKD"}],
}


def _spoiled(wallet: Wallet) -> list[tuple[str, Callable[[], None]]]:
    """보유가 값이 되지 못하는 모든 꼴과 그것을 거는 함수."""

    def paged(body: dict[str, Any], mark: str | None) -> Callable[[], None]:
        def put() -> None:
            wallet.pages = lambda exchange, key: (body, mark)

        return put

    return [
        *[(name, paged(*shape)) for name, shape in UNFINISHED.items()],
        *[
            (name, paged({"output1": given}, "D"))
            for name, given in REFUSED_ROWS.items()
        ],
    ]


async def test_holdings_that_are_not_values_correct_nothing(hands: Hands) -> None:
    """대사의 주기와 수동과 ``--fix`` 에서 포지션의 보정과 불일치의 알림이 0이다."""
    wallet = Wallet(rows())
    desk = await opened(hands, wallet)
    del wallet.rows[1]
    scheduler = reconciling(desk)
    harness = _Harness(
        bots=[{"bot_id": BOT, "account_id": ACCOUNT}],
        reconciler=reconciler(desk),  # type: ignore[arg-type]
    )
    harness.account.get_broker = AsyncMock(return_value=desk.broker)

    async def reconciled(fix: bool) -> dict[str, Any]:
        return dict(
            await harness.send("broker.reconcile", {"account_id": ACCOUNT, "fix": fix})
        )

    before = await books(desk)
    assert await scheduler.run_once() == []
    answer = await reconciled(True)
    assert answer["result"]["match"] is True
    assert answer["result"]["corrections"] == 0
    assert await books(desk) == before
    assert desk.titles() == []

    for name, spoil in _spoiled(wallet):
        spoil()
        assert await scheduler.run_once() == [], name
        for fix in (False, True):
            assert (await reconciled(fix))["status"] == "error", name
        assert await books(desk) == before, name
    assert MISMATCH not in desk.titles()

    wallet.pages, wallet.rows = None, [lot("AAPL", 2, 100.0, 250.0, "10")]
    corrected = await scheduler.run_once()
    assert {(c["symbol"], c["new_quantity"]) for c in corrected} >= {("KO", 0)}
    assert MISMATCH in desk.titles()


async def test_holdings_that_are_not_values_leave_the_unallocated(
    hands: Hands,
) -> None:
    """잔고를 읽지 못한 회에는 자금의 값이 하나도 바뀌지 않는다."""
    wallet = Wallet(rows())
    desk = await opened(hands, wallet)
    await sync(desk)
    before, ledger = money(desk), await books(desk)
    wallet.output["ovrs_ord_psbl_amt"] = f"{CASH - 7}"
    for name, spoil in _spoiled(wallet):
        spoil()
        with pytest.raises(ERRORS):
            await sync(desk)
        assert money(desk) == before, name
        assert await books(desk) == ledger, name


async def test_an_unfinished_list_after_the_balance_only_values(hands: Hands) -> None:
    """잔고가 온 뒤 보유가 끝까지 오지 않으면 받은 행으로 평가만 고친다(#3933)."""
    wallet = Wallet(rows())
    desk = await opened(hands, wallet)
    await sync(desk)
    synced_at, ledger = desk.treasury.last_synced_at, await books(desk)
    wallet.again()
    changed = [lot("AAPL", 2, 100.0, 300.0, "10"), *rows()[::2]]
    wallet.failures = {6: Reply.of({"rt_cd": "0", "output1": changed}, tr_cont="F")}
    with pytest.raises(IncompleteListError):
        await sync(desk)
    treasury = desk.treasury
    assert treasury._external_eval_amount == 600.0
    assert treasury._external_purchase_amount == 200.0
    assert treasury.get_synced_price("AAPL") == (300.0, None)
    assert treasury.get_synced_price("KO") == (10.0, None)
    assert treasury.last_synced_at == synced_at
    assert treasury.unallocated == CASH - treasury._held_by_bots()
    assert await books(desk) == ledger


# ── 모의의 메우기 ───────────────────────────────────────────────────────────


async def test_the_fallback_sees_the_three_exchanges(hands: Hands) -> None:
    """둘째 거래소의 보유로 메우고, 그 거래소가 답하지 못하면 메우지 않는다."""
    wallet = Wallet(is_paper=True)
    desk = await opened(hands, wallet)
    await desk.tracker.open(
        order_id="order-1",
        account_id=ACCOUNT,
        bot_id=BOT,
        strategy_id="s1",
        broker_order_id="0000000777",
        symbol="KO",
        side="buy",
        order_type="limit",
        ordered_qty=4.0,
        submitted_date=business_date_kst(TEN),
        order_price=8.0,
        exchange="KRX",
    )
    poller = FillReconcileScheduler(
        broker=wallet.adapter,
        order_tracker=desk.tracker,
        fill_applier=desk.applier,
        account_id=ACCOUNT,
        trade_service=desk.trades,
        eventbus=desk.bus,
    )
    wallet.rows = [lot("SPY", 1, 1.0, 1.0, "10"), lot("KO", 4, 8.0, 10.0, "10")]
    wallet.rows += [lot("KO", 16, 4.25, 10.0, "15")]
    unfinished = Reply.of({"rt_cd": "0", "output1": wallet.of("NYSE")}, tr_cont="F")
    for reply in (Reply(error=TimeoutError()), unfinished):
        wallet.again()
        wallet.failures = {2: reply}
        with pytest.raises(BrokerError):
            await poller._apply_position_fallback()
        assert await desk.status("order-1") == "open"
    wallet.failures = {}
    assert await poller._apply_position_fallback() == 1
    assert await desk.status("order-1") == "filled"


# ── 이어진 실패의 알림 ──────────────────────────────────────────────────────


class Told:
    """모의투자의 통장 하나와 그 어댑터가 낸 알림."""

    def __init__(self, *, is_paper: bool = True) -> None:
        self.wallet = Wallet(is_paper=is_paper)
        self.titles: list[str] = []
        self.said: list[str] = []
        bus = EventBus()
        bus.subscribe(NotificationEvent, self._hear)
        self.wallet.adapter.bind_account(ACCOUNT, bus)

    def _hear(self, event: Any) -> None:
        self.titles.append(event.title)
        self.said.append(event.message)

    async def ask(self, step: str) -> Exception | None:
        """``W`` 는 모두 온전하고, ``C2`` 와 ``X2`` 는 둘째가 끊기거나 실패한다.

        ``B`` 는 셋 다 끝까지 왔지만 한 행을 읽지 못한다.
        """
        kind, at = step[0], int(step[1:] or 0)
        cut = Reply.of({"rt_cd": "0", "output1": []}, tr_cont="F")
        reply = {"C": cut, "X": Reply(error=TimeoutError())}.get(kind)
        self.wallet.again()
        self.wallet.failures = {at: reply} if reply else {}
        broken = holding_row(ovrs_cblc_qty="", ovrs_excg_cd="NYSE")
        self.wallet.rows = [broken] if kind == "B" else []
        try:
            await self.wallet.adapter.get_account_positions()
        except ERRORS as exc:
            return exc
        return None


async def test_only_three_whole_exchanges_end_a_run_of_failures() -> None:
    """다섯 가지 끝의 길이 4의 모든 열. 앞의 거래소의 성공은 셈을 지우지 않는다.

    끝까지 온 목록은 행이 깨져 해석 오류로 끝나도 셈을 지운다(스펙 17).
    """
    wrong = []
    for steps in itertools.product(("W", "B", "C2", "C3", "X2"), repeat=4):
        told = Told()
        count, noticed = 0, False
        expected: list[str] = []
        for step in steps:
            error = await told.ask(step)
            assert (error is None) is (step == "W")
            if step[0] == "C":
                count += 1
                if count >= 3 and not noticed:
                    noticed = True
                    expected.append(NOTICE)
            elif step in ("W", "B"):
                expected += [RECOVERED] if noticed else []
                count, noticed = 0, False
        if told.titles != expected:
            wrong.append((steps, told.titles))
    assert wrong == []


async def test_a_notice_at_the_start_is_not_recovered_by_another_exchange() -> None:
    """기동에서 바로 알린 뒤, 다른 거래소만 온전한 회는 회복이 아니다."""
    told = Told()
    error = await told.ask("C2")
    assert isinstance(error, IncompleteListError)
    await told.wallet.adapter.tell_incomplete_list(error)
    assert told.titles == [NOTICE]
    assert f"ante broker positions --account {ACCOUNT}" in told.said[0]
    for step in ("X2", "C3", "C2"):
        await told.ask(step)
        assert told.titles == [NOTICE]
    await told.ask("W")
    await told.ask("W")
    assert told.titles == [NOTICE, RECOVERED]


async def test_the_live_account_is_told_and_recovers() -> None:
    told = Told(is_paper=False)
    for _ in range(3):
        await told.ask("C1")
    assert told.titles == [NOTICE]
    await told.ask("W")
    assert told.titles == [NOTICE, RECOVERED]


# ── 한계 ────────────────────────────────────────────────────────────────────


async def test_the_cash_is_what_was_answered_even_when_the_holdings_moved() -> None:
    """현금이 체결을 곧 반영하는지는 모른다. 응답이 앞의 값이면 앞의 값이다."""
    wallet = Wallet()
    before = await wallet.adapter.get_account_balance()
    wallet.rows = [lot("KO", 10, 10.0, 10.0, "10")]
    after = await wallet.adapter.get_account_balance()
    assert after["cash"] == before["cash"] == 1000.0
    assert after["total_assets"] == 1100.0


async def test_a_fill_between_the_two_requests_is_off_for_one_round() -> None:
    """보유를 읽은 뒤 산 100달러는 그 회의 총자산에 없고 다음 회에 있다."""
    wallet = Wallet()
    answer = wallet._price

    def filled(params: dict[str, str]) -> Reply:
        wallet.rows = [lot("KO", 10, 10.0, 10.0, "10")]
        wallet.output["ovrs_ord_psbl_amt"] = "900.00"
        return answer(params)

    url = next(url for url in wallet.wire.replies if url.endswith("/price"))
    wallet.wire.replies[url] = filled
    first = await wallet.adapter.get_account_balance()
    assert (first["cash"], first["total_assets"]) == (900.0, 900.0)
    second = await wallet.adapter.get_account_balance()
    assert (second["cash"], second["total_assets"]) == (900.0, 1000.0)


async def test_the_balance_command_of_the_server_carries_the_currency() -> None:
    harness = _Harness(bots=[])
    wallet = Wallet()
    harness.account.get_broker = AsyncMock(return_value=wallet.adapter)
    answer = await harness.send("broker.balance", {"account_id": ACCOUNT})
    assert answer["result"] == {
        "cash": 1000.0,
        "cash_d2": 1000.0,
        "total_assets": 1000.0,
        "purchase_amount": 0.0,
        "eval_amount": 0.0,
        "total_profit_loss": 0.0,
        "currency": "USD",
    }
