"""같은 멤버에 대한 상태 조작이 겹쳐도 차례로 부른 결과와 같은지.

실제 임시 ``Database``·``MemberService`` 를 쓴다. 겹침은 대기로 확정한다 — 두
호출이 모두 대상 멤버의 행을 읽은 뒤에야 둘 다 진행하고, 둘째 호출의 쓰기는
첫째 호출이 끝난 뒤에 한다(sleep·양보 횟수에 기대지 않는다).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from ante.core import Database
from ante.member.errors import MemberStateConflictError
from ante.member.models import MemberStatus, MemberType
from ante.member.service import MemberService

SELECT_SQL = "SELECT * FROM members WHERE member_id = ?"
WRITE_PREFIX = "UPDATE members SET"
TIMEOUT = 10.0
MASTER = "owner"
NEW_SCOPES = ["data:read"]

Op = Callable[[MemberService, str], Awaitable[Any]]

OPS: dict[str, Op] = {
    "op1": lambda s, m: s.suspend(m, suspended_by=MASTER),
    "op2": lambda s, m: s.reactivate(m, reactivated_by=MASTER),
    "op3": lambda s, m: s.revoke(m, revoked_by=MASTER),
    "op4": lambda s, m: s.rotate_token(m, rotated_by=MASTER),
    "op5": lambda s, m: s.update_scopes(m, NEW_SCOPES, updated_by=MASTER),
}
STARTS = (MemberStatus.ACTIVE, MemberStatus.SUSPENDED, MemberStatus.REVOKED)
CASES = [(start, a, b) for start in STARTS for a in OPS for b in OPS]
CASE_IDS = [f"s{i}-{a}-{b}" for i, (_, a, b) in enumerate(CASES)]


class _Bus:
    """발행된 이벤트를 (태스크, 타입 이름)으로 모은다."""

    def __init__(self) -> None:
        self.events: list[tuple[asyncio.Task[Any] | None, str]] = []

    async def publish(self, event: object) -> None:
        self.events.append((asyncio.current_task(), type(event).__name__))


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "overlap.db"))
    await database.connect()
    yield database
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(database.close(), timeout=5.0)


@pytest.fixture
def bus() -> _Bus:
    return _Bus()


@pytest.fixture
async def service(db, bus) -> MemberService:
    svc = MemberService(db, bus)  # type: ignore[arg-type]
    await svc.initialize()
    await svc.bootstrap_master(MASTER, "fake-pass-123", emoji="")
    return svc


async def _seed(service: MemberService, mid: str, start: MemberStatus) -> str:
    await service.register(
        mid, MemberType.AGENT, emoji="", scopes=["account:read"], registered_by=MASTER
    )
    if start == MemberStatus.SUSPENDED:
        await service.suspend(mid, suspended_by=MASTER)
    elif start == MemberStatus.REVOKED:
        await service.revoke(mid, revoked_by=MASTER)
    return mid


async def _row(service: MemberService, mid: str) -> tuple[Any, ...]:
    member = await service.get(mid)
    assert member is not None
    return (
        str(member.status),
        bool(member.token_hash),
        bool(member.revoked_at),
        tuple(member.scopes),
    )


def _result(value: Any, mid: str) -> Any:
    if isinstance(value, BaseException):
        return (
            type(value).__name__,
            getattr(value, "code", None),
            str(value).replace(mid, "<mid>"),
        )
    if isinstance(value, tuple):
        return ("ok", isinstance(value[1], str) and bool(value[1]))
    return ("ok",)


async def _serial(
    service: MemberService, bus: _Bus, mid: str, first: str, second: str
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in (first, second):
        before = len(bus.events)
        try:
            value: Any = await OPS[name](service, mid)
        except Exception as exc:
            value = exc
        events = tuple(event for _, event in bus.events[before:])
        out[name if name not in out else f"{name}#2"] = (_result(value, mid), events)
    return out


class _Overlap:
    """두 호출을 겹치게 하는 대기 — 실제 DB 메서드를 감싼다."""

    def __init__(self, db: Database, mid: str) -> None:
        self.db = db
        self.mid = mid
        self.reads = 0
        self.both_read = asyncio.Event()
        self.first_done = asyncio.Event()
        self.first_task: asyncio.Task[Any] | None = None
        self.second_task: asyncio.Task[Any] | None = None
        self.lost = False
        self.committed: str | None = None
        self.reread: list[str | None] = []
        self._fetch_one = db.fetch_one
        self._execute = db.execute
        self._execute_fetch_one = db.execute_fetch_one

    def install(self) -> None:
        self.db.fetch_one = self.fetch_one  # type: ignore[method-assign]
        self.db.execute = self.execute  # type: ignore[method-assign]
        self.db.execute_fetch_one = self.execute_fetch_one  # type: ignore[method-assign]

    def uninstall(self) -> None:
        for name in ("fetch_one", "execute", "execute_fetch_one"):
            self.db.__dict__.pop(name, None)

    async def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        row = await self._fetch_one(sql, params)
        if sql != SELECT_SQL or params != (self.mid,):
            return row
        if not self.both_read.is_set():
            self.reads += 1
            if self.reads >= 2:
                self.both_read.set()
            await self.both_read.wait()
        elif self.lost and asyncio.current_task() is self.second_task:
            self.reread.append(row["status"] if row else None)
        return row

    async def _gate(self, sql: str) -> bool:
        if not " ".join(sql.split()).startswith(WRITE_PREFIX):
            return False
        if asyncio.current_task() is self.second_task:
            await self.first_done.wait()
        return True

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        await self._gate(sql)
        await self._execute(sql, params)

    async def execute_fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        write = await self._gate(sql)
        row = await self._execute_fetch_one(sql, params)
        if write and row is None and asyncio.current_task() is self.second_task:
            self.lost = True
        return row

    async def run(
        self,
        first: Callable[[], Awaitable[Any]],
        second: Callable[[], Awaitable[Any]],
    ) -> tuple[Any, Any]:
        async def run_first() -> Any:
            try:
                return await first()
            finally:
                row = await self._fetch_one(SELECT_SQL, (self.mid,))
                self.committed = row["status"] if row else None
                self.first_done.set()

        self.first_task = asyncio.create_task(run_first())
        self.second_task = asyncio.create_task(second())
        self.install()
        try:
            results = await asyncio.wait_for(
                asyncio.gather(
                    self.first_task, self.second_task, return_exceptions=True
                ),
                timeout=TIMEOUT,
            )
        finally:
            self.uninstall()
        return results[0], results[1]


async def _run_case(
    service: MemberService,
    bus: _Bus,
    tag: str,
    start: MemberStatus,
    a: str,
    b: str,
) -> dict[str, Any]:
    ab = await _seed(service, f"{tag}-ab", start)
    serial_ab = await _serial(service, bus, ab, a, b)
    serial_ab_row = await _row(service, ab)

    ba = await _seed(service, f"{tag}-ba", start)
    serial_ba = await _serial(service, bus, ba, b, a)
    serial_ba_row = await _row(service, ba)

    ov = await _seed(service, f"{tag}-ov", start)
    harness = _Overlap(service._db, ov)
    before = len(bus.events)
    results = await harness.run(
        lambda: OPS[a](service, ov), lambda: OPS[b](service, ov)
    )
    published = bus.events[before:]
    overlap: dict[str, Any] = {}
    for task, value, name in (
        (harness.first_task, results[0], a),
        (harness.second_task, results[1], b),
    ):
        events = tuple(event for owner, event in published if owner is task)
        key = name if name not in overlap else f"{name}#2"
        overlap[key] = (_result(value, ov), events)
    return {
        "overlap": (overlap, await _row(service, ov)),
        "serial": ((serial_ab, serial_ab_row), (serial_ba, serial_ba_row)),
        "reads": harness.reads,
        "lost": harness.lost,
        "loser": overlap[b if a != b else f"{b}#2"][0],
        "committed": harness.committed,
        "reread": harness.reread,
    }


def _check_case(case: dict[str, Any]) -> None:
    assert case["reads"] == 2
    candidates = list(case["serial"])
    assert case["overlap"] in candidates, (case["overlap"], candidates)
    for result, events in case["overlap"][0].values():
        if result[0] != "ok":
            assert events == ()
    if case["lost"]:
        assert case["loser"][0] == MemberStateConflictError.__name__
        assert case["loser"][1] == "MEMBER_STATE_CONFLICT"
        assert case["reread"] == [case["committed"]]


def test_cases_cover_every_start_and_ordered_pair():
    """매개변수가 시작 상태와 조작의 순서쌍 전부다(공허 통과 방어)."""
    assert len(CASES) == len(STARTS) * len(OPS) * len(OPS) == 75
    assert len(set(CASE_IDS)) == len(CASES)
    assert set(STARTS) == set(MemberStatus)


@pytest.mark.parametrize(("start", "a", "b"), CASES, ids=CASE_IDS)
async def test_overlapping_operations_match_a_serial_order(service, bus, start, a, b):
    """겹친 두 조작의 결과·문구·이벤트·남은 행이 차례로 부른 결과의 하나와 같다."""
    case = await _run_case(service, bus, "c", start, a, b)
    _check_case(case)


async def test_losing_write_is_observed_and_rejected_on_the_latest_state(service, bus):
    """진 쓰기가 관측되고, 진 쪽은 이긴 쪽이 쓴 상태를 다시 읽어 상태 충돌로 끝난다."""
    lost = 0
    for n, (start, a, b) in enumerate(CASES):
        case = await _run_case(service, bus, f"k{n}", start, a, b)
        _check_case(case)
        lost += case["lost"]
    assert lost >= 1


class _Counting:
    """실제 DB 의 읽기·쓰기 호출 수를 센다."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.reads = 0
        self.writes = 0
        self._orig = {
            name: getattr(db, name)
            for name in ("fetch_one", "fetch_all", "execute", "execute_fetch_one")
        }

    def __enter__(self) -> _Counting:
        def wrap(name: str, kind: str) -> Callable[..., Awaitable[Any]]:
            async def call(*args: Any, **kwargs: Any) -> Any:
                setattr(self, kind, getattr(self, kind) + 1)
                return await self._orig[name](*args, **kwargs)

            return call

        self.db.fetch_one = wrap("fetch_one", "reads")  # type: ignore[method-assign]
        self.db.fetch_all = wrap("fetch_all", "reads")  # type: ignore[method-assign]
        self.db.execute = wrap("execute", "writes")  # type: ignore[method-assign]
        self.db.execute_fetch_one = wrap("execute_fetch_one", "writes")  # type: ignore[method-assign]
        return self

    def __exit__(self, *exc: object) -> None:
        for name in self._orig:
            self.db.__dict__.pop(name, None)


