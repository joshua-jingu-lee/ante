"""접수 여부를 모르는 주문이 막는 것이 스펙의 표와 같다 (#3945 V4, 스펙 18 4.8절).

표는 ``_unanswered_readers.py`` 이고, 고치기 전의 소스로 뜬 것과 칸마다 나란히 견준다.
고치기 전과 다른 칸은 아래의 닫힌 목록뿐이다.
"""

from __future__ import annotations

import json
from pathlib import Path

from ante.broker.unfit_fills import FillScope
from ante.trade.order_tracker import FillDoubt
from tests.unit._fill_verdicts import (
    BOT_APART,
    EXPOSURE,
    FREQUENCY,
    LOSS,
    NONE,
    SAME,
    SELL,
    SIZE,
    SYMBOL_APART,
    UNREALIZED,
)
from tests.unit._stop_limit_rig import SYMBOL
from tests.unit._unanswered_readers import (
    ACTS,
    ASKED,
    CELLS,
    ENDED,
    FREED,
    GONE,
    MINE,
    NAMELESS,
    NEXT_DAY,
    SENDING,
    SOLD,
    TOGETHER,
    table,
)

BEFORE = Path(__file__).resolve().parents[1] / "fixtures/unanswered_readers_before.json"
SCOPES = {
    NONE: FillScope.NONE,
    SIZE: FillScope.SYMBOL,
    UNREALIZED: FillScope.BOT,
    LOSS: FillScope.ACCOUNT,
    EXPOSURE: FillScope.ACCOUNT,
    FREQUENCY: FillScope.ACCOUNT,
}
OWN = {
    SAME: FillScope.SYMBOL,
    FREED: FillScope.SYMBOL,
    SYMBOL_APART: FillScope.BOT,
    BOT_APART: FillScope.ACCOUNT,
}
"그 봇의 모르는 주문이 닿는 가장 좁은 범위. 지운 봇의 것이면 어느 매수에나 계좌다."
STALE = {
    "Mq": {ENDED: {SOLD}},
    "Aq": {TOGETHER: {SOLD}, NEXT_DAY: {SOLD}},
    "Hq": {TOGETHER: {SOLD}, NEXT_DAY: {SOLD}},
    "Sq": {TOGETHER: {SOLD}, NEXT_DAY: {SOLD}},
}
"""대사가 쉰 동안 고치지 못한 보유가 닿는 때와 그 주문. 통과로 바뀐 칸은 없다. q는 판
주식이 장부에 남아 그 시세를 모르는 거부다(이 관문보다 앞이다)."""


def _expected(whose: str, question: str, rule: str, old: str) -> str:
    """접수 여부를 모르는 동안의 그 매수의 판정. ``old`` 는 고치기 전의 것이다."""
    if question == SELL or whose == SENDING:
        return old
    if question == SAME and whose == MINE:
        return "g"
    least = FillScope.ACCOUNT if whose == GONE else OWN[question]
    doubted = SCOPES[rule] is not FillScope.NONE and SCOPES[rule] >= least
    return "A" if doubted and old in "oxR" else old


def _rested(question: str, rule: str) -> bool:
    """대사가 미룬 그 봇의 그 종목의 표지가 막는 매수인가."""
    return question != SELL and SCOPES[rule] >= OWN[question]


async def test_only_the_named_buys_differ_from_before(tmp_path: Path) -> None:
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    now = await table(tmp_path, CELLS)
    assert [*now, *ACTS] == list(before)
    kinds: dict[str, int] = {}
    stale: dict[str, dict[str, set[str]]] = {}
    for cell, seen in now.items():
        whose = cell.split(" / ")[0]
        for was, new in zip(before[cell], seen, strict=True):
            when = new["when"]
            assert new["reserved"] - was["reserved"] == (whose == MINE), (cell, when)
            answers = zip(ASKED, was["letters"], new["letters"], strict=True)
            for asked, old, got in answers:
                question, rule = asked.rsplit(" ", 1)[0].split(" / ")
                want = old
                if when in (TOGETHER, NEXT_DAY):
                    want = _expected(whose, question, rule, old)
                if new["rested"] and want in "ox" and _rested(question, rule):
                    want = "M"
                where = (cell, when, asked, old, got)
                if got == want:
                    kinds[got] = kinds.get(got, 0) + (got != old)
                    continue
                assert question != SELL, where
                assert was["positions"] != new["positions"], where
                stale.setdefault(want + got, {}).setdefault(when, set()).add(whose)
    assert {kind for kind, count in kinds.items() if count} == {"g", "A", "M"}
    assert stale == STALE


RESTS = "보내는 중이거나 접수 여부를 모르는 주문이 있어 보정하지 않음"


async def test_the_books_of_that_symbol_rest_until_the_order_ends(
    tmp_path: Path,
) -> None:
    """모르거나 보내는 중인 동안 그 종목의 보정과 critical 알림이 0이고, 사유가 하나로
    읽힌다. 끝난 뒤의 대사가 고치면 보유가 고치기 전과 같다."""
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    corrected = 0
    for cell, seen in (await table(tmp_path, CELLS)).items():
        beside = cell.split(" / ")[2]
        for was, new in zip(before[cell], seen, strict=True):
            when = new["when"]
            if when not in (TOGETHER, NEXT_DAY):
                continue
            held = {symbol: quantity for symbol, quantity in new["positions"]}
            assert (held[SYMBOL], new["critical"]) == (10.0, 0), (cell, when)
            corrected += was["critical"]
            told = {reason for symbol, reason in new["reasons"] if symbol == SYMBOL}
            reason = FillDoubt.NAMELESS if beside == NAMELESS else RESTS
            assert told <= {reason}, (cell, when)
            assert not was["critical"] or told, (cell, when)
        assert seen[-1]["positions"] == before[cell][-1]["positions"], cell
        assert seen[-1]["letters"] == before[cell][-1]["letters"], cell
    assert corrected, "고치기 전에는 고쳤다"


async def test_what_is_not_a_buy_is_as_before(tmp_path: Path) -> None:
    """같은 수량의 매도와 취소, 정정, 정지가 증권사로 보낸 것과 차례, 전략의 통보,
    그 모르는 매수의 것을 뺀 예약이 같다. 장부의 수량으로 내는 매도는
    ``test_unanswered_stale_books.py`` 다."""
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    now = await table(tmp_path, [*ACTS])
    for act in ACTS:
        *was, held = before[act]
        assert now[act] == [*was, held + 1], act
    assert all(sent for sent, *_ in now.values())
