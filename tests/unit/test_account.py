"""Account 모듈 단위 테스트."""

import math
from decimal import Decimal

import pytest
import pytest_asyncio

from ante.account.errors import (
    AccountAlreadyExistsError,
    AccountDeletedException,
    AccountError,
    AccountNotFoundError,
    BrokerReconnectFailedError,
    InvalidAccountIdError,
    InvalidBrokerTypeError,
    InvalidExchangeError,
    MissingCredentialsError,
)
from ante.account.models import Account, AccountStatus, TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.account.service import AccountService
from ante.broker.exceptions import BrokerError
from ante.core.database import Database, OperationalError
from ante.core.exchange import CANONICAL_EXCHANGES
from ante.eventbus.bus import EventBus


@pytest_asyncio.fixture
async def db(tmp_path):
    """테스트용 인메모리 DB."""
    db_path = str(tmp_path / "test_account.db")
    database = Database(db_path)
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def eventbus():
    """테스트용 EventBus."""
    return EventBus()


@pytest_asyncio.fixture
async def service(db, eventbus):
    """초기화된 AccountService."""
    svc = AccountService(db, eventbus)
    await svc.initialize()
    return svc


def _make_account(
    account_id: str = "main",
    name: str = "테스트",
    exchange: str = "TEST",
    currency: str = "KRW",
    broker_type: str = "test",
    **kwargs,
) -> Account:
    """테스트용 Account 생성 헬퍼.

    default ``account_id``는 ``"main"``이다. ``"test"``는 bootstrap seed
    예약어라 :func:`validate_new_account_id`가 신규 생성을 거부하므로
    직접 helper에서는 ``ante.account.scoping.RESTRICTED_NEW_ACCOUNT_IDS``
    바깥의 valid ID를 사용한다 (``docs/specs/account/14-account-id-contract.md``).
    """
    if "credentials" not in kwargs:
        kwargs["credentials"] = {"app_key": "test", "app_secret": "test"}
    return Account(
        account_id=account_id,
        name=name,
        exchange=exchange,
        currency=currency,
        broker_type=broker_type,
        **kwargs,
    )


# ── 생성 (create) ──────────────────────────────────


@pytest.mark.asyncio
async def test_create_account(service):
    """계좌 생성 후 조회 가능."""
    account = _make_account()
    result = await service.create(account)

    assert result.account_id == "main"
    assert result.name == "테스트"
    assert result.exchange == "TEST"
    assert result.currency == "KRW"
    assert result.broker_type == "test"
    assert result.status == AccountStatus.ACTIVE
    assert result.created_at is not None
    assert result.updated_at is not None


@pytest.mark.asyncio
async def test_create_duplicate_raises(service):
    """중복 account_id 생성 시 에러."""
    await service.create(_make_account())

    with pytest.raises(AccountAlreadyExistsError):
        await service.create(_make_account())


@pytest.mark.asyncio
async def test_create_soft_deleted_duplicate_raises(service):
    """soft-delete된 계좌와 동일 ID로 생성 시 AccountAlreadyExistsError."""
    await service.create(_make_account())
    await service.delete("main", deleted_by="system")

    # 메모리에서는 제거되었지만 DB에 deleted 상태로 남아 있음
    with pytest.raises(AccountAlreadyExistsError, match="삭제 상태"):
        await service.create(_make_account())


@pytest.mark.asyncio
async def test_create_invalid_broker_type_raises(service):
    """잘못된 broker_type 생성 시 에러."""
    account = _make_account(broker_type="nonexistent-broker")

    with pytest.raises(InvalidBrokerTypeError):
        await service.create(account)


# ── exchange canonical 검증 (ante.core.exchange SSOT, core.md 축 A) ──


@pytest.mark.asyncio
async def test_create_invalid_exchange_raises(service):
    """canonical vocabulary 밖 exchange는 InvalidExchangeError로 거부.

    broker_type 검증과 같은 _persist_account chokepoint에서 차단된다
    (#1583). 메시지에 허용 canonical 값 목록을 노출한다.
    """
    account = _make_account(exchange="LSE")

    with pytest.raises(InvalidExchangeError, match="유효하지 않은 exchange"):
        await service.create(account)


@pytest.mark.asyncio
async def test_create_wildcard_exchange_raises(service):
    """`*`(StrategyMeta 전용 wildcard)는 account 표면에서 거부 (core.md 축 A)."""
    account = _make_account(exchange="*")

    with pytest.raises(InvalidExchangeError):
        await service.create(account)


@pytest.mark.asyncio
@pytest.mark.parametrize("exchange", sorted(CANONICAL_EXCHANGES))
async def test_create_canonical_exchange_passes_service_gate(service, exchange):
    """어휘의 값은 _persist_account exchange 게이트를 통과 (축 A).

    service layer 직접 생성으로 exchange 게이트만 검증한다 — preset/
    credential 결합(축 B)이 테스트 의미를 왜곡하지 않도록 모든 케이스가
    test preset을 충족하는 broker_type="test" + test credentials를 쓴다
    (NYSE/NASDAQ/AMEX/US는 exchange 게이트 통과만 확인). 어휘의 값은
    어떤 경우에도 invalid exchange로 거부되지 않는다.
    """
    account = _make_account(account_id=f"acct-{exchange.lower()}", exchange=exchange)

    result = await service.create(account)

    assert result.exchange == exchange
    assert result.status == AccountStatus.ACTIVE


# ── credentials 필수 키 검증 ──────────────────────────


@pytest.mark.asyncio
async def test_create_missing_credentials_raises(service):
    """필수 credentials 키 누락 시 MissingCredentialsError."""
    account = _make_account(credentials={})

    with pytest.raises(MissingCredentialsError, match="app_key"):
        await service.create(account)


@pytest.mark.asyncio
async def test_create_partial_credentials_raises(service):
    """일부 credentials 키만 제공 시 누락 키를 메시지에 포함."""
    account = _make_account(credentials={"app_key": "key1"})

    with pytest.raises(MissingCredentialsError, match="app_secret"):
        await service.create(account)


@pytest.mark.asyncio
async def test_create_full_credentials_passes(service):
    """모든 필수 credentials 제공 시 정상 생성."""
    account = _make_account(
        credentials={"app_key": "key1", "app_secret": "secret1"},
    )
    result = await service.create(account)

    assert result.account_id == "main"
    assert result.credentials["app_key"] == "key1"


# ── account_id 형식 검증 (helper SSOT) ────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "ab",
        "a" * 31,
        "has space",
        "has_under",
        "id@#$",
    ],
)
async def test_create_invalid_account_id_raises(service, bad_id):
    """형식 미준수 account_id로 생성 시 InvalidAccountIdError.

    형식 위반 메시지 형식은 ``ante account create`` CLI 표면 contract이므로
    ``validate_new_account_id`` helper에서도 동일하게 보존된다
    (docs/specs/account/14-account-id-contract.md).
    """
    account = _make_account(account_id=bad_id)

    with pytest.raises(InvalidAccountIdError) as exc_info:
        await service.create(account)

    msg = str(exc_info.value)
    assert "account_id 형식이 올바르지 않습니다" in msg
    assert "영문, 숫자, 하이픈만 허용하며 3~30자여야 합니다." in msg


@pytest.mark.asyncio
async def test_create_default_account_id_raises(service):
    """``"default"``는 fallback 예약어로 신규 생성 거부 (#1216)."""
    account = _make_account(account_id="default")

    with pytest.raises(InvalidAccountIdError) as exc_info:
        await service.create(account)

    assert "fallback" in str(exc_info.value)


@pytest.mark.asyncio
async def test_create_test_account_id_raises_for_user(service):
    """``"test"``는 bootstrap seed 예약어로 사용자 신규 생성 거부 (#1216).

    ``ante init`` 경로( :meth:`AccountService.create_default_test_account` )는
    private :meth:`AccountService._create_seed_account` helper를 통해서만
    seed 계좌를 만들 수 있다 (#1216 P2). public ``create()`` API에는 우회
    플래그가 노출되지 않으므로, 외부 호출자가 ``"test"`` 를 신규 생성하는
    경로는 이 가드에서 차단된다.
    """
    account = _make_account(account_id="test")

    with pytest.raises(InvalidAccountIdError) as exc_info:
        await service.create(account)

    assert "ante init" in str(exc_info.value)
    assert "시드 계좌" in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "good_id",
    [
        "abc",
        "a" * 30,
        "main",
        "my-account-01",
        "ABC",
        "Test-123",
    ],
)
async def test_create_valid_account_id_passes(service, good_id):
    """형식 준수 + non-RESTRICTED account_id로 생성 시 정상 통과."""
    account = _make_account(account_id=good_id)
    result = await service.create(account)

    assert result.account_id == good_id


# ── 조회 (get / list) ──────────────────────────────


@pytest.mark.asyncio
async def test_get_account(service):
    """계좌 조회 성공."""
    await service.create(_make_account())

    result = await service.get("main")
    assert result.account_id == "main"


@pytest.mark.asyncio
async def test_get_not_found_raises(service):
    """존재하지 않는 계좌 조회 시 에러."""
    with pytest.raises(AccountNotFoundError) as exc_info:
        await service.get("nonexistent")
    assert str(exc_info.value) == "계좌를 찾을 수 없습니다: nonexistent"


@pytest.mark.asyncio
async def test_list_accounts(service):
    """계좌 목록 조회."""
    await service.create(_make_account("acc1", broker_type="test"))
    await service.create(_make_account("acc2", broker_type="test"))

    accounts = await service.list()
    assert len(accounts) == 2


@pytest.mark.asyncio
async def test_list_by_status(service):
    """상태별 계좌 목록 필터."""
    await service.create(_make_account("acc1"))
    await service.create(_make_account("acc2"))
    await service.suspend("acc2", reason="테스트", suspended_by="system")

    active = await service.list(status=AccountStatus.ACTIVE)
    suspended = await service.list(status=AccountStatus.SUSPENDED)

    assert len(active) == 1
    assert len(suspended) == 1
    assert active[0].account_id == "acc1"
    assert suspended[0].account_id == "acc2"


# ── 수정 (update) ──────────────────────────────────


@pytest.mark.asyncio
async def test_update_account(service):
    """계좌 부분 수정."""
    await service.create(_make_account())

    result = await service.update("main", name="수정된 이름")
    assert result.name == "수정된 이름"

    # DB에서 다시 로드해도 동일
    fetched = await service.get("main")
    assert fetched.name == "수정된 이름"


@pytest.mark.asyncio
async def test_update_deleted_raises(service):
    """삭제된 계좌 수정 시 에러."""
    await service.create(_make_account())
    await service.delete("main", deleted_by="system")

    with pytest.raises(AccountDeletedException):
        await service.update("main", name="변경 시도")


# ── 정지/활성화 (suspend / activate) ──────────────────


@pytest.mark.asyncio
async def test_suspend_account(service):
    """계좌 정지."""
    await service.create(_make_account())
    await service.suspend("main", reason="위험 감지", suspended_by="rule-engine")

    account = await service.get("main")
    assert account.status == AccountStatus.SUSPENDED


@pytest.mark.asyncio
async def test_activate_account(service):
    """정지된 계좌 활성화."""
    await service.create(_make_account())
    await service.suspend("main", reason="테스트", suspended_by="system")
    await service.activate("main", activated_by="admin")

    account = await service.get("main")
    assert account.status == AccountStatus.ACTIVE


@pytest.mark.asyncio
async def test_activate_deleted_raises(service):
    """삭제된 계좌 활성화 시 에러."""
    await service.create(_make_account())
    await service.delete("main", deleted_by="system")

    with pytest.raises(AccountDeletedException):
        await service.activate("main", activated_by="admin")


@pytest.mark.asyncio
async def test_suspend_deleted_account_raises(service):
    """DELETED 계좌에 suspend 시도 시 AccountDeletedException."""
    await service.create(_make_account())
    await service.delete("main", deleted_by="system")

    with pytest.raises(AccountDeletedException):
        await service.suspend("main", reason="테스트", suspended_by="system")


@pytest.mark.asyncio
async def test_delete_already_deleted_account_raises(service):
    """이미 DELETED 계좌에 delete 시도 시 AccountDeletedException."""
    await service.create(_make_account())
    await service.delete("main", deleted_by="system")

    with pytest.raises(AccountDeletedException):
        await service.delete("main", deleted_by="system")


# ── 삭제 (delete) ──────────────────────────────────


