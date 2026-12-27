"""매수의 총 노출의 판정이 온전한 동기화의 짝과 기한을 따른다 (#3955).

자금, 규칙 엔진, 국내 어댑터가 실제이고 증권사의 HTTP와 시계만 가짜다. 격자의 칸은
한 테스트의 안에서 돌고, 칸마다 고치기 전의 판정과 견준다.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.rule.base import RuleAction, RuleContext, RuleResult
from ante.rule.global_rules import TotalExposureLimitRule
from ante.treasury.treasury import Treasury
from tests.unit._exposure_rig import (
    BY_ACCOUNT,
    BY_STRATEGY,
    INTERVAL,
    LIMIT_BUY,
    MARKET_BUY,
    MIDWAY,
    MODIFY,
    NO_BALANCE,
    NO_HOLDINGS,
    OFF,
    ORDER_CELLS,
    ORDERS,
    PAIRED,
    SCOPES,
    SELL,
    SEQUENCES,
    TABLE,
    UNFINISHED,
    UNPUBLISHED,
    UNSAVED,
    WHOLE,
    Cell,
    Row,
    Verdict,
    digest,
    fingerprint,
    judge,
    judge_before,
    opened,
    order_row,
    sequence_row,
    show,
    sync,
    use_rule,
    written,
)
from tests.unit._snapshot_rig import hold
from tests.unit._stop_limit_rig import ACCOUNT, Desk

REASON = "Total exposure cannot be judged: "
FRESH, MIXED, MID_SYNC, OVERDUE = "온전함", "섞임", "도는 중", "기한이 지남"


@pytest.fixture
async def desk(tmp_path: Path) -> AsyncIterator[Desk]:
    async with opened(tmp_path / "ledger.db") as made:
        use_rule(made.engine, BY_ACCOUNT)
        yield made


def moment(cell: Cell, time: int) -> str:
    """그 칸의 그 때가 표의 어느 행인가. 처음의 온전한 동기화가 0초다."""
    sequence, _ = cell
    done = sequence[:-1] if time == MIDWAY else sequence
    paired = max((n for n, o in enumerate(done, 1) if o in PAIRED), default=0)
    since = INTERVAL * (len(sequence) - paired) + max(time, 0)
    if since > 2 * INTERVAL:
        return OVERDUE
    if time == MIDWAY:
        return MID_SYNC
    return MIXED if any(o != NO_BALANCE for o in sequence[paired:]) else FRESH


def change(was: Verdict, now: Verdict) -> str:
    """바뀐 꼴. 같으면 빈 글이다."""
    if was == now:
        return ""
    if was.passed != now.passed:
        return "열림" if now.passed else "막힘"
    if was.notices and not now.notices:
        return "사유와 알림"
    return "사유"


COUNTS = Counter(
    {
        (FRESH, ""): 7108,
        (MIXED, ""): 2824,
        (MIXED, "막힘"): 192,
        (MIXED, "사유"): 56,
        (MID_SYNC, ""): 2430,
        (MID_SYNC, "막힘"): 168,
        (MID_SYNC, "사유"): 42,
        (OVERDUE, "막힘"): 8914,
        (OVERDUE, "사유와 알림"): 5806,
    }
)
"때의 종류와 바뀐 꼴마다의 칸의 수."


class _Both:
    """같은 때에 고치기 전의 판정과 지금의 판정을 함께 낸다."""

    def __init__(self) -> None:
        self.now: dict[Any, Verdict] = {}
        self._order: list[Verdict] = []

    async def __call__(self, desk: Desk, order: str = LIMIT_BUY) -> Verdict:
        self._order.append(await judge(desk, order))
        return await judge_before(desk, order)

    def pair(self, row: Row) -> Row:
        """지금의 판정들을 같은 열쇠로."""
        taken = dict(zip(row.verdicts, self._order, strict=True))
        self._order = []
        return Row("", taken)


async def test_no_refusal_became_a_pass_in_any_sequence(desk: Desk) -> None:
    """결과의 열과 모습의 격자: 바뀐 칸은 모두 표의 행의 때이고 막는 쪽이다."""
    both = _Both()
    before, counted = [], Counter[tuple[str, str]]()
    for cell in SEQUENCES:
        was = await sequence_row(desk, cell, both)
        now = both.pair(was)
        before.append(was)
        for time, old in was.verdicts.items():
            new, at = now.verdicts[time], moment(cell, time)
            if at == OVERDUE:
                assert not new.passed and new.reason.startswith(REASON), (cell, time)
                assert new.notices == ()
            counted[at, change(old, new)] += 1
    assert [row.letters for row in before] == written(TABLE, "sequences")
    assert digest(before) == fingerprint(TABLE, "sequences_digest")
    assert not [key for key in counted if key[1] == "열림"]
    assert {key for key in counted if key[0] == FRESH} == {(FRESH, "")}
    assert {what for at, what in counted if at in (MIXED, MID_SYNC)} == {
        "",
        "막힘",
        "사유",
    }
    assert {what for at, what in counted if at == OVERDUE} == {"막힘", "사유와 알림"}
    assert counted == COUNTS


async def test_only_the_buys_under_the_rule_changed(desk: Desk) -> None:
    """때와 룰의 자리와 주문의 곱: 매도와 정정과 룰을 끈 매수는 글자까지 같다."""
    both = _Both()
    before, changed = [], Counter[tuple[str, str, str]]()
    for cell in ORDER_CELLS:
        was = await order_row(desk, cell, both)
        now = both.pair(was)
        before.append(was)
        for key, old in was.verdicts.items():
            time, scope, order = key
            what = change(old, now.verdicts[key])
            if not what:
                continue
            assert order in (LIMIT_BUY, MARKET_BUY) and scope != OFF, (cell, key)
            assert what != "열림" and moment(cell, time) != FRESH, (cell, key)
            changed[scope, order, what] += 1
    assert [row.letters for row in before] == written(TABLE, "orders")
    assert digest(before) == fingerprint(TABLE, "orders_digest")
    assert {(scope, order) for scope, order, _ in changed} == {
        (scope, order) for scope in SCOPES[:2] for order in ORDERS[:2]
    }
    for what in ("막힘", "사유", "사유와 알림"):
        assert (
            len(
                {
                    changed[scope, order, what]
                    for scope in (BY_ACCOUNT, BY_STRATEGY)
                    for order in (LIMIT_BUY, MARKET_BUY)
                }
            )
            == 1
        )


async def _whole_then(desk: Desk, *outcomes: str, **after: float) -> None:
    await show(desk, 4, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, WHOLE)
    given = {"outside": 4.0, "price": 1000.0, "quantity": 10.0, "total": 10_000_000.0}
    await show(desk, **{**given, **after})
    for outcome in outcomes:
        desk.hand.advance(INTERVAL)  # type: ignore[attr-defined]
        await sync(desk, outcome)


@pytest.mark.parametrize("outcome", [UNSAVED, UNPUBLISHED])
async def test_a_failure_after_the_pair_does_not_block(
    desk: Desk, outcome: str
) -> None:
    """외부 평가액을 적은 뒤의 저장이나 발행의 실패가 되풀이돼도 매수가 나간다."""
    await _whole_then(desk, *[outcome] * 4)
    desk.hand.advance(2 * INTERVAL)  # type: ignore[attr-defined]
    assert (await judge(desk)).passed
    desk.hand.advance(1)  # type: ignore[attr-defined]
    assert (await judge(desk)).reason.startswith(REASON)


async def test_whole_syncs_in_a_row_never_block(desk: Desk) -> None:
    """온전한 동기화가 이어지면 도는 중에도 주기의 끝에도 매수가 나간다."""
    await _whole_then(desk)
    for _ in range(12):
        desk.hand.advance(INTERVAL)  # type: ignore[attr-defined]
        assert (await judge(desk)).passed

        async def midway() -> None:
            assert (await judge(desk)).passed

        await sync(desk, WHOLE, midway)
        assert (await judge(desk)).passed


async def test_one_whole_sync_opens_again(desk: Desk) -> None:
    await _whole_then(desk, NO_HOLDINGS, NO_HOLDINGS, NO_BALANCE)
    assert (await judge(desk)).reason.startswith(REASON)
    assert (await judge(desk, SELL)).passed
    desk.hand.advance(INTERVAL)  # type: ignore[attr-defined]
    await sync(desk, WHOLE)
    assert (await judge(desk)).passed


async def test_the_deadline_starts_when_the_sync_started(desk: Desk) -> None:
    """동기화가 오래 걸리면 끝난 때가 아니라 시작한 때부터 잰다."""
    await _whole_then(desk)

    async def slow() -> None:
        desk.hand.advance(200)  # type: ignore[attr-defined]

    await sync(desk, WHOLE, slow)
    desk.hand.advance(2 * INTERVAL - 200)  # type: ignore[attr-defined]
    assert (await judge(desk)).passed
    desk.hand.advance(1)  # type: ignore[attr-defined]
    assert (await judge(desk)).reason.startswith(REASON)


async def test_a_sync_near_half_the_interval_can_pass_the_deadline(desk: Desk) -> None:
    """한계: 성공이 이어져도 동기화가 느리면 기한이 잠깐 지난다. 막는 쪽이다."""
    await _whole_then(desk)

    async def slow() -> None:
        desk.hand.advance(160)  # type: ignore[attr-defined]
        verdicts.append(await judge(desk))

    verdicts: list[Verdict] = []
    for _ in range(3):
        await sync(desk, WHOLE, slow)
        desk.hand.advance(INTERVAL)  # type: ignore[attr-defined]
    assert [v.passed for v in verdicts] == [True, False, False]
    assert (await judge(desk)).passed


async def test_one_failed_request_can_block_until_the_next_sync_ends(
    desk: Desk,
) -> None:
    """한계: 요청 하나의 실패도 다음 동기화가 끝날 때까지 매수를 막을 수 있다."""
    await _whole_then(desk, NO_HOLDINGS)
    assert (await judge(desk)).passed
    desk.hand.advance(INTERVAL)  # type: ignore[attr-defined]
    middle: list[Verdict] = []

    async def slow() -> None:
        desk.hand.advance(5)  # type: ignore[attr-defined]
        middle.append(await judge(desk))

    await sync(desk, WHOLE, slow)
    assert [v.passed for v in middle] == [False]
    assert (await judge(desk)).passed


async def test_a_buy_modify_skips_on_no_total_even_when_it_cannot_be_judged(
    desk: Desk,
) -> None:
    """판정할 수 없는 실전 계좌의 매수의 정정은 요약의 값으로 평가한다."""
    for total, passed in ((0.0, True), (-1.0, True), (10_000_000.0, False)):
        await _whole_then(desk, quantity=20.0, total=total)
        await sync(desk, WHOLE)
        desk.hand.advance(2 * INTERVAL + 1)  # type: ignore[attr-defined]
        assert (await judge(desk)).reason.startswith(REASON)
        found = await judge(desk, MODIFY)
        assert found.passed is passed
        assert found == await judge_before(desk, MODIFY)


async def test_both_sides_moving_can_hide_exposure_until_the_deadline(
    desk: Desk,
) -> None:
    """한계: 외부 보유와 봇의 보유가 함께 바뀌면 작게 셈될 수 있고 기한에서 끝난다."""
    await _whole_then(desk, NO_HOLDINGS, outside=0.0, quantity=15.0)
    held = 15_000.0
    found = desk.treasury.get_exposure_inputs()
    assert found.total_exposure == held - 4_000.0
    assert (await judge(desk)).passed and (await judge_before(desk)).passed
    desk.hand.advance(INTERVAL)  # type: ignore[attr-defined]
    assert (await judge(desk)).passed
    desk.hand.advance(1)  # type: ignore[attr-defined]
    assert not (await judge(desk)).passed
    assert (await judge_before(desk)).passed


async def test_restarting_the_loop_keeps_the_pair(desk: Desk) -> None:
    """``stop_sync`` 와 ``start_sync`` 는 짝을 지우지도 때를 늘리지도 않는다."""
    await _whole_then(desk)
    desk.hand.advance(2 * INTERVAL)  # type: ignore[attr-defined]
    desk.exchange.refuse = NO_BALANCE  # type: ignore[attr-defined]
    await desk.treasury.stop_sync()
    desk.treasury.start_sync(desk.broker, desk.positions, INTERVAL)
    await desk.treasury.stop_sync()
    assert (await judge(desk)).passed
    desk.hand.advance(1)  # type: ignore[attr-defined]
    assert not (await judge(desk)).passed


@pytest.mark.parametrize("interval", [None, 0, -1, float("nan"), float("inf"), True])
async def test_an_unusable_interval_cannot_be_judged(
    desk: Desk, interval: object
) -> None:
    await _whole_then(desk)
    desk.treasury._sync_interval_seconds = interval
    assert (await judge(desk)).reason.startswith(REASON)
    assert (await judge(desk, SELL)).passed


@pytest.mark.parametrize("name", ["_eval_amount", "_total_evaluation"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
async def test_amounts_that_are_not_finite_cannot_be_judged(
    desk: Desk, name: str, value: float
) -> None:
    await _whole_then(desk)
    setattr(desk.treasury, name, value)
    assert (await judge(desk)).reason.startswith(REASON)


async def test_an_exception_from_the_inputs_is_a_refusal(desk: Desk) -> None:
    await _whole_then(desk)

    def broken() -> Any:
        raise RuntimeError("fake")

    treasury: Any = desk.treasury
    treasury.get_exposure_inputs = broken
    try:
        refused = await judge(desk)
        assert refused.reason == "OrderRequest preflight error (see logs)"
        assert (await judge(desk, SELL)).passed
        assert (await judge(desk, MODIFY)).passed
    finally:
        del treasury.get_exposure_inputs


def test_the_rule_refuses_before_looking_at_the_total() -> None:
    """총 자산이 0이어도 판정할 수 없으면 거부하고, 조치는 로그뿐이다."""
    rule = TotalExposureLimitRule("exposure", {"type": "total_exposure_limit"})
    given = {"account_id": ACCOUNT, "exposure_unavailable": "까닭"}
    found = rule.evaluate(RuleContext(side="buy", **given))  # type: ignore[arg-type]
    assert (found.result, found.action) == (RuleResult.REJECT, RuleAction.LOG)
    assert found.message.startswith(REASON + "까닭")
    sold = rule.evaluate(RuleContext(side="sell", **given))  # type: ignore[arg-type]
    assert sold.result is RuleResult.PASS


# ── 재기동 ──


@pytest.mark.parametrize("last", [WHOLE, NO_HOLDINGS, UNFINISHED])
async def test_a_restart_waits_for_the_first_whole_sync(desk: Desk, last: str) -> None:
    """저장된 값의 때를 믿지 않는다. 앞의 동기화가 1분 전이어도 같다."""
    await _whole_then(desk, last)
    desk.hand.advance(60)  # type: ignore[attr-defined]
    again: Desk = await desk.hands.reboot()  # type: ignore[attr-defined]
    use_rule(again.engine, BY_ACCOUNT)
    again.treasury._sync_interval_seconds = INTERVAL
    assert again.treasury.get_summary()["eval_amount"] == 14_000.0
    again.hand = desk.hand  # type: ignore[attr-defined]
    for failing in (None, NO_BALANCE, NO_HOLDINGS):
        if failing is not None:
            await sync(again, failing)
        assert (await judge(again)).reason.startswith(REASON)
        assert (await judge(again, SELL)).passed
        assert (await judge(again, MODIFY)).passed
    await sync(again, WHOLE)
    assert (await judge(again)).passed
    assert again.treasury.get_exposure_inputs() == (10_000.0, 10_000_000.0, "")


# ── 가상 계좌 ──


@pytest.mark.parametrize(
    ("total", "external"), [(0.0, 0.0), (10_000_000.0, 0.0), (10_000_000.0, 4_000.0)]
)
async def test_a_virtual_account_is_judged_as_before(
    desk: Desk, total: float, external: float
) -> None:
    """총 자산이 0인 계좌와 옛 DB의 값이 남은 계좌. 기한도 짝도 없다."""
    await hold(desk, "bot-a", "005930", 15.0)
    await desk.db.execute(
        "UPDATE treasury_state SET total_evaluation = ?, eval_amount = 20000,"
        " external_eval_amount = ?",
        (total, external),
    )
    virtual = Treasury(
        desk.db, desk.bus, account_id=ACCOUNT, trading_mode=TradingMode.VIRTUAL
    )
    await virtual.load_from_db()
    desk.engine._treasury = virtual
    live, desk.treasury = desk.treasury, virtual
    try:
        for number in range(6):
            for order in ORDERS:
                assert await judge(desk, order) == await judge_before(desk, order)
            assert (await judge(desk)).passed is (total == 0.0)
            desk.hand.advance(5 * INTERVAL)  # type: ignore[attr-defined]
            if number >= 2:
                await virtual._do_sync_virtual(desk.positions)
    finally:
        desk.treasury = live
