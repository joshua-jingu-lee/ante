"""시그널 키의 재발급과 발급이 그 봇의 삭제와 폐기와 겹치는 칸을 센다 (#3748).

축은 넷이다.

- 겹치는 일: 삭제 전체(``delete_bot``), 받지 않는 전략으로의 교체의 폐기, 받는 전략으로
  바꾸기 전의 낡은 키의 폐기(뒤의 둘은 ``change_strategy``).
- 재발급이 멈춘 자리: 메타의 조회의 뒤, 쓰기 잠금의 줄(실제 ``Database`` 의 잠금).
- 키가 있는가 없는가.
- 삭제의 자리: 메타의 칸은 주문 취소에서 멈춤(키의 폐기 앞)과 끝난 뒤이고 묶인 전략이
  외부 시그널을 받는가도 가른다. 줄의 칸은 삭제의 의도의 저장이 재발급의 뒤에 섬과, 그
  저장이 기한을 넘겨 폐기가 앞지름이다.

줄의 칸은 폐기가 제 쓰기에 닿거나 쓰지 않고 끝난 뒤에 잠금을 푼다. 받지 않는 전략에서
재발급은 쓰기에 닿지 않으므로, 낡은 키의 줄의 칸은 받는 전략일 때 메타를 읽은 재발급을
두 번의 교체에 걸쳐 붙든다.

칸마다 끝에서 본다: 봇에 남은 키, 재발급의 답(삭제로 가는 봇은 전략과 관계없이
``BotNotFoundError``), 옛 키가 통하지 않음. 교체가 끝난 뒤에 메타의 조회에서 깨어난
재발급의 새 키는 받지 않는 전략의 봇에 남는다 — 살아 있는 봇이라 삭제가 폐기한다.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from enum import Enum
from pathlib import Path
from typing import Any

import pytest

from ante.bot import Bot, BotStatus
from ante.bot.desired_store import DesiredStore
from ante.bot.exceptions import BotNotAcceptingSignals, BotNotFoundError
from ante.bot.executor import SAVE_DEADLINE_SECONDS
from ante.core import Database
from tests.unit._async_test_utils import until
from tests.unit.test_bot_edit_delete_overlap import Gate, OverlapRig, Receiving
from tests.unit.test_bot_manager_supervised import BOT, Calls, Idle, Swallow

ORDER = "ord-1"
OLD_ID = f"s-{BOT}"
REVOKE = "DELETE FROM signal_keys"
UNSAVED = "봇 삭제 기록 실패 — 직접 확인 필요"


class Race(Enum):
    """재발급과 겹치는 일."""

    DELETE = "delete"
    SWITCH = "switch"
    STALE = "stale"


class Parked(Enum):
    """재발급이 멈춘 자리."""

    META = "meta"
    QUEUE = "queue"


class Store:
    """실제 DB 앞에서 키의 쓰기를 적는다. ``broken`` 이면 폐기의 쓰기가 실패한다."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.writes: list[str] = []
        self.broken = False
        self.read: Gate | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.db, name)

    def _note(self, sql: str) -> None:
        self.writes.append(sql.lstrip())
        if self.broken and sql.lstrip().startswith(REVOKE):
            raise sqlite3.OperationalError("database is locked")

    async def execute(self, sql: str, params: Any = ()) -> None:
        self._note(sql)
        await self.db.execute(sql, params)

    async def execute_fetch_one(self, sql: str, params: Any = ()) -> Any:
        self._note(sql)
        return await self.db.execute_fetch_one(sql, params)

    async def fetch_one(self, sql: str, params: Any = ()) -> Any:
        """첫 조회를 결과를 얻은 뒤에 붙든다(``read`` 가 있을 때)."""
        gate, self.read = self.read, None
        row = await self.db.fetch_one(sql, params)
        if gate is not None:
            await gate.hold()
        return row


