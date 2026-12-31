"""미국 통장의 점검의 판정, 메뉴, 기록의 꼴, 잠금을 잠근다 (#4031).

- 판정(T1): 항목의 상태와 칸의 값과 번호의 행의 차례를 전수로 돌려 손으로 적은 표와
  견준다. 애매하거나 빠진 칸에서 선 근거는 0이다.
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
from collections.abc import Iterable, Iterator
from datetime import date, datetime, time, timedelta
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
from tests.unit._one_test import in_one_test
from tests.unit.contracts.test_broker_departures import _changed, _sources, _walk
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
DAY = {"all_rows": ("모두", "일부")}
NUMBER = {
    "path": ("앱 도구", ""),
    "session": ("프리장 정규장의_자정_앞 정규장의_자정_뒤 애프터장", ""),
    "than_previous": ("처음 크다", "같다 작다"),
    "branch_to_previous": ("처음 같다", "다르다"),
}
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
    "A5": (DAY, NUMBER),
    "A6": (
        {},
        {"side": ("매수 매도", ""), "quantity": SAME, "price": SAME, "amount": SAME},
    ),
    "A7": ({"cash": LATE, "holdings": LATE}, {}),
    "A8": ({"fee_to_guide": ("같다 다르다", "")}, {}),
    "A9": ({"partial_cancel": ("있다 없다", "")}, {}),
    "B1": (DAY, NUMBER),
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
    "B6": ({"amended_quantity": ("전체_수량 남은_수량", "")}, {}),
    "B7": ({"dollars_to_app": ("같다 다르다", "")}, {}),
    "B8": ({"nyse_shown": ("보인다 안_보인다", "")}, {}),
}
"항목마다의 (칸, 행의 칸). 칸은 (서는 값, 서지 않는 값)이고 밑줄은 빈칸이다."
HEAD = {"source": ("실제", "만든_자료"), "month": ("2031-01 2031-12", "")}
SHORT = {("source", "만든 자료"), ("all_rows", "일부"), ("amended", "끝났다")} | {
    ("filled", "없다"),
    ("filled", "전부"),
    ("why", "다른 까닭"),
    ("read", "직후"),
    ("read", "1분 뒤"),
    ("branch_to_previous", "다르다"),
}
"서지 않으나 반례도 아닌 값."
JUDGED = ("A1", "A2", "A3", "A4", "A5", "A6", "B1", "B2", "B3", "B4")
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
    "A5": {ONCE},
    "B2": {DONE},
    "B3": {FINAL},
}
"그 항목이 서지 않으면 함께 서지 않는 근거. B1은 반례일 때만 번호의 근거를 거둔다."


def _values(texts: str) -> list[str]:
    return [text.replace("_", " ") for text in texts.split()]


def _day(item: str, *rows: tuple[str, str, str]) -> dict[str, Any]:
    """채번지점은 「처음」인 행 말고는 모두 앞의 행과 같다."""
    keys = ("path", "session", "than_previous", "branch_to_previous")
    made = [
        dict(zip(keys, (*row, "처음" if row[2] == "처음" else "같다"), strict=True))
        for row in rows
    ]
    return {
        "item": item,
        "source": "실제",
        "month": "2031-01",
        "all_rows": "모두",
        "rows": made,
    }


PRE, BEFORE, AFTER, LATE_HOURS = _values(NUMBER["session"][0])
WHOLE = (
    ("앱", PRE, "처음"),
    ("앱", BEFORE, "크다"),
    ("도구", AFTER, "크다"),
    ("앱", LATE_HOURS, "크다"),
)
APP_ONLY = tuple(("앱", session, than) for _, session, than in WHOLE)
BLANK = (("앱", BEFORE, "처음"), ("도구", AFTER, "크다"), ("앱", LATE_HOURS, "크다"))
"프리장과 정규장의 경계가 빈 날."


def _pretended(item: str) -> dict[str, Any]:
    """서는 기록을 흉내 낸 것."""
    if item in ("A5", "B1"):
        return _day(item, *WHOLE)
    cells, row = TABLE[item]
    record: dict[str, Any] = {"item": item}
    record |= {k: _values(good)[0] for k, (good, _) in {**HEAD, **cells}.items()}
    if row:
        rows = [
            {k: _values(good)[n % len(_values(good))] for k, (good, _) in row.items()}
            for n in range(2)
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
        "A5": ((1, "than_previous"), "작다"),
        "A6": ((0, "price"), "다르다"),
        "B1": ((1, "than_previous"), "같다"),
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
    lost = set().union(*(LOST.get(item, set()) for item in fallen))
    if states["B1"] in ("반례", "아니다"):
        lost.add(ONCE)
    return set(ALL) - lost


@pytest.fixture
def tool_rows_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    """취소를 보내는 명령이 생긴 뒤의 판정이다. 「도구」의 행을 받는다.

    지금의 판정은 받지 않아 번호의 근거가 서지 않는다. 그 근거가 선 뒤의 규칙을 보는
    테스트만 쓴다. 지금의 값은 ``test_no_row_of_the_tool_is_taken_yet`` 이 본다.
    """
    monkeypatch.setitem(proofs.NUMBERS, "path", proofs.Cell("앱,도구"))


def _tool_days() -> Iterator[tuple[tuple[str, str, str], ...]]:
    """넷까지의 행에서 「도구」의 행이 하나라도 있는 날."""
    yield from (d for d in _every_day() if "도구" in {path for path, _, _ in d})


def test_no_row_of_the_tool_is_taken_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    """「도구」의 행이 든 날은 서지 않고 반례도 아니다. 받으면 열넷이 선다."""
    whole = []
    for rows in _tool_days():
        found = proofs.judge([_day("A5", *rows), _day("B1", *rows)])
        assert found.proofs == set(), rows
        against = {than for _, _, than in rows} & {"같다", "작다"}
        for item in ("A5", "B1"):
            assert found.items[item] is not Verdict.STOOD, rows
            assert (found.items[item] is Verdict.COUNTER) is bool(against), rows
        if len(rows) == 4 and _numbers_stand(rows):
            whole.append(rows)
    for rows in whole:
        both = [_day("A5", *rows), _pretended("B1"), _day("B1", *APP_ONLY)]
        assert proofs.judge(both).proofs == set(), rows
    everything = _all_but()
    found = proofs.judge(everything)
    assert found.proofs == ALL - {ONCE}
    assert found.items["A5"] is Verdict.SHORT
    assert proofs.opened(found.proofs, found.items) == set()
    fault = "기록이 세우지 않은 근거: NUMBER_ONCE"
    assert proofs.lock_faults(OPEN, LISTED, everything, NOW) == [fault]
    assert proofs.lock_faults(OPEN, {LOCAL}, everything, NOW) != []
    assert "그 명령이 생기기 전에는 판정이 「도구」의 행을 받지 않아" in _section()
    monkeypatch.setitem(proofs.NUMBERS, "path", proofs.Cell("앱,도구"))
    stood = [proofs.judge([_day("A5", *rows)]).proofs == {ONCE} for rows in whole]
    assert stood == [True] * 14


@in_one_test("rest", ["서다", "기록이 없다"])
@pytest.mark.usefixtures("tool_rows_taken")
def test_every_pair_of_items_in_every_state(rest: str) -> None:
    states = {item: _states(item) for item in JUDGED}
    count = 0
    for one, other in itertools.combinations(JUDGED, 2):
        for first, second in itertools.product(states[one], states[other]):
            chosen = {**dict.fromkeys(JUDGED, rest), one: first, other: second}
            found = proofs.judge(r for i, s in chosen.items() for r in states[i][s])
            assert found.proofs == _expected(chosen), chosen
            assert _stood(found) == {i for i, s in chosen.items() if s == "서다"}, (
                chosen
            )
            count += 1
    assert count == 45 * 49


@pytest.mark.usefixtures("tool_rows_taken")
def test_the_two_records_of_the_numbers_in_every_state() -> None:
    """A5의 날에 빈 경계가 있으면 B1이 섰을 때만 번호의 근거가 선다."""
    blank = _day("A5", *BLANK)
    for state, records in _states("B1").items():
        found = proofs.judge([blank, *records])
        assert found.proofs == ({ONCE} if state == "서다" else set()), state
        assert found.items["A5"] is Verdict.SHORT
    for state, records in _states("A5").items():
        found = proofs.judge([_pretended("B1"), *records])
        assert found.proofs == ({ONCE} if state == "서다" else set()), state


@in_one_test("item", list(TABLE))
@pytest.mark.usefixtures("tool_rows_taken")
def test_every_value_of_every_cell(item: str) -> None:
    """칸 하나의 값만 바꾼다. 다른 항목의 답은 그대로이고 새로 서는 근거는 없다."""
    cells, row = TABLE[item]
    others = _all_but(item)
    for spot in _spots(item):
        good, rest = {**HEAD, **cells, **row}[spot[1]]
        for value in (*_values(good), *_values(rest), "모름", None):
            record = _with(_pretended(item), spot, value)
            assert proofs.record_faults(record) == []
            found = proofs.judge([*others, record])
            assert set(found.items) == set(JUDGED)
            assert all(found.items[i] is Verdict.STOOD for i in JUDGED if i != item)
            assert ALL - found.proofs <= LOST.get(
                item, {ONCE} if item == "B1" else set()
            )
            if value in _values(good) or item not in JUDGED:
                continue
            key = (spot[1], value)
            want = Verdict.COUNTER
            no_first = spot == (0, "branch_to_previous")
            if value in ("모름", None) or no_first:
                want = Verdict.VAGUE
            elif key in SHORT:
                want = Verdict.SHORT
            if item == "A4" and spot[1] in SHAPE:
                assert found.items["A4"] is Verdict.STOOD
            else:
                assert found.items[item] is want, (spot, value)
            if item != "B1" or want is Verdict.COUNTER:
                assert not found.proofs & LOST.get(
                    item, {ONCE} if item == "B1" else set()
                )


@in_one_test("item", JUDGED)
def test_no_two_vague_or_missing_cells_stand(item: str) -> None:
    for one, other in itertools.combinations(_spots(item), 2):
        for first, second in itertools.product(("모름", None), repeat=2):
            record = _with(_with(_pretended(item), one, first), other, second)
            found = proofs.judge([record])
            assert found.proofs == set()
            only_shape = item == "A4" and {one[1], other[1]} <= SHAPE
            assert _stood(found) == ({"A4"} if only_shape else set())


def test_the_dates_and_the_fills_need_both_kinds_of_rows() -> None:
    for item, key, kinds in (("A1", "row", "취소 매도"), ("A6", "side", "매수 매도")):
        for kind in kinds.split():
            record = _pretended(item)
            record["rows"] = [row for row in record["rows"] if row[key] == kind]
            assert len(record["rows"]) == 1
            assert proofs.judge([record]).items[item] is Verdict.SHORT
        assert proofs.judge([{**record, "rows": []}]).items[item] is Verdict.VAGUE


def _numbers_stand(rows: Iterable[tuple[str, str, str]]) -> bool:
    """번호의 근거를 다른 꼴로 적은 것. 넷까지의 행이면 구간마다 하나씩이다."""
    paths, sessions, than = zip(*rows, strict=True)
    return (
        set(paths) == {"앱", "도구"}
        and than == ("처음", *["크다"] * (len(than) - 1))
        and sessions == (PRE, BEFORE, AFTER, LATE_HOURS)
    )


def _every_day() -> Iterator[tuple[tuple[str, str, str], ...]]:
    paths, sessions = ("앱", "도구", "모름"), (PRE, BEFORE, AFTER, LATE_HOURS, "모름")
    than = ("처음", "크다", "같다", "작다", "모름")
    yield from itertools.product(itertools.product(paths, sessions, than), repeat=2)
    known = list(itertools.product(("앱", "도구"), sessions[:4]))
    for count in (3, 4):
        words = ("처음", *["크다"] * (count - 1))
        for places in itertools.product(known, repeat=count):
            yield tuple((*p, word) for p, word in zip(places, words, strict=True))


@pytest.mark.usefixtures("tool_rows_taken")
def test_every_order_of_the_numbers() -> None:
    stood = 0
    for rows in _every_day():
        found = proofs.judge([_day("A5", *rows)])
        assert (ONCE in found.proofs) is _numbers_stand(rows), rows
        stood += ONCE in found.proofs
    assert stood == 2**4 - 2


@pytest.mark.usefixtures("tool_rows_taken")
def test_every_branch_of_the_numbers() -> None:
    """번호가 커져도 채번지점이 한 번이라도 다르거나 모르면 서지 않는다."""
    stood = []
    values = ("처음", "같다", "다르다", "모름", None)
    for branches in itertools.product(values, repeat=len(WHOLE)):
        day = _day("A5", *WHOLE)
        for at, branch in enumerate(branches):
            day = _with(day, (at, "branch_to_previous"), branch)
        found = proofs.judge([day])
        assert found.items["A5"] is not Verdict.COUNTER
        if ONCE in found.proofs:
            stood.append(branches)
    assert stood == [("처음", "같다", "같다", "같다")]


@pytest.mark.usefixtures("tool_rows_taken")
def test_branches_told_apart_never_stand_even_for_one_run_of_numbers() -> None:
    """스펙의 대가다. 앱과 도구의 채번지점이 다르면 번호가 이어져 커져도 서지 않는다."""
    assert "앱과 도구의 채번지점이 다른 증권사에서는" in _section()
    known = [("앱", place) for place in (PRE, BEFORE, AFTER, LATE_HOURS)]
    for paths in itertools.product(("앱", "도구"), repeat=len(known)):
        words = ("처음", *["크다"] * (len(known) - 1))
        day = _day("A5", *zip(paths, (p for _, p in known), words, strict=True))
        both = len(set(paths)) == 2
        assert (ONCE in proofs.judge([day]).proofs) is both
        for at, (one, other) in enumerate(itertools.pairwise(paths), start=1):
            if one != other:
                day = _with(day, (at, "branch_to_previous"), "다르다")
        assert proofs.judge([day]).proofs == set()


def _record_rule(record: dict[str, Any], skip: Iterable[str] = ()) -> str:
    """기록 하나의 답을 손으로 적은 표에서 다시 정한 것."""
    cells, row = TABLE[record["item"]]
    rows = record.get("rows", [])
    seen = [(k, record.get(k), good) for k, (good, _) in {**HEAD, **cells}.items()]
    seen += [(k, one.get(k), good) for one in rows for k, (good, _) in row.items()]
    fallen = [(k, v) for k, v, good in seen if k not in skip and v not in _values(good)]
    if any(v not in ("모름", None) and (k, v) not in SHORT for k, v in fallen):
        return "반례"
    kinds = {"A1": ("row", 2), "A5": ("path", 2), "A6": ("side", 2)}
    key, count = kinds.get(record["item"], ("", 0))
    if fallen or (row and not rows) or len({one.get(key) for one in rows}) < count:
        return "안 섰다"
    if row is NUMBER:
        than = [one["than_previous"] for one in rows]
        at = [_values(NUMBER["session"][0]).index(one["session"]) for one in rows]
        branch = [one["branch_to_previous"] for one in rows]
        if than != ["처음", *["크다"] * (len(rows) - 1)] or at != sorted(at):
            return "안 섰다"
        if branch != ["처음", *["같다"] * (len(rows) - 1)]:
            return "안 섰다"
    return "섰다"


def _rule(records: list[dict[str, Any]]) -> tuple[set[HistoryProof], set[str]]:
    """(선 근거, 선 항목)을 다시 정한 것."""

    def stands(item: str, skip: Iterable[str] = ()) -> bool:
        found = {_record_rule(r, skip) for r in records if r["item"] == item}
        return "섰다" in found and "반례" not in found

    def crossed(*items: str) -> bool:
        days = [r for r in records if r["item"] in items and _record_rule(r) == "섰다"]
        met = [{one["session"] for one in day["rows"]} for day in days]
        edges = itertools.pairwise(_values(NUMBER["session"][0]))
        return all(any({*edge} <= day for day in met) for edge in edges)

    stood = {i for i in JUDGED if stands(i, SHAPE if i == "A4" else ())}
    against = any(r["item"] == "B1" and _record_rule(r) == "반례" for r in records)
    held = {
        LOCAL: "A1" in stood,
        ONCE: "A5" in stood and not against and crossed("A5", "B1"),
        DONE: stands("A4") and "B2" in stood,
        FINAL: "B3" in stood,
    }
    if not crossed("A5"):
        stood.discard("A5")
    return {proof for proof, good in held.items() if good}, stood


def _shaken(dice: random.Random, item: str) -> dict[str, Any]:
    """서는 기록에서 행의 수와 칸 몇을 아무렇게나 바꾼 것."""
    record = _pretended(item)
    if "rows" in record and dice.random() < 0.4:
        rows = record["rows"]
        kept = sorted(dice.sample(range(len(rows)), dice.randrange(len(rows) + 1)))
        record["rows"] = [rows[n] for n in kept]
        if kept and item in ("A5", "B1"):
            record["rows"][0] |= dict.fromkeys(
                ("than_previous", "branch_to_previous"), "처음"
            )
    cells, row = TABLE[item]
    for _ in range(dice.choice((0, 0, 0, 1, 2))):
        spots: list[tuple[int | None, str]] = [(None, k) for k in {**HEAD, **cells}]
        spots += [(n, k) for n in range(len(record.get("rows", []))) for k in row]
        spot = dice.choice(spots)
        good, rest = {**HEAD, **cells, **row}[spot[1]]
        values = [*_values(good), *_values(rest), "모름", None]
        record = _with(record, spot, dice.choice(values))
    return record


@pytest.mark.usefixtures("tool_rows_taken")
def test_shaken_records_stand_as_the_rule_written_apart() -> None:
    dice = random.Random(4031)
    stood = dict.fromkeys(HistoryProof, 0)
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


def test_no_repeated_number_alone_does_not_stand() -> None:
    """번호가 겹치지 않고 커져도 한 길뿐이거나 빈 경계가 있으면 서지 않는다."""
    app = [(("앱"), session, than) for _, session, than in WHOLE]
    ends, missed = (WHOLE[0], WHOLE[2]), (WHOLE[0], *WHOLE[2:])
    for rows in (app, BLANK, WHOLE[:3], WHOLE[1:3], ends, missed):
        first, *rest = rows
        day = _day("A5", (first[0], first[1], "처음"), *rest)
        assert proofs.judge([day]).proofs == set()
    assert proofs.judge([_day("B1", *WHOLE)]).proofs == set()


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
        assert proofs.opened(found.proofs, found.items) == set()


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


@pytest.mark.usefixtures("tool_rows_taken")
def test_numbers_that_began_again_or_apart_can_still_stand() -> None:
    """스펙의 한계다. 정규장의 처음에 다시 시작해도, 셋째인 도구의 번호를 따로 매겨도
    뒤의 번호가 크면 모른다."""
    assert "다시 시작하거나 앱과 도구의 번호가 따로 매겨지는" in _section()
    for numbers, stands in (
        ((100, 150, 900, 2000), True),
        ((100, 50, 900, 2000), False),
        ((100, 150, 160, 170), True),
        ((100, 150, 10, 170), False),
    ):
        words = ["처음"]
        words += ["크다" if a < b else "작다" for a, b in itertools.pairwise(numbers)]
        rows = [(*row[:2], word) for row, word in zip(WHOLE, words, strict=True)]
        assert (ONCE in proofs.judge([_day("A5", *rows)]).proofs) is stands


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
FORBIDDEN += ("note", "memo", "account", "made", "comment")


@in_one_test("key", FORBIDDEN)
def test_a_key_that_is_not_a_cell_is_refused(key: str, tmp_path: Path) -> None:
    for item, (_, row) in TABLE.items():
        for at in (None, 0) if row else (None,):
            record = _with(_pretended(item), (at, key), "지어낸 값")
            faults = proofs.record_faults(record)
            assert len(faults) == 1 and key in faults[0]
            assert "지어낸 값" not in faults[0]
            assert (
                proofs.lock_faults(VIRTUAL_ONLY_BROKER_TYPES, (), [record], NOW) != []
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

LIVE_ITEMS = {"A2", "A3", "A4", "A6"}
LIVE = {"실전", "접수 여부를 모르는 주문의 정리"}


def _subsets(items: Iterable[Any]) -> list[frozenset[Any]]:
    known = list(items)
    sizes = range(len(known) + 1)
    return [frozenset(s) for n in sizes for s in itertools.combinations(known, n)]


def _answers(stood: Iterable[str]) -> dict[str, Any]:
    """그 항목만 선 답. 나머지는 빠졌다."""
    return dict.fromkeys(JUDGED, Verdict.VAGUE) | dict.fromkeys(stood, Verdict.STOOD)


def test_an_order_that_outlived_the_day_closes_the_whole_menu() -> None:
    for verdict in Verdict:
        answers = _answers(LIVE_ITEMS) | {"B4": verdict}
        want = set() if verdict is Verdict.COUNTER else {*LIVE, "취소의 확인"}
        assert proofs.opened(ALL, answers) == want, verdict


def test_the_menu_is_the_written_one() -> None:
    opened = {
        (listed, items): proofs.opened(listed, _answers(items))
        for listed in _subsets(HistoryProof)
        for items in _subsets(LIVE_ITEMS)
    }
    assert len(opened) == 16 * 16
    whole = frozenset(LIVE_ITEMS)
    want = {
        (frozenset({LOCAL, ONCE}), whole): LIVE,
        (frozenset({LOCAL, ONCE, DONE}), whole): LIVE,
        (frozenset({LOCAL, ONCE, FINAL}), whole): LIVE,
        (ALL, whole): {*LIVE, "취소의 확인"},
    }
    assert {key: names for key, names in opened.items() if names} == want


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


# ── T3 잠금 ─────────────────────────────────────────────────────────────────

OPEN = frozenset({"mock", "test"})
CLOSED = OPEN | {"kis-overseas"}
LISTED = frozenset({LOCAL, ONCE})


def test_the_product_opens_nothing_without_a_record() -> None:
    assert proofs.NUMBERS["path"].weigh("도구") is Verdict.SHORT
    listed = BROKER_REGISTRY["kis-overseas"].history_proofs
    records = proofs.read_records(FOLDER)
    now = f"{clock.now(ZoneInfo('Asia/Seoul')):%Y-%m}"
    assert proofs.lock_faults(VIRTUAL_ONLY_BROKER_TYPES, listed, records, now) == []


@pytest.mark.usefixtures("tool_rows_taken")
def test_a_record_of_a_month_to_come_is_caught() -> None:
    """지어낸 기록의 달은 2031년 1월이다. 모르거나 빠진 달은 서지 않을 뿐이다."""
    records = _all_but()
    fault = ["앞날의 달을 적은 기록이 있다"]
    for now, faults in (("2030-12", fault), ("2031-01", []), ("2031-02", [])):
        assert proofs.lock_faults(OPEN, LISTED, records, now) == faults
        assert proofs.lock_faults(CLOSED, (), records, now) == faults
    for month in ("모름", None):
        vague = _with(_pretended("A7"), (None, "month"), month)
        assert proofs.lock_faults(CLOSED, (), [vague], "2030-12") == []
    broken = _with(_pretended("A7"), (None, "month"), 203101)
    assert proofs.lock_faults(CLOSED, (), [broken], "2030-12") not in ([], fault)


def test_opening_without_records_is_caught() -> None:
    everything = ["LOCAL_DATE", "NUMBER_ONCE", "A2", "A3", "A4", "A6"]
    gaps = [f"실전에 모자란 것: {gap}" for gap in everything]
    assert proofs.lock_faults(OPEN, frozenset(), [], NOW) == gaps
    for proof in HistoryProof:
        fault = f"기록이 세우지 않은 근거: {proof.name}"
        assert proofs.lock_faults(CLOSED, {proof}, [], NOW) == [fault]


@pytest.mark.usefixtures("tool_rows_taken")
def test_opening_with_whole_records_passes() -> None:
    """실전의 행만 세운 것과 모두 세운 것."""
    live = [_pretended(item) for item in ("A1", "A2", "A3", "A4", "A5", "A6")]
    assert proofs.lock_faults(OPEN, LISTED, live, NOW) == []
    assert proofs.lock_faults(OPEN, ALL, _all_but(), NOW) == []


def test_a_proof_that_is_not_listed_does_not_open_the_live_account() -> None:
    for listed in ({LOCAL}, {ONCE}, set()):
        assert proofs.lock_faults(OPEN, listed, _all_but(), NOW) != []


@in_one_test("item", ["A1", "A2", "A3", "A4", "A5", "A6"])
@pytest.mark.usefixtures("tool_rows_taken")
def test_every_premise_that_does_not_stand_is_caught(item: str) -> None:
    for state, records in _states(item).items():
        found = proofs.lock_faults(OPEN, LISTED, [*_all_but(item), *records], NOW)
        assert (found == []) is (state == "서다"), state


@in_one_test(("item", "proof"), [("B2", DONE), ("B3", FINAL), ("B1", ONCE)])
@pytest.mark.usefixtures("tool_rows_taken")
def test_a_listed_proof_with_a_record_against_it_is_caught(
    item: str, proof: HistoryProof
) -> None:
    records = [*_all_but(item), *_states(item)["반례"]]
    fault = f"기록이 세우지 않은 근거: {proof.name}"
    assert proofs.lock_faults(CLOSED, ALL, records, NOW) == [fault]


@pytest.mark.usefixtures("tool_rows_taken")
def test_an_order_that_outlived_the_day_keeps_the_live_account_shut() -> None:
    """본 적이 없거나 애매하면 막지 않고, 넘겨 산 기록이 하나라도 있으면 막는다."""
    assert "넘겨 산 주문의 기록이 하나라도 있으면 실전을 막는다" in _section()
    for state, records in _states("B4").items():
        known = [*_all_but("B4"), *records]
        want = ["실전에 모자란 것: B4"] if state in ("아니다", "반례") else []
        assert proofs.lock_faults(OPEN, LISTED, known, NOW) == want, state
        assert proofs.lock_faults(CLOSED, LISTED, known, NOW) == [], state
        assert proofs.judge(known).proofs == ALL


@pytest.mark.usefixtures("tool_rows_taken")
def test_the_limits_of_the_spec_are_those_of_the_lock() -> None:
    """꼴만 맞는 코드를 받고, 판정하지 않는 항목의 기록이 없어도 막지 않는다."""
    said = _section()
    assert "꼴만 맞는 응답의 코드" in said
    for item in ("A4", "B2"):
        unknown = _with(_pretended(item), (None, "code"), "ZZZZ9999")
        assert proofs.record_faults(unknown) == []
    assert "여기에 없는 것은 판정하지 않고, 실전을 막지도 않는다" in said
    assert proofs.record_faults({"item": "A10"}) == ["항목을 모르는 기록"]
    live = [_pretended(item) for item in ("A1", "A2", "A3", "A4", "A5", "A6")]
    assert proofs.lock_faults(OPEN, LISTED, live, NOW) == []
    assert "B3의 5분은 점검에서 정해 둔 마지막 읽기의 때" in said
    early = _with(_pretended("B3"), (None, "read"), "1분 뒤")
    assert proofs.judge([early]).proofs == set()
    assert proofs.judge([_pretended("B3")]).proofs == {FINAL}


@pytest.mark.usefixtures("tool_rows_taken")
def test_a_record_against_it_that_is_taken_away_is_not_seen() -> None:
    """스펙의 한계다. 지우거나 「모름」으로 바꾼 반례와 오래된 달을 잠금은 모른다."""
    said = _section()
    assert "반례의 기록을 지우거나 「모름」으로 바꾸는 것, 달이 오래된 기록" in said
    whole = _all_but()
    against = _with(_pretended("B3"), (None, "later"), "늘었다")
    hidden = _with(against, (None, "later"), "모름")
    old = [_with(one, (None, "month"), "2001-01") for one in whole]
    assert proofs.lock_faults(OPEN, ALL, [*whole, against], NOW) != []
    for records in (whole, [*whole, hidden], old):
        assert proofs.lock_faults(OPEN, ALL, records, NOW) == []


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
        "NUMBER_ONCE": {"A5", "B1"},
        "CANCEL_DONE": {"B2"},
        "FILLS_FINAL": {"B3"},
    }
    noted = {item for item, row in rows.items() if row[2] == "적기만 한다"}
    assert noted == set(TABLE) - set(JUDGED)
    assert proofs.SEEN_WITHIN == fill_scheduler.UNSEEN_POLLS == 3
    assert "셋째 폴" in rows["A2"][2]
    assert "조회의 끝을 그 행의 현지 날짜로 두고 물어도 그 행이 왔는가" in rows["A1"][1]
    assert "바로 앞의 구간과 바로 뒤의 구간에 행이 다 있다" in rows["A5"][2]
    assert "5분 뒤나 더 늦게" in rows["B3"][1]
    assert "B4의 반례의 기록이 없다" in _section()
    assert "앞날의 달을 적은 기록이 없다" in _section()


@pytest.mark.usefixtures("tool_rows_taken")
def test_the_times_of_the_spec_are_those_of_the_calendar() -> None:
    """현지의 09:30과 16:00, 한국의 자정과 07:00에서 다시 셈한 두 자리다."""
    korea, york = ZoneInfo("Asia/Seoul"), ZoneInfo("America/New_York")
    want: dict[str, list[str]] = {"정규장의 한국의 자정 앞": [], "애프터장의 매도": []}
    for day in (date(2031, 1, 15), date(2031, 7, 15)):
        opens, closes = (
            datetime.combine(day, at, york).astimezone(korea)
            for at in (time(9, 30), time(16))
        )
        assert (opens.date(), closes.date()) == (day, day + timedelta(days=1))
        want["정규장의 한국의 자정 앞"].append(f"{opens:%H:%M}부터 24:00")
        want["애프터장의 매도"].append(f"{closes:%H:%M}부터 07:00")
    assert {row[0]: row[1:] for row in _rows("**때**")} == want
    assert "프리장의 매수는 정규장의 바로 앞에, 나머지는 경계의 바로 뒤에" in _section()
    missed = [("앱", PRE, "처음"), ("앱", AFTER, "크다"), ("도구", AFTER, "크다")]
    late = _day("A5", *missed, ("앱", LATE_HOURS, "크다"))
    assert "빈 경계는 B1로 채운다" in _section()
    assert proofs.judge([late]).proofs == set()
    assert proofs.judge([late, _pretended("B1")]).proofs == {ONCE}


def test_the_menu_of_the_spec_is_the_script() -> None:
    held: set[HistoryProof] = set()
    items: set[str] = set()
    opened: list[str] = []
    for ground, name in _rows("**메뉴**"):
        held |= {HistoryProof[word] for word in re.findall(r"`([A-Z_]+)`", ground)}
        items |= set(re.findall(r"\b[AB][1-9]", ground))
        opened += name.split(", ") if name != "없음" else []
        assert proofs.opened(held, _answers(items)) == set(opened)
        assert all(
            proofs.opened(held - {proof}, _answers(items)) != set(opened)
            for proof in held
        )
        assert all(
            proofs.opened(held, _answers(items - {item})) == set() for item in items
        )
    assert opened == [proofs.LIVE, *proofs.FEATURES]


def test_the_spec_says_what_the_live_row_opens() -> None:
    """실전의 근거와 전제만 서면 취소는 나가지만 확인은 열리지 않는다."""
    assert f"- {proofs.LIVE_MEANS}\n" in _section()
    only_live = proofs.opened(proofs.LIVE_PROOFS, _answers(proofs.LIVE_ITEMS))
    assert proofs.LIVE in only_live and "취소의 확인" not in only_live


def test_the_spec_says_there_is_no_record_while_there_is_none() -> None:
    said = "실제의 기록은 아직 없고" in _section()
    real = [r for r in proofs.read_records(FOLDER) if r.get("source") == "실제"]
    assert said is (not real)
