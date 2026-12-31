"""미국 통장의 점검의 판정, 메뉴, 기록의 꼴, 잠금을 잠근다 (#4031).

- 판정(T1): 항목의 상태와 칸의 값을 전수로 돌려 손으로 적은 표와 견준다. 애매하거나
  빠진 칸에서 선 근거는 0이다.
- 공개 자료(R1에서 R4): 칸이 어긋난 기록은 서지 않고, 이 길로 서는 근거와 항목은 0이다.
  저장소의 지금의 자료만으로는 실전이 열리지 않는다.
- 메뉴(T2): 근거의 모든 부분집합과 전제의 모든 부분집합에서 열리는 것이 표와 같고,
  ``history_proved`` 를 부르는 자리가 모두 기능의 표에 있다.
- 잠금(T3): 지금의 제품의 값에서 어긋남이 없고, 기록 없이 연 값에서는 있다.
- 스펙 ``broker-adapter/09`` 의 두 표가 스크립트의 값과 같다.

여기의 기록은 모두 지어낸 것이다. 서는 기록을 흉내 내려고 메모리에서만 「실제」로 적고
파일로는 두지 않는다. 저장소의 기록이 실제인지는 이 테스트가 모른다. 리뷰가 본다.
"""

from __future__ import annotations

import ast
import importlib.util
import itertools
import json
import random
import re
import sys
from collections.abc import Iterable
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from ante.account.presets import VIRTUAL_ONLY_BROKER_TYPES
from ante.broker import fill_scheduler
from ante.broker.base import HistoryProof
from ante.broker.kis import GATEWAY_MSG_CODE_PREFIXES
from ante.broker.registry import BROKER_REGISTRY
from ante.core import clock
from ante.gateway.cancel_confirm import NEEDED
from tests.unit import _overseas_sources as public
from tests.unit._one_test import in_one_test
from tests.unit.contracts.test_broker_departures import _changed, _sources, _walk
from tests.unit.kis_overseas_adapter_kit import CONFIG
from tests.unit.kis_overseas_replies import ROOT as REPLIES

ROOT = Path(__file__).resolve().parents[3]
FOLDER = REPLIES / "proofs"
SPEC = ROOT / "docs/specs/broker-adapter/09-kis-overseas-adapter.md"
CONFIRM = "src/ante/gateway/cancel_confirm.py"
POLLER = "src/ante/broker/fill_scheduler.py"
NOW = "2032-06"
"시험의 지금의 달. 지어낸 기록의 달보다 뒤다."


def _load() -> Any:
    path = ROOT / "scripts" / "kis_overseas_proofs.py"
    spec = importlib.util.spec_from_file_location("kis_overseas_proofs", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


proofs = _load()
Verdict = proofs.Verdict
LOCAL, ONCE, DONE, FINAL = HistoryProof
ALL = frozenset(HistoryProof)

# ── 손으로 적은 표 ───────────────────────────────────────────────────────────

STATUS = ("완료", "거부 전송 빈_글 모르는_글")
CODE = ("APBK0000 MCA00000", "")
SAME = ("같다", "다르다")
LATE = ("직후 1분_뒤 5분_뒤 더_늦게", "")
TABLE: dict[str, tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]]]] = {
    "A1": (
        {},
        {
            "row": ("취소 매도", ""),
            "when": ("한국의_자정_뒤", ""),
            "ord_dt": ("현지", "한국"),
            "dmst_ord_dt": ("현지 한국", ""),
            "asked": ("그_현지_날짜까지", "하루_더_물어야_온다"),
        },
    ),
    "A2": (
        {},
        {"order": ("a b c d", ""), "first_seen": ("폴_1 폴_2 폴_3", "안_보인다")},
    ),
    "A3": (
        {},
        {"order": ("a b c d", ""), "unfilled": ("0의_글", "빈_글 없는_칸 다른_글")},
    ),
    "A4": (
        {
            "sent": ("받아졌다", "거부됐다"),
            "code": CODE,
            "number_to_order": ("다르다", "같다 없다"),
            "number_to_row": ("같다", "다르다 행이_없다"),
            "left": ("0이다", "0이_아니다"),
            "order_status": STATUS,
            "cancel_status": STATUS,
            "open_list": ("없다", "있다"),
        },
        {},
    ),
    "A6": (
        {},
        {
            "side": ("매수 매도", ""),
            "quantity": SAME,
            "price": ("지정가와_같다 지정가보다_높다 지정가보다_낮다", ""),
            "amount": ("반올림_안", "반올림_밖"),
        },
    ),
    "A7": ({"cash": LATE, "holdings": LATE}, {}),
    "A8": ({"fee_to_guide": ("같다 다르다", "")}, {}),
    "A10": (
        {},
        {
            "order": ("a b c", ""),
            "sent": ("받아졌다", "거부됐다"),
            "number": ("읽힌다", "안_읽힌다"),
            "row": ("있다", "없다"),
            "row_times": ("하나다", "여럿이다"),
            "same_name": SAME,
            "same_side": SAME,
            "same_quantity": SAME,
            "same_price": SAME,
            "times": ("1분_안 시간의_단위로_다르다", "그_밖"),
        },
    ),
    "B2": (
        {
            "target": ("앱에서_정정한_옛_번호", ""),
            "amended": ("살아_있다", "끝났다"),
            "sent": ("거부됐다", "받아졌다"),
            "why": ("정정한_번호라서", "다른_까닭"),
            "code": CODE,
        },
        {},
    ),
    "B3": (
        {
            "filled": ("일부", "없다 전부"),
            "cancel_status": STATUS,
            "later": ("그대로다", "늘었다"),
            "read": ("5분_뒤 더_늦게", "직후 1분_뒤"),
        },
        {},
    ),
    "B4": ({"next_day": ("없다", "있다")}, {}),
    "B5": ({"number": ("그대로다 새_번호다", ""), "seen": ("한_행 여러_행", "")}, {}),
    "B7": ({"dollars_to_app": ("같다 다르다", "")}, {}),
    "B8": ({"nyse_shown": ("보인다 안_보인다", "")}, {}),
}
"항목마다의 (칸, 행의 칸). 칸은 (서는 값, 서지 않는 값)이고 밑줄은 빈칸이다."
HEAD = {"source": ("실제", "만든_자료"), "month": ("2031-01 2031-12", "")}
SHORT = {("source", "만든 자료"), ("amended", "끝났다")} | {
    ("filled", "없다"),
    ("filled", "전부"),
    ("why", "다른 까닭"),
    ("read", "직후"),
    ("read", "1분 뒤"),
}
"서지 않으나 반례도 아닌 값."
JUDGED = ("A1", "A2", "A3", "A4", "A6", "A10", "B2", "B3", "B4")
CLOCKED = "A10의 시각"
SHAPE = {
    "number_to_order",
    "number_to_row",
    "left",
    "order_status",
    "cancel_status",
    "open_list",
}
LOST = {
    "A1": {LOCAL},
    "A4": {DONE},
    "B2": {DONE},
    "B3": {FINAL},
}
"그 항목이 서지 않으면 함께 서지 않는 근거. 번호의 근거를 세우는 항목은 없다."
CAN = ALL - {ONCE}
"점검의 기록이 세울 수 있는 근거."


def _values(texts: str) -> list[str]:
    return [text.replace("_", " ") for text in texts.split()]


def _pretended(item: str) -> dict[str, Any]:
    """서는 기록을 흉내 낸 것."""
    cells, row = TABLE[item]
    record: dict[str, Any] = {"item": item}
    record |= {k: _values(good)[0] for k, (good, _) in {**HEAD, **cells}.items()}
    if row:
        rows = [
            {k: _values(good)[n % len(_values(good))] for k, (good, _) in row.items()}
            for n in range(3 if item in ("A2", "A10") else 2)
        ]
        record["rows"] = rows
    return record


