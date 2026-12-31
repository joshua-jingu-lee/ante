"""e2e의 공통 판정(#3776): 로그의 해석과 기대, 자금과 원장의 등식, 틀의 구조."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import io
import itertools
import json
import logging
import shutil
import sqlite3
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from ante.bot.exceptions import BotNotFoundError, BotStateConflict
from ante.core.database import Database
from ante.core.log.setup import setup_logging
from ante.eventbus.bus import EventBus
from ante.trade.fill_outbox import FillOutbox, make_fill_dedup_key
from ante.trade.order_tracker import OPEN_STATUSES, TERMINAL_STATUSES, OrderTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.treasury.treasury import Treasury
from tests.e2e import harness, judges
from tests.e2e.harness import DaemonHarness
from tests.e2e.judges import (
    Finding,
    GapExpectation,
    LogExpectation,
    LogSegment,
    judge_ledger,
    judge_log,
    parse_log,
)

pytest_plugins = ["pytester"]

REPO_ROOT = Path(__file__).resolve().parents[2]
E2E_DIR = REPO_ROOT / "tests" / "e2e"

AT = "2026-12-23 08:03:44,705"
READY = f"{AT} [INFO] __main__: {judges.READY_MESSAGE} — 종료 시그널 대기 중"
STOPPED = f"{AT} [INFO] __main__: {judges.STOPPED_MESSAGE}"
TRACEBACK = """Traceback (most recent call last):
  File "x.py", line 1, in f
ValueError: y"""
CONFLICT = """Traceback (most recent call last):
  File "x.py", line 1, in f
ante.bot.exceptions.BotStateConflict: y"""
CHAINED = f"""{TRACEBACK}

During handling of the above exception, another exception occurred:

{TRACEBACK}

The above exception was the direct cause of the following exception:

