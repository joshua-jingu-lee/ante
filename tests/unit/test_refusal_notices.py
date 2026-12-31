"""새 주문의 거부와 그 알림이 표와 같다 (#3904).

칸마다 나간 이벤트의 차례와 내용, 전략의 통보, 로그를 고치기 전의 소스로 뜬
``fixtures/refusal_notices_table.json`` 의 글과 견준다. 칸을 만드는 틀은
``_refusal_table`` 이다. 까닭마다의 알림의 유무는 ``ante.rule.refusals`` 의 표와 견준다.

자료는 거부를 한 자리로 모으기 전의 소스로 떴고, 매도의 여섯 까닭의 알림의 줄만 그 뒤에
더했다. 자료에 없는 바뀜은 하나다. 거부마다 알리는 까닭의 알림을 만들다 예외가 나면 거부
하나와 오류 로그로 끝난다. 그 칸은 끝의 테스트가 본다.
"""

from __future__ import annotations

import ast
import functools
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ante.rule.engine as engine_module
from ante.eventbus.bus import EventBus
from ante.eventbus.events import NotificationEvent, OrderRejectedEvent
from ante.rule.base import EvaluationResult, RuleAction, RuleEvaluation, RuleResult
from ante.rule.engine import RuleEngine
from ante.rule.refusals import REFUSAL_NOTICES, Notice, Refusal, refusal_notice
from tests.unit import _refusal_table as rig
from tests.unit._rule_verdict_rig import NEW_ERROR, bench

TABLE = Path(__file__).resolve().parents[1] / "fixtures" / "refusal_notices_table.json"


@functools.cache
def _written() -> dict[str, str]:
    return rig.read(TABLE)


@pytest.mark.parametrize("world", list(rig.WORLDS))
async def test_every_refusal_is_the_written_one(tmp_path: Path, world: str) -> None:
    """승인과 거부, 거부의 차례, 사유, 알림, 로그가 고치기 전과 같다."""
    written = {n: t for n, t in _written().items() if n.split("/")[1] == world}
    found = await rig.cells(tmp_path / "ledger.db", world)
    assert found.keys() == written.keys()
    assert {n: t for n, t in found.items() if t != written[n]} == {}


def test_a_cell_is_either_refused_once_or_approved() -> None:
    """거부의 칸에는 승인이 없고 거부가 하나다. 승인의 칸에는 거부가 없다."""
    kinds = ("OrderRejectedEvent:", "OrderValidatedEvent:")
    for name, text in _written().items():
        counts = [sum(x.startswith(k) for x in text.split("\n")) for k in kinds]
        assert sorted(counts) == [0, 1], name


# ── 까닭과 알림의 표 ──

R = Refusal
CAUSES: dict[str, Refusal | None] = {
    "계좌 정지": R.ACCOUNT_SUSPENDED,
    "계좌 상태를 읽지 못함": R.ACCOUNT_STATUS_UNAVAILABLE,
    "계좌의 자료를 읽지 못함": R.ACCOUNT_METADATA_UNAVAILABLE,
    "준비 안 됨": R.ACCOUNT_NOT_READY,
    "준비의 기록이 없음": R.ACCOUNT_NOT_READY,
    "계좌 룰 없음": R.RULES_UNAVAILABLE,
    "전략 룰 없음": R.RULES_UNAVAILABLE,
    "모르는 방향": R.SIDE,
    "글이 아닌 방향": R.SIDE,
    "받지 않는 유형": R.ORDER_TYPE,
    "글이 아닌 유형": R.ORDER_TYPE,
    "국내의 틀린 종목": R.SYMBOL,
    "미국의 틀린 종목": R.SYMBOL,
    "가격 없음": R.PRICE,
    "조건 가격 없음": R.PRICE,
    "수가 아닌 조건 가격": R.PRICE,
    "음수의 조건 가격": R.PRICE,
    "0의 조건 가격": R.PRICE,
    "수가 아닌 수량": R.QUANTITY,
    "수가 아닌 가격": R.PRICE,
    "음수의 가격": R.PRICE,
    "0의 가격": R.PRICE,
    "음수의 수량": R.QUANTITY,
    "0의 수량": R.QUANTITY,
    "쪼갠 수량": R.QUANTITY,
    "판정의 계좌를 읽지 못함": R.PREFLIGHT_ERROR,
    "자금 없음": R.TREASURY_UNAVAILABLE,
    "자금의 요약": R.TREASURY_UNAVAILABLE,
    "봇의 예산": R.TREASURY_UNAVAILABLE,
    "전일의 스냅샷": R.TREASURY_UNAVAILABLE,
    "시세의 조회 없음": R.MARKET_QUOTE,
    "시세의 예외": R.MARKET_QUOTE,
    "수가 아닌 시세": R.MARKET_QUOTE,
    "닫힌 엔진": R.MARKET_QUOTE,
    "포지션": R.POSITIONS_UNAVAILABLE,
    "실현 손익": R.POSITIONS_UNAVAILABLE,
    "체결 주문의 수": R.POSITIONS_UNAVAILABLE,
    "보유의 시세 없음": R.HOLDING_QUOTE,
    "보유의 낡은 시세": R.HOLDING_QUOTE,
    "노출의 입력의 예외": R.PREFLIGHT_ERROR,
    "일일 손실": R.DAILY_LOSS,
    "노출을 판정하지 못함": R.EXPOSURE_UNAVAILABLE,
    "총 노출": R.TOTAL_EXPOSURE,
    "거래 시간 밖": R.TRADING_HOURS_CLOSED,
    "모르는 시간대": R.TRADING_HOURS_TIMEZONE,
    "읽지 못하는 거래 시간": R.PREFLIGHT_ERROR,
    "룰의 예외": R.PREFLIGHT_ERROR,
    "룰의 알림": None,
    "룰의 봇 정지": None,
    "룰의 계좌 정지": None,
    "룰의 로그": None,
    "포지션 크기": R.POSITION_SIZE,
    "미실현 손실": R.UNREALIZED_LOSS,
    "거래 빈도": R.TRADE_FREQUENCY,
    "거래의 수 없음": R.TRADE_COUNT_UNAVAILABLE,
}
"""흠마다 그 흠만 있는 주문이 거부되는 까닭. 스톱지정가의 가격은 까닭이 따로다."""

