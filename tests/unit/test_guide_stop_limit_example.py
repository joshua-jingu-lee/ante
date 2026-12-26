"""안내의 손절 예시를 문서에서 읽어 그대로 실행한다 (#3867).

예시는 ``guide/strategy.md`` 의 코드 블록이다. 정적 검증기를 지난 파일을 실제 로더로
올리고, 봇부터 국내 어댑터까지 실제인 틀에서 스텝을 돌린다.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ante.strategy import Strategy
from ante.strategy.loader import StrategyLoader
from ante.strategy.validator import StrategyValidator
from tests.unit._stop_limit_rig import KST, LOST, LOT, NO, Desk, Hands, hands, signal

__all__ = ["hands"]

_GUIDE = Path(__file__).resolve().parents[2] / "guide" / "strategy.md"
_SECTION = "#### 스톱지정가로 손절 걸기"


def example() -> str:
    """그 절의 하나뿐인 파이썬 블록."""
    section = _GUIDE.read_text(encoding="utf-8").split(_SECTION)[1].split("\n### ")[0]
    [block] = re.findall(r"```python\n(.*?)```", section, flags=re.S)
    return str(block)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    file = tmp_path / "daily_stop_loss.py"
    file.write_text(example(), encoding="utf-8")
    return file


@pytest.fixture
def strategy(path: Path) -> type[Strategy]:
    return StrategyLoader.load(path)


def at(hands: Hands, day: int, hour: int, minute: int = 0) -> None:
    """시계를 12월 ``day`` 일의 한국 시각으로 옮긴다."""
    when = datetime(2026, 12, day, hour, minute, tzinfo=KST)
    hands.clock.advance((when - hands.clock.now(UTC)) / timedelta(seconds=1))


async def boot(hands: Hands, strategy: type[Strategy], *, holding: bool = True) -> Desk:
    """보유 열 주를 만든 뒤 예시의 봇을 같은 DB 위에 올린다."""
    seeded = await hands.boot()
    if holding:
        await seeded.hold()
    await seeded.shut()
    hands.exchange.sent.clear()
    return await hands.boot(strategy)


async def steps(desk: Desk, count: int = 1) -> int:
    """스텝을 그만큼 돌리고 증권사에 나간 손절의 수를 준다."""
    for _ in range(count):
        await desk.step()
    bodies = desk.exchange.placed
    assert all(b["ORD_DVSN"] == "22" for b in bodies)
    return len(bodies)


def test_the_example_passes_the_static_validator(path: Path) -> None:
    result = StrategyValidator(check_meta_format=True).validate(path)
    assert (result.valid, result.errors, result.warnings) == (True, [], [])


async def test_it_places_the_stop_once_a_day(
    hands: Hands, strategy: type[Strategy]
) -> None:
    """오늘의 행이 있으면 내지 않고, 어제의 행이 남은 채로도 다음 날 다시 낸다."""
    desk = await boot(hands, strategy)
    assert await steps(desk, 3) == 1
    [body] = desk.exchange.placed
    assert (body["ORD_QTY"], body["CNDT_PRIC"], body["ORD_UNPR"]) == (
        "10",
        "57000",
        "56500",
    )
    hands.exchange.close()

    at(hands, 30, 8, 30)
    [yesterday] = desk.bot._ctx.get_open_orders()
    assert yesterday["submitted_date"] == "20261229"
    assert await steps(desk, 3) == 2
    dates = [o["submitted_date"] for o in desk.bot._ctx.get_open_orders()]
    assert sorted(dates) == ["20261229", "20261230"]


async def test_it_does_not_place_again_after_a_restart(
    hands: Hands, strategy: type[Strategy]
) -> None:
    desk = await boot(hands, strategy)
    assert await steps(desk) == 1
    await desk.shut()
    again = await hands.boot(strategy)
    assert await steps(again, 3) == 1


@pytest.mark.parametrize("how", ["failed", "rejected"])
async def test_it_does_not_repeat_on_the_day_it_was_refused(
    hands: Hands, strategy: type[Strategy], how: str
) -> None:
    """거부된 날에는 스텝을 되풀이해도 요청이 하나이고, 다음 날 다시 낸다."""
    desk = await boot(hands, strategy)
    if how == "failed":
        hands.exchange.refusals = [NO]
    else:
        desk.account.broker_config["is_paper"] = True
    assert await steps(desk, 5) == int(how == "failed")
    assert len(desk.titles()) == 1
    assert (desk.titles() == [LOST]) == (how == "failed")

    desk.account.broker_config["is_paper"] = False
    at(hands, 30, 9)
    assert await steps(desk, 3) == int(how == "failed") + 1


async def test_a_restart_forgets_the_refusal(
    hands: Hands, strategy: type[Strategy]
) -> None:
    """거부된 날의 기억은 메모리에만 있어 다시 시작하면 한 번 더 낸다."""
    desk = await boot(hands, strategy)
    hands.exchange.refusals = [NO, NO]
    assert await steps(desk, 3) == 1
    await desk.shut()
    again = await hands.boot(strategy)
    assert await steps(again, 3) == 2


@pytest.mark.parametrize(
    ("hour", "minute", "count"),
    [(0, 30, 0), (8, 29, 0), (8, 30, 1), (15, 29, 1), (15, 30, 0), (23, 0, 0)],
)
async def test_it_places_only_inside_the_hours(
    hands: Hands, strategy: type[Strategy], hour: int, minute: int, count: int
) -> None:
    desk = await boot(hands, strategy)
    at(hands, 30, hour, minute)
    assert await steps(desk, 2) == count


async def test_the_date_is_right_before_nine_in_korea(
    hands: Hands, strategy: type[Strategy]
) -> None:
    """한국 시각 8시 40분은 UTC로 어제다. 그때 낸 것을 9시 뒤에도 오늘의 것으로 본다."""
    desk = await boot(hands, strategy)
    at(hands, 30, 8, 40)
    assert hands.clock.now(UTC).day == 29
    assert await steps(desk, 2) == 1
    at(hands, 30, 9, 10)
    assert await steps(desk, 2) == 1


async def test_it_does_nothing_without_a_holding(
    hands: Hands, strategy: type[Strategy]
) -> None:
    desk = await boot(hands, strategy, holding=False)
    assert await steps(desk, 2) == 0


async def test_what_was_bought_after_the_stop_is_not_covered(
    hands: Hands, strategy: type[Strategy]
) -> None:
    """종목마다 하루에 하나다. 건 뒤에 더 산 수량으로 다시 내지 않는다."""
    desk = await boot(hands, strategy)
    assert await steps(desk) == 1
    await desk.bot._publish_signals([signal("limit")], run=desk.bot._run)
    hands.exchange.fill(LOT)
    await desk.poll()
    [held] = desk.bot._ctx.get_positions().values()
    assert held["quantity"] == 2 * LOT
    desk.exchange.sent.clear()
    assert await steps(desk, 2) == 0


async def test_another_refused_sell_stops_it_for_the_day(
    hands: Hands, strategy: type[Strategy]
) -> None:
    """주문 갱신에는 유형이 없어, 섞은 시장가 매도가 거부된 날에도 걸지 않는다."""
    desk = await boot(hands, strategy)
    at(hands, 29, 10, 1)
    desk.bot.strategy.today = "20261229"  # type: ignore[union-attr]
    hands.exchange.refusals = [NO]
    await desk.bot._publish_signals([signal("market", "sell")], run=desk.bot._run)
    desk.exchange.sent.clear()
    assert await steps(desk, 2) == 0
