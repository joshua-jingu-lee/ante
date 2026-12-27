"""원화 계좌의 금액의 글과 합은 고치기 전과 같다 (#3920).

스펙: ``docs/specs/core/core.md`` 의 「금액의 표시」. ``DAEMON`` 과 ``CLI`` 는 고치기
전의 소스가 낸 글을 글자로 떠 둔 것이고, ``OLD_TEXTS`` 와 ``old_*`` 는 고치기 전의
형식 문자열과 산식의 사본이다. 합은 ``repr`` 로 견준다.
"""

from __future__ import annotations

import json
import math
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ante.core.database import Database
from ante.treasury.exceptions import (
    TreasuryDeallocateExceedsAvailableError,
    TreasuryInsufficientUnallocatedError,
)
from ante.treasury.treasury import TREASURY_SCHEMA
from tests.conftest import ManualClock
from tests.unit._account_day_totals import (
    Sale,
    add_account,
    ante,
    new_summary,
    old_summary,
    opened,
    seeded,
    sell,
)
from tests.unit._async_test_utils import asyncio_run_returning
from tests.unit._money_desk import (
    COMMANDS,
    NOW,
    WON,
    TelegramCommandReceiver,
    _snapshot_lines,
    _snapshot_list_lines,
    add_snapshot,
    cli_texts,
    daemon_texts,
    fill_text,
    report_text,
)

pytestmark = pytest.mark.parametrize("manual_clock", [NOW], indirect=True)

DAEMON = {
    "fill buy": (
        "봇 `bot-1`\n종목: `000001`\n매수 2.0주 @ 12원\n누적 3주 · 평단가 1,234,568원"
    ),
    "fill sell": (
        "봇 `bot-1`\n"
        "종목: `000001`\n"
        "매도 2.0주 @ 12원\n"
        "잔여 3주 · 평단가 0원\n"
        "실현 손익 +1,234원"
    ),
    "fill loss": (
        "봇 `bot-1`\n"
        "종목: `000001`\n"
        "매도 2.0주 @ 0원\n"
        "잔여 3주 · 평단가 12원\n"
        "실현 손익 -100원"
    ),
    "report gain": (
        "계좌 `acc`\n"
        "거래: 1건 (매수 0 / 매도 1)\n"
        "실현 손익: +1,250,000원\n"
        "보유 포지션: 0종목"
    ),
    "report loss": (
        "계좌 `acc`\n거래: 1건 (매수 0 / 매도 1)\n실현 손익: -100원\n보유 포지션: 0종목"
    ),
    "telegram": (
        "계좌 예수금: 10,001원\n"
        "매수 가능: 9,500원\n"
        "\n"
        "📉 Ante 관리 종목\n"
        "  매입: 2,000원 → 평가: 1,900원 (-100원)\n"
        "\n"
        "봇 할당: 1,000원 (1개)\n"
        "미할당: 9,000원"
    ),
    "approval": "미할당 잔액(9,000원) < 증액분(19,000원)",
    "refused limit": "insufficient_budget: need 10,076, available 1,000",
    "refused market": "insufficient_budget: need 10,075, available 1,000",
    "budget up": "미할당 잔액 부족: 필요 19,000, 가용 9,000",
    "budget down": (
        "예산 회수 실패: 회수 요청 1,000, 가용 예산 988 "
        "(treasury.deallocate: 가용 예산 초과 (요청=1,000, 가용=988, bot_id=bot-1))"
    ),
    "budget late": (
        "예산 할당 실패: bot_id=bot-1, amount=100.25 "
        "(treasury.allocate: 미할당 잔액 부족 (요청=100, 가용=2, bot_id=bot-1))"
    ),
    "allocate error": (
        "treasury.allocate: 미할당 잔액 부족 (요청=1,234,568, 가용=9,000, bot_id=bot-1)"
    ),
    "deallocate error": (
        "treasury.deallocate: 가용 예산 초과 (요청=1,234,568, 가용=1,000, bot_id=bot-1)"
    ),
    "log stopped": "봇 정지 예약 해제: bot-1 -- 1건, 12원, 유지 0건",
    "log expired": "만료 주문 예약 회수: 1건, 12원 (account=acc)",
    "audit": "balance=1,234,568",
    "description": "sell 000001 2.0 @ 12",
}

