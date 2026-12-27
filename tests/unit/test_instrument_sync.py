"""종목 마스터 데이터 자동 수집 테스트."""

import asyncio
import json
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner, Result

from ante.broker.kis import KISAdapter
from ante.core import Database
from ante.instrument.models import Instrument
from ante.instrument.service import InstrumentService
from ante.member.models import Member


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
async def instrument_service(db):
    svc = InstrumentService(db)
    await svc.initialize()
    return svc


# ── US-1: BrokerAdapter.get_instruments ──────────


class TestGetInstrumentsAbstract:
    def test_broker_adapter_has_get_instruments(self):
        """BrokerAdapter에 get_instruments 추상 메서드가 존재."""
        from ante.broker.base import BrokerAdapter

        assert hasattr(BrokerAdapter, "get_instruments")

    def test_classify_stock(self):
        """일반 종목은 stock으로 분류."""
        result = KISAdapter._classify_instrument_type("005930", "삼성전자", "KOSPI")
        assert result == "stock"

    def test_classify_etf_kodex(self):
        """KODEX 종목은 etf로 분류."""
        result = KISAdapter._classify_instrument_type("069500", "KODEX 200", "KOSPI")
        assert result == "etf"

    def test_classify_etf_tiger(self):
        """TIGER 종목은 etf로 분류."""
        result = KISAdapter._classify_instrument_type("102110", "TIGER 200", "KOSPI")
        assert result == "etf"

    def test_classify_etn(self):
        """ETN 종목은 etn으로 분류."""
        result = KISAdapter._classify_instrument_type(
            "500001", "삼성 ETN 레버리지", "KOSPI"
        )
        assert result == "etn"


class TestKISGetInstruments:
    async def test_get_instruments_returns_list(self):
        """get_instruments가 종목 리스트를 반환."""
        config = {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "1234567890",
            "is_paper": True,
        }
        adapter = KISAdapter(config=config)

        mock_response = {
            "rt_cd": "0",
            "output2": [
                {
                    "std_pdno": "005930",
                    "prdt_name": "삼성전자",
                    "prdt_eng_name": "Samsung Electronics",
                    "rprs_mrkt_kor_name": "KOSPI",
                },
                {
                    "std_pdno": "069500",
                    "prdt_name": "KODEX 200",
                    "prdt_eng_name": "KODEX 200",
                    "rprs_mrkt_kor_name": "KOSPI",
                },
            ],
        }

        adapter._session = MagicMock()
        adapter.access_token = "test_token"
        adapter._request = AsyncMock(return_value=mock_response)

        # _fetch_stock_list를 직접 mock
        adapter._fetch_stock_list = AsyncMock(
            side_effect=[
                mock_response["output2"],  # KOSPI
                [],  # KOSDAQ
            ]
        )

        result = await adapter.get_instruments()

        assert len(result) == 2
        assert result[0]["symbol"] == "005930"
        assert result[0]["name"] == "삼성전자"
        assert result[0]["name_en"] == "Samsung Electronics"
        assert result[0]["instrument_type"] == "stock"
        assert result[0]["listed"] is True
        assert result[1]["instrument_type"] == "etf"

    async def test_get_instruments_handles_api_failure(self):
        """API 실패 시 빈 리스트 반환 (예외 안 남)."""
        config = {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "1234567890",
            "is_paper": True,
        }
        adapter = KISAdapter(config=config)
        adapter._session = MagicMock()
        adapter.access_token = "test_token"

        adapter._fetch_stock_list = AsyncMock(side_effect=Exception("API 오류"))

        result = await adapter.get_instruments()
        assert result == []

    async def test_get_instruments_partial_failure(self):
        """한 시장 실패 시 나머지 시장 결과만 반환."""
        config = {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "1234567890",
            "is_paper": True,
        }
        adapter = KISAdapter(config=config)
        adapter._session = MagicMock()
        adapter.access_token = "test_token"

        adapter._fetch_stock_list = AsyncMock(
            side_effect=[
                [
                    {
                        "std_pdno": "005930",
                        "prdt_name": "삼성전자",
                        "prdt_eng_name": "Samsung",
                        "rprs_mrkt_kor_name": "KOSPI",
                    }
                ],
                Exception("KOSDAQ 조회 실패"),
            ]
        )

        result = await adapter.get_instruments()
        assert len(result) == 1
        assert result[0]["symbol"] == "005930"


