"""모든 e2e 시나리오에 붙는 공통 판정: 데몬의 로그, 자금과 원장의 등식 열하나.

``DaemonHarness.cleanup``이 프로세스가 모두 끝난 뒤에 부르고, ``daemon`` fixture가
발견으로 실패시킨다. 로그의 형식의 정본은 ``ante.core.log.setup``이다. CI의 로그는
공개이므로 발견에는 규칙과 키와 값, 로그는 문구의 앞부분과 예외의 종류까지만 싣는다.
"""

from __future__ import annotations

import importlib
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

MARK = "e2e-judge"
READY_MESSAGE = "Ante 준비 완료"
STOPPED_MESSAGE = "Ante 종료 완료"
MAIN_LOGGERS = frozenset({"__main__", "ante.main"})
BAD_LEVELS = frozenset({"ERROR", "CRITICAL"})

EXCERPT_CHARS = 160
ABSOLUTE_TOLERANCE = 1e-6
RELATIVE_TOLERANCE = 1e-9
OPEN_ORDER_STATUSES = ("open", "partially_filled")
RESERVED_ORDER_STATUSES = (*OPEN_ORDER_STATUSES, "expired")

_RECORD_HEAD = re.compile(
    r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} \[([A-Z]+)\] (\S+): (.*)"
)
_TRACEBACK_LINE = "Traceback (most recent call last):"
_TRACEBACK_ROOT = re.compile(
    r"(?:Traceback|  \+ Exception Group Traceback) \(most recent call last\):"
)
_EXCEPTION_LINE = re.compile(r"((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*)(?::.*)?")
_EXPECTED_EXCEPTION = re.compile(r"[A-Za-z_]\w*(?:\([A-Z][A-Z0-9_]*\))?")
_GROUP_MARGIN = "  | "
_UNKNOWN = "?"
_CHAIN_LINES = frozenset(
    {
        "During handling of the above exception, another exception occurred:",
        "The above exception was the direct cause of the following exception:",
    }
)
_SECRET_SHAPES = (
    re.compile(r"(?i)\bbearer\s+\S+"),
    re.compile(r"\bante_[a-z]+_\S+"),
    re.compile(
        r"(?i)[\w-]{0,64}(?:token|secret|password|key)[\"']?\s*[=:]\s*[\"']?[^\s,\"']+"
    ),
    re.compile(r"[A-Za-z0-9+_=-]{32,}"),
)
_HIDDEN = "<redacted>"


@dataclass(frozen=True)
class Finding:
    """판정이 찾은 것 하나."""

    rule: str
    key: str
    detail: str


@dataclass(frozen=True)
class LogRecord:
    """로그 기록 하나. ``tracebacks``는 서로 이어지지 않은 트레이스백의 수다.

    ``exception``은 마지막 트레이스백의 예외의 클래스 이름이다. 읽지 못하면 ``?``,
    트레이스백이 없으면 비어 있다. ``code``는 그 예외가 제품의 것일 때의 오류 코드다.
    """

    level: str
    logger: str
    message: str
    has_traceback: bool
    tracebacks: int
    exception: str = ""
    code: str = ""

    @property
    def raised(self) -> str:
        """예외의 이름. 제품의 예외면 ``이름(오류 코드)``."""
        return f"{self.exception}({self.code})" if self.code else self.exception

    @property
    def violates(self) -> bool:
        return self.level in BAD_LEVELS or self.has_traceback


@dataclass(frozen=True)
class LogSegment:
    """기동 한 번의 로그. ``ready``는 하네스가 준비를 본 기동인가."""

    text: str
    ready: bool