CLI = {
    "status": (
        "  계좌 잔고      :          10,001\n"
        "  매수 가능      :           9,500\n"
        "  총 평가액      :          12,346\n"
        "  총 손익        :               0\n"
        "  총 할당        :           1,000\n"
        "  총 예약        :               0\n"
        "  미할당         :           9,000\n"
        "  봇 수          :               1\n"
    ),
    "snapshot": (
        "일별 자산 스냅샷 (2026-07-14)\n"
        "  총 자산:            1,234,568원\n"
        "  Ante 관리:              1,900원 (매입: 2,000원)\n"
        "  미할당:                 9,000원\n"
        "  당일 손익:              -100원 (-1.25%)\n"
        "  미실현 손익:              +12원\n"
        "  보유 종목:    1개 봇\n"
    ),
    "snapshots": (
        "일별 자산 스냅샷 (2026-07-14 ~ 2026-07-14)\n"
        "            날짜            총 자산           당일 손익        수익률\n"
        "  --------------------------------------------------------\n"
        "    2026-07-14       1,234,568           -100     -1.25%\n"
    ),
    "value": (
        "  총 자산        :       1,234,568\n"
        "  당일 손익      :            -100\n"
        "  수익률         :         -0.0001\n"
        "  미실현 손익    :              12\n"
    ),
    "performance": (
        "전략 성과: alpha (s1)\n"
        "  총 거래           : 2\n"
        "  승률             : 50.0%\n"
        "  승리             : 1\n"
        "  패배             : 1\n"
        "  총 손익           : 1,135\n"
        "  순 손익           : 1,135\n"
        "  총 수수료          : 0\n"
        "  평균 수익          : 1,235\n"
        "  평균 손실          : 100\n"
        "  수익 팩터          : 12.35\n"
        "  MDD            : N/A (할당 예산 없음)\n"
        "  MDD 금액         : 100\n"
        "  샤프 비율          : N/A (거래 30건 미만)\n"
        "  활성 일수          : 1\n"
        "  첫 거래           : 2026-07-14 01:00:00+00:00\n"
        "  마지막 거래         : 2026-07-14 01:00:00+00:00\n"
    ),
    "allocate": "예산 할당 완료: acc-bot <- 12원\n",
    "deallocate": "예산 회수 완료: acc-bot -> 12원\n",
    "set balance": "계좌 잔고 설정 완료: acc 1,234,568\n",
    "set balance off": "계좌 잔고 설정 완료: acc 1,234,568\n",
    "allocate refused": (
        "Error: TREASURY_ALLOCATE_FAILED: "
        "예산 할당 실패: 미할당 자금 부족 또는 금액 오류 (요청: 12원)\n"
    ),
    "deallocate refused": (
        "Error: TREASURY_DEALLOCATE_FAILED: "
        "예산 회수 실패: 가용 예산 부족 (요청: 12원)\n"
    ),
}


