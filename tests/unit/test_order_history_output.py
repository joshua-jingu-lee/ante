"""체결 내역의 공개 출력을 실제 어댑터의 행으로 글자까지 고정한다 (#3858).

국내 어댑터는 증권사의 원시 행이 실제 ``_fold_order_history`` 를 지나고, ``mock`` 은
실제로 주문을 받은 어댑터다. 어댑터의 행에 칸이 늘어도 출력은 여덟 칸 그대로다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from ante.broker.base import BrokerAdapter
from ante.broker.mock import MockBrokerAdapter
from ante.cli.main import cli
from ante.contracts.ipc_client_errors import IPCServerNotRunningError
from ante.contracts.order_history import (
    PUBLIC_ORDER_HISTORY_COLUMNS,
    public_order_history,
)
from ante.core import clock
from tests.conftest import ManualClock
from tests.unit._kis_wire import Wire, adapter
from tests.unit.ipc.test_broker_commands import ACCOUNT, _Harness
from tests.unit.test_broker_cli_output_bytes import _MASTER

NOON = datetime(2026, 12, 28, 3, 0, tzinfo=UTC)

RAW: list[dict[str, Any]] = [
    {
        "ord_dt": "20261228",
        "odno": "0000117057",
        "orgn_odno": "",
        "pdno": "005930",
        "sll_buy_dvsn_cd": "01",
        "ord_qty": "10",
        "tot_ccld_qty": "10",
        "tot_ccld_amt": "689500",
        "ord_unpr": "69000",
        "stpm_cndt_pric": "69500",
        "rjct_qty": "0",
        "cncl_yn": "",
        "cncl_cfrm_qty": "0",
        "cnc_cfrm_qty": "0",
    },
    {
        "ord_dt": "20261228",
        "odno": "0000117058",
        "orgn_odno": "0000117050",
        "pdno": "000660",
        "sll_buy_dvsn_cd": "02",
        "ord_qty": "5",
        "tot_ccld_qty": "0",
        "tot_ccld_amt": "0",
        "ord_unpr": "120000",
        "stpm_cndt_pric": "0",
        "rjct_qty": "5",
        "cncl_yn": "Y",
        "cncl_cfrm_qty": "5",
    },
]

KIS_JSON = """{
  "status": "ok",
  "message": "",
  "data": {
    "orders": [
      {
        "order_id": "0000117057",
        "symbol": "005930",
        "side": "sell",
        "quantity": 10.0,
        "filled_quantity": 10.0,
        "price": 68950.0,
        "status": "filled",
        "timestamp": "20261228"
      },
      {
        "order_id": "0000117058",
        "symbol": "000660",
        "side": "buy",
        "quantity": 5.0,
        "filled_quantity": 0.0,
        "price": 120000.0,
        "status": "pending",
        "timestamp": "20261228"
      }
    ]
  }
}
"""

NOTICE = (
    "  ※ status 는 체결수량 기준 2값(filled/pending)이라 취소 주문도 pending 으로 "
    "보입니다. price 는 체결가/주문가 혼합, timestamp 는 영업일(일자)까지입니다.\n"
)
KIS_TEXT = (
    NOTICE + "    order_id |       symbol |         side |     quantity | "
    "filled_quantity |        price |       status |    timestamp\n"
    + "-" * 120
    + "\n"
    + "  0000117057 |       005930 |         sell |         10.0 | "
    "        10.0 |      68950.0 |       filled |     20261228\n"
    "  0000117058 |       000660 |          buy |          5.0 | "
    "         0.0 |     120000.0 |      pending |     20261228\n"
)

MOCK_JSON = """{
  "status": "ok",
  "message": "",
  "data": {
    "orders": [
      {
        "order_id": "mock-buy",
        "symbol": "005930",
        "side": "buy",
        "quantity": 10.0,
        "filled_quantity": 10.0,
        "price": 1000.0,
        "status": "filled",
        "timestamp": "2026-12-28T03:00:00+00:00"
      },
      {
        "order_id": "mockstop",
        "symbol": "005930",
        "side": "sell",
        "quantity": 4.0,
        "filled_quantity": 0.0,
        "price": 890.0,
        "status": "pending",
        "timestamp": "2026-12-28T03:00:00+00:00"
      }
    ]
  }
}
"""


@pytest.fixture(autouse=True)
def _noon_and_master() -> Iterator[None]:
    with (
        clock.use_clock(ManualClock(NOON)),
        patch(
            "ante.cli.main.authenticate_member",
            side_effect=lambda ctx: ctx.obj.update({"member": _MASTER}),
        ),
    ):
        yield


def kis() -> BrokerAdapter:
    made = adapter(Wire())
    made._request_paginated = AsyncMock(return_value=RAW)  # type: ignore[method-assign]
    made.disconnect = AsyncMock()  # type: ignore[method-assign]
    return made


async def mock() -> BrokerAdapter:
    made = MockBrokerAdapter({"prices": {"005930": 1000.0}})
    await made.place_order("005930", "buy", 10.0, "limit", 1000.0)
    await made.place_order("005930", "sell", 4.0, "stop_limit", 890.0, 900.0)
    for order, name in zip(
        made._orders.values(), ("mock-buy", "mockstop"), strict=True
    ):
        order.order_id = name
    return made


def run(broker: BrokerAdapter, sent: AsyncMock, *mode: str) -> str:
    with ExitStack() as stack:
        for target, value in (
            ("ante.cli.commands.ipc_helpers.ipc_send", sent),
            (
                "ante.cli.commands.broker._get_broker",
                AsyncMock(return_value=(broker, None)),
            ),
        ):
            stack.enter_context(patch(target, new=value))
        result = CliRunner().invoke(
            cli,
            [*mode, "broker", "order-history", "--account", ACCOUNT],
            env={"ANTE_MEMBER_TOKEN": ""},
            catch_exceptions=False,
        )
    return result.output


async def over_ipc(broker: BrokerAdapter) -> dict[str, Any]:
    harness = _Harness()
    harness.account.get_broker.return_value = broker
    response = await harness.send("broker.order_history", {"account_id": ACCOUNT})
    return response["result"]


@pytest.mark.parametrize(
    ("mode", "expected"), [(("--format", "json"), KIS_JSON), ((), KIS_TEXT)]
)
def test_the_cli_prints_the_rows_of_the_domestic_adapter(
    mode: tuple[str, ...], expected: str
) -> None:
    down = AsyncMock(side_effect=IPCServerNotRunningError("not running"))
    assert run(kis(), down, *mode) == expected


async def test_the_ipc_result_of_the_domestic_adapter() -> None:
    result = await over_ipc(kis())
    data = json.loads(KIS_JSON)["data"]
    assert json.dumps(result, ensure_ascii=False) == json.dumps(
        data, ensure_ascii=False
    )


async def test_the_ipc_result_of_the_mock_adapter() -> None:
    result = await over_ipc(await mock())
    assert json.dumps(result) == json.dumps(json.loads(MOCK_JSON)["data"])


def test_the_cli_prints_the_rows_of_the_mock_adapter() -> None:
    down = AsyncMock(side_effect=IPCServerNotRunningError("not running"))
    assert run(asyncio.run(mock()), down, "--format", "json") == MOCK_JSON


# ── 고르는 함수 ──


def test_only_the_public_columns_of_a_row_are_chosen() -> None:
    row = dict.fromkeys((*PUBLIC_ORDER_HISTORY_COLUMNS, "stop_price", "cancelled"), 1)
    three = {"side": "buy", "order_id": "o-1", "symbol": "005930"}
    chosen = public_order_history([row, three, {}])
    assert [list(r) for r in chosen] == [
        list(PUBLIC_ORDER_HISTORY_COLUMNS),
        ["order_id", "symbol", "side"],
        [],
    ]
    assert chosen[1] == three


def test_the_heading_of_the_cli_table_is_the_public_columns() -> None:
    down = AsyncMock(side_effect=IPCServerNotRunningError("not running"))
    heading = run(kis(), down).splitlines()[1]
    names = tuple(name.strip() for name in heading.split("|"))
    assert names == PUBLIC_ORDER_HISTORY_COLUMNS
