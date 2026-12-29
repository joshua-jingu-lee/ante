"""번호를 모르는 주문이 섞여도 아는 주문의 취소가 늦지 않는다 (#3946, 스펙 10).

``fixtures/cancel_times_before.json`` 은 고치기 전의 소스로 잰 때다. 9999는 옛 번호의
거부가 연 차단기에 막혀 나가지 않은 것이다.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.unit._cancel_times import (
    BOTS,
    FAILURES,
    HALT,
    HUNG,
    NEVER,
    PAIR,
    SLOT,
    STOP,
    SUSPEND,
    TOLD,
    WITH_ACCOUNT,
    WITH_ALL,
    cancel_times,
)
from tests.unit._stop_limit_rig import Hands, hands

__all__ = ["hands"]

BEFORE: dict[str, list[float]] = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "cancel_times_before.json").read_text()
)
KNOWN = (1, 6, 12)
DEADLINE = 5.0
"조회의 기한."
KINDS = ("ok", *FAILURES)
CLOSE = 0.02


def _questions(unknown: int, kind: str) -> int:
    """거부된 취소의 되풀이가 1분을 넘기면 실패한 물음을 다시 묻는다(스펙 bot/03)."""
    return 2 if unknown == 10 and kind in FAILURES else 1


def _late(now: list[float], before: list[float]) -> float:
    return max(n - b for n, b in zip(now, before, strict=True))


async def test_an_account_without_unknown_numbers_is_untouched(
    tmp_path: Path, hands: Hands
) -> None:
    for how in (BOTS, STOP, SUSPEND, PAIR, HALT):
        for known in KNOWN:
            path = tmp_path / f"{how}-{known}.db"
            now, asked = await cancel_times(path, hands, how, 0, known)
            assert (now, asked) == (BEFORE[f"{how}/0/{known}"], 0), (how, known)


async def test_a_stop_sends_the_known_numbers_first(
    tmp_path: Path, hands: Hands
) -> None:
    """모르는 주문이 먼저 낸 것이어도, 조회가 어떻게 끝나도 없는 것과 같은 때다."""
    blocked = 0
    for how in (STOP, SUSPEND, HALT):
        for unknown in (1, 3, 10):
            for known in KNOWN:
                kinds = KINDS if known == 6 else ("ok",)
                for kind in kinds:
                    cell = f"{how}-{unknown}-{known}-{kind}"
                    now, asked = await cancel_times(
                        tmp_path / f"{cell}.db", hands, how, unknown, known, kind
                    )
                    assert now == BEFORE[f"{how}/0/{known}"], cell
                    assert asked == _questions(unknown, kind), cell
                    before = BEFORE[f"{how}/{unknown}/{known}"]
                    assert _late(now, before) < 0, cell
                    blocked += NEVER in before and unknown == 3
    assert blocked


async def test_two_bots_stopped_together_share_the_limit(
    tmp_path: Path, hands: Hands
) -> None:
    """한 봇의 모르는 주문이 함께 멈춘 다른 봇의 취소를 한 자리까지만 늦춘다."""
    late = 0
    for unknown in (1, 3, 10):
        for known in KNOWN:
            for kind in ("ok", "5xx"):
                cell = f"{unknown}-{known}-{kind}"
                now, asked = await cancel_times(
                    tmp_path / f"{cell}.db", hands, PAIR, unknown, known, kind
                )
                worst = _late(now, BEFORE[f"{PAIR}/{unknown}/{known}"])
                assert asked == _questions(unknown, kind), cell
                assert NEVER not in now, cell
                assert worst <= SLOT + CLOSE, cell
                late += worst > CLOSE
    assert late


async def test_the_question_takes_one_slot_from_another_flow(
    tmp_path: Path, hands: Hands
) -> None:
    """같은 계좌의 다른 흐름의 취소. 조회의 몫은 모르는 주문이 늘어도 한 자리다.

    그 밖의 늦음은 정정한 주문의 취소가 이제 성공해 한도를 나눠 쓰는 몫이다. 번호를
    처음부터 아는 주문의 취소와 같은 만큼이다.
    """
    shared = 0.0
    for unknown in (1, 3, 10):
        for known in KNOWN:
            told, asked = await cancel_times(
                tmp_path / f"t{unknown}-{known}.db", hands, BOTS, unknown, known, TOLD
            )
            assert asked == 0
            now, asked = await cancel_times(
                tmp_path / f"n{unknown}-{known}.db", hands, BOTS, unknown, known
            )
            assert asked == 1
            assert _late(now, told) <= SLOT + CLOSE, (unknown, known)
            before = BEFORE[f"{BOTS}/{unknown}/{known}"]
            assert _late(now, before) <= max(0.0, _late(told, before)) + SLOT + CLOSE
            shared = max(shared, _late(now, before))
    assert shared == pytest.approx(3 * SLOT, abs=CLOSE)


async def test_a_failed_question_takes_one_slot_too(
    tmp_path: Path, hands: Hands
) -> None:
    for unknown in (1, 3, 10):
        for kind in FAILURES:
            now, asked = await cancel_times(
                tmp_path / f"{unknown}-{kind}.db", hands, BOTS, unknown, 12, kind
            )
            before = BEFORE[f"{BOTS}/{unknown}/12"]
            assert asked == _questions(unknown, kind)
            assert _late(now, before) <= SLOT + CLOSE, (unknown, kind)


async def test_an_account_stopped_with_a_hanging_bot_waits_for_the_deadline(
    tmp_path: Path, hands: Hands
) -> None:
    """계좌의 정리는 먼저 멈추던 봇을 기다린다. 늦음의 상한은 조회의 기한이다."""
    worst = 0.0
    for how in (WITH_ACCOUNT, WITH_ALL):
        for unknown in (0, 1, 3):
            for known in (6, 12):
                cell = f"{how}-{unknown}-{known}"
                now, asked = await cancel_times(
                    tmp_path / f"{cell}.db", hands, how, unknown, known, HUNG
                )
                before = BEFORE[f"{how}/{unknown}/{known}"]
                late = _late(now, before)
                assert asked == min(unknown, 1), cell
                # 셋이면 옛 번호의 거부가 차단기를 열었다. 이제 세지 않는다(#3951)
                assert (NEVER in before) == (unknown == 3), cell
                assert NEVER not in now, cell
                assert late <= (DEADLINE if unknown else 0) + CLOSE, cell
                worst = max(worst, late)
    assert worst == pytest.approx(3.85, abs=CLOSE)