@pytest.mark.parametrize(
    ("start", "op", "row", "events"),
    [
        (
            MemberStatus.ACTIVE,
            "op1",
            ("suspended", True, False, ("account:read",)),
            ("MemberSuspendedEvent", "NotificationEvent"),
        ),
        (
            MemberStatus.SUSPENDED,
            "op2",
            ("active", True, False, ("account:read",)),
            ("MemberReactivatedEvent",),
        ),
        (
            MemberStatus.ACTIVE,
            "op3",
            ("revoked", False, True, ("account:read",)),
            ("MemberRevokedEvent", "NotificationEvent"),
        ),
        (
            MemberStatus.SUSPENDED,
            "op3",
            ("revoked", False, True, ("account:read",)),
            ("MemberRevokedEvent", "NotificationEvent"),
        ),
        (
            MemberStatus.ACTIVE,
            "op4",
            ("active", True, False, ("account:read",)),
            ("MemberTokenRotatedEvent",),
        ),
        (
            MemberStatus.ACTIVE,
            "op5",
            ("active", True, False, ("data:read",)),
            (),
        ),
    ],
)
async def test_single_allowed_operation_reads_twice_and_writes_once(
    service, bus, start, op, row, events
):
    """겹치지 않는 허용 조작은 읽기 둘(호출자·대상)과 쓰기 하나로 끝난다."""
    mid = await _seed(service, "one", start)
    before = len(bus.events)
    with _Counting(service._db) as counting:
        await OPS[op](service, mid)
    assert (counting.reads, counting.writes) == (2, 1)
    assert await _row(service, mid) == row
    assert tuple(event for _, event in bus.events[before:]) == events