def _spots(item: str) -> list[tuple[int | None, str]]:
    """(행의 차례, 칸). 몸의 칸은 차례가 없다."""
    cells, row = TABLE[item]
    count = len(_pretended(item).get("rows", []))
    return [(None, key) for key in {**HEAD, **cells}] + [
        (n, key) for n in range(count) for key in row
    ]


def _with(
    record: dict[str, Any], spot: tuple[int | None, str], value: Any
) -> dict[str, Any]:
    """그 칸만 바꾼 기록. ``None`` 이면 칸을 뺀다."""
    changed = {**record}
    if "rows" in record:
        changed["rows"] = [{**row} for row in record["rows"]]
    at, key = spot
    part = changed if at is None else changed["rows"][at]
    part.pop(key, None)
    if value is not None:
        part[key] = value
    return dict(changed)


def _all_but(*items: str) -> list[dict[str, Any]]:
    return [_pretended(item) for item in JUDGED if item not in items]


# ── T1 판정 ─────────────────────────────────────────────────────────────────


def _states(item: str) -> dict[str, list[dict[str, Any]]]:
    good = _pretended(item)
    spot, bad = {
        "A1": ((0, "ord_dt"), "한국"),
        "A2": ((0, "first_seen"), "안 보인다"),
        "A3": ((0, "unfilled"), "빈 글"),
        "A4": ((None, "sent"), "거부됐다"),
        "A6": ((0, "amount"), "반올림 밖"),
        "A10": ((0, "row"), "없다"),
        "B2": ((None, "sent"), "받아졌다"),
        "B3": ((None, "later"), "늘었다"),
        "B4": ((None, "next_day"), "있다"),
    }[item]
    return {
        "서다": [good],
        "아니다": [_with(good, spot, bad)],
        "애매하다": [_with(good, spot, "모름")],
        "칸이 빠졌다": [_with(good, spot, None)],
        "기록이 없다": [],
        "반례": [good, _with(good, spot, bad), good],
        "만든 자료": [_with(good, (None, "source"), "만든 자료")],
    }


def _stood(found: Any) -> set[str]:
    return {item for item, verdict in found.items.items() if verdict is Verdict.STOOD}


def _expected(states: dict[str, str]) -> set[HistoryProof]:
    """항목의 상태에서 선 근거. 손으로 적은 규칙이다."""
    fallen = {item for item, state in states.items() if state != "서다"}
    return set(CAN) - set().union(*(LOST.get(item, set()) for item in fallen))


@in_one_test("rest", ["서다", "기록이 없다"])
def test_every_pair_of_items_in_every_state(rest: str) -> None:
    """A10의 시각은 그 기록이 없거나 만든 자료일 때만 함께 서지 않는다."""
    states = {item: _states(item) for item in JUDGED}
    count = 0
    for one, other in itertools.combinations(JUDGED, 2):
        for first, second in itertools.product(states[one], states[other]):
            chosen = {**dict.fromkeys(JUDGED, rest), one: first, other: second}
            found = proofs.judge(r for i, s in chosen.items() for r in states[i][s])
            assert found.proofs == _expected(chosen), chosen
            want = {i for i, s in chosen.items() if s == "서다"}
            if chosen["A10"] not in ("기록이 없다", "만든 자료"):
                want.add(CLOCKED)
            assert _stood(found) == want, chosen
            count += 1
    assert count == 36 * 49


@in_one_test("item", list(TABLE))
def test_every_value_of_every_cell(item: str) -> None:
    """칸 하나의 값만 바꾼다. 다른 항목의 답은 그대로이고 새로 서는 근거는 없다."""
    cells, row = TABLE[item]
    others = _all_but(item)
    apart = {"A4": SHAPE, "A10": {"times"}}.get(item, set())
    for spot in _spots(item):
        good, rest = {**HEAD, **cells, **row}[spot[1]]
        for value in (*_values(good), *_values(rest), "모름", None):
            record = _with(_pretended(item), spot, value)
            assert proofs.record_faults(record) == []
            found = proofs.judge([*others, record])
            assert set(found.items) == {*JUDGED, CLOCKED}
            assert all(found.items[i] is Verdict.STOOD for i in JUDGED if i != item)
            assert CAN - found.proofs <= LOST.get(item, set())
            assert ONCE not in found.proofs
            if item == "A10" and spot[1] not in ("times", "order", *HEAD):
                assert found.items[CLOCKED] is Verdict.STOOD
            if value in _values(good) or item not in JUDGED:
                continue
            want = Verdict.COUNTER
            if value in ("모름", None):
                want = Verdict.VAGUE
            elif (spot[1], value) in SHORT:
                want = Verdict.SHORT
            if spot[1] in apart:
                assert found.items[item] is Verdict.STOOD
            else:
                assert found.items[item] is want, (spot, value)
            if item == "A10" and spot[1] in ("times", "order", *HEAD):
                assert found.items[CLOCKED] is want, (spot, value)
            assert not found.proofs & LOST.get(item, set())


@in_one_test("item", JUDGED)
def test_no_two_vague_or_missing_cells_stand(item: str) -> None:
    for one, other in itertools.combinations(_spots(item), 2):
        for first, second in itertools.product(("모름", None), repeat=2):
            record = _with(_with(_pretended(item), one, first), other, second)
            found = proofs.judge([record])
            assert found.proofs == set()
            keys = {one[1], other[1]}
            want = {"A4"} if item == "A4" and keys <= SHAPE else set()
            if item == "A10" and keys == {"times"}:
                want = {"A10"}
            elif item == "A10" and not keys & {"times", "order", *HEAD}:
                want = {CLOCKED}
            assert _stood(found) == want


def test_every_kind_of_row_is_needed() -> None:
    kinds = {"A1": "row", "A2": "order", "A6": "side", "A10": "order"}
    for item, key in kinds.items():
        whole = _pretended(item)
        for gone in whole["rows"]:
            left = [row for row in whole["rows"] if row is not gone]
            found = proofs.judge([{**whole, "rows": left}])
            assert found.items[item] is Verdict.SHORT, (item, gone[key])
            assert _stood(found) == set()
        assert proofs.judge([{**whole, "rows": []}]).items[item] is Verdict.VAGUE


def test_a_fill_worse_than_its_limit_is_against_the_price() -> None:
    """매수는 지정가 이하, 매도는 지정가 이상이다. 더 좋은 값의 체결은 선다."""
    said = "단가가 매수면 지정가 이하, 매도면 지정가 이상이다"
    assert said in _section()
    lower, equal, higher = "지정가보다 낮다", "지정가와 같다", "지정가보다 높다"
    for buy, sell in itertools.product((lower, equal, higher), repeat=2):
        record = _with(_pretended("A6"), (0, "price"), buy)
        record = _with(record, (1, "price"), sell)
        assert [row["side"] for row in record["rows"]] == ["매수", "매도"]
        good = buy != higher and sell != lower
        want = Verdict.STOOD if good else Verdict.COUNTER
        assert proofs.judge([record]).items["A6"] is want, (buy, sell)


def test_the_two_answers_of_the_orders_stand_apart() -> None:
    """(나)는 (가)를 떨어뜨리지 않고, (가)도 (나)를 떨어뜨리지 않는다."""
    whole = _pretended("A10")
    for value, clocked in (
        ("1분 안", Verdict.STOOD),
        ("시간의 단위로 다르다", Verdict.STOOD),
        ("그 밖", Verdict.COUNTER),
        ("모름", Verdict.VAGUE),
    ):
        for at in range(3):
            found = proofs.judge([_with(whole, (at, "times"), value)]).items
            assert (found["A10"], found[CLOCKED]) == (Verdict.STOOD, clocked), value
    found = proofs.judge([_with(whole, (1, "same_price"), "다르다")]).items
    assert (found["A10"], found[CLOCKED]) == (Verdict.COUNTER, Verdict.STOOD)