@dataclass(frozen=True)
class LogExpectation:
    """시나리오가 일부러 내는 오류. 문구는 전체가 맞고 횟수도 같아야 한다.

    트레이스백을 기대하면 예외의 이름도 적는다 — 같은 문구로 적히는 다른 결함을 받지
    않기 위해서다. 제품의 예외는 ``이름(오류 코드)``로 코드까지 적을 수 있다.
    """

    logger: str
    level: str
    pattern: str
    times: int = 1
    traceback: bool = False
    exception: str = ""

    def __post_init__(self) -> None:
        named = _EXPECTED_EXCEPTION.fullmatch(self.exception) is not None
        if named != self.traceback or (self.exception and not named):
            raise ValueError("exception은 traceback=True일 때만 예외의 이름을 적는다")
        if self.times < 1:
            raise ValueError("times는 1 이상이어야 한다")
        re.compile(self.pattern)

    def accepts(self, record: LogRecord) -> bool:
        return (
            record.logger == self.logger
            and record.level == self.level
            and record.has_traceback == self.traceback
            and record.tracebacks == int(self.traceback)
            and self.exception in (record.exception, record.raised)
            and re.fullmatch(self.pattern, record.message) is not None
        )


@dataclass(frozen=True)
class Gap:
    """등식 하나가 서지 않는 자리와 두 값."""

    rule: str
    key: str
    left: float | str
    right: float | str


@dataclass(frozen=True)
class GapExpectation:
    """시나리오가 아는 등식의 어긋남. 규칙과 키와 두 값이 모두 맞아야 받는다."""

    rule: str
    key: str
    left: float | str
    right: float | str
    reason: str

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("reason은 비울 수 없다")

    def accepts(self, gap: Gap) -> bool:
        return (
            (gap.rule, gap.key) == (self.rule, self.key)
            and _same(gap.left, self.left)
            and _same(gap.right, self.right)
        )


def _exception_name(lines: Sequence[str]) -> str:
    """마지막 트레이스백의 끝에 적힌 예외의 이름. 문구는 돌려주지 않는다."""
    tops = [i for i, x in enumerate(lines) if _TRACEBACK_ROOT.fullmatch(x.rstrip())]
    if not tops:
        return _UNKNOWN
    margin = _GROUP_MARGIN if lines[tops[-1]].startswith(" ") else ""
    body = (line.removeprefix(margin) for line in lines[tops[-1] + 1 :])
    last = next((line for line in body if line.strip() and line[0] != " "), "")
    named = _EXCEPTION_LINE.fullmatch(last.rstrip())
    return named[1] if named is not None else _UNKNOWN


def _error_code(name: str) -> str:
    """제품의 예외면 IPC의 답이 싣는 오류 코드. 찾지 못하면 비운다."""
    module, _, attribute = name.rpartition(".")
    if not module.startswith("ante."):
        return ""
    try:
        raised = getattr(importlib.import_module(module), attribute)
        registry = importlib.import_module("ante.contracts.error_registry")
        specs = registry.EXCEPTION_TO_SPEC
        return next((specs[k].code for k in raised.__mro__ if k in specs), "")
    except (ImportError, AttributeError):
        return ""


@dataclass
class _Draft:
    level: str
    logger: str
    head: str
    rest: list[str] = field(default_factory=list)

    def build(self) -> LogRecord:
        lines = [self.head, *self.rest]
        marked = [
            i for i, line in enumerate(lines) if line.rstrip().endswith(_TRACEBACK_LINE)
        ]
        roots = [i for i in marked if self._is_root(lines, i)]
        end = max(marked[0], 1) if marked else len(lines)
        message = "\n".join(lines[:end]).rstrip()
        name = _exception_name(lines) if marked else ""
        return LogRecord(
            self.level,
            self.logger,
            message,
            has_traceback=bool(marked),
            tracebacks=len(roots),
            exception=name.rpartition(".")[2],
            code=_error_code(name),
        )

    @staticmethod
    def _is_root(lines: list[str], index: int) -> bool:
        if _TRACEBACK_ROOT.fullmatch(lines[index].rstrip()) is None:
            return False
        before = next((x for x in reversed(lines[:index]) if x.strip()), "")
        return before.strip() not in _CHAIN_LINES