_REJECTED = [
    (MemberStatus.ACTIVE, "op2", "active", "reactivate"),
    (MemberStatus.SUSPENDED, "op1", "suspended", "suspend"),
    (MemberStatus.REVOKED, "op1", "revoked", "suspend"),
    (MemberStatus.REVOKED, "op2", "revoked", "reactivate"),
    (MemberStatus.REVOKED, "op3", "revoked", "revoke"),
    (MemberStatus.SUSPENDED, "op4", "suspended", "rotate_token"),
    (MemberStatus.REVOKED, "op4", "revoked", "rotate_token"),
    (MemberStatus.SUSPENDED, "op5", "suspended", "update_scopes"),
    (MemberStatus.REVOKED, "op5", "revoked", "update_scopes"),
]


@pytest.mark.parametrize(("start", "op", "current", "action"), _REJECTED)
async def test_single_rejected_operation_keeps_message_and_does_not_write(
    service, bus, start, op, current, action
):
    """겹치지 않는 거부는 문구가 그대로이고 쓰기와 이벤트가 없다."""
    mid = await _seed(service, "one", start)
    row = await _row(service, mid)
    before = len(bus.events)
    with _Counting(service._db) as counting:
        with pytest.raises(MemberStateConflictError) as caught:
            await OPS[op](service, mid)
    assert str(caught.value) == (
        f"멤버 'one' 상태 '{current}' 에서 '{action}' 작업을 수행할 수 없습니다."
    )
    assert caught.value.code == "MEMBER_STATE_CONFLICT"
    assert (counting.reads, counting.writes) == (2, 0)
    assert await _row(service, mid) == row
    assert bus.events[before:] == []


