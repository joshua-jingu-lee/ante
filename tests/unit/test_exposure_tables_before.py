"""고치기 전의 표가 온전하고, 따로 적은 고치기 전의 식이 그 표를 낸다 (#3955)."""

from __future__ import annotations

from pathlib import Path

from tests.unit._exposure_rig import (
    BY_ACCOUNT,
    ORDER_CELLS,
    SEQUENCES,
    TIMES,
    judge_before,
    opened,
    sequence_row,
    use_rule,
    written,
)
from tests.unit._exposure_rig import TABLE as EXPOSURE
from tests.unit._snapshot_rig import EARLIER, STATES, outcome, reach, saved_before
from tests.unit._snapshot_rig import TABLE as SNAPSHOTS

STEP = 61
"표본의 간격. 전수는 새 판정과 견주는 테스트가 돈다."


def test_the_tables_are_whole_and_can_show_both_changes() -> None:
    sequences = written(EXPOSURE, "sequences")
    assert len(sequences) == len(SEQUENCES)
    assert {len(cell) for cell in sequences} == {len(TIMES)}
    assert set("".join(sequences)) == set("ox-")
    assert len(written(EXPOSURE, "orders")) == len(ORDER_CELLS)
    verdicts = written(SNAPSHOTS, "verdicts")
    assert len(verdicts) == len(written(SNAPSHOTS, "totals")) == len(STATES)
    assert set(verdicts) == {letter * len(EARLIER) for letter in "ox"}


async def test_the_old_formulas_give_the_tables(tmp_path: Path) -> None:
    async with opened(tmp_path / "ledger.db") as desk:
        use_rule(desk.engine, BY_ACCOUNT)
        rows = [
            (await sequence_row(desk, cell, judge_before)).letters
            for cell in SEQUENCES[::STEP]
        ]
        assert rows == written(EXPOSURE, "sequences")[::STEP]
        for state, letters, total in zip(
            STATES[::STEP],
            written(SNAPSHOTS, "verdicts")[::STEP],
            written(SNAPSHOTS, "totals")[::STEP],
            strict=True,
        ):
            await reach(desk, state)
            seen = await outcome(desk, saved_before)
            assert seen.row is not None
            assert (seen.letters, f"{seen.row['total_asset']:g}") == (letters, total)