def parse_log(text: str) -> list[LogRecord]:
    """평문 로그를 기록으로 나눈다. 시각으로 시작하지 않는 줄은 앞 기록에 붙는다.

    첫 기록의 앞에 있는 줄은 수준과 로거가 빈 기록 하나가 된다.
    """
    drafts: list[_Draft] = []
    for line in text.splitlines():
        head = _RECORD_HEAD.fullmatch(line)
        if head is not None:
            drafts.append(_Draft(head[1], head[2], head[3]))
        elif drafts:
            drafts[-1].rest.append(line)
        elif line.strip():
            drafts.append(_Draft("", "", line))
    return [draft.build() for draft in drafts]


def _count_marker(records: Iterable[LogRecord], message: str) -> int:
    return sum(
        r.logger in MAIN_LOGGERS and r.level == "INFO" and r.message.startswith(message)
        for r in records
    )


def excerpt(message: str, hide: Iterable[str] = ()) -> str:
    """문구의 앞부분을 한 줄로. 준 값과 비밀값처럼 보이는 것은 가린다."""
    for value in sorted({v for v in hide if v}, key=len, reverse=True):
        message = message.replace(value, _HIDDEN)
    for shape in _SECRET_SHAPES:
        message = shape.sub(_HIDDEN, message)
    line = " / ".join(part.strip() for part in message.splitlines() if part.strip())
    return line if len(line) <= EXCERPT_CHARS else line[:EXCERPT_CHARS] + "…"


def judge_log(
    segments: Sequence[LogSegment],
    expectations: Sequence[LogExpectation] = (),
    hide: Sequence[str] = (),
) -> list[Finding]:
    """기동마다의 로그에서 기대하지 않은 오류와 트레이스백, 빠진 표식을 찾는다."""
    findings: list[Finding] = []
    seen = [0] * len(expectations)
    for number, segment in enumerate(segments, start=1):
        records = parse_log(segment.text)
        where = f"기동 {number}"
        if segment.ready:
            count = _count_marker(records, READY_MESSAGE)
            if count != 1:
                detail = f"「{READY_MESSAGE}」 {count}건 (기대 1건)"
                findings.append(Finding("BOOT", where, detail))
        for record in (r for r in records if r.violates):
            matched = next(
                (i for i, e in enumerate(expectations) if e.accepts(record)), None
            )
            if matched is not None:
                seen[matched] += 1
                continue
            source = f"{record.level or '-'} {record.logger or '-'}"
            traceback = record.raised if record.has_traceback else "없음"
            detail = f"{source} | 트레이스백 {traceback} | "
            findings.append(
                Finding("LOG", where, detail + excerpt(record.message, hide))
            )
    for expectation, count in zip(expectations, seen, strict=True):
        if count != expectation.times:
            key = f"{expectation.level} {expectation.logger}"
            raised = f" | {expectation.exception}" if expectation.exception else ""
            counted = f"{count}건 (기대 {expectation.times}건)"
            detail = f"{expectation.pattern}{raised} | {counted}"
            findings.append(Finding("EXPECT_LOG", key, detail))
    return findings


def stopped_cleanly(segments: Sequence[LogSegment]) -> bool:
    """마지막 기동의 구간에 종료의 줄이 있는가. 앞 구간의 줄은 세지 않는다."""
    if not segments:
        return False
    return _count_marker(parse_log(segments[-1].text), STOPPED_MESSAGE) > 0


def _same(left: float | str, right: float | str) -> bool:
    if isinstance(left, str) or isinstance(right, str):
        return left == right
    if not (math.isfinite(left) and math.isfinite(right)):
        return False
    allowed = ABSOLUTE_TOLERANCE + RELATIVE_TOLERANCE * max(abs(left), abs(right))
    return abs(left - right) <= allowed


_RESERVED_STATUS_SQL = ", ".join(f"'{s}'" for s in RESERVED_ORDER_STATUSES)
_OPEN_STATUS_SQL = ", ".join(f"'{s}'" for s in OPEN_ORDER_STATUSES)

