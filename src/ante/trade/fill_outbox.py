"""FillOutbox — 체결 이벤트 transactional outbox."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING, Any

from ante.core import clock
from ante.core.account_id import InvalidAccountIdError
from ante.core.database import DatabaseError
from ante.core.notice_interval import NoticeInterval
from ante.core.uncancelled import cancel_requested
from ante.eventbus.events import NotificationEvent

if TYPE_CHECKING:
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus
    from ante.eventbus.events import OrderFilledEvent

logger = logging.getLogger(__name__)

FILL_OUTBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS fill_outbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fill_dedup_key  TEXT NOT NULL UNIQUE,
    payload         TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    published       INTEGER NOT NULL DEFAULT 0,
    published_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_fill_outbox_unpublished
    ON fill_outbox(published, id);
"""


def canonical_cumulative(value: float) -> str:
    """누적 체결량을 결정적 문자열로 정규화 (fill_dedup_key 산출용).

    ``repr(float)`` 을 쓰는 이유: ``str(float)`` 과 동일하게 round-trip-safe 이며,
    플랫폼·실행 간 동일 double 에 대해 안정적이다. 고정 소수 포맷(``f"{:.Nf}"``)은
    유효 자릿수를 잘라 서로 다른 체결량이 같은 키로 충돌할 수 있어 쓰지 않는다.
    """
    return repr(float(value))


def make_fill_dedup_key(order_id: str, confirmed_cumulative: float) -> str:
    """결정적 ``fill_dedup_key = order_id:canonical(confirmed_cumulative)``.

    ``confirmed_cumulative`` 는 ``record_fill`` CAS ``RETURNING`` 확정값이어야
    한다(입력 ``observed_cumulative`` 가 아니다). 같은 advance 경계는 항상 같은
    키를 내므로, outbox 재전달 시 소비자가 중복을 식별할 수 있다.
    """
    return f"{order_id}:{canonical_cumulative(confirmed_cumulative)}"


def _fill_event(row: dict[str, Any]) -> OrderFilledEvent:
    """outbox row 를 ``OrderFilledEvent`` 로 복원한다. 실패한 예외에 키를 붙인다."""
    from ante.eventbus.events import OrderFilledEvent

    try:
        return OrderFilledEvent(**json.loads(row["payload"]))
    except (InvalidAccountIdError, TypeError, ValueError) as exc:
        exc.add_note(f"fill_dedup_key={row['fill_dedup_key']}")
        raise