@pytest.mark.asyncio
async def test_delete_account(service):
    """계좌 소프트 딜리트."""
    await service.create(_make_account())
    await service.delete("main", deleted_by="admin")

    # 기본 목록에서는 안 보임
    accounts = await service.list()
    assert len(accounts) == 0

    # DELETED 상태도 조회 가능
    deleted = await service.get("main")
    assert deleted.status == AccountStatus.DELETED


# ── delete preflight: active bot 차단 ──────────────────


@pytest.mark.asyncio
async def test_delete_raises_when_active_bots_present(service, db):
    """non-deleted 봇이 있으면 delete가 AccountHasActiveBotsError로 차단된다.

    bots 테이블에 status != 'deleted' 행이 있으면 status mutation 전에
    AccountHasActiveBotsError가 raise되어야 하며, 계좌 status는 ACTIVE 그대로
    유지되어야 한다.
    """
    from ante.account.errors import AccountHasActiveBotsError
    from ante.bot.manager import BOT_SCHEMA

    await service.create(_make_account())
    await db.execute_script(BOT_SCHEMA)
    await db.execute(
        """INSERT INTO bots
           (bot_id, name, strategy_id, account_id, config_json, status)
           VALUES (?, ?, ?, ?, ?, ?)""",
        ("bot-1", "테스트봇", "strat", "main", "{}", "running"),
    )

    with pytest.raises(AccountHasActiveBotsError) as excinfo:
        await service.delete("main", deleted_by="admin")

    assert excinfo.value.account_id == "main"
    assert excinfo.value.bot_count == 1

    # 계좌 status는 ACTIVE 그대로 유지되어야 함
    account = await service.get("main")
    assert account.status == AccountStatus.ACTIVE


@pytest.mark.asyncio
async def test_delete_succeeds_when_no_active_bots(service, db):
    """bots 테이블이 비어 있으면 delete는 정상 진행된다."""
    from ante.bot.manager import BOT_SCHEMA

    await service.create(_make_account())
    # 빈 bots 테이블
    await db.execute_script(BOT_SCHEMA)

    await service.delete("main", deleted_by="admin")

    deleted = await service.get("main")
    assert deleted.status == AccountStatus.DELETED


