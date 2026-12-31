"""미국 통장의 실제 계좌의 점검의 판정, 기록의 꼴, 메뉴, 잠금 (#4031).

규칙의 정본: ``docs/specs/broker-adapter/09-kis-overseas-adapter.md`` 「실제 계좌의
점검」. 점검의 도구와 테스트가 함께 쓴다. ``read_records`` 말고는 파일도 시계도
네트워크도 읽지 않는다. 모르는 값의 기본은 닫힘이다.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date
from enum import IntEnum
from pathlib import Path
from typing import Any

from ante.broker.base import HistoryProof
from ante.broker.error_codes import GATEWAY_MSG_CODE_PREFIXES
from ante.broker.fill_scheduler import UNSEEN_POLLS

type Record = Mapping[str, Any]

BROKER_TYPE = "kis-overseas"
UNKNOWN, REAL, MADE = "모름", "실제", "만든 자료"
SEEN_WITHIN = UNSEEN_POLLS
"보통의 주문이 내역에 보여야 하는 폴의 수."


class Verdict(IntEnum):
    """섰다, 모자라다, 애매하거나 빠졌다, 반례다. 기록의 답은 칸의 답의 최댓값이다."""

    STOOD, SHORT, VAGUE, COUNTER = range(1, 5)


@dataclass(frozen=True)
class Cell:
    """닫힌 칸. 쉼표로 나눈 서는 값, 반례의 값, 모자란 값. 모든 칸이 「모름」도 받는다.

    ``pattern`` 이 있으면 그 꼴의 글이 서는 값이다.
    """

    good: str = ""
    bad: str = ""
    short: str = ""
    pattern: str = ""

    def weigh(self, value: object) -> Verdict | None:
        """칸의 값의 답. 받지 않는 값이면 ``None`` 이다."""
        if not isinstance(value, str) or not value:
            return None
        if value == UNKNOWN:
            return Verdict.VAGUE
        if self.pattern:
            return Verdict.STOOD if re.fullmatch(self.pattern, value) else None
        kinds = zip(Verdict, (self.good, self.short, "", self.bad), strict=True)
        return next((v for v, texts in kinds if value in texts.split(",")), None)


@dataclass(frozen=True)
class Look:
    """항목의 칸과 행의 칸. ``both`` 는 행의 칸 하나와 행들에 다 있어야 할 값이다."""

    cells: Mapping[str, Cell] = field(default_factory=dict)
    rows: Mapping[str, Cell] = field(default_factory=dict)
    both: tuple[str, ...] = ("",)


HEAD = {
    "source": Cell(REAL, short=MADE),
    "month": Cell(pattern=r"20[0-9]{2}-(0[1-9]|1[0-2])"),
}
ORDER, SAME = Cell("a,b,c,d"), Cell("같다", "다르다")
STATUS = Cell("완료", "거부,전송,빈 글,모르는 글")
GATEWAY = "|".join(GATEWAY_MSG_CODE_PREFIXES)
CODE = Cell(pattern=rf"(?!{GATEWAY})([A-Z]{{4}}[0-9]{{4}}|[A-Z]{{3}}[0-9]{{5}})")
"게이트웨이의 코드는 증권사의 답이 아니라서 받지 않는다."
DELAY = Cell("직후,1분 뒤,5분 뒤,더 늦게")
SHAPE = {
    "number_to_order": Cell("다르다", "같다,없다"),
    "number_to_row": Cell("같다", "다르다,행이 없다"),
    "left": Cell("0이다", "0이 아니다"),
    "order_status": STATUS,
    "cancel_status": STATUS,
    "open_list": Cell("없다", "있다"),
}
"A4에서 취소가 받아졌는지와 따로 보는, 두 목록의 모습의 칸."
DATES = {
    "row": Cell("취소,매도"),
    "when": Cell("한국의 자정 뒤"),
    "ord_dt": Cell("현지", "한국"),
    "dmst_ord_dt": Cell("현지,한국"),
    "asked": Cell("그 현지 날짜까지", "하루 더 물어야 온다"),
}
POLLS = ",".join(f"폴 {n}" for n in range(1, SEEN_WITHIN + 1))
UNFILLED = Cell("0의 글", "빈 글,없는 칸,다른 글")
FILLED = {
    "side": Cell("매수,매도"),
    "quantity": SAME,
    "price": Cell("지정가와 같다,지정가보다 낮다,지정가보다 높다"),
    "amount": Cell("반올림 안", "반올림 밖"),
}
WORSE = {("매수", "지정가보다 높다"), ("매도", "지정가보다 낮다")}
"지정가를 어긴 체결의 (방향, 단가). 반례다."
ANSWERED = {
    "sent": Cell("받아졌다", "거부됐다"),
    "number": Cell("읽힌다", "안 읽힌다"),
    "row": Cell("있다", "없다"),
    "row_times": Cell("하나다", "여럿이다"),
    **dict.fromkeys(("same_name", "same_side", "same_quantity", "same_price"), SAME),
}
TIMES = {"times": Cell("1분 안,시간의 단위로 다르다", "그 밖")}
"A10의 둘. 답과 행이 맞는가와, 두 주문시각의 차이다."
AMENDED = {
    "target": Cell("앱에서 정정한 옛 번호"),
    "amended": Cell("살아 있다", short="끝났다"),
    "sent": Cell("거부됐다", "받아졌다"),
    "why": Cell("정정한 번호라서", short="다른 까닭"),
    "code": CODE,
}
LATER = {
    "filled": Cell("일부", short="없다,전부"),
    "cancel_status": STATUS,
    "later": Cell("그대로다", "늘었다"),
    "read": Cell("5분 뒤,더 늦게", short="직후,1분 뒤"),
}
THREE = ("order", "a", "b", "c")
LOOKS: dict[str, Look] = {
    "A1": Look(rows=DATES, both=("row", "취소", "매도")),
    "A2": Look(
        rows={"order": ORDER, "first_seen": Cell(POLLS, "안 보인다")}, both=THREE
    ),
    "A3": Look(rows={"order": ORDER, "unfilled": UNFILLED}),
    "A4": Look({"sent": Cell("받아졌다", "거부됐다"), "code": CODE, **SHAPE}),
    "A6": Look(rows=FILLED, both=("side", "매수", "매도")),
    "A7": Look({"cash": DELAY, "holdings": DELAY}),
    "A8": Look({"fee_to_guide": Cell("같다,다르다")}),
    "A10": Look(rows={"order": Cell("a,b,c"), **ANSWERED, **TIMES}, both=THREE),
    "B2": Look(AMENDED),
    "B3": Look(LATER),
    "B4": Look({"next_day": Cell("없다", "있다")}),
    "B5": Look({"number": Cell("그대로다,새 번호다"), "seen": Cell("한 행,여러 행")}),
    "B7": Look({"dollars_to_app": Cell("같다,다르다")}),
    "B8": Look({"nyse_shown": Cell("보인다,안 보인다")}),
}
JUDGED = ("A1", "A2", "A3", "A4", "A6", "A10", "B2", "B3", "B4")
"판정이 답하는 항목. 나머지는 본 것을 적기만 한다."


def _parts(record: Record) -> Iterator[tuple[Any, Mapping[str, Cell]]]:
    """기록의 몸과 행마다의 (칸이 든 것, 받는 칸)."""
    look = LOOKS[record["item"]]
    own = {"item", "rows"} if look.rows else {"item"}
    yield {k: v for k, v in record.items() if k not in own}, {**HEAD, **look.cells}
    if look.rows:
        for row in record.get("rows", []):
            yield row, look.rows


def record_faults(record: object) -> list[str]:
    """꼴의 어긋남. 받지 않는 값은 옮겨 적지 않는다. 빠진 칸은 어긋남이 아니다."""
    if not isinstance(record, dict) or record.get("item") not in list(LOOKS):
        return ["항목을 모르는 기록"]
    item, faults = record["item"], []
    if not isinstance(record.get("rows", []), list):
        return [f"{item}: 행의 목록이 아니다"]
    for part, cells in _parts(record):
        if not isinstance(part, dict):
            faults.append(f"{item}: 행이 객체가 아니다")
            continue
        for key, value in part.items():
            if key not in cells:
                faults.append(f"{item}: 칸이 아닌 열쇠 {key}")
            elif cells[key].weigh(value) is None:
                faults.append(f"{item}: {key} 의 값이 목록에 없다")
    return faults


def _weigh(record: Record, skip: Collection[str] = ()) -> Verdict:
    """기록 하나의 답. 빠진 칸은 모르는 것과 같다. ``skip`` 의 칸은 보지 않는다."""
    look, rows = LOOKS[record["item"]], record.get("rows", [])
    found = [
        cell.weigh(part.get(key, UNKNOWN)) or Verdict.VAGUE
        for part, cells in _parts(record)
        for key, cell in cells.items()
        if key not in skip
    ]
    key, *needed = look.both
    if not set(needed) <= {row.get(key) for row in rows}:
        found.append(Verdict.SHORT)
    if look.rows and not rows:
        found.append(Verdict.VAGUE)
    if WORSE & {(row.get("side"), row.get("price")) for row in rows}:
        found.append(Verdict.COUNTER)
    return max(found)


@dataclass(frozen=True)
class Judgement:
    """항목마다의 답과 선 근거. A4의 답은 취소가 받아졌는지만이고 A10은 둘이다."""

    items: Mapping[str, Verdict]
    proofs: frozenset[HistoryProof]


def judge(records: Iterable[Record]) -> Judgement:
    """기록들이 세우는 전제와 근거. 꼴이 어긋난 기록이 있으면 ``ValueError`` 다."""
    known = list(records)
    if faults := [fault for one in known for fault in record_faults(one)]:
        raise ValueError("; ".join(faults))

    def of(item: str, skip: Collection[str] = ()) -> Verdict:
        found = [_weigh(one, skip) for one in known if one["item"] == item]
        counter = Verdict.COUNTER in found
        return Verdict.COUNTER if counter else min(found, default=Verdict.VAGUE)

    apart = {"A4": SHAPE, "A10": TIMES}
    items = {item: of(item, apart.get(item, ())) for item in JUDGED}
    items[CLOCKED] = of("A10", ANSWERED)
    if items["A10"] is Verdict.STOOD:
        items[CLOCKED] = max(items[CLOCKED], of("A10"))
    grounds = {
        HistoryProof.LOCAL_DATE: items["A1"] is Verdict.STOOD,
        HistoryProof.CANCEL_DONE: max(of("A4"), items["B2"]) is Verdict.STOOD,
        HistoryProof.FILLS_FINAL: items["B3"] is Verdict.STOOD,
    }
    return Judgement(
        items, frozenset(proof for proof, stood in grounds.items() if stood)
    )


DAY = "날짜의 자료"
SOURCED = {"day.json": DAY}
"공개 자료의 파일과 그것이 세우는 전제의 닫힌 목록. 근거와 점검의 항목은 없다."
TELLS = {"응답", "질의"}
SOURCE = {
    "kind": "명세|공식 예제|FAQ|남의 관측|다른 구현",
    "url": r"https://[^\s@\\%]+",
    "read": "20[0-9]{2}-[0-9]{2}-[0-9]{2}",
}
PLACES = re.compile(
    r"(남의 관측|다른 구현) .+|.+ https://(apiportal\.koreainvestment\.com"
    r"|github\.com/koreainvestment/open-trading-api)/(?!.*\.\.).+"
)
"남의 것은 어느 주소나, 공식의 출처는 증권사의 두 자리만 받는다."
REVEALS = (
    "test_the_rows_of_two_times_are_not_folded",
    "test_the_two_orders_of_one_number_are_held_off",
    "test_a_row_of_another_time_is_not_ours",
    "test_the_switch_on_blocks_no_later_than_before",
)
"번호가 다시 쓰인 것을 보는 테스트. 하나라도 없으면 실전이 열리지 않는다."


def _source(one: Any, today: str) -> set[str] | None:
    """공식의 출처가 말하는 것. 꼴이 어긋나거나 읽은 날이 앞날이면 ``None`` 이다."""
    if not isinstance(one, dict) or {*one} != {*SOURCE, "tells"}:
        return None
    said, tells = PLACES.fullmatch(f"{one['kind']} {one['url']}"), one["tells"]
    if not all(re.fullmatch(shape, str(one[key])) for key, shape in SOURCE.items()):
        return None
    try:
        date.fromisoformat(one["read"])
    except ValueError:
        return None
    if one["read"] > today or not said or not isinstance(tells, list) or not tells:
        return None
    return None if {*map(str, tells)} - TELLS else {*tells} if said[2] else set()


def sources_lack(
    sources: Mapping[str, Any], tests: Collection[str], today: str
) -> list[str]:
    """모자란 전제와 ``REVEALS``. ``tests`` 는 도는 테스트의 ``파일::이름`` 이다."""
    lacking = []
    for file, name in SOURCED.items():
        record = sources.get(file)
        parts = record if isinstance(record, dict) else {}
        says, against, reveals = map(parts.get, ("says", "against", "reveals"))
        whole = len(parts) == 3 and all(isinstance(p, list) for p in parts.values())
        told = [_source(one, today) for one in says or ()] if whole else [None]
        told += [_source(one, today) and set() for one in against or ()]
        shown = {*map(str, reveals or ())}
        good = None not in told and shown and shown <= {*tests}
        if not good or set().union(*filter(None, told)) != TELLS:
            lacking.append(name)
    return lacking + [n for n in REVEALS if n not in {t.split("::")[-1] for t in tests}]


LIVE, CLOCKED = "실전", "A10의 시각"
SWITCH = "켜진 접수의 시각"
"모자란 전제의 이름. 어댑터의 ``splits_by_time`` 이 꺼져 있다."
LIVE_MEANS = (
    "실전이 열리면 매수와 매도와 취소의 전송이 함께 열린다. 취소의 확인이 열리기 "
    "전에는 증권사가 받은 취소가 모두 「확인하지 못함」으로 알려지고, 그 주문과 예약은 "
    "체결되지 않으면 하루가 바뀐 뒤의 만료까지 남는다."
)
LIVE_PROOFS: frozenset[HistoryProof] = frozenset()
"실전의 전제인 근거. 날짜는 근거가 아니라 날짜의 자료가 전제다."
LIVE_ITEMS = ("A2", "A3", "A4", "A6", "A10", CLOCKED)
CONFIRM_PROOFS = {HistoryProof.LOCAL_DATE, HistoryProof.NUMBER_ONCE}
CONFIRM_PROOFS |= {HistoryProof.CANCEL_DONE, HistoryProof.FILLS_FINAL}
CONFIRM_SITE = ("src/ante/gateway/cancel_confirm.py", "CancelConfirm._query")
UNKNOWN_SITE = ("src/ante/broker/fill_scheduler.py", "FillReconcileScheduler.__init__")
FEATURES = {
    "접수 여부를 모르는 주문의 정리": ({HistoryProof.LOCAL_DATE}, UNKNOWN_SITE),
    "취소의 확인": (CONFIRM_PROOFS, CONFIRM_SITE),
}
"근거를 읽는 기능마다의 (드는 근거, ``history_proved`` 를 부르는 파일과 함수)."


def live_gaps(
    proofs: Collection[HistoryProof], items: Mapping[str, Verdict], lack: list[str]
) -> list[str]:
    """실전을 열기에 모자란 것의 이름. ``lack`` 은 ``sources_lack`` 의 답이다.

    A1과 B4는 전제가 아니다. 반례의 기록이 있을 때만 막는다.
    """
    gaps = [*lack, *sorted(proof.name for proof in LIVE_PROOFS.difference(proofs))]
    gaps += [item for item in LIVE_ITEMS if items[item] is not Verdict.STOOD]
    return gaps + [item for item in ("A1", "B4") if items[item] is Verdict.COUNTER]


def opened(
    proofs: Collection[HistoryProof], items: Mapping[str, Verdict], lack: list[str]
) -> frozenset[str]:
    """선 근거와 전제가 여는 것. 실전이 닫혀 있으면 기능도 닫혀 있다."""
    if live_gaps(proofs, items, lack):
        return frozenset()
    features = {name for name, (needed, _) in FEATURES.items() if needed <= {*proofs}}
    return frozenset({LIVE, *features})


def lock_faults(
    virtual_only: Collection[str],
    listed: Collection[HistoryProof],
    records: Collection[Record],
    month: str,
    lack: list[str],
    timed: bool,
) -> list[str]:
    """기록 없이 연 것. ``listed`` 는 ``history_proofs``, ``month`` 는 지금의 달이다.

    ``timed`` 는 제품의 어댑터가 실전의 설정에서 답하는 ``splits_by_time`` 이다.
    """
    try:
        found = judge(records)
    except ValueError as error:
        return [str(error)]
    if any(UNKNOWN != one.get("month", UNKNOWN) > month for one in records):
        return ["앞날의 달을 적은 기록이 있다"]
    unproved = sorted(proof.name for proof in set(listed) - found.proofs)
    faults = [f"기록이 세우지 않은 근거: {name}" for name in unproved]
    if BROKER_TYPE not in virtual_only:
        lack = lack if timed else [*lack, SWITCH]
        faults += [
            f"실전에 모자란 것: {g}" for g in live_gaps(listed, found.items, lack)
        ]
    elif timed and found.items[CLOCKED] is not Verdict.STOOD:
        faults.append(f"기록이 세우지 않은 것: {SWITCH}")
    return faults


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """겹친 열쇠를 거부한다. 앞의 값이 검사를 받지 않고 사라지기 때문이다."""
    if len(dict(pairs)) != len(pairs):
        raise ValueError("겹친 열쇠가 있는 기록")
    return dict(pairs)


def read_records(folder: Path) -> list[dict[str, Any]]:
    """그 자리의 기록 전부. 파일의 이름은 ``A4-1.json`` 처럼 항목과 차례뿐이다."""
    records = []
    for path in sorted(folder.iterdir()):
        if path.name == ".gitkeep" and path.is_file() and not path.stat().st_size:
            continue
        name = re.fullmatch(r"(A10|[AB][1-9])-[1-9][0-9]?\.json", path.name)
        if name is None:
            raise ValueError("기록의 자리에 이름이 항목과 차례가 아닌 것이 있다")
        record = json.loads(path.read_text("utf-8"), object_pairs_hook=_once)
        if faults := record_faults(record):
            raise ValueError(f"{path.name}: {'; '.join(faults)}")
        if record["item"] != name[1]:
            raise ValueError(f"{path.name}: 이름과 항목이 다르다")
        records.append(record)
    return records