COUNTS = {
    Notice.EACH: (1, 1),
    Notice.PACED: (1, 0),
    Notice.ACTION: (1, 1),
    Notice.SILENT: (0, 0),
}
"""방식마다 첫 거부와 바로 뒤의 같은 거부의 알림의 수."""


def _told(text: str) -> tuple[int, int]:
    """칸의 글에서 첫 거부와 다시 낸 거부의 알림의 수."""
    lines = text.split("\n")
    [again] = [x.removeprefix("다시: ") for x in lines if x.startswith("다시: ")]
    first = sum(x.startswith("NotificationEvent:") for x in lines)
    return first, len(ast.literal_eval(again))


async def _refused(tmp_path: Path, world: str) -> dict[str, tuple[Any, str]]:
    """그 자리의 ``하나`` 가운데 거부된 칸마다 까닭과 글."""
    found = {}
    async with rig.table(tmp_path / f"{world}.db", world) as at:
        engine, causes = at.made.engine, []
        refuse = engine._refuse

        async def spied(event: Any, refusal: Any, *rest: Any) -> None:
            causes.append(refusal)
            await refuse(event, refusal, *rest)

        engine._refuse = spied
        async for name, text in rig.singles(at, world):
            if causes:
                first, again = causes
                assert first is again, name
                found[name] = (first, text)
            causes.clear()
    return found


async def test_every_cause_tells_as_its_cell_says(tmp_path: Path) -> None:
    """까닭과 방향의 곱: 알림의 유무와 되풀이가 표의 칸과 같고 빈 칸은 나지 않는다."""
    seen: set[tuple[Refusal, str]] = set()
    for world in rig.WORLDS:
        for name, (cause, text) in (await _refused(tmp_path, world)).items():
            _, _, flaw, side, kind = name.split("/")
            if world == rig.PLAIN:
                wanted = CAUSES[flaw]
                if wanted is R.PRICE and kind == "stop_limit":
                    wanted = R.STOP_LIMIT_PRICE
                assert cause is wanted, name
            if cause is None:
                continue
            assert _told(text) == COUNTS[refusal_notice(cause, side)], name
            seen.add((cause, side))
    cells = {(c, side) for c in REFUSAL_NOTICES for side in rig.SIDES}
    absent = {cell for cell in cells if refusal_notice(*cell) is Notice.ABSENT}
    assert seen == cells - absent


class _Uncomparable:
    def __eq__(self, other: object) -> bool:
        raise RuntimeError("견줄 수 없는 값")

    __hash__ = None  # type: ignore[assignment]


def test_a_side_that_cannot_be_compared_reads_the_buy_cell() -> None:
    """전략이 준 방향이 견줄 수 없는 값이어도 계좌의 관문의 알림을 낸다."""
    assert refusal_notice(R.ACCOUNT_SUSPENDED, _Uncomparable()) is Notice.EACH


def _evaluation(result: RuleResult, refusal: Refusal | None = None) -> RuleEvaluation:
    return RuleEvaluation("r", "r", result, RuleAction.LOG, "", refusal=refusal)