class _LockedBotsDB:
    """``bots`` 조회에서만 ``database is locked``를 던지는 DB 래퍼."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def fetch_one(self, sql, params=()):
        if "FROM bots" in sql:
            raise OperationalError("database is locked")
        return await self._inner.fetch_one(sql, params)


@pytest.mark.asyncio
async def test_delete_blocked_when_bots_lookup_fails(service, db):
    """활성 봇 검사가 테이블 부재 밖의 오류로 실패하면 삭제하지 않는다 (#2629)."""
    from ante.bot.manager import BOT_SCHEMA

    await service.create(_make_account())
    await db.execute_script(BOT_SCHEMA)
    await db.execute(
        """INSERT INTO bots
           (bot_id, name, strategy_id, account_id, config_json, status)
           VALUES (?, ?, ?, ?, ?, ?)""",
        ("bot-1", "테스트봇", "strat", "main", "{}", "running"),
    )
    service._db = _LockedBotsDB(db)

    with pytest.raises(OperationalError, match="database is locked"):
        await service.delete("main", deleted_by="admin")

    row = await db.fetch_one("SELECT status FROM accounts WHERE account_id = 'main'")
    assert row["status"] == "active"
    assert (await service.get("main")).status == AccountStatus.ACTIVE


@pytest.mark.asyncio
async def test_delete_succeeds_when_bots_table_missing(service, db):
    """``bots`` 테이블이 없으면(봇 없음) 삭제가 진행된다 (#2629)."""
    await service.create(_make_account())

    await service.delete("main", deleted_by="admin")

    row = await db.fetch_one("SELECT status FROM accounts WHERE account_id = 'main'")
    assert row["status"] == "deleted"


@pytest.mark.asyncio
async def test_delete_succeeds_when_only_deleted_bots(service, db):
    """같은 account_id에 status='deleted' 봇만 있으면 delete 정상 진행."""
    from ante.bot.manager import BOT_SCHEMA

    await service.create(_make_account())
    await db.execute_script(BOT_SCHEMA)
    await db.execute(
        """INSERT INTO bots
           (bot_id, name, strategy_id, account_id, config_json, status)
           VALUES (?, ?, ?, ?, ?, ?)""",
        ("bot-old", "삭제봇", "strat", "main", "{}", "deleted"),
    )

    await service.delete("main", deleted_by="admin")

    deleted = await service.get("main")
    assert deleted.status == AccountStatus.DELETED


@pytest.mark.asyncio
async def test_delete_error_message_includes_cold_path_bot_remove_procedure(
    service, db
):
    """AccountHasActiveBotsError 메시지는 cold-path bot remove 복구 절차를 안내한다."""
    import re

    from ante.account.errors import AccountHasActiveBotsError
    from ante.bot.manager import BOT_SCHEMA

    await service.create(_make_account())
    await db.execute_script(BOT_SCHEMA)
    await db.execute(
        """INSERT INTO bots
           (bot_id, name, strategy_id, account_id, config_json, status)
           VALUES (?, ?, ?, ?, ?, ?)""",
        ("bot-1", "테스트봇", "strat", "main", "{}", "running"),
    )

    with pytest.raises(AccountHasActiveBotsError) as excinfo:
        await service.delete("main", deleted_by="admin")

    message = str(excinfo.value)

    # account_id / bot_count 포함
    assert "main" in message
    assert "1" in message

    # bot remove → account delete 순서를 안내하고, 서버 정지 중에 접수한 삭제는 서버를
    # 한 번 띄워 끝낸다고 적는다 (#1161, #3718 — 접수된 봇은 활성 봇으로 세어진다).
    assert "ante system start" not in message
    assert "ante system stop" not in message
    assert "ante bot remove" in message
    assert "ante account delete" in message
    assert "서버 정지 중에 접수한 삭제는 서버를 한 번 띄워 끝낸다" in message

    # 정확한 순서로 등장해야 한다 (multi-step 절차의 핵심)
    order_pattern = re.compile(
        r"ante bot remove.*?ante account delete",
        re.DOTALL,
    )
    assert order_pattern.search(message) is not None, (
        f"cold-path 복구 절차가 정확한 순서로 메시지에 포함되어야 한다: {message!r}"
    )


# ── 일괄 정지/활성화 (suspend_all / activate_all) ──────


@pytest.mark.asyncio
async def test_suspend_all(service):
    """모든 ACTIVE 계좌 정지. DELETED 제외.

    반환은 처리 대상 계좌 list (DELETED 제외)이다. 각 항목은 ``account_id``,
    ``previous_status``, ``status``, ``changed`` 4개 키만 포함한다.
    """
    await service.create(_make_account("acc1"))
    await service.create(_make_account("acc2"))
    await service.create(_make_account("acc3"))
    await service.delete("acc3", deleted_by="system")

    results = await service.suspend_all(
        reason="시스템 긴급 정지", suspended_by="system"
    )

    # acc3 (DELETED)은 후보에서 제외
    assert isinstance(results, list)
    assert len(results) == 2
    account_ids = {r["account_id"] for r in results}
    assert account_ids == {"acc1", "acc2"}
    for r in results:
        assert set(r.keys()) == {"account_id", "previous_status", "status", "changed"}
        assert r["previous_status"] == "active"
        assert r["status"] == "suspended"
        assert r["changed"] is True

    changed_count = sum(1 for r in results if r["changed"])
    assert changed_count == 2
    accounts = await service.list(status=AccountStatus.ACTIVE)
    assert len(accounts) == 0


@pytest.mark.asyncio
async def test_suspend_all_idempotent_for_already_suspended(service):
    """이미 SUSPENDED인 계좌는 응답에 포함되지만 changed=False."""
    await service.create(_make_account("acc1"))
    await service.create(_make_account("acc2"))
    await service.suspend("acc1", reason="이미 정지", suspended_by="system")

    results = await service.suspend_all(reason="긴급", suspended_by="system")

    assert {r["account_id"] for r in results} == {"acc1", "acc2"}
    by_id = {r["account_id"]: r for r in results}
    assert by_id["acc1"]["previous_status"] == "suspended"
    assert by_id["acc1"]["status"] == "suspended"
    assert by_id["acc1"]["changed"] is False
    assert by_id["acc2"]["previous_status"] == "active"
    assert by_id["acc2"]["status"] == "suspended"
    assert by_id["acc2"]["changed"] is True


@pytest.mark.asyncio
async def test_activate_all(service):
    """모든 SUSPENDED 계좌 활성화. DELETED 제외.

    반환은 처리 대상 계좌 list (DELETED 제외)이다. 각 항목은 ``account_id``,
    ``previous_status``, ``status``, ``changed`` 4개 키만 포함한다.
    """
    await service.create(_make_account("acc1"))
    await service.create(_make_account("acc2"))
    await service.suspend("acc1", reason="테스트", suspended_by="system")
    await service.suspend("acc2", reason="테스트", suspended_by="system")

    results = await service.activate_all(activated_by="admin")

    assert isinstance(results, list)
    assert len(results) == 2
    for r in results:
        assert set(r.keys()) == {"account_id", "previous_status", "status", "changed"}
        assert r["previous_status"] == "suspended"
        assert r["status"] == "active"
        assert r["changed"] is True

    accounts = await service.list(status=AccountStatus.ACTIVE)
    assert len(accounts) == 2


@pytest.mark.asyncio
async def test_activate_all_idempotent_for_already_active(service):
    """이미 ACTIVE인 계좌는 응답에 포함되지만 changed=False."""
    await service.create(_make_account("acc1"))
    await service.create(_make_account("acc2"))
    await service.suspend("acc2", reason="테스트", suspended_by="system")

    results = await service.activate_all(activated_by="admin")

    by_id = {r["account_id"]: r for r in results}
    assert by_id["acc1"]["previous_status"] == "active"
    assert by_id["acc1"]["status"] == "active"
    assert by_id["acc1"]["changed"] is False
    assert by_id["acc2"]["previous_status"] == "suspended"
    assert by_id["acc2"]["status"] == "active"
    assert by_id["acc2"]["changed"] is True


@pytest.mark.asyncio
async def test_activate_all_excludes_deleted(service):
    """DELETED 계좌는 후보에서 제외 (응답 list에 미포함)."""
    await service.create(_make_account("acc1"))
    await service.create(_make_account("acc2"))
    await service.delete("acc2", deleted_by="system")

    results = await service.activate_all(activated_by="admin")

    assert {r["account_id"] for r in results} == {"acc1"}


# ── 브로커 인스턴스 (get_broker) ──────────────────────


@pytest.mark.asyncio
async def test_get_broker_test(service):
    """test broker_type으로 TestBrokerAdapter 반환."""
    await service.create(_make_account())

    broker = await service.get_broker("main")
    # TestBrokerAdapter.broker_id 클래스 default는 "test" — broker_type SSOT.
    assert broker.broker_id == "test"


@pytest.mark.asyncio
async def test_get_broker_cached(service):
    """두 번 호출 시 같은 인스턴스 반환 (캐싱)."""
    await service.create(_make_account())

    broker1 = await service.get_broker("main")
    broker2 = await service.get_broker("main")
    assert broker1 is broker2


@pytest.mark.asyncio
async def test_get_broker_uses_broker_config(service):
    """broker_config={"is_paper": True} -> config에 전달."""
    await service.create(
        _make_account(broker_config={"is_paper": True}),
    )
    broker = await service.get_broker("main")
    assert broker.config.get("is_paper") is True


@pytest.mark.asyncio
async def test_get_broker_broker_config_default(service):
    """broker_config={} -> is_paper 키 없음 (KIS 기본값 사용)."""
    await service.create(_make_account())
    broker = await service.get_broker("main")
    assert "is_paper" not in broker.config


@pytest.mark.asyncio
async def test_update_credentials_invalidates_broker_cache(service):
    """credentials 수정 시 캐시된 브로커를 무효화하여 새 값을 즉시 반영한다.

    회귀 방지: health check가 미리 get_broker를 호출해 캐시를 만든 뒤에도
    이후 update()가 적용되어야 한다. 새로 생성된 어댑터는 connect()까지
    수행되어야 이후 호출에서 즉시 사용 가능하다.
    """
    await service.create(_make_account())
    broker_before = await service.get_broker("main")
    await broker_before.connect()
    assert broker_before.config.get("app_key") == "test"
    assert broker_before.is_connected is True

    await service.update("main", credentials={"app_key": "new", "app_secret": "new"})
    broker_after = await service.get_broker("main")

    assert broker_after is not broker_before
    assert broker_after.config.get("app_key") == "new"
    # 새 어댑터는 재연결되어 즉시 사용 가능해야 한다.
    assert broker_after.is_connected is True
    # 이전 어댑터는 장기 실행 consumer가 참조하고 있을 수 있으므로
    # 의도적으로 disconnect하지 않는다 (spec: 04-account-service.md 참고).
    assert broker_before.is_connected is True


@pytest.mark.asyncio
async def test_update_broker_config_invalidates_broker_cache(service):
    """broker_config 수정 시 캐시된 브로커를 무효화하고 재연결한다."""
    await service.create(_make_account())
    broker_before = await service.get_broker("main")
    await broker_before.connect()
    assert "is_paper" not in broker_before.config

    await service.update("main", broker_config={"is_paper": True})
    broker_after = await service.get_broker("main")

    assert broker_after is not broker_before
    assert broker_after.config.get("is_paper") is True
    assert broker_after.is_connected is True
    # 이전 어댑터는 의도적으로 disconnect하지 않는다 — 장기 실행 consumer
    # 회귀 방지.
    assert broker_before.is_connected is True


@pytest.mark.asyncio
async def test_update_commission_rate_invalidates_broker_cache(service):
    """수수료율 수정 시 캐시된 브로커를 무효화해 새 수수료가 즉시 반영된다.

    회귀 방지: 브로커 어댑터는 생성 시점에 수수료율을 고정하므로,
    update() 후에도 캐시를 유지하면 이후 체결/수수료 계산이 계속 이전
    값으로 수행된다.
    """
    await service.create(_make_account())
    broker_before = await service.get_broker("main")
    await broker_before.connect()
    assert float(broker_before.config.get("buy_commission_rate", 0.0)) == 0.0

    await service.update(
        "main",
        buy_commission_rate=Decimal("0.0015"),
        sell_commission_rate=Decimal("0.0025"),
    )
    broker_after = await service.get_broker("main")

    assert broker_after is not broker_before
    assert float(broker_after.config.get("buy_commission_rate")) == pytest.approx(
        0.0015
    )
    assert float(broker_after.config.get("sell_commission_rate")) == pytest.approx(
        0.0025
    )
    assert broker_after.is_connected is True


@pytest.mark.asyncio
async def test_update_non_broker_fields_preserves_broker_cache(service):
    """브로커와 무관한 필드(name 등) 수정 시 캐시는 유지된다."""
    await service.create(_make_account())
    broker_before = await service.get_broker("main")

    await service.update("main", name="renamed")
    broker_after = await service.get_broker("main")

    assert broker_after is broker_before


@pytest.mark.asyncio
async def test_update_does_not_disconnect_broker_held_by_long_running_consumer(service):
    """재연결 시 장기 실행 consumer가 붙잡은 기존 어댑터를 끊지 않는다.

    회귀 방지: ReconcileScheduler / Treasury.start_sync() 같은 장기 실행
    consumer는 시작 시점에 주입받은 BrokerAdapter 객체를 내부에 고정해
    계속 사용한다. credentials/broker_config 업데이트가 성공한 직후 기존
    어댑터를 disconnect하면 consumer가 붙잡은 세션이 바로 닫혀 주기 대사와
    잔고 동기화가 깨진다. 본 테스트는 consumer가 보유한 레퍼런스가 update
    이후에도 여전히 연결 상태를 유지하고, 실제 broker operation을 계속
    수행할 수 있음을 검증한다.
    """
    await service.create(_make_account())
    held_by_consumer = await service.get_broker("main")
    await held_by_consumer.connect()
    assert held_by_consumer.is_connected is True

    # consumer는 참조를 붙잡고 있으면서 주기적으로 broker operation을 호출한다.
    baseline_balance = await held_by_consumer.get_account_balance()
    assert isinstance(baseline_balance, dict)

    # credentials 업데이트 — 캐시는 새 어댑터로 교체되지만 consumer의 참조는
    # 끊기면 안 된다.
    await service.update(
        "main", credentials={"app_key": "rotated", "app_secret": "rotated"}
    )

    # consumer가 붙잡은 어댑터는 여전히 연결된 상태로 동작해야 한다.
    assert held_by_consumer.is_connected is True
    post_update_balance = await held_by_consumer.get_account_balance()
    assert isinstance(post_update_balance, dict)

    # 새로 get_broker를 호출한 경로(APIGateway 등)는 교체된 어댑터를 받는다.
    cached_now = await service.get_broker("main")
    assert cached_now is not held_by_consumer
    assert cached_now.is_connected is True
    assert cached_now.config.get("app_key") == "rotated"


@pytest.mark.asyncio
async def test_update_without_cached_broker_is_noop(service):
    """캐시에 어댑터가 없으면 broker_invalidating 필드 수정도 오류 없이 통과한다.

    회귀 방지: 부팅 중 레거시 is_paper 마이그레이션처럼, 아직 get_broker()가
    한 번도 불리지 않은 시점에 update(broker_config=...)가 호출되는 경우가
    있다. 재연결은 이미 생성돼 있는 어댑터를 교체하는 작업이므로 캐시
    부재 시점에는 의미가 없어야 하며, update는 DB 반영만 하고 조용히
    통과해야 한다. 이후 get_broker()가 새 설정으로 lazy init한다.
    """
    await service.create(_make_account())
    assert "main" not in service._brokers  # 아직 get_broker 호출 전

    # broker_config 변경 — 캐시가 비어 있어 재연결은 noop이어야 한다
    await service.update("main", broker_config={"is_paper": True})

    account = await service.get("main")
    assert account.broker_config == {"is_paper": True}
    # 캐시는 여전히 비어 있어야 한다 (lazy init은 이후 get_broker가 담당)
    assert "main" not in service._brokers

    # lazy init 후 새 설정이 반영되어야 한다
    broker = await service.get_broker("main")
    assert broker.config.get("is_paper") is True


@pytest.mark.asyncio
async def test_update_preserves_cache_when_new_broker_connect_fails(
    service, monkeypatch
):
    """새 브로커 connect 실패 시 기존 캐시를 보존하고 예외를 전파한다.

    회귀 방지: 일시적 인증/네트워크 오류로 새 어댑터 connect가 실패해도,
    캐시에 `is_connected=False`인 stale 어댑터가 남아 후속 gateway 호출이
    연쇄적으로 깨지는 상황을 차단한다. 기존 캐시(이전 설정으로 연결된
    브로커)는 그대로 유지되며, update 호출자는 BrokerReconnectFailedError를
    받는다. DB에는 새 설정이 이미 반영된 상태다.
    """
    await service.create(_make_account())
    broker_before = await service.get_broker("main")
    await broker_before.connect()
    assert broker_before.is_connected is True

    # 새 어댑터의 connect만 실패하도록 강제
    from ante.broker.test import TestBrokerAdapter

    async def fail_connect(self):  # noqa: ANN001
        raise RuntimeError("connect 실패 — 시뮬레이션")

    monkeypatch.setattr(TestBrokerAdapter, "connect", fail_connect)

    with pytest.raises(BrokerReconnectFailedError):
        await service.update(
            "main", credentials={"app_key": "new", "app_secret": "new"}
        )

    # 캐시는 기존 브로커를 그대로 유지해야 한다
    cached = await service.get_broker("main")
    assert cached is broker_before
    assert cached.is_connected is True

    # DB에는 새 설정이 반영되어 있음 (재시도 시 새 credentials로 생성됨)
    account = await service.get("main")
    assert account.credentials == {"app_key": "new", "app_secret": "new"}


@pytest.mark.asyncio
async def test_broker_operations_work_after_credentials_update(service):
    """health check가 브로커를 캐시한 뒤 credentials 업데이트가 즉시 반영된다.

    회귀 시나리오: 헬스체크가 주기적으로 get_broker를 호출해 어댑터를 미리
    캐시한 상태에서 사용자가 credentials를 변경해도, 이후 gateway 호출
    경로(get_broker → broker 메서드)가 새 설정의 연결된 어댑터로 동작해야 한다.
    AccountService.update가 단순히 캐시를 pop만 하고 재연결하지 않으면
    APIGateway는 is_connected=False 상태의 새 어댑터를 받아 실제 호출이
    깨진다 — 본 테스트는 그 회귀를 방지한다.
    """
    await service.create(_make_account())

    # 1) health check 경로: 미리 get_broker를 호출해 캐시 생성
    pre_broker = await service.get_broker("main")
    await pre_broker.connect()
    assert pre_broker.is_connected is True

    # 2) 운영 중 credentials 변경
    await service.update(
        "main",
        credentials={"app_key": "rotated", "app_secret": "rotated"},
    )

    # 3) gateway 호출 경로: get_broker가 반환한 어댑터로 즉시 operation 실행
    post_broker = await service.get_broker("main")
    assert post_broker is not pre_broker
    assert post_broker.is_connected is True
    # 실제 브로커 오퍼레이션이 바로 동작해야 한다 (별도 connect 없이 호출 가능)
    balance = await post_broker.get_account_balance()
    assert isinstance(balance, dict)


@pytest.mark.asyncio
async def test_get_broker_connect_failure_not_cached(service, monkeypatch):
    """초기 get_broker connect 실패 시 캐시에 미기록 + 예외 전파 + 재시도.

    회귀 방지 (#2372): get_broker 의 최초 생성 경로가 connect 성공을 확인하기
    전에 캐시에 어댑터를 기록하면, 일시적 인증/네트워크 실패로 미연결 adapter
    가 캐시에 잔존해 장기 실행 runtime 의 후속 소비자가 그대로 재사용한다.
    재연결 경로(`_reconnect_broker`)는 connect 성공 후 캐시 원칙을 이미 지키며,
    초기 경로도 동일해야 한다.
    """
    await service.create(_make_account())

    from ante.broker.test import TestBrokerAdapter

    call_count = {"connect": 0}
    original_connect = TestBrokerAdapter.connect

    async def fail_then_succeed(self):  # noqa: ANN001
        call_count["connect"] += 1
        if call_count["connect"] == 1:
            raise RuntimeError("connect 실패 — 시뮬레이션 (일시적 인증 오류)")
        await original_connect(self)

    monkeypatch.setattr(TestBrokerAdapter, "connect", fail_then_succeed)

    # 1) 첫 호출: connect 실패 → 예외 전파.
    with pytest.raises(RuntimeError, match="connect 실패"):
        await service.get_broker("main")

    # 2) 실패한 adapter 는 캐시에 남지 않는다 (미연결 adapter 잔존 차단).
    assert "main" not in service._brokers

    # 3) 재호출 시 새 adapter 를 생성하고 connect 를 재시도해 자연 회복한다.
    recovered = await service.get_broker("main")
    assert recovered.is_connected is True
    assert call_count["connect"] == 2
    assert service._brokers["main"] is recovered


@pytest.mark.asyncio
async def test_get_broker_connect_called_once_on_miss_zero_on_hit(service):
    """cache-miss 에서 connect 정확히 1회 + 이후 cache-hit 에서 추가 connect 0회.

    회귀 방지 (#2372): 초기 get_broker 가 connect 를 수행하되, 이후 cache-hit
    경로(hot-path)는 connect 없이 동일 인스턴스를 즉시 반환해야 한다.
    """
    await service.create(_make_account())

    from ante.broker.test import TestBrokerAdapter

    call_count = {"connect": 0}
    original_connect = TestBrokerAdapter.connect

    async def counting_connect(self):  # noqa: ANN001
        call_count["connect"] += 1
        await original_connect(self)

    import unittest.mock

    with unittest.mock.patch.object(TestBrokerAdapter, "connect", counting_connect):
        # cache-miss: connect 1회 + 연결된 adapter 반환.
        broker1 = await service.get_broker("main")
        assert broker1.is_connected is True
        assert call_count["connect"] == 1

        # cache-hit: 추가 connect 없이 동일 인스턴스 반환.
        broker2 = await service.get_broker("main")
        assert broker2 is broker1
        assert call_count["connect"] == 1


@pytest.mark.asyncio
async def test_get_broker_concurrent_miss_single_instance_single_connect(service):
    """동일 계좌 동시 get_broker → 단일 인스턴스·connect 총 1회 (per-account lock).

    회귀 방지 (#2372): cache-miss 경로를 직렬화하지 않으면 동시 miss 2건이
    각각 adapter 를 만들고 connect 해 세션을 누수하며 마지막 것만 캐시된다.
    per-account asyncio.Lock + double-checked 재검사로 단일 build+connect 보장.
    """
    await service.create(_make_account())

    from ante.broker.test import TestBrokerAdapter

    call_count = {"connect": 0}
    original_connect = TestBrokerAdapter.connect

    async def slow_connect(self):  # noqa: ANN001
        call_count["connect"] += 1
        # 동시 진입 윈도를 벌려 race 를 드러낸다.
        import asyncio as _asyncio

        await _asyncio.sleep(0.02)
        await original_connect(self)

    import asyncio
    import unittest.mock

    with unittest.mock.patch.object(TestBrokerAdapter, "connect", slow_connect):
        broker_a, broker_b = await asyncio.gather(
            service.get_broker("main"),
            service.get_broker("main"),
        )

    assert broker_a is broker_b
    assert call_count["connect"] == 1
    assert service._brokers["main"] is broker_a
    assert broker_a.is_connected is True


@pytest.mark.asyncio
async def test_get_cached_broker_returns_none_when_uncached(service):
    """get_cached_broker: 미캐시 계좌는 build/connect 없이 None 반환.

    회귀 방지 (#2372): shutdown 루프가 get_broker 로 미캐시 계좌를 새로
    인증/연결 후 끊는 회귀를 차단하기 위한 cached-only 접근자. 미캐시 계좌는
    끊을 연결도 없으므로 None 을 반환하고 connect 를 일으키지 않는다.
    """
    await service.create(_make_account())
    assert "main" not in service._brokers

    from ante.broker.test import TestBrokerAdapter

    call_count = {"connect": 0}
    original_connect = TestBrokerAdapter.connect

    async def counting_connect(self):  # noqa: ANN001
        call_count["connect"] += 1
        await original_connect(self)

    import unittest.mock

    with unittest.mock.patch.object(TestBrokerAdapter, "connect", counting_connect):
        cached = await service.get_cached_broker("main")

    assert cached is None
    assert call_count["connect"] == 0
    assert "main" not in service._brokers


@pytest.mark.asyncio
async def test_get_cached_broker_returns_instance_after_get_broker(service):
    """get_cached_broker: get_broker 로 캐시된 후에는 동일 인스턴스 반환."""
    await service.create(_make_account())

    built = await service.get_broker("main")
    cached = await service.get_cached_broker("main")
    assert cached is built


@pytest.mark.asyncio
async def test_get_cached_broker_drains_inflight_connect(service):
    """get_cached_broker: in-flight 초기 connect 를 drain 후 캐시된 adapter 반환.

    회귀 방지 (#2372 Codex P2): 종료(shutdown) 루프가 cached-only 접근자로
    "이미 연결된 어댑터만 끊을" 때, 동기 즉시 조회였다면 cache-miss
    ``get_broker()`` 가 per-account lock 을 쥔 채 ``connect()`` 를 대기하는
    in-flight 구간(아직 캐시 미기록)을 ``None`` 으로 보고 skip 하고, 그 connect
    가 직후 성공해 disconnect 루프가 끝난 뒤 캐시에 기록된 세션이 DB close
    이후까지 잔존했다.

    본 테스트는 connect 를 ``asyncio.Event`` 로 게이트해 그 윈도를 결정적으로
    재현한다: T1 ``get_broker()`` 가 connect 에서 정지(in-flight·캐시 미기록)한
    사이 T2 ``get_cached_broker()`` 를 태스크로 시작해 같은 lock 대기에
    진입시킨 뒤 게이트를 푼다. async lock-drain 구현에서는 T2 가 in-flight
    connect 완료를 기다린 뒤 조회하므로 **연결된 adapter 를 반환**(None 아님)
    해야 한다. 동기 즉시 조회(전 HEAD)였다면 T2 가 캐시 미기록 시점에 ``None``
    을 반환해 RED.
    """
    import asyncio
    import unittest.mock

    await service.create(_make_account())

    from ante.broker.test import TestBrokerAdapter

    connect_started = asyncio.Event()
    release_connect = asyncio.Event()
    original_connect = TestBrokerAdapter.connect

    async def gated_connect(self):  # noqa: ANN001
        connect_started.set()
        await release_connect.wait()
        await original_connect(self)

    with unittest.mock.patch.object(TestBrokerAdapter, "connect", gated_connect):
        # T1: 초기 get_broker — adapter build 후 connect 에서 정지(캐시 미기록).
        get_task = asyncio.create_task(service.get_broker("main"))
        await asyncio.wait_for(connect_started.wait(), timeout=2.0)
        assert "main" not in service._brokers  # in-flight: 아직 캐시 미기록

        # T2: get_cached_broker — 같은 per-account lock 대기에 진입한다.
        cached_task = asyncio.create_task(service.get_cached_broker("main"))
        # T2 가 lock 대기에 진입할 시간을 준다(즉시 None 반환하지 않아야 함).
        await asyncio.sleep(0.05)
        assert not cached_task.done(), (
            "동기 즉시 조회면 lock 대기 없이 None 으로 즉시 완료 → drain 누락"
        )

        # 게이트 해제 → T1 connect 완료·캐시 기록·lock 해제 → T2 진입.
        release_connect.set()

        built = await asyncio.wait_for(get_task, timeout=2.0)
        cached = await asyncio.wait_for(cached_task, timeout=2.0)

    # drain 후 조회: in-flight connect 가 성공했으므로 캐시된 adapter 반환.
    assert cached is not None
    assert cached is built
    assert cached.is_connected is True


@pytest.mark.asyncio
async def test_get_cached_broker_returns_none_when_inflight_connect_fails(service):
    """get_cached_broker: in-flight 초기 connect 가 실패하면 drain 후 None (#2372).

    connect 실패 시 ``get_broker()`` 는 캐시에 기록하지 않으므로(connect-성공-
    후-캐시), in-flight 구간을 drain 한 ``get_cached_broker()`` 는 ``None`` 을
    반환해야 한다 — 미연결/세션-누수 adapter 를 종료 루프가 잡지 않는다.
    """
    import asyncio
    import unittest.mock

    await service.create(_make_account())

    from ante.broker.test import TestBrokerAdapter

    connect_started = asyncio.Event()
    release_connect = asyncio.Event()

    async def failing_connect(self):  # noqa: ANN001
        connect_started.set()
        await release_connect.wait()
        raise RuntimeError("연결 실패")

    with unittest.mock.patch.object(TestBrokerAdapter, "connect", failing_connect):
        get_task = asyncio.create_task(service.get_broker("main"))
        await asyncio.wait_for(connect_started.wait(), timeout=2.0)
        assert "main" not in service._brokers

        cached_task = asyncio.create_task(service.get_cached_broker("main"))
        await asyncio.sleep(0.05)
        assert not cached_task.done()  # lock 대기로 drain 중

        release_connect.set()

        with pytest.raises(RuntimeError):
            await asyncio.wait_for(get_task, timeout=2.0)
        cached = await asyncio.wait_for(cached_task, timeout=2.0)

    # connect 실패 → 캐시 미기록 → drain 후 None.
    assert cached is None
    assert "main" not in service._brokers


@pytest.mark.asyncio
async def test_reconnect_during_inflight_get_broker_connect_uses_new_config(
    service,
):
    """in-flight 초기 connect ↔ 설정 변경 race: 최종 캐시는 신 설정 (#2372).

    회귀 방지 (#2372 Codex P2): 초기 ``get_broker()`` 가 per-account lock 을
    쥔 채 ``connect()`` 를 대기하는 in-flight 구간(아직 캐시 미기록)에서
    ``update(credentials=...)`` → ``_reconnect_broker()`` 가 들어오면, lock
    없이 캐시 부재 조기 반환하던 구현은 reconnect 를 조용히 건너뛰고 직후
    get_broker 가 **구 설정 adapter 를 캐시에 기록**해 DB(신 설정)와 캐시(구
    설정)가 영구 어긋났다.

    본 테스트는 connect 를 ``asyncio.Event`` 로 게이트해 그 윈도를 결정적으로
    재현한다: 구 설정(app_key='test') connect 가 정지한 사이 update 를 시작해
    reconnect 가 같은 lock 대기에 진입하게 만든 뒤 게이트를 풀어, lock 직렬화
    구현에서는 reconnect 가 in-flight connect 완료 후 진입해 신 설정으로
    rebuild + swap 하므로 **최종 캐시 adapter 의 app_key == 'new'** 가 되어야
    한다. lock 직렬화 전(현 HEAD)에는 'test' 로 남아 RED.
    """
    import asyncio
    import unittest.mock

    await service.create(_make_account())

    from ante.broker.test import TestBrokerAdapter

    old_connect_started = asyncio.Event()
    release_old_connect = asyncio.Event()
    original_connect = TestBrokerAdapter.connect

    async def gated_connect(self):  # noqa: ANN001
        # 구 설정(초기 get_broker) connect 만 게이트해 in-flight 윈도를 벌린다.
        # 신 설정(reconnect) connect 는 즉시 통과시킨다.
        if self.config.get("app_key") == "test":
            old_connect_started.set()
            await release_old_connect.wait()
        await original_connect(self)

    with unittest.mock.patch.object(TestBrokerAdapter, "connect", gated_connect):
        # T1: 초기 get_broker — 구 설정 adapter 를 build 하고 connect 에서 정지.
        get_task = asyncio.create_task(service.get_broker("main"))

        # 구 설정 connect 가 in-flight(캐시 미기록·lock 보유)에 도달할 때까지 대기.
        await asyncio.wait_for(old_connect_started.wait(), timeout=2.0)
        assert "main" not in service._brokers  # 아직 캐시 미기록

        # T2: 설정 변경 — _reconnect_broker 가 같은 lock 대기에 진입한다.
        update_task = asyncio.create_task(
            service.update("main", credentials={"app_key": "new", "app_secret": "new"})
        )
        # reconnect 가 lock 대기 상태에 진입할 시간을 준다.
        await asyncio.sleep(0.05)

        # 게이트 해제 → T1 완료(구 adapter 캐시) → lock 해제 → T2 reconnect 진입.
        release_old_connect.set()

        await asyncio.wait_for(get_task, timeout=2.0)
        await asyncio.wait_for(update_task, timeout=2.0)

    # 최종 캐시 adapter 는 신 설정으로 생성·연결되어야 한다.
    cached = await service.get_cached_broker("main")
    assert cached is not None
    assert cached.config.get("app_key") == "new"
    assert cached.is_connected is True


@pytest.mark.asyncio
async def test_reconnect_broker_direct_serializes_with_inflight_get_broker(service):
    """`_reconnect_broker` 직접 호출도 in-flight connect 와 lock 직렬화 (#2372).

    update() 우회로 ``_reconnect_broker`` 를 직접 호출하는 경로도 동일 lock
    으로 직렬화되는지 격리 검증한다. 구 설정 adapter 의 connect 가 정지한 채
    DB credentials 만 신 설정으로 갱신한 뒤 reconnect 를 호출하면, lock 직렬화
    구현에서는 in-flight connect 완료 후 reconnect 가 진입해 신 설정으로
    rebuild + swap 하므로 최종 캐시 adapter 의 app_key == 'new' 여야 한다.
    """
    import asyncio
    import unittest.mock

    await service.create(_make_account())

    from ante.broker.test import TestBrokerAdapter

    old_connect_started = asyncio.Event()
    release_old_connect = asyncio.Event()
    original_connect = TestBrokerAdapter.connect

    async def gated_connect(self):  # noqa: ANN001
        if self.config.get("app_key") == "test":
            old_connect_started.set()
            await release_old_connect.wait()
        await original_connect(self)

    with unittest.mock.patch.object(TestBrokerAdapter, "connect", gated_connect):
        get_task = asyncio.create_task(service.get_broker("main"))
        await asyncio.wait_for(old_connect_started.wait(), timeout=2.0)
        assert "main" not in service._brokers

        # DB·인메모리 계좌 캐시의 credentials 를 신 설정으로 직접 갱신한 뒤
        # _reconnect_broker 를 호출한다(update() 경로 우회, lock 직렬화만 검증).
        account = await service.get("main")
        account.credentials = {"app_key": "new", "app_secret": "new"}
        service._accounts["main"] = account

        reconnect_task = asyncio.create_task(service._reconnect_broker("main"))
        await asyncio.sleep(0.05)

        release_old_connect.set()
        await asyncio.wait_for(get_task, timeout=2.0)
        await asyncio.wait_for(reconnect_task, timeout=2.0)

    cached = await service.get_cached_broker("main")
    assert cached is not None
    assert cached.config.get("app_key") == "new"
    assert cached.is_connected is True


@pytest.mark.asyncio
async def test_create_account_with_broker_config(service):
    """생성 시 broker_config가 DB에 저장/로드."""
    account = _make_account(broker_config={"is_paper": True, "hts_id": "myid"})
    created = await service.create(account)

    assert created.broker_config == {"is_paper": True, "hts_id": "myid"}

    # DB에서 다시 로드
    fetched = await service.get("main")
    assert fetched.broker_config == {"is_paper": True, "hts_id": "myid"}


# ── 기본 테스트 계좌 ──────────────────────────────────


@pytest.mark.asyncio
async def test_create_default_test_account(service):
    """기본 테스트 계좌 자동 생성."""
    account = await service.create_default_test_account()

    assert account.account_id == "test"
    assert account.exchange == "TEST"
    assert account.trading_mode == TradingMode.VIRTUAL
    assert account.broker_type == "test"


@pytest.mark.asyncio
async def test_create_default_test_account_idempotent(service):
    """이미 존재하면 기존 계좌 반환 (멱등성)."""
    first = await service.create_default_test_account()
    second = await service.create_default_test_account()

    assert first.account_id == second.account_id


# ── public create() seed 우회 차단 + private _create_seed_account 가드 (#1216 P2) ──


@pytest.mark.asyncio
async def test_create_public_api_has_no_bootstrap_kwarg(service):
    """public ``create()`` 시그니처는 ``_bootstrap`` 키워드를 받지 않는다 (#1216 P2).

    외부 호출자가 ``_bootstrap=True`` 로 RESTRICTED 예약어( ``"test"`` ) 검증을
    우회할 수 없도록 시그니처에서 완전히 제거됐는지 회귀 방지.
    """
    import inspect

    sig = inspect.signature(service.create)
    assert "_bootstrap" not in sig.parameters, (
        f"public create() must not expose _bootstrap kwarg; got params="
        f"{list(sig.parameters)}"
    )


@pytest.mark.asyncio
async def test_create_public_api_rejects_seed_id_for_test_broker(service):
    """seed account_id ``"test"`` 는 public ``create()`` 에서 broker_type 무관 거부.

    seed 우회가 사라졌으므로, 외부 호출자가 정확한 (broker_type, account_id)
    pair를 넘겨도 public 경로에서는 RESTRICTED 가드가 막아야 한다 (#1216 P2).
    bootstrap은 :meth:`AccountService.create_default_test_account` 만의 책임.
    """
    account = _make_account(account_id="test", broker_type="test")

    with pytest.raises(InvalidAccountIdError) as exc_info:
        await service.create(account)

    msg = str(exc_info.value)
    assert "ante init" in msg
    assert "시드 계좌" in msg


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_id",
    [
        "default",  # fallback 예약어
        "random",  # seed 화이트리스트 밖
        "main",  # 일반 valid이지만 seed 아님
        "ab",  # 형식 위반 (너무 짧음, 동시에 seed 아님)
    ],
)
async def test_create_seed_account_rejects_non_seed(service, bad_id):
    """private seed helper는 (broker_type, default_account_id) pair만 허용.

    오케스트레이션 helper(``create_default_test_account``)가 잘못된 입력을
    넘기더라도 'default'/패턴 위반/임의 ID가 슬쩍 통과되지 않게 막는
    defense-in-depth 가드 (#1216 P2). 여기서는
    broker_type='test'(default_account_id='test')와 mismatch인 케이스들이다.
    """
    account = _make_account(account_id=bad_id, broker_type="test")

    with pytest.raises(InvalidAccountIdError) as exc_info:
        await service._create_seed_account(account)

    msg = str(exc_info.value)
    assert "seed 계좌 생성" in msg
    assert "valid pairs" in msg


