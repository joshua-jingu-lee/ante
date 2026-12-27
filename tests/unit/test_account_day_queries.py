"""날짜를 받는 조회가 계좌의 하루를 쓴다 (#3916).

스펙: ``docs/specs/cli/03-commands.md`` 의 ``trade list``, ``treasury snapshot``,
``broker order-history``. CLI는 실제 DB와 실제 서비스 위에서 돌고 인증만 가짜다. 서버는
띄우지 않는다 — 켜져 있는 칸은 실제 핸들러의 응답을 클라이언트의 자리에 잇는다. 표준
오류의 경고를 보는 칸만 별도의 프로세스이고, 그 프로세스는 스스로 끝나는 기한을 둔다.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from click.testing import Result

from ante.account.presets import BROKER_PRESETS
from ante.account.service import AccountService
from ante.contracts.ipc_client_errors import IPCServerNotRunningError
from ante.core import clock
from ante.core.database import Database
from ante.ipc.exceptions import IPCTimeoutError
from ante.treasury.treasury import Treasury
from tests.conftest import ManualClock
from tests.unit._account_day import BROKEN, NEW_YORK, SEOUL, load
from tests.unit._account_day_totals import (
    AUCKLAND,
    Sale,
    add_account,
    ante,
    config_dir,
    opened,
    seeded,
    sell,
    snapshots,
)
from tests.unit.ipc.test_broker_commands import _Harness
from tests.unit.kis_query_matrix import _adapter

NOON = datetime(2026, 11, 27, 12, tzinfo=UTC)
"뉴욕은 27일 아침, 서울은 27일 밤, 오클랜드는 28일 새벽이다."
TODAY = {"seoul": "2026-11-27", "nyc": "2026-11-27", "auck": "2026-11-28"}
EARLY = datetime(2026, 11, 27, 2, tzinfo=UTC)
"뉴욕은 26일 밤이고 서울과 오클랜드는 27일이다."
TICK = timedelta(microseconds=1)
PLANTED = "planted-us"
OPTIONS = {"seoul": SEOUL, "nyc": NEW_YORK, "auck": AUCKLAND}
INVALID = "INVALID_DATE_RANGE"


@pytest.fixture(autouse=True)
def planted(monkeypatch: pytest.MonkeyPatch) -> None:
    preset = dataclasses.replace(
        BROKER_PRESETS["kis-domestic"],
        exchange="US",
        currency="USD",
        timezone=NEW_YORK,
        required_credentials=[],
    )
    monkeypatch.setitem(BROKER_PRESETS, PLANTED, preset)


async def seed_accounts(db: Database) -> None:
    for name, zone in OPTIONS.items():
        await add_account(db, name, "test", zone)
    await add_account(db, "usa", PLANTED, SEOUL)
    await add_account(db, "usa-gone", PLANTED, SEOUL, deleted=True)
    await add_account(db, "gone", "kis-domestic", NEW_YORK, deleted=True)


ZONES = {
    **OPTIONS,
    "usa": NEW_YORK,
    "usa-gone": NEW_YORK,
    "gone": SEOUL,
    "nowhere": SEOUL,
}
"계좌마다 기대하는 하루의 시간대. ``nowhere`` 는 없는 계좌다."


def today_of(name: str, at: datetime) -> date:
    return at.astimezone(ZoneInfo(ZONES[name])).date()


@pytest.fixture
def where(tmp_path: Path) -> Path:
    return seeded(tmp_path, seed_accounts)


def body(result: Result) -> Any:
    assert result.exit_code == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)["data"]


def error(result: Result) -> tuple[str, str]:
    assert result.exit_code == 1, (result.stdout, result.stderr)
    found = json.loads(result.stdout)
    return found["code"], found["message"]


def late(start: Any, end: Any, first: str, last: str) -> tuple[str, str]:
    return INVALID, f"{first}({start})이(가) {last}({end}) 이후입니다."


# ── 거래 목록 ──


def test_the_limit_is_applied_after_the_days(tmp_path: Path) -> None:
    async def seed(db: Database) -> None:
        await seed_accounts(db)
        await sell(db, [Sale("2026-11-27T04:30:00+00:00", "nyc") for _ in range(3)])
        await sell(db, [Sale("2026-11-27T05:00:00+00:00", "nyc") for _ in range(9)])
        await sell(db, [Sale("2026-11-26T15:00:00+00:00", "seoul") for _ in range(9)])

    where = seeded(tmp_path, seed)
    asked = ("trade", "list", "--to", "2026-11-26", "--limit", "4")
    trades = body(ante(where, *asked))["trades"]
    assert [t["account_id"] for t in trades] == ["nyc"] * 3


@pytest.mark.parametrize("name", [*OPTIONS, None])
def test_the_edges_of_the_dates(tmp_path: Path, name: str | None) -> None:
    """첫날의 자정만 UTC로 적을 수 없는 시간대가 있다. 뉴욕은 적을 수 있다."""

    async def seed(db: Database) -> None:
        await seed_accounts(db)
        for holder in OPTIONS:
            await sell(db, [Sale("2026-11-27T03:00:00+00:00", holder)])
            await sell(db, [Sale(None, holder)])

    where = seeded(tmp_path, seed)
    chosen = ["--account", name] if name else []
    whole = 1 if name else len(OPTIONS)
    for args, count in (
        ((), 2 * whole),
        (("--from", "9999-12-31"), 0),
        (("--to", "9999-12-31"), whole),
        (("--to", "0001-01-01"), 0),
        (("--from", "2000-01-01", "--to", "9999-12-31"), whole),
    ):
        found = body(ante(where, "trade", "list", *chosen, *args))["trades"]
        assert len(found) == count, args
    first = ante(where, "trade", "list", *chosen, "--from", "0001-01-01")
    if name == "nyc":
        assert len(body(first)["trades"]) == 1
    else:
        assert error(first) == ("EXECUTION_ERROR", "date value out of range")


# ── 비어 있는 쪽을 채우는 오늘 ──


async def seed_snapshots(db: Database) -> None:
    await seed_accounts(db)
    days = ("2026-10-28", "2026-10-29", "2026-11-27", "2026-11-28")
    for name in OPTIONS:
        await snapshots(db, name, *(d for d in days if d <= TODAY[name]))


@pytest.mark.parametrize("manual_clock", [NOON], indirect=True)
class TestTheLatestRowIsNotLost:
    def test_the_account_ahead_of_korea(
        self, tmp_path: Path, manual_clock: Any
    ) -> None:
        where = seeded(tmp_path, seed_snapshots)
        chosen = ("--account", "auck", "--from", "2026-11-01")
        rows = body(ante(where, "treasury", "snapshot", *chosen))["snapshots"]
        assert [r["snapshot_date"] for r in rows] == ["2026-11-27", "2026-11-28"]
        shown = body(ante(where, "treasury", "portfolio", "history", *chosen[:2]))
        assert (shown["start_date"], shown["end_date"]) == ("2026-10-29", "2026-11-28")
        assert [r["date"] for r in shown["data"]] == [
            "2026-10-29",
            "2026-11-27",
            "2026-11-28",
        ]

    def test_the_accounts_together(self, tmp_path: Path, manual_clock: Any) -> None:
        """끝은 가장 늦은 오늘이고 시작은 그 30일 앞이다."""
        where = seeded(tmp_path, seed_snapshots)
        shown = body(ante(where, "treasury", "portfolio", "history"))
        assert (shown["start_date"], shown["end_date"]) == ("2026-10-29", "2026-11-28")
        rows = [(r["date"], r["currency"], r["total_asset"]) for r in shown["data"]]
        # 달러의 계좌는 뉴욕과 오클랜드의 둘이고, 28일은 오클랜드의 오늘이다
        assert rows == [
            ("2026-10-29", "KRW", 1029.0),
            ("2026-10-29", "USD", 2058.0),
            ("2026-11-27", "KRW", 1027.0),
            ("2026-11-27", "USD", 2054.0),
            ("2026-11-28", "USD", 1028.0),
        ]

    def test_no_account_is_korean(self, tmp_path: Path, manual_clock: Any) -> None:
        async def nothing(db: Database) -> None:
            return None

        where = seeded(tmp_path, nothing)
        shown = body(ante(where, "treasury", "portfolio", "history"))
        assert (shown["start_date"], shown["end_date"]) == ("2026-10-28", "2026-11-27")


@pytest.mark.parametrize("at", [NOON, EARLY], ids=["noon", "early"])
@pytest.mark.parametrize("name", ["seoul", "nyc", "auck", "usa", "usa-gone", "gone"])
def test_the_check_of_the_snapshots_uses_the_day_of_the_account(
    where: Path, monkeypatch: pytest.MonkeyPatch, name: str, at: datetime
) -> None:
    asked = spied_snapshots(monkeypatch)
    today, chosen = today_of(name, at), ("--account", name)
    after, first = today + timedelta(days=1), today - timedelta(days=30)
    before = first - timedelta(days=1)
    with clock.use_clock(ManualClock(at)):
        for command in (("snapshot",), ("portfolio", "history")):
            body(ante(where, "treasury", *command, *chosen, "--from", f"{today}"))
            assert asked == [(f"{today}", f"{today}")]
            asked.clear()
            found = ante(where, "treasury", *command, *chosen, "--from", f"{after}")
            assert error(found) == late(after, today, "시작일", "기본 종료일")
        history = ("treasury", "portfolio", "history", *chosen)
        body(ante(where, *history, "--to", f"{first}"))
        assert asked == [(f"{first}", f"{first}")]
        asked.clear()
        found = ante(where, *history, "--to", f"{before}")
        assert error(found) == late(first, before, "기본 시작일", "종료일")
    assert asked == []


def spied_snapshots(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """읽은 기간을 적고 실제로 읽는다."""
    asked: list[tuple[str, str]] = []
    real = Treasury.get_snapshots

    async def get_snapshots(self: Treasury, start: str, end: str) -> Any:
        asked.append((start, end))
        return await real(self, start, end)

    monkeypatch.setattr(Treasury, "get_snapshots", get_snapshots)
    return asked


# ── 주문 이력의 검사 ──

HISTORY = ("broker", "order-history")


class Broker:
    """가짜 어댑터와, 서버의 자리(꺼짐, 실제 핸들러의 응답, 답이 없음)."""

    def __init__(self, where: Path, server: str) -> None:
        self.where, self.server = where, server
        self.asked: list[dict[str, Any]] = []
        self.taken: list[str] = []
        self.sent: list[tuple[Any, Any]] = []
        self.opened = self.closed = 0

    async def _send(
        self, _: Any, command: str, args: dict[str, Any], actor: str
    ) -> dict[str, Any]:
        self.asked.append(args)
        if self.server == "silent":
            raise IPCTimeoutError("silent")
        harness = _Harness()
        harness.broker.get_order_history = AsyncMock(side_effect=self._orders)
        harness.account.get_broker = AsyncMock(side_effect=self._handler_broker)
        self._harness = harness
        async with opened(self.where / "db" / "ante.db") as db:
            harness.account.day_zone = (await load(db)).day_zone
            return await harness.send(command, args, actor=actor)

    async def _handler_broker(self, account_id: str) -> Any:
        self.taken.append(account_id)
        return self._harness.broker

    async def _orders(self, start: Any, end: Any) -> list[Any]:
        self.sent.append((start, end))
        return []

    async def _get_broker(self, account_id: str) -> Any:
        self.taken.append(account_id)
        adapter = MagicMock(connect=AsyncMock(), disconnect=AsyncMock())
        adapter.get_order_history = AsyncMock(side_effect=self._orders)
        return adapter

    async def _down(self, command: str, args: dict[str, Any], **_: Any) -> Any:
        self.asked.append(args)
        raise IPCServerNotRunningError("down")

    @contextlib.contextmanager
    def _counted(self) -> Iterator[None]:
        connect, close = Database.connect, Database.close

        async def opening(db: Database) -> None:
            await connect(db)
            self.opened += 1

        async def closing(db: Database) -> None:
            await close(db)
            self.closed += 1

        with (
            patch.object(Database, "connect", opening),
            patch.object(Database, "close", closing),
        ):
            yield

    def ask(self, name: str, *args: str, mode: str = "json") -> Result:
        async def get_broker(_: AccountService, account_id: str) -> Any:
            return await self._get_broker(account_id)

        async def send(client: Any, *given: Any) -> Any:
            return await self._send(client, *given)

        place = (
            patch("ante.cli.commands.ipc_helpers.ipc_send", new=self._down)
            if self.server == "down"
            else patch("ante.cli.commands.ipc_helpers.IPCClient.send", new=send)
        )
        with place, patch.object(AccountService, "get_broker", get_broker):
            with self._counted():
                chosen = ("--account", name, *args)
                return ante(self.where, *HISTORY, *chosen, mode=mode)


@pytest.mark.parametrize("at", [NOON, EARLY], ids=["noon", "early"])
@pytest.mark.parametrize("name", [name for name in ZONES if name != "nowhere"])
@pytest.mark.parametrize("server", ["on", "down"])
def test_the_check_of_the_orders_uses_the_day_of_the_account(
    where: Path, server: str, name: str, at: datetime
) -> None:
    """서버의 핸들러와, 꺼졌을 때의 직접 연결. 거부할 때 증권사를 얻지 않는다.

    삭제한 계좌도 자기 하루다. 있는 계좌의 거부의 코드는 언제나 같다(``late``).
    """
    broker = Broker(where, server)
    today = today_of(name, at)
    first = today - timedelta(days=7)
    after, before = today + timedelta(days=1), first - timedelta(days=1)
    with clock.use_clock(ManualClock(at)):
        refused = broker.ask(name, "--from", f"{after}")
        assert error(refused) == late(after, today, "조회 시작일", "기본 조회 종료일")
        refused = broker.ask(name, "--to", f"{before}")
        assert error(refused) == late(first, before, "기본 조회 시작일", "조회 종료일")
        assert (broker.taken, broker.sent) == ([], [])
        body(broker.ask(name, "--from", f"{today}"))
        body(broker.ask(name, "--to", f"{first}"))
        body(broker.ask(name))
    assert broker.taken == [name] * 3
    assert broker.sent == [
        (f"{today:%Y%m%d}", None),
        (None, f"{first:%Y%m%d}"),
        (None, None),
    ]
    assert broker.opened == broker.closed


@pytest.mark.parametrize(
    "at", [NOON.replace(hour=15) - TICK, NOON.replace(hour=15)], ids=["27th", "28th"]
)
async def test_the_default_days_of_the_domestic_adapter_are_korean(
    at: datetime,
) -> None:
    """한국의 자정 앞뒤에서 증권사에 보내는 두 날짜."""
    adapter = _adapter()
    asked = AsyncMock(return_value=[])
    adapter._request_paginated = asked  # type: ignore[method-assign]
    with clock.use_clock(ManualClock(at)):
        await adapter.get_order_history()
    params = asked.await_args.args[3]
    expected = ("20261120", "20261127") if at.hour == 14 else ("20261121", "20261128")
    assert (params["INQR_STRT_DT"], params["INQR_END_DT"]) == expected


# ── 국내에서 바뀌는 것의 짝 ──


def files(where: Path) -> list[str]:
    return sorted(p.name for p in (where / "db").iterdir())


@pytest.mark.parametrize("manual_clock", [NOON], indirect=True)
class TestWhatChangesInKorea:
    @pytest.mark.parametrize(
        "args",
        [
            ("snapshot", "--from", "2026-11-28"),
            ("portfolio", "history", "--from", "2026-11-28"),
            ("portfolio", "history", "--to", "2026-10-27"),
        ],
        ids=" ".join,
    )
    def test_a_missing_account_is_refused_first(
        self, where: Path, manual_clock: Any, args: tuple[str, ...]
    ) -> None:
        """전에는 ``INVALID_DATE_RANGE`` 였다. 종료 코드는 둘 다 1이다."""
        asked = ("treasury", *args, "--account", "nowhere")
        message = "계좌를 찾을 수 없습니다: nowhere"
        assert error(ante(where, *asked)) == ("ACCOUNT_NOT_FOUND", message)
        shown = ante(where, *asked, mode="text")
        assert (shown.exit_code, shown.stdout) == (1, "")
        assert shown.stderr == f"Error: ACCOUNT_NOT_FOUND: {message}\n"

    @pytest.mark.parametrize("name", ["seoul", "nowhere"])
    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (
                ("snapshot", "--from", "2026-02-01", "--to", "2026-01-01"),
                "시작일(2026-02-01)이(가) 종료일(2026-01-01) 이후입니다.",
            ),
            (
                ("snapshot", "--to", "1999-12-31"),
                "기본 시작일(2000-01-01)이(가) 종료일(1999-12-31) 이후입니다.",
            ),
            (
                ("portfolio", "history", "--from", "2026-02-01", "--to", "2026-01-01"),
                "시작일(2026-02-01)이(가) 종료일(2026-01-01) 이후입니다.",
            ),
        ],
    )
    def test_a_range_that_needs_no_today_is_refused_before_the_database(
        self,
        tmp_path: Path,
        manual_clock: Any,
        name: str,
        args: tuple[str, ...],
        message: str,
    ) -> None:
        where = config_dir(tmp_path)
        found = ante(where, "treasury", *args, "--account", name)
        assert error(found) == (INVALID, message)
        assert files(where) == []

    @pytest.mark.parametrize("mode", ["json", "text"])
    @pytest.mark.parametrize("server", ["on", "down"])
    @pytest.mark.parametrize("name", ["seoul", "gone"])
    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (
                ("--from", "2026-11-28"),
                "조회 시작일(2026-11-28)이(가) "
                "기본 조회 종료일(2026-11-27) 이후입니다.",
            ),
            (
                ("--to", "2026-11-19"),
                "기본 조회 시작일(2026-11-20)이(가) "
                "조회 종료일(2026-11-19) 이후입니다.",
            ),
        ],
        ids=["from", "to"],
    )
    def test_the_refusal_of_the_orders_has_the_same_bytes(
        self,
        where: Path,
        manual_clock: Any,
        args: tuple[str, ...],
        message: str,
        name: str,
        server: str,
        mode: str,
    ) -> None:
        """거부하는 쪽만 옮겨 갔다. 출력은 CLI가 거부하던 때와 같다."""
        broker = Broker(where, server)
        found = broker.ask(name, *args, mode=mode)
        said = {"status": "error", "code": INVALID, "message": message}
        assert (found.exit_code, found.stdout, found.stderr) == (
            (1, json.dumps(said) + "\n", "")
            if mode == "json"
            else (1, "", f"Error: {INVALID}: {message}\n")
        )
        assert len(broker.asked) == 1
        assert broker.taken == []
        assert broker.opened == broker.closed == 1

    @pytest.mark.parametrize("server", ["on", "down"])
    @pytest.mark.parametrize("args", [("--from", "2026-11-28"), ("--to", "2026-11-19")])
    def test_one_sided_orders_of_a_missing_account_are_not_found(
        self, where: Path, manual_clock: Any, server: str, args: tuple[str, ...]
    ) -> None:
        """전에는 한국의 오늘로 채운 ``INVALID_DATE_RANGE`` 였다 (#3953)."""
        broker = Broker(where, server)
        message = "계좌를 찾을 수 없습니다: nowhere"
        assert error(broker.ask("nowhere", *args)) == ("ACCOUNT_NOT_FOUND", message)
        shown = broker.ask("nowhere", *args, mode="text")
        assert (shown.exit_code, shown.stdout) == (1, "")
        assert shown.stderr == f"Error: ACCOUNT_NOT_FOUND: {message}\n"
        assert broker.taken == []

    def test_a_silent_server_is_a_timeout(self, where: Path, manual_clock: Any) -> None:
        found = Broker(where, "silent").ask("seoul", "--from", "2026-11-28")
        assert error(found) == ("IPC_TIMEOUT", "서버 응답 시간 초과")

    @pytest.mark.parametrize("server", ["on", "down"])
    def test_orders_with_both_dates_reach_nothing(
        self, tmp_path: Path, manual_clock: Any, server: str
    ) -> None:
        broker = Broker(config_dir(tmp_path), server)
        found = broker.ask("seoul", "--from", "2026-02-01", "--to", "2026-01-01")
        assert error(found) == late("2026-02-01", "2026-01-01", *DATES)
        assert (broker.asked, broker.taken, broker.opened) == ([], [], 0)
        assert files(broker.where) == []

    def test_orders_make_the_missing_database(
        self, tmp_path: Path, manual_clock: Any
    ) -> None:
        broker = Broker(config_dir(tmp_path), "down")
        found = error(broker.ask("seoul", "--from", "2026-11-28"))
        assert found[0] == "ACCOUNT_NOT_FOUND"
        assert "ante.db" in files(broker.where)

    @pytest.mark.parametrize(
        "args",
        [
            ("treasury", "snapshot", "--account", "seoul"),
            ("treasury", "portfolio", "history", "--account", "seoul"),
            ("treasury", "portfolio", "history"),
            (*HISTORY, "--account", "seoul"),
        ],
        ids=" ".join,
    )
    def test_a_database_that_cannot_be_opened_comes_first(
        self, tmp_path: Path, manual_clock: Any, args: tuple[str, ...]
    ) -> None:
        """전에는 DB를 열지 않고 ``INVALID_DATE_RANGE`` 로 거부했다."""
        where = config_dir(tmp_path)
        (where / "db" / "ante.db").mkdir()
        down = AsyncMock(side_effect=IPCServerNotRunningError("down"))
        with patch("ante.cli.commands.ipc_helpers.ipc_send", new=down):
            found = ante(where, *args, "--from", "2026-11-28")
        assert error(found) == ("EXECUTION_ERROR", "unable to open database file")

    @pytest.mark.parametrize("mode", ["json", "text"])
    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (
                ("snapshot", "--account", "seoul", "--from", "2026-11-28"),
                "시작일(2026-11-28)이(가) 기본 종료일(2026-11-27) 이후입니다.",
            ),
            (
                ("portfolio", "history", "--account", "seoul", "--to", "2026-10-27"),
                "기본 시작일(2026-10-28)이(가) 종료일(2026-10-27) 이후입니다.",
            ),
            (
                ("portfolio", "history", "--from", "2026-11-29"),
                "시작일(2026-11-29)이(가) 기본 종료일(2026-11-28) 이후입니다.",
            ),
        ],
        ids=["snapshot", "history", "all"],
    )
    def test_the_refusal_of_the_snapshots_has_the_same_bytes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        manual_clock: Any,
        args: tuple[str, ...],
        message: str,
        mode: str,
    ) -> None:
        """코드와 문구는 전과 같고, 스냅샷을 읽지 않고 저장된 행도 그대로다."""
        where = seeded(tmp_path, seed_snapshots)
        kept = stored_snapshots(where)
        asked = spied_snapshots(monkeypatch)
        found = ante(where, "treasury", *args, mode=mode)
        said = {"status": "error", "code": INVALID, "message": message}
        assert (found.exit_code, found.stdout, found.stderr) == (
            (1, json.dumps(said) + "\n", "")
            if mode == "json"
            else (1, "", f"Error: {INVALID}: {message}\n")
        )
        assert asked == []
        assert stored_snapshots(where) == kept
        assert len(kept) == 10