def test_the_rows_of_one_order_with_two_times_keep_the_live_account_shut() -> None:
    """행들의 시각이 여럿이면 반례이고, 모르거나 칸이 빠지면 서지 않는다. 드러내는
    테스트가 모두 있어도 닫힌다."""
    said = _section()
    assert "체결의 앞뒤에 읽은 그 행들의 주문시각이 하나이고" in said
    assert "그때 한 주문의 행들의 주문시각이 하나인지는 보지 못한다" in said
    whole, vague = _pretended("A10"), Verdict.VAGUE
    for value, want in (("여럿이다", Verdict.COUNTER), ("모름", vague), (None, vague)):
        for at in range(3):
            record = _with(whole, (at, "row_times"), value)
            assert proofs.judge([record]).items["A10"] is want, (value, at)
            faults = proofs.lock_faults(
                OPEN, (), [*_live("A10"), record], NOW, [], True
            )
            assert "실전에 모자란 것: A10" in faults
    assert proofs.lock_faults(OPEN, (), [*_live("A10"), whole], NOW, [], True) == []


def test_the_two_answers_of_two_records_do_not_stand_together() -> None:
    """(가)만 선 기록과 (나)만 선 기록을 나눠 넣어 열지 못한다."""
    assert "(가)와 (나)는 한 기록에 있어야 함께 선다" in _section()
    whole = _pretended("A10")
    first = _with(whole, (0, "times"), "모름")
    second = _with(whole, (0, "row"), "모름")
    found = proofs.judge([first, second]).items
    assert (found["A10"], found[CLOCKED]) == (Verdict.STOOD, Verdict.VAGUE)
    records = [*_live("A10"), first, second]
    assert proofs.lock_faults(OPEN, (), records, NOW, [], True) == _short(CLOCKED)
    assert proofs.lock_faults(OPEN, (), [*records, whole], NOW, [], True) == []
    alone = proofs.judge([second]).items
    assert (alone["A10"], alone[CLOCKED]) == (Verdict.VAGUE, Verdict.STOOD)


def _record_rule(record: dict[str, Any], skip: Iterable[str] = ()) -> str:
    """기록 하나의 답을 손으로 적은 표에서 다시 정한 것."""
    cells, row = TABLE[record["item"]]
    rows = record.get("rows", [])
    seen = [(k, record.get(k), good) for k, (good, _) in {**HEAD, **cells}.items()]
    seen += [(k, one.get(k), good) for one in rows for k, (good, _) in row.items()]
    fallen = [(k, v) for k, v, good in seen if k not in skip and v not in _values(good)]
    if any(v not in ("모름", None) and (k, v) not in SHORT for k, v in fallen):
        return "반례"
    for one in rows if record["item"] == "A6" else ():
        better = {"매수": "낮다", "매도": "높다"}.get(one.get("side"), "다")
        price = str(one.get("price"))
        if better != "다" and price.startswith("지정가보다") and better not in price:
            return "반례"
    kinds = {"A1": ("row", 2), "A6": ("side", 2)}
    kinds |= dict.fromkeys(("A2", "A10"), ("order", 3))
    key, count = kinds.get(record["item"], ("", 0))
    if record["item"] == "A2":
        rows = [one for one in rows if one.get("order") != "d"] or rows
    if fallen or (row and not rows) or len({one.get(key) for one in rows}) < count:
        return "안 섰다"
    return "섰다"


def _rule(records: list[dict[str, Any]]) -> tuple[set[HistoryProof], set[str]]:
    """(선 근거, 선 항목)을 다시 정한 것."""

    def stands(item: str, skip: Iterable[str] = ()) -> bool:
        found = {_record_rule(r, skip) for r in records if r["item"] == item}
        return "섰다" in found and "반례" not in found

    apart = {"A4": SHAPE, "A10": {"times"}}
    stood = {i for i in JUDGED if stands(i, apart.get(i, ()))}
    if stands("A10", {*TABLE["A10"][1]} - {"times", "order"}):
        stood.add(CLOCKED)
    if "A10" in stood and not stands("A10"):
        stood.discard(CLOCKED)
    held = {
        LOCAL: "A1" in stood,
        DONE: stands("A4") and "B2" in stood,
        FINAL: "B3" in stood,
    }
    return {proof for proof, good in held.items() if good}, stood


def _shaken(dice: random.Random, item: str) -> dict[str, Any]:
    """서는 기록에서 행의 수와 칸 몇을 아무렇게나 바꾼 것."""
    record = _pretended(item)
    if "rows" in record and dice.random() < 0.4:
        rows = record["rows"]
        kept = sorted(dice.sample(range(len(rows)), dice.randrange(len(rows) + 1)))
        record["rows"] = [rows[n] for n in kept]
    cells, row = TABLE[item]
    for _ in range(dice.choice((0, 0, 0, 1, 2))):
        spots: list[tuple[int | None, str]] = [(None, k) for k in {**HEAD, **cells}]
        spots += [(n, k) for n in range(len(record.get("rows", []))) for k in row]
        spot = dice.choice(spots)
        good, rest = {**HEAD, **cells, **row}[spot[1]]
        values = [*_values(good), *_values(rest), "모름", None]
        record = _with(record, spot, dice.choice(values))
    return record


def test_shaken_records_stand_as_the_rule_written_apart() -> None:
    dice = random.Random(4031)
    stood = dict.fromkeys(CAN, 0)
    for _ in range(6000):
        records = [
            _shaken(dice, dice.choice(JUDGED)) for _ in range(dice.randint(3, 10))
        ]
        found = proofs.judge(records)
        assert (found.proofs, _stood(found)) == _rule(records), records
        for proof in found.proofs:
            stood[proof] += 1
    assert min(stood.values()) > 50, stood


def test_the_codes_of_the_gateway_are_not_an_answer_of_the_broker() -> None:
    """제품이 거부로 세지 않는 코드로는 취소의 답을 적지 못한다."""
    for prefix in GATEWAY_MSG_CODE_PREFIXES:
        code = prefix + "0" * (8 - len(prefix))
        for item in ("A4", "B2"):
            record = _with(_pretended(item), (None, "code"), code)
            assert len(proofs.record_faults(record)) == 1, code


def test_a_history_cut_by_the_korean_date_is_against_the_local_date() -> None:
    """응답의 날짜가 현지여도 그 날짜까지 물어 그 행이 오지 않으면 서지 않는다."""
    whole = _pretended("A1")
    assert {row["ord_dt"] for row in whole["rows"]} == {"현지"}
    assert proofs.judge([whole]).proofs == {LOCAL}
    for at in range(len(whole["rows"])):
        late = _with(whole, (at, "asked"), "하루 더 물어야 온다")
        found = proofs.judge([*_all_but("A1"), whole, late])
        assert found.items["A1"] is Verdict.COUNTER
        assert LOCAL not in found.proofs
        assert proofs.opened(found.proofs, found.items, []) == set()