{TRACEBACK}"""
GROUP = """  + Exception Group Traceback (most recent call last):
  |   File "x.py", line 1, in f
  | ExceptionGroup: two (1 sub-exception)
  +-+---------------- 1 ----------------
    | Traceback (most recent call last):
    |   File "x.py", line 2, in g
    | ValueError: y
    +------------------------------------"""


def _line(level: str, message: str, logger: str = "ante.a") -> str:
    return f"{AT} [{level}] {logger}: {message}"


def _log(*lines: str) -> str:
    return "\n".join([READY, *lines, STOPPED]) + "\n"


def _judged(*lines: str, expect: tuple[LogExpectation, ...] = ()) -> list[Finding]:
    return judge_log([LogSegment(_log(*lines), ready=True)], expect)


def _rules(findings: list[Finding]) -> list[str]:
    return [f.rule for f in findings]


class TestLogViolations:
    @pytest.mark.parametrize(
        ("lines", "source"),
        [
            ([_line("ERROR", "x")], "ERROR ante.a | 트레이스백 없음"),
            ([_line("CRITICAL", "x")], "CRITICAL ante.a | 트레이스백 없음"),
            (
                [_line("ERROR", "x"), TRACEBACK],
                "ERROR ante.a | 트레이스백 ValueError | x",
            ),
            (
                [_line("WARNING", "x"), TRACEBACK],
                "WARNING ante.a | 트레이스백 ValueError | x",
            ),
            (
                [_line("DEBUG", "x"), TRACEBACK],
                "DEBUG ante.a | 트레이스백 ValueError | x",
            ),
            (
                [_line("WARNING", "x"), GROUP],
                "WARNING ante.a | 트레이스백 ExceptionGroup | x",
            ),
            (
                [_line("INFO", "x"), "Exception in thread T-1:", TRACEBACK],
                "INFO ante.a | 트레이스백 ValueError | x",
            ),
        ],
        ids=[
            "error",
            "critical",
            "error-traceback",
            "warning-traceback",
            "debug-traceback",
            "exception-group",
            "outside-logging",
        ],
    )
    def test_violation(self, lines: list[str], source: str) -> None:
        (finding,) = _judged(*lines)
        assert (finding.rule, finding.key) == ("LOG", "기동 1")
        assert finding.detail.startswith(source)

    @pytest.mark.parametrize("trace", [TRACEBACK, GROUP], ids=["plain", "group"])
    def test_traceback_before_the_first_record(self, trace: str) -> None:
        segment = LogSegment(trace + "\n" + _log(), ready=True)
        (finding,) = judge_log([segment])
        assert finding.detail.startswith("- - | 트레이스백 ")
        assert "트레이스백 없음" not in finding.detail

    @pytest.mark.parametrize(
        "lines",
        [
            [],
            [_line("INFO", "[ERROR] ante.b: 문구 안의 수준")],
            [_line("WARNING", "x"), "이어지는 줄 [ERROR]"],
            [_line("INFO", "x"), f"앞말 {AT} [ERROR] ante.b: 줄의 처음이 아니다"],
        ],
        ids=["clean", "level-in-message", "continuation", "head-inside-a-line"],
    )
    def test_not_a_violation(self, lines: list[str]) -> None:
        assert _judged(*lines) == []

    def test_plain_lines_before_the_first_record_pass(self) -> None:
        assert judge_log([LogSegment("시작\n" + _log(), ready=True)]) == []


class TestParse:
    def test_message_keeps_lines_before_the_traceback(self) -> None:
        (record,) = parse_log("\n".join([_line("ERROR", "가"), "나", TRACEBACK]))
        assert record.message == "가\n나"
        assert (record.has_traceback, record.tracebacks) == (True, 1)

    @pytest.mark.parametrize(
        ("trace", "count"),
        [
            (TRACEBACK, 1),
            (CHAINED, 1),
            (GROUP, 1),
            (f"{TRACEBACK}\n{TRACEBACK}", 2),
            (f"{TRACEBACK}\n{GROUP}", 2),
        ],
        ids=["one", "chained", "group", "two", "one-and-group"],
    )
    def test_counts_unrelated_tracebacks(self, trace: str, count: int) -> None:
        (record,) = parse_log(_line("ERROR", "x") + "\n" + trace)
        assert record.tracebacks == count

    @pytest.mark.parametrize(
        ("lines", "kind"),
        [
            ([], ""),
            ([TRACEBACK], "ValueError"),
            ([TRACEBACK, "둘째 줄", "OSError: 문구의 이어지는 줄"], "ValueError"),
            ([CHAINED.removesuffix("ValueError: y") + "a.b.LastError: z"], "LastError"),
            ([GROUP], "ExceptionGroup"),
            (
                [TRACEBACK.removesuffix("ValueError: y") + "KeyboardInterrupt"],
                "KeyboardInterrupt",
            ),
            ([TRACEBACK.removesuffix("ValueError: y")], "?"),
            ([TRACEBACK.removesuffix("ValueError: y") + "문구 sk_secret"], "?"),
        ],
        ids=[
            "none",
            "plain",
            "long-message",
            "chained",
            "group",
            "no-message",
            "cut-off",
            "not-a-class",
        ],
    )
    def test_exception_kind(self, lines: list[str], kind: str) -> None:
        (record,) = parse_log("\n".join([_line("ERROR", "x"), *lines]))
        assert record.exception == kind

    @pytest.mark.parametrize(
        ("raised", "shown"),
        [
            (BotStateConflict, "BotStateConflict(BOT_STATE_CONFLICT)"),
            (BotNotFoundError, "BotNotFoundError(BOT_NOT_FOUND)"),
        ],
    )
    def test_product_exception_shows_its_error_code(
        self, raised: type[Exception], shown: str
    ) -> None:
        name = f"{raised.__module__}.{raised.__qualname__}"
        trace = TRACEBACK.removesuffix("ValueError: y") + f"{name}: 비밀 문구"
        (finding,) = _judged(_line("ERROR", "x"), trace)
        assert finding.detail == f"ERROR ante.a | 트레이스백 {shown} | x"


class TestExpectations:
    ERROR = LogExpectation("ante.a", "ERROR", r"주문 \d+ 실패")

    def test_matching_expectation_is_consumed(self) -> None:
        assert _judged(_line("ERROR", "주문 12 실패"), expect=(self.ERROR,)) == []

    @pytest.mark.parametrize(
        "lines",
        [
            [_line("ERROR", "주문 12 실패!")],
            [_line("ERROR", "앞 주문 12 실패")],
            [_line("CRITICAL", "주문 12 실패")],
            [_line("ERROR", "주문 12 실패", logger="ante.a.b")],
            [_line("ERROR", "주문 12 실패"), TRACEBACK],
            [_line("ERROR", "주문 12 실패"), "이어지는 줄"],
        ],
        ids=["suffix", "prefix", "level", "logger", "traceback", "more-lines"],
    )
    def test_near_miss_is_a_violation_and_unused(self, lines: list[str]) -> None:
        assert _rules(_judged(*lines, expect=(self.ERROR,))) == ["LOG", "EXPECT_LOG"]

    @pytest.mark.parametrize("seen", [0, 1, 3])
    def test_count_must_match(self, seen: int) -> None:
        expected = LogExpectation("ante.a", "ERROR", "x", times=2)
        findings = _judged(*[_line("ERROR", "x")] * seen, expect=(expected,))
        assert _rules(findings) == ["EXPECT_LOG"]
        assert f"{seen}건 (기대 2건)" in findings[0].detail
        assert _judged(*[_line("ERROR", "x")] * 2, expect=(expected,)) == []

    @pytest.mark.parametrize(
        ("trace", "exception"),
        [
            (TRACEBACK, "ValueError"),
            (CHAINED, "ValueError"),
            (GROUP, "ExceptionGroup"),
            (CONFLICT, "BotStateConflict"),
            (CONFLICT, "BotStateConflict(BOT_STATE_CONFLICT)"),
        ],
        ids=["plain", "chained", "group", "product-name", "product-code"],
    )
    def test_traceback_expectation(self, trace: str, exception: str) -> None:
        expected = LogExpectation(
            "ante.a", "ERROR", "x", traceback=True, exception=exception
        )
        assert _judged(_line("ERROR", "x"), trace, expect=(expected,)) == []
        bare = _judged(_line("ERROR", "x"), expect=(expected,))
        assert _rules(bare) == ["LOG", "EXPECT_LOG"]

    @pytest.mark.parametrize(
        ("trace", "exception"),
        [
            (TRACEBACK, "OSError"),
            (TRACEBACK, "Value"),
            (TRACEBACK, "ValueError(BOT_STATE_CONFLICT)"),
            (CONFLICT, "BotStateConflict(BOT_NOT_FOUND)"),
            (CONFLICT, "BotNotFoundError"),
            (TRACEBACK.removesuffix("ValueError: y"), "ValueError"),
        ],
        ids=["type", "prefix", "no-code", "code", "product-type", "unreadable"],
    )
    def test_same_message_with_another_exception_is_a_violation(
        self, trace: str, exception: str
    ) -> None:
        expected = LogExpectation(
            "ante.a", "ERROR", "x", traceback=True, exception=exception
        )
        findings = _judged(_line("ERROR", "x"), trace, expect=(expected,))
        assert _rules(findings) == ["LOG", "EXPECT_LOG"]
        assert exception in findings[1].detail

    def test_expected_traceback_does_not_hide_a_second_one(self) -> None:
        expected = LogExpectation(
            "ante.a", "ERROR", "x", traceback=True, exception="ValueError"
        )
        findings = _judged(
            _line("ERROR", "x"), TRACEBACK, TRACEBACK, expect=(expected,)
        )
        assert _rules(findings) == ["LOG", "EXPECT_LOG"]

    def test_bad_expectation_is_refused(self) -> None:
        with pytest.raises(ValueError, match="times"):
            LogExpectation("ante.a", "ERROR", "x", times=0)
        for traceback, exception in (
            (True, ""),
            (True, "?"),
            (True, "ValueError: y"),
            (False, "ValueError"),
        ):
            with pytest.raises(ValueError, match="exception"):
                LogExpectation(
                    "ante.a", "ERROR", "x", traceback=traceback, exception=exception
                )
        with pytest.raises(ValueError, match="reason"):
            GapExpectation("R1", "a/b", 1.0, 2.0, " ")


class TestSegments:
    def test_ready_boot_without_ready_line(self) -> None:
        (finding,) = judge_log([LogSegment(STOPPED, ready=True)])
        assert (finding.rule, finding.key) == ("BOOT", "기동 1")

    def test_ready_line_twice_in_one_boot(self) -> None:
        segment = LogSegment(f"{READY}\n{READY}\n{STOPPED}", ready=True)
        assert _rules(judge_log([segment])) == ["BOOT"]

    def test_ready_line_of_another_boot_does_not_count(self) -> None:
        both = LogSegment(f"{READY}\n{READY}\n{STOPPED}", ready=True)
        none = LogSegment(STOPPED, ready=True)
        findings = judge_log([both, none])
        assert [(f.rule, f.key) for f in findings] == [
            ("BOOT", "기동 1"),
            ("BOOT", "기동 2"),
        ]

    def test_boot_that_never_got_ready_needs_no_ready_line(self) -> None:
        assert judge_log([LogSegment("", ready=False)]) == []

    def test_stop_line_of_an_earlier_boot_does_not_count(self) -> None:
        first = LogSegment(_log(), ready=True)
        assert judges.stopped_cleanly([first])
        assert not judges.stopped_cleanly([first, LogSegment(READY, ready=True)])
        assert not judges.stopped_cleanly([])

    @pytest.mark.parametrize(
        "line",
        [
            _line("INFO", judges.STOPPED_MESSAGE),
            _line("INFO", f"앞말 {judges.STOPPED_MESSAGE}", logger="__main__"),
            judges.STOPPED_MESSAGE,
        ],
        ids=["other-logger", "not-at-start", "not-a-record"],
    )
    def test_marker_must_be_the_main_record(self, line: str) -> None:
        assert not judges.stopped_cleanly([LogSegment(f"{READY}\n{line}", True)])

    def test_markers_are_the_product_messages(self) -> None:
        source = (REPO_ROOT / "src/ante/main.py").read_text(encoding="utf-8")
        for message in (judges.READY_MESSAGE, judges.STOPPED_MESSAGE):
            assert source.count(f'logger.info("{message}') == 1


@pytest.fixture
def product_log(monkeypatch: pytest.MonkeyPatch) -> Iterator[io.StringIO]:
    """``setup_logging``이 만든 핸들러의 출력. 끝나면 로깅을 되돌린다."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    logger_class = logging.getLoggerClass()
    stream = io.StringIO()
    monkeypatch.delenv("ANTE_LOG_JSONL", raising=False)
    monkeypatch.setattr(sys, "stdout", stream)
    try:
        setup_logging({"system.log_level": "INFO"})
        yield stream
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        logging.setLoggerClass(logger_class)


def test_real_handler_output_is_parsed(product_log: io.StringIO) -> None:
    logger = logging.getLogger("ante.judges.probe")
    logger.info("[ERROR] 문구")
    logger.error("오류 %d", 1)
    logger.critical("치명\n둘째 줄")
    try:
        try:
            raise KeyError("a")
        except KeyError as exc:
            raise ValueError("b") from exc
    except ValueError:
        logger.warning("경고", exc_info=True)
    try:
        raise ExceptionGroup("g", [ValueError("c")])
    except ExceptionGroup:
        logger.exception("묶음")
    records = parse_log(product_log.getvalue())
    assert [(r.level, r.message, r.has_traceback, r.tracebacks) for r in records] == [
        ("INFO", "[ERROR] 문구", False, 0),
        ("ERROR", "오류 1", False, 0),
        ("CRITICAL", "치명\n둘째 줄", False, 0),
        ("WARNING", "경고", True, 1),
        ("ERROR", "묶음", True, 1),
    ]
    assert {r.logger for r in records} == {"ante.judges.probe"}
    assert [r.violates for r in records] == [False, True, True, True, True]


