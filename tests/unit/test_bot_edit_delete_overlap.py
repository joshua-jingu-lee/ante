"""설정의 편집과 봇의 삭제의 겹침을 칸마다 센다 (#3748).

축은 셋이다.

- 편집의 길: 예산이 있는 수정과 없는 수정(``update_bot``), 교체(``change_strategy``),
  배정(``assign_strategy``, 실행 중인 봇).
- 멈춘 자리: 전략의 준비, 낡은 키의 폐기, 저장, 예산(자금 관리의 부름 앞, 그 봇의 줄의
  차례를 기다림, 줄 안), 되돌림의 저장, 묶은 뒤의 키의 폐기 가운데 그 길에 있는 것.
- 편집이 깨어날 때의 삭제의 자리: 떼어내기 앞(주문 취소에서 멈춤), 삭제의 저장 앞, 끝난
  뒤. 자금 관리의 줄에 이미 선 편집은 환수가 그 뒤에서 기다리므로 뒤의 둘 대신 「환수가
  줄을 기다림」이다.

감독자의 편집 구간 안에서 멈춘 편집은 기한 30초를 넘겨 버려진 뒤에만 삭제와 겹친다.
배정의 준비와 두 키의 폐기는 그 구간 밖이라 그대로 겹친다. 자금 관리자에는 운영의
조립과 같은 상태 확인 콜백을 잇는다.

칸마다 끝에서 본다: 삭제가 끝난 뒤에 깨어난 편집은 행 전체를 고치지 않는다(삭제 직후의
행의 고친 때를 ``SEALED`` 로 바꿔 두어 같은 값의 쓰기도 드러난다). 그 앞에
깨어난 편집의 행은 ``ROWS`` 와 같다(「편집, 그 다음 삭제」의 결과). 예산의 행이 없고
미할당이 보존된다. 시그널 키가 없다. 옛 전략의 ``on_stop`` 은 한 번뿐이고 새 주문과
대기 액션이 없다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from enum import Enum
from pathlib import Path
from typing import Any

import pytest

from ante.bot import Bot, BotStatus
from ante.bot.exceptions import BotNotFoundError, BotStateConflict
from ante.bot.lifecycle import STEP_DEADLINE_SECONDS
from ante.bot.signal_key import SignalKeyManager
from ante.core import Database
from ante.eventbus.events import OrderCancelEvent, OrderRequestEvent
from ante.strategy import StrategyMeta
from ante.strategy.registry import StrategyRegistry
from tests.unit._async_test_utils import until
from tests.unit.test_bot_delete_refund_stall import StallRig
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    Calls,
    GatedDb,
    Idle,
    Swallow,
)

BALANCE = 10_000_000.0
BUDGET = 1_000_000.0
NEW_BUDGET = 2_000_000.0
TOO_MUCH = BALANCE * 10
ORDER = "ord-1"
OLD_ID = f"s-{BOT}"
RENAMED = "renamed"
SEALED = "2000-01-01 00:00:00"

_SOURCE = """
import asyncio

from ante.strategy import Strategy, StrategyMeta


class Next(Strategy):
    meta = StrategyMeta(
        name="{name}",
        version="1.0.0",
        description="overlap probe",
        accepts_external_signals={accepts},
    )

    async def on_step(self, context):
        await asyncio.Event().wait()
        return []
"""


class Receiving(Idle):
    """외부 시그널을 받는 옛 전략(봇을 만들 때 키가 발급된다)."""

    meta = StrategyMeta(
        name="receiving",
        version="1.0.0",
        description="test",
        accepts_external_signals=True,
    )


class Route(Enum):
    """편집의 길."""

    UPDATE = "update"
    UPDATE_PLAIN = "update_plain"
    CHANGE = "change"
    ASSIGN = "assign"


class Held(Enum):
    """편집이 멈춘 자리."""

    PREPARE = "prepare"
    STALE_KEY = "stale_key"
    SAVE = "save"
    BUDGET = "budget"
    BUDGET_QUEUE = "budget_queue"
    BUDGET_LINE = "budget_line"
    ROLLBACK = "rollback"
    KEY = "key"


class At(Enum):
    """편집이 깨어날 때의 삭제의 자리."""

    DETACH = "before_detach"
    REFUND = "refund_waits"
    SAVE = "before_save"
    DONE = "done"


OLD, NEW = "old", "new"

ROWS = {
    (Route.UPDATE, Held.PREPARE): OLD,
    (Route.UPDATE, Held.STALE_KEY): OLD,
    (Route.UPDATE, Held.SAVE): OLD,
    (Route.UPDATE, Held.BUDGET): OLD,
    (Route.UPDATE, Held.BUDGET_QUEUE): OLD,
    (Route.UPDATE, Held.BUDGET_LINE): NEW,
    (Route.UPDATE, Held.ROLLBACK): OLD,
    (Route.UPDATE, Held.KEY): NEW,
    (Route.UPDATE_PLAIN, Held.PREPARE): NEW,
    (Route.UPDATE_PLAIN, Held.STALE_KEY): NEW,
    (Route.UPDATE_PLAIN, Held.SAVE): NEW,
    (Route.CHANGE, Held.PREPARE): NEW,
    (Route.CHANGE, Held.STALE_KEY): NEW,
    (Route.CHANGE, Held.SAVE): NEW,
    (Route.CHANGE, Held.KEY): NEW,
    (Route.ASSIGN, Held.PREPARE): OLD,
    (Route.ASSIGN, Held.STALE_KEY): OLD,
    (Route.ASSIGN, Held.SAVE): NEW,
    (Route.ASSIGN, Held.KEY): NEW,
}
"""삭제의 저장 앞에 깨어난 편집이 남기는 행.

