"""계좌의 거래소와 통화와 시간대가 증권사 타입의 프리셋과 짝이 맞는가 (#3895).

정본은 ``docs/specs/account/04-account-service.md`` 의 「증권사 타입과의 짝」이다.
기대는 프리셋에서 계산하지 않고 글자로 적는다. 모두 실제 DB로 본다.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import itertools
import json
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from ante import main
from ante.account import service as service_module
from ante.account.crypto import encrypt_credentials
from ante.account.errors import (
    AccountBrokerMismatchError,
    AccountError,
    InvalidBrokerTypeError,
    InvalidExchangeError,
)
from ante.account.models import Account, AccountStatus, TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.account.service import AccountService
from ante.bot import BotConfig, BotManager, BotStatus
from ante.contracts.error_registry import EXCEPTION_TO_SPEC
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.member.models import Member, MemberRole, MemberStatus, MemberType
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    StrategyContext,
    StrategyMeta,
)
from ante.strategy.exceptions import IncompatibleExchangeError
from ante.strategy.loader import StrategyLoader
from ante.strategy.registry import StrategyRegistry
from ante.strategy.validator import StrategyValidator, validate_exchange
from tests.fixtures.upgrade import MANIFEST, restore

MISMATCH = "ACCOUNT_BROKER_MISMATCH"
STORED = "ACCOUNT_BROKER_MISMATCH_STORED"

TYPES = ("kis-domestic", "test", "mock", "kis-overseas")
EXCHANGES = ("KRX", "NYSE", "NASDAQ", "AMEX", "TEST", "US")
CURRENCIES = ("KRW", "USD")
TIMEZONES = ("Asia/Seoul", "America/New_York", "ROK")
GRID = list(itertools.product(TYPES, EXCHANGES, CURRENCIES, TIMEZONES))

DOMESTIC = ("KRX", "KRW", "Asia/Seoul")
REQUIRED = {
    "kis-domestic": DOMESTIC,
    "kis-overseas": ("US", "USD", "America/New_York"),
}
"실제 시장의 타입마다 필요한 세 칸."
FIELDS = ("exchange", "currency", "timezone")
CREDENTIALS = {"app_key": "k", "app_secret": "s", "account_no": "1"}


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(str(tmp_path / "pairing.db"))
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
async def service(db: Database) -> AccountService:
    svc = AccountService(db, EventBus())
    await svc.initialize()
    return svc


def _account(
    account_id: str,
    broker_type: str,
    exchange: str,
    currency: str,
    timezone: Any,
    **extra: Any,
) -> Account:
    values: dict[str, Any] = {"credentials": dict(CREDENTIALS), **extra}
    return Account(
        account_id=account_id,
        name=account_id,
        exchange=exchange,
        currency=currency,
        timezone=timezone,
        broker_type=broker_type,
        **values,
    )


async def _row(db: Database, account_id: str) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT * FROM accounts WHERE account_id=?", (account_id,))
    return None if row is None else dict(row)


async def _store(
    db: Database,
    account_id: str,
    broker_type: str,
    exchange: str,
    currency: str,
    timezone: str,
    status: str = "active",
) -> None:
    """검사를 지나지 않고 행을 직접 넣는다(옛 버전이 남긴 행)."""
    await db.execute(
        "INSERT INTO accounts (account_id, name, exchange, currency, timezone, "
        "broker_type, credentials, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            account_id,
            account_id,
            exchange,
            currency,
            timezone,
            broker_type,
            encrypt_credentials(dict(CREDENTIALS)),
            status,
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
        ),
    )


async def _boot(db: Database) -> AccountService:
    svc = AccountService(db, EventBus())
    await svc.initialize()
    return svc


async def _verdicts(db: Database, service: AccountService) -> dict[tuple, str]:
    """전수 표의 칸마다 만들어 보고 ``created`` 나 오류 코드를 적는다."""
    out: dict[tuple, str] = {}
    for number, cell in enumerate(GRID):
        account_id = f"cell-{number}"
        try:
            await service.create(_account(account_id, *cell))
        except AccountError as exc:
            out[cell] = exc.code
            assert service.get_sync(account_id) is None, cell
            assert await _row(db, account_id) is None, cell
            if exc.code == MISMATCH:
                _assert_names_every_field(str(exc), cell[1:], REQUIRED[cell[0]])
        else:
            out[cell] = "created"
            row = await _row(db, account_id)
            assert row is not None, cell
            assert tuple(row[f] for f in FIELDS) == cell[1:], cell
    return out


def _assert_names_every_field(
    message: str, values: tuple[str, ...], pair: tuple[str, ...]
) -> None:
    for field, value, required in zip(FIELDS, values, pair, strict=True):
        wrong = f"{field} {value!r}(필요한 값 {required!r})"
        assert (wrong in message) is (value != required), (field, message)
        assert (f"{field} " in message) is (value != required), (field, message)


def _expected(cell: tuple[str, str, str, str]) -> str:
    if cell[1:] == REQUIRED.get(cell[0], cell[1:]):
        return "created"
    return MISMATCH


def _accepted_before(cell: tuple[str, str, str, str]) -> bool:
    """짝의 검사가 없던 때의 판정: 어휘의 다섯과 등록된 타입."""
    broker_type, exchange, _, _ = cell
    return (
        exchange in {"KRX", "NYSE", "NASDAQ", "AMEX", "TEST"}
        and broker_type != "kis-overseas"
    )


class TestCreate:
    @pytest.mark.parametrize("opened", [False, True], ids=["product", "mock-opened"])
    async def test_every_combination(
        self,
        db: Database,
        service: AccountService,
        monkeypatch: pytest.MonkeyPatch,
        opened: bool,
    ) -> None:
        """144칸. e2e 하네스가 가상 전용의 집합에서 ``mock`` 을 빼도 답이 같다."""
        if opened:
            monkeypatch.setattr(
                service_module, "VIRTUAL_ONLY_BROKER_TYPES", frozenset({"test"})
            )
        verdicts = await _verdicts(db, service)
        assert len(verdicts) == 144
        assert verdicts == {cell: _expected(cell) for cell in GRID}
        counts = {
            t: sum(v == "created" for c, v in verdicts.items() if c[0] == t)
            for t in TYPES
        }
        assert counts == {"kis-domestic": 1, "test": 36, "mock": 36, "kis-overseas": 1}

        now_refused = [
            c for c in GRID if _accepted_before(c) and verdicts[c] != "created"
        ]
        now_created = [
            c for c in GRID if not _accepted_before(c) and verdicts[c] == "created"
        ]
        assert len(now_refused) == 29
        assert {c[0] for c in now_refused} == {"kis-domestic"}
        assert len(now_created) == 13
        assert {(c[0], c[1]) for c in now_created} == {
            ("test", "US"),
            ("mock", "US"),
            ("kis-overseas", "US"),
        }

    @pytest.mark.parametrize(
        ("currency", "timezone"),
        [
            ("", "Asia/Seoul"),
            ("KRW", ""),
            ("KRW", None),
            ("krw", "Asia/Seoul"),
            ("KRW ", "Asia/Seoul"),
        ],
        ids=[
            "blank-currency",
            "blank-timezone",
            "none-timezone",
            "lower-case-currency",
            "trailing-space",
        ],
    )
    async def test_values_are_compared_letter_by_letter(
        self, db: Database, service: AccountService, currency: str, timezone: Any
    ) -> None:
        with pytest.raises(AccountError) as caught:
            await service.create(
                _account("blank", "kis-domestic", "KRX", currency, timezone)
            )
        assert caught.value.code == MISMATCH
        assert await _row(db, "blank") is None

    @pytest.mark.parametrize(
        "cell",
        [
            ("NYSE", "KRW", "Asia/Seoul"),
            ("KRX", "USD", "Asia/Seoul"),
            ("KRX", "KRW", "Asia/Tokyo"),
        ],
        ids=FIELDS,
    )
    async def test_live_accounts_are_checked_too(
        self, db: Database, service: AccountService, cell: tuple[str, str, str]
    ) -> None:
        with pytest.raises(AccountBrokerMismatchError):
            await service.create(
                _account("live", "kis-domestic", *cell, trading_mode=TradingMode.LIVE)
            )
        assert service.get_sync("live") is None
        assert await _row(db, "live") is None
        created = await service.create(
            _account("live", "kis-domestic", *DOMESTIC, trading_mode=TradingMode.LIVE)
        )
        assert created.trading_mode is TradingMode.LIVE

    async def test_a_new_preset_is_paired_without_naming_it(
        self,
        db: Database,
        service: AccountService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """국내가 아닌 실제 시장의 프리셋을 더하면 그 값과 견준다."""
        monkeypatch.setitem(
            BROKER_PRESETS,
            "us-probe",
            dataclasses.replace(
                BROKER_PRESETS["kis-domestic"],
                exchange="US",
                currency="USD",
                timezone="America/New_York",
                required_credentials=[],
            ),
        )
        for number, cell in enumerate(
            [
                ("NYSE", "USD", "America/New_York"),
                ("US", "KRW", "America/New_York"),
                ("US", "USD", "Asia/Seoul"),
                ("US", "USD", "US/Eastern"),
                DOMESTIC,
            ]
        ):
            with pytest.raises(AccountBrokerMismatchError):
                await service.create(_account(f"bad-{number}", "us-probe", *cell))
        await service.create(
            _account("good", "us-probe", "US", "USD", "America/New_York")
        )
        with pytest.raises(AccountBrokerMismatchError):
            await service.update("good", timezone="Asia/Seoul")
        row = await _row(db, "good")
        assert row is not None and row["timezone"] == "America/New_York"

    @pytest.mark.parametrize("exchange", ["LSE", "*", ""])
    async def test_unknown_exchange_stays_a_vocabulary_error(
        self, service: AccountService, exchange: str
    ) -> None:
        with pytest.raises(InvalidExchangeError):
            await service.create(
                _account("lse", "kis-domestic", exchange, "USD", "America/New_York")
            )

    async def test_unknown_type_stays_a_type_error(
        self, service: AccountService
    ) -> None:
        with pytest.raises(InvalidBrokerTypeError):
            await service.create(
                _account("over", "no-such-type", "US", "USD", "America/New_York")
            )

    async def test_mismatch_is_reported_before_credentials(
        self, service: AccountService
    ) -> None:
        with pytest.raises(AccountError) as caught:
            await service.create(
                _account(
                    "order", "kis-domestic", "US", "KRW", "Asia/Seoul", credentials={}
                )
            )
        assert caught.value.code == MISMATCH

    async def test_seed_path_is_checked_too(
        self, db: Database, service: AccountService
    ) -> None:
        with pytest.raises(AccountError) as caught:
            await service._create_seed_account(
                _account("domestic", "kis-domestic", "TEST", "KRW", "Asia/Seoul")
            )
        assert caught.value.code == MISMATCH
        assert await _row(db, "domestic") is None

    async def test_trading_hours_and_rates_are_not_compared(
        self, db: Database, service: AccountService
    ) -> None:
        await service.create(
            _account(
                "own-terms",
                "kis-domestic",
                *DOMESTIC,
                trading_hours_start="08:00",
                trading_hours_end="20:00",
                buy_commission_rate=Decimal("0.00001"),
                sell_commission_rate=Decimal("0.00002"),
                market_order_reserve_buffer_rate=Decimal("0.03"),
            )
        )
        row = await _row(db, "own-terms")
        assert row is not None
        assert (row["trading_hours_start"], row["trading_hours_end"]) == (
            "08:00",
            "20:00",
        )

    @pytest.mark.parametrize("broker_type", sorted(BROKER_PRESETS))
    async def test_every_preset_pairs_with_itself(
        self, service: AccountService, broker_type: str
    ) -> None:
        preset = BROKER_PRESETS[broker_type]
        created = await service.create(
            _account(
                "preset",
                broker_type,
                preset.exchange,
                preset.currency,
                preset.timezone,
            )
        )
        assert created.exchange == preset.exchange

    @pytest.mark.parametrize(
        ("broker_type", "stored"),
        [
            ("kis-domestic", ("KRX", "KRW", "Asia/Seoul")),
            ("test", ("TEST", "KRW", "Asia/Seoul")),
            ("mock", ("TEST", "KRW", "Asia/Seoul")),
        ],
    )
    async def test_accounts_made_from_presets_are_stored_as_before(
        self,
        db: Database,
        service: AccountService,
        broker_type: str,
        stored: tuple[str, str, str],
    ) -> None:
        await service.create(_account("same", broker_type, *stored))
        row = await _row(db, "same")
        assert row is not None
        assert (row["exchange"], row["currency"], row["timezone"]) == stored
        assert row["status"] == "active"


async def _snapshot(
    db: Database, service: AccountService, account_id: str
) -> tuple[Account, dict[str, Any] | None]:
    return copy.deepcopy(await service.get(account_id)), await _row(db, account_id)


class TestTimezoneRepair:
    @pytest.mark.parametrize("via", ["update", "repair_timezone"])
    @pytest.mark.parametrize("stored", ["Not/AZone", "ROK"])
    @pytest.mark.parametrize("broker_type", TYPES)
    @pytest.mark.parametrize("new", TIMEZONES)
    async def test_every_type_and_timezone(
        self, db: Database, broker_type: str, new: str, stored: str, via: str
    ) -> None:
        exchange, currency, zone = REQUIRED.get(broker_type, ("TEST", "KRW", new))
        await _seed_table(db)
        await _store(db, "acc", broker_type, exchange, currency, stored)
        service = await _boot(db)
        before = await _snapshot(db, service, "acc")
        assert before[0].timezone_invalid is (stored == "Not/AZone")

        async def change() -> Account:
            if via == "update":
                return await service.update("acc", timezone=new)
            return await service.repair_timezone("acc", new)

        if new != zone:
            with pytest.raises(AccountError) as caught:
                await change()
            assert caught.value.code == MISMATCH
            assert await _snapshot(db, service, "acc") == before
            return
        changed = await change()
        assert (changed.timezone, changed.timezone_invalid) == (new, False)
        row = await _row(db, "acc")
        assert row is not None and row["timezone"] == new

    @pytest.mark.parametrize("mode", list(TradingMode))
    @pytest.mark.parametrize("suspended", [False, True], ids=["active", "suspended"])
    @pytest.mark.parametrize("running", [False, True], ids=["cold", "running"])
    @pytest.mark.parametrize(
        "extra", [{}, {"name": "바뀐 이름"}], ids=["alone", "with-name"]
    )
    async def test_refused_in_every_state(
        self,
        db: Database,
        service: AccountService,
        mode: TradingMode,
        suspended: bool,
        running: bool,
        extra: dict[str, Any],
    ) -> None:
        """거래 모드, 상태, 서버의 실행, 함께 고치는 칸과 상관없이 거부한다."""
        await service.create(
            _account("acc", "kis-domestic", *DOMESTIC, trading_mode=mode)
        )
        if suspended:
            await service.suspend("acc", reason="시험", suspended_by="t")
        if running:
            service.mark_runtime_started()
        before = await _snapshot(db, service, "acc")
        with pytest.raises(AccountBrokerMismatchError):
            await service.update("acc", timezone="Asia/Tokyo", **extra)
        assert await _snapshot(db, service, "acc") == before

    async def test_none_is_refused_before_memory_changes(
        self, db: Database, service: AccountService
    ) -> None:
        await service.create(_account("acc", "kis-domestic", *DOMESTIC))
        before = await _snapshot(db, service, "acc")
        with pytest.raises(AccountError) as caught:
            await service.update("acc", timezone=None, name="바뀐 이름")
        assert caught.value.code == MISMATCH
        assert await _snapshot(db, service, "acc") == before

    @pytest.mark.parametrize("value", ["KST", ""])
    async def test_not_iana_stays_a_value_error(
        self, db: Database, service: AccountService, value: str
    ) -> None:
        await service.create(_account("acc", "kis-domestic", *DOMESTIC))
        before = await _snapshot(db, service, "acc")
        with pytest.raises(ValueError, match="invalid IANA timezone"):
            await service.repair_timezone("acc", value)
        assert await _snapshot(db, service, "acc") == before


async def _seed_table(db: Database) -> None:
    """``accounts`` 표만 만든다."""
    await _boot(db)


ROWS: dict[str, tuple[tuple[str, str, str, str], str, tuple[str, ...]]] = {
    "fits": (("kis-domestic", "KRX", "KRW", "Asia/Seoul"), "active", ()),
    "exchange": (
        ("kis-domestic", "NYSE", "KRW", "Asia/Seoul"),
        "active",
        ("exchange",),
    ),
    "currency": (
        ("kis-domestic", "KRX", "USD", "Asia/Seoul"),
        "suspended",
        ("currency",),
    ),
    "timezone": (
        ("kis-domestic", "KRX", "KRW", "America/New_York"),
        "active",
        ("timezone",),
    ),
    "alias": (("kis-domestic", "KRX", "KRW", "ROK"), "active", ("timezone",)),
    "all-three": (
        ("kis-domestic", "TEST", "USD", "America/New_York"),
        "active",
        FIELDS,
    ),
    "broken-tz": (("kis-domestic", "KRX", "KRW", "Not/AZone"), "active", ()),
    "broken-both": (
        ("kis-domestic", "LSE", "KRW", "Not/AZone"),
        "active",
        ("exchange",),
    ),
    "fake-test": (("test", "NYSE", "USD", "America/New_York"), "active", ()),
    "fake-mock": (("mock", "KRX", "USD", "ROK"), "active", ()),
    "old-type": (("no-such-type", "NYSE", "USD", "America/New_York"), "active", ()),
    "old-us": (
        ("kis-overseas", "NYSE", "USD", "America/New_York"),
        "active",
        ("exchange",),
    ),
    "deleted": (("kis-domestic", "NYSE", "USD", "ROK"), "deleted", ()),
}
"행마다 (타입, 세 칸), 상태, 경고가 이르는 칸."

KEPT = (
    "exchange",
    "currency",
    "timezone",
    "alias",
    "all-three",
    "broken-tz",
    "old-type",
    "old-us",
)
"어긋난 채 저장돼도 전과 같이 쓰는 계좌의 ``ROWS`` 의 열쇠."


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and STORED in r.getMessage()
    ]


class TestStoredRows:
    async def test_mismatched_rows_load_as_stored_and_warn_once(
        self, db: Database, caplog: pytest.LogCaptureFixture
    ) -> None:
        await _seed_table(db)
        for account_id, (cell, status, _) in ROWS.items():
            await _store(db, account_id, *cell, status=status)
        rows = {a: await _row(db, a) for a in ROWS}

        caplog.clear()
        with caplog.at_level(logging.WARNING):
            service = await _boot(db)

        assert {a.account_id for a in await service.list()} == set(ROWS) - {"deleted"}
        lines = _warnings(caplog)
        for account_id, (cell, status, fields) in ROWS.items():
            loaded = await service.get(account_id)
            assert (
                loaded.broker_type,
                loaded.exchange,
                loaded.currency,
                loaded.timezone,
            ) == cell
            assert loaded.status.value == status
            mine = [line for line in lines if f"account_id={account_id} " in line]
            assert len(mine) == (1 if fields else 0), (account_id, mine)
            if fields:
                self._assert_line(mine[0], cell[1:], fields, REQUIRED[cell[0]])
        assert len(lines) == sum(bool(fields) for _, _, fields in ROWS.values())
        assert {a: await _row(db, a) for a in ROWS} == rows

    @staticmethod
    def _assert_line(
        line: str,
        cell: tuple[str, ...],
        fields: tuple[str, ...],
        pair: tuple[str, ...],
    ) -> None:
        for field, value, required in zip(FIELDS, cell, pair, strict=True):
            told = f"{field} {value!r}(필요한 값 {required!r})" in line
            assert told is (field in fields), (field, line)
        assert ("ante account repair-timezone" in line) is ("timezone" in fields)
        assert ("ante account create" in line) is bool(
            {"exchange", "currency"} & set(fields)
        )

    async def test_the_warning_carries_no_secret_and_is_not_repeated(
        self, db: Database, caplog: pytest.LogCaptureFixture
    ) -> None:
        """글 전체를 견준다. 초기화 뒤의 조회는 경고를 더하지 않는다."""
        await _seed_table(db)
        for account_id, status in (("acc", "active"), ("gone", "deleted")):
            await _store(
                db, account_id, "kis-domestic", "NYSE", "USD", "ROK", status=status
            )
        await db.execute(
            "UPDATE accounts SET broker_config=?",
            (json.dumps({"account_product": "secret-config"}),),
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            service = await _boot(db)
            for _ in range(2):
                await service.get("acc")
                await service.get("gone")
                await service.list()
                await service.list(AccountStatus.DELETED)
        assert _warnings(caplog) == [
            "ACCOUNT_BROKER_MISMATCH_STORED: 저장된 계좌가 증권사 타입의 프리셋과 "
            "다릅니다(저장된 통화는 계좌의 조회에만 보이고, 금액의 단위와 판정은 "
            "증권사 타입의 통화를 따릅니다): account_id=acc broker_type=kis-domestic "
            "exchange 'NYSE'(필요한 값 'KRX'), currency 'USD'(필요한 값 'KRW'), "
            "timezone 'ROK'(필요한 값 'Asia/Seoul'). "
            "시간대는 서버를 끈 상태에서 `ante account repair-timezone acc "
            "Asia/Seoul`로 고치세요. "
            "거래소와 통화는 고칠 수 없으니 `ante account create`로 새 계좌를 만드세요."
        ]

    async def test_matching_rows_are_silent(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """v0.12.0이 만든 DB의 계좌는 모두 짝이 맞는다."""
        restore(tmp_path)
        monkeypatch.setenv("ANTE_DB_ENCRYPTION_KEY", MANIFEST["encryption_key"])
        database = Database(str(tmp_path / "config" / "db" / "ante.db"))
        await database.connect()
        try:
            with caplog.at_level(logging.INFO):
                service = await _boot(database)
            types = {a.broker_type for a in await service.list()}
        finally:
            await database.close()
        assert "kis-domestic" in types
        assert any("초기화 완료" in r.getMessage() for r in caplog.records)
        assert _warnings(caplog) == []

    async def test_wrong_exchange_does_not_block_the_right_timezone(
        self, db: Database
    ) -> None:
        await _seed_table(db)
        await _store(db, "acc", "kis-domestic", "NYSE", "USD", "America/New_York")
        service = await _boot(db)
        await service.repair_timezone("acc", "Asia/Seoul")
        row = await _row(db, "acc")
        assert row is not None
        assert tuple(row[f] for f in FIELDS) == ("NYSE", "USD", "Asia/Seoul")

    @pytest.mark.parametrize("key", KEPT)
    async def test_other_fields_stay_editable(self, db: Database, key: str) -> None:
        cell = ROWS[key][0]
        await _seed_table(db)
        await _store(db, "acc", *cell)
        service = await _boot(db)
        await service.update("acc", name="새 이름", trading_hours_end="15:20")
        await service.update("acc", credentials={**CREDENTIALS, "app_key": "new"})
        await service.update("acc", broker_config={"is_paper": True})

        reloaded = await (await _boot(db)).get("acc")
        assert (reloaded.name, reloaded.trading_hours_end) == ("새 이름", "15:20")
        assert reloaded.credentials["app_key"] == "new"
        assert reloaded.broker_config == {"is_paper": True}
        assert (reloaded.exchange, reloaded.currency, reloaded.timezone) == cell[1:]

    async def test_boot_and_setting_migration_go_through(self, db: Database) -> None:
        """기동의 계좌 단계 전체: 읽기와 ``broker.is_paper`` 의 이관."""
        keys = ("exchange", "currency", "timezone", "alias", "all-three")
        await _seed_table(db)
        for key in keys:
            await _store(db, key, *ROWS[key][0])
        services: Any = SimpleNamespace(
            db=db,
            eventbus=EventBus(),
            account_service=None,
            config=SimpleNamespace(
                get=lambda name: True if name == "broker.is_paper" else None
            ),
        )
        await main._init_account(services)
        for key in keys:
            row = await _row(db, key)
            assert row is not None
            assert json.loads(row["broker_config"]) == {"is_paper": True}
            assert (row["exchange"], row["currency"], row["timezone"]) == ROWS[key][0][
                1:
            ]


class _Data(DataProvider):
    async def get_ohlcv(self, symbol, timeframe="1d", limit=100):
        raise AssertionError("봇이 데이터를 읽었다")

    async def get_current_price(self, symbol):
        return 100.0

    async def get_indicator(self, symbol, indicator, params=None):
        return {}


class _Portfolio(PortfolioView):
    def get_positions(self, bot_id):
        return {}

    def get_balance(self, bot_id):
        return {"total": 0.0, "available": 0.0}


class _Orders(OrderView):
    def get_open_orders(self, bot_id):
        return []


class _Contexts:
    def create(self, config: BotConfig) -> StrategyContext:
        return StrategyContext(
            bot_id=config.bot_id,
            data_provider=_Data(),
            portfolio=_Portfolio(),
            order_view=_Orders(),
        )


@asynccontextmanager
async def _daemon(db: Database) -> AsyncIterator[tuple[AccountService, BotManager]]:
    """같은 DB 위에 계좌 서비스와 봇 관리자를 새로 세운다(재기동). 끝에 멈춘다."""
    bus = EventBus()
    accounts = AccountService(db, bus)
    await accounts.initialize()
    manager = BotManager(
        eventbus=bus,
        db=db,
        context_factory=_Contexts(),  # type: ignore[arg-type]
        account_service=accounts,
    )
    await manager.initialize()
    try:
        yield accounts, manager
    finally:
        await asyncio.wait_for(manager.stop_all(), timeout=10)


@pytest.mark.parametrize("key", KEPT)
class TestMismatchedAccountKeepsWorking:
    """어긋난 채 저장된 계좌의 정지와 재개, 삭제, 재기동, 봇은 전과 같다."""

    @pytest.fixture
    async def stored(self, db: Database, key: str) -> dict[str, Any]:
        await _seed_table(db)
        await _store(db, "acc", *ROWS[key][0])
        row = await _row(db, "acc")
        assert row is not None
        return row

    @staticmethod
    async def _changed(db: Database, stored: dict[str, Any]) -> dict[str, Any]:
        """저장된 때와 달라진 칸. 고친 시각은 뺀다."""
        row = await _row(db, "acc")
        assert row is not None
        return {k: v for k, v in row.items() if v != stored[k] and k != "updated_at"}

    async def test_suspend_and_activate(
        self, db: Database, stored: dict[str, Any]
    ) -> None:
        service = await _boot(db)
        await service.suspend("acc", reason="시험", suspended_by="t")
        assert await self._changed(db, stored) == {"status": "suspended"}
        await service.activate("acc", activated_by="t")
        assert await self._changed(db, stored) == {}

    async def test_delete(self, db: Database, stored: dict[str, Any]) -> None:
        service = await _boot(db)
        await service.delete("acc", deleted_by="t")
        assert await self._changed(db, stored) == {"status": "deleted"}
        assert await (await _boot(db)).list() == []

    async def test_reads_after_restarts(
        self, db: Database, stored: dict[str, Any], key: str
    ) -> None:
        first = await (await _boot(db)).get("acc")
        service = await _boot(db)
        assert await service.get("acc") == first
        assert await service.list() == [first]
        assert (first.broker_type, *(getattr(first, f) for f in FIELDS)) == ROWS[key][0]
        assert await self._changed(db, stored) == {}

    async def test_bot_is_created_started_and_restored(
        self, db: Database, stored: dict[str, Any], tmp_path: Path
    ) -> None:
        source = tmp_path / "any_market.py"
        source.write_text(
            "from ante.strategy import Strategy, StrategyMeta\n\n\n"
            "class AnyMarket(Strategy):\n"
            "    meta = StrategyMeta(\n"
            '        name="any_market", version="1.0.0", description="d", '
            'exchange="*"\n'
            "    )\n\n"
            "    async def on_step(self, context):\n"
            "        return []\n",
            encoding="utf-8",
        )
        registry = StrategyRegistry(db)
        await registry.initialize()
        record = await registry.register(
            source, StrategyMeta(name="any_market", version="1.0.0", description="d")
        )
        config = BotConfig(
            bot_id="bot-1", strategy_id=record.strategy_id, account_id="acc"
        )
        async with _daemon(db) as (_, manager):
            await manager.create_bot(config, StrategyLoader.load(source))
            await manager.start_bot("bot-1")
            bot = manager.get_bot("bot-1")
            assert bot is not None and bot.status is BotStatus.RUNNING

        async with _daemon(db) as (_, manager):
            assert await manager.restore_bots() == 1
            bot = manager.get_bot("bot-1")
            assert bot is not None and bot.config.account_id == "acc"
            await manager.start_bot("bot-1")
            assert bot.status is BotStatus.RUNNING
        assert await self._changed(db, stored) == {}


class TestStrategyExchange:
    def test_a_strategy_only_attaches_to_its_own_exchange(self) -> None:
        """42칸. ``NYSE`` 와 ``NASDAQ`` 과 ``AMEX`` 는 ``US`` 계좌에 붙지 않는다."""
        attached = set()
        cells = list(itertools.product((*EXCHANGES, "*"), EXCHANGES))
        for strategy, account in cells:
            try:
                validate_exchange(strategy, account)
            except IncompatibleExchangeError:
                continue
            attached.add((strategy, account))
        assert len(cells) == 42
        assert attached == {(e, e) for e in EXCHANGES} | {("*", e) for e in EXCHANGES}

    @pytest.mark.parametrize(("exchange", "valid"), [("US", True), ("USA", False)])
    def test_static_validation_knows_us(
        self, tmp_path: Path, exchange: str, valid: bool
    ) -> None:
        path = tmp_path / "us_strategy.py"
        path.write_text(
            "from ante.strategy.base import Strategy, StrategyMeta\n\n\n"
            "class UsStrategy(Strategy):\n"
            "    meta = StrategyMeta(\n"
            '        name="us", version="1.0.0", description="d", '
            f'exchange="{exchange}", symbols=["AAPL"]\n'
            "    )\n\n"
            "    async def on_step(self, context):\n"
            "        return []\n",
            encoding="utf-8",
        )
        result = StrategyValidator().validate(path)
        assert result.valid is valid, result.errors
        assert any("Invalid exchange value" in e for e in result.errors) is not valid


_MASTER = Member(
    member_id="m",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="m",
    status=MemberStatus.ACTIVE,
    scopes=[],
)


def _repair(config_dir: Path, new_timezone: str, fmt: str) -> Any:
    from ante.cli.main import cli

    args = ["--config-dir", str(config_dir), "--format", fmt]
    with (
        patch(
            "ante.cli.main.authenticate_member",
            side_effect=lambda ctx: ctx.obj.update({"member": _MASTER}),
        ),
        patch("ante.cli.cold_path.is_active_runtime", return_value=False),
    ):
        return CliRunner(mix_stderr=False).invoke(
            cli, [*args, "account", "repair-timezone", "acc", new_timezone]
        )


def test_the_refusal_is_registered_as_a_validation_error() -> None:
    spec = EXCEPTION_TO_SPEC[AccountBrokerMismatchError]
    assert (spec.code, spec.category, spec.exit_code) == (MISMATCH, "validation", 1)


class TestRepairCommand:
    @pytest.fixture
    def config_dir(self, tmp_path: Path) -> Path:
        path = tmp_path / "cfg"
        (path / "db").mkdir(parents=True)

        async def seed() -> None:
            database = Database(str(path / "db" / "ante.db"))
            await database.connect()
            try:
                await _seed_table(database)
                await _store(database, "acc", "kis-domestic", "KRX", "KRW", "Not/AZone")
            finally:
                await database.close()

        asyncio.run(seed())
        return path

    @staticmethod
    def _stored(config_dir: Path) -> str:
        with closing(sqlite3.connect(config_dir / "db" / "ante.db")) as conn:
            return str(conn.execute("SELECT timezone FROM accounts").fetchone()[0])

    @pytest.mark.parametrize("fmt", ["json", "text"])
    @pytest.mark.parametrize(
        ("new_timezone", "code"),
        [("America/New_York", MISMATCH), ("KST", "ACCOUNT_INVALID_TIMEZONE")],
    )
    def test_refusals(
        self, config_dir: Path, new_timezone: str, code: str, fmt: str
    ) -> None:
        result = _repair(config_dir, new_timezone, fmt)
        assert result.exit_code == 1, (result.stdout, result.exception)
        if fmt == "json":
            payload = json.loads(result.stdout)
            assert (payload["status"], payload["code"]) == ("error", code)
        else:
            assert code in result.stdout + result.stderr
        assert self._stored(config_dir) == "Not/AZone"

    def test_the_preset_timezone_is_accepted(self, config_dir: Path) -> None:
        result = _repair(config_dir, "Asia/Seoul", "json")
        assert result.exit_code == 0, (result.stdout, result.exception)
        assert self._stored(config_dir) == "Asia/Seoul"
