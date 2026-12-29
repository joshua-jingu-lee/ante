"""판정과 보정의 쓰기의 사이에 보류가 걸려도 같은 체결을 두 번 세지 않는다 (#3958)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from ante.broker.exceptions import IncompleteListError
from ante.eventbus.events import PositionMismatchEvent, ReconcileEvent
from tests.unit._correction_gap_table import CELLS, line
from tests.unit._held_reconcile_table import FILLED, OUTSIDE, Kept
from tests.unit._received_rows_table import HELD, WHOLE, bench
from tests.unit._stop_limit_rig import SYMBOL, Hands, hands
from tests.unit._unfinished_rig import ACCOUNT, NO_KEYS
from tests.unit.correction_gap_before import ASKED_ONCE, MAIN, NOT_HELD, Rows

__all__ = ["hands"]


def _read(rows: Rows) -> list[tuple[str, Kept]]:
    """얼린 표의 칸과 그 보유의 꼴."""
    return [
        (
            cell[4],
            Kept(
                HELD + (FILLED if cell[1] == "buy" else -FILLED) + outside,
                *map(float, text.split(":")),
            ),
        )
        for cell, texts in rows.items()
        for outside, text in zip(OUTSIDE, texts.split(), strict=True)
    ]


def _count(found: list[tuple[str, Kept]]) -> list[tuple[int, int]]:
    """온전한 보유와 끊긴 보유에서 두 번 센 칸과 장부가 0으로 남은 칸."""
    return [
        (
            sum(k.twice for s, k in found if s == shape),
            sum(k.stuck for s, k in found if s == shape),
        )
        for shape in (WHOLE, NO_KEYS)
    ]


async def test_a_hold_between_the_question_and_the_write_is_seen(
    tmp_path: Path,
) -> None:
    """216칸: 불일치의 이벤트와 알림의 발송과 보정의 장부의 읽기의 사이."""
    for rows in (NOT_HELD, MAIN, ASKED_ONCE):
        assert list(rows) == CELLS
    assert _count(_read(NOT_HELD)) == [(0, 0), (0, 0)]
    assert _count(_read(MAIN)) == [(72, 18), (0, 0)]
    assert _count(_read(ASKED_ONCE)) == [(42, 9), (42, 9)]
    found = [(cell[4], kept) for cell in CELLS for kept in await line(tmp_path, cell)]
    assert _count(found) == [(0, 0), (0, 0)]
    assert all(kept.last == kept.actual for _, kept in found)


@pytest.mark.parametrize("shape", [WHOLE, NO_KEYS])
async def test_a_nameless_fill_between_is_seen_and_the_correction_is_not_told(
    hands: Hands, caplog: pytest.LogCaptureFixture, shape: str
) -> None:
    """알린 뒤에 안 까닭이면 고치지 않고, 고쳤다는 이벤트 없이 로그를 남긴다."""
    ready = await bench(hands)
    ready.exchange.positions = {SYMBOL: 7.0}
    error = IncompleteListError("fake", query="q", received=[])
    error.nameless = frozenset({SYMBOL})

    async def heard(event: PositionMismatchEvent) -> None:
        ready.desk.tracker.list_cut(ACCOUNT, error)

    ready.desk.bus.subscribe(PositionMismatchEvent, heard)
    with caplog.at_level(logging.WARNING, "ante.trade.reconciler"):
        told = await ready.reconcile(shape)
    assert (await ready.book())[0] == HELD
    assert not [e for e in told if isinstance(e, ReconcileEvent)]
    assert "보정하지 않음" in caplog.records[-1].getMessage()
