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
import re
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest

from ante.account.presets import VIRTUAL_ONLY_BROKER_TYPES
from ante.broker.base import HistoryProof
from ante.broker.registry import BROKER_REGISTRY
from ante.gateway.cancel_confirm import NEEDED
from tests.unit.contracts.test_broker_departures import _changed, _sources, _walk
from tests.unit.kis_overseas_replies import ROOT as REPLIES

ROOT = Path(__file__).resolve().parents[3]
FOLDER = REPLIES / "proofs"
SPEC = ROOT / "docs/specs/broker-adapter/09-kis-overseas-adapter.md"
CONFIRM = "src/ante/gateway/cancel_confirm.py"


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
CODE = ("APBK0000 EGW00000", "")
SAME = ("같다", "다르다")
DAY = {"all_rows": ("모두", "일부")}
NUMBER = {
    "path": ("앱 도구", ""),
    "session": ("프리장 정규장의_자정_앞 정규장의_자정_뒤 애프터장", ""),
    "than_previous": ("처음 크다", "같다 작다"),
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
            "code": CODE,
        },
        {},
    ),
    "B3": (
        {
            "filled": ("일부", "없다 전부"),
            "cancel_status": STATUS,
            "later": ("그대로다", "늘었다"),
        },
        {},
    ),
    "B4": ({"next_day": ("있다 없다", "")}, {}),
    "B5": ({"number": ("그대로다 새_번호다", ""), "seen": ("한_행 여러_행", "")}, {}),
    "B6": ({"amended_quantity": ("전체_수량 남은_수량", "")}, {}),
}
"항목마다의 (칸, 행의 칸). 칸은 (서는 값, 서지 않는 값)이고 밑줄은 빈칸이다."
HEAD = {"source": ("실제", "만든_자료"), "month": ("2031-01 2031-12", "")}
SHORT = {("source", "만든 자료"), ("all_rows", "일부"), ("amended", "끝났다")} | {
    ("filled", "없다"),
    ("filled", "전부"),
}
"서지 않으나 반례도 아닌 값."
JUDGED = ("A1", "A2", "A3", "A4", "A5", "A6", "B1", "B2", "B3")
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
    keys = ("path", "session", "than_previous")
    made = [dict(zip(keys, row, strict=True)) for row in rows]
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
    changed = json.loads(json.dumps(record))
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


def _expected(states: dict[str, str]) -> set[HistoryProof]:
    """항목의 상태에서 선 근거. 손으로 적은 규칙이다."""
    fallen = {item for item, state in states.items() if state != "서다"}
    lost = set().union(*(LOST.get(item, set()) for item in fallen))
    if states["B1"] in ("반례", "아니다"):
        lost.add(ONCE)
    return set(ALL) - lost


@pytest.mark.parametrize("rest", ["서다", "기록이 없다"])
def test_every_pair_of_items_in_every_state(rest: str) -> None:
    states = {item: _states(item) for item in JUDGED}
    count = 0
    for one, other in itertools.combinations(JUDGED, 2):
        for first, second in itertools.product(states[one], states[other]):
            chosen = {**dict.fromkeys(JUDGED, rest), one: first, other: second}
            found = proofs.judge(r for i, s in chosen.items() for r in states[i][s])
            assert found.proofs == _expected(chosen), chosen
            assert found.stood == {i for i, s in chosen.items() if s == "서다"}, chosen
            count += 1
    assert count == 36 * 49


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


@pytest.mark.parametrize("item", list(TABLE))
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
            if value in ("모름", None):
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


@pytest.mark.parametrize("item", JUDGED)
def test_no_two_vague_or_missing_cells_stand(item: str) -> None:
    for one, other in itertools.combinations(_spots(item), 2):
        for first, second in itertools.product(("모름", None), repeat=2):
            record = _with(_with(_pretended(item), one, first), other, second)
            found = proofs.judge([record])
            assert found.proofs == set()
            only_shape = item == "A4" and {one[1], other[1]} <= SHAPE
            assert found.stood == ({"A4"} if only_shape else set())


def test_the_dates_and_the_fills_need_both_kinds_of_rows() -> None:
    for item, key, kinds in (("A1", "row", "취소 매도"), ("A6", "side", "매수 매도")):
        for kind in kinds.split():
            record = _pretended(item)
            record["rows"] = [row for row in record["rows"] if row[key] == kind]
            assert len(record["rows"]) == 1
            assert proofs.judge([record]).items[item] is Verdict.SHORT
        assert proofs.judge([{**record, "rows": []}]).items[item] is Verdict.VAGUE


def _numbers_stand(rows: Iterable[tuple[str, str, str]]) -> bool:
    """번호의 근거를 다른 꼴로 적은 것."""
    paths, sessions, than = zip(*rows, strict=True)
    order = " ".join(_values(NUMBER["session"][0]))
    return (
        set(paths) == {"앱", "도구"}
        and than == ("처음", *["크다"] * (len(than) - 1))
        and sessions[0] == PRE
        and sessions[-1] == LATE_HOURS
        and all(order.find(a) <= order.find(b) for a, b in itertools.pairwise(sessions))
        and "모름" not in sessions
    )