async def test_the_texts_of_the_server_are_unchanged(
    tmp_path: Path, manual_clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    assert await daemon_texts(tmp_path / "ante.db", WON, caplog) == DAEMON


def test_the_texts_of_the_commands_are_unchanged(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    assert cli_texts(tmp_path, WON) == CLI


# ── 값마다의 글 ──

VALUES = [
    *(0.0, -0.0, 0.4, 0.5, -0.4, 1.5, 2.5, 999.5, 1234567.5, -1234567.0),
    *(1e15, 1e16, 10_000, -3, math.inf, -math.inf, math.nan),
]


def old_format_currency(value: float) -> str:
    if value >= 0:
        sign = "+"
    else:
        sign = "-"
        value = abs(value)
    return f"{sign}{value:,.0f}원"


def old_fill_buy(v: float) -> str:
    return (
        "봇 `bot-1`\n종목: `000001`\n"
        f"매수 2.0주 @ {v:,.0f}원"
        f"\n누적 3주 · 평단가 {v:,.0f}원"
    )


def old_fill_sell(v: float) -> str:
    pnl_sign = "+" if v >= 0 else ""
    return (
        "봇 `bot-1`\n종목: `000001`\n"
        f"매도 2.0주 @ {v:,.0f}원"
        f"\n잔여 3주 · 평단가 {v:,.0f}원"
        f"\n실현 손익 {pnl_sign}{v:,.0f}원"
    )


def old_report(v: float) -> str:
    return (
        "계좌 `acc`\n거래: 1건 (매수 0 / 매도 1)\n"
        f"실현 손익: {old_format_currency(v)}\n보유 포지션: 0종목"
    )


def old_telegram(v: float) -> str:
    sign, emoji = ("+", "📈") if v > 0 else ("", "📉" if v < 0 else "➖")
    held = (
        f"\n{emoji} Ante 관리 종목\n  매입: {v:,.0f}원 → "
        f"평가: {v:,.0f}원 ({sign}{v:,.0f}원)\n"
        if v > 0
        else ""
    )
    return (
        f"계좌 예수금: {v:,.0f}원\n매수 가능: {v:,.0f}원\n{held}"
        f"\n봇 할당: {v:,.0f}원 (1개)\n미할당: {v:,.0f}원"
    )


def old_snapshot(v: float) -> str:
    sign = "+" if v >= 0 else ""
    return "\n".join(
        [
            "일별 자산 스냅샷 (d)",
            f"  총 자산:      {v:>15,.0f}원",
            f"  Ante 관리:    {v:>15,.0f}원 (매입: {v:,.0f}원)",
            f"  미할당:       {v:>15,.0f}원",
            f"  당일 손익:    {sign}{v:>14,.0f}원 ({sign}0.00%)",
            f"  미실현 손익:  {v:>+15,.0f}원",
            "  보유 종목:    0개 봇",
        ]
    )


def old_snapshot_row(v: float) -> str:
    sign = "+" if v >= 0 else ""
    return f"  {'d':>12} {v:>15,.0f} {sign}{v:>14,.0f} {sign}{0.0:>9.2f}%"


def old_errors(v: float) -> str:
    return (
        "treasury.allocate: 미할당 잔액 부족 "
        f"(요청={v:,.0f}, 가용={v:,.0f}, bot_id=b)\n"
        "treasury.deallocate: 가용 예산 초과 "
        f"(요청={v:,.0f}, 가용={v:,.0f}, bot_id=b)"
    )


def old_status(v: float) -> str:
    names = (
        *("계좌 잔고      ", "매수 가능      ", "총 평가액      ", "총 손익        "),
        *("총 할당        ", "총 예약        ", "미할당         "),
    )
    return (
        "".join(f"  {name}: {v:>15,.0f}\n" for name in names)
        + f"  봇 수          : {1:>15d}\n"
    )


def old_value(v: float) -> str:
    return (
        f"  총 자산        : {v:>15,.0f}\n"
        f"  당일 손익      : {v:>15,.0f}\n"
        f"  수익률         : {0.0:>15.4f}\n"
        f"  미실현 손익    : {v:>15,.0f}\n"
    )


def old_performance(v: float) -> str:
    return "\n".join(
        [
            "전략 성과: alpha (s1)",
            f"  {'총 거래':15s}: 1",
            f"  {'승률':15s}: 0.0%",
            f"  {'승리':15s}: 1",
            f"  {'패배':15s}: 1",
            f"  {'총 손익':15s}: {v:,.0f}",
            f"  {'순 손익':15s}: {v:,.0f}",
            f"  {'총 수수료':15s}: {v:,.0f}",
            f"  {'평균 수익':15s}: {v:,.0f}",
            f"  {'평균 손실':15s}: {v:,.0f}",
            f"  {'수익 팩터':15s}: 0.00",
            f"  {'MDD':15s}: N/A (할당 예산 없음)",
            f"  {'MDD 금액':15s}: {v:,.0f}",
            f"  {'샤프 비율':15s}: N/A (거래 30건 미만)",
            f"  {'활성 일수':15s}: 1",
            "",
        ]
    )


_SNAPSHOT_KEYS = (
    "total_asset ante_eval_amount ante_purchase_amount unallocated daily_pnl "
    "unrealized_pnl"
).split()
_SUMMARY_KEYS = (
    "account_balance purchasable_amount total_evaluation total_profit_loss "
    "total_allocated total_reserved unallocated ante_purchase_amount "
    "ante_eval_amount ante_profit_loss"
).split()


def _snap(v: float) -> dict[str, Any]:
    return {"snapshot_date": "d", **dict.fromkeys(_SNAPSHOT_KEYS, v)}


def _summary(v: float) -> dict[str, Any]:
    return {"currency": "KRW", "bot_count": 1, **dict.fromkeys(_SUMMARY_KEYS, v)}


def _errors(v: float) -> str:
    return (
        f"{TreasuryInsufficientUnallocatedError('b', v, v, currency='KRW')}\n"
        f"{TreasuryDeallocateExceedsAvailableError('b', v, v, currency='KRW')}"
    )


def _metrics(v: float) -> dict[str, Any]:
    ones = dict.fromkeys(
        ("total_trades", "winning_trades", "losing_trades", "active_days"), 1
    )
    amounts = (
        "total_pnl net_pnl total_commission avg_profit avg_loss max_drawdown_amount"
    ).split()
    return {
        "currency": "KRW",
        "strategy_name": "alpha",
        "strategy_id": "s1",
        "metrics": {
            **ones,
            **dict.fromkeys(amounts, v),
            **{"win_rate": 0.0, "profit_factor": 0.0},
            **{"sharpe_ratio": None, "max_drawdown": None},
        },
    }


def _shown(tmp_path: Path, name: str, answer: dict[str, Any]) -> str:
    """질의의 결과를 바꿔 끼운 명령의 text."""
    module = COMMANDS[name][0]
    with patch(f"ante.cli.commands.{module}._run", asyncio_run_returning(answer)):
        result = ante(tmp_path, *COMMANDS[name], mode="text")
    assert result.exit_code == 0, result.output
    return result.stdout


OLD_TEXTS: dict[str, Callable[[float], str]] = {
    "fill buy": old_fill_buy,
    "fill sell": old_fill_sell,
    "report": old_report,
    "telegram": old_telegram,
    "snapshot": old_snapshot,
    "snapshot row": old_snapshot_row,
    "errors": old_errors,
    "status": old_status,
    "value": old_value,
    "performance": old_performance,
}


async def _new_text(name: str, v: float) -> str:
    match name:
        case "fill buy":
            return await fill_text(WON, "buy", v, v, 0.0)
        case "fill sell":
            return await fill_text(WON, "sell", v, v, v)
        case "report":
            return await report_text(WON, v)
        case "telegram":
            return TelegramCommandReceiver._render_account_balance(_summary(v))
        case "snapshot":
            return "\n".join(_snapshot_lines(_snap(v), "KRW"))
        case "snapshot row":
            return _snapshot_list_lines([_snap(v)], "KRW")[-1]
    assert name == "errors"
    return _errors(v)


@pytest.mark.parametrize(
    "name",
    [
        *("fill buy", "fill sell", "report", "telegram", "errors"),
        *("snapshot", "snapshot row"),
    ],
)
async def test_every_value_reads_as_before(
    name: str, manual_clock: ManualClock
) -> None:
    for value in VALUES:
        assert await _new_text(name, value) == OLD_TEXTS[name](value), value


@pytest.mark.parametrize("name", ["status", "value", "performance"])
def test_every_value_of_a_command_reads_as_before(
    name: str, tmp_path: Path, manual_clock: ManualClock
) -> None:
    for value in VALUES:
        answer = {
            "status": _summary(value),
            "value": {
                **dict.fromkeys(("total_value", "daily_pnl", "unrealized_pnl"), value),
                **{"daily_return": 0.0, "currency": "KRW", "accounts": []},
            },
            "performance": _metrics(value),
        }[name]
        assert _shown(tmp_path, name, answer) == OLD_TEXTS[name](value), value


# ── 합 ──

TRICKY = [0.1, 1e16, -1e16, 0.2, 3.3, -7.7, 1e-9, 123_456.789]
DOMESTIC = {"won-a": "test", "won-b": "kis-domestic", "won-c": "mock", "won-d": "test"}
"``won-d`` 에는 스냅샷이 없다."
DAYS = ("2026-07-10", "2026-07-13", "2026-07-14")


async def _seed(db: Database) -> None:
    for name, kind in DOMESTIC.items():
        await add_account(db, name, kind)
    picked = random.Random(3920)
    await db.execute_script(TREASURY_SCHEMA)
    for name in list(DOMESTIC)[:-1]:
        for day in DAYS:
            asset, pnl, open_pnl = (picked.choice(TRICKY) for _ in range(3))
            await add_snapshot(
                db,
                name,
                snapshot_date=day,
                total_asset=asset,
                daily_pnl=pnl,
                unrealized_pnl=open_pnl,
            )


def old_portfolio_value(rows: list[dict[str, Any]]) -> dict[str, float]:
    total_value = sum(float(v["total_value"]) for v in rows)
    daily_pnl = sum(float(v["daily_pnl"]) for v in rows)
    unrealized_pnl = sum(float(v["unrealized_pnl"]) for v in rows)
    return {
        "total_value": total_value,
        "daily_pnl": daily_pnl,
        "daily_return": daily_pnl / total_value if total_value else 0.0,
        "unrealized_pnl": unrealized_pnl,
    }


def old_portfolio_history(
    snapshots: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    by_date: dict[str, dict[str, Any]] = {}
    for rows in snapshots.values():
        for snapshot in rows:
            row = by_date.setdefault(
                snapshot["snapshot_date"],
                {
                    "date": snapshot["snapshot_date"],
                    "total_asset": 0.0,
                    "daily_pnl": 0.0,
                    "daily_return": 0.0,
                    "unrealized_pnl": 0.0,
                },
            )
            for key in ("total_asset", "daily_pnl", "unrealized_pnl"):
                row[key] = float(row[key]) + float(snapshot[key])
    for row in by_date.values():
        total, pnl = row["total_asset"], row["daily_pnl"]
        row["daily_return"] = pnl / total if total else 0.0
    return sorted(by_date.values(), key=lambda x: str(x["date"]))


def _read(where: Path, *args: str) -> Any:
    result = ante(where, *args)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)["data"]


def test_the_sums_of_the_portfolio_are_unchanged(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    where = seeded(tmp_path, _seed)
    stored = {
        name: _read(
            *(where, "treasury", "snapshot", "--account", name),
            *("--from", DAYS[0], "--to", DAYS[-1]),
        )
        for name in DOMESTIC
    }
    value = _read(where, "treasury", "portfolio", "value")
    assert [row["account_id"] for row in value["accounts"]] == list(DOMESTIC)
    assert [row["total_value"] for row in value["accounts"]] == [
        *(rows["snapshots"][-1]["total_asset"] for rows in list(stored.values())[:-1]),
        0.0,
    ]
    old = old_portfolio_value(value["accounts"])
    assert {k: repr(value[k]) for k in old} == {k: repr(v) for k, v in old.items()}
    history = _read(
        *(where, "treasury", "portfolio", "history"),
        *("--from", DAYS[0], "--to", DAYS[-1]),
    )["data"]
    before = old_portfolio_history({n: r["snapshots"] for n, r in stored.items()})
    assert len(history) == len(DAYS)
    assert [{k: repr(row[k]) for k in before[0]} for row in history] == [
        {k: repr(v) for k, v in row.items()} for row in before
    ]


async def test_the_sums_of_the_periods_are_unchanged(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    """더하는 차례가 달라지면 끝자리가 달라지는 값을 섞는다."""
    picked = random.Random(3920)
    names = list(DOMESTIC)
    async with opened(tmp_path / "ante.db") as db:
        for name, kind in DOMESTIC.items():
            await add_account(db, name, kind)
        await sell(
            db,
            [
                Sale(
                    f"2026-{picked.randint(1, 3):02d}-{picked.randint(1, 28):02d}"
                    f"T{picked.randint(0, 23):02d}:00:00+00:00",
                    picked.choice(names),
                    picked.choice([*TRICKY, None]),
                    bot_id=picked.choice(("bot-1", "bot-2")),
                )
                for _ in range(600)
            ],
        )
        await db.execute("UPDATE trades SET currency = NULL WHERE rowid % 5 = 0")
        for kind in ("daily", "weekly", "monthly"):
            for asked in ({}, {"account_id": "won-b"}, {"bot_id": "bot-1"}):
                old = await old_summary(db, kind, **asked)
                assert len(old) >= 3
                assert await new_summary(db, kind, **asked) == old, (kind, asked)