def _is_amount(value: object) -> bool:
    """0 이상의 유한한 수인지(bool은 아니다) 예외 없이 판정한다."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    return 0 <= value <= sys.float_info.max


def _is_countable(payload: dict[str, Any], key: str) -> bool:
    """그 체결의 비용을 셀 칸이 모두 있고 쓸 수 있는가. 매도는 금액을 보지 않는다."""
    if payload.get("fill_dedup_key") != key:
        return False
    if payload.get("order_id") != key.rpartition(":")[0]:
        return False
    if payload.get("side") != "buy":
        return payload.get("side") == "sell"
    quantity, price = payload.get("quantity"), payload.get("price")
    commission = payload.get("commission", 0.0)
    if not (_is_amount(quantity) and _is_amount(price) and _is_amount(commission)):
        return False
    cost = float(quantity or 0) * float(price or 0) + float(commission)
    return bool(quantity) and _is_amount(cost)


def _countable_fill(row: dict[str, Any]) -> OrderFilledEvent:
    """row 를 복원하되 비용을 셀 수 없으면 키를 붙인 ``ValueError`` 를 낸다."""
    event = _fill_event(row)
    key = str(row["fill_dedup_key"])
    if not _is_countable(json.loads(row["payload"]), key):
        error = ValueError("체결의 비용을 셀 수 없는 행이다")
        error.add_note(f"fill_dedup_key={key}")
        raise error
    return event


class FillOutbox:
    """체결 이벤트 outbox 저장소 (테이블 관리 + txn 내 insert + 발행 마킹).

    insert 는 ``FillApplier`` 의 체결 적용 ``Database.transaction()`` 안에서
    호출되어 recorded/trade/position 과 원자 커밋된다. 발행/마킹은 트랜잭션 밖에서
    ``FillOutboxPublisher`` 워커가, 가상 체결의 첫 발행은 ``FillApplier`` 가 한다.
    """

    def __init__(self, db: Database) -> None:
        self._db = db
        self._held: set[str] = set()

    async def initialize(self) -> None:
        """스키마 생성."""
        await self._db.execute_script(FILL_OUTBOX_SCHEMA)
        logger.info("FillOutbox 초기화 완료")

    async def enqueue(self, *, fill_dedup_key: str, payload: dict[str, Any]) -> None:
        """체결 이벤트 payload 를 outbox 에 INSERT (**트랜잭션 안에서 호출**).

        반드시 ``FillApplier`` 의 ``async with self._db.transaction():`` 블록
        안에서 호출해, recorded advance + trade insert + position update 와 같은
        원자 커밋에 묶여야 한다. 그래야 commit 성공 = 이벤트 영속 보장이 된다.

        ``ON CONFLICT(fill_dedup_key) DO NOTHING`` 으로 같은 체결을 두 번 관측해도
        outbox row 가 중복 생성되지 않는다(단조 advance 경로에선 같은 키가 두 번
        커밋되지 않으나, 방어적으로 멱등하게 둔다).
        """
        await self._db.execute(
            """INSERT INTO fill_outbox (fill_dedup_key, payload)
               VALUES (?, ?)
               ON CONFLICT(fill_dedup_key) DO NOTHING""",
            (fill_dedup_key, json.dumps(payload, ensure_ascii=False)),
        )

    async def unpublished_order_ids(self) -> list[str]:
        """미발행 행이 있는 주문의 ``order_id`` 목록.

        키 형식은 ``make_fill_dedup_key`` 의 ``order_id:누적`` 이고 누적 문자열에는
        ``:`` 이 없으므로, 마지막 ``:`` 앞이 그 주문의 ``order_id`` 다.
        """
        rows = await self._db.fetch_all(
            "SELECT fill_dedup_key FROM fill_outbox WHERE published = 0"
        )
        return sorted({str(r["fill_dedup_key"]).rpartition(":")[0] for r in rows})

    async def unpublished_fills(self, order_id: str) -> list[OrderFilledEvent]:
        """그 주문의 미발행 체결을 기록된 차례로. 비용을 셀 수 없는 행은 예외다."""
        prefix = f"{order_id}:"
        rows = await self._db.fetch_all(
            """SELECT fill_dedup_key, payload FROM fill_outbox
                WHERE published = 0 AND substr(fill_dedup_key, 1, ?) = ?
                ORDER BY id""",
            (len(prefix), prefix),
        )
        return [
            _countable_fill(row)
            for row in rows
            if str(row["fill_dedup_key"]).rpartition(":")[0] == order_id
        ]

    async def fetch_unpublished(self, limit: int = 100) -> list[dict[str, Any]]:
        """미발행 outbox row 를 id 오름차순으로 조회 (발행 순서 보존)."""
        rows = await self._db.fetch_all(
            """SELECT id, fill_dedup_key, payload
                 FROM fill_outbox
                WHERE published = 0
                ORDER BY id
                LIMIT ?""",
            (limit,),
        )
        return rows

    async def mark_published(self, row_id: int) -> None:
        """row 를 발행 완료로 마킹.

        **반드시 publish 성공 이후에만 호출**(역순 금지). publish 실패 시 마킹하지
        않아 다음 사이클·기동 재전달에서 다시 발행된다(at-least-once).
        """
        await self._db.execute(
            """UPDATE fill_outbox
                  SET published = 1, published_at = datetime('now')
                WHERE id = ?""",
            (row_id,),
        )

    async def mark_key_published(self, fill_dedup_key: str) -> None:
        """그 키의 row 를 발행 완료로 마킹(그 자리에서 발행한 가상 체결)."""
        await self._db.execute(
            """UPDATE fill_outbox
                  SET published = 1, published_at = datetime('now')
                WHERE fill_dedup_key = ? AND published = 0""",
            (fill_dedup_key,),
        )

    @contextmanager
    def held(self, fill_dedup_key: str) -> Iterator[None]:
        """블록 안에서 그 키의 row 를 퍼블리셔가 건너뛰게 한다(메모리에만 있다)."""
        owned = fill_dedup_key not in self._held
        self._held.add(fill_dedup_key)
        try:
            yield
        finally:
            if owned:
                self._held.discard(fill_dedup_key)

    def is_held(self, fill_dedup_key: str) -> bool:
        """그 키의 row 를 다른 자리가 발행하고 있는가."""
        return fill_dedup_key in self._held


DEFAULT_DRAIN_INTERVAL = 1.0

LOOP_BACKOFF_MULTIPLIER_CAP = 8

_ESCALATE_THRESHOLD = 10

_DB_CORRUPTION_SIGNATURES: tuple[str, ...] = (
    "malformed",
    "file is not a database",
)


def _is_db_corruption(exc: BaseException) -> bool:
    """예외가 **DB 손상**(reconnect 로 회복 불가)인지 판별한다."""
    if not isinstance(exc, DatabaseError):
        return False
    message = str(exc).lower()
    return any(sig in message for sig in _DB_CORRUPTION_SIGNATURES)


_REVIVED = "미발행으로 남은 체결부터 잇습니다. 되풀이되면 서버 로그를 확인하세요."


def _revived_notice(ended: str) -> NotificationEvent:
    """발행기가 끝나 다시 띄웠다는 알림."""
    return NotificationEvent(
        level="error",
        title="체결의 발행기가 끝나 다시 띄움",
        message=f"끝난 까닭: {ended}\n{_REVIVED}",
        category="system",
    )


class FillOutboxPublisher:
    """미발행 outbox row 를 ``OrderFilledEvent`` 로 발행하는 워커 (lifecycle).

    - **순서 보장**: row 마다 ``publish 성공 → mark_published`` 순서를 지킨다.
      publish 가 실패(예외)하면 마킹하지 않고 다음 사이클에 재시도한다.

    EventBus 는 fire-and-forget(핸들러 예외 swallow)이므로, publish 자체가 예외를
    던지지 않는 한 본 워커는 핸들러 실패와 무관하게 mark_published 한다. 즉 전달
    시맨틱은 at-least-once 이며, 소비자 멱등은 별도다.
    """

    def __init__(
        self,
        *,
        outbox: FillOutbox,
        eventbus: EventBus,
        drain_interval: float = DEFAULT_DRAIN_INTERVAL,
    ) -> None:
        self._outbox = outbox
        self._eventbus = eventbus
        self._drain_interval = drain_interval
        self._task: asyncio.Task[None] | None = None
        self._revival: asyncio.TimerHandle | None = None
        self._revive_factor = 1
        self._notices = NoticeInterval()
        self._running = False
        self._wakeup = asyncio.Event()
        self._drain_lock = asyncio.Lock()
        self._consecutive_failures = 0
        self._escalated = False

    def notify(self) -> None:
        """워커를 깨워 즉시 드레인하게 한다(실전의 enqueue 직후, 끊긴 가상 발행 뒤)."""
        self._wakeup.set()

    async def catch_up_once(self) -> int:
        """미발행 outbox row 를 한 번 드레인. 발행한 건수를 반환 (기동 재전달용).

        main 기동에서 await 하면 commit-후-crash 로 미발행된 체결 이벤트가 소비자
        구독 이후 재전달된다. 발행 순서는 id 오름차순이다. 다만 구독자가 취소로 끝나
        미발행으로 남은 행은 다음 조회에서 다시 나가므로 뒤의 행보다 늦을 수 있다.
        """
        return await self._drain()

    async def _drain(self) -> int:
        """붙들리지 않은 미발행 row 를 모두 발행 (publish → mark). 발행 건수 반환."""
        published = 0
        async with self._drain_lock:
            while True:
                rows = await self._outbox.fetch_unpublished(limit=100)
                before = published
                for row in rows:
                    if self._outbox.is_held(str(row["fill_dedup_key"])):
                        continue
                    try:
                        await self._publish_row(row)
                    except Exception:
                        logger.warning(
                            "outbox 발행 실패 (id=%s, key=%s) — 재전달 대기",
                            row.get("id"),
                            row.get("fill_dedup_key"),
                            exc_info=True,
                        )
                        return published
                    except (KeyboardInterrupt, SystemExit, GeneratorExit):
                        raise
                    except BaseException as end:
                        if cancel_requested():
                            raise
                        logger.warning(
                            "체결의 구독자가 끝남[%s] (id=%s, key=%s) — 재전달 대기",
                            type(end).__name__,
                            row.get("id"),
                            row.get("fill_dedup_key"),
                            exc_info=True,
                        )
                        continue
                    await self._outbox.mark_published(int(row["id"]))
                    self._revive_factor = 1
                    published += 1
                if published == before:
                    return published

    async def _publish_row(self, row: dict[str, Any]) -> None:
        """outbox row payload 를 ``OrderFilledEvent`` 로 복원해 발행."""
        await self._eventbus.publish(_fill_event(row))

    async def start(self) -> None:
        """주기 드레인 루프 시작 (catch_up_once 와 별개 background task)."""
        if self._task and not self._task.done():
            return
        self._running = True
        self._launch()
        logger.info(
            "FillOutboxPublisher 시작 (drain_interval=%.1fs)", self._drain_interval
        )

    async def stop(self) -> None:
        """루프 중지 (graceful). 루프가 무엇으로 끝나든 예외로 내지 않는다.

        이 호출이 취소되면 루프를 다시 끊고, 끝나기를 기다린 뒤 보통으로 돌아온다.
        """
        self._running = False
        self._wakeup.set()
        if self._revival is not None:
            self._revival.cancel()
        while self._task and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.wait({self._task})
        self._task = None

    def _launch(self, ended: str = "") -> None:
        """새 태스크를 띄우고 그 끝을 본다. 다시 띄운 것은 곧바로 드레인한다."""
        if self._revival is not None:
            self._revival.cancel()
            self._revival = None
        if ended:
            self._wakeup.set()
        self._task = asyncio.create_task(self._run(ended), name="fill-outbox-publisher")
        self._task.add_done_callback(self._ended)

    def _ended(self, task: asyncio.Task[None]) -> None:
        """태스크의 끝. ``stop`` 이 부른 끝이 아니면 다시 띄우기를 예약한다."""
        error = None if task.cancelled() else task.exception()
        if task is not self._task or not self._running:
            if error is not None:
                logger.warning("멈춘 체결의 발행기가 예외로 끝났음", exc_info=error)
            return
        ended = type(error or asyncio.CancelledError()).__name__
        delay = self._drain_interval * self._revive_factor
        self._revive_factor = min(self._revive_factor * 2, LOOP_BACKOFF_MULTIPLIER_CAP)
        logger.error(
            "체결의 발행기가 끝남(%s), %s초 뒤 다시 띄움",
            ended,
            delay,
            exc_info=error,
        )
        self._revival = task.get_loop().call_later(delay, self._launch, ended)

    async def _run(self, ended: str) -> None:
        """루프를 돈다. 다시 뜬 것이면 먼저 알린다. 알림의 실패는 발행을 막지 않는다."""
        try:
            if ended:
                with self._notices.claim(("ended",)) as due:
                    if due:
                        await self._eventbus.publish(_revived_notice(ended))
        except (KeyboardInterrupt, SystemExit, GeneratorExit):
            raise
        except BaseException:
            if cancel_requested():
                raise
            logger.warning("체결의 발행기의 알림 실패", exc_info=True)
        await self._loop()

    def _backoff_delay(self) -> float:
        """현재 연속 DB 손상 실패 횟수에 대한 backoff 지연(초)을 산출한다 (O1)."""
        if self._consecutive_failures <= 0:
            return self._drain_interval
        multiplier: int = min(
            2**self._consecutive_failures, LOOP_BACKOFF_MULTIPLIER_CAP
        )
        return self._drain_interval * multiplier

    async def _loop(self) -> None:
        next_drain_at = clock.monotonic()
        while self._running:
            if self._consecutive_failures > 0:
                remaining = next_drain_at - clock.monotonic()
                if remaining > 0:
                    try:
                        await asyncio.wait_for(self._wakeup.wait(), timeout=remaining)
                    except TimeoutError:
                        pass
                    else:
                        self._wakeup.clear()
                        if not self._running:
                            return
                        if clock.monotonic() < next_drain_at:
                            continue
            else:
                try:
                    await asyncio.wait_for(
                        self._wakeup.wait(), timeout=self._drain_interval
                    )
                except TimeoutError:
                    pass
            self._wakeup.clear()
            if not self._running:
                return
            try:
                await self._drain()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if _is_db_corruption(exc):
                    self._consecutive_failures += 1
                    delay = self._backoff_delay()
                    next_drain_at = clock.monotonic() + delay
                    if self._consecutive_failures >= _ESCALATE_THRESHOLD:
                        await self._escalate(exc)
                    else:
                        logger.warning(
                            "FillOutboxPublisher DB 손상 드레인 실패 (연속 %d회) — "
                            "%.0fs 후 재시도: %s",
                            self._consecutive_failures,
                            delay,
                            exc,
                            exc_info=True,
                        )
                else:
                    self._reset_failures()
                    next_drain_at = clock.monotonic()
                    logger.warning(
                        "FillOutboxPublisher 드레인 오류(비-손상) — 다음 사이클 재시도",
                        exc_info=True,
                    )
            else:
                self._reset_failures()
                next_drain_at = clock.monotonic() + self._drain_interval

    def _reset_failures(self) -> None:
        """연속 실패 카운터와 escalation latch 를 초기화한다 (O1·O2 reset)."""
        self._consecutive_failures = 0
        self._escalated = False

    async def _escalate(self, exc: BaseException) -> None:
        """연속 DB 손상 실패 임계 도달 시 CRITICAL 승격 + NotificationEvent 1회 (O2)."""
        logger.critical(
            "FillOutboxPublisher DB 손상 드레인 %d회 연속 실패 — 체결 이벤트 정체. "
            "DB 무결성 점검 필요(malformed 회복 불가): %s",
            self._consecutive_failures,
            exc,
            exc_info=True,
        )
        if self._escalated:
            return
        self._escalated = True
        try:
            await self._eventbus.publish(
                NotificationEvent(
                    level="error",
                    title="체결 이벤트 발행 정체 (DB 손상)",
                    message=(
                        "FillOutboxPublisher 드레인이 DB 손상으로 "
                        f"{self._consecutive_failures}회 연속 실패해 체결 "
                        "이벤트(OrderFilledEvent) 발행이 정체됐습니다. "
                        "Treasury 정산·전략 on_fill·notification 소비자가 "
                        "영향받습니다. malformed/file is not a database 는 "
                        "재연결로 회복되지 않으니 DB 무결성 점검·복구가 "
                        "필요합니다."
                    ),
                    category="system",
                )
            )
        except Exception:
            logger.exception(
                "FillOutboxPublisher escalation NotificationEvent 발행 실패 — "
                "루프는 계속 진행(CRITICAL 로그로 가시성 유지)"
            )