@in_one_test("days", [0, 1, 7], ids=["same_day", "next_day", "a_week"])
@in_one_test("korean", [True, False], ids=["korean_cut", "local_cut"])
def test_the_answer_about_the_period_does_not_depend_on_when_it_is_read(
    days: int, korean: bool
) -> None:
    """현지의 오후에 낸 행을 ``days`` 일 뒤에 읽는다. 내역을 거르는 날짜는 둘 중 하나다.

    「현지의 오늘까지」로 물으면 날이 바뀐 뒤에는 어느 쪽이든 행이 와서 가르지 못한다.
    """
    local = date(2031, 1, 6)
    kept = local + timedelta(days=korean)
    came_by_today = kept <= local + timedelta(days=days)
    assert came_by_today is (days > 0 or not korean)
    true = {
        "그 현지 날짜까지": kept <= local,
        "하루 더 물어야 온다": local < kept <= local + timedelta(days=1),
    }
    cell = proofs.LOOKS["A1"].rows["asked"]
    said = [v for v in (cell.good, cell.bad) if true[v]]
    assert len(said) == 1
    record = _pretended("A1")
    for row in record["rows"]:
        row["asked"] = said[0]
    assert (LOCAL in proofs.judge([record]).proofs) is not korean


def test_a_cancel_of_the_old_number_that_went_through_is_against_it() -> None:
    taken = _with(_pretended("B2"), (None, "sent"), "받아졌다")
    assert proofs.judge([_pretended("A4"), taken]).proofs == set()
    assert proofs.judge([_pretended("A4"), _pretended("B2")]).proofs == {DONE}


def test_a_made_record_can_only_speak_against() -> None:
    made = [_with(_pretended(i), (None, "source"), "만든 자료") for i in JUDGED]
    found = proofs.judge(made)
    assert (found.proofs, _stood(found)) == (set(), set())
    against = _with(made[0], (0, "ord_dt"), "한국")
    assert LOCAL not in proofs.judge([*_all_but(), against]).proofs


# ── 기록의 꼴 ────────────────────────────────────────────────────────────────

FORBIDDEN = ("order_number", "odno", "symbol", "amount_usd", "qty", "time", "date")
FORBIDDEN += ("note", "memo", "account", "made", "comment", "url", "says")


@in_one_test("key", FORBIDDEN)
def test_a_key_that_is_not_a_cell_is_refused(key: str, tmp_path: Path) -> None:
    for item, (_, row) in TABLE.items():
        for at in (None, 0) if row else (None,):
            record = _with(_pretended(item), (at, key), "지어낸 값")
            faults = proofs.record_faults(record)
            assert len(faults) == 1 and key in faults[0]
            assert "지어낸 값" not in faults[0]
            assert (
                proofs.lock_faults(
                    VIRTUAL_ONLY_BROKER_TYPES, (), [record], NOW, [], False
                )
                != []
            )
            with pytest.raises(ValueError):
                proofs.judge([record])
    (tmp_path / "A4-1.json").write_text(json.dumps({**_pretended("A4"), key: "모름"}))
    with pytest.raises(ValueError, match=key):
        proofs.read_records(tmp_path)


@in_one_test(
    "value",
    [
        "EGW00201",
        "IGW00001",
        "OPSQ0002",
        "",
        "완료됨",
        "0012345678",
        "2031-01-02",
        "2031-13",
        "매수,매도",
        1,
        True,
        0.5,
    ]
    + [["완료"], {"완료": "완료"}],
    ids=repr,
)
def test_a_value_outside_the_list_is_refused(value: Any) -> None:
    for item in TABLE:
        for spot in _spots(item):
            record = _with(_pretended(item), spot, value)
            faults = proofs.record_faults(record)
            assert len(faults) == 1, (item, spot)
            assert not value or str(value) not in faults[0].replace(item, "")
        for record in ({**_pretended(item), "item": value}, value):
            assert proofs.record_faults(record) == ["항목을 모르는 기록"]


def test_the_cells_are_the_written_ones() -> None:
    assert list(proofs.LOOKS) == list(TABLE)
    assert proofs.JUDGED == JUDGED
    for item, (cells, row) in TABLE.items():
        look = proofs.LOOKS[item]
        assert (set(look.cells), set(look.rows)) == (set(cells), set(row)), item
        for key, cell in {**look.cells, **look.rows, **proofs.HEAD}.items():
            good, rest = {**HEAD, **cells, **row}[key]
            if cell.pattern:
                continue
            listed = {t for t in (cell.good, cell.bad, cell.short) if t}
            assert {v for t in listed for v in t.split(",")} == {
                *_values(good),
                *_values(rest),
            }, (item, key)
        record = _pretended(item)
        if not row:
            assert proofs.record_faults({**record, "rows": []}) != []
        else:
            assert proofs.record_faults({**record, "rows": {}}) != []
            assert proofs.record_faults({**record, "rows": ["a"]}) != []


def test_the_folder_takes_only_named_records(tmp_path: Path) -> None:
    text = json.dumps(_pretended("A4"), ensure_ascii=False)
    keep = tmp_path / ".gitkeep"
    keep.touch()
    (tmp_path / "A4-12.json").write_text(text, "utf-8")
    assert proofs.read_records(tmp_path) == [_pretended("A4")]
    twice = text.replace('"left"', '"left": "0이 아니다", "left"')
    for name, body in (
        ("A5-1.json", text),
        ("A3-1.json", text),
        ("A11-1.json", text),
        ("day.json", text),
        ("A4-20310102.json", text),
        ("A4-1.txt", text),
        ("memo.md", ""),
        ("A4-2.json", twice),
        ("A4-3.json", "{"),
    ):
        extra = tmp_path / name
        extra.write_text(body, "utf-8")
        with pytest.raises(ValueError):
            proofs.read_records(tmp_path)
        extra.unlink()
    keep.write_text("0", "utf-8")
    with pytest.raises(ValueError):
        proofs.read_records(tmp_path)
    keep.unlink()
    keep.mkdir()
    with pytest.raises(ValueError):
        proofs.read_records(tmp_path)


# ── T2 메뉴 ─────────────────────────────────────────────────────────────────

LIVE_ITEMS = {"A2", "A3", "A4", "A6", "A10", CLOCKED}
TIDIES, CONFIRMS = "접수 여부를 모르는 주문의 정리", "취소의 확인"


def _subsets(items: Iterable[Any]) -> list[frozenset[Any]]:
    known = list(items)
    sizes = range(len(known) + 1)
    return [frozenset(s) for n in sizes for s in itertools.combinations(known, n)]


def _answers(stood: Iterable[str]) -> dict[str, Any]:
    """그 항목만 선 답. 나머지는 빠졌다."""
    every = (*JUDGED, CLOCKED)
    return dict.fromkeys(every, Verdict.VAGUE) | dict.fromkeys(stood, Verdict.STOOD)


@in_one_test("item", ["A1", "B4"])
def test_a_record_against_closes_the_whole_menu(item: str) -> None:
    for verdict in Verdict:
        answers = _answers(LIVE_ITEMS) | {item: verdict}
        want = {"실전", TIDIES, CONFIRMS}
        want = set() if verdict is Verdict.COUNTER else want
        assert proofs.opened(ALL, answers, []) == want, verdict


def test_the_menu_is_the_written_one() -> None:
    """근거의 모든 부분집합과 전제의 모든 부분집합. 공개 자료가 모자라면 0이다."""
    count = 0
    for listed, items in itertools.product(
        _subsets(HistoryProof), _subsets(LIVE_ITEMS)
    ):
        want = set()
        if items == LIVE_ITEMS:
            want = {"실전"}
            want |= {TIDIES} if LOCAL in listed else set()
            want |= {CONFIRMS} if {LOCAL, ONCE, DONE, FINAL} <= listed else set()
        assert proofs.opened(listed, _answers(items), []) == want, (listed, items)
        assert proofs.opened(listed, _answers(items), [proofs.DAY]) == set()
        count += 1
    assert count == 16 * 64


def _asks_nothing(tree: ast.AST) -> set[ast.AST]:
    """``history_proved(..., frozenset())`` 의 이름."""
    return {
        node.func
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and len(node.args) == 2
        and ast.unparse(node.args[1]) == "frozenset()"
    }


