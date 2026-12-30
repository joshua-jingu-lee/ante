"""조회가 줄에 선 동안의 주문의 때를 고치기 전과 나란히 견준다 (#4010, 스펙 07)."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Awaitable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from ante.broker.exceptions import BrokerError
from ante.broker.kis import KISDomesticAdapter
from ante.core import clock
from ante.core.request_line import RequestLine, order_place
from ante.gateway.rate_limiter import RateLimitConfig, RateLimiter
from tests.conftest import ManualClock
from tests.unit._cancel_times import Sleeps
from tests.unit._halt_lanes import HALTS
from tests.unit._kis_wire import adapter
from tests.unit._request_line_rig import (
    CROWDS,
    LAST_PAGE,
    MIXED,
    RECLAIM,
    STEPS,
    answers,
    halts,
    measure,
    steps,
    waiting,
)
from tests.unit._stop_limit_rig import TEN
from tests.unit.kis_overseas_replies import holding_row
from tests.unit.kis_overseas_wallet import Wallet

BEFORE: dict[str, Any] = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "request_line_before.json").read_text(
        encoding="utf-8"
    )
)
LATE = pytest.mark.deadline_fact(
    "step",
    "모의의 창을 다른 주문이 채우면 취소 여덟이 단계의 기한을 넘고 뒤에서 이어진다",
)
"고치기 전에도 넘던 칸뿐이다."
EPSILON = 0.02
"때는 소수 둘째 자리로 적는다."
TIMED_OUT = "market_buy_quote_unavailable: timeout"
WAITED = {
    f"{first}/{load}/1" for first in ("market", "ruled") for load in (MIXED, *CROWDS)
}
"""고치기 전에는 시세를 기다리다 기한을 넘겨 매수가 거부되던 칸 전부. 지금은 시세가 기한
안에 오고, 규칙의 판정을 그대로 거친다."""


def _late(was: float, now: float) -> bool:
    return now > was + EPSILON


def _apart(cell: dict[str, Any]) -> bool:
    """둘째부터의 조회마다 앞에 나간 주문이 둘 이상인지."""
    return all(orders is None or orders >= 2 for orders in cell["apart"])


@LATE
@pytest.mark.parametrize("how", HALTS)
async def test_no_cancel_of_a_halt_is_later_or_lost(tmp_path: Path, how: str) -> None:
    """증권사가 취소를 받은 때가 전보다 늦은 주문도, 받지 못한 주문도 없다.

    취소 하나의 앞에 끼어든 조회는, 앞에 선 다른 주문이 둘보다 적으면 줄마다 많아야
    하나이고 둘마다 하나가 더해진다.
    """
    chosen = [cell for cell in halts() if cell[0] == how]
    seen = await measure(tmp_path, chosen)
    assert seen.keys() == {name for name in BEFORE if name.startswith(f"{how}/")}
    assert {name for name, cell in seen.items() if None in cell["done"]} == set()
    assert {
        name
        for name, cell in seen.items()
        if any(map(_late, BEFORE[name]["done"], cell["done"]))
    } == set()
    assert {name for name, cell in seen.items() if not _apart(cell)} == set()


def test_the_table_before_shows_the_waiting() -> None:
    """대조군: 고치기 전의 표에는 줄을 채운 조회를 모두 기다린 취소가 있다."""
    red = {name for name, cell in BEFORE.items() if max(cell["passed"]) > 1}
    for how in HALTS:
        ours = {name.split("/")[2] for name in red if name.startswith(f"{how}/")}
        assert ours == {"day", "balance", "price", "pages", MIXED, *CROWDS}
    assert {name for name in BEFORE if name.startswith(STEPS) and name in red}


@pytest.mark.parametrize("first", STEPS)
async def test_the_orders_of_one_step_end_as_before_and_no_later(
    tmp_path: Path, first: str
) -> None:
    """같은 스텝의 매수와 매도와 취소의 수와 끝이 같고 늦지 않다.

    다른 칸은 ``WAITED`` 뿐이다. 그 칸의 매수도 규칙이 막으면 나가지 않는다.
    """
    seen = await measure(tmp_path, [cell for cell in steps() if cell[0] == first])
    changed = set()
    for name, now in seen.items():
        was = BEFORE[name]
        assert not _late(was["cancelled"], now["cancelled"]), name
        assert _apart(now), name
        old, new = [[side for _, side in cell["sent"]] for cell in (was, now)]
        if (old, was["rejected"]) != (new, now["rejected"]):
            changed.add(name)
            assert (old, was["rejected"]) == (["sell"], [TIMED_OUT]), name
            assert new == (["buy", "sell"] if first == "market" else ["sell"]), name
        for side in old:
            before, after = [
                next(at for at, sent in cell["sent"] if sent == side)
                for cell in (was, now)
            ]
            assert not _late(before, after), (name, side)
        if first == "ruled":
            assert len(now["rejected"]) == 1, name
            assert now["rejected"][0].startswith("Position size would exceed"), name
    assert changed == {name for name in WAITED if name.startswith(f"{first}/")}


async def test_a_buy_the_reclaim_of_the_budget_used_to_stop_goes_through_every_check(
    tmp_path: Path,
) -> None:
    """전에는 조회의 뒤에서 기다리다 예산의 회수에 먼저 막히던 매수가 나갈 수 있다.

    규칙의 판정과 예산의 예약과 보내기 앞의 관문은 그대로 거친다.
    """
    [(name, now)] = (await measure(tmp_path, [(RECLAIM, MIXED, 3)])).items()
    was = BEFORE[name]
    assert was["sent"] == 0
    assert [reason.split(":")[0] for reason in was["rejected"]] == [
        "insufficient_budget"
    ]
    assert (now["sent"], now["rejected"]) == (1, [])
    assert now["steps"] == ["규칙의 판정", "예산의 예약", "계좌의 관문", "봇의 관문"]


# ── 줄 하나 ──


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> Iterator[Sleeps]:
    manual = ManualClock(TEN)
    with clock.use_clock(manual):
        made = Sleeps(manual)
        monkeypatch.setattr(asyncio, "sleep", made.sleep)
        yield made


class Wire:
    """답하는 가짜 증권사. 받은 요청의 주소의 끝과 때를 적는다."""

    def __init__(self) -> None:
        self.got: list[tuple[str, float]] = []

    def _answer(self, url: str, params: Any) -> Any:
        self.got.append((url.rsplit("/", 1)[-1], clock.monotonic()))
        made = answers(url, params)
        if url.endswith("rvsecncl"):
            made._body = json.dumps({"rt_cd": "0", "output": [], "msg_cd": "KIOK0560"})

        class Ctx:
            async def __aenter__(self) -> Any:
                return made

            async def __aexit__(self, *_: object) -> None:
                return None

        return Ctx()

    def get(self, url: str, *, params: Any = None, **_: Any) -> Any:
        return self._answer(url, params)

    def post(self, url: str, **_: Any) -> Any:
        return self._answer(url, None)


def _real(wire: Wire, *, limit: int = 1) -> Any:
    """요청의 창이 실제인 국내 어댑터."""
    made: Any = adapter(wire)  # type: ignore[arg-type]
    made._rate_limit_wait = KISDomesticAdapter._rate_limit_wait.__get__(made)
    made._rate_limit_per_window = limit
    return made


async def test_the_numbers_an_order_waits_for_go_before_the_waiting_reads(
    sleeps: Sleeps,
) -> None:
    """살아 있는 주문의 조회는 먼저 줄에 선 조회들의 앞에 나간다. 다른 시세는 뒤다."""
    wire = Wire()
    made = _real(wire)

    async def asking() -> None:
        await sleeps.sleep(0.5)
        await asyncio.gather(made.living_orders(), made.get_current_price("000660"))

    await sleeps.drive(*[made.get_account_balance() for _ in range(4)], asking())
    names = [name for name, _ in wire.got]
    assert names == [
        "inquire-balance",
        "inquire-psbl-rvsecncl",
        *["inquire-balance"] * 3,
        "inquire-price",
    ]


async def test_the_holdings_a_sell_waits_for_go_before_the_waiting_reads(
    sleeps: Sleeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """해외의 매도의 준비가 묻는 보유는 먼저 줄에 선 시세들의 앞에 나간다.

    도는 물음에 합류한 매도가 그 뒤에 새로 묻는 것도 그렇다. 매수는 묻지 않는다.
    """
    monkeypatch.setattr(asyncio, "wait", waiting(sleeps))
    wallet = Wallet([holding_row("NEW", ovrs_excg_cd="NASD")], listed=False)
    made: Any = wallet.adapter
    made._rate_limit_wait = type(made)._rate_limit_wait.__get__(made)
    made._rate_limit_per_window = 1
    wallet.pages = lambda *_: ({"output1": []}, "D")
    ends: list[tuple[str, Any]] = []
    real = made._send_http

    async def slow(*given: Any) -> Any:
        found = await real(*given)
        await sleeps.sleep(0.5)
        return found

    async def preparing(at: float, side: str) -> None:
        await sleeps.sleep(at)
        try:
            ends.append((side, await made.prepare_order("NEW", side)))
        except BrokerError:
            ends.append((side, None))

    async def bought() -> None:
        # 첫 물음이 지나친 뒤에 생긴 보유
        await sleeps.sleep(1.4)
        wallet.pages = None

    made._send_http = slow
    await sleeps.drive(
        *[made._balance("READ") for _ in range(5)],
        preparing(0.25, "buy"),
        preparing(0.25, "sell"),
        preparing(1.25, "sell"),
        bought(),
    )
    asked = [given["OVRS_EXCG_CD"] for _, given in wallet.asked]
    assert asked == ["READ", "NASD", "NASD", *["READ"] * 4]
    assert ends == [("buy", None), ("sell", None), ("sell", True)]


async def test_a_long_list_stays_whole_while_orders_come_between_its_pages(
    sleeps: Sleeps,
) -> None:
    """쪽마다 앞에 선 주문과 뒤에 온 둘만 기다리고, 목록은 끝까지 온다."""
    wire = Wire()
    made = _real(wire)
    done = asyncio.Event()

    async def listed() -> Any:
        try:
            return await made._request_paginated(
                "GET",
                f"{made.base_url}/inquire-daily-ccld",
                "TTTC0081R",
                {"CTX_AREA_FK100": "", "CTX_AREA_NK100": ""},
                "output1",
                page_limit=100,
            )
        finally:
            done.set()

    async def cancelling() -> None:
        while not done.is_set():
            await made.cancel_order("0000000001")

    reading = asyncio.ensure_future(listed())
    await sleeps.drive(reading, *[cancelling() for _ in range(3)])
    assert len(reading.result()) == LAST_PAGE - 1
    places = [i for i, (name, _) in enumerate(wire.got) if name.endswith("ccld")]
    gaps = [b - a - 1 for a, b in zip(places, places[1:], strict=False)]
    assert gaps == [2, *[3 + 2] * (LAST_PAGE - 2)]


async def _taken(
    sleeps: Sleeps, *asks: tuple[float, bool, Awaitable[None]]
) -> list[tuple[bool, float]]:
    began, gone = clock.monotonic(), list[tuple[bool, float]]()

    async def ask(at: float, order: bool, turn: Awaitable[None]) -> None:
        await sleeps.sleep(at)
        with order_place(order):
            await turn
        gone.append((order, round(clock.monotonic() - began, 2)))

    await sleeps.drive(*[ask(*one) for one in asks])
    return gone


async def test_an_order_waits_only_for_the_slot_of_a_read_already_gone(
    sleeps: Sleeps,
) -> None:
    """직전에 나간 조회의 자리는 기다린다. 줄에서 자던 조회는 자리를 쥐지 않는다."""
    limiter = RateLimiter(RateLimitConfig(max_requests=1, window_seconds=1.0))
    seen = await _taken(
        sleeps,
        (0.1, False, limiter.acquire()),
        (0.2, False, limiter.acquire()),
        (0.3, True, limiter.acquire()),
    )
    assert seen == [(False, 0.1), (True, 1.1), (False, 2.1)]


@pytest.mark.parametrize(("ahead", "reads"), [(0, 1), (1, 1), (2, 2), (3, 2), (4, 3)])
async def test_the_reads_before_an_order_grow_with_every_two_orders_ahead(
    sleeps: Sleeps, ahead: int, reads: int
) -> None:
    """이미 두 번 내준 조회 하나와, 앞에 선 주문 둘마다 하나가 더 나간다."""
    limiter = RateLimiter(RateLimitConfig(max_requests=1, window_seconds=1.0))
    seen = await _taken(
        sleeps,
        (0.25, True, limiter.acquire()),
        *[(0.5, False, limiter.acquire()) for _ in range(3)],
        *[(0.75, True, limiter.acquire()) for _ in range(2 + ahead)],
        # 앞의 둘이 나가 맨 앞의 조회가 두 번 내준 뒤에 온다
        (2.5, True, limiter.acquire()),
    )
    last = max(number for number, (order, _) in enumerate(seen) if order)
    between = [order for order, at in seen[:last] if at > 2.5]
    assert (between.count(True), between.count(False)) == (ahead, reads)


async def test_a_read_after_the_mark_is_a_read_again(sleeps: Sleeps) -> None:
    """같은 태스크가 주문을 낸 뒤에 묻는 조회는 조회의 자리에 선다.

    표지는 ``with`` 를 나오면 앞의 값으로 돌아온다. 안에서 난 예외로 나와도 그렇다.
    """
    limiter = RateLimiter(RateLimitConfig(max_requests=1, window_seconds=1.0))
    gone: list[str] = []

    async def ask(name: str) -> None:
        await limiter.acquire()
        gone.append(name)

    async def ordering() -> None:
        with order_place():
            await ask("주문")
        with suppress(RuntimeError), order_place():
            raise RuntimeError
        await ask("그 뒤의 조회")

    async def reading() -> None:
        await sleeps.sleep(0.25)
        await ask("먼저 온 조회")

    async def later() -> None:
        await sleeps.sleep(0.5)
        with order_place():
            await ask("늦은 주문")

    async def both() -> None:
        with order_place():
            with order_place(False):
                await ask("안의 표지")

    await sleeps.drive(ordering(), reading(), later(), both())
    assert gone == ["주문", "안의 표지", "늦은 주문", "그 뒤의 조회", "먼저 온 조회"]


async def test_a_request_that_leaves_wakes_the_next_in_time(sleeps: Sleeps) -> None:
    """깨어 있던 요청이 끊기거나 나가면 다음이 깨어난다. 멎은 줄은 기한에 걸린다."""
    limiter = RateLimiter(RateLimitConfig(max_requests=1, window_seconds=1.0))
    await limiter.acquire()
    gone: list[int] = []

    async def ask(number: int) -> None:
        await limiter.acquire()
        gone.append(number)

    asks = [asyncio.ensure_future(ask(number)) for number in range(3)]

    async def cut() -> None:
        await sleeps.sleep(0.5)
        asks[0].cancel()
        await asyncio.wait(asks)

    async with asyncio.timeout(5.0):
        await sleeps.drive(cut())
    assert gone == [1, 2]


async def test_an_order_that_comes_while_a_read_renews_the_token_goes_first(
    sleeps: Sleeps,
) -> None:
    """토큰을 다시 받는 조회도 아직 나가지 않았으므로 뒤에 온 주문에 자리를 내준다."""
    line, sent = RequestLine(), deque[float]()
    renewed: list[bool] = []

    async def renew() -> None:
        if not renewed:
            renewed.append(True)
            await sleeps.sleep(3.0)

    seen = await _taken(
        sleeps,
        (0.1, False, line.take(sent, 1, 1.0, renew)),
        (0.5, True, line.take(sent, 1, 1.0, renew)),
    )
    assert seen == [(True, 3.1), (False, 4.1)]


async def test_another_account_and_a_direct_connection_have_their_own_line(
    sleeps: Sleeps,
) -> None:
    """앱 키가 같아도 어댑터가 다르면 서로의 조회를 기다리지도 앞서지도 않는다."""
    wire = Wire()
    one, other = _real(wire), _real(wire)
    assert one.app_key == other.app_key
    began = clock.monotonic()

    async def cancelling() -> None:
        await sleeps.sleep(0.1)
        await other.cancel_order("0000000001")

    await sleeps.drive(one.get_account_balance(), cancelling())
    assert [round(at - began, 2) for _, at in wire.got] == [0.0, 0.1]