def test_the_cause_is_the_one_of_the_rule_that_refused() -> None:
    """앞의 룰이 통과한 주문의 까닭은 거부한 룰의 것이다."""
    passed, warned = _evaluation(RuleResult.PASS), _evaluation(RuleResult.WARN)
    refused = _evaluation(RuleResult.REJECT, R.TRADING_HOURS_CLOSED)
    result = EvaluationResult(RuleResult.REJECT, [passed, warned, refused])
    assert result.refusal is R.TRADING_HOURS_CLOSED
    assert EvaluationResult(RuleResult.PASS).refusal is None


def test_a_cause_without_a_row_is_not_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    """표에 없는 까닭은 조용히 넘어가지 않는다."""
    monkeypatch.delitem(REFUSAL_NOTICES, R.SIDE)
    with pytest.raises(KeyError):
        refusal_notice(R.SIDE, "buy")


@pytest.mark.parametrize("cause", [R.SIDE, R.SYMBOL, R.RULES_UNAVAILABLE, R.ORDER_TYPE])
def test_a_refusal_waits_for_nothing_but_the_bus(cause: Refusal) -> None:
    """거부와 그 알림은 버스의 구독자 말고는 기다리지 않는다. 거부가 먼저다."""
    bus, out = EventBus(), []
    bus.use(out.append)
    engine = RuleEngine(bus, account_id="acc")
    event: Any = SimpleNamespace(
        bot_id="b", strategy_id="s", symbol="005930", side="sell", order_type="limit"
    )
    build = None if cause in (R.SIDE, R.SYMBOL) else NotificationEvent
    with pytest.raises(StopIteration):
        engine._refuse(event, cause, "사유", build).send(None)
    told = [] if cause is R.SIDE else [NotificationEvent]
    assert [type(one) for one in out] == [OrderRejectedEvent, *told]


class _BrokenText(str):
    def __eq__(self, other: object) -> bool:
        raise RuntimeError("견줄 수 없는 글")

    __hash__ = str.__hash__


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_a_text_side_that_cannot_be_compared_is_still_read(side: str) -> None:
    """``==`` 가 예외를 내는 글이어도 계좌의 관문의 알림을 낸다."""
    assert refusal_notice(R.ACCOUNT_SUSPENDED, _BrokenText(side)) is Notice.EACH


# ── 알림과 조치의 실패 ──

BUILDERS = {
    "계좌 정지": "build_not_ready_notification",
    "준비 안 됨": "build_not_ready_notification",
    "계좌 룰 없음": "build_not_ready_notification",
    "자금의 요약": "build_not_ready_notification",
    "받지 않는 유형": "_order_type_refusal_notification",
    "음수의 가격": "_stop_limit_price_notification",
    "일일 손실": "missing_notice",
}
"""흠마다 그 알림을 만드는 함수. ``일일 손실`` 은 번호 없는 체결이 있는 자리다."""


def _broken(*_: Any, **__: Any) -> Any:
    raise RuntimeError("알림의 가짜 실패")


@pytest.mark.parametrize("flaw", list(BUILDERS))
async def test_a_failed_notice_leaves_one_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flaw: str
) -> None:
    """알림을 만들다 예외가 나도 거부는 하나이고 오류 로그가 남는다. 다음에는 알린다."""
    [chosen] = [one for one in rig.FLAWS if one.name == flaw]
    world = "번호 없는 체결" if flaw == "일일 손실" else rig.PLAIN
    async with rig.table(tmp_path / "ledger.db", world) as at:
        good = await at.cell([chosen], "buy", "stop_limit")
        with monkeypatch.context() as patched:
            patched.setattr(engine_module, BUILDERS[flaw], _broken)
            broken = await at.cell([chosen], "buy", "stop_limit")
        assert at.made.engine._refusals_told._told == {}
        assert await at.cell([chosen], "buy", "stop_limit") == good
    kept = [x for x in good.split("\n") if not x.startswith("NotificationEvent:")]
    assert len(kept) == len(good.split("\n")) - 1
    lines = broken.split("\n")
    [told] = [x for x in lines if x not in kept]
    assert told.startswith("로그: ERROR ante.rule.engine: 거부의 알림 실패")
    assert [x for x in lines if x != told] == kept


async def test_a_failed_action_is_not_hidden_as_a_failed_notice(tmp_path: Path) -> None:
    """룰의 조치의 실패는 전과 같이 판정의 오류로 드러난다."""
    async with bench(tmp_path / "ledger.db") as made:
        made.accounts.suspend = _broken  # type: ignore[method-assign]
        made.rule(RuleResult.REJECT, RuleAction.HALT_ACCOUNT)
        seen = await made.publish(made.request("sell"))
        assert seen.outcome == (0, 0, ["scripted reject", NEW_ERROR])