def callers(sources: dict[str, str]) -> list[tuple[str, str]]:
    """근거를 묻는 (파일, 함수). ``history_proved`` 를 다른 이름으로 가져온 것도 센다.

    빈 집합을 그 자리에서 적어 부르는 것은 목록을 쓰는 어댑터인지만 물으므로 뺀다.
    """
    name = "history_proved"
    return sorted(
        (path, owner)
        for path, source in sources.items()
        if name in source
        for tree in [ast.parse(source)]
        for plain in [_asks_nothing(tree)]
        for node, owner in _walk(tree)
        if node not in plain
        and (
            (isinstance(node, ast.Attribute) and node.attr == name)
            or (isinstance(node, ast.Name) and node.id == name)
            or (isinstance(node, ast.Constant) and node.value == name)
            or (isinstance(node, ast.alias) and node.name == name and node.asname)
        )
    )


def _sites() -> list[tuple[str, str]]:
    return sorted(site for _, site in proofs.FEATURES.values())


def test_every_reader_of_the_proofs_is_on_the_menu() -> None:
    assert callers(_sources()) == _sites()
    assert _sites() == [
        (POLLER, "FillReconcileScheduler.__init__"),
        (CONFIRM, "CancelConfirm._query"),
    ]
    assert proofs.FEATURES["취소의 확인"][0] == NEEDED
    assert proofs.FEATURES["접수 여부를 모르는 주문의 정리"][0] == fill_scheduler._DATED
    assert proofs.LIVE_PROOFS == frozenset()


def test_control_a_question_for_no_proof_that_begins_to_ask_is_caught() -> None:
    at = "        if history_proved(self._broker, frozenset()) is None:\n"
    changed = _changed(POLLER, at, at.replace("frozenset()", "_DATED"))
    assert callers(changed) != _sites()


@in_one_test(
    "line",
    [
        "        history_proved(broker, NEEDED)\n",
        "        base.history_proved(broker, NEEDED)\n",
        '        getattr(base, "history_proved")(broker, NEEDED)\n',
        "        from ante.broker.base import history_proved as proved\n",
    ],
    ids=["same_function", "module", "getattr", "alias"],
)
def test_control_a_reader_without_a_row_is_caught(line: str) -> None:
    for at in (
        "            if history_proved(broker, NEEDED) is not True:\n",
        "        batch, rows = list(line.waiting), None\n",
    ):
        indent = at[: len(at) - len(at.lstrip())]
        changed = _changed(CONFIRM, at, indent + line.lstrip() + at)
        assert callers(changed) != _sites()


# ── 공개 자료의 기록 ─────────────────────────────────────────────────────────

TODAY = "2032-06-15"
SHOWN = "tests/unit/test_made_up.py::test_made_up"
RUNS = {SHOWN, *(f"tests/unit/test_apart.py::{name}" for name in proofs.REVEALS)}
"지어낸 드러내는 테스트와, 넷이 모두 있는 저장소."
PORTAL = "https://apiportal.koreainvestment.com/a"
SAMPLES = "https://github.com/koreainvestment/open-trading-api/tree/main/a"
STRANGER = "https://example.com/a"


def _source(kind: str, url: str, *tells: str, read: str = "2031-01-02") -> dict:
    return {"kind": kind, "url": url, "read": read, "tells": list(tells)}


def _public(**changed: Any) -> dict[str, Any]:
    """서는 기록을 흉내 낸 것."""
    return {
        "says": [_source("명세", PORTAL, "응답", "질의")],
        "against": [_source("남의 관측", STRANGER, "응답")],
        "reveals": [SHOWN],
        **changed,
    }


def _lack(record: Any, tests: Iterable[str] = RUNS, today: str = TODAY) -> list[str]:
    return list(proofs.sources_lack({"day.json": record}, {*tests}, today))


def _one(**changed: Any) -> dict[str, Any]:
    return _public(says=[{**_public()["says"][0], **changed}])


WRONG: dict[str, Any] = {
    "기록이 없다": None,
    "객체가 아니다": [_public()],
    "출처가 없다": _public(says=[]),
    "공식의 출처가 없다": _public(
        says=[
            _source("남의 관측", PORTAL, "응답", "질의"),
            _source("다른 구현", SAMPLES, "응답", "질의"),
        ]
    ),
    "응답이 없다": _public(
        says=[_source("명세", PORTAL, "질의"), _source("남의 관측", STRANGER, "응답")]
    ),
    "질의가 없다": _public(
        says=[_source("명세", PORTAL, "응답"), _source("다른 구현", STRANGER, "질의")]
    ),
    "읽은 날이 없다": _one(read=""),
    "읽은 날의 칸이 없다": _public(
        says=[{k: v for k, v in _public()["says"][0].items() if k != "read"}]
    ),
    "읽은 날이 앞날이다": _one(read="2032-06-16"),
    "읽은 날이 날짜가 아니다": _one(read=20310102),
    "없는 달": _one(read="2031-19-39"),
    "없는 날": _one(read="2031-02-30"),
    "모르는 종류": _one(kind="소문"),
    "모르는 칸": _one(memo="지어낸 글"),
    "아무것도 말하지 않는다": _one(tells=[]),
    "모르는 말": _one(tells=["응답", "질의", "번호"]),
    "말의 꼴이 다르다": _one(tells="응답"),
    "http": _one(url=PORTAL.replace("https", "http")),
    "남의 자리": _one(url=STRANGER),
    "이름만 닮은 자리": _one(url="https://apiportal.koreainvestment.com.example.com/a"),
    "앞에 붙인 자리": _one(url="https://apiportal.koreainvestment.com@example.com/a"),
    "다른 저장소": _one(url="https://github.com/koreainvestment/open-trading-api-x/a"),
    "거슬러 오른 자리": _one(url=f"{SAMPLES}/../../../../../someone/a"),
    "가려 적고 거슬러 오른 자리": _one(url=f"{SAMPLES}/%2e%2E/%2e%2e/%2e./b"),
    "against의 칸이 없다": {k: v for k, v in _public().items() if k != "against"},
    "against가 목록이 아니다": _public(against=None),
    "against의 꼴이 다르다": _public(against=[{"url": STRANGER}]),
    "against의 날이 앞날이다": _public(
        against=[_source("남의 관측", STRANGER, "응답", read="2033-01-01")]
    ),
    "reveals가 비었다": _public(reveals=[]),
    "reveals의 칸이 없다": {k: v for k, v in _public().items() if k != "reveals"},
    "없는 테스트": _public(reveals=[SHOWN, "tests/unit/test_made_up.py::test_gone"]),
    "파일이 다르다": _public(reveals=[SHOWN.replace("made_up.py", "other.py")]),
    "칸이 하나 더 있다": _public(proofs=["LOCAL_DATE"]),
}


@in_one_test("name", list(WRONG))
def test_a_public_record_with_a_wrong_cell_does_not_stand(name: str) -> None:
    assert _lack(WRONG[name]) == [proofs.DAY]
    live = _live()
    faults = proofs.lock_faults(OPEN, (), live, NOW, _lack(WRONG[name]), True)
    assert faults == [f"실전에 모자란 것: {proofs.DAY}"]


def test_a_whole_public_record_stands() -> None:
    assert _lack(_public()) == []
    assert _lack(_public(against=[])) == []
    parted = [_source("FAQ", PORTAL, "응답"), _source("공식 예제", SAMPLES, "질의")]
    assert _lack(_public(says=parted)) == []
    assert _lack(_one(read=TODAY)) == []


