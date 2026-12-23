"""SignalKeyManager 및 BotManager 시그널 키 연동 테스트."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.bot.signal_key import SignalKeyManager
from ante.core import Database
from ante.strategy.base import Signal, Strategy, StrategyMeta

# ── SignalKeyManager 단독 테스트 ─────────────────────


def _make_transaction_cm(db: MagicMock):  # noqa: ANN202
    """Database.transaction() context manager mock factory.

    #1901: rotate() 가 ``async with self._db.transaction():`` 로 DELETE+INSERT
    를 묶기 시작했으므로 mock 도 동등한 async context manager 를 제공해야
    한다. 컨텍스트는 db 자신을 yield 한다 (실제 구현과 동일 시맨틱).
    """

    @asynccontextmanager
    async def _tx():  # noqa: ANN202
        yield db

    return _tx


@pytest.fixture
def db() -> MagicMock:
    """Database mock."""
    mock_db = MagicMock()
    mock_db.execute = AsyncMock()
    mock_db.execute_script = AsyncMock()
    mock_db.fetch_one = AsyncMock(return_value=None)
    mock_db.fetch_all = AsyncMock(return_value=[])
    mock_db.transaction = MagicMock(side_effect=_make_transaction_cm(mock_db))
    return mock_db


@pytest.fixture
def skm(db: MagicMock) -> SignalKeyManager:
    """SignalKeyManager 인스턴스."""
    return SignalKeyManager(db)


@pytest.fixture
async def stored(tmp_path: Path) -> AsyncIterator[SignalKeyManager]:
    """실제 임시 DB 위의 SignalKeyManager."""
    database = Database(str(tmp_path / "keys.db"))
    await database.connect()
    try:
        manager = SignalKeyManager(database)
        await manager.initialize()
        yield manager
    finally:
        await database.close()


async def _rows(manager: SignalKeyManager) -> list[tuple[str, str]]:
    rows = await manager._db.fetch_all(
        "SELECT key_id, bot_id FROM signal_keys ORDER BY bot_id"
    )
    return [(row["key_id"], row["bot_id"]) for row in rows]


class TestSignalKeyGenerate:
    """키 발급 테스트."""

    async def test_generate_key_format(self, stored: SignalKeyManager) -> None:
        """발급된 키가 sk_ 접두사 + hex 형식."""
        key = await stored.generate("bot-001")
        assert key.startswith("sk_")
        assert len(key) == 3 + 32  # "sk_" + 32 hex chars

    async def test_generate_unique_keys(self, stored: SignalKeyManager) -> None:
        """매번 고유한 키 발급."""
        key1 = await stored.generate("bot-001")
        key2 = await stored.generate("bot-002")
        assert key1 != key2
        assert await _rows(stored) == [(key1, "bot-001"), (key2, "bot-002")]

    async def test_generate_returns_existing(self, stored: SignalKeyManager) -> None:
        """이미 키가 있으면 기존 키를 돌려주고 행을 바꾸지 않는다."""
        await stored._db.execute(
            "INSERT INTO signal_keys VALUES (?, ?, ?)",
            ("sk_existing123", "bot-001", "2000-01-01 00:00:00"),
        )
        key = await stored.generate("bot-001")
        assert key == "sk_existing123"
        assert await stored._db.fetch_all("SELECT * FROM signal_keys") == [
            {
                "key_id": "sk_existing123",
                "bot_id": "bot-001",
                "created_at": "2000-01-01 00:00:00",
            }
        ]

    async def test_generate_saves_to_db(self, stored: SignalKeyManager) -> None:
        """키 발급 시 DB에 저장."""
        key = await stored.generate("bot-001")
        assert await _rows(stored) == [(key, "bot-001")]


class TestSignalKeyGet:
    """키 조회 테스트."""

    async def test_get_existing_key(self, skm: SignalKeyManager, db: MagicMock) -> None:
        """존재하는 키 조회."""
        db.fetch_one = AsyncMock(return_value={"key_id": "sk_abc123"})
        key = await skm.get_key("bot-001")
        assert key == "sk_abc123"

    async def test_get_nonexistent_key(self, skm: SignalKeyManager) -> None:
        """없는 키 조회 시 None."""
        key = await skm.get_key("bot-999")
        assert key is None


class TestSignalKeyRotate:
    """키 재발급 테스트."""

    async def test_rotate_generates_new_key(
        self, skm: SignalKeyManager, db: MagicMock
    ) -> None:
        """재발급 시 새 키 반환."""
        db.fetch_one = AsyncMock(return_value={"key_id": "sk_old"})
        new_key = await skm.rotate("bot-001")
        assert new_key.startswith("sk_")
        assert new_key != "sk_old"

    async def test_rotate_deletes_old_key(
        self, skm: SignalKeyManager, db: MagicMock
    ) -> None:
        """재발급 시 기존 키 삭제."""
        db.fetch_one = AsyncMock(return_value={"key_id": "sk_old"})
        await skm.rotate("bot-001")
        # DELETE + INSERT 호출
        assert db.execute.call_count == 2
        delete_call = db.execute.call_args_list[0]
        assert "DELETE FROM signal_keys" in delete_call[0][0]


class TestSignalKeyRevoke:
    """키 폐기 테스트."""

    async def test_revoke_existing(self, stored: SignalKeyManager) -> None:
        """존재하는 키 폐기. 다른 봇의 키는 그대로다."""
        await stored.generate("bot-001")
        other = await stored.generate("bot-002")
        assert await stored.revoke("bot-001") is True
        assert await _rows(stored) == [(other, "bot-002")]

    async def test_revoke_nonexistent(self, stored: SignalKeyManager) -> None:
        """없는 키 폐기 시 False."""
        other = await stored.generate("bot-002")
        assert await stored.revoke("bot-999") is False
        assert await _rows(stored) == [(other, "bot-002")]


class TestSignalKeyValidate:
    """키 검증 테스트."""

    async def test_validate_valid_key(self, stored: SignalKeyManager) -> None:
        """유효한 키 → 그 키의 bot_id 반환."""
        key = await stored.generate("bot-001")
        other = await stored.generate("bot-002")
        assert await stored.validate_key(key) == "bot-001"
        assert await stored.validate_key(other) == "bot-002"

    async def test_validate_invalid_key(self, stored: SignalKeyManager) -> None:
        """무효한 키 → None."""
        await stored.generate("bot-001")
        assert await stored.validate_key("sk_invalid") is None

    async def test_validate_rotated_key(self, stored: SignalKeyManager) -> None:
        """재발급하면 옛 키는 None, 새 키는 bot_id."""
        old = await stored.generate("bot-001")
        new = await stored.rotate("bot-001")
        assert await stored.validate_key(old) is None
        assert await stored.validate_key(new) == "bot-001"


# ── BotManager 연동 테스트 ──────────────────────────


class _AcceptingStrategy(Strategy):
    """accepts_external_signals=True 전략."""

    meta = StrategyMeta(
        name="accepting",
        version="1.0.0",
        description="accepts signals",
        accepts_external_signals=True,
    )

    async def on_step(self, context: dict) -> list[Signal]:
        return []


class _NormalStrategy(Strategy):
    """accepts_external_signals=False 전략."""

    meta = StrategyMeta(
        name="normal",
        version="1.0.0",
        description="normal strategy",
    )

    async def on_step(self, context: dict) -> list[Signal]:
        return []


class TestBotManagerSignalKey:
    """BotManager 시그널 키 연동."""

    async def test_create_bot_auto_generates_key(self) -> None:
        """accepts_external_signals=True 전략 봇 생성 시 키 자동 발급."""
        from ante.bot.config import BotConfig
        from ante.bot.manager import BotManager

        db = MagicMock()
        db.execute = AsyncMock()
        db.execute_script = AsyncMock()
        db.fetch_one = AsyncMock(return_value=None)
        db.fetch_all = AsyncMock(return_value=[])
        eventbus = MagicMock()
        eventbus.subscribe = MagicMock()

        skm = MagicMock()
        skm.generate = AsyncMock(return_value="sk_auto123")

        manager = BotManager(eventbus=eventbus, db=db, signal_key_manager=skm)

        ctx = MagicMock()
        config = BotConfig(
            bot_id="bot-001", strategy_id="accepting", account_id="acc-test"
        )

        await manager.create_bot(config, _AcceptingStrategy, ctx=ctx)

        skm.generate.assert_called_once_with("bot-001")

    async def test_create_bot_no_key_for_normal(self) -> None:
        """accepts_external_signals=False 전략은 키 미발급."""
        from ante.bot.config import BotConfig
        from ante.bot.manager import BotManager

        db = MagicMock()
        db.execute = AsyncMock()
        db.execute_script = AsyncMock()
        db.fetch_one = AsyncMock(return_value=None)
        db.fetch_all = AsyncMock(return_value=[])
        eventbus = MagicMock()
        eventbus.subscribe = MagicMock()

        skm = MagicMock()
        skm.generate = AsyncMock()

        manager = BotManager(eventbus=eventbus, db=db, signal_key_manager=skm)

        ctx = MagicMock()
        config = BotConfig(
            bot_id="bot-002", strategy_id="normal", account_id="acc-test"
        )

        await manager.create_bot(config, _NormalStrategy, ctx=ctx)

        skm.generate.assert_not_called()

    async def test_remove_bot_revokes_key(self) -> None:
        """봇 삭제 시 시그널 키 폐기."""
        from ante.bot.config import BotConfig
        from ante.bot.manager import BotManager

        db = MagicMock()
        db.execute = AsyncMock()
        db.execute_script = AsyncMock()
        db.fetch_one = AsyncMock(return_value=None)
        db.fetch_all = AsyncMock(return_value=[])
        eventbus = MagicMock()
        eventbus.subscribe = MagicMock()
        eventbus.unsubscribe = MagicMock()
        eventbus.publish = AsyncMock()

        skm = MagicMock()
        skm.generate = AsyncMock(return_value="sk_test")
        skm.revoke = AsyncMock(return_value=True)

        manager = BotManager(eventbus=eventbus, db=db, signal_key_manager=skm)

        ctx = MagicMock()
        config = BotConfig(
            bot_id="bot-003", strategy_id="accepting", account_id="acc-test"
        )
        await manager.create_bot(config, _AcceptingStrategy, ctx=ctx)

        await manager.remove_bot("bot-003")

        skm.revoke.assert_called_once_with("bot-003")

    async def test_rotate_signal_key(self) -> None:
        """시그널 키 재발급."""
        from ante.bot.config import BotConfig
        from ante.bot.manager import BotManager

        db = MagicMock()
        db.execute = AsyncMock()
        db.execute_script = AsyncMock()
        db.fetch_one = AsyncMock(return_value=None)
        db.fetch_all = AsyncMock(return_value=[])
        eventbus = MagicMock()
        eventbus.subscribe = MagicMock()

        skm = MagicMock()
        skm.generate = AsyncMock(return_value="sk_old")
        skm.rotate = AsyncMock(return_value="sk_new123")

        manager = BotManager(eventbus=eventbus, db=db, signal_key_manager=skm)

        ctx = MagicMock()
        config = BotConfig(
            bot_id="bot-004", strategy_id="accepting", account_id="acc-test"
        )
        await manager.create_bot(config, _AcceptingStrategy, ctx=ctx)

        new_key = await manager.rotate_signal_key("bot-004")
        assert new_key == "sk_new123"
        skm.rotate.assert_called_once_with("bot-004")

    async def test_get_signal_key(self) -> None:
        """시그널 키 조회."""
        from ante.bot.config import BotConfig
        from ante.bot.manager import BotManager

        db = MagicMock()
        db.execute = AsyncMock()
        db.execute_script = AsyncMock()
        db.fetch_one = AsyncMock(return_value=None)
        db.fetch_all = AsyncMock(return_value=[])
        eventbus = MagicMock()
        eventbus.subscribe = MagicMock()

        skm = MagicMock()
        skm.generate = AsyncMock(return_value="sk_test")
        skm.get_key = AsyncMock(return_value="sk_test")

        manager = BotManager(eventbus=eventbus, db=db, signal_key_manager=skm)

        ctx = MagicMock()
        config = BotConfig(
            bot_id="bot-005", strategy_id="accepting", account_id="acc-test"
        )
        await manager.create_bot(config, _AcceptingStrategy, ctx=ctx)

        key = await manager.get_signal_key("bot-005")
        assert key == "sk_test"

    @staticmethod
    def _manager_with_stored_key(stored_key: str | None):  # noqa: ANN205
        from ante.bot.manager import BotManager

        db = MagicMock()
        db.execute = AsyncMock()
        db.execute_script = AsyncMock()
        db.fetch_one = AsyncMock(return_value=None)
        db.fetch_all = AsyncMock(return_value=[])
        eventbus = MagicMock()
        eventbus.subscribe = MagicMock()

        skm = MagicMock()
        skm.generate = AsyncMock(return_value="sk_issued")
        skm.get_key = AsyncMock(return_value=stored_key)

        manager = BotManager(eventbus=eventbus, db=db, signal_key_manager=skm)
        return manager, skm

    async def test_get_signal_key_none_after_rebind_to_normal(self) -> None:
        """받는 전략 → 받지 않는 전략으로 바꾸면 저장된 키가 있어도 None (#2931)."""
        from ante.bot.config import BotConfig

        manager, skm = self._manager_with_stored_key("sk_stale")
        config = BotConfig(
            bot_id="bot-006", strategy_id="accepting", account_id="acc-test"
        )
        bot = await manager.create_bot(config, _AcceptingStrategy, ctx=MagicMock())
        bot.rebind_strategy("normal", _NormalStrategy)

        assert await manager.get_signal_key("bot-006") is None
        skm.revoke.assert_not_called()

    async def test_get_signal_key_none_for_normal_with_stored_key(self) -> None:
        """받지 않는 전략의 봇은 DB에 키가 있어도 None (#2931)."""
        from ante.bot.config import BotConfig

        manager, _ = self._manager_with_stored_key("sk_orphan")
        config = BotConfig(
            bot_id="bot-007", strategy_id="normal", account_id="acc-test"
        )
        await manager.create_bot(config, _NormalStrategy, ctx=MagicMock())

        assert await manager.get_signal_key("bot-007") is None

    async def test_get_signal_key_after_rebind_to_accepting(self) -> None:
        """받지 않는 전략 → 받는 전략으로 바꾸면 저장된 키를 돌려준다 (#2931)."""
        from ante.bot.config import BotConfig

        manager, _ = self._manager_with_stored_key("sk_present")
        config = BotConfig(
            bot_id="bot-008", strategy_id="normal", account_id="acc-test"
        )
        bot = await manager.create_bot(config, _NormalStrategy, ctx=MagicMock())
        bot.rebind_strategy("accepting", _AcceptingStrategy)

        assert await manager.get_signal_key("bot-008") == "sk_present"

    async def test_get_signal_key_unknown_bot_raises(self) -> None:
        """등록되지 않은 봇은 rotate와 같이 BotNotFoundError (#2931)."""
        from ante.bot.exceptions import BotNotFoundError

        manager, _ = self._manager_with_stored_key("sk_x")
        with pytest.raises(BotNotFoundError):
            await manager.get_signal_key("bot-missing")

    async def test_validate_signal_key_hit(self) -> None:
        """manager 구성 + key hit → bot_id 반환 (#2334/#2336 게이트①)."""
        from ante.bot.manager import BotManager

        db = MagicMock()
        db.execute = AsyncMock()
        db.execute_script = AsyncMock()
        db.fetch_one = AsyncMock(return_value=None)
        db.fetch_all = AsyncMock(return_value=[])
        eventbus = MagicMock()
        eventbus.subscribe = MagicMock()

        skm = MagicMock()
        skm.validate_key = AsyncMock(return_value="bot-hit")

        manager = BotManager(eventbus=eventbus, db=db, signal_key_manager=skm)

        bot_id = await manager.validate_signal_key("sk_x")
        assert bot_id == "bot-hit"
        skm.validate_key.assert_awaited_once_with("sk_x")

    async def test_validate_signal_key_miss_returns_none(self) -> None:
        """manager 구성 + key miss → None (raise 하지 않음)."""
        from ante.bot.manager import BotManager

        db = MagicMock()
        db.execute = AsyncMock()
        db.execute_script = AsyncMock()
        db.fetch_one = AsyncMock(return_value=None)
        db.fetch_all = AsyncMock(return_value=[])
        eventbus = MagicMock()
        eventbus.subscribe = MagicMock()

        skm = MagicMock()
        skm.validate_key = AsyncMock(return_value=None)

        manager = BotManager(eventbus=eventbus, db=db, signal_key_manager=skm)

        assert await manager.validate_signal_key("sk_bad") is None

    async def test_validate_signal_key_manager_none_raises_typed(self) -> None:
        """signal_key_manager=None → SignalKeyManagerNotConfigured.

        generic BotError(EXECUTION_ERROR fold) 가 아니라 typed exception 으로
        SERVICE_NOT_CONFIGURED 코드를 가진다.
        """
        from ante.bot.exceptions import SignalKeyManagerNotConfigured
        from ante.bot.manager import BotManager

        db = MagicMock()
        db.execute = AsyncMock()
        db.execute_script = AsyncMock()
        db.fetch_one = AsyncMock(return_value=None)
        db.fetch_all = AsyncMock(return_value=[])
        eventbus = MagicMock()
        eventbus.subscribe = MagicMock()

        manager = BotManager(eventbus=eventbus, db=db, signal_key_manager=None)

        with pytest.raises(SignalKeyManagerNotConfigured) as ei:
            await manager.validate_signal_key("sk_x")
        assert ei.value.code == "SERVICE_NOT_CONFIGURED"