# 규칙마다 (키, 왼쪽, 오른쪽)을 낸다. R2, R3, R5는 견주는 두 표의 합집합에서 출발한다.
# R4는 예약에서, R6과 R8은 추적기에서, R1과 R7은 예산에서, R9는 미발행 체결에서
# 출발한다.
# R4는 닫혔거나 추적 기록이 없는 주문의 예약을, 그 주문의 미발행 체결이 있으면 받는다.
# 추적 기록이 없어도 접수 여부를 모르는 채 제출 기록이 남았으면 받는다(#3945). 끝낸
# 주문의 예약은 받지 않는다 — 실패의 통보 없이 모르게 된 매수면 정당하게 남으므로
# 그런 시나리오는 이름으로 받는다.
# 체결의 키는 「주문:누적」이고 누적에는 콜론이 없다.
# R8은 R4의 반대 방향이다. 부분 체결은 예약을 넘겨 체결되면 남은 예약이 0일 수 있다.
# R9는 정산을 기다리는 매수에 예약의 행이 있는지 본다. 멱등 표에 키가 있으면 정산은
# 끝났고 표시만 남은 것이다. 취소, 만료, 실패, 거부로 끝난 뒤(같은 초를 포함해) 기록된
# 체결은 예약이 이미 풀렸을 수 있어 뺀다. 전량 체결의 종결 시각은 체결과 함께 적히므로
# 빼지 않는다.
# R10은 증권사로 보냈는데 끝을 모르는 새 주문이다. 끝난 주문의 행은 지워지므로
# 깨끗이 멈춘 뒤에 남은 행은 모두 어긋남이다(#2998).
# R11은 빠진 체결이 있어 거부된 거래의 수다. 가짜 증권사에서는 0이다.
# 알려진 한계: 예약을 다 쓰고도 더 체결된 시장가 매수의 뒤 체결은 어긋남으로 나온다.
LEDGER_QUERIES: dict[str, str] = {
    "R1": """
        SELECT account_id || '/' || bot_id, available,
               allocated - reserved - spent + returned
        FROM bot_budgets
    """,
    "R2": """
        SELECT k.account_id || '/' || k.bot_id,
               COALESCE((SELECT b.reserved FROM bot_budgets b
                         WHERE b.account_id = k.account_id AND b.bot_id = k.bot_id), 0),
               COALESCE((SELECT SUM(r.remaining) FROM treasury_reservations r
                         WHERE r.account_id = k.account_id AND r.bot_id = k.bot_id), 0)
        FROM (SELECT account_id, bot_id FROM bot_budgets
              UNION SELECT account_id, bot_id FROM treasury_reservations) k
    """,
    "R3": """
        SELECT k.account_id || '/' || COALESCE(k.bot_id, '-'),
               COALESCE((SELECT b.allocated FROM bot_budgets b
                         WHERE b.account_id = k.account_id AND b.bot_id = k.bot_id), 0),
               COALESCE((SELECT SUM(CASE t.transaction_type
                                    WHEN 'allocate' THEN t.amount
                                    WHEN 'deallocate' THEN -t.amount
                                    WHEN 'release' THEN -t.amount
                                    ELSE 0 END)
                         FROM treasury_transactions t
                         WHERE t.account_id = k.account_id AND t.bot_id IS k.bot_id), 0)
        FROM (SELECT account_id, bot_id FROM bot_budgets
              UNION SELECT account_id, bot_id FROM treasury_transactions) k
    """,
    "R4": f"""
        SELECT r.account_id || '/' || r.bot_id || '/' || r.order_id,
               COALESCE(o.status, '추적 없음'),
               CASE WHEN o.status IN ({_RESERVED_STATUS_SQL}) THEN o.status
                    WHEN EXISTS (
                        SELECT 1 FROM fill_outbox f
                        WHERE f.published = 0
                          AND substr(f.fill_dedup_key, 1, length(r.order_id) + 1)
                              = r.order_id || ':'
                          AND instr(substr(f.fill_dedup_key, length(r.order_id) + 2),
                                    ':') = 0
                    ) THEN COALESCE(o.status, '추적 없음')
                    WHEN o.order_id IS NULL AND EXISTS (
                        SELECT 1 FROM order_submissions s
                        WHERE s.order_id = r.order_id AND s.account_id = r.account_id
                          AND s.absent_at IS NULL
                    ) THEN '추적 없음'
                    ELSE '{"|".join(RESERVED_ORDER_STATUSES)}' END
        FROM treasury_reservations r
        LEFT JOIN order_tracker o
               ON o.order_id = r.order_id AND o.account_id = r.account_id
    """,
    "R5": """
        SELECT k.account_id || '/' || k.bot_id || '/' || k.symbol,
               COALESCE((SELECT p.quantity FROM positions p
                         WHERE p.account_id = k.account_id AND p.bot_id = k.bot_id
                           AND p.symbol = k.symbol), 0),
               COALESCE((SELECT SUM(CASE t.side WHEN 'buy' THEN t.quantity
                                                WHEN 'sell' THEN -t.quantity
                                                ELSE 0 END)
                         FROM trades t
                         WHERE t.status = 'filled' AND t.account_id = k.account_id
                           AND t.bot_id = k.bot_id AND t.symbol = k.symbol), 0)
        FROM (SELECT account_id, bot_id, symbol FROM positions
              UNION SELECT account_id, bot_id, symbol FROM trades
                    WHERE status = 'filled') k
        WHERE NOT EXISTS (SELECT 1 FROM trades a
                          WHERE a.status = 'adjusted' AND a.account_id = k.account_id
                            AND a.bot_id = k.bot_id AND a.symbol = k.symbol)
    """,
    "R6": """
        SELECT o.account_id || '/' || o.bot_id || '/' || o.order_id,
               o.recorded_filled_qty,
               COALESCE((SELECT SUM(t.quantity) FROM trades t
                         WHERE t.status = 'filled' AND t.order_id = o.order_id
                           AND t.account_id = o.account_id), 0)
        FROM order_tracker o
    """,
    "R7": """
        SELECT b.account_id || '/' || b.bot_id || '/' || side.name,
               CASE side.name WHEN 'spent' THEN b.spent ELSE b.returned END,
               COALESCE((SELECT SUM(t.quantity * t.price + side.sign * t.commission)
                         FROM trades t
                         WHERE t.status = 'filled' AND t.side = side.trade
                           AND t.account_id = b.account_id AND t.bot_id = b.bot_id), 0)
        FROM bot_budgets b
        CROSS JOIN (SELECT 'spent' AS name, 'buy' AS trade, 1 AS sign
                    UNION ALL SELECT 'returned', 'sell', -1) side
        WHERE NOT EXISTS (SELECT 1 FROM fill_outbox f
                          WHERE f.published = 0
                            AND json_extract(f.payload, '$.bot_id') = b.bot_id)
    """,
    "R8": f"""
        SELECT o.account_id || '/' || o.bot_id || '/' || o.order_id,
               CASE WHEN r.order_id IS NULL THEN '예약 없음'
                    WHEN o.status != 'open' OR r.remaining > 0 THEN '예약 있음'
                    ELSE '예약 0' END,
               '예약 있음'
        FROM order_tracker o
        LEFT JOIN treasury_reservations r
               ON r.order_id = o.order_id AND r.account_id = o.account_id
              AND r.bot_id = o.bot_id
        WHERE o.side = 'buy' AND o.status IN ({_OPEN_STATUS_SQL})
    """,
    "R9": """
        SELECT b.account_id || '/' || b.bot_id || '/' || f.fill_dedup_key,
               CASE WHEN r.order_id IS NULL THEN '예약 없음' ELSE '예약 있음' END,
               '예약 있음'
        FROM fill_outbox f
        JOIN bot_budgets b
          ON b.bot_id = json_extract(f.payload, '$.bot_id')
         AND b.account_id = json_extract(f.payload, '$.account_id')
        LEFT JOIN treasury_reservations r
               ON r.order_id = json_extract(f.payload, '$.order_id')
              AND r.account_id = b.account_id AND r.bot_id = b.bot_id
        LEFT JOIN order_tracker o
               ON o.order_id = json_extract(f.payload, '$.order_id')
              AND o.account_id = b.account_id
        WHERE f.published = 0 AND json_extract(f.payload, '$.side') = 'buy'
          AND f.fill_dedup_key NOT IN (SELECT fill_dedup_key FROM treasury_fill_dedup)
          AND NOT (COALESCE(o.status, '') IN
                       ('cancelled', 'expired', 'failed', 'rejected')
                   AND f.created_at >= o.terminal_at)
    """,
    "R10": """
        SELECT account_id || '/' || bot_id || '/' || order_id, '모름', '끝남'
        FROM order_submissions WHERE absent_at IS NULL
    """,
    "R11": """
        SELECT 'fills_unsettled', COUNT(*), 0 FROM trades
        WHERE status = 'rejected' AND reason LIKE 'fills_unsettled:%'
    """,
}