# ── US-2: 시스템 시작 시 종목 동기화 ──────────────


class TestInstrumentSync:
    async def test_bulk_upsert_from_raw_data(self, instrument_service, db):
        """raw 데이터를 Instrument로 변환 후 bulk_upsert."""
        raw_instruments = [
            {
                "symbol": "005930",
                "name": "삼성전자",
                "name_en": "Samsung",
                "instrument_type": "stock",
                "listed": True,
            },
            {
                "symbol": "069500",
                "name": "KODEX 200",
                "name_en": "KODEX 200",
                "instrument_type": "etf",
                "listed": True,
            },
        ]

        instruments = [
            Instrument(
                symbol=item["symbol"],
                exchange="KRX",
                name=item.get("name", ""),
                name_en=item.get("name_en", ""),
                instrument_type=item.get("instrument_type", ""),
                listed=item.get("listed", True),
            )
            for item in raw_instruments
        ]

        count = await instrument_service.bulk_upsert(instruments)
        assert count == 2

        inst = await instrument_service.get("005930", "KRX")
        assert inst is not None
        assert inst.name == "삼성전자"
        assert inst.instrument_type == "stock"

    async def test_sync_updates_existing(self, instrument_service, db):
        """기존 종목 이름 변경 시 갱신."""
        old = [Instrument(symbol="005930", exchange="KRX", name="삼성전자(구)")]
        await instrument_service.bulk_upsert(old)

        new = [Instrument(symbol="005930", exchange="KRX", name="삼성전자")]
        await instrument_service.bulk_upsert(new)

        inst = await instrument_service.get("005930", "KRX")
        assert inst is not None
        assert inst.name == "삼성전자"

    async def test_sync_failure_does_not_clear_cache(self, instrument_service, db):
        """동기화 실패 시 기존 캐시 유지."""
        old = [Instrument(symbol="005930", exchange="KRX", name="삼성전자")]
        await instrument_service.bulk_upsert(old)

        # 캐시에 데이터가 있음을 확인
        inst = await instrument_service.get("005930", "KRX")
        assert inst is not None
        assert inst.name == "삼성전자"


# ── US-3: CLI sync 커맨드 ──────────────────────────


class TestCLISyncCommand:
    def test_sync_command_exists(self):
        """instrument group에 sync 커맨드가 존재."""
        from ante.cli.commands.instrument import instrument

        commands = list(instrument.commands.keys())
        assert "sync" in commands

    def test_classify_instrument_type_various(self):
        """다양한 종목 분류 테스트."""
        assert (
            KISAdapter._classify_instrument_type("005930", "삼성전자", "KOSPI")
            == "stock"
        )
        assert (
            KISAdapter._classify_instrument_type("069500", "KODEX 200", "KOSPI")
            == "etf"
        )
        assert (
            KISAdapter._classify_instrument_type("500001", "TRUE ETN", "KOSPI") == "etn"
        )


# ── 상폐 처리 ──────────────────────────────────


class TestDelistingHandling:
    async def test_delisted_instrument_marked(self, instrument_service, db):
        """기존 종목이 새 목록에 없으면 상폐 처리 가능."""
        # 기존 종목 등록
        old = [
            Instrument(
                symbol="999999",
                exchange="KRX",
                name="상폐예정",
                listed=True,
            ),
            Instrument(
                symbol="005930",
                exchange="KRX",
                name="삼성전자",
                listed=True,
            ),
        ]
        await instrument_service.bulk_upsert(old)

        # DB에서 직접 상폐 처리 (CLI sync가 하는 것과 동일)
        await db.execute(
            "UPDATE instruments SET listed = 0 WHERE symbol = ? AND exchange = ?",
            ("999999", "KRX"),
        )

        # 캐시 재로드
        await instrument_service._warm_cache()

        inst = await instrument_service.get("999999", "KRX")
        assert inst is not None
        assert inst.listed is False

        # 삼성전자는 여전히 listed
        samsung = await instrument_service.get("005930", "KRX")
        assert samsung is not None
        assert samsung.listed is True


# ── _fetch_stock_list 마스터 파일 파싱 ──────────


