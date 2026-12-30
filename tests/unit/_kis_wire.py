"""보낸 본문을 적는 가짜 증권사 세션을 끼운 국내 어댑터 (#3856).

인증과 한도의 대기와 백오프만 없애고, 재시도와 차단기와 응답의 해석은 실제다.
"""

from __future__ import annotations

import json as jsonlib
from collections.abc import Mapping
from typing import Any

from ante.broker.kis import KISDomesticAdapter
from tests.unit.test_kis_order_outcome_unknown import Outcome, _Ctx, _status

ACCEPTED = _status(
    200,
    jsonlib.dumps(
        {"rt_cd": "0", "output": {"ODNO": "0000001", "KRX_FWDG_ORD_ORGNO": "00950"}}
    ),
)


def refused(code: Any, status: int = 200, rt_cd: Any = "1") -> Outcome:
    """코드가 붙은 거부의 답."""
    return _status(
        status, jsonlib.dumps({"rt_cd": rt_cd, "msg_cd": code, "msg1": "fake"})
    )


def trip(breaker: Any) -> None:
    """주문의 길의 실패로 차단기를 연다. 그 때를 적지 않던 소스에서도 돈다."""
    while breaker._state != "open":
        breaker.record_failure()
    getattr(breaker, "record_order_failure", lambda: None)()


class Wire:
    """전송마다 본문을 적고 각본의 다음 답을 준다. 마지막 답은 되풀이한다."""

    def __init__(self, *script: Outcome) -> None:
        self.script = list(script) or [ACCEPTED]
        self.sent: list[tuple[str, dict[str, Any]]] = []

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [body for _, body in self.sent]

    def post(
        self, url: str, headers: Mapping[str, str], json: Mapping[str, Any], **_: Any
    ) -> _Ctx:
        self.sent.append((headers["tr_id"], dict(json)))
        answer = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        return _Ctx(answer())

    def get(self, url: str, headers: Mapping[str, str], params: Any = None) -> _Ctx:
        raise AssertionError(f"조회를 보냈다: {url}")


def adapter(wire: Wire, *, is_paper: bool = False, **config: Any) -> KISDomesticAdapter:
    made = KISDomesticAdapter(
        {
            "app_key": "fake-key",
            "app_secret": "fake-secret",
            "account_no": "1234567801",
            "is_paper": is_paper,
            **config,
        }
    )

    async def _noop() -> None:
        return None

    made._ensure_authenticated = _noop  # type: ignore[method-assign]
    made._rate_limit_wait = _noop  # type: ignore[method-assign]
    made._retry_handler._backoff_base = 0.0
    made._session = wire
    return made
