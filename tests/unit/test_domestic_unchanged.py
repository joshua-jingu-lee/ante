"""국내의 계좌의 판정과 거래와 하루가 고치기 전과 글자까지 같다 (#3953).

``fixtures/domestic_unchanged_table.json`` 은 고치기 전의 소스가 낸 글이다.
거래 시간의 밖의 매도의 알림의 줄은 뒤에 더했다(#3904).

- ``flow``: 계좌마다 이벤트, 룰의 문맥, 거래와 추적과 보유의 행, 예산.
- ``settle``: 실전 계좌의 폴, 체결의 반영, 취소, 정지, 대사, 만료.
- ``broken``: 한국의 시간대의 파일이 깨진 꼴마다 고치기 전의 ``settle`` 이 온전할
  때와 같았으면 ``same``, 아니면 그 예외의 이름.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ante.core import clock
from tests.conftest import ManualClock
from tests.unit._account_day import SEOUL
from tests.unit._account_day_orders import daemon
from tests.unit._domestic_flow import (
    BROKEN_FORMS,
    DOMESTIC,
    OPENING,
    domestic,
    flow,
    settle_flow,
    zone_files,
)

TABLE = Path(__file__).resolve().parents[1] / "fixtures/domestic_unchanged_table.json"


def before() -> dict[str, Any]:
    return json.loads(TABLE.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


async def told(
    path: Path, monkeypatch: pytest.MonkeyPatch, name: str, run: Callable[..., Any]
) -> list[str]:
    manual = ManualClock(OPENING)
    with clock.use_clock(manual):
        async with daemon(path / "a.db", monkeypatch, domestic(name)) as made:
            return await run(made, manual)  # type: ignore[no-any-return]


async def broken_settle(
    path: Path, monkeypatch: pytest.MonkeyPatch, form: str, whole: list[str]
) -> str:
    """깨진 자료 위의 ``settle`` 이 온전할 때와 같은지, 아니면 그 예외."""
    with zone_files(path / "zones", {SEOUL: BROKEN_FORMS[form]}):
        try:
            found = await told(path, monkeypatch, "kis-live", settle_flow)
        except Exception as exc:
            return type(exc).__name__
    return "same" if found == whole else "different"


@pytest.mark.parametrize("name", DOMESTIC)
async def test_every_line_of_a_domestic_account_is_the_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    assert await told(tmp_path, monkeypatch, name, flow) == before()["flow"][name]


async def test_the_settlement_of_a_live_account_is_the_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = await told(tmp_path, monkeypatch, "kis-live", settle_flow)
    assert whole == before()["settle"]


@pytest.mark.parametrize("form", list(BROKEN_FORMS))
async def test_a_broken_seoul_is_never_worse_than_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """고치기 전에 돌던 꼴은 그대로 돈다. 고친 뒤에는 모든 꼴이 돈다."""
    table = before()
    now = await broken_settle(tmp_path, monkeypatch, form, table["settle"])
    assert now in ("same", table["broken"][form])
    if table["broken"][form] == "same":
        assert now == "same"