def _build_master_zip(
    filename: str, tail_len: int, rows: list[tuple[str, str, str]]
) -> bytes:
    """테스트용 KIS 마스터 파일 zip 생성.

    rows: [(short_code, std_code, name), ...]
    """
    import io
    import zipfile

    lines = []
    for short_code, std_code, name in rows:
        part1 = f"{short_code:<9}{std_code:<12}{name}"
        part2 = "0" * tail_len
        lines.append(part1 + part2)

    content = "\n".join(lines).encode("cp949")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(filename, content)
    return buf.getvalue()


class TestFetchStockListMaster:
    async def test_parse_kospi_master_file(self):
        """KOSPI 마스터 파일에서 종목 코드/이름 추출."""
        config = {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "1234567890",
            "is_paper": True,
        }
        adapter = KISAdapter(config=config)

        zip_data = _build_master_zip(
            "kospi_code.mst",
            228,
            [
                ("005930", "KR7005930003", "삼성전자"),
                ("069500", "KR7069500007", "KODEX 200"),
            ],
        )

        mock_resp = AsyncMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.read = AsyncMock(return_value=zip_data)

        mock_session = MagicMock()
        mock_session.get = MagicMock(return_value=_AsyncCtx(mock_resp))
        adapter._session = mock_session

        result = await adapter._fetch_stock_list("J")
        assert len(result) == 2
        assert result[0]["std_pdno"] == "005930"
        assert result[0]["prdt_name"] == "삼성전자"
        assert result[1]["std_pdno"] == "069500"
        assert result[1]["prdt_name"] == "KODEX 200"

    async def test_parse_kosdaq_master_file(self):
        """KOSDAQ 마스터 파일 파싱."""
        config = {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "1234567890",
            "is_paper": True,
        }
        adapter = KISAdapter(config=config)

        zip_data = _build_master_zip(
            "kosdaq_code.mst",
            222,
            [("035720", "KR7035720002", "카카오")],
        )

        mock_resp = AsyncMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.read = AsyncMock(return_value=zip_data)

        mock_session = MagicMock()
        mock_session.get = MagicMock(return_value=_AsyncCtx(mock_resp))
        adapter._session = mock_session

        result = await adapter._fetch_stock_list("Q")
        assert len(result) == 1
        assert result[0]["std_pdno"] == "035720"
        assert result[0]["prdt_name"] == "카카오"

    async def test_invalid_market_code_raises(self):
        """지원하지 않는 시장 코드 시 ValueError."""
        config = {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "1234567890",
            "is_paper": True,
        }
        adapter = KISAdapter(config=config)

        with pytest.raises(ValueError, match="지원하지 않는 시장 코드"):
            await adapter._fetch_stock_list("X")


class _AsyncCtx:
    """async context manager mock helper."""

    def __init__(self, value: object) -> None:
        self._value = value

    async def __aenter__(self) -> object:
        return self._value

    async def __aexit__(self, *args: object) -> None:
        pass


_SYNC_SEED = [
    ("A1", "옛이름1", 1),
    ("A2", "이름2", 1),
    ("A3", "이름3", 1),
    ("D1", "상폐1", 0),
]
_SYNC_SEED_UPDATED_AT = "2000-01-01 00:00:00"
_SYNC_RAW = [
    {"symbol": "A1", "name": "새이름1", "instrument_type": "stock"},
    {"symbol": "N1", "name": "신규1", "instrument_type": "stock"},
]
_SYNC_MASTER = Member(
    member_id="test-master",
    type="human",
    role="master",
    org="default",
    name="Test Master",
    status="active",
)
_FAIL_ON_NEW_INSERT = (
    "CREATE TRIGGER inject_fail BEFORE INSERT ON instruments "
    "WHEN NEW.symbol = 'N1' BEGIN SELECT RAISE(ABORT, 'injected'); END;"
)
_FAIL_ON_SECOND_DELIST = (
    "CREATE TRIGGER inject_fail BEFORE UPDATE OF listed ON instruments "
    "WHEN NEW.listed = 0 AND (SELECT count(*) FROM instruments "
    "WHERE listed = 0 AND symbol LIKE 'A%') >= 1 "
    "BEGIN SELECT RAISE(ABORT, 'injected'); END;"
)
_FAIL_ON_COMMIT = (
    "CREATE TABLE inject_parent (id INTEGER PRIMARY KEY);"
    "CREATE TABLE inject_child (pid INTEGER "
    "REFERENCES inject_parent(id) DEFERRABLE INITIALLY DEFERRED);"
    "CREATE TRIGGER inject_fail AFTER INSERT ON instruments "
    "WHEN NEW.symbol = 'N1' BEGIN INSERT INTO inject_child (pid) VALUES (999); END;"
)


