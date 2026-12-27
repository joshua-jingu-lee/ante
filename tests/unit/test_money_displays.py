"""금액의 글과 합은 그 계좌의 시장의 통화를 따른다 (#3920).

스펙: ``docs/specs/core/core.md`` 의 「금액의 표시」. 원화의 글은
``test_money_unchanged`` 가 같은 틀로 잠근다. 여기는 달러 계좌, 통화가 어긋난 채 저장된
계좌, 통화가 섞인 계좌들이다. 자리의 목록은 ``contracts/test_currency_sites`` 의 것이다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from pathlib import Path
from typing import Any

import pytest

import ante.account.service as service_module
from ante.account.models import Account
from ante.account.presets import BROKER_PRESETS
from ante.bot.config import BotConfig
from ante.bot.manager import BotManager
from ante.broker.registry import BROKER_REGISTRY
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import NotificationEvent
from ante.rule.strategy_rules import PositionSizeRule
from ante.treasury.manager import TreasuryManager
from tests.conftest import ManualClock
from tests.unit._account_day import ACCT, BOT, ORDERS, STRATEGY, books, store
from tests.unit._account_day_orders import daemon
from tests.unit._account_day_totals import (
    Sale,
    ante,
    opened,
    seeded,
    sell,
)
from tests.unit._money_desk import (
    COMMANDS,
    DAY,
    DOLLAR,
    NOW,
    WON,
    add_snapshot,
    cli_texts,
    daemon_texts,
    ledger,
    server,
    wallet,
)
from tests.unit.contracts.test_currency_sites import SHOWN
from tests.unit.test_bot_account_status import SimpleStrategy
from tests.unit.test_money_unchanged import DAEMON as WON_TEXTS
from tests.unit.test_trade_currency import virtual_fill

pytestmark = pytest.mark.parametrize("manual_clock", [NOW], indirect=True)

# ── 달러 계좌 ──

DAEMON = {
    "fill buy": (
        "봇 `bot-1`\n종목: `000001`\n매수 2.0주 @ $12.34\n"
        "누적 3주 · 평단가 $1,234,567.89"
    ),
    "fill sell": (
        "봇 `bot-1`\n종목: `000001`\n매도 2.0주 @ $12.34\n"
        "잔여 3주 · 평단가 $0.12\n실현 손익 +$1,234.50"
    ),
    "fill loss": (
        "봇 `bot-1`\n종목: `000001`\n매도 2.0주 @ $0.12\n"
        "잔여 3주 · 평단가 $12.34\n실현 손익 -$99.99"
    ),
    "report gain": (
        "계좌 `acc`\n거래: 1건 (매수 0 / 매도 1)\n"
        "실현 손익: +$1,250,000.00\n보유 포지션: 0종목"
    ),
    "report loss": (
        "계좌 `acc`\n거래: 1건 (매수 0 / 매도 1)\n"
        "실현 손익: -$99.99\n보유 포지션: 0종목"
    ),
    "telegram": (
        "계좌 예수금: $10,000.75\n매수 가능: $9,500.50\n\n"
        "📉 Ante 관리 종목\n  매입: $2,000.25 → 평가: $1,900.50 (-$99.75)\n\n"
        "봇 할당: $1,000.25 (1개)\n미할당: $9,000.50"
    ),
    "approval": "미할당 잔액($9,000.50) < 증액분($19,000.25)",
    "refused limit": "insufficient_budget: need $10,075.50, available $1,000.25",
    "refused market": "insufficient_budget: need $10,075.00, available $1,000.25",
    "budget up": "미할당 잔액 부족: 필요 $19,000.25, 가용 $9,000.50",
    "budget down": (
        "예산 회수 실패: 회수 요청 $1,000.25, 가용 예산 $987.90 "
        "(treasury.deallocate: 가용 예산 초과 "
        "(요청=$1,000.25, 가용=$987.90, bot_id=bot-1))"
    ),
    "budget late": (
        "예산 할당 실패: bot_id=bot-1, amount=$100.25 "
        "(treasury.allocate: 미할당 잔액 부족 "
        "(요청=$100.25, 가용=$1.50, bot_id=bot-1))"
    ),
    "allocate error": (
        "treasury.allocate: 미할당 잔액 부족 "
        "(요청=$1,234,567.89, 가용=$9,000.50, bot_id=bot-1)"
    ),
    "deallocate error": (
        "treasury.deallocate: 가용 예산 초과 "
        "(요청=$1,234,567.89, 가용=$1,000.25, bot_id=bot-1)"
    ),
    "log stopped": "봇 정지 예약 해제: bot-1 -- 1건, $12.35, 유지 0건",
    "log expired": "만료 주문 예약 회수: 1건, $12.35 (account=acc)",
    "audit": "balance=$1,234,567.89",
    "description": "sell 000001 2.0 @ $12.35",
}
CLI = {
    "status": (
        "  계좌 잔고      :      $10,000.75\n"
        "  매수 가능      :       $9,500.50\n"
        "  총 평가액      :      $12,345.68\n"
        "  총 손익        :           $0.00\n"
        "  총 할당        :       $1,000.25\n"
        "  총 예약        :           $0.00\n"
        "  미할당         :       $9,000.50\n"
        "  봇 수          :               1\n"
    ),
    "snapshot": (
        "일별 자산 스냅샷 (2026-07-14)\n"
        "  총 자산:         $1,234,567.89\n"
        "  Ante 관리:           $1,900.50 (매입: $2,000.25)\n"
        "  미할당:              $9,000.50\n"
        "  당일 손익:            -$99.99 (-1.25%)\n"
        "  미실현 손익:           +$12.34\n"
        "  보유 종목:    1개 봇\n"
    ),
    "snapshots": (
        "일별 자산 스냅샷 (2026-07-14 ~ 2026-07-14)\n"
        "            날짜            총 자산           당일 손익        수익률\n"
        "  --------------------------------------------------------\n"
        "    2026-07-14   $1,234,567.89        -$99.99     -1.25%\n"
    ),
    "value": (
        "  총 자산        :   $1,234,567.89\n"
        "  당일 손익      :         -$99.99\n"
        "  수익률         :         -0.0001\n"
        "  미실현 손익    :          $12.34\n"
    ),
    "allocate": "예산 할당 완료: acc-bot <- $12.35\n",
    "deallocate": "예산 회수 완료: acc-bot -> $12.35\n",
    "set balance": "계좌 잔고 설정 완료: acc $1,234,567.89\n",
    "set balance off": "계좌 잔고 설정 완료: acc $1,234,567.89\n",
    "allocate refused": (
        "Error: TREASURY_ALLOCATE_FAILED: "
        "예산 할당 실패: 미할당 자금 부족 또는 금액 오류 (요청: $12.35)\n"
    ),
    "deallocate refused": (
        "Error: TREASURY_DEALLOCATE_FAILED: "
        "예산 회수 실패: 가용 예산 부족 (요청: $12.35)\n"
    ),
}
PERFORMANCE = {
    "총 손익": "$1,134.58",
    "순 손익": "$1,134.58",
    "총 수수료": "$0.00",
    "평균 수익": "$1,234.57",
    "평균 손실": "$99.99",
    "MDD 금액": "$99.99",
}


async def test_the_texts_of_the_server_in_dollars(
    tmp_path: Path, manual_clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    found = await daemon_texts(tmp_path / "ante.db", DOLLAR, caplog)
    assert found == DAEMON
    assert not any("원" in text for text in found.values())


def test_the_texts_of_the_commands_in_dollars(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    found = cli_texts(tmp_path, DOLLAR)
    lines = found.pop("performance").splitlines()
    shown = dict(line.strip().split(":", 1) for line in lines[1:])
    named = {k.strip(): v.strip() for k, v in shown.items()}
    assert {k: named[k] for k in PERFORMANCE} == PERFORMANCE
    assert found == CLI
    assert not any("원" in text for text in found.values())


def test_every_listed_site_has_a_text_here(manual_clock: ManualClock) -> None:
    """구조 테스트가 센 자리마다 그 글을 여기서 본다."""
    texts = {*DAEMON, *CLI, "performance", "mixed value"}
    named = {name for names in SHOWN.values() for name in names}
    assert named == texts


def test_an_amount_below_a_dollar_is_rounded_only_in_the_text(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    async def seed(db: Database) -> None:
        await store(db, DOLLAR)
        await db.execute(
            "INSERT INTO trades (trade_id, bot_id, strategy_id, symbol, side, "
            "quantity, price, status, timestamp, account_id, currency) VALUES "
            "('00000000-0000-4000-8000-000000000001', ?, ?, 'AAAA', 'buy', 1, 0.1234, "
            "'filled', ?, ?, 'USD')",
            (BOT, STRATEGY, NOW.isoformat(), ACCT),
        )

    [trade] = _read(seeded(tmp_path, seed), "trade", "list")["trades"]
    assert (trade["price"], trade["currency"]) == (0.1234, "USD")


# ── 켜진 서버의 응답 ──


def _json(where: Path, name: str) -> dict[str, Any]:
    result = ante(where, *COMMANDS[name])
    assert result.exit_code == 0, result.output
    return dict(json.loads(result.stdout)["data"])


BUDGET_KEYS = {"bot_id", "amount", "account_id"}
BALANCE_KEYS = {"account_id", "total_balance", "updated_at"}


@pytest.mark.parametrize("given", [WON, DOLLAR], ids=["won", "dollar"])
def test_the_commands_of_one_account_give_no_currency_in_json(
    tmp_path: Path, manual_clock: ManualClock, given: Account
) -> None:
    where = ledger(tmp_path, given)
    with server(where, running=True):
        for name in ("allocate", "deallocate"):
            assert set(_json(where, name)) == BUDGET_KEYS
        assert set(_json(where, "set balance")) == BALANCE_KEYS
        performance = _json(where, "performance")
        assert set(performance) == {"strategy_name", "strategy_id", "metrics"}
        assert "currency" not in performance["metrics"]
        assert _json(where, "status")["currency"] == given.currency
    with server(where, running=False):
        assert set(_json(where, "set balance")) == BALANCE_KEYS


@pytest.mark.parametrize("name", ["allocate", "deallocate", "set balance"])
def test_an_older_server_is_read_as_won(
    tmp_path: Path, manual_clock: ManualClock, name: str
) -> None:
    """응답에 통화가 없어도 끝난 일을 실패로 알리지 않는다."""

    def older(answer: dict[str, Any]) -> dict[str, Any]:
        assert answer["currency"] == "USD"
        return {k: v for k, v in answer.items() if k != "currency"}

    where = ledger(tmp_path, DOLLAR)
    with server(where, running=True, change=older):
        result = ante(where, *COMMANDS[name], mode="text")
    assert result.exit_code == 0
    assert (
        result.stdout
        == {
            "allocate": "예산 할당 완료: acc-bot <- 12원\n",
            "deallocate": "예산 회수 완료: acc-bot -> 12원\n",
            "set balance": "계좌 잔고 설정 완료: acc 1,234,568\n",
        }[name]
    )


# ── 통화의 출처 ──

TEMPORARY = "temp-us"
ACCOUNTS: dict[str, tuple[Account, str]] = {
    "domestic": (wallet("kis-domestic"), "KRW"),
    "domestic stored USD": (wallet("kis-domestic", "USD"), "KRW"),
    "domestic stored blank": (wallet("kis-domestic", ""), "KRW"),
    "domestic stored lower": (wallet("kis-domestic", "krw"), "KRW"),
    "test": (WON, "KRW"),
    "mock": (wallet("mock"), "KRW"),
    "mock dollar": (DOLLAR, "USD"),
    "old type": (wallet("old-broker", "USD", "US"), "USD"),
    "new real market": (wallet(TEMPORARY), "USD"),
}


async def _sources(where: Path, given: Account) -> dict[str, str]:
    """통화를 읽는 자리마다의 답."""
    path = where / "db" / "ante.db"
    async with books(path, given) as made:
        stored = made.account
        assert stored.currency == given.currency
        treasury = await TreasuryManager(made.db, EventBus()).create_treasury(stored)
        manager = BotManager(
            eventbus=EventBus(), db=made.db, account_service=made.accounts
        )
        await manager.initialize()
        try:
            bot = manager._register_supervised(
                BotConfig(bot_id=BOT, strategy_id=STRATEGY, account_id=ACCT),
                SimpleStrategy,
                None,  # type: ignore[arg-type]
                stored,
                None,
            )
            found = {
                "report": made.scheduler._currency,
                "treasury": treasury.get_summary()["currency"],
                "bot": bot.get_info()["currency"],
                "trade row": made.accounts.market(ACCT).currency,
            }
        finally:
            await manager.stop_all()
        for lane in ORDERS:
            found[lane] = (await made.judge(lane)).currency
            assert made.refused == []
        await treasury.set_account_balance(5.0)
        [state] = await made.db.fetch_all("SELECT currency FROM treasury_state")
        found["state"] = state["currency"]
    return found


@pytest.fixture
def temporary(monkeypatch: pytest.MonkeyPatch) -> None:
    """프리셋이 달러인 실제 시장의 타입을 임시로 끼운다."""
    monkeypatch.setitem(
        BROKER_PRESETS,
        TEMPORARY,
        dataclasses.replace(
            BROKER_PRESETS["kis-domestic"], exchange="US", currency="USD"
        ),
    )
    # 레지스트리에 없는 타입의 가상 계좌는 어떤 유형도 받지 않아 룰까지 못 간다
    for name in (TEMPORARY, ACCOUNTS["old type"][0].broker_type):
        monkeypatch.setitem(BROKER_REGISTRY, name, BROKER_REGISTRY["test"])


@pytest.mark.parametrize("name", ACCOUNTS)
async def test_every_source_gives_the_currency_of_the_market(
    tmp_path: Path, manual_clock: ManualClock, temporary: None, name: str
) -> None:
    given, currency = ACCOUNTS[name]
    (tmp_path / "db").mkdir()
    found = await _sources(tmp_path, given)
    places = "report treasury bot new modify state".split()
    assert found == dict.fromkeys([*places, "trade row"], currency)


@pytest.mark.parametrize("name", ACCOUNTS)
def test_the_commands_read_the_same_currency(
    tmp_path: Path, manual_clock: ManualClock, temporary: None, name: str
) -> None:
    given, currency = ACCOUNTS[name]
    where = ledger(tmp_path, given)
    assert _json(where, "status")["currency"] == currency
    value = _json(where, "value")
    assert value["currency"] == value["accounts"][0]["currency"] == currency
    text = ante(where, *COMMANDS["performance"], mode="text").stdout
    assert ("$1,134.58" in text) == (currency == "USD")
    assert ("  총 손익           : 1,135\n" in text) == (currency == "KRW")


async def test_a_mismatched_domestic_account_reads_in_won(
    tmp_path: Path, manual_clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    """달러로 저장된 국내 계좌의 글은 원화 계좌의 글과 같다."""
    given = wallet("kis-domestic", "USD")
    found = await daemon_texts(tmp_path / "ante.db", given, caplog)
    assert found == WON_TEXTS


def test_the_stored_currency_is_still_shown_by_the_account_commands(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    where = ledger(tmp_path, wallet("kis-domestic", "USD"))
    [listed] = _read(where, "account", "list")["accounts"]
    assert listed["currency"] == "USD"


async def test_a_bot_without_an_account_has_no_currency(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    async with opened(tmp_path / "ante.db") as db:
        manager = BotManager(eventbus=EventBus(), db=db)
        await manager.initialize()
        try:
            bot = manager._register_supervised(
                BotConfig(bot_id=BOT, strategy_id=STRATEGY, account_id=ACCT),
                SimpleStrategy,
                None,  # type: ignore[arg-type]
                None,
                None,
            )
            assert bot.get_info()["currency"] == ""
        finally:
            await manager.stop_all()


async def test_a_notice_in_won_has_the_warning_of_its_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manual_clock: ManualClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """통화를 읽지 못한 체결의 알림은 ``XXX`` 이고, 로그는 거래의 행의 것 하나다."""

    def broken(*_: Any) -> Any:
        raise RuntimeError("market cannot be read")

    seen: list[NotificationEvent] = []
    monkeypatch.setattr(service_module.AccountService, "market", broken)
    async with daemon(tmp_path / "a.db", monkeypatch, DOLLAR) as made:
        made.bus.subscribe(NotificationEvent, seen.append)
        with caplog.at_level(logging.WARNING):
            caplog.clear()
            assert await virtual_fill(made, ACCT, "US")
            await made.services.fill_outbox_publisher.catch_up_once()
        [row] = await made.services.db.fetch_all("SELECT currency FROM trades")
    assert row["currency"] == "XXX"
    [notice] = [e.message for e in seen if e.title.startswith("체결 완료")]
    assert "매수 3.0주 @ 200XXX" in notice
    assert "$" not in notice and "원" not in notice
    [warned] = [r.getMessage() for r in caplog.records if "시장" in r.getMessage()]
    assert warned == (
        f"계좌의 시장을 읽지 못해 거래를 XXXX와 XXX로 적는다: account={ACCT}"
    )


async def test_a_fill_of_an_unknown_account_is_said_once_by_the_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manual_clock: ManualClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """로그는 거래의 행의 것 하나다. 알림은 되풀이하지 않는다."""
    ghost = "ghost"
    async with daemon(tmp_path / "a.db", monkeypatch, WON) as made:
        with caplog.at_level(logging.WARNING, logger="ante.trade.market"):
            caplog.clear()
            assert await virtual_fill(made, ghost, "KRX")
            text = (
                f"계좌의 시장을 읽지 못해 거래를 XXXX와 XXX로 적는다: account={ghost}"
            )
            assert [m for m in caplog.messages if ghost in m] == [text]
            await made.services.fill_outbox_publisher.catch_up_once()
            assert [m for m in caplog.messages if "계좌의 시장" in m] == [text]


# ── 섞인 합 ──


def _named(given: Account, name: str) -> Account:
    return dataclasses.replace(given, account_id=name)


WONS = (_named(WON, "won-a"), _named(wallet("kis-domestic", "USD"), "won-b"))
DOLLARS = (_named(DOLLAR, "usd-a"), _named(DOLLAR, "usd-b"))
SUMMED = ("total_value", "daily_pnl", "daily_return", "unrealized_pnl")
HISTORY = ("treasury", "portfolio", "history", "--from", DAY, "--to", DAY)
VALUE = ("treasury", "portfolio", "value")
PERIODS = {
    "report daily": ("report", "performance"),
    "report monthly": ("report", "performance", "--period", "monthly"),
    "strategy daily": ("strategy", "summary", STRATEGY, "--period", "daily"),
    "strategy weekly": ("strategy", "summary", STRATEGY, "--period", "weekly"),
    "strategy monthly": ("strategy", "summary", STRATEGY, "--period", "monthly"),
}
LISTS = {"history": HISTORY, **PERIODS}


def _read(where: Path, *args: str) -> dict[str, Any]:
    result = ante(where, *args)
    assert result.exit_code == 0, result.output
    return dict(json.loads(result.stdout)["data"])


def _rows(where: Path, name: str) -> list[dict[str, Any]]:
    data = _read(where, *LISTS[name])
    [rows] = [v for v in data.values() if isinstance(v, list)]
    return rows


def _mixed(tmp_path: Path, name: str, *given: Account) -> Path:
    """계좌마다 스냅샷 하나와 그 통화의 매도 둘."""
    where = tmp_path / name
    where.mkdir()
    ledger(where, *given)

    async def paint() -> None:
        db = Database(str(where / "db" / "ante.db"))
        await db.connect()
        try:
            await db.execute(
                "UPDATE trades SET currency = 'USD' WHERE account_id LIKE 'usd-%'"
            )
        finally:
            await db.close()

    asyncio.run(paint())
    return where


def test_one_currency_is_summed(tmp_path: Path, manual_clock: ManualClock) -> None:
    for name, given, currency in (
        ("won", WONS, "KRW"),
        ("one", DOLLARS[:1], "USD"),
        ("two", DOLLARS, "USD"),
    ):
        where = _mixed(tmp_path, name, *given)
        value = _read(where, *VALUE)
        assert value["currency"] == currency
        assert [a["currency"] for a in value["accounts"]] == [currency] * len(given)
        assert value["total_value"] == sum([1_234_567.891] * len(given))
        assert value["daily_pnl"] == sum([-99.99] * len(given))
        for listed in LISTS:
            [row] = _rows(where, listed)
            assert row["currency"] == currency, listed


def test_two_currencies_are_never_summed(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    both = _mixed(tmp_path, "both", *WONS, *DOLLARS)
    value = _read(both, *VALUE)
    assert {k: value[k] for k in (*SUMMED, "currency")} == dict.fromkeys(
        (*SUMMED, "currency")
    )
    assert [(a["account_id"], a["currency"]) for a in value["accounts"]] == [
        *(("won-a", "KRW"), ("won-b", "KRW")),
        *(("usd-a", "USD"), ("usd-b", "USD")),
    ]
    assert {a["total_value"] for a in value["accounts"]} == {1_234_567.891}
    won = _mixed(tmp_path, "won", *WONS)
    dollar = _mixed(tmp_path, "dollar", *DOLLARS)
    for name in LISTS:
        assert _rows(both, name) == [*_rows(won, name), *_rows(dollar, name)], name


def test_the_text_of_two_currencies(tmp_path: Path, manual_clock: ManualClock) -> None:
    where = _mixed(tmp_path, "both", WONS[0], DOLLARS[0])
    shown = ante(where, *VALUE, mode="text")
    assert (shown.exit_code, shown.stdout) == (
        0,
        "통화가 다른 계좌가 있어 합을 내지 않습니다.\n"
        "  account_id |     currency |  total_value |    daily_pnl | unrealized_pnl\n"
        "--------------------------------------------------------------------------\n"
        "       won-a |          KRW |   1,234,568원 |        -100원 |          12원\n"
        "       usd-a |          USD | $1,234,567.89 |      -$99.99 |       $12.34\n",
    )
    for name, args in LISTS.items():
        shown = ante(where, *args, mode="text").stdout
        assert "$" not in shown and "원" not in shown, name
        lines = shown.splitlines()
        assert lines[0].split(" | ")[-1].strip() == "currency", name
        assert [line.split(" | ")[-1].strip() for line in lines[2:]] == ["KRW", "USD"]


def test_the_currency_column_is_not_shown_for_won(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    where = _mixed(tmp_path, "won", *WONS)
    for name, args in LISTS.items():
        assert "currency" not in ante(where, *args, mode="text").stdout, name


def test_no_account_is_zero_won(tmp_path: Path, manual_clock: ManualClock) -> None:
    async def nothing(db: Database) -> None:
        return None

    value = _read(seeded(tmp_path, nothing), *VALUE)
    assert [value[k] for k in SUMMED] == [0.0] * 4
    assert (value["currency"], value["accounts"]) == ("KRW", [])


def test_an_account_without_a_snapshot_keeps_its_currency(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    async def seed(db: Database) -> None:
        for one in (WONS[0], DOLLARS[0]):
            await store(db, one)
            await TreasuryManager(db, EventBus()).create_treasury(one)
        await add_snapshot(db, "usd-a", snapshot_date="2026-07-10")

    where = seeded(tmp_path, seed)
    value = _read(where, *VALUE)
    assert [a["currency"] for a in value["accounts"]] == ["KRW", "USD"]
    assert value["total_value"] is None
    [row] = _read(where, *HISTORY[:3], "--from", "2026-07-01")["data"]
    assert (row["date"], row["currency"]) == ("2026-07-10", "USD")


def test_old_rows_and_deleted_accounts_keep_their_currency(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    """통화가 ``NULL`` 인 행은 원화이고, 삭제한 달러 계좌의 거래는 달러다."""

    async def seed(db: Database) -> None:
        for one in (WONS[0], DOLLARS[0]):
            await store(db, one)
        at = f"{DAY}T01:00:00+00:00"
        await sell(db, [Sale(at, "won-a", 5.0), Sale(at, "won-a", 7.0)])
        await sell(db, [Sale(at, "usd-a", 1.5)])
        await db.execute("UPDATE trades SET currency = NULL WHERE rowid = 1")
        await db.execute("UPDATE trades SET currency = 'USD' WHERE rowid = 3")
        await db.execute(
            "UPDATE accounts SET status = 'deleted' WHERE account_id = 'usd-a'"
        )

    where = seeded(tmp_path, seed)
    rows = _read(where, *PERIODS["report daily"])["summaries"]
    assert [(r["currency"], r["realized_pnl"], r["trade_count"]) for r in rows] == [
        ("KRW", 12.0, 2),
        ("USD", 1.5, 1),
    ]


def test_a_blank_currency_is_not_counted_as_won(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    """원화로 세는 것은 ``NULL`` 뿐이다. 빈 글은 제 행이다."""
    at = f"{DAY}T01:00:00+00:00"

    async def seed(db: Database) -> None:
        await store(db, WONS[0])
        await sell(db, [Sale(at, "won-a", 5.0), Sale(at, "won-a", 7.0)])
        await db.execute("UPDATE trades SET currency = '' WHERE rowid = 1")

    where = seeded(tmp_path, seed)
    for name in ("report daily", "report monthly"):
        found = [(r["currency"], r["realized_pnl"]) for r in _rows(where, name)]
        assert found == [("", 5.0), ("KRW", 7.0)], name


def test_an_old_trade_of_a_dollar_account_stays_in_the_won_row(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    """거래에 ``KRW`` 로 적힌 옛 행은 계좌가 달러여도 원화의 행에 든다."""
    at = f"{DAY}T01:00:00+00:00"

    async def seed(db: Database) -> None:
        for one in (WONS[0], DOLLARS[0]):
            await store(db, one)
        await sell(db, [Sale(at, "won-a", 5.0), Sale(at, "usd-a", 1.5)])
        await sell(db, [Sale(at, "usd-a", 2.5)])
        await db.execute("UPDATE trades SET currency = 'USD' WHERE rowid = 3")

    rows = _rows(seeded(tmp_path, seed), "report daily")
    assert [(r["currency"], r["realized_pnl"]) for r in rows] == [
        ("KRW", 6.5),
        ("USD", 2.5),
    ]


# ── 규칙 밖의 자리 ──


async def test_the_reason_of_a_rule_has_no_unit(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    """룰의 거부의 사유는 달러 계좌에서도 단위 없는 소수 둘째 자리다."""
    async with books(tmp_path / "a.db", DOLLAR) as made:
        made.engine.add_account_rule(
            PositionSizeRule("size", {"max_position_percent": 0.00001})
        )
        await made.judge("new")
        [reason] = made.refused
    assert "100.00 > " in reason
    assert "$" not in reason and "원" not in reason


def test_the_text_of_the_trades_has_no_unit(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    where = _mixed(tmp_path, "dollar", DOLLARS[0])
    assert {t["currency"] for t in _read(where, "trade", "list")["trades"]} == {"USD"}
    shown = ante(where, "trade", "list", mode="text").stdout
    assert "1000.0" in shown and "$" not in shown and "원" not in shown


def test_the_tables_of_the_treasury_have_no_unit(
    tmp_path: Path, manual_clock: ManualClock
) -> None:
    where = ledger(tmp_path, DOLLAR)
    for name in ("budgets", "transactions"):
        shown = ante(where, "treasury", name, mode="text").stdout
        assert "1000.25" in shown and "$" not in shown and "원" not in shown