def test_nothing_but_the_day_stands_by_a_public_record() -> None:
    """근거와 항목마다 같은 꼴의 기록을 넣어도 서는 것은 0이다."""
    assert proofs.SOURCED == {"day.json": "날짜의 자료"}
    assert "세우는 것은 날짜의 자료 하나다" in _section()
    names = [proof.name for proof in HistoryProof] + [*TABLE, CLOCKED]
    for name in names:
        record = {"item": name, **_public()}
        assert proofs.record_faults(record) != [], name
        with pytest.raises(ValueError):
            proofs.judge([record])
        sources = {f"{name}.json": _public(), f"{name.lower()}.json": _public()}
        assert proofs.DAY in proofs.sources_lack(sources, RUNS, TODAY)
        sources["day.json"] = _public()
        assert proofs.sources_lack(sources, RUNS, TODAY) == []
    assert proofs.judge([]).proofs == set() == _stood(proofs.judge([]))
    for proof in HistoryProof:
        fault = [f"기록이 세우지 않은 근거: {proof.name}"]
        assert proofs.lock_faults(CLOSED, {proof}, [], NOW, [], False) == fault
        assert proofs.lock_faults(OPEN, {proof}, _live(), NOW, [], True) == fault
    assert "`LOCAL_DATE`를 세우지 못한다" in _section()


def test_the_folder_of_the_public_records_takes_only_the_listed_name(
    tmp_path: Path,
) -> None:
    (tmp_path / "day.json").write_text(json.dumps(_public()), "utf-8")
    assert public.read_sources(tmp_path, proofs) == {"day.json": _public()}
    (tmp_path / "LOCAL_DATE.json").write_text(json.dumps(_public()), "utf-8")
    with pytest.raises(ValueError):
        public.read_sources(tmp_path, proofs)


def test_a_public_record_with_a_key_twice_is_refused(tmp_path: Path) -> None:
    """뒤의 빈 목록이 앞의 반대의 자료를 가린다."""
    text = json.dumps(_public(), ensure_ascii=False)
    twice = text.replace('"reveals"', '"against": [], "reveals"')
    assert json.loads(twice)["against"] == []
    (tmp_path / "day.json").write_text(twice, "utf-8")
    with pytest.raises(ValueError, match="겹친 열쇠"):
        public.read_sources(tmp_path, proofs)


AGAINST = {
    ("남의 관측", "https://github.com/mgh3326/auto_trader/pull/1602"),
    ("남의 관측", "https://github.com/seungrye/slowmade-duckdns-org/issues/527"),
    ("다른 구현", "https://github.com/Soju06/python-kis"),
    ("다른 구현", "https://github.com/smallfish06/krsec"),
}
"찾은 반대의 자료와 가르지 못하는 자료. 하나도 빼지 않는다."


def test_the_record_of_today_leaves_out_nothing_that_was_found_against_it() -> None:
    record = public.read_sources(public.FOLDER, proofs)["day.json"]
    assert {(one["kind"], one["url"]) for one in record["against"]} >= AGAINST
    said = SPEC.read_text("utf-8")
    assert "공개 구현 둘은 관측의 글 없이 한국 시각으로 읽고" in said
    assert "두 날짜가 같은 주문이라 가르지 못한다" in said


RUNNING = "def test_a():\n    assert made() == 1\n"
PARAMS = "@pytest.mark.parametrize('n', {})\n"
STILL = {
    "없다": "def test_b():\n    pass\n",
    "건너뛴다": "@pytest.mark.skip(reason='x')\n" + RUNNING,
    "조건으로 건너뛴다": "@pytest.mark.skipif(True, reason='x')\n" + RUNNING,
    "실패를 받는다": "@pytest.mark.xfail\nasync " + RUNNING,
    "모듈의 표지": "pytestmark = pytest.mark.skip\n" + RUNNING,
    "모듈을 건너뛴다": "pytest.skip('x', allow_module_level=True)\n" + RUNNING,
    "몸에서 건너뛴다": "def test_a():\n    pytest.skip('x')\n",
    "함수의 안": "def make():\n    def test_a():\n        pass\n",
    "몸이 비었다": "def test_a():\n    pass\n",
    "글뿐이다": 'def test_a():\n    """본다."""\n',
    "단언이 없다": "def test_a():\n    made()\n",
    "단언이 늘 참이다": "def test_a():\n    assert True\n",
    "단언의 앞에서 돌아간다": "def test_a():\n    return\n    assert made() == 1\n",
    "부르지 않는 함수의 단언": "def test_a():\n    def f():\n        assert made()\n",
    "빈 매개변수": PARAMS.format("[]") + RUNNING,
    "이름으로 준 빈 매개변수": PARAMS.format("argvalues=()") + RUNNING,
    "빈 모아 도는 칸": "@in_one_test('n', [])\n" + RUNNING,
    "뒤에 덮였다": RUNNING + "@pytest.mark.skip\n" + RUNNING,
}


@in_one_test("name", list(STILL))
def test_a_skipped_test_counts_as_none(name: str, tmp_path: Path) -> None:
    assert "test_a" not in public.living(STILL[name])
    folder = tmp_path / "tests" / "unit"
    folder.mkdir(parents=True)
    (folder / "test_x.py").write_text(STILL[name], "utf-8")
    assert public.living_tests(tmp_path, {"test_a"}) == set()
    (folder / "test_y.py").write_text(RUNNING, "utf-8")
    assert public.living_tests(tmp_path, {"test_a"}) == {"tests/unit/test_y.py::test_a"}


RUNS_STILL = {
    "단언이 있다": RUNNING,
    "매개변수가 있다": PARAMS.format("[1]") + RUNNING,
    "되풀이의 안의 단언": "def test_a():\n    for n in made():\n        assert n\n",
}


@in_one_test("name", list(RUNS_STILL))
def test_a_test_that_asserts_is_counted(name: str) -> None:
    assert public.living(RUNS_STILL[name]) == {"test_a"}


def test_the_named_tests_of_today_are_counted() -> None:
    """이름이 적힌 테스트 가운데 아직 없는 하나만 빠진다."""
    named = public.read_sources(public.FOLDER, proofs)["day.json"]["reveals"]
    wanted = {*proofs.REVEALS, *(one.split("::")[1] for one in named)}
    found = public.living_tests(ROOT, wanted)
    assert {*named} <= found
    assert wanted - {one.split("::")[1] for one in found} == {LATER}
    assert len(found) >= 4


# ── T3 잠금 ─────────────────────────────────────────────────────────────────

OPEN = frozenset({"mock", "test"})
CLOSED = OPEN | {"kis-overseas"}
SWITCH = "켜진 접수의 시각"
GAPS = ("A2", "A3", "A4", "A6", "A10", CLOCKED)
"실전에 드는 점검의 항목. A10은 기록 하나가 둘을 세운다."
TIMED = "test_a_row_of_another_time_is_not_ours"
"접수의 시각을 드러내는 테스트."
LATER = "test_the_switch_on_blocks_no_later_than_before"
"켠 스위치가 매수를 늦게 막지 않음을 보는 테스트. 아직 없다."


def _live(*but: str) -> list[dict[str, Any]]:
    """실전의 항목을 모두 세우는 기록."""
    items = ("A2", "A3", "A4", "A6", "A10")
    return [_pretended(item) for item in items if item not in but]


def _short(*gaps: str) -> list[str]:
    return [f"실전에 모자란 것: {gap}" for gap in gaps]


def _now() -> str:
    return f"{clock.now(ZoneInfo('Asia/Seoul')):%Y-%m-%d}"


def _switched() -> bool:
    """제품의 등록부의 어댑터가 실전의 설정에서 주는 답."""
    made = BROKER_REGISTRY["kis-overseas"]({**CONFIG, "is_paper": False})
    assert (made.is_paper, type(made).time_switch) == (False, made.splits_by_time)
    return made.splits_by_time