class KeyRig(OverlapRig):
    """실제 키 관리자의 쓰기와 DB의 쓰기 잠금의 줄을 보는 틀."""

    async def prepare(self) -> None:
        self.line_held = False
        self.running: list[asyncio.Task[Any]] = []
        await super().prepare()
        self.store = Store(self.db)
        self.keys._db = self.store  # type: ignore[assignment]
        self.revoked = 0
        real = self.keys.revoke

        async def revoke(bot_id: str) -> bool:
            result = await real(bot_id)
            self.revoked += 1
            return result

        self.keys.revoke = revoke  # type: ignore[method-assign]

    def spawn(self, work: Any) -> asyncio.Task[Any]:
        task: asyncio.Task[Any] = asyncio.ensure_future(work)
        self.running.append(task)
        return task

    async def take_line(self) -> None:
        """다른 쓰기가 도는 것처럼 DB의 쓰기 잠금을 쥔다."""
        await asyncio.wait_for(self.db._write_lock.acquire(), 5)
        self.line_held = True

    def leave_line(self) -> None:
        if self.line_held:
            self.line_held = False
            self.db._write_lock.release()

    def waiting(self) -> int:
        return len(self.db._write_lock._waiters or ())

    def mark(self) -> tuple[int, int]:
        return len(self.store.writes), self.revoked

    def reached(self, mark: tuple[int, int]) -> bool:
        """그 뒤의 폐기가 제 쓰기에 닿았거나 쓰지 않고 끝났다."""
        writes, revoked = mark
        return self.revoked > revoked or any(
            sql.startswith(REVOKE) for sql in self.store.writes[writes:]
        )

    async def shut(self) -> None:
        self.leave_line()
        for gate in self.gates:
            gate.release.set()
        if self.cancel_gate is not None:
            self.cancel_gate.set()
        try:
            if self.running:
                _, left = await asyncio.wait(self.running, timeout=5)
                for task in left:
                    task.cancel()
                await asyncio.gather(*self.running, return_exceptions=True)
        finally:
            await super().shut()

    async def keyed(self, receiving: bool, key: bool) -> tuple[Bot, str | None]:
        """전략과 키의 있고 없음을 맞춘 쉬는 봇과 그 키."""
        bot = await self.create(Receiving if receiving else Idle)
        return bot, await self.set_key(key)

    async def set_key(self, key: bool) -> str | None:
        if key:
            return await self.keys.generate(BOT)
        await self.keys.revoke(BOT)
        assert await self.keys.get_key(BOT) is None
        return None

    async def switch(self, receiving: bool) -> None:
        await asyncio.wait_for(
            self.manager.change_strategy(BOT, self.next[receiving]), 5
        )

    async def pass_the_save(self, mark: tuple[int, int]) -> None:
        """잠금의 줄에 선 삭제의 의도의 저장을 기한에 버리고 폐기까지 보낸다."""
        await until(lambda: self.clock.live(SAVE_DEADLINE_SECONDS) == 1)
        self.clock.fire(SAVE_DEADLINE_SECONDS)
        await until(lambda: self.reached(mark))

    async def rows(self) -> list[str]:
        rows = await self.db.fetch_all("SELECT key_id FROM signal_keys")
        return [row["key_id"] for row in rows]


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Calls.steps = 0
    Swallow.made = []


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[KeyRig]:
    database = Database(str(tmp_path / "keys.db"))
    await database.connect()
    made = KeyRig(database, tmp_path)
    try:
        await made.prepare()
        yield made
    finally:
        await made.close()


async def _rotate_to_meta(rig: KeyRig, monkeypatch: Any) -> tuple[Any, Gate]:
    """재발급을 띄워 메타의 조회의 뒤에서 붙든다."""
    gate = rig.gate()
    rig._hold_after(rig.manager, "_strategy_meta", gate, monkeypatch)
    rotating = rig.spawn(rig.manager.rotate_signal_key(BOT))
    await until(gate.entered.is_set)
    return rotating, gate


async def _delete_to_cancel(rig: KeyRig) -> asyncio.Task[Any]:
    """삭제를 띄워 주문 취소(키의 폐기 앞)에서 붙든다."""
    await rig.seed(ORDER)
    rig.cancel_gate = asyncio.Event()
    deleting = rig.spawn(rig.manager.delete_bot(BOT))
    await until(lambda: rig.cancel_seen == [ORDER])
    assert rig.manager.is_bot_deleting(BOT)
    return deleting