예산이 있는 수정의 옛 행은 예산이 거부되거나 실패해 되돌려진 것이고, 배정의 옛 행은
편집 구간에 들지 못해 거부된 것이다.
"""

SAVED_FIRST = {Held.BUDGET, Held.ROLLBACK, Held.KEY}
"삭제가 시작되기 전에 새 설정이 이미 저장된 멈춘 자리."


def _outside(path: Route, held: Held) -> bool:
    """감독자의 편집 구간 밖에서 멈추는 칸이다(기한이 없다)."""
    return path is Route.ASSIGN and held is not Held.SAVE


def _cells() -> list[Any]:
    cells = []
    for path, held in ROWS:
        ats = (At.DETACH, At.SAVE, At.DONE)
        if held in (Held.BUDGET_QUEUE, Held.BUDGET_LINE):
            ats = (At.DETACH, At.REFUND)
        marks = (
            []
            if _outside(path, held)
            else [
                pytest.mark.deadline_fact(
                    "step", "기한을 넘겨 버려진 편집이 삭제와 겹치는 것을 시험한다"
                )
            ]
        )
        cells.extend(
            pytest.param(
                path,
                held,
                at,
                id=f"{path.value}-{held.value}-{at.value}",
                marks=marks,
            )
            for at in ats
        )
    return cells


class Gate:
    """붙드는 자리 하나: 닿으면 ``entered``, ``release`` 까지 기다린다."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def hold(self) -> None:
        self.entered.set()
        await self.release.wait()


class HeldKeys(SignalKeyManager):
    """폐기의 첫 호출을 실제 폐기의 앞에서 붙드는 실제 키 관리자."""

    gate: Gate | None = None

    async def revoke(self, bot_id: str) -> bool:
        gate, self.gate = self.gate, None
        if gate is not None:
            await gate.hold()
        return await super().revoke(bot_id)


