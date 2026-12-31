"""보낸 취소의 표에 실제 해외 어댑터의 취소를 태운다 (#3965 5c).

``_sent_cancels`` 의 칸은 국내 어댑터의 답을 「보냈으나 모른다」로 바꿔 흘린다. 여기서는
그 자리에 해외 어댑터의 ``cancel_order`` 를 놓는다. 요청의 창과 차단기와 재시도의 쉼은
그 칸의 것을 함께 쓰고, 증권사의 답만 해외의 꼴로 옮긴다.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from zoneinfo import ZoneInfo

from ante.broker.kis_overseas import KnownOrder
from ante.broker.kis_response import KISOverseasPlace
from ante.core.fill_report import order_number_key
from tests.unit._sent_cancels import SentCell
from tests.unit._stop_limit_rig import _status, refused
from tests.unit.kis_overseas_adapter_kit import CANCEL_PATH, LIVE, overseas

GONE = refused("40330000")
"이미 취소를 받은 주문에 다시 온 취소의 거부."


class _Reply:
    """국내의 꼴의 답 하나를 해외의 꼴로 옮기는 응답의 문맥."""

    def __init__(self, inner: Any, number: str, lane: Lane) -> None:
        self.inner, self.number, self.lane = inner, number, lane

    async def __aenter__(self) -> Any:
        taken = self.lane.taken
        answer = await self.inner.__aenter__()
        if self.lane.once_only and self.number in taken:
            self.lane.refused += 1
            return GONE()
        with suppress(ValueError):
            if json.loads(await answer.text()).get("rt_cd") == "0":
                taken.add(self.number)
                output = {"ODNO": f"C{self.number}"}
                return _status(200, json.dumps({"rt_cd": "0", "output": output}))()
        return answer

    async def __aexit__(self, *given: object) -> None:
        await self.inner.__aexit__(*given)


class Lane:
    """칸 하나의 해외 어댑터. ``once_only`` 면 한 주문의 취소를 한 번만 받는다."""

    def __init__(self, made: SentCell, *, once_only: bool) -> None:
        self.made, self.once_only = made, once_only
        self.taken: set[str] = set()
        self.refused = 0
        self.requests: Counter[str] = Counter()
        "취소의 부름마다가 아니라 주문마다 나간 요청의 수."
        self.calls: Counter[str] = Counter()
        broker: Any = made.desk.broker
        adapter, _ = overseas(day_zone=ZoneInfo("Asia/Seoul"))
        self.adapter: Any = adapter
        for shared in (
            "_rate_limit_wait",
            "_circuit_breaker",
            "_retry_handler",
            "_timeout_order",
        ):
            setattr(self.adapter, shared, getattr(broker, shared))
        self.adapter._session = self
        broker.cancel_order = self.cancel
        broker.refuses_cancel = self.adapter.refuses_cancel

    async def cancel(self, order_id: str, **more: Any) -> Any:
        self.calls[order_id] += 1
        place = KISOverseasPlace("NASD", "AAPL")
        known = self.adapter._known_today()
        known[order_number_key(order_id)] = KnownOrder("99999999", place, 1.0)
        return await self.adapter.cancel_order(order_id, **more)

    def post(self, url: str, headers: Any, json: Any, **more: Any) -> _Reply:
        assert url == f"{LIVE}{CANCEL_PATH}"
        number = json["ORGN_ODNO"]
        self.requests[number] += 1
        inner = self.made.desk.exchange.post(url, headers, json, **more)
        return _Reply(inner, number, self)

    def get(self, url: str, **_: Any) -> Any:
        raise AssertionError(f"취소가 조회를 보냈다: {url}")


def riding(
    watch: Callable[[SentCell], None], lanes: list[Lane], once_only: bool
) -> Any:
    """``SentCell._watch`` 를 감싼다. 표의 틀이 손대기 앞에 어댑터를 바꾼다."""

    def wrapped(made: SentCell) -> None:
        lanes.append(Lane(made, once_only=once_only))
        watch(made)

    return wrapped
