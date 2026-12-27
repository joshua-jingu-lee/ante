"""미국 종목의 동기화 ``ante instrument sync --exchange US`` (#3938).

파일은 모두 만든 자료이고(``kis_overseas_master``) 받기는 가짜다. 답이 필요한 테스트만
자기 가짜 세션으로 바꾼다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest
from click.testing import CliRunner, Result

from ante.broker.kis_overseas_listing import US_EXCHANGES
from ante.cli.main import cli
from ante.core.database import Database, OperationalError
from ante.instrument.models import Instrument
from ante.instrument.service import InstrumentService
from ante.member.models import Member, MemberRole, MemberType
from tests.unit.kis_overseas_adapter_kit import master_replies
from tests.unit.kis_overseas_master import CODES, DEFAULTS, masters, row
from tests.unit.kis_overseas_wire import FakeWire, RefusingSession, Reply

OLD = "2000-01-01 00:00:00"
_MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=[],
)
Row = tuple[str, str, str, int]
"종목, 거래소, 이름, 상장 표시."


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """가짜를 주지 않은 받기는 모두 실패한다. 실제 주소에 닿는 테스트가 없다."""
    monkeypatch.setattr("aiohttp.ClientSession", RefusingSession)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "ante.db"


async def test_every_request_is_refused_by_default() -> None:
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientConnectionError):
            session.get("https://example.invalid/")


# ── 도구 ────────────────────────────────────────────────────────────────────


def _with_db[T](db: Path, work: Callable[[Database], Awaitable[T]]) -> T:
    async def run() -> T:
        database = Database(str(db))
        await database.connect()
        try:
            await InstrumentService(database).initialize()
            return await work(database)
        finally:
            await database.close()

    return asyncio.run(run())


def _seed(db: Path, rows: list[Row], script: str = "") -> None:
    async def work(database: Database) -> None:
        for symbol, exchange, name, listed in rows:
            await database.execute(
                "INSERT INTO instruments (symbol, exchange, name, listed, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (symbol, exchange, name, listed, OLD),
            )
        if script:
            await database.execute_script(script)

    _with_db(db, work)


def _table(db: Path) -> dict[tuple[str, str], dict[str, Any]]:
    async def work(database: Database) -> list[dict[str, Any]]:
        return await database.fetch_all(
            "SELECT * FROM instruments ORDER BY exchange, symbol"
        )

    return {(item["symbol"], item["exchange"]): item for item in _with_db(db, work)}


def _brief(db: Path) -> list[Row]:
    return [
        (symbol, exchange, item["name"], item["listed"])
        for (symbol, exchange), item in _table(db).items()
    ]


def _sync(db: Path, exchange: str = "US", fmt: str = "json") -> Result:
    def authenticate(ctx: Any) -> None:
        ctx.obj = {**(ctx.obj or {}), "member": _MASTER}

    config = SimpleNamespace(get=lambda key, default=None: default)
    with (
        patch("ante.cli.main.authenticate_member", side_effect=authenticate),
        patch("ante.config.Config.load", new=lambda **_: config),
    ):
        return CliRunner(mix_stderr=False).invoke(
            cli,
            [
                *("--format", fmt, "instrument", "sync", "--db-path", str(db)),
                *("--exchange", exchange),
            ],
            env={"ANTE_MEMBER_TOKEN": "", "ANTE_CONFIG_DIR": str(db.parent / "cfg")},
        )


def _serve(monkeypatch: pytest.MonkeyPatch, replies: Mapping[str, Reply]) -> FakeWire:
    wire = FakeWire(replies)

    def session(*args: object, **options: object) -> FakeWire:
        assert (args, options) == ((), {})
        return wire

    monkeypatch.setattr("aiohttp.ClientSession", session)
    return wire


def _serve_rows(
    monkeypatch: pytest.MonkeyPatch, rows: Mapping[str, list[list[str]]]
) -> FakeWire:
    return _serve(monkeypatch, master_replies(masters(rows)))


def _done(result: Result) -> dict[str, int]:
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)["data"]["sync_result"]


def _failed(result: Result) -> str:
    body = json.loads(result.stdout)
    assert (result.exit_code, body["code"]) == (1, "INSTRUMENT_SYNC_FAILED"), body
    return body["message"]


# ── 저장과 출력 ─────────────────────────────────────────────────────────────

SEED: list[Row] = [
    ("KO", "US", "옛 이름", 1),
    ("GONE", "US", "없어진 종목", 1),
    ("TWIN", "US", "겹친 종목", 1),
    ("DEAD", "US", "전부터 상폐", 0),
    ("AAPL", "NASDAQ", "다른 거래소", 1),
    ("KO", "KRX", "같은 글", 1),
]
FILES = {
    "NAS": [row("NAS", "AAPL"), row("NAS", "TWIN"), row("NAS", "NEW", kind="9")],
    "NYS": [
        *(row("NYS", "KO"), row("NYS", "BRK/B"), row("NYS", "TWIN")),
        *(row("NYS", "NEW2", kind=""), row("NYS", "IDX", kind="1")),
    ],
    "AMS": [
        *(row("AMS", "NOCUR", currency=""), row("AMS", "HK", currency="HKD")),
        row("AMS", "KO", kind="4"),
        row("AMS", "BRK/B", kind="1"),
        row("AMS", "SPY", kind="3"),
    ],
}
TEXT = "동기화 완료: 신규 3건, 갱신 1건, 상폐 1건, 겹침 1건, 뺀 행 3건"
JSON = """{
  "status": "ok",
  "message": "",
  "data": {
    "sync_result": {
      "total": 4,
      "new": 3,
      "updated": 1,
      "delisted": 1,
      "overlapping": 1,
      "dropped": 3
    },
    "message": "%s"
  }
}
"""


@pytest.mark.parametrize(
    ("fmt", "expected"), [("text", TEXT + "\n"), ("json", JSON % TEXT)]
)
def test_rows_and_output(
    db: Path, monkeypatch: pytest.MonkeyPatch, fmt: str, expected: str
) -> None:
    _seed(db, SEED)
    wire = _serve_rows(monkeypatch, FILES)

    result = _sync(db, fmt=fmt)

    assert (result.exit_code, result.stdout) == (0, expected)
    assert _brief(db) == [
        ("KO", "KRX", "같은 글", 1),
        ("AAPL", "NASDAQ", "다른 거래소", 1),
        ("AAPL", "US", "한글 AAPL", 1),
        ("BRK.B", "US", "한글 BRK/B", 1),
        ("DEAD", "US", "전부터 상폐", 0),
        ("GONE", "US", "없어진 종목", 0),
        ("KO", "US", "한글 KO", 1),
        ("SPY", "US", "한글 SPY", 1),
        ("TWIN", "US", "겹친 종목", 1),
    ]
    stored = _table(db)
    kept = [("DEAD", "US"), ("TWIN", "US"), ("KO", "KRX"), ("AAPL", "NASDAQ")]
    assert {stored[key]["updated_at"] for key in kept} == {OLD}
    assert stored["SPY", "US"]["instrument_type"] == "etf"
    assert stored["SPY", "US"]["name_en"] == "ENGLISH SPY"
    assert [(method, url) for method, url, _ in wire.calls] == [
        ("GET", item.master_url) for item in US_EXCHANGES
    ]
    assert not any("headers" in options for _, _, options in wire.calls)
    assert wire.closed


def test_warnings_go_to_the_error_stream(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """표준 출력에는 JSON만 있다. 테스트의 로그 처리기를 떼어 실제처럼 돌린다."""
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    _serve_rows(monkeypatch, FILES)
    result = _sync(db)
    assert _done(result)["dropped"] == 3
    for line in ("겹친 종목 1건", "뺀 행 2건: 모르는 유형", "뺀 행 1건: 빈 통화"):
        assert line in result.stderr


def test_nothing_unclear_is_shown_as_zero(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_rows(monkeypatch, {})
    assert list(_done(_sync(db)).items()) == [
        *(("total", 3), ("new", 3), ("updated", 0), ("delisted", 0)),
        *(("overlapping", 0), ("dropped", 0)),
    ]


def test_syncing_again_leaves_the_same_rows(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def rows() -> list[dict[str, Any]]:
        return [
            {key: value for key, value in item.items() if key != "updated_at"}
            for item in _table(db).values()
        ]

    _seed(db, SEED)
    for turn in range(2):
        _serve_rows(monkeypatch, FILES)
        counts = _done(_sync(db))
        if turn == 0:
            first = rows()
    assert (counts["new"], counts["updated"], counts["delisted"]) == (0, 4, 0)
    assert rows() == first


# ── 뜻을 모르는 종목은 상폐가 아니다 ───────────────────────────────────────

Cell = tuple[str, dict[str, str]]
MEANINGLESS: dict[str, list[Cell]] = {
    "overlap": [("NAS", {}), ("NYS", {})],
    "unknown-kind": [("NYS", {"kind": "9"})],
    "blank-kind": [("NYS", {"kind": ""})],
    "blank-currency": [("NYS", {"currency": ""})],
    "blank-currency-of-a-fund": [("AMS", {"kind": "3", "currency": ""})],
    "listed-and-unknown-elsewhere": [("NYS", {}), ("AMS", {"kind": "9"})],
    "index-and-unknown": [("NAS", {"kind": "1"}), ("NYS", {"kind": "9"})],
    "unknown-and-index": [("NAS", {"kind": "9"}), ("NYS", {"kind": "1"})],
    "foreign-and-blank": [("NYS", {"currency": "HKD"}), ("AMS", {"currency": ""})],
    "blank-and-foreign": [("NAS", {"currency": ""}), ("AMS", {"currency": "HKD"})],
    "foreign-and-blank-in-one-file": [
        *(("NYS", {"currency": "HKD"}), ("NYS", {"currency": ""})),
    ],
}
UNDERSTOOD: dict[str, list[Cell]] = {
    "absent": [],
    "index": [("NYS", {"kind": "1"})],
    "warrant": [("AMS", {"kind": "4"})],
    "index-without-a-currency": [("NYS", {"kind": "1", "currency": ""})],
    "foreign": [("NYS", {"currency": "HKD"})],
    "index-and-foreign": [("NAS", {"kind": "1"}), ("NYS", {"currency": "HKD"})],
}


def _with_cells(symbol: str, cells: list[Cell]) -> dict[str, list[list[str]]]:
    content = {code: [row(code, DEFAULTS[code])] for code in CODES}
    for code, options in cells:
        content[code].append(row(code, symbol, **options))
    return content


@pytest.mark.parametrize("name", [*MEANINGLESS, "lower-case", "dotted-original"])
@pytest.mark.parametrize("stored", ["listed", "delisted", "absent"])
def test_a_symbol_without_a_meaning_is_left_alone(
    db: Path, monkeypatch: pytest.MonkeyPatch, name: str, stored: str
) -> None:
    symbol = {"lower-case": "abc", "dotted-original": "A.B"}.get(name, "X")
    if stored != "absent":
        _seed(db, [(symbol, "US", "저장된 이름", int(stored == "listed"))])
    cells = MEANINGLESS.get(name, [("NYS", {})])
    _serve_rows(monkeypatch, _with_cells(symbol, cells))

    counts = _done(_sync(db))

    assert (counts["total"], counts["delisted"]) == (3, 0)
    found = _table(db).get((symbol, "US"))
    if stored == "absent":
        assert found is None
        return
    assert found is not None
    assert (found["name"], found["listed"], found["updated_at"]) == (
        *("저장된 이름", int(stored == "listed")),
        OLD,
    )


@pytest.mark.parametrize("name", UNDERSTOOD)
def test_a_symbol_known_not_to_be_traded_is_delisted(
    db: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _seed(db, [("X", "US", "저장된 이름", 1)])
    _serve_rows(monkeypatch, _with_cells("X", UNDERSTOOD[name]))
    counts = _done(_sync(db))
    assert (counts["delisted"], counts["dropped"]) == (1, 0)
    assert ("X", "US", "저장된 이름", 0) in _brief(db)


def test_an_unknown_row_beside_the_listed_row_of_one_file_is_stored(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cells: list[Cell] = [("NYS", {"kind": "9"}), ("NYS", {})]
    _serve_rows(monkeypatch, _with_cells("X", cells))
    assert _done(_sync(db))["dropped"] == 1
    assert ("X", "US", "한글 X", 1) in _brief(db)


def test_a_symbol_that_left_and_returned_is_listed_again(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []
    for cells in ([("NYS", {})], [], [("NAS", {})]):
        _serve_rows(monkeypatch, _with_cells("X", cells))
        _done(_sync(db))
        seen.append([item for item in _brief(db) if item[0] == "X"])
    assert seen == [[("X", "US", "한글 X", listed)] for listed in (1, 0, 1)]


def test_a_symbol_that_moved_exchanges_is_one_row(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for code in CODES:
        _serve_rows(monkeypatch, _with_cells("X", [(code, {})]))
        counts = _done(_sync(db))
        assert counts["delisted"] == 0
        assert [item for item in _brief(db) if item[0] == "X"] == [
            ("X", "US", "한글 X", 1)
        ]


def test_delisting_in_us_leaves_the_same_symbol_elsewhere(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(db, [("GONE", exchange, "이름", 1) for exchange in ("US", "KRX", "NASDAQ")])
    before = _table(db)
    _serve_rows(monkeypatch, {})
    assert _done(_sync(db))["delisted"] == 1
    after = _table(db)
    assert after["GONE", "US"]["listed"] == 0
    for exchange in ("KRX", "NASDAQ"):
        assert after["GONE", exchange] == before["GONE", exchange]


def test_the_domestic_sync_does_not_touch_us(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fetch() -> list[dict[str, Any]]:
        return [{"symbol": "005930", "name": "삼성전자"}]

    monkeypatch.setattr("ante.broker.kis.KISAdapter.fetch_public_instruments", fetch)
    _seed(db, SEED)
    before = _table(db)
    assert _done(_sync(db, "KRX"))["delisted"] == 1
    after = _table(db)
    changed = {key for key in after if before.get(key) != after[key]}
    assert changed == {("KO", "KRX"), ("005930", "KRX")}


# ── 받지 못하면 아무것도 쓰지 않는다 ───────────────────────────────────────

FAULTS: dict[str, tuple[Reply, str]] = {
    "status": (Reply(status=503), "응답의 상태가 503입니다"),
    "refused": (Reply(error=aiohttp.ClientConnectionError()), "받지 못했습니다"),
    "timeout": (Reply(error=TimeoutError()), "받지 못했습니다"),
    "moved": (Reply(status=302, location="https://x.invalid/"), "302"),
    "not-an-archive": (Reply(chunks=(b"<html>",)), "압축을 풀지 못했습니다"),
}


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("code", CODES)
def test_one_file_that_fails_stops_the_sync(
    db: Path, monkeypatch: pytest.MonkeyPatch, code: str, fault: str
) -> None:
    _seed(db, SEED)
    before = _table(db)
    reply, reason = FAULTS[fault]
    (url,) = [item.master_url for item in US_EXCHANGES if item.quote_code == code]
    wire = _serve(monkeypatch, master_replies(masters(FILES)) | {url: reply})
    message = _failed(_sync(db))
    assert reason in message
    assert code in message or code.lower() in message
    assert _table(db) == before
    assert wire.closed


@pytest.mark.parametrize("code", CODES)
def test_a_file_with_nothing_to_store_stops_the_sync(
    db: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    _seed(db, SEED)
    before = _table(db)
    _serve_rows(monkeypatch, FILES | {code: [row(code, "IDX", kind="1")]})
    message = _failed(_sync(db))
    assert f"{code} 종목 마스터가 틀렸습니다: 목록에 넣을 행이 없습니다" in message
    assert _table(db) == before


def test_a_listing_where_everything_overlaps_stops_the_sync(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(db, SEED)
    before = _table(db)
    _serve_rows(monkeypatch, {code: [row(code, "KO")] for code in CODES})
    assert "겹친 종목 1건" in _failed(_sync(db))
    assert _table(db) == before


def test_without_a_fake_reply_the_sync_fails(db: Path) -> None:
    assert "ClientConnectionError" in _failed(_sync(db))


@pytest.mark.parametrize("exchange", ["NYSE", "NASDAQ", "AMEX", "TEST"])
def test_the_other_exchanges_are_still_refused(db: Path, exchange: str) -> None:
    result = _sync(db, exchange)
    body = json.loads(result.stdout)
    assert (result.exit_code, body["code"]) == (1, "INSTRUMENT_SYNC_SOURCE_UNSUPPORTED")
    assert body["message"].endswith("sync 지원 거래소: KRX, US")
    assert not db.exists()


# ── 쓰기의 원자성과 기다림 ─────────────────────────────────────────────────

_ABORT = "BEGIN SELECT RAISE(ABORT, 'injected'); END;"
WRITE_FAULTS = {
    "insert": (
        "CREATE TRIGGER fail BEFORE INSERT ON instruments "
        f"WHEN NEW.symbol = 'SPY' {_ABORT}"
    ),
    "delist": (
        "CREATE TRIGGER fail BEFORE UPDATE ON instruments "
        "WHEN NEW.listed = 0 AND EXISTS (SELECT 1 FROM instruments "
        f"WHERE listed = 0 AND symbol LIKE 'GONE%') {_ABORT}"
    ),
    "commit": (
        "CREATE TABLE parent (id INTEGER PRIMARY KEY);"
        "CREATE TABLE child (pid INTEGER REFERENCES parent(id) "
        "DEFERRABLE INITIALLY DEFERRED);"
        "CREATE TRIGGER fail AFTER INSERT ON instruments WHEN NEW.symbol = 'SPY' "
        "BEGIN INSERT INTO child (pid) VALUES (999); END;"
    ),
}


@pytest.mark.parametrize("fault", WRITE_FAULTS)
def test_a_failure_while_writing_leaves_every_row(
    db: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    _seed(db, [*SEED, ("GONE2", "US", "둘째", 1)], WRITE_FAULTS[fault])
    before = _table(db)
    _serve_rows(monkeypatch, FILES)
    result = _sync(db)
    code = json.loads(result.stdout)["code"]
    assert (result.exit_code, code) == (1, "EXECUTION_ERROR")
    assert _table(db) == before


class _PausingDatabase(Database):
    """트랜잭션의 첫 쓰기를 한 뒤 놓아 줄 때까지 멈춘다."""

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.writing = asyncio.Event()
        self.resume = asyncio.Event()

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        await super().execute(sql, params)
        if self._in_transaction and not self.writing.is_set():
            self.writing.set()
            await self.resume.wait()


async def test_another_writer_waits_and_then_succeeds(db: Path) -> None:
    """다른 연결의 쓰기가 센 행의 수가 이 쓰기가 끝난 뒤에 돌았음을 말한다."""
    mine, other = _PausingDatabase(str(db)), Database(str(db))
    started = threading.Event()
    rows = [Instrument(symbol=f"S{n}", exchange="US") for n in range(20)]
    tasks: list[asyncio.Task[Any]] = []
    try:
        await mine.connect()
        await other.connect()
        service = InstrumentService(mine)
        await service.initialize()
        await other.execute("CREATE TABLE seen (count INTEGER)")
        tasks.append(asyncio.create_task(service.bulk_upsert(rows)))
        async with asyncio.timeout(20):
            await mine.writing.wait()
            await other._get_writer().set_trace_callback(
                lambda sql: started.set() if "INTO seen" in sql else None
            )
            tasks.append(
                asyncio.create_task(
                    other.execute("INSERT INTO seen SELECT count(*) FROM instruments")
                )
            )
            assert await asyncio.to_thread(started.wait, 10)
            assert not tasks[1].done()
            mine.resume.set()
            await asyncio.gather(*tasks)
        assert await other.fetch_one("SELECT count FROM seen") == {"count": 20}
    finally:
        mine.resume.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await other.close()
        await mine.close()


async def test_a_writer_waits_at_most_five_seconds(db: Path) -> None:
    database = Database(str(db))
    await database.connect()
    try:
        found = await database.execute_fetch_one("PRAGMA busy_timeout")
        assert found is not None
        assert list(found.values()) == [5000]
    finally:
        await database.close()


async def test_a_writer_past_its_limit_fails_and_the_sync_stays(db: Path) -> None:
    """기한을 짧게 바꿔 본다. 제품의 기한은 위의 테스트가 잠근다."""
    mine, other = _PausingDatabase(str(db)), Database(str(db))
    rows = [Instrument(symbol=f"S{n}", exchange="US") for n in range(20)]
    tasks: list[asyncio.Task[Any]] = []
    count = "SELECT count(*) AS n FROM instruments"
    try:
        await mine.connect()
        await other.connect()
        service = InstrumentService(mine)
        await service.initialize()
        await other.execute("CREATE TABLE seen (count INTEGER)")
        await other.execute_fetch_one("PRAGMA busy_timeout=50")
        tasks.append(asyncio.create_task(service.bulk_upsert(rows)))
        async with asyncio.timeout(20):
            await mine.writing.wait()
            with pytest.raises(OperationalError, match="database is locked"):
                await other.execute("INSERT INTO seen VALUES (1)")
            assert not tasks[0].done()
            mine.resume.set()
            await asyncio.gather(*tasks)
        assert await other.fetch_one(count) == {"n": 20}
        assert await other.fetch_all("SELECT * FROM seen") == []
        await other.execute("INSERT INTO seen VALUES (2)")
    finally:
        mine.resume.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await other.close()
        await mine.close()


# ── 이름 ────────────────────────────────────────────────────────────────────


def test_names_survive_a_later_failure(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """세워 둔 서비스는 다른 연결이 저장한 이름을 모르고, 새로 세우면 안다."""

    async def ask(service: InstrumentService) -> tuple[str, str]:
        return service.get_name("BRK.B", "US"), service.format_label("BRK.B", "US")

    async def standing(database: Database) -> tuple[str, str]:
        service = InstrumentService(database)
        await service.initialize()
        await asyncio.to_thread(lambda: _done(_sync(db)))
        return await ask(service)

    async def fresh(database: Database) -> tuple[str, str]:
        service = InstrumentService(database)
        await service.initialize()
        return await ask(service)

    _serve_rows(monkeypatch, FILES)
    assert _with_db(db, standing) == ("BRK.B", "BRK.B")
    monkeypatch.setattr("aiohttp.ClientSession", RefusingSession)
    _failed(_sync(db))
    assert _with_db(db, fresh) == ("한글 BRK/B", "BRK.B (한글 BRK/B)")