DATES = ("조회 시작일", "조회 종료일")


def stored_snapshots(where: Path) -> list[Any]:
    out: list[Any] = []

    async def read(db: Database) -> None:
        out.extend(await db.fetch_all("SELECT * FROM treasury_daily_snapshots"))

    seeded(where, read)
    return out


@pytest.mark.parametrize("command", [("trade", "list"), ("report", "performance")])
def test_the_help_does_not_say_korean_time(
    tmp_path: Path, command: tuple[str, ...]
) -> None:
    shown = ante(tmp_path, *command, "--help")
    assert shown.exit_code == 0
    assert "KST" not in shown.stdout
    assert "계좌의 시간대" in shown.stdout


# ── 표준 오류의 경고: 로그의 처리기가 없는 별도의 프로세스 ──

ALONE = """
import faulthandler, sys
from datetime import UTC, datetime
from unittest.mock import patch

faulthandler.dump_traceback_later(60, exit=True)

from ante.account.service import AccountService
from ante.cli.main import cli
from ante.core import clock
from ante.member.models import Member, MemberRole, MemberType


class Fixed:
    def now(self, tz):
        return datetime(2026, 11, 27, 12, tzinfo=UTC).astimezone(tz)

    def monotonic(self):
        return 1000.0


async def get_broker(self, account_id):
    raise AssertionError("the broker is not reached")


def member(ctx):
    ctx.ensure_object(dict)
    ctx.obj["member"] = Member(
        member_id="m", type=MemberType.HUMAN, role=MemberRole.MASTER,
        org="default", name="m", status="active", scopes=[],
    )


AccountService.get_broker = get_broker
with (
    clock.use_clock(Fixed()),
    patch("ante.cli.main.authenticate_member", side_effect=member),
    patch("ante.cli.middleware._run_authenticate"),
):
    cli.main(args=sys.argv[1:], standalone_mode=True)
"""


