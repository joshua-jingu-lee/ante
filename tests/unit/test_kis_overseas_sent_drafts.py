"""보낸 주문과 취소의 기록에서 끌어낸 요지가 기록의 사실뿐임을 잠근다 (#4031).

- 한 자리의 점검의 가짜 응답을 명령으로 끝까지 돌리면 사람의 칸 없이 다섯 항목이 찬다.
  그래도 실전은 닫혀 있다.
- 서는 칸마다 그 근거의 읽기를 지우면 「모름」이 된다. 하나만 어긋나게 하면 그 칸만
  다르다.

증권사의 세션과 터미널만 가짜다. 값은 모두 지어낸 것이다.
"""

from __future__ import annotations

import copy
import json
import shutil
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.unit import _overseas_sources as public
from tests.unit._one_test import in_one_test
from tests.unit.kis_overseas_orders import fill_row
from tests.unit.kis_overseas_wire import Reply
from tests.unit.test_inspect_kis_overseas import (
    SPEC,
    Run,
    _alone,
    _rows,
    broker,
    drafts,
    proofs,
    run,
)
from tests.unit.test_inspect_kis_overseas_send import CANCEL, DAY, FLAG, LOST, Desk

__all__ = ["CANCEL", "_alone", "run"]
Verdict = proofs.Verdict
CLOCKED = proofs.CLOCKED
OURS = ("A2", "A3", "A4", "A6", "A10", CLOCKED)
Tape = list[dict[str, Any]]
NUMBERS = ("0000000777", "0000000778", "0000000779")
UNKNOWN = "모름"
SHUT = "이 화면은 아무것도 열지 않는다. 지금 실전은 닫혀 있다."


class Street(Desk):
    """낸 주문과 취소가 두 목록에 명세의 꼴로 보인다. 행의 시각은 현지의 것이다."""

    def _order(self, body: dict[str, Any]) -> Reply:
        reply = super()._order(body)
        if self.answer is None:
            buying, price = body["SLL_TYPE"] == "", body["OVRS_ORD_UNPR"]
            done = self.rows[-1]["ft_ccld_qty"] == "1"
            unit = float(price) + (-0.1 if buying else 0.1)
            self.rows[-1].update(
                ord_tmd="110030",
                sll_buy_dvsn_cd="02" if buying else "01",
                ft_ord_unpr3=f"{float(price):.8f}",
                ft_ccld_unpr3=f"{unit if done else 0:.8f}",
                ft_ccld_amt3=f"{unit if done else 0:.5f}",
                prcs_stat_name="완료",
                dmst_ord_dt="20310116",
            )
        return reply

    def _cancel(self, body: dict[str, Any]) -> Reply:
        reply = super()._cancel(body)
        [old] = [row for row in self.rows if row["odno"] == body["ORGN_ODNO"]]
        old["nccs_qty"] = "0"
        self.rows.append(
            fill_row(
                "0000000900",
                1,
                0,
                0,
                pdno=body["PDNO"],
                ord_dt=DAY,
                orgn_odno=body["ORGN_ODNO"],
                rvse_cncl_dvsn="02",
                prcs_stat_name="완료",
                ord_tmd="110500",
                dmst_ord_dt="20310116",
            )
        )
        return reply


STEPS = (
    (("order", "buy", "KO", "250.5", FLAG), "매수 KO 1 250.5", True),
    (("order", "sell", "KO", "249", FLAG), "매도 KO 1 249", True),
    (("order", "buy", "KO", "230", FLAG), "매수 KO 1 230", False),
    (("cancel", NUMBERS[2], FLAG), "0779", False),
)


def inspected(desk: Desk, count: int = 4) -> Path:
    """절차의 앞의 ``count`` 걸음. 결과의 자리를 준다."""
    for argv, typed, fills in STEPS[:count]:
        desk.fills = fills
        assert desk.go(*argv, typed=typed)[0] == 0, argv
    return desk.place / "out"


