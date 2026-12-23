"""커밋이 끝난 뒤 시작한 읽기가 그 커밋을 보는지의 상태 기반 속성 테스트 (#3764).

실제 SQLite 파일 위의 ``Database`` 하나에 쓰기, 읽기, 끝나지 않은 읽기, 그 끝냄, 취소된
읽기, 실패한 읽기를 임의의 차례로 건다. 읽기마다 마지막으로 커밋한 값과 같은지 본다.
실패한 읽기의 예외는 끝까지 쥔다.

두 읽기 도우미 가운데 하나만 고치기 전의 꼴로 바꾼 대조에서는 반례가 나온다
(``test_control_an_old_read_helper_has_a_counterexample``).
"""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import tempfile
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import pytest
from hypothesis import Phase, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    precondition,
    rule,
    run_state_machine_as_test,
)

from ante.core import Database
from tests.unit.test_database_read_freshness import (
    HOWS,
    LIMIT,
    LONG,
    WAIT,
    Held,
    Mark,
    cancelled,
    use_old_reads,
    value,
    write,
)

STEPS = 25
"예 하나의 걸음의 상한. 예마다 DB를 연다."
EXAMPLES = 100
MAX_HELD = 4
STALE = "낡은 읽기"

hows = st.sampled_from(HOWS)


class ReadFreshnessMachine(RuleBasedStateMachine):
    """마지막 커밋의 값을 모델로 두고 읽기마다 견준다."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp = Path(tempfile.mkdtemp(prefix="ante-prop-reads-"))
        self._runner = asyncio.Runner()
        self.db = Database(str(self._tmp / "reads.db"))
        self.committed = 0
        self.held: list[tuple[Held, asyncio.Task[Any]]] = []
        self.kept: list[BaseException] = []
        self._run(self._open())

    def _run[T](self, coro: Coroutine[Any, Any, T]) -> T:
        return self._runner.run(asyncio.wait_for(coro, LIMIT))

    async def _open(self) -> None:
        await self.db.connect()
        try:
            await self.db.execute_script(
                "CREATE TABLE t(v INTEGER); INSERT INTO t VALUES (0);"
                "CREATE TABLE bad(x TEXT);"
                "INSERT INTO bad VALUES (CAST(x'ff' AS TEXT)), ('ok');"
            )
            self.mark = await Mark.on(self.db)
        except BaseException:
            await self.db.close()
            raise

    async def _close(self) -> None:
        try:
            for held, _ in self.held:
                held.go.set()
            tasks = [task for _, task in self.held]
            await asyncio.wait_for(asyncio.gather(*tasks), WAIT)
        finally:
            await asyncio.wait_for(self.db.close(), WAIT)

    def teardown(self) -> None:
        try:
            self._run(self._close())
        finally:
            self._runner.close()
            shutil.rmtree(self._tmp, ignore_errors=True)

    @rule()
    def write(self) -> None:
        self._run(write(self.db, self.committed + 1))
        self.committed += 1

    @rule(how=hows)
    def read(self, how: str) -> None:
        seen = self._run(value(self.db, how))
        assert seen == self.committed, f"{STALE}: {seen}, 커밋 {self.committed}"

    @precondition(lambda self: len(self.held) < MAX_HELD)
    @rule(how=hows, answers=st.integers(1, 3))
    def hold(self, how: str, answers: int) -> None:
        async def start() -> None:
            held = Held(getattr(self.db, how)(LONG), answers)
            self.held.append((held, asyncio.create_task(held.run())))
            await asyncio.wait_for(held.at.wait(), WAIT)

        self._run(start())

    @precondition(lambda self: self.held)
    @rule(data=st.data())
    def release(self, data: st.DataObject) -> None:
        held, task = self.held.pop(data.draw(st.integers(0, len(self.held) - 1)))

        async def finish() -> None:
            held.go.set()
            await asyncio.wait_for(task, WAIT)

        self._run(finish())

    @rule(how=hows)
    def cancel(self, how: str) -> None:
        self._run(cancelled(self.db, how, self.mark))

    @rule(how=hows)
    def fail(self, how: str) -> None:
        with pytest.raises(sqlite3.OperationalError) as caught:
            self._run(getattr(self.db, how)("SELECT x FROM bad ORDER BY rowid"))
        self.kept.append(caught.value)


TestReadFreshness = ReadFreshnessMachine.TestCase
TestReadFreshness.settings = settings(max_examples=EXAMPLES, stateful_step_count=STEPS)


@pytest.mark.parametrize("how", HOWS)
def test_control_an_old_read_helper_has_a_counterexample(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    use_old_reads(monkeypatch, how)
    with pytest.raises(AssertionError, match=STALE):
        run_state_machine_as_test(
            ReadFreshnessMachine,
            settings=settings(
                max_examples=EXAMPLES,
                stateful_step_count=STEPS,
                phases=[Phase.generate],
                report_multiple_bugs=False,
            ),
        )