class OverlapRig(StallRig):
    """운영의 상태 확인 콜백에 실제 키 관리자와 등록된 새 전략 둘을 더한다."""

    async def prepare(self) -> None:
        self.keys = HeldKeys(self.db)
        await self.keys.initialize()
        self.gates: list[Gate] = []
        self.tasks: list[asyncio.Task[None]] = []
        await self.setup(signal_key_manager=self.keys)
        self.wire()
        registry = StrategyRegistry(self.db)
        await registry.initialize()
        self.next: dict[bool, str] = {}
        for accepts in (False, True):
            name = f"next_{accepts}".lower()
            source = self.tmp_path / f"{name}.py"
            source.write_text(
                _SOURCE.format(name=name, accepts=accepts), encoding="utf-8"
            )
            meta = StrategyMeta(name=name, version="1.0.0", description="probe")
            record = await registry.register(source, meta)
            self.next[accepts] = record.strategy_id

    def gate(self) -> Gate:
        made = Gate()
        self.gates.append(made)
        return made

    async def shut(self) -> None:
        for gate in self.gates:
            gate.release.set()
        await super().shut()

    async def bot(self, path: Route, held: Held) -> tuple[Bot, str]:
        """옛 전략의 인스턴스가 있는 봇과 새 전략의 id. 낡은 키의 칸만 받지 않는다."""
        stale = held is Held.STALE_KEY
        bot = await self.create(Idle if stale else Receiving)
        if stale:
            await self.keys.generate(BOT)
        await self.treasury.allocate(BOT, BUDGET)
        await self.start()
        if path is not Route.ASSIGN:
            await asyncio.wait_for(self.manager.stop_bot(BOT), 5)
        assert await self.keys.get_key(BOT) is not None
        return bot, self.next[stale]

    def hold(self, held: Held, monkeypatch: pytest.MonkeyPatch) -> Gate:
        """편집의 그 자리에 관문을 놓는다."""
        gate = self.gate()
        match held:
            case Held.PREPARE:
                self._hold_after(self.manager, "_prepare_strategy", gate, monkeypatch)
            case Held.STALE_KEY | Held.KEY:
                self.keys.gate = gate
            case Held.SAVE:
                self._hold_sql(self.gated, "INSERT INTO bots", gate, monkeypatch)
            case Held.ROLLBACK:
                self._hold_sql(self.gated, "INSERT INTO bots", gate, monkeypatch, 1)
            case Held.BUDGET:
                self._hold_before(self.treasury, "update_budget", gate, monkeypatch)
            case Held.BUDGET_QUEUE:
                self.tasks.append(asyncio.ensure_future(self._occupy(gate)))
            case Held.BUDGET_LINE:
                store = GatedDb(self.db)
                monkeypatch.setattr(self.treasury, "_db", store)
                self._hold_transaction(store, gate, monkeypatch)
        return gate

    async def _occupy(self, gate: Gate) -> None:
        """다른 일이 그 봇의 줄을 쥔 것처럼 관문까지 줄을 쥔다."""
        async with self.treasury._bot_line(BOT):
            await gate.hold()

    def queued(self) -> int:
        """그 봇의 줄의 차례를 기다리는 수."""
        return len(self.treasury._bot_line(BOT)._waiters or ())

    def _hold_after(
        self, target: Any, name: str, gate: Gate, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = getattr(target, name)

        async def held(*args: Any, **kwargs: Any) -> Any:
            result = await real(*args, **kwargs)
            await gate.hold()
            return result

        monkeypatch.setattr(target, name, held)

    def _hold_before(
        self, target: Any, name: str, gate: Gate, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = getattr(target, name)

        async def held(*args: Any, **kwargs: Any) -> Any:
            await gate.hold()
            return await real(*args, **kwargs)

        monkeypatch.setattr(target, name, held)

    def _hold_transaction(
        self, store: GatedDb, gate: Gate, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """첫 트랜잭션을 쓰기 잠금의 앞에서 붙든다."""
        real = store.db.transaction
        first = [True]

        @asynccontextmanager
        async def held() -> AsyncIterator[Database]:
            if first:
                first.clear()
                await gate.hold()
            async with real() as conn:
                yield conn

        monkeypatch.setattr(store, "transaction", held, raising=False)

    def _hold_sql(
        self,
        store: GatedDb,
        prefix: str,
        gate: Gate,
        monkeypatch: pytest.MonkeyPatch,
        skip: int = 0,
    ) -> None:
        """그 접두어의 쓰기를 ``skip`` 번 지나 보낸 뒤 하나를 실행의 앞에서 붙든다."""
        real = store.execute
        left = [skip]

        async def execute(sql: str, params: Any = ()) -> Any:
            if sql.lstrip().startswith(prefix):
                left[0] -= 1
                if left[0] == -1:
                    await gate.hold()
            return await real(sql, params)

        monkeypatch.setattr(store, "execute", execute)

    def edit(self, path: Route, held: Held, strategy_id: str) -> asyncio.Task[Any]:
        match path:
            case Route.UPDATE:
                budget = TOO_MUCH if held is Held.ROLLBACK else NEW_BUDGET
                return asyncio.ensure_future(
                    self.manager.update_bot(
                        BOT, name=RENAMED, strategy_id=strategy_id, budget=budget
                    )
                )
            case Route.UPDATE_PLAIN:
                return asyncio.ensure_future(
                    self.manager.update_bot(BOT, name=RENAMED, strategy_id=strategy_id)
                )
            case Route.CHANGE:
                return asyncio.ensure_future(
                    self.manager.change_strategy(BOT, strategy_id)
                )
            case Route.ASSIGN:
                return asyncio.ensure_future(
                    self.manager.assign_strategy(BOT, strategy_id)
                )

    async def row(self) -> dict[str, Any]:
        row = await self.db.fetch_one("SELECT * FROM bots WHERE bot_id = ?", (BOT,))
        assert row is not None
        return dict(row)


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Calls.steps = 0
    Swallow.made = []


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[OverlapRig]:
    database = Database(str(tmp_path / "overlap.db"))
    await database.connect()
    made = OverlapRig(database, tmp_path)
    try:
        await made.prepare()
        yield made
    finally:
        await made.close()


async def _leave(rig: OverlapRig, editing: asyncio.Task[Any]) -> asyncio.Task[Any]:
    """구간 안에서 멈춘 편집의 기한을 넘기고, 버려진 편집의 태스크를 돌려준다."""
    await until(lambda: rig.clock.live(STEP_DEADLINE_SECONDS) == 1)
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    with pytest.raises(BotStateConflict, match="편집이 기한 30초를 넘김"):
        await asyncio.wait_for(editing, 5)
    [orphan] = rig.manager._executors[BOT].orphans
    return orphan


async def _delete_until(
    rig: OverlapRig, at: At, monkeypatch: pytest.MonkeyPatch
) -> tuple[asyncio.Task[Any], Gate | None]:
    """삭제를 띄워 그 자리까지 보낸다."""
    gate: Gate | None = None
    if at is At.DETACH:
        await rig.seed(ORDER)
        rig.cancel_gate = asyncio.Event()
    elif at is At.SAVE:
        gate = rig.gate()
        rig._hold_sql(rig.gated, "UPDATE bots SET status", gate, monkeypatch)
    ahead = rig.queued()
    deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
    match at:
        case At.DETACH:
            await until(lambda: rig.cancel_seen == [ORDER])
        case At.REFUND:
            await until(lambda: rig.queued() == ahead + 1)
        case At.SAVE:
            assert gate is not None
            await until(gate.entered.is_set)
        case At.DONE:
            await asyncio.wait_for(deleting, 5)
            await rig.db.execute(
                "UPDATE bots SET updated_at = ? WHERE bot_id = ?", (SEALED, BOT)
            )
    if at is not At.DONE:
        assert not deleting.done()
        assert rig.manager.is_bot_deleting(BOT)
    return deleting, gate


def _shape(row: dict[str, Any]) -> tuple[str, str, str, str]:
    """행의 (이름, 전략, 설정의 이름, 설정의 전략)."""
    config = json.loads(row["config_json"])
    return row["name"], row["strategy_id"], config["name"], config["strategy_id"]


@pytest.mark.parametrize(("path", "held", "at"), _cells())
async def test_an_edit_overlapping_the_delete_leaves_a_deleted_bot(
    rig: OverlapRig,
    monkeypatch: pytest.MonkeyPatch,
    path: Route,
    held: Held,
    at: At,
) -> None:
    bot, strategy_id = await rig.bot(path, held)
    old = _shape(await rig.row())
    name = RENAMED if path in (Route.UPDATE, Route.UPDATE_PLAIN) else old[0]
    new = (name, strategy_id, name, strategy_id)
    assert old[1] == OLD_ID != strategy_id

    gate = rig.hold(held, monkeypatch)
    editing = rig.edit(path, held, strategy_id)
    await until(gate.entered.is_set)
    if held is Held.BUDGET_QUEUE:
        await until(lambda: rig.queued() == 1)
    late = editing if _outside(path, held) else await _leave(rig, editing)
    assert not late.done()

    deleting, saving = await _delete_until(rig, at, monkeypatch)
    before = await rig.row()
    gate.release.set()
    await asyncio.wait({late}, timeout=5)
    assert late.done()
    error = late.exception()

    if saving is not None:
        saving.release.set()
    if rig.cancel_gate is not None:
        rig.cancel_gate.set()
    await asyncio.wait_for(deleting, 5)

    row = await rig.row()
    assert row["status"] == BotStatus.DELETED.value
    if at is At.DONE:
        assert row == before
        assert _shape(row) == (new if held in SAVED_FIRST else old)
    else:
        assert _shape(row) == (new if ROWS[path, held] is NEW else old)
    assert rig.manager.get_bot(BOT) is None
    assert bot.status is BotStatus.DELETED

    assert rig.treasury.get_budget(BOT) is None
    assert (
        await rig.db.fetch_all(
            "SELECT * FROM bot_budgets WHERE bot_id = ? AND account_id = ?",
            (BOT, ACCT),
        )
        == []
    )
    assert rig.treasury.unallocated == pytest.approx(BALANCE)
    assert await rig.keys.get_key(BOT) is None

    assert Calls.stops == 1
    assert rig.of(OrderRequestEvent) == []
    cancels = [e.order_id for e in rig.of(OrderCancelEvent)]
    assert cancels == ([ORDER] if at is At.DETACH else [])
    assert bot._ctx._drain_actions() == []

    if path is Route.ASSIGN and held in (Held.PREPARE, Held.STALE_KEY):
        gone = at is At.DONE
        assert type(error) is (BotNotFoundError if gone else BotStateConflict)
    elif path is Route.ASSIGN:
        assert error is None
