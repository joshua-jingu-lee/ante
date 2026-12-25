"""「명령은 성공이라 답하지만 먹지 않는다」를 만드는 변형 (#3800 — 버리는 브랜치).

``sitecustomize``가 환경 변수를 볼 때만 싣는다. 고른 메서드를 감싸고, 감싼 뒤에만 표지에
PID를 남긴다. 하네스는 데몬의 PID가 표지에 없으면 멈춘다(``sitecustomize``의 예외는
인터프리터가 삼키고 계속 가기 때문이다).
"""

from __future__ import annotations

import importlib
import inspect
import os
from collections.abc import Awaitable, Callable
from typing import Any

FAULT_ENV = "ANTE_E2E_OPERATOR_FAULT"
MARKER_ENV = "ANTE_E2E_OPERATOR_FAULT_MARKER"

Method = Callable[..., Awaitable[Any]]


class FaultError(RuntimeError):
    """바꿀 메서드가 클래스에 없거나 코루틴 함수가 아니거나 인자가 다를 때."""


def _suspend_nothing(original: Method) -> Method:
    async def suspend(
        self: Any, account_id: str, reason: str, suspended_by: str
    ) -> None:
        return None

    return suspend


def _drop_suspended_event(original: Method) -> Method:
    from ante.eventbus.events import AccountSuspendedEvent

    async def publish(self: Any, event: Any) -> None:
        if not isinstance(event, AccountSuspendedEvent):
            await original(self, event)

    return publish


def _suspend_in_memory_only(original: Method) -> Method:
    async def suspend(
        self: Any, account_id: str, reason: str, suspended_by: str
    ) -> None:
        await original(self, account_id, reason, suspended_by)
        await self._db.execute(
            "UPDATE accounts SET status = 'active' WHERE account_id = ?", (account_id,)
        )

    return suspend


def _deallocate_nothing(original: Method) -> Method:
    async def deallocate(self: Any, bot_id: str, amount: float) -> None:
        return None

    return deallocate


def _deallocate_and_lose(original: Method) -> Method:
    async def deallocate(self: Any, bot_id: str, amount: float) -> None:
        await original(self, bot_id, amount)
        self._unallocated -= amount

    return deallocate


ACCOUNT = ("ante.account.service", "AccountService", "suspend")
TREASURY = ("ante.treasury.treasury", "Treasury", "deallocate")
EVENTBUS = ("ante.eventbus.bus", "EventBus", "publish")
Fault = tuple[tuple[str, str, str], Callable[[Method], Method]]
FAULTS: dict[str, Fault] = {
    "suspend-noop": (ACCOUNT, _suspend_nothing),
    "suspend-no-event": (EVENTBUS, _drop_suspended_event),
    "suspend-not-saved": (ACCOUNT, _suspend_in_memory_only),
    "deallocate-noop": (TREASURY, _deallocate_nothing),
    "deallocate-lost": (TREASURY, _deallocate_and_lose),
}


def install(name: str) -> None:
    (module, cls_name, method), wrap = FAULTS[name]
    cls = getattr(importlib.import_module(module), cls_name)
    original = cls.__dict__.get(method)
    if original is None or not inspect.iscoroutinefunction(original):
        raise FaultError(f"{cls_name}.{method}을 바꿀 수 없다")
    replacement = wrap(original)
    wanted = list(inspect.signature(original).parameters)
    if list(inspect.signature(replacement).parameters) != wanted:
        raise FaultError(f"{cls_name}.{method}의 인자가 달라졌다: {wanted}")
    setattr(cls, method, replacement)


if os.environ.get(FAULT_ENV):
    install(os.environ[FAULT_ENV])
    with open(os.environ[MARKER_ENV], "a", encoding="utf-8") as _fh:
        _fh.write(f"{os.getpid()}\n")