def alone(where: Path, *args: str) -> tuple[int, str, list[str]]:
    """별도의 프로세스에서 CLI를 부른다. (종료 코드, 표준 출력, 표준 오류의 줄)."""
    for name in ("system.toml", "secrets.env"):
        (where / name).touch()
    done = subprocess.run(
        [sys.executable, "-c", ALONE, "--config-dir", str(where), *args],
        capture_output=True,
        text=True,
        timeout=90,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        stdin=subprocess.DEVNULL,
    )
    return done.returncode, done.stdout, done.stderr.splitlines()


TRADE_ID = "00000000-0000-4000-9000-000000000001"
TRADES = """{
  "status": "ok",
  "message": "",
  "data": {
    "trades": [
      {
        "trade_id": "00000000-0000-4000-9000-000000000001",
        "bot_id": "bot-1",
        "strategy_id": "s1",
        "symbol": "000001",
        "side": "sell",
        "quantity": 1.0,
        "price": 1000.0,
        "status": "filled",
        "timestamp": "2026-11-26 15:00:00+00:00",
        "account_id": "lost",
        "currency": "KRW"
      }
    ]
  }
}
"""
PERFORMANCE = (
    "        date | realized_pnl |  trade_count |     win_rate\n"
    "---------------------------------------------------------\n"
    "  2026-11-27 |          1.0 |            1 |          1.0\n"
)


