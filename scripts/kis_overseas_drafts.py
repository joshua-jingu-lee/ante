"""점검의 읽기에서 저장소에 넣을 요지의 초안을 끌어낸다 (#4031).

``inspect_kis_overseas.py`` 의 ``judge`` 가 쓴다. 증권사와 시계와 키를 읽지 않는다.
읽기로 하나로 정해지지 않는 칸은 「모름」이다.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import product
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import kis_overseas_proofs as proofs
import probe_kis_overseas as probe

from ante.broker import kis_overseas as product_code

type Row = dict[str, Any]
type Key = tuple[str, ...]
"행의 ``KEYS`` 의 글."
type Moment = tuple[datetime, str, str]

KEYS = ("odno", "ord_dt", "ord_tmd")
UNKNOWN = proofs.UNKNOWN
NEW_YORK, KOREA = probe.NEW_YORK, ZoneInfo("Asia/Seoul")
LAG, SLACK = timedelta(minutes=10), timedelta(minutes=1)
"행이 늦게 보이는 것과 두 시계의 어긋남을 받아 주는 폭."

HUMAN = {
    "A7": ("cash", "holdings"),
    "A8": ("fee_to_guide",),
    "B4": ("next_day",),
    "B5": ("number", "seen"),
    "B7": ("dollars_to_app",),
}
"도구가 「모름」으로 두는 칸. 사람이 앱의 화면, 남은 기록, 증권사의 답으로 채운다."
LATER = ("B2", "B3")
"끝의 점검이 보지 않아 초안이 없는 항목."
SENDS = ("order", "cancel")


def who() -> dict[str, Row]:
    """항목마다 채우는 쪽과, 사람이 채우는 칸이 받는 값 전부."""
    told = {}
    for item, look in proofs.LOOKS.items():
        cells = {**look.cells, **look.rows}
        human = {key: cells[key] for key in HUMAN.get(item, ())}
        mine = {
            key: [v for v in f"{c.good},{c.bad},{c.short}".split(",") if v] + [UNKNOWN]
            for key, c in human.items()
        }
        by = "없음(끝의 점검이 보지 않는다)" if item in LATER else "도구"
        told[item] = {"by": "사람" if mine else by, "cells": mine}
    return told


@dataclass(frozen=True)
class Read:
    """끝까지 된 제품의 조회 하나와 그것이 받은 쪽들."""

    name: str
    at: datetime
    pages: list[Row]

    def rows(self, key: str = "output") -> Iterator[Row]:
        """그 이름의 조회의 성공한 답의 행. 객체 하나로 온 것도 한 행이다."""
        for page in self.pages:
            body = page["response"].get("body", {})
            if page["request"]["name"] == self.name and body.get("rt_cd") == "0":
                found = body.get(key)
                yield from found if isinstance(found, list) else [found or {}]

    def asked(self, key: str) -> str:
        """그 조회의 요청의 인자."""
        return str(self.pages[0]["request"]["params"][key])


def load(place: Path) -> list[Read]:
    """그 자리의 모든 실행의 읽기. 오류로 끝난 조회와 쓰다가 끊긴 줄은 뺀다.

    보낸 것은 오류로 끝났거나 끝의 표지가 없어도 남긴다.
    """
    reads = []
    for path in sorted(place.glob("*-live/reads.jsonl")):
        pages: list[Row] = []
        for record in map(json.loads, path.read_bytes().split(b"\n")[:-1]):
            if "name" not in record:
                pages.append(record)
                continue
            at = datetime.fromisoformat(record["received_at_utc"])
            if pages and (not record["error"] or record["name"] in SENDS):
                reads.append(Read(record["name"], at, pages))
            pages = []
        if pages and (name := pages[0]["request"]["name"]) in SENDS:
            at = datetime.fromisoformat(pages[0]["received_at_utc"])
            reads.append(Read(name, at, pages))
    once = {json.dumps([r.name, str(r.at), r.pages]): r for r in reads}
    return sorted(once.values(), key=lambda read: read.at)


def dropped(place: Path) -> dict[str, int]:
    """오류로 끝나 초안에서 뺀 읽기의 이름마다의 수. 사본은 한 번만 센다."""
    ended = {
        (one["name"], one["received_at_utc"])
        for path in place.glob("*-live/reads.jsonl")
        for one in map(json.loads, path.read_bytes().split(b"\n")[:-1])
        if one.get("error") and one["name"] not in SENDS
    }
    return Counter(name for name, _ in sorted(ended))


def numbered(value: Any) -> str:
    """주문번호를 견주는 꼴."""
    return product_code.order_number_key(str(value or ""))


def decimal(value: Any) -> Decimal | None:
    """소수의 글의 값. 아니면 ``None`` 이다."""
    text = str(value).strip()
    return Decimal(text) if re.fullmatch(r"[0-9]+(\.[0-9]*)?", text) else None


def same(one: Any, other: Any) -> str:
    """두 값이 같은가. 하나라도 읽지 못했으면 「모름」이다."""
    if {one, other} & {None, UNKNOWN}:
        return UNKNOWN
    return "같다" if one == other else "다르다"


@dataclass(frozen=True)
class Sent:
    """도구가 보낸 주문이나 취소 하나. ``said`` 는 답의 본문이고 없으면 비었다."""

    at: datetime
    asked: Row
    side: str
    said: Row

    def told(self, key: str) -> str:
        """답의 ``output`` 의 칸의 글."""
        output = self.said.get("output")
        return str((output if isinstance(output, dict) else {}).get(key) or "").strip()

    @property
    def verdict(self) -> str:
        """증권사가 받았는가. 답이 없거나 읽지 못했으면 「모름」이다."""
        words = {"0": "받아졌다", None: UNKNOWN}
        return words.get(self.said.get("rt_cd"), "거부됐다")

    def is_of(self, row: Row, cell: str = "odno") -> bool:
        """이 번호와 종목의 그날의 행인가. 날짜는 현지나 한국의 것이다."""
        days = {f"{self.at.astimezone(zone):%Y%m%d}" for zone in (NEW_YORK, KOREA)}
        mine = numbered(row.get(cell)) == numbered(self.told("ODNO")) != ""
        ours = mine and row.get("pdno") == self.asked.get("PDNO")
        return ours and str(row.get("ord_dt")) in days


def sent(reads: list[Read], name: str = "order") -> list[Sent]:
    """그 명령이 보낸 것을 보낸 차례로. 200이 아닌 답은 읽지 않는다."""
    made = []
    for first, last in ((r.pages[0], r.pages[-1]) for r in reads if r.name == name):
        asked, reply = first["request"], last["response"]
        side = "매도" if asked["tr_id"] == product_code.SELL.live_tr_id else "매수"
        said = reply.get("body", {}) if reply.get("status") == 200 else {}
        at = datetime.fromisoformat(first["received_at_utc"])
        made.append(Sent(at, asked["params"], side, said))
    return made


def moments(row: Row, meanings: Any = (("현지", "한국"),)) -> set[Moment]:
    """행의 두 날짜와 시각에 맞는 (낸 때, 두 날짜의 뜻). 주문을 받는 시간 안만 본다.

    기본은 명세의 뜻이다: ``ord_dt`` 는 현지, ``dmst_ord_dt`` 는 한국의 날짜다.
    """
    keys = ("ord_dt", "dmst_ord_dt", "ord_tmd")
    day, other, clocked = (str(row.get(key)) for key in keys)
    if not re.fullmatch(r"20[0-9]{6} [0-9]{6}", f"{day} {clocked}"):
        return set()
    try:
        written = datetime.strptime(day + clocked, "%Y%m%d%H%M%S")
    except ValueError:
        return set()
    found = set()
    for shift, zone in product((-1, 0, 1), (NEW_YORK, KOREA)):
        at = (written + timedelta(shift)).replace(tzinfo=zone).astimezone(UTC)
        local, korean = at.astimezone(NEW_YORK), at.astimezone(KOREA)
        if local.hour >= 4 and (korean.date() == local.date() or korean.hour < 7):
            dates = {"현지": f"{local:%Y%m%d}", "한국": f"{korean:%Y%m%d}"}
            fits = [m for m in meanings if [dates[x] for x in m] == [day, other]]
            found |= {(at, *m) for m in fits}
    return found


def after_midnight(at: datetime) -> bool:
    """한국의 자정 뒤인가."""
    return at.astimezone(KOREA).date() > at.astimezone(NEW_YORK).date()


def side(row: Row) -> str:
    """행의 매도나 매수. 가르지 못하면 「모름」."""
    return {"01": "매도", "02": "매수"}.get(str(row.get("sll_buy_dvsn_cd")), UNKNOWN)


def kind(row: Row) -> str:
    """취소, 정정, 매도, 매수. 가르지 못하면 「모름」."""
    kinds = {"00": side(row), "01": "정정", "02": "취소"}
    return kinds.get(str(row.get("rvse_cncl_dvsn")).strip(), UNKNOWN)


@dataclass
class History:
    """온전한 체결 내역의 읽기들과, 행마다의 (읽기의 차례, 행)."""

    fills: list[Read]
    seen: dict[Key, dict[int, Row]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for n, read in enumerate(self.fills):
            for row in read.rows():
                if str(row.get("odno") or "").strip():
                    key = tuple(str(row.get(cell)) for cell in KEYS)
                    self.seen.setdefault(key, {})[n] = row

    def fresh(self, *kinds: str) -> list[tuple[Key, int, Row]]:
        """앞의 읽기에 없다가 나타난 그 종류의 (행의 열쇠, 처음 본 차례, 그때의 행)."""
        firsts = [(key, min(came)) for key, came in self.seen.items()]
        found = [(key, n, self.seen[key][n]) for key, n in firsts if n]
        return [one for one in found if kind(one[2]) in kinds]

    def asked(self, key: Key) -> str:
        """끝을 그 행의 날짜로 둔 읽기에 왔는가. 바로 앞에 하루 더 물은 것과 견준다."""
        came, day = self.seen[key], key[1]
        ends = [n for n, r in enumerate(self.fills) if r.asked("ORD_END_DT") == day]
        for n in ends:
            wide, narrow = self.fills[n - 1], self.fills[n]
            close = n - 1 in came and narrow.at - wide.at < SLACK
            if n not in came and close and wide.asked("ORD_END_DT") > day:
                return "하루 더 물어야 온다"
        return "그 현지 날짜까지" if came.keys() & {*ends} else UNKNOWN

    def dates(self) -> list[Row]:
        """A1의 행. 처음 본 때의 앞뒤에서 낸 때를 하나로 좁히지 못하면 「모름」이다."""
        made = []
        for key, n, row in self.fresh("취소", "매도"):
            low, high = self.fills[n - 1].at - LAG, self.fills[n].at + SLACK
            words = list(product(("현지", "한국"), repeat=2))
            near = [m for m in moments(row, words) if low <= m[0] <= high]
            late = {after_midnight(m[0]) for m in near}
            if late == {False}:
                continue
            day, other = (
                said.pop() if len(said := {m[at] for m in near}) == 1 else UNKNOWN
                for at in (1, 2)
            )
            when = "한국의 자정 뒤" if late == {True} else UNKNOWN
            asked = self.asked(key) if day == "현지" else UNKNOWN
            told = (kind(row), when, day, other, asked)
            made.append(dict(zip(proofs.DATES, told, strict=True)))
        return made

    def rows_of(self, one: Sent) -> list[tuple[int, Row]]:
        """낸 뒤의 읽기에서 본 그 주문의 (읽기의 차례, 행). 읽은 차례다."""
        found = [(n, row) for came in self.seen.values() for n, row in came.items()]
        mine = [(n, r) for n, r in found if one.is_of(r) and self.fills[n].at >= one.at]
        return sorted(mine, key=lambda pair: pair[0])

    def rounds(self, one: Sent) -> dict[int, float]:
        """낸 뒤에 현지의 오늘까지 물은 읽기마다의 낸 때부터의 초. 한 번에 하나다."""
        return {
            n: (read.at - one.at).total_seconds()
            for n, read in enumerate(self.fills)
            if read.at >= one.at
            and read.asked("ORD_END_DT") == f"{read.at.astimezone(NEW_YORK):%Y%m%d}"
        }

    def first_seen(self, one: Sent) -> str:
        """처음 본 폴. 1분마다의 폴로 센다. 번호나 셋째 폴의 읽기가 없으면 「모름」."""
        shown, missed = {n for n, _ in self.rows_of(one)}, False
        for n, wait in self.rounds(one).items():
            poll = 1 + (wait >= 45) + (wait >= 120) + (wait >= 300)
            if n in shown and poll <= proofs.SEEN_WITHIN:
                return f"폴 {poll}"
            if poll >= proofs.SEEN_WITHIN:
                missed = poll == proofs.SEEN_WITHIN
                break
        return "안 보인다" if missed and one.told("ODNO") else UNKNOWN


def answered(one: Sent, history: History) -> Row:
    """A10의 행 하나. 답과 그 주문의 마지막 행을 견준다. 본 것이 없으면 「모름」이다."""
    rows, blank = history.rows_of(one), dict.fromkeys(proofs.LOOKS["A10"].rows, UNKNOWN)
    seen = {"안 보인다": "없다", UNKNOWN: UNKNOWN}.get(history.first_seen(one), "있다")
    made = blank | {"sent": one.verdict, "row": seen}
    if one.verdict == "받아졌다":
        made["number"] = "읽힌다" if one.told("ODNO") else "안 읽힌다"
    if not rows:
        return made
    row, clocks = rows[-1][1], {str(r.get("ord_tmd")) for _, r in rows}
    if len(clocks) > 1:
        made["row_times"] = "여럿이다"
    elif len({n for n, _ in rows} & history.rounds(one).keys()) > 1:
        made["row_times"] = "하나다"
    told, clock = one.told("ORD_TMD"), str(row.get("ord_tmd"))
    if (near := product_code.same_minute(told, clock)) is not None:
        a, b = (
            int(t[:2]) * 3600 + int(t[2:4]) * 60 + int(t[4:]) for t in (told, clock)
        )
        close = min((a - b) % 86400, (b - a) % 86400) <= 60
        words = ("그 밖", "시간의 단위로 다르다", "1분 안")
        made["times"] = words[near + (near and close)]
    price = decimal(one.asked.get("OVRS_ORD_UNPR"))
    return made | {
        "same_name": same(row.get("pdno"), one.asked.get("PDNO")),
        "same_side": same(side(row), one.side),
        "same_quantity": same(decimal(row.get("ft_ord_qty")), Decimal(1)),
        "same_price": same(decimal(row.get("ft_ord_unpr3")), price),
    }


def filled(one: Sent, history: History) -> Row | None:
    """A6의 행 하나. 체결의 마지막 행을 낸 주문과 견준다. 체결을 보지 못했으면 없다."""
    rows = [r for _, r in history.rows_of(one) if decimal(r.get("ft_ccld_qty"))]
    if not rows:
        return None
    keys = ("ft_ccld_qty", "ft_ccld_unpr3", "ft_ccld_amt3")
    done, unit, cost = (decimal(rows[-1].get(key)) for key in keys)
    limit = decimal(one.asked.get("OVRS_ORD_UNPR"))
    made = {"side": one.side, "quantity": same(done, Decimal(1))}
    made |= {"price": UNKNOWN, "amount": UNKNOWN}
    if unit and limit:
        words = ("지정가보다 낮다", "지정가와 같다", "지정가보다 높다")
        made["price"] = words[1 + (unit > limit) - (unit < limit)]
    if done and unit and cost is not None:
        half = [Decimal(5).scaleb(int(x.as_tuple().exponent) - 1) for x in (cost, unit)]
        near = abs(cost - unit * done) <= half[0] + half[1] * done
        made["amount"] = "반올림 안" if near else "반올림 밖"
    return made


def cancelled(one: Sent, history: History, reads: list[Read]) -> Row:
    """A4의 몸. 취소의 답과 1분 뒤의 두 목록의 모습. 그 읽기가 없으면 「모름」이다."""
    old = replace(one, said={"output": {"ODNO": one.asked.get("ORGN_ODNO")}})
    made = dict.fromkeys(proofs.LOOKS["A4"].cells, UNKNOWN) | {"sent": one.verdict}
    if proofs.CODE.weigh(code := one.said.get("msg_cd")):
        made["code"] = code
    taken, number = one.verdict == "받아졌다", numbered(one.told("ODNO"))
    if taken:
        told = same(number, numbered(old.told("ODNO"))) if number else "없다"
        made["number_to_order"] = told

    def late(found: list[Read]) -> list[Read]:
        waits = [(read.at - one.at).total_seconds() for read in found]
        return [r for r, wait in zip(found, waits, strict=True) if 45 <= wait < 300]

    if fills := late(history.fills):
        made["number_to_row"] = "행이 없다" if taken else UNKNOWN
        for row in fills[-1].rows():
            word = str(row.get("prcs_stat_name", UNKNOWN)).strip() or "빈 글"
            word = word if proofs.STATUS.weigh(word) else "모르는 글"
            if old.is_of(row):
                left = decimal(row.get("nccs_qty"))
                made["order_status"] = word
                if left is not None:
                    made["left"] = "0이 아니다" if left else "0이다"
            if old.is_of(row, "orgn_odno") and kind(row) == "취소":
                made["cancel_status"] = word
                if taken:
                    made["number_to_row"] = same(numbered(row.get("odno")), number)
    if lists := late([read for read in reads if read.name == "open-orders"]):
        there = any(old.is_of(row) for row in lists[-1].rows())
        named = {numbered(row.get("odno")) for row in lists[-1].rows()}
        doubt = numbered(old.told("ODNO")) in named
        made["open_list"] = "있다" if there else UNKNOWN if doubt else "없다"
    return made


def outlived(reads: list[Read]) -> str:
    """앞날의 주문이 현지의 다음 날 04시 뒤의 미체결에 있으면 「있다」."""
    for read in reads:
        local = read.at.astimezone(NEW_YORK)
        if read.name == "open-orders" and local.hour >= 4:
            said = (str(row.get("ord_dt")) for row in read.rows())
            days = [day for day in said if re.fullmatch("20[0-9]{6}", day)]
            if min(days, default="9") < f"{local:%Y%m%d}":
                return "있다"
    return UNKNOWN


def changed(new: Row, kept: Row) -> bool:
    """도구가 끌어낸 칸이 다른가. 사람의 칸은 도구가 새로 알아낸 때만 본다."""
    news, olds = ([{**one, "rows": ""}, *one.get("rows", [])] for one in (new, kept))
    free = {"month": "", **dict.fromkeys(HUMAN.get(new["item"], ()), UNKNOWN)}
    return len(news) != len(olds) or any(
        value != old.get(key) and free.get(key) not in ("", value)
        for part, old in zip(news, olds, strict=True)
        for key, value in part.items()
    )


EMPTY = ("0의 글", "빈 글", "없는 칸", "다른 글")


def unfilled(row: Row) -> str:
    """체결 수량의 칸의 꼴. 체결이 있으면 빈 글자다."""
    said = row.get("ft_ccld_qty", None)
    if not isinstance(said, str):
        return EMPTY[3 if "ft_ccld_qty" in row else 2]
    if not said.strip():
        return EMPTY[1]
    if not re.fullmatch(r"[0-9]+(\.[0-9]*)?", said.strip()):
        return EMPTY[3]
    return "" if said.strip("0. ") else EMPTY[0]


def drafts(reads: list[Read]) -> dict[str, Row]:
    """파일의 이름마다의 초안. 볼 것이 없는 항목은 없다."""
    history = History([r for r in reads if r.name == "fills"])
    made: dict[str, Row] = {}
    orders = history.fresh("매수", "매도")
    looks = [[*map(unfilled, history.seen[key].values())] for key, *_ in orders]
    ours = [("abc"[min(n, 2)], one) for n, one in enumerate(sent(reads))]
    names = [next((x for x, one in ours if one.is_of(r)), "d") for *_, r in orders]
    rows = {
        "A1": history.dates(),
        "A2": [{"order": x, "first_seen": history.first_seen(one)} for x, one in ours],
        "A3": [
            {"order": name, "unfilled": max(filter(None, seen), key=EMPTY.index)}
            for name, seen in zip(names, looks, strict=True)
            if any(seen)
        ],
        "A6": [fill for _, one in ours if (fill := filled(one, history))],
        "A10": [{**answered(one, history), "order": x} for x, one in ours],
    }
    made |= {f"{item}-1": {"rows": found} for item, found in rows.items() if found}
    held = [row for r in reads if r.name == "balance" for row in r.rows("output1")]
    held += [row for came in history.seen.values() for row in came.values()]
    nyse = any(row.get("ovrs_excg_cd") == "NYSE" for row in held)
    made["B8-1"] = {"nyse_shown": "보인다" if nyse else UNKNOWN}
    for n, one in enumerate(sent(reads, "cancel"), 1):
        made[f"A4-{n}"] = cancelled(one, history, reads)
    for item in HUMAN:
        made[f"{item}-1"] = dict.fromkeys(HUMAN[item], UNKNOWN)
    made["B4-1"]["next_day"] = outlived(reads)
    head = {"source": proofs.REAL, "month": f"{reads[-1].at.astimezone(KOREA):%Y-%m}"}
    return {
        name: {"item": name.split("-")[0], **head, **one} for name, one in made.items()
    }


def judge(place: Path, say: Callable[[str], None]) -> None:
    """없는 요지만 초안으로 만들고 표를 낸다. 있는 요지를 가리는 반례는 함께 센다."""
    folder, reads = probe.refuse_repository(place / "proofs"), load(place)
    if not reads:
        raise probe.ProbeError("그 자리에 watch의 온전한 읽기가 없습니다.", 2)
    folder.mkdir(mode=0o700, exist_ok=True)
    if any(path.is_symlink() for path in folder.iterdir()):
        raise probe.ProbeError("요지의 자리에 이어진 파일이 있어 멈춥니다.", 2)
    fresh = drafts(reads)
    if gone := dropped(place):
        told = ", ".join(f"{name} {count}" for name, count in gone.items())
        say(f"오류로 끝나 뺀 읽기: {told}. 그 답은 기록에 남아 있다.")
    if "A3-1" not in fresh:
        say("A3: 체결 없는 주문의 행을 온전히 읽은 것이 없다.")
    for name, record in fresh.items():
        if proofs.record_faults(record):
            raise probe.ProbeError(f"요지의 꼴이 어긋나 쓰지 않았습니다: {name}")
        if not (path := folder / f"{name}.json").exists():
            path.touch(mode=0o600, exist_ok=False)
            path.write_text(json.dumps(record, ensure_ascii=False, indent=2), "utf-8")
    try:
        records = proofs.read_records(folder)
    except ValueError as error:
        raise probe.ProbeError(f"고친 요지를 읽지 못했습니다: {error}", 2) from None
    kept = dict(zip(sorted(folder.glob("*.json")), records, strict=True))
    for path, record in kept.items():
        parts = [record, *record.get("rows", [])]
        blank = dict.fromkeys(k for part in parts for k in part if part[k] == UNKNOWN)
        say(f"{path.name}: 모름인 칸 {', '.join(blank) or '없음'}")
        new = fresh.get(path.stem, record)
        if changed(new, record):
            against = proofs.Verdict.COUNTER in proofs.judge([new]).items.values()
            records += [new] * against
            said = "반례가 있어 함께 센다. " * against
            say(f"{path.name}: 지금의 읽기와 다르다. {said}지우면 다시 만든다")
    found = proofs.judge(records)
    words = ("", "섰다", "모자라다", "애매하거나 빠졌다", "반례다")
    for item, verdict in found.items.items():
        say(f"{item}: {words[verdict]}")
    say(f"선 근거: {', '.join(sorted(p.name for p in found.proofs)) or '없음'}")
    opened = sorted(proofs.opened(found.proofs, found.items, []))
    say(f"기록에 모자란 것이 없는 기능: {', '.join(opened) or '없음'}")
    say("이 화면은 아무것도 열지 않는다. 지금 실전은 닫혀 있다.")
    say(
        "실전을 아직 막는 것은 저장소의 테스트가 본다: 가상 전용의 집합, 날짜의 자료, "
        "드러내는 테스트 넷, 접수의 시각의 스위치. 모두 갖춘 PR이 머지돼야 열린다."
    )
