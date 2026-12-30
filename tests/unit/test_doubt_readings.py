"""같은 까닭을 읽는 둘(대사의 ``fill_doubt`` 와 매수의 관문)을 칸마다 견준다 (#4000).

대사는 계좌와 종목으로 DB를 읽고, 관문은 기다릴 수 없어 메모리만 읽는다. 대사가 쉬는데
그 종목의 매수가 규칙을 지나는 칸은 없어야 한다. 관문만 막는 칸은 닫힌 목록이다.
"""

from __future__ import annotations

from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from ante.core.fill_report import UnfitFill, sent_symbol
from ante.rule.global_rules import DailyLossLimitRule
from ante.rule.strategy_rules import PositionSizeRule, UnrealizedLossLimitRule
from ante.trade.order_tracker import FillDoubt
from tests.unit._fill_verdicts import SAME, judged
from tests.unit._read_deadline import LIMIT
from tests.unit._received_rows_table import DAY, NEW, Bench, bench
from tests.unit._stop_limit_rig import SYMBOL, Hands, hands, within
from tests.unit._unfinished_rig import ACCOUNT, NO_KEYS, bind

__all__ = ["hands"]

ORDERS: dict[str, tuple[str, float]] = {
    "없음": ("-", 0.0),
    "열림, 오늘": ("", 0.0),
    "열림, 지난 날": ("", 1.0),
    "막 취소됨": ("cancelled", 0.0),
    "막 만료됨": ("expired", 0.0),
    "막 거부됨": ("rejected", 0.0),
    "이틀이 다 되어 감": ("cancelled", 1.9),
    "사흘 전에 끝남": ("cancelled", 3.0),
}
"주문의 끝(빈 글이면 열려 있다)과, 그 뒤 다시 띄울 때까지의 날."
OLDER = {"혼자": False, "더 앞의 다른 종목의 열린 주문과": True}
FAILED, CUT = "요청의 실패", "끊긴 목록"
READ_BEFORE = {
    f"읽은 뒤의 {kind}, 기한의 {when}": (kind, wait)
    for kind in (FAILED, CUT)
    for when, wait in (("앞", 60.0), ("뒤", LIMIT + 1))
}
"한 번 온전히 읽고 그만큼 지난 뒤의 폴이 그 꼴로 끝난다."
STEPS = ("묻지 않음", FAILED, CUT, "번호 없는 체결", "온전함", *READ_BEFORE)
"다시 띄운 뒤의 폴. 묻지 않음은 폴러가 없는 계좌와 같다."
AFTER = {"그대로": "", "다시 띄운 뒤에 낸 주문이 끝남": "cancelled"}
ONLY_GATE = (
    {
        f"{order} / {older} / 묻지 않음: unseen_day"
        for order in ("막 취소됨", "막 만료됨", "이틀이 다 되어 감")
        for older in OLDER
    }
    | {
        "없음 / 혼자 / 번호 없는 체결: unseen_day",
        "없음 / 더 앞의 다른 종목의 열린 주문과 / 번호 없는 체결: unseen_day",
        "사흘 전에 끝남 / 혼자 / 번호 없는 체결: unseen_day",
        "없음 / 더 앞의 다른 종목의 열린 주문과 / 요청의 실패: unseen_day",
        "없음 / 더 앞의 다른 종목의 열린 주문과 / 끊긴 목록: unseen_day",
    }
    | {
        f"없음 / {older} / {step}: history_overdue"
        for older in OLDER
        for step in READ_BEFORE
        if step.endswith("뒤") and OLDER[older]
    }
)
"""대사는 고치는데 관문은 막는 칸. 이력을 묻기 전부터 끝난 주문을 의심하고, 번호 없는
체결과 기동 뒤 읽지 못한 이력과 기한을 넘긴 읽기는 종목을 가리지 않는다. 기한을 넘긴
읽기에서 대사가 고치는 것은 체결이 더 올 주문이 없는 종목뿐이다."""
DETAILS = ("", "held_fill", "unseen_day", "unowned_fill", "history_overdue")
PENDING = "reconcile_pending"
"대사가 기한의 앞에 마지막 이력으로 쉰 종목은 대사의 표지가 막는다."
RULES: dict[str, Any] = {
    "계좌": DailyLossLimitRule,
    "봇": UnrealizedLossLimitRule,
    "종목": PositionSizeRule,
}


async def _polls(ready: Bench, step: str, clock: Any) -> None:
    if step in READ_BEFORE:
        await ready.poll()
        step, wait = READ_BEFORE[step]
        clock.advance(wait)
    if step == "번호 없는 체결":
        odno = await ready.order("buy", symbol=NEW)
        row = ready.exchange.orders[odno].row
        row.update(odno="", tot_ccld_qty="4", tot_ccld_amt="4000")
    if step != "묻지 않음":
        await ready.poll(cut=NO_KEYS if step == CUT else "", failed=step == FAILED)


