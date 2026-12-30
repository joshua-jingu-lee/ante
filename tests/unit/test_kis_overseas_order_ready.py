"""해외의 새 주문의 거래소를 보내기 전에 정한다 (#3963).

증권사와 마스터 파일의 서버만 가짜다. 준비가 둔 답을 보고, 보낸 요청은
``test_kis_overseas_placing.py`` 가 본다.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from itertools import product
from typing import Any

import pytest

from ante.broker import kis_overseas
from ante.broker.exceptions import BrokerError, IncompleteListError
from ante.broker.kis import KISDomesticAdapter
from ante.broker.mock import MockBrokerAdapter
from ante.broker.test import TestBrokerAdapter as VirtualAdapter
from tests.unit._async_test_utils import until
from tests.unit._stop_windows import Held
from tests.unit.kis_overseas_adapter_kit import CONFIG
from tests.unit.kis_overseas_replies import empty_row, holding_row
from tests.unit.kis_overseas_wallet import Wallet
from tests.unit.kis_overseas_wire import Reply

NASD, NYSE = "NASD", "NYSE"
OLD = 25 * 60 * 60.0


def test_the_deadlines() -> None:
    assert (kis_overseas.PREPARE_SECONDS, kis_overseas.HELD_SECONDS) == (10.0, 5.0)


def _deadlines(patch: pytest.MonkeyPatch, whole: float, held: float) -> None:
    patch.setattr(kis_overseas, "PREPARE_SECONDS", whole)
    patch.setattr(kis_overseas, "HELD_SECONDS", held)


@pytest.fixture
def made() -> Iterator[list[Any]]:
    """만든 어댑터. 끝에 붙들린 조회를 끊는다."""
    adapters: list[Any] = []
    yield adapters


@pytest.fixture(autouse=True)
async def ended(made: list[Any]) -> AsyncIterator[None]:
    yield
    for adapter in made:
        for task in (adapter._asking and adapter._asking[1], adapter._listing._loading):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=5.0)


def held_row(symbol: str, exchange: str = NASD) -> dict[str, Any]:
    return holding_row(symbol, ovrs_excg_cd=exchange)


def _wallet(made: list[Any], rows: Any = (), **given: Any) -> Any:
    wallet = Wallet(rows, **given)
    made.append(wallet.adapter)
    return wallet


async def _prepared(adapter: Any, symbol: str, side: str) -> tuple[Any, ...]:
    """기다렸는지와 둔 답, 정하지 못했으면 빈 답."""
    adapter._ready.clear()
    try:
        waited = await adapter.prepare_order(symbol, side)
    except BrokerError:
        assert adapter._ready == {}
        return ()
    [(key, place)] = adapter._ready.items()
    assert key == (symbol, side)
    return waited, *place


# ── 목록의 상태와 보유의 답의 곱 ──

LISTS = {
    "known": "AAPL",
    "stale": "AAPL",
    "late": "AAPL",
    "missing": "AAPL",
    "unknown": "NEW",
    "overlap": "TWO.A",
}
"목록의 상태와 그때 묻는 종목."


def _cut(rows: list[Any]) -> Callable[[str, str], Any]:
    return lambda exchange, _: ({"output1": rows}, "F")


def _answers(original: str) -> dict[str, tuple[list[Any], str]]:
    """보유의 답: 행과 끝나는 법."""
    mine = held_row(original)
    return {
        "there": ([mine], ""),
        "none": ([], ""),
        "cut-there": ([mine], "cut"),
        "cut-none": ([held_row("OTHER")], "cut"),
        "broken-other": ([{"ovrs_pdno": 7}, {**held_row("KO"), "x": []}, mine], ""),
        "two-places": ([mine, held_row(original, NYSE)], ""),
        "strange-place": ([held_row(original, "HKEX")], ""),
        "failed": ([mine], "fail"),
        "hung": ([mine], "hang"),
    }


USABLE = {"there", "cut-there", "broken-other"}
"보유의 행이 거래소 하나를 말하는 답."


def _expected(listed: str, answer: str, side: str, original: str) -> tuple[Any, ...]:
    if listed in ("known", "stale"):
        return (False, NASD, original)
    if side == "buy":
        return (True, NASD, original) if listed == "late" else ()
    if answer in USABLE or listed == "late":
        return (True, NASD, original)
    return ()


async def _set_listing(adapter: Any, listed: str) -> Held | None:
    if listed in ("known", "stale", "unknown", "overlap"):
        await adapter._listing.all()
    if listed == "stale":
        adapter._listing._loaded_at -= OLD
        adapter._listing._next_load_at -= OLD
    if listed != "late":
        return None
    held = Held()
    adapter._listing._fetch = held.before(adapter._listing._fetch)
    return held


@pytest.mark.parametrize("is_paper", [False, True], ids=["live", "paper"])
async def test_every_listing_state_with_every_holding_answer(
    made: list[Any], is_paper: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """매도가 막히는 칸은 목록도 보유도 거래소 하나를 답하지 못한 칸뿐이다."""
    count = 0
    for listed, symbol in LISTS.items():
        original = symbol.replace(".", "/")
        for answer, (rows, how) in _answers(original).items():
            for side in ("buy", "sell"):
                cell = f"{listed}/{answer}/{side}"
                given = {"is_paper": is_paper, "listed": listed != "missing"}
                wallet = _wallet(made, rows, **given)
                adapter = wallet.adapter
                _deadlines(monkeypatch, *((0.04, 0.02) if how == "hang" else (10, 5)))
                if how == "cut":
                    wallet.pages = _cut(rows)
                elif how:
                    bad = Reply(hang="get") if how == "hang" else Reply(status=500)
                    wallet.failures = {1: bad}
                late = await _set_listing(adapter, listed)
                asking = asyncio.ensure_future(_prepared(adapter, symbol, side))
                if late is not None:
                    await until(late.reached.is_set, "받기의 시작")
                    late.gate.set()
                got = await asyncio.wait_for(asking, 5.0)
                assert got == _expected(listed, answer, side, original), cell
                asks = [params["OVRS_EXCG_CD"] for _, params in wallet.asked]
                if side == "buy" or listed in ("known", "stale"):
                    assert asks == [], cell
                else:
                    assert asks[0] == NASD, cell
                    if how == "cut":
                        error = adapter._asking[1].exception()
                        assert isinstance(error, IncompleteListError), cell
                assert adapter._unfinished_lists._failures == {}, cell
                count += 1
    assert count == 6 * 9 * 2


# ── 두 거래소의 행의 곱 ──

ROWS = (None, "10", "0", "0.00000000")
"그 거래소의 그 종목의 행의 수량. 없으면 행이 없다."
ENDS = ("whole", "nyse-hangs", "nasd-fails", "nyse-fails", "nasd-cut")
STATES = {**LISTS, "known": "TSLA", "late": "TSLA", "missing": "TSLA"}
STATES = {**STATES, "late-overlap": "TWO.A"}
del STATES["stale"]


def _held_answer(
    listed: str, held: dict[str, str | None], end: str, is_paper: bool
) -> str | None:
    """받은 행 가운데 보유가 하나로 말하는 거래소, 아니면 목록의 것."""
    if listed == "known":
        return NASD
    seen = {code for code, quantity in held.items() if quantity == "10"}
    if end == "nasd-fails":
        seen = set()
    elif is_paper and end != "whole":
        seen -= {NYSE}
    if len(seen) == 1:
        return seen.pop()
    return NASD if listed == "late" else None


async def _sold(
    made: list[Any], listed: str, held: dict[str, str | None], end: str, is_paper: bool
) -> str | None:
    """칸 하나의 매도의 거래소. 정하지 못했으면 없다."""
    symbol = STATES[listed]
    original = symbol.replace(".", "/")
    rows = [
        holding_row(original, ovrs_excg_cd=code, ovrs_cblc_qty=quantity)
        for code, quantity in held.items()
        if quantity is not None
    ]
    rows += [empty_row(), holding_row("KO", ovrs_excg_cd=NYSE, ovrs_cblc_qty="0")]
    wallet = _wallet(made, rows, is_paper=is_paper, listed=listed != "missing")
    adapter = wallet.adapter
    if listed in ("known", "unknown", "overlap"):
        await adapter._listing.all()
    real, late = adapter._balance, Held()

    async def balance(code: str, **given: Any) -> Any:
        if (end, code) == ("nyse-hangs", NYSE):
            await asyncio.Event().wait()
        if (end, code) in (("nasd-fails", NASD), ("nyse-fails", NYSE)):
            raise BrokerError("실패")
        return await real(code, **given)

    adapter._balance = balance
    if end == "nasd-cut":
        wallet.pages = lambda code, _: ({"output1": wallet.of(code)}, "F")
    if listed.startswith("late"):
        adapter._listing._fetch = late.before(adapter._listing._fetch)
    asking = asyncio.ensure_future(_prepared(adapter, symbol, "sell"))
    if listed.startswith("late"):
        await until(late.reached.is_set, "받기의 시작")
        late.gate.set()
    got = await asking
    return got[1] if got else None


async def test_only_a_real_holding_names_the_place(
    made: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """수량이 0인 행은 보유가 아니다. 매도를 막지도, 다른 거래소로 보내지도 않는다."""
    wrong: Counter[str] = Counter()
    count = 0
    for hanging in (False, True):
        _deadlines(monkeypatch, *((1.0, 0.5) if hanging else (10, 5)))
        cells = [
            (listed, {NASD: first, NYSE: second}, end, is_paper)
            for is_paper, listed, first, second, end in product(
                (False, True), STATES, ROWS, ROWS, ENDS
            )
            if (is_paper or not end.startswith("nyse"))
            and (end == "nyse-hangs") is hanging
        ]
        asked = [_sold(made, *cell) for cell in cells]
        for cell, got in zip(cells, await asyncio.gather(*asked), strict=True):
            expected = _held_answer(*cell)
            if got != expected:
                owned = "10" in cell[1].values()
                how = "막힘" if got is None else "다른 거래소"
                wrong[how if owned else "보유 없음"] += 1
        count += len(cells)
    assert count == 768
    assert wrong == {}


@pytest.mark.parametrize(
    "quantity", [None, "", "x", True, False, [], {}, "NaN", "Infinity", 10**400]
)
async def test_an_unread_quantity_still_names_the_place(
    made: list[Any], quantity: Any
) -> None:
    wallet = _wallet(made, listed=False)
    wallet.pages = lambda *_: (
        {"output1": [{**held_row("TSLA"), "ovrs_cblc_qty": quantity}]},
        "D",
    )
    assert await _prepared(wallet.adapter, "TSLA", "sell") == (True, NASD, "TSLA")
    del wallet.pages
    wallet.pages = lambda *_: (
        {"output1": [{"ovrs_pdno": "TSLA", "ovrs_excg_cd": NASD}]},
        "D",
    )
    assert await _prepared(wallet.adapter, "TSLA", "sell") == (True, NASD, "TSLA")


async def test_a_stale_listing_answers_at_once_and_is_fetched_behind(
    made: list[Any],
) -> None:
    wallet = _wallet(made)
    adapter = wallet.adapter
    await _set_listing(adapter, "stale")
    before = len(wallet.wire.calls)
    with pytest.raises(StopIteration) as done:
        adapter.prepare_order("AAPL", "buy").send(None)
    assert done.value.value is False
    assert len(wallet.wire.calls) == before
    await asyncio.wait({adapter._listing._loading}, timeout=5.0)
    assert len(wallet.wire.calls) == before + 3


async def test_the_letters_of_the_symbol_are_not_changed(made: list[Any]) -> None:
    wallet = _wallet(made, [held_row("AAPL")])
    assert await _prepared(wallet.adapter, "aapl", "sell") == ()
    assert await _prepared(wallet.adapter, "BRK.B", "buy") == (False, NYSE, "BRK/B")


async def test_a_wrong_side_and_no_connection_are_refused(made: list[Any]) -> None:
    wallet = _wallet(made)
    with pytest.raises(BrokerError, match="side"):
        await wallet.adapter.prepare_order("AAPL", "BUY")
    lost = _wallet(made, connected=False)
    with pytest.raises(BrokerError, match="연결되지"):
        await lost.adapter.prepare_order("AAPL", "buy")
    assert wallet.wire.calls == lost.wire.calls == []


# ── 겹친 물음 ──


def _hold_exchange(adapter: Any, code: str) -> Held:
    """그 거래소의 물음만 붙든다."""
    held, real = Held(), adapter._balance

    async def balance(asked: str, **given: Any) -> Any:
        ask = held.before(real) if asked == code else real
        return await ask(asked, **given)

    adapter._balance = balance
    return held


async def test_two_sells_share_one_query_that_does_not_stop_at_the_first(
    made: list[Any],
) -> None:
    """앞의 종목을 찾은 뒤에도 끝까지 묻고, 뒤의 종목이 없다는 답을 받지 않는다."""
    rows = [held_row("TSLA"), held_row("KO", NYSE)]
    wallet = _wallet(made, rows, is_paper=True, listed=False)
    adapter = wallet.adapter
    held = _hold_exchange(adapter, NYSE)
    first = asyncio.ensure_future(adapter.prepare_order("TSLA", "sell"))
    await until(held.reached.is_set, "둘째 거래소의 물음")
    second = asyncio.ensure_future(adapter.prepare_order("KO", "sell"))
    third = asyncio.ensure_future(adapter.prepare_order("TSLA", "sell"))
    await asyncio.sleep(0)
    held.gate.set()
    assert await asyncio.gather(first, second, third) == [True] * 3
    assert adapter._ready == {
        ("TSLA", "sell"): (NASD, "TSLA"),
        ("KO", "sell"): (NYSE, "KO"),
    }
    assert [p["OVRS_EXCG_CD"] for _, p in wallet.asked] == [NASD, NYSE, "AMEX"]
    await adapter.prepare_order("KO", "sell")
    assert len(wallet.asked) == 6


BOUGHT = ("before", "after", "never")
"늦게 합류한 매도의 보유가 생긴 때: 첫 거래소가 답하기 앞, 뒤, 없음."


@pytest.mark.parametrize("is_paper", [False, True], ids=["live", "paper"])
@pytest.mark.parametrize("again", ["answers", "hangs"])
async def test_a_sell_that_joined_late_asks_once_more(
    made: list[Any], is_paper: bool, again: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """합류한 조회가 앞서 지나친 보유는 남은 기한 안에서 한 번 새로 물어 찾는다.

    겹친 매도들은 새 조회도 나눠 쓰고, 매도 하나에 조회는 둘까지다.
    """
    for bought in BOUGHT:
        _deadlines(monkeypatch, *((0.6, 0.3) if again == "hangs" else (10, 5)))
        wallet = _wallet(made, [held_row("KO")], is_paper=is_paper, listed=False)
        adapter = wallet.adapter
        more = [held_row("TSLA"), held_row("AAPL")]
        if bought == "before":
            wallet.rows += more
        real, passed, queries = adapter._balance, Held(), []

        async def balance(
            code: str,
            real: Any = real,
            passed: Held = passed,
            queries: list[str] = queries,
            **given: Any,
        ) -> Any:
            if code == NASD:
                queries.append(code)
            if len(queries) == 2 and again == "hangs":
                await asyncio.Event().wait()
            found = await real(code, **given)
            if len(queries) == 1:
                passed.reached.set()
                await passed.gate.wait()
            return found

        adapter._balance = balance
        first = asyncio.ensure_future(adapter.prepare_order("KO", "sell"))
        await until(passed.reached.is_set, "첫 거래소의 답")
        if bought == "after":
            wallet.rows += more
        late = [
            asyncio.ensure_future(adapter.prepare_order(symbol, "sell"))
            for symbol in ("TSLA", "AAPL")
        ]
        await asyncio.sleep(0)
        passed.gate.set()
        assert await first is True
        got = await asyncio.wait_for(asyncio.gather(*late, return_exceptions=True), 5.0)
        found = bought == "before" or (bought, again) == ("after", "answers")
        assert [answer is True for answer in got] == [found, found], bought
        assert len(queries) == (1 if bought == "before" else 2), bought


async def test_a_sell_that_started_the_query_asks_only_once(made: list[Any]) -> None:
    wallet = _wallet(made, listed=False)
    for count in (1, 2):
        assert await _prepared(wallet.adapter, "TSLA", "sell") == ()
        assert len(wallet.asked) == count


async def test_cost_8_the_first_place_is_used_when_the_later_rows_do_not_come(
    made: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """같은 표기의 종목을 두 거래소에 가졌는데 뒤의 것의 행을 받지 못하면 앞의 것이다.

    기한은 도는 조회를 끊지 않고, 뒤의 행까지 받은 다음 물음은 정하지 않는다.
    """
    rows = [held_row("TSLA"), held_row("TSLA", NYSE)]
    wallet = _wallet(made, rows, is_paper=True, listed=False)
    adapter = wallet.adapter
    held = _hold_exchange(adapter, NYSE)
    _deadlines(monkeypatch, 5.0, 0.3)
    assert await _prepared(adapter, "TSLA", "sell") == (True, NASD, "TSLA")
    asking = adapter._asking[1]
    assert held.reached.is_set() and not asking.done()
    held.gate.set()
    await asyncio.wait({asking}, timeout=5.0)
    assert asking.exception() is None and len(wallet.asked) == 3
    assert await _prepared(adapter, "TSLA", "sell") == ()
    cut = _wallet(made, listed=False)
    cut.pages = _cut(rows[:1])
    assert await _prepared(cut.adapter, "TSLA", "sell") == (True, NASD, "TSLA")
    assert isinstance(cut.adapter._asking[1].exception(), IncompleteListError)


@pytest.mark.parametrize("joined", [False, True], ids=["alone", "joined"])
async def test_a_holding_sold_during_the_query_names_its_old_place(
    made: list[Any], joined: bool
) -> None:
    """조회가 지나친 뒤 다 팔린 보유의 거래소로 정한다. 거기에 남은 보유가 없어 다른
    보유가 팔리지 않고, 다음 물음은 정하지 않는다."""
    wallet = _wallet(
        made, [held_row("TSLA"), held_row("KO", NYSE)], is_paper=True, listed=False
    )
    adapter = wallet.adapter
    held = _hold_exchange(adapter, NYSE)
    asking = asyncio.ensure_future(
        adapter.prepare_order("KO" if joined else "TSLA", "sell")
    )
    await until(held.reached.is_set, "둘째 거래소의 물음")
    wallet.rows = [held_row("KO", NYSE)]
    if joined:
        late = asyncio.ensure_future(adapter.prepare_order("TSLA", "sell"))
        await asyncio.sleep(0)
    held.gate.set()
    await asking
    if joined:
        await late
    assert adapter._ready["TSLA", "sell"] == (NASD, "TSLA")
    assert wallet.of(NASD) == []
    with pytest.raises(BrokerError):
        await adapter.prepare_order("TSLA", "sell")


async def test_the_connection_errors_count_and_the_timeouts_do_not(
    made: list[Any],
) -> None:
    """대가 7: 5xx는 주문과 같은 차단기에 세고, 시간 초과는 세지 않는다."""
    for reply, counted in ((Reply(status=500), 1), (Reply(error=TimeoutError()), 0)):
        wallet = _wallet(made, listed=False)
        wallet.failures = {1: reply}
        assert await _prepared(wallet.adapter, "TSLA", "sell") == ()
        assert wallet.adapter.circuit_breaker._failure_count == counted


# ── 답의 수명 ──


async def test_the_answer_lives_until_the_next_preparation(made: list[Any]) -> None:
    """목록이 바뀌어도 두고, 다음 준비는 다시 묻고, 실패는 앞의 답을 지우지 않는다."""
    wallet = _wallet(made, [held_row("TSLA", NYSE)], is_paper=True)
    adapter = wallet.adapter
    await adapter.prepare_order("TSLA", "buy")
    await adapter.prepare_order("TSLA", "sell")
    listed = {("TSLA", "buy"): (NASD, "TSLA"), ("TSLA", "sell"): (NASD, "TSLA")}
    assert adapter._ready == listed
    adapter._listing._listing = None
    adapter._listing._next_load_at = float("inf")
    adapter._listing._failure = "없음"
    assert adapter._ready == listed
    assert await adapter.prepare_order("TSLA", "sell") is True
    assert adapter._ready == {**listed, ("TSLA", "sell"): (NYSE, "TSLA")}
    wallet.rows = []
    for side in ("buy", "sell"):
        with pytest.raises(BrokerError, match="찾지 못했습니다: 'TSLA'"):
            await adapter.prepare_order("TSLA", side)
    assert adapter._ready == {**listed, ("TSLA", "sell"): (NYSE, "TSLA")}
    await adapter.disconnect()
    assert adapter._ready == {}


async def test_a_lost_connection_ends_the_query_and_the_waiting(
    made: list[Any],
) -> None:
    """도는 조회와 받기는 실패로 끝나고 남는 태스크가 없다. 둔 답도 없다."""
    before = asyncio.all_tasks()
    wallet = _wallet(made, [held_row("TSLA")], is_paper=True, listed=False)
    adapter = wallet.adapter
    held = _hold_exchange(adapter, NYSE)
    waiting = asyncio.ensure_future(adapter.prepare_order("TSLA", "sell"))
    await until(held.reached.is_set, "둘째 거래소의 물음")
    await adapter.disconnect()
    held.gate.set()
    with pytest.raises(BrokerError, match="연결되지"):
        await waiting
    await asyncio.wait({adapter._asking[1]}, timeout=5.0)
    await asyncio.sleep(0)
    assert adapter._ready == {} and asyncio.all_tasks() == before


# ── 토큰의 발급 ──


@pytest.mark.parametrize("how", ["deadline", "cut"])
async def test_leaving_does_not_cut_the_issue_of_the_token(
    made: list[Any], how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """기다리던 쪽만 떠난다. 같은 앱 키의 국내 통장은 같은 발급의 토큰을 쓴다."""
    wallet = _wallet(made, [held_row("TSLA")], listed=False)
    seas = wallet.adapter
    if how == "deadline":
        _deadlines(monkeypatch, 0.2, 0.1)
    issued: list[str] = []

    async def issue() -> tuple[str, datetime]:
        issued.append("token")
        return "shared", datetime(2099, 1, 1, tzinfo=UTC)

    held = Held()
    seas.access_token = ""
    seas._issue_token = held.before(issue)
    seas._rate_limit_wait = seas._ensure_authenticated
    asking = asyncio.ensure_future(seas.prepare_order("TSLA", "sell"))
    await until(held.reached.is_set, "발급의 시작")
    if how == "cut":
        asking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asking
    else:
        with pytest.raises(BrokerError):
            await asking
    home: Any = KISDomesticAdapter({**CONFIG, "is_paper": False})
    entering = asyncio.ensure_future(home._ensure_authenticated())
    await asyncio.sleep(0)
    assert not seas._asking[1].done() and not entering.done()
    held.gate.set()
    await asyncio.wait_for(entering, 5.0)
    await asyncio.wait({seas._asking[1]}, timeout=5.0)
    assert (home.access_token, seas.access_token) == ("shared", "shared")
    assert issued == ["token"] and seas._asking[1].exception() is None


# ── 기다리지 않는 어댑터 ──


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_the_other_adapters_answer_without_a_wait(side: str) -> None:
    domestic = KISDomesticAdapter({**CONFIG, "is_paper": False})
    for adapter in (domestic, MockBrokerAdapter({}), VirtualAdapter({})):
        with pytest.raises(StopIteration) as done:
            adapter.prepare_order("005930", side).send(None)
        assert done.value.value is False
