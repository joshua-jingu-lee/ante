"""새 주문이 거부되는 갈래마다 무엇이 나가는지의 표 (#3904).

봇, 규칙 엔진, 자금, 게이트웨이와 이벤트 버스가 실제인 자리(``_rule_verdict_rig``)에
주문을 내고 나간 이벤트, 전략의 통보, 증권사에 간 요청, 로그를 글로 적는다. ``FLAWS``
의 차례는 엔진이 보는 차례다. 칸은 세 가지다.

- ``하나``: 흠 하나와 방향과 유형의 곱. 같은 주문을 두 번 내어 다시 알리는지도 적는다.
- ``둘``: 잇따른 두 흠이 겹친 주문. 무엇이 이기는지를 적는다.
- ``섞음``: 정해진 씨앗으로 고른 흠 여럿의 주문.

고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다. ``fixtures/refusal_notices_table.
json`` 을 다시 뜨려면 고치기 전의 커밋을 빈 폴더에 풀고 이 파일과 이 파일이 읽는
``tests/unit`` 의 틀을 덮은 뒤 그 폴더에서 ``PYTHONPATH=src:. python -m
tests.unit._refusal_table <낼 파일> [섞음의 수]`` 를 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ante.account.models import AccountStatus
from ante.core.price import SYNCED_PRICE_MISSING, SYNCED_PRICE_STALE
from ante.eventbus.events import NotificationEvent
from ante.rule.base import RuleAction, RuleResult
from ante.rule.global_rules import (
    DailyLossLimitRule,
    TotalExposureLimitRule,
    TradingHoursRule,
)
from ante.rule.strategy_rules import (
    PositionSizeRule,
    TradeFrequencyRule,
    UnrealizedLossLimitRule,
)
from tests.unit._readiness_gate_helpers import not_ready_registry
from tests.unit._rule_verdict_rig import (
    ACCOUNT,
    BUDGET,
    COUNT,
    LIMIT,
    POSITIONS,
    REALIZED,
    SNAPSHOT,
    STRATEGY,
    SUMMARY,
    Bench,
    bench,
)
from tests.unit._rule_verdict_scenarios import (
    HOUR_AGO,
    _bad_price,
    _explode,
    _left_unknown,
    _no_price,
    _price,
    leave_open,
)
from tests.unit._stop_limit_rig import STOP

SIDES = ("buy", "sell")
TYPES: dict[str, dict[str, Any]] = {
    "market": {"price": None},
    "limit": {},
    "stop_limit": {"stop_price": STOP},
}
MIXED = 60
"자리마다 섞은 주문의 수."


def _nothing(made: Bench) -> None:
    return None


@dataclass(frozen=True)
class Flaw:
    """주문을 틀리게 하는 것 하나. ``order`` 는 주문의 값, ``change`` 는 둘레다."""

    name: str
    change: Callable[[Bench], None] = _nothing
    order: dict[str, Any] = field(default_factory=dict)


def _status(made: Bench) -> None:
    made.desk.account.status = AccountStatus.SUSPENDED


def _accounts(turn: int, *, bare: bool = False) -> Callable[[Bench], None]:
    def change(made: Bench) -> None:
        made.accounts.fail_from = turn
        if bare:
            made.engine._account = None

    return change


def _registry(value: Callable[[], Any]) -> Callable[[Bench], None]:
    def change(made: Bench) -> None:
        made.engine._runtime_readiness = value()

    return change


def _failing(name: str) -> Callable[[Bench], None]:
    def change(made: Bench) -> None:
        made.inputs.fail = {*made.inputs.fail, name}

    return change


def _quote(resolver: Any) -> Callable[[Bench], None]:
    return lambda made: made.engine.set_market_price_resolver(resolver)


def _closed(made: Bench) -> None:
    made.engine._closed = True


def _no_treasury(made: Bench) -> None:
    made.engine._treasury = None


def _synced(value: Any) -> Callable[[Bench], None]:
    """보유의 시세를 읽는 룰을 두고 동기화의 시세를 정한다."""

    def change(made: Bench) -> None:
        made.inputs.synced = value
        made.engine.add_strategy_rule(STRATEGY, UnrealizedLossLimitRule("held", {}))

    return change


def _exposure(value: Any) -> Callable[[Bench], None]:
    def change(made: Bench) -> None:
        def ask() -> Any:
            if isinstance(value, Exception):
                raise value
            return value

        made.inputs.get_exposure_inputs = ask  # type: ignore[method-assign]
        made.engine.add_account_rule(TotalExposureLimitRule("exposure", {}))

    return change


def _account_rule(rule: Callable[[], Any]) -> Callable[[Bench], None]:
    return lambda made: made.engine.add_account_rule(rule())


def _strategy_rule(rule: Callable[[], Any]) -> Callable[[Bench], None]:
    return lambda made: made.engine.add_strategy_rule(STRATEGY, rule())


def _hours(**fields: str) -> Callable[[Bench], None]:
    def change(made: Bench) -> None:
        for name, value in fields.items():
            setattr(made.desk.account, name, value)
        made.engine.add_account_rule(TradingHoursRule("hours", {}))

    return change


def _uncountable(made: Bench) -> None:
    _failing(COUNT)(made)
    made.engine.add_account_rule(TradeFrequencyRule("counted", {}))


def _uncounted(made: Bench) -> None:
    async def nothing(strategy_id: str) -> tuple[None, None, bool]:
        return None, None, False

    made.engine._query_recent_order_counts = nothing
    made.engine.add_strategy_rule(STRATEGY, TradeFrequencyRule("uncounted", {}))


def _losing(made: Bench) -> None:
    made.inputs.synced = (850.0, None)
    config = {"max_unrealized_loss_percent": 0.0}
    made.engine.add_strategy_rule(STRATEGY, UnrealizedLossLimitRule("loss", config))


def _scripted(
    result: RuleResult, action: RuleAction | None = None
) -> Callable[[Bench], None]:
    def change(made: Bench) -> None:
        made.rule(result, action)

    return change


def _never(name: str) -> dict[str, float]:
    """한도를 0으로 둔 설정."""
    return {name: 0.0}


FLAWS = [
    Flaw("청산의 표지", order={"reason": "liquidation:test"}),
    Flaw("계좌 정지", _status),
    Flaw("계좌 상태를 읽지 못함", _accounts(1)),
    Flaw("계좌의 자료를 읽지 못함", _accounts(2, bare=True)),
    Flaw("준비 안 됨", _registry(lambda: not_ready_registry(ACCOUNT))),
    Flaw("준비의 기록이 없음", _registry(lambda: None)),
    Flaw("계좌 룰 없음", lambda m: m.engine.mark_rules_unavailable("read_error")),
    Flaw(
        "전략 룰 없음",
        lambda m: m.engine.mark_strategy_rules_unavailable("read_error"),
    ),
    Flaw("모르는 방향", order={"side": "hold"}),
    Flaw("글이 아닌 방향", order={"side": 5}),
    Flaw("받지 않는 유형", order={"order_type": "stop"}),
    Flaw("글이 아닌 유형", order={"order_type": 7}),
    Flaw("국내의 틀린 종목", order={"symbol": "ABC"}),
    Flaw("미국의 틀린 종목", order={"symbol": "aapl", "exchange": "US"}),
    Flaw("가격 없음", order={"price": None}),
    Flaw("조건 가격 없음", order={"stop_price": None}),
    Flaw("수가 아닌 조건 가격", order={"stop_price": "1"}),
    Flaw("음수의 조건 가격", order={"stop_price": -1.0}),
    Flaw("0의 조건 가격", order={"stop_price": 0.0}),
    Flaw("수가 아닌 수량", order={"quantity": float("nan")}),
    Flaw("수가 아닌 가격", order={"price": "1"}),
    Flaw("음수의 가격", order={"price": -1.0}),
    Flaw("0의 가격", order={"price": 0.0}),
    Flaw("음수의 수량", order={"quantity": -1.0}),
    Flaw("0의 수량", order={"quantity": 0.0}),
    Flaw("쪼갠 수량", order={"quantity": 0.5, "symbol": "A", "exchange": "US"}),
    Flaw("판정의 계좌를 읽지 못함", _accounts(2)),
    Flaw("자금 없음", _no_treasury),
    Flaw("자금의 요약", _failing(SUMMARY)),
    Flaw("봇의 예산", _failing(BUDGET)),
    Flaw("전일의 스냅샷", _failing(SNAPSHOT)),
    Flaw("시세의 조회 없음", _quote(None)),
    Flaw("시세의 예외", _quote(_no_price)),
    Flaw("수가 아닌 시세", _quote(_bad_price)),
    Flaw("닫힌 엔진", _closed),
    Flaw("포지션", _failing(POSITIONS)),
    Flaw("실현 손익", _failing(REALIZED)),
    Flaw("체결 주문의 수", _uncountable),
    Flaw("보유의 시세 없음", _synced((None, SYNCED_PRICE_MISSING))),
    Flaw("보유의 낡은 시세", _synced((None, SYNCED_PRICE_STALE))),
    Flaw("노출의 입력의 예외", _exposure(RuntimeError("노출의 가짜 실패"))),
    Flaw(
        "일일 손실",
        _account_rule(
            lambda: DailyLossLimitRule("daily", _never("max_daily_loss_percent"))
        ),
    ),
    Flaw("노출을 판정하지 못함", _exposure((0.0, 0.0, "test"))),
    Flaw(
        "총 노출",
        _account_rule(
            lambda: TotalExposureLimitRule("total", _never("max_exposure_percent"))
        ),
    ),
    Flaw(
        "거래 시간 밖", _hours(trading_hours_start="00:00", trading_hours_end="09:00")
    ),
    Flaw("모르는 시간대", _hours(timezone="Nowhere/City")),
    Flaw("읽지 못하는 거래 시간", _hours(trading_hours_start="아홉 시")),
    Flaw("룰의 예외", _explode),
    Flaw("룰의 알림", _scripted(RuleResult.REJECT, RuleAction.NOTIFY)),
    Flaw("룰의 봇 정지", _scripted(RuleResult.BLOCK, RuleAction.STOP_BOT)),
    Flaw("룰의 계좌 정지", _scripted(RuleResult.REJECT, RuleAction.HALT_ACCOUNT)),
    Flaw("룰의 로그", _scripted(RuleResult.REJECT, RuleAction.LOG)),
    Flaw("룰의 경고", _scripted(RuleResult.WARN)),
    Flaw(
        "포지션 크기",
        _strategy_rule(
            lambda: PositionSizeRule("size", _never("max_position_percent"))
        ),
    ),
    Flaw("미실현 손실", _losing),
    Flaw(
        "거래 빈도",
        _strategy_rule(
            lambda: TradeFrequencyRule("often", _never("max_trades_per_hour"))
        ),
    ),
    Flaw("거래의 수 없음", _uncounted),
]
"주문의 흠. 엔진이 보는 차례이고, 룰은 더한 차례다."


async def _aged(made: Bench) -> None:
    await leave_open(made, HOUR_AGO)


async def _nameless(made: Bench) -> None:
    made.desk.tracker.saw_nameless(ACCOUNT, "20261229", frozenset({""}))


async def _plain(made: Bench) -> None:
    return None


PLAIN = "평소"
WORLDS: dict[str, Callable[[Bench], Awaitable[None]]] = {
    PLAIN: _plain,
    "오래 열린 매수": _aged,
    "접수를 모르는 매수": _left_unknown,
    "번호 없는 체결": _nameless,
}
"자리마다 처음에 한 번 하는 준비."


class _Lines(logging.Handler):
    """경고 이상의 로그를 글로 모은다."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        error = record.exc_info[1] if record.exc_info else None
        tail = f" [{type(error).__name__}: {error}]" if error is not None else ""
        self.lines.append(
            f"로그: {record.levelname} {record.name}: {record.getMessage()}{tail}"
        )


