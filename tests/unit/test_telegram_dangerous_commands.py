"""위험 명령(전체 정지, 정지 해제, 봇 정지)의 확인 절차의 동작 테스트 (#3624).

업데이트를 ``_handle_update`` 로 넣고, 가짜 서비스의 호출 기록으로 실행
여부를 본다. 봇 정지는 작업자의 줄을 비운 뒤에 본다.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.account.models import AccountStatus
from ante.bot.config import BotStatus
from ante.notification.telegram_receiver import TelegramCommandReceiver

_ALLOWED = 12345
_STRANGER = 99999
_CHAT = 100
_TIMEOUT = 30.0

_CASES = {
    "halt": ("/halt 점검", AccountStatus.ACTIVE),
    "clear_halt": ("/clear_halt", AccountStatus.SUSPENDED),
    "stop": ("/stop bot-1", AccountStatus.ACTIVE),
}


def _service_call(command: str, account_service, bot_manager) -> AsyncMock:
    if command == "halt":
        return account_service.suspend_all
    if command == "clear_halt":
        return account_service.activate_all
    return bot_manager.stop_bot


def _update(text: str, user_id: int) -> dict:
    return {"message": {"text": text, "from": {"id": user_id}, "chat": {"id": _CHAT}}}


@pytest.fixture
def account_service():
    mock = AsyncMock()
    mock.list.return_value = [
        SimpleNamespace(account_id="test", status=AccountStatus.ACTIVE)
    ]
    mock.has_unpersisted_suspensions = MagicMock(return_value=False)
    mock.suspend_all = AsyncMock(return_value=[])
    mock.activate_all = AsyncMock(return_value=[])
    mock.get = AsyncMock(return_value=SimpleNamespace(exchange="KRX"))
    return mock


@pytest.fixture
def bot_manager():
    bot = MagicMock()
    bot.bot_id = "bot-1"
    bot.status = BotStatus.RUNNING
    bot.config.name = "테스트봇"
    bot.config.account_id = "test"
    bot._ctx.get_positions.return_value = {}
    mock = MagicMock()
    mock.get_bot.return_value = bot
    mock.stop_bot = AsyncMock(return_value=None)
    return mock


@pytest.fixture
async def receiver(account_service, bot_manager, manual_clock):
    adapter = MagicMock()
    adapter._api_base = "http://127.0.0.1:9/botTEST"
    r = TelegramCommandReceiver(
        adapter=adapter,
        allowed_user_ids=[_ALLOWED],
        confirm_timeout=_TIMEOUT,
        bot_manager=bot_manager,
        account_service=account_service,
    )
    r._reply = AsyncMock()
    yield r
    await r.stop()


async def _send(receiver, text: str, user_id: int = _ALLOWED) -> None:
    await receiver._handle_update(_update(text, user_id))
    await receiver._jobs.join()


def _prepare(command: str, account_service) -> str:
    text, status = _CASES[command]
    account_service.list.return_value = [
        SimpleNamespace(account_id="test", status=status)
    ]
    return text


@pytest.mark.parametrize("command", list(_CASES))
async def test_not_executed_without_confirm(
    receiver, account_service, bot_manager, command
):
    await _send(receiver, _prepare(command, account_service))

    _service_call(command, account_service, bot_manager).assert_not_called()
    assert "/confirm" in receiver._reply.call_args.args[1]


@pytest.mark.parametrize("command", list(_CASES))
async def test_executed_once_after_confirm(
    receiver, account_service, bot_manager, command
):
    await _send(receiver, _prepare(command, account_service))
    await _send(receiver, "/confirm")
    await _send(receiver, "/confirm")

    _service_call(command, account_service, bot_manager).assert_awaited_once()


@pytest.mark.parametrize("command", list(_CASES))
async def test_not_executed_after_confirm_timeout(
    receiver, account_service, bot_manager, manual_clock, command
):
    await _send(receiver, _prepare(command, account_service))
    manual_clock.advance(_TIMEOUT + 1)
    await _send(receiver, "/confirm")

    _service_call(command, account_service, bot_manager).assert_not_called()
    receiver._reply.assert_called_with(_CHAT, "확인 시간이 초과되었습니다.")


@pytest.mark.parametrize("command", list(_CASES))
async def test_not_executed_for_unauthorized_user(
    receiver, account_service, bot_manager, command
):
    await _send(receiver, _prepare(command, account_service), _STRANGER)
    await _send(receiver, "/confirm", _STRANGER)

    _service_call(command, account_service, bot_manager).assert_not_called()
    receiver._reply.assert_not_called()
    assert receiver._pending_confirm == {}


@pytest.mark.parametrize("command", list(_CASES))
async def test_unauthorized_confirm_does_not_run_allowed_request(
    receiver, account_service, bot_manager, command
):
    await _send(receiver, _prepare(command, account_service))
    await _send(receiver, "/confirm", _STRANGER)

    _service_call(command, account_service, bot_manager).assert_not_called()
    assert _ALLOWED in receiver._pending_confirm
