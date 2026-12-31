"""취소의 확인이 열리는 계좌의 요청의 한도를 잠근다 (#3965 5b).

다음 회차에 다시 보내는 것이 남의 취소와 확인을 늦추지 않는지는 한도마다 쟀고
(``_crossing_table``), 제품이 기대는 것은 한도 3의 수다. 여기가 붉으면 확인이 열리는
계좌의 한도가 바뀐 것이니 그 한도의 표를 다시 재고 스펙의 한계를 고친다.
"""

from __future__ import annotations

from typing import Any

import pytest

from ante.account import service
from ante.broker.base import BrokerAdapter
from ante.broker.kis import KISBaseAdapter
from ante.gateway import cancel_confirm
from ante.gateway.cancel_confirm import NEEDED
from tests.unit.contracts.test_broker_departures import _sources
from tests.unit.contracts.test_sent_cancel_sites import readers
from tests.unit.kis_overseas_adapter_kit import CONFIG

LIMIT = "_rate_limit_per_window"
KIS = "src/ante/broker/kis.py"


def open_limits(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, bool], Any]:
    """(어댑터, 모의투자인가)마다, 근거가 모두 서면 확인이 열리는 것의 한도."""
    service._register_brokers()
    found = {}
    for name, kind in service._BROKER_REGISTRY.items():
        if kind.history_proofs is None:
            continue
        monkeypatch.setattr(kind, "history_proofs", NEEDED)
        for paper in (True, False):
            made: BrokerAdapter = kind({**CONFIG, "is_paper": paper})
            if cancel_confirm.history_proved(made, NEEDED) is True:
                found[name, paper] = getattr(made, LIMIT)
    return found


def test_only_a_live_account_with_three_a_window_can_be_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert open_limits(monkeypatch) == {("kis-overseas", False): 3}


def test_the_limit_is_set_by_the_mode_in_one_place() -> None:
    sources = _sources()
    assert readers(sources, LIMIT) == [
        (KIS, "KISBaseAdapter.__init__"),
        (KIS, "KISBaseAdapter._rate_limit_wait"),
    ]
    assert f"self.{LIMIT}: int = 1 if self.is_paper else 3\n" in sources[KIS]


def test_control_a_paper_account_that_opens_is_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def always(broker: Any, needed: Any) -> bool:
        return bool(needed <= broker.history_proofs)

    monkeypatch.setattr(cancel_confirm, "history_proved", always)
    assert open_limits(monkeypatch)["kis-overseas", True] == 1


@pytest.mark.parametrize("limit", [1, 2])
def test_control_another_limit_is_seen(
    monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    init = KISBaseAdapter.__init__

    def slower(self: Any, *args: Any) -> None:
        init(self, *args)
        setattr(self, LIMIT, limit)

    monkeypatch.setattr(KISBaseAdapter, "__init__", slower)
    assert open_limits(monkeypatch) == {("kis-overseas", False): limit}