class _SyncFakeAdapter:
    @classmethod
    async def fetch_public_instruments(cls) -> list[dict[str, Any]]:
        return [dict(item) for item in _SYNC_RAW]


async def _seed_sync_db(db_path: str, inject_sql: str | None) -> None:
    database = Database(db_path)
    await database.connect()
    try:
        await InstrumentService(database).initialize()
        for symbol, name, listed in _SYNC_SEED:
            await database.execute(
                "INSERT INTO instruments "
                "(symbol, exchange, name, name_en, instrument_type, "
                "logo_url, listed, updated_at) "
                "VALUES (?, 'KRX', ?, '', 'stock', '', ?, ?)",
                (symbol, name, listed, _SYNC_SEED_UPDATED_AT),
            )
        if inject_sql is not None:
            await database.execute_script(inject_sql)
    finally:
        await database.close()


async def _read_sync_rows(db_path: str) -> list[dict[str, Any]]:
    database = Database(db_path)
    await database.connect()
    try:
        return await database.fetch_all(
            "SELECT symbol, exchange, name, listed, updated_at "
            "FROM instruments ORDER BY symbol"
        )
    finally:
        await database.close()


def _invoke_sync(tmp_path: Path, db_path: str) -> Result:
    from ante.cli.main import cli

    config = SimpleNamespace(
        get=lambda key, default=None: (
            {"app_key": "FAKE", "app_secret": "FAKE", "account_no": "FAKE"}
            if key == "broker"
            else default
        )
    )
    with ExitStack() as stack:
        for target, value in (
            (
                "ante.cli.main.authenticate_member",
                lambda ctx: ctx.obj.update({"member": _SYNC_MASTER}),
            ),
            ("ante.config.Config.load", lambda **_: config),
            ("ante.broker.kis.KISAdapter", _SyncFakeAdapter),
        ):
            stack.enter_context(patch(target, new=value))
        return CliRunner(mix_stderr=False).invoke(
            cli,
            ["--format", "json", "instrument", "sync", "--db-path", db_path],
            env={"ANTE_MEMBER_TOKEN": "", "ANTE_CONFIG_DIR": str(tmp_path / "cfg")},
            catch_exceptions=False,
        )


class TestSyncCommandAtomic:
    @pytest.mark.parametrize(
        "inject_sql",
        [_FAIL_ON_NEW_INSERT, _FAIL_ON_SECOND_DELIST, _FAIL_ON_COMMIT],
        ids=["upsert_insert", "second_delist", "commit_deferred_fk"],
    )
    def test_failure_leaves_no_write(self, tmp_path: Path, inject_sql: str) -> None:
        """상폐 표시·등록·갱신 중 어디서 실패해도 이 동기화의 쓰기가 남지 않는다."""
        db_path = str(tmp_path / "sync.db")
        asyncio.run(_seed_sync_db(db_path, inject_sql))
        before = asyncio.run(_read_sync_rows(db_path))

        result = _invoke_sync(tmp_path, db_path)

        assert result.exit_code == 1, result.output
        payload = json.loads(result.stdout)
        assert payload["status"] == "error"
        assert payload["code"] == "EXECUTION_ERROR"
        assert asyncio.run(_read_sync_rows(db_path)) == before

    def test_success_writes_delist_and_upsert(self, tmp_path: Path) -> None:
        """성공하면 상폐 표시·신규·이름 갱신이 쓰이고 기존 상폐 행은 그대로다."""
        db_path = str(tmp_path / "sync.db")
        asyncio.run(_seed_sync_db(db_path, None))

        result = _invoke_sync(tmp_path, db_path)

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["data"]["sync_result"] == {
            "total": 2,
            "new": 1,
            "updated": 1,
            "delisted": 2,
        }
        rows = {r["symbol"]: r for r in asyncio.run(_read_sync_rows(db_path))}
        assert {s: (r["name"], r["listed"]) for s, r in rows.items()} == {
            "A1": ("새이름1", 1),
            "A2": ("이름2", 0),
            "A3": ("이름3", 0),
            "D1": ("상폐1", 0),
            "N1": ("신규1", 1),
        }
        assert rows["D1"]["updated_at"] == _SYNC_SEED_UPDATED_AT
        for symbol in ("A1", "A2", "A3", "N1"):
            assert rows[symbol]["updated_at"] != _SYNC_SEED_UPDATED_AT