@pytest.mark.asyncio
async def test_create_seed_account_rejects_empty(service):
    """빈 문자열 account_id는 ``_create_seed_account`` 에서 거부된다 (pair 불일치)."""
    # _make_account의 default 분기로 직접 만들지 못하므로 명시적으로 구성.
    account = _make_account(account_id="", broker_type="test")

    with pytest.raises(InvalidAccountIdError):
        await service._create_seed_account(account)


@pytest.mark.asyncio
async def test_create_seed_account_accepts_seed_test(service):
    """정확한 (test, test) pair는 ``_create_seed_account`` 에서 통과한다."""
    preset = BROKER_PRESETS["test"]
    account = _make_account(
        account_id=preset.default_account_id,
        broker_type="test",
        credentials={k: "test" for k in preset.required_credentials},
    )

    result = await service._create_seed_account(account)

    assert result.account_id == "test"
    assert result.broker_type == "test"
    assert result.status == AccountStatus.ACTIVE


@pytest.mark.asyncio
async def test_create_seed_account_accepts_seed_kis_domestic(service):
    """정확한 (kis-domestic, domestic) pair도 ``_create_seed_account`` 에서 통과.

    BROKER_PRESETS에 정의된 모든 pair가 동일하게 허용되는지 회귀 방지.
    """
    preset = BROKER_PRESETS["kis-domestic"]
    account = _make_account(
        account_id=preset.default_account_id,
        exchange=preset.exchange,
        broker_type="kis-domestic",
        credentials={k: "test" for k in preset.required_credentials},
    )

    result = await service._create_seed_account(account)

    assert result.account_id == "domestic"
    assert result.broker_type == "kis-domestic"
    assert result.status == AccountStatus.ACTIVE


