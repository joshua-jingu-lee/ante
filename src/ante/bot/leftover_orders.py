"""멈춘 봇의 남은 주문을 취소되거나 끝날 때까지 다시 취소하는 뒤의 작업.

정본: ``docs/specs/bot/03-design-decisions.md`` 의 「남은 주문의 다시 취소」."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ante.core import clock
from ante.core.notice_interval import NoticeInterval
from ante.eventbus.events import NotificationEvent

if TYPE_CHECKING:
    from ante.account.service import AccountService
    from ante.bot.desired_store import StopMark
    from ante.bot.manager import BotManager
    from ante.eventbus.bus import EventBus
    from ante.trade.order_tracker import OrderTracker, OrderTrackerRecord

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 60.0
_SHOWN = 5
_DRIFT_SECONDS = 1.0
"대상을 본 때는 회차의 시작보다 이만큼까지 늦을 수 있다. 모자란 만큼 기다린다."


@dataclass(frozen=True, slots=True)
class Owed:
    """그 봇의 열린 주문 가운데 다시 취소할 것. ``every`` 면 모두다."""

    mark: StopMark
    every: bool
    reason: str
    listed: bool = True

    def covers(self, record: OrderTrackerRecord) -> bool:
        """그 주문이 여기에 드는지."""
        return self.every or record.order_id in self.mark.orders


@dataclass(slots=True)
class _Watch:
    """다시 취소하던 그 봇의 주문과 알린 기억."""

    account_id: str
    orders: set[str] = field(default_factory=set)
    interval: NoticeInterval = field(default_factory=NoticeInterval)


class LeftoverOrders:
    """계좌마다 한 줄로, 한 번에 주문 하나를 다시 취소한다.

    대상은 회차마다 추적기와 봇의 상태에서 다시 셈한다. 새로 대상이 된 봇은 그 회차에
    적어만 두고 다음 회차부터 취소한다.
    """

    def __init__(
        self,
        manager: BotManager,
        tracker: OrderTracker,
        eventbus: EventBus,
        accounts: AccountService,
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        self._manager = manager
        self._tracker = tracker
        self._eventbus = eventbus
        self._accounts = accounts
        self._sleep = sleep
        self._round, self._tick = 0, 0.0
        self._since: dict[tuple[str, str], tuple[Owed, int, float]] = {}
        self._halted: set[tuple[str, str]] = set()
        self._watches: dict[str, _Watch] = {}
        self._loop: asyncio.Task[None] | None = None
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def start(self) -> None:
        """되풀이를 띄운다(이미 띄웠으면 그대로)."""
        if self._loop is None:
            self._loop = asyncio.create_task(self._run(), name="leftover-orders")

    def cancel(self) -> list[asyncio.Task[None]]:
        """되풀이와 회차를 취소하고 끝나기를 기다릴 태스크들을 낸다.

        다른 정리의 취소를 맡았거나 맡을 수 있는 회차는 끊지 않는다.
        """
        for account_id, task in self._tasks.items():
            if not self._manager.may_hand(account_id):
                task.cancel()
        if self._loop is not None:
            self._loop.cancel()
        return [t for t in (self._loop, *self._tasks.values()) if t is not None]

    def unlisted_orders(self) -> list[str]:
        """다시 취소하던 주문 가운데 관리자의 목록에 없는 봇의 것."""
        watches, get = self._watches.items(), self._manager.get_bot
        return [o for bot_id, w in watches if get(bot_id) is None for o in w.orders]

    def renew(self, account_id: str) -> None:
        """계좌가 다시 정지됐다: 그 계좌의 봇을 새로 대상이 된 것으로 센다."""
        for key in [k for k in self._since if k[0] == account_id]:
            del self._since[key]
            self._halted.add(key)

    async def _run(self) -> None:
        """간격마다 회차를 띄운다."""
        while True:
            try:
                await self.launch()
            except Exception:
                logger.exception("남은 주문의 회차를 띄우지 못함")
            await self._sleep(INTERVAL_SECONDS)

    async def launch(self) -> None:
        """계좌마다 한 회차를 태스크로 띄운다. 앞 회차가 도는 계좌는 건너뛴다."""
        self._round, self._tick = self._round + 1, clock.monotonic()
        ids = {account.account_id for account in await self._accounts.list()}
        ids |= {watch.account_id for watch in self._watches.values()}
        for account_id in sorted(ids):
            task = self._tasks.get(account_id)
            if task is None or task.done():
                self._tasks[account_id] = asyncio.create_task(
                    self._sweep(account_id, self._round),
                    name=f"leftover-orders-{account_id}",
                )

    async def _sweep(self, account_id: str, number: int) -> None:
        """한 계좌의 한 회차. 예외는 로그로 끝내고 다음 회차가 잇는다."""
        try:
            asked: set[str] = set()
            seen: dict[tuple[str, str], set[str]] = {}
            if self._manager.is_cleaning(account_id):
                return
            met = self._manager.met.values()
            before = [r for r in met if r.account_id == account_id]
            records = await self._tracker.get_open_orders(account_id)
            for record in sorted(records, key=lambda r: r.number_unknown):
                if self._manager.is_cleaning(account_id):
                    return
                if await self._again(record, number, seen):
                    asked.add(record.bot_id)
            await self._send_met(before, number, seen, asked)
            for key in [k for k in self._since if k[0] == account_id]:
                if key not in seen:
                    del self._since[key]
            await self._tell(account_id, asked)
        except Exception:
            logger.exception("남은 주문의 회차 실패: account=%s", account_id)

    async def _send_met(
        self,
        before: list[OrderTrackerRecord],
        number: int,
        seen: dict[tuple[str, str], set[str]],
        asked: set[str],
    ) -> None:
        """처음에 적혀 있던, 만난 것을 보낸다. 다른 취소가 있거나 늦으면 남긴다."""
        met = self._manager.met
        for record in [r for r in before if met.get(r.order_id) is r]:
            mine = set[str]().union(*seen.values())
            if self._manager.confirming(record.account_id, mine):
                return
            broker = await self._accounts.get_cached_broker(record.account_id)
            left = self._tick + INTERVAL_SECONDS - clock.monotonic()
            if broker is None or left <= broker.answer_limit:
                return
            if await self._again(record, number, seen, met=True):
                asked.add(record.bot_id)
            if self._manager.is_cleaning(record.account_id):
                return
            if met.get(record.order_id) is record:
                del met[record.order_id]

    async def _again(
        self,
        record: OrderTrackerRecord,
        number: int,
        seen: dict[tuple[str, str], set[str]],
        met: bool = False,
    ) -> bool:
        """대상이면 한 번 다시 취소한다. 냈고 남으면 알릴 것이면 참이다."""
        manager, bot_id = self._manager, record.bot_id
        if self._tracker.is_past_day(record):
            return False
        try:
            owed = await manager.owed_of(bot_id, record.account_id)
        except Exception:
            logger.exception("남은 주문의 봇을 읽지 못함: %s", bot_id)
            return False
        if owed is None or not owed.covers(record):
            return False
        key = (record.account_id, bot_id)
        mine = seen.setdefault(key, set())
        if not met and not await self._waited(key, owed, number):
            return False

        def skip(_: OrderTrackerRecord) -> bool:
            if manager.is_cleaning(record.account_id):
                return True
            return not manager.still_owed(bot_id, record.account_id, owed)

        mine |= set() if manager.waits(record) else {record.order_id}
        outcome = await manager.recancel(record, owed.reason, skip)
        if outcome in ("skipped", "closed"):
            return False
        watch = self._watches.setdefault(bot_id, _Watch(record.account_id))
        watch.orders.add(record.order_id)
        return outcome != "sent" or manager.confirm_failed(record.order_id)

    async def _waited(self, key: tuple[str, str], owed: Owed, number: int) -> bool:
        """앞의 회차에 같은 까닭의 대상으로 적힌 뒤 한 간격이 지났는지."""
        known = self._since.get(key)
        if known is None or known[0] != owed:
            self._since[key] = (owed, number, clock.monotonic())
            return False
        left = known[2] + INTERVAL_SECONDS - clock.monotonic()
        if known[1] == number or left > _DRIFT_SECONDS:
            return False
        if left > 0:
            await self._sleep(left)
        return True

    async def _tell(self, account_id: str, asked: set[str]) -> None:
        """다시 취소하던 봇마다 남았으면 간격을 두고, 모두 끝났으면 한 번 알린다."""
        for bot_id, watch in list(self._watches.items()):
            if watch.account_id != account_id:
                continue
            left, ends = await self._sort_out(bot_id, watch)
            if self._manager.is_cleaning(account_id):
                return
            if not left:
                await self._eventbus.publish(
                    NotificationEvent(
                        level="info",
                        title="멈춘 봇의 남은 주문 정리 끝",
                        message=(
                            f"봇 `{bot_id}`\n취소 {ends['cancelled']}건, "
                            f"이미 끝남 {ends['ended']}건, 그만둠 {ends['dropped']}건"
                        ),
                        category="bot",
                    )
                )
                del self._watches[bot_id]
            elif bot_id in asked:
                again = (account_id, bot_id) in self._halted & self._since.keys()
                if again and any(map(self._manager.confirm_failed, left)):
                    self._halted.discard((account_id, bot_id))
                    watch.interval = NoticeInterval()
                with watch.interval.claim((bot_id,)) as due:
                    if due:
                        await self._eventbus.publish(_still_left(bot_id, left))

    async def _sort_out(
        self, bot_id: str, watch: _Watch
    ) -> tuple[list[str], Counter[str]]:
        """(그 봇의 대상인 열린 주문, 다시 취소하던 것의 끝의 수). 봇은 끝에 읽는다."""
        opened = {
            r.order_id: r for r in await self._tracker.get_open_orders(watch.account_id)
        }
        gone = {o: await self._tracker.get(o) for o in watch.orders if o not in opened}
        owed = await self._manager.owed_of(bot_id, watch.account_id)
        left = [
            r.order_id
            for r in opened.values()
            if r.bot_id == bot_id and owed is not None and owed.covers(r)
        ]
        ends: Counter[str] = Counter()
        for order_id in watch.orders.difference(left):
            if order_id in opened:
                ends["dropped"] += 1
                continue
            ended = gone[order_id]
            cancelled = ended is not None and ended.status == "cancelled"
            ends["cancelled" if cancelled else "ended"] += 1
        return left, ends


def _still_left(bot_id: str, left: list[str]) -> NotificationEvent:
    """다시 취소해도 남은 주문의 알림."""
    ids = ", ".join(f"`{order_id}`" for order_id in left)
    return NotificationEvent(
        level="warning",
        title="멈춘 봇의 주문을 다시 취소하는 중 — 직접 확인 필요",
        message=f"봇 `{bot_id}`\n취소되지 않은 주문 {len(left)}건: {ids}",
        category="bot",
    )


def left_at_shutdown(left: list[str]) -> NotificationEvent:
    """종료가 취소를 확인하지 못하고 남긴 주문의 알림."""
    ids = ", ".join(f"`{order_id}`" for order_id in left[:_SHOWN])
    more = f" 외 {len(left) - _SHOWN}건" if len(left) > _SHOWN else ""
    return NotificationEvent(
        level="warning",
        title="서버를 끄는데 취소를 확인하지 못한 주문이 남음 — 직접 확인 필요",
        message=(
            f"멈춘 봇의 주문 {len(left)}건: {ids}{more}\n"
            "서버를 다시 띄우면 이어서 취소합니다. 그동안 체결될 수 있고, 멈춘 뒤에 "
            "주문을 낸 봇의 것은 이어지지 않으니 증권사에서 확인하세요."
        ),
        category="bot",
    )