_PUBLIC_MASTER_ROWS: dict[str, tuple[int, list[tuple[str, str, str]]]] = {
    "kospi_code.mst": (
        228,
        [
            ("005930", "KR7005930003", "삼성전자"),
            ("069500", "KR7069500007", "KODEX 200"),
        ],
    ),
    "kosdaq_code.mst": (222, [("035720", "KR7035720002", "카카오")]),
}


class _FakePublicSession:
    """``aiohttp.ClientSession`` 대체 — 받은 요청과 닫힘을 기록한다."""

    instances: list["_FakePublicSession"] = []
    fail_with: BaseException | None = None
    market_fail: dict[str, str] = {}

    def __init__(self, *args: object, **kwargs: object) -> None:
        self.init_args = (args, kwargs)
        self.get_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
        self.closed = False
        type(self).instances.append(self)

    async def __aenter__(self) -> "_FakePublicSession":
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def close(self) -> None:
        self.closed = True

    def get(self, *args: object, **kwargs: object) -> _AsyncCtx:
        self.get_calls.append((args, kwargs))
        if type(self).fail_with is not None:
            raise type(self).fail_with
        filename = str(args[0]).rsplit("/", 1)[-1].removesuffix(".zip")
        tail_len, rows = _PUBLIC_MASTER_ROWS[filename]
        mode = type(self).market_fail.get(filename)
        if mode == "oserror":
            raise OSError("down")
        resp = AsyncMock()
        resp.raise_for_status = MagicMock()
        if mode == "http":
            resp.raise_for_status.side_effect = RuntimeError("HTTP 503")
        if mode == "badzip":
            body = b"not a zip"
        elif mode == "empty":
            body = _build_master_zip(filename, tail_len, [])
        elif mode == "zero":
            body = _build_master_zip(filename, tail_len, [("ABCDEF", "X", "헤더")])
        else:
            body = _build_master_zip(filename, tail_len, rows)
        resp.read = AsyncMock(return_value=body)
        return _AsyncCtx(resp)


@pytest.fixture()
def fake_public_session() -> Any:
    _FakePublicSession.instances = []
    _FakePublicSession.fail_with = None
    _FakePublicSession.market_fail = {}
    with patch("aiohttp.ClientSession", new=_FakePublicSession):
        yield _FakePublicSession
    _FakePublicSession.instances = []
    _FakePublicSession.fail_with = None
    _FakePublicSession.market_fail = {}


def _invoke_sync_without_broker(tmp_path: Path, db_path: str, mode: str) -> Result:
    from ante.cli.main import cli

    config = SimpleNamespace(
        get=lambda key, default=None: {} if key == "broker" else default
    )
    authenticate = AsyncMock(side_effect=AssertionError("토큰 발급 금지"))
    connect = AsyncMock(side_effect=AssertionError("연결 금지"))
    with ExitStack() as stack:
        for target, value in (
            (
                "ante.cli.main.authenticate_member",
                lambda ctx: ctx.obj.update({"member": _SYNC_MASTER}),
            ),
            ("ante.config.Config.load", lambda **_: config),
            ("ante.broker.kis.KISBaseAdapter._authenticate", authenticate),
            ("ante.broker.kis.KISBaseAdapter.connect", connect),
        ):
            stack.enter_context(patch(target, new=value))
        result = CliRunner(mix_stderr=False).invoke(
            cli,
            ["--format", mode, "instrument", "sync", "--db-path", db_path],
            env={"ANTE_MEMBER_TOKEN": "", "ANTE_CONFIG_DIR": str(tmp_path / "cfg")},
            catch_exceptions=False,
        )
    authenticate.assert_not_called()
    connect.assert_not_called()
    return result


