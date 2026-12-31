"""e2e 하위 프로세스에서 취소와 주문의 제출과 정산의 발행을 파일의 신호로 붙든다.

``sitecustomize``가 하네스의 환경 변수를 볼 때만 이 모듈을 import한다. 끼움(``GATES``)
마다 환경 변수와 붙듦의 디렉터리와 표지가 따로이고, 켠 것만 감싼다. 취소와 제출은 mock
브로커의 메서드 하나, 정산은 체결 이벤트를 발행하는 메서드 둘(퍼블리셔와 가상 체결의 첫
발행)이다. 들어온 호출마다 디렉터리의 ``entered``에 한 줄(pid와 받은 인자)을
쓰고, 같은 디렉터리에 ``release`` 파일이 생기거나 자체의 기한이 지날 때까지 이벤트
루프를 막지 않고 기다린 뒤 원래의 함수를 부른다. 한 번 풀리면 그 뒤의 호출은 곧바로
지난다. 표지 파일에 pid를 남기는 일은 그 끼움의 대상을 모두 감싼 뒤의 마지막 일이다 —
함수의 이름이 바뀌어 하나라도 감싸지 못하면 표지가 남지 않고, 기동이 「끼움이 데몬에
실리지 않았다」로 실패한다.

제출의 답을 잃는 끼움(``lose``)은 붙들지 않는다. 원래의 제출을 끝까지 부른 뒤,
``release``가 없으면 답 대신 접수 여부를 알 수 없다는 증권사의 오류를 올린다.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import os
import time
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

GATE_ENV = "ANTE_E2E_CANCEL_GATE_DIR"
MARKER_ENV = "ANTE_E2E_CANCEL_GATE_MARKER"
ENTERED = "entered"
RELEASE = "release"
TARGET = "cancel_order"
ORDER_GATE_ENV = "ANTE_E2E_ORDER_GATE_DIR"
ORDER_MARKER_ENV = "ANTE_E2E_ORDER_GATE_MARKER"
ORDER_TARGET = "place_order"
SETTLE_GATE_ENV = "ANTE_E2E_SETTLE_GATE_DIR"
SETTLE_MARKER_ENV = "ANTE_E2E_SETTLE_GATE_MARKER"
LOSE_ENV = "ANTE_E2E_LOSE_ANSWER_DIR"
LOSE_MARKER_ENV = "ANTE_E2E_LOSE_ANSWER_MARKER"
LOST = "e2e가 버린 답"
_BROKER = ("ante.broker.mock", "MockBrokerAdapter")
GATES = (
    (GATE_ENV, MARKER_ENV, ((*_BROKER, TARGET),)),
    (ORDER_GATE_ENV, ORDER_MARKER_ENV, ((*_BROKER, ORDER_TARGET),)),
    (
        SETTLE_GATE_ENV,
        SETTLE_MARKER_ENV,
        (
            ("ante.trade.fill_outbox", "FillOutboxPublisher", "_publish_row"),
            ("ante.trade.fill_applier", "FillApplier", "publish_direct"),
        ),
    ),
)
"끼움마다의 (디렉터리의 환경 변수, 표지의 환경 변수, 감쌀 (모듈, 클래스, 메서드))."
HOLD_SECONDS = 60.0
POLL_SECONDS = 0.05

Call = Callable[..., Awaitable[Any]]


class CancelGateError(RuntimeError):
    """감쌀 함수가 클래스에 없을 때."""


def _append(path: Path, line: str) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def wrap(
    original: Call, gate_dir: Path, *, hold_seconds: float, target: str = TARGET
) -> Call:
    """들어온 호출을 적고, 풀리거나 ``hold_seconds``가 지나면 ``original``을 부른다."""

    async def held(self: Any, *args: Any, **kwargs: Any) -> Any:
        words = [os.getpid(), *args, *kwargs.values()]
        _append(gate_dir / ENTERED, " ".join(str(word) for word in words))
        deadline = time.monotonic() + hold_seconds
        while not (gate_dir / RELEASE).exists() and time.monotonic() < deadline:
            await asyncio.sleep(POLL_SECONDS)
        return await original(self, *args, **kwargs)

    held.__wrapped__ = original  # type: ignore[attr-defined]
    held.__name__ = target
    return held


def lose(original: Call, gate_dir: Path) -> Call:
    """접수한 뒤 ``release``가 생기기까지 그 답을 버리고, 버릴 때마다 한 줄을 적는다."""
    from ante.broker.exceptions import ORDER_OUTCOME_UNKNOWN, APIError

    async def lost(self: Any, *args: Any, **kwargs: Any) -> Any:
        answer = await original(self, *args, **kwargs)
        if (gate_dir / RELEASE).exists():
            return answer
        _append(gate_dir / ENTERED, f"{os.getpid()} {answer}")
        raise APIError(LOST, error_code=ORDER_OUTCOME_UNKNOWN)

    lost.__wrapped__ = original  # type: ignore[attr-defined]
    lost.__name__ = ORDER_TARGET
    return lost


def install_loss(cls: type, gate_dir: Path, marker_path: str | None) -> None:
    """``cls`` 의 제출이 답을 잃게 한다. 감싼 뒤에만 표지에 pid를 남긴다."""
    original = cls.__dict__.get(ORDER_TARGET)
    if original is None or not inspect.iscoroutinefunction(original):
        raise CancelGateError(f"{cls.__name__}.{ORDER_TARGET}을 감쌀 수 없다")
    setattr(cls, ORDER_TARGET, lose(original, gate_dir))
    if marker_path:
        _append(Path(marker_path), str(os.getpid()))


def install(
    cls: type,
    gate_dir: Path,
    marker_path: str | None,
    *,
    hold_seconds: float = HOLD_SECONDS,
    target: str = TARGET,
) -> None:
    """``cls``가 직접 정의한 ``target``을 감싼다. 그 뒤에만 표지에 pid를 남긴다."""
    original = cls.__dict__.get(target)
    if original is None or not inspect.iscoroutinefunction(original):
        raise CancelGateError(f"{cls.__name__}.{target}을 감쌀 수 없다")
    held = wrap(original, gate_dir, hold_seconds=hold_seconds, target=target)
    setattr(cls, target, held)
    if marker_path:
        _append(Path(marker_path), str(os.getpid()))


def install_all(
    targets: Iterable[tuple[str, str, str]], gate_dir: Path, marker_path: str | None
) -> None:
    """끼움 하나의 대상을 모두 감싼다. 표지는 마지막 대상을 감싼 뒤에 한 번 남긴다."""
    *others, last = [
        (getattr(importlib.import_module(module), cls), name)
        for module, cls, name in targets
    ]
    for owner, name in others:
        install(owner, gate_dir, None, target=name)
    install(last[0], gate_dir, marker_path, target=last[1])


for _gate_env, _marker_env, _targets in GATES:
    _gate_dir = os.environ.get(_gate_env)
    if _gate_dir:
        install_all(_targets, Path(_gate_dir), os.environ.get(_marker_env))

if os.environ.get(LOSE_ENV):
    install_loss(
        getattr(importlib.import_module(_BROKER[0]), _BROKER[1]),
        Path(os.environ[LOSE_ENV]),
        os.environ.get(LOSE_MARKER_ENV),
    )