async def _assert_deleted(rig: KeyRig, bot: Bot) -> None:
    assert rig.manager.get_bot(BOT) is None
    assert bot.status is BotStatus.DELETED
    row = await rig.row()
    assert row["status"] == BotStatus.DELETED.value
    assert await rig.rows() == []


@pytest.mark.parametrize("key", [True, False], ids=["key", "nokey"])
@pytest.mark.parametrize("receiving", [True, False], ids=["receiving", "plain"])
@pytest.mark.parametrize("done", [False, True], ids=["cancel", "done"])
async def test_rotate_waking_from_the_meta_during_a_delete_is_not_found(
    rig: KeyRig,
    monkeypatch: pytest.MonkeyPatch,
    done: bool,
    receiving: bool,
    key: bool,
) -> None:
    bot, _ = await rig.keyed(receiving, key)
    rotating, gate = await _rotate_to_meta(rig, monkeypatch)
    if done:
        deleting = rig.spawn(rig.manager.delete_bot(BOT))
        await asyncio.wait_for(deleting, 5)
    else:
        deleting = await _delete_to_cancel(rig)
    gate.release.set()
    with pytest.raises(BotNotFoundError):
        await asyncio.wait_for(rotating, 5)
    if rig.cancel_gate is not None:
        rig.cancel_gate.set()
    await asyncio.wait_for(deleting, 5)
    await _assert_deleted(rig, bot)