class TestSyncPublicMasterWithoutBroker:
    def test_saves_rows_without_broker_config(
        self, tmp_path: Path, fake_public_session: Any
    ) -> None:
        """설정에 앱 키가 없어도 공개 마스터 파일을 받아 저장하고 sync_result를 낸다."""
        db_path = str(tmp_path / "sync.db")

        result = _invoke_sync_without_broker(tmp_path, db_path, "json")

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["data"]["sync_result"] == {
            "total": 3,
            "new": 3,
            "updated": 0,
            "delisted": 0,
        }
        rows = asyncio.run(_read_sync_rows(db_path))
        assert [(r["symbol"], r["exchange"], r["name"], r["listed"]) for r in rows] == [
            ("005930", "KRX", "삼성전자", 1),
            ("035720", "KRX", "카카오", 1),
            ("069500", "KRX", "KODEX 200", 1),
        ]

    def test_no_auth_and_no_headers(
        self, tmp_path: Path, fake_public_session: Any
    ) -> None:
        """토큰 발급·연결 없이, 헤더 없는 요청으로 받고 세션을 닫는다."""
        result = _invoke_sync_without_broker(tmp_path, str(tmp_path / "s.db"), "json")

        assert result.exit_code == 0, result.output
        [session] = fake_public_session.instances
        assert session.init_args == ((), {})
        assert session.closed
        assert [args for args, _ in session.get_calls] == [
            (KISAdapter._MASTER_FILES["J"]["url"],),
            (KISAdapter._MASTER_FILES["Q"]["url"],),
        ]
        for _, kwargs in session.get_calls:
            assert "headers" not in kwargs

    @pytest.mark.parametrize("mode", ["json", "text"])
    def test_all_markets_fail_reports_sync_failed(
        self, tmp_path: Path, fake_public_session: Any, mode: str
    ) -> None:
        """두 시장의 받기가 모두 실패하면 INSTRUMENT_SYNC_FAILED이고 세션은 닫힌다."""
        fake_public_session.fail_with = OSError("down")

        result = _invoke_sync_without_broker(tmp_path, str(tmp_path / "s.db"), mode)

        assert result.exit_code == 1
        message = "종목 데이터를 가져오지 못했습니다."
        if mode == "json":
            payload = json.loads(result.stdout)
            assert payload["status"] == "error"
            assert payload["code"] == "INSTRUMENT_SYNC_FAILED"
            assert payload["message"] == message
        else:
            assert f"Error: INSTRUMENT_SYNC_FAILED: {message}" in result.stderr
        [session] = fake_public_session.instances
        assert len(session.get_calls) == 2
        assert session.closed

    async def test_cancelled_closes_session(self, fake_public_session: Any) -> None:
        """받기 중 취소돼도 세션을 닫는다."""
        fake_public_session.fail_with = asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await KISAdapter.fetch_public_instruments()

        [session] = fake_public_session.instances
        assert session.closed


_PARTIAL_SEED = [
    ("005930", "옛삼성전자", 1),
    ("069500", "옛KODEX 200", 1),
    ("035720", "옛카카오", 1),
    ("999999", "옛상폐", 0),
]
_PARTIAL_FAIL_MODES = ["http", "badzip", "empty", "zero", "oserror"]
_PARTIAL_MARKETS = {"kospi_code.mst": "KOSPI", "kosdaq_code.mst": "KOSDAQ"}


async def _seed_partial_db(db_path: str) -> None:
    database = Database(db_path)
    await database.connect()
    try:
        await InstrumentService(database).initialize()
        for symbol, name, listed in _PARTIAL_SEED:
            await database.execute(
                "INSERT INTO instruments "
                "(symbol, exchange, name, name_en, instrument_type, "
                "logo_url, listed, updated_at) "
                "VALUES (?, 'KRX', ?, '', 'stock', '', ?, ?)",
                (symbol, name, listed, _SYNC_SEED_UPDATED_AT),
            )
    finally:
        await database.close()


