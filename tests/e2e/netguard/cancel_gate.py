"""e2e 하위 프로세스에서 mock 브로커의 취소와 주문의 제출을 파일의 신호로 붙든다.

``sitecustomize``가 하네스의 환경 변수를 볼 때만 이 모듈을 import한다. 대상
(``cancel_order``, ``place_order``)마다 환경 변수와 붙듦의 디렉터리와 표지가 따로이고,
켠 것만 감싼다. 들어온 호출마다 디렉터리의 ``entered``에 한 줄(pid와 받은 인자)을
쓰고, 같은 디렉터리에 ``release`` 파일이 생기거나 자체의 기한이 지날 때까지 이벤트
루프를 막지 않고 기다린 뒤 원래의 함수를 부른다. 한 번 풀리면 그 뒤의 호출은 곧바로
지난다. 표지 파일에 pid를 남기는 일은 감싸기를 마친 뒤의 마지막 일이다 — 함수의 이름이
바뀌어 감싸지 못하면 표지가 남지 않고, 기동이 「끼움이 데몬에 실리지 않았다」로
실패한다.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import time
from collections.abc import Awaitable, Callable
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


for _gate_env, _marker_env, _target in (
    (GATE_ENV, MARKER_ENV, TARGET),
    (ORDER_GATE_ENV, ORDER_MARKER_ENV, ORDER_TARGET),
):
    _gate_dir = os.environ.get(_gate_env)
    if _gate_dir:
        from ante.broker.mock import MockBrokerAdapter

        install(
            MockBrokerAdapter,
            Path(_gate_dir),
            os.environ.get(_marker_env),
            target=_target,
        )