@contextmanager
def _logged() -> Iterator[_Lines]:
    logger, taken = logging.getLogger("ante"), _Lines()
    level = logger.level
    logger.addHandler(taken)
    logger.setLevel(logging.INFO)
    try:
        yield taken
    finally:
        logger.removeHandler(taken)
        logger.setLevel(level)


class Table:
    """한 자리 위에서 칸을 되풀이해 적는다."""

    def __init__(self, made: Bench, logs: _Lines, held: float) -> None:
        self.made, self._logs, self._held = made, logs, held
        account = made.desk.account
        self._account = {
            name: getattr(account, name)
            for name in ("timezone", "trading_hours_start", "trading_hours_end")
        }
        made.accounts.suspend = self._suspend  # type: ignore[method-assign]

    async def _suspend(self, account_id: str, **given: str) -> None:
        self._logs.lines.append(f"계좌의 정지: {account_id} {given}")

    def _reset(self) -> None:
        made, engine = self.made, self.made.engine
        made.reset()
        made.inputs.held = self._held
        engine._strategy_rules_unavailable_cause = None
        engine._closed = False
        engine.__dict__.pop("_query_recent_order_counts", None)
        engine.set_market_price_resolver(_price)
        for name, value in self._account.items():
            setattr(made.desk.account, name, value)

    async def _ask(self, side: str, given: dict[str, Any]) -> tuple[list[str], Any]:
        """주문 하나를 내고 나간 것 전부의 글과 관측을 준다."""
        self._logs.lines.clear()
        seen = await self.made.publish(self.made.request(**{"side": side, **given}))
        lines = [*seen.trace(), *self._logs.lines]
        return [line.replace(seen.order_id, "<주문>") for line in lines], seen

    async def cell(
        self,
        flaws: list[Flaw],
        side: str,
        kind: str,
        *,
        again: bool = False,
        **over: Any,
    ) -> str:
        """그 흠들이 있는 주문의 글. ``again`` 이면 한 번 더 내어 알림을 센다."""
        self._reset()
        given = {"order_type": kind, **TYPES[kind], **over}
        for flaw in flaws:
            flaw.change(self.made)
            given |= flaw.order
        lines, seen = await self._ask(side, given)
        seen.assert_addressed()
        if again:
            _, seen = await self._ask(side, given)
            told = [n.title for n in seen.of(NotificationEvent)]
            lines.append(f"다시: {told}")
        return "\n".join(lines)