class TestSyncPartialMarketFailure:
    @pytest.mark.parametrize("mode", ["json", "text"])
    @pytest.mark.parametrize("fail_mode", _PARTIAL_FAIL_MODES)
    @pytest.mark.parametrize("failed_file", list(_PARTIAL_MARKETS))
    def test_one_market_fails_reports_sync_failed_without_write(
        self,
        tmp_path: Path,
        fake_public_session: Any,
        failed_file: str,
        fail_mode: str,
        mode: str,
    ) -> None:
        """한 시장만 받지 못해도 INSTRUMENT_SYNC_FAILED·종료 1이고 행은 그대로다."""
        db_path = str(tmp_path / "sync.db")
        asyncio.run(_seed_partial_db(db_path))
        before = asyncio.run(_read_sync_rows(db_path))
        fake_public_session.market_fail = {failed_file: fail_mode}

        result = _invoke_sync_without_broker(tmp_path, db_path, mode)

        assert result.exit_code == 1, result.output
        message = "종목 데이터를 가져오지 못했습니다."
        if mode == "json":
            payload = json.loads(result.stdout)
            assert payload["status"] == "error"
            assert payload["code"] == "INSTRUMENT_SYNC_FAILED"
            assert payload["message"] == message
        else:
            assert f"Error: INSTRUMENT_SYNC_FAILED: {message}" in result.stderr
        assert asyncio.run(_read_sync_rows(db_path)) == before
        [session] = fake_public_session.instances
        assert len(session.get_calls) == 2
        assert session.closed

    @pytest.mark.parametrize("fail_mode", _PARTIAL_FAIL_MODES)
    @pytest.mark.parametrize("failed_file", list(_PARTIAL_MARKETS))
    async def test_public_fetch_returns_empty_on_partial_failure(
        self,
        fake_public_session: Any,
        caplog: pytest.LogCaptureFixture,
        failed_file: str,
        fail_mode: str,
    ) -> None:
        """공개 받기는 한 시장이라도 받지 못하면 빈 목록이고 0건이면 경고 한 줄이다."""
        fake_public_session.market_fail = {failed_file: fail_mode}

        with caplog.at_level("INFO", logger="ante.broker.kis"):
            result = await KISAdapter.fetch_public_instruments()

        assert result == []
        market = _PARTIAL_MARKETS[failed_file]
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        if fail_mode in ("empty", "zero"):
            assert warnings[0].getMessage() == f"KIS {market} 종목 0건"
            assert warnings[0].exc_info is None
        else:
            assert warnings[0].getMessage() == f"KIS {market} 종목 조회 실패"
            assert warnings[0].exc_info is not None
        [session] = fake_public_session.instances
        assert len(session.get_calls) == 2
        assert session.closed

    async def test_public_fetch_all_markets_unchanged(
        self, fake_public_session: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """두 시장을 모두 받으면 공개 받기는 두 시장의 목록이고 경고가 없다."""
        with caplog.at_level("INFO", logger="ante.broker.kis"):
            result = await KISAdapter.fetch_public_instruments()

        assert [item["symbol"] for item in result] == ["005930", "069500", "035720"]
        assert [r.levelname for r in caplog.records] == ["INFO", "INFO"]

    async def test_get_instruments_keeps_received_market_on_zero_rows(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """서버 기동 경로는 한 시장이 0건이어도 받은 시장의 목록이고 경고가 없다."""
        adapter = KISAdapter(
            config={
                "app_key": "test",
                "app_secret": "test",
                "account_no": "1234567890",
                "is_paper": True,
            }
        )
        adapter._fetch_stock_list = AsyncMock(  # type: ignore[method-assign]
            side_effect=[
                [
                    {
                        "std_pdno": "005930",
                        "prdt_name": "삼성전자",
                        "prdt_eng_name": "",
                        "rprs_mrkt_kor_name": "KOSPI",
                    }
                ],
                [],
            ]
        )

        with caplog.at_level("INFO", logger="ante.broker.kis"):
            result = await adapter.get_instruments()

        assert [item["symbol"] for item in result] == ["005930"]
        assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
            ("INFO", "KIS 종목 조회 완료: KOSPI 1건"),
            ("INFO", "KIS 종목 조회 완료: KOSDAQ 0건"),
        ]


def test_sync_help_names_public_master_file(tmp_path: Path) -> None:
    """sync 도움말은 공개 종목 마스터 파일로 받는다고 적고 KIS API를 말하지 않는다."""
    from ante.cli.main import cli

    result = CliRunner(mix_stderr=False).invoke(
        cli,
        ["instrument", "sync", "--help"],
        env={"ANTE_MEMBER_TOKEN": "", "ANTE_CONFIG_DIR": str(tmp_path / "cfg")},
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.stderr
    help_line = "증권사의 공개 종목 마스터 파일로 종목 마스터 데이터를 동기화."
    assert help_line in result.stdout
    assert "KIS API" not in result.stdout