@pytest.mark.parametrize("op", sorted(OPS))
async def test_missing_member_is_still_not_found(service, op):
    """없는 멤버는 지금처럼 멤버 없음으로 끝나고 쓰지 않는다."""
    from ante.member.errors import MemberNotFoundError

    with _Counting(service._db) as counting:
        with pytest.raises(MemberNotFoundError):
            await OPS[op](service, "ghost")
    assert (counting.reads, counting.writes) == (2, 0)


async def test_losing_token_rotation_returns_nothing_and_keeps_member(service, caplog):
    """조건이 맞지 않은 재발급은 없음을 돌려주고 멤버 객체·로그를 남기지 않는다."""
    mid = await _seed(service, "one", MemberStatus.ACTIVE)
    member = await service.get(mid)
    assert member is not None
    await service.suspend(mid, suspended_by=MASTER)
    snapshot = (member.status, member.token_hash, member.token_expires_at)
    stored = await service.get(mid)
    assert stored is not None
    with caplog.at_level(logging.INFO, logger="ante.member.token_manager"):
        result = await service._token_manager.rotate_token(member, MASTER)
    assert result is None
    assert (member.status, member.token_hash, member.token_expires_at) == snapshot
    after = await service.get(mid)
    assert after is not None
    assert after.token_hash == stored.token_hash
    assert "토큰 재발급" not in caplog.text
