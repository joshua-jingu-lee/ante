"""e2e의 데몬이 정한 자리에서 자기를 강제로 끝내게 한다 (#3792).

``sitecustomize``가 하네스의 환경 변수를 볼 때만 이 모듈을 데몬에 싣는다. 가상 체결의
입구(``HOLD``)에서 이벤트 루프를 막지 않고 붙들고, 하네스가 놓으면(``release``) 그 뒤에
처음 오는 ``SITES``의 자리에서 그 호출을 하기 바로 앞에 죽는다. 놓기 전에 자체의
기한이 지나면 ``expired``를 남기고 끝까지 죽지 않는다.

신호를 보내는 함수는 기본값 없는 인자로만 받는다. ``os.kill``을 넘기는 곳은 모듈 끝의
설치 하나뿐이다.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import os
import signal
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

GATE_ENV = "ANTE_E2E_KILL_GATE_DIR"
SITE_ENV = "ANTE_E2E_KILL_AT"
PIDS = "pids"
HELD = "held"
RELEASE = "release"
EXPIRED = "expired"
KILLED = "killed"
HOLD_SECONDS = 60.0
POLL_SECONDS = 0.05

Method = Callable[..., Awaitable[Any]]
Kill = Callable[[int, int], None]
Target = tuple[type, str]

HOLD = ("ante.trade.fill_applier", "FillApplier", "apply_direct_fill")
SITES = {
    "record": ("ante.trade.fill_outbox", "FillOutbox", "enqueue"),
    "deliver": ("ante.trade.fill_applier", "FillApplier", "publish_direct"),
    "mark": ("ante.trade.fill_outbox", "FillOutbox", "mark_key_published"),
}


class KillGateError(RuntimeError):
    """감쌀 메서드가 클래스에 없거나 코루틴 함수가 아닐 때."""


def _append(path: Path, line: str) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def resolve(spec: tuple[str, str, str]) -> Target:
    """표의 한 줄(모듈, 클래스, 메서드)을 실제 클래스와 메서드의 이름으로 푼다."""
    module, cls, method = spec
    return getattr(importlib.import_module(module), cls), method


def _original(target: Target) -> Method:
    cls, name = target
    method = cls.__dict__.get(name)
    if method is None or not inspect.iscoroutinefunction(method):
        raise KillGateError(f"{cls.__name__}.{name}을 감쌀 수 없다")
    return method


def _wrap_hold(original: Method, gate_dir: Path, hold_seconds: float) -> Method:
    async def held(self: Any, *args: Any, **kwargs: Any) -> Any:
        _append(gate_dir / HELD, str(os.getpid()))
        deadline = time.monotonic() + hold_seconds
        while not (gate_dir / RELEASE).exists():
            if time.monotonic() >= deadline:
                _append(gate_dir / EXPIRED, str(os.getpid()))
                break
            await asyncio.sleep(POLL_SECONDS)
        return await original(self, *args, **kwargs)

    held.__wrapped__ = original  # type: ignore[attr-defined]
    return held


def _wrap_site(original: Method, site: str, gate_dir: Path, kill: Kill) -> Method:
    async def killed(self: Any, *args: Any, **kwargs: Any) -> Any:
        released = (gate_dir / RELEASE).exists()
        if released and not (gate_dir / EXPIRED).exists():
            _append(gate_dir / KILLED, f"{os.getpid()} {site}")
            kill(os.getpid(), signal.SIGKILL)
        return await original(self, *args, **kwargs)

    killed.__wrapped__ = original  # type: ignore[attr-defined]
    return killed


def install(
    site: str,
    gate_dir: Path,
    *,
    kill: Kill,
    hold: Target,
    target: Target,
    hold_seconds: float = HOLD_SECONDS,
) -> None:
    """붙드는 곳과 죽는 자리를 감싼다. 둘을 모두 마친 뒤에만 ``pids``에 pid를 남긴다."""
    held = _wrap_hold(_original(hold), gate_dir, hold_seconds)
    killed = _wrap_site(_original(target), site, gate_dir, kill)
    setattr(*hold, held)
    setattr(*target, killed)
    _append(gate_dir / PIDS, str(os.getpid()))


if os.environ.get(GATE_ENV):
    _site = os.environ[SITE_ENV]
    _variant = os.environ.get("ANTE_E2E_VARIANT")
    if _variant == "misnamed-site":
        SITES = {k: (m, c, f"{n}_gone") for k, (m, c, n) in SITES.items()}
    install(
        _site,
        Path(os.environ[GATE_ENV]),
        kill=(lambda pid, signum: None) if _variant == "no-signal" else os.kill,
        hold=resolve(HOLD),
        target=resolve(SITES[_site]),
    )