async def _answers(
    path: Path, clock: Any, side: str, order: str, older: str, step: str, after: str
) -> tuple[str, dict[str, str]]:
    """그 칸의 대사의 까닭의 이름과, 규칙마다의 그 종목의 매수의 거부의 상세."""
    made = Hands(path)
    made.clock = clock
    try:
        before = await bench(made)
        if OLDER[older]:
            await before.order("buy", symbol=NEW)
            clock.advance(DAY)
        ended, days = ORDERS[order]
        if ended != "-":
            await before.order(side, ended)
        await before.desk.shut()
        clock.advance(days * DAY)
        ready = Bench(await made.boot(start=False), before.exchange)
        bind(ready.desk)
        await _polls(ready, step, clock)
        if AFTER[after]:
            await ready.order(side, AFTER[after])
            if step not in ("묻지 않음", "온전함"):
                await ready.poll(cut=NO_KEYS)
        doubt = await ready.desk.tracker.fill_doubt(ACCOUNT, SYMBOL)
        if doubt is FillDoubt.UNREAD:
            ready.exchange.positions = {SYMBOL: 100.0, NEW: 0.0}
            await ready.reconcile()
            assert [r.symbol for r in ready.desk.tracker.rests(ACCOUNT)] == [SYMBOL]
        engine, told = ready.desk.engine, {}
        engine._allow_unrecovered_buy_overlap_default = True
        ready.desk.treasury.get_synced_price = lambda _: (1000.0, None)
        for name, kind in RULES.items():
            engine.clear_rules()
            engine.add_account_rule(kind("r", {}))
            told[name] = (await judged(ready.desk, SAME)).removeprefix(
                "fills_unsettled: "
            )
        return "" if doubt is None else doubt.name, told
    finally:
        for desk in made.opened:
            if desk.db._writer is not None:
                await within(desk.shut())


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_no_buy_passes_where_the_reconcile_rests(
    tmp_path: Path, hands: Hands, side: str
) -> None:
    passing: list[str] = []
    only_gate: set[str] = set()
    axes = product(ORDERS, OLDER, STEPS, AFTER)
    for i, (order, older, step, after) in enumerate(axes):
        doubt, told = await _answers(
            tmp_path / f"{i}.db", hands.clock, side, order, older, step, after
        )
        for rule, detail in told.items():
            pending = doubt == "UNREAD" and step.endswith("앞")
            assert detail in (PENDING,) if pending else DETAILS, detail
            cell = f"{order} / {older} / {step} / {after} / {rule}"
            if doubt and not detail:
                passing.append(f"{cell}: {doubt}")
            if detail and not doubt:
                only_gate.add(f"{order} / {older} / {step}: {detail}")
    assert passing == []
    assert only_gate == ONLY_GATE


SPELLED = (SYMBOL, "5930", " 5930 ", "", "  ", None)


@pytest.mark.parametrize("two", [False, True])
@pytest.mark.parametrize("ours", [SYMBOL, "5930"])
@pytest.mark.parametrize("kind", ["보류", "기동 뒤 못 읽음", "번호 없는 체결"])
async def test_a_spelling_the_reconcile_rests_on_stops_the_buy(
    hands: Hands, ours: str, kind: str, two: bool
) -> None:
    """대사가 같은 종목으로 보는 표기의 칸마다 세 범위의 규칙이 모두 매수를 막는다.

    ``two`` 면 장부에 두 표기가 함께 있다."""
    ready = await bench(hands, polled=kind != "기동 뒤 못 읽음")
    if two:
        await ready.put(5.0, "5930")
    nameless = kind == "번호 없는 체결"
    odno = await ready.order("buy", symbol=NEW if nameless else ours)
    row = ready.exchange.orders[odno].row
    engine = ready.desk.engine
    engine._allow_unrecovered_buy_overlap_default = True
    ready.desk.treasury.get_synced_price = lambda _: (1000.0, None)
    row.update(tot_ccld_qty="4", tot_ccld_amt="4000")
    row.update({"odno": ""} if nameless else {"ord_qty": "99"})
    for named in SPELLED if nameless else (SYMBOL,):
        row["pdno"] = named
        await ready.poll(failed=kind == "기동 뒤 못 읽음")
        assert await ready.desk.tracker.fill_doubt(ACCOUNT, SYMBOL) is not None
        for rule in RULES.values():
            engine.clear_rules()
            engine.add_account_rule(rule("r", {}))
            assert (await judged(ready.desk, SAME)).startswith("fills_unsettled: ")


WRITTEN = tuple(
    dict.fromkeys(
        f"{before}{name}{after}"
        for name in ("005930", "5930", "000660", "0005a0", "0005A0", "aapl", "AAPL", "")
        for before in ("", " ")
        for after in ("", " ")
    )
)
"종목의 표기. 앞의 0, 소문자, 앞뒤의 빈칸, 빈 글의 곱이다."


def _asked_before(ours: str | None, nameless: str | None, asked: str) -> str:
    """``known_doubt`` 가 ``doubts`` 를 읽기 전의 답(#3958). 제품과 따로 적은 것이다."""
    if ours is not None and sent_symbol(ours) == sent_symbol(asked):
        return "HELD"
    named = "" if nameless is None else sent_symbol(nameless.strip()).upper()
    known = nameless is not None and named in ("", sent_symbol(asked).upper())
    return "NAMELESS" if known else ""


async def test_the_question_before_the_write_is_never_narrower(hands: Hands) -> None:
    """대사가 쓰기의 앞에서 다시 묻는 답이 전보다 좁은 칸이 없다. 좁으면 두 번 센다."""
    ready = await bench(hands)
    await ready.order("buy")
    tracker = ready.desk.tracker
    [record] = await tracker.get_open_orders(ACCOUNT)
    unfit = UnfitFill("1", record.submitted_date, "까닭", False)
    narrower = []
    for ours, nameless, asked in product((None, *WRITTEN), (None, *WRITTEN), WRITTEN):
        tracker._held.clear()
        tracker._nameless.clear()
        if ours is not None:
            tracker.hold_fill(replace(record, symbol=ours), unfit)
        if nameless is not None:
            tracker.saw_nameless(ACCOUNT, "20261229", frozenset({nameless}))
        known = tracker.known_doubt(ACCOUNT, asked)
        assert known is not FillDoubt.UNSEEN
        if known is None and _asked_before(ours, nameless, asked):
            narrower.append((ours, nameless, asked))
    assert (len(narrower), narrower[:3]) == (0, [])
