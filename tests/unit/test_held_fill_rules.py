"""장부가 모르는 체결이 있을 때의 규칙의 판정 (#3903, #4000, 스펙 rule-engine 07).

보류가 풀린 종목은 다음 동기화를 기다리지 않고 총 노출에 든다 (#4000, 스펙 treasury/04).

규칙 엔진과 자금과 추적기와 폴이 실제이고 증권사의 HTTP와 시계만 가짜다. 같은 체결이
온전하게 왔을 때의 판정과 나란히 견준다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

import pytest

from ante.core import clock
from ante.rule.global_rules import DailyLossLimitRule, TotalExposureLimitRule
from ante.rule.strategy_rules import PositionSizeRule
from tests.unit._exposure_rig import SELL, STRATEGY, judge
from tests.unit._revised_rig import Revised, RevisingExchange
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    SYMBOL,
    Desk,
    Hands,
    _Answer,
    hands,
    ok,
    signal,
    within,
)
from tests.unit._unfit_rig import DAY, HELD, place, polled, shift
from tests.unit.test_kis_order_outcome_unknown import _Resp, _status

__all__ = ["hands"]

ASSET = 10_000_000.0
LIMITED = {"type": "t", "enabled": True}


class Balanced(RevisingExchange):
    """잔고도 답한다. ``owned`` 는 실제의 보유이고 ``down`` 이면 이력만 고장이다."""

    def __init__(self) -> None:
        super().__init__()
        self.owned: dict[str, float] = {}
        self.down = False

    def get(self, url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        if url.endswith("inquire-psbl-order"):
            return _Answer(self, ok(ord_psbl_cash="1", nrcvb_buy_amt="1"))
        if url.endswith("inquire-price"):
            return _Answer(self, ok(stck_prpr="1000"))
        if url.endswith("inquire-balance"):
            return _Answer(self, self._balance)
        if self.down and url.endswith("inquire-daily-ccld"):
            return _Answer(self, _status(500, "{}"))
        return super().get(url, headers, params)

    def _balance(self) -> Any:
        value = 1000.0 * sum(self.owned.values())
        rows = [
            {
                "pdno": symbol,
                "prdt_name": "f",
                "hldg_qty": f"{quantity:g}",
                "pchs_avg_pric": "1000",
                "prpr": "1000",
                "evlu_amt": f"{quantity * 1000:g}",
            }
            for symbol, quantity in self.owned.items()
        ]
        totals = {
            "dnca_tot_amt": "10000000",
            "tot_evlu_amt": f"{ASSET + value:g}",
            "evlu_amt_smtl_amt": f"{value:g}",
            "pchs_amt_smtl_amt": f"{value:g}",
        }
        body = {"rt_cd": "0", "output1": rows, "output2": [totals]}
        answer = _Resp(200, json.dumps(body))
        answer.headers = {"tr_cont": "D"}
        return answer


async def _opened(path: Path, hands: Hands) -> tuple[Hands, Revised, Balanced]:
    own, exchange = Hands(path), Balanced()
    own.clock, own.exchange = hands.clock, exchange
    at = Revised(await own.boot(), exchange)
    at.desk.treasury._sync_interval_seconds = 300
    return own, at, exchange


async def _closed(own: Hands) -> None:
    for desk in own.opened:
        if desk.db._writer is not None:
            await within(desk.shut())


async def _sync(at: Revised, exchange: Balanced, **owned: float) -> None:
    """증권사의 사실로 잔고를 맞춘다."""
    exchange.owned = {k.removeprefix("s"): v for k, v in owned.items()}
    await within(at.desk.treasury._do_sync(at.desk.broker, at.desk.positions))


def _limit(desk: Desk, name: str, limit: float) -> None:
    engine: Any = desk.engine
    engine.clear_rules()
    if name == "포지션 크기":
        given = {"max_position_percent": 1.0, "max_position_amount": limit}
        engine.add_strategy_rule(STRATEGY, PositionSizeRule("r", LIMITED | given))
    elif name == "총 노출":
        given = {"max_exposure_percent": 1.0, "max_exposure_amount": limit}
        engine.add_account_rule(TotalExposureLimitRule("r", LIMITED | given))
    else:
        given = {"max_daily_loss_percent": limit / ASSET}
        engine.add_account_rule(DailyLossLimitRule("r", LIMITED | given))


def _another(row: dict[str, Any]) -> None:
    """뒤의 날의, 주문 수량이 다른 행. 우리 체결이지만 붙이지 않는다."""
    shift(row, 1)
    row["ord_qty"] = "9"


ROWS: dict[str, Any] = {
    "온전함": lambda row: None,
    "보류": lambda row: row.update(pdno="000660"),
    "다른 날의 행": _another,
}


@pytest.mark.parametrize("name", ["포지션 크기", "총 노출", "일일 손실"])
async def test_a_held_fill_stops_the_buy_and_an_ignored_one_does_not(
    tmp_path: Path, hands: Hands, name: str
) -> None:
    """한도를 넘는 매수를 보류는 거부하고, 붙이지 않은 다른 날의 행은 막지 못한다."""
    told = {}
    for how, spoil in ROWS.items():
        own, at, exchange = await _opened(tmp_path / f"{how}.db", hands)
        try:
            desk = at.desk
            loss = name == "일일 손실"
            if loss:
                row = await place(at, "limit", "sell")
                now = clock.now(UTC)
                await desk.treasury.save_daily_snapshot(
                    (now - timedelta(days=1)).strftime("%Y-%m-%d")
                )
                await desk.db.execute(
                    "UPDATE treasury_daily_snapshots SET total_asset = ?", (ASSET,)
                )
            else:
                row = await place(at, "limit")
            await at.cancel()
            at.exchange.fill(4.0, 900.0 if loss else 1000.0)
            spoil(row)
            await at.poll()
            await _sync(at, exchange, **{f"s{SYMBOL}": 6.0 if loss else 4.0})
            _limit(desk, name, 200.0 if loss else 4_500.0)
            verdict = await judge(desk)
            told[how] = "exceed" if "exceed" in verdict.reason else verdict.reason
        finally:
            await _closed(own)
    held = "fills_unsettled: held_fill"
    assert told == {"온전함": "exceed", "보류": held, "다른 날의 행": ""}


async def test_a_released_symbol_counts_before_the_next_sync(
    tmp_path: Path, hands: Hands
) -> None:
    """보류가 풀린 새 종목은 바로 총 노출에 들고, 외부의 종목은 그대로 빠진다."""
    own, at, exchange = await _opened(tmp_path / "released.db", hands)
    try:
        desk = at.desk
        row = await place(at, "limit")
        at.exchange.fill(4.0, 1000.0)
        row["pdno"] = "000660"
        await at.poll()
        assert desk.tracker.held_fills(ACCOUNT)
        owned = {f"s{SYMBOL}": 4.0, "s000990": 3.0}
        await _sync(at, exchange, **owned)
        _limit(desk, "총 노출", 4_500.0)
        assert desk.treasury.get_exposure_inputs().total_exposure == 0.0
        summary = desk.treasury.get_summary()

        row["pdno"] = SYMBOL
        await at.poll()
        assert not desk.tracker.held_fills(ACCOUNT)
        verdict = await judge(desk)
        assert not verdict.passed and "exceed" in verdict.reason
        assert desk.treasury.get_exposure_inputs().total_exposure == 4_000.0
        assert (await judge(desk, SELL)).passed
        found = desk.treasury.get_summary()
        for name in ("external_eval_amount", "ante_eval_amount", "eval_amount"):
            assert found[name] == summary[name]

        await _sync(at, exchange, **owned)
        assert desk.treasury.get_exposure_inputs().total_exposure == 4_000.0
        assert await judge(desk) == verdict
    finally:
        await _closed(own)


async def test_no_buy_passes_during_the_poll_that_releases_a_hold(
    tmp_path: Path, hands: Hands
) -> None:
    """보류가 풀리는 폴의 도중의 매수가 막힌다. 판정은 폴과 번갈아 쉬지 않고 돈다."""
    own, at, exchange = await _opened(tmp_path / "during.db", hands)
    try:
        desk = at.desk
        await _sync(at, exchange)
        row = await place(at, "limit")
        at.exchange.fill(4.0, 1000.0)
        row["pdno"] = "000660"
        await at.poll()
        row["pdno"] = SYMBOL
        await _sync(at, exchange, **{f"s{SYMBOL}": 4.0})
        _limit(desk, "총 노출", 4_500.0)
        told = [(await judge(desk)).reason]
        poll = asyncio.create_task(at.poll())
        try:
            while not poll.done():
                told.append((await judge(desk)).reason)
        finally:
            await within(poll)
        told.append((await judge(desk)).reason)
    finally:
        await _closed(own)
    reasons = [reason.partition(":")[0] for reason in told]
    held, counted = "fills_unsettled", "Total exposure would exceed limit"
    assert (reasons[0], reasons[-1]) == (held, counted)
    assert reasons == sorted(reasons, reverse=True), "거부의 까닭이 한 번만 바뀐다"
    assert set(reasons) == {held, counted}


async def test_a_symbol_released_while_a_sync_waits_counts(
    tmp_path: Path, hands: Hands
) -> None:
    """다음 동기화가 보유의 답을 기다리는 사이에 보류가 풀린 종목도 바로 센다."""
    own, at, exchange = await _opened(tmp_path / "waiting.db", hands)
    desk = at.desk
    broker: Any = desk.broker
    ask, seen = broker.get_positions, []

    async def releasing() -> Any:
        row["pdno"] = SYMBOL
        await at.poll()
        assert not desk.tracker.held_fills(ACCOUNT)
        exposure = desk.treasury.get_exposure_inputs().total_exposure
        seen.append((exposure, (await judge(desk)).passed))
        return await ask()

    try:
        row = await place(at, "limit")
        at.exchange.fill(4.0, 1000.0)
        row["pdno"] = "000660"
        await at.poll()
        await _sync(at, exchange, **{f"s{SYMBOL}": 4.0})
        _limit(desk, "총 노출", 4_500.0)
        assert (await judge(desk)).reason == "fills_unsettled: held_fill"
        broker.get_positions = releasing
        await _sync(at, exchange, **{f"s{SYMBOL}": 4.0})
        assert seen == [(4_000.0, False)]
    finally:
        await _closed(own)


@pytest.mark.parametrize("down", [False, True])
async def test_no_buy_leaves_during_a_blind_day(
    tmp_path: Path, hands: Hands, down: bool
) -> None:
    """보류된 날의 조회가 실패하든 답하든, 총 노출을 켠 계좌의 매수는 나가지 않는다."""
    own, at, exchange = await _opened(tmp_path / "blind.db", hands)
    try:
        row = await place(at, "limit", symbol="000660")
        at.exchange.fill(4.0, 1000.0)
        row["pdno"] = "000100"
        await at.poll()
        at.exchange.close()
        hands.clock.advance(DAY)
        await at.poll()
        exchange.down = down
        for _ in range(3):
            hands.clock.advance(60)
            await polled(at)
        await _sync(at, exchange, s000660=4.0)
        _limit(at.desk, "총 노출", 1_500.0)
        sent = []
        for symbol in ("000200", "000300"):
            before = len(at.exchange.placed)
            await at.desk.give(replace(signal("limit", quantity=1.0), symbol=symbol))
            sent.append(len(at.exchange.placed) - before)
            if sent[-1]:
                at.exchange.fill(1.0, 1000.0)
            hands.clock.advance(60)
            await polled(at)
            await _sync(at, exchange, s000660=4.0, s000200=1.0)
        assert sent == [0, 0]
        assert HELD in at.desk.titles() or not down
    finally:
        await _closed(own)