def test_the_product_opens_nothing_without_a_record() -> None:
    listed = BROKER_REGISTRY["kis-overseas"].history_proofs
    records, today = proofs.read_records(FOLDER), _now()
    faults = proofs.lock_faults(
        VIRTUAL_ONLY_BROKER_TYPES,
        listed,
        records,
        today[:7],
        public.lacking(proofs, today),
        _switched(),
    )
    assert faults == []


def test_the_public_record_of_today_leaves_the_account_shut() -> None:
    """지금의 자료와 스위치로 가상 전용의 줄을 지우면 스위치와 넷째 테스트와 항목
    여섯이 모자라다. 하나씩 채워도 다 서기 전에는 붉고, 기록을 다 채우고 스위치를 켜도
    넷째 테스트가 없으면 붉다."""
    lack = public.lacking(proofs, _now())
    assert (lack, _switched()) == ([LATER], False)
    walls = "없는 실제의 기록과 꺼진 스위치와 없는 넷째 테스트다"
    assert walls in _section() and "넷째 테스트는 아직 없다" in _section()
    for listed in (set(), {LOCAL}):
        faults = proofs.lock_faults(OPEN, listed, [], NOW, lack, _switched())
        assert faults[-len(GAPS) - 2 :] == _short(LATER, SWITCH, *GAPS)
    items = ("A2", "A3", "A4", "A6", "A10")
    for some in _subsets(items):
        records = [_pretended(item) for item in some]
        left = [gap for gap in GAPS if gap[:3].rstrip("의") not in some]
        faults = proofs.lock_faults(OPEN, (), records, NOW, lack, _switched())
        assert faults == _short(LATER, SWITCH, *left), some
    for listed, records in (((), _live()), (CAN, _all_but())):
        faults = proofs.lock_faults(OPEN, listed, records, NOW, lack, True)
        assert faults == _short(LATER)


def _switch_sites(sources: dict[str, str]) -> list[tuple[str, str]]:
    """스위치의 이름을 적은 자리의 (파일, 글). 읽는 자리 하나는 뺀다.

    값을 쓰는 것, 지우는 것, 이름을 글자나 인자로 적은 것을 센다."""
    found = []
    for file, source in sources.items():
        if "time_switch" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            named = "time_switch" in (
                getattr(node, "id", None),
                getattr(node, "attr", None),
                getattr(node, "arg", None),
                getattr(node, "value", None),
            )
            if named and not isinstance(getattr(node, "ctx", None), ast.Load):
                found.append((file, type(node).__name__))
    return found


OVERSEAS = "src/ante/broker/kis_overseas.py"


def test_the_switch_is_written_only_on_its_class() -> None:
    """제품에서 스위치를 켜는 길은 클래스의 줄 하나를 고치는 것뿐이다."""
    source = (ROOT / OVERSEAS).read_text("utf-8")
    assert source.count("\n    time_switch: bool = False\n") == 1
    assert _switch_sites(_sources()) == [(OVERSEAS, "Name")]


@pytest.mark.parametrize(
    "line",
    [
        "self.time_switch = True",
        "made.time_switch: bool = config['x']",
        "setattr(made, 'time_switch', True)",
        "made.__dict__.update(time_switch=True)",
        "class Other(Base):\n    time_switch = True",
        "del made.time_switch",
    ],
)
def test_control_another_way_to_the_switch_is_caught(line: str) -> None:
    sites = _switch_sites({**_sources(), "src/ante/other.py": line})
    assert sites[-1][0] == "src/ante/other.py"
    assert _switch_sites({"x.py": "on = made.time_switch"}) == []


def test_opening_with_the_time_switch_off_is_caught() -> None:
    """나머지가 모두 서도 스위치가 꺼진 채 열면 붉다. 가상 전용이면 꺼져 있어도 된다."""
    for listed, records in (((), _live()), (CAN, _all_but())):
        found = proofs.lock_faults(OPEN, listed, records, NOW, [], False)
        assert found == _short(SWITCH)
        assert proofs.lock_faults(CLOSED, listed, records, NOW, [], False) == []


def test_a_test_that_is_gone_keeps_the_live_account_shut() -> None:
    names = [name for name in proofs.REVEALS]
    assert names == [
        "test_the_rows_of_two_times_are_not_folded",
        "test_the_two_orders_of_one_number_are_held_off",
        TIMED,
        LATER,
    ]
    assert all(f"`{name}`" in _section() for name in names)
    for gone in _subsets(names):
        tests = {one for one in RUNS if one.split("::")[1] not in gone}
        lack = _lack(_public(), tests)
        assert lack == [name for name in names if name in gone]
        assert proofs.lock_faults(OPEN, (), _live(), NOW, lack, True) == _short(*lack)
        assert proofs.lock_faults(CLOSED, (), _live(), NOW, lack, False) == []


def test_a_record_against_the_date_wins_over_the_public_one() -> None:
    """A1을 보지 못했거나 애매하면 막지 않고, 반례가 하나라도 있으면 막는다."""
    assert "A1의 반례가 있으면 날짜의 자료가 있어도 실전이 열리지 않는다" in _section()
    for state, records in _states("A1").items():
        against = state in ("아니다", "반례")
        faults = proofs.lock_faults(OPEN, (), [*_live(), *records], NOW, [], True)
        assert faults == (_short("A1") if against else []), state
        found = proofs.judge([*_all_but("A1"), *records])
        opened = proofs.opened(found.proofs, found.items, [])
        assert opened == (set() if against else opened | {"실전"})
        assert (TIDIES in opened) is (state == "서다")


def test_opening_without_the_time_judgement_is_caught() -> None:
    """A10의 (나)가 모르거나 다르거나 없으면 나머지가 모두 서고 스위치가 켜져 있어도
    붉다. 가상 전용인 채 스위치만 켜도 붉다."""
    whole = _pretended("A10")
    for value in ("모름", None, "그 밖"):
        for at in range(3):
            records = [*_live("A10"), _with(whole, (at, "times"), value)]
            faults = proofs.lock_faults(OPEN, (), records, NOW, [], True)
            assert faults == _short(CLOCKED), (value, at)
            shut = proofs.lock_faults(CLOSED, (), records, NOW, [], True)
            assert shut == [f"기록이 세우지 않은 것: {SWITCH}"], (value, at)
            off = proofs.lock_faults(OPEN, (), records, NOW, [], False)
            assert off == _short(SWITCH, CLOCKED), (value, at)
            assert proofs.lock_faults(CLOSED, (), records, NOW, [], False) == []
    faults = proofs.lock_faults(OPEN, (), _live("A10"), NOW, [], True)
    assert faults == _short("A10", CLOCKED)
    assert proofs.lock_faults(CLOSED, (), [], NOW, [], True) != []
    assert proofs.lock_faults(CLOSED, (), _live(), NOW, [], True) == []


def test_a_record_of_a_month_to_come_is_caught() -> None:
    """지어낸 기록의 달은 2031년 1월이다. 모르거나 빠진 달은 서지 않을 뿐이다."""
    fault = ["앞날의 달을 적은 기록이 있다"]
    for now, faults in (("2030-12", fault), ("2031-01", []), ("2031-02", [])):
        assert proofs.lock_faults(OPEN, {LOCAL}, _all_but(), now, [], True) == faults
        assert proofs.lock_faults(CLOSED, (), _all_but(), now, [], False) == faults
    for month in ("모름", None):
        vague = _with(_pretended("A7"), (None, "month"), month)
        assert proofs.lock_faults(CLOSED, (), [vague], "2030-12", [], False) == []
    broken = _with(_pretended("A7"), (None, "month"), 203101)
    assert proofs.lock_faults(CLOSED, (), [broken], "2030-12", [], False) not in (
        [],
        fault,
    )


