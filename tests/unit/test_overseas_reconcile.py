"""모의투자의 메우기는 국내의 것이고, 해외의 대사는 공통의 구조를 그대로 쓴다 (#3968).

스펙 broker-adapter/04, 09의 한계, 17의 1, 18의 11.6절, trade/03-07의 짝이다. 틀과
고치기 전의 표는 ``_overseas_reconcile`` 에 있다.
"""

from __future__ import annotations

import json
from decimal import Decimal
from itertools import product
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from ante.broker import fill_scheduler
from ante.broker.base import BrokerAdapter, history_proved
from ante.broker.registry import BROKER_REGISTRY
from ante.trade.order_tracker import FillDoubt
from ante.trade.reconciler import _shares
from tests.unit._overseas_reconcile import (
    APART,
    BEFORE,
    BOT,
    CELLS,
    COST,
    OTHER_BOT,
    RENAMED,
    STORIES,
    Shop,
    shop,
    table,
    told,
)
from tests.unit._unfinished_rig import NOTICE
from tests.unit._unseen_orders import (
    DAY,
    FAILED,
    FILED,
    HOME_PAPER,
    NEXT,
    PAPER,
    US,
    WHOLE,
    number,
)
from tests.unit.kis_overseas_adapter_kit import CONFIG
from tests.unit.kis_overseas_orders import ACCT, TODAY

# ── 메우기의 답 (R1) ───────────────────────────────────────────────────────

FILLS_IN = {
    ("kis-domestic", True): True,
    ("kis-domestic", False): False,
    ("kis-overseas", True): False,
    ("kis-overseas", False): False,
    ("mock", True): False,
    ("mock", False): False,
    ("test", True): False,
    ("test", False): False,
}
"등록된 타입과 모의투자 여부마다의 답. 새 타입은 여기에 답을 적는다."


def _made(name: str, **config: Any) -> BrokerAdapter:
    return BROKER_REGISTRY[name]({**CONFIG, **config})


def test_only_the_domestic_paper_account_fills_in_from_the_holdings() -> None:
    assert FILLS_IN.keys() == set(product(BROKER_REGISTRY, (True, False)))
    for (name, paper), answer in FILLS_IN.items():
        made = _made(name, is_paper=paper)
        assert made.backfills_from_holdings() is answer, (name, paper)
        before = bool(getattr(made, "is_paper", False)) and (
            history_proved(made, frozenset()) is None
        )
        assert answer is before, (name, paper)
    for name in BROKER_REGISTRY:
        unsaid = _made(name).backfills_from_holdings()
        assert unsaid is FILLS_IN[name, True], name


def test_the_answer_is_no_unless_an_adapter_says_so() -> None:
    """고쳐 적은 클래스는 국내 어댑터 하나이고 공통의 부모에는 없다. 폴은 모의투자인지
    보지 않는다."""
    said = {
        cls.__name__
        for kind in BROKER_REGISTRY.values()
        for cls in kind.__mro__
        if "backfills_from_holdings" in vars(cls)
    }
    assert said == {"BrokerAdapter", "KISDomesticAdapter"}
    assert "is_paper" not in Path(fill_scheduler.__file__).read_text(encoding="utf-8")


async def _late(desk: Shop) -> tuple[str, int]:
    """체결이 보유에만 보이는 매수의 폴 둘. 보유를 물은 횟수를 함께 준다."""
    asked = 0
    real = desk.broker.get_positions

    async def counted() -> Any:
        nonlocal asked
        asked += 1
        return await real()

    desk.broker.get_positions = counted
    order = await desk.send(0, "AAPL", "buy")
    desk.trade("AAPL", 10.0)
    await desk.go()
    await desk.go()
    return order, asked