@asynccontextmanager
async def table(path: Path, world: str) -> AsyncIterator[Table]:
    """그 자리의 새 서비스들 위의 표."""
    async with bench(path) as made:
        await WORLDS[world](made)
        with _logged() as logs:
            yield Table(made, logs, 0.0 if world == "오래 열린 매수" else 3.0)


def _together(first: Flaw, second: Flaw) -> bool:
    """두 흠이 주문의 같은 칸을 다투지 않는다."""
    return not first.order.keys() & second.order.keys()


def _kind(flaws: list[Flaw]) -> str:
    """겹친 흠이 모두 드러나는 유형."""
    names = {name for flaw in flaws for name in flaw.order}
    if "stop_price" in names:
        return "stop_limit"
    asks_quote = any("시세의" in f.name or f.name == "닫힌 엔진" for f in flaws)
    return "market" if asks_quote and "price" not in names else "limit"


async def singles(at: Table, world: str) -> AsyncIterator[tuple[str, str]]:
    """흠 하나(와 흠 없는 주문)를 방향마다. 평소의 자리에서는 유형마다이기도 하다."""
    for flaw in [Flaw("흠 없음"), *FLAWS]:
        for side in SIDES:
            for kind in TYPES if world == PLAIN else (_kind([flaw]),):
                name = f"하나/{world}/{flaw.name}/{side}/{kind}"
                yield name, await at.cell([flaw], side, kind, again=True)