class TestExcerpt:
    @pytest.mark.parametrize(
        "secret",
        [
            "ante_ak_abcDEF123",
            "api_key=abc123",
            "app_secret: abc123",
            "'token': 'abc123'",
            "Bearer abc123",
            "access_token: Bearer abc123",
            "authorization=bearer abc123",
            "0123456789abcdef0123456789abcdef",
        ],
    )
    def test_secret_shapes_are_hidden(self, secret: str) -> None:
        text = judges.excerpt(f"앞 {secret} 뒤")
        assert "abc" not in text
        assert text.startswith("앞 ")
        assert text.endswith(" 뒤")

    def test_long_word_is_not_quadratic(self) -> None:
        started = time.monotonic()
        judges.excerpt("a-" * 20_000 + " token=abc123")
        assert time.monotonic() - started < 5

    def test_given_values_are_hidden(self) -> None:
        assert judges.excerpt("a hush b", ["", "hush"]) == "a <redacted> b"

    def test_only_the_front_is_kept(self) -> None:
        text = judges.excerpt("가" * 500 + "끝")
        assert len(text) == judges.EXCERPT_CHARS + 1
        assert "끝" not in text

    def test_traceback_lines_are_not_shown(self) -> None:
        (finding,) = _judged(_line("ERROR", "x"), TRACEBACK)
        assert "x.py" not in finding.detail
        assert "in f" not in finding.detail
        assert ": y" not in finding.detail


# ── 등식 ────────────────────────────────────────────────────────────────

BUDGET = (
    "INSERT INTO bot_budgets"
    " (bot_id, account_id, allocated, available, reserved, spent, returned)"
    " VALUES (?, ?, ?, ?, ?, ?, ?)"
)
TRANSACTION = (
    "INSERT INTO treasury_transactions (bot_id, account_id, transaction_type, amount)"
    " VALUES (?, ?, ?, ?)"
)
RESERVATION = (
    "INSERT INTO treasury_reservations (order_id, bot_id, account_id, remaining)"
    " VALUES (?, ?, ?, ?)"
)
ORDER = (
    "INSERT INTO order_tracker (order_id, account_id, bot_id, strategy_id,"
    " broker_order_id, symbol, side, ordered_qty, recorded_filled_qty, status,"
    " submitted_date) VALUES (?, 'live', ?, 's', ?, '000001', ?, ?, ?, ?, '20261223')"
)
TRADE = (
    "INSERT INTO trades (trade_id, bot_id, strategy_id, symbol, side, quantity, price,"
    " status, commission, order_id, account_id)"
    " VALUES (?, ?, 's', '000001', ?, ?, ?, ?, ?, ?, ?)"
)
POSITION = (
    "INSERT INTO positions (bot_id, symbol, quantity, account_id)"
    " VALUES (?, '000001', ?, ?)"
)
OUTBOX = "INSERT INTO fill_outbox (fill_dedup_key, payload, published) VALUES (?, ?, ?)"


async def _create_schema(path: Path) -> None:
    db = Database(str(path))
    await db.connect()
    try:
        outbox = FillOutbox(db)
        await outbox.initialize()
        tracker = OrderTracker(db, outbox=outbox)
        await tracker.initialize()
        history = PositionHistory(db)
        await history.initialize()
        await TradeRecorder(db, history).initialize()
        treasury = Treasury(db, EventBus(), account_id="live", order_tracker=tracker)
        await treasury.initialize()
    finally:
        await db.close()


@pytest.fixture(scope="module")
def schema_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """제품의 초기화가 만든 빈 스키마."""
    path = tmp_path_factory.mktemp("judges") / "schema.db"
    asyncio.run(_create_schema(path))
    return path