def _failure(exc: Exception) -> str:
    return f"{type(exc).__name__}: {excerpt(str(exc))}"


def read_gaps(db_path: Path) -> tuple[list[Gap], list[Finding]]:
    """DB를 읽기 전용으로 열어 서지 않는 등식과, 판정하지 못한 까닭을 돌려준다."""
    gaps: list[Gap] = []
    broken: list[Finding] = []
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            for rule, query in LEDGER_QUERIES.items():
                try:
                    gaps += [
                        Gap(rule, str(key), left, right)
                        for key, left, right in conn.execute(query)
                        if not _same(left, right)
                    ]
                except Exception as exc:
                    broken.append(Finding(rule, "판정 불가", _failure(exc)))
    except Exception as exc:
        broken.append(Finding("DB", db_path.name, _failure(exc)))
    return gaps, broken


def judge_ledger(
    db_path: Path, expectations: Sequence[GapExpectation] = ()
) -> list[Finding]:
    """등식 열하나를 확인한다. 읽지 못하면 건너뛰지 않고 그것도 발견이다."""
    gaps, findings = read_gaps(db_path)
    used: set[int] = set()
    for gap in gaps:
        matched = next(
            (i for i, e in enumerate(expectations) if i not in used and e.accepts(gap)),
            None,
        )
        if matched is None:
            detail = f"{gap.left} != {gap.right}"
            findings.append(Finding(gap.rule, gap.key, detail))
        else:
            used.add(matched)
    for index, expected in enumerate(expectations):
        if index not in used:
            detail = (
                f"{expected.rule} {expected.left} != {expected.right} | 쓰이지 않음"
            )
            findings.append(Finding("EXPECT_GAP", expected.key, detail))
    return findings


