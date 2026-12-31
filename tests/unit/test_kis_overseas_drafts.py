"""watch의 기록에서 끌어낸 요지와 그 판정이 손으로 적은 표와 같음을 잠근다 (#4031).

- 격자: 날짜의 뜻, 내역을 거르는 날짜, 시각의 뜻, 철을 바꾼 가짜 증권사의 기록에서 만든
  요지를 PR 1의 판정에 넣는다. 읽기나 칸이 빠지면 그 근거는 서지 않는다.
- 잠금: 날짜가 섞인 행으로 만들지 않는다. 사람이 고친 칸을 덮지 않는다. 저장소 안에
  쓰지 않는다. 이 도구의 요지만으로는 ``NUMBER_ONCE`` 가 서지 않는다.
- 요지에는 주문번호, 종목, 금액, 수량, 시각, 날짜가 없다.

기록은 모두 지어낸 것이다.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ante.broker.base import HistoryProof
from tests.unit._one_test import in_one_test
from tests.unit.kis_overseas_adapter_kit import FILLS_PATH
from tests.unit.test_inspect_kis_overseas import (
    ROOT,
    SPEC,
    WATCH,
    Run,
    _alone,
    broker,
    drafts,
    proofs,
    run,
    tool,
)

__all__ = ["_alone", "run"]
NEW_YORK, KOREA = ZoneInfo("America/New_York"), ZoneInfo("Asia/Seoul")
ZONES = {"현지": NEW_YORK, "한국": KOREA}
LOCAL, ONCE = HistoryProof.LOCAL_DATE, HistoryProof.NUMBER_ONCE
Verdict = proofs.Verdict
WINTER, SUMMER = datetime(2031, 1, 15), datetime(2031, 7, 15)
PRE, BEFORE, AFTER, LATE = proofs.SESSIONS


@dataclass
class Order:
    """낸 주문이나 취소 하나. 때는 현지의 시각이다."""

    at: datetime
    number: str
    kind: str = "매수"
    filled: bool = False
    branch: str = "01790"
    cut: str = ""
    cells: dict[str, Any] = field(default_factory=dict)


@dataclass
class World:
    """가짜 증권사. 날짜와 시각의 뜻과 내역을 거르는 날짜가 저마다 현지나 한국이다."""

    orders: list[Order]
    ord_dt: str = "현지"
    dmst: str = "한국"
    clocked: str = "현지"
    cut: str = "현지"
    lag: timedelta = timedelta(0)

    def day(self, order: Order, zone: str, shape: str = "%Y%m%d") -> str:
        return order.at.astimezone(ZONES[zone]).strftime(shape)

    def row(self, order: Order) -> dict[str, Any]:
        made = {
            "odno": order.number,
            "ord_dt": self.day(order, self.ord_dt),
            "dmst_ord_dt": self.day(order, self.dmst),
            "ord_tmd": self.day(order, self.clocked, "%H%M%S"),
            "ord_gno_brno": order.branch,
            "sll_buy_dvsn_cd": "01" if order.kind == "매도" else "02",
            "rvse_cncl_dvsn": "02" if order.kind == "취소" else "00",
            "ft_ccld_qty": "7" if order.filled else "0",
            "pdno": "QQZZ",
            "ft_ccld_amt3": "918.27000",
            "ovrs_excg_cd": "NYSE",
            **order.cells,
        }
        return {key: value for key, value in made.items() if value is not None}

    def read(self, now: datetime, zone: str) -> list[dict[str, Any]]:
        """끝을 ``zone`` 의 오늘로 둔 체결 내역 하나의 기록."""
        start = (now.astimezone(NEW_YORK) - timedelta(days=1)).strftime("%Y%m%d")
        end = now.astimezone(ZONES[zone]).strftime("%Y%m%d")
        rows = [
            self.row(order)
            for order in self.orders
            if order.at + self.lag <= now
            and start <= self.day(order, order.cut or self.cut) <= end
        ]
        asked = {"ORD_STRT_DT": start, "ORD_END_DT": end}
        page = {
            "request": {"name": "fills", "params": asked},
            "response": {"status": 200, "body": {"rt_cd": "0", "output": rows}},
        }
        stamp = now.astimezone(UTC).isoformat(timespec="milliseconds")
        return [page, {"name": "fills", "error": "", "received_at_utc": stamp}]


def whole(day: datetime, **changed: Any) -> World:
    """절차대로 낸 하루. 자정 뒤의 취소는 한국의 자정의 1분 뒤다."""
    base = day.replace(tzinfo=NEW_YORK)
    midnight = 10 if day is WINTER else 11
    orders = [
        Order(base.replace(hour=9, minute=27), "0000000101", filled=True),
        Order(base.replace(hour=9, minute=32), "0000000205"),
        Order(base.replace(hour=midnight, minute=1), "0000000309", "취소"),
        Order(base.replace(hour=16, minute=2), "0000000411", "매도", filled=True),
    ]
    return World(orders, **changed)


def ended(day: datetime) -> datetime:
    """그 현지 날짜의 주문이 끝난 5분 뒤. 한국의 다음 날 07:05다."""
    return (day + timedelta(days=1)).replace(hour=7, minute=5, tzinfo=KOREA)


def times(world: World) -> list[datetime]:
    """주문마다의 2분 앞과 바로 뒤, 1분 뒤, 3분 뒤, 그리고 날마다의 끝."""
    steps = (timedelta(minutes=-2), timedelta(seconds=5))
    steps += (timedelta(minutes=1), timedelta(minutes=3))
    days = {order.at.replace(hour=0, minute=0, tzinfo=None) for order in world.orders}
    near = {order.at + step for order in world.orders for step in steps}
    return sorted(near | {ended(day) for day in days})


def tape(world: World, at: Iterable[datetime] | None = None) -> list[Any]:
    """때마다 한국의 오늘까지, 그다음 1초 뒤에 현지의 오늘까지 읽은 것."""
    lines = []
    for now in times(world) if at is None else at:
        ends = {zone: now.astimezone(ZONES[zone]).date() for zone in ZONES}
        lines.append(world.read(now, "한국"))
        if ends["한국"] != ends["현지"]:
            lines.append(world.read(now + timedelta(seconds=1), "현지"))
    return lines


def opened(now: datetime, *orders: Order) -> list[Any]:
    """미체결의 읽기 하나."""
    rows = [World([]).row(order) for order in orders]
    page = {
        "request": {"name": "open-orders", "params": {}},
        "response": {"status": 200, "body": {"rt_cd": "0", "output": rows}},
    }
    stamp = now.astimezone(UTC).isoformat(timespec="milliseconds")
    return [page, {"name": "open-orders", "error": "", "received_at_utc": stamp}]


def put(place: Path, lines: list[Any], name: str = "20310101T000000Z-live") -> Path:
    folder = place / name
    folder.mkdir(parents=True)
    text = "".join(json.dumps(one) + "\n" for pair in lines for one in pair)
    (folder / "reads.jsonl").write_text(text, "utf-8")
    return place


def made(place: Path, lines: list[Any]) -> dict[str, Any]:
    """초안들. 모두 기록의 꼴의 검사를 지난다."""
    found = drafts.drafts(drafts.load(put(place, lines)))
    assert all(proofs.record_faults(record) == [] for record in found.values())
    return dict(found)


def judged(found: dict[str, Any]) -> Any:
    answer = proofs.judge(found.values())
    assert ONCE not in answer.proofs
    return answer


# ── 격자: 날짜 ──────────────────────────────────────────────────────────────

DATES = {
    ("현지", "현지"): ({LOCAL}, Verdict.STOOD),
    ("현지", "한국"): (set(), Verdict.COUNTER),
    ("한국", "현지"): (set(), Verdict.COUNTER),
    ("한국", "한국"): (set(), Verdict.COUNTER),
}
"(``ord_dt`` 의 뜻, 내역을 거르는 날짜)마다의 근거와 A1의 답."


@in_one_test("day", [WINTER, SUMMER], ids=["winter", "summer"])
@in_one_test("clocked", list(ZONES))
@in_one_test("dmst", list(ZONES))
@in_one_test(("ord_dt", "cut"), list(DATES))
def test_the_dates_of_every_broker(
    ord_dt: str, cut: str, dmst: str, clocked: str, day: datetime, tmp_path: Path
) -> None:
    world = whole(day, ord_dt=ord_dt, dmst=dmst, clocked=clocked, cut=cut)
    found = made(tmp_path, tape(world))
    answer = judged(found)
    assert (answer.proofs, answer.items["A1"]) == DATES[ord_dt, cut]
    rows = found["A1-1"]["rows"]
    assert [row["row"] for row in rows] == ["취소", "매도"]
    assert {row["when"] for row in rows} == {"한국의 자정 뒤"}
    assert {row["ord_dt"] for row in rows} == {ord_dt}
    assert {row["dmst_ord_dt"] for row in rows} == {dmst}


BROKEN: dict[str, Any] = {"없음": None, "빈 글": "", "글자": "[가림:문자열 6자]"}


@in_one_test("broken", list(BROKEN))
@in_one_test("cell", ["ord_dt", "dmst_ord_dt", "ord_tmd"])
@in_one_test("at", [2, 3], ids=["cancel", "sell"])
def test_a_missing_cell_leaves_the_date_unproved(
    at: int, cell: str, broken: str, tmp_path: Path
) -> None:
    world = whole(WINTER)
    world.orders[at].cells[cell] = BROKEN[broken]
    if cell == "ord_dt":
        world.cut = "현지"
    answer = judged(made(tmp_path, tape(world)))
    assert (answer.proofs, answer.items["A1"]) == (set(), Verdict.VAGUE)


def _without(lines: list[Any], drop: Callable[[int, Any], bool]) -> list[Any]:
    """그 읽기를 오류로 끝난 것으로 바꾼다."""
    return [
        [pair[0], {**pair[1], "error": "APIError"}] if drop(n, pair) else pair
        for n, pair in enumerate(lines)
    ]


def _narrow(_: int, pair: Any) -> bool:
    now = datetime.fromisoformat(pair[1]["received_at_utc"])
    end = pair[0]["request"]["params"]["ORD_END_DT"]
    return bool(end < f"{now.astimezone(KOREA):%Y%m%d}")


def test_missing_reads_never_prove_the_date(tmp_path: Path) -> None:
    """현지의 오늘까지의 읽기가 모두 빠지거나, 앞의 읽기가 없으면 서지 않는다."""
    lines = tape(whole(WINTER))
    first = min(n for n, pair in enumerate(lines) if _narrow(n, pair))
    cases = {
        "narrow": _without(lines, _narrow),
        "every": _without(lines, lambda *_: True)[:-1] + lines[-1:],
        "late": lines[-1:],
        "before midnight": lines[:first],
    }
    want = {"narrow": Verdict.VAGUE}
    for name, left in cases.items():
        answer = judged(made(tmp_path / name, left))
        assert answer.proofs == set(), name
        assert answer.items["A1"] is want.get(name, Verdict.VAGUE), name


def test_dropping_any_read_never_makes_a_false_answer(tmp_path: Path) -> None:
    """읽기 하나나 둘이 실패해도 참인 증권사에서 반례가 없고 거짓에서 서지 않는다."""
    count = 0
    for cut in ZONES:
        lines = tape(whole(WINTER, cut=cut))
        for gone in itertools.combinations(range(len(lines)), 2):
            left = _without(lines, lambda n, _, gone=gone: n in gone)
            answer = judged(made(tmp_path / f"{cut}{count}", left))
            if cut == "현지":
                assert answer.items["A1"] is not Verdict.COUNTER, gone
            else:
                assert LOCAL not in answer.proofs, gone
            count += 1
    assert count > 300


def test_a_row_that_shows_late_is_not_taken_for_a_later_one(tmp_path: Path) -> None:
    """자정의 1분 앞에 낸 취소가 자정 뒤에 보인다. A1의 행이 아니다."""
    world = whole(WINTER, lag=timedelta(minutes=2))
    world.orders[2].at -= timedelta(minutes=2)
    found = made(tmp_path, tape(world))
    assert [row["row"] for row in found["A1-1"]["rows"]] == ["매도"]
    assert judged(found).items["A1"] is Verdict.SHORT


def test_a_row_that_came_between_the_two_reads_is_no_cut(tmp_path: Path) -> None:
    """한국의 오늘까지의 읽기 뒤에 생긴 행은 현지의 읽기에 먼저 보인다."""
    world = whole(WINTER)
    late = [order.at - timedelta(milliseconds=500) for order in world.orders[2:]]
    answer = judged(made(tmp_path, tape(world, sorted([*times(world), *late]))))
    assert answer.items["A1"] is Verdict.STOOD


# ── 격자: 번호 ──────────────────────────────────────────────────────────────

NUMBERS: dict[str, tuple[list[str], list[str]]] = {
    "커진다": (["101", "205", "309", "411"], ["처음", "크다", "크다", "크다"]),
    "자정에 다시": (["101", "205", "3", "411"], ["처음", "크다", "작다", "크다"]),
    "같다": (["101", "205", "205", "411"], ["처음", "크다", "같다", "크다"]),
    "글자": (["101", "A5", "309", "411"], ["처음", "모름", "모름", "크다"]),
}


@in_one_test("name", list(NUMBERS))
@in_one_test("clocked", list(ZONES))
@in_one_test("day", [WINTER, SUMMER], ids=["winter", "summer"])
def test_the_numbers_of_a_day(
    day: datetime, clocked: str, name: str, tmp_path: Path
) -> None:
    world = whole(day, clocked=clocked)
    numbers, than = NUMBERS[name]
    for order, number in zip(world.orders, numbers, strict=True):
        order.number = number
    found = made(tmp_path, tape(world))["A5-1"]
    assert found["all_rows"] == "모두"
    assert [row["session"] for row in found["rows"]] == [PRE, BEFORE, AFTER, LATE]
    assert [row["than_previous"] for row in found["rows"]] == than
    assert [row["branch_to_previous"] for row in found["rows"]] == [
        "처음",
        "같다",
        "같다",
        "같다",
    ]
    assert {row["path"] for row in found["rows"]} == {"모름"}
    counter = {"작다", "같다"} & set(than)
    want = Verdict.COUNTER if counter else Verdict.VAGUE
    assert proofs.judge([found]).items["A5"] is want


def test_the_branches_of_a_day(tmp_path: Path) -> None:
    words = {"01790": "같다", "00042": "다르다", "": "모름", "가": "모름"}
    for n, (branch, word) in enumerate(words.items()):
        world = whole(WINTER)
        world.orders[1].branch = branch
        rows = made(tmp_path / str(n), tape(world))["A5-1"]["rows"]
        assert [row["branch_to_previous"] for row in rows][:2] == ["처음", word]
        assert (rows[2]["branch_to_previous"], rows[3]["branch_to_previous"]) == (
            word,
            "같다",
        )


def test_a_tie_or_an_unread_time_leaves_the_order_unknown(tmp_path: Path) -> None:
    tied, unread = whole(WINTER), whole(WINTER)
    tied.orders[1].at = tied.orders[0].at
    unread.orders[1].cells["ord_tmd"] = "250000"
    for name, world in (("tied", tied), ("unread", unread)):
        rows = made(tmp_path / name, tape(world))["A5-1"]["rows"]
        assert len(rows) == 4
        assert {value for row in rows for value in row.values()} == {"모름"}


def test_rows_of_two_local_dates_make_no_record(tmp_path: Path) -> None:
    """하루씩 따로 만든다. 섞어 부르면 만들지 않는다."""
    today, before = whole(WINTER), whole(WINTER)
    for order in before.orders:
        order.at -= timedelta(days=1)
        order.number = str(int(order.number) - 90)
    both = World([*before.orders, *today.orders])
    rows = [both.row(order) for order in both.orders]
    for size in range(2, len(rows) + 1):
        for some in itertools.combinations(rows, size):
            one = len({row["ord_dt"] for row in some}) == 1
            assert (drafts.day_record([*some], True) is not None) is one
    assert drafts.day_record([], True) is None
    found = made(tmp_path, tape(both))
    assert [len(found[name]["rows"]) for name in ("A5-1", "B1-1")] == [4, 4]
    assert "B1-2" not in found


def test_a_day_the_last_read_does_not_show_whole_says_so(tmp_path: Path) -> None:
    lines = tape(whole(WINTER))
    lines[-1][0]["response"]["body"]["output"].pop(0)
    assert made(tmp_path, lines)["A5-1"]["all_rows"] == "일부"


def test_a_day_is_whole_only_after_it_ended(tmp_path: Path) -> None:
    """한국의 다음 날 07:00 뒤의 읽기가 없으면 뒤의 주문을 모른다."""
    for day, last in itertools.product((WINTER, SUMMER), range(1, 17)):
        world = whole(day)
        for minute in (-1, 0):
            edge = ended(day) + timedelta(minutes=minute - 5)
            at = [*times(world)[:last], edge]
            place = tmp_path / f"{day:%m}{last}{minute}"
            found = made(place, tape(world, at))["A5-1"]
            assert found["all_rows"] == ("모름" if minute else "모두"), (last, minute)
    for last in range(1, len(times(whole(WINTER)))):
        world = whole(WINTER)
        found = made(tmp_path / f"early{last}", tape(world, times(world)[:last]))
        assert found.get("A5-1", {}).get("all_rows", "모름") == "모름", last


# ── 다음 날의 기록을 더해 다시 부르기 ───────────────────────────────────────

NEXT = timedelta(days=1)


def _next_day() -> World:
    """이틀의 주문. 둘째 날의 번호가 뒤의 넷이다."""
    first, second = whole(WINTER), whole(WINTER)
    for n, order in enumerate(second.orders):
        order.at += NEXT
        order.number = f"{1101 + 100 * n:010d}"
    return World([*first.orders, *second.orders])


def _korean(world: World) -> None:
    for order in world.orders[6:]:
        order.cells["ord_dt"] = world.day(order, "한국")


def _cut(world: World) -> None:
    for order in world.orders[6:]:
        order.cut = "한국"


def _blank(world: World) -> None:
    world.orders[5].cells["ft_ccld_qty"] = ""


def _smaller(world: World) -> None:
    world.orders[6].number = "0000000001"


WORSE: dict[str, tuple[Callable[[World], None], str]] = {
    "korean date": (_korean, "A1"),
    "cut by the korean date": (_cut, "A1"),
    "blank quantity": (_blank, "A3"),
    "smaller number": (_smaller, "A5"),
    "outlived": (lambda _: None, "B4"),
}
"둘째 날에 나타난 반례와 그 항목."


@in_one_test("filled", [False, True], ids=["as_made", "filled"])
@in_one_test("name", list(WORSE))
def test_a_later_counterexample_is_not_hidden_by_the_kept_summary(
    name: str, filled: bool, run: Run, tmp_path: Path
) -> None:
    """같은 자리에 더해 부른 표의 반례가 새 자리에서 한 번에 부른 것과 같다."""
    worsen, item = WORSE[name]
    world = _next_day()
    worsen(world)
    lines = tape(world)
    morning = world.orders[4].at.replace(hour=5)
    split = next(n for n, p in enumerate(lines) if _at(p) > morning)
    later = lines[split:]
    if item == "B4":
        later = [opened(morning, world.orders[1]), *later]
    place = put(tmp_path / "same", lines[:split])
    _, _, said = run("judge", str(place), keys={})
    assert "반례" not in said and f"{item}-1.json" in said
    if filled:
        for cell_item, cells in drafts.HUMAN.items():
            path = place / "proofs" / f"{cell_item}-1.json"
            record = json.loads(path.read_text("utf-8"))
            look = {**proofs.LOOKS[cell_item].cells, **proofs.LOOKS[cell_item].rows}
            for part in record.get("rows", [record]):
                part |= {cell: look[cell].good.split(",")[0] for cell in cells}
            path.write_text(json.dumps(record, ensure_ascii=False), "utf-8")
    kept = {path: path.read_bytes() for path in (place / "proofs").iterdir()}
    put(place, later, "20310102T000000Z-live")
    code, _, again = run("judge", str(place), keys={})
    fresh = put(tmp_path / "new", lines[:split])
    put(fresh, later, "20310102T000000Z-live")
    _, _, once = run("judge", str(fresh), keys={})
    against = {one for one in again.splitlines() if one.endswith(": 반례다")}
    assert code == 0 and f"{item}: 반례다" in against
    assert against == {one for one in once.splitlines() if one.endswith(": 반례다")}
    assert ("LOCAL_DATE" in again) is (item != "A1")
    assert f"{item}-1.json: 지금의 읽기와 다르다. 반례가 있어 함께 센다" in again
    assert all(path.read_bytes() == text for path, text in kept.items())


def _at(pair: Any) -> datetime:
    return datetime.fromisoformat(pair[1]["received_at_utc"])


def test_the_same_reads_say_nothing_new(run: Run, tmp_path: Path) -> None:
    """읽기가 그대로면 사람이 칸을 채워도 다르다고 하지 않는다. 나아진 것은 말한다."""
    world = _next_day()
    lines = tape(world)
    place = put(tmp_path / "same", lines[:12])
    run("judge", str(place), keys={})
    path = place / "proofs" / "A9-1.json"
    path.write_text(path.read_text("utf-8").replace("모름", "없다"), "utf-8")
    assert "다르다" not in run("judge", str(place), keys={})[2]
    put(place, lines[12:], "20310102T000000Z-live")
    _, _, said = run("judge", str(place), keys={})
    assert "A5-1.json: 지금의 읽기와 다르다. 지우면 다시 만든다" in said
    assert "A9-1.json: 지금의" not in said and "반례" not in said


def test_an_order_that_outlived_the_day_is_seen_by_the_tool(tmp_path: Path) -> None:
    """현지의 다음 날 04시 뒤의 미체결에 앞날의 주문이 있을 때만 「있다」다."""
    world = whole(WINTER)
    left, base = world.orders[1], world.orders[1].at.replace(hour=0, minute=0)
    today = replace(left, at=base + NEXT + timedelta(hours=4, minutes=30))
    cases = {
        "same day": ([opened(base.replace(hour=16), left)], "모름"),
        "past midnight": ([opened(base + timedelta(hours=25), left)], "모름"),
        "one minute early": ([opened(base + timedelta(hours=27.98), left)], "모름"),
        "next morning": ([opened(base + timedelta(hours=28), left)], "있다"),
        "a new order": ([opened(base + timedelta(hours=29), today)], "모름"),
        "gone": ([opened(base + timedelta(hours=29))], "모름"),
        "gone later": (
            [
                opened(base + timedelta(hours=29), left, today),
                opened(base + timedelta(hours=30)),
            ],
            "있다",
        ),
    }
    for n, (name, (reads, word)) in enumerate(cases.items()):
        found = made(tmp_path / str(n), [*tape(world), *reads])
        assert found["B4-1"]["next_day"] == word, name
        want = Verdict.COUNTER if word == "있다" else Verdict.VAGUE
        assert judged(found).items["B4"] is want


# ── 낸 때와 구간 ────────────────────────────────────────────────────────────


def _written(local: datetime) -> str:
    """손으로 적은 구간. 겨울의 한국의 자정은 현지 10시, 서머타임은 11시다."""
    hour = local.hour + local.minute / 60
    midnight = 11 if local.dst() else 10
    edges = (9.5, midnight, 16)
    return str(proofs.SESSIONS[sum(hour >= edge for edge in edges)])


def test_every_time_of_a_day_is_read_as_one_moment() -> None:
    days = [WINTER, SUMMER, datetime(2031, 3, 7), datetime(2031, 3, 10)]
    days += [datetime(2031, 10, 31), datetime(2031, 11, 3)]
    count = 0
    for day, clocked in itertools.product(days, ZONES):
        start = day.replace(hour=4, tzinfo=NEW_YORK)
        world = World([], clocked=clocked)
        end = 18 if start.dst() else 17
        for minute in range(0, (end - 4) * 60, 7):
            at = start + timedelta(minutes=minute)
            found = drafts.moments(world.row(Order(at, "1")))
            assert found == {(at.astimezone(UTC), "현지", "한국")}, at
            assert drafts.session(at) == _written(at), at
            count += 1
    assert count > 1300


@in_one_test("day", ["2031-07-03", "2031-11-28", "2031-12-24"])
def test_after_an_early_close_the_session_is_unknown(day: str) -> None:
    """13시에 끝날 수 있는 날이다. 그 앞과 이웃한 날은 그대로다."""
    said = "7월 3일, 11월의 넷째 목요일의 다음 날, 12월 24일)의 현지 13시 뒤의 구간은"
    assert said in SPEC.read_text("utf-8")
    noon = datetime.fromisoformat(day).replace(hour=12, minute=59, tzinfo=NEW_YORK)
    one = timedelta(minutes=1)
    assert drafts.session(noon) == AFTER
    for hours in range(5):
        assert drafts.session(noon + one + timedelta(hours=hours)) == "모름"
    for near in (timedelta(days=-7), timedelta(days=7)):
        assert drafts.session(noon + one + near) == AFTER


def test_an_early_close_day_never_stands(tmp_path: Path) -> None:
    found = made(tmp_path, tape(whole(datetime(2031, 12, 24))))["A5-1"]
    assert [row["session"] for row in found["rows"]][-1] == "모름"
    for row in found["rows"]:
        row["path"] = "앱"
    assert proofs.judge([{**found, "item": "B1"}]).items["B1"] is Verdict.VAGUE


# ── 나머지 항목 ─────────────────────────────────────────────────────────────

UNFILLED: dict[str, tuple[Any, str]] = {
    "zero": ("0", "0의 글"),
    "decimals": ("0.00", "0의 글"),
    "blank": (" ", "빈 글"),
    "missing": (None, "없는 칸"),
    "number": (0, "다른 글"),
    "words": ("없음", "다른 글"),
}


@in_one_test("name", list(UNFILLED))
def test_the_cell_of_an_order_without_a_fill(name: str, tmp_path: Path) -> None:
    world = whole(WINTER)
    value, word = UNFILLED[name]
    world.orders[1].cells["ft_ccld_qty"] = value
    found = made(tmp_path, tape(world, times(world)[1:]))
    assert found["A3-1"]["rows"] == [{"order": "a", "unfilled": word}]
    want = Verdict.STOOD if word == "0의 글" else Verdict.COUNTER
    assert judged(found).items["A3"] is want


def test_more_than_four_orders_hide_nothing(tmp_path: Path) -> None:
    """첫 주문(a)은 체결됐다. 넷째부터는 같은 별명을 쓴다."""
    world = whole(WINTER)
    base = world.orders[1]
    more = [replace(base, at=base.at + timedelta(seconds=n)) for n in range(1, 6)]
    for n, order in enumerate(more):
        order.number, order.cells = f"{900 + n}", {}
    more[-1].cells = {"ft_ccld_qty": ""}
    world.orders += more
    found = made(tmp_path, tape(world))
    rows = found["A3-1"]["rows"]
    assert [row["order"] for row in rows] == ["b", "c", "d", "d", "d", "d"]
    assert judged(found).items["A3"] is Verdict.COUNTER


def test_the_filled_orders_and_the_exchange(tmp_path: Path) -> None:
    world = whole(WINTER)
    found = made(tmp_path / "a", tape(world))
    assert [row["side"] for row in found["A6-1"]["rows"]] == ["매수", "매도"]
    assert found["B8-1"]["nyse_shown"] == "보인다"
    for order in world.orders:
        order.cells["ovrs_excg_cd"] = "NASD"
    assert made(tmp_path / "b", tape(world))["B8-1"]["nyse_shown"] == "모름"


# ── judge의 명령 ────────────────────────────────────────────────────────────


def _folder(tmp_path: Path) -> Path:
    return put(tmp_path / "out", tape(whole(WINTER)))


def test_the_judge_shows_the_table_and_what_is_left(run: Run, tmp_path: Path) -> None:
    place = _folder(tmp_path)
    code, wire, said = run("judge", str(place), keys={})
    assert (code, wire.calls) == (0, [])
    assert "A1: 섰다" in said and "A5: 애매하거나 빠졌다" in said
    assert "A6-1.json: 모름인 칸 quantity, price, amount" in said
    assert "선 근거: LOCAL_DATE\n여는 것: 없음" in said
    files = [*(place / "proofs").iterdir()]
    assert {path.stat().st_mode & 0o777 for path in files} == {0o600}


def test_what_a_person_filled_is_not_written_over(run: Run, tmp_path: Path) -> None:
    """고친 칸이 남고 그 값으로 판정한다. 지운 파일만 다시 만든다."""
    place = _folder(tmp_path)
    run("judge", str(place), keys={})
    path = place / "proofs" / "A6-1.json"
    record = json.loads(path.read_text("utf-8"))
    cells = [(row, cell) for row in record["rows"] for cell in drafts.HUMAN["A6"]]
    for row, cell in cells:
        _, _, said = run("judge", str(place), keys={})
        assert "A6: 애매하거나 빠졌다" in said
        row[cell] = "같다"
        path.write_text(json.dumps(record, ensure_ascii=False), "utf-8")
    kept = path.read_text("utf-8")
    _, _, said = run("judge", str(place), keys={})
    assert "A6: 섰다" in said and path.read_text("utf-8") == kept
    path.unlink()
    _, _, said = run("judge", str(place), keys={})
    assert "A6: 애매하거나 빠졌다" in said and path.exists()
    path.write_text(json.dumps({**record, "memo": "지어낸 글"}), "utf-8")
    code, _, said = run("judge", str(place), keys={})
    assert code == 2 and "지어낸 글" not in said


def test_steps_names_every_cell_a_person_fills(run: Run, tmp_path: Path) -> None:
    """초안에서 도구가 비워 둔 사람의 칸과 ``steps`` 의 말이 같다."""
    found = made(tmp_path, tape(whole(WINTER)))
    left: dict[str, set[str]] = {}
    for record in found.values():
        for part in (record, *record.get("rows", [])):
            blank = {key for key, value in part.items() if value == "모름"}
            left.setdefault(record["item"], set()).update(blank)
    items = tool.steps()["items"]
    assert list(items) == list(proofs.LOOKS)
    people = {item: set(how["cells"]) for item, how in items.items() if how["cells"]}
    assert people == {i: c for i, c in left.items() if c and i != "A5"}
    assert left["A5"] == {"path"} and items["A5"]["by"] == "도구"
    later = {item for item, how in items.items() if "취소를 보내는" in how["by"]}
    assert later == {*items} - {*left} - {"B1"} == {*drafts.LATER}
    _, _, text = run("steps", keys={})
    for item, cells in people.items():
        line = next(one for one in text.splitlines() if one.startswith(f"- {item}: "))
        assert line.startswith(f"- {item}: 사람") and all(
            cell in line for cell in cells
        )


def test_every_cell_a_person_can_fill_opens_nothing(tmp_path: Path) -> None:
    """사람의 칸을 모두 서는 값으로 채워도 번호의 근거와 실전은 닫혀 있다."""
    found = made(tmp_path, tape(whole(WINTER)))
    for item, cells in drafts.HUMAN.items():
        look = {**proofs.LOOKS[item].cells, **proofs.LOOKS[item].rows}
        record = found[f"{item}-1"]
        for part in record.get("rows", [record]):
            part |= {cell: look[cell].good.split(",")[0] for cell in cells}
    answer = judged(found)
    stood = {i for i, verdict in answer.items.items() if verdict is Verdict.STOOD}
    assert stood == {"A1", "A2", "A3", "A6", "B4"}
    assert answer.proofs == {LOCAL}
    assert proofs.opened(answer.proofs, answer.items) == set()


def test_a_record_with_an_unknown_cell_does_not_stand() -> None:
    """사람의 칸이 하나라도 「모름」이면 그 항목이 서지 않는다."""
    for item in {*drafts.HUMAN} & {*proofs.JUDGED}:
        look = proofs.LOOKS[item]
        cells = {**proofs.HEAD, **look.cells}
        head = {
            key: cell.good.split(",")[0] or "2031-01" for key, cell in cells.items()
        }
        row = {key: cell.good.split(",")[0] for key, cell in look.rows.items()}
        record: dict[str, Any] = {"item": item, **head}
        if row:
            sides = ("매수", "매도")
            record["rows"] = [
                {**row, **({"side": s} if "side" in row else {})} for s in sides
            ]
        assert proofs.judge([record]).items[item] is Verdict.STOOD, item
        for key in drafts.HUMAN[item]:
            part = record["rows"][0] if row else record
            good, part[key] = part[key], "모름"
            assert proofs.judge([record]).items[item] is Verdict.VAGUE, (item, key)
            part[key] = good


def test_nothing_is_written_inside_a_repository(run: Run, tmp_path: Path) -> None:
    """저장소의 기록의 자리에 스스로 쓰지 않는다. 이어진 자리도 같다."""
    before = sorted((ROOT / "tests/fixtures/kis_overseas").rglob("*"))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    inside = put(repo / "out", tape(whole(WINTER)))
    linked = put(tmp_path / "linked", tape(whole(WINTER)))
    (repo / "kept").mkdir()
    (linked / "proofs").symlink_to(repo / "kept")
    broken = put(tmp_path / "broken", tape(whole(WINTER)))
    (broken / "proofs").mkdir()
    (broken / "proofs" / "A6-1.json").symlink_to(repo / "kept" / "A6-1.json")
    places = [inside, linked, broken, ROOT / "tests/fixtures/kis_overseas"]
    for place in places:
        code, _, _ = run("judge", str(place), keys={})
        assert code == 2, place
    assert not (inside / "proofs").exists() and not [*(repo / "kept").iterdir()]
    assert sorted((ROOT / "tests/fixtures/kis_overseas").rglob("*")) == before


def test_a_line_cut_by_a_dead_watch_is_dropped(run: Run, tmp_path: Path) -> None:
    place = _folder(tmp_path)
    path = next(place.glob("*-live/reads.jsonl"))
    whole_text = path.read_bytes()
    for cut in (b'{"name": "fi', '{"name": "가'.encode()[:-1]):
        path.write_bytes(whole_text + cut)
        code, _, said = run("judge", str(place), keys={})
        assert code == 0 and "A1: 섰다" in said


@in_one_test("word", ["03", "", None])
def test_a_row_of_an_unknown_kind_is_no_order(word: Any, tmp_path: Path) -> None:
    """구분을 모르는 행은 주문도 취소도 아니다. 번호의 행에는 남는다."""
    world = whole(WINTER)
    world.orders[2].cells["rvse_cncl_dvsn"] = word
    found = made(tmp_path, tape(world))
    assert len(found["A2-1"]["rows"]) == 3 and len(found["A5-1"]["rows"]) == 4
    assert [row["row"] for row in found["A1-1"]["rows"]] == ["매도"]


def test_a_place_without_a_whole_read_is_refused(run: Run, tmp_path: Path) -> None:
    lines = _without(tape(whole(WINTER)), lambda *_: True)
    place = put(tmp_path / "out", lines)
    for one in (place, tmp_path / "none"):
        assert run("judge", str(one), keys={})[0] == 2
        assert not (one / "proofs").exists()


def test_a_summary_holds_none_of_the_values_of_the_account(
    run: Run, tmp_path: Path
) -> None:
    """요지와 화면에 주문번호, 종목, 금액, 수량, 시각, 날짜, 자유로운 글이 없다."""
    world = whole(WINTER)
    for order in world.orders:
        order.cells |= {"prdt_name": "지어낸 종목", "rjct_rson_name": "지어낸 까닭"}
        order.number = "7" + order.number[1:]
    place = put(tmp_path / "out", tape(world))
    _, _, said = run("judge", str(place), keys={})
    files = sorted((place / "proofs").iterdir())
    text = said + "".join(path.read_text("utf-8") for path in files)
    planted = {
        str(value)
        for order in world.orders
        for key, value in world.row(order).items()
        if key not in ("sll_buy_dvsn_cd", "rvse_cncl_dvsn", "ovrs_excg_cd")
        and len(str(value)) > 1
    }
    assert len(planted) > 12
    assert not {value for value in planted if value in text}
    keys = {"item", "rows", *proofs.HEAD}
    for path in files:
        record = json.loads(path.read_text("utf-8"))
        look = proofs.LOOKS[record["item"]]
        assert proofs.record_faults(record) == []
        assert set(record) <= keys | set(look.cells)
        assert all(set(row) <= set(look.rows) for row in record.get("rows", []))


def test_the_tape_of_watch_is_what_the_judge_reads(run: Run, tmp_path: Path) -> None:
    """가짜 세션으로 돌린 watch의 기록을 판정한다. 지어낸 기록과 꼴이 같다."""
    replies = broker()
    code, wire, _ = run(*WATCH, "--minutes", "1", replies=replies)
    assert code == 0 and any(url.endswith(FILLS_PATH) for _, url, _ in wire.calls)
    reads = drafts.load(tmp_path / "out")
    once = ["fills", "fills", "open-orders", "balance"]
    assert [read.name for read in reads] == once * 2
    assert [row["odno"] for row in reads[0].rows()] == ["0000000001"]
    assert reads[0].asked("ORD_END_DT") > reads[1].asked("ORD_END_DT")
    code, _, said = run("judge", str(tmp_path / "out"), keys={})
    assert code == 0 and "여는 것: 없음" in said
    assert "B8-1.json: 모름인 칸 없음" in said
    lines = (tmp_path / "out").glob("*-live/reads.jsonl")
    page, mark = (json.loads(one) for one in next(lines).read_text().splitlines()[:2])
    ours = whole(WINTER).read(times(whole(WINTER))[0], "한국")
    assert set(ours[0]) <= set(page) and set(ours[1]) <= set(mark)
    assert set(ours[0]["request"]) <= set(page["request"])