@pytest.fixture
def ledger(schema_db: Path, tmp_path: Path) -> Path:
    """등식 열하나가 모두 서는 DB: 실전 봇 b1, 가상 봇 v1, 삭제된 봇 gone."""
    path = tmp_path / "ante.db"
    shutil.copy(schema_db, path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(BUDGET, ("b1", "live", 1000.0, 666.7, 50.0, 402.4, 119.1))
        conn.execute(BUDGET, ("v1", "virt", 500.0, 399.9, 0.0, 100.1, 0.0))
        conn.executemany(
            TRANSACTION,
            [
                ("b1", "live", "allocate", 1200.0),
                ("b1", "live", "deallocate", 200.0),
                ("b1", "live", "fill", 400.0),
                ("b1", "live", "bot_stopped_release", 7.0),
                ("v1", "virt", "allocate", 500.0),
                ("gone", "live", "allocate", 300.0),
                ("gone", "live", "release", 300.0),
            ],
        )
        conn.executemany(
            ORDER,
            [
                ("o-full", "b1", "B1", "buy", 3.0, 3.0, "filled"),
                ("o-part", "b1", "B2", "buy", 4.0, 1.0, "partially_filled"),
                ("o-sell", "b1", "B3", "sell", 1.0, 1.0, "filled"),
                ("o-exp", "b1", "B4", "buy", 1.0, 0.0, "expired"),
            ],
        )
        conn.execute(RESERVATION, ("o-part", "b1", "live", 40.0))
        conn.execute(RESERVATION, ("o-exp", "b1", "live", 10.0))
        conn.executemany(
            TRADE,
            [
                ("t1", "b1", "buy", 2.0, 100.0, "filled", 1.2, "o-full", "live"),
                ("t2", "b1", "buy", 1.0, 100.0, "filled", 0.6, "o-full", "live"),
                ("t3", "b1", "buy", 1.0, 100.0, "filled", 0.6, "o-part", "live"),
                ("t4", "b1", "sell", 1.0, 120.0, "filled", 0.9, "o-sell", "live"),
                ("t5", "b1", "buy", 9.0, 100.0, "rejected", 0.0, "o-no", "live"),
                ("t6", "v1", "buy", 1.0, 100.0, "filled", 0.1, "v-1", "virt"),
            ],
        )
        conn.execute(POSITION, ("b1", 3.0, "live"))
        conn.execute(POSITION, ("v1", 1.0, "virt"))
        conn.execute(OUTBOX, ("k1", json.dumps({"bot_id": "b1"}), 1))
        conn.commit()
    return path


def _change(path: Path, *statements: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        for statement in statements:
            conn.execute(statement)
        conn.commit()


def test_every_equation_holds(ledger: Path) -> None:
    assert judge_ledger(ledger) == []


def test_every_equation_sees_rows(ledger: Path) -> None:
    """R9와 R10은 정산을 기다리는 체결과 끝을 모르는 제출이 있어야 행이 있다. 그 행은
    아래의 칸이 넣고 본다."""
    with closing(sqlite3.connect(ledger)) as conn:
        rows = {
            r: len(conn.execute(q).fetchall()) for r, q in judges.LEDGER_QUERIES.items()
        }
    assert rows == {
        "R1": 2,
        "R2": 2,
        "R3": 3,
        "R4": 2,
        "R5": 2,
        "R6": 4,
        "R7": 4,
        "R8": 1,
        "R9": 0,
        "R10": 0,
        "R11": 1,
    }


PART_RELEASED = (
    "UPDATE bot_budgets SET reserved = 10, available = 706.7 WHERE bot_id = 'b1'"
)
"o-part의 예약이 풀린 예산. 다른 등식은 모두 선다."

BREAKS = [
    (
        "available",
        ["UPDATE bot_budgets SET available = 667.7 WHERE bot_id = 'b1'"],
        [("R1", "live/b1", "667.7 != 666.7")],
    ),
    (
        "reservation-row-left",
        [
            "INSERT INTO treasury_reservations"
            " (order_id, bot_id, account_id, remaining)"
            " VALUES ('o-x', 'v1', 'virt', 5.0)"
        ],
        [
            ("R2", "virt/v1", "0.0 != 5.0"),
            ("R4", "virt/v1/o-x", "추적 없음 != open|partially_filled|expired"),
        ],
    ),
    (
        "reservation-row-missing",
        ["DELETE FROM treasury_reservations WHERE order_id = 'o-exp'"],
        [("R2", "live/b1", "50.0 != 40.0")],
    ),
    (
        "reservation-without-budget",
        [
            "UPDATE treasury_reservations SET bot_id = 'gone' WHERE order_id = 'o-exp'",
            "UPDATE bot_budgets SET reserved = 40, available = 676.7"
            " WHERE bot_id = 'b1'",
        ],
        [("R2", "live/gone", "0 != 10.0")],
    ),
    (
        "allocate-row-missing",
        ["DELETE FROM treasury_transactions WHERE transaction_type = 'deallocate'"],
        [("R3", "live/b1", "1000.0 != 1200.0")],
    ),
    (
        "budget-without-any-transaction",
        ["DELETE FROM treasury_transactions WHERE bot_id = 'v1'"],
        [("R3", "virt/v1", "500.0 != 0")],
    ),
    (
        "release-row-missing",
        ["DELETE FROM treasury_transactions WHERE transaction_type = 'release'"],
        [("R3", "live/gone", "0 != 300.0")],
    ),
    (
        "transaction-of-another-account",
        ["UPDATE treasury_transactions SET account_id = 'live' WHERE bot_id = 'v1'"],
        [("R3", "live/v1", "0 != 500.0"), ("R3", "virt/v1", "500.0 != 0")],
    ),
    (
        "reservation-of-a-closed-order",
        ["UPDATE order_tracker SET status = 'cancelled' WHERE order_id = 'o-part'"],
        [("R4", "live/b1/o-part", "cancelled != open|partially_filled|expired")],
    ),
    (
        "position-too-large",
        ["UPDATE positions SET quantity = 4 WHERE bot_id = 'b1'"],
        [("R5", "live/b1/000001", "4.0 != 3.0")],
    ),
    (
        "position-row-missing",
        ["DELETE FROM positions WHERE bot_id = 'v1'"],
        [("R5", "virt/v1/000001", "0 != 1.0")],
    ),
    (
        "position-without-trades",
        [
            "INSERT INTO positions (bot_id, symbol, quantity, account_id)"
            " VALUES ('b1', '000002', 2, 'live')"
        ],
        [("R5", "live/b1/000002", "2.0 != 0")],
    ),
    (
        "recorded-quantity",
        [
            "UPDATE order_tracker SET recorded_filled_qty = 1.5"
            " WHERE order_id = 'o-full'"
        ],
        [("R6", "live/b1/o-full", "1.5 != 3.0")],
    ),
    (
        "bought-twice",
        ["UPDATE bot_budgets SET spent = 200.2, available = 299.8 WHERE bot_id = 'v1'"],
        [("R7", "virt/v1/spent", "200.2 != 100.1")],
    ),
    (
        "sold-twice",
        [
            "UPDATE bot_budgets SET returned = 238.2, available = 785.8"
            " WHERE bot_id = 'b1'"
        ],
        [("R7", "live/b1/returned", "238.2 != 119.1")],
    ),
    (
        "one-hundredth-off",
        ["UPDATE bot_budgets SET available = 666.71 WHERE bot_id = 'b1'"],
        [("R1", "live/b1", "666.71 != 666.7")],
    ),
    (
        "order-of-another-account",
        ["UPDATE order_tracker SET account_id = 'virt' WHERE order_id = 'o-part'"],
        [
            ("R4", "live/b1/o-part", "추적 없음 != open|partially_filled|expired"),
            ("R6", "virt/b1/o-part", "1.0 != 0"),
            ("R8", "virt/b1/o-part", "예약 없음 != 예약 있음"),
        ],
    ),
    (
        "infinite",
        ["UPDATE positions SET quantity = 9e999 WHERE bot_id = 'v1'"],
        [("R5", "virt/v1/000001", "inf != 1.0")],
    ),
    (
        "open-buy-without-reservation",
        [
            "DELETE FROM treasury_reservations WHERE order_id = 'o-part'",
            PART_RELEASED,
        ],
        [("R8", "live/b1/o-part", "예약 없음 != 예약 있음")],
    ),
    (
        "open-buy-reserved-by-another-bot",
        [
            "UPDATE treasury_reservations SET bot_id = 'gone'"
            " WHERE order_id = 'o-part'",
            PART_RELEASED,
        ],
        [
            ("R2", "live/gone", "0 != 40.0"),
            ("R8", "live/b1/o-part", "예약 없음 != 예약 있음"),
        ],
    ),
    (
        "open-buy-with-nothing-reserved",
        [
            "UPDATE treasury_reservations SET remaining = 0 WHERE order_id = 'o-part'",
            "UPDATE order_tracker SET status = 'open' WHERE order_id = 'o-part'",
            PART_RELEASED,
        ],
        [("R8", "live/b1/o-part", "예약 0 != 예약 있음")],
    ),
    (
        "full-fill-waiting-without-reservation",
        [
            "UPDATE order_tracker SET terminal_at = datetime('now')"
            " WHERE order_id = 'o-full'",
            "INSERT INTO fill_outbox (fill_dedup_key, payload) VALUES ('o-full:3.0',"
            ' \'{"account_id": "live", "bot_id": "b1", "order_id": "o-full",'
            ' "side": "buy"}\')',
        ],
        [("R9", "live/b1/o-full:3.0", "예약 없음 != 예약 있음")],
    ),
    (
        "submission-of-unknown-outcome",
        [
            "INSERT INTO order_submissions (order_id, account_id, bot_id, strategy_id,"
            " symbol, side, order_type, quantity, submitted_at, submitted_date)"
            " VALUES ('o-lost', 'live', 'b1', 's', '1', 'buy', 'market', 1, '', '')",
        ],
        [("R10", "live/b1/o-lost", "모름 != 끝남")],
    ),
    (
        "buy-stopped-by-a-missing-fill",
        [
            "UPDATE trades SET reason = 'fills_unsettled: held_fill'"
            " WHERE trade_id = 't5'",
        ],
        [("R11", "fills_unsettled", "1 != 0")],
    ),
]


@pytest.mark.parametrize(
    ("statements", "expected"),
    [(b[1], b[2]) for b in BREAKS],
    ids=[b[0] for b in BREAKS],
)
def test_broken_ledger(
    ledger: Path, statements: list[str], expected: list[tuple[str, str, str]]
) -> None:
    _change(ledger, *statements)
    found = [(f.rule, f.key, f.detail) for f in judge_ledger(ledger)]
    assert sorted(found) == sorted(expected)


def test_every_equation_has_a_broken_row() -> None:
    broken = {rule for _, _, expected in BREAKS for rule, _, _ in expected}
    assert broken == set(judges.LEDGER_QUERIES)


@pytest.mark.parametrize("status", judges.RESERVED_ORDER_STATUSES)
def test_reservation_may_stay_with_these_statuses(ledger: Path, status: str) -> None:
    _change(
        ledger,
        f"UPDATE order_tracker SET status = '{status}'"
        " WHERE order_id IN (SELECT order_id FROM treasury_reservations)",
    )
    assert judge_ledger(ledger) == []


WAITING = [
    ("o-x", "v1", "virt", None),
    ("o-full", "b1", "live", "filled"),
]
"체결이 정산을 기다릴 수 있는 예약의 (주문, 봇, 계좌, 추적 상태)."
each_waiting = pytest.mark.parametrize(
    ("order", "bot", "account", "status"), WAITING, ids=["untracked", "filled"]
)


def _reserve(path: Path, order: str, bot: str, account: str) -> None:
    """그 주문의 예약 하나와 그만큼의 예산. R1과 R2는 선 채로 있다."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(RESERVATION, (order, bot, account, 5.0))
        conn.execute(
            "UPDATE bot_budgets SET reserved = reserved + 5, available = available - 5"
            " WHERE bot_id = ?",
            (bot,),
        )
        conn.commit()


def _fill_row(path: Path, key: str, bot: str, published: int = 0) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(OUTBOX, (key, json.dumps({"bot_id": bot}), published))
        conn.commit()


@each_waiting
def test_reservation_of_an_unsettled_fill_may_stay(
    ledger: Path, order: str, bot: str, account: str, status: str | None
) -> None:
    """그 주문의 미발행 체결이 있으면 예약이 남아도 되고, 없으면 어긋남이다."""
    _reserve(ledger, order, bot, account)
    (finding,) = judge_ledger(ledger)
    seen = status or "추적 없음"
    assert (finding.rule, finding.key, finding.detail) == (
        "R4",
        f"{account}/{bot}/{order}",
        f"{seen} != open|partially_filled|expired",
    )
    _fill_row(ledger, make_fill_dedup_key(order, 1.0), bot)
    assert judge_ledger(ledger) == []


@each_waiting
@pytest.mark.parametrize(
    ("key", "published"),
    [
        ("{0}:1.0", 1),
        ("{1}z:1.0", 0),
        ("{0}2:1.0", 0),
        ("a:{0}:1.0", 0),
        ("{0}:a:1.0", 0),
        ("{0}", 0),
    ],
    ids=["published", "another", "longer", "suffix", "prefix", "no-quantity"],
)
def test_another_row_does_not_cover_the_reservation(
    ledger: Path,
    order: str,
    bot: str,
    account: str,
    status: str | None,
    key: str,
    published: int,
) -> None:
    """이미 발행된 행과 다른 주문의 행은 그 예약을 받아들이게 하지 않는다."""
    _reserve(ledger, order, bot, account)
    _fill_row(ledger, key.format(order, order[:-1]), bot, published)
    (finding,) = judge_ledger(ledger)
    assert (finding.rule, finding.key) == ("R4", f"{account}/{bot}/{order}")


@pytest.mark.parametrize("status", ["cancelled", "rejected", "failed"])
def test_an_unsettled_fill_covers_a_closed_order(ledger: Path, status: str) -> None:
    """취소와 거부와 실패로 끝난 주문의 예약은 미발행 체결이 있는 동안만 받는다."""
    _change(
        ledger,
        f"UPDATE order_tracker SET status = '{status}' WHERE order_id = 'o-part'",
    )
    (finding,) = judge_ledger(ledger)
    assert (finding.rule, finding.key) == ("R4", "live/b1/o-part")
    _fill_row(ledger, make_fill_dedup_key("o-part", 1.0), "b1")
    assert judge_ledger(ledger) == []


def test_an_unknown_submission_covers_its_reservation(ledger: Path) -> None:
    """접수 여부를 모르는 매수의 예약은 R4의 어긋남이 아니고 R10이 찾는다(#3945).

    다른 주문이나 다른 계좌의 기록과 끝낸 기록은 받지 않는다."""
    _reserve(ledger, "o-lost", "b1", "live")
    row = (
        "INSERT INTO order_submissions (order_id, account_id, bot_id, strategy_id,"
        " symbol, side, order_type, quantity, submitted_at, submitted_date, absent_at)"
        " VALUES ('{}', 'live', 'b1', 's', '1', 'buy', 'market', 1, '', '', {})"
    )
    _change(ledger, row.format("o-los", "NULL"))
    assert _rules(judge_ledger(ledger)) == ["R4", "R10"]
    _change(ledger, "UPDATE order_submissions SET order_id='o-lost', account_id='virt'")
    assert _rules(judge_ledger(ledger)) == ["R4", "R10"]
    _change(ledger, "DELETE FROM order_submissions")
    _change(ledger, row.format("o-lost", "NULL"))
    assert _rules(judge_ledger(ledger)) == ["R10"]
    _change(ledger, "UPDATE order_submissions SET absent_at = 'x'")
    (finding,) = judge_ledger(ledger)
    assert (finding.rule, finding.key) == ("R4", "live/b1/o-lost")


def test_a_submission_does_not_cover_a_closed_order(ledger: Path) -> None:
    """추적 기록이 닫힌 주문의 예약은 제출 기록이 있어도 어긋남이다."""
    _change(
        ledger,
        "UPDATE order_tracker SET status = 'cancelled' WHERE order_id = 'o-part'",
        "INSERT INTO order_submissions (order_id, account_id, bot_id, strategy_id,"
        " symbol, side, order_type, quantity, submitted_at, submitted_date)"
        " VALUES ('o-part', 'live', 'b1', 's', '1', 'buy', 'market', 1, '', '')",
    )
    assert _rules(judge_ledger(ledger)) == ["R4", "R10"]


NO_RESERVATION = [("R9", "live/b1/o-full:3.0", "예약 없음 != 예약 있음")]


def _waiting(path: Path) -> None:
    """09:00:05에 기록되고 정산을 기다리는 ``o-full`` 의 체결의 행."""
    payload = {"account_id": "live", "bot_id": "b1", "order_id": "o-full"}
    with closing(sqlite3.connect(path)) as conn:
        row = ("o-full:3.0", json.dumps({**payload, "side": "buy"}), 0)
        conn.execute(OUTBOX, row)
        conn.execute("UPDATE fill_outbox SET created_at = '2026-12-23 09:00:05'")
        conn.commit()


def _judged_ledger(path: Path) -> list[tuple[str, str, str]]:
    return [(f.rule, f.key, f.detail) for f in judge_ledger(path)]


def test_a_waiting_buy_needs_a_reservation(ledger: Path) -> None:
    """다른 봇이 가진 같은 주문의 예약은 세지 않는다."""
    _waiting(ledger)
    assert _judged_ledger(ledger) == NO_RESERVATION
    _reserve(ledger, "o-full", "b1", "live")
    assert judge_ledger(ledger) == []
    _change(
        ledger,
        "UPDATE treasury_reservations SET bot_id = 'v1' WHERE order_id = 'o-full'",
    )
    assert NO_RESERVATION[0] in _judged_ledger(ledger)


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO treasury_fill_dedup (fill_dedup_key) VALUES ('o-full:3.0')",
        "UPDATE fill_outbox SET published = 1",
        "UPDATE fill_outbox SET payload = json_set(payload, '$.side', 'sell')",
        "UPDATE fill_outbox SET payload = json_set(payload, '$.bot_id', 'gone')",
    ],
    ids=["settled", "published", "sell", "no-budget"],
)
def test_a_fill_that_waits_for_nothing_needs_no_reservation(
    ledger: Path, statement: str
) -> None:
    _waiting(ledger)
    _change(ledger, statement)
    assert judge_ledger(ledger) == []


@pytest.mark.parametrize("status", sorted(TERMINAL_STATUSES))
@pytest.mark.parametrize(
    ("ended", "late"),
    [("09:00:04", True), ("09:00:05", True), ("09:00:06", False)],
    ids=["after", "same-second", "before"],
)
def test_only_a_fill_after_the_end_of_an_order_needs_no_reservation(
    ledger: Path, status: str, ended: str, late: bool
) -> None:
    """끝난 뒤의 체결만 뺀다. 전량 체결은 체결과 같은 초에 끝나므로 언제나 본다."""
    _change(
        ledger,
        f"UPDATE order_tracker SET status = '{status}',"
        f" terminal_at = '2026-12-23 {ended}' WHERE order_id = 'o-full'",
    )
    _waiting(ledger)
    skipped = late and status != "filled"
    assert _judged_ledger(ledger) == ([] if skipped else NO_RESERVATION)


def test_open_statuses_are_those_of_the_product() -> None:
    assert len(judges.OPEN_ORDER_STATUSES) == len(OPEN_STATUSES)
    assert set(judges.OPEN_ORDER_STATUSES) == OPEN_STATUSES


@pytest.mark.parametrize(
    ("order", "status"),
    [("o-sell", s) for s in sorted(OPEN_STATUSES)]
    + [("o-full", s) for s in sorted(TERMINAL_STATUSES)],
)
def test_sells_and_closed_buys_need_no_reservation(
    ledger: Path, order: str, status: str
) -> None:
    _change(
        ledger,
        f"UPDATE order_tracker SET status = '{status}' WHERE order_id = '{order}'",
    )
    assert judge_ledger(ledger) == []


def test_partially_filled_buy_may_have_nothing_left_reserved(ledger: Path) -> None:
    _change(
        ledger,
        "UPDATE treasury_reservations SET remaining = 0 WHERE order_id = 'o-part'",
        PART_RELEASED,
    )
    assert judge_ledger(ledger) == []


def test_adjusted_symbol_is_left_out_of_the_position_equation(ledger: Path) -> None:
    _change(ledger, "UPDATE positions SET quantity = 7 WHERE bot_id = 'b1'")
    assert _rules(judge_ledger(ledger)) == ["R5"]
    with closing(sqlite3.connect(ledger)) as conn:
        conn.execute(
            TRADE, ("t9", "b1", "buy", 4.0, 0.0, "adjusted", 0.0, None, "live")
        )
        conn.commit()
    assert judge_ledger(ledger) == []


@pytest.mark.parametrize(
    ("bot", "symbol", "account"),
    [("b2", "000001", "live"), ("b1", "000002", "live"), ("b1", "000001", "virt")],
    ids=["another-bot", "another-symbol", "another-account"],
)
def test_adjustment_elsewhere_does_not_leave_this_position_out(
    ledger: Path, bot: str, symbol: str, account: str
) -> None:
    with closing(sqlite3.connect(ledger)) as conn:
        conn.execute("UPDATE positions SET quantity = 7 WHERE bot_id = 'b1'")
        conn.execute(
            "INSERT INTO trades (trade_id, bot_id, strategy_id, symbol, side,"
            " quantity, price, status, account_id)"
            " VALUES ('t9', ?, 's', ?, 'buy', 4, 0, 'adjusted', ?)",
            (bot, symbol, account),
        )
        conn.commit()
    (finding,) = judge_ledger(ledger)
    assert (finding.rule, finding.key) == ("R5", "live/b1/000001")


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        (0.0, 1e-7, True),
        (0.0, 1e-5, False),
        (1e9, 1e9 + 0.5, True),
        (1e9, 1e9 + 2, False),
    ],
    ids=["absolute-in", "absolute-out", "relative-in", "relative-out"],
)
def test_tolerance(left: float, right: float, same: bool) -> None:
    assert (
        GapExpectation("R1", "a/b", left, 0, "r").accepts(
            judges.Gap("R1", "a/b", right, 0)
        )
        is same
    )


def test_unpublished_fill_leaves_only_that_bot_out_of_the_settlement(
    ledger: Path,
) -> None:
    _change(
        ledger,
        "UPDATE bot_budgets SET spent = spent + 10, available = available - 10",
    )
    assert _rules(judge_ledger(ledger)) == ["R7", "R7"]
    with closing(sqlite3.connect(ledger)) as conn:
        conn.execute(OUTBOX, ("k2", json.dumps({"bot_id": "b1"}), 0))
        conn.commit()
    (finding,) = judge_ledger(ledger)
    assert (finding.rule, finding.key) == ("R7", "virt/v1/spent")


class TestUnreadableDatabase:
    def test_missing_file(self, tmp_path: Path) -> None:
        path = tmp_path / "none.db"
        (finding,) = judge_ledger(path)
        assert (finding.rule, finding.key) == ("DB", "none.db")
        assert not path.exists()

    def test_not_a_database(self, tmp_path: Path) -> None:
        path = tmp_path / "ante.db"
        path.write_bytes(b"not a database" * 100)
        assert _rules(judge_ledger(path)) == ["DB"]

    def test_empty_file_fails_every_rule(self, tmp_path: Path) -> None:
        path = tmp_path / "ante.db"
        path.touch()
        assert _rules(judge_ledger(path)) == list(judges.LEDGER_QUERIES)

    @pytest.mark.parametrize(
        ("statement", "rules"),
        [
            ("DROP TABLE treasury_reservations", ["R2", "R4", "R8", "R9"]),
            ("DROP TABLE fill_outbox", ["R4", "R7", "R9"]),
            ("DROP TABLE treasury_fill_dedup", ["R9"]),
            ("DROP TABLE order_submissions", ["R4", "R10"]),
            ("ALTER TABLE bot_budgets RENAME COLUMN returned TO back", ["R1", "R7"]),
            ("ALTER TABLE trades RENAME COLUMN order_id TO oid", ["R6"]),
        ],
        ids=[
            "no-table",
            "no-outbox",
            "no-dedup",
            "no-submissions",
            "no-column",
            "no-trade-column",
        ],
    )
    def test_missing_table_or_column(
        self, ledger: Path, statement: str, rules: list[str]
    ) -> None:
        _change(ledger, statement)
        findings = judge_ledger(ledger)
        assert _rules(findings) == rules
        assert {f.key for f in findings} == {"판정 불가"}

    def test_value_that_cannot_be_compared(self, ledger: Path) -> None:
        _change(ledger, "UPDATE fill_outbox SET payload = '{', published = 0")
        findings = judge_ledger(ledger)
        assert [(f.rule, f.key) for f in findings] == [
            ("R7", "판정 불가"),
            ("R9", "판정 불가"),
        ]


class TestGapExpectation:
    BREAK = "UPDATE positions SET quantity = 4 WHERE bot_id = 'b1'"

    def test_exact_gap_is_consumed(self, ledger: Path) -> None:
        _change(ledger, self.BREAK)
        expected = GapExpectation("R5", "live/b1/000001", 4, 3, "까닭")
        assert judge_ledger(ledger, [expected]) == []

    @pytest.mark.parametrize(
        ("rule", "key", "left", "right"),
        [
            ("R5", "live/b1/000001", 5, 3),
            ("R5", "live/b1/000001", 4, 2),
            ("R5", "live/b1", 4, 3),
            ("R6", "live/b1/000001", 4, 3),
        ],
        ids=["left", "right", "key", "rule"],
    )
    def test_any_difference_is_refused(
        self, ledger: Path, rule: str, key: str, left: float, right: float
    ) -> None:
        _change(ledger, self.BREAK)
        expected = GapExpectation(rule, key, left, right, "까닭")
        assert _rules(judge_ledger(ledger, [expected])) == ["R5", "EXPECT_GAP"]

    def test_unused_is_a_finding(self, ledger: Path) -> None:
        expected = GapExpectation("R5", "live/b1/000001", 4, 3, "까닭")
        assert _rules(judge_ledger(ledger, [expected])) == ["EXPECT_GAP"]


# ── 틀 ──────────────────────────────────────────────────────────────────


class _FakeDaemon:
    """프로세스를 띄우지 않는 가짜 ``Popen``. 로그를 쓰고 준비의 표식을 남긴다.

    PID 파일을 지우지 않으므로 띄울 때마다 다른 PID를 쓴다(틀은 앞의 값과 견준다).
    """

    PIDS = itertools.count(910001)

    def __init__(self, env: DaemonHarness, text: str, returncode: int | None) -> None:
        self.env, self.text, self.returncode = env, text, returncode
        self.pid = next(self.PIDS)
        self.stdin = self.stdout = self.stderr = None

    def __call__(self, argv: list[str], **kwargs: Any) -> _FakeDaemon:
        kwargs["stdout"].write(self.text.encode())
        kwargs["stdout"].flush()
        self.env.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.env.pid_path.write_text(str(self.pid))
        self.env.socket_path.touch()
        return self

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return 0


Boot = Callable[..., None]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, ledger: Path) -> Iterator[DaemonHarness]:
    """등식이 서는 DB를 둔 하네스. 프로세스도 신호도 쓰지 않는다."""
    monkeypatch.setattr(harness, "terminate_process_group", lambda *a, **k: "gone")
    env = DaemonHarness.create()
    env.token = "hush-token"
    env.db_path.parent.mkdir()
    shutil.copy(ledger, env.db_path)
    monkeypatch.setattr(env, "cli", lambda *a, **k: {})
    try:
        yield env
    finally:
        env.cleanup()


@pytest.fixture
def boot(env: DaemonHarness, monkeypatch: pytest.MonkeyPatch) -> Boot:
    """가짜 데몬으로 ``start``를 지난다. ``dies``면 준비 전에 끝난다."""

    def _boot(text: str, *, dies: bool = False) -> None:
        if env.proc is not None:
            env.proc.returncode = 0
        fake = _FakeDaemon(env, text, 1 if dies else None)
        monkeypatch.setattr(harness.subprocess, "Popen", fake)
        if dies:
            with pytest.raises(harness.HarnessError, match="준비 전에 끝났다"):
                env.start()
        else:
            env.start()

    return _boot


class TestHarness:
    def test_clean_run_has_no_findings(self, env: DaemonHarness, boot: Boot) -> None:
        boot(_log())
        env.cleanup()
        assert env.findings == []
        assert not env.root.exists()

    def test_harness_that_never_started_is_not_judged(self, env: DaemonHarness) -> None:
        env.db_path.unlink()
        env.cleanup()
        assert env.findings == []

    def test_log_and_ledger_findings_are_collected(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        _change(env.db_path, "UPDATE positions SET quantity = 4 WHERE bot_id = 'b1'")
        boot(_log(_line("ERROR", "x hush-token")))
        env.cleanup()
        assert _rules(env.findings) == ["LOG", "R5"]
        assert "hush" not in env.findings[0].detail

    def test_expectations_reach_the_judges(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        _change(env.db_path, "UPDATE positions SET quantity = 4 WHERE bot_id = 'b1'")
        env.expect_log(
            "ante.a", "ERROR", "x", times=2, traceback=True, exception="ValueError"
        )
        env.expect_gap("R5", "live/b1/000001", 4, 3, "까닭")
        boot(_log(_line("ERROR", "x"), TRACEBACK, _line("ERROR", "x"), TRACEBACK))
        env.cleanup()
        assert env.findings == []

    def test_second_boot_appends_and_is_judged_apart(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        env.daemon_log_path.write_text("stale\n")
        boot(_log(_line("ERROR", "first")))
        boot(_log(_line("ERROR", "second")))
        text = env.daemon_log_path.read_text()
        assert "stale" not in text
        assert "first" in text
        env.cleanup()
        assert [(f.rule, f.key) for f in env.findings] == [
            ("LOG", "기동 1"),
            ("LOG", "기동 2"),
        ]

    def test_traceback_at_the_start_of_the_second_boot_is_its_own(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        boot(_log())
        boot(TRACEBACK + "\n" + _log())
        env.cleanup()
        (finding,) = env.findings
        assert finding.key == "기동 2"

    def test_ready_line_is_required_for_each_ready_boot(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        boot(_log())
        boot(STOPPED + "\n")
        env.cleanup()
        assert [(f.rule, f.key) for f in env.findings] == [("BOOT", "기동 2")]

    def test_second_boot_that_died_is_not_a_clean_stop(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        _change(env.db_path, "UPDATE positions SET quantity = 4 WHERE bot_id = 'b1'")
        boot(_log())
        boot("", dies=True)
        env.cleanup()
        assert [(f.rule, f.key) for f in env.findings] == [("STOP", "기동 2")]

    def test_log_findings_stay_when_the_daemon_did_not_stop(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        boot(f"{READY}\n{_line('ERROR', 'x')}\n")
        env.cleanup()
        assert _rules(env.findings) == ["LOG", "STOP"]

    def test_missing_database_is_a_finding(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        boot(_log())
        env.db_path.unlink()
        env.cleanup()
        assert _rules(env.findings) == ["DB"]

    def test_error_while_judging_is_a_finding_and_root_is_removed(
        self, env: DaemonHarness, boot: Boot
    ) -> None:
        boot(_log())
        env.daemon_log_path.unlink()
        env.cleanup()
        assert _rules(env.findings) == ["JUDGE"]
        assert not env.root.exists()


INNER_ARGS = ("-p", "no:cacheprovider", "-p", "no:asyncio")
# 안쪽 pytest의 옵션과 출력의 꼴을 바꾸는 바깥의 환경 변수. CI가 있으면 요약이 예외의
# 문구를 자르지 않아 같은 줄이 한 번 더 찍힌다.
_OUTER_VARIABLES = (
    "PYTEST_ADDOPTS",
    "PYTEST_PLUGINS",
    "CI",
    "BUILD_NUMBER",
    "GITHUB_ACTIONS",
    "FORCE_COLOR",
    "NO_COLOR",
)
_INNER_CONFTEST = """
import pytest
from tests.e2e.conftest import *  # noqa: F403
from tests.e2e.judges import Finding


@pytest.fixture(autouse=True)
def _found(request, monkeypatch, daemon):
    if "clean" not in request.node.name:
        found = [Finding("LOG", "k", "MARK-DETAIL")] * 2
        monkeypatch.setattr(daemon, "_judge", lambda: found)
    yield
"""
_INNER_TEST = """
def test_clean(daemon): ...


def test_judged(daemon): ...


def test_body_fails(daemon):
    raise RuntimeError("MARK-BODY")
"""


def _marked_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if judges.MARK in line]


class TestFixture:
    """출력의 글자가 아니라 단계마다의 보고로 본다(출력의 꼴은 환경마다 다르다)."""

    def test_findings_fail_the_scenario(
        self,
        pytester: pytest.Pytester,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        for name in _OUTER_VARIABLES:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("COLUMNS", "80")
        records = tmp_path / "records"
        monkeypatch.setenv(harness.RECORD_DIR_ENV, str(records))
        monkeypatch.setattr(
            harness, "time_limit", lambda seconds: contextlib.nullcontext()
        )
        pytester.makeconftest(_INNER_CONFTEST)
        pytester.makepyfile(test_inner=_INNER_TEST)
        result = pytester.inline_run(*INNER_ARGS)
        reports = {
            (r.nodeid.partition("::")[2], r.when): r
            for r in result.getreports("pytest_runtest_logreport")
        }
        failed = [key for key, report in reports.items() if report.failed]
        assert failed == [("test_judged", "teardown"), ("test_body_fails", "call")]
        assert len(reports) == 9

        raised = {
            key: _marked_lines(reports[key].longrepr.reprcrash.message)
            for key in failed
        }
        printed = {
            name: _marked_lines(reports[name, "teardown"].capstdout)
            for name in ("test_clean", "test_judged", "test_body_fails")
        }
        line = f"{judges.MARK} | test_inner.py::{{}} | LOG | k | MARK-DETAIL | x2"
        assert raised == {
            ("test_judged", "teardown"): [line.format("test_judged")],
            ("test_body_fails", "call"): [],
        }
        assert printed == {
            "test_clean": [],
            "test_judged": [],
            "test_body_fails": [line.format("test_body_fails")],
        }
        diagnosed = [
            key
            for key in failed
            if any("e2e diagnostics" in title for title, _ in reports[key].sections)
        ]
        assert diagnosed == [("test_body_fails", "call")]
        outcomes = {
            r["nodeid"].partition("::")[2]: r["outcome"]
            for r in (json.loads(p.read_text("utf-8")) for p in records.glob("*.json"))
        }
        assert outcomes == {
            "test_clean": "passed",
            "test_judged": "failed",
            "test_body_fails": "failed",
        }


# 시나리오 파일마다의 (expect_log, expect_gap) 자리의 수. 없는 파일은 (0, 0)이다.
EXCEPTION_COUNTS: dict[str, tuple[int, int]] = {
    "test_approval_outcomes.py": (3, 0),
    "test_bot_lifecycle_overlap.py": (1, 0),
    "test_forced_kill.py": (1, 0),
    "test_lost_answer.py": (2, 0),
    "test_member_operations.py": (3, 0),
    "test_mock_live_fills.py": (1, 0),
    "test_stop_in_submission.py": (1, 0),
    "test_upgrade_boot.py": (4, 2),
}
_EXCEPTION_NAMES = ("expect_log", "expect_gap")
_OFF_LIMITS = frozenset({"cleanup", "findings"})
_PROCESS_MODULES = frozenset({"os", "signal", "subprocess"})
_CLI_CALLS = frozenset({"cli", "spawn_cli", "cli_argv", "outcome", "open_stream"})


def _scenario_trees(e2e_dir: Path = E2E_DIR) -> dict[str, ast.Module]:
    return {
        path.name: ast.parse(path.read_text(encoding="utf-8"))
        for path in sorted(e2e_dir.glob("test_*.py"))
    }


def _exception_counts(tree: ast.AST) -> tuple[int, int]:
    names = [n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)]
    return names.count(_EXCEPTION_NAMES[0]), names.count(_EXCEPTION_NAMES[1])


def _annotation_nodes(tree: ast.AST) -> set[int]:
    roots: list[ast.AST | None] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.arg | ast.AnnAssign):
            roots.append(node.annotation)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            roots.append(node.returns)
    return {id(n) for root in roots if root is not None for n in ast.walk(root)}


def _bypasses(tree: ast.AST) -> list[str]:
    """판정을 지나지 않게 하는 꼴: 하네스를 직접 만듦, fixture를 바꿈, 정리에 손댐,
    데몬을 틀 밖에서 띄우거나 끝냄(프로세스를 다루는 모듈, ``system start``),
    기대와 달라도 예외를 내지 않는 ``outcome``의 값을 버림."""
    found: list[str] = []
    annotations = _annotation_nodes(tree)
    for node in ast.walk(tree):
        name = getattr(node, "id", None) or getattr(node, "attr", None)
        if name == "DaemonHarness" and id(node) not in annotations:
            found.append("DaemonHarness를 직접 쓴다")
        if isinstance(node, ast.alias) and node.asname and "arness" in node.name:
            found.append("하네스를 다른 이름으로 들인다")
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name == "daemon":
                found.append("daemon을 다시 정의한다")
            args = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            if node.name.startswith("test_") and "daemon" not in {a.arg for a in args}:
                found.append(f"{node.name}이 daemon을 받지 않는다")
        if isinstance(node, ast.Constant) and node.value == "daemon":
            found.append("daemon을 이름으로 가리킨다")
        if isinstance(node, ast.Attribute) and (
            node.attr in _OFF_LIMITS
            or (node.attr.startswith("_") and getattr(node.value, "id", "") == "daemon")
        ):
            found.append(f"daemon.{node.attr}에 손댄다")
        if isinstance(node, ast.Import | ast.ImportFrom):
            names = [a.name for a in node.names]
            sources = names if isinstance(node, ast.Import) else [node.module or ""]
            found += [
                f"{name}을 들인다"
                for name in sources
                if name.partition(".")[0] in _PROCESS_MODULES
            ]
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in _CLI_CALLS:
            words = [getattr(a, "value", None) for a in node.args[:2]]
            if words == ["system", "start"]:
                found.append("system start를 직접 부른다")
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            if getattr(node.value.func, "attr", "") == "outcome":
                found.append("outcome의 값을 버린다")
    return found


class TestStructure:
    def test_no_scenario_goes_around_the_judges(self) -> None:
        trees = _scenario_trees()
        assert trees
        assert {n: b for n, t in trees.items() if (b := _bypasses(t))} == {}

    def test_there_is_one_conftest(self) -> None:
        assert list(E2E_DIR.rglob("conftest.py")) == [E2E_DIR / "conftest.py"]

    def test_exception_counts_match_the_table(self) -> None:
        counts = {n: _exception_counts(t) for n, t in _scenario_trees().items()}
        assert {n: c for n, c in counts.items() if c != (0, 0)} == EXCEPTION_COUNTS

    @pytest.mark.parametrize(
        "code",
        [
            "def test_a(daemon):\n    DaemonHarness.create()",
            "def test_a(daemon):\n    harness.DaemonHarness(root)",
            "def test_a(daemon):\n    make = DaemonHarness\n    make(root)",
            "from tests.e2e.harness import DaemonHarness as D",
            "@pytest.fixture\ndef daemon(): ...",
            "@pytest.fixture(name='daemon')\ndef other(): ...",
            "@pytest.mark.parametrize('daemon', [1])\ndef test_a(daemon): ...",
            "def test_a(tmp_path): ...",
            "class TestX:\n    def test_a(self): ...",
            "def test_a(daemon):\n    daemon.cleanup()",
            "def test_a(daemon):\n    daemon.findings.clear()",
            "def test_a(daemon):\n    daemon._boots.clear()",
            "import subprocess",
            "import signal as s",
            "from os import kill",
            "import os.path",
            "def test_a(daemon):\n    daemon.cli('system', 'start')",
            "def test_a(daemon):\n    daemon.spawn_cli('system', 'start')",
            "def test_a(daemon):\n    run(daemon.cli_argv('system', 'start'))",
            "def test_a(daemon):\n    a = daemon.outcome('system', 'start')",
            "def test_a(daemon):\n    s = daemon.open_stream('system', 'start')",
            "def test_a(daemon):\n    daemon.outcome('bot', 'start', 'b')",
            "def _stop(env):\n    env.outcome('bot', 'stop', 'b')",
        ],
    )
    def test_bypass_is_found(self, code: str) -> None:
        assert _bypasses(ast.parse(code))

    def test_plain_scenario_is_not_a_bypass(self) -> None:
        code = textwrap.dedent(
            """
            from tests.e2e.harness import DaemonHarness
            def _start(daemon: DaemonHarness) -> None: ...
            def test_a(daemon: DaemonHarness) -> None:
                daemon.expect_log("a", "ERROR", "x")
                daemon.expect_gap("R2", "a/b", 1, 0, "r")
                daemon.start(kill_at="record")
                daemon.cli("system", "stop")
                daemon.spawn_cli("bot", "start", "b")
                daemon.open_stream("signal", "connect", "--key", "k")
                seen = {"start": daemon.outcome("bot", "start", "b")}
                assert daemon.outcome("bot", "stop", "b") == "ok"
            """
        )
        assert _bypasses(ast.parse(code)) == []
        assert _exception_counts(ast.parse(code)) == (1, 1)