async def test_a_late_fill_of_the_overseas_paper_account_waits_for_the_history(
    tmp_path: Path,
) -> None:
    """보유를 묻지 않고 메우지 않는다. 내역이 오면 한 번 반영한다."""
    async with shop(tmp_path / "us.db", PAPER) as desk:
        order, asked = await _late(desk)
        assert (asked, await desk.traded()) == (0, {})
        assert await desk.reconcile() == []
        desk.trade("AAPL", -10.0)
        desk.fill(0, "AAPL", 10.0)
        await desk.go()
        assert await desk.traded() == {order: 10.0}
        assert await desk.book("AAPL") == desk.held["AAPL"] == (10.0, COST)
    async with shop(tmp_path / "home.db", HOME_PAPER) as desk:
        order, asked = await _late(desk)
        assert (asked, await desk.traded()) == (1, {order: 10.0})


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("korean", [False, True])
async def test_the_window_of_a_mixed_trade_lasts_until_the_next_day_of_a_korean_cut(
    tmp_path: Path, korean: bool, mixed: bool
) -> None:
    """스펙 18의 5.4절과 trade/03-07의 한계의 짝이다. 질의만 한국의 날짜로 거르는
    증권사에서 그날의 폴이 하나면 체결이 다음 날에 온다. 앱의 거래가 섞이지 않으면
    고치지 않고, 섞였으면 한 번 더 들고 다음 대사가 다시 맞춘다. 둘 다 알린다."""
    said = " ".join(
        (Path(BEFORE).parents[2] / "docs/specs/broker-adapter/18-fill-recovery.md")
        .read_text("utf-8")
        .split()
    )
    assert "의 창도 다음 날의 첫 본 조회까지 늘 수 있다" in said
    async with shop(tmp_path / "us.db", US) as desk:
        await desk.own("AAPL", 20.0)
        order = await desk.send(0, "AAPL", "buy")
        if korean:
            desk.orders.rows[-1][FILED] = NEXT
        desk.fill(0, "AAPL", 10.0)
        await desk.go()
        assert await desk.book("AAPL") == (20.0 if korean else 30.0, COST)
        if mixed:
            desk.trade("AAPL", 6.0)
        fixed = [await desk.reconcile()]
        await desk.go(DAY)
        assert await desk.traded() == {order: 10.0}
        twice = korean and mixed
        true = desk.held["AAPL"][0]
        assert (await desk.book("AAPL"))[0] == true + (10.0 if twice else 0.0)
        fixed.append(await desk.reconcile())
        assert [len(one) for one in fixed] == [int(mixed), int(twice)]
        assert (await desk.book("AAPL"))[0] == true
        loud = [n for n in desk.alerts if n.level == "critical"]
        assert len(loud) == mixed + twice


# ── 국내의 글과 분할과 병합 (R3) ───────────────────────────────────────────

SPOKEN = {
    "브로커: 2주": "브로커: 2.5주",
    "브로커: 25주": "브로커: 25.4주",
}
"정수가 아닌 칸의 글의 앞과 뒤."
FRACTIONS = ("열에 하나", "소수")


def _expected(cell: str, before: dict[str, Any]) -> dict[str, Any]:
    """고치기 전의 칸에서 정수가 아닌 수량의 글만 바꾼 것."""
    if not any(word in cell for word in FRACTIONS):
        return before
    texts = []
    for level, title, message in before["told"]:
        [(old, new)] = [(a, b) for a, b in SPOKEN.items() if f"{a}\n" in message]
        texts.append([level, title, message.replace(old, new)])
    return {**before, "told": texts}


async def test_only_the_fractions_of_the_texts_differ_from_before(
    tmp_path: Path,
) -> None:
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    assert list(before) == CELLS
    found = await table(tmp_path, CELLS)
    assert found == {cell: _expected(cell, old) for cell, old in before.items()}


FORMS = (int, float, np.int64, np.float64, np.float32, Decimal)
"""보유의 수량으로 직접 주어 보는 자료형. 주문의 길에서는 규칙 엔진이 int와
float(np.float64를 품는다)만 받는다."""
BOOKED = (int, float, np.float64)
"봇 하나의 대사가 장부에 적고 다시 읽는 형."


@pytest.mark.parametrize("bots", [1, 2])
async def test_the_type_of_the_quantity_does_not_stop_the_reconcile(
    tmp_path: Path, bots: int
) -> None:
    """어느 형이든 수량을 글로 적고 봇이 하나면 보정까지 간다."""
    for form, (value, text) in product(FORMS, ((3, "3주"), (2.5, "2.5주"))):
        whole_only = form in (int, np.int64)
        if (whole_only and value == 2.5) or (form is Decimal and bots == 1):
            continue
        async with shop(tmp_path / f"{form.__name__}-{value}.db", "mock") as desk:
            await desk.own("AAPL", OWNED)
            desk.bots += [OTHER_BOT] * (bots - 1)
            desk.held["AAPL"] = form(value), COST  # type: ignore[assignment]
            fixed = await desk.reconcile()
            [[_, _, message]] = desk.texts()
            assert f"브로커: {text}\n" in message, (form, value)
            assert len(fixed) == (bots == 1), (form, value)
            if bots == 1 and form in BOOKED:
                assert await desk.book("AAPL") == (value, COST)


