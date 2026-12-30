"""ReconcileScheduler — 주기적 자동 대사 스케줄러."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from ante.broker.exceptions import APIError, IncompleteListError
from ante.broker.models import one_row_each

if TYPE_CHECKING:
    from ante.bot.manager import BotManager
    from ante.broker.base import BrokerAdapter
    from ante.eventbus.bus import EventBus
    from ante.trade.reconciler import PositionReconciler

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 1800
EARLY_CHECK_SECONDS = 60.0


class ReconcileScheduler:
    """주기적으로 바인딩된 계좌의 봇 포지션 대사를 수행한다.

    이 스케줄러 인스턴스는 단일 broker(``broker_account_id``)에만 바인딩된다.
    다른 계좌의 봇이 같은 스케줄러에 잡히는 경우 잘못된 broker positions가
    적용되지 않도록 ``run_once()`` 안에서 명시적으로 skip한다.

    ``skip_initial_external_buy`` 가 True 면 ``start()`` 의 **기동 즉시 1회 대사**
    에서만 "외부 매수" 분류 보정을 건너뛴다(barrier).
    """

    def __init__(
        self,
        reconciler: PositionReconciler,
        broker: BrokerAdapter,
        bot_manager: BotManager,
        eventbus: EventBus,
        *,
        broker_account_id: str,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        skip_initial_external_buy: bool = False,
    ) -> None:
        if not broker_account_id:
            raise ValueError(
                "ReconcileScheduler requires a non-empty broker_account_id"
            )
        self._reconciler = reconciler
        self._broker = broker
        self._bot_manager = bot_manager
        self._eventbus = eventbus
        self._broker_account_id = broker_account_id
        self._interval = interval_seconds
        self._skip_initial_external_buy = skip_initial_external_buy
        self._task: asyncio.Task[None] | None = None
        self._starting = False
        self._stop_requested = False

    async def start(self) -> None:
        """대사 스케줄러를 시작한다. 시작 즉시 1회 대사를 수행한다."""
        if self._starting or (self._task and not self._task.done()):
            logger.warning(
                "ReconcileScheduler 이미 실행 중 (account=%s)", self._broker_account_id
            )
            return

        self._starting = True
        self._stop_requested = False
        logger.info(
            "ReconcileScheduler 시작 (account=%s, 주기: %d초)",
            self._broker_account_id,
            int(self._interval),
        )
        try:
            await self.run_once(skip_external_buy=self._skip_initial_external_buy)
        finally:
            self._starting = False
        if self._stop_requested:
            self._stop_requested = False
            logger.info(
                "ReconcileScheduler 시작 중 정지 요청 — "
                "루프를 만들지 않음 (account=%s)",
                self._broker_account_id,
            )
            return
        self._task = asyncio.create_task(
            self._loop(),
            name="reconcile-scheduler",
        )

    async def stop(self) -> None:
        """스케줄러를 중지한다."""
        if self._starting:
            self._stop_requested = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            logger.info("ReconcileScheduler 종료 (account=%s)", self._broker_account_id)

    async def run_once(
        self, *, skip_external_buy: bool = False
    ) -> list[dict[str, Any]]:
        """1회 대사를 수행하고 보정 내역을 반환한다.

        - 1봇-total 계좌이고 **그 봇이 running**: 기존 ``reconcile`` 보정
          (self-check/skip_external_buy/external-buy 분류 무변경).
        - 1봇-total 인데 그 봇이 stopped/error(미-running): correction 미실행 →
          ``reconcile(dry_run=True)`` detect-only(기존 lifecycle 범위 보존 —
          scheduler 가 비활성 봇을 자동 보정하지 않는다).
        - 2+봇 계좌: ``detect_account_level`` (correct_position 미호출). 계좌
          총합 vs 전 봇 합산 비교로 false external-buy 제거.
        """
        from ante.bot.config import BotStatus

        all_corrections: list[dict[str, Any]] = []

        bots = self._bot_manager.list_bots()

        account_id = self._broker_account_id
        account_bots = []
        for b in bots:
            bot_account_id = b.get("account_id")
            if not bot_account_id:
                logger.warning(
                    "대사 스킵: bot=%s account_id 누락 (DB 정리 필요)",
                    b.get("bot_id"),
                )
                continue
            if bot_account_id != account_id:
                logger.warning(
                    "대사 스킵: bot %s belongs to %s; this scheduler is bound to %s",
                    b.get("bot_id"),
                    bot_account_id,
                    account_id,
                )
                continue
            account_bots.append(b)

        if not account_bots:
            logger.debug("대사 대상 봇 없음 (account=%s)", account_id)
            return all_corrections

        received_only = False
        began = self._reconciler.rests(account_id)
        try:
            broker_positions = await self._broker.get_account_positions()
        except IncompleteListError as exc:
            if exc.cursor_broken or not exc.whole_rows:
                logger.exception(
                    "대사 쉼 — 받은 보유를 쓸 수 없음 (account=%s)", account_id
                )
                return all_corrections
            logger.warning(
                "보유가 끝까지 오지 않아 받은 종목만 대사 (account=%s): %s",
                account_id,
                exc,
            )
            broker_positions, received_only = exc.received, True
        except Exception:
            logger.exception("대사 중 브로커 포지션 조회 실패 (account=%s)", account_id)
            return all_corrections
        try:
            broker_positions = one_row_each(broker_positions)
        except APIError as exc:
            logger.warning("대사 쉼 (account=%s) — %s", account_id, exc)
            return all_corrections

        bot_count = len(account_bots)

        if bot_count == 1:
            bot_info = account_bots[0]
            bot_id = bot_info["bot_id"]
            is_running = bot_info.get("status") == BotStatus.RUNNING
            try:
                corrections = await self._reconciler.reconcile(
                    bot_id=bot_id,
                    broker_positions=broker_positions,
                    account_id=account_id,
                    skip_external_buy=skip_external_buy,
                    dry_run=not is_running,
                    rest_stopped=not is_running,
                    received_only=received_only,
                    began=began,
                )
                all_corrections.extend(corrections)
            except Exception:
                logger.exception("대사 실패 [%s]", bot_id)
            if not is_running:
                logger.debug(
                    "주기 대사: 단일봇 %s 미-running → detect-only (보정 보류)",
                    bot_id,
                )
        else:
            try:
                await self._reconciler.detect_account_level(
                    broker_positions,
                    account_id=account_id,
                    received_only=received_only,
                    began=began,
                )
            except Exception:
                logger.exception("계좌 단위 대사 실패 [%s]", account_id)

        if all_corrections:
            logger.info(
                "주기 대사 완료: 계좌 봇 %d개, 보정 %d건 (account=%s)",
                bot_count,
                len(all_corrections),
                account_id,
            )
        else:
            logger.debug(
                "주기 대사 완료: 계좌 봇 %d개, 보정 없음 (account=%s)",
                bot_count,
                account_id,
            )

        return all_corrections

    async def _loop(self) -> None:
        """interval 간격으로 run_once()를 부른다. 미룬 종목만 남으면 한 번 앞당긴다.

        도는 봇이 없으면 앞당기지 않는다. 멈춘 봇의 대사는 표지를 내리지 못해, 앞당긴
        회를 쓰고 나면 다시 실행한 뒤 온 주기를 막는다.
        """
        early = False
        while True:
            left, once, early, first = self._interval, early, False, None
            while left > EARLY_CHECK_SECONDS and not (once or early):
                await asyncio.sleep(EARLY_CHECK_SECONDS)
                left -= EARLY_CHECK_SECONDS
                read = self._reconciler.only_rested(self._broker_account_id)
                bots = self._bot_manager.list_bots()
                now = {(b.get("account_id"), b.get("status")) for b in bots}
                if (self._broker_account_id, "running") not in now:
                    read = None
                first = read if read is None or first is None else first
                early = first is not None and read is not None and read > first
            if not early:
                await asyncio.sleep(left)
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "ReconcileScheduler 루프 오류 (account=%s)", self._broker_account_id
                )
