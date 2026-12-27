"""시그널 채널의 연결이 재발급, 삭제, 정지, 다른 연결, 서버의 종료와 겹치는 칸을 센다.

실제 ``Database`` 와 봇 관리자와 키 관리자 위에서 IPC의 연결 처리를 소켓 없이
지난다. 칸마다 끝에서 본다: 열린 채널이 없다, 봇의 연결 자리가 비었다, 전략이
받은 시그널이 0이다. 연결의 답은 있는 거부의 코드이거나, 받아들여진 뒤의 ``closed`` 다.
대조는 겹치지 않은 연결이 열리고 시그널이 닿는 것이다(#3756).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sqlite3
import struct
from collections.abc import AsyncIterator, Callable, Coroutine
from enum import Enum
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from ante.audit.logger import AuditLogger
from ante.bot.signal_channel_registry import SignalChannelRegistry
from ante.core import Database
from ante.strategy import StrategyMeta
from tests.unit._async_test_utils import until
from tests.unit.test_bot_edit_delete_overlap import Gate
from tests.unit.test_bot_key_delete_overlap import KeyRig
from tests.unit.test_bot_manager_supervised import BOT, Calls, Idle, Swallow

ORDER = "ord-1"
OK = "ok"
INVALID = "INVALID_SIGNAL_KEY"
NOT_RUNNING = "BOT_NOT_RUNNING"
BUSY = "BOT_SIGNAL_CHANNEL_BUSY"
FAILED = "EXECUTION_ERROR"

HEARD: list[Any] = []


class Listener(Idle):
    """외부 시그널을 받아 적는 전략."""

    meta = StrategyMeta(
        name="listener",
        version="1.0.0",
        description="test",
        accepts_external_signals=True,
    )

    async def on_step(self, context: Any) -> list[Any]:
        return []

    async def on_data(self, data: Any) -> list[Any]:
        HEARD.append(data)
        return []


class HeldAudit(AuditLogger):
    """첫 기록을 쓰기의 앞에서 붙들거나 실패시키는 실제 감사 기록."""

    gate: Gate | None = None
    error: Exception | None = None

    async def log(self, **kwargs: Any) -> None:
        gate, self.gate = self.gate, None
        error, self.error = self.error, None
        if gate is not None:
            await gate.hold()
        if error is not None:
            raise error
        await super().log(**kwargs)


class Writer:
    """쓴 프레임을 모으는 소켓 없는 쓰는 쪽."""

    def __init__(self) -> None:
        self.buffer = bytearray()

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:
        return None

    def frames(self) -> list[dict[str, Any]]:
        found, at = [], 0
        while at < len(self.buffer):
            (size,) = struct.unpack("!I", self.buffer[at : at + 4])
            found.append(json.loads(bytes(self.buffer[at + 4 : at + 4 + size])))
            at += 4 + size
        return found


class End(NamedTuple):
    """연결 하나의 끝: 답, 답의 뒤의 닫힘의 사유들, 열려 있는가, 자리, 받은 시그널."""

    answer: str
    closed: list[str]
    open: bool
    slot: bool
    heard: int


class Link:
    """소켓 없는 연결 하나."""

    def __init__(self, rig: ConnectRig, key: str) -> None:
        self.rig = rig
        self.reader = asyncio.StreamReader()
        self.writer = Writer()
        self.feed({"id": "c", "command": "signal.connect", "args": {"key": key}})
        self.task = rig.spawn(
            rig.server._handle_connection(self.reader, self.writer)  # type: ignore[arg-type]
        )

    def feed(self, message: dict[str, Any]) -> None:
        raw = json.dumps(message).encode()
        self.reader.feed_data(struct.pack("!I", len(raw)) + raw)

    def answer(self) -> str:
        reply = self.writer.frames()[0]
        return OK if reply["status"] == "ok" else str(reply["error"]["code"])

    async def answered(self) -> None:
        await until(self.writer.frames, seconds=5)

    async def end(self) -> End:
        """시그널을 하나 보내고 처리되거나 연결이 끝난 때의 상태를 낸 뒤 끊는다."""
        await self.answered()
        self.feed({"type": "signal", "symbol": "005930", "side": "buy"})
        await until(
            lambda: (
                self.task.done()
                or any(f.get("type") == "ack" for f in self.writer.frames())
                or self.answer() != OK
            ),
            seconds=5,
        )
        frames = self.writer.frames()[1:]
        found = End(
            self.answer(),
            [f["reason"] for f in frames if f.get("type") == "closed"],
            self.answer() == OK and not self.task.done(),
            self.rig.channels.has_active_session(BOT),
            len(HEARD),
        )
        await self.hang_up()
        return found

    async def hang_up(self) -> None:
        self.reader.feed_eof()
        await asyncio.wait_for(asyncio.shield(self.task), 5)


class ConnectRig(KeyRig):
    """운영의 조립처럼 채널의 등록부와 실제 감사 기록을 잇는다."""

    async def prepare(self) -> None:
        self.links: list[Link] = []
        await super().prepare()
        self.audit = HeldAudit(self.db)
        await self.audit.initialize()
        self.server._service_registry = dataclasses.replace(
            self.server._service_registry,
            audit_logger=self.audit,
            signal_channel_registry=self.channels,
        )

    async def setup(self, **kwargs: Any) -> None:
        self.channels = SignalChannelRegistry()
        await super().setup(signal_channel_registry=self.channels, **kwargs)

    async def shut(self) -> None:
        for link in self.links:
            link.reader.feed_eof()
        await super().shut()

    def connect(self, key: str) -> Link:
        link = Link(self, key)
        self.links.append(link)
        return link

    async def live(self) -> str:
        """시그널을 받는 실행 중인 봇의 키."""
        await self.create(Listener)
        await self.start()
        key = await self.keys.get_key(BOT)
        assert key is not None
        return key

    async def audited(self) -> int:
        return await self.audit.count(action="signal.connect")


@pytest.fixture(autouse=True)
def _reset() -> None:
    Calls.starts = Calls.stops = Calls.steps = 0
    Swallow.made = []
    HEARD.clear()


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[ConnectRig]:
    database = Database(str(tmp_path / "connect.db"))
    await database.connect()
    made = ConnectRig(database, tmp_path)
    try:
        await made.prepare()
        yield made
    finally:
        await made.close()


class Spot(Enum):
    """연결이 겹치는 자리."""

    READ = 1
    AUDIT = 2
    BEHIND = 3
    AHEAD = 4
    SNAPSHOT = 5


type Work = Callable[[], Coroutine[Any, Any, Any]]


async def _overlap(
    rig: ConnectRig,
    monkeypatch: pytest.MonkeyPatch,
    spot: Spot,
    key: str,
    work: Work,
    reached: Callable[[asyncio.Task[Any]], object] = lambda task: task.done(),
) -> tuple[Link, asyncio.Task[Any]]:
    """연결을 그 자리에 세우고 ``work`` 를 ``reached`` 까지 보낸 뒤 연결을 푼다."""
    if spot in (Spot.READ, Spot.AUDIT):
        gate = rig.gate()
        if spot is Spot.READ:
            rig._hold_before(rig.manager, "validate_signal_key", gate, monkeypatch)
        else:
            rig.audit.gate = gate
        link = rig.connect(key)
        await until(gate.entered.is_set, seconds=5)
        doing = rig.spawn(work())
        await until(lambda: reached(doing), seconds=5)
        gate.release.set()
    elif spot is Spot.SNAPSHOT:
        reader = rig.db._get_reader()
        async with reader.execute("SELECT name FROM sqlite_master") as cursor:
            assert await cursor.fetchone() is not None
            doing = rig.spawn(work())
            await until(lambda: reached(doing), seconds=5)
            seen = await rig.db.fetch_one(
                "SELECT bot_id FROM signal_keys WHERE key_id = ?", (key,)
            )
            assert seen == {"bot_id": BOT}, "읽기가 옛 값을 보지 않는다"
            link = rig.connect(key)
            await link.answered()
    else:
        await rig.take_line()
        if spot is Spot.BEHIND:
            doing = rig.spawn(work())
            await until(lambda: rig.waiting() == 1, seconds=5)
            link = rig.connect(key)
            await until(lambda: rig.waiting() == 2 or link.writer.frames(), seconds=5)
        else:
            link = rig.connect(key)
            await until(lambda: rig.waiting() == 1, seconds=5)
            doing = rig.spawn(work())
            await until(lambda: rig.waiting() == 2, seconds=5)
        rig.leave_line()
        await until(lambda: reached(doing), seconds=5)
    await link.answered()
    return link, doing


def _refused(code: str) -> End:
    return End(code, [], False, False, 0)


def _closed(reason: str) -> End:
    return End(OK, [reason], False, False, 0)


@pytest.mark.parametrize(
    ("spot", "expected"),
    [
        (Spot.READ, _refused(INVALID)),
        (Spot.AUDIT, _closed("rotated")),
        (Spot.BEHIND, _refused(INVALID)),
        (Spot.AHEAD, _closed("rotated")),
        (Spot.SNAPSHOT, _refused(INVALID)),
    ],
    ids=["1", "2", "3", "4", "5"],
)
async def test_no_connection_of_the_old_key_stays_after_a_rotate(
    rig: ConnectRig, monkeypatch: pytest.MonkeyPatch, spot: Spot, expected: End
) -> None:
    old = await rig.live()
    link, rotating = await _overlap(
        rig, monkeypatch, spot, old, lambda: rig.manager.rotate_signal_key(BOT)
    )
    new = await asyncio.wait_for(rotating, 5)
    assert await link.end() == expected
    again = rig.connect(new)
    assert await again.end() == End(OK, [], True, True, 1)


@pytest.mark.parametrize(
    ("spot", "expected"),
    [
        (Spot.READ, _refused(NOT_RUNNING)),
        (Spot.AUDIT, _closed("deleted")),
        (Spot.BEHIND, _refused(NOT_RUNNING)),
        (Spot.AHEAD, _refused(NOT_RUNNING)),
    ],
    ids=["1", "2", "3", "4"],
)
async def test_no_channel_stays_on_a_bot_being_deleted(
    rig: ConnectRig, monkeypatch: pytest.MonkeyPatch, spot: Spot, expected: End
) -> None:
    key = await rig.live()
    await rig.seed(ORDER)
    rig.cancel_gate = asyncio.Event()
    link, deleting = await _overlap(
        rig,
        monkeypatch,
        spot,
        key,
        lambda: rig.manager.delete_bot(BOT),
        lambda _: rig.cancel_seen == [ORDER],
    )
    assert rig.manager.get_bot(BOT) is not None
    rig.cancel_gate.set()
    await asyncio.wait_for(deleting, 5)
    assert await link.end() == expected
    assert rig.manager.get_bot(BOT) is None


async def test_no_channel_stays_on_a_deleted_bot(
    rig: ConnectRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = await rig.live()
    link, deleting = await _overlap(
        rig, monkeypatch, Spot.AUDIT, key, lambda: rig.manager.delete_bot(BOT)
    )
    await asyncio.wait_for(deleting, 5)
    assert rig.manager.get_bot(BOT) is None
    assert await link.end() == End(OK, [], False, False, 0)


@pytest.mark.parametrize("again", [False, True], ids=["stopped", "restarted"])
@pytest.mark.parametrize(
    ("spot", "expected"),
    [
        (Spot.READ, _refused(NOT_RUNNING)),
        (Spot.AUDIT, _closed("bot_stopped")),
    ],
    ids=["1", "2"],
)
async def test_no_channel_stays_on_a_stopped_bot(
    rig: ConnectRig,
    monkeypatch: pytest.MonkeyPatch,
    spot: Spot,
    expected: End,
    again: bool,
) -> None:
    key = await rig.live()

    async def stop() -> None:
        await rig.manager.stop_bot(BOT)
        if again and spot is Spot.AUDIT:
            await rig.start()

    link, stopping = await _overlap(rig, monkeypatch, spot, key, stop)
    await asyncio.wait_for(stopping, 5)
    if again and spot is Spot.READ:
        await rig.start()
    assert await link.end() == expected


async def test_only_one_of_two_connections_is_accepted_and_audited(
    rig: ConnectRig,
) -> None:
    key = await rig.live()
    rig.audit.gate = gate = rig.gate()
    first = rig.connect(key)
    await until(gate.entered.is_set, seconds=5)
    second = rig.connect(key)
    await second.answered()
    gate.release.set()
    await first.answered()
    assert sorted([first.answer(), second.answer()]) == [BUSY, OK]
    assert await rig.audited() == 1
    await second.hang_up()
    await first.hang_up()
    assert not rig.channels.has_active_session(BOT)


async def test_a_connection_overlapping_the_shutdown_is_closed_as_draining(
    rig: ConnectRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = await rig.live()

    async def sweep() -> None:
        rig.channels.freeze()
        await rig.channels.close_all("draining")

    link, _ = await _overlap(rig, monkeypatch, Spot.AUDIT, key, sweep)
    assert await link.end() == _closed("draining")
    assert await rig.audited() == 1


async def test_a_connection_after_the_shutdown_began_is_refused_without_audit(
    rig: ConnectRig,
) -> None:
    key = await rig.live()
    rig.channels.freeze()
    link = rig.connect(key)
    assert await link.end() == _refused(FAILED)
    assert await rig.audited() == 0


async def test_a_failed_audit_refuses_the_connection_and_frees_the_slot(
    rig: ConnectRig,
) -> None:
    key = await rig.live()
    rig.audit.error = sqlite3.OperationalError("disk I/O error")
    failed = rig.connect(key)
    assert await failed.end() == _refused(FAILED)
    assert await rig.audited() == 0
    assert await rig.connect(key).end() == End(OK, [], True, True, 1)


async def test_a_cancelled_audit_frees_the_slot(rig: ConnectRig) -> None:
    key = await rig.live()
    rig.audit.gate = gate = rig.gate()
    link = rig.connect(key)
    await until(gate.entered.is_set, seconds=5)
    link.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(link.task, 5)
    assert link.writer.frames() == []
    assert not rig.channels.has_active_session(BOT)
    assert await rig.audited() == 0
    assert await rig.connect(key).end() == End(OK, [], True, True, 1)


async def test_a_connection_without_an_overlap_opens_and_delivers(
    rig: ConnectRig,
) -> None:
    key = await rig.live()
    link = rig.connect(key)
    assert await link.end() == End(OK, [], True, True, 1)
    assert await rig.audited() == 1
    assert not rig.channels.has_active_session(BOT)
