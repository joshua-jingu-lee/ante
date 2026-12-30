"""요청과 끝 이벤트의 짝, 그리고 받은 요청을 끝 하나로 끝내는 장치."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol

from ante.eventbus.events import (
    Event,
    OrderApprovedEvent,
    OrderCancelEvent,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderModifyEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
    OrderSubmittedEvent,
)

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus

logger = logging.getLogger(__name__)

ENDS: dict[type[Event], tuple[type[Event], ...]] = {
    OrderApprovedEvent: (OrderSubmittedEvent, OrderFilledEvent, OrderFailedEvent),
    OrderCancelEvent: (OrderCancelledEvent, OrderCancelFailedEvent),
    OrderModifyEvent: (OrderModifyExecutedEvent, OrderModifyRejectedEvent),
}
"요청마다의 끝 이벤트. 요청 하나에 이 가운데 하나만 난다."

SHARED = frozenset({OrderApprovedEvent})
"받는 처리기가 둘인 요청. 먼저 맡은 처리기 하나만 끝낸다."

_CLAIMED = "_ending_claimed"


class Ending:
    """요청 하나의 끝의 기록. 끝은 ``tell`` 로만 내고 하나만 난다.

    ``symbol`` 과 ``side`` 는 끝에 표시할 값이고, ``work`` 는 처리기가 끊겼을 때
    ``refuse`` 가 볼 것이다.
    """

    def __init__(self, eventbus: EventBus, request: Event, kind: type[Event]) -> None:
        self._eventbus = eventbus
        self._request = request
        self._kinds = ENDS[kind]
        self._left = False
        self._settled = False
        self._entrusted = False
        self.told: Event | None = None
        self.symbol = ""
        self.side = ""
        self.work: Any = None

    @property
    def over(self) -> bool:
        """끝을 냈거나 끝이 정해졌거나 돌려줬으면 참이다."""
        return self._left or self._settled or self.told is not None

    @property
    def released(self) -> bool:
        """처리기가 낼 끝이 없으면 참이다. 끝났거나 남에게 맡겼다."""
        return self.over or self._entrusted

    async def tell(self, end: Event) -> bool:
        """끝을 적고 발행한다. 이미 끝났으면 내지 않고 거짓이다.

        발행이 예외로 끝나도 다시 내지 않는다. 오류 로그를 남기고 올린다.
        """
        if type(end) not in self._kinds:
            raise TypeError(f"이 요청의 끝이 아니다: {type(end).__name__}")
        if self.over:
            logger.error(
                "이미 끝난 요청의 두 번째 끝을 내지 않음: %s (event_id=%s)",
                type(end).__name__,
                self._request.event_id,
            )
            return False
        self.told = end
        try:
            await self._eventbus.publish(end)
        except Exception:
            logger.exception(
                "요청을 끝내지 못함 — 끝의 발행이 실패: %s (event_id=%s)",
                type(end).__name__,
                self._request.event_id,
            )
            raise
        return True

    def settled(self) -> None:
        """기록된 체결이 끝임을 적는다. 그 발행은 기록의 발행자가 맡는다."""
        self._settled = True

    def entrust(self) -> None:
        """끝을 남에게 맡긴다. 맡은 쪽이 ``tell`` 로 한 번 낸다."""
        self._entrusted = True

    def leave(self) -> None:
        """제 것이 아님을 확인한 요청을 끝 없이 돌려준다. 다음 처리기가 맡는다."""
        self._left = True
        object.__setattr__(self._request, _CLAIMED, False)


class _Publishes(Protocol):
    _eventbus: EventBus


async def _close(refusal: Awaitable[None], event: Event, ending: Ending) -> None:
    """``refuse`` 를 끝까지 기다린다. 그 예외는 로그로만 남긴다."""
    try:
        await refusal
    except Exception:
        logger.exception(
            "%s: %s (event_id=%s)",
            "끝을 적은 뒤의 예외" if ending.over else "요청을 끝내지 못함",
            type(event).__name__,
            event.event_id,
        )


def always_ends[S: _Publishes, R: Event](
    request: type[R],
    refuse: Callable[[S, R, Ending, BaseException], Awaitable[None]],
) -> Callable[
    [Callable[[S, R, Ending], Awaitable[None]]],
    Callable[[S, object], Awaitable[None]],
]:
    """처리기가 맡은 ``request`` 를 끝 하나로 끝낸다.

    처리기가 끝 없이 예외나 취소로 나가거나 그냥 돌아오면 ``refuse`` 가 끝낸다. 끝을
    맡겼으면 부르지 않는다. 예외는 여기서 끝나고 취소는 다시 올린다. 남이 이미 맡은
    요청은 처리기를 부르지 않는다.
    """

    def decorate(
        handler: Callable[[S, R, Ending], Awaitable[None]],
    ) -> Callable[[S, object], Awaitable[None]]:
        @functools.wraps(handler)
        async def ended(self: S, event: object) -> None:
            if not isinstance(event, request) or getattr(event, _CLAIMED, False):
                return
            if request in SHARED:
                object.__setattr__(event, _CLAIMED, True)
            ending = Ending(self._eventbus, event, request)
            try:
                await handler(self, event, ending)
                if ending.released:
                    return
                raise RuntimeError("처리가 끝을 내지 않고 돌아왔습니다")
            except Exception as error:
                logger.exception(
                    "요청의 처리의 예외: %s (event_id=%s, 끝=%s)",
                    request.__name__,
                    event.event_id,
                    type(ending.told).__name__ if ending.told else "없음",
                )
                if not ending.released:
                    await _close(refuse(self, event, ending, error), event, ending)
            except asyncio.CancelledError as cut:
                if not ending.released:
                    logger.warning(
                        "요청의 처리가 도중에 끊김 — 끝을 내고 다시 올린다: %s "
                        "(event_id=%s)",
                        request.__name__,
                        event.event_id,
                    )
                    with contextlib.suppress(asyncio.CancelledError):
                        await _close(refuse(self, event, ending, cut), event, ending)
                raise

        return ended

    return decorate