async def test_rotate_during_a_delete_whose_intent_was_not_saved_is_not_found(
    rig: KeyRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """삭제의 의도의 저장이 실패한 삭제 중의 재발급도 거부되고 키가 남지 않는다.

    「삭제로 가는가」의 정본은 감독자의 상태다. DB에는 이 삭제가 아직 없으므로 DB만 보는
    판정은 새 키를 쓴다. 폐기의 뒤에서 붙들어 그 키를 지울 폐기가 더 없게 한다.
    """
    bot, old = await rig.keyed(True, True)
    assert await rig.rows() == [old]

    async def fail(*_: Any, **__: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(DesiredStore, "save", fail)
    saving = rig.gate()
    rig._hold_sql(rig.gated, "UPDATE bots SET status", saving, monkeypatch)
    deleting = rig.spawn(rig.manager.delete_bot(BOT))
    await until(lambda: saving.entered.is_set() and rig.notes(UNSAVED))
    assert [note.message for note in rig.notes(UNSAVED)] == [f"봇 `{BOT}`"]
    desired = await rig.db.fetch_all(
        "SELECT desired FROM bot_desired WHERE bot_id = ?", (BOT,)
    )
    assert "delete" not in [row["desired"] for row in desired]
    assert (await rig.row())["status"] != BotStatus.DELETED.value
    assert await rig.rows() == []

    [answer] = await asyncio.gather(
        asyncio.wait_for(rig.manager.rotate_signal_key(BOT), 5), return_exceptions=True
    )
    saving.release.set()
    await asyncio.wait_for(deleting, 5)
    assert (type(answer), await rig.rows()) == (BotNotFoundError, [])
    await _assert_deleted(rig, bot)


@pytest.mark.parametrize("key", [True, False], ids=["key", "nokey"])
@pytest.mark.parametrize("overtaken", [False, True], ids=["save_waits", "save_late"])
async def test_rotate_queued_before_a_delete_leaves_no_key(
    rig: KeyRig, overtaken: bool, key: bool
) -> None:
    """삭제의 의도의 저장도 같은 줄에 선다. 그 저장이 기한을 넘기면 폐기가 앞지른다."""
    bot, old = await rig.keyed(True, key)
    await rig.take_line()
    rotating = rig.spawn(rig.manager.rotate_signal_key(BOT))
    await until(lambda: rig.waiting() == 1)
    mark = rig.mark()
    deleting = rig.spawn(rig.manager.delete_bot(BOT))
    if overtaken:
        await rig.pass_the_save(mark)
    else:
        await until(lambda: rig.waiting() == 2)
        assert not rig.reached(mark)
    rig.leave_line()
    new = await asyncio.wait_for(rotating, 5)
    await asyncio.wait_for(deleting, 5)

    assert new != old
    assert await rig.manager.validate_signal_key(new) is None
    await _assert_deleted(rig, bot)


@pytest.mark.parametrize("key", [True, False], ids=["key", "nokey"])
@pytest.mark.parametrize("parked", list(Parked), ids=lambda p: p.value)
@pytest.mark.parametrize("race", [Race.SWITCH, Race.STALE], ids=lambda r: r.value)
async def test_rotate_overlapping_a_single_revoke(
    rig: KeyRig,
    monkeypatch: pytest.MonkeyPatch,
    race: Race,
    parked: Parked,
    key: bool,
) -> None:
    queued = parked is Parked.QUEUE
    stale = race is Race.STALE
    bot, old = await rig.keyed(queued or not stale, key)
    rotating, meta = await _rotate_to_meta(rig, monkeypatch)
    if stale and queued:
        await rig.switch(False)
        old = await rig.set_key(key)

    if not queued:
        await rig.switch(stale)
        meta.release.set()
        await asyncio.wait({rotating}, timeout=5)
        if stale:
            assert type(rotating.exception()) is BotNotAcceptingSignals
            assert await rig.rows() == []
        else:
            assert await rig.rows() == [rotating.result()] != [old]
            assert await rig.manager.get_signal_key(BOT) is None
    else:
        rig.keys.gate = revoke = rig.gate()
        switching = rig.spawn(rig.manager.change_strategy(BOT, rig.next[stale]))
        await until(revoke.entered.is_set)
        await rig.take_line()
        meta.release.set()
        await until(lambda: rig.waiting() == 1)
        mark = rig.mark()
        revoke.release.set()
        await until(lambda: rig.reached(mark))
        rig.leave_line()
        new = await asyncio.wait_for(rotating, 5)
        await asyncio.wait_for(switching, 5)
        assert await rig.manager.validate_signal_key(new) is None
        assert await rig.rows() == []

    if old is not None:
        assert await rig.manager.validate_signal_key(old) is None
    assert bot.config.strategy_id == rig.next[stale]
    await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    await _assert_deleted(rig, bot)


@pytest.mark.parametrize("key", [True, False], ids=["key", "nokey"])
async def test_rotate_of_a_live_bot_replaces_the_key(rig: KeyRig, key: bool) -> None:
    _, old = await rig.keyed(True, key)
    new = await asyncio.wait_for(rig.manager.rotate_signal_key(BOT), 5)
    assert await rig.rows() == [new] != [old]
    assert await rig.manager.validate_signal_key(new) == BOT
    if old is not None:
        assert await rig.manager.validate_signal_key(old) is None


@pytest.mark.parametrize("deleting", [False, True], ids=["alive", "deleting"])
async def test_a_meta_failure_is_answered_after_the_delete_check(
    rig: KeyRig, monkeypatch: pytest.MonkeyPatch, deleting: bool
) -> None:
    await rig.keyed(True, True)

    async def broken(bot: Bot) -> Any:
        raise RuntimeError("meta down")

    monkeypatch.setattr(rig.manager, "_strategy_meta", broken)
    task = await _delete_to_cancel(rig) if deleting else None
    with pytest.raises(BotNotFoundError if deleting else RuntimeError):
        await asyncio.wait_for(rig.manager.rotate_signal_key(BOT), 5)
    if task is not None:
        assert rig.cancel_gate is not None
        rig.cancel_gate.set()
        await asyncio.wait_for(task, 5)


async def test_a_cancel_in_the_meta_is_raised_as_is(
    rig: KeyRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await rig.keyed(True, True)
    rotating, _ = await _rotate_to_meta(rig, monkeypatch)
    deleting = await _delete_to_cancel(rig)
    rotating.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(rotating, 5)
    assert rig.cancel_gate is not None
    rig.cancel_gate.set()
    await asyncio.wait_for(deleting, 5)


async def test_rotate_joins_the_write_line_in_the_turn_of_its_check(
    rig: KeyRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """확인에서 쓰기 잠금의 줄까지 차례를 넘기지 않는다(뒤에 온 삭제의 폐기가 뒤다)."""
    await rig.keyed(True, True)
    loop = asyncio.get_running_loop()
    seen: list[str] = []
    check = rig.manager._require_registered

    def checked(bot: Bot) -> None:
        check(bot)
        seen.append("check")
        loop.call_soon(seen.append, "turn")

    class Line(asyncio.Lock):
        async def acquire(self) -> Any:
            seen.append("line")
            return await super().acquire()

    monkeypatch.setattr(rig.manager, "_require_registered", checked)
    monkeypatch.setattr(rig.db, "_write_lock", Line())
    await asyncio.wait_for(rig.manager.rotate_signal_key(BOT), 5)
    assert seen[seen.index("line") - 1] == "check"


@pytest.mark.parametrize("queued", [False, True], ids=["free", "queued"])
async def test_a_delete_right_after_the_registration_leaves_no_issued_key(
    rig: KeyRig, monkeypatch: pytest.MonkeyPatch, queued: bool
) -> None:
    """등록 직후의 삭제가 자동 발급과 겹쳐도 키가 남지 않는다.

    발급이 조회를 먼저 하면 그 조회의 뒤에서 폐기가 지나갈 때까지 붙든다.
    """
    read = rig.store.read = rig.gate()
    deletes: list[asyncio.Task[Any]] = []
    register, save = rig.manager._register_new_bot, rig.manager._save_bot_config

    def registered(*args: Any, **kwargs: Any) -> Bot:
        bot = register(*args, **kwargs)
        deletes.append(rig.spawn(rig.manager.delete_bot(BOT)))
        return bot

    async def saved(config: Any) -> None:
        await save(config)
        if queued:
            await rig.take_line()

    monkeypatch.setattr(rig.manager, "_register_new_bot", registered)
    monkeypatch.setattr(rig.manager, "_save_bot_config", saved)
    mark = rig.mark()
    creating = rig.spawn(rig.create(Receiving))
    await until(lambda: deletes)
    if queued:
        await rig.pass_the_save(mark)
    else:
        await asyncio.wait_for(asyncio.shield(deletes[0]), 5)
    read.release.set()
    rig.leave_line()
    bot = await asyncio.wait_for(creating, 5)
    await asyncio.wait_for(deletes[0], 5)
    assert any(sql.startswith("INSERT INTO signal_keys") for sql in rig.store.writes)
    await _assert_deleted(rig, bot)


# ── 키가 없어도 폐기는 쓴다: 그 쓰기의 실패 ──


async def test_a_failed_revoke_write_fails_the_saved_switch_without_a_key(
    rig: KeyRig,
) -> None:
    """받지 않는 전략으로의 교체는 저장된 채 그 오류로 답한다."""
    bot, _ = await rig.keyed(True, False)
    rig.store.broken = True
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        await rig.switch(False)
    rig.store.broken = False
    assert bot.config.strategy_id == rig.next[False]
    assert (await rig.row())["strategy_id"] == rig.next[False]


async def test_a_failed_stale_revoke_write_does_not_start_the_switch_without_a_key(
    rig: KeyRig,
) -> None:
    bot, _ = await rig.keyed(False, False)
    rig.store.broken = True
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        await rig.switch(True)
    rig.store.broken = False
    assert bot.config.strategy_id == OLD_ID
    assert (await rig.row())["strategy_id"] == OLD_ID


async def test_a_failed_revoke_write_is_counted_by_the_delete_without_a_key(
    rig: KeyRig,
) -> None:
    bot, _ = await rig.keyed(True, False)
    rig.store.broken = True
    cleanup = await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    rig.store.broken = False
    assert cleanup is not None and cleanup.failed == 1
    await _assert_deleted(rig, bot)