@pytest.mark.asyncio
async def test_create_seed_account_rejects_seed_id_with_wrong_broker_type(service):
    """``account_id='test'`` + ``broker_type='kis-domestic'``는 거부된다 (#1216 P2).

    이전 구현은 account_id가 BROKER_PRESETS의 default_account_id set에
    포함되기만 하면 통과시켜, 호출자가 RESTRICTED 예약어 'test'를
    비-test broker 아래에 저장하는 우회가 가능했다. 새 가드는
    (broker_type, default_account_id) pair 정확 일치를 요구한다.
    """
    preset = BROKER_PRESETS["kis-domestic"]
    account = _make_account(
        account_id="test",  # test preset의 seed
        broker_type="kis-domestic",  # 그러나 broker_type은 다른 preset
        credentials={k: "test" for k in preset.required_credentials},
    )

    with pytest.raises(InvalidAccountIdError) as exc_info:
        await service._create_seed_account(account)

    msg = str(exc_info.value)
    assert "seed 계좌 생성" in msg
    assert "valid pairs" in msg
    assert "'test'" in msg  # 입력된 account_id가 메시지에 포함


@pytest.mark.asyncio
async def test_create_seed_account_rejects_cross_pair_domestic_with_test_broker(
    service,
):
    """``account_id='domestic'`` + ``broker_type='test'`` (반대 mismatch)도 거부."""
    account = _make_account(
        account_id="domestic",  # kis-domestic preset의 seed
        broker_type="test",  # 그러나 broker_type은 다른 preset
        credentials={"app_key": "test", "app_secret": "test"},
    )

    with pytest.raises(InvalidAccountIdError):
        await service._create_seed_account(account)


@pytest.mark.asyncio
async def test_create_seed_account_rejects_unknown_broker_type(service):
    """알 수 없는 ``broker_type`` 은 ``_create_seed_account`` pair 검증에서 거부된다.

    BROKER_PRESETS.get(broker_type)이 None이므로 InvalidBrokerTypeError가
    아니라 seed pair 가드가 먼저 InvalidAccountIdError로 차단한다.
    """
    account = _make_account(
        account_id="test",
        broker_type="bogus-broker",
        credentials={"app_key": "test", "app_secret": "test"},
    )

    with pytest.raises(InvalidAccountIdError) as exc_info:
        await service._create_seed_account(account)

    assert "seed 계좌 생성" in str(exc_info.value)


@pytest.mark.asyncio
async def test_create_default_test_account_seed_path_works(service):
    """``create_default_test_account`` 흐름이 새 helper 적용 후에도 정상 동작.

    회귀 방지: private ``_create_seed_account`` 경로의 pair 화이트리스트
    가드가 기존 bootstrap seed 자동 생성 흐름을 깨지 않아야 한다 (#1216 P2).
    """
    account = await service.create_default_test_account()

    assert account.account_id == "test"
    assert account.broker_type == "test"
    assert account.status == AccountStatus.ACTIVE
    # 멱등성도 함께 확인 (기존 계약 유지)
    again = await service.create_default_test_account()
    assert again.account_id == "test"


# ── DB 영속성 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_db_persistence(db, eventbus):
    """서비스 재시작 후에도 DB에서 계좌 복원."""
    svc1 = AccountService(db, eventbus)
    await svc1.initialize()
    await svc1.create(_make_account())

    # 새 서비스 인스턴스로 재초기화
    svc2 = AccountService(db, eventbus)
    await svc2.initialize()

    accounts = await svc2.list()
    assert len(accounts) == 1
    assert accounts[0].account_id == "main"


# ── 프리셋 ──────────────────────────────────────────


def test_broker_presets_defined():
    """test, kis-domestic, mock 프리셋이 정의되어 있음."""
    assert "test" in BROKER_PRESETS
    assert "kis-domestic" in BROKER_PRESETS
    assert "mock" in BROKER_PRESETS


def _rates(preset):
    return preset.buy_commission_rate, preset.sell_commission_rate


def test_broker_preset_test_values():
    """test 프리셋 기본값 확인."""
    preset = BROKER_PRESETS["test"]
    assert preset.exchange == "TEST"
    assert preset.currency == "KRW"
    assert preset.buy_commission_rate == Decimal("0.00015")
    assert preset.sell_commission_rate == Decimal("0.00195")
    assert _rates(preset) == _rates(BROKER_PRESETS["kis-domestic"])
    # #1333: market buy reserve buffer 기본값. test는 결정적 거동을 위해 0.
    assert preset.market_order_reserve_buffer_rate == Decimal("0")
    assert preset.required_credentials == ["app_key", "app_secret"]
    assert preset.default_rule_types == ()


def test_broker_preset_kis_domestic_values():
    """kis-domestic 프리셋 기본값 확인."""
    preset = BROKER_PRESETS["kis-domestic"]
    assert preset.exchange == "KRX"
    assert preset.currency == "KRW"
    assert preset.buy_commission_rate == Decimal("0.00015")
    assert preset.sell_commission_rate == Decimal("0.00195")
    # #1333: market buy reserve buffer 기본값 0.5%.
    assert preset.market_order_reserve_buffer_rate == Decimal("0.005")
    assert "app_key" in preset.required_credentials
    assert preset.default_rule_types == ("trading_hours",)


def test_broker_preset_mock_values():
    """mock 프리셋은 가상 전용 결정적 브로커의 기본값을 갖는다."""
    preset = BROKER_PRESETS["mock"]
    assert preset.exchange == "TEST"
    assert preset.currency == "KRW"
    assert preset.timezone == "Asia/Seoul"
    assert preset.trading_hours_start == "00:00"
    assert preset.trading_hours_end == "23:59"
    assert preset.buy_commission_rate == Decimal("0.00015")
    assert preset.sell_commission_rate == Decimal("0.00195")
    assert _rates(preset) == _rates(BROKER_PRESETS["kis-domestic"])
    assert preset.market_order_reserve_buffer_rate == Decimal("0")
    assert preset.default_account_id == "mock"
    assert preset.default_name == "모의"
    assert preset.required_credentials == []
    assert preset.default_rule_types == ()


# ── #1333: market_order_reserve_buffer_rate ──────────────


@pytest.mark.asyncio
async def test_market_order_reserve_buffer_rate_db_roundtrip(service):
    """Account 의 market_order_reserve_buffer_rate 가 DB 왕복에서 Decimal 정밀도로
    보존된다 (#1333).
    """
    account = _make_account(
        "buffer-roundtrip",
        market_order_reserve_buffer_rate=Decimal("0.0075"),
    )
    await service.create(account)

    # 캐시 우회: 신규 service 인스턴스로 DB에서 다시 로드.
    svc2 = AccountService(service._db, service._eventbus)
    await svc2.initialize()
    loaded = await svc2.get("buffer-roundtrip")

    assert loaded.market_order_reserve_buffer_rate == Decimal("0.0075")
    assert isinstance(loaded.market_order_reserve_buffer_rate, Decimal)


@pytest.mark.asyncio
async def test_market_order_reserve_buffer_rate_default_zero(service):
    """Account dataclass default 는 Decimal('0') (#1333)."""
    a = _make_account("buffer-default")
    assert a.market_order_reserve_buffer_rate == Decimal("0")