def test_a_large_fraction_is_written_whole() -> None:
    assert _shares(12345.678) == "12345.678"


async def test_a_split_and_a_new_name_end_as_in_the_domestic_account(
    tmp_path: Path,
) -> None:
    """옛 평단을 주면 옛 단위가 남고, 새 이름은 미귀속 보유로 알리기만 한다."""
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    for at, (kind, story) in enumerate(product((US, PAPER), STORIES)):
        room = tmp_path / f"{at}"
        room.mkdir()
        cell = f"국내 / {story}"
        assert await told(room, f"{kind} / {story}") == _expected(cell, before[cell])
    kept = before["국내 / 두 배 / 옛 평단"]["books"]
    assert kept == [[BOT, "AAPL", 50.0, COST]]
    renamed = [text[2] for text in before[f"국내 / {RENAMED}"]["told"]]
    assert sum("미귀속 보유" in text for text in renamed) == 2


# ── 공통의 구조가 해외에서도 선다 (R2) ─────────────────────────────────────

HELD, UNKNOWN, UNREAD = "보류", "모르는 주문", "마지막 이력"
UNLOOKED, UNSEEN = "기동 뒤의 이력", "보이지 않는 주문"
KINDS = {
    HELD: FillDoubt.HELD,
    UNKNOWN: FillDoubt.UNANSWERED,
    UNREAD: FillDoubt.UNREAD,
    UNLOOKED: FillDoubt.UNSEEN,
    UNSEEN: FillDoubt.HELD,
}
SYMBOLS = ("AAPL", "KO", "BRK.B")
"나스닥, 뉴욕, 점이 든 뉴욕의 종목이다."
OUTSIDE = (0.0, 3.0, -3.0, 13.0, -13.0)
"외부의 매매. 뒤의 둘은 열린 주문으로 설명되지 않는다."
CUTS = {US: "NASD", PAPER: "NYSE"}
"끝까지 오지 않는 거래소. 모의투자는 앞의 거래소의 행을 이미 받았다."
OWNED = 30.0


async def began(desk: Shop, why: str, symbol: str, side: str, filled: float) -> str:
    """체결이 있는 주문 하나에 그 까닭을 세운다."""
    if why == UNKNOWN:
        order = await desk.lost(0, symbol, side)
        desk.fill(0, symbol, filled)
        desk.orders.hidden = {number(0)}
        await desk.go()
        return order
    order = await desk.send(0, symbol, side)
    if why == UNREAD:
        await desk.go()
    desk.fill(0, symbol, filled)
    if why == UNLOOKED:
        await desk.reboot()
    if why in (UNREAD, UNLOOKED):
        desk.orders.mode = FAILED
    elif why == UNSEEN:
        desk.orders.hidden = {number(0)}
    else:
        desk.orders.rows[0]["ft_ord_qty"] = "12"
    for _ in range(3 if why == UNSEEN else 1):
        await desk.go()
    return order


async def ended(desk: Shop, why: str, symbol: str, side: str) -> None:
    """까닭을 끝낸다. 이력이 온전하고 우리 행이 보인다."""
    if why == UNKNOWN:
        await desk.limit(number(0), TODAY, symbol=symbol, side=side)
    desk.orders.mode, desk.orders.hidden = WHOLE, set()
    desk.orders.rows[0]["ft_ord_qty"] = "10"
    desk.cut = ""
    await desk.go()


async def matched(desk: Shop, symbol: str) -> None:
    """남은 주문이 끝난 다음 날의 대사 뒤에 장부가 증권사와 같고 더 고칠 것이 없다."""
    for _ in range(2):
        await desk.go(DAY)
    await desk.reconcile()
    assert (await desk.book(symbol))[0] == desk.held[symbol][0]
    assert desk.tracker.rests(ACCT) == []
    assert await desk.reconcile() == []