def _every_day() -> Iterator[tuple[tuple[str, str, str], ...]]:
    paths, sessions = ("앱", "도구", "모름"), (PRE, BEFORE, AFTER, LATE_HOURS, "모름")
    than = ("처음", "크다", "같다", "작다", "모름")
    yield from itertools.product(itertools.product(paths, sessions, than), repeat=2)
    known = list(itertools.product(("앱", "도구"), sessions[:4]))
    for places in itertools.product(known, repeat=3):
        yield tuple(
            (*place, word)
            for place, word in zip(places, ("처음", "크다", "크다"), strict=True)
        )


def test_every_order_of_the_numbers() -> None:
    stood = 0
    for rows in _every_day():
        found = proofs.judge([_day("A5", *rows)])
        assert (ONCE in found.proofs) is _numbers_stand(rows), rows
        stood += ONCE in found.proofs
    assert stood == 2 + 6 * 4


def test_no_repeated_number_alone_does_not_stand() -> None:
    """번호가 겹치지 않고 커져도 한 길뿐이거나 빈 경계가 있으면 서지 않는다."""
    app = [(("앱"), session, than) for _, session, than in WHOLE]
    for rows in (app, BLANK, WHOLE[:3], WHOLE[1:3]):
        first, *rest = rows
        day = _day("A5", (first[0], first[1], "처음"), *rest)
        assert proofs.judge([day]).proofs == set()
    assert proofs.judge([_day("B1", *WHOLE)]).proofs == set()


def test_a_cancel_of_the_old_number_that_went_through_is_against_it() -> None:
    taken = _with(_pretended("B2"), (None, "sent"), "받아졌다")
    assert proofs.judge([_pretended("A4"), taken]).proofs == set()
    assert proofs.judge([_pretended("A4"), _pretended("B2")]).proofs == {DONE}


def test_a_made_record_can_only_speak_against() -> None:
    made = [_with(_pretended(i), (None, "source"), "만든 자료") for i in JUDGED]
    found = proofs.judge(made)
    assert (found.proofs, found.stood) == (set(), set())
    against = _with(made[0], (0, "ord_dt"), "한국")
    assert LOCAL not in proofs.judge([*_all_but(), against]).proofs


# ── 기록의 꼴 ────────────────────────────────────────────────────────────────

FORBIDDEN = ("order_number", "odno", "symbol", "amount_usd", "qty", "time", "date")
FORBIDDEN += ("note", "memo", "account", "made", "comment")


@pytest.mark.parametrize("key", FORBIDDEN)
def test_a_key_that_is_not_a_cell_is_refused(key: str, tmp_path: Path) -> None:
    for item, (_, row) in TABLE.items():
        for at in (None, 0) if row else (None,):
            record = _with(_pretended(item), (at, key), "지어낸 값")
            faults = proofs.record_faults(record)
            assert len(faults) == 1 and key in faults[0]
            assert "지어낸 값" not in faults[0]
            assert proofs.lock_faults(VIRTUAL_ONLY_BROKER_TYPES, (), [record]) != []
            with pytest.raises(ValueError):
                proofs.judge([record])
    (tmp_path / "A4-1.json").write_text(json.dumps({**_pretended("A4"), key: "모름"}))
    with pytest.raises(ValueError, match=key):
        proofs.read_records(tmp_path)


@pytest.mark.parametrize(
    "value",
    ["", "완료됨", "0012345678", "2031-01-02", "2031-13", "매수,매도", 1, True, 0.5]
    + [["완료"], {"완료": "완료"}],
    ids=repr,
)
def test_a_value_outside_the_list_is_refused(value: Any) -> None:
    for item in TABLE:
        for spot in _spots(item):
            record = _with(_pretended(item), spot, value)
            assert len(proofs.record_faults(record)) == 1, (item, spot)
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
    (tmp_path / ".gitkeep").touch()
    (tmp_path / "A4-1.json").write_text(text, "utf-8")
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


# ── T2 메뉴 ─────────────────────────────────────────────────────────────────

LIVE_ITEMS = {"A2", "A3", "A4", "A6"}


def _subsets(items: Iterable[Any]) -> list[frozenset[Any]]:
    known = list(items)
    sizes = range(len(known) + 1)
    return [frozenset(s) for n in sizes for s in itertools.combinations(known, n)]