def test_opening_with_whole_records_passes() -> None:
    """실전의 행만 세운 것과 세울 수 있는 것을 모두 세운 것."""
    assert proofs.lock_faults(OPEN, (), _live(), NOW, [], True) == []
    assert proofs.lock_faults(OPEN, CAN, _all_but(), NOW, [], True) == []


@in_one_test("item", ["A2", "A3", "A4", "A6", "A10"])
def test_every_premise_that_does_not_stand_is_caught(item: str) -> None:
    for state, records in _states(item).items():
        found = proofs.lock_faults(OPEN, (), [*_live(item), *records], NOW, [], True)
        assert (found == []) is (state == "서다"), state


@in_one_test(("item", "proof"), [("B2", DONE), ("B3", FINAL)])
def test_a_listed_proof_with_a_record_against_it_is_caught(
    item: str, proof: HistoryProof
) -> None:
    records = [*_all_but(item), *_states(item)["반례"]]
    fault = f"기록이 세우지 않은 근거: {proof.name}"
    assert proofs.lock_faults(CLOSED, CAN, records, NOW, [], False) == [fault]


def test_an_order_that_outlived_the_day_keeps_the_live_account_shut() -> None:
    """본 적이 없거나 애매하면 막지 않고, 넘겨 산 기록이 하나라도 있으면 막는다."""
    assert "넘겨 산 주문의 기록이 하나라도 있으면 실전을 막는다" in _section()
    for state, records in _states("B4").items():
        known = [*_all_but("B4"), *records]
        want = _short("B4") if state in ("아니다", "반례") else []
        assert proofs.lock_faults(OPEN, (), known, NOW, [], True) == want, state
        assert proofs.lock_faults(CLOSED, (), known, NOW, [], False) == [], state
        assert proofs.judge(known).proofs == CAN


def test_the_limits_of_the_spec_are_those_of_the_lock() -> None:
    """꼴만 맞는 코드를 받고, 판정하지 않는 항목의 기록이 없어도 막지 않는다."""
    said = _section()
    assert "꼴만 맞는 응답의 코드" in said
    for item in ("A4", "B2"):
        unknown = _with(_pretended(item), (None, "code"), "ZZZZ9999")
        assert proofs.record_faults(unknown) == []
    assert "여기에 없는 것은 판정하지 않고, 실전을 막지도 않는다" in said
    for gone in ("A5", "A9", "B1", "B6", "A11"):
        assert proofs.record_faults({"item": gone}) == ["항목을 모르는 기록"]
    assert proofs.lock_faults(OPEN, (), _live(), NOW, [], True) == []
    assert "드러내는 테스트의 단언이 충분한가" in said
    assert "드러내는 테스트가 실제로 도는가" in said
    assert "몸에 바로 적은 단언이 없거나 매개변수에 빈 목록을 글자로 적은 것" in said
    borrowed = "from elsewhere import later\n@later\n" + RUNNING
    assert public.living(borrowed) == {"test_a"}
    assert "`reveals`가 날짜의 틀림을 드러내는 테스트인가" in said
    assert _lack(_public(reveals=[sorted(RUNS)[0]])) == []
    assert "공개 자료가 그 말을 하는가, 반대의 자료를 빠뜨리지 않았는가" in said
    assert _lack(_public(against=[])) == []
    assert "B3의 5분은 점검에서 정해 둔 마지막 읽기의 때" in said
    early = _with(_pretended("B3"), (None, "read"), "1분 뒤")
    assert proofs.judge([early]).proofs == set()
    assert proofs.judge([_pretended("B3")]).proofs == {FINAL}


def test_a_record_against_it_that_is_taken_away_is_not_seen() -> None:
    """스펙의 한계다. 지우거나 「모름」으로 바꾼 반례와 오래된 달을 잠금은 모른다."""
    said = _section()
    assert "반례의 기록을 지우거나 「모름」으로 바꾸는 것, 달이 오래된 기록" in said
    whole = _all_but()
    against = _with(_pretended("B3"), (None, "later"), "늘었다")
    hidden = _with(against, (None, "later"), "모름")
    old = [_with(one, (None, "month"), "2001-01") for one in whole]
    assert proofs.lock_faults(OPEN, CAN, [*whole, against], NOW, [], True) != []
    for records in (whole, [*whole, hidden], old):
        assert proofs.lock_faults(OPEN, CAN, records, NOW, [], True) == []


# ── 스펙 ─────────────────────────────────────────────────────────────────────


def _section() -> str:
    text = SPEC.read_text("utf-8")
    return text.split("### 실제 계좌의 점검\n")[1].split("\n### ")[0]


def _rows(after: str) -> list[list[str]]:
    lines = _section().split(after)[1].split("\n|---")[1].splitlines()[1:]
    table = itertools.takewhile(lambda line: line.startswith("|"), lines)
    return [[cell.strip() for cell in line.strip("|").split("|")] for line in table]


def test_the_table_of_the_spec_is_the_judged_one() -> None:
    rows = {row[0]: row for row in _rows("**판정**")}
    assert list(rows) == list(TABLE)
    named = {
        proof.name: {item for item, row in rows.items() if f"`{proof.name}`" in row[2]}
        for proof in HistoryProof
    }
    assert named == {
        "LOCAL_DATE": {"A1"},
        "NUMBER_ONCE": set(),
        "CANCEL_DONE": {"B2"},
        "FILLS_FINAL": {"B3"},
    }
    noted = {item for item, row in rows.items() if row[2] == "적기만 한다"}
    assert noted == set(TABLE) - set(JUDGED)
    assert proofs.SEEN_WITHIN == fill_scheduler.UNSEEN_POLLS == 3
    assert "셋째 폴" in rows["A2"][2]
    assert "조회의 끝을 그 행의 현지 날짜로 두고 물어도 그 행이 왔는가" in rows["A1"][1]
    assert "5분 뒤나 더 늦게" in rows["B3"][1]
    assert "A1과 B4의 반례의 기록이 없다" in _section()
    assert "앞날의 달을 적은 기록이 없다" in _section()


def test_the_menu_of_the_spec_is_the_script() -> None:
    """셋째 행부터는 둘째 행을, 넷째 행은 셋째 행의 근거도 든다."""
    none, live, tidies, confirms = _rows("**메뉴**")
    assert none == ["없음", "없음"]
    items = {
        *re.findall(r"\b[AB][1-9][0-9]?", live[0]),
        *([CLOCKED] if "A10의 둘" in live[0] else []),
    }
    assert (items, "날짜의 자료" in live[0]) == (LIVE_ITEMS, True)
    assert SWITCH in live[0]
    named = [
        {HistoryProof[word] for word in re.findall(r"`([A-Z_]+)`", row[0])}
        for row in (live, tidies, confirms)
    ]
    held = [named[0], named[1], named[1] | named[2]]
    names = [row[1] for row in (live, tidies, confirms)]
    assert names == [proofs.LIVE, *proofs.FEATURES]
    assert held == [proofs.LIVE_PROOFS, *(more for more, _ in proofs.FEATURES.values())]
    for proof, name in zip(held, names, strict=True):
        assert name in proofs.opened(proof, _answers(items), [])


def test_the_spec_says_what_the_live_row_opens() -> None:
    """실전의 근거와 전제만 서면 취소는 나가지만 확인은 열리지 않는다."""
    assert f"- {proofs.LIVE_MEANS}\n" in _section()
    only_live = proofs.opened(proofs.LIVE_PROOFS, _answers(proofs.LIVE_ITEMS), [])
    assert only_live == {proofs.LIVE}


def test_the_spec_says_there_is_no_record_while_there_is_none() -> None:
    said = "실제의 기록은 아직 없다" in _section()
    real = [r for r in proofs.read_records(FOLDER) if r.get("source") == "실제"]
    assert said is (not real)