async def rested(path: Path, kind: str, cell: tuple[Any, ...]) -> None:
    """까닭이 선 대사가 그 종목을 고치지 않고, 풀린 뒤 체결이 한 번만 든다."""
    why, symbol, side, filled, outside, cut = cell
    async with shop(path, kind) as desk:
        await desk.own(symbol, OWNED)
        await desk.own(APART, 5.0)
        assert await desk.refused(symbol) == ""
        order = await began(desk, why, symbol, side, filled)
        assert await desk.tracker.fill_doubt(ACCT, symbol) is KINDS[why]
        desk.trade(symbol, outside)
        desk.trade(APART, 2.0)
        desk.cut = CUTS[kind] if cut else ""
        for again in (False, True):
            fixed = [c["symbol"] for c in await desk.reconcile()]
            assert fixed == ([] if cut or again else [APART])
            assert await desk.book(symbol) == (OWNED, COST)
            assert await desk.refused(symbol) == ""
        assert await desk.traded() == {}
        await ended(desk, why, symbol, side)
        assert await desk.tracker.fill_doubt(ACCT, symbol) is None
        assert await desk.refused(symbol) == ""
        assert await desk.traded() == {order: filled}
        moved = filled if side == "buy" else -filled
        assert (await desk.book(symbol))[0] == OWNED + moved
        await matched(desk, symbol)
        assert await desk.traded() == {order: filled}


@pytest.mark.parametrize("kind", [US, PAPER])
@pytest.mark.parametrize("why", KINDS)
async def test_the_reconcile_rests_and_the_fill_is_booked_once(
    tmp_path: Path, why: str, kind: str
) -> None:
    cells = [*product((why,), SYMBOLS, ("buy", "sell"), (4.0, 10.0), OUTSIDE, (0, 1))]
    for at, cell in enumerate(cells):
        try:
            await rested(tmp_path / f"{at}.db", kind, cell)
        except AssertionError as error:
            raise AssertionError(f"{kind}: {cell}") from error


LATE, LATER, BOOTED = "행이 늦은 폴 하나", "행이 늦은 폴 둘", "다시 띄운 직후"


async def unheld(path: Path, kind: str, cell: tuple[Any, ...]) -> dict[str, Any]:
    """아직 까닭이 서지 않은 때의 대사와, 행이 보인 뒤의 끝."""
    when, side, filled, outside = cell
    symbol = "KO"
    async with shop(path, kind) as desk:
        await desk.own(symbol, OWNED)
        await desk.own(APART, 5.0)
        await desk.send(0, symbol, side)
        await desk.go()
        desk.fill(0, symbol, filled)
        if when == BOOTED:
            await desk.reboot()
        desk.orders.hidden = {number(0)}
        for _ in range({LATE: 1, LATER: 2, BOOTED: 0}[when]):
            await desk.go()
        assert await desk.tracker.fill_doubt(ACCT, symbol) is None
        desk.trade(symbol, outside)
        desk.trade(APART, 2.0)
        found: dict[str, Any] = {"fixed": {c["symbol"] for c in await desk.reconcile()}}
        found["then"] = await desk.book(symbol)
        await ended(desk, HELD, symbol, side)
        found["traded"] = await desk.traded()
        found["after"] = (await desk.book(symbol))[0]
        for _ in range(2):
            await desk.go(DAY)
        await desk.reconcile()
        assert await desk.traded() == found["traded"]
        found["end"] = (await desk.book(symbol))[0], desk.held[symbol][0]
        return found


