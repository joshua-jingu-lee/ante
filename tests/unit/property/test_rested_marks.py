"""대사가 미룬 종목의 표지의 속성 (#4000 W6, 스펙 trade/03-07).

까닭의 섬과 끝, 외부의 매매, 자기 매수의 제출과 끝, 봇의 수와 상태, 주기 대사와 수동
대사, 다시 띄움의 임의의 열을 실제 추적기와 대사와 규칙 엔진에 태우고, 제품을 읽지 않는
모형의 표지와 견준다. 표지가 선 동안 그 종목의 매수는 통과하지 않고, 까닭이 모두 끝난
뒤의 온전한 대사의 뒤에는 표지가 없다.
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from ante.core import clock
from ante.core.fill_report import UnfitFill
from ante.rule.strategy_rules import PositionSizeRule
from tests.unit._fill_verdicts import SAME, judged
from tests.unit._received_rows_table import HELD, NEW, SIZE, WHOLE, Bench, bench
from tests.unit._stop_limit_rig import BOT, SYMBOL, Hands
from tests.unit._unanswered_readers import _written
from tests.unit._unfinished_rig import ACCOUNT, NO_KEYS
from tests.unit.test_rested_marks import manual

DAY_ = "20261229"
NAMELESS, KEPT, LOST, SENDING = "번호 없음", "보류", "모름", "보내는 중"
STOPPED, RUNNING, TWO, NOBODY = "stopped", "running", "two", "none"
FIX, LOOK = "수동 --fix", "수동 보기"


@dataclass
class Model:
    """제품을 읽지 않는 장부와 까닭과 표지."""

    book: float = HELD
    actual: float = HELD
    doubts: set[str] = field(default_factory=set)
    buys: int = 0
    bots: str = RUNNING
    marked: bool = False
    booted: bool = False

    def reconcile(self, kind: str, *, hidden: bool) -> None:
        by_hand = kind in (FIX, LOOK)
        if self.bots == NOBODY and not by_hand:
            return
        if self.bots in (TWO, NOBODY):
            self.marked = self.marked and kind == NO_KEYS
            return
        if kind == NO_KEYS and hidden:
            return
        looks = kind == LOOK or (not by_hand and self.bots == STOPPED)
        gap = self.actual - self.book
        if gap == 0:
            self.marked = False
        elif 0 < gap <= self.buys * SIZE:
            return
        elif self.book == 0 and not self.buys:
            self.marked = False
        elif looks:
            return
        elif self.doubts:
            self.marked = True
        else:
            self.book, self.marked = self.actual, False


type Step = tuple[Any, ...]
KINDS = st.sampled_from((WHOLE, WHOLE, NO_KEYS, FIX, LOOK))
STEPS: st.SearchStrategy[Step] = st.one_of(
    st.tuples(st.just("doubt"), st.sampled_from((NAMELESS, KEPT, LOST, SENDING))),
    st.tuples(st.just("end")),
    st.tuples(st.just("outside"), st.sampled_from((-20.0, -3.0, 3.0, 7.0))),
    st.tuples(st.just("buy")),
    st.tuples(st.just("close")),
    st.tuples(st.just("sold out")),
    st.tuples(
        st.just("bots"), st.sampled_from((RUNNING, RUNNING, STOPPED, TWO, NOBODY))
    ),
    st.tuples(st.just("reconcile"), KINDS, st.booleans()),
    st.tuples(st.just("reconcile"), KINDS, st.just(False)),
    st.tuples(st.just("restart")),
)
FIRST: st.SearchStrategy[Step] = st.tuples(
    st.just("doubt"), st.sampled_from((NAMELESS, KEPT, LOST, SENDING))
)


class Run:
    """한 열을 제품과 모형에 나란히 태운다."""

    def __init__(self, ready: Bench, made: Hands) -> None:
        self.ready, self.made, self.model = ready, made, Model()
        self.sent: list[str] = []
        self.open: list[str] = []
        self.bind()

    def bind(self) -> None:
        engine = self.ready.desk.engine
        engine._allow_unrecovered_buy_overlap_default = True
        self.ready.desk.treasury.get_synced_price = lambda _: (1000.0, None)  # type: ignore[method-assign]
        rule = PositionSizeRule("r", {"max_position_amount": 1e9})
        engine.add_account_rule(rule)
        ready, listed = self.ready, self.ready._listed
        ready._listed = lambda: [] if self.model.bots == NOBODY else listed()  # type: ignore[method-assign]

    async def doubt(self, kind: str) -> None:
        tracker = self.ready.desk.tracker
        if kind in self.model.doubts:
            return
        self.model.doubts.add(kind)
        if kind == NAMELESS:
            tracker.saw_nameless(ACCOUNT, DAY_, frozenset({SYMBOL}))
        elif kind == KEPT:
            odno = await self.ready.order("sell", "failed")
            record = await tracker.get(odno)
            assert record is not None
            tracker.hold_fill(record, UnfitFill("1", DAY_, "까닭", False))
            self.kept = odno
        else:
            at: Any = SimpleNamespace(desk=self.ready.desk, order_id="")
            await self._write(at, kind)

    async def _write(self, at: Any, kind: str) -> None:
        store = self.ready.desk.tracker.submissions
        await _written(at, BOT, sent=False)
        [sending] = [s for s in store.sending(ACCOUNT) if s.order_id == at.order_id]
        name = f"{kind}-{len(self.sent)}"
        await store.close(at.order_id, alive=False, number=None)
        await store.record(replace(sending, order_id=name))
        if kind == LOST:
            await store.close(name, alive=True, number=None)
        self.sent.append(name)

    async def end(self) -> None:
        """모든 까닭이 끝난다. 다시 띄운 뒤 못 본 끝난 주문의 이력도 본다."""
        tracker = self.ready.desk.tracker
        tracker.looked(ACCOUNT, {})
        self.model.booted = False
        tracker.drop_nameless(ACCOUNT, DAY_)
        if KEPT in self.model.doubts:
            tracker.release_fill(self.kept, "1")
        for name in self.sent:
            await tracker.submissions.close(name, alive=False, number=None)
        await tracker.submissions.end(self.sent, "2026-12-29T01:00:00")
        self.model.doubts.clear()

    async def restart(self) -> None:
        """표지와 메모리의 까닭은 사라지고, 보내는 중이던 것은 모르는 주문이 된다."""
        await self.ready.desk.shut()
        self.ready = Bench(await self.made.boot(start=False), self.ready.exchange)
        kept = self.model.doubts & {LOST, SENDING}
        self.model.doubts = {LOST} if kept else set()
        self.model.marked, self.model.bots = False, STOPPED
        self.model.booted = True
        self.bind()

    async def step(self, step: Step) -> None:
        model = self.model
        match step:
            case ("doubt", kind):
                await self.doubt(kind)
            case ("end",):
                await self.end()
            case ("outside", gap):
                model.actual = max(0.0, model.actual + gap)
            case ("buy",):
                self.open.append(await self.ready.order("buy"))
                model.buys += 1
            case ("close",):
                for odno in self.open:
                    await self.ready.desk.tracker.mark_terminal(odno, "cancelled")
                self.open.clear()
                model.buys = 0
            case ("sold out",):
                await self.ready.put(0.0)
                model.book = 0.0
            case ("bots", bots):
                model.bots = bots
            case ("restart",):
                await self.restart()
            case ("reconcile", kind, hidden):
                await self.reconcile(kind, hidden=hidden)

    async def reconcile(self, kind: str, *, hidden: bool) -> None:
        ready, model = self.ready, self.model
        ready.bots = model.bots
        ready.exchange.positions = {SYMBOL: model.actual, NEW: 0.0}
        ready.exchange.hidden = {SYMBOL} if hidden and kind == NO_KEYS else set()
        if kind in (FIX, LOOK):
            ready.exchange.cut = {}
            await manual(ready, fix=kind == FIX)
        else:
            await ready.reconcile(kind)
        if kind in (FIX, LOOK) and model.bots in (TWO, NOBODY):
            """수동 대사의 대역에는 봇이 늘 하나다."""
            bots, model.bots = model.bots, RUNNING
            model.reconcile(kind, hidden=hidden)
            model.bots = bots
        else:
            model.reconcile(kind, hidden=hidden)

    async def check(self, step: Step) -> None:
        model, tracker = self.model, self.ready.desk.tracker
        assert (await self.ready.book())[0] == model.book, step
        assert bool(tracker.rests(ACCOUNT)) is model.marked, step
        answer = await judged(self.ready.desk, SAME)
        if model.marked:
            assert answer.startswith("fills_unsettled: "), (step, answer)
        elif not model.doubts and not model.booted:
            assert answer == "", (step, answer)

    async def settle(self) -> None:
        steps: list[Step] = [
            ("end",),
            ("close",),
            ("bots", RUNNING),
            ("reconcile", WHOLE, False),
        ]
        for step in steps:
            await self.step(step)
            await self.check(step)
        assert self.ready.desk.tracker.rests(ACCOUNT) == []


async def _run(steps: Sequence[Step]) -> None:
    with tempfile.TemporaryDirectory() as path:
        made = Hands(Path(path) / "ledger.db")
        with clock.use_clock(made.clock):
            try:
                run = Run(await bench(made), made)
                for step in steps:
                    await run.step(step)
                    await run.check(step)
                await run.settle()
            finally:
                for desk in made.opened:
                    if desk.db._writer is not None:
                        await desk.shut()


@settings(max_examples=250)
@given(st.tuples(FIRST, *[STEPS] * 10))
def test_the_marks_follow_the_model(steps: Sequence[Step]) -> None:
    asyncio.run(_run(steps))
