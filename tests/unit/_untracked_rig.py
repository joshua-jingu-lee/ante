"""추적 기록이 없는 예약의 장부들과 ``ante treasury budgets`` 의 출력 (#3945 W5).

고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.
``fixtures/treasury_budgets_before.json`` 을 다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔
``PYTHONPATH`` 로 ``python -m tests.unit._untracked_rig <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from ante.account.service import _CREATE_TABLE_SQL as ACCOUNTS_SCHEMA
from ante.core import clock
from tests.unit._account_day import account, store
from tests.unit._account_day_totals import ante
from tests.unit._budget_overlap_rig import VIRTUAL, Stack
from tests.unit._reservation_table import buy
from tests.unit._stop_limit_rig import Hands
from tests.unit._unanswered_rig import World, world

SECOND, IDLE = "bot-b", "bot-c"
type Texts = dict[str, str]


def _ledger(where: Path) -> Path:
    (where / "db").mkdir(parents=True)
    return where / "db" / "ante.db"


@asynccontextmanager
async def live(where: Path) -> AsyncIterator[World]:
    """실전 계좌의 서버가 도는 중인 설정 디렉터리."""
    manual = Hands(where / "clock").clock
    with clock.use_clock(manual):
        async with world(_ledger(where), manual) as at:
            await at.desk.db.execute_script(ACCOUNTS_SCHEMA)
            await store(at.desk.db, account("kis-domestic"))
            yield at


@asynccontextmanager
async def virtual(where: Path) -> AsyncIterator[Stack]:
    """가상 계좌의 서버가 도는 중인 설정 디렉터리."""
    with clock.use_clock(Hands(where / "clock").clock):
        stack = await Stack(_ledger(where), VIRTUAL).open(fund=True)
        try:
            await stack.db.execute_script(ACCOUNTS_SCHEMA)
            await store(stack.db, account())
            yield stack
        finally:
            await stack.close()


def serving(path: Path) -> Path:
    """그 DB를 여는 설정 디렉터리. 다시 띄운 사본이면 그것을 가리키게 한다."""
    where = path.parent.parent
    if path.name != "ante.db":
        where = where.with_name(f"{where.name}-{path.stem}")
        _ledger(where).symlink_to(path)
    return where


def stopped(where: Path) -> Path:
    """그 자리에서 서버가 죽은 것과 같은 사본의 설정 디렉터리."""
    dead = where.with_name(f"{where.name}-dead")
    (dead / "db").mkdir(parents=True, exist_ok=True)
    source = (where / "db" / "ante.db").resolve()
    for tail in ("", "-wal", "-shm"):
        copy = dead / "db" / f"ante.db{tail}"
        copy.unlink(missing_ok=True)
        if (given := source.with_name(source.name + tail)).exists():
            shutil.copy(given, copy)
    return dead


async def shown(where: Path) -> Texts:
    """명령의 네 출력. 이름은 꼴과 계좌를 골랐는지다."""
    found = {}
    for mode in ("json", "text"):
        for name, more in (("모두", ()), ("한 계좌", ("--account", "acc"))):
            args = ("treasury", "budgets", *more)
            result = await asyncio.to_thread(ante, where, *args, mode=mode)
            assert result.exit_code == 0, result.output
            found[f"{mode} | {name}"] = result.stdout
    return found


async def _tracked(at: World) -> None:
    await at.desk.treasury.allocate(SECOND, 500.25)
    await buy(at, "limit", "성공", "부분 체결")


async def _nothing(at: World) -> None:
    await at.desk.treasury.allocate(IDLE, 200.5)


async def _filled(at: World) -> None:
    await buy(at, "market", "성공", "전량 체결")
    await at.poll()


NONE: dict[str, Callable[[World], Awaitable[None]]] = {
    "추적된 주문의 예약": _tracked,
    "예약이 없음": _nothing,
    "체결된 뒤": _filled,
}
"추적 기록이 없는 예약이 없는 실전의 장부."


async def none(folder: Path) -> dict[str, list[Texts]]:
    """그런 예약이 없는 장부마다 도는 중과 멈춤의 출력."""
    found = {}
    for i, (name, fill) in enumerate(NONE.items()):
        async with live(folder / f"{i}") as at:
            await fill(at)
            where = folder / f"{i}"
            found[name] = [await shown(where), await shown(stopped(where))]
    async with virtual(folder / "virtual") as stack:
        await stack.treasury.allocate(SECOND, 500.25)
        where = folder / "virtual"
        found["가상 계좌"] = [await shown(where), await shown(stopped(where))]
    return found


def _main(path: Path) -> None:
    made: Any
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as folder:
        made = asyncio.run(none(Path(folder)))
    text = json.dumps(made, ensure_ascii=False, indent=1)
    path.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