async def test_before_a_reason_stands_the_reconcile_is_as_in_the_domestic_account(
    tmp_path: Path,
) -> None:
    """열린 주문이 설명하는 차이는 고치지 않고 체결이 한 번만 든다. 설명하지 못하는 섞인
    차이는 고치고, 스펙 trade/03-07의 혼재의 한계대로 끝난다. 해외와 국내가 같다."""
    cells = product((LATE, LATER, BOOTED), ("buy", "sell"), (4.0, 10.0), OUTSIDE)
    explained, mixed, left = 0, 0, []
    for at, cell in enumerate(cells):
        _, side, filled, outside = cell
        seen = {
            kind: await unheld(tmp_path / f"{at}-{n}.db", kind, cell)
            for n, kind in enumerate((US, PAPER, "국내"))
        }
        assert seen[US] == seen[PAPER] == seen["국내"], cell
        assert list(seen[US]["traded"].values()) == [filled], cell
        ours = filled if side == "buy" else -filled
        moved = ours + outside
        if 0 <= (moved if side == "buy" else -moved) <= 10:
            explained += 1
            assert (seen[US]["fixed"], seen[US]["then"]) == ({APART}, (OWNED, COST))
            assert len(set(seen[US]["end"])) == 1, cell
            continue
        mixed += 1
        assert seen[US]["fixed"] == {"KO", APART}, cell
        assert seen[US]["then"] == (OWNED + moved, COST), cell
        assert seen[US]["after"] == max(OWNED + moved + ours, 0.0), cell
        book, held = seen[US]["end"]
        assert held == OWNED + moved, cell
        if book != held:
            left.append((*cell, book))
    assert (explained, mixed) == (30, 30)
    whens = (LATE, LATER, BOOTED)
    assert left == [(when, "sell", 10.0, -13.0, 0.0) for when in whens]


@pytest.mark.parametrize("kind", [US, PAPER])
async def test_an_unfinished_holdings_list_rests_the_account_and_is_told(
    tmp_path: Path, kind: str
) -> None:
    """받은 종목도 견주지 않는다. 이어지면 목록의 알림이 나고, 온전하면 고친다."""
    async with shop(tmp_path / "cut.db", kind) as desk:
        for symbol in ("AAPL", "KO", APART):
            await desk.own(symbol, 5.0)
            desk.trade(symbol, 2.0)
        desk.cut = CUTS[kind]
        titles = []
        for _ in range(3):
            assert await desk.reconcile() == []
            titles.append([title for _, title, _ in desk.texts()])
        assert titles == [[], [], [NOTICE]]
        assert [await desk.book(s) for s in ("AAPL", "KO", APART)] == [(5.0, COST)] * 3
        desk.cut = ""
        fixed = {c["symbol"] for c in await desk.reconcile()}
        assert fixed == {"AAPL", "KO", APART}


SPLITS = {"그대로": 1.0, "분할": 2.0, "병합": 0.1}
WHENS = ("쉬기 앞", "쉰 뒤", "다시 쉰 뒤")


async def split_while_resting(
    path: Path, kind: str, cell: tuple[Any, ...]
) -> dict[str, Any]:
    """대사가 미룬 동안 주식의 분할이나 병합이 낀다. 쉬는 동안 전략이 보는 수량과
    증권사의 수량, 까닭이 끝난 대사의 뒤의 장부를 준다."""
    how, when, side, filled, outside = cell
    async with shop(path, kind) as desk:
        await desk.own("AAPL", 100.0)
        order = await began(desk, HELD, "AAPL", side, filled)
        desk.trade("AAPL", outside)

        def split() -> None:
            quantity, cost = desk.held["AAPL"]
            times = SPLITS[how]
            desk.held["AAPL"] = round(quantity * times, 6), round(cost / times, 6)

        for at in WHENS:
            if when == at:
                split()
            if at != WHENS[-1]:
                assert await desk.reconcile() == []
        await ended(desk, HELD, "AAPL", side)
        seen = desk.view("AAPL"), desk.held["AAPL"][0]
        for _ in range(2):
            await desk.go(DAY)
        await desk.reconcile()
        assert await desk.reconcile() == []
        rests = desk.tracker.rests(ACCT)
        assert (rests, await desk.traded()) == ([], {order: filled})
        return {"seen": seen, "end": await desk.book("AAPL"), "held": desk.held["AAPL"]}


async def test_a_split_while_the_reconcile_rests_is_corrected_when_the_reason_ends(
    tmp_path: Path,
) -> None:
    """쉬는 동안의 어긋남은 스펙이 적은 대가다. 까닭이 끝난 대사가 수량과 평단을
    증권사의 것으로 맞추고, 해외와 국내가 같다."""
    cells = product(SPLITS, WHENS, ("buy", "sell"), (4.0, 10.0), (0.0, -20.0))
    for at, cell in enumerate(cells):
        us, home = [
            await split_while_resting(tmp_path / f"{at}-{n}.db", kind, cell)
            for n, kind in enumerate((US, "국내"))
        ]
        assert us == home, cell
        assert us["end"] == pytest.approx(us["held"]), cell
