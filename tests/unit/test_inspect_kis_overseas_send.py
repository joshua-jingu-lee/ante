"""점검의 도구가 보내는 주문과 취소의 관문을 잠근다 (#4031).

- 사람이 터미널에서 되적은 글이 같을 때만, 확인받은 요청 하나가 한 번 나간다. 건너뛰는
  인자와 환경 변수와 다른 부르는 자리가 없다. 대조군이 있다.
- 다시 실행해도, 거부나 시간 초과나 모르는 답 뒤에도 같은 요청은 다시 나가지 않는다.
- 보낸 것의 기록과 화면에 계좌번호, 이름, 키, 토큰이 없다.

증권사의 세션과 터미널만 가짜다. 값은 모두 지어낸 것이다.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import io
import itertools
import json
import os
import shlex
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ante.core import clock
from tests.unit._one_test import in_one_test
from tests.unit.contracts.test_broker_departures import _walk
from tests.unit.kis_overseas_adapter_kit import (
    LIVE,
    ORDER_PATH,
    PAPER,
    overseas,
    quick_window,
)
from tests.unit.kis_overseas_orders import fill_row
from tests.unit.kis_overseas_replies import buyable_output, holding_row, price_body
from tests.unit.kis_overseas_wire import Reply
from tests.unit.test_inspect_kis_overseas import (
    CANCEL,
    CANO,
    KEYS,
    ROOT,
    SECRETS,
    SPEC,
    Run,
    _alone,
    _rows,
    broker,
    probe,
    run,
    tool,
    wrapped,
)

__all__ = ["_alone", "run"]
SOURCE = (ROOT / "scripts/inspect_kis_overseas.py").read_text("utf-8")
FLAG = "--server-stopped-or-separate-key"
BUY = ("order", "buy", "KO", "250.5", FLAG)
SELL = ("order", "sell", "KO", "249", FLAG)
NUMBER = "0000000777"
MOMENT = datetime(2031, 1, 15, 16, 0, tzinfo=UTC)
"뉴욕의 11시. 한국은 다음 날 01시다."
DAY = "20310115"
LINE = "매수 KO 1 250.5"


class Hand(io.StringIO):
    """사람의 터미널. 읽은 만큼 확인을 물은 것이다."""

    def isatty(self) -> bool:
        return True


class Desk:
    """주문을 받아 두 목록에 보이는 가짜 증권사와, 그 앞의 사람."""

    def __init__(self, run: Run, place: Path, patch: pytest.MonkeyPatch) -> None:
        self.run, self.place, self.patch = run, place, patch
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.rows: list[dict[str, Any]] = []
        self.fills, self.last, self.held = True, "250.0000", 1.0
        self.answer: Reply | None = None
        self.asked = ""
        self.hand: Any = None
        self.drop = getattr(tool, "drop_typed", lambda: None)
        patch.setattr(probe, "default_out", lambda: place / "home")
        patch.setattr(tool, "drop_typed", lambda: None, raising=False)

    def _order(self, body: dict[str, Any]) -> Reply:
        self.sent.append(("order", body))
        if self.answer is not None:
            return self.answer
        number = f"{777 + len(self.rows):010d}"
        done = 1 if self.fills else 0
        self.rows.append(
            fill_row(
                number,
                1,
                done,
                pdno=body["PDNO"],
                ord_dt=DAY,
                ovrs_excg_cd=body["OVRS_EXCG_CD"],
            )
        )
        return Reply.of(self.accepted(number))

    @staticmethod
    def accepted(number: Any) -> dict[str, Any]:
        output = {"ODNO": number, "ORD_TMD": "010000", "KRX_FWDG_ORD_ORGNO": CANO}
        return {"rt_cd": "0", "msg_cd": "APBK0013", "msg1": CANO, "output": output}

    def _cancel(self, body: dict[str, Any]) -> Reply:
        self.sent.append(("cancel", body))
        return self.answer or Reply.of(self.accepted("0000000900"))

    def go(self, *argv: str, typed: str = "", terminal: bool = True) -> tuple[int, str]:
        """명령 하나. 화면의 글과 끝의 값을 준다."""
        hand = Hand(typed + "\n") if terminal else io.StringIO(typed + "\n")
        self.patch.setattr(sys, "stdin", self.hand or hand)
        self.patch.setattr(sys.stdout, "isatty", lambda: terminal, raising=False)
        held = f"{self.held:g}"
        answers = broker(
            fills=lambda _: _rows(self.rows),
            opens=lambda _: _rows([r for r in self.rows if r["nccs_qty"] != "0"]),
            balance=_rows(
                [holding_row("KO", ovrs_excg_cd="NYSE", ovrs_cblc_qty=held)],
                "output1",
            ),
            price=Reply.of(price_body(rsym="", last=self.last)),
            buyable=Reply.of({"rt_cd": "0", "output": buyable_output()}),
        )
        answers |= {LIVE + ORDER_PATH: self._order, CANCEL: self._cancel}
        at = None if clock.now(UTC) >= MOMENT else MOMENT
        place = ("--out", str(self.place / "out"))
        code, _, said = self.run(*argv, *place, replies=answers, at=at)
        self.asked = typed if hand.tell() else ""
        return code, said

    def kept(self) -> str:
        """결과의 자리의 모든 파일의 이름과 글."""
        files = [p for p in self.place.rglob("*") if p.is_file()]
        return "".join(f"{p.name}\n{p.read_text('utf-8')}" for p in sorted(files))


@pytest.fixture
def desk(run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Desk:
    return Desk(run, tmp_path, monkeypatch)


# ── 보낸다 ──────────────────────────────────────────────────────────────────


def test_one_confirmed_order_leaves_as_the_product_sends_it(desk: Desk) -> None:
    """바디가 관문이 없는 제품의 것과 글자까지 같다."""
    code, said = desk.go(*BUY, typed=LINE)
    assert (code, len(desk.sent)) == (0, 1)
    assert "실제 계좌에 실제 주문을 보냅니다" in said and f"주문번호: {NUMBER}" in said

    async def plain() -> Any:
        ok = Reply.of({"rt_cd": "0", "output": {"ODNO": NUMBER}})
        with quick_window():
            made, wire = overseas({**broker(), LIVE + ORDER_PATH: ok})
            await made.prepare_order("KO", "buy")
            await made.place_order("KO", "buy", 1, "limit", 250.5)
        return wire.calls[-1][2]["json"]

    bare = asyncio.run(plain())
    ours = desk.sent[0][1]
    account = {"CANO", "ACNT_PRDT_CD"}
    assert {k: v for k, v in ours.items() if k not in account} == {
        k: v for k, v in bare.items() if k not in account
    }
    assert (ours["ORD_QTY"], ours["OVRS_ORD_UNPR"]) == ("1", "250.5")


def test_the_reads_go_on_for_one_more_round_after_the_fill(desk: Desk) -> None:
    """체결의 행을 본 읽기의 다음 읽기에서 끝난다. 체결이 없으면 셋을 읽는다."""
    for fills, rounds, argv in ((True, 3, BUY), (False, 4, (*BUY[:3], "249.5", FLAG))):
        desk.fills = fills
        mark = '"name": "open-orders", "error"'
        before = desk.kept().count(mark)
        price = argv[3]
        assert desk.go(*argv, typed=f"매수 KO 1 {price}")[0] == 0
        assert desk.kept().count(mark) - before == rounds


def test_a_sell_and_a_cancel_go_once_each(desk: Desk) -> None:
    assert desk.go(*SELL, typed="매도 KO 1 249")[0] == 0
    desk.fills = False
    assert desk.go(*BUY, typed=LINE)[0] == 0
    code, said = desk.go("cancel", "0000000778", FLAG, typed="0778")
    assert (code, [name for name, _ in desk.sent]) == (0, ["order", "order", "cancel"])
    body = desk.sent[-1][1]
    assert (body["ORGN_ODNO"], body["RVSE_CNCL_DVSN_CD"]) == ("0000000778", "02")
    assert (body["ORD_QTY"], "취소 요청이 받아졌습니다" in said) == ("1", True)


# ── 보내지 않는다 ───────────────────────────────────────────────────────────

WRONG = ["", "y", "yes", "매수", "매수 KO 1", "매도 KO 1 250.5", "매수 KO 2 250.5"]
WRONG += ["매수 KO 1 250.6", "매수 AAPL 1 250.5", "매수 KO 1 250.5 y", "매수KO1250.5"]


@in_one_test("typed", WRONG)
def test_nothing_leaves_unless_the_line_is_typed_back(
    typed: str, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = Desk(run, tmp_path, monkeypatch)
    code, said = desk.go(*BUY, typed=typed)
    assert (code, desk.sent) == (2, []) and "보내지 않았습니다" in said


def test_an_interrupted_question_sends_nothing(desk: Desk) -> None:
    """물음의 도중에 멈춤이 왔으면 같은 글을 쳐도 보내지 않는다."""

    def stopped(_: str) -> str:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        return LINE

    desk.patch.setattr("builtins.input", stopped)
    code, said = desk.go(*BUY)
    assert (code, desk.sent) == (2, []) and "보내지 않았습니다" in said


@in_one_test("argv", [BUY, SELL, ("cancel", NUMBER, FLAG)])
def test_without_a_terminal_not_even_the_token_is_asked(
    argv: tuple[str, ...], run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = Desk(run, tmp_path, monkeypatch)
    for name in ("CI", "FORCE", "YES", "KIS_PROBE_YES"):
        monkeypatch.setenv(name, "1")
    code, said = desk.go(*argv, typed=LINE, terminal=False)
    assert (code, desk.sent, desk.kept()) == (2, [], "")
    assert "터미널에서 사람이" in said
    assert desk.go(*argv[:-1], typed=LINE)[0] == 2
    assert (desk.sent, desk.kept()) == ([], "")


@in_one_test(
    ("name", "changes", "argv", "typed"),
    [
        ("far above", {}, ("order", "buy", "KO", "301", FLAG), "매수 KO 1 301"),
        ("far below", {}, ("order", "buy", "KO", "199", FLAG), "매수 KO 1 199"),
        ("no price", {"last": ""}, BUY, LINE),
        ("no holding", {"held": 0.0}, SELL, "매도 KO 1 249"),
        ("half a share", {"held": 0.5}, SELL, "매도 KO 1 249"),
        ("unknown name", {}, ("order", "buy", "ZZZZ", "250", FLAG), "매수 ZZZZ 1 250"),
        ("not ours", {}, ("cancel", "0000000123", FLAG), "0123"),
        ("no number", {}, ("cancel", "", FLAG), ""),
    ],
)
def test_an_order_that_cannot_be_checked_is_not_asked_about(
    name: str,
    changes: dict[str, Any],
    argv: tuple[str, ...],
    typed: str,
    run: Run,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desk = Desk(run, tmp_path, monkeypatch)
    vars(desk).update(changes)
    code, said = desk.go(*argv, typed=typed)
    assert code != 0 and desk.sent == [] and desk.asked == "", (name, said)


def test_an_order_of_the_app_is_not_cancelled(desk: Desk) -> None:
    """두 목록에 있고 살아 있어도 이 도구가 오늘 이 자리에서 낸 것이 아니면 멈춘다."""
    desk.rows = [fill_row("0000000123", 1, 0, pdno="KO", ord_dt=DAY)]
    code, said = desk.go("cancel", "0000000123", FLAG, typed="0123")
    assert (code, desk.sent, desk.asked) == (2, [], "")
    assert "오늘 낸 주문이 아니라" in said


def test_a_list_that_cannot_be_read_stops_before_the_question(desk: Desk) -> None:
    desk.rows = [{"odno": "0000000001"}]
    code, said = desk.go(*BUY, typed=LINE)
    assert (code, desk.sent, desk.asked) == (1, [], "") and "앞의 읽기가" in said


def test_the_edge_of_the_width_is_sent(desk: Desk) -> None:
    for price in ("300", "200"):
        argv = ("order", "buy", "KO", price, FLAG)
        assert desk.go(*argv, typed=f"매수 KO 1 {price}")[0] == 0
    assert len(desk.sent) == 2


@in_one_test("price", ["0", "-1", "nan", "inf", "1e2", "250,5", ""])
def test_a_price_that_is_no_number_is_refused(price: str, run: Run) -> None:
    with pytest.raises(SystemExit) as ended:
        run("order", "buy", "KO", price, FLAG)
    assert ended.value.code == 2


# ── 두 번 보내지 않는다 ─────────────────────────────────────────────────────

LOST = {
    "accepted": None,
    "refused": Reply.of({"rt_cd": "1", "msg_cd": "APBK0400", "msg1": "거부"}),
    "server error": Reply.of({"rt_cd": "1", "msg_cd": "EGW00201"}, status=500),
    "no answer": Reply(error=TimeoutError()),
    "no body": Reply(chunks=(b"<html>",)),
    "no number": Reply.of({"rt_cd": "0", "output": {}}),
}


@in_one_test("name", list(LOST))
@in_one_test("kind", ["order", "cancel"])
def test_the_same_request_never_leaves_twice(
    kind: str, name: str, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """어떤 답에서도 한 실행이 하나만 보내고, 다시 실행하면 묻지도 않는다."""
    desk = Desk(run, tmp_path, monkeypatch)
    desk.fills, argv, typed = False, BUY, LINE
    if kind == "cancel":
        assert desk.go(*BUY, typed=LINE)[0] == 0
        desk.sent.clear()
        argv, typed = ("cancel", NUMBER, FLAG), NUMBER[-4:]
    desk.answer = LOST[name]
    code, said = desk.go(*argv, typed=typed)
    assert (code, len(desk.sent)) == (0, 1), said
    lost = name != "accepted" and (kind, name) != ("cancel", "no number")
    assert (GONE in said) is lost
    desk.answer = None
    code, said = desk.go(*argv, typed=typed)
    assert (code, len(desk.sent), desk.asked) == (2, 1, "")
    assert "이미 보낸 요청" in said


def test_a_mark_made_meanwhile_stops_the_request(desk: Desk) -> None:
    """물음의 뒤에 다른 실행이 먼저 보냈다. 관문이 표지에서 멈춘다."""

    def meanwhile(_: str) -> str:
        folder = desk.place / "home/sent"
        (folder / f"{DAY}-buy-KO-250.5").touch()
        return LINE

    desk.patch.setattr("builtins.input", meanwhile)
    code, said = desk.go(*BUY)
    assert (code, desk.sent) == (1, []) and "보내지 않았습니다" in said


def test_the_mark_is_left_before_the_request(desk: Desk) -> None:
    """보내는 도중에 죽어도 표지가 남는다."""
    seen: list[bool] = []
    real = desk._order

    def watched(body: dict[str, Any]) -> Reply:
        seen.append((desk.place / "home/sent" / f"{DAY}-buy-KO-250.5").exists())
        return real(body)

    desk._order = watched  # type: ignore[method-assign]
    assert desk.go(*BUY, typed=LINE)[0] == 0
    assert seen == [True]


# ── 관문 ────────────────────────────────────────────────────────────────────

BODY = {"PDNO": "KO", "OVRS_ORD_UNPR": "250.5", "ORD_DVSN": "00"}
WHOLE = {**BODY, "ORD_QTY": "1"}
ORDER_URL = LIVE + ORDER_PATH
PASSES: dict[str, tuple[str, str, str, dict[str, Any], bool]] = {
    "the same": ("POST", ORDER_URL, "TTTT1002U", WHOLE, True),
    "two shares": ("POST", ORDER_URL, "TTTT1002U", {**WHOLE, "ORD_QTY": "2"}, False),
    "no quantity": ("POST", ORDER_URL, "TTTT1002U", BODY, False),
    "other name": ("POST", ORDER_URL, "TTTT1002U", {**WHOLE, "PDNO": "AAPL"}, False),
    "other price": (
        *("POST", ORDER_URL, "TTTT1002U"),
        *({**WHOLE, "OVRS_ORD_UNPR": "2505"}, False),
    ),
    "market": ("POST", ORDER_URL, "TTTT1002U", {**WHOLE, "ORD_DVSN": "01"}, False),
    "sell code": ("POST", ORDER_URL, "TTTT1006U", WHOLE, False),
    "paper code": ("POST", ORDER_URL, "VTTT1002U", WHOLE, False),
    "paper": ("POST", PAPER + ORDER_PATH, "TTTT1002U", WHOLE, False),
    "cancel path": ("POST", CANCEL, "TTTT1002U", WHOLE, False),
    "no body": ("POST", ORDER_URL, "TTTT1002U", {}, False),
    "other method": ("PUT", ORDER_URL, "TTTT1002U", WHOLE, False),
}


@in_one_test("name", list(PASSES))
def test_the_gate_lets_only_the_confirmed_request_through(
    name: str, tmp_path: Path
) -> None:
    """확인 하나로 하나만 나간다. 다른 요청은 확인을 쓰고 끝난다."""
    method, url, code, body, passes = PASSES[name]

    async def scenario() -> None:
        ok = Reply.of({"rt_cd": "0", "output": {"ODNO": NUMBER}})
        urls = [ORDER_URL, CANCEL, PAPER + ORDER_PATH]
        with quick_window():
            made, wire, kept = wrapped({**broker(), **dict.fromkeys(urls, ok)})
            buy = tool.product_code.BUY
            made.ticket = tool.Ticket("order", buy, BODY, tmp_path / "mark")
            for turn in range(2):
                left = (tmp_path / "mark").exists()
                (tmp_path / "mark").unlink(missing_ok=True)
                try:
                    await made._request(method, url, code, json_data=body)
                except Exception:
                    assert not passes or turn == 1
            assert len(wire.calls) == passes
            assert (left, bool(kept)) == (passes, passes)
            assert made.ticket is None or method != "POST"

    asyncio.run(scenario())


def senders(source: str) -> dict[str, set[str]]:
    """보내는 이름마다 그것을 쓰는 함수. ``ticket`` 은 확인을 넣는 자리다."""
    found: dict[str, set[str]] = {}
    names = {"place_order", "cancel_order", "modify_order", "_send_order", "_request"}
    for node, owner in _walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr in names:
            found.setdefault(node.attr, set()).add(owner)
        if isinstance(node, ast.Constant) and node.value in names:
            found.setdefault(str(node.value), set()).add(owner)
        if isinstance(node, ast.Assign):
            for target in node.targets:
                pairs = [(target, node.value)]
                if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                    pairs = list(zip(target.elts, node.value.elts, strict=True))
                for one, value in pairs:
                    if isinstance(one, ast.Attribute) and one.attr == "ticket":
                        if ast.unparse(value) != "None":
                            found.setdefault("ticket", set()).add(owner)
    return found


SITES = {
    "place_order": {"ready_order.place_it"},
    "cancel_order": {"ready_cancel.cancel_it"},
    "ticket": {"confirm"},
}


def test_the_requests_are_sent_from_the_listed_places_only() -> None:
    assert senders(SOURCE) == SITES
    nodes = [*_walk(ast.parse(SOURCE))]
    confirmed = sorted(o for n, o in nodes if _calls(n, "confirm"))
    assert confirmed == ["ready_cancel", "ready_order"]
    terminal = sorted(o for n, o in nodes if _calls(n, "refuse_no_terminal"))
    assert terminal == ["confirm", "send"]
    assert "reader.cancel_order(number, once=True)" in SOURCE


def _calls(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Call) and ast.unparse(node.func) == name


@in_one_test(
    "line",
    [
        "    reader.ticket = Ticket('order', None, {}, None)\n",
        "    await reader.place_order('KO', 'buy', 1, 'limit', 1.0)\n",
        "    await getattr(reader, 'cancel_order')('1')\n",
        "    await reader._request('POST', '', '')\n",
    ],
)
def test_control_another_way_to_send_is_caught(line: str) -> None:
    more = SOURCE + "\n\nasync def other(reader):\n" + line
    assert senders(more) != SITES


def test_there_is_no_way_to_skip_the_question(monkeypatch: pytest.MonkeyPatch) -> None:
    """보내는 두 명령의 인자는 닫힌 목록이고, 이 파일은 환경 변수를 직접 읽지 않는다."""
    made: dict[str, set[str]] = {}
    real = argparse.ArgumentParser.add_argument

    def noted(self: Any, *names: str, **options: Any) -> Any:
        made.setdefault(self.prog.split()[-1], set()).update(names)
        return real(self, *names, **options)

    monkeypatch.setattr(argparse.ArgumentParser, "add_argument", noted)
    with pytest.raises(SystemExit):
        tool.main(["cancel", "--help"])
    common = {FLAG, "--out", "-h", "--help"}
    assert made["order"] == {"side", "symbol", "price", *common}
    assert made["cancel"] == {"number", *common}
    assert "environ" not in SOURCE and "getenv" not in SOURCE
    named = SOURCE.count("probe._env(probe.ENV_HOLDER_NAME)")
    assert SOURCE.count("probe._env(") == named == 1


# ── 가림 ────────────────────────────────────────────────────────────────────


@in_one_test("answer", ["accepted", "refused", "no number"])
def test_what_was_sent_is_kept_masked(
    answer: str, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """요청의 계좌번호와, 답의 글과 모르는 칸에 심은 값이 파일과 화면에 없다."""
    desk = Desk(run, tmp_path, monkeypatch)
    planted = " ".join((*SECRETS, KEYS["KIS_PROBE_ACCOUNT_NO"]))
    if answer == "refused":
        reply = {"rt_cd": "1", "msg_cd": "APBK0400", "msg1": planted}
        desk.answer = Reply.of({**reply, "output": {"NEW": planted}})
    elif answer == "no number":
        desk.answer = Reply.of({"rt_cd": "0", "output": planted, "msg1": planted})
    code, said = desk.go(*BUY, typed=LINE)
    assert (code, desk.sent[0][1]["CANO"]) == (0, CANO)
    text = said + desk.kept()
    assert not [secret for secret in SECRETS if secret in text]
    pages = [
        json.loads(line)
        for path in (tmp_path / "out").glob("*-live/reads.jsonl")
        for line in path.read_text("utf-8").splitlines()
    ]
    asked, replied = [
        one for one in pages if one.get("request", {}).get("name") == "order"
    ]
    assert asked["response"] == {}
    assert asked["request"]["params"]["PDNO"] == "KO"
    assert asked["request"]["params"]["CANO"].startswith("[가림")
    if answer == "accepted":
        output = replied["response"]["body"]["output"]
        assert (output["ODNO"], output["ORD_TMD"]) == (NUMBER, "010000")
        assert output["KRX_FWDG_ORD_ORGNO"].startswith("[가림")
    assert [p["name"] for p in pages if "name" in p].count("order") == 1


def test_the_result_is_not_kept_inside_a_repository(desk: Desk) -> None:
    (desk.place / ".git").mkdir()
    assert desk.go(*BUY, typed=LINE)[0] == 2
    assert desk.sent == []


# ── 절차와 스펙 ─────────────────────────────────────────────────────────────


def test_the_commands_of_the_steps_are_the_real_ones(desk: Desk) -> None:
    """절차의 명령을 글자 그대로 차례로 친다. 보기의 단가는 가짜의 현재가에 맞춘다."""
    lines = [line.split(": ", 1)[1] for line in tool.WHEN if line[:2] in _numbered()]
    commands = [shlex.split(line) for line in lines]
    assert [one[0] for one in commands] == ["order"] * 3 + ["cancel", "judge"]
    desk.last = "70.3"
    typed = ["매수 KO 1 70.5", "매도 KO 1 70.1", "매수 KO 1 63.5", "0779"]
    for argv, line in zip(commands[:4], typed, strict=True):
        desk.fills = line != "매수 KO 1 63.5"
        argv = ["0000000779" if part == "0" * 10 else part for part in argv]
        assert desk.go(*argv, typed=line)[0] == 0, argv
    assert [name for name, _ in desk.sent] == ["order"] * 3 + ["cancel"]
    code, _, _ = desk.run("judge", str(desk.place / "out"), keys={})
    assert code == 0


def _numbered() -> set[str]:
    return {f"{n}." for n in range(1, 6)}


def test_the_spec_says_the_values_of_the_tool() -> None:
    said = SPEC.read_text("utf-8")
    assert f"현재가에서 {tool.WIDTH * 100:g}퍼센트 넘게 벗어났거나" in said
    order, cancel = (
        [*itertools.accumulate(tool.WAITS[name])] for name in ("order", "cancel")
    )
    assert "주문은 직후와 1분과 3분 뒤에" in said and order == [0, 60, 180]
    assert "취소는 직후와 1초와 10초와 1분 뒤에" in said and cancel == [0, 1, 10, 60]
    assert "표지는 결과의 자리와 무관하게 홈의 한 곳에 둔다" in said
    assert "물음의 앞에 친 글은 버린다" in said


def test_another_place_sees_the_same_mark(desk: Desk, tmp_path: Path) -> None:
    """답을 잃은 뒤 ``--out`` 을 바꿔도 다시 나가지 않고, 취소는 그 주문을 찾는다."""
    desk.answer = LOST["no answer"]
    assert desk.go(*BUY, typed=LINE)[0] == 0
    desk.answer, desk.fills, desk.place = None, False, tmp_path / "other"
    code, said = desk.go(*BUY, typed=LINE)
    assert (code, len(desk.sent), desk.asked) == (2, 1, "") and "이미 보낸" in said
    argv = ("order", "buy", "KO", "250.6", FLAG)
    assert desk.go(*argv, typed="매수 KO 1 250.6")[0] == 0
    desk.place = tmp_path / "third"
    assert desk.go("cancel", NUMBER, FLAG, typed="0777")[0] == 0
    assert [name for name, _ in desk.sent] == ["order", "order", "cancel"]


def test_the_marks_are_not_kept_inside_a_repository(desk: Desk) -> None:
    (desk.place / "home/.git").mkdir(parents=True)
    assert desk.go(*BUY, typed=LINE)[0] == 2
    assert desk.sent == []


# ── 미리 친 글과 나간 뒤의 멈춤 ─────────────────────────────────────────────


def test_a_line_typed_before_the_question_is_dropped(desk: Desk) -> None:
    """실제 pty다. 명령과 되적을 글을 한 번에 붙여 넣은 꼴이다."""
    real: Any = desk.drop
    master, slave = os.openpty()

    def dropped() -> None:
        real()
        os.write(master, b"\n")

    desk.patch.setattr(tool, "drop_typed", dropped, raising=False)
    try:
        with os.fdopen(slave, "r", encoding="utf-8") as desk.hand:
            os.write(master, f"{LINE}\n".encode())
            code, said = desk.go(*BUY)
    finally:
        os.close(master)
    assert (code, desk.sent) == (2, []) and "보내지 않았습니다" in said


def test_an_input_that_cannot_be_emptied_sends_nothing(desk: Desk) -> None:
    """가짜 터미널에는 비울 것이 없어 진짜 함수가 실패한다."""
    desk.patch.setattr(tool, "drop_typed", desk.drop, raising=False)
    code, said = desk.go(*BUY, typed=LINE)
    assert (code, desk.sent) == (2, []) and "보내지 않았습니다" in said


GONE = "요청은 이미 나갔습니다. 다시 보내지 말고 앱에서 주문이 있는지 확인하세요."


@in_one_test("when", ["question", "answer", "reads", "masking"])
def test_a_stop_after_the_request_says_it_has_left(
    when: str, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        desk = Desk(run, tmp_path, patch)

        def stop(*_: Any) -> Any:
            raise KeyboardInterrupt

        async def stopped(seconds: float) -> None:
            raise KeyboardInterrupt

        if when == "question":
            patch.setattr("builtins.input", stop)
        elif when == "answer":
            patch.setattr(desk, "_order", lambda b: (desk.sent.append(b), stop()))
        elif when == "reads":
            patch.setattr(probe, "_sleep", stopped)
        else:
            real = tool.Reader._handle_response

            async def leaked(self: Any, response: Any) -> Any:
                if self.went:
                    raise probe.ProbeError("가림의 마지막 관문")
                return await real(self, response)

            patch.setattr(tool.Reader, "_handle_response", leaked)
        code, said = desk.go(*BUY, typed=LINE)
        left = when != "question"
        assert (len(desk.sent), GONE in said) == (left, left), said
        assert left or code == 130


def test_an_order_that_ended_is_not_cancelled(desk: Desk) -> None:
    assert desk.go(*BUY, typed=LINE)[0] == 0
    code, said = desk.go("cancel", NUMBER, FLAG, typed="0777")
    assert (code, len(desk.sent), desk.asked) == (2, 1, "")
    assert "이미 끝난 주문이라 보내지 않았습니다" in said


def test_a_buy_stops_when_the_holdings_cannot_be_read(desk: Desk) -> None:
    async def failed(_: Any) -> Any:
        raise TimeoutError

    desk.patch.setattr(tool.Reader, "get_positions", failed)
    code, said = desk.go(*BUY, typed=LINE)
    assert (code, desk.sent, desk.asked) == (1, [], "") and "보유를 읽지" in said


# ── 독립 감사가 살아남은 변형을 죽인다 ──────────────────────────────────────


def test_the_typed_line_is_dropped_right_before_the_input(desk: Desk) -> None:
    """화면의 글을 다 낸 뒤, 입력의 바로 앞에서 비운다."""
    events: list[str] = []
    real = print

    def told(*args: Any, **options: Any) -> None:
        events.append("say")
        real(*args, **options)

    def asked(_: str) -> str:
        events.append("input")
        return LINE

    desk.patch.setattr("builtins.print", told)
    desk.patch.setattr("builtins.input", asked)
    desk.patch.setattr(tool, "drop_typed", lambda: events.append("drop"))
    assert desk.go(*BUY)[0] == 0
    at = events.index("input")
    assert events[at - 2 : at] == ["say", "drop"] and events.count("drop") == 1


def test_a_screen_that_is_no_terminal_is_refused(desk: Desk) -> None:
    """화면을 파일로 돌리면 사람이 물음을 보지 못한다."""
    desk.hand = Hand(LINE + "\n")
    code, said = desk.go(*BUY, terminal=False)
    assert (code, desk.sent, desk.kept()) == (2, [], "") and "터미널에서" in said


def test_the_day_of_the_mark_is_the_day_of_new_york(desk: Desk) -> None:
    """UTC로 다음 날인 뉴욕의 저녁에도 같은 날의 표지다."""
    desk.run("steps", at=datetime(2031, 1, 16, 0, 30, tzinfo=UTC))
    assert desk.go(*BUY, typed=LINE)[0] == 0
    assert (desk.place / "home/sent" / f"{DAY}-buy-KO-250.5").read_text() == NUMBER


def test_an_order_of_another_day_is_not_cancelled(desk: Desk) -> None:
    """번호는 날마다 다시 쓰일 수 있다. 어제의 표지는 오늘의 주문이 아니다."""
    marks = desk.place / "home/sent"
    marks.mkdir(parents=True)
    (marks / "20310114-buy-KO-250.5").write_text(NUMBER)
    desk.rows = [fill_row(NUMBER, 1, 0, pdno="KO", ord_dt=DAY)]
    code, said = desk.go("cancel", NUMBER, FLAG, typed=NUMBER[-4:])
    assert (code, desk.sent, desk.asked) == (2, [], "") and "오늘 낸 주문이" in said


def test_the_gate_holds_the_number_and_the_exchange(desk: Desk) -> None:
    """확인 뒤에 다른 번호나 다른 거래소가 실리면 나가지 않는다."""
    adapter = tool.product_code.KISOverseasAdapter
    desk.fills = False
    for price in ("250.5", "249.5"):
        argv = ("order", "buy", "KO", price, FLAG)
        assert desk.go(*argv, typed=f"매수 KO 1 {price}")[0] == 0
    desk.sent.clear()

    async def other(self: Any, number: str, **options: Any) -> bool:
        return await adapter.cancel_order(self, "0000000778", **options)

    async def moved(self: Any, symbol: str, side: str, *rest: Any) -> str:
        place = self._ready[symbol, side]
        self._ready[symbol, side] = type(place)("NASD", place.broker_symbol)
        return await adapter.place_order(self, symbol, side, *rest)

    desk.patch.setattr(tool.Reader, "cancel_order", other)
    desk.patch.setattr(tool.Reader, "place_order", moved)
    assert desk.go("cancel", NUMBER, FLAG, typed=NUMBER[-4:])[0] == 1
    assert desk.go(*BUY[:3], "249", FLAG, typed="매수 KO 1 249")[0] == 1
    assert desk.sent == []


@in_one_test("name", ["get_order_history", "get_pending_orders", "get_account_balance"])
def test_each_list_that_cannot_be_read_stops_before_the_question(
    name: str, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failed(*_: Any) -> Any:
        raise TimeoutError

    with monkeypatch.context() as patch:
        desk = Desk(run, tmp_path, patch)
        patch.setattr(tool.Reader, name, failed)
        code, said = desk.go(*BUY, typed=LINE)
        assert (code, desk.sent, desk.asked) == (1, [], ""), said


def test_only_the_owner_reads_the_mark(desk: Desk) -> None:
    assert desk.go(*BUY, typed=LINE)[0] == 0
    folder = desk.place / "home/sent"
    modes = [p.stat().st_mode & 0o777 for p in (folder, *folder.iterdir())]
    assert modes == [0o700, 0o600]


def test_what_was_shown_is_read_again_after_the_answer(desk: Desk) -> None:
    """물음의 사이에 현재가가 멀어졌거나 주문이 끝났으면 보내지 않는다.

    이 읽기가, 물음의 사이에 서버가 닫은 연결로 주문이 나가다 사라지는 것도 막는다.
    """
    prices = iter([250.0, 400.0])

    async def moved(*_: Any) -> float:
        return next(prices)

    with desk.patch.context() as patch:
        patch.setattr(tool.Reader, "get_current_price", moved)
        code, said = desk.go(*BUY, typed=LINE)
    assert (code, desk.sent) == (1, []) and "보내지 않았습니다" in said
    desk.fills = False
    assert desk.go(*BUY, typed=LINE)[0] == 0
    desk.sent.clear()

    def filled(_: str) -> str:
        desk.rows[:] = [fill_row(NUMBER, 1, 1, pdno="KO", ord_dt=DAY)]
        return NUMBER[-4:]

    desk.patch.setattr("builtins.input", filled)
    code, said = desk.go("cancel", NUMBER, FLAG)
    assert (code, desk.sent) == (1, []) and "보내지 않았습니다" in said


def _answered(desk: Desk, later: float | Exception) -> tuple[int, str]:
    """되적는 순간부터 현재가의 답이 ``later`` 인 주문. 앞의 읽기도 현재가를 묻는다."""
    real, typed = tool.Reader.get_current_price, []

    async def price(self: Any, symbol: str) -> Any:
        if not typed:
            return await real(self, symbol)
        if isinstance(later, Exception):
            raise later
        return later

    def answer(_: str) -> str:
        typed.append(LINE)
        return LINE

    with desk.patch.context() as patch:
        patch.setattr(tool.Reader, "get_current_price", price)
        patch.setattr("builtins.input", answer)
        code, said = desk.go(*BUY)
    assert typed == [LINE] and "실제 주문을 보냅니다" in said
    return code, said


@in_one_test(("later", "leaves"), [(400.0, 0), (100.0, 0), (0.0, 0), (251.0, 1)])
def test_a_price_that_moved_while_it_was_typed_stops_the_order(
    later: float, leaves: int, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        desk = Desk(run, tmp_path, patch)
        code, said = _answered(desk, later)
        assert (code, len(desk.sent)) == (1 - leaves, leaves), said
        assert (GONE in said, "멀거나 읽지 못해 보내지" in said) == (False, not leaves)


def test_a_second_read_that_fails_leaves_no_mark(desk: Desk) -> None:
    """다시 읽지 못하면 나가지 않고 표지도 없다. 그래서 같은 요청을 다시 할 수 있다."""
    code, said = _answered(desk, TimeoutError())
    marks = desk.place / "home/sent"
    assert (code, desk.sent, [*marks.iterdir()]) == (1, [], [])
    assert "보내지 않았습니다" in said and GONE not in said
    desk.fills = False
    assert desk.go(*BUY, typed=LINE)[0] == 0
    desk.sent.clear()
    for name in ("get_pending_orders", "get_order_history"):
        calls: list[int] = []
        plain = getattr(tool.Reader, name)
        reads = {"get_pending_orders": 1, "get_order_history": 2}[name]

        async def later(
            self: Any,
            *rest: Any,
            plain: Any = plain,
            calls: list[int] = calls,
            reads: int = reads,
        ) -> Any:
            calls.append(1)
            if len(calls) > reads:
                raise TimeoutError
            return await plain(self, *rest)

        with desk.patch.context() as patch:
            patch.setattr(tool.Reader, name, later)
            code, said = desk.go("cancel", NUMBER, FLAG, typed=NUMBER[-4:])
        assert (code, desk.sent) == (1, []) and GONE not in said, name
        assert not [*marks.glob("*-cancel-*")]
    assert desk.go("cancel", NUMBER, FLAG, typed=NUMBER[-4:])[0] == 0
    assert [name for name, _ in desk.sent] == ["cancel"]


def test_the_screen_says_what_is_known_after_the_request(desk: Desk) -> None:
    """취소는 받아졌을 뿐이고, 거부는 코드를 보이고, 뒤의 읽기가 다 실패하면 말한다."""
    desk.fills = False
    assert desk.go(*BUY, typed=LINE)[0] == 0
    _, said = desk.go("cancel", NUMBER, FLAG, typed=NUMBER[-4:])
    assert "취소 요청이 받아졌습니다" in said
    assert "취소됐는지는 아직 모릅니다. 앱에서 확인하세요" in said
    desk.answer = LOST["refused"]
    _, said = desk.go(*SELL, typed="매도 KO 1 249")
    assert "APIError APBK0400" in said

    async def failed(*_: Any) -> Any:
        raise TimeoutError

    def then(_: str) -> str:
        return "매수 KO 1 248"

    real = tool.Reader.place_order

    async def placed(self: Any, *rest: Any) -> Any:
        for name in ("get_order_history", "get_pending_orders", "get_account_balance"):
            desk.patch.setattr(tool.Reader, name, failed)
        return await real(self, *rest)

    desk.answer = None
    desk.patch.setattr(tool.Reader, "place_order", placed)
    desk.patch.setattr("builtins.input", then)
    _, said = desk.go("order", "buy", "KO", "248", FLAG)
    assert "뒤의 읽기가 실패했습니다. 앱에서 확인하세요" in said


def test_the_number_is_shown_even_when_the_mark_cannot_be_written(desk: Desk) -> None:
    real = Path.write_text

    def full(self: Path, *rest: Any, **options: Any) -> int:
        if self.parent.name == "sent":
            raise OSError("가득 찼다")
        return real(self, *rest, **options)

    desk.patch.setattr(Path, "write_text", full)
    _, said = desk.go(*BUY, typed=LINE)
    assert len(desk.sent) == 1 and f"주문번호: {NUMBER}" in said and GONE in said


def test_a_request_that_could_not_be_recorded_does_not_leave(desk: Desk) -> None:
    """가린 요청을 쓰지 못하면 나가지 않는다. 나갔다고 하지 않고 표지도 지운다."""
    real = probe.Store.append

    def full(self: Any, name: str, value: Any) -> None:
        if value.get("request", {}).get("name") == "order":
            raise OSError("가득 찼다")
        real(self, name, value)

    desk.patch.setattr(probe.Store, "append", full)
    code, said = desk.go(*BUY, typed=LINE)
    assert (code, desk.sent) == (1, []) and GONE not in said
    assert [*(desk.place / "home/sent").iterdir()] == []


def test_the_cancel_keeps_the_symbol_that_was_shown(desk: Desk) -> None:
    """다시 읽기가 같은 번호의 다른 종목을 주면 보내지 않는다."""
    desk.fills = False
    assert desk.go(*BUY, typed=LINE)[0] == 0
    desk.sent.clear()

    def other(_: str) -> str:
        row = fill_row(NUMBER, 1, 0, pdno="AAPL", ord_dt=DAY, ovrs_excg_cd="NASD")
        desk.rows[:] = [row]
        return NUMBER[-4:]

    desk.patch.setattr("builtins.input", other)
    code, said = desk.go("cancel", NUMBER, FLAG)
    assert (code, desk.sent) == (1, []) and "보내지 않았습니다" in said


def test_what_did_not_leave_says_so_in_words(desk: Desk) -> None:
    """나가지 않았으면 모르는 결과의 코드를 붙이지 않고, 끝난 주문은 그렇게 말한다."""
    real = probe.Store.append

    def full(self: Any, name: str, value: Any) -> None:
        if value.get("request", {}).get("name") == "order":
            raise OSError("가득 찼다")
        real(self, name, value)

    with desk.patch.context() as patch:
        patch.setattr(probe.Store, "append", full)
        code, said = desk.go(*BUY, typed=LINE)
    assert (code, desk.sent) == (1, []) and "보내지 않았습니다" in said
    assert "unknown" not in said
    desk.fills = False
    assert desk.go(*BUY, typed=LINE)[0] == 0

    def filled(_: str) -> str:
        desk.rows[:] = [fill_row(NUMBER, 1, 1, pdno="KO", ord_dt=DAY)]
        return NUMBER[-4:]

    desk.patch.setattr("builtins.input", filled)
    code, said = desk.go("cancel", NUMBER, FLAG)
    assert code == 1 and "이미 끝난 주문이라 보내지 않았습니다" in said