@pytest.mark.asyncio
async def test_market_order_reserve_buffer_rate_blocked_at_runtime_update(
    service,
) -> None:
    """런타임에서 ``market_order_reserve_buffer_rate`` 변경 시도는 cold-path
    409 (``AccountStructuralChangeRequiresStoppedServerError``)로 차단된다 (#1333).
    """
    from ante.account.errors import (
        AccountStructuralChangeRequiresStoppedServerError,
    )

    await service.create(_make_account("buffer-cold-path"))
    service.mark_runtime_started()

    with pytest.raises(AccountStructuralChangeRequiresStoppedServerError):
        await service.update(
            "buffer-cold-path",
            market_order_reserve_buffer_rate=Decimal("0.01"),
        )


_STRUCTURAL_UPDATE_VALUES: dict[str, object] = {
    "credentials": {"app_key": "changed", "app_secret": "changed"},
    "broker_config": {"changed": True},
    "buy_commission_rate": Decimal("0.002"),
    "sell_commission_rate": Decimal("0.003"),
    "market_order_reserve_buffer_rate": Decimal("0.01"),
    "broker_type": "kis-domestic",
    "exchange": "KRX",
    "currency": "USD",
    "trading_mode": TradingMode.LIVE,
}


@pytest.mark.asyncio
async def test_runtime_started_blocks_every_cold_path_mutation(
    service, db, eventbus
) -> None:
    """mark_runtime_started() 뒤의 cold-path 변경은 모두 즉시 차단되고 DB 는
    바뀌지 않는다: create, delete, repair_timezone, 그리고 STRUCTURAL_FIELDS
    필드마다의 update."""
    from ante.account.errors import (
        AccountStructuralChangeRequiresStoppedServerError,
    )
    from ante.account.service import STRUCTURAL_FIELDS

    assert set(_STRUCTURAL_UPDATE_VALUES) == set(STRUCTURAL_FIELDS)
    await service.create(_make_account("main"))
    service.mark_runtime_started()

    calls = [
        ("create", lambda: service.create(_make_account("fresh"))),
        ("delete", lambda: service.delete("main", deleted_by="tester")),
        ("repair_timezone", lambda: service.repair_timezone("main", "Asia/Tokyo")),
    ]
    for field_name, value in sorted(_STRUCTURAL_UPDATE_VALUES.items()):
        calls.append(
            (
                f"update:{field_name}",
                lambda f=field_name, v=value: service.update("main", **{f: v}),
            )
        )

    not_blocked = []
    for label, call in calls:
        try:
            await call()
        except AccountStructuralChangeRequiresStoppedServerError:
            continue
        not_blocked.append(label)
    assert not_blocked == []

    reloaded = AccountService(db, eventbus)
    await reloaded.initialize()
    with pytest.raises(AccountNotFoundError):
        await reloaded.get("fresh")
    main = await reloaded.get("main")
    assert main.status == AccountStatus.ACTIVE
    assert main.timezone == _make_account("main").timezone
    assert main.currency == "KRW"
    assert main.exchange == "TEST"
    assert main.broker_type == "test"


@pytest.mark.asyncio
async def test_create_default_test_account_uses_preset_buffer(service) -> None:
    """``create_default_test_account`` 가 BrokerPreset 의 buffer(0)를 그대로
    Account 에 반영한다 (#1333).
    """
    acct = await service.create_default_test_account()
    assert acct.market_order_reserve_buffer_rate == Decimal("0")


# ── legacy invalid timezone tolerant load + repair (#1474) ──────────


