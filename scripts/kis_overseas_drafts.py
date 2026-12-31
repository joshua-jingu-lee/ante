"""점검의 읽기에서 저장소에 넣을 요지의 초안을 끌어낸다 (#4031).

``inspect_kis_overseas.py`` 의 ``judge`` 가 쓴다. 증권사와 시계와 키를 읽지 않는다.
읽기로 하나로 정해지지 않는 칸은 「모름」이다.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import kis_overseas_proofs as proofs
import probe_kis_overseas as probe

type Row = dict[str, Any]
type Key = tuple[str, ...]
"행의 ``KEYS`` 의 글."
type Moment = tuple[datetime, str, str]

KEYS = ("odno", "ord_dt", "ord_tmd")
UNKNOWN, FIRST = proofs.UNKNOWN, proofs.FIRST
NEW_YORK, KOREA = probe.NEW_YORK, ZoneInfo("Asia/Seoul")
DAY_END = timedelta(hours=7)
LAG, SLACK = timedelta(minutes=10), timedelta(minutes=1)
"행이 늦게 보이는 것과 두 시계의 어긋남을 받아 주는 폭."

HUMAN = {
    "A2": ("first_seen",),
    "A6": ("quantity", "price", "amount"),
    "A7": ("cash", "holdings"),
    "A8": ("fee_to_guide",),
    "A9": ("partial_cancel",),
    "B4": ("next_day",),
    "B5": ("number", "seen"),
    "B6": ("amended_quantity",),
    "B7": ("dollars_to_app",),
}
"도구가 「모름」으로 두는 칸. 사람이 앱의 화면, 남은 기록, 증권사의 답으로 채운다."
LATER = ("A4", "B2", "B3")
"취소를 보내는 명령이 있어야 초안이 나오는 항목."


def who() -> dict[str, Row]:
    """항목마다 채우는 쪽과, 사람이 채우는 칸이 받는 값."""
    told = {}
    for item, look in proofs.LOOKS.items():
        cells = {**look.cells, **look.rows}
        human = {key: cells[key] for key in HUMAN.get(item, ())}
        mine = {k: f"{c.good},{c.bad}".strip(",").split(",") for k, c in human.items()}
        by = "취소를 보내는 명령(아직 없다)" if item in LATER else "도구"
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
    """그 자리의 모든 실행의 읽기. 오류로 끝난 조회와 쓰다가 끊긴 줄은 뺀다."""
    reads = []
    for path in sorted(place.glob("*-live/reads.jsonl")):
        pages: list[Row] = []
        for record in map(json.loads, path.read_bytes().split(b"\n")[:-1]):
            if "name" not in record:
                pages.append(record)
                continue
            at = datetime.fromisoformat(record["received_at_utc"])
            if pages and not record["error"]:
                reads.append(Read(record["name"], at, pages))
            pages = []
    return reads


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


def session(at: datetime) -> str:
    """낸 때의 구간. 정규장이 일찍 끝날 수 있는 날의 13시 뒤는 「모름」이다."""
    local = at.astimezone(NEW_YORK)
    thanks = local.month == 11 and local.weekday() == 4 and 23 <= local.day <= 29
    early = thanks or (local.month, local.day) in ((7, 3), (12, 24))
    if early and local.hour >= 13:
        return UNKNOWN
    if (local.hour, local.minute) < (9, 30):
        return proofs.SESSIONS[0]
    return proofs.SESSIONS[3 if local.hour >= 16 else 1 + after_midnight(at)]


def kind(row: Row) -> str:
    """취소, 정정, 매도, 매수. 가르지 못하면 「모름」."""
    side = {"01": "매도", "02": "매수"}.get(str(row.get("sll_buy_dvsn_cd")), UNKNOWN)
    kinds = {"00": side, "01": "정정", "02": "취소"}
    return kinds.get(str(row.get("rvse_cncl_dvsn")).strip(), UNKNOWN)


def compared(before: str, now: str, words: tuple[str, str, str]) -> str:
    """두 숫자의 글의 (작다, 같다, 크다). 숫자가 아니면 「모름」."""
    if not re.fullmatch("[0-9]+ [0-9]+", f"{before} {now}"):
        return UNKNOWN
    return words[(int(now) > int(before)) - (int(now) < int(before)) + 1]


def day_record(rows: list[Row], all_rows: str) -> Row | None:
    """한 현지 날짜의 행의 번호의 요지. 날짜가 다른 행이 섞이면 만들지 않는다."""
    if len({row.get("ord_dt") for row in rows}) != 1:
        return None
    found = [{at for at, *_ in moments(row)} for row in rows]
    sure = all(len(at) == 1 for at in found) and len(set().union(*found)) == len(rows)
    order = sorted(range(len(rows)), key=lambda n: min(found[n])) if sure else []
    made = []
    for at, n in enumerate(order):
        row, before = rows[n], rows[order[at - 1]]
        than = same = FIRST
        if at:
            cells = [str(r.get("odno")).strip() for r in (before, row)]
            than = compared(*cells, ("작다", "같다", "크다"))
            cells = [str(r.get("ord_gno_brno")).strip() for r in (before, row)]
            same = compared(*cells, ("다르다", "같다", "다르다"))
        own = {"path": UNKNOWN, "session": session(min(found[n]))}
        made.append({**own, "than_previous": than, "branch_to_previous": same})
    blank = dict.fromkeys(proofs.NUMBERS, UNKNOWN)
    return {"all_rows": all_rows, "rows": made or [blank for _ in rows]}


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

    def days(self) -> Iterator[tuple[str, Row]]:
        """날짜마다의 번호의 요지. 가장 뒤의 날이 A5이고 나머지는 B1이다."""
        spans = [(r.asked("ORD_STRT_DT"), r.asked("ORD_END_DT")) for r in self.fills]
        days = sorted({key[1] for key in self.seen}, reverse=True)
        for count, day in enumerate(days):
            rows = [came for key, came in self.seen.items() if key[1] == day]
            cover = [n for n, (start, end) in enumerate(spans) if start <= day <= end]
            shown = all({*cover[-1:]} & came.keys() for came in rows)
            ends = [self.fills[n].at.astimezone(KOREA) - DAY_END for n in cover]
            ended = "모두" if ends and f"{ends[-1]:%Y%m%d}" > day else UNKNOWN
            last = [came[max(came)] for came in rows]
            record = day_record(last, ended if shown else "일부")
            if record is not None:
                yield f"B1-{count}" if count else "A5-1", record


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
    made: dict[str, Row] = dict(history.days())
    orders = history.fresh("매수", "매도")
    looks = [[*map(unfilled, history.seen[key].values())] for key, *_ in orders]
    names = [*"abc", *"d" * len(orders)][: len(orders)]
    rows = {
        "A1": history.dates(),
        "A2": [{"order": name, "first_seen": UNKNOWN} for name in names],
        "A3": [
            {"order": name, "unfilled": max(filter(None, seen), key=EMPTY.index)}
            for name, seen in zip(names, looks, strict=True)
            if any(seen)
        ],
        "A6": [
            {"side": kind(row), **dict.fromkeys(HUMAN["A6"], UNKNOWN)}
            for (_, _, row), seen in zip(orders, looks, strict=True)
            if "" in seen
        ],
    }
    made |= {f"{item}-1": {"rows": found} for item, found in rows.items() if found}
    held = [row for r in reads if r.name == "balance" for row in r.rows("output1")]
    held += [row for came in history.seen.values() for row in came.values()]
    nyse = any(row.get("ovrs_excg_cd") == "NYSE" for row in held)
    made["B8-1"] = {"nyse_shown": "보인다" if nyse else UNKNOWN}
    for item in HUMAN.keys() - {"A2", "A6"}:
        made[f"{item}-1"] = dict.fromkeys(HUMAN[item], UNKNOWN)
    made["B4-1"]["next_day"] = outlived(reads)
    head = {"source": proofs.REAL, "month": f"{reads[-1].at.astimezone(KOREA):%Y-%m}"}
    return {name: {"item": name[:2], **head, **one} for name, one in made.items()}


def judge(place: Path, say: Callable[[str], None]) -> None:
    """없는 요지만 초안으로 만들고 표를 낸다. 있는 요지를 가리는 반례는 함께 센다."""
    folder, reads = probe.refuse_repository(place / "proofs"), load(place)
    if not reads:
        raise probe.ProbeError("그 자리에 watch의 온전한 읽기가 없습니다.", 2)
    folder.mkdir(mode=0o700, exist_ok=True)
    if any(path.is_symlink() for path in folder.iterdir()):
        raise probe.ProbeError("요지의 자리에 이어진 파일이 있어 멈춥니다.", 2)
    fresh = drafts(reads)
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
    opened = sorted(proofs.opened(found.proofs, found.items))
    say(f"여는 것: {', '.join(opened) or '없음'}")