async def pairs(at: Table, world: str) -> AsyncIterator[tuple[str, str]]:
    """잇따른 두 흠. 같은 칸을 다투면 다투지 않는 다음 것과 겹친다."""
    for place, first in enumerate(FLAWS):
        nexts = [f for f in FLAWS[place + 1 :] if _together(first, f)]
        for second in nexts[:2]:
            both = [first, second]
            for side in SIDES:
                name = f"둘/{world}/{first.name} + {second.name}/{side}"
                yield name, await at.cell(both, side, _kind(both))


async def mixed(
    at: Table, world: str, count: int = MIXED
) -> AsyncIterator[tuple[str, str]]:
    """정해진 씨앗으로 고른 흠 여럿."""
    for number in range(count):
        dice = random.Random(f"{world}/{number}")
        chosen: list[Flaw] = []
        for place in sorted(dice.sample(range(len(FLAWS)), dice.randint(1, 5))):
            if all(_together(FLAWS[place], one) for one in chosen):
                chosen.append(FLAWS[place])
        side, kind = dice.choice(SIDES), dice.choice(list(TYPES))
        over = {"quantity": dice.choice((1.0, 7.0))}
        if kind != "market":
            over["price"] = dice.choice((LIMIT, LIMIT - 5.0))
        names = " + ".join(flaw.name for flaw in chosen)
        name = f"섞음/{world}/{number}/{names}/{side}/{kind}"
        yield name, await at.cell(chosen, side, kind, **over)


async def cells(path: Path, world: str, count: int = MIXED) -> dict[str, str]:
    """그 자리의 칸 전부의 글. 다른 자리의 ``하나`` 는 그 자리의 흠과 겹친 둘이다."""
    written: dict[str, str] = {}
    async with table(path, world) as at:
        async for name, text in singles(at, world):
            written[name] = text
        if world == PLAIN:
            async for name, text in pairs(at, world):
                written[name] = text
        async for name, text in mixed(at, world, count):
            written[name] = text
    return written


def grouped(written: dict[str, str]) -> list[dict[str, list[str]]]:
    """글이 같은 칸을 한 행으로 모은다."""
    rows: dict[str, list[str]] = {}
    for name, text in written.items():
        rows.setdefault(text, []).append(name)
    return [{"cells": names, "trace": text.split("\n")} for text, names in rows.items()]


def read(path: Path) -> dict[str, str]:
    """적어 둔 표를 칸마다의 글로 읽는다."""
    rows = json.loads(path.read_text(encoding="utf-8"))
    return {cell: "\n".join(row["trace"]) for row in rows for cell in row["cells"]}


async def _write(target: Path, count: int) -> None:
    written: dict[str, str] = {}
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        for number, world in enumerate(WORLDS):
            written |= await cells(Path(folder) / f"{number}.db", world, count)
    rows = [json.dumps(row, ensure_ascii=False) for row in grouped(written)]
    target.write_text("[\n" + ",\n".join(rows) + "\n]\n", encoding="utf-8")
    print(len(written), "칸", len(grouped(written)), "행")


if __name__ == "__main__":
    size = int(sys.argv[2]) if len(sys.argv) > 2 else MIXED
    asyncio.run(_write(Path(sys.argv[1]).resolve(), size))