async def _seed_invalid_timezone_row(
    db,
    *,
    account_id: str = "legacy-tz",
    timezone: str = "Mars/Olympus",
    name: str = "레거시",
    status: str = "active",
) -> None:
    """invalid IANA timezone 으로 DB row 를 직접 삽입하는 helper.

    ``AccountService.create`` 는 ingress 검증 (#1473) 으로 invalid 입력을
    거부하므로, legacy 환경 재현을 위해 raw SQL 로 row 를 심는다. crypto
    credentials 인코딩은 service.create 가 사용하는 ``encrypt_credentials``
    를 재사용해 같은 직렬화 계약을 유지한다 (#1474).
    """
    from datetime import UTC, datetime

    from ante.account.crypto import encrypt_credentials

    now = datetime.now(UTC).isoformat()
    await db.execute(
        """INSERT INTO accounts
           (account_id, name, exchange, currency, timezone,
            trading_hours_start, trading_hours_end, trading_mode,
            broker_type, credentials, broker_config,
            buy_commission_rate, sell_commission_rate,
            market_order_reserve_buffer_rate,
            status, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            account_id,
            name,
            "TEST",
            "KRW",
            timezone,
            "09:00",
            "15:30",
            "virtual",
            "test",
            encrypt_credentials({"app_key": "k", "app_secret": "s"}),
            "{}",
            0.0,
            0.0,
            0.0,
            status,
            now,
            now,
        ),
    )


@pytest.mark.asyncio
async def test_load_invalid_timezone_preserves_stored_value_with_marker(
    db, eventbus, caplog
) -> None:
    """legacy invalid timezone row 가 stored value 보존 + marker 로 노출된다 (#1474).

    initialize 가 crash 없이 완료되고, 로드된 Account 의 ``timezone`` 은
    stored ``"Mars/Olympus"`` 그대로 보존된다 — fallback ``"Asia/Seoul"``
    로 덮어쓰면 후속 ``update()`` 의 전체 row UPDATE 가 silent data
    rewrite 를 일으키므로 절대 안 된다.
    """
    import logging

    svc = AccountService(db, eventbus)
    await svc.initialize()
    await _seed_invalid_timezone_row(db, account_id="legacy-tz")

    with caplog.at_level(logging.WARNING, logger="ante.account.service"):
        svc2 = AccountService(db, eventbus)
        await svc2.initialize()

    acct = await svc2.get("legacy-tz")
    assert acct.timezone == "Mars/Olympus"
    assert acct.timezone_invalid is True

    messages = [r.getMessage() for r in caplog.records]
    assert any("ACCOUNT_INVALID_TIMEZONE_LEGACY" in m for m in messages)
    assert any("legacy-tz" in m for m in messages)
    assert any("ante account repair-timezone" in m for m in messages)


@pytest.mark.asyncio
async def test_initialize_summary_for_mixed_rows(db, eventbus, caplog) -> None:
    """invalid 와 valid 행이 섞여도 모두 load 되고 summary 한 줄이 남는다 (#1474)."""
    import logging

    svc = AccountService(db, eventbus)
    await svc.initialize()
    await svc.create(_make_account("good-1"))
    await svc.create(_make_account("good-2"))
    await _seed_invalid_timezone_row(db, account_id="bad-a", timezone="Mars/Olympus")
    await _seed_invalid_timezone_row(db, account_id="bad-b", timezone="Foo/Bar")

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ante.account.service"):
        svc2 = AccountService(db, eventbus)
        await svc2.initialize()

    # 모든 4 계좌 load
    assert len(await svc2.list()) == 4

    summary_lines = [
        r.getMessage()
        for r in caplog.records
        if "ACCOUNT_INVALID_TIMEZONE_LEGACY summary" in r.getMessage()
    ]
    assert len(summary_lines) == 1
    summary = summary_lines[0]
    assert "count=2" in summary
    assert "bad-a" in summary
    assert "bad-b" in summary


@pytest.mark.asyncio
async def test_get_non_cached_invalid_row_preserves_marker(db, eventbus) -> None:
    """cache miss 경로(``get`` DB fetch) 에서도 marker 가 유지된다 (#1474).

    invalid row 를 ACTIVE 상태로 심고 service 인스턴스를 새로 만든 뒤
    캐시에 없는 별도의 DELETED row 를 ``get`` 으로 조회하면 DB fetch
    경로(``_row_to_account``) 에서도 stored value + marker 가 그대로
    노출돼야 한다.
    """
    svc = AccountService(db, eventbus)
    await svc.initialize()
    # DELETED 상태 invalid row — initialize 가 캐시에 올리지 않으므로 get()
    # 호출 시 반드시 DB fetch 경로를 탄다.
    await _seed_invalid_timezone_row(
        db, account_id="deleted-tz", timezone="Mars/Olympus", status="deleted"
    )

    svc2 = AccountService(db, eventbus)
    await svc2.initialize()
    assert "deleted-tz" not in svc2._accounts  # cache miss 보장

    acct = await svc2.get("deleted-tz")
    assert acct.timezone == "Mars/Olympus"
    assert acct.timezone_invalid is True
    assert acct.status == AccountStatus.DELETED


@pytest.mark.asyncio
async def test_list_status_deleted_invalid_row_preserves_marker(db, eventbus) -> None:
    """``list(status=DELETED)`` (DB 직접 조회) 경로도 marker 를 보존한다 (#1474)."""
    svc = AccountService(db, eventbus)
    await svc.initialize()
    await _seed_invalid_timezone_row(
        db, account_id="deleted-tz", timezone="Mars/Olympus", status="deleted"
    )

    svc2 = AccountService(db, eventbus)
    await svc2.initialize()
    deleted = await svc2.list(status=AccountStatus.DELETED)
    assert len(deleted) == 1
    assert deleted[0].account_id == "deleted-tz"
    assert deleted[0].timezone == "Mars/Olympus"
    assert deleted[0].timezone_invalid is True


@pytest.mark.asyncio
async def test_update_unrelated_field_preserves_invalid_timezone(db, eventbus) -> None:
    """invalid row 의 무관 필드(name) update 시 DB stored timezone 이 보존된다 (#1474).

    silent data rewrite 회귀 회피: 전체 row UPDATE 가 stored
    ``Mars/Olympus`` 를 default 로 덮어쓰면 안 된다.
    """
    svc = AccountService(db, eventbus)
    await svc.initialize()
    await _seed_invalid_timezone_row(db, account_id="legacy-tz")

    svc2 = AccountService(db, eventbus)
    await svc2.initialize()

    updated = await svc2.update("legacy-tz", name="새 이름")
    assert updated.name == "새 이름"
    assert updated.timezone == "Mars/Olympus"
    assert updated.timezone_invalid is True

    # DB stored value 가 그대로인지 raw 조회로 확인 — 전체 row UPDATE 가
    # ``account.timezone`` (stored) 을 그대로 다시 썼는지 검증.
    row = await db.fetch_one(
        "SELECT timezone FROM accounts WHERE account_id = ?",
        ("legacy-tz",),
    )
    assert row["timezone"] == "Mars/Olympus"

    # 새 service 인스턴스로 다시 로드해도 marker 가 살아 있어야 한다.
    svc3 = AccountService(db, eventbus)
    await svc3.initialize()
    reloaded = await svc3.get("legacy-tz")
    assert reloaded.timezone == "Mars/Olympus"
    assert reloaded.timezone_invalid is True


@pytest.mark.asyncio
async def test_update_timezone_explicit_resets_marker(db, eventbus) -> None:
    """timezone 을 명시적으로 update 하면 marker 가 False 로 리셋된다 (#1474)."""
    svc = AccountService(db, eventbus)
    await svc.initialize()
    await _seed_invalid_timezone_row(db, account_id="legacy-tz")

    svc2 = AccountService(db, eventbus)
    await svc2.initialize()

    updated = await svc2.update("legacy-tz", timezone="Asia/Tokyo")
    assert updated.timezone == "Asia/Tokyo"
    assert updated.timezone_invalid is False

    row = await db.fetch_one(
        "SELECT timezone FROM accounts WHERE account_id = ?",
        ("legacy-tz",),
    )
    assert row["timezone"] == "Asia/Tokyo"


@pytest.mark.asyncio
async def test_repair_timezone_delegates_to_update(db, eventbus) -> None:
    """``repair_timezone`` 이 ``update(timezone=...)`` 과 동등한 결과를 낸다 (#1474)."""
    svc = AccountService(db, eventbus)
    await svc.initialize()
    await _seed_invalid_timezone_row(db, account_id="legacy-tz")

    svc2 = AccountService(db, eventbus)
    await svc2.initialize()

    repaired = await svc2.repair_timezone("legacy-tz", "America/New_York")
    assert repaired.timezone == "America/New_York"
    assert repaired.timezone_invalid is False

    row = await db.fetch_one(
        "SELECT timezone FROM accounts WHERE account_id = ?",
        ("legacy-tz",),
    )
    assert row["timezone"] == "America/New_York"


@pytest.mark.asyncio
async def test_repair_timezone_invalid_input_rejected(db, eventbus) -> None:
    """invalid IANA 입력은 ``ValueError`` 로 거부된다 (#1474 — #1473 ingress 재사용)."""
    svc = AccountService(db, eventbus)
    await svc.initialize()
    await _seed_invalid_timezone_row(db, account_id="legacy-tz")

    svc2 = AccountService(db, eventbus)
    await svc2.initialize()

    with pytest.raises(ValueError, match="invalid IANA timezone"):
        await svc2.repair_timezone("legacy-tz", "Mars/Olympus")

    # DB 의 stored 값이 그대로 보존됐는지 확인.
    row = await db.fetch_one(
        "SELECT timezone FROM accounts WHERE account_id = ?",
        ("legacy-tz",),
    )
    assert row["timezone"] == "Mars/Olympus"


@pytest.mark.asyncio
async def test_repair_timezone_runtime_started_blocked(db, eventbus) -> None:
    """runtime 시작 후에는 cold-path guard 가 즉시 차단한다 (#1474)."""
    from ante.account.errors import (
        AccountStructuralChangeRequiresStoppedServerError,
    )

    svc = AccountService(db, eventbus)
    await svc.initialize()
    await _seed_invalid_timezone_row(db, account_id="legacy-tz")

    svc2 = AccountService(db, eventbus)
    await svc2.initialize()
    svc2.mark_runtime_started()

    with pytest.raises(AccountStructuralChangeRequiresStoppedServerError):
        await svc2.repair_timezone("legacy-tz", "Asia/Tokyo")

    # DB 가 변경되지 않았는지 검증.
    row = await db.fetch_one(
        "SELECT timezone FROM accounts WHERE account_id = ?",
        ("legacy-tz",),
    )
    assert row["timezone"] == "Mars/Olympus"


# ── #2540: timezone 진입점 · reserve buffer 기본값과 마이그레이션 ──────────


@pytest.mark.asyncio
async def test_initialize_no_summary_when_all_timezones_valid(
    db, eventbus, caplog
) -> None:
    """invalid timezone 계좌가 0건이면 initialize 는 summary 줄을 남기지 않는다."""
    import logging

    svc = AccountService(db, eventbus)
    await svc.initialize()
    await svc.create(_make_account("good-1"))

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ante.account.service"):
        svc2 = AccountService(db, eventbus)
        await svc2.initialize()

    assert len(await svc2.list()) == 1
    assert not any(
        "ACCOUNT_INVALID_TIMEZONE_LEGACY" in r.getMessage() for r in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_timezone", ["", "Mars/Olympus"])
async def test_update_rejects_empty_and_invalid_timezone(service, bad_timezone):
    """update() 는 None 이 아닌 timezone 이면 ``""`` 까지 IANA 검증해 거부한다."""
    await service.create(_make_account("tz-update", timezone="Asia/Tokyo"))

    with pytest.raises(ValueError, match="invalid IANA timezone"):
        await service.update("tz-update", timezone=bad_timezone)

    row = await service._db.fetch_one(
        "SELECT timezone FROM accounts WHERE account_id = ?", ("tz-update",)
    )
    assert row["timezone"] == "Asia/Tokyo"
    assert (await service.get("tz-update")).timezone == "Asia/Tokyo"


@pytest.mark.asyncio
async def test_seed_account_rejects_invalid_preset_timezone(
    service, monkeypatch
) -> None:
    """seed 경로도 BROKER_PRESETS 의 invalid timezone 을 거부하고 저장하지 않는다."""
    from dataclasses import replace

    monkeypatch.setitem(
        BROKER_PRESETS,
        "test",
        replace(BROKER_PRESETS["test"], timezone="Mars/Olympus"),
    )

    with pytest.raises(ValueError, match="invalid IANA timezone"):
        await service.create_default_test_account()

    stored = await service._db.fetch_one(
        "SELECT account_id FROM accounts WHERE account_id = 'test'"
    )
    assert stored is None
    with pytest.raises(AccountNotFoundError):
        await service.get("test")


_LEGACY_ACCOUNTS_DDL = """\
CREATE TABLE accounts (
    account_id   TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    exchange     TEXT NOT NULL,
    currency     TEXT NOT NULL,
    timezone     TEXT NOT NULL DEFAULT 'Asia/Seoul',
    trading_hours_start TEXT NOT NULL DEFAULT '09:00',
    trading_hours_end   TEXT NOT NULL DEFAULT '15:30',
    trading_mode TEXT NOT NULL DEFAULT 'virtual'
        CHECK(trading_mode IN ('virtual', 'live')),
    broker_type  TEXT NOT NULL,
    credentials  TEXT NOT NULL DEFAULT '{}',
    broker_config TEXT NOT NULL DEFAULT '{}',
    buy_commission_rate  REAL NOT NULL DEFAULT 0,
    sell_commission_rate REAL NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'active'
        CHECK(status IN ('active', 'suspended', 'deleted')),
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


async def _seed_legacy_accounts_without_buffer(db, rows) -> None:
    """``market_order_reserve_buffer_rate`` 컬럼이 없는 legacy accounts 테이블."""
    from ante.account.crypto import encrypt_credentials

    await db.execute_script(_LEGACY_ACCOUNTS_DDL)
    for account_id, exchange, broker_type in rows:
        await db.execute(
            "INSERT INTO accounts (account_id, name, exchange, currency, "
            "broker_type, credentials) VALUES (?, ?, ?, 'KRW', ?, ?)",
            (
                account_id,
                account_id,
                exchange,
                broker_type,
                encrypt_credentials({"app_key": "k", "app_secret": "s"}),
            ),
        )


async def _buffer_column_present(db) -> bool:
    rows = await db.fetch_all("PRAGMA table_info(accounts)")
    return any(r["name"] == "market_order_reserve_buffer_rate" for r in rows)


@pytest.mark.asyncio
async def test_legacy_buffer_migration_backfills_only_test_broker(db, eventbus) -> None:
    """legacy DB 마이그레이션: test broker 는 0, 그 밖은 DDL default 0.005."""
    await _seed_legacy_accounts_without_buffer(
        db, [("legacy-test", "TEST", "test"), ("legacy-kis", "KRX", "kis-domestic")]
    )
    assert not await _buffer_column_present(db)

    svc = AccountService(db, eventbus)
    await svc.initialize()

    assert await _buffer_column_present(db)
    test_acct = await svc.get("legacy-test")
    kis_acct = await svc.get("legacy-kis")
    assert test_acct.market_order_reserve_buffer_rate == Decimal("0")
    assert kis_acct.market_order_reserve_buffer_rate == Decimal("0.005")


_LEGACY_BUFFER_ROWS = [
    ("legacy-test", "TEST", "test"),
    ("legacy-kis", "KRX", "kis-domestic"),
    ("legacy-overseas", "NASDAQ", "kis-overseas"),
    ("legacy-unknown", "KRX", "unknown-broker"),
]


class _AlterRecordingDatabase(Database):
    """buffer 컬럼 ALTER 의 결과를 기록하는 Database."""

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.alter_errors: list[BaseException] = []
        self.other_script_errors: list[BaseException] = []

    async def execute_script(self, sql: str) -> None:
        try:
            await super().execute_script(sql)
        except Exception as exc:
            if "ADD COLUMN market_order_reserve_buffer_rate" in sql:
                self.alter_errors.append(exc)
            else:
                self.other_script_errors.append(exc)
            raise


@pytest.mark.asyncio
async def test_row_without_buffer_column_falls_back_to_migration_value(
    tmp_path, eventbus
) -> None:
    """ALTER 가 실패해 컬럼이 없으면 마이그레이션이 줬을 값(test 0, 그 밖 0.005)."""
    import sqlite3

    alter_attempts: list[str] = []

    class AlterFailingDatabase(Database):
        async def execute_script(self, sql: str) -> None:
            if "ADD COLUMN market_order_reserve_buffer_rate" in sql:
                alter_attempts.append(sql)
                raise sqlite3.OperationalError("database is locked")
            await super().execute_script(sql)

    database = AlterFailingDatabase(str(tmp_path / "legacy.db"))
    await database.connect()
    try:
        await _seed_legacy_accounts_without_buffer(
            database,
            [("legacy-test", "TEST", "test"), ("legacy-kis", "KRX", "kis-domestic")],
        )

        svc = AccountService(database, eventbus)
        await svc.initialize()

        assert len(alter_attempts) == 1
        assert not await _buffer_column_present(database)
        test_acct = await svc.get("legacy-test")
        kis_acct = await svc.get("legacy-kis")
        assert test_acct.market_order_reserve_buffer_rate == Decimal("0")
        assert kis_acct.market_order_reserve_buffer_rate == Decimal("0.005")
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_real_write_lock_fails_only_alter_and_loads_migration_value(
    tmp_path, eventbus
) -> None:
    """다른 연결의 쓰기 잠금: CREATE 는 지나가고 ALTER 만 잠김으로 실패한다."""
    import sqlite3

    db_path = str(tmp_path / "locked.db")
    database = _AlterRecordingDatabase(db_path)
    await database.connect()
    holder = sqlite3.connect(db_path, isolation_level=None)
    try:
        await _seed_legacy_accounts_without_buffer(
            database,
            [("legacy-test", "TEST", "test"), ("legacy-kis", "KRX", "kis-domestic")],
        )
        await database._get_writer().execute("PRAGMA busy_timeout=50")
        holder.execute("BEGIN IMMEDIATE")

        svc = AccountService(database, eventbus)
        await svc.initialize()

        holder.execute("ROLLBACK")
        assert database.other_script_errors == []
        assert len(database.alter_errors) == 1
        assert "locked" in str(database.alter_errors[0])
        assert not await _buffer_column_present(database)
        test_acct = await svc.get("legacy-test")
        kis_acct = await svc.get("legacy-kis")
        assert test_acct.market_order_reserve_buffer_rate == Decimal("0")
        assert kis_acct.market_order_reserve_buffer_rate == Decimal("0.005")
    finally:
        holder.close()
        await database.close()


async def _load_buffers(tmp_path, eventbus, name: str, *, lock: bool) -> dict:
    import sqlite3

    db_path = str(tmp_path / name)
    database = _AlterRecordingDatabase(db_path)
    await database.connect()
    holder = sqlite3.connect(db_path, isolation_level=None)
    try:
        await _seed_legacy_accounts_without_buffer(database, _LEGACY_BUFFER_ROWS)
        await database._get_writer().execute("PRAGMA busy_timeout=50")
        if lock:
            holder.execute("BEGIN IMMEDIATE")
        svc = AccountService(database, eventbus)
        await svc.initialize()
        if lock:
            holder.execute("ROLLBACK")
        assert len(database.alter_errors) == (1 if lock else 0)
        assert await _buffer_column_present(database) is (not lock)
        return {
            account_id: (await svc.get(account_id)).market_order_reserve_buffer_rate
            for account_id, _, _ in _LEGACY_BUFFER_ROWS
        }
    finally:
        holder.close()
        await database.close()


@pytest.mark.asyncio
async def test_alter_failure_fallback_equals_migrated_value_per_broker(
    tmp_path, eventbus
) -> None:
    """잠금으로 ALTER 실패 시 로드값 == 실제 마이그레이션 뒤 로드값(브로커별)."""
    failed = await _load_buffers(tmp_path, eventbus, "failed.db", lock=True)
    migrated = await _load_buffers(tmp_path, eventbus, "migrated.db", lock=False)

    for account_id, _, broker_type in _LEGACY_BUFFER_ROWS:
        assert failed[account_id] == migrated[account_id], broker_type
    assert migrated["legacy-test"] == Decimal("0")
    assert migrated["legacy-kis"] == Decimal("0.005")


# ── #2895: mock 계좌의 broker_config 가격 값은 계좌 생성에서 검사한다 ──────


_BAD_PRICE_VALUES = [
    pytest.param(True, id="true"),
    pytest.param(False, id="false"),
    pytest.param("100", id="str"),
    pytest.param(None, id="none"),
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="inf"),
    pytest.param(float("-inf"), id="neg-inf"),
    pytest.param(float("1e999"), id="cli-1e999"),
    pytest.param(10**400, id="int-overflow"),
    pytest.param(0, id="zero"),
    pytest.param(0.0, id="zero-float"),
    pytest.param(-1, id="negative"),
    pytest.param(-0.5, id="negative-float"),
]


def _mock_account(broker_config: dict, account_id: str = "mock-price") -> Account:
    return Account(
        account_id=account_id,
        name="모의",
        exchange="TEST",
        currency="KRW",
        broker_type="mock",
        trading_mode=TradingMode.VIRTUAL,
        credentials={},
        broker_config=broker_config,
    )


async def _assert_rejected_without_row(service, db, account: Account) -> None:
    with pytest.raises(AccountError) as exc_info:
        await service.create(account)
    assert type(exc_info.value).__name__ == "InvalidBrokerConfigError"
    assert exc_info.value.code == "VALIDATION_ERROR"
    row = await db.fetch_one(
        "SELECT account_id FROM accounts WHERE account_id = ?",
        (account.account_id,),
    )
    assert row is None


@pytest.mark.asyncio
@pytest.mark.parametrize("value", _BAD_PRICE_VALUES)
async def test_mock_create_rejects_invalid_default_price(service, db, value):
    """mock 계좌의 default_price가 가격 정의를 어기면 계좌 생성이 실패한다."""
    await _assert_rejected_without_row(
        service, db, _mock_account({"default_price": value})
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("value", _BAD_PRICE_VALUES)
async def test_mock_create_rejects_invalid_prices_value(service, db, value):
    """mock 계좌의 prices 값 하나라도 가격 정의를 어기면 계좌 생성이 실패한다."""
    await _assert_rejected_without_row(
        service, db, _mock_account({"prices": {"000001": 72000, "000002": value}})
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prices",
    [[72000], "72000", 72000, None, True],
    ids=["list", "str", "int", "none", "bool"],
)
async def test_mock_create_rejects_non_object_prices(service, db, prices):
    """mock 계좌의 prices가 객체가 아니면 계좌 생성이 실패한다."""
    await _assert_rejected_without_row(service, db, _mock_account({"prices": prices}))


@pytest.mark.asyncio
async def test_mock_create_rejects_direct_price_alongside_prices_file(service, db):
    """prices_file과 함께 준 직접 가격도 값이 틀리면 계좌 생성이 실패한다."""
    await _assert_rejected_without_row(
        service,
        db,
        _mock_account({"prices_file": "/abs/prices.json", "default_price": 0}),
    )


@pytest.mark.asyncio
async def test_mock_seed_create_rejects_invalid_price(service, db):
    """seed 계좌 생성도 같은 지점을 지나 거부된다."""
    account = _mock_account({"default_price": float("nan")}, account_id="mock")
    with pytest.raises(AccountError) as exc_info:
        await service._create_seed_account(account)
    assert type(exc_info.value).__name__ == "InvalidBrokerConfigError"
    assert await db.fetch_one("SELECT 1 FROM accounts WHERE account_id='mock'") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broker_config",
    [
        pytest.param({}, id="no-keys"),
        pytest.param({"default_price": 50000}, id="int-default"),
        pytest.param({"default_price": 0.01}, id="float-default"),
        pytest.param({"prices": {}}, id="empty-prices"),
        pytest.param(
            {"prices": {"000001": 72000, "000002": 160000.5}, "default_price": 1},
            id="int-float-prices",
        ),
        pytest.param({"prices_file": "/abs/missing.json"}, id="prices-file-only"),
        pytest.param({"prices_file": "relative.json"}, id="prices-file-relative"),
        pytest.param({"initial_cash": float("inf")}, id="other-numeric-key"),
    ],
)
async def test_mock_create_accepts_valid_or_absent_prices(service, broker_config):
    """유효한 가격·가격 키 없음·prices_file만 있는 mock 계좌는 생성된다."""
    created = await service.create(_mock_account(broker_config))
    assert created.broker_config == broker_config


@pytest.mark.asyncio
async def test_mock_create_valid_direct_price_with_prices_file_left_to_adapter(
    service,
):
    """직접 가격이 유효하면 prices_file과 함께여도 생성은 통과하고 어댑터가 거부한다."""
    await service.create(
        _mock_account({"prices_file": "/abs/prices.json", "default_price": 100})
    )
    with pytest.raises(BrokerError, match="함께 줄 수 없음"):
        await service._build_broker_adapter("mock-price")


@pytest.mark.asyncio
async def test_non_mock_broker_config_prices_not_checked(service):
    """mock이 아닌 broker_type의 broker_config 가격 값은 검사하지 않는다."""
    account = _make_account(
        "test-prices",
        broker_config={"default_price": float("nan"), "prices": "x"},
    )
    created = await service.create(account)
    assert created.account_id == "test-prices"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored",
    [
        pytest.param('{"default_price": NaN}', id="nan-default"),
        pytest.param('{"prices": {"000001": true}}', id="bool-price"),
    ],
)
async def test_existing_mock_row_with_invalid_price_still_assembles(
    service, db, eventbus, stored
):
    """이미 저장된 잘못된 가격의 mock 계좌도 어댑터 조립은 지금과 같다."""
    await service.create(_mock_account({}))
    await db.execute(
        "UPDATE accounts SET broker_config = ? WHERE account_id = ?",
        (stored, "mock-price"),
    )
    fresh = AccountService(db, eventbus)
    await fresh.initialize()
    adapter = await fresh._build_broker_adapter("mock-price")
    if "NaN" in stored:
        assert math.isnan(await adapter.get_current_price("000009"))
    else:
        assert await adapter.get_current_price("000001") is True


# ── 필수 인증정보의 빈 값·공백만의 값 (#2825) ──────────────────

_BLANK_VALUES = ["", "  ", "\t\n", "　"]
_SECRET_MARK = "SECRET-MARK-2825"


def test_is_blank_credential_matches_falsy_or_whitespace_only():
    """거짓 값이거나 공백만인 문자열이면 비었다. 비문자열 참 값은 비지 않았다."""
    from ante.account.models import is_blank_credential

    for value in [None, "", 0, False, "  ", "\t\n", "　"]:
        assert is_blank_credential(value), repr(value)
    for value in ["k", " k ", 1234, True, ["x"]]:
        assert not is_blank_credential(value), repr(value)


def test_missing_required_credentials_keeps_preset_order_and_returns_keys_only():
    """빠진 키를 프리셋 순서로 돌려준다(값이 아니라 키 이름만)."""
    from ante.account.models import missing_required_credentials

    required = ["app_key", "app_secret", "account_no"]
    credentials = {"app_key": _SECRET_MARK, "app_secret": "  ", "is_paper": ""}

    assert missing_required_credentials(required, credentials) == [
        "app_secret",
        "account_no",
    ]
    assert missing_required_credentials([], {"app_key": " "}) == []
    full = {"app_key": 1, "app_secret": "s", "account_no": 9}
    assert missing_required_credentials(required, full) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", _BLANK_VALUES)
async def test_create_rejects_blank_required_credential(service, db, blank):
    """필수 키의 값이 비었거나 공백만이면 거부하고 행을 만들지 않는다."""
    account = _make_account(credentials={"app_key": blank, "app_secret": _SECRET_MARK})

    with pytest.raises(MissingCredentialsError) as exc:
        await service.create(account)

    message = str(exc.value)
    assert "app_key" in message
    assert _SECRET_MARK not in message
    rows = await db.fetch_all(
        "SELECT account_id FROM accounts WHERE account_id = ?", ("main",)
    )
    assert rows == []


@pytest.mark.asyncio
async def test_create_does_not_judge_extra_keys(service):
    """프리셋의 필수 키가 아닌 여분 키는 판정하지 않는다."""
    account = _make_account(
        credentials={"app_key": "k", "app_secret": "s", "is_paper": "  "}
    )

    result = await service.create(account)

    assert result.credentials["is_paper"] == "  "


@pytest.mark.asyncio
async def test_create_keeps_surrounding_whitespace_without_normalizing(service):
    """앞뒤 공백이 있는 값은 거부하지도 자르지도 않는다."""
    result = await service.create(
        _make_account(credentials={"app_key": " k ", "app_secret": "s\n"})
    )

    stored = await service.get(result.account_id)
    assert stored.credentials == {"app_key": " k ", "app_secret": "s\n"}


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", _BLANK_VALUES)
async def test_update_rejects_blank_credentials_and_keeps_stored(service, blank):
    """수정으로 넘긴 인증정보가 비었거나 공백만이면 거부하고 저장값을 두지 않는다."""
    await service.create(
        _make_account(credentials={"app_key": "k0", "app_secret": "s0"})
    )

    with pytest.raises(MissingCredentialsError) as exc:
        await service.update(
            "main", credentials={"app_key": _SECRET_MARK, "app_secret": blank}
        )

    assert "app_secret" in str(exc.value)
    assert _SECRET_MARK not in str(exc.value)
    stored = await service.get("main")
    assert stored.credentials == {"app_key": "k0", "app_secret": "s0"}


async def _store_blank_kis_account(service, db, eventbus) -> AccountService:
    """공백 인증정보가 저장된 KIS 계좌를 두고 기동 때처럼 새 서비스를 띄운다."""
    from ante.account.crypto import encrypt_credentials

    preset = BROKER_PRESETS["kis-domestic"]
    await service.create(
        _make_account(
            account_id="kis1",
            exchange="KRX",
            broker_type="kis-domestic",
            credentials={k: "v" for k in preset.required_credentials},
        )
    )
    blank = {"app_key": "  ", "app_secret": "", "account_no": "1"}
    await db.execute(
        "UPDATE accounts SET credentials = ? WHERE account_id = ?",
        (encrypt_credentials(blank), "kis1"),
    )
    booted = AccountService(db, eventbus)
    await booted.initialize()
    return booted


@pytest.mark.asyncio
async def test_update_broker_config_only_skips_credential_judgement(
    service, db, eventbus
):
    """``broker_config``만 바꾸는 수정은 저장된 공백 인증정보를 판정하지 않는다."""
    booted = await _store_blank_kis_account(service, db, eventbus)

    updated = await booted.update("kis1", broker_config={"is_paper": True})

    assert updated.broker_config == {"is_paper": True}
    assert updated.credentials["app_key"] == "  "


@pytest.mark.asyncio
async def test_is_paper_migration_succeeds_with_stored_blank_credentials(
    service, db, eventbus
):
    """데몬 기동의 is_paper 이행은 공백 인증정보가 저장된 KIS 계좌에서도 끝난다."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from ante.main import _migrate_is_paper_to_broker_config

    booted = await _store_blank_kis_account(service, db, eventbus)
    config = MagicMock()
    config.get.return_value = True

    await _migrate_is_paper_to_broker_config(
        SimpleNamespace(config=config, account_service=booted)
    )

    stored = await booted.get("kis1")
    assert stored.broker_config["is_paper"] is True
    assert stored.credentials["app_key"] == "  "


@pytest.mark.asyncio
async def test_mock_account_without_credentials_creates_and_updates(service):
    """인증정보가 없는 ``mock`` 계좌의 생성·수정은 지금처럼 통과한다."""
    account = _make_account(account_id="mock1", broker_type="mock", credentials={})

    await service.create(account)
    await service.update("mock1", credentials={})
    updated = await service.update("mock1", broker_config={"x": 1})

    assert updated.credentials == {}


# ── 수수료율의 범위 (#3918) ──────────────────────────────

_BAD_RATES = {
    "below-zero": Decimal("-0.0001"),
    "one": Decimal("1"),
    "infinite": Decimal("Infinity"),
    "nan": float("nan"),
    "none": None,
    "text": "0.001",
}


@pytest.mark.parametrize("value", _BAD_RATES.values(), ids=_BAD_RATES)
@pytest.mark.parametrize("field", ["buy_commission_rate", "sell_commission_rate"])
@pytest.mark.asyncio
async def test_a_rate_out_of_range_is_not_stored(service, field, value):
    """만들 때도 고칠 때도 거부하고, 있던 계좌와 저장된 행은 그대로다."""
    made = _make_account(account_id="fresh")
    setattr(made, field, value)
    with pytest.raises(ValueError, match="수수료율"):
        await service.create(made)
    assert await service._db.fetch_all("SELECT * FROM accounts") == []

    await service.create(_make_account())
    before = await service._db.fetch_all("SELECT * FROM accounts")
    kept = getattr(await service.get("main"), field)
    with pytest.raises(ValueError, match="수수료율"):
        await service.update("main", name="다른 이름", **{field: value})
    assert await service._db.fetch_all("SELECT * FROM accounts") == before
    assert getattr(await service.get("main"), field) == kept
    assert (await service.get("main")).name != "다른 이름"


@pytest.mark.parametrize("value", [Decimal("0"), 0, 0.9999])
@pytest.mark.asyncio
async def test_a_rate_in_range_is_stored(service, value):
    await service.create(_make_account())
    await service.update("main", buy_commission_rate=value, sell_commission_rate=value)
    (row,) = await service._db.fetch_all("SELECT * FROM accounts")
    assert (row["buy_commission_rate"], row["sell_commission_rate"]) == (value, value)