def test_the_menu_is_the_written_one() -> None:
    opened = {
        (listed, items): proofs.opened(listed, items)
        for listed in _subsets(HistoryProof)
        for items in _subsets(LIVE_ITEMS)
    }
    assert len(opened) == 16 * 16
    whole = frozenset(LIVE_ITEMS)
    want = {
        (frozenset({LOCAL, ONCE}), whole): {"실전"},
        (frozenset({LOCAL, ONCE, DONE}), whole): {"실전"},
        (frozenset({LOCAL, ONCE, FINAL}), whole): {"실전"},
        (ALL, whole): {"실전", "취소의 확인"},
    }
    assert {key: names for key, names in opened.items() if names} == want


def callers(sources: dict[str, str]) -> list[tuple[str, str]]:
    """``history_proved`` 를 쓰는 (파일, 함수). 다른 이름으로 가져온 것도 센다."""
    name = "history_proved"
    return sorted(
        (path, owner)
        for path, source in sources.items()
        if name in source
        for node, owner in _walk(ast.parse(source))
        if (isinstance(node, ast.Attribute) and node.attr == name)
        or (isinstance(node, ast.Name) and node.id == name)
        or (isinstance(node, ast.Constant) and node.value == name)
        or (isinstance(node, ast.alias) and node.name == name and node.asname)
    )


def _sites() -> list[tuple[str, str]]:
    return sorted(site for _, site in proofs.FEATURES.values())


def test_every_reader_of_the_proofs_is_on_the_menu() -> None:
    assert callers(_sources()) == _sites() == [(CONFIRM, "CancelConfirm._query")]
    assert proofs.FEATURES["취소의 확인"][0] == NEEDED


@pytest.mark.parametrize(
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

OPEN = VIRTUAL_ONLY_BROKER_TYPES - {"kis-overseas"}
LISTED = frozenset({LOCAL, ONCE})


def test_the_product_opens_nothing_without_a_record() -> None:
    listed = BROKER_REGISTRY["kis-overseas"].history_proofs
    records = proofs.read_records(FOLDER)
    assert proofs.lock_faults(VIRTUAL_ONLY_BROKER_TYPES, listed, records) == []


def test_opening_without_records_is_caught() -> None:
    everything = ["LOCAL_DATE", "NUMBER_ONCE", "A2", "A3", "A4", "A6"]
    gaps = [f"실전에 모자란 것: {gap}" for gap in everything]
    assert proofs.lock_faults(OPEN, frozenset(), []) == gaps
    for proof in HistoryProof:
        fault = f"기록이 세우지 않은 근거: {proof.name}"
        assert proofs.lock_faults(VIRTUAL_ONLY_BROKER_TYPES, {proof}, []) == [fault]


def test_opening_with_whole_records_passes() -> None:
    """실전의 행만 세운 것과 모두 세운 것."""
    live = [_pretended(item) for item in ("A1", "A2", "A3", "A4", "A5", "A6")]
    assert proofs.lock_faults(OPEN, LISTED, live) == []
    assert proofs.lock_faults(OPEN, ALL, _all_but()) == []


def test_a_proof_that_is_not_listed_does_not_open_the_live_account() -> None:
    for listed in ({LOCAL}, {ONCE}, set()):
        assert proofs.lock_faults(OPEN, listed, _all_but()) != []


@pytest.mark.parametrize("item", ["A1", "A2", "A3", "A4", "A5", "A6"])
def test_every_premise_that_does_not_stand_is_caught(item: str) -> None:
    for state, records in _states(item).items():
        found = proofs.lock_faults(OPEN, LISTED, [*_all_but(item), *records])
        assert (found == []) is (state == "서다"), state


@pytest.mark.parametrize(("item", "proof"), [("B2", DONE), ("B3", FINAL), ("B1", ONCE)])
def test_a_listed_proof_with_a_record_against_it_is_caught(
    item: str, proof: HistoryProof
) -> None:
    records = [*_all_but(item), *_states(item)["반례"]]
    fault = f"기록이 세우지 않은 근거: {proof.name}"
    assert proofs.lock_faults(VIRTUAL_ONLY_BROKER_TYPES, ALL, records) == [fault]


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
    assert proofs.SEEN_WITHIN == 3 and "셋째 폴" in rows["A2"][2]


def test_the_menu_of_the_spec_is_the_script() -> None:
    held: set[HistoryProof] = set()
    items: set[str] = set()
    opened: list[str] = []
    for ground, name in _rows("**메뉴**"):
        held |= {HistoryProof[word] for word in re.findall(r"`([A-Z_]+)`", ground)}
        items |= set(re.findall(r"\b[AB][1-9]", ground))
        opened += [name] if name != "없음" else []
        assert proofs.opened(held, items) == set(opened)
        assert all(
            proofs.opened(held - {proof}, items) != set(opened) for proof in held
        )
        assert all(proofs.opened(held, items - {item}) == set() for item in items)
    assert opened == [proofs.LIVE, *proofs.FEATURES]


def test_the_spec_says_there_is_no_record_while_there_is_none() -> None:
    said = "실제의 기록은 아직 없고" in _section()
    real = [r for r in proofs.read_records(FOLDER) if r.get("source") == "실제"]
    assert said is (not real)