@pytest.mark.parametrize("known", [True, False], ids=["row", "no-row"])
def test_the_warning_of_a_missing_account_goes_to_the_error_stream(
    tmp_path: Path, known: bool
) -> None:
    """표준 출력과 종료 코드는 고치기 전과 같다."""

    async def seed(db: Database) -> None:
        if known:
            await add_account(db, "lost")
        await sell(db, [Sale("2026-11-26T15:00:00+00:00", "lost", trade_id=TRADE_ID)])

    where = seeded(tmp_path, seed)
    code, out, err = alone(where, "report", "performance")
    assert (code, out) == (0, PERFORMANCE)
    listed = ("trade", "list", "--from", "2026-11-27", "--format", "json")
    code, shown, listed_err = alone(where, *listed)
    assert (code, shown) == (0, TRADES)
    for found in (err, listed_err):
        assert len(found) == (0 if known else 1)
        for line in found:
            assert line.startswith("ACCOUNT_ROW_MISSING_FOR_DAY: ")
            assert "'lost'" in line


@pytest.mark.parametrize(
    ("zone", "marks"),
    [
        (NEW_YORK, ["ACCOUNT_BROKER_MISMATCH_STORED"]),
        (BROKEN, ["ACCOUNT_INVALID_TIMEZONE_LEGACY"] * 2),
    ],
)
@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            ("treasury", "snapshot", "--from", "2026-11-28"),
            "시작일(2026-11-28)이(가) 기본 종료일(2026-11-27) 이후입니다.",
        ),
        (
            ("treasury", "portfolio", "history", "--to", "2026-10-27"),
            "기본 시작일(2026-10-28)이(가) 종료일(2026-10-27) 이후입니다.",
        ),
        (
            (*HISTORY, "--from", "2026-11-28"),
            "조회 시작일(2026-11-28)이(가) 기본 조회 종료일(2026-11-27) 이후입니다.",
        ),
    ],
    ids=["snapshot", "history", "orders"],
)
def test_a_mismatched_account_adds_only_its_own_warning(
    tmp_path: Path, args: tuple[str, ...], message: str, zone: str, marks: list[str]
) -> None:
    """거부의 앞에 계좌를 읽으므로 그 경고만 는다. 표준 출력과 종료 코드는 같다."""

    async def seed(db: Database) -> None:
        await add_account(db, "kis", "kis-domestic", zone)

    where = seeded(tmp_path, seed)
    code, out, err = alone(where, "--format", "json", *args, "--account", "kis")
    said = {"status": "error", "code": INVALID, "message": message}
    assert (code, out) == (1, json.dumps(said) + "\n")
    assert [line.split(":")[0].split(" ")[0] for line in err] == marks
