"""「명령은 성공이라 답하지만 먹지 않는다」를 만드는 변형 (#3800 — 버리는 브랜치).

``sitecustomize``가 환경 변수를 볼 때만 싣는다. 고른 메서드를 저장하지 않고 성공의
답만 주는 것으로 바꾸고, 바꾼 뒤에만 표지에 PID를 남긴다. 하네스는 데몬의 PID가 표지에
없으면 멈춘다(``sitecustomize``의 예외는 인터프리터가 삼키고 계속 가기 때문이다).
"""

from __future__ import annotations

import importlib
import inspect
import os
from collections.abc import Awaitable, Callable
from typing import Any

FAULT_ENV = "ANTE_E2E_OPERATOR_FAULT"
MARKER_ENV = "ANTE_E2E_OPERATOR_FAULT_MARKER"


class FaultError(RuntimeError):
    """바꿀 메서드가 클래스에 없거나 코루틴 함수가 아닐 때."""


async def _suspend(self: Any, member_id: str, suspended_by: str = "") -> Any:
    member = await self.get(member_id)
    member.status = "suspended"
    return member


async def _revoke(self: Any, member_id: str, revoked_by: str = "") -> Any:
    member = await self.get(member_id)
    member.status = "revoked"
    return member


async def _update_scopes(
    self: Any, member_id: str, scopes: list[str], updated_by: str = ""
) -> Any:
    member = await self.get(member_id)
    member.scopes = scopes
    return member


async def _rotate_token(self: Any, member: Any, rotated_by: str = "") -> Any:
    token, _, _ = self.create_token(member.type)
    return member, token


Fault = tuple[str, str, str, Callable[..., Awaitable[Any]]]
FAULTS: dict[str, Fault] = {
    "suspend": ("ante.member.service", "MemberService", "suspend", _suspend),
    "revoke": ("ante.member.service", "MemberService", "revoke", _revoke),
    "rotate": (
        "ante.member.token_manager",
        "TokenManager",
        "rotate_token",
        _rotate_token,
    ),
    "scopes": (
        "ante.member.service",
        "MemberService",
        "update_scopes",
        _update_scopes,
    ),
}


def install(name: str) -> None:
    module, cls_name, method, replacement = FAULTS[name]
    cls = getattr(importlib.import_module(module), cls_name)
    original = cls.__dict__.get(method)
    if original is None or not inspect.iscoroutinefunction(original):
        raise FaultError(f"{cls_name}.{method}을 바꿀 수 없다")
    wanted = list(inspect.signature(original).parameters)
    if list(inspect.signature(replacement).parameters) != wanted:
        raise FaultError(f"{cls_name}.{method}의 인자가 달라졌다: {wanted}")
    setattr(cls, method, replacement)


if os.environ.get(FAULT_ENV):
    install(os.environ[FAULT_ENV])
    with open(os.environ[MARKER_ENV], "a", encoding="utf-8") as _fh:
        _fh.write(f"{os.getpid()}\n")