@pytest.fixture
def desk(run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Desk:
    return Street(run, tmp_path, monkeypatch)


@pytest.fixture
def tape(desk: Desk) -> Tape:
    """온전한 점검의 기록. 명령마다의 파일을 이은 것이다."""
    paths = sorted(inspected(desk).glob("*-live/reads.jsonl"))
    assert len(paths) == 4
    return [json.loads(line) for p in paths for line in p.read_text().splitlines()]


def made(tape: Tape, place: Path) -> dict[str, Any]:
    """그 기록의 초안. 모두 꼴의 검사를 지난다."""
    folder = place / f"t{len([*place.iterdir()])}" / "20310101T000000Z-live"
    folder.mkdir(parents=True)
    text = "".join(json.dumps(one) + "\n" for one in tape)
    (folder / "reads.jsonl").write_text(text, "utf-8")
    found = dict(drafts.drafts(drafts.load(folder.parent)))
    assert all(proofs.record_faults(record) == [] for record in found.values())
    return found


def stood(found: dict[str, Any]) -> set[str]:
    items = proofs.judge(found.values()).items
    return {item for item in OURS if items[item] is Verdict.STOOD}


def reads(tape: Tape, name: str) -> list[int]:
    """그 이름의 끝의 표지의 자리."""
    return [n for n, one in enumerate(tape) if one.get("name") == name]


def without(tape: Tape, drop: Callable[[int], bool]) -> Tape:
    """고른 읽기를 오류로 끝난 것으로 바꾼다."""
    return [
        {**one, "error": "APIError"} if "name" in one and drop(n) else one
        for n, one in enumerate(tape)
    ]


def changed(tape: Tape, number: str, **cells: Any) -> Tape:
    """체결 내역의 모든 읽기에서 그 번호의 행의 칸을 바꾼다. ``None`` 이면 뺀다."""
    new = copy.deepcopy(tape)
    for one in new:
        if one.get("request", {}).get("name") == "fills":
            for row in one["response"]["body"]["output"]:
                if row["odno"] == number:
                    row.update(cells)
                    for key in [k for k, v in cells.items() if v is None]:
                        del row[key]
    return new


# ── 온전한 점검 ─────────────────────────────────────────────────────────────


def test_one_inspection_fills_every_item_and_the_account_stays_shut(
    desk: Desk, tape: Tape, tmp_path: Path
) -> None:
    """사람이 채울 칸이 없고 항목 여섯이 선다. 남은 벽 둘이 실전을 닫는다."""
    found = made(tape, tmp_path)
    assert stood(found) == {*OURS}
    for item in ("A2", "A3", "A4", "A6", "A10"):
        assert UNKNOWN not in json.dumps(found[f"{item}-1"], ensure_ascii=False), item
    assert not {"A2", "A3", "A4", "A6", "A10"} & {*drafts.HUMAN, *drafts.LATER}
    assert [row["order"] for row in found["A2-1"]["rows"]] == [*"abc"]
    assert [row["order"] for row in found["A10-1"]["rows"]] == [*"abc"]
    assert (
        found["A1-1"]["rows"]
        and proofs.judge(found.values()).items["A1"] is Verdict.STOOD
    )
    records, lack = [*found.values()], public.lacking(proofs, "2032-01-01")
    faults = proofs.lock_faults({"mock", "test"}, (), records, "2032-01", lack, False)
    assert lack and proofs.SWITCH in faults[-1] and len(faults) == len(lack) + 1
    code, _, said = desk.run("judge", str(desk.place / "out"), keys={})
    assert code == 0 and "A10의 시각: 섰다" in said
    assert "기록에 모자란 것이 없는 기능: 실전, 접수 여부를 모르는 주문의 정리" in said
    assert SHUT in said and "오류로 끝나 뺀 읽기" not in said


def test_a_summary_of_what_was_sent_holds_no_value_of_it(
    tape: Tape, tmp_path: Path
) -> None:
    text = json.dumps(made(tape, tmp_path), ensure_ascii=False)
    for value in (*NUMBERS, "KO", "250", "230", "0110", "1100", DAY, "NYSE"):
        assert value not in text, value


def test_judging_the_same_records_again_gives_the_same_answer(
    tape: Tape, tmp_path: Path
) -> None:
    assert made(tape, tmp_path) == made(tape, tmp_path)


# ── 근거의 읽기가 없으면 모름이다 ───────────────────────────────────────────


def after(tape: Tape, kind: str, nth: int) -> int:
    """그 종류의 ``nth`` 번째 보내기의 끝의 표지의 자리."""
    return reads(tape, kind)[nth]


def test_without_the_reads_after_it_nothing_is_said(tape: Tape, tmp_path: Path) -> None:
    """보낸 뒤의 내역이 모두 실패했다. 답에서 온 칸만 남는다."""
    first = after(tape, "order", 0)
    found = made(without(tape, lambda n: n > first), tmp_path)
    assert {row["first_seen"] for row in found["A2-1"]["rows"]} == {UNKNOWN}
    answered = {"order", "sent", "number"}
    for row in found["A10-1"]["rows"]:
        assert (row["sent"], row["number"]) == ("받아졌다", "읽힌다")
        assert {v for k, v in row.items() if k not in answered} == {UNKNOWN}
    assert "A6-1" not in found and "A3-1" not in found
    cells = {k: v for k, v in found["A4-1"].items() if k in proofs.LOOKS["A4"].cells}
    known = {"sent": "받아졌다", "code": "APBK0013", "number_to_order": "다르다"}
    assert cells == {**dict.fromkeys(cells, UNKNOWN), **known}
    assert stood(found) == {"A4"}


@in_one_test("answer", ["none", "empty", "no body"])
def test_without_the_answer_the_order_is_unknown(
    answer: str, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """답이 없거나 읽지 못한 주문도 요지에 남아 A10을 닫는다."""
    with monkeypatch.context() as patch:
        desk = Street(run, tmp_path, patch)
        inspected(desk, 2)
        given = {"none": "no answer", "empty": "no number", "no body": "no body"}
        desk.answer = LOST[given[answer]]
        desk.go(*STEPS[2][0], typed=STEPS[2][1])
        paths = sorted((tmp_path / "out").glob("*-live/reads.jsonl"))
        whole = [json.loads(x) for p in paths for x in p.read_text().splitlines()]
        cut = whole[: after(whole, "order", 2)]
        for one in (whole, cut):
            found = made(one, tmp_path)
            row = found["A10-1"]["rows"][2]
            read = answer == "empty"
            assert row["sent"] == ("받아졌다" if read else UNKNOWN)
            assert row["number"] == ("안 읽힌다" if read else UNKNOWN)
            assert (row["row"], row["times"]) == (UNKNOWN, UNKNOWN)
            assert not stood(found) & {"A2", "A10", CLOCKED}


def test_the_last_lists_must_be_read_late_enough(tape: Tape, tmp_path: Path) -> None:
    """취소의 뒤 1분의 읽기가 없으면 두 목록의 모습은 모른다. 받아진 것만 선다."""
    sent = after(tape, "cancel", 0)
    for name, cells in (
        ("fills", {"left", "order_status", "cancel_status", "number_to_row"}),
        ("open-orders", {"open_list"}),
    ):
        last = max(n for n in reads(tape, name) if n > sent)
        close = {last, last - 2} if name == "fills" else {last}
        found = made(without(tape, close.__contains__), tmp_path)["A4-1"]
        assert {k for k, v in found.items() if v == UNKNOWN} == cells, name


# ── 처음 본 폴 ──────────────────────────────────────────────────────────────


def test_the_poll_that_first_showed_the_order(tape: Tape, tmp_path: Path) -> None:
    """셋째 주문(c)은 0초, 1분, 3분에 읽었다. 보인 때와 읽지 못한 때를 가른다."""
    start = after(tape, "order", 2)
    end = [n for n in reads(tape, "fills") if n > start][6]
    rounds = [n for n in reads(tape, "fills") if start < n < end]
    assert len(rounds) == 6
    late = [n for n in reads(tape, "fills") if n >= end]
    third = {*rounds[4:], *late}

    def hide(count: int) -> Tape:
        """앞의 ``count`` 번의 읽기에서 그 행을 뺀다."""
        new = copy.deepcopy(tape)
        gone = {*rounds[: count * 2], *(late if count == 3 else ())}
        for n, one in enumerate(new):
            if one.get("name") == "fills" and n in gone:
                output = new[n - 1]["response"]["body"]["output"]
                output[:] = [row for row in output if row["odno"] != NUMBERS[2]]
        return new

    def shown(one: Tape) -> str:
        return str(made(one, tmp_path)["A2-1"]["rows"][2]["first_seen"])

    assert [shown(hide(n)) for n in range(4)] == ["폴 1", "폴 2", "폴 3", "안 보인다"]
    assert shown(without(hide(2), third.__contains__)) == UNKNOWN
    assert shown(without(hide(0), third.__contains__)) == "폴 1"


@in_one_test("seconds", [185, 200, 250])
def test_an_order_the_third_poll_missed_is_not_shown_by_a_later_read(
    seconds: int, tape: Tape, tmp_path: Path
) -> None:
    """셋째 폴의 읽기에 없던 주문은 바로 뒤의 다른 읽기에 보여도 「안 보인다」다."""
    [*_, at] = [
        datetime.fromisoformat(one["received_at_utc"])
        for one in tape[: after(tape, "order", 2)]
        if one.get("request", {}).get("name") == "order" and one["response"] == {}
    ]
    new, first = copy.deepcopy(tape), after(tape, "cancel", 0)
    later = [n for n in reads(tape, "fills") if after(tape, "order", 2) < n < first]
    assert len(later) == 9
    for n in later[:6]:
        output = new[n - 1]["response"]["body"]["output"]
        output[:] = [row for row in output if row["odno"] != NUMBERS[2]]
    for n in later[6:]:
        new[n]["received_at_utc"] = (at + timedelta(seconds=seconds)).isoformat()
    found = made(new, tmp_path)
    assert found["A2-1"]["rows"][2]["first_seen"] == "안 보인다"
    assert "A2" not in stood(found)


@in_one_test(
    "cells",
    [{"pdno": "KO/A"}, {"pdno": ""}, {"ord_dt": ""}, {"ord_dt": "2031-01-15"}],
)
def test_an_open_row_of_the_number_is_never_read_as_none(
    cells: dict[str, str], tape: Tape, tmp_path: Path
) -> None:
    """번호는 같은데 알아보지 못한 미체결의 행이 있으면 「없다」가 아니라 모른다."""
    for given, want in ((cells, UNKNOWN), ({}, "있다")):
        new = copy.deepcopy(tape)
        last = reads(tape, "open-orders")[-1]
        row = fill_row(NUMBERS[2], 1, 0, pdno="KO", ord_dt=DAY)
        new[last - 1]["response"]["body"]["output"].append({**row, **given})
        assert made(new, tmp_path)["A4-1"]["open_list"] == want
    assert made(tape, tmp_path)["A4-1"]["open_list"] == "없다"


def test_a_copy_of_a_run_is_no_new_observation(desk: Desk, tmp_path: Path) -> None:
    """결과의 자리에 실행의 폴더의 사본이 있어도 초안이 글자까지 같다."""
    place = inspected(desk, 2)
    whole = drafts.drafts(drafts.load(place))
    runs = sorted(place.glob("*-live"))
    for run_ in runs:
        shutil.copytree(run_, place / f"copy-{run_.name}")
    assert drafts.drafts(drafts.load(place)) == whole
    assert [row["order"] for row in whole["A10-1"]["rows"]] == ["a", "b"]
    lines = (runs[1] / "reads.jsonl").read_text().splitlines()
    once = [json.loads(line) for line in lines]
    fills = [n for n in reads(once, "fills") if n > after(once, "order", 0)]
    one = tmp_path / "one"
    for name in ("a-live", "b-live"):
        (one / name).mkdir(parents=True)
        text = "".join(json.dumps(x) + "\n" for x in once[: fills[1] + 1])
        (one / name / "reads.jsonl").write_text(text, "utf-8")
    [row] = drafts.drafts(drafts.load(one))["A10-1"]["rows"]
    assert (row["row"], row["row_times"]) == ("있다", UNKNOWN)


def test_the_screen_says_the_account_is_shut_and_what_was_dropped(desk: Desk) -> None:
    """빈 글의 칸은 제품의 읽기를 오류로 끝내 초안에서 빠진다. 그 수를 말한다."""
    desk.rows.append(fill_row("0000000100", 1, 0, pdno="KO", ord_dt=DAY))
    desk.rows[-1]["ft_ccld_qty"] = ""
    place = ("--out", str(desk.place / "out"))
    watch = ("watch", FLAG, "--minutes", "0", *place)
    answers = broker(fills=_rows(desk.rows), opens=_rows(desk.rows))
    assert desk.run(*watch[:-2], replies=answers)[0] == 0
    code, _, said = desk.run("judge", str(desk.place / "out"), keys={})
    first = said.splitlines()[0]
    assert code == 0 and SHUT in said
    assert first.startswith("오류로 끝나 뺀 읽기: fills 1, open-orders 1. 그 답은")
    assert "A3: 체결 없는 주문의 행을 온전히 읽은 것이 없다" in said
    assert "드러내는 테스트 넷, 접수의 시각의 스위치" in said
    assert len(proofs.REVEALS) == 4
    assert "아무것도 열지 않는다" in SPEC.read_text("utf-8")


def test_a_short_round_of_reads_is_not_filled_in(tape: Tape, tmp_path: Path) -> None:
    """앱의 체결이 섞여 3분의 읽기가 없다. 못 본 주문은 모른다고 적는다."""
    start, end = after(tape, "order", 2), reads(tape, "cancel")[0]
    rounds = [n for n in reads(tape, "fills") if start < n < end]
    hidden = changed(tape, NUMBERS[2], odno="0000000555")
    late = {n for n in rounds[4:]} | {n for n in reads(tape, "fills") if n >= end}
    row = made(without(hidden, late.__contains__), tmp_path)["A2-1"]["rows"][2]
    assert row["first_seen"] == UNKNOWN


# ── 행의 주문시각이 하나인가 ────────────────────────────────────────────────


def _times_of_c(one: Tape, place: Path) -> str:
    return str(made(one, place)["A10-1"]["rows"][2]["row_times"])


def test_the_times_of_the_rows_of_one_order(tape: Tape, tmp_path: Path) -> None:
    """읽기 둘에서 시각이 하나면 하나다. 한 읽기 안이든 걸쳐서든 둘이면 여럿이다."""
    start = after(tape, "order", 2)
    fills = [n for n in reads(tape, "fills") if n > start]
    assert _times_of_c(tape, tmp_path) == "하나다"
    one_round = without(tape, {*fills[2:]}.__contains__)
    assert _times_of_c(one_round, tmp_path) == UNKNOWN
    assert _times_of_c(without(tape, {*fills}.__contains__), tmp_path) == UNKNOWN
    across, within = copy.deepcopy(tape), copy.deepcopy(tape)
    for new, both in ((across, False), (within, True)):
        output = new[fills[-1] - 1]["response"]["body"]["output"]
        [row] = [row for row in output if row["odno"] == NUMBERS[2]]
        if both:
            output.append({**row, "ord_tmd": "111200"})
        else:
            row["ord_tmd"] = "111200"
        found = made(new, tmp_path)
        assert found["A10-1"]["rows"][2]["row_times"] == "여럿이다", both
        assert proofs.judge(found.values()).items["A10"] is Verdict.COUNTER


def test_a_row_read_before_the_order_is_not_of_the_order(
    tape: Tape, tmp_path: Path
) -> None:
    """같은 번호와 종목의 앞의 행은 다시 쓰인 번호의 것이다. 낸 뒤의 읽기만 본다."""
    new, start = copy.deepcopy(tape), after(tape, "order", 2)
    first = [n for n in reads(tape, "fills") if n < start][-1]
    row = fill_row(NUMBERS[2], 1, 1, pdno="KO", ord_dt=DAY, ord_tmd="093100")
    new[first - 1]["response"]["body"]["output"].append(row)
    whole, found = made(tape, tmp_path), made(new, tmp_path)
    for item in ("A2-1", "A6-1", "A10-1"):
        assert found[item] == whole[item], item


def test_an_answer_that_is_not_whole_is_not_read(tape: Tape, tmp_path: Path) -> None:
    """200이 아닌 답의 거부는 증권사가 받지 않았다는 말로 읽지 않는다."""
    for status, word in ((500, UNKNOWN), (200, "거부됐다")):
        new = copy.deepcopy(tape)
        page = new[after(tape, "order", 1) - 1]
        assert page["request"]["name"] == "order"
        page["response"]["status"] = status
        page["response"]["body"] = {"rt_cd": "1", "msg_cd": "APBK0400"}
        assert made(new, tmp_path)["A10-1"]["rows"][1]["sent"] == word


# ── 하나씩 어긋난 답 ────────────────────────────────────────────────────────

ROW: dict[str, tuple[dict[str, Any], dict[str, str]]] = {
    "other side": ({"sll_buy_dvsn_cd": "02"}, {"same_side": "다르다"}),
    "no side": ({"sll_buy_dvsn_cd": "09"}, {"same_side": UNKNOWN}),
    "two shares": ({"ft_ord_qty": "2"}, {"same_quantity": "다르다"}),
    "no quantity": ({"ft_ord_qty": ""}, {"same_quantity": UNKNOWN}),
    "other price": ({"ft_ord_unpr3": "249.01000000"}, {"same_price": "다르다"}),
    "no price": ({"ft_ord_unpr3": None}, {"same_price": UNKNOWN}),
    "in a minute": ({"ord_tmd": "010100"}, {"times": "1분 안"}),
    "a minute and more": ({"ord_tmd": "010101"}, {"times": "그 밖"}),
    "half an hour": ({"ord_tmd": "113030"}, {"times": "그 밖"}),
    "over midnight": ({"ord_tmd": "005930"}, {"times": "1분 안"}),
    "thirteen hours": ({"ord_tmd": "140000"}, {}),
    "no time": ({"ord_tmd": ""}, {"times": UNKNOWN}),
}
"매도(b)의 행에서 바꾸는 칸과, 달라지는 요지의 칸. 답의 시각은 01:00:00이다."


@in_one_test("name", list(ROW))
def test_only_the_cell_that_differs_is_changed(
    name: str, tape: Tape, tmp_path: Path
) -> None:
    cells, want = ROW[name]
    whole, found = (
        made(tape, tmp_path),
        made(changed(tape, NUMBERS[1], **cells), tmp_path),
    )
    before, now = (one["A10-1"]["rows"] for one in (whole, found))
    assert {k: v for k, v in now[1].items() if v != before[1][k]} == want
    assert (now[0], now[2]) == (before[0], before[2])
    lost = CLOCKED if "times" in want else "A10"
    fine = not want or want.get("times") == "1분 안"
    assert (lost in stood(found)) is fine
    assert "A4" in stood(found) and "A2" in stood(found)


def test_the_row_of_another_symbol_or_day_is_not_ours(
    tape: Tape, tmp_path: Path
) -> None:
    """번호가 같아도 종목이나 날짜가 다르면 우리 주문의 행이 아니다."""
    for cells in ({"pdno": "AAPL"}, {"ord_dt": "20310114"}):
        found = made(changed(tape, NUMBERS[1], **cells), tmp_path)
        row = found["A10-1"]["rows"][1]
        assert (row["row"], row["same_price"], row["times"]) == (
            "없다",
            UNKNOWN,
            UNKNOWN,
        )
        assert found["A2-1"]["rows"][1]["first_seen"] == "안 보인다"
        assert [one["side"] for one in found["A6-1"]["rows"]] == ["매수"]
        assert not stood(found) & {"A2", "A6", "A10", CLOCKED}
    korean = made(changed(tape, NUMBERS[1], ord_dt="20310116"), tmp_path)
    assert korean["A10-1"]["rows"][1]["row"] in ("있다", "없다")


FILL: dict[str, tuple[dict[str, Any], dict[str, str]]] = {
    "worse": (
        {"ft_ccld_unpr3": "248.90000000", "ft_ccld_amt3": "248.90000"},
        {"price": "지정가보다 낮다"},
    ),
    "equal": (
        {"ft_ccld_unpr3": "249.00000000", "ft_ccld_amt3": "249.00000"},
        {"price": "지정가와 같다"},
    ),
    "rounded": ({"ft_ccld_amt3": "249.1"}, {}),
    "rounded away": ({"ft_ccld_amt3": "249.2"}, {"amount": "반올림 밖"}),
    "off by a cent": ({"ft_ccld_amt3": "249.11000"}, {"amount": "반올림 밖"}),
    "no amount": ({"ft_ccld_amt3": ""}, {"amount": UNKNOWN}),
    "no unit": ({"ft_ccld_unpr3": "0"}, {"price": UNKNOWN, "amount": UNKNOWN}),
    "half": (
        {"ft_ccld_qty": "0.5", "ft_ccld_amt3": "124.55000"},
        {"quantity": "다르다"},
    ),
}
"매도(b)의 체결의 행에서 바꾸는 칸과 달라지는 요지의 칸. 체결가는 249.1이다."


@in_one_test("name", list(FILL))
def test_the_fill_is_compared_with_the_order_that_was_sent(
    name: str, tape: Tape, tmp_path: Path
) -> None:
    cells, want = FILL[name]
    whole, found = (
        made(tape, tmp_path),
        made(changed(tape, NUMBERS[1], **cells), tmp_path),
    )
    before, now = (one["A6-1"]["rows"] for one in (whole, found))
    assert before[1]["price"] == "지정가보다 높다" and before[0] == now[0]
    assert {k: v for k, v in now[1].items() if v != before[1][k]} == want
    assert ("A6" in stood(found)) is (name in ("equal", "rounded"))


LISTS: dict[str, tuple[str, dict[str, Any], dict[str, str]]] = {
    "left": (NUMBERS[2], {"nccs_qty": "1"}, {"left": "0이 아니다"}),
    "order status": (NUMBERS[2], {"prcs_stat_name": "전송"}, {"order_status": "전송"}),
    "blank": (NUMBERS[2], {"prcs_stat_name": " "}, {"order_status": "빈 글"}),
    "new word": (NUMBERS[2], {"prcs_stat_name": "보류"}, {"order_status": "모르는 글"}),
    "no word": (NUMBERS[2], {"prcs_stat_name": None}, {"order_status": UNKNOWN}),
    "cancel status": (
        "0000000900",
        {"prcs_stat_name": "거부"},
        {"cancel_status": "거부"},
    ),
    "other number": ("0000000900", {"odno": "0000000901"}, {"number_to_row": "다르다"}),
    "no row": (
        *("0000000900", {"orgn_odno": "0000000001"}),
        {"number_to_row": "행이 없다", "cancel_status": UNKNOWN},
    ),
    "other symbol": (
        *("0000000900", {"pdno": "AAPL"}),
        {"number_to_row": "행이 없다", "cancel_status": UNKNOWN},
    ),
}


@in_one_test("name", list(LISTS))
def test_the_two_lists_after_the_cancel(name: str, tape: Tape, tmp_path: Path) -> None:
    number, cells, want = LISTS[name]
    whole = made(tape, tmp_path)["A4-1"]
    now = made(changed(tape, number, **cells), tmp_path)["A4-1"]
    assert {k: v for k, v in now.items() if v != whole[k]} == want
    assert proofs.judge([now]).items["A4"] is Verdict.STOOD


# ── 거부와 모자란 주문 ──────────────────────────────────────────────────────


def test_a_refused_order_stays_against_it_after_another_is_taken(desk: Desk) -> None:
    """다시 낸 것이 받아져도 닫힌 채다. 새 자리의 온전한 점검은 선다."""
    desk.fills, desk.answer = True, LOST["refused"]
    assert desk.go("order", "buy", "KO", "251", FLAG, typed="매수 KO 1 251")[0] == 0
    desk.answer = None
    place = inspected(desk)
    found = drafts.drafts(drafts.load(place))
    assert [row["sent"] for row in found["A10-1"]["rows"]] == [
        "거부됐다",
        *["받아졌다"] * 3,
    ]
    assert proofs.judge(found.values()).items["A10"] is Verdict.COUNTER
    assert "거부된 주문은 반례로 남는다" in SPEC.read_text("utf-8")


def test_two_orders_are_not_enough(desk: Desk) -> None:
    found = drafts.drafts(drafts.load(inspected(desk, 2)))
    items = proofs.judge(found.values()).items
    assert [len(found[f"{i}-1"]["rows"]) for i in ("A2", "A10")] == [2, 2]
    assert (items["A2"], items["A10"]) == (Verdict.SHORT, Verdict.SHORT)


def test_a_refused_or_failed_cancel(desk: Desk) -> None:
    inspected(desk, 3)
    desk.answer = LOST["refused"]
    desk._cancel = lambda b: desk.answer  # type: ignore[method-assign, assignment, return-value]
    assert desk.go(*STEPS[3][0], typed=STEPS[3][1])[0] == 0
    found = drafts.drafts(drafts.load(desk.place / "out"))["A4-1"]
    assert (found["sent"], found["code"]) == ("거부됐다", "APBK0400")
    assert (found["number_to_order"], found["number_to_row"]) == (UNKNOWN, UNKNOWN)
    assert (found["left"], found["open_list"]) == ("0이 아니다", "있다")


def test_every_order_that_was_seen_without_a_fill_is_listed(
    tape: Tape, tmp_path: Path
) -> None:
    """앱의 주문은 d로 적는다. 체결 없는 칸의 꼴이 하나라도 틀리면 반례다."""
    app = fill_row("0000000101", 1, 0, pdno="KO", ord_dt=DAY, ft_ccld_qty="")
    new = copy.deepcopy(tape)
    [*_, last] = [one for one in new if one.get("request", {}).get("name") == "fills"]
    last["response"]["body"]["output"].append(app)
    for one, want in ((tape, {"c": "0의 글"}), (new, {"c": "0의 글", "d": "빈 글"})):
        found = made(one, tmp_path)
        words = {row["order"]: row["unfilled"] for row in found["A3-1"]["rows"]}
        assert words == want
        assert ("A3" in stood(found)) is ("d" not in want)