def judge(
    read_segments: Callable[[], Sequence[LogSegment]],
    db_path: Path,
    *,
    logs: Sequence[LogExpectation] = (),
    gaps: Sequence[GapExpectation] = (),
    hide: Sequence[str] = (),
) -> list[Finding]:
    """두 판정을 돌린다. 깨끗이 멈추지 않았으면 등식은 보지 않는다. 예외도 발견이다."""
    findings: list[Finding] = []
    try:
        segments = read_segments()
        findings += judge_log(segments, logs, hide)
        if stopped_cleanly(segments):
            findings += judge_ledger(db_path, gaps)
        else:
            where = f"기동 {len(segments)}"
            detail = f"「{STOPPED_MESSAGE}」가 없다 — 깨끗이 멈추지 않았다"
            findings.append(Finding("STOP", where, detail))
    except Exception as exc:
        findings.append(Finding("JUDGE", "판정 불가", _failure(exc)))
    return findings


def format_findings(nodeid: str, findings: Sequence[Finding]) -> str:
    """발견마다 한 줄. 같은 발견은 접어 횟수를 적는다. 줄은 ``MARK``로 시작한다."""
    lines = []
    for item, count in Counter(findings).items():
        times = f" | x{count}" if count > 1 else ""
        lines.append(
            f"{MARK} | {nodeid} | {item.rule} | {item.key} | {item.detail}{times}"
        )
    return "\n".join(lines)
