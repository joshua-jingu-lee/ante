"""시스템이 스탑을 발동시키는 길이 없음을 소스에서 잠근다 (#3871, D-025).

- **이름**: 스탑 관리자, 그 이벤트 셋, 전략에 가던 상태 셋, 만료의 루프와 단계, 관문의
  종류, 오류 코드의 이름이 ``src/ante`` 의 글에 없다(독스트링과 파일의 이름 포함). 온
  낱말로 견주므로 ``mock`` 의 ``_expire_stop_limits`` 와 ``stop_reason`` 은 걸리지
  않는다.
- **주문 요청**: ``OrderRequestEvent`` 를 만드는 자리는 봇의 시그널 발행 하나다.

알려진 한계: 이름을 실행 중에 이어 붙여 꺼내는 것과 새 이름으로 다시 만든 관리자는
이름의 검사가 보지 못한다. 뒤의 것은 주문 요청의 검사가 본다.
"""

from __future__ import annotations

import re

import pytest

from ante.bot.outbound import DEPARTURES, Departure, Standing
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _Site,
    _Sources,
    _sources,
    builders,
)

REMOVED = frozenset(
    {
        "EXPIRE_STOPS",
        "ExpireStops",
        "LeaveOrdersToAccount",
        "REGISTER_STOP",
        "STOP_ORDER_MANAGER_STOPPED",
        "StopOrder",
        "StopOrderExpiredEvent",
        "StopOrderManager",
        "StopOrderManagerStoppedError",
        "StopOrderRegisteredEvent",
        "StopOrderTriggeredEvent",
        "_STOP_ORDER_MANAGER_STOPPED_SPEC",
        "_stop_session_expiry_loop",
        "check_session_expiry",
        "expire_for_bot",
        "register_stop",
        "set_stop_order_manager",
        "stop_expired",
        "stop_order",
        "stop_order_id",
        "stop_order_manager",
        "stop_registered",
        "stop_session_expiry_task",
        "stop_triggered",
    }
)
REQUEST = "OrderRequestEvent"
PUBLISHER = {("bot/bot.py", "Bot._publish_signals")}


def removed_words(sources: _Sources) -> list[tuple[str, str]]:
    """지운 이름이 나오는 (파일, 이름)."""
    return sorted(
        (path, word)
        for path, text in sources.items()
        for word in set(re.findall(r"\w+", f"{path}\n{text}")) & REMOVED
    )


def test_the_removed_names_are_nowhere() -> None:
    assert removed_words(_sources()) == []


def test_only_the_bot_asks_for_an_order() -> None:
    assert builders(_sources(), REQUEST) == PUBLISHER


def test_the_gate_asks_about_three_kinds() -> None:
    assert [d.value for d in Departure] == ["submit", "modify", "cancel"]
    assert set(DEPARTURES) == {(d, s) for d in Departure for s in Standing}


# ── 대조군: 하나씩 되살리면 걸린다 ──

_HOME = "gateway/gateway.py"


def _with(added: str) -> dict[str, str]:
    return {**_sources(), _HOME: _sources()[_HOME] + added}


_SHAPES = {
    "attribute": "\n\ndef _back(x):\n    return x.{}\n",
    "text": '\n\ndef _back(x):\n    return x["{}"]\n',
    "alias": "\n\nfrom ante.gateway import {} as Other\n",
    "class": "\n\nclass {}:\n    pass\n",
    "docstring": '\n\ndef _back():\n    """``{}`` 를 본다."""\n',
}


@pytest.mark.parametrize("name", sorted(REMOVED))
def test_control_each_name_is_found(name: str) -> None:
    before = removed_words(_sources())
    for shape in _SHAPES.values():
        found = removed_words(_with(shape.format(name)))
        assert [p for p in found if p not in before] == [(_HOME, name)]


def test_control_the_old_file_is_found() -> None:
    assert removed_words({"gateway/stop_order.py": ""}) == [
        ("gateway/stop_order.py", "stop_order")
    ]


def test_control_the_near_names_pass() -> None:
    mock = _sources()["broker/mock.py"]
    assert "_expire_stop_limits" in mock
    near = "x.stop_reason, x.stop_orders_seen, x.last_stop_order_ids"
    assert removed_words({"broker/mock.py": mock, "near.py": near}) == []


@pytest.mark.parametrize(
    "body",
    [
        "    await self._eventbus.publish(OrderRequestEvent())\n",
        "    from ante.eventbus.events import OrderRequestEvent as Aka\n    Aka()\n",
        "    from ante.eventbus import events\n    events.OrderRequestEvent()\n",
        "    from ante.eventbus import events\n    made = events.OrderRequestEvent\n"
        "    made()\n",
    ],
    ids=["plain", "alias", "module", "assigned"],
)
def test_control_a_second_publisher_is_found(body: str) -> None:
    site: _Site = (_HOME, "_back")
    changed = _with(f"\n\nasync def _back(self):\n{body}")
    assert builders(changed, REQUEST) - builders(_sources(), REQUEST) == {site}


def test_control_a_publisher_inside_the_gateway_is_found() -> None:
    line = "        if await self._skips_broker_submit(event.account_id):\n"
    changed = _changed(_HOME, line, f"        OrderRequestEvent()\n{line}")
    found = builders(changed, REQUEST) - builders(_sources(), REQUEST)
    assert found == {(_HOME, "APIGateway._on_order_approved")}
